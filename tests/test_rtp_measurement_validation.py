import gzip
import json
import socket
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from queue import Queue

import pytest

from tools import plot_rtp_measurements


ROOT = Path(__file__).resolve().parents[1]
REVISION = '0123456789abcdef0123456789abcdef01234567'


def test_published_v1_capture_keeps_its_original_validation():
    dataset = ROOT / 'Docs/measurements/rtp_latency_d119af1.json'
    data = json.loads(dataset.read_text(encoding='utf-8'))
    with gzip.open(dataset.parent / data['capture_archive'], 'rt', encoding='utf-8') as archive:
        series = plot_rtp_measurements.validate(data, json.load(archive))
    assert [item['label'] for item in series] == ['raw-3']


def test_osc_workload_reproduces_the_entire_published_note_sequence():
    from lib.rtp_measurements import workload

    path = ROOT / 'Docs/measurements/rtp_latency_d119af1_captures.json.gz'
    with gzip.open(path, 'rt', encoding='utf-8') as archive:
        legacy = json.load(archive)['runs']['production-1']['events']
    frames = workload('osc')
    assert len(frames) == len(legacy) == 6250
    assert [(message[1], int(message[0] == 0x90)) for _, message in frames] == [
        (event['note'], event['pressed']) for event in legacy
    ]
    assert [ns for ns, _ in frames[:13]] == [0] * 6 + [5_000_000] * 6 + [20_000_000]


def test_midi_fixture_covers_channels_controllers_and_both_release_encodings():
    from lib.rtp_measurements import workload

    fixture = workload('midi')
    assert [ns for ns, _ in fixture] == list(range(0, 2_560_000_000, 20_000_000))
    assert [message.hex() for _, message in fixture[:4]] == ['b0407f', '903c50', '803c00', 'b04000']
    assert [message[0] & 15 for _, message in fixture] == [
        channel for _ in range(2) for channel in range(16) for _ in range(4)
    ]
    assert [message.hex() for _, message in fixture[-4:]] == ['bf407f', '9f4b50', '9f4b00', 'bf4000']


def test_registering_an_attempt_remembers_it_even_when_both_recorders_are_missing(tmp_path):
    command = [sys.executable, str(ROOT / 'scripts/capture_rtp_measurements.py'), 'register',
               '--directory', str(tmp_path), '--revision', REVISION,
               '--route', 'midi', '--attempt', '1']
    subprocess.run(command, check=True, capture_output=True, text=True)
    report, series = plot_rtp_measurements.validate_ledger(tmp_path / 'ledger.json')
    assert report['acceptance'] == 'pending'
    assert report['gates']['midi']['instrumentally_valid'] == 0
    assert report['runs'][0]['instrument_failures'] == ['sender_missing', 'receiver_missing']
    assert series == []


@pytest.mark.parametrize("lost, paired, acceptance", [
    (True, True, "pending"),
    (False, False, "pending"),
    (False, True, "pass"),
])
def test_ledger_requires_production_delivery_and_paired_control_registrations(tmp_path, lost, paired, acceptance):
    ledger = tmp_path / 'ledger.json'
    ledger.write_text(json.dumps({'kind': 'rtp_capture_ledger', 'schema_version': 2,
                                  'record_revision': REVISION}), encoding='utf-8')
    for route in ('osc', 'midi', 'udp'):
        attempts = 1 if route == 'udp' and not paired else 3
        for attempt, (source, receiver) in enumerate(versioned_attempt(route, attempts), 1):
            (tmp_path / f'{route}-{attempt}.registered').touch()
            if route == 'osc' and attempt == 1 and lost:
                receiver['events'].pop()
            for record in (source, receiver):
                (tmp_path / f'{route}-{attempt}-{record["role"]}.json').write_text(
                    json.dumps(record), encoding='utf-8')
    report, series = plot_rtp_measurements.validate_ledger(ledger)
    assert report['acceptance'] == acceptance
    assert report['gates']['midi']['status'] == 'pass'
    assert report['gates']['osc']['status'] == ('failed' if lost else 'pass')
    assert report['gates']['osc']['failed_attempts'] == ([1] if lost else [])
    assert report['unregistered_udp_controls'] == ([] if paired else [2, 3])
    assert next(run for run in report['runs'] if run['route'] == 'udp')['exact_ordered_match'] is True
    assert series == []


def versioned_attempt(route, attempts, *, calibrate=False):
    from lib.rtp_measurements import make_record, wire_payload, workload

    def make(attempt):
        source = make_record('send', REVISION, route, attempt)
        receiver = make_record('receive', REVISION, route, attempt)
        source_start, receiver_start = 1_000_000_000, 10_000_000_000
        receiver['config']['window_ns'] = 60_000_000_000
        completed_ns = source_start
        for ordinal, (offset, midi) in enumerate(workload(route)):
            before_ns = max(source_start + offset, completed_ns)
            completed_ns = before_ns + 100
            source['events'].append(dict(ordinal=ordinal, monotonic_ns=before_ns,
                                         completed_ns=completed_ns, payload_hex=midi.hex()))
            receiver['events'].append(dict(ordinal=ordinal, monotonic_ns=receiver_start + offset + 2_000_000,
                                           payload_hex=wire_payload(route, ordinal, midi).hex()))
        source['recorder'].update(status='ok', started_ns=source_start - 1_000_000, ended_ns=source['events'][-1]['completed_ns'])
        receiver['recorder'].update(status='ok', started_ns=receiver_start - 1_000_000,
                                    ended_ns=receiver_start - 1_000_000 + receiver['config']['window_ns'])
        if calibrate:
            receiver['clock_exchanges'] = [
                [[9_000_000_000, 1_000_000, 1_000_000, 9_002_000_000]],
                [[80_000_000_000, 71_001_000_000, 71_001_000_000, 80_002_000_000]],
            ]
        return source, receiver

    return [make(attempt) for attempt in range(1, attempts + 1)]


def test_osc_receiver_retains_delivery_evidence_without_copying_private_payloads(tmp_path, monkeypatch):
    from scripts import capture_rtp_measurements as capture

    addresses = Queue()
    original_udp_input = capture.udp_input

    def ephemeral_input(cleanup, _):
        sock, overflow_option = original_udp_input(cleanup, ('127.0.0.1', 0))
        addresses.put(sock.getsockname())
        return sock, overflow_option

    # Keep the actual socket and CLI recorder, with a short fixture for the test window.
    monkeypatch.setattr(capture, 'udp_input', ephemeral_input)
    monkeypatch.setattr(capture, 'workload', lambda _: [(0, b'\x90\x3c\x50')])
    capture.register(tmp_path, REVISION, 'osc', 1)
    allowed = b'/avatar/parameters/40\0\0\0,i\0\0\0\0\0\x01'
    with ThreadPoolExecutor(max_workers=1) as executor:
        result = executor.submit(capture.main, ['receive', '--directory', str(tmp_path), '--route', 'osc',
                                                '--attempt', '1', '--bind', '127.0.0.1:8000', '--seconds', '.25'])
        address = addresses.get(timeout=3)
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender:
            sender.sendto(allowed, address)
            sender.sendto(b'/private-device-name/credentials', address)
        assert result.result(timeout=3) == 0
    output = (tmp_path / 'osc-1-receive.json').read_text(encoding='utf-8')
    assert [row['payload_hex'] for row in json.loads(output)['events']] == [allowed.hex(), None]
    assert '127.0.0.1' not in output
    assert b'/private-device-name/credentials'.hex() not in output


def test_midi_gate_accepts_alternate_release_encoding_and_correctly_qualifies_timing():
    from lib.rtp_measurements import assess

    source, receiver = versioned_attempt('midi', 1, calibrate=True)[0]
    receiver['events'][2]['payload_hex'] = '903c00'
    receiver['events'][66]['payload_hex'] = '803c21'
    report, series = assess(REVISION, 'midi', 1, source, receiver)
    assert report['exact_ordered_match'] is True
    assert report['received'] == 128
    assert report['latency_ms']['median'] == 2.0
    assert report['clock_uncertainty_ms'] == 1.0
    assert report['stages']['pi_egress'] == 'unknown'
    assert report['stages']['receiving_client']['packet_count'] is None
    assert series is not None


@pytest.mark.parametrize('defect', ['missing', 'duplicate', 'reordered', 'extra', 'wrong-channel',
                                  'wrong-controller', 'wrong-velocity'])
def test_valid_midi_delivery_defects_remain_in_gate_and_cannot_supply_latencies(defect):
    from lib.rtp_measurements import assess

    source, receiver = versioned_attempt('midi', 1, calibrate=True)[0]
    rows = receiver['events']
    if defect == 'missing':
        del rows[4]
    elif defect == 'duplicate':
        rows.insert(4, rows[3].copy())
    elif defect == 'reordered':
        rows[1]['payload_hex'], rows[2]['payload_hex'] = rows[2]['payload_hex'], rows[1]['payload_hex']
    elif defect == 'extra':
        rows.insert(4, dict(rows[3], payload_hex='b0017f'))
    elif defect == 'wrong-channel':
        rows[0]['payload_hex'] = 'b1407f'
    elif defect == 'wrong-controller':
        rows[0]['payload_hex'] = 'b0417f'
    else:
        rows[1]['payload_hex'] = '903c51'
    for ordinal, row in enumerate(rows):
        row['ordinal'] = ordinal

    report, series = assess(REVISION, 'midi', 1, source, receiver)
    assert report['instrument_failures'] == []
    assert report['exact_ordered_match'] is False
    assert 'latency_ms' not in report
    assert series is None


def test_recorder_overrun_is_instrument_failure_even_when_captured_events_match():
    from lib.rtp_measurements import assess

    source, receiver = versioned_attempt('midi', 1, calibrate=True)[0]
    receiver['recorder']['status'] = 'overrun'
    report, series = assess(REVISION, 'midi', 1, source, receiver)
    assert report['instrument_failures'] == ['receiver_overrun']
    assert report['exact_ordered_match'] is None
    assert series is None


def test_no_clock_evidence_keeps_delivery_and_omits_latency_statistics():
    from lib.rtp_measurements import assess

    source, receiver = versioned_attempt('midi', 1)[0]
    report, series = assess(REVISION, 'midi', 1, source, receiver, {
        'pi_egress': {'packet_sequences': [65535, 0, 0], 'midi_events_hex': ['b0407f']},
        'local_handoff': {'event_count': 128},
    })
    assert report['exact_ordered_match'] is True
    assert report['stages']['pc_ingress'] == 'unknown'
    assert report['stages']['pi_egress']['packet_count'] == 3
    assert report['stages']['pi_egress']['unique_packet_sequences'] == 2
    assert report['stages']['pi_egress']['event_count'] == 1
    assert report['stages']['local_handoff']['event_count'] == 128
    assert report['stages']['local_handoff']['packet_count'] is None
    assert 'latency_ms' not in report
    assert series is None


def test_inconsistent_clock_does_not_invalidate_exact_delivery():
    from lib.rtp_measurements import assess

    source, receiver = versioned_attempt('midi', 1, calibrate=True)[0]
    for event in source['events']:
        event['monotonic_ns'] += 5_000_000
        event['completed_ns'] += 5_000_000
    source['recorder']['ended_ns'] += 5_000_000

    report, series = assess(REVISION, 'midi', 1, source, receiver)
    assert report['exact_ordered_match'] is True
    assert report['timing_status'] == 'inconsistent_clock'
    assert 'latency_ms' not in report
    assert series is None


def test_receiver_retention_limit_cannot_hide_extra_deliveries():
    from lib.rtp_measurements import assess

    source, receiver = versioned_attempt('midi', 1)[0]
    events = receiver['events']
    events.extend(dict(events[-1], ordinal=i) for i in range(len(events), 512))
    receiver['recorder']['discarded_events'] = 5

    report, series = assess(REVISION, 'midi', 1, source, receiver)
    assert report['instrument_failures'] == []
    assert report['received'] == 517
    assert report['discarded_events'] == 5
    assert report['exact_ordered_match'] is False
    assert series is None


def test_midi_and_osc_gate_require_three_valid_attempts_and_never_erase_a_failed_delivery():
    from lib.rtp_measurements import gates

    def run(route, attempt, outcome=True):
        return {'route': route, 'attempt': attempt, 'exact_ordered_match': outcome,
                'instrument_failures': ['receiver_missing'] if outcome is None else []}

    midi = [run('midi', attempt) for attempt in range(1, 4)]
    raw = [run('udp', attempt) for attempt in range(1, 6)]
    assert gates(midi + raw)['osc']['status'] == 'pending'
    osc = [run('osc', attempt, outcome) for attempt, outcome in enumerate([None, True, True, True], 1)]
    assert gates(midi + osc + raw)['osc']['status'] == 'pass'
    assert gates(midi + osc + [run('osc', 5, False)] + raw)['osc']['status'] == 'failed'
    too_many = [run('osc', attempt, outcome) for attempt, outcome in enumerate([None, None, None, True, True, True], 1)]
    assert gates(midi + too_many)['osc']['status'] == 'protocol_error'
