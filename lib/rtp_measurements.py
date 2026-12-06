"""Versioned acquisition contracts for the offline RTP delivery tools."""
import hashlib
import json
import random
import re
import struct
from itertools import pairwise

from lib.midi_latency_analysis import calibration_anchor, describe


VERSION = 2
ROUTES = ('osc', 'midi', 'udp')
PRODUCTION_ROUTES = ('osc', 'midi')
STATUSES = ('ok', 'open_failed', 'read_failed', 'send_failed', 'interrupted', 'overrun')
STAGES = ('local_handoff', 'pi_egress', 'pc_ingress', 'receiving_client')
WORKLOAD_IDS = {'osc': 'osc-notes-1947-v1', 'udp': 'osc-notes-1947-v1', 'midi': 'midi-pedal-sweep-v1'}
MARKER_PATTERN = re.compile(r'(osc|midi|udp)-([1-9][0-9]{0,5})\.registered')


def osc_string(value):
    encoded = value.encode() + b'\0'
    return encoded + b'\0' * (-len(encoded) % 4)


def osc_packet(note, pressed):
    return osc_string('/avatar/parameters/' + str(note - 20)) + osc_string(',i') + struct.pack('!i', pressed)


OSC_PAYLOADS = {osc_packet(note, pressed): (note, pressed)
                for note in range(128) for pressed in (0, 1)}


def workload(route):
    """Return pairs of (deadline offset in ns, original synthetic MIDI bytes)."""
    if route == 'midi':
        frames = []
        for release_status in (0x80, 0x90):
            for channel in range(16):
                note = 60 + channel
                frames.extend((
                    bytes((0xB0 | channel, 64, 127)),
                    bytes((0x90 | channel, note, 80)),
                    bytes((release_status | channel, note, 0)),
                    bytes((0xB0 | channel, 64, 0)),
                ))
        return [(index * 20_000_000, frame) for index, frame in enumerate(frames)]
    if route not in ('osc', 'udp'):
        raise ValueError('Unknown capture route')
    rng = random.Random(1947)
    frames = []
    for group in range(2500):
        notes = rng.sample(range(48, 84), 6 if group % 20 == 0 else 1)
        deadline = group * 20_000_000
        frames.extend((deadline, bytes((0x90, note, 80))) for note in notes)
        frames.extend((deadline + 5_000_000, bytes((0x80, note, 0))) for note in notes)
    return frames


def wire_payload(route, ordinal, midi):
    if route == 'midi':
        return midi
    pressed = int(midi[0] == 0x90 and midi[2] != 0)
    if route == 'osc':
        return osc_packet(midi[1], pressed)
    return struct.pack('!IBBB', ordinal, 0x90, midi[1], pressed)


def identity(route, payload):
    """Decode only the admitted synthetic shapes, including received anomalies."""
    if route == 'osc':
        return OSC_PAYLOADS.get(payload)
    if route == 'udp':
        if len(payload) == 7 and payload[4] == 0x90 and payload[5] < 128 and payload[6] in (0, 1):
            return struct.unpack('!IBBB', payload)
        return None
    if len(payload) != 3 or max(payload[1:]) >= 128:
        return None
    status, argument, value = payload
    kind, channel = status >> 4, status & 15
    if kind == 0xB:
        return ('control', channel, argument, value)
    if kind == 8 or kind == 9 and value == 0:
        return ('release', channel, argument)
    if kind == 9:
        return ('press', channel, argument, value)
    return None


def public_payload(route, payload):
    """Retain permitted bytes and mark other arrivals without copying their content."""
    return payload.hex() if identity(route, payload) is not None else None


def validate_key(revision, route, attempt):
    if (not isinstance(revision, str) or re.fullmatch(r'[0-9a-f]{40}', revision) is None
            or route not in ROUTES or type(attempt) is not int or not 1 <= attempt <= 999999):
        raise ValueError('Use a full lowercase Git revision, known route and numeric attempt ID')


def make_record(role, revision, route, attempt):
    validate_key(revision, route, attempt)
    return {
        'kind': 'rtp_capture_stream', 'schema_version': VERSION, 'record_revision': revision,
        'route': route, 'attempt': attempt, 'role': role, 'workload': WORKLOAD_IDS[route],
        'config': {},
        'recorder': {'status': 'open_failed', 'started_ns': None, 'ended_ns': None, 'discarded_events': 0},
        'events': [],
        'clock_exchanges': None,
    }


def record_path(directory, route, attempt, role):
    return directory / f'{route}-{attempt}-{role}.json'


def read_record(path):
    with path.open('rb') as handle:
        raw = handle.read(16 * 1024 * 1024 + 1)
    if len(raw) > 16 * 1024 * 1024:
        raise ValueError('Capture record exceeds supported size')
    return json.loads(raw)


def ledger_header(revision):
    validate_key(revision, 'osc', 1)
    return {'kind': 'rtp_capture_ledger', 'schema_version': VERSION, 'record_revision': revision}


def read_ledger(path):
    header = read_record(path)
    if (not isinstance(header, dict) or header != ledger_header(header.get('record_revision'))
            or type(header['schema_version']) is not int):
        raise ValueError('Unsupported capture ledger')
    return header


def attempt_marker(directory, route, attempt):
    return directory / f'{route}-{attempt}.registered'


def registered_attempts(path):
    header = read_ledger(path)
    directory = path.parent
    attempts = set()
    for entry in directory.glob('*.registered'):
        match = MARKER_PATTERN.fullmatch(entry.name)
        if not match or not entry.is_file() or entry.stat().st_size:
            raise ValueError('Invalid registration marker')
        route, attempt = match.groups()
        attempts.add((route, int(attempt)))
    for entry in directory.glob('*.json'):
        match = re.fullmatch(r'(osc|midi|udp)-([1-9][0-9]{0,5})-(send|receive|observations)\.json', entry.name)
        if match and (match[1], int(match[2])) not in attempts:
            raise ValueError('Capture file exists without a registration marker')
    return header, sorted(attempts, key=lambda pair: (pair[1], ROUTES.index(pair[0])))


def _integer(value):
    return type(value) is int and 0 <= value < 2**63


def _stream_data(record, role, revision, route, attempt, fixture):
    template = make_record(role, revision, route, attempt)
    if set(record) != set(template) or any(
        record[key] != template[key] for key in
        ('kind', 'schema_version', 'record_revision', 'route', 'attempt', 'role', 'workload')
    ) or type(record['attempt']) is not int or type(record['schema_version']) is not int:
        raise ValueError('Unexpected capture header')
    config = record['config']
    if role == 'send':
        if set(config) - {'cpu'} or ('cpu' in config and not _integer(config['cpu'])):
            raise ValueError('Invalid source configuration')
    elif set(config) != {'window_ns'} or not _integer(config['window_ns']):
        raise ValueError('Invalid receiver configuration')
    status = record['recorder']
    if set(status) != set(template['recorder']) or status['status'] not in STATUSES:
        raise ValueError('Invalid recorder status')
    rows = record['events']
    if not isinstance(rows, list) or len(rows) > 4 * len(fixture):
        raise ValueError('Invalid number of recorder rows')
    discarded = status['discarded_events']
    if not _integer(discarded) or (discarded and (role != 'receive' or len(rows) != 4 * len(fixture))):
        raise ValueError('Invalid discarded event count')
    start, end = status['started_ns'], status['ended_ns']
    if (rows or status['status'] == 'ok') and (not _integer(start) or not _integer(end) or end < start):
        raise ValueError('Invalid recorder window')
    if role == 'receive' and status['status'] == 'ok' and (
        config['window_ns'] <= fixture[-1][0] or end - start < config['window_ns']
    ):
        raise ValueError('Incomplete receiver window')
    if role == 'send' and status['status'] == 'ok' and len(rows) != len(fixture):
        raise ValueError('Incomplete source workload')
    if role == 'send' and record['clock_exchanges'] is not None:
        raise ValueError('Only the receiver records clock exchanges')
    previous_ns = start
    payloads, times = [], []
    for ordinal, row in enumerate(rows):
        expected_keys = {'ordinal', 'monotonic_ns', 'payload_hex'}
        if role == 'send':
            expected_keys.add('completed_ns')
        if set(row) != expected_keys or not _integer(row['ordinal']) or row['ordinal'] != ordinal:
            raise ValueError('Invalid capture ordinal')
        at = row['monotonic_ns']
        completed = row.get('completed_ns', at)
        if not (_integer(at) and _integer(completed) and previous_ns <= at <= completed <= end):
            raise ValueError('Invalid capture timestamp')
        previous_ns = completed
        payload = row['payload_hex']
        if payload is not None:
            decoded = bytes.fromhex(payload)
            if identity('midi' if role == 'send' else route, decoded) is None or payload != decoded.hex():
                raise ValueError('Unexpected capture byte shape')
        else:
            decoded = None
        if role == 'send' and (ordinal >= len(fixture) or decoded != fixture[ordinal][1]):
            raise ValueError('Source file differs from fixture')
        payloads.append(decoded)
        times.append(at)
    return payloads, times


def _sequence_hash(values):
    return hashlib.sha256(json.dumps(values, separators=(',', ':')).encode()).hexdigest()


def _stage_report(observation):
    if not isinstance(observation, dict) or set(observation) - {'packet_sequences', 'midi_events_hex', 'event_count'}:
        raise ValueError('Unknown diagnostic observation')
    sequences = observation.get('packet_sequences')
    frames = observation.get('midi_events_hex')
    count = observation.get('event_count')
    result = {'packet_count': None, 'event_count': None}
    if sequences is not None:
        if not isinstance(sequences, list) or any(type(seq) is not int or not 0 <= seq <= 65535 for seq in sequences):
            raise ValueError('Invalid diagnostic RTP sequence')
        result.update(packet_count=len(sequences), unique_packet_sequences=len(set(sequences)),
                      packet_sequence_hash=_sequence_hash(sequences))
    if frames is not None:
        if not isinstance(frames, list):
            raise ValueError('Invalid diagnostic MIDI stream')
        values = [identity('midi', bytes.fromhex(frame)) for frame in frames]
        if None in values:
            raise ValueError('Unsupported diagnostic MIDI event')
        result.update(event_count=len(values), event_identity_hash=_sequence_hash(values))
    if count is not None:
        if not _integer(count) or (frames is not None and count != len(frames)):
            raise ValueError('Inconsistent diagnostic event count')
        result['event_count'] = count
    return result if any(value is not None for value in result.values()) else 'unknown'


def _anchors(exchanges):
    if (not isinstance(exchanges, list) or len(exchanges) != 2 or any(
        not isinstance(group, list) or not 1 <= len(group) <= 35 or any(
            not isinstance(sample, list) or len(sample) != 4 or
            not all(map(_integer, sample)) or
            not sample[3] - sample[0] >= sample[2] - sample[1] >= 0
            for sample in group
        ) for group in exchanges
    )):
        raise ValueError('Invalid clock evidence')
    before, after = map(calibration_anchor, exchanges)
    if before['pc_ns'] >= after['pc_ns']:
        raise ValueError('Clock exchange anchors out of order')
    return before, after


def _timing(report, source_times, arrival_times, receiver, anchors):
    before, after = anchors
    window = receiver['recorder']
    if not (before['pc_ns'] <= window['started_ns'] <= window['ended_ns'] <= after['pc_ns']):
        report['timing_status'] = 'unbracketed_window'
        return None
    span = after['pc_ns'] - before['pc_ns']
    slope = (after['offset_ns'] - before['offset_ns']) / span
    uncertainty = max(before['uncertainty_ns'], after['uncertainty_ns'])

    def offset(at):
        return before['offset_ns'] + (at - before['pc_ns']) * slope

    start = window['started_ns']
    end = window['ended_ns']
    if (source_times[0] + uncertainty < start + offset(start) or
            source_times[-1] - uncertainty > end + offset(end)):
        report['instrument_failures'].append('receiver_window_excludes_source')
        report['exact_ordered_match'] = None
        report['timing_status'] = 'instrument_failure'
        return None
    if not report['exact_ordered_match']:
        return None
    latency = [(arrival - source + offset(arrival)) / 1e6
               for source, arrival in zip(source_times, arrival_times)]
    if min(latency) < -uncertainty / 1e6:
        report['timing_status'] = 'inconsistent_clock'
        return None
    errors = [abs((arrived_b - arrived_a) * (1 + slope) - (source_b - source_a)) / 1e6
              for (source_a, source_b), (arrived_a, arrived_b) in
              zip(pairwise(source_times), pairwise(arrival_times))]
    report.update(timing_status='available', latency_valid=True, latency_ms=describe(latency),
                  absolute_interval_error_ms=describe(errors),
                  clock_uncertainty_ms=uncertainty / 1e6,
                  before_clock=before, after_clock=after)
    return {'label': report['label'], 'estimated_latency_ms': latency,
            'absolute_interval_error_ms': errors,
            'relative_seconds': [(t - source_times[0]) / 1e9 for t in source_times],
            'source_phase_4s_ms': [(t / 1e6) % 4000 for t in source_times]}


def assess(revision, route, attempt, source, receiver, observations=None):
    """Classify one registered attempt without repairing or aligning either stream."""
    validate_key(revision, route, attempt)
    fixture = workload(route)
    report = {
        'label': f'{route}-{attempt}', 'route': route, 'attempt': attempt,
        'instrument_failures': [], 'diagnostic_errors': [], 'exact_ordered_match': None,
        'latency_valid': False, 'timing_status': 'instrument_failure',
        'sent': None, 'received': None,
        'stages': dict.fromkeys(STAGES, 'unknown'),
    }
    if observations is not None:
        for stage in STAGES:
            if stage in observations:
                try:
                    report['stages'][stage] = _stage_report(observations[stage])
                except (TypeError, ValueError):
                    report['diagnostic_errors'].append(f'{stage}_corrupt')
    parsed = {}
    for role, name, record, count_key in (('send', 'sender', source, 'sent'),
                                         ('receive', 'receiver', receiver, 'received')):
        if isinstance(record, str) and record in ('missing', 'corrupt'):
            report['instrument_failures'].append(f'{name}_{record}')
            continue
        try:
            payloads, timestamps = _stream_data(record, role, revision, route, attempt, fixture)
        except (AttributeError, KeyError, TypeError, ValueError):
            report['instrument_failures'].append(f'{name}_corrupt')
            continue
        parsed[role] = payloads, timestamps
        report[count_key] = len(payloads) + record['recorder']['discarded_events']
        status = record['recorder']['status']
        if status != 'ok':
            report['instrument_failures'].append(f'{name}_{status}')
    if 'receive' in parsed:
        payload_bytes, _ = parsed['receive']
        observed = [identity(route, payload) if payload is not None else None for payload in payload_bytes]
        if route == 'udp':
            # The direct UDP recorder is separate from the production client output.
            report['udp_packets'] = report['received']
        else:
            report['stages']['receiving_client'] = {
                'packet_count': report['received'] if route == 'osc' else None,
                'event_count': sum(event is not None for event in observed),
                'event_identity_hash': _sequence_hash(observed),
            }
        report['discarded_events'] = receiver['recorder']['discarded_events']
        report['unexpected_payloads_omitted'] = observed.count(None)
        report['receive_identity_hash'] = _sequence_hash(observed)
    if report['instrument_failures']:
        return report, None
    payload_bytes, source_times = parsed['send']
    expected = [identity(route, wire_payload(route, i, payload)) for i, payload in enumerate(payload_bytes)]
    report['source_identity_hash'] = _sequence_hash(expected)
    exact = expected == observed
    report['exact_ordered_match'] = exact
    report['timing_status'] = 'missing_clock' if exact else 'delivery_failure'
    exchanges = receiver['clock_exchanges']
    if exchanges is None:
        return report, None
    try:
        anchors = _anchors(exchanges)
    except ValueError:
        if exact:
            report['timing_status'] = 'invalid_clock'
        return report, None
    return report, _timing(report, source_times, parsed['receive'][1], receiver, anchors)


def gates(runs):
    result = {}
    for route in PRODUCTION_ROUTES:
        relevant = [run for run in runs if run['route'] == route]
        valid = [run for run in relevant if not run['instrument_failures']]
        failed = [run['attempt'] for run in valid if run['exact_ordered_match'] is not True]
        instrument_failures = len(relevant) - len(valid)
        if len(relevant) > 5 or instrument_failures > 2:
            status = 'protocol_error'
        elif failed:
            status = 'failed'
        elif len(valid) < 3:
            status = 'pending'
        else:
            status = 'pass'
        result[route] = {'status': status, 'attempts': len(relevant), 'instrumentally_valid': len(valid),
                         'instrument_failures': instrument_failures, 'failed_attempts': failed}
    return result
