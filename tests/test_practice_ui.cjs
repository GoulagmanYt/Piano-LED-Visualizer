const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { test } = require('node:test');
const { runInNewContext } = require('node:vm');

const template = fs.readFileSync(path.join(__dirname, '../webinterface/templates/practice.html'), 'utf8');
const script = template.match(/<script>([\s\S]*?)<\/script>/)[1];
const index = fs.readFileSync(path.join(__dirname, '../webinterface/templates/index.html'), 'utf8');
const indexSocketScript = [...index.matchAll(/<script>([\s\S]*?)<\/script>/g)]
    .map(match => match[1]).find(source => source.includes('function establish_socket_connection'));
const toolOrigin = 'http://localhost:5500';

function renderPractice({ sharedSocket = false, mainPage = false } = {}) {
    const sockets = [];
    const posted = [];
    const navigation = [];
    const timers = new Map();
    let nextTimer = 0;
    let now = 0;
    class Socket extends EventTarget {
        static CONNECTING = 0;
        static OPEN = 1;
        static CLOSING = 2;
        static CLOSED = 3;

        constructor(url) {
            super();
            this.url = url;
            this.readyState = Socket.CONNECTING;
            this.sent = [];
            sockets.push(this);
        }

        open() {
            this.readyState = Socket.OPEN;
            this.dispatchEvent(new Event('open'));
        }

        receive(data) {
            this.dispatchEvent(new MessageEvent('message', { data }));
        }

        send(data) {
            this.sent.push(data);
        }

        close() {
            this.readyState = Socket.CLOSED;
            this.dispatchEvent(new Event('close'));
        }
    }

    const contentWindow = {
        postMessage({ type, data }, origin) {
            posted.push([type, data, origin]);
        },
    };
    const iframe = Object.assign(new EventTarget(), { contentWindow, style: {} });
    const elements = {
        pianoVisualizerIframe: iframe,
        'practice-loading': { style: {} },
    };
    const document = Object.assign(new EventTarget(), {
        readyState: 'complete',
        getElementById(id) { return elements[id]; },
    });
    const window = Object.assign(new EventTarget(), {
        location: { hostname: 'piano.local', search: '' },
        loadAjax(subpage) { navigation.push(subpage); },
    });
    if (sharedSocket) {
        window.mainWebSocket = new Socket('ws://piano.local:8765/learning');
        window.mainWebSocket.open();
    }

    const globals = {
        window, document, WebSocket: Socket, URL, URLSearchParams,
        localStorage: { getItem() { return null; } },
        console: { log() {}, warn() {}, error() {} },
        fetch: async () => ({ status: 200, json: async () => ({ practice_tool_url: toolOrigin + '/app' }) }),
        setTimeout(callback, delay) {
            const id = ++nextTimer;
            timers.set(id, { callback, at: now + delay });
            return id;
        },
        clearTimeout(id) { timers.delete(id); },
    };
    if (mainPage) runInNewContext(indexSocketScript, globals);

    function run() {
        runInNewContext(script, globals);
    }

    async function advance(ms) {
        const end = now + ms;
        for (;;) {
            const next = Array.from(timers).sort((a, b) => a[1].at - b[1].at)[0];
            if (!next || next[1].at > end) break;
            const [id, timer] = next;
            now = timer.at;
            timers.delete(id);
            timer.callback();
            await new Promise(setImmediate);
        }
        now = end;
    }

    run();
    return { advance, contentWindow, iframe, navigation, posted, run, sockets, window };
}

test('a disconnect releases only notes still held in the iframe and reconnects after three seconds', async () => {
    const page = renderPractice();
    await page.advance(150);
    const first = page.sockets[0];
    first.open();
    assert.equal(first.url, 'ws://piano.local:8765/learning');

    page.iframe.contentWindow = null;
    first.receive('midi_eventnote_on channel=0 note=59 velocity=70 time=0');
    page.iframe.contentWindow = page.contentWindow;
    const relayed = [
        'midi_eventnote_on channel=0 note=60 velocity=70 time=0',
        'midi_eventnote_on channel=3 note=60 velocity=90 time=0',
        'midi_eventnote_on channel=0 note=61 velocity=70 time=0',
        'midi_eventnote_off channel=0 note=61 velocity=80 time=0',
        'midi_eventnote_on channel=0 note=62 velocity=70 time=0',
        'midi_eventnote_on channel=0 note=62 velocity=0 time=0',
        'midi_eventcontrol_change channel=0 control=1 value=37 time=0',
    ];
    for (const data of relayed) first.receive(data);
    assert.deepEqual(page.posted.splice(0), relayed.map(data => ['midi_message', data, toolOrigin]));

    first.close();
    assert.deepEqual(page.posted.splice(0), [
        ['midi_message', 'midi_eventnote_off channel=0 note=60 velocity=0 time=0', toolOrigin],
        ['midi_message', 'midi_eventnote_off channel=3 note=60 velocity=0 time=0', toolOrigin],
    ]);
    await page.advance(2999);
    assert.equal(page.sockets.length, 1);
    await page.advance(1);
    assert.equal(page.sockets.length, 2);
    assert.equal(page.window.mainWebSocket, page.sockets[1]);
    assert.deepEqual(page.posted, []);
});

test('a stale close leaves the replacement connection and its held notes intact', async () => {
    const page = renderPractice();
    await page.advance(150);
    const first = page.sockets[0];
    first.open();
    first.close();
    await page.advance(3000);
    const replacement = page.sockets[1];
    replacement.open();
    replacement.receive('midi_eventnote_on channel=8 note=68 velocity=45 time=0');
    page.posted.length = 0;

    first.dispatchEvent(new Event('close'));
    first.receive('midi_eventnote_on channel=0 note=57 velocity=70 time=0');
    assert.equal(page.window.mainWebSocket, replacement);
    assert.equal(page.window.practiceWebSocket, replacement);
    assert.deepEqual(page.posted, []);
    await page.advance(3000);
    assert.equal(page.sockets.length, 2);
    replacement.close();
    assert.deepEqual(page.posted, [
        ['midi_message', 'midi_eventnote_off channel=8 note=68 velocity=0 time=0', toolOrigin],
    ]);
});

test('a practice reconnect keeps the main page learning handlers on the shared socket', async () => {
    const page = renderPractice({ mainPage: true });
    await page.advance(150);
    assert.equal(page.sockets.length, 1);
    const first = page.sockets[0];
    first.open();
    first.close();
    await page.advance(3000);
    assert.equal(page.sockets.length, 2);

    const next = page.sockets[1];
    next.open();
    const seenScores = [];
    page.window.handleScoreUpdate = data => seenScores.push(data.score);
    next.receive('{"type":"score_update","score":42}');
    const note = 'midi_eventnote_on channel=0 note=60 velocity=70 time=0';
    next.receive(note);
    first.dispatchEvent(new Event('close'));
    first.receive('{"type":"score_update","score":0}');
    await page.advance(5000);
    assert.equal(page.sockets.length, 2);
    assert.equal(page.window.mainWebSocket, next);
    assert.deepEqual(seenScores, [42]);
    assert.deepEqual(page.posted, [['midi_message', note, toolOrigin]]);
});

test('AJAX cleanup releases held notes and detaches handlers from the shared main socket', async () => {
    const page = renderPractice({ sharedSocket: true });
    await page.advance(150);
    const shared = page.window.mainWebSocket;
    assert.equal(page.sockets.length, 1);
    shared.receive('midi_eventnote_on channel=4 note=72 velocity=50 time=0');
    page.posted.length = 0;
    page.window.loadAjax('home');
    assert.deepEqual(page.navigation, ['home']);
    assert.deepEqual(page.posted.splice(0), [
        ['midi_message', 'midi_eventnote_off channel=4 note=72 velocity=0 time=0', toolOrigin],
    ]);
    assert.equal(page.window.mainWebSocket, shared);
    assert.equal(shared.readyState, 1);
    shared.receive('midi_eventnote_on channel=0 note=70 velocity=60 time=0');
    assert.deepEqual(page.posted, []);

    page.run();
    await page.advance(150);
    shared.receive('midi_eventnote_on channel=4 note=75 velocity=50 time=0');
    const input = 'midi_eventnote_on channel=3 note=53 velocity=90 time=0';
    page.window.dispatchEvent(new MessageEvent('message', {
        origin: toolOrigin, data: { type: 'midi_message', data: input },
    }));
    assert.deepEqual(shared.sent, [input]);
    assert.deepEqual(page.posted, [
        ['midi_message', 'midi_eventnote_on channel=4 note=75 velocity=50 time=0', toolOrigin],
    ]);
});

test('cleaning up during the reconnect delay prevents an orphaned connection', async () => {
    const page = renderPractice();
    await page.advance(150);
    page.sockets[0].close();
    page.window.loadAjax('home');
    await page.advance(3000);
    assert.equal(page.sockets.length, 1);
    assert.equal(page.window.mainWebSocket, null);
});

test('navigating away before initialization finishes leaves the socket closed', async () => {
    const page = renderPractice();
    await page.advance(50);
    page.window.loadAjax('home');
    await page.advance(100);
    assert.equal(page.sockets.length, 0);
});
