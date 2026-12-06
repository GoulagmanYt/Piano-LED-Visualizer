import heapq
import itertools
import threading
import time
from collections import deque


class MidiQueues:
    def __init__(
        self,
        *,
        live_maxlen=1000,
        file_maxlen=500,
        websocket_maxlen=1000,
        forward_maxlen=2048,
        scheduled_forward_maxlen=4096,
        websocket_publish_maxlen=512,
        learning_maxlen=1024,
        reserved_noteoff_slots=None,
    ):
        # Keep render and forwarding lossless. The local learning session
        # owns its separate, bounded input history.
        self.live_visualizer_queue = deque()
        self.live_learning_queue = deque()
        self._learning_input_since = None
        self.learning_maxlen = max(1, learning_maxlen)
        self.learning_generation = 0
        # Explicit Synthesia guide messages, independent of piano/playback.
        self.guide_queue = deque()
        self.learning_piano_queue = deque()
        self.file_queue = deque()
        self.websocket_queue = deque()
        self.websocket_maxlen = max(1, websocket_maxlen)
        self.websocket_reserve = min(self.websocket_maxlen // 2, max(2, min(32, self.websocket_maxlen // 8)))
        self.live_forward_queue = deque()
        self.scheduled_forward_queue = []
        self._scheduled_sequence = itertools.count()
        self.websocket_publish_queue = deque(maxlen=websocket_publish_maxlen)
        self.reserved_noteoff_slots = (
            reserved_noteoff_slots
            if reserved_noteoff_slots is not None
            else max(1, min(32, live_maxlen // 8))
        )
        self.drop_counter = 0
        self.drop_counts = {}
        self._lock = threading.RLock()
        self.forwarding_enabled = True
        self.activity = threading.Event()
        # Wakes the websocket publish worker as soon as a note is queued for it,
        # instead of letting it poll on a fixed 10 ms sleep.
        self.websocket_publish_event = threading.Event()

    def set_forwarding_enabled(self, enabled):
        """A new output connection starts a new musical session, never a replay."""
        with self._lock:
            self.forwarding_enabled = bool(enabled)
            self.live_forward_queue.clear()
            self.scheduled_forward_queue.clear()

    def classify_message(self, msg):
        msg_type = getattr(msg, "type", None)
        if msg_type == "note_off":
            return "note_off"
        if msg_type == "note_on":
            if getattr(msg, "velocity", 0) == 0:
                return "note_off"
            return "note_on"
        if msg_type == "control_change":
            return "control_change"
        return "other"

    def _increment_drop(self, key):
        self.drop_counter += 1
        self.drop_counts[key] = self.drop_counts.get(key, 0) + 1

    def _reserve_slots_for(self, queue):
        if not queue.maxlen:
            return 0
        queue_reserve = max(1, queue.maxlen // 8)
        return min(self.reserved_noteoff_slots, queue_reserve)

    def queue_with_policy(self, queue, item, source, reserve_slots=0, count_drops=True,
                          notify=True):
        msg = item[0] if isinstance(item, tuple) else item
        event_type = self.classify_message(msg)
        soft_limit = queue.maxlen - reserve_slots if queue.maxlen else None

        if queue.maxlen:
            if event_type == "note_off":
                if len(queue) >= queue.maxlen:
                    if count_drops:
                        self._increment_drop(f"{source}_{event_type}")
                    return False
            elif soft_limit is not None and len(queue) >= max(0, soft_limit):
                key = f"{source}_{event_type if event_type == 'note_on' else 'noncritical'}"
                if count_drops:
                    self._increment_drop(key)
                return False

        queue.append(item)
        if notify and not self.activity.is_set():
            self.activity.set()
        return True

    def enqueue_live(self, msg, timestamp=None):
        if timestamp is None:
            timestamp = time.perf_counter()
        item = (msg, timestamp)
        with self._lock:
            queued_visualizer = self.queue_with_policy(
                self.live_visualizer_queue,
                item,
                "live",
                reserve_slots=self.reserved_noteoff_slots,
            )
            self._enqueue_learning_input(item)
            return queued_visualizer

    def enqueue_learning_piano(self, msg, timestamp=None):
        """Feed practice, recording and the separate physical-piano LED lane."""
        if timestamp is None:
            timestamp = time.perf_counter()
        with self._lock:
            self._enqueue_learning_input((msg, timestamp))
            self.learning_piano_queue.append((msg, timestamp))
        self.activity.set()

    def set_learning_input(self, enabled):
        """Cut over the local practice copy without touching other consumers."""
        with self._lock:
            self.live_learning_queue.clear()
            self.learning_generation += 1
            self._learning_input_since = time.perf_counter() if enabled else False

    def _enqueue_learning_input(self, item):
        # The producer already owns the fan-out lock. Legacy queue-only
        # callers can still use the raw fan-out without opening a session.
        since = self._learning_input_since
        if since is False:
            return
        if since is not None:
            message, timestamp = item
            if getattr(message, "type", None) not in ("note_on", "note_off"):
                return
            if isinstance(timestamp, (int, float)) and timestamp < since:
                return
            if len(self.live_learning_queue) >= self.learning_maxlen:
                self.live_learning_queue.clear()
                self.learning_generation += 1
                self._increment_drop("learning_overrun")
        self.live_learning_queue.append(item)

    def drain_learning_batch(self, max_messages):
        with self._lock:
            return self.learning_generation, self.drain_live_for_learning(max_messages)

    def enqueue_guide(self, msg, timestamp=None):
        """Queue an explicit guide message; None requests an immediate reset.

        This lane is not fed by the legacy MIDI input. Only a source-aware
        Learning bridge may add events, so ordinary MIDI channels are never
        mistaken for Synthesia lights.
        """
        if timestamp is None:
            timestamp = time.perf_counter()
        with self._lock:
            self.guide_queue.append((msg, timestamp))
        self.activity.set()

    def drain_guides(self, max_messages=None):
        return self.drain_queue(self.guide_queue, max_messages=max_messages)

    def clear_guides(self):
        with self._lock:
            self.guide_queue.clear()

    def enqueue_file(self, msg, timestamp=None):
        if timestamp is None:
            timestamp = time.perf_counter()
        with self._lock:
            self.file_queue.append((msg, timestamp))
            self.activity.set()
            return True

    def enqueue_websocket(self, msg, timestamp=None):
        if timestamp is None:
            timestamp = time.perf_counter()
        with self._lock:
            return self._enqueue_websocket_input(self.websocket_queue, (msg, timestamp), "websocket_input")

    def _enqueue_websocket_input(self, queue, item, source):
        event_type = self.classify_message(item[0])
        limit = self.websocket_maxlen
        if event_type not in ("note_off", "control_change"):
            limit -= self.websocket_reserve
        if len(queue) >= limit:
            self._increment_drop(f"{source}_{event_type}")
            return False
        return self.queue_with_policy(queue, item, source)

    def enqueue_all_live(self, msg, timestamp=None, source="rtp_rx", is_note=False):
        """Fan out input and return whether the forwarder needs a wakeup."""
        if timestamp is None:
            timestamp = time.perf_counter()
            
        item = (msg, timestamp)
        item_forward = (msg, timestamp, source)
        
        with self._lock:
            self.live_visualizer_queue.append(item)
            self._enqueue_learning_input(item)
            wake_forward = False
            if self.forwarding_enabled:
                self.live_forward_queue.append(item_forward)
                # Decide after append while other producers are excluded.
                # The consumer may pop concurrently; an empty queue then
                # means this item has already been handled, needing no wake.
                wake_forward = len(self.live_forward_queue) == 1
            queued_publish = False
            if is_note:
                queued_publish = self.queue_with_policy(
                    self.websocket_publish_queue,
                    item,
                    "websocket_publish",
                    reserve_slots=self._reserve_slots_for(self.websocket_publish_queue),
                    count_drops=False,
                    notify=False,
                )
        # Event.set() acquires another lock and can yield the GIL. Waking a
        # consumer while holding the shared queue lock creates a lock convoy.
        # The renderer clears before consuming its slice. Coalesce the rest
        # of a burst instead of acquiring Event's condition for every note.
        if not self.activity.is_set():
            self.activity.set()
        if queued_publish and not self.websocket_publish_event.is_set():
            self.websocket_publish_event.set()
        return wake_forward

    def enqueue_live_forward(self, msg, timestamp=None, source="forward"):
        if timestamp is None:
            timestamp = time.perf_counter()
        with self._lock:
            if not self.forwarding_enabled:
                return False
            item = (msg, timestamp, source)
            if source == "websocket":
                return self._enqueue_websocket_input(self.live_forward_queue, item, source)
            return self.queue_with_policy(
                self.live_forward_queue,
                item,
                source,
                reserve_slots=self._reserve_slots_for(self.live_forward_queue),
            )

    def peek_live_forward(self):
        # MidiPorts serializes forwarding and connection changes with its
        # output lock. Appending from the input callback is deque-atomic.
        try:
            return self.live_forward_queue[0]
        except IndexError:
            return None

    def pop_live_forward(self, expected=None):
        if expected is None:
            return self.pop_queue(self.live_forward_queue)
        with self._lock:
            if not self.live_forward_queue:
                return None
            for index, item in enumerate(self.live_forward_queue):
                if item == expected:
                    del self.live_forward_queue[index]
                    return item
            return None

    def enqueue_scheduled_forward(self, msg, enqueued_at=None, due_time=None, source="scheduled_forward"):
        if enqueued_at is None:
            enqueued_at = time.perf_counter()
        if due_time is None:
            due_time = enqueued_at
        item = (msg, enqueued_at, due_time, source)
        with self._lock:
            if not self.forwarding_enabled:
                return False
            heapq.heappush(
                self.scheduled_forward_queue,
                (due_time, next(self._scheduled_sequence), item),
            )
            return True

    def peek_due_scheduled_forward(self, now_perf=None):
        if not self.scheduled_forward_queue:
            return None
        if now_perf is None:
            now_perf = time.perf_counter()
        with self._lock:
            if not self.scheduled_forward_queue:
                return None
            item = self.scheduled_forward_queue[0][2]
            if item[2] <= now_perf:
                return item
            return None

    def pop_due_scheduled_forward(self, now_perf=None, expected=None):
        if now_perf is None:
            now_perf = time.perf_counter()
        with self._lock:
            if not self.scheduled_forward_queue:
                return None
            first_entry = self.scheduled_forward_queue[0]
            first_item = first_entry[2]
            if expected is None or first_item == expected:
                if first_item[2] <= now_perf:
                    return heapq.heappop(self.scheduled_forward_queue)[2]
                return None
            for index, entry in enumerate(self.scheduled_forward_queue):
                if entry[2] == expected:
                    del self.scheduled_forward_queue[index]
                    heapq.heapify(self.scheduled_forward_queue)
                    return entry[2]
            return None

    def peek_next_scheduled_forward(self):
        if not self.scheduled_forward_queue:
            return None
        with self._lock:
            if not self.scheduled_forward_queue:
                return None
            return self.scheduled_forward_queue[0][2]

    def clear_scheduled_forward(self, source=None):
        with self._lock:
            if source is None:
                removed = len(self.scheduled_forward_queue)
                self.scheduled_forward_queue.clear()
                return removed
            kept = [
                entry for entry in self.scheduled_forward_queue
                if len(entry[2]) < 4 or entry[2][3] != source
            ]
            removed = len(self.scheduled_forward_queue) - len(kept)
            self.scheduled_forward_queue[:] = kept
            heapq.heapify(self.scheduled_forward_queue)
            return removed

    def enqueue_websocket_publish(self, msg, timestamp=None):
        if timestamp is None:
            timestamp = time.perf_counter()
        with self._lock:
            queued = self.queue_with_policy(
                self.websocket_publish_queue,
                (msg, timestamp),
                "websocket_publish",
                reserve_slots=0,
            )
        if queued and not self.websocket_publish_event.is_set():
            self.websocket_publish_event.set()
        return queued

    def pop_websocket_publish(self):
        return self.pop_queue(self.websocket_publish_queue)

    def drain_queue(self, queue, max_messages=None):
        drained = []
        # CPython deque append/popleft are atomic. Independent consumers must
        # not contend with the callback/forwarder for the fan-out/session lock.
        while max_messages is None or len(drained) < max_messages:
            try:
                drained.append(queue.popleft())
            except IndexError:
                break
        return drained

    def pop_queue(self, queue):
        try:
            return queue.popleft()
        except IndexError:
            return None

    def queue_depth(self, queue):
        return len(queue)

    def drain_live_for_visualizer(self, max_messages=None):
        return self.drain_queue(self.live_visualizer_queue, max_messages=max_messages)

    def drain_live_for_learning(self, max_messages=None):
        return self.drain_queue(self.live_learning_queue, max_messages=max_messages)

    def drain_file(self, max_messages=None):
        return self.drain_queue(self.file_queue, max_messages=max_messages)

    def drain_websocket(self, max_messages=None):
        return self.drain_queue(self.websocket_queue, max_messages=max_messages)

    def discard_inactive(self, *, live_active, learning_active=True):
        """Discard unused LED input and, for unmanaged callers, learning input."""
        if not learning_active:
            with self._lock:
                if self._learning_input_since is None:
                    self.live_learning_queue.clear()
        if not live_active:
            self.live_visualizer_queue.clear()

    def clear_file(self):
        with self._lock:
            self.file_queue.clear()

    def clear_websocket(self):
        with self._lock:
            self.websocket_queue.clear()

    def snapshot_depths(self):
        with self._lock:
            return {
                "live_input": len(self.live_visualizer_queue),
                "learning_input": len(self.live_learning_queue),
                "midi_file": len(self.file_queue),
                "websocket_input": len(self.websocket_queue),
                "live_forward": len(self.live_forward_queue),
                "scheduled_forward": len(self.scheduled_forward_queue),
                "websocket_publish": len(self.websocket_publish_queue),
            }
