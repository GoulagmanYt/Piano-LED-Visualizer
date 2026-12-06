import hashlib
import json
import os
import sqlite3
import subprocess
import sys

import pytest

from lib.profile_manager import ProfileManager
from lib.song_file_security import SongFileError

ORIGINAL_FILES = {
    "Suite_main.mid": b"main",
    "Suite_left.mid": b"left",
    "Suite_left.musicxml": b"user sidecar",
    "Suite_extra.mxl": b"user score",
    "Other_main.mid": b"unrelated",
}


@pytest.fixture
def catalog(tmp_path):
    songs = tmp_path / "Songs"
    songs.mkdir()
    data = tmp_path / "data"
    data.mkdir()
    for name, contents in ORIGINAL_FILES.items():
        (songs / name).write_bytes(contents)
    manager = ProfileManager(data / "profiles.db", songs)
    for name, score, tempo in [("First", 80, 65), ("Second", 97, 82)]:
        profile_id = manager.create_profile(name)
        manager.update_highscore(profile_id, "Suite_main.mid", score)
        manager.update_highscore(profile_id, "Suite_left.mid", score + 1)
        manager.update_learning_setting(profile_id, "Suite_main.mid", "tempo", tempo)
        manager.update_learning_setting(profile_id, "Suite_left.mid", "start", 6.5)
    return songs, manager


def _contents(songs):
    return {path.name: path.read_bytes() for path in songs.iterdir() if path.is_file()}


def _rows(manager):
    with sqlite3.connect(manager.db_path) as connection:
        return {
            table: connection.execute(f"SELECT * FROM {table} ORDER BY id").fetchall()
            for table in ("highscores", "learning_settings")
        }


def _interrupt_rename(songs, manager, interruption):
    child = '''
import os
import sys
from pathlib import Path
from lib import song_rename
from lib.profile_manager import ProfileManager

songs, database, interruption = sys.argv[1:]
manager = ProfileManager(database, songs)
if interruption in ("prepared", "partial"):
    original = song_rename._move_noreplace
    def move(source, target):
        if interruption == "partial":
            original(source, target)
        os._exit(47)
    song_rename._move_noreplace = move
elif interruption == "committed":
    original = manager.apply_song_rename
    def commit(*args):
        original(*args)
        os._exit(47)
    manager.apply_song_rename = commit
else:
    song_rename._remove_intent = lambda path: os._exit(47)

song_rename.rename_song("Suite_main.mid", "Renamed.mid", Path(songs), manager, grouped=True)
'''
    process = subprocess.run(
        [sys.executable, "-c", child, str(songs), str(manager.db_path), interruption],
        capture_output=True,
        check=False,
        timeout=30,
    )
    assert process.returncode == 47, process.stderr.decode(errors="replace")


@pytest.mark.parametrize("interruption", ["prepared", "partial", "committed", "unlink"])
def test_recovery_after_process_exit_finishes_same_operation_twice(catalog, interruption):
    from lib.song_rename import intent_path, recover_song_rename

    songs, manager = catalog
    rows_before = _rows(manager)
    _interrupt_rename(songs, manager, interruption)
    assert intent_path(songs).is_file()
    expected_files = {
        "Renamed_main.mid": b"main",
        "Renamed_left.mid": b"left",
        "Renamed_left.musicxml": b"user sidecar",
        "Renamed_extra.mxl": b"user score",
        "Other_main.mid": b"unrelated",
    }
    expected_rows = {
        table: [
            (*row[:2], row[2].replace("Suite_", "Renamed_", 1), *row[3:]) for row in rows
        ]
        for table, rows in rows_before.items()
    }
    for _ in range(2):
        restarted = ProfileManager(manager.db_path, songs)
        recover_song_rename(songs, restarted)
        assert _contents(songs) == expected_files
        assert _rows(restarted) == expected_rows
        assert not intent_path(songs).exists()


def test_profile_destination_collision_leaves_files_and_rows_intact(catalog):
    from lib.song_rename import intent_path, rename_song

    songs, manager = catalog
    profile_id = manager.get_profile_id("First")
    manager.update_highscore(profile_id, "Renamed_main.mid", 38)
    rows_before = _rows(manager)
    with pytest.raises(SongFileError) as error:
        rename_song("Suite_main.mid", "Renamed.mid", songs, manager, grouped=True)

    assert error.value.status_code == 409
    assert _contents(songs) == ORIGINAL_FILES
    assert _rows(manager) == rows_before
    assert not intent_path(songs).exists()


def test_recovery_rejects_replaced_source_without_moving_other_members(catalog):
    from lib.song_rename import (
        intent_path,
        recover_song_rename,
        require_catalog_writable,
    )

    songs, manager = catalog
    _interrupt_rename(songs, manager, "prepared")
    replacement = songs / "replacement.tmp"
    replacement.write_bytes(b"main")
    replacement.replace(songs / "Suite_main.mid")
    rows_before = _rows(manager)
    with pytest.raises(SongFileError) as error:
        recover_song_rename(songs, manager)

    assert error.value.status_code == 503
    assert intent_path(songs).exists()
    with pytest.raises(SongFileError):
        require_catalog_writable(songs)
    assert _contents(songs) == ORIGINAL_FILES
    assert _rows(manager) == rows_before


def test_corrupt_intent_cannot_move_an_unrelated_path(catalog):
    from lib.song_rename import intent_path, recover_song_rename

    songs, manager = catalog
    _interrupt_rename(songs, manager, "prepared")
    pending = intent_path(songs)
    document = json.loads(pending.read_text(encoding="utf-8"))
    document["record"]["moves"][0]["destination"] = "../unrelated.mid"
    encoded = json.dumps(document["record"], ensure_ascii=True, sort_keys=True, separators=(",", ":"))
    document["checksum"] = hashlib.sha256(encoded.encode("ascii")).hexdigest()
    pending.write_text(json.dumps(document), encoding="utf-8")
    rows_before = _rows(manager)

    with pytest.raises(SongFileError):
        recover_song_rename(songs, manager)

    assert _contents(songs) == ORIGINAL_FILES
    assert _rows(manager) == rows_before
    assert pending.exists()


def test_delayed_profile_write_rejects_old_binding_after_name_reuse(catalog):
    from lib.song_rename import capture_song_binding, rename_song

    songs, manager = catalog
    song_path = songs / "Suite_main.mid"
    binding = capture_song_binding(song_path)
    profile_id = manager.get_profile_id("First")
    rename_song("Suite_main.mid", "Renamed.mid", songs, manager, grouped=True)
    song_path.write_bytes(b"main")
    rows_before = _rows(manager)

    with pytest.raises(SongFileError) as error:
        manager.update_learning_setting(profile_id, song_path.name, "tempo", 54, song_binding=binding)

    assert error.value.status_code == 409
    assert _rows(manager) == rows_before


def test_occupied_destination_after_interruption_keeps_both_files(catalog):
    from lib.song_rename import intent_path, recover_song_rename

    songs, manager = catalog
    _interrupt_rename(songs, manager, "prepared")
    (songs / "Renamed_left.mid").write_bytes(b"new recording")
    before = _rows(manager)

    with pytest.raises(SongFileError) as error:
        recover_song_rename(songs, manager)

    assert error.value.status_code == 503
    assert _contents(songs) == {**ORIGINAL_FILES, "Renamed_left.mid": b"new recording"}
    assert _rows(manager) == before
    assert intent_path(songs).exists()


def test_recovery_requires_all_file_moves_before_accepting_updated_rows(catalog):
    from lib.song_rename import intent_path, recover_song_rename

    songs, manager = catalog
    _interrupt_rename(songs, manager, "committed")
    (songs / "Renamed_main.mid").rename(songs / "Suite_main.mid")
    files = _contents(songs)
    rows = _rows(manager)

    with pytest.raises(SongFileError) as error:
        recover_song_rename(songs, manager)

    assert error.value.status_code == 503
    assert _contents(songs) == files
    assert _rows(manager) == rows
    assert intent_path(songs).exists()


def test_rename_keeps_existing_destination_rows_from_unrelated_profile(catalog):
    from lib.song_rename import rename_song

    songs, manager = catalog
    profile_id = manager.create_profile("Destination only")
    with sqlite3.connect(manager.db_path) as connection:
        for table in ("highscores", "learning_settings"):
            connection.execute(f"DELETE FROM {table} WHERE profile_id=?", (profile_id,))
    manager.update_highscore(profile_id, "Renamed_main.mid", 62)
    manager.update_learning_setting(profile_id, "Renamed_main.mid", "tempo", 54)
    destination_rows = {
        table: [row for row in rows if row[1] == profile_id] for table, rows in _rows(manager).items()
    }

    rename_song("Suite_main.mid", "Renamed.mid", songs, manager, grouped=True)

    for table, rows in _rows(manager).items():
        assert [row for row in rows if row[1] == profile_id] == destination_rows[table]


def test_recovery_requires_the_recorded_profile_database(catalog):
    from lib.song_rename import intent_path, recover_song_rename

    songs, manager = catalog
    _interrupt_rename(songs, manager, "prepared")
    with pytest.raises(SongFileError) as error:
        recover_song_rename(songs, None)

    assert error.value.status_code == 503
    assert _contents(songs) == ORIGINAL_FILES
    assert intent_path(songs).exists()


def test_pending_rename_defers_lazy_catalog_defaults(catalog):
    songs, manager = catalog
    (songs / "Newly uploaded.mid").write_bytes(b"new song")
    _interrupt_rename(songs, manager, "prepared")
    profile_id = manager.get_profile_id("First")
    rows = _rows(manager)

    assert "Newly uploaded.mid" not in manager.get_highscores(profile_id)
    with pytest.raises(SongFileError) as error:
        manager.ensure_song_entries(profile_id)
    assert error.value.status_code == 503
    assert _rows(manager) == rows


def test_duplicate_json_keys_leave_the_pending_record_untouched(catalog):
    from lib.song_rename import intent_path, recover_song_rename

    songs, manager = catalog
    _interrupt_rename(songs, manager, "prepared")
    pending = intent_path(songs)
    original = pending.read_text(encoding="utf-8")
    pending.write_text('{"checksum":null,' + original[1:], encoding="utf-8")

    with pytest.raises(SongFileError):
        recover_song_rename(songs, manager)

    assert _contents(songs) == ORIGINAL_FILES
    assert pending.exists()


def test_rename_rebuilds_cache_if_moving_it_fails(catalog, monkeypatch):
    from lib import song_rename

    songs, manager = catalog
    cache = songs / "cache"
    cache.mkdir()
    old_cache = cache / "Suite_main.mid.p"
    new_cache = cache / "Renamed_main.mid.p"
    old_cache.write_bytes(b"old derived data")
    new_cache.write_bytes(b"stale target cache")
    (cache / "Other_main.mid.p").write_bytes(b"unrelated cache")

    def failed_cache_replace(_source, _destination):
        raise PermissionError("cache move is unavailable")

    monkeypatch.setattr(song_rename.os, "replace", failed_cache_replace)
    song_rename.rename_song("Suite_main.mid", "Renamed.mid", songs, manager)

    assert _contents(cache) == {"Other_main.mid.p": b"unrelated cache"}
    assert (songs / "Renamed_main.mid").read_bytes() == b"main"
    assert manager.get_highscores(manager.get_profile_id("First"))["Renamed_main.mid"] == 80


def test_atomic_file_move_preserves_destination_created_after_preflight(catalog, monkeypatch):
    from lib import song_rename

    songs, manager = catalog
    before = _rows(manager)
    move = song_rename._move_noreplace

    def create_destination_then_move(source, destination):
        destination.write_bytes(b"concurrent write outside the catalog")
        move(source, destination)

    monkeypatch.setattr(song_rename, "_move_noreplace", create_destination_then_move)
    with pytest.raises(SongFileError) as error:
        song_rename.rename_song("Suite_main.mid", "Renamed.mid", songs, manager)

    assert error.value.status_code == 503
    assert _contents(songs) == {**ORIGINAL_FILES, "Renamed_main.mid": b"concurrent write outside the catalog"}
    assert _rows(manager) == before
    assert song_rename.intent_path(songs).exists()


def test_binding_expires_after_the_same_file_moves_away_and_back(catalog):
    from lib.song_rename import capture_song_binding, rename_song, validate_song_binding

    songs, manager = catalog
    source = songs / "Suite_main.mid"
    binding = capture_song_binding(source)

    rename_song(source.name, "Renamed.mid", songs, manager)
    rename_song("Renamed_main.mid", "Suite.mid", songs, manager)

    assert _contents(songs) == ORIGINAL_FILES
    with pytest.raises(SongFileError) as error:
        validate_song_binding(source, binding)
    assert error.value.status_code == 409


@pytest.mark.skipif(os.name == "nt", reason="Windows cannot create filenames with colons")
def test_legacy_colon_bundle_keeps_each_track_suffix(tmp_path):
    from lib.song_rename import rename_song

    songs = tmp_path / "Songs"
    songs.mkdir()
    before = {"Old:Name_main.mid": b"main", "Old:Name_left.mid": b"left", "Old:Name_left.xml": b"sheet"}
    for name, contents in before.items():
        (songs / name).write_bytes(contents)
    manager = ProfileManager(tmp_path / "profiles.db", songs)
    profile_id = manager.create_profile("Profile")
    manager.update_highscore(profile_id, "Old:Name_main.mid", 56)

    rename_song("Old:Name_main.mid", "Old-Name_main.mid", songs, manager, grouped=True, legacy=True)

    assert _contents(songs) == {"Old-Name_main.mid": b"main", "Old-Name_left.mid": b"left", "Old-Name_left.xml": b"sheet"}
    assert manager.get_highscores(profile_id) == {"Old-Name_main.mid": 56, "Old-Name_left.mid": 0}
