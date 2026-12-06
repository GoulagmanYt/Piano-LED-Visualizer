import threading
from collections import deque


MAX_MIDI_BROADCAST_PAYLOAD_BYTES = 1024 * 1024

class BroadcastOutbox:
    """Thread-safe bounded outbox drained by the WebSocket event loop."""

    def __init__(self, maxlen=4096, max_bytes=2 * MAX_MIDI_BROADCAST_PAYLOAD_BYTES):
        self._items = deque(maxlen=maxlen)
        self._max_bytes = max_bytes
        self._retained_bytes = 0
        self._lock = threading.Lock()
        self.dropped = 0

    def append(self, item):
        size = len(str(item).encode("utf-8"))
        with self._lock:
            if size > min(self._max_bytes, MAX_MIDI_BROADCAST_PAYLOAD_BYTES) or self._items.maxlen == 0:
                self.dropped += 1
                return
            while self._items and (
                len(self._items) == self._items.maxlen or self._retained_bytes + size > self._max_bytes
            ):
                _, old_size = self._items.popleft()
                self._retained_bytes -= old_size
                self.dropped += 1
            self._items.append((item, size))
            self._retained_bytes += size

    def drain(self):
        with self._lock:
            items = [item for item, _ in self._items]
            self._items.clear()
            self._retained_bytes = 0
        return items

    def clear(self):
        with self._lock:
            self._items.clear()
            self._retained_bytes = 0

    def __len__(self):
        with self._lock:
            return len(self._items)
