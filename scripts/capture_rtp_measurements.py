#!/usr/bin/env python3
"""Acquire registered synthetic OSCMidi, decoded MIDI and direct UDP trials."""
import argparse
import json
import math
import os
import secrets
import socket
import struct
import sys
import tempfile
from contextlib import ExitStack
from pathlib import Path
from threading import Event
from time import monotonic_ns, sleep

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from lib.rtp_measurements import (ROUTES, attempt_marker, ledger_header, make_record, public_payload,
                                  read_ledger, record_path, validate_key, wire_payload, workload)


SECOND = 1_000_000_000
CLOCK_SAMPLE = struct.Struct('!4s12sQQ')
CLOCK_MAGIC = b'PLV2'
CAPTURE_ERRORS = (ImportError, OSError, RuntimeError, ValueError)


def publish(path, record):
    """Publish a complete file exclusively, without hiding an earlier attempt."""
    with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent, delete=False) as handle:
        temporary = Path(handle.name)
        try:
            json.dump(record, handle, separators=(',', ':'), allow_nan=False)
            handle.write('\n')
            handle.close()
            os.link(temporary, path)
        finally:
            handle.close()
            temporary.unlink()


def register(directory, revision, route, attempt):
    validate_key(revision, route, attempt)
    directory.mkdir(parents=True, exist_ok=True)
    ledger = directory / 'ledger.json'
    try:
        publish(ledger, ledger_header(revision))
    except FileExistsError:
        if read_ledger(ledger)['record_revision'] != revision:
            raise ValueError('Use a separate attempt directory for each tested revision') from None
    attempt_marker(directory, route, attempt).touch(exist_ok=False)


def endpoint(value):
    try:
        address, port = value.rsplit(':', 1)
        socket.inet_pton(socket.AF_INET, address)
        port = int(port)
        if not 1 <= port <= 65535:
            raise ValueError
    except (OSError, ValueError):
        raise argparse.ArgumentTypeError('Expected an IPv4 address and port') from None
    return address, port


def clock_service(bind):
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.bind(bind)
        sock.settimeout(.25)
        print('READY', flush=True)
        while True:
            try:
                request, peer = sock.recvfrom(CLOCK_SAMPLE.size + 1)
            except TimeoutError:
                continue
            received_ns = monotonic_ns()
            if len(request) != CLOCK_SAMPLE.size:
                continue
            magic, nonce, first, second = CLOCK_SAMPLE.unpack(request)
            if magic == CLOCK_MAGIC and first == second == 0:
                sock.sendto(CLOCK_SAMPLE.pack(CLOCK_MAGIC, nonce, received_ns, monotonic_ns()), peer)


def clock_samples(target):
    samples = []
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(target)
            sock.settimeout(.05)
            for _ in range(35):
                nonce = secrets.token_bytes(12)
                request = CLOCK_SAMPLE.pack(CLOCK_MAGIC, nonce, 0, 0)
                pc_send = monotonic_ns()
                sock.send(request)
                try:
                    reply = sock.recv(CLOCK_SAMPLE.size + 1)
                except TimeoutError:
                    continue
                pc_receive = monotonic_ns()
                if len(reply) == CLOCK_SAMPLE.size:
                    magic, response_nonce, src_recv, src_send = CLOCK_SAMPLE.unpack(reply)
                    if (magic == CLOCK_MAGIC and response_nonce == nonce and
                            0 < src_recv <= src_send and src_send - src_recv <= pc_receive - pc_send):
                        samples.append([pc_send, src_recv, src_send, pc_receive])
    except OSError:
        pass  # Clock loss limits timing only. The delivery recorder runs independently.
    return samples


def send(args, record, fixture):
    recorder = record['recorder']
    with ExitStack() as cleanup:
        if args.cpu is not None:
            if not hasattr(os, 'sched_setaffinity'):
                raise ValueError('CPU affinity is unavailable on this host')
            os.sched_setaffinity(0, {args.cpu})
            record['config']['cpu'] = args.cpu
        if args.route == 'udp':
            sock = cleanup.enter_context(socket.socket(socket.AF_INET, socket.SOCK_DGRAM))
            packets = [wire_payload('udp', index, midi) for index, (_, midi) in enumerate(fixture)]
            sock.connect(args.target)
            transmit = sock.send
        else:
            import mido

            if mido.get_output_names().count(args.midi_port) != 1:
                raise ValueError('Select one exact virtual ALSA destination')
            output = cleanup.enter_context(mido.open_output(args.midi_port))
            packets = [mido.Message.from_bytes(midi) for _, midi in fixture]
            transmit = output.send

        recorder['status'] = 'send_failed'
        start = recorder['started_ns'] = monotonic_ns()
        for ordinal, ((offset, midi), packet) in enumerate(zip(fixture, packets)):
            delay = start + offset - monotonic_ns()
            if delay > 0:
                sleep(delay / SECOND)
            before_ns = monotonic_ns()
            transmit(packet)
            completed_ns = monotonic_ns()
            record['events'].append(dict(ordinal=ordinal, monotonic_ns=before_ns,
                                         completed_ns=completed_ns, payload_hex=midi.hex()))
    recorder['status'] = 'ok'


def udp_input(cleanup, address):
    sock = cleanup.enter_context(socket.socket(socket.AF_INET, socket.SOCK_DGRAM))
    if sys.platform == 'win32':
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1024 * 1024)
    # Linux can attach a cumulative count of socket queue drops to datagrams.
    overflow_option = getattr(socket, 'SO_RXQ_OVFL', 40) if sys.platform.startswith('linux') else None
    if overflow_option is not None:
        try:
            sock.setsockopt(socket.SOL_SOCKET, overflow_option, 1)
        except OSError:
            overflow_option = None
    sock.bind(address)
    return sock, overflow_option


def receive(args, record, fixture):
    recorder = record['recorder']
    window_ns = int(args.seconds * SECOND)
    record['config']['window_ns'] = window_ns
    before_clock = clock_samples(args.clock) if args.clock else None
    stopped = Event()
    limit = 4 * len(fixture)
    deadline = None

    def store(payload, timestamp):
        if stopped.is_set() or deadline is None or not recorder['started_ns'] <= timestamp <= deadline:
            return
        rows = record['events']
        if len(rows) == limit:
            recorder['discarded_events'] += 1
            return
        rows.append(dict(ordinal=len(rows), monotonic_ns=timestamp,
                         payload_hex=public_payload(args.route, payload)))

    with ExitStack() as cleanup:
        if args.route == 'midi':
            import rtmidi

            def callback(event, _):
                timestamp = monotonic_ns()
                store(bytes(event[0]), timestamp)

            def failed(_, message, __):
                overrun = any(word in str(message).lower() for word in ('overrun', 'overflow', 'queue limit'))
                recorder['status'] = 'overrun' if overrun else 'read_failed'
                stopped.set()

            midi = rtmidi.MidiIn()
            cleanup.callback(midi.close_port)
            ports = midi.get_ports()
            if ports.count(args.midi_port) != 1:
                raise ValueError('Select one exact decoded MIDI input')
            midi.ignore_types(sysex=False, timing=False, active_sense=False)
            midi.set_callback(callback)
            midi.open_port(ports.index(args.midi_port), 'PLV RTP measurement')
            midi.set_error_callback(failed)
        else:
            sock, overflow_option = udp_input(cleanup, args.bind)

        recorder['status'] = 'read_failed'
        recorder['started_ns'] = monotonic_ns()
        deadline = recorder['started_ns'] + window_ns
        print('READY', flush=True)
        while not stopped.is_set():
            remaining = (deadline - monotonic_ns()) / SECOND
            if remaining <= 0:
                break
            if args.route == 'midi':
                stopped.wait(min(remaining, .25))
                continue
            sock.settimeout(min(remaining, .25))
            try:
                if overflow_option is None:
                    payload, _ = sock.recvfrom(65536)
                else:
                    payload, ancillary, _, _ = sock.recvmsg(65536, socket.CMSG_SPACE(4))
                timestamp = monotonic_ns()
            except TimeoutError:
                continue
            if overflow_option is not None and any(
                level == socket.SOL_SOCKET and kind == overflow_option and struct.unpack('=I', data)[0]
                for level, kind, data in ancillary
            ):
                recorder['status'] = 'overrun'
                stopped.set()
            store(payload, timestamp)
        recorder['ended_ns'] = monotonic_ns()

    if not stopped.is_set():
        recorder['status'] = 'ok'
    if args.clock and recorder['status'] == 'ok':
        record['clock_exchanges'] = [before_clock, clock_samples(args.clock)]


def capture(args, fixture):
    revision = read_ledger(args.directory / 'ledger.json')['record_revision']
    validate_key(revision, args.route, args.attempt)
    marker = attempt_marker(args.directory, args.route, args.attempt)
    if not marker.is_file() or marker.stat().st_size:
        raise ValueError('Register this attempt before opening either recorder')
    path = record_path(args.directory, args.route, args.attempt, args.command)
    reservation = path.with_suffix('.running')
    reservation.touch(exist_ok=False)
    try:
        if path.exists():
            raise FileExistsError('This attempt already has a recorder result')
        record = make_record(args.command, revision, args.route, args.attempt)
        if args.command == 'receive':
            record['config']['window_ns'] = int(args.seconds * SECOND)
        recorder = record['recorder']
        try:
            (send if args.command == 'send' else receive)(args, record, fixture)
        except KeyboardInterrupt:
            recorder['status'] = 'interrupted'
        except CAPTURE_ERRORS:
            pass  # Persist the bounded status, including a partial stream, instead of private backend details.
        finally:
            if recorder['started_ns'] is not None and recorder['ended_ns'] is None:
                recorder['ended_ns'] = monotonic_ns()
            publish(path, record)
    finally:
        reservation.unlink()
    print(f"{args.command} {args.route}-{args.attempt}: {recorder['status']} ({len(record['events'])} events)")
    return int(recorder['status'] != 'ok')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    for command in ('register', 'send', 'receive'):
        operation = commands.add_parser(command)
        operation.add_argument('--directory', type=Path, required=True)
        operation.add_argument('--route', choices=ROUTES, required=True)
        operation.add_argument('--attempt', type=int, required=True)
    commands.choices['register'].add_argument('--revision', required=True)

    sender = commands.choices['send']
    source = sender.add_mutually_exclusive_group(required=True)
    source.add_argument('--target', type=endpoint)
    source.add_argument('--midi-port')
    sender.add_argument('--cpu', type=int)

    receiver = commands.choices['receive']
    destination = receiver.add_mutually_exclusive_group(required=True)
    destination.add_argument('--bind', type=endpoint)
    destination.add_argument('--midi-port')
    receiver.add_argument('--clock', type=endpoint)
    receiver.add_argument('--seconds', type=float)

    clock = commands.add_parser('clock')
    clock.add_argument('--bind', type=endpoint, required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == 'register':
            register(args.directory, args.revision, args.route, args.attempt)
            return 0
        if args.command == 'clock':
            clock_service(args.bind)
            return 0

        fixture = workload(args.route)
        if args.command == 'send':
            if (args.route == 'udp') != (args.target is not None):
                parser.error('Use --target for UDP and --midi-port for production OSC or MIDI')
            if args.cpu is not None and args.cpu < 0:
                parser.error('--cpu must be a nonnegative Linux CPU index')
        else:
            if (args.route == 'midi') != (args.midi_port is not None):
                parser.error('Use --midi-port for decoded MIDI and --bind for OSC or UDP')
            if args.seconds is None:
                args.seconds = 15 if args.route == 'midi' else 70
            if not math.isfinite(args.seconds) or not fixture[-1][0] / SECOND < args.seconds <= 3600:
                parser.error('--seconds must exceed the fixture duration and be at most one hour')
        return capture(args, fixture)
    except KeyboardInterrupt:
        return 130
    except FileExistsError:
        parser.exit(1, 'The registration or recorder result already exists.\n')
    except CAPTURE_ERRORS:
        parser.exit(1, 'Unable to open the ledger, register the attempt or write the capture.\n')


if __name__ == '__main__':
    sys.exit(main())
