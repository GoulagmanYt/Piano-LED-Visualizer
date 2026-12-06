import asyncio
import json
import threading
from contextlib import AsyncExitStack
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import webinterface as web_mod
from lib.broadcast_outbox import BroadcastOutbox
from webinterface.midi_broadcast import MidiBroadcaster


@pytest.fixture
def running_server(monkeypatch, request):
    entered = threading.Event()
    closed = threading.Event()
    broadcast_closed = threading.Event()
    errors = []
    address = SimpleNamespace(port=None, host=None)
    real_serve = web_mod.websockets.serve
    real_broadcast = web_mod.broadcast_midi_to_clients
    use_network = getattr(request, "param", False)
    loop = asyncio.new_event_loop()
    loop.set_exception_handler(lambda _loop, context: errors.append(context))

    class Server:
        def __init__(self, handler, host, _port, **options):
            self.handler = handler
            address.host = host
            self.options = options
            self.server = None

        async def __aenter__(self):
            if use_network:
                self.server = await real_serve(self.handler, address.host, 0, **self.options)
                address.port = self.server.sockets[0].getsockname()[1]
            entered.set()
            return self

        async def __aexit__(self, *_args):
            if self.server is not None:
                self.server.close()
                await self.server.wait_closed()
            # Closing real WebSocket connections also needs event-loop turns.
            await asyncio.sleep(0)
            closed.set()

    async def broadcast(event, **kwargs):
        try:
            await real_broadcast(event, **kwargs)
        finally:
            broadcast_closed.set()

    queue = web_mod.WakeableDeque()
    monkeypatch.setattr(web_mod.webinterface, "websocket_midi_send", queue)
    monkeypatch.setattr(web_mod.app_state, "usersettings", SimpleNamespace(get_setting_value=lambda _key: "127.0.0.1"))
    monkeypatch.setattr(web_mod.app_state, "websocket_midi_clients", set())
    monkeypatch.setattr(web_mod.websockets, "serve", Server)
    monkeypatch.setattr(web_mod, "broadcast_midi_to_clients", broadcast)

    def run():
        try:
            web_mod.start_server(loop)
        except (RuntimeError, asyncio.CancelledError) as error:
            errors.append(error)

    thread = threading.Thread(target=run)
    thread.start()
    try:
        assert entered.wait(2)
        yield SimpleNamespace(loop=loop, thread=thread, errors=errors,
                              closed=closed, broadcast_closed=broadcast_closed, queue=queue, address=address)
    finally:
        if thread.is_alive():
            web_mod.stop_server(loop)
            if not loop.is_closed():
                loop.call_soon_threadsafe(lambda: None)
            thread.join(2)
        # Recover the old implementation's stopped but unclosed loop on failure.
        if not thread.is_alive() and not loop.is_closed():
            pending = asyncio.all_tasks(loop)
            for task in pending:
                task.cancel()
            loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            loop.close()


def test_external_stop_waits_for_server_cleanup_without_thread_exception(running_server):
    state = running_server
    web_mod.stop_server(state.loop)
    if not state.loop.is_closed():
        state.loop.call_soon_threadsafe(lambda: None)
    state.thread.join(2)
    assert not state.thread.is_alive()
    assert state.errors == []
    assert state.closed.is_set()
    assert state.broadcast_closed.is_set()
    assert state.loop.is_closed()


def test_stop_from_server_loop_does_not_join_its_own_thread(running_server):
    state = running_server
    state.loop.call_soon_threadsafe(web_mod.stop_server, state.loop)
    state.thread.join(2)
    assert not state.thread.is_alive()
    assert state.errors == []
    assert state.closed.is_set()


def test_repeated_stop_after_loop_has_closed_is_harmless(running_server):
    state = running_server
    web_mod.stop_server(state.loop)
    if not state.loop.is_closed():
        state.loop.call_soon_threadsafe(lambda: None)
    state.thread.join(2)
    web_mod.stop_server(state.loop)
    assert state.errors == []


def test_stop_before_server_thread_starts_is_not_lost(monkeypatch):
    loop = asyncio.new_event_loop()
    monkeypatch.setattr(web_mod.webinterface, "websocket_midi_send", Mock())
    monkeypatch.setattr(web_mod.app_state, "usersettings", SimpleNamespace(get_setting_value=lambda _key: "127.0.0.1"))
    serve = Mock(side_effect=AssertionError("a stopped server must not listen"))
    monkeypatch.setattr(web_mod.websockets, "serve", serve)
    try:
        web_mod.stop_server(loop)
        web_mod.start_server(loop)
        serve.assert_not_called()
        assert loop.is_closed()
    finally:
        if not loop.is_closed():
            loop.close()


@pytest.mark.parametrize("running_server", [True], indirect=True)
def test_stop_closes_an_actual_websocket_connection(running_server):
    state = running_server

    async def connect_and_stop():
        async with web_mod.websockets.connect(f"ws://127.0.0.1:{state.address.port}/learning") as client:
            assert await asyncio.to_thread(web_mod.stop_server, state.loop)
            await asyncio.wait_for(client.wait_closed(), timeout=2)
            assert client.close_code in (1000, 1001)

    asyncio.run(connect_and_stop())
    assert state.errors == []
    assert state.closed.is_set()
    assert state.loop.is_closed()


@pytest.mark.parametrize("running_server", [True], indirect=True)
@pytest.mark.parametrize(("origin", "override", "allowed"), [
    (None, False, True),
    ("http://127.0.0.1:8080", False, True),
    ("http://other.example", False, False),
    ("http://[", False, False),
    ("http://other.example", True, True),
])
def test_learning_route_checks_origin_and_midi_shape(running_server, monkeypatch, origin, override, allowed):
    monkeypatch.delenv("PLV_ALLOW_CROSS_SITE", raising=False)
    if override:
        monkeypatch.setenv("PLV_ALLOW_CROSS_SITE", "1")
    received = []
    done = threading.Event()
    valid = ["midi_event note_on note=60", "note_off note=60", "control_change control=64 value=0"]

    def parse(message):
        received.append(message)
        if message == valid[-1]:
            done.set()

    monkeypatch.setattr(web_mod.app_state, "midiports", SimpleNamespace(add_websocket_midi_message=parse))
    address = running_server.address
    assert address.host == "127.0.0.1"

    async def exchange():
        async with web_mod.websockets.connect(f"ws://127.0.0.1:{address.port}/learning", origin=origin) as client:
            if not allowed:
                await asyncio.wait_for(client.wait_closed(), timeout=2)
                assert client.close_code == 1008
                return
            for invalid in [None, 42, False, [], {"note": 60}, "x" * 4097]:
                await client.send(json.dumps({"type": "midi_message", "data": invalid}))
            await client.send(b"midi_event note_on note=60")
            await client.send(valid[0])
            await client.send(json.dumps({"type": "midi_message", "data": valid[1]}))
            await client.send(valid[2])
            assert await asyncio.to_thread(done.wait, 2)

    asyncio.run(exchange())
    assert received == (valid if allowed else [])
    assert running_server.errors == []


@pytest.mark.parametrize("running_server", [True], indirect=True)
def test_websocket_connection_and_message_limits(running_server, monkeypatch):
    monkeypatch.setattr(web_mod, "MAX_WEBSOCKET_CLIENTS", 2)
    monkeypatch.setattr(web_mod, "WEBSOCKET_MESSAGES_PER_SECOND", 4)
    url = f"ws://127.0.0.1:{running_server.address.port}/learning"

    async def exercise_limits():
        async with AsyncExitStack() as stack:
            healthy = await stack.enter_async_context(web_mod.websockets.connect(url))
            flooding = await stack.enter_async_context(web_mod.websockets.connect(url))
            async with web_mod.websockets.connect(url) as excess:
                await asyncio.wait_for(excess.wait_closed(), timeout=2)
                assert excess.close_code == 1013
            for _ in range(5):
                await flooding.send("invalid")
            await asyncio.wait_for(flooding.wait_closed(), timeout=2)
            assert flooding.close_code == 1008
            await healthy.send("invalid")
            assert healthy.close_code is None
            await healthy.send("x" * (web_mod.MAX_WEBSOCKET_FRAME_BYTES + 1))
            await asyncio.wait_for(healthy.wait_closed(), timeout=2)
            assert healthy.close_code == 1009

    asyncio.run(exercise_limits())
    assert running_server.errors == []


@pytest.mark.parametrize("running_server", [True], indirect=True)
def test_learning_delivers_a_large_summary_as_one_text_message(running_server, monkeypatch):
    outbox = BroadcastOutbox()
    summary = {"type": "session_summary", "score": 900, "timing_r": [[1.75, -0.02]] * 90_000}
    assert len(json.dumps(summary).encode()) > 1024 * 1024
    connected = threading.Event()
    monkeypatch.setattr(web_mod.app_state, "learning", SimpleNamespace(socket_send=outbox))
    monkeypatch.setattr(web_mod.app_state, "midiports", SimpleNamespace(
        add_websocket_midi_message=lambda _: connected.set(),
    ))
    url = f"ws://127.0.0.1:{running_server.address.port}/learning"

    async def receive_summary():
        async with web_mod.websockets.connect(url, max_size=4 * 1024 * 1024) as client:
            await client.send("midi_event note_on")
            assert await asyncio.to_thread(connected.wait, 2)
            assert outbox.append_learning_summary(summary)
            outbox.append("after summary")
            message = await asyncio.wait_for(client.recv(), 3)
            assert isinstance(message, str)
            assert json.loads(message) == summary
            assert await asyncio.wait_for(client.recv(), 2) == "after summary"

    asyncio.run(receive_summary())
    assert running_server.errors == []


@pytest.mark.parametrize("running_server", [True], indirect=True)
def test_opening_handshakes_count_toward_the_transport_limit(running_server, monkeypatch):
    monkeypatch.setattr(web_mod, "MAX_WEBSOCKET_TRANSPORTS", 2)
    address = running_server.address

    async def hold_handshakes():
        _, first = await asyncio.open_connection(address.host, address.port)
        second = third = None
        try:
            _, second = await asyncio.open_connection(address.host, address.port)
            reader, third = await asyncio.open_connection(address.host, address.port)
            try:
                assert await asyncio.wait_for(reader.read(1), 2) == b""
            except ConnectionResetError:
                pass  # The excess transport can close with a reset on Windows.
        finally:
            for writer in (first, second, third):
                if writer is not None:
                    writer.close()
                    try:
                        await writer.wait_closed()
                    except ConnectionResetError:
                        pass

    asyncio.run(hold_handshakes())
    assert running_server.errors == []


@pytest.mark.parametrize("running_server", [True], indirect=True)
def test_reconnecting_learning_client_starts_with_live_delivery(running_server, monkeypatch):
    seen = threading.Event()
    outbox = BroadcastOutbox()
    monkeypatch.setattr(web_mod.app_state, "practice_active", True)
    monkeypatch.setattr(web_mod.app_state, "learning", SimpleNamespace(socket_send=outbox))
    monkeypatch.setattr(
        web_mod.app_state, "midiports", SimpleNamespace(add_websocket_midi_message=lambda _: seen.set()),
    )
    state = running_server
    url = f"ws://127.0.0.1:{state.address.port}/learning"

    async def publish_during_disconnect():
        async with asyncio.timeout(2):
            while web_mod.app_state.websocket_midi_clients:
                await asyncio.sleep(0)
        state.queue.append("old practice")
        outbox.append("old learning")

    async def reconnect():
        async with web_mod.websockets.connect(url) as first:
            await first.send("midi_event note_on")
            assert await asyncio.to_thread(seen.wait, 2)
            state.queue.append("initial")
            assert await asyncio.wait_for(first.recv(), 2) == "initial"
        seen.clear()
        await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(publish_during_disconnect(), state.loop))
        async with web_mod.websockets.connect(url) as second:
            await second.send("midi_event note_off")
            assert await asyncio.to_thread(seen.wait, 2)
            state.queue.append("fresh practice")
            outbox.append("fresh learning")
            assert await asyncio.wait_for(second.recv(), 2) == "fresh practice"
            assert await asyncio.wait_for(second.recv(), 2) == "fresh learning"

    asyncio.run(reconnect())
    assert running_server.errors == []


@pytest.mark.parametrize("running_server", [True], indirect=True)
def test_ledemu_still_sends_settings_and_frames(running_server, monkeypatch):
    pixels = [0x123456, 0]
    strip = SimpleNamespace(getPixels=lambda: pixels)
    ledstrip = SimpleNamespace(led_gamma=2.2, reverse=False, WEBEMU_FPS=60, strip=strip)
    monkeypatch.setattr(web_mod.app_state, "ledstrip", ledstrip)
    monkeypatch.setattr(web_mod.app_state, "ledemu_pause", False)
    url = f"ws://127.0.0.1:{running_server.address.port}/ledemu"

    async def read_frames():
        async with web_mod.websockets.connect(url) as client:
            assert json.loads(await asyncio.wait_for(client.recv(), 2)) == {
                "settings": {"gamma": 2.2, "reverse": False},
            }
            assert json.loads(await asyncio.wait_for(client.recv(), 2)) == {"leds": pixels}

    asyncio.run(read_frames())
    assert running_server.errors == []


def test_disconnect_and_stop_cancel_pending_writes_and_stalled_closes():
    class StalledSocket:
        def __init__(self):
            self.sent = asyncio.Event()
            self.send_cancelled = asyncio.Event()
            self.closing = asyncio.Event()
            self.close_cancelled = asyncio.Event()
            self.transport_aborted = asyncio.Event()
            self.transport = SimpleNamespace(abort=self.transport_aborted.set)

        async def send(self, _message):
            self.sent.set()
            try:
                await asyncio.Future()
            finally:
                self.send_cancelled.set()

        async def close(self):
            self.closing.set()
            try:
                await asyncio.Future()
            finally:
                self.close_cancelled.set()

    async def exercise_cleanup():
        disconnected, overflowing, pending = StalledSocket(), StalledSocket(), StalledSocket()
        broadcaster = MidiBroadcaster({disconnected, overflowing, pending})
        await broadcaster.publish(["first", "second"], (disconnected, overflowing, pending))
        assert all(ws.sent.is_set() for ws in (disconnected, overflowing, pending))
        await broadcaster.disconnect(disconnected)
        assert disconnected.send_cancelled.is_set()
        await broadcaster.publish(["overflow"] * 100, (overflowing,))
        await asyncio.wait_for(overflowing.closing.wait(), 1)
        assert overflowing.send_cancelled.is_set()
        await asyncio.wait_for(broadcaster.stop(), 1)
        assert overflowing.close_cancelled.is_set()
        assert overflowing.transport_aborted.is_set()
        assert pending.send_cancelled.is_set()
        assert broadcaster.peers == set()

    asyncio.run(exercise_cleanup())
