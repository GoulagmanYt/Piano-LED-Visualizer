#!/usr/bin/env python3

import sys
import os
import fcntl
import signal
import threading
import time
import math
from pathlib import Path

from lib.activation_guard import startup_writes_allowed, validation_active
from lib.argument_parser import ArgumentParser
from lib.profile_manager import ProfileManager
from lib.song_file_security import SongFileError
from lib.song_rename import catalog_lock, recover_song_rename
from webinterface import app_state
from webinterface.views_api import _migrate_legacy_colon_song_files
from lib.component_initializer import ComponentInitializer
from lib.functions import fastColorWipe, screensaver, \
    manage_idle_animation, stop_animations, piano_connected_animation
from lib.gpio_handler import GPIOHandler
from lib.led_effects_processor import LEDEffectsProcessor
from lib.ledsettings import LedSettings
from lib.ledstrip import LedStrip
from lib.menulcd import MenuLCD
from lib.midi_event_processor import MIDIEventProcessor
from lib.midi_runtime_tuning import configure_midi_cpu_affinity
from lib.color_mode import ColorMode
from lib.webinterface_manager import WebInterfaceManager
from lib.state_manager import StateManager
from lib.display_refresh_policy import DisplayRefreshPolicy
from lib.rpi_drivers import Color

from lib.log_setup import logger


def restart_script():
    """Restart the current script."""
    python = sys.executable
    os.execl(python, python, *sys.argv)


class VisualizerApp:
    def __init__(self):
        # Bound Python GIL handoff delays between MIDI, rendering and DMA.
        sys.setswitchinterval(0.001)
        self._midi_cpu = configure_midi_cpu_affinity()
        self.stop_event = threading.Event()
        self._shutdown_done = False
        self._screensaver_thread = None
        self._housekeeping_thread = None
        self.ci = None
        self.component_initializer = None
        signal.signal(signal.SIGTERM, self.handle_shutdown)
        signal.signal(signal.SIGINT, self.handle_shutdown)
        self.fh = self._writers_lock = None
        self.ensure_singleton()
        os.chdir(Path(__file__).resolve().parent)
        if not startup_writes_allowed():
            raise RuntimeError("The updater has not authorized this service start")

        app_state.runtime_ready = not validation_active()
        app_state.profile_manager = ProfileManager()
        if app_state.runtime_ready:
            self._initialize_catalog()

        # State tracking
        self.last_sustain = 0
        self.pedal_deadzone = 10
        self._input_detected_blink_lock = threading.Lock()

        # Initialize components
        self.args = ArgumentParser().args
        self.component_initializer = ComponentInitializer.__new__(ComponentInitializer)
        self.ci = self.component_initializer
        self.component_initializer.__init__(self.args)
        self.ci.menu.shutdown_event = self.stop_event
        self.ci.midiports.on_input_connected = self.handle_input_connected
        
        self.color_mode = ColorMode(self.ci.ledsettings.color_mode,
                                    self.ci.ledsettings)
        self.color_mode_name = self.ci.ledsettings.color_mode
        
        # Initialize state manager first
        self.state_manager = StateManager(self.ci.usersettings)
        self.ci.midiports.state_manager = self.state_manager
        
        self.gpio_handler = GPIOHandler(self.args, self.ci.midiports, self.ci.menu,
                                        self.ci.ledstrip, self.ci.ledsettings,
                                        self.ci.usersettings, self.state_manager)
        self.web_interface_manager = WebInterfaceManager(self.args, self.ci.usersettings,
                                                         self.ci.ledsettings,
                                                         self.ci.ledstrip,
                                                         self.ci.learning,
                                                         self.ci.saving,
                                                         self.ci.midiports,
                                                         self.ci.menu,
                                                         self.ci.hotspot,
                                                         self.ci.platform,
                                                         self.state_manager)
        self.midi_event_processor = MIDIEventProcessor(self.ci.midiports,
                                                       self.ci.ledstrip,
                                                       self.ci.ledsettings,
                                                       self.ci.usersettings,
                                                       self.ci.saving,
                                                       self.ci.learning,
                                                       self.ci.menu,
                                                       self.color_mode,
                                                       self.state_manager)
        self.led_effects_processor = LEDEffectsProcessor(self.ci.ledstrip,
                                                         self.ci.ledsettings,
                                                         self.ci.menu,
                                                         self.color_mode,
                                                         self.last_sustain,
                                                         self.pedal_deadzone,
                                                         runtime_diagnostics=self.ci.midiports.runtime_diagnostics)
        self.runtime_diagnostics = self.ci.midiports.runtime_diagnostics
        if self._midi_cpu is not None:
            self.runtime_diagnostics.set_metadata('midi_cpu_affinity', self._midi_cpu)
        self._instrument_strip_show()

        # Frame rate counters
        self.event_loop_stamp = time.perf_counter()
        self.frame_count = 0
        self.frame_avg_stamp = time.perf_counter()
        self.last_frame_time = time.perf_counter()
        self.backlight_cleared = False

        # State tracking
        self.display_cycle = 0
        self.screen_hold_time = 16
        self.ledshow_timestamp = time.time()
        self.display_refresh_policy = DisplayRefreshPolicy()
        self._last_lcd_keepalive = time.time()
        self._screensaver_was_running = False

    def _instrument_strip_show(self):
        strip = self.ci.ledstrip.strip
        if getattr(strip.show, "_plv_runtime_wrapped", False):
            return

        original_show = strip.show
        diagnostics = self.runtime_diagnostics
        show_lock = threading.RLock()
        self._strip_show_lock = show_lock
        self._last_strip_show_end = 0.0
        self._min_dma_frame_interval = 0.0045  # 4.5ms DMA busy window guard (~220 FPS ceiling)
        self._led_frame_dirty = False

        def instrumented_show(*args, **kwargs):
            with show_lock:
                show_started = time.perf_counter()
                try:
                    return original_show(*args, **kwargs)
                finally:
                    now_done = time.perf_counter()
                    self._last_strip_show_end = now_done
                    diagnostics.increment_counter("strip_show_calls")
                    diagnostics.record_duration("strip_show", now_done - show_started)

        instrumented_show._plv_runtime_wrapped = True
        strip.show = instrumented_show

    def _run_timed(self, metric_name, callback, *args):
        started = time.perf_counter()
        result = callback(*args)
        self.runtime_diagnostics.record_duration(metric_name, time.perf_counter() - started)
        return result

    def handle_input_connected(self, port_name):
        logger.info("MIDI input detected: %s", port_name)
        threading.Thread(
            target=self._play_connection_animation,
            args=(port_name,),
            daemon=True,
        ).start()

    def _play_connection_animation(self, port_name):
        if not self._input_detected_blink_lock.acquire(blocking=False):
            return
        try:
            ci = getattr(self, "ci", None)
            if ci is None:
                return
            piano_connected_animation(ci.ledstrip, ci.ledsettings, ci.midiports)
        except Exception as error:
            logger.warning("Could not play piano connection animation: %s", error)
        finally:
            self._input_detected_blink_lock.release()

    def handle_shutdown(self, signum, frame):
        self.stop_event.set()
        if self.ci is not None and hasattr(self.ci, 'midiports'):
            self.ci.midiports.queues.activity.set()

    def shutdown(self):
        if self._shutdown_done:
            return
        self._shutdown_done = True
        self.stop_event.set()
        ci = self.ci
        if ci is None:
            self._release_process_locks()
            return
        menu = getattr(ci, 'menu', None)
        if menu is not None:
            menu.is_animation_running = False
            menu.is_idle_animation_running = False
            menu.screensaver_is_running = False
        # Freeze output first; late animation/UI writes become harmless no-ops.
        strip = getattr(getattr(ci, 'ledstrip', None), 'strip', None)
        strip_released = strip is None
        incomplete = []
        cleanups = ((strip, 'close', 'LED/DMA'),
                    (getattr(ci, 'learning', None), 'stop_learning', 'learning'),
                    (getattr(ci, 'playback_scheduler', None), 'stop', 'playback'),
                    (getattr(ci, 'midiports', None), 'close', 'MIDI'),
                    (getattr(ci, 'usersettings', None), 'save_changes', 'settings'))
        for component, method, label in cleanups:
            cleanup = getattr(component, method, None)
            if cleanup is None:
                if component is strip and strip is not None:
                    incomplete.append(label)
                continue
            try:
                if label == "settings":
                    released = cleanup(during_quiesce=app_state.runtime_ready) is not False
                else:
                    released = cleanup() is not False
                if component is strip:
                    strip_released = released
                if not released:
                    incomplete.append(label)
            except Exception:
                incomplete.append(label)
                logger.exception("Shutdown cleanup failed")
        for worker in (self._housekeeping_thread, self._screensaver_thread,
                       getattr(getattr(ci, 'learning', None), 't', None), getattr(menu, 't', None)):
            if worker is not None and worker is not threading.current_thread():
                worker.join(timeout=2)
        from lib.rpi_drivers import GPIO
        if strip_released:
            GPIO.cleanup()
        else:
            logger.warning("GPIO cleanup deferred: LED/DMA owner has not released the output")
        self._release_process_locks()
        if incomplete:
            logger.warning("Shutdown incomplete; resources retained or cleanup failed: %s", ', '.join(incomplete))
        else:
            logger.info("Shutdown complete: LEDs black, DMA and MIDI released")

    def _housekeeping_loop(self):
        # Blocking LCD/screensaver, disk and network operations stay off render.
        while not self.stop_event.is_set():
            if validation_active():
                self.stop_event.wait(0.1)
                continue
            ci = self.ci
            now = time.time()
            try:
                self.check_screensaver(ci.midiports, ci.menu, now)
                manage_idle_animation(ci.ledstrip, ci.ledsettings, ci.menu,
                                      ci.midiports, self.state_manager)
                self.update_display(time.perf_counter() - ci.saving.start_time, ci.menu)
                self.check_settings_changes(ci.usersettings, now)
                ci.platform.manage_hotspot(ci.hotspot, ci.usersettings, ci.midiports, False, now)
                self.gpio_handler.process_gpio_keys()
                # Watchdog keepalive for LCD display: re-affirm display state every 300 seconds
                if now - self._last_lcd_keepalive > 300.0:
                    self._last_lcd_keepalive = now
                    if getattr(ci.menu, "screen_on", 1) == 1 and not getattr(ci.menu, "screensaver_is_running", False):
                        if hasattr(ci.menu, "wake_screen"):
                            ci.menu.wake_screen(reinit_registers=False)
            except Exception:
                logger.exception("Housekeeping failed")
            self.stop_event.wait(0.1 if getattr(self, 'state_manager', None) and self.state_manager.is_active_use() else 0.05)

    def ensure_singleton(self):
        source = Path(__file__).resolve()
        try:
            self._writers_lock = (source.parent / ".plv-writers.lock").open("a")
            fcntl.flock(self._writers_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            # Retain exclusion against installations that predate the stable lock.
            self.fh = source.open("r")
            fcntl.flock(self.fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except Exception as error:
            self._release_process_locks()
            raise RuntimeError("Another visualizer already owns the process lock") from error


    def _release_process_locks(self):
        for name in ("fh", "_writers_lock"):
            handle = getattr(self, name, None)
            if handle is not None:
                handle.close()
                setattr(self, name, None)

    def _initialize_catalog(self):
        with catalog_lock:
            try:
                recover_song_rename(Path("Songs"), app_state.profile_manager)
                _migrate_legacy_colon_song_files(Path("Songs"), app_state.profile_manager)
            except (SongFileError, OSError) as error:
                logger.warning("Song catalog requires attention: %s", error)

    def run(self):
        import gc
        # Retain the existing burst policy until GC callback measurements justify a change.
        gc.set_threshold(50000, 50, 50)
        gc_idle_cleaned = True

        ci = self.ci
        if not app_state.runtime_ready:
            while validation_active():
                if self.stop_event.wait(0.1):
                    return
            if self.stop_event.is_set():
                return
            self._initialize_catalog()
            ci.start_background_workers()
            app_state.runtime_ready = True
            self.web_interface_manager.start_websocket()
        platform = ci.platform
        self._housekeeping_thread = threading.Thread(
            target=self._housekeeping_loop, name="housekeeping", daemon=True
        )
        self._housekeeping_thread.start()
        ci.ledstrip.strip.diagnostics = self.runtime_diagnostics
        activity = ci.midiports.queues.activity
        min_dma_interval = getattr(self, "_min_dma_frame_interval", 0.0045)
        fade_interval = float(os.environ.get('PLV_FADE_INTERVAL_MS', '8')) / 1000
        if not math.isfinite(fade_interval) or fade_interval < 0:
            raise ValueError('PLV_FADE_INTERVAL_MS must be finite and nonnegative')

        while not self.stop_event.is_set():
            # Consume wakeup before draining queues so arrivals during this slice re-arm the event.
            activity.clear()
            loop_start = time.perf_counter()
            event_loop_time = loop_start - self.event_loop_stamp
            self.event_loop_stamp = loop_start

            menu = ci.menu
            ledstrip = ci.ledstrip
            ledsettings = ci.ledsettings
            midiports = ci.midiports
            usersettings = ci.usersettings
            hotspot = ci.hotspot

            # 1. PRIORITY 1: Drain incoming MIDI events immediately upon wakeup
            midi_started = time.perf_counter()
            midi_processed = self.midi_event_processor.process_midi_events()
            self.runtime_diagnostics.record_duration(
                "process_midi_events", time.perf_counter() - midi_started
            )

            # Immediately propagate sustain pedal changes (CC64) to effects processor in the same frame
            self.led_effects_processor.last_sustain = self.midi_event_processor.last_sustain

            # 2. PRIORITY 2: Process fade & sustain effects
            fade_started = time.perf_counter()
            fade_processed = self.led_effects_processor.process_fade_effects(event_loop_time)
            self.runtime_diagnostics.record_duration(
                "process_fade_effects", time.perf_counter() - fade_started
            )

            # 3. State & housekeeping checks
            ci.ledstrip.strip.check_health()
            now_wall = time.time()
            self.state_manager.update_state(midiports, menu, now_wall)
            if self.state_manager.is_active_use():
                menu.is_idle_animation_running = False
            self.runtime_diagnostics.set_metadata(
                "system_state", self.state_manager.current_state.value
            )

            sleep_interval = self.state_manager.get_loop_delay()
            self.runtime_diagnostics.set_gauge(
                "requested_loop_sleep_ms", round(sleep_interval * 1000.0, 4)
            )

            self.check_activity_backlight(ledstrip, ledsettings, midiports, now_wall)
            self.check_color_mode(ledsettings)
            midiports.queues.discard_inactive(
                live_active=not (ci.learning.is_started_midi or ci.saving.is_playing_midi),
            )

            # 4. Pace producer submissions; the hardware worker serializes render/DMA.
            if fade_processed or midi_processed:
                self._led_frame_dirty = True
                gc_idle_cleaned = False

            self.runtime_diagnostics.set_gauge(
                "led_update_requested", int(bool(self._led_frame_dirty))
            )

            dma_wait_remaining = 0.0
            if self._led_frame_dirty:
                now_before_show = time.perf_counter()
                elapsed_since_last_show = now_before_show - getattr(self, "_last_strip_show_end", 0.0)
                if elapsed_since_last_show >= min_dma_interval:
                    ledstrip.strip.show()
                    self._led_frame_dirty = False
                    self.update_fps_stats()
                else:
                    # Yield until the next producer submission window, or MIDI activity.
                    dma_wait_remaining = min_dma_interval - elapsed_since_last_show
            else:
                now_perf = time.perf_counter()
                if (now_perf - self.last_frame_time) > 1.0:
                    ledstrip.current_fps = 0.0
                    if not gc_idle_cleaned:
                        gc.collect(0)
                        gc_idle_cleaned = True

            midiports.refresh_queue_diagnostics(now_perf=time.perf_counter())
            self.runtime_diagnostics.record_duration(
                "main_loop", time.perf_counter() - loop_start
            )

            # Drain any remaining backlog immediately without sleeping
            has_pending = getattr(self.midi_event_processor, 'has_pending_events', None)
            if (has_pending() if callable(has_pending) else bool(getattr(midiports, 'midipending', None))):
                continue

            effects_running = fade_processed or self.led_effects_processor.needs_effect_tick
            if dma_wait_remaining > 0.0:
                activity.wait(dma_wait_remaining)
            elif effects_running and not midi_processed and ledsettings.mode == 'Fading':
                # Bound pure fade work to 125 Hz. MIDI arrival still wakes this
                # wait immediately; effect decay uses actual elapsed time.
                activity.wait(max(sleep_interval, fade_interval - (time.perf_counter() - loop_start)))
            elif effects_running or midi_processed:
                activity.wait(sleep_interval)
            else:
                # Quiescent idle wait: unblocks immediately (<50us) via activity.set() on MIDI
                activity.wait(0.025)

    def update_fps_stats(self):
        now = time.perf_counter()

        # If we had a long pause between frames, reset the averaging window
        if (now - self.last_frame_time) > 2.0:
            self.frame_count = 0
            self.frame_avg_stamp = now

        self.frame_count += 1
        frame_seconds = now - self.frame_avg_stamp

        if frame_seconds >= 1.0:
            fps = self.frame_count / frame_seconds if frame_seconds > 0 else 0
            self.ci.ledstrip.current_fps = fps

            self.frame_avg_stamp = now
            self.frame_count = 0

        self.last_frame_time = now

    def check_screensaver(self, midiports, menu, current_time=None):
        was_running = getattr(self, "_screensaver_was_running", False)
        is_running = menu.screensaver_is_running

        if self.state_manager.is_active_use() and is_running:
            with menu._lcd_lock:
                if menu.screensaver_is_running:
                    menu.screensaver_is_running = False
                    if getattr(menu, "screen_on", 1) and hasattr(menu, "wake_screen"):
                        menu.wake_screen(reinit_registers=getattr(menu, "screen_status", 1) == 0)
            self.display_refresh_policy.reset_static_menu(immediate=True)
            self._screensaver_was_running = False
            return

        if was_running and not is_running:
            self.display_refresh_policy.reset_static_menu(immediate=True)
        self._screensaver_was_running = is_running

        if self.state_manager.should_run_screensaver(menu):
            if self._screensaver_thread is None or not self._screensaver_thread.is_alive():
                ci = self.ci
                self._screensaver_thread = threading.Thread(
                    target=screensaver,
                    args=(menu, midiports, ci.saving, ci.ledstrip, ci.ledsettings, self.state_manager),
                    kwargs={"restore_menu_on_exit": False},
                    name="screensaver", daemon=True)
                self._screensaver_was_running = True
                self._screensaver_thread.start()

    def check_activity_backlight(self, ledstrip, ledsettings, midiports, current_time):
        now = current_time
        if (now - midiports.last_activity) > 120:
            if not self.backlight_cleared:
                ledsettings.backlight_stopped = True
                fastColorWipe(ledstrip.strip, True, ledsettings)
                self.backlight_cleared = True
        else:
            if self.backlight_cleared:
                ledsettings.backlight_stopped = False
                fastColorWipe(ledstrip.strip, True, ledsettings)
                self.backlight_cleared = False
                # Re-apply any notes that woke the system in this same frame so fastColorWipe does not erase them
                keylist_status = getattr(ledstrip, "keylist_status", None)
                keylist_color = getattr(ledstrip, "keylist_color", None)
                keylist = getattr(ledstrip, "keylist", None)
                guides = getattr(ledstrip, "keylist_guide", None)
                if isinstance(keylist_status, list) and isinstance(keylist_color, list):
                    restored_any = False
                    for idx, is_active in enumerate(keylist_status):
                        if is_active and idx < len(keylist_color) and (guides is None or not guides[idx]):
                            r, g, b = keylist_color[idx]
                            scale = 1.0
                            if isinstance(keylist, list) and idx < len(keylist) and 0 < keylist[idx] < 1000:
                                scale = keylist[idx] / 999.0
                            color = Color(int(r * scale), int(g * scale), int(b * scale))
                            ledstrip.strip.setPixelColor(idx, color)
                            if hasattr(ledstrip, "set_adjacent_colors"):
                                ledstrip.set_adjacent_colors(idx, color, False)
                            restored_any = True
                    if restored_any:
                        self._led_frame_dirty = True

    def update_display(self, elapsed_time, menu):
        if menu.screensaver_is_running:
            return

        action = self.display_refresh_policy.render_action(
            now=time.monotonic(),
            screen_on=getattr(menu, "screen_on", 1) and getattr(menu, "screen_status", 1),
            scroll_needed=getattr(menu, "scroll_needed", False),
            elapsed_time=elapsed_time,
            hold_time=self.screen_hold_time,
            should_refresh=self.state_manager.should_refresh_screen(),
        )
        if action == "scroll":
            try:
                menu.update()
            except Exception as error:
                logger.debug(f"menu.update() tick skipped: {error}")
        elif action == "show":
            menu.show()

    def check_color_mode(self, ledsettings):
        if ledsettings.color_mode != self.color_mode_name or ledsettings.incoming_setting_change:
            ledsettings.incoming_setting_change = False
            self.color_mode = ColorMode(ledsettings.color_mode, ledsettings)
            self.color_mode_name = ledsettings.color_mode
            # Reinitialize MIDIEventProcessor and LEDEffectsProcessor with the new color_mode
            self.midi_event_processor.color_mode = self.color_mode
            self.led_effects_processor.color_mode = self.color_mode
            logger.info(f"Color mode changed to {self.color_mode_name}")

    def check_settings_changes(self, usersettings, current_time):
        ci = self.ci
        now = current_time
        if (now - usersettings.last_save) <= 1:
            return

        if usersettings.pending_changes:
            self.color_mode.LoadSettings(ci.ledsettings)
            usersettings.save_changes()

        if usersettings.pending_reset:
            # Rebuild all references together via supervised restart, never half-reset them.
            self.stop_event.set()
            ci.midiports.queues.activity.set()


if __name__ == "__main__":
    app = VisualizerApp.__new__(VisualizerApp)
    try:
        app.__init__()
        app.run()
    finally:
        app.shutdown()
