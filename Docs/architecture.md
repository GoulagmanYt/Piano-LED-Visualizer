# Architecture

The visualizer runs in a single Python process, started by
[`visualizer.py`](../visualizer.py). `VisualizerApp` initializes the components,
coordinates rendering and shuts down resources. On the Pi, systemd starts this
process through `visualizer.service`.

## MIDI and LED flow

```mermaid
flowchart LR
    IN[USB / RTP / browser] --> PORTS[MidiPorts]
    PORTS --> QUEUES[MidiQueues]
    QUEUES --> RENDER[MIDIEventProcessor and effects]
    RENDER --> STRIP[AsyncPixelStrip / WS281x]
    QUEUES --> OUT[MIDI output worker]
    OUT --> PIANO[Piano / computer]
    QUEUES --> SONGS[Recording and learning]
    QUEUES --> WS[WebSocket publishing]
    FILE[MIDI files] --> PLAY[MidiPlaybackScheduler]
    PLAY --> QUEUES
```

Input handling, rendering, forwarding and web publishing consume separate
queues: one consumer must not remove events intended for another. On
Linux/ALSA, `BufferedMidiInput` uses a native queue before Python processing.
Other backends retain the Mido input path.

| Location | Responsibility |
| --- | --- |
| [`lib/component_initializer.py`](../lib/component_initializer.py) | Component creation and wiring |
| [`lib/midiports.py`](../lib/midiports.py), [`lib/midi_queues.py`](../lib/midi_queues.py) | Ports, connections and message distribution |
| [`lib/midi_playback_scheduler.py`](../lib/midi_playback_scheduler.py) | MIDI playback deadlines and cancellation |
| [`lib/midi_event_processor.py`](../lib/midi_event_processor.py), [`lib/led_effects_processor.py`](../lib/led_effects_processor.py) | Note processing and effect rendering |
| [`lib/async_strip.py`](../lib/async_strip.py) | Frame transmission to the LED driver |
| [`lib/ledsettings.py`](../lib/ledsettings.py), [`lib/functions.py`](../lib/functions.py) | Settings, key mapping and animations |
| [`lib/usersettings.py`](../lib/usersettings.py), [`lib/state_manager.py`](../lib/state_manager.py) | Persistent settings and activity state |
| [`lib/menulcd.py`](../lib/menulcd.py), [`lib/gpio_handler.py`](../lib/gpio_handler.py) | Local controls, display and buttons |
| [`webinterface/`](../webinterface/) | Flask/Waitress, web pages and the WebSocket server on port 8765 |

HTTP routes and WebSocket handlers access components through
`webinterface.app_state`. Rendering must remain independent of web client
speed. The LCD and the web interface control the same settings.

## Learning

Two paths are available:

- **Local song**: `LearnMIDI` loads the file and highlights the keys to play.
  Tempo follows MIDI events; delays use a monotonic clock. Its JSON cache is
  optional, validated and tied to the source file.
- **Synthesia Learning bridge**: `LearningBridge` opens two explicit inputs and
  two explicit outputs. `LearningSession` distinguishes the piano from the
  computer guide; `LearningOutput` workers own their outputs. Guide notes have
  their own rendering queue. Local playback and practice take priority over
  this guide. See the [Synthesia setup](features.md#learning_with_synthesia).

For local songs, the first two tracks containing notes are assigned the right
and left hand roles; conductor tracks do not count. With a single playable
track, its first two note channels carry these roles. Additional parts accompany
the player. These roles are metadata: the original MIDI channels are preserved
at the output. Scoring uses the input's monotonic timestamp, counts each pitch
once per chord and assigns results to the song's roles. A wrong note is matched
to the nearest expected note; the software does not detect which physical hand
the player used.

Local practice owns a separate copy of the input notes. The queue lock
establishes a new generation and clears that copy on start, restart, stop
and mode changes. Melody and Rhythm admit notes into the copy. Listen leaves
it disabled. The MIDI adapter retains unconsumed events in order across
chord and timing boundaries. An overrun drops the partial learning history
and resets held keys on the next generation. Rendering, guide notes and
forwarding retain their own queues.

The LED driver composes atomically published frames: notes, sustain and active
effects take priority over learning and preview views, which take priority over
animations. Each view owns its pixels and releases its layer when it exits.
Changing the background does not remove active notes. `Disabled` clears the
musical state, forces the output to black and invalidates old frames and views.

## WebSocket delivery and limits

For `/learning`, ordered delivery starts when the dispatcher admits a batch
to the clients present at the drain. The practice producer wakes the
dispatcher and retains up to 100 pending notes, subject to practice being
active for delivery. The learning outbox is polled and retains the newest
4,096 messages with a 2 MiB queue budget. Within a drain, practice
messages precede learning messages. Dispatch interleaves each enqueue with
writer progress, even when both producers are full.

Each connection has one writer, a FIFO of 100 pending messages and a 1 MiB
queue budget that includes the send in flight. Payloads are shared across
clients. Learning summaries up to 16 MiB remain a single JSON text message.
Summaries larger than 64 KiB use a shared temporary file and stream in
64 KiB fragments. Each disk-backed summary reserves 512 KiB of queue budget.
If either queue limit is reached, or a send takes more than two
seconds, the server drops that client's backlog and closes the connection.
Disconnect and shutdown cancel pending writes. A new connection starts with
live delivery. When the last client has left, the next subscription clears
the old learning outbox and any active practice backlog. The practice page
releases held notes in its iframe on disconnect or page exit.

The two routes share the eight-client limit. Up to 16 TCP connections can
be open at once, including opening handshakes and closing clients. Opening
handshakes time out after five seconds. The transport sets a 16-frame receive
high-water mark, a 32 KiB write high-water mark and a two-second close
timeout per socket. Network MIDI admission stops at 1,000 pending
messages in either the render or live-forward lane and reserves the final
32 slots for releases and controllers. Physical MIDI forwarding keeps its
existing lossless queue policy. These limits describe retained payload and
queue capacity. Process memory also includes interpreter and network
transport overhead.

## Song catalog and activation

The application takes the process lock before opening the catalog. The catalog
lock coordinates persistent song publication, deletion, rename and the
reservation of loaded or playing songs. Profile operations acquire their lock
after the catalog lock. Asynchronous parsing prepares the loaded song outside
the catalog lock and checks its binding again before publishing the result.
Bindings expire when a song is renamed, removed or replaced at the same path.

The rename coordinator records the expected files and profile rows in a
private journal before moving songs and sidecars. It checks the complete
record before resuming after restart and removes the journal after the file
moves and profile transaction are verified. A corrupt or ambiguous journal
blocks catalog writes and song operations that require a verified binding.
Health and standalone MIDI/LED operation remain available. During update
validation the candidate serves health checks. Once the mutation gate lifts,
it recovers the catalog before opening MIDI ports and starting the MIDI
workers and WebSocket listener.

An application send confirms a local handoff. Packet ingress confirms
arrival at the instrumented network boundary. A receiving-client capture
checks the events the client actually emits or exposes. See the [RTP delivery
verification procedure](performance.md#rtp-delivery-verification) for the
separate capture routes and timing requirements.

## Resources and shutdown

Input callbacks pass messages to queues; native output and rendering run in
their own workers. Settings and diagnostics have their own locks. Do not wait
for a thread while holding a lock that it needs to exit.

A timeout does not authorize closing a port or DMA resource that is still in
use: its owner retains it until it has actually stopped. The WebSocket server
cancels its owner task within its event loop, closes its connections and waits
for its tasks before closing that loop.

MIDI shutdown waits for at most the requested time budget, then reports
incomplete cleanup. An owner worker retains the handles and makes native calls;
reopening does not replace them before it finishes. Python cannot cleanly kill
a thread stuck in a native driver. A MIDI panic can be requested without
blocking; a new learning session waits for it to finish so that a previous
panic cannot arrive after the session's first notes.

This budget assumes that the backend allows other Python threads to make
progress. It is not an absolute guarantee if a driver blocks while holding the
GIL: the close and send wrappers in
[python-rtmidi 1.5.8](https://github.com/SpotlightKid/python-rtmidi/blob/1.5.8/src/_rtmidi.pyx)
do not guarantee its release. Isolating ports in another process would be
necessary to cover that case as well. The application retains GPIO resources
if the LED driver does not confirm shutdown and reports incomplete cleanup
rather than claiming that resources have already been released.

Songs and sheet music are stored in `Songs/`, and settings in
`config/settings.xml`. The independent updater backs up data, validates the
version, restarts the service and checks `/api/health`. Instructions are in the
[installation guide](manual_installation.md); measurement methods and their
limits are in the [performance guide](performance.md).
