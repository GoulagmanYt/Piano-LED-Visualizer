#!/usr/bin/env python3

import sys
import threading
import unittest
from unittest.mock import patch

import mido

sys.path.append("./")
sys.path.append("../")

from lib.midi_playback_scheduler import MidiPlaybackScheduler, PlaybackState
from lib.midi_queues import MidiQueues
from lib.reliable_midi_playback_client import CompiledMidiPlayback, ReliablePlaybackError


class FakeMidiPorts:
    def __init__(self):
        self.queues = MidiQueues(live_maxlen=8, file_maxlen=8, scheduled_forward_maxlen=8)
        self.midifile_queue = self.queues.file_queue
        self.scheduled = []
        self.file_enqueued = []
        self.panic_count = 0
        self.usersettings = FakeUserSettings()

    def schedule_rtp_message(self, msg, due_time, source="scheduled_forward"):
        self.scheduled.append((msg, due_time, source))
        self.queues.enqueue_scheduled_forward(msg, enqueued_at=0.0, due_time=due_time, source=source)
        return True

    def clear_scheduled_rtp_messages(self, source=None):
        return self.queues.clear_scheduled_forward(source=source)

    def send_all_notes_off(self):
        self.panic_count += 1

    def should_process_locally(self, msg):
        return msg.type in {"note_on", "note_off", "control_change"}

    def enqueue_file_message(self, msg, timestamp):
        self.file_enqueued.append((msg, timestamp))
        return self.queues.enqueue_file(msg, timestamp=timestamp)


class FakeUserSettings:
    def __init__(self, values=None):
        self.values = {
            "reliable_midi_host": "oscmidi-rtp.local",
            "reliable_midi_port": "5056",
        }
        if values:
            self.values.update(values)

    def get_setting_value(self, name):
        return self.values.get(name)


class FakeReliableHandle:
    def __init__(self, start_perf=100.5):
        self.start_perf = start_perf
        self.waited = False
        self.stopped = False

    def wait_completed(self, timeout=None):
        self.waited = True
        return {"type": "completed", "processed": self.processed, "dropped": 0}

    def stop(self):
        self.stopped = True


class FakeReliableClient:
    def __init__(self, handle=None, error=None):
        self.handle = handle or FakeReliableHandle()
        self.handle.processed = 0
        self.error = error
        self.calls = []

    def play_events(self, song, compiled, start_delay_ms=500):
        self.calls.append((song, compiled, start_delay_ms))
        if self.error:
            raise self.error
        self.handle.processed = compiled.total
        return self.handle


class FakeMenu:
    def __init__(self):
        self.messages = []

    def render_message(self, first, second, duration):
        self.messages.append((first, second, duration))


class FakeSaving:
    def __init__(self):
        self.is_playing_midi = {}
        self.t = None


class TestMidiPlaybackScheduler(unittest.TestCase):
    def test_stop_clears_only_file_queue_and_keeps_live_queue(self):
        midiports = FakeMidiPorts()
        scheduler = MidiPlaybackScheduler(midiports, FakeSaving(), FakeMenu(), None, None)
        live_msg = mido.Message("note_on", note=60, velocity=100)
        file_msg = mido.Message("note_on", note=72, velocity=100)
        midiports.queues.enqueue_live(live_msg, timestamp=1.0)
        midiports.queues.enqueue_file(file_msg, timestamp=2.0)

        scheduler.stop()

        self.assertEqual(list(midiports.queues.file_queue), [])
        self.assertEqual(midiports.queues.drain_live_for_visualizer(), [(live_msg, 1.0)])
        self.assertEqual(midiports.queues.drain_live_for_learning(), [(live_msg, 1.0)])
        self.assertEqual(scheduler.state, PlaybackState.STOPPED)

    def test_stop_clears_only_midifile_scheduled_messages_and_sends_panic(self):
        midiports = FakeMidiPorts()
        scheduler = MidiPlaybackScheduler(midiports, FakeSaving(), FakeMenu(), None, None)
        midifile_msg = mido.Message("note_on", note=60, velocity=100)
        live_msg = mido.Message("note_on", note=72, velocity=100)
        midiports.queues.enqueue_scheduled_forward(
            midifile_msg,
            enqueued_at=1.0,
            due_time=10.0,
            source="midifile",
        )
        midiports.queues.enqueue_scheduled_forward(
            live_msg,
            enqueued_at=1.0,
            due_time=20.0,
            source="live",
        )

        scheduler.stop()

        self.assertEqual(midiports.panic_count, 1)
        self.assertEqual(midiports.queues.snapshot_depths()["scheduled_forward"], 1)
        self.assertEqual(
            midiports.queues.pop_due_scheduled_forward(now_perf=20.0),
            (live_msg, 1.0, 20.0, "live"),
        )

    def test_stop_during_wait_before_local_event_does_not_enqueue_stale_file_message(self):
        midiports = FakeMidiPorts()
        scheduler = MidiPlaybackScheduler(midiports, FakeSaving(), FakeMenu(), None, None)
        scheduler.state = PlaybackState.RUNNING
        message = mido.Message("note_on", note=60, velocity=100)
        compiled = CompiledMidiPlayback(
            events=[{"seq": 0, "dueUs": 1_000_000, "data": message.bytes()}],
            local_messages=[(1_000_000, message)],
            total_delay_s=1.0,
        )

        with patch("lib.midi_playback_scheduler.time.perf_counter", return_value=100.0):
            scheduler.stop_event.wait = lambda _delay: (scheduler.stop_event.set() or True)
            scheduler._play_local_events("song.mid", compiled, start_perf=100.0)

        self.assertEqual(midiports.file_enqueued, [])
        self.assertEqual(list(midiports.queues.file_queue), [])

    def test_play_refuses_new_song_while_previous_stop_is_still_finalizing(self):
        midiports = FakeMidiPorts()
        scheduler = MidiPlaybackScheduler(midiports, FakeSaving(), FakeMenu(), None, None)
        scheduler.state = PlaybackState.STOPPING

        with patch("lib.midi_playback_scheduler.mido.MidiFile") as midi_file:
            self.assertFalse(scheduler.play("song.mid"))

        midi_file.assert_not_called()


    def test_play_refuses_new_song_during_error_cleanup(self):
        midiports = FakeMidiPorts()
        saving = FakeSaving()
        scheduler = MidiPlaybackScheduler(midiports, saving, FakeMenu(), None, None)
        entered = threading.Event()
        release = threading.Event()

        def cleanup():
            if threading.current_thread() is worker:
                entered.set()
                if not release.wait(2):
                    raise AssertionError("playback cleanup was not released")

        with patch("lib.midi_playback_scheduler.mido.MidiFile", side_effect=FileNotFoundError), \
             patch.object(scheduler, "_clear_file_queue", side_effect=cleanup):
            worker = threading.Thread(target=scheduler.play, args=("first.mid",))
            worker.start()
            try:
                self.assertTrue(entered.wait(2))
                self.assertEqual(scheduler.catalog_song(), "first.mid")
                self.assertFalse(scheduler.play("second.mid"))
                self.assertEqual(scheduler.catalog_song(), "first.mid")
            finally:
                release.set()
                worker.join(2)
        self.assertIsNone(scheduler.catalog_song())

    def test_playback_uses_reliable_by_default_without_rtp_scheduling(self):
        midiports = FakeMidiPorts()
        saving = FakeSaving()
        client = FakeReliableClient()
        scheduler = MidiPlaybackScheduler(
            midiports,
            saving,
            FakeMenu(),
            None,
            None,
            reliable_client_factory=lambda _settings: client,
        )
        mid = mido.MidiFile(ticks_per_beat=480)
        track = mido.MidiTrack()
        mid.tracks.append(track)
        track.append(mido.Message("note_on", note=60, velocity=100, time=0))
        track.append(mido.Message("note_off", note=60, velocity=0, time=0))

        with patch("lib.midi_playback_scheduler.mido.MidiFile", return_value=mid), patch(
            "lib.midi_playback_scheduler.time.perf_counter", side_effect=[100.0, 100.0, 100.0, 100.0, 100.0]
        ), patch("lib.midi_playback_scheduler.time.sleep"):
            scheduler.play("song.mid")

        self.assertEqual([msg.note for msg, _ in midiports.file_enqueued], [60, 60])
        self.assertEqual(midiports.queues.drain_file(), [])
        self.assertEqual(len(client.calls), 1)
        self.assertEqual(midiports.scheduled, [])
        self.assertEqual(scheduler.state, PlaybackState.STOPPED)

    def test_reliable_playback_submits_score_without_scheduling_rtp(self):
        midiports = FakeMidiPorts()
        client = FakeReliableClient()
        scheduler = MidiPlaybackScheduler(
            midiports,
            FakeSaving(),
            FakeMenu(),
            None,
            None,
            reliable_client_factory=lambda _settings: client,
        )
        mid = mido.MidiFile(ticks_per_beat=480)
        track = mido.MidiTrack()
        mid.tracks.append(track)
        track.append(mido.Message("note_on", note=60, velocity=100, time=0))
        track.append(mido.Message("note_on", note=60, velocity=100, time=0))
        track.append(mido.Message("note_off", note=60, velocity=0, time=240))

        with patch("lib.midi_playback_scheduler.mido.MidiFile", return_value=mid), patch(
            "lib.midi_playback_scheduler.time.perf_counter", side_effect=[100.0] * 20
        ), patch("lib.midi_playback_scheduler.time.sleep"):
            self.assertTrue(scheduler.play("song.mid"))

        self.assertEqual(len(client.calls), 1)
        _song, compiled, start_delay_ms = client.calls[0]
        self.assertEqual(start_delay_ms, 500)
        self.assertEqual(compiled.total, 3)
        self.assertEqual([event["data"] for event in compiled.events[:2]], [[0x90, 60, 100], [0x90, 60, 100]])
        self.assertEqual(midiports.scheduled, [])
        self.assertEqual([msg.note for msg, _ in midiports.file_enqueued], [60, 60, 60])
        self.assertTrue(client.handle.waited)

    def test_reliable_failure_falls_back_to_native_rtp_playback(self):
        midiports = FakeMidiPorts()
        client = FakeReliableClient(error=ReliablePlaybackError("connect failed"))
        scheduler = MidiPlaybackScheduler(
            midiports,
            FakeSaving(),
            FakeMenu(),
            None,
            None,
            reliable_client_factory=lambda _settings: client,
        )
        mid = mido.MidiFile(ticks_per_beat=480)
        track = mido.MidiTrack()
        mid.tracks.append(track)
        track.append(mido.Message("note_on", note=60, velocity=100, time=0))

        with patch("lib.midi_playback_scheduler.mido.MidiFile", return_value=mid), patch(
            "lib.midi_playback_scheduler.time.perf_counter", return_value=100.0
        ):
            scheduler.stop_event.wait = lambda _delay: False
            self.assertTrue(scheduler.play("song.mid"))

        self.assertEqual([msg.note for msg, _, source in midiports.scheduled if source == "midifile"], [60])
        self.assertEqual([msg.note for msg, _ in midiports.file_enqueued], [60])
        self.assertEqual(scheduler.playback_mode, "native_rtp_fallback")
        self.assertEqual(scheduler.last_error, "connect failed")
        self.assertEqual(scheduler.state, PlaybackState.STOPPED)

    def test_native_rtp_fallback_schedules_simultaneous_events_before_waiting(self):
        midiports = FakeMidiPorts()
        scheduler = MidiPlaybackScheduler(midiports, FakeSaving(), FakeMenu(), None, None)
        scheduler.state = PlaybackState.RUNNING
        messages = [
            mido.Message("note_on", note=60, velocity=100),
            mido.Message("note_on", note=64, velocity=100),
            mido.Message("note_off", note=60, velocity=0),
        ]
        compiled = CompiledMidiPlayback(
            events=[],
            local_messages=[(0, messages[0]), (0, messages[1]), (500_000, messages[2])],
            total_delay_s=0.5,
        )
        scheduled_counts_at_wait = []
        scheduler.stop_event.wait = lambda _delay: (scheduled_counts_at_wait.append(len(midiports.scheduled)) or False)

        with patch("lib.midi_playback_scheduler.time.perf_counter", return_value=100.0):
            self.assertTrue(scheduler._play_native_rtp_events("chord.mid", compiled))

        self.assertEqual(scheduled_counts_at_wait, [2, 3])
        self.assertEqual([msg.note for msg, _, _ in midiports.scheduled], [60, 64, 60])

    def test_stop_during_native_chord_does_not_enqueue_the_remaining_notes(self):
        midiports = FakeMidiPorts()
        scheduler = MidiPlaybackScheduler(midiports, FakeSaving(), FakeMenu(), None, None)
        scheduler.state = PlaybackState.RUNNING
        compiled = CompiledMidiPlayback(
            events=[],
            local_messages=[(0, mido.Message("note_on", note=note)) for note in (60, 64, 67)],
            total_delay_s=0.0,
        )
        original_schedule = midiports.schedule_rtp_message

        def enqueue_then_stop(*args, **kwargs):
            queued = original_schedule(*args, **kwargs)
            scheduler.stop()
            return queued

        midiports.schedule_rtp_message = enqueue_then_stop
        with patch("lib.midi_playback_scheduler.time.perf_counter", return_value=100.0):
            self.assertFalse(scheduler._play_native_rtp_events("chord.mid", compiled))

        self.assertEqual([msg.note for msg, _, _ in midiports.scheduled], [60])
        self.assertEqual(midiports.queues.snapshot_depths()["scheduled_forward"], 0)
        self.assertEqual(midiports.panic_count, 1)

    def test_stop_before_native_queue_admission_does_not_leave_a_stale_note(self):
        midiports = FakeMidiPorts()
        scheduler = MidiPlaybackScheduler(midiports, FakeSaving(), FakeMenu(), None, None)
        scheduler.state = PlaybackState.RUNNING

        class MessageAtStopBoundary:
            def copy(self, **kwargs):
                # Cancellation arrives while preparing the message, after
                # the playback loop's initial stop check.
                scheduler.stop()
                return mido.Message("note_on", note=60, **kwargs)

        compiled = CompiledMidiPlayback(
            events=[], local_messages=[(0, MessageAtStopBoundary())], total_delay_s=0.0
        )
        with patch("lib.midi_playback_scheduler.time.perf_counter", return_value=100.0):
            self.assertFalse(scheduler._play_native_rtp_events("chord.mid", compiled))

        self.assertEqual(midiports.scheduled, [])
        self.assertEqual(midiports.queues.snapshot_depths()["scheduled_forward"], 0)

    def test_concurrent_stop_clears_an_admission_already_in_progress(self):
        midiports = FakeMidiPorts()
        scheduler = MidiPlaybackScheduler(midiports, FakeSaving(), FakeMenu(), None, None)
        scheduler.state = PlaybackState.RUNNING
        compiled = CompiledMidiPlayback(
            events=[], local_messages=[(0, mido.Message("note_on", note=60))], total_delay_s=0.0
        )
        admitting = threading.Event()
        release = threading.Event()
        stopping = threading.Event()
        stopped = threading.Event()
        errors = []
        original_schedule = midiports.schedule_rtp_message

        def pause_before_enqueue(*args, **kwargs):
            admitting.set()
            if not release.wait(2):
                raise TimeoutError("test did not release queue admission")
            return original_schedule(*args, **kwargs)

        midiports.schedule_rtp_message = pause_before_enqueue

        def play():
            try:
                scheduler._play_native_rtp_events("chord.mid", compiled)
            except Exception as error:
                errors.append(error)

        def stop():
            stopping.set()
            try:
                scheduler.stop()
            except Exception as error:
                errors.append(error)
            finally:
                stopped.set()

        player = threading.Thread(target=play)
        canceller = threading.Thread(target=stop)
        player.start()
        try:
            self.assertTrue(admitting.wait(2))
            canceller.start()
            self.assertTrue(stopping.wait(2))
            # Without shared admission/cancellation locking, stop completes
            # now and the paused enqueue subsequently leaves a stale note.
            stopped.wait(0.1)
        finally:
            release.set()
            player.join(2)
            if canceller.ident is not None:
                canceller.join(2)

        self.assertFalse(player.is_alive())
        self.assertFalse(canceller.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(midiports.queues.snapshot_depths()["scheduled_forward"], 0)
        self.assertEqual(midiports.panic_count, 1)


if __name__ == "__main__":
    unittest.main()
