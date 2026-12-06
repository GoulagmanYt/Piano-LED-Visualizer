"""Opt-in browser check using the configured Practice tool and real sockets."""

import asyncio
import os
import threading
from types import SimpleNamespace

import pytest
from flask import jsonify
from werkzeug.serving import make_server

from test_websocket_shutdown import running_server  # noqa: F401
from webinterface import app_state, webinterface


@pytest.mark.skipif(os.environ.get("PLV_E2E_PRACTICE") != "1", reason="opt-in browser and Practice tool")
@pytest.mark.parametrize("running_server", [True], indirect=True)
def test_practice_releases_held_midi_in_the_real_iframe(running_server, monkeypatch):
    browser_api = pytest.importorskip("playwright.sync_api")
    tool_url = os.environ.get("PLV_E2E_PRACTICE_URL", "https://piano-visualizer.pages.dev/")
    page_view = webinterface.view_functions["practice"]
    monkeypatch.setitem(webinterface.view_functions, "practice", lambda: page_view().replace(
        ":8765/learning", f":{running_server.address.port}/learning",
    ))
    monkeypatch.setitem(webinterface.view_functions, "get_settings",
                        lambda: jsonify(practice_tool_url=tool_url))
    monkeypatch.setattr(app_state, "practice_active", False)
    monkeypatch.setattr(app_state, "learning", None)
    ready = threading.Event()
    monkeypatch.setattr(app_state, "midiports", SimpleNamespace(
        add_websocket_midi_message=lambda _: ready.set(),
        clear_websocket_midi_queue=lambda: None,
    ))
    http = make_server("127.0.0.1", 0, webinterface, threaded=True)
    thread = threading.Thread(target=http.serve_forever)
    thread.start()
    press = "midi_eventnote_on channel=1 note=60 velocity=64 time=0"
    release = "midi_eventnote_off channel=1 note=60 velocity=0 time=0"

    async def close_connection():
        clients = tuple(app_state.websocket_midi_clients)
        assert len(clients) == 1
        await clients[0].close()

    try:
        with browser_api.sync_playwright() as pw:
            channel = os.environ.get("PLV_E2E_BROWSER_CHANNEL")
            browser = pw.chromium.launch(channel=channel)
            page = browser.new_page()
            page.add_init_script("""
                window.receivedPracticeMidi = [];
                window.addEventListener('message', event => {
                    if (event.source === window.parent && event.data?.type === 'midi_message') {
                        window.receivedPracticeMidi.push(event.data.data);
                    }
                });
            """)
            page.goto(f"http://127.0.0.1:{http.server_port}/practice")
            iframe = page.locator("#pianoVisualizerIframe")
            iframe.wait_for(state="visible", timeout=30_000)
            frame = iframe.element_handle().content_frame()
            frame.wait_for_url(tool_url)
            frame.wait_for_load_state("domcontentloaded")
            page.wait_for_function("window.practiceWebSocket?.readyState === WebSocket.OPEN")
            page.evaluate("window.practiceWebSocket.send('midi_event note_on')")
            assert ready.wait(2)
            running_server.queue.append(press)
            frame.wait_for_function("midi => receivedPracticeMidi.includes(midi)", arg=press)
            asyncio.run_coroutine_threadsafe(close_connection(), running_server.loop).result(3)
            frame.wait_for_function("midi => receivedPracticeMidi.includes(midi)", arg=release)
            page.wait_for_function("window.practiceWebSocket?.readyState === WebSocket.OPEN", timeout=7_000)
            assert frame.evaluate("receivedPracticeMidi") == [press, release]
            browser.close()
    finally:
        http.shutdown()
        http.server_close()
        thread.join(timeout=3)
