import contextlib
import math
import os
import sqlite3
import threading
from pathlib import Path

from lib.activation_guard import (
    MutationBlockedError,
    ensure_mutations_allowed,
    startup_writes_allowed,
)
from lib.log_setup import logger
from lib.song_file_security import SongFileError
from lib.song_rename import (
    catalog_lock,
    require_catalog_writable,
    validate_song_binding,
)

_SONG_TABLES = ("highscores", "learning_settings")


def empty_song_rename_rows():
    return {table: [] for table in _SONG_TABLES}


def _snapshot_value(value):
    if isinstance(value, bytes):
        return {"blob": value.hex()}
    if isinstance(value, float) and not math.isfinite(value):
        return {"real": value.hex()}
    return value


def derive_song_rename_rows(mapping, before):
    """Validate complete affected rows and calculate their post-rename keys."""
    if type(before) is not dict or set(before) != set(_SONG_TABLES):
        raise ValueError("Invalid song profile snapshot tables")
    names = mapping.keys() | mapping.values()
    after = empty_song_rename_rows()
    for table in _SONG_TABLES:
        if not isinstance(before[table], list):
            raise TypeError("Invalid song profile snapshot rows")
        keys = set()
        previous_id = None
        for row in before[table]:
            if (not isinstance(row, list) or len(row) < 4
                    or type(row[0]) is not int or type(row[1]) is not int
                    or type(row[2]) is not str or row[2] not in names
                    or (previous_id is not None and row[0] <= previous_id)):
                raise ValueError("Invalid song profile snapshot row")
            previous_id, profile_id, song_name = row[:3]
            target = mapping.get(song_name, song_name)
            key = (profile_id, target)
            if key in keys:
                raise SongFileError(f"Profile data for {target} already exists", 409)
            keys.add(key)
            after[table].append([previous_id, profile_id, target, *row[3:]])
    return after


class ProfileManager:
    """Manage user profiles and per-song highscores.

    Schema:
        profiles(id INTEGER PK, name TEXT UNIQUE)
        highscores(id INTEGER PK, profile_id INTEGER, song_name TEXT, high_score INTEGER, UNIQUE(profile_id, song_name))
    """

    def __init__(self, db_path: str = "profiles.db", songs_dir: str = "Songs"):
        self.songs_dir = songs_dir
        self._lock = threading.Lock()
        can_initialize = startup_writes_allowed(Path(songs_dir).absolute().parent)
        # Resolve relative DB path into project 'data' directory so file is visible & persistent
        if not os.path.isabs(db_path):
            project_root = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
            data_dir = os.path.join(project_root, 'data')
            try:
                if can_initialize:
                    os.makedirs(data_dir, exist_ok=True)
            except OSError:
                # Fallback: keep relative path if directory cannot be created
                data_dir = os.path.abspath(project_root)
            db_path = os.path.join(data_dir, db_path)
        self.db_path = db_path
        if can_initialize:
            with catalog_lock:
                self._init_db()

    # --------------- Internal helpers ---------------
    @contextlib.contextmanager
    def _connect(self, *, create=False):
        database = self.db_path if create else Path(self.db_path).absolute().as_uri() + "?mode=rw"
        conn = sqlite3.connect(database, uri=not create)
        try:
            conn.execute("PRAGMA foreign_keys = ON;")
            with conn:
                yield conn
        finally:
            conn.close()

    def _init_db(self):
        with self._connect(create=True) as conn:
            cur = conn.cursor()
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS profiles (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL UNIQUE
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS highscores (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    profile_id INTEGER NOT NULL,
                    song_name TEXT NOT NULL,
                    high_score INTEGER NOT NULL DEFAULT 0,
                    UNIQUE(profile_id, song_name),
                    FOREIGN KEY(profile_id) REFERENCES profiles(id) ON DELETE CASCADE
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS learning_settings (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    profile_id INTEGER NOT NULL,
                    song_name TEXT NOT NULL,
                    loop INTEGER NOT NULL DEFAULT 1,
                    practice INTEGER NOT NULL DEFAULT 0,
                    tempo INTEGER NOT NULL DEFAULT 100,
                    hands INTEGER NOT NULL DEFAULT 0,
                    mute_hands INTEGER NOT NULL DEFAULT 0,
                    wrong_notes INTEGER NOT NULL DEFAULT 1,
                    future_notes INTEGER NOT NULL DEFAULT 0,
                    mistakes INTEGER NOT NULL DEFAULT 0,
                    start REAL NOT NULL DEFAULT 0,
                    end REAL NOT NULL DEFAULT 100,
                    lh_color INTEGER NOT NULL DEFAULT 5,
                    rh_color INTEGER NOT NULL DEFAULT 0,
                    prev_lh_color INTEGER NOT NULL DEFAULT 0,
                    prev_rh_color INTEGER NOT NULL DEFAULT 0,
                    lh_active INTEGER NOT NULL DEFAULT 1,
                    rh_active INTEGER NOT NULL DEFAULT 1,
                    UNIQUE(profile_id, song_name),
                    FOREIGN KEY(profile_id) REFERENCES profiles(id) ON DELETE CASCADE       
                )
                """
            )
            conn.commit()

    def _require_write(self, song_name=None, song_binding=None):
        songs_dir = Path(self.songs_dir).absolute()
        ensure_mutations_allowed(songs_dir.parent)
        require_catalog_writable(songs_dir)
        if song_binding is not None:
            validate_song_binding(songs_dir / song_name, song_binding)

    @contextlib.contextmanager
    def _write_connection(self, song_name=None, song_binding=None):
        with catalog_lock:
            self._require_write(song_name, song_binding)
            with self._lock, self._connect() as conn:
                yield conn

    @staticmethod
    def _song_rename_rows(conn, mapping):
        rows = empty_song_rename_rows()
        names = sorted(mapping.keys() | mapping.values())
        if names:
            for table in _SONG_TABLES:
                # Bound SQLite parameter use for bundles with many tracks.
                for offset in range(0, len(names), 500):
                    batch = names[offset:offset + 500]
                    placeholders = ",".join("?" for _ in batch)
                    records = conn.execute(f"SELECT * FROM {table} WHERE song_name IN ({placeholders})", batch)
                    rows[table].extend([_snapshot_value(value) for value in row] for row in records)
                rows[table].sort(key=lambda row: row[0])
        return rows

    def read_song_rename_rows(self, mapping):
        with catalog_lock, self._lock, self._connect() as conn:
            conn.execute("BEGIN")
            return self._song_rename_rows(conn, mapping)

    def prepare_song_rename(self, mapping):
        before = self.read_song_rename_rows(mapping)
        return {"before": before, "after": derive_song_rename_rows(mapping, before)}

    def apply_song_rename(self, mapping, before, after):
        with catalog_lock, self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if self._song_rename_rows(conn, mapping) != before:
                raise ValueError("The profile rows changed before the song rename could commit")
            for table in _SONG_TABLES:
                conn.executemany(
                    f"UPDATE {table} SET song_name=? WHERE id=? AND profile_id=? AND song_name=?",
                    [(target[2], source[0], source[1], source[2])
                     for source, target in zip(before[table], after[table]) if source[2] != target[2]],
                )
            if self._song_rename_rows(conn, mapping) != after:
                raise ValueError("Unable to verify the renamed profile rows")

    def _list_song_files(self) -> list[str]:
        try:
            files = os.listdir(self.songs_dir)
        except FileNotFoundError:
            return []
        return [f for f in files if f.lower().endswith('.mid') and '_#' not in f
                and not (Path(self.songs_dir) / f).is_symlink() and (Path(self.songs_dir) / f).is_file()]

    # --------------- Profile operations ---------------
    def create_profile(self, name: str) -> int:
        name = name.strip()
        if not name:
            raise ValueError("Profile name cannot be empty")
        with self._write_connection() as conn:
            cur = conn.cursor()
            cur.execute("INSERT OR IGNORE INTO profiles(name) VALUES(?)", (name,))
            cur.execute("SELECT id FROM profiles WHERE name=?", (name,))
            row = cur.fetchone()
            profile_id = row[0]
            self._insert_song_entries(conn, profile_id)
        return profile_id

    def get_profiles(self) -> list[dict]:
        with self._lock, self._connect() as conn:
            cur = conn.cursor()
            cur.execute("SELECT id, name FROM profiles ORDER BY name COLLATE NOCASE ASC")
            rows = cur.fetchall()
        return [{"id": r[0], "name": r[1]} for r in rows]

    def get_profile_id(self, name: str) -> int | None:
        with self._lock, self._connect() as conn:
            cur = conn.cursor()
            cur.execute("SELECT id FROM profiles WHERE name=?", (name,))
            row = cur.fetchone()
            return row[0] if row else None

    def get_or_create_profile(self, name: str) -> int:
        pid = self.get_profile_id(name)
        if pid is not None:
            return pid
        return self.create_profile(name)

    # --------------- Highscore and Learning segment operations ---------------
    def ensure_song_entries(self, profile_id: int):
        try:
            with self._write_connection() as conn:
                self._insert_song_entries(conn, profile_id)
        except sqlite3.IntegrityError as e:
            logger.debug(f"IntegrityError in ensure_song_entries for profile {profile_id}: {e}")

    def _insert_song_entries(self, conn, profile_id):
        songs = self._list_song_files()
        conn.executemany(
            "INSERT OR IGNORE INTO highscores(profile_id, song_name, high_score) VALUES(?,?,0)",
            [(profile_id, song) for song in songs],
        )
        conn.executemany(
            "INSERT OR IGNORE INTO learning_settings(profile_id, song_name, loop, tempo, hands, mute_hands, wrong_notes, future_notes, mistakes, start, end, lh_color, rh_color, prev_lh_color, prev_rh_color, lh_active, rh_active) VALUES(?,?,1,100,0,0,1,0,0,0,100,5,0,0,0,1,1)",
            [(profile_id, song) for song in songs],
        )

    def _ensure_song_entries_if_writable(self, profile_id):
        try:
            self.ensure_song_entries(profile_id)
        except (MutationBlockedError, SongFileError):
            # Existing rows remain readable while catalog writes are deferred.
            pass

    def get_highscores(self, profile_id: int) -> dict[str, int]:
        with catalog_lock:
            self._ensure_song_entries_if_writable(profile_id)
            with self._lock, self._connect() as conn:
                rows = conn.execute("SELECT song_name, high_score FROM highscores WHERE profile_id=?", (profile_id,)).fetchall()
        return {r[0]: r[1] for r in rows}

    def update_highscore(self, profile_id: int, song_name: str, new_score: int, *, song_binding=None) -> bool:
        if new_score < 0:
            return False
        song_name = song_name.strip()
        if not song_name:
            return False
        with self._write_connection(song_name, song_binding) as conn:
            cur = conn.cursor()
            try:
                # Make sure row exists
                cur.execute(
                    "INSERT OR IGNORE INTO highscores(profile_id, song_name, high_score) VALUES(?,?,0)",
                    (profile_id, song_name)
                )
                # Only update if higher
                cur.execute(
                    "UPDATE highscores SET high_score=? WHERE profile_id=? AND song_name=? AND high_score < ?",
                    (new_score, profile_id, song_name, new_score)
                )
                changed = cur.rowcount > 0
                conn.commit()
            except sqlite3.IntegrityError as e:
                logger.debug(f"IntegrityError in update_highscore for profile {profile_id}: {e}")
                changed = False
        return changed

    def get_learning_settings(self, profile_id: int, song_name: str, *, song_binding=None) -> dict[str, int]:
        with catalog_lock:
            require_catalog_writable(self.songs_dir)
            if song_binding is not None:
                validate_song_binding(Path(self.songs_dir) / song_name, song_binding)
            self._ensure_song_entries_if_writable(profile_id)
            with self._lock, self._connect() as conn:
                row = conn.execute(
                    "SELECT loop, practice, tempo, hands, mute_hands, wrong_notes, future_notes, mistakes, start, end, lh_color, rh_color, prev_lh_color, prev_rh_color, lh_active, rh_active FROM learning_settings WHERE profile_id=? AND song_name=?",
                    (profile_id, song_name)
                ).fetchone()
        if row:
            ret_dict = {"loop": row[0], "practice": row[1], "tempo": row[2], "hands": row[3], "mute_hands": row[4], "wrong_notes": row[5], "future_notes": row[6], "mistakes": row[7], "start": row[8], "end": row[9], "lh_color": row[10], "rh_color": row[11], "prev_lh_color": row[12], "prev_rh_color": row[13], "lh_active": row[14], "rh_active": row[15]}
        else:
            logger.debug(f"No learning section found for profile {profile_id} and song {song_name}. Returning defaults.")
            ret_dict = {"loop": 1, "practice": 0, "tempo": 100, "hands": 0, "mute_hands": 0, "wrong_notes": 1, "future_notes": 0, "mistakes": 0, "start": 0, "end": 100, "lh_color": 5, "rh_color": 0, "prev_lh_color": 0, "prev_rh_color": 0, "lh_active": 1, "rh_active": 1}
        return ret_dict

    def update_learning_setting(self, profile_id: int, song_name: str, key: str, val: int, *, song_binding=None) -> bool:
        song_name = song_name.strip()
        logger.info(f"Updating learning setting {key} for song {song_name} to {val}")
        if not song_name:
            return False
        with self._write_connection(song_name, song_binding) as conn:
            cur = conn.cursor()
            try:
                # Make sure row exists, we enter defaults first
                cur.execute(
                    "INSERT OR IGNORE INTO learning_settings(profile_id, song_name, loop, tempo, hands, mute_hands, wrong_notes, future_notes, mistakes, start, end, lh_color, rh_color, prev_lh_color, prev_rh_color, lh_active, rh_active) VALUES(?,?,1,100,0,0,1,0,0,0,100,0,0,0,0,1,1)",
                    (profile_id, song_name)
                )
                # Update
                cur.execute(
                    "UPDATE learning_settings SET " + key + "=? WHERE profile_id=? AND song_name=?",
                    (val, profile_id, song_name)
                )
                changed = cur.rowcount > 0
                conn.commit()
            except sqlite3.IntegrityError as e:
                logger.debug(f"IntegrityError in update_learning_setting for profile {profile_id}: {e}")
                changed = False
        return changed

    def delete_profile(self, profile_id: int):
        with self._write_connection() as conn:
            cur = conn.cursor()
            cur.execute("DELETE FROM profiles WHERE id=?", (profile_id,))
            conn.commit()
