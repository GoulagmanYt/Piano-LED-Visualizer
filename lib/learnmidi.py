import ast
import json
import logging
import math
import os
import subprocess
import threading
import time
import tempfile
from pathlib import Path
from logging.handlers import RotatingFileHandler

import mido
import numpy as np

from lib.activation_guard import MutationBlockedError, ensure_mutations_allowed, validation_active
from lib.broadcast_outbox import BroadcastOutbox
from lib.functions import clamp, fastColorWipe, get_note_position
from lib.learning_cache import load_learning_cache, save_learning_cache
from lib.learning_input_adapter import LearningInputAdapter
from lib.learning_timeline import merge_learning_tracks
from lib.log_setup import logger
from lib.rpi_drivers import Color
from lib.score_manager import ScoreManager
from lib.song_file_security import SongFileError, resolve_song_path
from lib.song_rename import capture_song_binding, catalog_lock, require_catalog_writable, validate_song_binding
from webinterface import app_state


def compute_notes_time(mid):
    """Return the absolute time in seconds of each non-meta MidiFile message.

    Meta messages such as markers and tempo changes also carry a time delta.
    Include it in the total to keep subsequent note timestamps accurate.
    """
    time_passed = 0
    notes_time = []
    for msg in mid:
        time_passed += msg.time
        if not msg.is_meta:
            notes_time.append(time_passed)
    return notes_time

# Create a score logger
score_logger = logging.getLogger("score_logger")
score_logger.setLevel(logging.INFO)
score_logger.propagate = False
file_handler = RotatingFileHandler("score_log.txt", maxBytes=5000000, backupCount=3, delay=True)
file_handler.addFilter(lambda record: not validation_active())
file_handler.setLevel(logging.INFO)
formatter = logging.Formatter("%(asctime)s - %(name)s - %(levelname)s - %(message)s")
file_handler.setFormatter(formatter)
score_logger.addHandler(file_handler)
score_logger.info("Score logger initialized.")


def find_nearest(array, target):
    array = np.asarray(array)
    idx = (np.abs(array - target)).argmin()
    return idx


# Get midi song tempo
def get_tempo(mid):
    for msg in mid:  # Search for tempo
        if msg.type == 'set_tempo':
            return msg.tempo
    return 500000  # If not found return default tempo


def _extract_midi_note_velocity(msg):
    note = int(msg.note)
    if msg.type == 'note_off':
        return note, 0
    return note, int(msg.velocity)


class _PracticeInput:
    def __init__(self):
        self.pressed = set()
        self.scored = set()
        self.generation = None
        self.previous_targets = {}
        self.previous_scored = set()


class LearnMIDI:
    def __init__(self, usersettings, ledsettings, midiports, ledstrip):
        self.menu = None
        self.usersettings = usersettings
        self.ledsettings = ledsettings
        self.midiports = midiports
        self.input_adapter = LearningInputAdapter(midiports.queues)
        self.input_adapter.reset_session(False)
        self._preview_key = None
        self._preview_notes = []
        self._preview_pixels = set()
        self._preview_strip = None
        self.ledstrip = ledstrip
        self._learning_strip = None
        
        # Initialize the score manager

        self.loading = 0
        self.songs_per_page = int(usersettings.get_setting_value("songs_per_page"))
        self.sort_by = usersettings.get_setting_value("sort_by")
        self._practice = int(usersettings.get_setting_value("practice"))
        self.hands = int(usersettings.get_setting_value("hands"))
        self.mute_hand = int(usersettings.get_setting_value("mute_hand"))
        self.start_point = float(usersettings.get_setting_value("start_point"))
        self.end_point = float(usersettings.get_setting_value("end_point"))
        self.set_tempo = int(usersettings.get_setting_value("set_tempo"))
        self.hand_colorR = int(usersettings.get_setting_value("hand_colorR"))
        self.hand_colorL = int(usersettings.get_setting_value("hand_colorL"))
        self.prev_hand_colorR = int(usersettings.get_setting_value("prev_hand_colorR"))
        self.prev_hand_colorL = int(usersettings.get_setting_value("prev_hand_colorL"))

        self.show_wrong_notes = int(usersettings.get_setting_value("show_wrong_notes"))
        self.show_future_notes = int(usersettings.get_setting_value("show_future_notes"))

        self.notes_time = []
        self.socket_send = BroadcastOutbox()

        # Store software's notes that need to be played when user presses their key
        self.pending_software_notes = []
        # Store the next note's timing information
        self.next_note_time = None
        self.next_note_delay = None

        self.is_loop_active = int(usersettings.get_setting_value("is_loop_active"))
        
        self.is_led_activeL = int(usersettings.get_setting_value("is_led_activeL"))
        self.is_led_activeR = int(usersettings.get_setting_value("is_led_activeR"))

        self.loadingList = ['', 'Load..', 'Proces', 'Merge', 'Done', 'Error!']
        self.learningList = ['Start', 'Stop']
        self.practiceList = ['Melody', 'Rhythm', 'Listen']
        self.handsList = ['Both', 'Right', 'Left']
        self.mute_handList = ['Off', 'Right', 'Left']
        self.hand_colorList = ast.literal_eval(usersettings.get_setting_value("hand_colorList"))

        self.song_tempo = 500000
        self.song_tracks = []
        self.song_hands = []
        self.ticks_per_beat = 240
        self.is_loaded_midi = {}
        self.song_binding = None
        self.is_started_midi = False
        self.learning_state = "stopped"
        self._state_lock = threading.RLock()
        self._load_lock = threading.Lock()
        self._load_initializing = False
        self._learning_thread = None
        self.stop_event = threading.Event()
        self.t = None

        self.current_idx = 0

        self.mistakes_count = 0
        self.number_of_mistakes = int(usersettings.get_setting_value("number_of_mistakes"))
        self.delay_countR = 0
        self.delay_countL = 0
        self.awaiting_restart_loop = False
        self.score_manager = ScoreManager()
        self.right_hand_timing = []
        self.left_hand_timing = []
        self.right_hand_mistakes = []
        self.left_hand_mistakes = []


    @property
    def _output_strip(self):
        view = getattr(self, "_learning_strip", None)
        return self.ledstrip.strip if view is None else view

    def _hand_for(self, index, message):
        if len(self.song_hands) == len(self.song_tracks):
            return self.song_hands[index]
        # Compatibility for in-memory callers that provide an already prepared
        # score. Files loaded by load_midi always carry explicit hand roles.
        channel = getattr(message, "channel", 0)
        if channel in (1, 2):
            return channel
        return 1 if message.type in ("note_on", "note_off") else 0

    def add_instance(self, menu):
        self.menu = menu

    @property
    def practice(self):
        return self._practice

    @practice.setter
    def practice(self, value):
        with self._state_lock:
            if value != self._practice:
                self.input_adapter.reset_session(self.is_started_midi and value in (0, 1))
                self._practice = value

    def change_practice(self, value):
        self.practice = clamp(self.practice + value, 0, len(self.practiceList) - 1)
        self.usersettings.change_setting_value("practice", self.practice)

    def change_hands(self, value):
        self.hands += value
        self.hands = clamp(self.hands, 0, len(self.handsList) - 1)
        self.usersettings.change_setting_value("hands", self.hands)

    def change_mute_hand(self, value):
        self.mute_hand += value
        self.mute_hand = clamp(self.mute_hand, 0, len(self.mute_handList) - 1)
        self.usersettings.change_setting_value("mute_hand", self.mute_hand)

    def restart_learning(self, *, expected_binding=None):
        if self.is_started_midi:
            if self.stop_learning(expected_binding=expected_binding) is False:
                return
            worker = getattr(self, "_learning_thread", None) or self.t
            if worker and worker is not threading.current_thread():
                worker.join(timeout=2)
                if worker.is_alive():
                    logger.warning("Learning restart deferred: previous worker is still stopping")
                    return
            self.t = threading.Thread(target=self.learn_midi, kwargs={"expected_binding": expected_binding})
            self.t.start()

    def stop_learning(self, *, expected_binding=None):
        stop_event = getattr(self, "stop_event", None)
        if stop_event is None:
            stop_event = threading.Event()
            self.stop_event = stop_event
        with catalog_lock, self._state_lock:
            if expected_binding is not None and self.song_binding is not expected_binding:
                return False
            self._stop_cleanups = getattr(self, "_stop_cleanups", 0) + 1
            self.learning_state = "stopping"
            self.is_started_midi = False
            stop_event.set()
            if hasattr(self, "input_adapter"):
                self.input_adapter.reset_session(False)
            if hasattr(self, "pending_software_notes"):
                self.pending_software_notes.clear()
            self.next_note_time = None
            self.next_note_delay = None
        try:
            try:
                if hasattr(self.midiports, "clear_scheduled_rtp_messages"):
                    self.midiports.clear_scheduled_rtp_messages(source="learning")
                elif hasattr(self.midiports, "queues"):
                    self.midiports.queues.clear_scheduled_forward(source="learning")
            finally:
                request_panic = getattr(self.midiports, "request_all_notes_off", None)
                if callable(request_panic):
                    request_panic()
                elif hasattr(self.midiports, "send_all_notes_off"):
                    try:
                        self.midiports.send_all_notes_off()
                    except Exception as e:
                        logger.debug(f"Learning MIDI panic send failed: {e}")
        finally:
            with catalog_lock, self._state_lock:
                self._stop_cleanups -= 1
        logger.info("learning_midi transition=stopping")

    def _wait_or_stopped(self, delay):
        stop_event = getattr(self, "stop_event", None)
        if stop_event is None:
            stop_event = threading.Event()
            self.stop_event = stop_event
        if stop_event.is_set() or not self.is_started_midi:
            return True
        if delay <= 0:
            return False
        return stop_event.wait(delay) or not self.is_started_midi

    def restart_loop(self):
        self.awaiting_restart_loop = True

    def change_start_point(self, value):
        self.start_point += 5 * value
        self.start_point = clamp(self.start_point, 0, self.end_point - 10)
        self.usersettings.change_setting_value("start_point", self.start_point)
        self.restart_learning()

    def change_end_point(self, value):
        self.end_point += 5 * value
        self.end_point = clamp(self.end_point, self.start_point + 10, 100)
        self.usersettings.change_setting_value("end_point", self.end_point)
        self.restart_learning()

    def change_set_tempo(self, value):
        self.set_tempo += 5 * value
        self.set_tempo = clamp(self.set_tempo, 10, 200)
        self.usersettings.change_setting_value("set_tempo", self.set_tempo)

    def change_show_wrong_notes(self, value):
        self.show_wrong_notes += value
        self.show_wrong_notes = clamp(self.show_wrong_notes, 0, 1)
        self.usersettings.change_setting_value("show_wrong_notes", self.show_wrong_notes)

    def change_show_future_notes(self, value):
        self.show_future_notes += value
        self.show_future_notes = clamp(self.show_future_notes, 0, 1)
        self.usersettings.change_setting_value("show_future_notes", self.show_future_notes)

    def change_number_of_mistakes(self, value):
        self.number_of_mistakes += value
        self.number_of_mistakes = clamp(self.number_of_mistakes, 0, 255)
        self.usersettings.change_setting_value("number_of_mistakes", self.number_of_mistakes)

    def change_hand_color(self, value, hand):
        if hand == 'RIGHT':
            self.hand_colorR += value
            self.hand_colorR = clamp(self.hand_colorR, 0, len(self.hand_colorList) - 1)
            self.usersettings.change_setting_value("hand_colorR", self.hand_colorR)
        elif hand == 'LEFT':
            self.hand_colorL += value
            self.hand_colorL = clamp(self.hand_colorL, 0, len(self.hand_colorList) - 1)
            self.usersettings.change_setting_value("hand_colorL", self.hand_colorL)

    def catalog_song(self):
        with self._state_lock:
            if self._learning_thread is not None or self.is_started_midi or getattr(self, "_stop_cleanups", 0):
                return getattr(self, "current_song_name", None)
        return None

    def rebind_catalog_song(self, renames, songs_dir):
        with self._state_lock:
            original = getattr(self, "current_song_name", None)
            if original not in renames:
                return
            destination = renames[original]
            self.current_song_name = destination
            self.is_loaded_midi.pop(original, None)
            if destination is None:
                self.song_binding = None
                self.loading = 0
            else:
                self.song_binding = capture_song_binding(Path(songs_dir) / destination)
                self.is_loaded_midi[destination] = True
                self.loading = 4

    def load_midi(self, song_path, song_binding=None):
        with self._load_lock:
            asynchronous = song_binding is not None
            try:
                with catalog_lock, self._state_lock:
                    source = resolve_song_path(song_path, must_exist=True, allowed_extensions={"mid"})
                    if asynchronous:
                        validate_song_binding(source, song_binding)
                    else:
                        song_binding = capture_song_binding(source)
                    previous_binding, previous_loading = self.song_binding, self.loading
                    self._load_initializing = True
            except (OSError, ValueError) as error:
                logger.warning("Cannot replace learning song: %s", error)
                if not asynchronous:
                    with self._state_lock:
                        self.loading = 5
                return

            try:
                self.stop_learning()
                owner = self._learning_thread
                if owner is threading.current_thread():
                    raise RuntimeError("Learning worker cannot replace its own song")
                if owner is not None:
                    owner.join(timeout=2)
                    if owner.is_alive():
                        raise RuntimeError("Previous learning worker is still stopping")
                self._set_load_progress(source, song_binding, 1)
                self._load_midi(song_path, source, song_binding)
            except (OSError, RuntimeError, ValueError, EOFError) as error:
                logger.warning("Cannot replace learning song: %s", error)
                with catalog_lock, self._state_lock:
                    if asynchronous:
                        try:
                            validate_song_binding(source, song_binding)
                        except (OSError, SongFileError):
                            if self.song_binding is previous_binding:
                                self.loading = previous_loading
                            return
                    self.loading = 5
            finally:
                with self._state_lock:
                    self._load_initializing = False

    def _set_load_progress(self, source, song_binding, progress):
        with catalog_lock, self._state_lock:
            validate_song_binding(source, song_binding)
            self.loading = progress

    def _load_midi(self, song_path, source, song_binding):
        data = load_learning_cache(song_path, source)
        cache_hit = data is not None and "song_hands" in data
        if not cache_hit:
            logger.info("Learning cache not found")
            mid = mido.MidiFile(source, clip=True)
            self._set_load_progress(source, song_binding, 2)
            tracks, hands = merge_learning_tracks(mid)
            self._set_load_progress(source, song_binding, 3)
            data = {
                "song_tempo": get_tempo(mid), "ticks_per_beat": mid.ticks_per_beat,
                "song_tracks": tracks, "song_hands": hands, "notes_time": compute_notes_time(mid),
            }

        with catalog_lock, self._state_lock:
            validate_song_binding(source, song_binding)
            self.is_loaded_midi.clear()
            self.is_loaded_midi[song_path] = True
            self.current_song_name = song_path
            self.song_binding = song_binding
            self.song_tempo = data["song_tempo"]
            self.ticks_per_beat = data["ticks_per_beat"]
            self.song_tracks = data["song_tracks"]
            self.song_hands = data["song_hands"]
            self.notes_time = data["notes_time"]
            self._apply_loaded_profile()
            self.loading = 4

        if not cache_hit:
            fastColorWipe(self.ledstrip.strip, True, self.ledsettings)
            try:
                save_learning_cache(song_path, source, data, song_binding=song_binding)
            except (OSError, ValueError, MutationBlockedError) as error:
                logger.warning("Learning cache unavailable; song remains playable: %s", error)


    def _apply_loaded_profile(self):
        profile_id = app_state.current_profile_id
        profile_manager = app_state.profile_manager
        if not profile_id or profile_manager is None:
            return

        try:
            settings = profile_manager.get_learning_settings(
                int(profile_id), self.current_song_name, song_binding=self.song_binding)
            self.is_loop_active = settings["loop"]
            self.practice = settings["practice"]
            self.hands = settings["hands"]
            self.mute_hand = settings["mute_hands"]
            self.show_wrong_notes = settings["wrong_notes"]
            self.show_future_notes = settings["future_notes"]
            self.number_of_mistakes = settings["mistakes"]
            self.set_tempo = settings["tempo"]
            self.start_point = settings["start"]
            self.end_point = settings["end"]
            self.hand_colorR = settings["rh_color"]
            self.hand_colorL = settings["lh_color"]
            self.prev_hand_colorR = settings["prev_rh_color"]
            self.prev_hand_colorL = settings["prev_lh_color"]
            self.is_led_activeL = settings["lh_active"]
            self.is_led_activeR = settings["rh_active"]
        except Exception as error:
            logger.warning("Failed to fetch learning section: %s", error)

    # predict future notes in MIDI messages
    def predict_future_notes(self, starting_note, ending_note, notes_to_press):
        if self.show_future_notes != 1:
            self._clear_learning_preview()
            self._preview_key = None
            self._preview_notes = []
            return

        starting_note, ending_note, _ = slice(starting_note, ending_note).indices(len(self.song_tracks))
        hints_key = (
            id(self.song_tracks), id(self.song_hands), starting_note, ending_note,
            self.start_point, self.end_point, frozenset(notes_to_press), self.practice,
            self.hands, tuple(self.hand_colorList[self.hand_colorR]),
            tuple(self.hand_colorList[self.hand_colorL]),
        )
        if hints_key != self._preview_key:
            self._clear_learning_preview()
            hints = []
            for index in range(starting_note, ending_note):
                message = self.song_tracks[index]
                if message.time > 0 and hints and self.practice == 0:
                    break
                hand = self._hand_for(index, message)
                if (message.type == "note_on" and message.velocity > 0 and hand in (1, 2)
                        and self.hands in (0, hand) and message.note not in notes_to_press):
                    hints.append((message, hand))
            self._preview_notes = hints
            self._preview_key = hints_key

        # The layer can be wiped while the same target and hint list are active.
        self.light_up_predicted_future_notes(self._preview_notes)

    def light_up_predicted_future_notes(self, notes):
        output = self._preview_strip if self._preview_strip is not None else self._output_strip
        for message, hand in notes:
            position = get_note_position(message.note, self.ledstrip, self.ledsettings)
            color_index = self.hand_colorR if hand == 1 else self.hand_colorL
            color = Color(*(int(component * 0.05) for component in self.hand_colorList[color_index]))
            output.setPixelColor(position, color)
            self._preview_pixels.add(position)
        if notes:
            output.show()

    def _clear_learning_preview(self):
        if not self._preview_pixels:
            return
        output = self._preview_strip if self._preview_strip is not None else self._output_strip
        if callable(getattr(type(output), "clearPixel", None)):
            for position in self._preview_pixels:
                output.clearPixel(position)
        else:
            for position in self._preview_pixels:
                output.setPixelColor(position, Color(0, 0, 0))
        self._preview_pixels.clear()
        output.show()

    def handle_wrong_notes(self, wrong_notes, hand_hint_notesL, hand_hint_notesR):

        brightness = 0.05
        # loop through wrong_notes and light them up
        for msg in wrong_notes:
            note, velocity = _extract_midi_note_velocity(msg)

            note_position = get_note_position(note, self.ledstrip, self.ledsettings)
            if velocity > 0:
                self.mistakes_count += 1
                if self.show_wrong_notes:
                    self._output_strip.setPixelColor(note_position, Color(255, 0, 0))
                if self.show_wrong_notes and self.is_led_activeL == 0:
                    for expected_note in hand_hint_notesL:
                        red, green, blue = [int(c * brightness) for c in self.hand_colorList[self.prev_hand_colorL]]
                        self._output_strip.setPixelColor(expected_note, Color(red, green, blue))
                if self.show_wrong_notes and self.is_led_activeR == 0:
                    for expected_note in hand_hint_notesR:
                        red, green, blue = [int(c * brightness) for c in self.hand_colorList[self.prev_hand_colorR]]
                        self._output_strip.setPixelColor(expected_note, Color(red, green, blue))
                 
                # Wrong note penalty
                self.score_manager.penalize_for_wrong_note()
                score_logger.debug("wrong note - score:" +str(self.score_manager.get_score()))
                score_logger.debug("panelty:" +str(self.score_manager.get_last_score_update()))

                # # Send score update to frontend
                self.socket_send.append(json.dumps({
                    "type": "score_update",
                    "score": self.score_manager.get_score(),
                    "combo": self.score_manager.get_combo(),
                    "multiplier": self.score_manager.get_multiplier(),
                    "last_update": self.score_manager.get_last_score_update()
                }))
            elif self.show_wrong_notes:
                if callable(getattr(type(self._output_strip), "clearPixel", None)):
                    self._output_strip.clearPixel(note_position)
                else:
                    self._output_strip.setPixelColor(note_position, Color(0, 0, 0))

        if self.mistakes_count > self.number_of_mistakes > 0:
            self.mistakes_count = 0
            self.restart_loop()

        if self.show_wrong_notes and wrong_notes:
            self._output_strip.show()

    def learn_midi(self, *, expected_binding=None):
        with catalog_lock, self._state_lock:
            if expected_binding is not None and self.song_binding is not expected_binding:
                return
            try:
                require_catalog_writable(Path("Songs"))
                if self.song_binding is not None:
                    validate_song_binding(self.song_binding.path, self.song_binding)
            except SongFileError as error:
                logger.warning("Cannot start learning: %s", error)
                self.loading = 5
                return
            owner = getattr(self, "_learning_thread", None)
            silencing = getattr(self.midiports, "is_silencing_output", None)
            if callable(silencing) and silencing():
                logger.warning("Learning start deferred: previous output cleanup is still pending")
                return
            if (self.is_started_midi or self._load_initializing or getattr(self, "_stop_cleanups", 0)
                    or (owner is not None and owner.is_alive())):
                return
            if not hasattr(self, "stop_event"):
                self.stop_event = threading.Event()
            self.stop_event.clear()
            # Reserve the session before releasing the lock, including loading.
            self.input_adapter.reset_session(self.practice in (0, 1))
            self.is_started_midi = True
            self._preview_key = None
            self.t = threading.current_thread()
            self._learning_thread = self.t
            self.learning_state = "starting"
            logger.info("learning_midi transition=starting")
        try:
            strip = self.ledstrip.strip
            if callable(getattr(type(strip), "priority_view", None)):
                self._preview_strip = strip.priority_view()
                self._preview_strip.show()
                self._learning_strip = strip.priority_view()
            self._run_learning()
        except Exception:
            self.learning_state = "error"
            logger.exception("Learning session failed")
        finally:
            final_state = "error" if self.learning_state == "error" else "stopped"
            try:
                if self.learning_state != "stopping":
                    self.stop_learning()
            finally:
                view, preview = self._learning_strip, self._preview_strip
                self._learning_strip = self._preview_strip = None
                self._preview_pixels.clear()
                try:
                    try:
                        if preview is not None:
                            preview.close()
                    finally:
                        if view is not None:
                            view.close()
                finally:
                    with catalog_lock, self._state_lock:
                        self.pending_software_notes.clear()
                        self.is_started_midi = False
                        self.learning_state = final_state
                        self._learning_thread = None
                logger.info("learning_midi transition=%s", final_state)

    def _publish_score(self):
        self.socket_send.append(json.dumps({
            "type": "score_update", "score": self.score_manager.get_score(),
            "combo": self.score_manager.get_combo(),
            "multiplier": self.score_manager.get_multiplier(),
            "last_update": self.score_manager.get_last_score_update(),
        }))

    def _await_learning_chord(self, targets, left_hints, right_hints, next_index, end_index, note_input):
        """Latch a complete chord before consuming events for the next target."""
        self.next_note_time = min(target["due"] for target in targets.values())
        self.next_note_delay = 0
        while self.is_started_midi and self.practice == 0 and not self.awaiting_restart_loop:
            if self._consume_learning_notes(targets, left_hints, right_hints, note_input, mode=0):
                break
            if self.practice != 0:
                break
            if self.awaiting_restart_loop or self._wait_or_stopped(0.001):
                return
            self.predict_future_notes(next_index, end_index, targets)

        if not self.awaiting_restart_loop and not self._wait_or_stopped(0):
            due = time.perf_counter()
            for message in self.pending_software_notes:
                if self._wait_or_stopped(0):
                    break
                self.midiports.schedule_rtp_message(message, due_time=due, source="learning")
            self.pending_software_notes.clear()

    def _consume_learning_notes(self, targets, left_hints, right_hints, note_input, *,
                                mode, before=None, finishing=False):
        # A mode change owns the cutover through admission, so an old reader
        # can never take the first event from the newly admitted mode.
        with self._state_lock:
            if not self.is_started_midi or self.practice != mode:
                return False
            target_start = next(iter(targets.values()))["due"] if targets else math.inf
            previous = note_input.previous_targets if mode == 1 else {}
            previous_start = next(iter(previous.values()))["due"] if previous else math.inf
            for message, event_time, generation in self.input_adapter.iter_note_events(
                    before=before, finishing=finishing):
                if note_input.generation != generation:
                    note_input.pressed.clear()
                    note_input.generation = generation

                note, velocity = _extract_midi_note_velocity(message)
                key = (getattr(message, "channel", 0), note)
                if velocity == 0:
                    note_input.pressed.discard(key)
                    if (targets and note not in targets
                            and not any(pitch == note for _, pitch in note_input.pressed)):
                        self.handle_wrong_notes([message], left_hints, right_hints)
                    continue
                if key in note_input.pressed:
                    continue
                note_input.pressed.add(key)

                if event_time >= target_start:
                    event_targets, scored = targets, note_input.scored
                elif event_time >= previous_start:
                    # A callback may publish just after the target boundary.
                    event_targets, scored = previous, note_input.previous_scored
                else:
                    continue

                if note not in event_targets:
                    nearest = min(event_targets, key=lambda expected: abs(expected - note))
                    target = event_targets[nearest]
                    for hand in target["hands"]:
                        mistakes = self.right_hand_mistakes if hand == 1 else self.left_hand_mistakes
                        mistakes.append(target["position"])
                    self.handle_wrong_notes([message], left_hints, right_hints)
                    if self.awaiting_restart_loop:
                        break
                else:
                    self._score_learning_note(note, event_targets[note], event_time, scored)
                    if (mode == 0 and targets.keys() <= scored
                            and targets.keys() <= {pitch for _, pitch in note_input.pressed}):
                        # The adapter retains the unassigned suffix, including releases.
                        return True
            return False

    def _score_learning_note(self, note, target, event_time, scored):
        if note in scored:
            return
        scored.add(note)
        delay = event_time - target["due"]
        self.score_manager.add_score_for_correct_note(delay)
        for hand in target["hands"]:
            timing = self.right_hand_timing if hand == 1 else self.left_hand_timing
            timing.append((target["position"], delay))
            if abs(delay) >= self.score_manager.max_delay:
                if hand == 1:
                    self.delay_countR += 1
                else:
                    self.delay_countL += 1
        self._publish_score()

    def _wait_for_learning_due(self, due, targets, left_hints, right_hints, note_input):
        while self.practice == 1 and self.is_started_midi and not self.awaiting_restart_loop:
            now = time.perf_counter()
            if now >= due:
                break
            before = min(due, math.nextafter(now, math.inf))
            self._consume_learning_notes(targets, left_hints, right_hints, note_input, mode=1,
                                         before=before)
            if self.awaiting_restart_loop:
                break
            remaining = due - time.perf_counter()
            if remaining > 0 and self._wait_or_stopped(min(0.005, remaining)):
                return True
        return self.awaiting_restart_loop or self._wait_or_stopped(max(0, due - time.perf_counter()))

    def _render_learning_note(self, message, hand, left_hints, right_hints, active):
        if message.type not in ("note_on", "note_off") or hand not in (1, 2):
            return
        key = (message.channel, message.note)
        if message.type == "note_on" and message.velocity > 0:
            active[key] = hand
        else:
            active.pop(key, None)
        remaining = next((role for (_channel, note), role in active.items()
                          if note == message.note), None)
        position = get_note_position(message.note, self.ledstrip, self.ledsettings)
        if remaining is None:
            release = getattr(type(self._output_strip), "clearPixel", None)
            if callable(release):
                self._output_strip.clearPixel(position)
            else:
                self._output_strip.setPixelColor(position, Color(0, 0, 0))
        else:
            color_index = self.hand_colorR if remaining == 1 else self.hand_colorL
            self._output_strip.setPixelColor(position, Color(*(int(c * 0.5)
                                             for c in self.hand_colorList[color_index])))
        hints = right_hints if hand == 1 else left_hints
        enabled = self.is_led_activeR if hand == 1 else self.is_led_activeL
        if enabled == 0:
            if remaining is not None and position not in hints:
                hints.append(position)
            elif remaining is None and position in hints:
                hints.remove(position)

    def _play_section(self):
        """Play same-tick groups, including meta events, on one musical clock."""
        start = int(self.start_point * len(self.song_tracks) / 100)
        end = int(self.end_point * len(self.song_tracks) / 100)
        self.current_idx = 0
        tempo, position = 500000, 0.0
        for index in range(start):
            message = self.song_tracks[index]
            self.current_idx += not message.is_meta
            position += mido.tick2second(message.time, self.ticks_per_beat, tempo)
            if message.type == "set_tempo":
                tempo = message.tempo
        groups, group = [], []
        for index in range(start, end):
            message = self.song_tracks[index]
            if message.time > 0 and group:
                groups.append(group)
                group = []
            group.append((index, message))
        if group:
            groups.append(group)

        fastColorWipe(self._output_strip, True, self.ledsettings)
        due = time.perf_counter()
        targets, active = {}, {}
        target_mode = None
        note_input = _PracticeInput()
        left_hints, right_hints = [], []
        for group in groups:
            if not self.is_started_midi or self.awaiting_restart_loop:
                break
            delta = mido.tick2second(group[0][1].time, self.ticks_per_beat, tempo)
            delay = delta * 100 / self.set_tempo
            if target_mode == 0:
                self._await_learning_chord(targets, left_hints, right_hints, group[0][0], end, note_input)
                self._clear_learning_preview()
                targets.clear()
                target_mode = None
                fastColorWipe(self._output_strip, True, self.ledsettings)
                due = max(due, time.perf_counter() - delay)
                left_hints.clear()
                right_hints.clear()
            due += delay
            timed_targets = targets if target_mode == 1 else {}
            if self._wait_for_learning_due(due, timed_targets, left_hints, right_hints, note_input):
                break

            position += delta
            self.midiports.last_activity = time.time()
            group_targets, software = {}, []
            mode = self.practice
            for index, message in group:
                if message.is_meta:
                    if message.type == "set_tempo":
                        tempo = message.tempo
                    continue
                if self.current_idx < len(self.notes_time):
                    self.socket_send.append(self.notes_time[self.current_idx])
                self.current_idx += 1
                hand = self._hand_for(index, message)
                self._render_learning_note(message, hand, left_hints, right_hints, active)
                selected = hand in (1, 2) and self.hands in (0, hand)
                if (mode in (0, 1) and selected and message.type == "note_on"
                        and message.velocity > 0):
                    target = group_targets.setdefault(message.note, {"hands": set(), "due": due,
                                                                      "position": position})
                    target["hands"].add(hand)
                if (mode == 2 or hand == 0
                        or (self.hands == 1 and hand == 2 and self.mute_hand != 2)
                        or (self.hands == 2 and hand == 1 and self.mute_hand != 1)):
                    software.append(message)
            self._output_strip.show()
            if group_targets or mode != target_mode:
                if mode == target_mode == 1:
                    note_input.previous_targets = targets
                    note_input.previous_scored = note_input.scored
                else:
                    note_input.previous_targets = {}
                    note_input.previous_scored.clear()
                targets, target_mode = group_targets, mode if group_targets else None
                note_input.scored = set()
            if target_mode == 0:
                self.pending_software_notes.extend(software)
            else:
                for message in software:
                    if self._wait_or_stopped(0):
                        break
                    self.midiports.schedule_rtp_message(message, due_time=due, source="learning")
            if mode == 1:
                # The next accompaniment group has already been submitted.
                self._consume_learning_notes(targets, left_hints, right_hints, note_input, mode=1,
                                             before=due, finishing=True)

        if targets and self.is_started_midi and not self.awaiting_restart_loop:
            if target_mode == 0:
                self._await_learning_chord(targets, left_hints, right_hints, end, end, note_input)
            elif target_mode == 1 and self.practice == 1:
                self._consume_learning_notes(targets, left_hints, right_hints, note_input, mode=1,
                                             before=math.nextafter(time.perf_counter(), math.inf), finishing=True)
        if self.awaiting_restart_loop:
            self.awaiting_restart_loop = False
            self.pending_software_notes.clear()
            return True
        return False

    def _run_learning(self):
        if self.loading == 0:
            self.menu.render_message("Load song to start", "", 1500)
            self.is_started_midi = False
            self.learning_state = "stopped"
            return
        elif 0 < self.loading < 4:
            while 0 < self.loading < 4:
                if self._wait_or_stopped(0.1):
                    self.learning_state = "stopped"
                    return
        if self.loading == 4:
            self.learning_state = "running"
            logger.info("learning_midi transition=running")
            # Reset the score when starting a new learning session
            self.score_manager.reset()
            self.mistakes_count = 0
            self.right_hand_timing.clear()
            self.left_hand_timing.clear()
            self.right_hand_mistakes.clear()
            self.left_hand_mistakes.clear()
            midi_time = 0
            self.delay_countR = 0
            self.delay_countL = 0
            score_logger.debug("score reset" +str(self.score_manager.get_score()))
                  
            # Send score update to frontend
            self.socket_send.append(json.dumps({
                "type": "score_update",
                "score": self.score_manager.get_score(),
                "combo": self.score_manager.get_combo(),
                "multiplier": self.score_manager.get_multiplier(),
                "last_update": 0 # Reset last update as well
            }))
        elif self.loading == 5:
            self.is_started_midi = False  # Allow restarting the Thread
            self.learning_state = "error"
            logger.info("learning_midi transition=error")
            return

        self.t = threading.current_thread()
        keep_looping = True
        while keep_looping:
            if self._wait_or_stopped(1):
                break
            self.score_manager.reset()
            self.right_hand_timing.clear()
            self.left_hand_timing.clear()
            self.right_hand_mistakes.clear()
            self.left_hand_mistakes.clear()
            self.delay_countR = 0
            self.delay_countL = 0
            midi_time = 0
            score_logger.debug("midi_time  - reset" +str(midi_time))
            score_logger.debug("score reset keep looping" +str(self.score_manager.get_score()))
            self.socket_send.append(json.dumps({
                "type": "score_update",
                "score": self.score_manager.get_score(),
                "combo": self.score_manager.get_combo(),
                "multiplier": self.score_manager.get_multiplier(),
                "last_update": 0
            }))
            restart_requested = False
            try:
                restart_requested = self._play_section()


            except Exception as e:
                logger.warning(e)
                self.is_started_midi = False
                self.learning_state = "error"
                logger.info("learning_midi transition=error")

            if not (self.is_loop_active or restart_requested) or self.is_started_midi is False:
                keep_looping = False

            # Update profile highscore
            try:
                profile_id = getattr(app_state, 'current_profile_id', None)
                # Only update if a profile is selected and we know the song name
                if profile_id and hasattr(self, 'current_song_name') and self.current_song_name:
                    # new_score is the final session score
                    new_score = int(self.score_manager.get_score())
                    # Use ProfileManager directly if available
                    pm = getattr(app_state, 'profile_manager', None)
                    if pm:
                        updated = pm.update_highscore(int(profile_id), self.current_song_name, new_score,
                                                      song_binding=self.song_binding)
                        if updated:
                            # Notify UI via websocket to update the highscore cell dynamically
                            self.socket_send.append(json.dumps({
                                "type": "highscore_update",
                                "song_name": self.current_song_name,
                                "score": new_score,
                                "profile_id": int(profile_id)
                            }))
            except Exception as e:
                logger.warning(f"Failed to update highscore: {e}")

            if keep_looping:
                with self._state_lock:
                    keep_looping = self.is_started_midi
                    if keep_looping:
                        self.input_adapter.reset_session(self.practice in (0, 1))

            # Send session summary data
            if not keep_looping:
                try:
                    # Get actual RGB colors
                    color_r_rgb = self.hand_colorList[self.hand_colorR]
                    color_l_rgb = self.hand_colorList[self.hand_colorL]

                    summary_data = {
                        "type": "session_summary",
                        # Basic stats
                        "delay_r": self.delay_countR,
                        "delay_l": self.delay_countL,
                        "mistakes_r_count": len(self.right_hand_mistakes),
                        "mistakes_l_count": len(self.left_hand_mistakes),
                        # Data for graph
                        "timing_r": self.right_hand_timing,
                        "timing_l": self.left_hand_timing,
                        "mistakes_r_times": self.right_hand_mistakes,
                        "mistakes_l_times": self.left_hand_mistakes,
                        "max_delay": self.score_manager.max_delay,
                        "color_r": f'rgb({color_r_rgb[0]}, {color_r_rgb[1]}, {color_r_rgb[2]})',
                        "color_l": f'rgb({color_l_rgb[0]}, {color_l_rgb[1]}, {color_l_rgb[2]})'
                    }
                    if self.socket_send.append_learning_summary(summary_data):
                        score_logger.info("Queued learning session summary")
                    else:
                        score_logger.warning("Learning session summary exceeded its delivery budget")
                except Exception as e:
                    score_logger.error(f"Error preparing/sending session summary: {e}")
    def convert_midi_to_abc(self, midi_file):
        with catalog_lock:
            source = resolve_song_path(midi_file, must_exist=True, allowed_extensions={"mid"})
            binding = capture_song_binding(source)
            target = source.with_suffix(".abc")
            if os.path.lexists(target):
                return
            ensure_mutations_allowed(source.parent.parent)
        with tempfile.TemporaryDirectory(prefix=".sheet-", dir=source.parent) as temporary:
            output = Path(temporary) / "sheet.abc"
            try:
                subprocess.run(["midi2abc", str(source), "-o", str(output)],
                               stdout=subprocess.DEVNULL, check=True)
            except FileNotFoundError:
                logger.info("midi2abc not found")
                return
            with catalog_lock:
                ensure_mutations_allowed(source.parent.parent)
                validate_song_binding(source, binding)
                if not os.path.lexists(target):
                    output.rename(target)
