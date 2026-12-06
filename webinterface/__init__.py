from flask import Flask
import asyncio
import os
import threading
from urllib.parse import urlsplit
import websockets
from websockets.asyncio.server import ServerConnection
from lib.functions import get_ip_address
import json
from collections import deque
from lib.log_setup import logger
from webinterface.midi_broadcast import MidiBroadcaster, WEBSOCKET_SEND_TIMEOUT_S, close_socket

UPLOAD_FOLDER = 'Songs/'

webinterface = Flask(__name__,
                     static_folder='static',
                     template_folder='templates')
webinterface.config['TEMPLATES_AUTO_RELOAD'] = True
webinterface.config['UPLOAD_FOLDER'] = UPLOAD_FOLDER
webinterface.config['MAX_CONTENT_LENGTH'] = 32 * 1000 * 1000
webinterface.json.sort_keys = False

MAX_WEBSOCKET_CLIENTS = 8
MAX_WEBSOCKET_TRANSPORTS = 16
MAX_WEBSOCKET_FRAME_BYTES = 8192
WEBSOCKET_MESSAGES_PER_SECOND = 256
BROADCAST_POLL_INTERVAL_S = 0.01  # fallback poll, still needed for the learning outbox


class WakeableDeque(deque):
    """deque whose appends wake the websocket broadcast loop immediately.

    The loop used to sleep 10 ms between polls, adding up to 10 ms to every
    practice-mode echo. Appends now schedule a single event.set() on the
    websocket loop (coalesced while a wake-up is already pending).
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._wake_target = None
        self._wake_pending = False

    def attach_wakeup(self, loop, event):
        self._wake_pending = False
        self._wake_target = (loop, event)

    def detach_wakeup(self):
        self._wake_target = None
        self._wake_pending = False

    def consume_wakeup(self):
        """Called by the consumer right before it drains the queue."""
        self._wake_pending = False

    def append(self, item):
        super().append(item)
        target = self._wake_target
        if target is None or self._wake_pending:
            return
        loop, event = target
        self._wake_pending = True
        try:
            loop.call_soon_threadsafe(event.set)
        except RuntimeError:  # loop already closed (shutdown)
            self._wake_pending = False


webinterface.socket_input = []
webinterface.websocket_midi_send = WakeableDeque(maxlen=100)  # Thread-safe queue for MIDI messages to send to websocket clients
webinterface.websocket_midi_send_lock = None  # Lock for synchronizing async consumers (initialized in start_server)


# State container to hold app components
class AppState:
    def __init__(self):
        self.usersettings = None
        self.ledsettings = None
        self.ledstrip = None
        self.learning = None
        self.saving = None
        self.midiports = None
        self.menu = None
        self.hotspot = None
        self.platform = None
        self.state_manager = None
        self.playback_scheduler = None
        self.ledemu_clients = set()  # Track active LED emulator clients
        self.ledemu_pause = False
        self.runtime_ready = True
        self.profile_manager = None
        self.current_profile_id = None
        # Currently selected profile id (set by web UI); None if not selected
        self.practice_active = False  # Track when practice tab is active
        self.websocket_midi_clients = set()  # Track active websocket MIDI clients


# Create a single instance of AppState
app_state = AppState()


def websocket_origin_allowed(headers):
    """Match browser hostnames across ports. Native clients may omit Origin."""
    if os.environ.get("PLV_ALLOW_CROSS_SITE") == "1":
        return True
    try:
        origin = headers.get("Origin")
        if origin is None:
            return True
        origin_url = urlsplit(origin)
        request_url = urlsplit("//" + headers.get("Host", ""))
        return (
            origin_url.scheme in ("http", "https")
            and origin_url.hostname is not None
            and origin_url.hostname == request_url.hostname
        )
    except (LookupError, ValueError):
        return False


async def reject_foreign_origin(websocket):
    """Close the connection and return True if it comes from another site."""
    request = getattr(websocket, "request", None)
    headers = getattr(request, "headers", None)
    if headers is None:
        headers = getattr(websocket, "request_headers", None)
    if headers is None or websocket_origin_allowed(headers):
        return False
    logger.warning("Refused WebSocket connection from a foreign or invalid origin")
    await close_socket(websocket, code=1008, reason="origin not allowed")
    return True


def _learning_outbox():
    return getattr(app_state.learning, "socket_send", None)


def _drain_broadcast_messages(queue):
    messages = []
    if app_state.practice_active:
        for _ in range(len(queue)):
            messages.append(queue.popleft())

    learning = _learning_outbox()
    if learning is not None:
        if hasattr(learning, "drain"):
            messages.extend(learning.drain())
        elif learning:
            messages.extend(learning[:])
            del learning[:]
    return messages


class _IncomingBudget:
    def __init__(self):
        self.clock = asyncio.get_running_loop().time
        self.last = self.clock()
        self.tokens = WEBSOCKET_MESSAGES_PER_SECOND

    def allow_message(self):
        now = self.clock()
        self.tokens = min(
            WEBSOCKET_MESSAGES_PER_SECOND,
            self.tokens + (now - self.last) * WEBSOCKET_MESSAGES_PER_SECOND,
        )
        self.last = now
        if self.tokens < 1:
            return False
        self.tokens -= 1
        return True


def _midi_text(message):
    # MidiPorts imports webinterface lazily; use the parser's text bound.
    from lib.midiports import WEBSOCKET_MIDI_MAX_TEXT_LENGTH

    if not isinstance(message, str):
        return None
    if message.lstrip().startswith("{"):
        try:
            wrapper = json.loads(message)
        except (ValueError, RecursionError):
            return None
        if not isinstance(wrapper, dict) or wrapper.get("type") != "midi_message":
            return None
        message = wrapper.get("data")
    elif not message.startswith("midi_event"):
        parts = message.split(maxsplit=1)
        if not parts or parts[0] not in ("note_on", "note_off", "control_change"):
            return None
    if isinstance(message, str) and 0 < len(message) <= WEBSOCKET_MIDI_MAX_TEXT_LENGTH:
        return message
    return None


async def broadcast_midi_to_clients(
    wake_event=None, send_timeout=WEBSOCKET_SEND_TIMEOUT_S, *, broadcaster=None
):
    """Dispatch producer batches and leave network sends to connection writers."""
    broadcaster = broadcaster or MidiBroadcaster(app_state.websocket_midi_clients, send_timeout)
    try:
        while True:
            queue = webinterface.websocket_midi_send
            if wake_event is None:
                await asyncio.sleep(BROADCAST_POLL_INTERVAL_S)
            else:
                try:
                    async with asyncio.timeout(BROADCAST_POLL_INTERVAL_S):
                        await wake_event.wait()
                except TimeoutError:
                    pass
                wake_event.clear()
                consume = getattr(queue, "consume_wakeup", None)
                if consume is not None:
                    consume()

            peers = tuple(broadcaster.peers)
            if peers:
                await broadcaster.publish(_drain_broadcast_messages(queue), peers)
    finally:
        await broadcaster.stop()


def start_server(loop):
    loop._plv_server_thread = threading.current_thread()
    if getattr(loop, "_plv_stop_requested", False):
        loop.close()
        return

    broadcaster = MidiBroadcaster(app_state.websocket_midi_clients)
    active_connections = set()
    transports = set()

    class LimitedConnection(ServerConnection):
        def connection_made(self, transport):
            # Include handshakes and closing connections in the TCP limit.
            if len(transports) >= MAX_WEBSOCKET_TRANSPORTS:
                transport.abort()
                return
            transports.add(self)
            super().connection_made(transport)

        def connection_lost(self, exc):
            if self in transports:
                transports.remove(self)
                super().connection_lost(exc)

    async def learning(websocket):
        if not broadcaster.peers:
            # A new subscriber starts with live messages, not an old session.
            if app_state.practice_active:
                webinterface.websocket_midi_send.clear()
            outbox = _learning_outbox()
            if outbox is not None:
                outbox.clear()
        broadcaster.peers.add(websocket)
        budget = _IncomingBudget()
        reported_invalid = False
        try:
            async for message in websocket:
                if websocket not in broadcaster.peers:
                    return
                if not budget.allow_message():
                    await close_socket(websocket, code=1008, reason="message rate exceeded")
                    return
                if message == "Connection Established":
                    continue
                text = _midi_text(message)
                if text is not None and app_state.midiports is not None:
                    app_state.midiports.add_websocket_midi_message(text)
                elif text is None and not reported_invalid:
                    reported_invalid = True
                    logger.warning("Rejected WebSocket MIDI message with invalid framing")
                await asyncio.sleep(0)
        except websockets.exceptions.ConnectionClosed:
            pass
        finally:
            await broadcaster.disconnect(websocket)

    def is_connection_closed(ws):
        if hasattr(ws, "closed"):
            return ws.closed
        state = getattr(ws, "state", None)
        if state is not None:
            return state.name in ("CLOSED", "CLOSING")
        return False

    async def ledemu_recv(websocket):
        budget = _IncomingBudget()
        async for message in websocket:
            if not budget.allow_message():
                await close_socket(websocket, code=1008, reason="message rate exceeded")
                return
            try:
                msg = json.loads(message) if isinstance(message, str) else None
            except (ValueError, RecursionError):
                msg = None
            cmd = msg.get("cmd") if isinstance(msg, dict) else None
            if cmd == "pause":
                app_state.ledemu_pause = True
            elif cmd == "resume":
                app_state.ledemu_pause = False
            await asyncio.sleep(0)

    async def ledemu(websocket):
        app_state.ledemu_clients.add(websocket)
        try:
            ledstrip = app_state.ledstrip
            settings = {"gamma": ledstrip.led_gamma, "reverse": ledstrip.reverse}
            async with asyncio.timeout(WEBSOCKET_SEND_TIMEOUT_S):
                await websocket.send(json.dumps({"settings": settings}))

            previous_leds = None
            while not is_connection_closed(websocket):
                await asyncio.sleep(1 / ledstrip.WEBEMU_FPS)
                if app_state.ledemu_pause or is_connection_closed(websocket):
                    continue
                current_leds = ledstrip.strip.getPixels()
                if previous_leds != current_leds:
                    async with asyncio.timeout(WEBSOCKET_SEND_TIMEOUT_S):
                        await websocket.send(json.dumps({"leds": current_leds}))
                    previous_leds = list(current_leds)
        finally:
            app_state.ledemu_clients.discard(websocket)

    async def handler(websocket):
        if await reject_foreign_origin(websocket):
            return
        if len(active_connections) >= MAX_WEBSOCKET_CLIENTS:
            await close_socket(websocket, code=1013, reason="server busy")
            return
        active_connections.add(websocket)
        try:
            request = getattr(websocket, "request", None)
            path = request.path if request is not None else websocket.path
            if path == "/learning":
                await learning(websocket)
            elif path == "/ledemu":
                tasks = [asyncio.create_task(ledemu(websocket)), asyncio.create_task(ledemu_recv(websocket))]
                try:
                    done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                    for task in done:
                        task.result()
                finally:
                    for task in tasks:
                        task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
        except (websockets.exceptions.ConnectionClosed, TimeoutError):
            pass
        except Exception:
            logger.exception("Unexpected WebSocket handler error")
        finally:
            active_connections.discard(websocket)

    async def main():
        wake_event = asyncio.Event()
        webinterface.websocket_midi_send.attach_wakeup(loop, wake_event)
        listen_ip = app_state.usersettings.get_setting_value("web_listen_ip") or "0.0.0.0"
        show_ip = str(get_ip_address()) if listen_ip == "0.0.0.0" else listen_ip
        logger.info("WebSocket listening on: %s:8765", show_ip)

        async with websockets.serve(
            handler, listen_ip, 8765, max_size=MAX_WEBSOCKET_FRAME_BYTES,
            max_queue=16, write_limit=32768, backlog=16, open_timeout=5,
            close_timeout=WEBSOCKET_SEND_TIMEOUT_S, create_connection=LimitedConnection,
        ):
            broadcast_task = asyncio.create_task(broadcast_midi_to_clients(wake_event, broadcaster=broadcaster))
            try:
                await asyncio.Future()
            finally:
                broadcast_task.cancel()
                await asyncio.gather(broadcast_task, return_exceptions=True)

    asyncio.set_event_loop(loop)
    task = loop.create_task(main())
    loop._plv_server_task = task
    if getattr(loop, "_plv_stop_requested", False):
        task.cancel()
    try:
        loop.run_until_complete(task)
    except asyncio.CancelledError:
        pass  # An explicit stop cancels the owner and exits websockets.serve.
    finally:
        webinterface.websocket_midi_send.detach_wakeup()
        pending = asyncio.all_tasks(loop)
        for pending_task in pending:
            pending_task.cancel()
        loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
        loop.run_until_complete(loop.shutdown_asyncgens())
        loop.close()


# Stop the WebSocket server and cancel pending tasks on shutdown
def stop_server(loop):
    if loop.is_closed():
        return True
    if not getattr(loop, "_plv_stop_requested", False):
        loop._plv_stop_requested = True

        def cancel_owner():
            task = getattr(loop, "_plv_server_task", None)
            if task is not None:
                task.cancel()

        try:
            loop.call_soon_threadsafe(cancel_owner)
        except RuntimeError:
            if not loop.is_closed():
                raise
    owner = getattr(loop, "_plv_server_thread", None)
    if owner is not None and owner is not threading.current_thread():
        owner.join(timeout=5)
        return not owner.is_alive()
    return loop.is_closed()


# Import views after app is defined to avoid circular imports
from webinterface import views, views_api
