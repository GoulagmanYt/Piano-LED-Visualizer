import threading
import time
from enum import Enum
from pathlib import Path

import mido

from lib.functions import clear_ledstrip_state, fastColorWipe
from lib.log_setup import logger
from lib.song_file_security import SongFileError, validate_song_filename
from lib.song_rename import catalog_lock, require_catalog_writable, validate_song_binding
from lib.reliable_midi_playback_client import (
    DEFAULT_START_DELAY_MS,
    ReliableMidiPlaybackClient,
    ReliablePlaybackError,
    compile_midi_messages,
)


NATIVE_RTP_START_DELAY_MS = 100


class PlaybackState(str, Enum):
    STOPPED = "stopped"
    RUNNING = "running"
    STOPPING = "stopping"
    ERROR = "error"


class MidiPlaybackScheduler:
    def __init__(self, midiports, saving, menu, ledsettings, ledstrip, reliable_client_factory=None):
        self.midiports = midiports
        self.saving = saving
        self.menu = menu
        self.ledsettings = ledsettings
        self.ledstrip = ledstrip
        self.state = PlaybackState.STOPPED
        self.current_song = self._catalog_song = None
        self.stop_event = threading.Event()
        self._lock = threading.RLock()
        self.reliable_client_factory = reliable_client_factory or ReliableMidiPlaybackClient.from_settings
        self._reliable_handle = None
        self._stop_cleanup_pending = 0
        self.playback_mode = None
        self.last_error = None

    @property
    def is_playing(self):
        return self.state == PlaybackState.RUNNING

    def stop(self):
        handle = None
        with catalog_lock, self._lock:
            self._stop_cleanup_pending += 1
            was_active = self.state in (PlaybackState.RUNNING, PlaybackState.STOPPING)
            try:
                if self.state == PlaybackState.RUNNING:
                    self.state = PlaybackState.STOPPING
                self.stop_event.set()
                self.saving.is_playing_midi.clear()
                self._clear_scheduled_forward(source="midifile")
                self._clear_file_queue()
                handle = self._reliable_handle
                self._reliable_handle = None
            except Exception:
                self._stop_cleanup_pending -= 1
                raise

        try:
            if handle is not None:
                handle.stop()
        finally:
            try:
                self._send_playback_panic()
            finally:
                with catalog_lock, self._lock:
                    self._stop_cleanup_pending -= 1
                    if self.current_song is None and not self._stop_cleanup_pending:
                        self._catalog_song = None
                    if not was_active and not self._stop_cleanup_pending:
                        self.stop_event.clear()
                        self.state = PlaybackState.STOPPED
                    logger.info("midi_playback transition=stopped")

    def catalog_song(self):
        with self._lock:
            return self._catalog_song

    def play(self, song_path, song_binding=None):
        with catalog_lock, self._lock:
            silencing = getattr(self.midiports, 'is_silencing_output', None)
            panic_pending = callable(silencing) and silencing() is True
            already_active = (self._catalog_song is not None
                              or self.state in (PlaybackState.RUNNING, PlaybackState.STOPPING)
                              or self._stop_cleanup_pending > 0 or panic_pending)
            if not already_active:
                try:
                    song_path = validate_song_filename(song_path, allowed_extensions={"mid"})
                    require_catalog_writable(Path("Songs"))
                    if song_binding is not None:
                        validate_song_binding(Path("Songs") / song_path, song_binding)
                except SongFileError as error:
                    self.last_error = str(error)
                    logger.warning("Cannot start playback: %s", error)
                    return False
                self.state = PlaybackState.RUNNING
                self.current_song = self._catalog_song = song_path
                self.stop_event.clear()
                self.saving.is_playing_midi.clear()
                self.saving.is_playing_midi[song_path] = True
                self.playback_mode = "reliable"
                self.last_error = None
                logger.info("midi_playback transition=running song=%s", song_path)

        if already_active:
            self._show_message(song_path, "Already playing")
            return False

        try:
            self._show_message("Playing: ", song_path)
            if self.ledstrip is not None and self.ledsettings is not None:
                fastColorWipe(self.ledstrip.strip, True, self.ledsettings)
            mid = mido.MidiFile("Songs/" + song_path)
            compiled = compile_midi_messages(mid)
            return self._play_reliable(song_path, compiled)
        except FileNotFoundError:
            self.state = PlaybackState.ERROR
            self._show_message(song_path, "File not found")
            return False
        except Exception as e:
            self.state = PlaybackState.ERROR
            self._show_message(song_path, "Error while playing song " + str(e))
            logger.warning(e)
            return False
        finally:
            try:
                self._clear_file_queue()
                if self.ledstrip is not None:
                    try:
                        clear_ledstrip_state(self.ledstrip)
                    except Exception as error:
                        logger.debug("LED cleanup failed: %s", error)
            finally:
                with catalog_lock, self._lock:
                    self._reliable_handle = None
                    self.saving.is_playing_midi.clear()
                    self.current_song = None
                    if not self._stop_cleanup_pending:
                        self._catalog_song = None
                    self.stop_event.clear()
                    if self.state != PlaybackState.ERROR:
                        self.state = PlaybackState.STOPPED

    def _play_reliable(self, song_path, compiled):
        try:
            client = self.reliable_client_factory(self._usersettings())
            handle = client.play_events(song_path, compiled, start_delay_ms=DEFAULT_START_DELAY_MS)
            with self._lock:
                if self.stop_event.is_set() or self.state != PlaybackState.RUNNING:
                    handle.stop()
                    return False
                self._reliable_handle = handle
        except Exception as e:
            if not isinstance(e, ReliablePlaybackError):
                e = ReliablePlaybackError(str(e))
            logger.warning(f"Reliable MIDI playback unavailable: {e}")
            with self._lock:
                if self.stop_event.is_set():
                    return False
                self.playback_mode = "native_rtp_fallback"
                self.last_error = str(e)
            self._show_message(song_path, "Using RTP fallback")
            logger.info("midi_playback fallback=native_rtp song=%s", song_path)
            return self._play_native_rtp_events(song_path, compiled)

        t0 = handle.start_perf
        self._play_local_events(song_path, compiled, t0)
        if self.stop_event.is_set():
            handle.stop()
            with self._lock:
                if self._reliable_handle is handle:
                    self._reliable_handle = None
            return False

        completion_timeout = max(5.0, compiled.total_delay_s + 5.0)
        try:
            completed = handle.wait_completed(timeout=completion_timeout)
        except Exception:
            with self._lock:
                if self._reliable_handle is handle:
                    self._reliable_handle = None
            if self.stop_event.is_set():
                return False
            raise
        with self._lock:
            if self._reliable_handle is handle:
                self._reliable_handle = None
        processed = int(completed.get("processed", -1))
        dropped = int(completed.get("dropped", -1))
        if processed != compiled.total or dropped != 0:
            with self._lock:
                self.state = PlaybackState.ERROR
            logger.warning(
                "Reliable MIDI playback incomplete: processed=%s expected=%s dropped=%s",
                processed,
                compiled.total,
                dropped,
            )
            return False
        logger.info(
            "reliable_midi_playback complete song=%s processed=%s max_late_us=%s",
            song_path,
            processed,
            completed.get("maxLateUs"),
        )
        return True

    def _play_native_rtp_events(self, song_path, compiled):
        """Stream a compiled song through the regular RTP output queue.

        Events are scheduled one timestamp group at a time. This keeps memory
        bounded for large songs while ensuring simultaneous MIDI events are
        placed in the forwarding queue before their deadline.
        """
        start_perf = time.perf_counter() + (NATIVE_RTP_START_DELAY_MS / 1000.0)
        local_messages = compiled.local_messages
        index = 0
        scheduled = 0

        while index < len(local_messages):
            if self.stop_event.is_set():
                logger.info("midi_playback transition=stopping song=%s", song_path)
                return False

            due_us = local_messages[index][0]
            due_time = start_perf + (due_us / 1_000_000.0)
            group_end = index
            while group_end < len(local_messages) and local_messages[group_end][0] == due_us:
                _, message = local_messages[group_end]
                outgoing = message.copy(time=0)
                # stop() uses the same lock to cancel and clear the queue.
                # Admission must finish before that clear, or observe the
                # cancellation; no remainder of a chord may follow the panic.
                with self._lock:
                    if self.stop_event.is_set():
                        return False
                    queued = self.midiports.schedule_rtp_message(
                        outgoing,
                        due_time=due_time,
                        source="midifile",
                    )
                if queued:
                    scheduled += 1
                group_end += 1

            delay = max(0.0, due_time - time.perf_counter())
            if delay > 0 and self.stop_event.wait(delay):
                logger.info("midi_playback transition=stopping song=%s", song_path)
                return False

            for local_index in range(index, group_end):
                _, message = local_messages[local_index]
                if self.stop_event.is_set():
                    return False
                if self.midiports.should_process_locally(message):
                    self._enqueue_file_message(message.copy(time=0), due_time)
            index = group_end

        logger.info(
            "native_rtp_midi_playback complete song=%s scheduled=%s total=%s",
            song_path,
            scheduled,
            compiled.total,
        )
        return True

    def _play_local_events(self, song_path, compiled, start_perf):
        index = 0
        local_messages = compiled.local_messages
        while index < len(local_messages):
            if self.stop_event.is_set():
                logger.info("midi_playback transition=stopping song=%s", song_path)
                break
            due_us = local_messages[index][0]
            due_time = start_perf + (due_us / 1_000_000.0)
            delay = max(0.0, due_time - time.perf_counter())
            if delay > 0:
                if self.stop_event.wait(delay):
                    logger.info("midi_playback transition=stopping song=%s", song_path)
                    break
            if self.stop_event.is_set():
                logger.info("midi_playback transition=stopping song=%s", song_path)
                break

            while index < len(local_messages) and local_messages[index][0] == due_us:
                _, message = local_messages[index]
                if self.stop_event.is_set():
                    break
                if self.midiports.should_process_locally(message):
                    self._enqueue_file_message(message.copy(time=0), due_time)
                index += 1

    def _show_message(self, title, message, duration_ms=2000):
        """Show an LCD notice without ever blocking playback, stop() or cleanup.

        MenuLCD.render_message() sleeps for `duration_ms` while holding the LCD
        lock, so it must never run on the playback path or under self._lock.
        """
        menu = self.menu
        if menu is None:
            return

        def _render():
            try:
                menu.render_message(title, message, duration_ms)
            except Exception as e:
                logger.debug(f"LCD notice failed: {e}")

        threading.Thread(target=_render, name="playback-notice", daemon=True).start()

    def _usersettings(self):
        return getattr(self.midiports, "usersettings", None)

    def _enqueue_file_message(self, msg, timestamp):
        if hasattr(self.midiports, "enqueue_file_message"):
            self.midiports.enqueue_file_message(msg, timestamp)
            return
        if hasattr(self.midiports, "queues"):
            self.midiports.queues.enqueue_file(msg, timestamp=timestamp)
        else:
            self.midiports.midifile_queue.append((msg, timestamp))

    def _clear_file_queue(self):
        if hasattr(self.midiports, "queues"):
            self.midiports.queues.clear_file()
        else:
            self.midiports.midifile_queue.clear()

    def _clear_scheduled_forward(self, source=None):
        if hasattr(self.midiports, "clear_scheduled_rtp_messages"):
            self.midiports.clear_scheduled_rtp_messages(source=source)
        elif hasattr(self.midiports, "queues"):
            self.midiports.queues.clear_scheduled_forward(source=source)

    def _send_playback_panic(self):
        request = getattr(self.midiports, 'request_all_notes_off', None)
        if callable(request):
            request()
            return
        if hasattr(self.midiports, "send_all_notes_off"):
            try:
                self.midiports.send_all_notes_off()
            except Exception as e:
                logger.debug(f"MIDI panic send failed: {e}")
