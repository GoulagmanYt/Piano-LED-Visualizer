# Piano LED Visualizer

[English](README.md) · [Français](README.fr.md)

[![Raspberry Pi Zero 2 W](https://img.shields.io/badge/hardware-Raspberry%20Pi%20Zero%202%20W-C51A4A?logo=raspberrypi&logoColor=white)](https://www.raspberrypi.com/products/raspberry-pi-zero-2-w/)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

Light up piano keys as you play. Piano LED Visualizer runs on a Raspberry Pi and drives a WS2812B LED strip from USB or network MIDI. A web interface handles colors, MIDI ports, song playback and recordings. An optional LCD provides local controls.

This fork of [onlaj/Piano-LED-Visualizer](https://github.com/onlaj/Piano-LED-Visualizer) targets the Raspberry Pi Zero 2 W. Work here focuses on MIDI delivery, reconnecting devices, reducing idle CPU use and integrating with [OSC Midi Tool](https://github.com/GoulagmanYt/RTP-OSC-Midi-tool).

[Installation](#installation) · [MIDI setup](#midi-setup) · [Documentation](#documentation) · [Repository map](#repository-map) · [Development](#development)

## Features

- LED colors based on note, velocity or playing speed, with fading, backlight and animation settings.
- MIDI file playback, recording and guided practice, including an opt-in Synthesia Learning bridge.
- USB MIDI input with an Auto mode that keeps the current device connected and waits when no device is available.
- RTP-MIDI routing through rtpmidid, with peer selection and connection diagnostics in the web interface.
- Browser controls available in 12 languages, plus an optional Waveshare LCD menu.
- LED current and power estimates with calibration for your strip, under LED Settings.
- Updates with configuration backups, service health checks and rollback on failure.

The [feature guide](Docs/features.md) covers the color modes, song controls and animations.

## Hardware

| Component | Setup |
| --- | --- |
| Raspberry Pi | Zero 2 W, the target board for this fork |
| LED strip | WS2812B, typically 144 LEDs/m; roughly 1.5 to 2 m for an 88-key keyboard |
| Power | Regulated 5 V supply, sized for the LED count and brightness |
| Storage | 16 GB or larger microSD card with Raspberry Pi OS Lite |
| MIDI source | USB MIDI piano or a network MIDI connection |
| Display, optional | Waveshare 1.44-inch SPI LCD with navigation controls |

Power the LED strip from its own supply connection and share ground with the Pi. Do not draw the strip's current through the GPIO header. Both the Pi and the strip require 5 V; a 9 V or 12 V supply will damage them.

## Installation

Start with Raspberry Pi OS Lite Bookworm or Trixie (armhf or arm64). The [installation guide](Docs/manual_installation.md) covers OS setup, SPI, dependencies and the systemd service. For a headless setup, see the [Wi-Fi guide](Docs/wifi_setup.md).

The installer configures system packages, the hostname, the `plv` account and services. Review [autoinstall.sh](autoinstall.sh), then run it on the Pi:

```bash
curl -fsSLo autoinstall.sh https://raw.githubusercontent.com/GoulagmanYt/Piano-LED-Visualizer/master/autoinstall.sh
sudo bash autoinstall.sh
```

Once the service is running, open:

```text
http://pianoledvisualizer.local
```

If your network does not resolve the hostname, use the Pi's IP address. Set the LED count, key offset and brightness to match your strip before using the visualizer.

## MIDI setup

### USB piano

Connect the piano to the Pi and open **Ports Settings** in the web interface.

Choose **Auto** under **Active** to let the visualizer select an available input. It keeps the current device when another one appears and waits for a device when none is connected. You can also select a specific input by name.

Auto selects local device inputs; RTP-MIDI, Midi Through and internal Pi ports are excluded. Select a network session explicitly when using RTP-MIDI. The LCD offers the same Auto choice under **Ports Settings → Input**.

The playback output is a separate setting. Choose the destination under **Playback**, or disable it when you only need the LEDs.

### Synthesia Learning bridge

In **Ports Settings → Synthesia Learning bridge**, choose the four piano and
computer input/output ports, select **Learning**, save and restart the
visualizer. Disconnect direct MIDI links between those devices first. The
bridge routes guide lights separately from piano sound; see the
[setup and safety notes](Docs/features.md#learning_with_synthesia).

### OSC Midi Tool and RTP-MIDI

1. Start [OSC Midi Tool](https://github.com/GoulagmanYt/RTP-OSC-Midi-tool) on your computer and configure its MIDI routing.
2. In **Ports Settings**, select the peer in **RTP MIDI Auto-Connect**.
3. Choose the input and playback output for the direction you need. For example, a USB piano can be the input and `rtpmidid:OSCMidi` the playback output.

See [RTP-MIDI setup and stability](Docs/rtpmidi_stability.md) for service configuration and troubleshooting.

## Performance and diagnostics

MIDI reception, LED rendering and network forwarding use separate queues and workers. The web diagnostics report queue depths, message counters, connection state and timing measurements.

The [performance guide](Docs/performance.md) explains what each measurement covers and how to reproduce it. It links the measured MIDI pipeline, WebSocket and RTP/Wi-Fi results, including their limits. The documented Wi-Fi setup still shows occasional delays and packet loss; software timing is not physical key-to-light latency.

Treat clock, voltage and governor settings as specific to the board and workload. Check temperature and throttling on your own Pi before keeping a change.

## Updating

Use **Settings → Update Visualizer** in the web interface, or run the updater over SSH:

```bash
cd /home/Piano-LED-Visualizer
sudo .venv/bin/python scripts/reliable_update.py --project-dir /home/Piano-LED-Visualizer
```

On legacy installations using system Python instead of `.venv`, use `sudo python3` for this command. The updater fetches this fork's `master` branch, validates the release and backs up configuration and user data. It restarts the service, checks the HTTP health endpoint and attempts rollback if activation or the health check fails. Uncommitted source changes block the update.

## Documentation

| Guide | Contents |
| --- | --- |
| [Installation](Docs/manual_installation.md) | OS setup, dependencies, SPI and service configuration |
| [Preinstalled image](Docs/image_build.md) | Build and validate a Raspberry Pi image |
| [Features](Docs/features.md) | LED modes, songs, learning and sequences |
| [Wi-Fi setup](Docs/wifi_setup.md) | Headless networking, hotspot and recovery |
| [RTP-MIDI](Docs/rtpmidi_stability.md) | Network MIDI services and reconnection |
| [External devices](Docs/external_devices.md) | Buttons, sensors and other controls |
| [Cover detection](Docs/cover_detection.md) | Piano cover sensor setup |
| [Architecture](Docs/architecture.md) | Runtime components, MIDI routing and resource ownership |
| [Performance and measurements](Docs/performance.md) | Benchmark methods, latency, delivery and recorded results |

## Repository map

### System overview

On the Pi, systemd starts a single Python application for MIDI, LED rendering, LCD controls and the web interface. When enabled, the web interface serves HTTP through Waitress and runs a separate asyncio WebSocket server in the same process. The RTP-MIDI daemon runs as a separate service. [`systemd/visualizer.service:ExecStart`](systemd/visualizer.service), [`lib/webinterface_manager.py:WebInterfaceManager.setup_web_interface`](lib/webinterface_manager.py), [`autoinstall.sh:apply_default_runtime_tuning`](autoinstall.sh)

```mermaid
flowchart LR
    MIDI["USB MIDI / rtpmidid"] --> Ports["MidiPorts"]
    Browser["Browser"] <-->|"MIDI via WebSocket"| WS["WebSocket /learning"]
    WS --> Ports
    Ports --> Queues["MidiQueues"]
    Song["Local MIDI file"] --> Scheduler["MidiPlaybackScheduler"]
    Scheduler --> Queues
    Queues --> Render["MIDIEventProcessor + LEDEffectsProcessor"]
    Render --> Strip["AsyncPixelStrip"]
    Strip --> LED["LED strip or emulator"]
    Queues --> Output["MIDI output worker"]
    Queues --> WS
```

See the [runtime architecture](Docs/architecture.md) for recording, guided practice, the Synthesia bridge and resource ownership.

### Local interface and invariants

| Entry point | Responsibility |
| --- | --- |
| [`visualizer.py:__main__`](visualizer.py) | Builds `VisualizerApp`, runs the render loop and invokes shutdown from a `finally` block. See [`lib/argument_parser.py:ArgumentParser.parse_arguments`](lib/argument_parser.py) for options such as `--port`, `--webinterface` and `--leddriver`. |
| [`systemd/visualizer.service:ExecStart`](systemd/visualizer.service) | Runs the same entry point from the installed virtual environment. The unit configures automatic restart. |
| [`autoinstall.sh:detect_platform`](autoinstall.sh) | Checks the target OS and architecture before the installer changes the Pi. The shell installer configures the OS, installs the application and its services, and schedules a reboot. |
| [`scripts/image-install.sh`](scripts/image-install.sh) | Provisions the Raspberry Pi image in the [image build workflow](.github/workflows/main.yml). |
| [`scripts/reliable_update.py:main`](scripts/reliable_update.py) | Runs updates from the command line or when launched by [`lib/platform.py:PlatformRasp.update_visualizer`](lib/platform.py). Checks service health after activation. |
| [`webinterface/__init__.py:start_server`](webinterface/__init__.py) | Serves the `/learning` and `/ledemu` WebSocket paths on port 8765. The HTTP app uses a separately configurable port, with 80 as the fallback. See [`lib/webinterface_manager.py:WebInterfaceManager.setup_web_interface`](lib/webinterface_manager.py). |

- One process at a time holds the advisory lock on `visualizer.py`. [`visualizer.py:VisualizerApp.ensure_singleton`](visualizer.py)
- The render loop processes incoming MIDI before effects. LCD refresh, settings persistence and hotspot maintenance run in the housekeeping thread. [`visualizer.py:VisualizerApp.run`](visualizer.py), [`visualizer.py:VisualizerApp._housekeeping_loop`](visualizer.py)

### Subdirectories and system boundaries

| Location | Responsibility and dependencies |
| --- | --- |
| [`lib/`](./lib/README.md) | Runtime components. Mido and python-rtmidi connect to MIDI ports, with ALSA on the Pi. NumPy, Pillow and webcolors support color and display processing. RPi.GPIO, spidev and rpi-ws281x provide hardware access. |
| [`webinterface/`](./webinterface/README.md) | Flask HTTP routes and templates, Waitress, WebSockets and browser assets. Node.js and Tailwind are used to rebuild CSS. |
| [`scripts/`](./scripts/README.md) | Pi installation, updates, service administration and live measurements. Platform scripts use Linux services and hardware tooling. |
| [`tools/`](./tools/README.md) | Standalone measurement and plotting entry points. |
| [`systemd/`](systemd/visualizer.service) · [CI workflows](.github/workflows/) | Runtime service, Python regression checks and Raspberry Pi image build. |
| [`config/`](config/) · [`data/`](data/) | XML defaults, menu and sequences, plus SQLite user profiles and practice data. |
| [`Songs/`](Songs/) · [`Colormaps/`](Colormaps/) | MIDI and MusicXML assets, and color maps loaded by the runtime. |
| [`tests/`](tests/) · [`Docs/`](Docs/) | Regression tests and device examples, plus architecture, installation and published measurements. |

[Python runtime dependencies](requirements.txt) · [Python test dependencies](requirements-dev.txt) · [Browser asset build](webinterface/package.json)

### Global invariants

- MIDI rendering and forwarding have separate queues. Publishing to web clients runs outside the render loop. [`lib/midi_queues.py:MidiQueues`](lib/midi_queues.py), [`webinterface/__init__.py:broadcast_midi_to_clients`](webinterface/__init__.py)
- Shutdown attempts to close LED output, stop learning and playback, close MIDI and save pending settings. It logs incomplete cleanup and defers GPIO cleanup if the LED/DMA owner retains the device. [`visualizer.py:VisualizerApp.shutdown`](visualizer.py)

### Global side effects

- The application updates `config/settings.xml`, writes MIDI recordings into `Songs/`, and persists profiles, scores and saved practice settings in `data/profiles.db` by default. [`lib/usersettings.py:UserSettings.save_changes`](lib/usersettings.py), [`lib/savemidi.py:SaveMIDI.save`](lib/savemidi.py), [`lib/profile_manager.py:ProfileManager`](lib/profile_manager.py)
- Runtime drivers send MIDI messages and LED frames. When the web interface is enabled, HTTP and WebSocket listeners share the configured listen IP. [`lib/midiports.py:MidiPorts`](lib/midiports.py), [`lib/async_strip.py:AsyncPixelStrip`](lib/async_strip.py), [`lib/webinterface_manager.py:WebInterfaceManager.setup_web_interface`](lib/webinterface_manager.py), [`webinterface/__init__.py:start_server`](webinterface/__init__.py)

### System verification

From the repository root in the configured Linux development environment, run `python -m pytest -q`. See [the test workflow](.github/workflows/tests.yml) and [pytest configuration](pyproject.toml).

## Development

The application entry point is `visualizer.py`. MIDI handling, LED effects and device support live in `lib/`; the Flask application and browser assets are in `webinterface/`. Regression tests are in `tests/`.

On a Raspberry Pi development installation with the required system libraries:

```bash
python3 -m venv --system-site-packages .venv
. .venv/bin/activate
python -m pip install -r requirements-dev.txt
python -m pytest -q --ignore=tests/test_screen.py
```

`test_screen.py` needs a physical Pi display. Some MIDI tests also access host services, so run them in a development environment with no production instance running.

The Ports page has additional DOM tests. With Node.js and npm installed:

```bash
npm install --prefix .maintenance/input-auto-web --no-save --package-lock=false jsdom@31.0.0
NODE_PATH="$PWD/.maintenance/input-auto-web/node_modules" node --test tests/test_ports_ui.cjs
```

For a bug report, include your board, OS version, MIDI device names, reproduction steps and relevant service logs. For port or timing changes, add a regression test and describe which parts were checked on hardware. Use [issues](https://github.com/GoulagmanYt/Piano-LED-Visualizer/issues) for reports and feature requests.

## Credits and license

Based on [onlaj/Piano-LED-Visualizer](https://github.com/onlaj/Piano-LED-Visualizer), with Zero 2 W and OSC Midi Tool integration maintained in this fork by GoulagmanYt.

The Pacifica animation is by Mark Kriegsman and Mary Corey March (FastLED). The Meteor Rain effect is based on the Tweaking4All example.

Released under the [MIT license](LICENSE).

### Using another GPIO HAT

To free the LCD control HAT's GPIO pins and SPI0 for another HAT, set
`<disable_hat>1</disable_hat>` in `config/settings.xml` and restart the
visualizer service. The setting defaults to `0`; existing installations get
it from the default settings on startup. With it enabled the LCD, joystick,
buttons and cover sensor are unavailable (the cover is treated as open).
Control the visualizer through the web interface instead. The LED driver is
not disabled; choose its pin so it does not conflict with your other hardware.
