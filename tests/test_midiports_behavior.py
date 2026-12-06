#!/usr/bin/env python3

import unittest
from unittest.mock import patch

import mido
import pytest

from lib.midiports import MidiPorts


class DummySettings:
    def __init__(self, initial):
        self.values = dict(initial)

    def get_setting_value(self, name):
        return self.values.get(name)

    def change_setting_value(self, name, value):
        self.values[name] = value


class DummyPort:
    def close(self):
        pass

    def send(self, _msg):
        pass


def test_candidate_midi_ports_can_be_deferred_until_catalog_recovery(monkeypatch, tmp_path):
    marker = tmp_path / ".plv-update-validation.json"
    marker.touch()
    monkeypatch.chdir(tmp_path)
    calls = []
    monkeypatch.setattr("lib.midiports._get_cached_input_names", lambda: calls.append("scan"))
    monkeypatch.setattr(MidiPorts, "setup_ports", lambda self: calls.append("open"))
    monkeypatch.setattr(MidiPorts, "start_background_workers", lambda self: calls.append("workers"))

    ports = MidiPorts(DummySettings({}), defer_start=True)
    assert calls == []

    marker.unlink()
    calls.append("catalog recovered")
    ports.open_ports_and_start()
    assert calls == ["catalog recovered", "scan", "open", "workers"]


@pytest.fixture
def websocket_midiports(monkeypatch):
    monkeypatch.setenv("PLV_RUNTIME_DIAGNOSTICS", "1")
    with patch("lib.midiports._get_cached_input_names", return_value=[]), patch.object(
        MidiPorts, "setup_ports"
    ), patch.object(MidiPorts, "start_background_workers"):
        ports = MidiPorts(DummySettings({}))
    ports.queues.set_forwarding_enabled(True)
    return ports


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "midi_eventnote_on channel=15 note=127 velocity=127 time=0.25",
            mido.Message("note_on", channel=15, note=127, velocity=127, time=0.25),
        ),
        (
            "note_off channel=5 note=23 velocity=0",
            mido.Message("note_off", channel=5, note=23, velocity=0),
        ),
        (
            "note_on channel=2 note=54 velocity=0",
            mido.Message("note_on", channel=2, note=54, velocity=0),
        ),
        (
            "midi_event control_change channel=3 controller=64 value=127 time=1e-3 extra=ignored",
            mido.Message("control_change", channel=3, control=64, value=127, time=0.001),
        ),
        (
            "control_change controller=63 control=64 value=0",
            mido.Message("control_change", control=64, value=0),
        ),
    ],
)
def test_websocket_midi_preserves_supported_messages(websocket_midiports, text, expected):
    ports = websocket_midiports

    assert ports.add_websocket_midi_message(text) is True

    (rendered, received_at), = ports.websocket_midi_queue
    assert rendered == expected
    assert list(ports.live_forward_queue) == [(expected, received_at, "websocket")]


@pytest.mark.parametrize(
    "text",
    [
        None,
        b"note_on note=60",
        " ",
        "midi_eventunsupported_payload",
        "note_on channel=16 note=60 velocity=70",
        "note_on channel=private_payload note=60 velocity=70",
        "note_on note=128 velocity=70",
        "note_on note=-1 velocity=70",
        "note_on note=60 velocity=7.5",
        "note_on note=60 velocity=128",
        "note_off note=60 time=nan",
        "note_off note=60 time=inf",
        "note_off note=60 time=1e1000",
        "control_change controller=128 control=64 value=0",
        "control_change control=64 value=-1",
        "control_change control=64 value",
        "control_change control=64 value=0 note=broken",
        "note_on note=60 velocity=70 " + (" " * 4096),
    ],
)
def test_websocket_midi_rejects_malformed_input_before_any_queue(websocket_midiports, text):
    ports = websocket_midiports

    accepted = ports.add_websocket_midi_message(text)

    assert not ports.websocket_midi_queue
    assert not ports.live_forward_queue
    assert ports.last_activity == 0
    assert ports.runtime_diagnostics.snapshot()["counters"] == {"websocket_midi_rejected": 1}
    assert accepted is False


def test_websocket_midi_rejection_logs_only_static_reason(websocket_midiports, caplog):
    ports = websocket_midiports

    for raw_value in ("client_first_value", "client_second_value"):
        ports.add_websocket_midi_message(f"note_on note=60 velocity={raw_value}")

    assert ports.runtime_diagnostics.snapshot()["counters"] == {"websocket_midi_rejected": 2}
    assert [record.getMessage() for record in caplog.records] == [
        "Rejected WebSocket MIDI input (invalid field)",
    ]


class TestMidiPortsBehavior(unittest.TestCase):
    def test_missing_explicit_input_does_not_overwrite_requested_setting(self):
        settings = DummySettings({
            "input_port": "My Piano:Port 20:0",
            "play_port": "default",
        })

        with patch("lib.midiports._get_cached_input_names", return_value=[
            "USB AudioDevice:USB AudioDevice MIDI 1 16:0",
            "rtpmidid:OSCMidiRobin 128:3",
        ]), patch("lib.midiports._get_cached_output_names", return_value=[]), patch(
            "lib.midiports.open_midi_input", return_value=DummyPort()
        ) as open_input, patch("lib.midiports.mido.open_output", return_value=DummyPort()):
            midiports = MidiPorts(settings)

        self.assertEqual(settings.get_setting_value("input_port"), "My Piano:Port 20:0")
        self.assertIsNone(midiports.actual_input_port)
        open_input.assert_not_called()

    def test_blocked_requested_input_self_heals_to_real_device(self):
        settings = DummySettings({
            "input_port": "rtpmidid:Network Export 128:0",
            "play_port": "default",
        })

        with patch("lib.midiports._get_cached_input_names", return_value=[
            "rtpmidid:Network Export 128:0",
            "USB AudioDevice:USB AudioDevice MIDI 1 16:0",
        ]), patch("lib.midiports._get_cached_output_names", return_value=[]), patch(
            "lib.midiports.open_midi_input", return_value=DummyPort()
        ), patch("lib.midiports.mido.open_output", return_value=DummyPort()):
            midiports = MidiPorts(settings)

        self.assertEqual(
            settings.get_setting_value("input_port"),
            "USB AudioDevice:USB AudioDevice MIDI 1 16:0",
        )
        self.assertEqual(
            midiports.actual_input_port,
            "USB AudioDevice:USB AudioDevice MIDI 1 16:0",
        )

    def test_missing_rtp_output_refreshes_cache_and_connects(self):
        settings = DummySettings({
            "input_port": "default",
            "secondary_input_port": "default",
            "play_port": "rtpmidid:OSCMidiRobin 128:1",
        })

        with patch.object(MidiPorts, "setup_ports", return_value=None), patch(
            "lib.midiports._get_cached_output_names",
            side_effect=[
                [],
                [
                    "rtpmidid:Network Export 128:0",
                    "rtpmidid:Announcements 128:2",
                    "rtpmidid:OSCMidiRobin 128:3",
                ],
            ],
        ), patch("lib.midiports._refresh_port_cache"), patch(
            "lib.midiports.mido.open_output",
            return_value=DummyPort(),
        ) as open_output:
            midiports = MidiPorts(settings)
            connected = midiports._connect_port("output")

        self.assertTrue(connected)
        self.assertEqual(midiports.actual_play_port, "rtpmidid:OSCMidiRobin 128:3")
        open_output.assert_called_once_with("rtpmidid:OSCMidiRobin 128:3")

    def test_auto_reconnect_loop_reconnects_restored_rtp_session(self):
        settings = DummySettings({
            "input_port": "default",
            "secondary_input_port": "default",
            "play_port": "rtpmidid:OSCMidiRobin 128:1",
        })

        with patch.object(MidiPorts, "setup_ports", return_value=None):
            midiports = MidiPorts(settings)

        midiports.monitor_running = True
        sleep_calls = {"count": 0}

        def stop_after_second_wait(_timeout=None):
            sleep_calls["count"] += 1
            if sleep_calls["count"] >= 2:
                midiports.monitor_running = False
            return False

        with patch("lib.midiports._refresh_port_cache"), patch(
            "lib.midiports._get_cached_input_names",
            return_value=[],
        ), patch(
            "lib.midiports._get_cached_output_names",
            side_effect=[
                [
                    "rtpmidid:Network Export 128:0",
                    "rtpmidid:Announcements 128:2",
                ],
                [
                    "rtpmidid:Network Export 128:0",
                    "rtpmidid:Announcements 128:2",
                    "rtpmidid:OSCMidiRobin! 128:4",
                ],
            ],
        ), patch.object(midiports, "reconnect_ports") as reconnect_ports, patch.object(
            midiports.monitor_stop,
            "wait",
            side_effect=stop_after_second_wait,
        ):
            midiports.auto_reconnect_loop()

        reconnect_ports.assert_called_once()

    def test_auto_reconnect_loop_reconnects_when_rtp_port_id_changes(self):
        settings = DummySettings({
            "input_port": "default",
            "secondary_input_port": "default",
            "play_port": "rtpmidid:OSCMidiRobin 129:1",
        })

        with patch.object(MidiPorts, "setup_ports", return_value=None):
            midiports = MidiPorts(settings)

        midiports.actual_play_port = "rtpmidid:OSCMidiRobin 129:1"
        midiports.monitor_running = True
        sleep_calls = {"count": 0}

        def stop_after_second_wait(_timeout=None):
            sleep_calls["count"] += 1
            if sleep_calls["count"] >= 2:
                midiports.monitor_running = False
            return False

        with patch("lib.midiports._refresh_port_cache"), patch(
            "lib.midiports._get_cached_input_names",
            return_value=[],
        ), patch(
            "lib.midiports._get_cached_output_names",
            side_effect=[
                ["rtpmidid:OSCMidiRobin 129:1"],
                ["rtpmidid:OSCMidiRobin 128:1"],
            ],
        ), patch.object(midiports, "reconnect_ports") as reconnect_ports, patch.object(
            midiports.monitor_stop,
            "wait",
            side_effect=stop_after_second_wait,
        ):
            midiports.auto_reconnect_loop()

    def test_disabled_playback_port_does_not_connect_to_available_rtp_port(self):
        settings = DummySettings({
            "input_port": "default",
            "play_port": "None",
        })

        with patch("lib.midiports._get_cached_input_names", return_value=[]), patch(
            "lib.midiports._get_cached_output_names",
            return_value=["rtpmidid:OSCMidiRobin 128:3"],
        ), patch("lib.midiports.mido.open_output", return_value=DummyPort()) as open_output:
            midiports = MidiPorts(settings)

        self.assertEqual(settings.get_setting_value("play_port"), "None")
        self.assertIsNone(midiports.actual_play_port)
        open_output.assert_not_called()

    def test_change_port_to_none_deactivates_playport(self):
        settings = DummySettings({
            "input_port": "default",
            "play_port": "rtpmidid:OSCMidiRobin 128:3",
        })

        with patch("lib.midiports._get_cached_input_names", return_value=[]), patch(
            "lib.midiports._get_cached_output_names",
            return_value=["rtpmidid:OSCMidiRobin 128:3"],
        ), patch("lib.midiports.mido.open_output", return_value=DummyPort()):
            midiports = MidiPorts(settings)

        self.assertEqual(midiports.actual_play_port, "rtpmidid:OSCMidiRobin 128:3")

        class DummyMenu:
            def render_message(self, *args):
                pass
            def show(self):
                pass

        midiports.add_instance(DummyMenu())
        midiports.change_port("playport", "None")

        self.assertEqual(settings.get_setting_value("play_port"), "None")
        self.assertIsNone(midiports.actual_play_port)
        self.assertIsNone(midiports.playport)


if __name__ == "__main__":
    unittest.main(verbosity=2)

