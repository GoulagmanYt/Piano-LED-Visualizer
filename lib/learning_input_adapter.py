import math
import time
from collections import deque
from threading import Lock


_BATCH_SIZE = 128


class LearningInputAdapter:
    """Hold only a bounded batch of ordered note events for local practice."""

    def __init__(self, midi_queues):
        self.midi_queues = midi_queues
        self._lock = Lock()
        self._pending = deque()
        self._batch_generation = midi_queues.learning_generation

    def reset_session(self, enabled):
        with self._lock:
            self.midi_queues.set_learning_input(enabled)
            self._pending.clear()

    def drain_note_events(self, max_messages=_BATCH_SIZE):
        self._batch_generation, events = self.midi_queues.drain_learning_batch(max_messages)
        return [
            (msg, timestamp)
            for msg, timestamp in events
            if getattr(msg, "type", None) in ("note_on", "note_off")
        ]

    def iter_note_events(self, *, before=None, finishing=False):
        """Read a bounded batch, or finish the bounded queue at an interval edge."""
        batches = 1
        if finishing:
            batches += (self.midi_queues.learning_maxlen + _BATCH_SIZE - 1) // _BATCH_SIZE
        for _ in range(batches):
            with self._lock:
                if self._batch_generation != self.midi_queues.learning_generation:
                    self._pending.clear()
                if not self._pending:
                    self._batch_generation = self.midi_queues.learning_generation
                    self._pending.extend(self.drain_note_events())
                    if not self._pending:
                        return
                generation = self._batch_generation
            while True:
                with self._lock:
                    if generation != self.midi_queues.learning_generation:
                        return
                    if not self._pending:
                        break
                    message, timestamp = self._pending[0]
                    if isinstance(timestamp, (int, float)) and math.isfinite(timestamp):
                        event_time = float(timestamp)
                    else:
                        event_time = time.perf_counter()
                        self._pending[0] = (message, event_time)
                    if before is not None and event_time >= before:
                        return
                    self._pending.popleft()
                yield message, event_time, generation
