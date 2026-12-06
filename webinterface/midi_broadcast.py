import asyncio

from lib.broadcast_outbox import LearningSummary, MAX_MIDI_BROADCAST_PAYLOAD_BYTES
from lib.log_setup import logger


WEBSOCKET_SEND_TIMEOUT_S = 2.0
MAX_PENDING_MESSAGES = 100


async def close_socket(websocket, **kwargs):
    try:
        async with asyncio.timeout(WEBSOCKET_SEND_TIMEOUT_S):
            await websocket.close(**kwargs)
    except (Exception, asyncio.CancelledError) as error:
        # A cancelled closing handshake must still release the transport.
        transport = getattr(websocket, "transport", None)
        if transport is not None:
            transport.abort()
        if isinstance(error, asyncio.CancelledError):
            raise


class _Writer:
    def __init__(self):
        self.pending = asyncio.Queue(maxsize=MAX_PENDING_MESSAGES)
        self.retained_bytes = 0
        self.task = None


class MidiBroadcaster:
    """Keep ordered delivery and backpressure local to a single connection."""

    def __init__(self, peers, send_timeout=WEBSOCKET_SEND_TIMEOUT_S):
        self.peers = peers
        self.send_timeout = send_timeout
        self._writers = {}
        self._tasks = set()

    def _start(self, coroutine):
        task = asyncio.create_task(coroutine)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def publish(self, messages, peers):
        for message in messages:
            if isinstance(message, LearningSummary):
                payload = message
                size = payload.retained_bytes
            else:
                payload = str(message)
                size = len(payload.encode("utf-8"))
            if size > MAX_MIDI_BROADCAST_PAYLOAD_BYTES:
                # The producer enforces this too, before adding to its outbox.
                continue
            for websocket in peers:
                if websocket not in self.peers:
                    continue
                writer = self._writers.get(websocket)
                if writer is None:
                    writer = self._writers[websocket] = _Writer()
                    writer.task = self._start(self._write(websocket, writer))
                if (writer.pending.full()
                        or writer.retained_bytes + size > MAX_MIDI_BROADCAST_PAYLOAD_BYTES):
                    self._drop(websocket, "queue full")
                    continue
                writer.retained_bytes += size
                writer.pending.put_nowait((payload, size))
            # Give ready writers a turn during a producer burst. A writer
            # waiting on its network socket cannot hold up dispatch.
            await asyncio.sleep(0)

    async def _write(self, websocket, writer):
        try:
            while True:
                payload, size = await writer.pending.get()
                try:
                    async with asyncio.timeout(self.send_timeout):
                        if isinstance(payload, LearningSummary):
                            await websocket.send(payload.fragments(), text=True)
                        else:
                            await websocket.send(payload)
                finally:
                    writer.retained_bytes -= size
                    writer.pending.task_done()
                    del payload
        except TimeoutError:
            self._drop(websocket, "send timed out")
        except Exception:
            self._drop(websocket, "send failed")

    def _retire(self, websocket):
        self.peers.discard(websocket)
        writer = self._writers.pop(websocket, None)
        if writer is None:
            return None
        while not writer.pending.empty():
            _, size = writer.pending.get_nowait()
            writer.retained_bytes -= size
            writer.pending.task_done()
        if writer.task is not asyncio.current_task():
            writer.task.cancel()
        return writer.task

    def _drop(self, websocket, reason):
        writer = self._retire(websocket)
        logger.warning("Dropping WebSocket MIDI client: %s", reason)
        self._start(self._close_after_write(websocket, writer))

    async def _close_after_write(self, websocket, writer):
        if writer is not None:
            await asyncio.gather(writer, return_exceptions=True)
        await close_socket(websocket)

    async def disconnect(self, websocket):
        writer = self._retire(websocket)
        if writer is not None:
            await asyncio.gather(writer, return_exceptions=True)

    async def stop(self):
        for websocket in list(self._writers):
            self._retire(websocket)
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
