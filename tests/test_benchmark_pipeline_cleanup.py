"""Benchmark failures must release the hardware without requiring a real Pi."""

import importlib.util
import io
import json
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest


@pytest.fixture
def benchmark(monkeypatch):
    # Loading this executable sets argv for VisualizerApp; contain that side effect.
    monkeypatch.setattr(sys, 'argv', list(sys.argv))
    monkeypatch.setattr(sys, 'path', list(sys.path))
    monkeypatch.setitem(sys.modules, 'visualizer', SimpleNamespace(VisualizerApp=Mock()))
    source = Path(__file__).resolve().parents[1] / 'scripts/benchmark_pipeline.py'
    spec = importlib.util.spec_from_file_location('benchmark_cleanup_subject', source)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def configure_benchmark(module, monkeypatch, failure):
    events = []

    def fail(stage):
        if failure == stage:
            raise RuntimeError(stage)

    output = Mock()
    output.close.side_effect = lambda: (events.append('output.close'), fail('output.close'))
    queues = SimpleNamespace(activity=threading.Event(), set_forwarding_enabled=Mock())
    ports = SimpleNamespace(
        inport=Mock(), playport=Mock(), queues=queues,
        stop_midi_monitor=Mock(return_value=True), _safe_close_port=Mock(),
        _configure_input_backend_filters=Mock(), reset_runtime_diagnostics=Mock(),
        get_runtime_diagnostics=Mock(side_effect=lambda: (fail('diagnostics') or {'queues': {}})),
    )
    strip = Mock()
    strip.getPixels.return_value = []
    strip.getBrightness.return_value = 12
    app = SimpleNamespace(
        stop_event=threading.Event(), color_mode=SimpleNamespace(MidiEvent=Mock()),
        runtime_diagnostics=SimpleNamespace(snapshot=lambda: {'counters': {}}),
        ci=SimpleNamespace(
            midiports=ports, usersettings=SimpleNamespace(change_setting_value=Mock()),
            ledstrip=SimpleNamespace(strip=strip, keylist=[], keylist_sustained=[]),
            ledsettings=SimpleNamespace(), menu=SimpleNamespace(),
        ),
        run=Mock(side_effect=lambda: fail('run')),
        shutdown=Mock(side_effect=lambda: events.append('app.shutdown')),
    )
    probe = SimpleNamespace(snapshot=lambda: (fail('snapshot') or {'lossless': True}))
    worker = Mock()
    worker.is_alive.return_value = False
    worker.join.side_effect = lambda *args: events.append('worker.join')
    monkeypatch.setattr(module, 'VisualizerApp', lambda: app)
    monkeypatch.setattr(module, 'MidiPipelineProbe', lambda: probe)
    monkeypatch.setattr(module, 'open_midi_input', lambda *args, **kwargs: (fail('input') or Mock()))
    monkeypatch.setattr(module.mido, 'get_output_names', lambda: ['PLV-maintenance-benchmark'])
    monkeypatch.setattr(module.mido, 'open_output', lambda *args: (fail('output') or output))
    process = SimpleNamespace(cpu_percent=lambda: 17.0,
                              cpu_times=lambda: SimpleNamespace(user=1.5, system=.25),
                              memory_info=lambda: SimpleNamespace(rss=1024))
    monkeypatch.setattr(module.psutil, 'Process', lambda: process)
    monkeypatch.setattr(module.psutil, 'process_iter', lambda **kwargs: [])
    monkeypatch.setattr(module.psutil, 'cpu_percent', lambda: 23.0)
    monkeypatch.setattr(module.subprocess, 'check_output',
                        lambda args, **kwargs: 'baseline-commit\n' if 'rev-parse' in args else '')
    monkeypatch.setattr(module.threading, 'Thread', lambda **kwargs: worker)
    monkeypatch.setattr(module.os, 'sched_getaffinity', lambda pid: {0}, raising=False)
    def test_path(path):
        if path == '/proc/asound/seq/clients':
            return SimpleNamespace(read_text=lambda: (fail('proc') or 'clients'))
        return Path(path)

    monkeypatch.setattr(module, 'Path', test_path)
    monkeypatch.delenv('PLV_BENCHMARK_PROFILE', raising=False)
    monkeypatch.setenv('PLV_BENCHMARK_STALLS', '0')
    return app, output, worker, events


@pytest.mark.parametrize('failure', ['input', 'output', 'run', 'snapshot', 'proc', 'diagnostics', 'output.close'])
def test_benchmark_failure_always_shuts_down_app(benchmark, monkeypatch, failure):
    app, output, _worker, events = configure_benchmark(benchmark, monkeypatch, failure)

    with pytest.raises(RuntimeError, match=failure):
        benchmark.main()

    app.shutdown.assert_called_once()
    if failure in {'input', 'output'}:
        output.close.assert_not_called()
    else:
        output.close.assert_called_once()
        assert events.index('output.close') < events.index('app.shutdown')
        assert app.stop_event.is_set()
        assert app.ci.midiports.queues.activity.is_set()


def test_benchmark_success_shuts_down_before_reporting_black_frame(benchmark, monkeypatch, capsys):
    app, output, _worker, events = configure_benchmark(benchmark, monkeypatch, None)

    def pixels():
        assert events[-1] == 'app.shutdown'
        return []

    app.ci.ledstrip.strip.getPixels.side_effect = pixels
    benchmark.main()

    app.shutdown.assert_called_once()
    output.close.assert_called_once()
    assert '"black_buffer_after_shutdown": true' in capsys.readouterr().out


def test_monitor_timeout_does_not_reassign_live_ports(benchmark, monkeypatch):
    app, output, _worker, _events = configure_benchmark(benchmark, monkeypatch, None)
    app.ci.midiports.stop_midi_monitor.return_value = False

    with pytest.raises(RuntimeError, match='MIDI monitor did not stop'):
        benchmark.main()

    app.ci.midiports._safe_close_port.assert_not_called()
    output.close.assert_not_called()
    app.shutdown.assert_called_once()


def test_benchmark_does_not_persistently_disable_the_configured_rtp_peer(benchmark, monkeypatch):
    app, _output, _worker, _events = configure_benchmark(benchmark, monkeypatch, None)
    benchmark.main()
    app.ci.usersettings.change_setting_value.assert_not_called()


def test_benchmark_construction_does_not_start_network_discovery(benchmark, monkeypatch):
    app, _output, _worker, _events = configure_benchmark(benchmark, monkeypatch, None)
    discoveries = []
    monkeypatch.setattr(benchmark.MidiPorts, 'start_midi_monitor', lambda _ports: discoveries.append('network'))

    def construct():
        benchmark.MidiPorts.start_midi_monitor(object())
        return app

    monkeypatch.setattr(benchmark, 'VisualizerApp', construct)
    benchmark.main()
    assert discoveries == []
    benchmark.MidiPorts.start_midi_monitor(object())
    assert discoveries == ['network']


def test_renderer_failure_interrupts_real_source_worker_before_closing_output(benchmark, monkeypatch):
    real_thread = threading.Thread
    app, output, _worker, events = configure_benchmark(benchmark, monkeypatch, 'run')
    workers = []

    def make_worker(**kwargs):
        worker = real_thread(**kwargs)
        workers.append(worker)
        return worker

    monkeypatch.setattr(benchmark.threading, 'Thread', make_worker)

    with pytest.raises(RuntimeError, match='run'):
        benchmark.main()

    assert workers and not workers[0].is_alive()
    assert app.stop_event.is_set()
    output.send.assert_not_called()
    assert events == ['output.close', 'app.shutdown']


def test_profile_write_failure_still_closes_output_and_app(benchmark, monkeypatch):
    app, output, _worker, _events = configure_benchmark(benchmark, monkeypatch, None)
    profile = Mock()
    profile.dump_stats.side_effect = OSError('profile storage failed')
    monkeypatch.setitem(sys.modules, 'cProfile', SimpleNamespace(Profile=lambda: profile))
    monkeypatch.setenv('PLV_BENCHMARK_PROFILE', 'unused-profile-path')

    with pytest.raises(OSError, match='profile storage failed'):
        benchmark.main()

    output.close.assert_called_once()
    app.shutdown.assert_called_once()
    assert app.stop_event.is_set()


@pytest.mark.parametrize('profile,drop_last', [('chords', False), ('chords', True), ('idle', False)])
def test_external_source_schedule_and_actual_emission_hash_are_both_checked(
        benchmark, monkeypatch, capsys, profile, drop_last):
    import mido

    from lib.benchmark_workload import transmit
    from lib.midi_pipeline_probe import MidiPipelineProbe

    app, output, worker, _events = configure_benchmark(benchmark, monkeypatch, None)
    monkeypatch.setenv('PLV_BENCHMARK_CHORDS', '1')
    monkeypatch.setenv('PLV_BENCHMARK_WORKLOAD', profile)
    monkeypatch.setenv('PLV_BENCHMARK_DURATION', '1.125')
    monkeypatch.setattr(benchmark, 'SOURCE_CPUS', [0] if profile == 'idle' else [0, 1])
    daemon = SimpleNamespace(
        info={'name': 'rtpmidid'}, pid=77, is_running=lambda: True,
        cpu_times=lambda: SimpleNamespace(user=1.0, system=.5),
        memory_info=lambda: SimpleNamespace(rss=512),
    )
    monkeypatch.setattr(benchmark.psutil, 'process_iter', lambda **kwargs: [daemon])
    monkeypatch.setattr(benchmark, 'MidiPipelineProbe', MidiPipelineProbe)
    clock = [100.0]
    monkeypatch.setattr(benchmark.time, 'perf_counter', lambda: clock[0])

    def wait(seconds):
        clock[0] += seconds
        return False

    app.stop_event.wait = Mock(side_effect=wait)
    app.ci.ledstrip.strip.numPixels.return_value = 8
    app.ci.ledstrip.keylist_sustained = [0]
    processed = [0]
    app.runtime_diagnostics.reset = lambda: processed.__setitem__(0, 0)
    app.runtime_diagnostics.snapshot = lambda: {'counters': {'midi_events_processed_total': processed[0]}}
    callback = [None]

    def open_input(*args, **kwargs):
        callback[0] = kwargs['callback']
        return Mock()

    def process(message):
        processed[0] += 1
        app.color_mode.MidiEvent(message, None, None)
        app.ci.midiports.playport.send(message)
        if message.type == 'note_off':
            app.ci.ledstrip.keylist_sustained[0] = 1
        if message.type == 'control_change' and message.value == 0:
            app.ci.ledstrip.keylist_sustained[0] = 0

    app.ci.midiports.msg_callback = process
    output.send.side_effect = lambda message: callback[0](message)
    monkeypatch.setattr(benchmark, 'open_midi_input', open_input)

    class Source:
        def __init__(self, *args, **kwargs):
            assert profile != 'idle'
            self.stdin = io.StringIO()
            self.stdout = io.StringIO('READY\n')
            self.returncode = None
            self.result = None
            self.epoch = None

        def communicate(self, input=None, timeout=None):
            if self.epoch is None:
                self.epoch = float(input)
                clock[0] += timeout
                raise benchmark.subprocess.TimeoutExpired('benchmark_source', timeout)
            if self.result is None:
                config = json.loads(self.stdin.getvalue())
                assert config['cpu'] == 1
                now = [self.epoch]
                index = [0]

                def deliver(data):
                    index[0] += 1
                    if not (drop_last and index[0] == 26):
                        callback[0](mido.Message.from_bytes(data))

                result = transmit(benchmark.workload(**config['workload']), deliver, now[0],
                                  clock=lambda: now[0], sleep=lambda seconds: now.__setitem__(0, now[0] + seconds))
                self.result = json.dumps(result), ''
                self.returncode = 0
            return self.result

        def poll(self):
            return self.returncode

    monkeypatch.setattr(benchmark.subprocess, 'Popen', Source)
    monkeypatch.setattr(benchmark.select, 'select', lambda readers, *args: (readers, [], []))

    def make_worker(**kwargs):
        worker.start.side_effect = kwargs['target']
        return worker

    monkeypatch.setattr(benchmark.threading, 'Thread', make_worker)
    if drop_last:
        with pytest.raises(SystemExit, match='1'):
            benchmark.main()
    else:
        benchmark.main()
    report_line = next(line for line in capsys.readouterr().out.splitlines() if line.startswith('BENCHMARK_JSON='))
    report = json.loads(report_line.split('=', 1)[1])
    assert report['sent'] == (0 if profile == 'idle' else 26)
    assert report['received'] == (0 if profile == 'idle' else (25 if drop_last else 26))
    assert bool(report['errors']) == drop_last
    assert report['pipeline']['lossless'] is not drop_last
    assert report['revision'] == 'baseline-commit'
    assert report['workload']['profile'] == profile
    assert report['settings']['led_brightness'] == 12
    first, *_, last = report['samples']
    assert first['phase'] == 'start'
    assert last['phase'] == ('end' if profile == 'idle' else 'drain')
    assert first['interval_s'] is None
    assert last['monotonic_at_s'] >= first['monotonic_at_s']
    assert last['cpu_time_s'] == 1.75
    assert last['rss_bytes'] == 1024
    assert last['system_cpu_percent'] == 23
    assert last['rtpmidid'] == [{'pid': 77, 'cpu_time_s': 1.5, 'rss_bytes': 512}]
    phases = [sample['phase'] for sample in report['samples']]
    if profile == 'idle':
        assert report['source'] == {}
        assert output.send.call_count == 4  # Warm-up only.
        assert phases == ['start', 'workload', 'end']
        assert last['elapsed_s'] == 1.125
    else:
        assert phases == ['start', 'workload', 'end', 'drain']
        assert report['samples'][1]['interval_s'] == 1.0
    app.shutdown.assert_called_once()


def test_sample_exposes_fresh_queue_depth_and_age_and_independent_frame_counts(benchmark, monkeypatch):
    port_diagnostics = {
        'enabled': True,
        'queues': {'live_forward': {'current_depth': 4, 'current_oldest_age_ms': 8.5}},
        'counters': {'led_frame_submissions': 12, 'hardware_frames': 9, 'strip_show_calls': 20},
    }
    reads = []

    def get_runtime_diagnostics():
        reads.append(True)
        return port_diagnostics

    ports = SimpleNamespace(get_runtime_diagnostics=get_runtime_diagnostics)
    process = SimpleNamespace(cpu_percent=lambda: 37, cpu_times=lambda: SimpleNamespace(user=.5, system=.25),
                              os_pid=42, memory_info=lambda: SimpleNamespace(rss=4096))
    daemon = SimpleNamespace(is_running=lambda: True, cpu_times=lambda: SimpleNamespace(user=1.0, system=.5),
                            memory_info=lambda: SimpleNamespace(rss=512), pid=77)
    monkeypatch.setattr(benchmark.time, 'perf_counter', lambda: 102.5)

    sample = benchmark.collect_sample(ports, process, [daemon], start=100., previous=101.,
                                      received=26, phase='workload')

    assert reads == [True]
    assert sample['monotonic_at_s'] == 102.5
    assert sample['elapsed_s'] == 2.5
    assert sample['interval_s'] == 1.5
    assert sample['received'] == 26
    assert sample['cpu_time_s'] == .75
    assert sample['cpu_percent'] == 37
    assert sample['rss_bytes'] == 4096
    assert sample['queues']['live_forward'] == {'depth': 4, 'oldest_age_ms': 8.5}
    assert sample['led_frame_submissions'] == 12
    assert sample['led_transfers_completed'] == 9
    assert sample['rtpmidid'] == [{'pid': 77, 'cpu_time_s': 1.5, 'rss_bytes': 512}]

    port_diagnostics['queues']['live_forward'] = {'current_depth': 5, 'current_oldest_age_ms': 9}
    daemon.is_running = lambda: False
    next_sample = benchmark.collect_sample(ports, process, [daemon], start=100., previous=102.5,
                                           received=26, phase='end')
    assert reads == [True, True]
    assert sample['queues']['live_forward'] == {'depth': 4, 'oldest_age_ms': 8.5}
    assert next_sample['queues']['live_forward'] == {'depth': 5, 'oldest_age_ms': 9}
    assert next_sample['rtpmidid'] == [{'pid': 77, 'cpu_time_s': None, 'rss_bytes': None}]
