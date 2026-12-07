# Performance and measurements

The figures below describe dated tests, not a guarantee for every Pi or network.
Physical key-to-light or key-to-sound latency has not been measured. Do not add
percentiles measured across different boundaries.

Historical MIDI benchmark runs used a source thread in the application process.
That source could slow down during stalls, reducing offered load. Those results
describe the emitted stream and cannot bound latency for independently arriving
MIDI. The current benchmark uses a separate source process and planned emission
times; use the same harness and configuration for new comparisons.

The [Pi acquisition in record 8bb30e7](measurements/pipeline_8bb30e7.md) covers
`bfbf93d`, including the changes in `656ec43`, with five interleaved runs per
bulk/fade setting, separate observer controls and isolated notes. The
[measurement index](measurements/README.md) records version coverage and chart
provenance. Earlier reports and the October Wi-Fi chart remain dated results.

The [historical network acquisition at d119af1](measurements/rtp_latency_d119af1.md)
adds three pairs of production RTP/OSCMidi and direct UDP captures. All three
RTP captures fail delivery validation; the one exact UDP capture reaches
55.803 ms with ±2.766 ms clock-anchor uncertainty. These are actual-emission
network timings, distinct from the planned-emission MIDI benchmark above.

The December 6 measurements compare `88654db` and `4467467` on the same board.
They include matched workloads, production delivery checks and systemd
recovery. [December 6 acceptance measurements](#zero-2-w-refactor-acceptance--december-6-2026)

## Which boundary is measured?

| Measurement | Includes | Excludes |
| --- | --- | --- |
| Reception → processing | Queuing and processing within the visualizer | Time before the callback, network, instrument response |
| Synthetic source → instrumented output | Virtual ALSA input and MIDI pipeline | Keyboard and electrical USB link, remote network reception |
| Queued frame → completed transmission | Rendering wait and driver transmission | Light output measured by a sensor |
| Software publishing / simulated WebSocket | Queues, worker wake-up and simulated client call | Real WebSocket transport, network and GPIO |
| Pi ALSA → PC OSC | Visualizer, rtpmidid, network and RTP → OSC bridge | Keyboard, electrical USB link, audio/ASIO/VST rendering |

## MIDI pipeline and network results

- [Pi → RTP → OSCMidi and direct UDP — record d119af1](measurements/rtp_latency_d119af1.md):
  fresh delivery checks, rejected duplicate/incomplete sequences and a validated
  UDP timing series; [JSON](measurements/rtp_latency_d119af1.json),
  [capture archive](measurements/rtp_latency_d119af1_captures.json.gz) and
  [chart](assets/rtp_latency_d119af1.png).
- [LED bulk upload and fade cadence — record 8bb30e7](measurements/pipeline_8bb30e7.md):
  controlled A/B measurements at `bfbf93d`, including CPU and stall evidence;
  [JSON data](measurements/pipeline_8bb30e7.json),
  [compressed stall records](measurements/pipeline_8bb30e7_stalls.json.gz) and
  [chart](assets/pipeline_8bb30e7.png).
- [MIDI pipeline and LED rendering — record eccf25b](measurements/pipeline_eccf25b.md):
  before/after comparison, a 390,052-event test, memory usage and DMA transmission
  on the Pi; [JSON data](measurements/pipeline_eccf25b.json).
- [MIDI pipeline — record 9aa05ea](measurements/midi_pipeline_9aa05ea.md):
  a 52,052-event protocol, latencies, message order and hashes.
- [RTP delivery and QoS — record 9aa05ea](measurements/rtp_delivery_9aa05ea.md):
  controlled comparisons of network marking and long delivery tests.
- [Wi-Fi latency and jitter — record 9aa05ea](measurements/rtp_latency_9aa05ea.md):
  medians, p95/p99, spikes and clock synchronization uncertainty. The
  [JSON data](measurements/rtp_latency_9aa05ea.json) and
  [chart](assets/rtp_latency_9aa05ea.png) are retained.

In the October 18 local MIDI test, synthetic source → instrumented output
averages 7.5080 ms with a p99 of 13.2153 ms at 20 ms per chord. The historical
October long Wi-Fi test delivers 6,250/6,250 messages in order but reaches 97.34 ms. A shorter
lossless test therefore does not prove bounded latency.

## Zero 2 W refactor acceptance — December 6, 2026

**Global acceptance is pending.** Both production delivery gates failed on
`4467467`, and the Synthesia scenario remains untested. Whole-device electrical
power and energy were unmeasured because no wattmeter was available.
[Refactor verification plan](designs/refactor_plan.md#verification-plan)

The local acquisition bundle `results-dtBQVk` contains the registered v2
streams and handoff observations, `measurements.json`, the raw samples in
`pi-acquisition.tar.gz`, the Windows request logs and `systemd-cycle.json`.
The tables below were recomputed from those captures and samples.

### Matched local workloads and Learning soak

The Pi Zero 2 W Rev 1.0 ran Raspberry Pi OS Bookworm (armv7l), kernel
`6.12.109+rpt-rpi-v7`, Python 3.11.2 and the `performance` governor. Short
runs used runtime CPU 2, source CPU 3, nice −10, real PixelStrip DMA (195 LEDs,
brightness setting 12), Fading at 8 ms, bulk upload and runtime diagnostics.
Web and LCD were enabled. The canary and profiler were off.

There were five interleaved pairs per short workload, each about 40 seconds.
Idle sent no MIDI. Dense chords sent 52,000 events in 2,000 chords at 20 ms
intervals. Mixed used a 100 events/s Poisson schedule (seed 1, 4,070 events),
40 Windows HTTP requests per run and three LCD menu transitions. Both revisions
processed and forwarded the complete local streams. The mixed workloads returned
195/200 and 196/200 HTTP 200 responses respectively. Pair 6 replaced mixed pair
5 because one Windows request log was missing. The raw archive retains pair 5.

Both matched 30-minute soaks played *Für Elise* in Listen mode at 100% tempo
over the same named ALSA source. Each sent and received 45,144 events and kept
Learning running for all 1,801 samples. An earlier baseline soak is retained
in the archive. The first candidate launch had no usable input because the
resolver filtered the generic virtual port name. The matched pair used an
explicit ALSA client name on both revisions.

Each cell reads baseline → candidate. Short-run entries are medians across
five runs. RSS is in MiB and shown as steady median / sampled peak. Steady
samples start five seconds into the measured window. CPU seconds use the start
and terminal samples. The short-run daemon figures describe background
activity with the instrumented MIDI output.

| Workload | Visualizer CPU (s) | rtpmidid CPU (s) | System CPU (%) | Visualizer RSS | rtpmidid RSS |
| --- | ---: | ---: | ---: | ---: | ---: |
| Idle | 7.33 → 6.54 | 0.06 → 0.06 | 4.63 → 4.46 | 48.12 / 48.18 → 48.24 / 48.33 | 5.99 / 5.99 → 5.99 / 5.99 |
| Dense chords | 37.74 → 37.15 | 0.10 → 0.10 | 25.27 → 25.95 | 49.48 / 50.65 → 49.86 / 51.07 | 5.99 / 5.99 → 5.99 / 5.99 |
| Mixed web/LCD | 27.90 → 26.63 | 0.10 → 0.10 | 18.64 → 17.84 | 49.47 / 49.69 → 49.62 / 49.91 | 5.99 / 5.99 → 5.99 / 5.99 |
| Learning, 30 min | 382.13 → 338.51 | 3.35 → 3.82 | 8.72 → 6.58 | 55.41 / 61.32 → 51.43 / 53.07 | 3.95 / 3.96 → 3.97 / 3.97 |

Visualizer CPU fell in all 15 short pairs. The baseline CPU ranges were
7.21–7.48 s (idle), 37.73–37.77 s (chords) and 27.77–28.11 s (mixed).
The corresponding median reductions were 10.8%, 1.6% and 4.6%. Short-run RSS
rose slightly in each workload. The single matched Learning pair used 11.4%
less visualizer CPU and 7.2% less steady visualizer RSS. It used 0.47 s more
daemon CPU.

Queue columns show the largest depth and oldest-event age across queues in
each run, then take the median across repeats for the short workloads.
LED counts are deltas over the measured window.

| Workload | Peak depth (events) | Peak oldest age (ms) | LED submissions | Completed hardware transfers |
| --- | ---: | ---: | ---: | ---: |
| Idle | 0 → 0 | 0 → 0 | 56 → 54 | 55 → 53 |
| Dense chords | 51 → 34 | 29.08 → 23.19 | 4,514 → 4,700 | 3,645 → 3,716 |
| Mixed web/LCD | 3 → 3 | 14.78 → 7.82 | 5,622 → 5,702 | 4,544 → 4,563 |
| Learning, 30 min | 45,144 → 6 | 1,800,041 → 12.97 | 20,668 → 20,663 | 20,002 → 20,054 |

The baseline retained all 45,144 inputs in the unused Listen queue. The
candidate Listen queue stayed empty. Its six-event peak was in scheduled
forwarding, and its 12.97 ms peak age was in live forwarding. In dense chords,
the worst individual run maxima rose from 64 to 71 queued events and from
34.13 to 47.42 ms. The median of the exact local runs' planned-emission-to-send
p95 fell from 17.216 to 16.244 ms in chords and from 5.022 to 4.837 ms in
mixed load. Mixed p99 rose from 7.395 to 7.989 ms.

### RTP-MIDI and direct UDP delivery

The OSCMidi 2.6.3 and direct UDP workloads used seed 1947. The source scheduled
2,500 groups at 20 ms intervals, with press and release 5 ms apart and a six-note
group every 400 ms. Each stream contained 6,250 events. The decoded MIDI
workload sent one event every 20 ms, covering CC64, note-on and both release
encodings over 16 channels (128 events). Windows LoopBe captured decoded MIDI
before OSC conversion in separate attempts.

| Production route | `88654db` exact / valid | `4467467` exact / valid |
| --- | ---: | ---: |
| RTP-MIDI → OSCMidi loopback | 0/3 | 0/3 |
| RTP-MIDI → decoded MIDI | 1/3 | 1/3 |

The ledger retains baseline OSC attempt 3 as `sender_open_failed` after the
USB MIDI port disappeared. Attempt 4 replaced it after rebinding the input
to a virtual ALSA source. Its direct UDP control and the control paired with
attempt 3 both have their own results. The local MIDI send counter reached
6,250 on every valid OSC attempt and 128 on every decoded MIDI attempt.

The OSC output carries pitch and press/release state, with no source ordinal.
The deficits below are exact by event identity counts. To place them in time,
we paired repeated identities chronologically within each identity after
interpolating the clock anchors, maximizing matches and breaking ties by
the smallest absolute time difference. The search allowed the clock
uncertainty plus 1 ms before emission and 150 ms after it. The inferred
missing positions were unchanged when extending the upper bound to 600 ms.
Times and spacing refer to the source schedule. Gap statistics measure the
interval between consecutive OSC datagrams read by the Windows recorder.

| Revision / OSC attempt | Received | Missing | First–last deficit (s) | Entire groups missing | Median spacing of affected groups (ms) | Most missing in 100 ms / 1 s | PC gap p99 / max (ms) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `88654db` / 1 | 5,862 | 388 | 0.460–49.865 | 182 | 180 | 10 / 26 | 36.374 / 116.492 |
| `88654db` / 2 | 6,174 | 76 | 2.100–48.685 | 33 | 640 | 4 / 8 | 21.312 / 45.849 |
| `88654db` / 4 | 6,136 | 114 | 0.000–49.185 | 56 | 660 | 4 / 10 | 27.568 / 56.056 |
| `4467467` / 1 | 6,126 | 124 | 0.400–49.565 | 52 | 600 | 4 / 10 | 23.309 / 88.591 |
| `4467467` / 2 | 6,206 | 44 | 0.000–49.485 | 20 | 1,520 | 4 / 6 | 20.895 / 55.206 |
| `4467467` / 3 | 6,206 | 44 | 15.780–47.185 | 19 | 1,260 | 8 / 8 | 20.235 / 89.753 |

The largest reference burst covered five consecutive one-note groups at
43.460–43.545 s in attempt 1. Another 26 events were absent in a one-second
window starting at 38.380 s. On candidate attempt 3, eight events were absent
at 35.600–35.625 s. The median spacing between affected groups ranged from
180 ms to 1.52 s across attempts, with no shared loss cadence established.
Over the 50-second workload, the mean deficit ranged from 1.52 to 7.76
events/s in the reference captures and 0.88 to 2.48 events/s in the candidate
captures.

Across all seven direct UDP controls, ordinals identify three missing
datagrams and 25 duplicates. The omissions were in baseline attempts 1 and 3,
at 1.305 s (one release) and 13.600 s (two simultaneous presses). Baseline
attempts 1, 3 and 4 had 1, 4 and 17 duplicates. Candidate attempts 1 and 2
had two and one duplicates, with all source ordinals present. First receipts
were ordered on every control. Duplicate reads were 8.1–15.0 µs after
their first read. Source datagram gaps had a p99 of about 15 ms. At the PC,
p99 gaps were 17.926–21.385 ms, and one candidate control reached a 91.691 ms
gap with all ordinals present.

The decoded MIDI errors appeared before OSC conversion. Baseline attempt 1
lacked a note-on at 0.820 s and CC64 on at 1.680 s, and acquired one extra
CC64 off. Baseline attempt 2 lacked a note-on at 0.980 s and acquired two
extra CC64 offs. Candidate attempt 2 lacked CC64 on at 1.760 s and
acquired an extra CC64 off at about 1.024 s. Candidate attempt 3 acquired
one extra CC64 off at about 1.825 s, with all 128 expected events present.
The PC callback gaps across the decoded trials had medians of 19.939–20.193 ms
and maxima of 31.716–41.479 ms.

The handoff observation counts successful local MIDI sends. The first
observed deficit is at the PC recorder. Pi RTP egress and PC RTP ingress
lack packet timestamps and sequence counts, so the failing segment and
its RTP packet intervals remain unknown.

### Latency for exact network deliveries

The capture validator found four exact deliveries with sufficient clock
evidence. Times run from the Pi's actual send timestamp to the named PC
recorder, using interpolated clock-offset midpoints. Values and clock-anchor
uncertainty are in milliseconds. [Capture validator](../tools/plot_rtp_measurements.py)

| Revision / attempt | PC boundary | Events | p50 | p95 | p99 | Max | Clock uncertainty |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| `88654db` / UDP 2 | Direct UDP socket | 6,250 | 2.887 | 6.542 | 12.866 | 39.698 | ±2.673 |
| `4467467` / UDP 3 | Direct UDP socket | 6,250 | 2.911 | 5.970 | 14.164 | 35.722 | ±2.806 |
| `88654db` / MIDI 3 | Decoded MIDI callback | 128 | 4.531 | 6.533 | 10.122 | 16.138 | ±2.676 |
| `4467467` / MIDI 1 | Decoded MIDI callback | 128 | 4.609 | 5.953 | 7.162 | 24.813 | ±2.552 |

### Systemd installation and rollback

A fresh application checkout with an independent venv started under systemd
on the main SD's existing Bookworm OS. Settings, bootstrap hotspot credentials
and the fresh SQLite database had mode `0600`. The fresh application passed
song rename and profile checks. HTTP and WebSocket reconnected, and a foreign
browser origin was refused. First boot of a fresh OS image remains untested.

On copies of both the system-Python and venv installations, HTTP profile and
settings mutations returned 503 and LCD settings and recording writes were
blocked during validation. An induced activation failure restored all 43
manifest entries and verified the SQLite data before the prior service
restarted. A later compatible downgrade to `560d7d5` preserved the completed
rename, score and practice tempo. The refused downgrade to `88654db` left
the revision and its 43-entry snapshot intact. Twenty-two targeted Linux
recovery tests passed. The restored production installation's 18 song files
and two XML files matched the backup, and the live profile database passed
SQLite integrity checks. [Installation and recovery procedure](manual_installation.md#diagnostics-and-updates)

## LED transmission — September 23, 2026

Test with virtual ALSA input, real GPIO/DMA rendering and simulated MIDI output,
using `scripts/benchmark_pipeline.py`. The workload includes pedal events,
fading notes and fast chords.

| Measurement | Result |
| --- | ---: |
| Events sent / received / processed | 52,052 / 52,052 / 52,052 |
| Remaining notes / sustain states | 0 / 0 |
| Black buffer after shutdown | yes |
| RSS after warm-up | 48,123,904 bytes, stable across samples |
| MIDI reception → processing, mean / maximum | 6.56 / 13.89 ms |
| LED transmission, mean / maximum | 10.42 / 18.46 ms |
| Queued frame → completed transmission, mean / maximum | 14.08 / 24.71 ms |

These timings are not photometric measurements. For 195 RGB LEDs at 800 kHz,
serial transmission alone takes 5.85 ms; this wiring cannot guarantee a complete
display update in under 5 ms. The observed RSS stability does not demonstrate
memory stability over several days.

## Software publishing — November 13, 2026

Pi Zero 2 W Rev 1.0, armv7l, Raspberry Pi OS Bookworm 12,
kernel `6.12.109+rpt-rpi-v7`, Python 3.11.2, revision `9f40b05`.
Three independent processes run `tools/latency_bench.py --json`, with
120 messages per scenario, while the production service remains active.
All messages are published and delivered in every test.

| Measurement | Mean, range across 3 tests | p95, range | Maximum, range |
| --- | ---: | ---: | ---: |
| MIDI admission → simulated WebSocket queue | 0.218–0.282 ms | 0.265–0.685 ms | 0.371–0.894 ms |
| `WakeableDeque.append` → simulated async `send` | 1.311–1.327 ms | 0.887–0.976 ms | 72.081–72.607 ms |
| Same publishing path with 10 ms polling | 5.679–5.843 ms | 10.501–10.579 ms | 10.592–10.777 ms |

Asynchronous port switching blocks the caller for 12.048–12.430 ms, compared with
161.340–161.401 ms for a simulated synchronous 150 ms notice. Shutdown during a
simulated 400 ms notice blocks for 0.454–0.464 ms.

A separate control associates a 74.167 ms WebSocket spike with a 72.919 ms
Python generation 2 collection. In another process, with GC disabled only after
the publishing scenario, the maximum is 1.089 ms and the p95 is 0.903 ms. This
control supports attributing the spike to the benchmark's GC; it does not
validate disabling GC in production. After the three tests: 45.084 °C,
`throttled=0x0`, load 0.35 / 0.31 / 0.26.

The [JSON results](measurements/software_latency_9aa05ea.json) contain the
three tests and the GC control. This benchmark opens neither GPIO outputs nor
hardware MIDI ports and does not measure real WebSocket or RTP transport.

## Reproducing the measurements

From the repository root, the software benchmark runs without hardware:

```bash
python3 tools/latency_bench.py --json
```

The full benchmark opens real GPIO/DMA resources and requires the service to
be stopped. On the Pi, during a maintenance window:

```bash
cd /home/Piano-LED-Visualizer
sudo bash <<'SH'
set -e
trap 'systemctl start visualizer.service' EXIT
systemctl stop visualizer.service
runner=/home/Piano-LED-Visualizer/.venv/bin/python
if [ ! -x "$runner" ]; then
    runner=/usr/bin/python3
fi
nice -n -10 "$runner" scripts/benchmark_pipeline.py
SH
```

The benchmark uses an instrumented MIDI output to avoid playing the piano.
Test settings remain in memory. RGB and sustain checks run before measurement;
warm-up events are excluded from measured counts. The default 2,000-chord run
therefore measures 52,000 events, compared with 52,052 in the historical protocol.
Web and platform/LCD mode are enabled by default. Their threads run, but the
benchmark does not generate browser or WebSocket client traffic.

The source opens its own ALSA output in a separate process on another allowed
CPU. The runtime pins itself automatically on the Pi Zero 2 W. On other boards,
select a runtime CPU with `PLV_MIDI_CPU_AFFINITY`. Launch with at least one more
allowed CPU so the source can run outside the runtime's affinity; the benchmark
fails explicitly when none is available. Both processes inherit the launch
priority and report their actual affinity and nice values. `nice -n -10` matches
the service's nice setting, but does not reproduce every systemd property.
The default source CPU is the first spare allowed CPU, which can be CPU 0.
Source scheduling jitter is included in the reported latency; IRQ activity on
that CPU can therefore affect the result. Try `PLV_BENCHMARK_SOURCE_CPU=1` if
CPU 1 is allowed and outside the runtime affinity, and keep it fixed across runs.

The source follows absolute deadlines and retains overdue events. Reported
latency starts at the intended emission time and includes source scheduling
lateness, which is also reported separately. Counts and hashes are checked
against actual source emissions as well as reception, processing and forwarding.
A missing final event fails validation even when every received event was handled.

| Environment variable | Default | Purpose |
| --- | --- | --- |
| `PLV_BENCHMARK_WORKLOAD` | `chords` | Choose `chords`, `poisson`, `isolated` or `idle`. |
| `PLV_BENCHMARK_CHORDS` | `2000` | Number of 12-note chords with pedal events; 26 events per chord. |
| `PLV_BENCHMARK_INTERVAL_MS` | `20` | Absolute target period between chords. |
| `PLV_BENCHMARK_RATE` | `100` | Individual events/s for the Poisson profile. |
| `PLV_BENCHMARK_DURATION` | `30` | Duration in seconds for Poisson, isolated or idle runs. |
| `PLV_BENCHMARK_SEED` | `1` | Reproducible Poisson schedule, with at most ten simultaneous notes. |
| `PLV_BENCHMARK_SOURCE_CPU` | spare allowed CPU | Override source affinity; must be outside the runtime's affinity. |
| `PLV_BENCHMARK_WEB` | `true` | Set `false` for a controlled comparison without the web interface. |
| `PLV_BENCHMARK_APPMODE` | `platform` | Set `app` to exclude platform/LCD work. |
| `PLV_BENCHMARK_STALLS` | `1` | Set `0` to measure without the GC/canary monitor. |
| `PLV_BENCHMARK_PROFILE` | unset | cProfile output file; profiling changes the measured workload. |

For realistic load, repeat Poisson runs at 25, 100 and 300 events/s. Inside the
maintenance window above, replace the benchmark command with, for example:

```bash
PLV_BENCHMARK_WORKLOAD=poisson PLV_BENCHMARK_RATE=100 PLV_BENCHMARK_DURATION=60 nice -n -10 "$runner" scripts/benchmark_pipeline.py
```

Use `isolated` to measure a note after more than one second of silence following
release. Read `source_to_receive_by_type.note_on` and
`source_to_forward_by_type.note_on` for cold notes; releases have separate
statistics. Keep instrumentation, seed, priority, thermal conditions and other
load constant across comparisons. Do not directly compare profiled and
unprofiled runs. Compare with the canary disabled too, to quantify observer cost.
The canary requests a 1 ms interval (up to about 1,000 wakeups/s) in the
application process and shares its GIL and CPU affinity; stalls delay its actual
cadence. Keep `PLV_BENCHMARK_STALLS` fixed within each comparison;
repeat the comparison with `0` separately. For `isolated`, use
`PLV_BENCHMARK_DURATION=300` for roughly 200 cold `note_on` samples; the default
30 seconds supplies only about twenty.

### Matched runs on Zero 2 W

Record the baseline and candidate revisions, board and firmware, client and
daemon versions, LED brightness and count, LCD state, CPU and network policy,
topology, and power supply. Keep these conditions fixed for each workload.
Interleave five baseline/candidate pairs for idle, normal playing, dense chords
and mixed web/LCD load. Use `idle` for silence, a fixed `poisson` rate and seed
for normal playing, and `chords` with a fixed interval for dense input. For the
mixed condition, repeat the same browser actions and LCD transitions during a
fixed input workload. For extended learning, run a 30-minute session per
revision using the same song, mode, tempo and input. Record the procedure and
start/end times for the externally driven workloads.

Use the benchmark start and terminal samples to calculate application and
daemon CPU seconds over the same elapsed window. Compare steady and peak
sampled RSS, system CPU, queue depth and oldest event age. The submissions
counter measures frames accepted by the LED worker. The completed transfers
counter measures hardware completions. A frame may be coalesced before
transmission. Keep MIDI stage latency and LED/LCD measurements separate.
Record baseline variance before freezing improvement thresholds and document
any extra repeats and their reason.

The local benchmark log includes the ALSA client listing for diagnosis.
Remove that field from any benchmark report you share.

Measure energy at the same stated supply boundary, such as a USB power meter
between the supply and the Pi, with the same devices, brightness, and workload
duration. Report mean watts and watt-hours over the recorded interval. Keep
energy acceptance pending if no suitable meter is available.

### Comparing bulk upload and fade cadence

Run all four configurations with the current harness. The historical November
14 results cannot isolate these changes: the source process, web/LCD activity,
priority, canary and measured event count differ. Keep workload, source CPU,
seed, instrumentation and priority fixed. During the maintenance window above,
replace the single benchmark invocation with this interleaved comparison:

```bash
mkdir -p runs
for run in 1 2 3 4 5; do
  for cfg in "0 0" "1 0" "0 8" "1 8"; do  # BULK FADE_MS
    set -- $cfg
    PLV_LED_BULK_UPLOAD=$1 PLV_FADE_INTERVAL_MS=$2 nice -n -10 "$runner" \
      scripts/benchmark_pipeline.py > "runs/b${1}_f${2}_${run}.log" 2>&1
    grep '^BENCHMARK_JSON=' "runs/b${1}_f${2}_${run}.log" \
      > "runs/b${1}_f${2}_${run}.json"
  done
done
```

The `.json` files retain the `BENCHMARK_JSON=` prefix; remove it before JSON
parsing. Full logs retain benchmark failures, and `set -e` in the maintenance
shell stops on a failed run. Interleaving reduces thermal drift bias; also
record temperature and throttling, and vary configuration order between sets.
Use separate output directories for different workloads or monitor settings.

Compare `source_to_forward` (p50, p95, p99 and maximum),
`source_to_receive_by_type.note_on`, mean `led_pixel_upload`,
`process_fade_effects` and `main_loop`, and CPU samples. Check `stalls.gc` and
`stalls.stalls` around outliers. An upload time or CPU reduction is a hypothesis
until measured on the Pi; x86 timings and estimates do not establish a
production gain.

### Rendering and diagnostics

Supported initialized WS281x channels use a bulk copy of native 32-bit pixel
words. Other bindings retain the public per-pixel setters. The driver continues
to handle color order, gamma and brightness, and one worker serializes render,
DMA completion and shutdown blackout. Set `PLV_LED_BULK_UPLOAD=0` to compare
against the setter path; the report records which path was selected.

Pure `Fading` work targets an 8 ms period when no MIDI was processed. Incoming
MIDI interrupts the wait, pending MIDI skips sleeping, and fade decay uses elapsed
time. `PLV_FADE_INTERVAL_MS=0` restores the existing state-based wait for a
comparison. Other effect modes retain their existing cadence. In the
[chord tests in record 8bb30e7](measurements/pipeline_8bb30e7.md), bulk upload at
fade 0 lowers the median mean upload time from 0.908 to 0.253 ms/frame (3.6×),
while process CPU changes from about 97.5% to 96.4% of one core. The expected
large CPU and loop-count reductions are not demonstrated; no optical latency
result has been measured.

LED diagnostics separate `led_pickup_delay`, `led_pixel_upload`, `led_render`
and `led_dma_wait`, alongside the existing transmission totals. `led_render`
measures the backend `show()` call, including any synchronous SPI work; it is
not an electrical measurement of DMA startup or light. Do not infer a
position-dependent optical correction from serial bit arrival: the strip also
has frame-latching/reset behavior and its own PWM timing.

The optional benchmark stall monitor records GC generation, start/end time and
duration, plus canary wakeups more than 5 ms late on a nominal 1 ms interval.
It retains at most 1,024 records of each kind and total occurrence counts.
The canary samples cumulative main/canary thread
`/proc/self/task/<tid>/schedstat` counters at startup, then every 50 ms (on its
next wakeup), and at each stall. Each stall retains the current counters and
`schedstat_previous`, including the previous sample's `observed` timestamp.
Subtract the previous counters from the current ones to examine changes over
that interval. The interval can include activity before the stall, and sampling
itself can be delayed; it does not identify an exact preemption duration.
An increase in `run_delay_ns` supports runnable scheduling delay; blocked GIL
time need not accrue run delay. Missing counters remain `null`. A GC overlap
is evidence to examine, not an automatic attribution. This monitor is attached
only by the benchmark; production stalls are not collected by it.

All monitor timestamps use `perf_counter`, as does the runtime timing field
`max_recorded_at_perf`. That field dates the recording of a new maximum after
the measured operation; it provides approximate correlation rather than a
hardware timestamp. The clock is read only for new maxima. Aggregate historical
maxima without timestamps cannot establish simultaneous stalls or their cause.

Analyzing a network capture with `scripts/analyze_midi_latency.py` requires
source and receiver timestamps and validation of message identity and order.
Published JSON files are summaries; they do not replace these raw captures.
See the [network protocol](measurements/rtp_latency_9aa05ea.md#measurement).

## RTP delivery verification

Use a separate capture directory for each tested revision. Register every
scheduled attempt before starting either host. Routes `osc` and `midi` use the
existing production RTP path. Route `udp` is the matched direct control.
Reuse the same attempt number for an OSC trial and its control. Keep the
ledger and attempt markers even if a recorder fails to start.

```bash
python scripts/capture_rtp_measurements.py register --directory captures \
  --revision FULL_GIT_SHA --route osc --attempt 1
python scripts/capture_rtp_measurements.py register --directory captures \
  --revision FULL_GIT_SHA --route udp --attempt 1
python scripts/capture_rtp_measurements.py register --directory captures \
  --revision FULL_GIT_SHA --route midi --attempt 1
```

Copy the ledger and registration markers to the Pi and PC. On the PC, point
the OSC receiver at the loopback output port of OSCMidi and the MIDI receiver
at a decoded input on the receiving path before OSC conversion. Use a
different UDP port for the direct control. Start the selected receiver and
wait for `READY` before sending. The default receive windows are 70 seconds
for OSC and UDP and 15 seconds for MIDI. If needed, set `--seconds` to cover
the fixture and the delay between receiver readiness and source start.

```bash
python scripts/capture_rtp_measurements.py receive --directory captures \
  --route osc --attempt 1 --bind 127.0.0.1:OSC_PORT
python scripts/capture_rtp_measurements.py receive --directory captures \
  --route midi --attempt 1 --midi-port "DECODED_MIDI_INPUT"
python scripts/capture_rtp_measurements.py receive --directory captures \
  --route udp --attempt 1 --bind PC_IP:UDP_PORT
```

On the Pi, select the local ALSA output connected to the virtual input used
by the production visualizer. Verify the selected ports on each host and keep
the production MIDI configuration fixed throughout the paired trials.

```bash
python scripts/capture_rtp_measurements.py send --directory captures \
  --route osc --attempt 1 --midi-port "ALSA_OUTPUT"
python scripts/capture_rtp_measurements.py send --directory captures \
  --route midi --attempt 1 --midi-port "ALSA_OUTPUT"
python scripts/capture_rtp_measurements.py send --directory captures \
  --route udp --attempt 1 --target PC_IP:UDP_PORT
```

For cross-host timing, start the clock responder on the Pi with
`python scripts/capture_rtp_measurements.py clock --bind PI_IP:CLOCK_PORT` and pass
`--clock PI_IP:CLOCK_PORT` to the PC receiver. Keep the responder available
through the capture so that the receiver can bound clock offset before and
after the workload. The two recorders write independent monotonic event
times. Combine their stream files with the ledger in one directory and run
the validator.

```bash
python tools/plot_rtp_measurements.py captures/ledger.json --report delivery.json
```

Optional `ROUTE-N-observations.json` files can record taps named
`local_handoff`, `pi_egress`, `pc_ingress` and `receiving_client`. Each tap
can provide `packet_sequences`, `midi_events_hex` or `event_count`. Preserve
packet and decoded event counts independently. Use isolated synthetic traffic
for these captures so the output contains only the fixture.

Keep all instrumentally valid attempts, including deliveries with missing,
duplicate, reordered or extra events. The OSC gate compares the observable
pitch and press/release sequence from the published seed-1947 workload. The
decoded MIDI gate covers channels, velocities, controllers and both
release encodings. Each production route needs at least three valid
attempts per revision and permits at most two replacements for documented
instrument failures. Record the UDP control independently. Include only exact
deliveries with clock evidence in latency statistics, with p50, p95, p99 and
maximum tied to the named capture boundaries. Keep stages without a tap
marked unknown. Before sharing records, verify that the files contain only
the synthetic events, revision, timing, instrument state and non-identifying
metadata needed for verification. Keep endpoint addresses, port names and
credentials out of shared captures.

## Preparing a physical measurement

Physical measurement requires a sensor; none is connected to the hardware used
for the tests above. Software timings or DMA completion must not be presented
as key-to-light or key-to-sound latency.

Use a single capture device for both the trigger and response: a key contact
or MIDI input for the trigger, and a photodiode or audio signal for the response.
Using MIDI input as the trigger excludes keyboard scanning time. Establish the
detection threshold, sampling rate and edge pairing before calculating
percentiles.

The CSV export must contain the following columns, with timestamps in
nanoseconds on that same clock and consecutive event IDs from zero to one less
than the expected event count:

```csv
event_id,clock_id,trigger_ns,response_ns
```

```bash
python3 scripts/analyze_physical_latency.py capture.csv --expected-events 100 --stimulus midi-input --response photodiode
```

Set the expected count to match the protocol actually sent. Choose `key-contact`
for a key contact and `audio` for an audio response. The tool rejects incomplete
or out-of-order captures, multiple clock IDs and invalid timestamps. It
calculates the mean, median, p95, p99 and maximum without silent realignment.
It does not certify the sensor or edge pairing.

For a longer MIDI test, increase `PLV_BENCHMARK_CHORDS`. The report retains RSS
and CPU samples with elapsed time. Counters and hashes cover the entire
sequence; probe latencies cover at most the latest 100,000 events. These timings
exclude cleanup messages sent after the final snapshot. The reconnection
monitor is disabled during benchmark preparation without changing the saved
RTP peer.
