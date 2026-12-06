import math
import subprocess
import threading
import time

import mido

from lib import connectall
from lib.buffered_midi_input import open_midi_input
from lib.midi_connection_manager import MidiConnectionManager
from lib.midi_queues import MidiQueues
from lib.midi_teardown import MidiTeardown
from lib.log_setup import logger
from lib.midiport_resolver import (
    PortResolutionStatus,
    descriptive_port_name,
    filter_valid_input_ports,
    is_auto_input_port,
    is_port_disabled,
    is_valid_input_port,
    is_valid_output_port,
    pick_default_input_port,
    pick_default_output_port,
    port_is_present,
    refresh_runtime_port_name,
    resolve_input_port,
    resolve_output_port,
)
from lib.runtime_diagnostics import RuntimeDiagnostics

# Cache for MIDI port names to avoid repeated slow scans
_cached_input_names = None
_cached_output_names = None
_cache_lock = threading.Lock()
IGNORED_RTP_MESSAGE_TYPES = frozenset(
    {
        "clock",
        "active_sensing",
        "start",
        "stop",
        "continue",
        "reset",
        "songpos",
        "song_select",
        "tune_request",
    }
)

WEBSOCKET_MIDI_MAX_TEXT_LENGTH = 4096


class _WebSocketMidiInputError(ValueError):
    """Validation failure with a fixed reason safe for diagnostics."""


def _parse_websocket_midi_message(text: str) -> mido.Message:
    if not isinstance(text, str):
        raise _WebSocketMidiInputError("invalid input type")
    if len(text) > WEBSOCKET_MIDI_MAX_TEXT_LENGTH:
        raise _WebSocketMidiInputError("input too long")

    parts = text.removeprefix("midi_event").split()
    if not parts or parts[0] not in ("note_on", "note_off", "control_change"):
        raise _WebSocketMidiInputError("unsupported message type")

    msg_type, *tokens = parts
    # The wire format allows omitted fields and unrelated extension tokens.
    fields: dict[str, int | float] = {
        "channel": 0, "note": 0, "velocity": 0, "control": 0, "value": 0, "time": 0,
    }
    for token in tokens:
        key, _, raw_value = token.partition("=")
        if key == "controller":
            key = "control"
        if key not in fields:
            continue

        try:
            if key == "time":
                value = float(raw_value)
                if not math.isfinite(value):
                    raise ValueError
            else:
                value = int(raw_value)
                if not 0 <= value <= (15 if key == "channel" else 127):
                    raise ValueError
        except ValueError:
            raise _WebSocketMidiInputError("invalid field") from None
        fields[key] = value

    if msg_type == "control_change":
        return mido.Message(
            msg_type,
            channel=fields["channel"],
            time=fields["time"],
            control=fields["control"],
            value=fields["value"],
        )
    return mido.Message(
        msg_type,
        channel=fields["channel"],
        time=fields["time"],
        note=fields["note"],
        velocity=fields["velocity"],
    )


def _get_cached_input_names():
    """Get input port names, using cache if available."""
    global _cached_input_names
    with _cache_lock:
        if _cached_input_names is None:
            try:
                _cached_input_names = mido.get_input_names()
            except Exception as e:
                logger.warning(f"Failed to get input names: {e}")
                _cached_input_names = []
        return _cached_input_names.copy()


def _get_cached_output_names():
    """Get output port names, using cache if available."""
    global _cached_output_names
    with _cache_lock:
        if _cached_output_names is None:
            try:
                _cached_output_names = mido.get_output_names()
            except Exception as e:
                logger.warning(f"Failed to get output names: {e}")
                _cached_output_names = []
        return _cached_output_names.copy()


def _refresh_port_cache():
    """Refresh the cached port names."""
    global _cached_input_names, _cached_output_names
    with _cache_lock:
        try:
            _cached_input_names = mido.get_input_names()
        except Exception as e:
            logger.warning(f"Failed to refresh input names: {e}")
            _cached_input_names = []
        try:
            _cached_output_names = mido.get_output_names()
        except Exception as e:
            logger.warning(f"Failed to refresh output names: {e}")
            _cached_output_names = []


WEBSOCKET_PUBLISH_IDLE_TIMEOUT_S = 0.05  # safety net only; producers wake the worker


class MidiPorts:
    def __init__(self, usersettings, *, defer_start=False):
        self._closing = False
        self._lifecycle_lock = threading.Lock()
        self._input_lock = threading.RLock()
        self._teardown = MidiTeardown(self._cleanup_ports, name='midi-ports-cleanup')
        self.usersettings = usersettings
        self.runtime_diagnostics = RuntimeDiagnostics()
        self._websocket_midi_logged_rejections = set()

        # midi queues contain tuples (midi_msg, timestamp)
        self.queues = MidiQueues()
        self.learning_bridge_enabled = str(usersettings.get_setting_value("midi_bridge_mode")) == "learning"
        self.learning_bridge = None
        if self.learning_bridge_enabled:
            from lib.learning_bridge import LearningBridge
            self.learning_bridge = LearningBridge(
                self.queues, usersettings,
                practice_active=lambda: bool(
                    getattr(getattr(self, 'practice_state', None), 'practice_active', False)
                    or getattr(getattr(self, 'learning', None), 'is_started_midi', False)
                ),
                activity=lambda: (setattr(self, 'last_activity', time.time()), self.queues.activity.set()),
            )
        self.queues.set_forwarding_enabled(False)
        self._output_lock = threading.RLock()
        self.midifile_queue = self.queues.file_queue
        self.midi_queue = self.queues.live_visualizer_queue
        self.learning_midi_queue = self.queues.live_learning_queue
        self.websocket_midi_queue = self.queues.websocket_queue
        self.live_forward_queue = self.queues.live_forward_queue
        self.scheduled_forward_queue = self.queues.scheduled_forward_queue
        self.websocket_publish_queue = self.queues.websocket_publish_queue

        self.queue_reserved_noteoff_slots = self.queues.reserved_noteoff_slots
        self.drop_counter = 0
        self.drop_counts = {}
        self.ignored_counts = {}
        self.received_count = 0
        self._received_at_reset = 0
        self.practice_state = None
        self.forward_stats = {
            "live_sent": 0,
            "live_send_errors": 0,
            "websocket_sent": 0,
            "websocket_dropped": 0,
            "send_time_total_ms": 0.0,
            "send_time_max_ms": 0.0,
            "scheduled_sent": 0,
            "scheduled_late_messages": 0,
            "scheduled_late_max_ms": 0.0,
            "scheduled_late_last_ms": 0.0,
        }

        self.last_activity = 0
        self.inport = None
        self.playport = None
        self.actual_input_port = None
        self.actual_play_port = None
        self.last_resolved_input_port = None
        self.last_resolved_play_port = None
        self.last_resolution_reason = {}
        self.port_runtime_reconnects = 0
        self.connection_manager = MidiConnectionManager(self)
        self.last_reconnect_time = None
        self.reconnect_count = 0
        self.midipending = None
        self.midi_monitor_thread = None
        self.monitor_running = False
        self.monitor_stop = threading.Event()
        self.on_input_connected = None
        self.worker_running = False
        self.live_forward_thread = None
        self.websocket_publish_thread = None
        self.ignored_message_types = set(IGNORED_RTP_MESSAGE_TYPES)
        self._cached_ignored_set = frozenset(self.ignored_message_types)
        self.forward_backoff_until = 0.0
        self.forward_condition = threading.Condition()
        self._output_lock = threading.RLock()

        self.portname = "inport"
        if not defer_start:
            self.open_ports_and_start()

    def open_ports_and_start(self):
        """Open native ports and start MIDI I/O after catalog recovery."""
        # Known python-rtmidi first-access quirk on some systems.
        try:
            _get_cached_input_names()
        except Exception:
            logger.warning(
                "First access to mido failed. Possibly from known issue: "
                "https://github.com/SpotlightKid/python-rtmidi/issues/138"
            )

        self.setup_ports()
        self.start_background_workers()

    def _ensure_runtime_diagnostics(self):
        if not hasattr(self, "runtime_diagnostics") or self.runtime_diagnostics is None:
            self.runtime_diagnostics = RuntimeDiagnostics()
        return self.runtime_diagnostics

    def _refresh_port_cache(self):
        return _refresh_port_cache()

    def _get_cached_input_names(self):
        return _get_cached_input_names()

    def _get_cached_output_names(self):
        return _get_cached_output_names()

    def port_is_present(self, actual_port, available_ports):
        return port_is_present(actual_port, available_ports)

    def _queue_oldest_age_ms(self, queue, now_perf=None):
        if not queue:
            return 0.0
        if now_perf is None:
            now_perf = time.perf_counter()
        try:
            oldest = queue[0]
        except IndexError:
            # A consumer may drain the final item after the nonempty check.
            # Diagnostics must not turn a successful MIDI send into a retry.
            return 0.0
        if queue is self.scheduled_forward_queue and hasattr(self, "queues"):
            oldest = oldest[2]
        if not isinstance(oldest, tuple) or len(oldest) < 2:
            return 0.0
        timestamp = oldest[1]
        if not isinstance(timestamp, (int, float)):
            return 0.0
        return max(0.0, (now_perf - timestamp) * 1000.0)

    def has_Listeners_or_active_burst(self):
        """Return True if RTP forwarding or input queues have active traffic in flight."""
        queues = getattr(self, "queues", None)
        if queues is None:
            return bool(getattr(self, "live_forward_queue", None) or getattr(self, "midi_queue", None))
        return bool(
            getattr(queues, "live_forward_queue", None)
            or getattr(queues, "live_visualizer_queue", None)
            or getattr(queues, "guide_queue", None)
            or getattr(queues, "learning_piano_queue", None)
        )

    def refresh_queue_diagnostics(self, now_perf=None, force=False):
        self._sync_queue_drop_counters()
        diagnostics = self._ensure_runtime_diagnostics()
        if now_perf is None:
            now_perf = time.perf_counter()
        if not force and now_perf < getattr(self, '_next_queue_diagnostics', 0.0):
            return
        self._next_queue_diagnostics = now_perf + 0.05

        queues = {
            "live_input": self.midi_queue,
            "learning_input": getattr(self, "learning_midi_queue", []),
            "midi_file": self.midifile_queue,
            "websocket_input": self.websocket_midi_queue,
            "live_forward": self.live_forward_queue,
            "scheduled_forward": self.scheduled_forward_queue,
            "websocket_publish": self.websocket_publish_queue,
        }
        for name, queue in queues.items():
            diagnostics.observe_queue(
                name,
                depth=len(queue),
                oldest_age_ms=self._queue_oldest_age_ms(queue, now_perf=now_perf),
            )

    def _increment_drop(self, key):
        self.drop_counter += 1
        self.drop_counts[key] = self.drop_counts.get(key, 0) + 1

    def _sync_queue_drop_counters(self):
        queues = getattr(self, "queues", None)
        if queues is None:
            return
        drop_counter = getattr(queues, "drop_counter", self.drop_counter)
        if drop_counter != self.drop_counter:
            self.drop_counter = drop_counter
            self.drop_counts = dict(getattr(queues, "drop_counts", self.drop_counts))

    def _increment_ignored(self, key):
        self.ignored_counts[key] = self.ignored_counts.get(key, 0) + 1

    def _classify_message(self, msg):
        msg_type = getattr(msg, "type", None)
        if msg_type == "note_off":
            return "note_off"
        if msg_type == "note_on":
            if getattr(msg, "velocity", 0) == 0:
                return "note_off"
            return "note_on"
        if msg_type == "control_change":
            return "control_change"
        return "other"

    def _queue_with_policy(self, queue, item, source, reserve_slots=0, count_drops=True):
        msg = item[0] if isinstance(item, tuple) else item
        event_type = self._classify_message(msg)
        soft_limit = queue.maxlen - reserve_slots if queue.maxlen else None

        if queue.maxlen:
            if event_type == "note_off":
                if len(queue) >= queue.maxlen:
                    if count_drops:
                        self._increment_drop(f"{source}_{event_type}")
                    return False
            elif soft_limit is not None and len(queue) >= max(0, soft_limit):
                key = f"{source}_{event_type if event_type == 'note_on' else 'noncritical'}"
                if count_drops:
                    self._increment_drop(key)
                return False

        queue.append(item)
        return True

    def enqueue_file_message(self, msg, timestamp=None):
        if timestamp is None:
            timestamp = time.perf_counter()
        if hasattr(self, "queues"):
            return self.queues.enqueue_file(msg, timestamp=timestamp)
        self.midifile_queue.append((msg, timestamp))
        return True

    def enqueue_live_message(self, msg, timestamp=None):
        if timestamp is None:
            timestamp = time.perf_counter()
        if hasattr(self, "queues"):
            queued = self.queues.enqueue_live(msg, timestamp=timestamp)
            self._sync_queue_drop_counters()
            return queued
        queued_visualizer = self._queue_with_policy(
            self.midi_queue,
            (msg, timestamp),
            "live",
            reserve_slots=self.queue_reserved_noteoff_slots,
        )
        learning_queue = getattr(self, "learning_midi_queue", None)
        if learning_queue is None:
            return queued_visualizer
        queued_learning = self._queue_with_policy(
            learning_queue,
            (msg, timestamp),
            "learning",
            reserve_slots=self.queue_reserved_noteoff_slots,
            count_drops=False,
        )
        return queued_visualizer or queued_learning

    def _should_ignore_live_message(self, msg):
        ignored_set = getattr(self, "_cached_ignored_set", None)
        if ignored_set is None:
            ignored_set = frozenset(set(IGNORED_RTP_MESSAGE_TYPES) | set(getattr(self, "ignored_message_types", set())))
            try:
                self._cached_ignored_set = ignored_set
            except Exception:
                pass
        return getattr(msg, "type", None) in ignored_set

    def _notify_forward_worker(self):
        condition = getattr(self, "forward_condition", None)
        if condition is None:
            return
        with condition:
            condition.notify()

    def should_process_locally(self, msg):
        return self._classify_message(msg) in {"note_on", "note_off", "control_change"}

    def enqueue_rtp_message(self, msg, msg_timestamp=None, source="forward"):
        if getattr(self, '_closing', False):
            return False
        if self._should_ignore_live_message(msg):
            ignored_type = getattr(msg, "type", "unknown")
            self._increment_ignored(ignored_type)
            diagnostics = self._ensure_runtime_diagnostics()
            diagnostics.increment_counter("ignored_rtp_messages")
            return False

        if msg_timestamp is None:
            msg_timestamp = time.perf_counter()

        if hasattr(self, "queues"):
            queued = self.queues.enqueue_live_forward(msg, timestamp=msg_timestamp, source=source)
            self._sync_queue_drop_counters()
        else:
            queued = self._queue_with_policy(
                self.live_forward_queue,
                (msg, msg_timestamp),
                source,
                reserve_slots=self.queue_reserved_noteoff_slots,
            )
        if queued:
            self._notify_forward_worker()
        self.refresh_queue_diagnostics(now_perf=msg_timestamp)
        return queued

    def schedule_rtp_message(self, msg, due_time, source="scheduled_forward", enqueued_at=None):
        if getattr(self, '_closing', False):
            return False
        if self._should_ignore_live_message(msg):
            ignored_type = getattr(msg, "type", "unknown")
            self._increment_ignored(ignored_type)
            diagnostics = self._ensure_runtime_diagnostics()
            diagnostics.increment_counter("ignored_rtp_messages")
            return False

        if enqueued_at is None:
            enqueued_at = time.perf_counter()

        due_time = float(due_time)
        if hasattr(self, "queues"):
            queued = self.queues.enqueue_scheduled_forward(
                msg,
                enqueued_at=enqueued_at,
                due_time=due_time,
                source=source,
            )
            self._sync_queue_drop_counters()
        else:
            item = (msg, enqueued_at, due_time)
            queued = self._queue_with_policy(
                self.scheduled_forward_queue,
                item,
                source,
                reserve_slots=self.queue_reserved_noteoff_slots,
            )
            if queued and len(self.scheduled_forward_queue) > 1:
                last_due = self.scheduled_forward_queue[-2][2]
                if due_time < last_due:
                    self.scheduled_forward_queue.pop()
                    insert_at = len(self.scheduled_forward_queue)
                    for index, existing in enumerate(self.scheduled_forward_queue):
                        if due_time < existing[2]:
                            insert_at = index
                            break
                    self.scheduled_forward_queue.insert(insert_at, item)

        diagnostics = self._ensure_runtime_diagnostics()
        diagnostics.increment_counter("scheduled_rtp_messages")
        diagnostics.set_gauge("scheduled_rtp_next_due_in_ms", max(0.0, (due_time - enqueued_at) * 1000.0))
        if queued:
            self._notify_forward_worker()
        self.refresh_queue_diagnostics(now_perf=enqueued_at)
        return queued

    def _format_websocket_midi_message(self, msg):
        msg_type = getattr(msg, "type", "")
        if msg_type not in ("note_on", "note_off"):
            return None
        channel = getattr(msg, "channel", 0)
        note = getattr(msg, "note", 0)
        velocity = getattr(msg, "velocity", 0)
        time_val = getattr(msg, "time", 0)
        return f"midi_event{msg_type} channel={channel} note={note} velocity={velocity} time={time_val}"

    def _flush_live_forward_queue_once(self):
        with self._get_output_lock():
            return self._flush_output_locked()

    def _get_output_lock(self):
        if not hasattr(self, "_output_lock"):
            self._output_lock = threading.RLock()
        return self._output_lock

    def _get_input_lock(self):
        return self.__dict__.setdefault('_input_lock', threading.RLock())

    def _get_lifecycle_lock(self):
        # This state lock never protects a native MIDI operation or a join.
        return self.__dict__.setdefault('_lifecycle_lock', threading.Lock())

    def _flush_output_locked(self):
        port = self.playport
        if port is None:
            if hasattr(self, "queues"):
                self.queues.set_forwarding_enabled(False)
            return False

        now_perf = time.perf_counter()
        if now_perf < getattr(self, "forward_backoff_until", 0.0):
            return False

        if hasattr(self, "queues"):
            live_item = self.queues.peek_live_forward()
            scheduled_item = self.queues.peek_due_scheduled_forward(now_perf=now_perf)
            # Merge by delivery time so a sustained live backlog cannot starve
            # scheduled playback, while preserving older live messages first.
            if live_item is not None and (
                scheduled_item is None or live_item[1] <= scheduled_item[2]
            ):
                msg = live_item[0]
                sent = self._send_rtp_message(msg, send_started=now_perf)
                if sent:
                    self._ensure_runtime_diagnostics().record_duration(
                        'rtp_live_queue_wait', now_perf - live_item[1])
                    self.queues.pop_live_forward()
                else:
                    self.forward_backoff_until = now_perf + 0.05
                return sent

            if scheduled_item is None:
                next_item = self.queues.peek_next_scheduled_forward()
                if next_item is not None:
                    due_time = next_item[2]
                    diagnostics = self._ensure_runtime_diagnostics()
                    diagnostics.set_gauge("scheduled_rtp_next_due_in_ms", max(0.0, (due_time - now_perf) * 1000.0))
                    self.refresh_queue_diagnostics(now_perf=now_perf)
                return False

            msg, _, due_time, _ = scheduled_item
            sent = self._send_rtp_message(msg, send_started=now_perf, scheduled_due_time=due_time)
            if sent:
                self.queues.pop_due_scheduled_forward(now_perf=now_perf, expected=scheduled_item)
            else:
                self.forward_backoff_until = now_perf + 0.05
            return sent

        scheduled_due = (
            self.scheduled_forward_queue
            and self.scheduled_forward_queue[0][2] <= now_perf
        )
        if self.live_forward_queue and (
            not scheduled_due
            or self.live_forward_queue[0][1] <= self.scheduled_forward_queue[0][2]
        ):
            msg, _ = self.live_forward_queue[0]
            sent = self._send_rtp_message(msg, send_started=now_perf)
            if sent:
                self.live_forward_queue.popleft()
            else:
                self.forward_backoff_until = now_perf + 0.05
            return sent

        if not self.scheduled_forward_queue:
            return False

        msg, _, due_time = self.scheduled_forward_queue[0]
        if due_time > now_perf:
            diagnostics = self._ensure_runtime_diagnostics()
            diagnostics.set_gauge("scheduled_rtp_next_due_in_ms", max(0.0, (due_time - now_perf) * 1000.0))
            self.refresh_queue_diagnostics(now_perf=now_perf)
            return False

        sent = self._send_rtp_message(msg, send_started=now_perf, scheduled_due_time=due_time)
        if sent:
            self.scheduled_forward_queue.popleft()
        else:
            self.forward_backoff_until = now_perf + 0.05
        return sent

    def _send_rtp_message(self, msg, send_started=None, scheduled_due_time=None):
        if getattr(self, '_closing', False):
            return False
        with self._get_output_lock():
            return self._send_output_locked(msg, send_started, scheduled_due_time)

    def _send_output_locked(self, msg, send_started=None, scheduled_due_time=None):
        if getattr(self, '_closing', False) or getattr(self, '_output_retiring', False):
            return False
        port = self.playport
        if port is None:
            return False
        if send_started is None:
            send_started = time.perf_counter()

        try:
            port.send(msg)
            self._send_failure_since = None
            elapsed_seconds = time.perf_counter() - send_started
            elapsed_ms = elapsed_seconds * 1000.0
            self.forward_stats["live_sent"] += 1
            self.forward_stats["send_time_total_ms"] += elapsed_ms
            if elapsed_ms > self.forward_stats["send_time_max_ms"]:
                self.forward_stats["send_time_max_ms"] = elapsed_ms
            diagnostics = self._ensure_runtime_diagnostics()
            diagnostics.record_duration("rtp_send", elapsed_seconds)
            diagnostics.increment_counter("rtp_send_calls")
            if scheduled_due_time is not None:
                late_ms = max(0.0, (send_started - scheduled_due_time) * 1000.0)
                self.forward_stats["scheduled_sent"] += 1
                self.forward_stats["scheduled_late_last_ms"] = late_ms
                diagnostics.set_gauge("scheduled_rtp_last_late_ms", round(late_ms, 4))
                if late_ms > 1.0:
                    self.forward_stats["scheduled_late_messages"] += 1
                    diagnostics.increment_counter("scheduled_rtp_late_messages")
                if late_ms > self.forward_stats["scheduled_late_max_ms"]:
                    self.forward_stats["scheduled_late_max_ms"] = late_ms
            return True
        except Exception as e:
            self.forward_stats["live_send_errors"] += 1
            logger.debug(f"Skipping playport send: {e}")
            self._ensure_runtime_diagnostics().increment_counter("rtp_send_errors")
            now = time.perf_counter()
            if getattr(self, "_send_failure_since", None) is None:
                self._send_failure_since = now
            elif now - self._send_failure_since >= 1.0:
                # A prolonged outage starts a fresh session, instead of
                # retaining unbounded stale notes for a later burst.
                if hasattr(self, "queues"):
                    self.queues.set_forwarding_enabled(False)
                self._silence_output(port)
                self._output_retiring = True
                try:
                    if port.close() is False:
                        raise RuntimeError('MIDI output cleanup pending')
                except Exception:
                    logger.error('Disconnected MIDI output cleanup failed; retaining ownership', exc_info=True)
                else:
                    self.playport = None
                    self.actual_play_port = None
            return False

    def _flush_websocket_publish_queue_once(self):
        if not self.websocket_publish_queue:
            return False

        if hasattr(self, "queues"):
            publish_item = self.queues.pop_websocket_publish()
        else:
            publish_item = self.websocket_publish_queue.popleft()
        if publish_item is None:
            return False

        msg, _ = publish_item
        publish_started = time.perf_counter()
        try:
            from webinterface import app_state, webinterface

            if not getattr(app_state, "practice_active", False):
                self.refresh_queue_diagnostics()
                return False

            midi_string = self._format_websocket_midi_message(msg)
            if midi_string is None:
                self.refresh_queue_diagnostics()
                return False

            if len(webinterface.websocket_midi_send) >= webinterface.websocket_midi_send.maxlen:
                self.forward_stats["websocket_dropped"] += 1
                self._ensure_runtime_diagnostics().increment_counter("websocket_publish_dropped")
                self.refresh_queue_diagnostics()
                return False

            webinterface.websocket_midi_send.append(midi_string)
            self.forward_stats["websocket_sent"] += 1
            elapsed_seconds = time.perf_counter() - publish_started
            diagnostics = self._ensure_runtime_diagnostics()
            diagnostics.record_duration("websocket_publish", elapsed_seconds)
            diagnostics.increment_counter("websocket_publish_calls")
            self.refresh_queue_diagnostics()
            return True
        except Exception:
            self._ensure_runtime_diagnostics().increment_counter("websocket_publish_errors")
            self.refresh_queue_diagnostics()
            return False

    def _live_forward_loop(self):
        while self.worker_running:
            sent_any = False
            for _ in range(256):
                if self._flush_live_forward_queue_once():
                    sent_any = True
                else:
                    break
            if sent_any:
                self.refresh_queue_diagnostics()
                continue

            timeout = 0.05
            now_perf = time.perf_counter()
            if hasattr(self, "queues"):
                next_item = self.queues.peek_next_scheduled_forward()
                if next_item is not None:
                    timeout = max(0.0, min(timeout, next_item[2] - now_perf))
            elif self.scheduled_forward_queue:
                timeout = max(0.0, min(timeout, self.scheduled_forward_queue[0][2] - now_perf))

            condition = getattr(self, "forward_condition", None)
            if condition is None:
                time.sleep(timeout)
                continue
            with condition:
                if not self.worker_running:
                    break
                # A producer may enqueue and notify between the empty check
                # above and this lock. Recheck under the condition so work
                # cannot miss its wakeup and wait for the 50ms idle timeout.
                now_perf = time.perf_counter()
                backoff = max(0.0, getattr(self, "forward_backoff_until", 0.0) - now_perf)
                if hasattr(self, "queues"):
                    live_item = self.queues.peek_live_forward()
                    next_item = self.queues.peek_next_scheduled_forward()
                else:
                    live_item = self.live_forward_queue[0] if self.live_forward_queue else None
                    next_item = self.scheduled_forward_queue[0] if self.scheduled_forward_queue else None
                due_now = next_item is not None and next_item[2] <= now_perf
                if self.playport is None:
                    timeout = 0.05
                elif live_item is not None or due_now:
                    if backoff <= 0.0:
                        continue
                    timeout = min(0.05, backoff)
                else:
                    timeout = 0.05
                    if next_item is not None:
                        timeout = min(timeout, max(backoff, next_item[2] - now_perf))
                condition.wait(timeout=timeout)

    def _websocket_publish_loop(self):
        wakeup = getattr(getattr(self, "queues", None), "websocket_publish_event", None)
        while self.worker_running:
            if wakeup is not None:
                # Clear before looking at the queue: a producer appending after
                # this point sets the event again, so no wakeup can be lost.
                wakeup.clear()
            if self._flush_websocket_publish_queue_once():
                continue
            if self.websocket_publish_queue:
                continue
            if wakeup is None:
                time.sleep(0.01)
            else:
                wakeup.wait(WEBSOCKET_PUBLISH_IDLE_TIMEOUT_S)

    def _wake_websocket_publish_worker(self):
        wakeup = getattr(getattr(self, "queues", None), "websocket_publish_event", None)
        if wakeup is not None:
            wakeup.set()

    def start_background_workers(self):
        with self._get_lifecycle_lock():
            return self._start_background_workers_locked()

    def _start_background_workers_locked(self):
        if getattr(self, '_closing', False):
            raise RuntimeError('Cannot restart MIDI workers while shutdown is requested')
        if self.worker_running:
            return

        self.worker_running = True
        if not hasattr(self, "forward_condition") or self.forward_condition is None:
            self.forward_condition = threading.Condition()
        self.live_forward_thread = threading.Thread(target=self._live_forward_loop, daemon=True)
        self.websocket_publish_thread = threading.Thread(target=self._websocket_publish_loop, daemon=True)
        self.live_forward_thread.start()
        self.websocket_publish_thread.start()

    def _get_teardown(self):
        return self.__dict__.setdefault(
            '_teardown', MidiTeardown(self._cleanup_ports, name='midi-ports-cleanup'),
        )

    @property
    def shutdown_status(self):
        return self._get_teardown().status

    def close(self, timeout=2):
        """Bound the caller's wait while a daemon retains unfinished handles.

        Python cannot cancel a native send/panic/close. Repeated calls share
        the same cleanup owner until it finishes; failed cleanup can be retried.
        """
        deadline = None if timeout is None else time.monotonic() + max(0.0, timeout)
        with self._get_lifecycle_lock():
            self._closing = True
            self.worker_running = False
            self.monitor_running = False
        self.monitor_stop.set()
        self._notify_forward_worker()
        self._wake_websocket_publish_worker()
        caller = threading.current_thread()
        owned_threads = (
            self.midi_monitor_thread, self.live_forward_thread, self.websocket_publish_thread,
            getattr(self.inport, '_thread', None),
        )
        remaining = None if deadline is None else max(0.0, deadline - time.monotonic())
        panic = getattr(self, '_panic_owner', None)
        owns_panic = panic is not None and panic.is_owner_thread
        complete = self._get_teardown().close(0 if caller in owned_threads or owns_panic else remaining)
        diagnostics = getattr(self, 'runtime_diagnostics', None)
        if diagnostics is not None:
            diagnostics.set_gauge('midi_shutdown_incomplete', int(not complete))
        return complete

    def _cleanup_ports(self):
        # Waiting for a native owner is allowed here, never on close()'s caller.
        for worker in (self.midi_monitor_thread, self.live_forward_thread, self.websocket_publish_thread):
            if worker is not None and worker.ident is not None:
                worker.join()
                if worker.is_alive():
                    return False
        panic = getattr(self, '_panic_owner', None)
        if panic is not None and not panic.wait_done():
            return False
        bridge = getattr(self, 'learning_bridge', None)
        if bridge is not None and not bridge.close(timeout=None):
            return False
        # Reconnects and cleanup take input then output, never the reverse.
        with self._get_input_lock(), self._get_output_lock():
            for name in ('inport', 'playport'):
                port = getattr(self, name, None)
                if name == 'playport':
                    self.queues.set_forwarding_enabled(False)
                    self._silence_output(port)
                if port is not None and port.close() is False:
                    return False
                setattr(self, name, None)
        return True

    def _safe_close_port(self, port_handle):
        if port_handle is None:
            return
        try:
            port_handle.close()
        except Exception:
            pass

    def _resolve_input_target(self, requested_port, available_inputs, primary=True):
        # A secondary input must never self-heal or replace primary diagnostics.
        if not primary:
            return resolve_input_port(requested_port, available_inputs)

        if not is_auto_input_port(requested_port):
            if not is_valid_input_port(requested_port):
                fallback = pick_default_input_port(available_inputs)
                if fallback:
                    self.usersettings.change_setting_value("input_port", fallback)
                    self.last_resolved_input_port = fallback
                    self.last_resolution_reason["input"] = "Self-healed invalid input port to real device"
                    return {
                        "selected_port": fallback,
                        "status": PortResolutionStatus.AUTO_SELECTED,
                        "reason": self.last_resolution_reason["input"],
                    }
            resolution = resolve_input_port(requested_port, available_inputs)
            self.last_resolved_input_port = resolution.selected_port
            self.last_resolution_reason["input"] = resolution.reason
            return resolution

        selected = pick_default_input_port(available_inputs, preferred_port=self.actual_input_port)
        self.last_resolved_input_port = selected
        self.last_resolution_reason["input"] = "Auto-selected safe input port, preferring current device"
        return {
            "selected_port": selected,
            "status": PortResolutionStatus.AUTO_SELECTED,
            "reason": self.last_resolution_reason["input"],
        }

    def _resolve_output_target(self, requested_port, available_outputs, available_inputs=None):
        if is_port_disabled(requested_port):
            self.last_resolved_play_port = None
            self.last_resolution_reason["play"] = "Playback port disabled by configuration"
            return {
                "selected_port": None,
                "status": PortResolutionStatus.DISABLED,
                "reason": self.last_resolution_reason["play"],
            }

        if requested_port and requested_port != "default":
            resolution = resolve_output_port(
                requested_port,
                available_outputs,
                available_inputs=available_inputs,
            )
            if resolution.status == PortResolutionStatus.DISABLED:
                self.last_resolved_play_port = None
                self.last_resolution_reason["play"] = resolution.reason
                return resolution

            if resolution.selected_port:
                self.last_resolved_play_port = resolution.selected_port
                self.last_resolution_reason["play"] = resolution.reason
                return resolution

            if (
                self.actual_play_port
                and port_is_present(self.actual_play_port, available_outputs)
                and is_valid_output_port(self.actual_play_port, available_inputs=available_inputs)
            ):
                selected = refresh_runtime_port_name(self.actual_play_port, available_outputs)
                self.last_resolved_play_port = selected
                self.last_resolution_reason["play"] = (
                    f"{resolution.reason}; keeping current valid playback port"
                )
                return {
                    "selected_port": selected,
                    "status": PortResolutionStatus.RESOLVED_COMPATIBLE,
                    "reason": self.last_resolution_reason["play"],
                }

            self.last_resolved_play_port = None
            self.last_resolution_reason["play"] = (
                f"{resolution.reason}; waiting for explicit playback port"
            )
            return {
                "selected_port": None,
                "status": PortResolutionStatus.UNAVAILABLE,
                "reason": self.last_resolution_reason["play"],
            }

        selected = pick_default_output_port(available_outputs, available_inputs=available_inputs)
        self.last_resolved_play_port = selected
        self.last_resolution_reason["play"] = "Auto-selected first safe output port"
        return {
            "selected_port": selected,
            "status": PortResolutionStatus.AUTO_SELECTED,
            "reason": self.last_resolution_reason["play"],
        }

    def _resolve_selected_port(self, resolution):
        if isinstance(resolution, dict):
            return resolution["selected_port"]
        return resolution.selected_port

    def _should_keep_current_port(self, requested_port, actual_port, port_handle, available_ports, selected_port, force):
        if force or port_handle is None or actual_port is None or getattr(port_handle, 'closed', False):
            return False
        if not port_is_present(actual_port, available_ports):
            return False
        if requested_port and requested_port != "default":
            return selected_port == actual_port
        return selected_port == actual_port

    def _refresh_runtime_port_labels(
        self, available_inputs=None, available_outputs=None, refresh_auto_input=False,
    ):
        if available_inputs is None:
            available_inputs = _get_cached_input_names()
        if available_outputs is None:
            available_outputs = _get_cached_output_names()

        previous_input_port = self.actual_input_port
        previous_play_port = self.actual_play_port
        settings = getattr(self, "usersettings", None)
        auto_input = settings is not None and is_auto_input_port(settings.get_setting_value("input_port"))
        # Only input reconnection may relabel Auto: diagnostics/output refresh
        # must not hide the fact that the input handle still uses the old name.
        if not auto_input or refresh_auto_input:
            input_candidates = filter_valid_input_ports(available_inputs) if auto_input else available_inputs
            self.actual_input_port = refresh_runtime_port_name(
                self.actual_input_port, input_candidates, match_alsa_slot=not auto_input,
            )
        self.actual_play_port = refresh_runtime_port_name(self.actual_play_port, available_outputs)
        return {
            "input_changed": previous_input_port != self.actual_input_port,
            "play_changed": previous_play_port != self.actual_play_port,
        }

    def _configure_input_backend_filters(self, input_port):
        try:
            from lib.alsa_input_buffer import enlarge_input_pools
            enlarge_input_pools()
        except OSError as error:
            logger.warning("Unable to enlarge ALSA input pool: %s", error)
        backend = getattr(input_port, "_rt", None)
        ignore_types = getattr(backend, "ignore_types", None)
        if not callable(ignore_types):
            return False

        try:
            # Filter MIDI timing traffic before it reaches the Python callback.
            ignore_types(sysex=False, timing=True, active_sense=True)
            return True
        except Exception as e:
            logger.warning("Failed to enable backend MIDI input filters: %s", e)
            return False

    def _notify_input_connected(self, port_name):
        callback = getattr(self, "on_input_connected", None)
        if not callable(callback):
            return
        try:
            callback(port_name)
        except Exception as e:
            logger.warning("MIDI input connected callback failed: %s", e)

    def _reconnect_input(self, force=False):
        if getattr(self, '_closing', False):
            return False
        with self._get_input_lock():
            if getattr(self, '_closing', False):
                return False
            return self._reconnect_input_locked(force)

    def _reconnect_input_locked(self, force=False):
        available_inputs = _get_cached_input_names()
        runtime_label_changes = self._refresh_runtime_port_labels(
            available_inputs=available_inputs,
            available_outputs=_get_cached_output_names(),
            refresh_auto_input=True,
        )
        requested_port = self.usersettings.get_setting_value("input_port")
        resolution = self._resolve_input_target(requested_port, available_inputs)
        selected_port = self._resolve_selected_port(resolution)

        can_keep_current_port = self._should_keep_current_port(
            requested_port,
            self.actual_input_port,
            self.inport,
            available_inputs,
            selected_port,
            force,
        )
        if can_keep_current_port and not runtime_label_changes["input_changed"]:
            return False
        if runtime_label_changes["input_changed"]:
            self.port_runtime_reconnects = getattr(self, "port_runtime_reconnects", 0) + 1
            self._ensure_runtime_diagnostics().increment_counter("port_runtime_reconnects")

        previous_input_port = self.actual_input_port
        old_port = self.inport
        if old_port is not None and old_port.close() is False:
            raise RuntimeError('MIDI input cleanup pending; refusing to reopen')
        self.inport = None
        self.actual_input_port = None

        if selected_port is None or getattr(self, '_closing', False):
            return old_port is not None

        try:
            self.inport = open_midi_input(selected_port, callback=self.msg_callback)
            if getattr(self, '_closing', False):
                return True
            self._configure_input_backend_filters(self.inport)
            self.actual_input_port = selected_port
            logger.info("Input port active: %s", selected_port)
            if previous_input_port is None:
                self._notify_input_connected(selected_port)
        except Exception as e:
            logger.info("Can't load input port '%s': %s", selected_port, e)
            # A backend-filter failure still leaves a live acquired handle.
            # Keep it if cleanup fails, so the next attempt can retire it.
            if self.inport is not None and self.inport.close() is not False:
                self.inport = None
            self.actual_input_port = None

        return True

    def _reconnect_output(self, force=False):
        if getattr(self, '_closing', False):
            return False
        with self._get_output_lock():
            return self._reconnect_output_locked(force)

    @staticmethod
    def _silence_output(port):
        if port is None:
            return True
        try:
            for channel in range(16):
                for control in (64, 123, 120):
                    port.send(mido.Message('control_change', channel=channel, control=control, value=0))
            return True
        except Exception:
            logger.warning("Unable to silence disconnected MIDI output")
            return False

    def _reconnect_output_locked(self, force=False):
        if getattr(self, '_closing', False):
            return False
        available_inputs = _get_cached_input_names()
        available_outputs = _get_cached_output_names()
        runtime_label_changes = self._refresh_runtime_port_labels(
            available_inputs=available_inputs,
            available_outputs=available_outputs,
        )
        requested_port = self.usersettings.get_setting_value("play_port")
        resolution = self._resolve_output_target(
            requested_port,
            available_outputs,
            available_inputs=available_inputs,
        )
        selected_port = self._resolve_selected_port(resolution)

        can_keep_current_port = self._should_keep_current_port(
            requested_port,
            self.actual_play_port,
            self.playport,
            available_outputs,
            selected_port,
            force,
        )
        if (can_keep_current_port and not runtime_label_changes["play_changed"]
                and not getattr(self, '_output_retiring', False)):
            return False
        if runtime_label_changes["play_changed"]:
            self.port_runtime_reconnects = getattr(self, "port_runtime_reconnects", 0) + 1
            self._ensure_runtime_diagnostics().increment_counter("port_runtime_reconnects")

        old_port = self.playport
        had_old_port = old_port is not None
        if hasattr(self, "queues"):
            self.queues.set_forwarding_enabled(False)
        self._output_retiring = old_port is not None
        self._silence_output(old_port)
        if old_port is not None and old_port.close() is False:
            raise RuntimeError('MIDI output cleanup pending; refusing to reopen')
        self.playport = None
        self.actual_play_port = None
        old_port = None

        if getattr(self, '_closing', False):
            return had_old_port

        if selected_port is None and requested_port and requested_port != "default":
            _refresh_port_cache()
            available_outputs = _get_cached_output_names()
            resolution = self._resolve_output_target(
                requested_port,
                available_outputs,
                available_inputs=available_inputs,
            )
            selected_port = self._resolve_selected_port(resolution)

        if selected_port is None:
            self._safe_close_port(old_port)
            return had_old_port

        try:
            self.playport = mido.open_output(selected_port)
            if getattr(self, '_closing', False):
                return True
            self._silence_output(self.playport)
            self._output_retiring = False
            if hasattr(self, "queues"):
                self.queues.set_forwarding_enabled(True)
            self.forward_backoff_until = 0.0
            self.actual_play_port = selected_port
            if requested_port != selected_port and not is_port_disabled(requested_port):
                self.usersettings.change_setting_value("play_port", selected_port)
            logger.info("Play port active: %s", selected_port)
        except Exception as e:
            logger.info("Can't load play port '%s': %s", selected_port, e)
            self.playport = None
            self.actual_play_port = None

        self._safe_close_port(old_port)
        return True

    def _connect_port(self, port_type):
        """Connect or reconnect input or output port."""
        if port_type in ("output", "playport"):
            return self._reconnect_output(force=True)
        elif port_type in ("input", "inport"):
            return self._reconnect_input(force=True)
        return False

    def _close_standard_ports_for_bridge(self):
        if getattr(self, '_closing', False):
            return False
        with self._get_input_lock(), self._get_output_lock():
            if getattr(self, '_closing', False):
                return False
            return self._close_standard_ports_for_bridge_locked()

    def _close_standard_ports_for_bridge_locked(self):
        """Ensure standard inport and playport are closed when LearningBridge owns MIDI routing."""
        for name in ('inport', 'playport'):
            port = getattr(self, name, None)
            if port is not None and port.close() is False:
                raise RuntimeError('MIDI cleanup pending; refusing to switch routing mode')
            setattr(self, name, None)
        self.actual_input_port = None
        self.actual_play_port = None

    def setup_ports(self, clean_direct_links=False):
        """Initialize or reconcile MIDI ports according to current mode."""
        if getattr(self, '_closing', False):
            return False
        if getattr(self, "learning_bridge_enabled", False) and self.learning_bridge is not None:
            self._close_standard_ports_for_bridge()
            try:
                _refresh_port_cache()
                inputs = _get_cached_input_names()
                outputs = _get_cached_output_names()
                if clean_direct_links and hasattr(self.learning_bridge, "disconnect_direct_alsa_links"):
                    self.learning_bridge.disconnect_direct_alsa_links(inputs, outputs)
                self.learning_bridge.reconcile(inputs, outputs)
            except Exception as error:
                logger.warning("Learning bridge reconciliation failed during setup_ports: %s", error)
            return

        # Standard mode (non-bridge) port setup
        _refresh_port_cache()
        self._reconnect_input(force=True)
        self._reconnect_output(force=True)

    def disconnect_all_ports(self):
        """Disconnect all ALSA sequencer subscriptions and re-reconcile LearningBridge if active."""
        try:
            subprocess.run(["aconnect", "-x"], check=False, capture_output=True, text=True, timeout=3)
        except Exception as error:
            logger.warning("Failed to execute aconnect -x: %s", error)

        if getattr(self, "learning_bridge_enabled", False) and self.learning_bridge is not None:
            self._close_standard_ports_for_bridge()
            self.learning_bridge.reset_after_alsa_flush()
            self.setup_ports()

    def set_learning_bridge_mode(self, enabled):
        """Dynamically switch Standard MIDI and Synthesia Learning Bridge modes."""
        if getattr(self, '_closing', False):
            raise RuntimeError('Cannot change MIDI mode while shutdown is requested')
        target_enabled = bool(enabled) and str(enabled).strip().lower() not in (
            "0", "false", "off", "normal", "light_show"
        )
        bridge = getattr(self, 'learning_bridge', None)
        if bridge is not None:
            if not target_enabled and not bridge.close():
                raise RuntimeError('Learning MIDI cleanup incomplete; refusing to reopen ports')
            if target_enabled and bridge._closed:
                with self._get_lifecycle_lock():
                    if getattr(self, '_closing', False) or not bridge.reopen():
                        raise RuntimeError('Learning MIDI cleanup incomplete; refusing to reopen ports')
        self.usersettings.change_setting_value(
            "midi_bridge_mode", "learning" if target_enabled else "normal"
        )

        if target_enabled == getattr(self, "learning_bridge_enabled", False):
            if target_enabled and self.learning_bridge is not None:
                self.learning_bridge.refresh_settings(self.usersettings)
                self.setup_ports(clean_direct_links=True)
            return

        self.learning_bridge_enabled = target_enabled
        if target_enabled:
            from lib.learning_bridge import LearningBridge
            self._close_standard_ports_for_bridge()
            if self.learning_bridge is None:
                bridge = LearningBridge(
                    self.queues,
                    self.usersettings,
                    practice_active=lambda: bool(
                        getattr(getattr(self, "practice_state", None), "practice_active", False)
                        or getattr(getattr(self, "learning", None), "is_started_midi", False)
                    ),
                    activity=lambda: (setattr(self, "last_activity", time.time()), self.queues.activity.set()),
                )
                with self._get_lifecycle_lock():
                    if getattr(self, '_closing', False):
                        raise RuntimeError('Cannot change MIDI mode while shutdown is requested')
                    self.learning_bridge = bridge
            else:
                with self._get_lifecycle_lock():
                    if getattr(self, '_closing', False) or not self.learning_bridge.reopen():
                        raise RuntimeError('Learning MIDI cleanup incomplete; refusing to reopen ports')
                self.learning_bridge.refresh_settings(self.usersettings)
            self.setup_ports(clean_direct_links=True)
        else:
            if self.learning_bridge is not None:
                self.learning_bridge.close()
            self.setup_ports()

    def _extract_device_name(self, port_string):
        """Extract device name from a port string."""
        descriptive_name = descriptive_port_name(port_string)
        if not descriptive_name:
            return None

        parts = descriptive_name.split()
        if not parts:
            return None

        device_part = parts[0]
        if ":" in device_part:
            device_part = device_part.split(":")[0]
        return device_part

    def _extract_descriptive_port_name(self, port_string):
        return descriptive_port_name(port_string)

    def connectall(self):
        """Reconnect mido ports and then manage aconnect connections."""
        if getattr(self, "learning_bridge_enabled", False):
            logger.warning("connectall is disabled while Learning bridge mode is active")
            return
        self.connection_manager.connectall()

    def add_instance(self, menu):
        self.menu = menu

    def _notify_menu(self, title, message, duration_ms=1500):
        """Show an LCD notice, then restore the menu. Never raises."""
        menu = getattr(self, "menu", None)
        if menu is None:
            return
        try:
            menu.render_message(title, message, duration_ms)
            menu.show()
        except Exception as e:
            logger.debug(f"LCD notice failed: {e}")

    def change_port(self, port, portname, async_notice=False):
        if getattr(self, '_closing', False):
            raise RuntimeError('Cannot change MIDI ports while shutdown is requested')
        """Switch an input/play port.

        MenuLCD.render_message() sleeps for the whole notice delay, so web
        callers pass async_notice=True to get their HTTP response right away
        instead of 1.5 s later; the LCD itself keeps the sequential behaviour.
        """
        failed = False
        try:
            if port == "inport":
                self.usersettings.change_setting_value("input_port", portname)
                self._reconnect_input(force=True)
                if self.actual_input_port is None and not is_auto_input_port(portname):
                    raise RuntimeError(f"Unable to activate input port '{portname}'")
            elif port == "playport":
                self.usersettings.change_setting_value("play_port", portname)
                self._reconnect_output(force=True)
                if self.actual_play_port is None and not is_port_disabled(portname):
                    raise RuntimeError(f"Unable to activate play port '{portname}'")
        except Exception:
            failed = True

        title = ("Can't change " if failed else "Changing ") + port + " to:"
        if async_notice:
            threading.Thread(
                target=self._notify_menu,
                args=(title, portname, 1500),
                name="port-change-notice",
                daemon=True,
            ).start()
        else:
            self._notify_menu(title, portname, 1500)

    def reconnect_ports(self, force=False):
        """Reconnect input and output ports deterministically."""
        if hasattr(self, "connection_manager"):
            self.connection_manager.reconnect_ports(force=force)
            return
        _refresh_port_cache()
        changed_input = self._reconnect_input(force=force)
        changed_output = self._reconnect_output(force=force)
        if force or changed_input or changed_output:
            self.reconnect_count += 1
            self.last_reconnect_time = time.time()

    def ports_need_reconnect(self):
        if hasattr(self, "connection_manager"):
            return self.connection_manager.ports_need_reconnect()
        _refresh_port_cache()
        available_inputs = _get_cached_input_names()
        available_outputs = _get_cached_output_names()

        requested_input = self.usersettings.get_setting_value("input_port")
        requested_output = self.usersettings.get_setting_value("play_port")

        input_resolution = self._resolve_input_target(requested_input, available_inputs)
        output_resolution = self._resolve_output_target(
            requested_output,
            available_outputs,
            available_inputs=available_inputs,
        )

        selected_input = self._resolve_selected_port(input_resolution)
        selected_output = self._resolve_selected_port(output_resolution)

        if selected_input != self.actual_input_port:
            return True
        if selected_output != self.actual_play_port:
            return True
        if selected_input and not port_is_present(self.actual_input_port, available_inputs):
            return True
        if selected_output and not port_is_present(self.actual_play_port, available_outputs):
            return True
        return False

    def ensure_ports_ready(self):
        if self.ports_need_reconnect():
            self.reconnect_ports(force=False)
            return True
        return False

    def get_rtp_diagnostics(self):
        self._refresh_runtime_port_labels()
        self.refresh_queue_diagnostics()
        send_count = self.forward_stats["live_sent"]
        avg_send_ms = (
            self.forward_stats["send_time_total_ms"] / send_count
            if send_count else 0.0
        )
        return {
            "connection_state": {
                "input_ready": (self.inport is not None and self.actual_input_port is not None
                                and not getattr(self.inport, 'closed', False)),
                "play_ready": self.playport is not None and self.actual_play_port is not None,
                "monitor_running": bool(self.monitor_running),
            },
            "drop_counter": self.drop_counter,
            "drop_counts": dict(self.drop_counts),
            "ignored_counts": dict(self.ignored_counts),
            "queue_depths": {
                "live_input": len(self.midi_queue),
                "learning_input": len(getattr(self, "learning_midi_queue", [])),
                "midi_file": len(self.midifile_queue),
                "websocket_input": len(self.websocket_midi_queue),
                "live_forward": len(self.live_forward_queue),
                "scheduled_forward": len(self.scheduled_forward_queue),
                "websocket_publish": len(self.websocket_publish_queue),
            },
            "actual_input_port": self.actual_input_port,
            "actual_play_port": self.actual_play_port,
            "last_resolved_input_port": self.last_resolved_input_port,
            "last_resolved_play_port": self.last_resolved_play_port,
            "last_resolution_reason": dict(self.last_resolution_reason),
            "last_reconnect_time": self.last_reconnect_time,
            "reconnect_count": self.reconnect_count,
            "port_runtime_reconnects": getattr(self, "port_runtime_reconnects", 0),
            "live_sent": self.forward_stats["live_sent"],
            "live_send_errors": self.forward_stats["live_send_errors"],
            "websocket_sent": self.forward_stats["websocket_sent"],
            "websocket_dropped": self.forward_stats["websocket_dropped"],
            "scheduled_sent": self.forward_stats["scheduled_sent"],
            "scheduled_late_messages": self.forward_stats["scheduled_late_messages"],
            "scheduled_late_max_ms": round(self.forward_stats["scheduled_late_max_ms"], 4),
            "avg_send_ms": round(avg_send_ms, 4),
            "max_send_ms": round(self.forward_stats["send_time_max_ms"], 4),
        }

    def get_runtime_diagnostics(self):
        self.refresh_queue_diagnostics(force=True)
        diagnostics = self._ensure_runtime_diagnostics().snapshot()
        diagnostics['counters']['midi_callback_calls'] = (
            getattr(self, 'received_count', 0) - getattr(self, '_received_at_reset', 0))
        diagnostics["rtp"] = {
            "drop_counter": self.drop_counter,
            "drop_counts": dict(self.drop_counts),
            "ignored_counts": dict(self.ignored_counts),
                "reconnect_count": self.reconnect_count,
                "port_runtime_reconnects": getattr(self, "port_runtime_reconnects", 0),
            "live_send_errors": self.forward_stats["live_send_errors"],
            "websocket_dropped": self.forward_stats["websocket_dropped"],
            "scheduled_late_messages": self.forward_stats["scheduled_late_messages"],
        }
        diagnostics["metadata"].update(
            {
                "actual_input_port": self.actual_input_port,
                "actual_play_port": self.actual_play_port,
                "last_resolved_input_port": self.last_resolved_input_port,
                "last_resolved_play_port": self.last_resolved_play_port,
                "input_ready": (self.inport is not None and self.actual_input_port is not None
                                and not getattr(self.inport, 'closed', False)),
                "play_ready": self.playport is not None and self.actual_play_port is not None,
            }
        )
        return diagnostics

    def reset_runtime_diagnostics(self):
        self._received_at_reset = getattr(self, 'received_count', 0)
        self._ensure_runtime_diagnostics().reset()

    def msg_callback(self, msg):
        if getattr(self, '_closing', False):
            return
        # In Learning mode only the bridge's explicitly tagged inputs are used.
        # Fail closed even while the bridge is waiting for missing ports.
        if getattr(self, "learning_bridge_enabled", False):
            return
        callback_started = time.perf_counter()
        if self._should_ignore_live_message(msg):
            self._increment_ignored(getattr(msg, "type", "unknown"))
            diagnostics = self._ensure_runtime_diagnostics()
            diagnostics.increment_counter("ignored_realtime_messages")
            diagnostics.record_duration("midi_callback", time.perf_counter() - callback_started)
            return

        ts = time.perf_counter()
        # The backend invokes one input callback serially. Keep this counter
        # out of the shared diagnostics lock on the input hot path.
        self.received_count = getattr(self, 'received_count', 0) + 1
        self.last_activity = time.time()
        
        is_note = self._classify_message(msg) in ("note_on", "note_off")
        publish_note = is_note and bool(
            getattr(getattr(self, 'practice_state', None), 'practice_active', False))
        if hasattr(self, "queues"):
            wake_forward = self.queues.enqueue_all_live(msg, timestamp=ts, source="rtp_rx", is_note=publish_note)
            if wake_forward:
                self._notify_forward_worker()
        else:
            self.enqueue_live_message(msg, timestamp=ts)
            self.enqueue_rtp_message(msg, msg_timestamp=ts)

            if publish_note:
                self._queue_with_policy(
                    self.websocket_publish_queue,
                    (msg, ts),
                    "websocket_publish",
                    reserve_slots=0,
                )

        # Skip costly diagnostics overhead during high throughput
        if not hasattr(self, "queues"):
            diagnostics = self._ensure_runtime_diagnostics()
            diagnostics.increment_counter("midi_callback_calls")
            diagnostics.record_duration("midi_callback", time.perf_counter() - callback_started)
            self.refresh_queue_diagnostics(now_perf=ts)

    def add_websocket_midi_message(self, msg_string: str) -> bool:
        """Validate MIDI text before queuing it for rendering and forwarding."""
        started = time.perf_counter()
        diagnostics = self._ensure_runtime_diagnostics()
        try:
            msg = _parse_websocket_midi_message(msg_string)
        except _WebSocketMidiInputError as error:
            diagnostics.increment_counter("websocket_midi_rejected")
            reason = str(error)
            # Keep logging work bounded even when a client repeats a bad message.
            if reason not in self._websocket_midi_logged_rejections:
                self._websocket_midi_logged_rejections.add(reason)
                logger.warning("Rejected WebSocket MIDI input (%s)", reason)
            return False

        ts = time.perf_counter()
        self.last_activity = time.time()
        if hasattr(self, "queues"):
            self.queues.enqueue_websocket(msg, timestamp=ts)
            self._sync_queue_drop_counters()
        else:
            self._queue_with_policy(
                self.websocket_midi_queue,
                (msg, ts),
                "websocket_input",
                reserve_slots=self.queue_reserved_noteoff_slots,
            )
        self.enqueue_rtp_message(msg, msg_timestamp=ts, source="websocket")
        diagnostics.increment_counter("websocket_midi_messages")
        diagnostics.record_duration("websocket_midi_parse", ts - started)
        self.refresh_queue_diagnostics(now_perf=ts)
        return True

    def clear_websocket_midi_queue(self):
        """Clear the websocket MIDI queue."""
        if hasattr(self, "queues"):
            self.queues.clear_websocket()
        else:
            self.websocket_midi_queue.clear()

    def clear_scheduled_rtp_messages(self, source=None):
        if hasattr(self, "queues"):
            return self.queues.clear_scheduled_forward(source=source)
        if source is None:
            removed = len(self.scheduled_forward_queue)
            self.scheduled_forward_queue.clear()
            return removed
        kept = []
        removed = 0
        for item in self.scheduled_forward_queue:
            item_source = item[3] if len(item) > 3 else None
            if item_source == source:
                removed += 1
            else:
                kept.append(item)
        self.scheduled_forward_queue.clear()
        self.scheduled_forward_queue.extend(kept)
        return removed

    def send_all_notes_off(self):
        sent_any = False
        for channel in range(16):
            for control, value in ((64, 0), (120, 0), (123, 0)):
                msg = mido.Message(
                    "control_change",
                    channel=channel,
                    control=control,
                    value=value,
                    time=0,
                )
                sent_any = self._send_rtp_message(msg) or sent_any
        return sent_any

    def _silence_current_output(self):
        with self._get_output_lock():
            if getattr(self, '_closing', False):
                return False
            return self._silence_output(self.playport)

    def request_all_notes_off(self):
        """Coalesce asynchronous panics; never wait for a native send here."""
        with self._get_lifecycle_lock():
            if getattr(self, '_closing', False):
                return False
            panic = getattr(self, '_panic_owner', None)
            if panic is None or not panic.status['pending']:
                panic = MidiTeardown(self._silence_current_output, name='midi-panic-owner')
                self._panic_owner = panic
                panic.start()
            return panic.status['error'] is None

    def is_silencing_output(self):
        panic = getattr(self, '_panic_owner', None)
        return panic is not None and panic.status['pending']

    def start_midi_monitor(self):
        """Start monitoring for MIDI device changes and auto-connect."""
        with self._get_lifecycle_lock():
            return self._start_midi_monitor_locked()

    def _start_midi_monitor_locked(self):
        if getattr(self, '_closing', False):
            raise RuntimeError('Cannot restart MIDI monitor while shutdown is requested')
        if self.midi_monitor_thread is None or not self.midi_monitor_thread.is_alive():
            self.monitor_running = True
            self.monitor_stop.clear()
            self.midi_monitor_thread = threading.Thread(target=self.auto_reconnect_loop, daemon=True)
            self.midi_monitor_thread.start()
            logger.info("MIDI device monitor started")

    def stop_midi_monitor(self):
        """Stop monitoring for MIDI device changes."""
        self.monitor_running = False
        self.monitor_stop.set()
        monitor = self.midi_monitor_thread
        if monitor is not None and monitor is not threading.current_thread() and monitor.is_alive():
            monitor.join(timeout=1)
        if monitor is not None and monitor.is_alive():
            logger.warning("MIDI device monitor did not stop before the shutdown deadline")
            return False
        logger.info("MIDI device monitor stopped")
        return True

    def _auto_reconnect_once(self, last_input_present, last_secondary_present, last_play_present):
        _refresh_port_cache()
        input_names = _get_cached_input_names()
        output_names = _get_cached_output_names()

        bridge = getattr(self, "learning_bridge", None)
        if bridge is not None:
            bridge.reconcile(input_names, output_names)
            return last_input_present, last_secondary_present, last_play_present

        input_port = self.usersettings.get_setting_value("input_port")
        secondary_input_port = self.usersettings.get_setting_value("secondary_input_port")
        play_port = self.usersettings.get_setting_value("play_port")

        input_present = bool(self._resolve_selected_port(self._resolve_input_target(input_port, input_names)))
        secondary_present = bool(
            self._resolve_selected_port(self._resolve_input_target(secondary_input_port, input_names, primary=False))
        ) if secondary_input_port and secondary_input_port != "default" else False
        play_present = bool(
            self._resolve_selected_port(
                self._resolve_output_target(play_port, output_names, available_inputs=input_names)
            )
        )

        input_restored = input_present and (last_input_present is False)
        secondary_restored = secondary_present and (last_secondary_present is False)
        play_restored = play_present and (last_play_present is False)
        input_missing = (self.inport is None or self.actual_input_port is None
                         or getattr(self.inport, 'closed', False))

        play_missing = (
            self.playport is None or self.actual_play_port is None
        ) and play_present and self.usersettings.get_setting_value("play_port") not in ("off", "disabled", None)

        if input_missing and input_present:
            logger.info("MIDI input available while no input is open. Reconnecting ports.")
            self.reconnect_ports(force=False)
        elif play_missing and play_present:
            logger.info("MIDI play port available while no play port is open. Reconnecting ports.")
            self.reconnect_ports(force=False)
        elif input_restored or secondary_restored:
            logger.info("MIDI input port restored. Triggering connectall()")
            try:
                self.connectall()
            except Exception as e:
                logger.info("connectall() raised: {}".format(e))
        elif self.ports_need_reconnect():
            logger.info("MIDI port runtime changed. Reconnecting ports.")
            self.reconnect_ports(force=False)
        elif play_restored:
            logger.info("MIDI play port restored. Reconnecting ports.")
            self.reconnect_ports(force=False)

        if input_restored:
            self._force_reconcile_rtp = True

        return input_present, secondary_present, play_present

    def auto_reconnect_loop(self):
        """
        Monitor configured input/secondary/play ports by name.
        Reconnect only when a previously missing compatible port becomes available.
        """
        last_input_present = None
        last_secondary_present = None
        last_play_present = None
        # Start at threshold so reconcile fires on the very first iteration
        # (critical for cold-boot auto-connect).
        reconcile_tick = 4

        while self.monitor_running:
            try:
                reconcile_tick += 1
                if reconcile_tick >= 4 or getattr(self, "_force_reconcile_rtp", False):
                    reconcile_tick = 0
                    self._force_reconcile_rtp = False
                    from lib.rtpmidi_diagnostics import reconcile_rtpmidi_autoconnect
                    rtp_res = reconcile_rtpmidi_autoconnect(self.usersettings)
                    if (
                        rtp_res
                        and rtp_res.get("success")
                        and rtp_res.get("result") != ["already_configured"]
                        and rtp_res.get("connected") is not False
                    ):
                        logger.info(
                            "RTP autoconnect updated session (port %s). Reconnecting play port.",
                            rtp_res.get("port"),
                        )
                        if not getattr(self, "learning_bridge_enabled", False):
                            self._reconnect_output(force=True)
                if not self.monitor_running:
                    break
                last_input_present, last_secondary_present, last_play_present = self._auto_reconnect_once(
                    last_input_present,
                    last_secondary_present,
                    last_play_present,
                )
                self.monitor_stop.wait(3)
            except Exception as e:
                logger.info("auto_reconnect_loop error: {}".format(e))
                self.monitor_stop.wait(5)
