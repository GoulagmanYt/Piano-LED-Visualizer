#!/usr/bin/env python3

import sys
import unittest
from time import perf_counter
from unittest.mock import patch

sys.path.append("./")
sys.path.append("../")

from lib.learning_input_adapter import LearningInputAdapter
from lib.midi_queues import MidiQueues


class FakeMidiMessage:
    def __init__(self, msg_type="note_on", note=60, velocity=100):
        self.type = msg_type
        self.note = note
        self.velocity = velocity


class TestLearningInputAdapter(unittest.TestCase):
    def test_drain_note_events_uses_learning_queue_without_stealing_visualizer_events(self):
        queues = MidiQueues(live_maxlen=8)
        adapter = LearningInputAdapter(queues)
        note = FakeMidiMessage(note=65)
        control = FakeMidiMessage("control_change")

        queues.enqueue_live(note, timestamp=1.0)
        queues.enqueue_live(control, timestamp=2.0)

        self.assertEqual(adapter.drain_note_events(), [(note, 1.0)])
        self.assertEqual(queues.drain_live_for_visualizer(), [(note, 1.0), (control, 2.0)])


    def test_timed_read_preserves_boundary_events_in_order(self):
        queues = MidiQueues()
        adapter = LearningInputAdapter(queues)
        attack = FakeMidiMessage(note=65)
        release = FakeMidiMessage(note=65, velocity=0)
        next_note = FakeMidiMessage(note=67)
        for msg, stamp in [(attack, 1.0), (release, 2.0), (next_note, 2.0)]:
            queues.enqueue_live(msg, timestamp=stamp)

        assert [(msg, stamp) for msg, stamp, _ in adapter.iter_note_events(before=2.0)] == [(attack, 1.0)]
        assert [(msg, stamp) for msg, stamp, _ in adapter.iter_note_events(before=3.0)] == [
            (release, 2.0), (next_note, 2.0)]

    def test_overrun_abandons_deferred_learning_input_without_dropping_live_notes(self):
        queues = MidiQueues(learning_maxlen=2)
        adapter = LearningInputAdapter(queues)
        adapter.reset_session(True)
        clock = perf_counter()
        notes = [FakeMidiMessage(note=pitch) for pitch in range(60, 65)]
        queues.enqueue_live(notes[0], timestamp=clock)
        queues.enqueue_live(notes[1], timestamp=clock + 1)
        [[note, _, generation]] = list(adapter.iter_note_events(before=clock + 1))
        assert note is notes[0]

        for note in notes[2:]:
            queues.enqueue_live(note)
        [[fresh, _, new_generation]] = list(adapter.iter_note_events())
        assert fresh is notes[-1]
        assert new_generation != generation
        assert [msg for msg, _ in queues.drain_live_for_visualizer()] == notes


    def test_missing_timestamp_is_resolved_once_at_a_timed_boundary(self):
        queues = MidiQueues()
        adapter = LearningInputAdapter(queues)
        note = FakeMidiMessage(note=65)
        queues.enqueue_live(note, timestamp=float("nan"))

        with patch("lib.learning_input_adapter.time.perf_counter", return_value=2.0):
            assert list(adapter.iter_note_events(before=2.0)) == []
        with patch("lib.learning_input_adapter.time.perf_counter", return_value=3.0):
            [(received, timestamp, _)] = list(adapter.iter_note_events(before=3.0))
        assert received is note
        assert timestamp == 2.0


if __name__ == "__main__":
    unittest.main()
