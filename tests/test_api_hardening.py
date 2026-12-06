#!/usr/bin/env python3

from concurrent.futures import ThreadPoolExecutor
import os
import subprocess
import sys
from threading import Event
from types import SimpleNamespace
from unittest.mock import patch
from xml.dom import minidom

import pytest

sys.path.append("./")
sys.path.append("../")

import webinterface.views_api as views_api
from lib.ledsettings import LedSettings
from lib.menulcd import MenuLCD
from webinterface import app_state, webinterface


class _Settings:
    values = {
        "input_port": "default",
        "secondary_input_port": "None",
        "play_port": "None",
        "midi_logging": "0",
        "rtp_autoconnect": "None",
    }

    def get_setting_value(self, name):
        return self.values.get(name)


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(
        app_state, "menu", SimpleNamespace(last_activity=0, is_idle_animation_running=False)
    )
    monkeypatch.setattr(app_state, "state_manager", None)
    monkeypatch.setattr(app_state, "usersettings", _Settings())
    monkeypatch.setattr(app_state, "ledsettings", SimpleNamespace(sequence_number=2))
    monkeypatch.setattr(
        app_state,
        "midiports",
        SimpleNamespace(get_rtp_diagnostics=lambda: {}, get_runtime_diagnostics=lambda: {}),
    )
    monkeypatch.setattr(views_api.mido, "get_input_names", lambda: [])
    monkeypatch.setattr(views_api.mido, "get_output_names", lambda: [])
    monkeypatch.setattr(views_api, "get_rtpmidid_network_diagnostics", lambda _port: {})
    return webinterface.test_client()


@pytest.mark.parametrize(
    "failure",
    [
        FileNotFoundError(2, "No such file or directory: 'aconnect'"),
        subprocess.CalledProcessError(1, ["aconnect", "-i", "-l"]),
        subprocess.TimeoutExpired(["aconnect", "-i", "-l"], 3),
    ],
    ids=["missing", "failing", "stalled"],
)
def test_ports_page_survives_an_unavailable_aconnect(client, failure):
    with patch.object(views_api.subprocess, "check_output", side_effect=failure):
        response = client.get("/api/get_ports")

    assert response.status_code == 200
    body = response.get_json()
    assert isinstance(body, dict) and body


def test_aconnect_call_has_a_timeout():
    with patch.object(views_api.subprocess, "check_output", return_value=b"client 0\n") as run:
        listing = views_api.read_aconnect_listing()

    assert run.call_args.kwargs["timeout"] == 3
    assert listing == str(b"client 0\n")


def test_aconnect_failure_gives_the_same_shape_as_an_empty_listing():
    with patch.object(views_api.subprocess, "check_output", side_effect=FileNotFoundError()):
        assert views_api.read_aconnect_listing() == str(b"")


def test_unknown_sequence_is_a_404_not_a_500(client):
    response = client.get("/api/get_steps_list", query_string={"sequence": "does_not_exist"})

    assert response.status_code == 404
    assert response.get_json() == {"success": False, "error": "Unknown sequence"}


def test_missing_sequence_parameter_is_a_404_not_a_500(client):
    response = client.get("/api/get_steps_list")

    assert response.status_code == 404


def test_known_sequence_still_lists_its_steps(client):
    response = client.get("/api/get_steps_list", query_string={"sequence": "1"})

    assert response.status_code == 200
    body = response.get_json()
    assert "steps_list" in body


@pytest.fixture
def sequence_file(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    config = tmp_path / "config"
    config.mkdir()
    path = config / "sequences.xml"
    path.write_text(
        "<list><sequence_1><settings><control_number>64</control_number><next_step>1</next_step>"
        "<sequence_name>First</sequence_name></settings><step_1><color>RGB</color><Red>1</Red><Green>2</Green>"
        "<Blue>3</Blue><light_mode>Normal</light_mode></step_1></sequence_1>"
        "<sequence_2><settings><sequence_name>Second</sequence_name></settings></sequence_2></list>",
        encoding="utf-8",
    )
    return path


def _edit_sequence(client, setting, sequence, second_value=None):
    query = {"setting_name": setting, "value": sequence}
    if second_value is not None:
        query["second_value"] = second_value
    return client.get("/api/change_setting", query_string=query)


@pytest.mark.parametrize("empty_tag", ["<sequence_name/>", ""])
@pytest.mark.parametrize("sequence_index", [0, 1])
def test_legacy_sequence_names_keep_their_indices(client, sequence_file, empty_tag, sequence_index):
    names = ["First", "Second"]
    document = sequence_file.read_text(encoding="utf-8")
    sequence_file.write_text(
        document.replace(f"<sequence_name>{names[sequence_index]}</sequence_name>", empty_tag),
        encoding="utf-8",
    )
    names[sequence_index] = ""

    response = client.get("/api/get_sequences")

    assert response.status_code == 200
    assert response.get_json() == {"sequences_list": names, "sequence_number": 2}


def test_sequence_name_can_be_emptied_and_filled_again(client, sequence_file):
    response = _edit_sequence(client, "change_sequence_name", "1", "")
    assert response.get_json() == {"success": True, "reload_sequence": True}
    assert client.get("/api/get_sequences").get_json()["sequences_list"] == ["", "Second"]

    response = _edit_sequence(client, "change_sequence_name", "1", "Étage & <pédale>")
    assert response.get_json() == {"success": True, "reload_sequence": True}
    assert client.get("/api/get_sequences").get_json()["sequences_list"] == ["Étage & <pédale>", "Second"]


@pytest.mark.parametrize(
    "setting, sequence, second_value",
    [
        ("change_sequence_name", "0", "New"),
        ("change_sequence_name", "01", "New"),
        ("change_sequence_name", "sequence_1", "New"),
        ("change_sequence_name", "1", None),
        ("change_sequence_name", "1", "bad\x00name"),
        ("remove_sequence", "9", None),
        ("add_step", "9", None),
        ("remove_step", "1", "-1"),
        ("remove_step", "1", "1"),
        ("save_led_settings_to_step", "1", "1"),
    ],
)
def test_invalid_sequence_edits_keep_the_existing_file(client, sequence_file, setting, sequence, second_value):
    original = sequence_file.read_bytes()

    response = _edit_sequence(client, setting, sequence, second_value)

    assert response.status_code == 400
    assert response.get_json()["success"] is False
    assert sequence_file.read_bytes() == original


@pytest.mark.parametrize("original", [
    b"<list><sequence_1>",
    b'<?xml version="1.0" encoding="bad-encoding"?><list/>',
])
def test_malformed_sequence_xml_returns_existing_json_shapes(client, sequence_file, original):
    sequence_file.write_bytes(original)

    response = client.get("/api/get_sequences")
    assert response.get_json() == {"sequences_list": [], "sequence_number": 2}

    response = client.get("/api/get_steps_list", query_string={"sequence": "1"})
    assert response.status_code == 500
    assert response.get_json()["success"] is False

    response = _edit_sequence(client, "change_sequence_name", "1", "New")
    assert response.status_code == 500
    assert response.get_json()["success"] is False
    assert sequence_file.read_bytes() == original


def test_failed_sequence_replacement_leaves_original_file(client, sequence_file, monkeypatch):
    original = sequence_file.read_bytes()

    def fail_replace(_source, _destination):
        raise OSError("replacement failed")

    monkeypatch.setattr(os, "replace", fail_replace)

    response = _edit_sequence(client, "change_sequence_name", "1", "New")

    assert response.status_code == 500
    assert response.get_json()["success"] is False
    assert sequence_file.read_bytes() == original
    assert list(sequence_file.parent.iterdir()) == [sequence_file]


def test_concurrent_sequence_edits_preserve_both_changes(client, sequence_file, monkeypatch):
    replacing = Event()
    release_replace = Event()
    second_started = Event()
    replace = os.replace

    def pause_first_replace(source, destination):
        if not replacing.is_set():
            replacing.set()
            assert release_replace.wait(5)
        replace(source, destination)

    def rename(sequence, name, started=None):
        worker_client = webinterface.test_client()
        if started is not None:
            started.set()
        return _edit_sequence(worker_client, "change_sequence_name", sequence, name).status_code

    monkeypatch.setattr(os, "replace", pause_first_replace)
    original = sequence_file.read_bytes()
    with ThreadPoolExecutor(max_workers=2) as workers:
        first = workers.submit(rename, "1", "Left")
        try:
            assert replacing.wait(2)
            assert sequence_file.read_bytes() == original
            second = workers.submit(rename, "2", "Right", second_started)
            assert second_started.wait(2)
            with pytest.raises(TimeoutError):
                second.result(timeout=0.25)
        finally:
            release_replace.set()
        assert first.result(timeout=5) == second.result(timeout=5) == 200

    assert client.get("/api/get_sequences").get_json()["sequences_list"] == ["Left", "Right"]


def test_lcd_sequences_keep_blank_names_before_the_update_command(sequence_file):
    document = sequence_file.read_text(encoding="utf-8")
    sequence_file.write_text(document.replace(">First<", "><"), encoding="utf-8")
    menu = object.__new__(MenuLCD)
    menu.DOMTree = minidom.parseString("<menu><LED_Strip_Settings><Sequences/></LED_Strip_Settings></menu>")

    assert menu.update_sequence_list() is True
    assert [item.getAttribute("text") for item in menu.DOMTree.getElementsByTagName("Sequences")] == [
        "", "Second", "Update",
    ]


def test_lcd_selects_a_sequence_named_update_by_position(sequence_file):
    document = sequence_file.read_text(encoding="utf-8")
    sequence_file.write_text(document.replace(">First<", ">Update<"), encoding="utf-8")
    menu = object.__new__(MenuLCD)
    menu.DOMTree = minidom.parseString("<menu><LED_Strip_Settings><Sequences/></LED_Strip_Settings></menu>")
    menu.update_sequence_list()
    menu.ledsettings = object.__new__(LedSettings)
    menu.current_location = "Sequences"
    menu.current_choice = "Update"
    menu.pointer_position = 0
    menu.text_color = "White"
    menu.background_color = "Black"

    menu.enter_menu()

    assert menu.ledsettings.sequence_number == "1"
    assert menu.ledsettings.step_number == 1


def test_unknown_sequence_step_does_not_change_active_selection(client, sequence_file, monkeypatch):
    settings = object.__new__(LedSettings)
    settings.sequence_number = "2"
    settings.step_number = 1
    settings.incoming_setting_change = False
    monkeypatch.setattr(app_state, "ledsettings", settings)

    response = client.get("/api/set_step_properties", query_string={"sequence": "0", "step": "1"})

    assert response.status_code == 404
    assert response.get_json() == {"success": False, "error": "Unknown step"}
    assert settings.sequence_number == "2"
    assert settings.step_number == 1
    assert settings.incoming_setting_change is False


def test_unknown_sequence_does_not_disable_current_sequence(client, sequence_file, monkeypatch):
    settings = object.__new__(LedSettings)
    settings.sequence_active = True
    settings.sequence_number = "1"
    settings.step_number = 1
    settings.incoming_setting_change = False
    monkeypatch.setattr(app_state, "ledsettings", settings)

    response = client.get("/api/change_setting", query_string={
        "setting_name": "set_sequence", "value": "9", "disable_sequence": "true",
    })

    assert response.status_code == 404
    assert response.get_json() == {"success": False, "error": "Unknown sequence"}
    assert settings.sequence_active is True
    assert settings.sequence_number == "1"
    assert settings.step_number == 1
    assert settings.incoming_setting_change is False


def test_direct_step_reports_unreadable_sequence_file(client, sequence_file, monkeypatch):
    sequence_file.write_text("<list><sequence_1>", encoding="utf-8")
    monkeypatch.setattr(app_state, "ledsettings", object.__new__(LedSettings))

    response = client.get("/api/set_step_properties", query_string={"sequence": "0", "step": "0"})

    assert response.status_code == 500
    assert response.get_json() == {"success": False, "error": "Unable to read sequence file"}
