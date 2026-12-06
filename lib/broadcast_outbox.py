import asyncio
import json
import threading
from collections import deque
from tempfile import SpooledTemporaryFile
from weakref import finalize


MAX_MIDI_BROADCAST_PAYLOAD_BYTES = 1024 * 1024


MAX_LEARNING_SUMMARY_BYTES = 16 * MAX_MIDI_BROADCAST_PAYLOAD_BYTES
_SUMMARY_FRAGMENT_BYTES = 64 * 1024


class LearningSummary:
    """A shared, disk-backed text message for a large Learning result."""

    # At most two large summaries can be pending or in flight per writer.
    retained_bytes = MAX_MIDI_BROADCAST_PAYLOAD_BYTES // 2

    def __init__(self, stream):
        self._stream = stream
        finalize(self, stream.close)

    async def fragments(self):
        offset = 0
        while True:
            # Each writer tracks its own offset. There is no await between
            # seeking and reading from the shared file.
            self._stream.seek(offset)
            chunk = self._stream.read(_SUMMARY_FRAGMENT_BYTES)
            if not chunk:
                return
            offset += len(chunk)
            yield chunk
            await asyncio.sleep(0)


class BroadcastOutbox:
    """Thread-safe bounded outbox drained by the WebSocket event loop."""

    def __init__(self, maxlen=4096, max_bytes=2 * MAX_MIDI_BROADCAST_PAYLOAD_BYTES):
        self._items = deque(maxlen=maxlen)
        self._max_bytes = max_bytes
        self._retained_bytes = 0
        self._lock = threading.Lock()
        self.dropped = 0

    def append(self, item):
        return self._append(item, len(str(item).encode("utf-8")))

    def append_learning_summary(self, summary):
        stream = SpooledTemporaryFile(max_size=_SUMMARY_FRAGMENT_BYTES)
        keep_stream = False
        try:
            size = 0
            # ASCII-escaped UTF-8 keeps every fragment a valid text fragment.
            for part in json.JSONEncoder(ensure_ascii=True).iterencode(summary):
                data = part.encode("ascii")
                size += len(data)
                if size > MAX_LEARNING_SUMMARY_BYTES:
                    with self._lock:
                        self.dropped += 1
                    return False
                stream.write(data)

            if size <= _SUMMARY_FRAGMENT_BYTES:
                stream.seek(0)
                return self.append(stream.read().decode("ascii"))
            keep_stream = True
            return self._append(LearningSummary(stream), LearningSummary.retained_bytes)
        finally:
            if not keep_stream:
                stream.close()

    def _append(self, item, size):
        with self._lock:
            if size > min(self._max_bytes, MAX_MIDI_BROADCAST_PAYLOAD_BYTES) or self._items.maxlen == 0:
                self.dropped += 1
                return False
            while self._items and (
                len(self._items) == self._items.maxlen or self._retained_bytes + size > self._max_bytes
            ):
                _, old_size = self._items.popleft()
                self._retained_bytes -= old_size
                self.dropped += 1
            self._items.append((item, size))
            self._retained_bytes += size
            return True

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
