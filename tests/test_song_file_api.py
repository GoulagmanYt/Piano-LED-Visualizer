#!/usr/bin/env python3

import sys

import pytest

sys.path.append("./")
sys.path.append("../")

from webinterface import app_state, webinterface
import webinterface.views_api as views_api


class _DummyMenu:
    def __init__(self):
        self.last_activity = 0
        self.is_idle_animation_running = False


def _client_with_songs_dir(monkeypatch, tmp_path):
    songs_dir = tmp_path / "Songs"
    songs_dir.mkdir()
    monkeypatch.setattr(views_api, "SONGS_DIR", songs_dir.resolve())
    monkeypatch.setattr(app_state, "menu", _DummyMenu())
    monkeypatch.setattr(app_state, "state_manager", None)
    return webinterface.test_client(), songs_dir


def test_change_song_name_without_cache_does_not_fail(monkeypatch, tmp_path):
    client, songs_dir = _client_with_songs_dir(monkeypatch, tmp_path)
    (songs_dir / "No cache.mid").write_text("", encoding="utf-8")

    response = client.get(
        "/api/change_setting",
        query_string={
            "setting_name": "change_song_name",
            "value": "No cache.mid",
            "second_value": "Renamed.mid",
        },
    )

    assert response.status_code == 200
    assert response.get_json()["success"] is True
    assert not (songs_dir / "No cache.mid").exists()
    assert (songs_dir / "Renamed.mid").exists()


def test_download_missing_song_returns_clean_404(monkeypatch, tmp_path):
    client, _songs_dir = _client_with_songs_dir(monkeypatch, tmp_path)

    response = client.get(
        "/api/change_setting",
        query_string={"setting_name": "download_song", "value": "Missing.mid"},
    )

    assert response.status_code == 404
    payload = response.get_json()
    assert payload["success"] is False
    assert "not found" in payload["error"]


def test_song_api_rejects_path_traversal(monkeypatch, tmp_path):
    client, _songs_dir = _client_with_songs_dir(monkeypatch, tmp_path)

    response = client.get(
        "/api/change_setting",
        query_string={"setting_name": "start_midi_play", "value": "../secret.mid"},
    )

    assert response.status_code == 400
    assert response.get_json()["success"] is False


def test_remove_bundle_only_touches_expected_prefix(monkeypatch, tmp_path):
    client, songs_dir = _client_with_songs_dir(monkeypatch, tmp_path)
    for name in ("Suite_main.mid", "Suite_left.mid", "OtherSuite_main.mid", "Suiteevil.mid"):
        (songs_dir / name).write_text("", encoding="utf-8")

    response = client.get(
        "/api/change_setting",
        query_string={"setting_name": "remove_song", "value": "Suite_main.mid"},
    )

    assert response.status_code == 200
    assert response.get_json()["success"] is True
    assert not (songs_dir / "Suite_main.mid").exists()
    assert not (songs_dir / "Suite_left.mid").exists()
    assert (songs_dir / "OtherSuite_main.mid").exists()
    assert (songs_dir / "Suiteevil.mid").exists()


def test_catalog_rename_refuses_active_playback_and_moves_all_profiles(monkeypatch, tmp_path):
    from types import SimpleNamespace
    from lib.profile_manager import ProfileManager

    client, songs_dir = _client_with_songs_dir(monkeypatch, tmp_path)
    for name in ("Sonata_main.mid", "Sonata_left.mid", "Sonata_main.musicxml"):
        (songs_dir / name).write_bytes(name.encode())
    profiles = ProfileManager(tmp_path / "profiles.db", songs_dir)
    ids = [profiles.create_profile(name) for name in ("Player 1", "Player 2")]
    for index, profile_id in enumerate(ids, 1):
        profiles.update_highscore(profile_id, "Sonata_main.mid", index * 100)
        profiles.update_learning_setting(profile_id, "Sonata_left.mid", "tempo", 60 + index)
    monkeypatch.setattr(app_state, "profile_manager", profiles, raising=False)

    active = ["Sonata_left.mid"]
    monkeypatch.setattr(app_state, "playback_scheduler",
                        SimpleNamespace(catalog_song=lambda: active[0]), raising=False)
    query = {"setting_name": "change_song_name", "value": "Sonata_main.mid", "second_value": "New.mid"}
    refused = client.get("/api/change_setting", query_string=query)
    assert refused.status_code == 409
    assert (songs_dir / "Sonata_left.mid").exists()
    assert not (songs_dir / "New_left.mid").exists()

    active[0] = None
    assert client.get("/api/change_setting", query_string=query).get_json()["success"]
    assert sorted(path.name for path in songs_dir.iterdir()) == [
        "New_left.mid", "New_main.mid", "New_main.musicxml"]
    for index, profile_id in enumerate(ids, 1):
        assert profiles.get_highscores(profile_id)["New_main.mid"] == index * 100
        assert profiles.get_learning_settings(profile_id, "New_left.mid")["tempo"] == 60 + index


def test_candidate_serves_health_and_defers_user_mutations(monkeypatch, tmp_path):
    client, songs_dir = _client_with_songs_dir(monkeypatch, tmp_path)
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".plv-update-validation.json").write_text("{}", encoding="utf-8")
    (songs_dir / "Old.mid").write_bytes(b"song")
    assert client.get("/api/health").get_json()["success"]
    blocked = client.get("/api/change_setting", query_string={
        "setting_name": "change_song_name", "value": "Old.mid", "second_value": "New.mid",
    })
    assert blocked.status_code == 503
    assert (songs_dir / "Old.mid").is_file()
    assert not (songs_dir / "New.mid").exists()


def test_old_settings_can_flush_during_quiesce_but_candidate_settings_stay_deferred(monkeypatch, tmp_path):
    import json
    from lib.usersettings import UserSettings

    monkeypatch.chdir(tmp_path)
    marker = tmp_path / ".plv-update-validation.json"
    default = tmp_path / "default.xml"
    config = tmp_path / "settings.xml"
    original = "<settings><tempo>100</tempo></settings>"
    for file in (default, config):
        file.write_text(original, encoding="utf-8")
    settings = UserSettings(config, default)
    settings.change_setting_value("tempo", 80)
    marker.write_text(json.dumps({"version": 1, "phase": "quiescing"}), encoding="utf-8")
    settings.save_changes()
    assert config.read_text() == original
    settings.save_changes(during_quiesce=True)
    assert "<tempo>80</tempo>" in config.read_text()

    marker.write_text(json.dumps({"version": 1, "phase": "validating"}), encoding="utf-8")
    settings.change_setting_value("tempo", 90)
    settings.save_changes(during_quiesce=True)
    assert "<tempo>80</tempo>" in config.read_text()


def test_idle_loaded_song_keeps_its_parsed_track_after_rename(monkeypatch, player, song_path):
    monkeypatch.setattr(views_api, "SONGS_DIR", song_path.parent)
    monkeypatch.setattr(app_state, "menu", _DummyMenu())
    monkeypatch.setattr(app_state, "learning", player)
    monkeypatch.setattr(app_state, "profile_manager", None)
    player.load_midi(song_path.name)
    parsed = player.song_tracks
    response = webinterface.test_client().get("/api/change_setting", query_string={
        "setting_name": "change_song_name", "value": song_path.name, "second_value": "Renamed.mid",
    })

    assert response.get_json()["success"]
    assert player.current_song_name == "Renamed.mid"
    assert player.song_binding.path.name == "Renamed.mid"
    assert player.is_loaded_midi == {"Renamed.mid": True}
    assert player.song_tracks is parsed
    assert player.loading == 4


def test_stale_learning_setting_is_rejected_before_it_changes_the_player(monkeypatch, player, song_path):
    monkeypatch.setattr(views_api, "SONGS_DIR", song_path.parent)
    monkeypatch.setattr(app_state, "menu", _DummyMenu())
    monkeypatch.setattr(app_state, "learning", player)
    player.load_midi(song_path.name)
    prior = player.set_tempo
    song_path.write_bytes(b"replacement")
    response = webinterface.test_client().get("/api/change_setting", query_string={
        "setting_name": "change_tempo", "value": "80",
    })
    assert response.status_code == 409
    assert player.set_tempo == prior


def test_recording_checks_every_destination_again_after_staging(monkeypatch, tmp_path):
    from unittest.mock import Mock
    from lib.savemidi import SaveMIDI
    from lib.song_file_security import SongFileError
    from lib.song_rename import rename_song
    import pytest

    songs = tmp_path / "Songs"
    songs.mkdir()
    monkeypatch.chdir(tmp_path)
    (songs / "Candidate.mid").write_bytes(b"existing")
    saving = SaveMIDI()
    saving.menu = Mock()
    saving.messages_to_save = {"main": [], "#f00": []}
    write = saving._write_track

    def staging(destination, events, previous):
        write(destination, events, previous)
        if destination.name == "Recording_main.mid":
            rename_song("Candidate.mid", "Recording_main.mid", songs, None)

    monkeypatch.setattr(saving, "_write_track", staging)
    with pytest.raises(SongFileError, match="already exists"):
        saving.save("Recording")
    assert [path.name for path in songs.iterdir()] == ["Recording_main.mid"]
    assert (songs / "Recording_main.mid").read_bytes() == b"existing"
    assert saving.messages_to_save is not None
    saving.menu.render_message.assert_not_called()


@pytest.mark.parametrize("during_parse", [False, True])
def test_stale_reload_leaves_renamed_song_playable(monkeypatch, player, song_path, during_parse):
    from threading import Event

    from lib import learnmidi
    from lib.profile_manager import ProfileManager

    songs_dir = song_path.parent
    profiles = ProfileManager(songs_dir.parent / "profiles.db", songs_dir)
    profile_id = profiles.create_profile("Player")
    profiles.update_highscore(profile_id, song_path.name, 1)
    profiles.update_learning_setting(profile_id, song_path.name, "loop", 0)
    monkeypatch.setattr(views_api, "SONGS_DIR", songs_dir)
    monkeypatch.setattr(app_state, "menu", _DummyMenu())
    monkeypatch.setattr(app_state, "learning", player)
    monkeypatch.setattr(app_state, "profile_manager", profiles)
    monkeypatch.setattr(app_state, "current_profile_id", profile_id)
    player.load_midi(song_path.name)
    parsed = player.song_tracks

    entered, finish = Event(), Event()
    if during_parse:
        parser = learnmidi.merge_learning_tracks

        def slow_parser(midi):
            entered.set()
            assert finish.wait(5)
            return parser(midi)

        monkeypatch.setattr(learnmidi, "load_learning_cache", lambda *_args: None)
        monkeypatch.setattr(learnmidi, "merge_learning_tracks", slow_parser)
    else:
        load_midi = player.load_midi

        def delayed_loader(*args):
            entered.set()
            assert finish.wait(5)
            load_midi(*args)

        monkeypatch.setattr(player, "load_midi", delayed_loader)

    client = webinterface.test_client()
    assert client.get("/api/change_setting", query_string={
        "setting_name": "learning_load_song", "value": song_path.name,
    }).get_json()["success"]
    worker = player.t
    try:
        assert entered.wait(5)
        assert client.get("/api/change_setting", query_string={
            "setting_name": "change_song_name", "value": song_path.name, "second_value": "Renamed.mid",
        }).get_json()["success"]
    finally:
        finish.set()
        worker.join(timeout=5)
    assert not worker.is_alive()
    assert player.current_song_name == "Renamed.mid"
    assert player.song_tracks is parsed
    assert player.loading == 4

    def play_and_score():
        player.score_manager.add_score_for_correct_note(0)
        return False

    monkeypatch.setattr(player, "_play_section", play_and_score)
    assert client.get("/api/change_setting", query_string={
        "setting_name": "start_learning_song",
    }).get_json()["success"]
    worker = player.t
    try:
        worker.join(timeout=5)
        assert not worker.is_alive()
    finally:
        if worker.is_alive():
            player.stop_learning()
            worker.join(timeout=5)
    assert player.learning_state == "stopped"
    scores = profiles.get_highscores(profile_id)
    assert scores["Renamed.mid"] > 1
    assert song_path.name not in scores


def test_bundle_removal_restores_members_when_a_file_operation_fails(monkeypatch, tmp_path):
    client, songs_dir = _client_with_songs_dir(monkeypatch, tmp_path)
    files = {"Suite_left.mid": b"left", "Suite_main.mid": b"main", "Suite_main.xml": b"score"}
    for name, content in files.items():
        (songs_dir / name).write_bytes(content)
    blocked = songs_dir / "Suite_main.mid"
    move = views_api.move_file_noreplace

    def reject_move(source, target):
        if source == blocked:
            assert not (songs_dir / "Suite_left.mid").exists()
            raise PermissionError("could not stage song removal")
        return move(source, target)

    monkeypatch.setattr(views_api, "move_file_noreplace", reject_move)
    response = client.get("/api/change_setting", query_string={
        "setting_name": "remove_song", "value": "Suite_main.mid",
    })

    assert {path.name: path.read_bytes() for path in songs_dir.iterdir()} == files
    assert response.status_code == 503
    assert response.get_json()["success"] is False


def test_sheet_music_skips_non_file_and_serves_next_format(monkeypatch, tmp_path):
    client, songs_dir = _client_with_songs_dir(monkeypatch, tmp_path)
    (songs_dir / "Study.mid").write_bytes(b"song")
    (songs_dir / "Study.musicxml").mkdir()
    (songs_dir / "Study.xml").write_bytes(b"<score/>")

    response = client.get("/api/change_setting", query_string={
        "setting_name": "download_sheet_music", "value": "Study.mid",
    })

    assert response.status_code == 200
    assert response.data == b"<score/>"
    assert "Study.xml" in response.headers["Content-Disposition"]
    response.close()


def test_sheet_music_uses_resolved_file_and_keeps_download_name(monkeypatch, tmp_path):
    client, songs_dir = _client_with_songs_dir(monkeypatch, tmp_path)
    (songs_dir / "Study.mid").write_bytes(b"song")
    score = songs_dir / "Score.xml"
    score.write_bytes(b"<score/>")
    sidecar = songs_dir / "Study.musicxml"
    try:
        sidecar.symlink_to(score)
    except OSError:
        pytest.skip("File symlinks are unavailable")
    send_file = views_api.send_file

    def send_resolved(path, **kwargs):
        assert path == str(score)
        return send_file(path, **kwargs)

    monkeypatch.setattr(views_api, "send_file", send_resolved)
    response = client.get("/api/change_setting", query_string={
        "setting_name": "download_sheet_music", "value": "Study.mid",
    })

    assert response.status_code == 200
    assert response.data == b"<score/>"
    assert "Study.musicxml" in response.headers["Content-Disposition"]
    response.close()


def test_sheet_music_resolver_rejects_a_file_outside_the_catalog(monkeypatch, tmp_path):
    _client, songs_dir = _client_with_songs_dir(monkeypatch, tmp_path)
    score = tmp_path / "synthetic-score.xml"
    score.write_bytes(b"<score/>")

    assert views_api._resolve_sheet_music(score) is None
