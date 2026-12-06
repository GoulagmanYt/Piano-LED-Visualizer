import os
from pathlib import Path
import tempfile
import threading
import time

from lib.activation_guard import ensure_mutations_allowed
from lib.song_file_security import SongFileError, validate_song_filename
from lib.song_rename import catalog_lock, require_catalog_writable

from mido import MidiFile, MidiTrack, Message


class SaveMIDI:
    def __init__(self):
        self.first_note_time = None
        self.messages_to_save = None
        self._recording_lock = threading.RLock()
        self._publishing = None
        self.menu = None
        self.is_recording = False
        self.is_playing_midi = {}
        self.start_time = time.perf_counter()

    def add_instance(self, menu):
        self.menu = menu

    def start_recording(self):
        with self._recording_lock:
            self.messages_to_save = dict()
            self.messages_to_save["main"] = []
            self.restart_time()
            self.first_note_time = 0
            self.is_recording = True
        self.menu.render_message("Recording started", "", 500)

    def cancel_recording(self):
        with self._recording_lock:
            self.is_recording = False
        self.menu.render_message("Recording canceled", "", 1500)

    def add_track(self, status, note, velocity, time_value, hex_color="main"):
        with self._recording_lock:
            if not self.is_recording or self.messages_to_save is None:
                return

            if self.first_note_time == 0:
                self.first_note_time = time_value

            if hex_color not in self.messages_to_save:
                self.messages_to_save[str(hex_color)] = []
                self.messages_to_save[str(hex_color)].append(["note", self.first_note_time, "note_off", 0, 0])

            if status == "note_off":
                for key, note_off_message in self.messages_to_save.items():
                    self.messages_to_save[key].append(["note", time_value, status, note, velocity])
            else:
                self.messages_to_save[str(hex_color)].append(["note", time_value, status, note, velocity])
                if str(hex_color) != "main":
                    self.messages_to_save["main"].append(["note", time_value, status, note, velocity])

    def add_control_change(self, status, channel, control, value, time_value):
        with self._recording_lock:
            if not self.is_recording or self.messages_to_save is None:
                return

            self.messages_to_save["main"].append(["control_change", time_value, status, channel, control, value])

    def save(self, filename):
        songs = Path("Songs").resolve()
        with catalog_lock:
            ensure_mutations_allowed(songs.parent)
            require_catalog_writable(songs)
        with self._recording_lock:
            recording = self.messages_to_save
            if not recording or self._publishing is not None:
                return
            self._publishing = recording
            self.is_recording = False
            first_note_time = self.first_note_time

        safe_filename = filename.replace(":", "-")
        try:
            names = {
                key: validate_song_filename(f"{safe_filename}_{key}.mid", allowed_extensions={"mid"})
                for key in recording
            }
            with tempfile.TemporaryDirectory(prefix=".recording-", dir=songs) as directory:
                staged = Path(directory)
                for key, name in names.items():
                    self._write_track(staged / name, recording[key], first_note_time)
                with catalog_lock:
                    ensure_mutations_allowed(songs.parent)
                    require_catalog_writable(songs)
                    for name in names.values():
                        if os.path.lexists(songs / name):
                            raise SongFileError(f"{name} already exists", status_code=409)
                    published = []
                    try:
                        for name in names.values():
                            target = songs / name
                            os.link(staged / name, target)
                            published.append(target)
                    except OSError:
                        for target in published:
                            target.unlink()
                        raise
            with self._recording_lock:
                if self.messages_to_save is recording:
                    self.messages_to_save = None
        finally:
            with self._recording_lock:
                self._publishing = None
        self.menu.render_message("File saved", safe_filename + ".mid", 1500)


    @staticmethod
    def _write_track(destination, events, previous_message_time):
        midi_file = MidiFile(type=0, ticks_per_beat=20000)
        track = MidiTrack()
        midi_file.tracks.append(track)
        for event in events:
            kind, timestamp, status, pitch, velocity, *value = event
            delay = int(max(0, timestamp - previous_message_time) * 40000)
            previous_message_time = timestamp
            if kind == "note":
                track.append(Message(status, note=int(pitch), velocity=int(velocity), time=delay))
            else:
                track.append(Message(status, channel=int(pitch), control=int(velocity),
                                     value=int(value[0]), time=delay))
        midi_file.save(destination)

    def restart_time(self):
        self.start_time = time.perf_counter()
