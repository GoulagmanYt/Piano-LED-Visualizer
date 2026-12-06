from webinterface import webinterface, app_state
from flask import render_template, send_file, request, jsonify
from lib.functions import (
    get_last_logs,
    find_between,
    fastColorWipe,
    clamp,
    validate_schedule_overlaps,
    stop_midi_playback,
)
from lib.led_animations import get_registry
from lib import sequence_store
from lib.midiport_resolver import (
    filter_valid_input_ports,
    filter_valid_output_ports,
    is_fake_rtp_port,
    is_port_disabled,
)
from lib.rtpmidi_diagnostics import (
    get_rtpmidid_network_diagnostics,
    get_rtpmidi_peers,
    connect_rtpmidi_peer,
    disconnect_rtpmidi_peer,
    reconcile_rtpmidi_autoconnect,
)
import lib.colormaps as cmap
import psutil
import threading
import webcolors as wc
import mido
import xml.etree.ElementTree as ET
import glob
import shutil
from io import BytesIO
from pathlib import Path
from subprocess import call
import subprocess
import datetime
import os
import math
from zipfile import ZipFile
from uuid import uuid4
import json
import ast
import re
from lib.rpi_drivers import GPIO
from lib.log_setup import logger
from lib.led_power import POWER_DEFAULTS, estimate_led_power, parse_power_setting
from lib.song_listing import list_songs_page
from lib.activation_guard import MutationBlockedError
from lib.song_rename import (
    capture_song_binding, catalog_lock, move_file_noreplace, rename_song,
    require_catalog_writable, validate_song_binding,
)
from flask import abort
from lib.song_file_security import (
    SongFileError,
    bundle_member_paths,
    is_bundle_main,
    resolve_song_path,
    validate_song_filename,
)

SENSECOVER = 12
GPIO.setmode(GPIO.BCM)
GPIO.setup(SENSECOVER, GPIO.IN, GPIO.PUD_UP)

pid = psutil.Process(os.getpid())
SONGS_DIR = Path("Songs")
SHEET_MUSIC_EXTENSIONS = (".musicxml", ".xml", ".mxl", ".abc")


@webinterface.route('/api/get_led_power', methods=['GET'])
def get_led_power():
    try:
        strip = app_state.ledstrip.strip
        pixels = strip.getPixels()
        if len(pixels) != strip.numPixels():
            raise ValueError('Incomplete pixel snapshot')
        settings = {name: app_state.usersettings.get_setting_value(name) for name in POWER_DEFAULTS}
        data = estimate_led_power(pixels, strip.getBrightness(), settings)
    except (AttributeError, IndexError, TypeError, ValueError, OverflowError, RuntimeError, OSError):
        data = {'available': False}
    response = jsonify(data)
    response.headers['Cache-Control'] = 'no-store'
    return response


@webinterface.route('/api/health', methods=['GET'])
def api_health():
    """Minimal endpoint used by the external updater after a service restart."""
    return jsonify(success=True, service="piano-led-visualizer", pid=os.getpid())


@webinterface.route('/api/update_status', methods=['GET'])
def api_update_status():
    platform = app_state.platform
    if platform is None or not hasattr(platform, "get_update_status"):
        return jsonify(state="unsupported", message="Updates are unavailable")
    return jsonify(platform.get_update_status())


def _song_error(error, status_code=None, **extra):
    status = status_code or getattr(error, "status_code", 400)
    payload = {"success": False, "error": str(error)}
    payload.update(extra)
    return jsonify(payload), status


def _delete_song_cache_if_exists(song_name):
    name = validate_song_filename(song_name, allowed_extensions={"mid"})
    cache_dir = Path(SONGS_DIR) / "cache"
    try:
        if not cache_dir.is_symlink():
            (cache_dir / f"{name}.p").unlink(missing_ok=True)
    except OSError as error:
        logger.warning("Could not remove the cache for %s: %s", name, error)


def _sidecar_paths(song_path):
    for extension in SHEET_MUSIC_EXTENSIONS:
        yield song_path.with_suffix(extension)


def _resolve_sheet_music(path):
    try:
        resolved = path.resolve(strict=True)
        resolved.relative_to(Path(SONGS_DIR).resolve())
        if resolved.is_file():
            return resolved
    except (OSError, RuntimeError, ValueError):
        pass
    return None


def _stage_song_removal(paths):
    staged = []
    try:
        for path in paths:
            target = path.with_name(f".song-delete-{uuid4().hex}")
            move_file_noreplace(path, target)
            staged.append((path, target))
    except OSError:
        for path, target in reversed(staged):
            try:
                move_file_noreplace(target, path)
            except OSError as error:
                logger.error("Could not restore %s from %s: %s", path, target, error)
        raise
    return [target for _, target in staged]


def _migrate_legacy_colon_song_files(base_dir=SONGS_DIR, profiles=None):
    """Normalize legacy names under the same journal used by explicit renames."""
    base_path = Path(base_dir)
    with catalog_lock:
        require_catalog_writable(base_path)
        if not base_path.is_dir():
            return
        entries = sorted(base_path.iterdir(), key=lambda entry: entry.name)
        mains = [entry for entry in entries
                 if entry.suffix.lower() == ".mid" and ":" in entry.name and entry.stem.endswith("_main")]
        prefixes = tuple(main.stem.removesuffix("_main") + "_" for main in mains)
        candidates = [
            *((main, True) for main in mains),
            *((entry, False) for entry in entries if not entry.name.startswith(prefixes)),
        ]
    for entry, grouped in candidates:
        if (":" not in entry.name or entry.suffix.lower() not in (".mid", *SHEET_MUSIC_EXTENSIONS)
                or not entry.is_file()):
            continue
        clean_name = entry.name.replace(":", "-")
        try:
            rename_song(entry.name, clean_name, base_path, profiles, grouped=grouped, legacy=True)
        except SongFileError as error:
            if error.status_code != 409:
                raise
            logger.warning("Legacy song name retained: %s", error)


def _assert_catalog_idle(renames):
    learning = app_state.learning
    scheduler = app_state.playback_scheduler or getattr(app_state.saving, "playback_scheduler", None)
    for owner in (learning, scheduler):
        active_song = getattr(owner, "catalog_song", None)
        if callable(active_song) and active_song() in renames:
            raise SongFileError("Stop playback or learning before changing this song", status_code=409)


def _rebind_catalog_song(renames):
    rebind = getattr(app_state.learning, "rebind_catalog_song", None)
    if callable(rebind):
        rebind(renames, SONGS_DIR)


LEARNING_SETTING_ACTIONS = {
    "change_practice",
    "change_tempo",
    "change_hands",
    "change_mute_hand",
    "learning_start_point",
    "learning_end_point",
    "set_current_time_as_start_point",
    "set_current_time_as_end_point",
    "change_handL_color",
    "change_handR_color",
    "change_wrong_notes",
    "change_future_notes",
    "change_learning_loop",
    "number_of_mistakes",
    "change_left_led_active",
    "change_right_led_active",
}


def _change_loaded_learning_setting(setting_name, value, restart_requests):
    learning = app_state.learning
    learning_song = getattr(learning, "current_song_name", None)
    learning_binding = getattr(learning, "song_binding", None)
    learning_profile = app_state.current_profile_id
    profiles = app_state.profile_manager
    if learning_binding is not None:
        validate_song_binding(learning_binding.path, learning_binding)
    elif learning_song:
        require_catalog_writable(SONGS_DIR)

    def save_profile_settings(**settings):
        if learning_profile and learning_song and profiles is not None:
            for key, value in settings.items():
                profiles.update_learning_setting(int(learning_profile), learning_song, key, value,
                                                 song_binding=learning_binding)

    if setting_name == "change_practice":
        learning.practice = clamp(int(value), 0, len(learning.practiceList) - 1)
        save_profile_settings(practice=learning.practice)
        return jsonify(success=True)

    if setting_name == "change_tempo":
        value = int(value)
        learning.set_tempo = value
        learning.set_tempo = clamp(learning.set_tempo, 10, 200)
        save_profile_settings(tempo=learning.set_tempo)

        return jsonify(success=True)

    if setting_name == "change_hands":
        value = int(value)
        learning.hands = value
        learning.hands = clamp(learning.hands, 0, len(learning.handsList) - 1)
        save_profile_settings(hands=learning.hands)

        return jsonify(success=True)

    if setting_name == "change_mute_hand":
        value = int(value)
        learning.mute_hand = value
        learning.mute_hand = clamp(learning.mute_hand, 0,
                                                len(learning.mute_handList) - 1)
        save_profile_settings(mute_hands=learning.mute_hand)
        return jsonify(success=True)

    if setting_name == "learning_start_point":
        value = int(value)
        learning.start_point = value
        learning.start_point = clamp(learning.start_point, 0,
                                                  learning.end_point - 1)
        save_profile_settings(start=learning.start_point,
                              end=learning.end_point)
        restart_requests.append((learning, learning_binding))

        return jsonify(success=True)

    if setting_name == "learning_end_point":
        value = int(value)
        learning.end_point = value
        learning.end_point = clamp(learning.end_point, learning.start_point + 1,
                                                100)
        save_profile_settings(start=learning.start_point,
                              end=learning.end_point)
        restart_requests.append((learning, learning_binding))

        return jsonify(success=True)

    if setting_name == "set_current_time_as_start_point":
        if not learning.song_tracks:
            return jsonify(success=False, error="No song loaded")
        learning.start_point = round(
            float(learning.current_idx * 100 / float(len(learning.song_tracks))), 3)
        learning.start_point = clamp(learning.start_point, 0,
                                                  learning.end_point - 1)
        save_profile_settings(start=learning.start_point,
                              end=learning.end_point)
        restart_requests.append((learning, learning_binding))

        return jsonify(success=True, reload_learning_settings=True)

    if setting_name == "set_current_time_as_end_point":
        if not learning.song_tracks:
            return jsonify(success=False, error="No song loaded")
        learning.end_point = round(
            float(learning.current_idx * 100 / float(len(learning.song_tracks))), 3)
        learning.end_point = clamp(learning.end_point, learning.start_point + 1,
                                                100)
        save_profile_settings(start=learning.start_point,
                              end=learning.end_point)
        restart_requests.append((learning, learning_binding))

        return jsonify(success=True, reload_learning_settings=True)

    if setting_name == "change_handL_color":
        value = int(value)
        if learning.is_led_activeL == 1:
            learning.hand_colorL += value
            learning.hand_colorL = clamp(learning.hand_colorL, 0,
                                                    len(learning.hand_colorList) - 1)
            save_profile_settings(lh_color=learning.hand_colorL)

        return jsonify(success=True, reload_learning_settings=True)

    if setting_name == "change_handR_color":
        value = int(value)
        if learning.is_led_activeR == 1:
            learning.hand_colorR += value
            learning.hand_colorR = clamp(learning.hand_colorR, 0,
                                                    len(learning.hand_colorList) - 1)
            save_profile_settings(rh_color=learning.hand_colorR)

        return jsonify(success=True, reload_learning_settings=True)

    if setting_name == "change_wrong_notes":
        value = int(value)
        learning.show_wrong_notes = value
        save_profile_settings(wrong_notes=learning.show_wrong_notes)

    if setting_name == "change_future_notes":
        value = int(value)
        learning.show_future_notes = value
        save_profile_settings(future_notes=learning.show_future_notes)

    if setting_name == "change_learning_loop":
        value = int(value == 'true')
        learning.is_loop_active = value
        save_profile_settings(loop=learning.is_loop_active)
        return jsonify(success=True)

    if setting_name == "number_of_mistakes":
        value = int(value)
        learning.number_of_mistakes = value
        save_profile_settings(mistakes=learning.number_of_mistakes)
        return jsonify(success=True)

    if setting_name == "change_left_led_active":
        value = int(value == 'true')
        learning.is_led_activeL = value
        if value == 0:
            learning.prev_hand_colorL = learning.hand_colorL
            learning.hand_colorL = 8
        else:
            learning.hand_colorL = learning.prev_hand_colorL
        save_profile_settings(lh_active=learning.is_led_activeL,
                              prev_lh_color=learning.prev_hand_colorL,
                              lh_color=learning.hand_colorL)
        return jsonify(success=True, reload_learning_settings=True)

    if setting_name == "change_right_led_active":
        value = int(value == 'true')
        learning.is_led_activeR = value
        if value == 0:
            learning.prev_hand_colorR = learning.hand_colorR
            learning.hand_colorR = 8
        else:
            learning.hand_colorR = learning.prev_hand_colorR
        save_profile_settings(rh_active=learning.is_led_activeR,
                              prev_rh_color=learning.prev_hand_colorR,
                              rh_color=learning.hand_colorR)
        return jsonify(success=True, reload_learning_settings=True)
    return jsonify(success=True)


@webinterface.route('/api/start_animation', methods=['GET'])
def start_animation():
    choice = request.args.get('name')
    param = request.args.get('param')  # For Chords and Colormap
    
    # Handle stop command
    if choice == "stop":
        app_state.menu.is_animation_running = False
        app_state.menu.is_idle_animation_running = False
        # Clear running animation name
        if hasattr(app_state.menu, 'current_animation_name'):
            app_state.menu.current_animation_name = None
        return jsonify(success=True)
    
    # Use registry to start animation (always uses global speed)
    registry = get_registry()
    anim_info = registry.get_by_web_id(choice)
    
    if anim_info is None:
        return jsonify(success=False, error="Animation not found")
    
    # Convert param to appropriate type if needed
    processed_param = param
    if param is not None and anim_info.requires_param:
        if anim_info.name == "Chords":
            # Chords expects integer scale index
            try:
                processed_param = int(param)
            except (ValueError, TypeError):
                return jsonify(success=False, error="Invalid chord parameter")
        # colormap_animation expects string, so keep as-is
    
    # Store current animation name for restart on speed change (use web_id for tracking)
    app_state.menu.current_animation_name = choice
    app_state.menu.current_animation_param = processed_param if anim_info.requires_param else None
    
    # Start animation using registry (uses global speed automatically)
    # Use anim_info.name (internal name) not web_id
    success = registry.start_animation(
        name=anim_info.name,
        ledstrip=app_state.ledstrip,
        ledsettings=app_state.ledsettings,
        menu=app_state.menu,
        param=processed_param,
        usersettings=app_state.usersettings,
        is_idle=False
    )
    
    return jsonify(success=success)


@webinterface.route('/api/change_animation_speed', methods=['GET'])
def change_animation_speed():
    speed_value = request.args.get('speed_value')
    if not speed_value:
        return jsonify(success=False, error="Speed value is required")

    app_state.usersettings.change_setting_value("led_animation_speed", speed_value)
    app_state.ledsettings.led_animation_speed = speed_value  # Update live setting

    # Restart current animation if one is running
    if (app_state.menu.is_animation_running or app_state.menu.is_idle_animation_running) and hasattr(app_state.menu, 'current_animation_name') and app_state.menu.current_animation_name:
        registry = get_registry()
        anim_info = registry.get_by_web_id(app_state.menu.current_animation_name)
        if anim_info:
            # Stop current animation
            app_state.menu.is_animation_running = False
            app_state.menu.is_idle_animation_running = False
            import time
            time.sleep(0.2)  # Give time for thread to stop

            # Restart with new speed
            is_idle = getattr(app_state.menu, 'was_idle_animation', False)
            registry.start_animation(
                name=anim_info.name,
                ledstrip=app_state.ledstrip,
                ledsettings=app_state.ledsettings,
                menu=app_state.menu,
                param=getattr(app_state.menu, 'current_animation_param', None),
                usersettings=app_state.usersettings,
                is_idle=is_idle
            )
            return jsonify(success=True, message="Animation speed changed and animation restarted.")
    return jsonify(success=True, message="Animation speed changed.")


@webinterface.route('/api/get_homepage_data')
def get_homepage_data():
    global pid

    try:
        temp = find_between(str(psutil.sensors_temperatures()["cpu_thermal"]), "current=", ",")
    except:
        temp = 0

    temp = round(float(temp), 1)

    upload = psutil.net_io_counters().bytes_sent
    download = psutil.net_io_counters().bytes_recv

    card_space = psutil.disk_usage('/')

    cover_opened = GPIO.input(SENSECOVER)

    # Get system state
    system_state = app_state.state_manager.current_state.value.upper() if app_state.state_manager else 'UNKNOWN'
    
    # Only provide FPS data when in ACTIVE_USE state
    led_fps = round(app_state.ledstrip.current_fps, 2) if system_state == 'ACTIVE_USE' else None

    homepage_data = {
        'cpu_usage': psutil.cpu_percent(interval=0.1),
        'cpu_count': psutil.cpu_count(),
        'cpu_pid': pid.cpu_percent(),
        'cpu_freq': psutil.cpu_freq().current,
        'memory_usage_percent': psutil.virtual_memory()[2],
        'memory_usage_total': psutil.virtual_memory()[0],
        'memory_usage_used': psutil.virtual_memory()[3],
        'memory_pid': pid.memory_full_info().rss,
        'cpu_temp': temp,
        'upload': upload,
        'download': download,
        'card_space_used': card_space.used,
        'card_space_total': card_space.total,
        'card_space_percent': card_space.percent,
        'cover_state': 'Opened' if cover_opened else 'Closed',
        'led_fps': led_fps,
        'system_state': system_state,
        'screen_on': app_state.menu.screen_on,
        'display_type': app_state.menu.args.display if app_state.menu and app_state.menu.args and app_state.menu.args.display else app_state.usersettings.get_setting_value("display_type") or '1in44',
        'led_pin': app_state.usersettings.get_setting_value("led_pin") or '18',
        'timezone': app_state.platform.get_current_timezone() if hasattr(app_state.platform, 'get_current_timezone') else 'UTC',
    }
    return jsonify(homepage_data)


@webinterface.route('/api/get_timezones', methods=['GET'])
def get_timezones():
    """Get list of available timezones."""
    try:
        if hasattr(app_state.platform, 'get_available_timezones'):
            timezones = app_state.platform.get_available_timezones()
            return jsonify(success=True, timezones=timezones)
        else:
            # Return common timezones as fallback
            common_timezones = [
                "UTC",
                "America/New_York",
                "America/Chicago",
                "America/Denver",
                "America/Los_Angeles",
                "Europe/London",
                "Europe/Paris",
                "Europe/Berlin",
                "Asia/Tokyo",
                "Asia/Shanghai",
                "Australia/Sydney"
            ]
            return jsonify(success=True, timezones=common_timezones)
    except Exception as e:
        logger.warning(f"Error getting timezones: {e}")
        return jsonify(success=False, error=str(e))


_SEQUENCE_SETTING_FIELDS = {
    "change_sequence_name": "sequence_name",
    "change_step_value": "next_step",
    "change_step_activation_method": "control_number",
}
_SEQUENCE_FILE_SETTINGS = _SEQUENCE_SETTING_FIELDS.keys() | {
    "add_sequence", "remove_sequence", "add_step", "remove_step", "save_led_settings_to_step",
}


@webinterface.route('/api/change_setting', methods=['GET'])
def change_setting():
    setting_name = request.args.get('setting_name')
    value = request.args.get('value')
    second_value = request.args.get('second_value')
    disable_sequence = request.args.get('disable_sequence')

    reload_sequence = True
    if second_value == "no_reload":
        reload_sequence = False

    if setting_name in _SEQUENCE_FILE_SETTINGS:
        return _change_sequence_file(setting_name, value, second_value, reload_sequence, disable_sequence)
    if setting_name == "set_sequence":
        return _select_sequence(value, reload_sequence)

    if disable_sequence == "true":
        #menu = app_state.ledsettings.menu
        #ledstrip = app_state.ledsettings.ledstrip
        #app_state.ledsettings.__init__(app_state.usersettings)
        #app_state.ledsettings.menu = menu
        #app_state.ledsettings.add_instance(menu, ledstrip)
        #app_state.ledsettings.ledstrip = ledstrip
        app_state.ledsettings.sequence_active = False

    if setting_name == "clean_ledstrip":
        fastColorWipe(app_state.ledstrip.strip, True, app_state.ledsettings)

    if setting_name == "led_color":
        rgb = wc.hex_to_rgb("#" + value)

        app_state.ledsettings.color_mode = "Single"

        app_state.ledsettings.red = rgb[0]
        app_state.ledsettings.green = rgb[1]
        app_state.ledsettings.blue = rgb[2]

        app_state.usersettings.change_setting_value("color_mode", app_state.ledsettings.color_mode)
        app_state.usersettings.change_setting_value("red", rgb[0])
        app_state.usersettings.change_setting_value("green", rgb[1])
        app_state.usersettings.change_setting_value("blue", rgb[2])
        app_state.ledsettings.incoming_setting_change = True
        return jsonify(success=True, reload_sequence=reload_sequence)

    if setting_name == "light_mode":
        app_state.ledsettings.mode = value
        app_state.usersettings.change_setting_value("mode", value)

    if setting_name == "fading_speed":
        if not int(value):
            value = 1000
        app_state.ledsettings.fadingspeed = int(value)
        app_state.usersettings.change_setting_value("fadingspeed", app_state.ledsettings.fadingspeed)
    
    if setting_name == "velocity_speed":
        if not int(value):
            value = 1000
        app_state.ledsettings.velocity_speed = int(value)
        app_state.usersettings.change_setting_value("velocity_speed", app_state.ledsettings.velocity_speed)
    
    if setting_name == "pedal_speed":
        if not int(value):
            value = 1000
        app_state.ledsettings.pedal_speed = int(value)
        app_state.usersettings.change_setting_value("pedal_speed", app_state.ledsettings.pedal_speed)

    if setting_name == "pulse_animation_speed":
        if not int(value):
            value = 1000
        app_state.ledsettings.pulse_animation_speed = int(value)
        app_state.usersettings.change_setting_value("pulse_animation_speed", app_state.ledsettings.pulse_animation_speed)

    if setting_name == "pulse_animation_distance":
        if not int(value):
            value = 10
        app_state.ledsettings.pulse_animation_distance = int(value)
        app_state.usersettings.change_setting_value("pulse_animation_distance", app_state.ledsettings.pulse_animation_distance)

    if setting_name == "pulse_flicker_strength":
        if not int(value):
            value = 5
        app_state.ledsettings.pulse_flicker_strength = int(value)
        app_state.usersettings.change_setting_value("pulse_flicker_strength", app_state.ledsettings.pulse_flicker_strength)

    if setting_name == "pulse_flicker_speed":
        # Value is already in radians/sec from JavaScript conversion
        try:
            float_value = float(value)
            if float_value <= 0:
                float_value = 30.0  # Default: ~4.77 Hz in radians/sec
        except (ValueError, TypeError):
            float_value = 30.0  # Default: ~4.77 Hz in radians/sec
        app_state.ledsettings.pulse_flicker_speed = float_value
        app_state.usersettings.change_setting_value("pulse_flicker_speed", app_state.ledsettings.pulse_flicker_speed)

    if setting_name == "brightness":
        app_state.usersettings.change_setting_value("brightness_percent", int(value))
        app_state.ledstrip.change_brightness(int(value), True)

    if setting_name == "led_animation_brightness_percent":
        app_state.usersettings.change_setting_value("led_animation_brightness_percent", int(value))
        app_state.ledsettings.led_animation_brightness_percent = int(value)

    if setting_name == "backlight_brightness":
        app_state.ledsettings.backlight_brightness_percent = int(value)
        app_state.ledsettings.backlight_brightness = 255 * app_state.ledsettings.backlight_brightness_percent / 100
        app_state.usersettings.change_setting_value("backlight_brightness",
                                                       int(app_state.ledsettings.backlight_brightness))
        app_state.usersettings.change_setting_value("backlight_brightness_percent",
                                                       app_state.ledsettings.backlight_brightness_percent)
        fastColorWipe(app_state.ledstrip.strip, True, app_state.ledsettings)

    if setting_name == "disable_backlight_on_idle":
        value = int(value == 'true')
        app_state.ledsettings.disable_backlight_on_idle = int(value)
        app_state.usersettings.change_setting_value("disable_backlight_on_idle", app_state.ledsettings.disable_backlight_on_idle)

    if setting_name == "disable_logs":
        value = int(value == 'true')
        app_state.usersettings.change_setting_value("disable_logs", value)
        from lib.log_setup import apply_log_setting
        apply_log_setting(value)

    if setting_name == "backlight_color":
        rgb = wc.hex_to_rgb("#" + value)

        app_state.ledsettings.backlight_red = rgb[0]
        app_state.ledsettings.backlight_green = rgb[1]
        app_state.ledsettings.backlight_blue = rgb[2]

        app_state.usersettings.change_setting_value("backlight_red", rgb[0])
        app_state.usersettings.change_setting_value("backlight_green", rgb[1])
        app_state.usersettings.change_setting_value("backlight_blue", rgb[2])

        fastColorWipe(app_state.ledstrip.strip, True, app_state.ledsettings)

    if setting_name == "sides_color":
        rgb = wc.hex_to_rgb("#" + value)

        app_state.ledsettings.adjacent_red = rgb[0]
        app_state.ledsettings.adjacent_green = rgb[1]
        app_state.ledsettings.adjacent_blue = rgb[2]

        app_state.usersettings.change_setting_value("adjacent_red", rgb[0])
        app_state.usersettings.change_setting_value("adjacent_green", rgb[1])
        app_state.usersettings.change_setting_value("adjacent_blue", rgb[2])

    if setting_name == "sides_color_mode":
        app_state.ledsettings.adjacent_mode = value
        app_state.usersettings.change_setting_value("adjacent_mode", value)

    if setting_name == "input_port":
        app_state.usersettings.change_setting_value("input_port", value)
        app_state.midiports.change_port("inport", value, async_notice=True)

    if setting_name == "secondary_input_port":
        app_state.usersettings.change_setting_value("secondary_input_port", value)

    if setting_name == "play_port":
        app_state.usersettings.change_setting_value("play_port", value)
        app_state.midiports.change_port("playport", value, async_notice=True)

    if setting_name == "skipped_notes":
        app_state.usersettings.change_setting_value("skipped_notes", value)
        app_state.ledsettings.skipped_notes = value

    if setting_name == "add_note_offset":
        app_state.ledsettings.add_note_offset()
        return jsonify(success=True, reload=True)

    if setting_name == "append_note_offset":
        app_state.ledsettings.append_note_offset()
        return jsonify(success=True, reload=True)

    if setting_name == "remove_note_offset":
        app_state.ledsettings.del_note_offset(int(value) + 1)
        return jsonify(success=True, reload=True)

    if setting_name == "note_offsets":
        app_state.usersettings.change_setting_value("note_offsets", value)

    if setting_name == "update_note_offset":
        app_state.ledsettings.update_note_offset(int(value) + 1, second_value)
        return jsonify(success=True, reload=True)

    if setting_name == "led_count":
        app_state.usersettings.change_setting_value("led_count", int(value))
        app_state.ledstrip.change_led_count(int(value), True)

    if setting_name == "leds_per_meter":
        app_state.usersettings.change_setting_value("leds_per_meter", int(value))
        app_state.ledstrip.leds_per_meter = int(value)

    if setting_name == "shift":
        app_state.usersettings.change_setting_value("shift", int(value))
        app_state.ledstrip.change_shift(int(value), True)

    if setting_name == "reverse":
        app_state.usersettings.change_setting_value("reverse", int(value))
        app_state.ledstrip.change_reverse(int(value), True)

    if setting_name == "color_mode":
        reload_sequence = True
        if second_value == "no_reload":
            reload_sequence = False

        app_state.ledsettings.color_mode = value
        app_state.usersettings.change_setting_value("color_mode", app_state.ledsettings.color_mode)
        return jsonify(success=True, reload_sequence=reload_sequence)

    if setting_name == "add_multicolor":
        app_state.ledsettings.addcolor()
        return jsonify(success=True, reload=True)

    if setting_name == "add_multicolor_and_set_value":
        settings = json.loads(value)

        app_state.ledsettings.multicolor.clear()
        app_state.ledsettings.multicolor_range.clear()

        for key, value in settings.items():
            rgb = wc.hex_to_rgb("#" + value["color"])

            app_state.ledsettings.multicolor.append([int(rgb[0]), int(rgb[1]), int(rgb[2])])
            app_state.ledsettings.multicolor_range.append([int(value["range"][0]), int(value["range"][1])])

        app_state.usersettings.change_setting_value("multicolor", app_state.ledsettings.multicolor)
        app_state.usersettings.change_setting_value("multicolor_range",
                                                       app_state.ledsettings.multicolor_range)

        cmap.update_multicolor(app_state.ledsettings.multicolor_range, app_state.ledsettings.multicolor)

        return jsonify(success=True)

    if setting_name == "remove_multicolor":
        app_state.ledsettings.deletecolor(int(value) + 1)
        cmap.update_multicolor(app_state.ledsettings.multicolor_range, app_state.ledsettings.multicolor)
        return jsonify(success=True, reload=True)

    if setting_name == "multicolor":
        rgb = wc.hex_to_rgb("#" + value)
        app_state.ledsettings.multicolor[int(second_value)][0] = rgb[0]
        app_state.ledsettings.multicolor[int(second_value)][1] = rgb[1]
        app_state.ledsettings.multicolor[int(second_value)][2] = rgb[2]

        app_state.usersettings.change_setting_value("multicolor", app_state.ledsettings.multicolor)

        cmap.update_multicolor(app_state.ledsettings.multicolor_range, app_state.ledsettings.multicolor)

        return jsonify(success=True, reload_sequence=reload_sequence)

    if setting_name == "multicolor_range_left":
        app_state.ledsettings.multicolor_range[int(second_value)][0] = int(value)
        app_state.usersettings.change_setting_value("multicolor_range", app_state.ledsettings.multicolor_range)

        cmap.update_multicolor(app_state.ledsettings.multicolor_range, app_state.ledsettings.multicolor)

        return jsonify(success=True, reload_sequence=reload_sequence)

    if setting_name == "multicolor_range_right":
        app_state.ledsettings.multicolor_range[int(second_value)][1] = int(value)
        app_state.usersettings.change_setting_value("multicolor_range", app_state.ledsettings.multicolor_range)

        cmap.update_multicolor(app_state.ledsettings.multicolor_range, app_state.ledsettings.multicolor)

        return jsonify(success=True, reload_sequence=reload_sequence)

    if setting_name == "remove_all_multicolors":
        app_state.ledsettings.multicolor.clear()
        app_state.ledsettings.multicolor_range.clear()

        app_state.usersettings.change_setting_value("multicolor", app_state.ledsettings.multicolor)
        app_state.usersettings.change_setting_value("multicolor_range", app_state.ledsettings.multicolor_range)
        return jsonify(success=True)

    if setting_name == "rainbow_offset":
        app_state.ledsettings.rainbow_offset = int(value)
        app_state.usersettings.change_setting_value("rainbow_offset",
                                                       int(app_state.ledsettings.rainbow_offset))
        return jsonify(success=True, reload_sequence=reload_sequence)

    if setting_name == "rainbow_scale":
        app_state.ledsettings.rainbow_scale = int(value)
        app_state.usersettings.change_setting_value("rainbow_scale",
                                                       int(app_state.ledsettings.rainbow_scale))
        return jsonify(success=True, reload_sequence=reload_sequence)

    if setting_name == "rainbow_timeshift":
        app_state.ledsettings.rainbow_timeshift = int(value)
        app_state.usersettings.change_setting_value("rainbow_timeshift",
                                                       int(app_state.ledsettings.rainbow_timeshift))
        return jsonify(success=True, reload_sequence=reload_sequence)

    if setting_name == "rainbow_colormap":
        app_state.ledsettings.rainbow_colormap = value
        app_state.ledsettings.rainbow_colormap_safe = app_state.ledsettings._clean_colormap_value(
            value, "Rainbow")
        try:
            cmap.ensure_colormap_generated(app_state.ledsettings.rainbow_colormap_safe,
                                           app_state.ledstrip.led_gamma)
        except Exception as e:
            logger.warning(f"Failed to generate colormap {value}: {e}")
        app_state.usersettings.change_setting_value("rainbow_colormap",
                                                       app_state.ledsettings.rainbow_colormap)
        return jsonify(success=True, reload_sequence=reload_sequence)

    if setting_name == "velocityrainbow_offset":
        app_state.ledsettings.velocityrainbow_offset = int(value)
        app_state.usersettings.change_setting_value("velocityrainbow_offset",
                                                       int(app_state.ledsettings.velocityrainbow_offset))
        return jsonify(success=True, reload_sequence=reload_sequence)

    if setting_name == "velocityrainbow_scale":
        app_state.ledsettings.velocityrainbow_scale = int(value)
        app_state.usersettings.change_setting_value("velocityrainbow_scale",
                                                       int(app_state.ledsettings.velocityrainbow_scale))
        return jsonify(success=True, reload_sequence=reload_sequence)

    if setting_name == "velocityrainbow_curve":
        app_state.ledsettings.velocityrainbow_curve = int(value)
        app_state.usersettings.change_setting_value("velocityrainbow_curve",
                                                       int(app_state.ledsettings.velocityrainbow_curve))
        return jsonify(success=True, reload_sequence=reload_sequence)

    if setting_name == "velocityrainbow_colormap":
        app_state.ledsettings.velocityrainbow_colormap = value
        app_state.ledsettings.velocityrainbow_colormap_safe = app_state.ledsettings._clean_colormap_value(
            value, "Rainbow-FastLED")
        try:
            cmap.ensure_colormap_generated(app_state.ledsettings.velocityrainbow_colormap_safe,
                                           app_state.ledstrip.led_gamma)
        except Exception as e:
            logger.warning(f"Failed to generate velocity colormap {value}: {e}")
        app_state.usersettings.change_setting_value("velocityrainbow_colormap",
                                                       app_state.ledsettings.velocityrainbow_colormap)
        return jsonify(success=True, reload_sequence=reload_sequence)


    if setting_name == "speed_slowest_color":
        rgb = wc.hex_to_rgb("#" + value)
        app_state.ledsettings.speed_slowest["red"] = rgb[0]
        app_state.ledsettings.speed_slowest["green"] = rgb[1]
        app_state.ledsettings.speed_slowest["blue"] = rgb[2]

        app_state.usersettings.change_setting_value("speed_slowest_red", rgb[0])
        app_state.usersettings.change_setting_value("speed_slowest_green", rgb[1])
        app_state.usersettings.change_setting_value("speed_slowest_blue", rgb[2])

        return jsonify(success=True, reload_sequence=reload_sequence)

    if setting_name == "speed_fastest_color":
        rgb = wc.hex_to_rgb("#" + value)
        app_state.ledsettings.speed_fastest["red"] = rgb[0]
        app_state.ledsettings.speed_fastest["green"] = rgb[1]
        app_state.ledsettings.speed_fastest["blue"] = rgb[2]

        app_state.usersettings.change_setting_value("speed_fastest_red", rgb[0])
        app_state.usersettings.change_setting_value("speed_fastest_green", rgb[1])
        app_state.usersettings.change_setting_value("speed_fastest_blue", rgb[2])

        return jsonify(success=True, reload_sequence=reload_sequence)

    if setting_name == "gradient_start_color":
        rgb = wc.hex_to_rgb("#" + value)
        app_state.ledsettings.gradient_start["red"] = rgb[0]
        app_state.ledsettings.gradient_start["green"] = rgb[1]
        app_state.ledsettings.gradient_start["blue"] = rgb[2]

        app_state.usersettings.change_setting_value("gradient_start_red", rgb[0])
        app_state.usersettings.change_setting_value("gradient_start_green", rgb[1])
        app_state.usersettings.change_setting_value("gradient_start_blue", rgb[2])

        return jsonify(success=True, reload_sequence=reload_sequence)

    if setting_name == "gradient_end_color":
        rgb = wc.hex_to_rgb("#" + value)
        app_state.ledsettings.gradient_end["red"] = rgb[0]
        app_state.ledsettings.gradient_end["green"] = rgb[1]
        app_state.ledsettings.gradient_end["blue"] = rgb[2]

        app_state.usersettings.change_setting_value("gradient_end_red", rgb[0])
        app_state.usersettings.change_setting_value("gradient_end_green", rgb[1])
        app_state.usersettings.change_setting_value("gradient_end_blue", rgb[2])

        return jsonify(success=True, reload_sequence=reload_sequence)

    if setting_name == "speed_max_notes":
        speed_max_notes = max(1, int(value))
        app_state.ledsettings.speed_max_notes = speed_max_notes
        app_state.usersettings.change_setting_value("speed_max_notes", speed_max_notes)

        return jsonify(success=True, reload_sequence=reload_sequence)

    if setting_name == "speed_period_in_seconds":
        app_state.ledsettings.speed_period_in_seconds = float(value)
        app_state.usersettings.change_setting_value("speed_period_in_seconds", float(value))

        return jsonify(success=True, reload_sequence=reload_sequence)

    if setting_name == "key_in_scale_color":
        rgb = wc.hex_to_rgb("#" + value)
        app_state.ledsettings.key_in_scale["red"] = rgb[0]
        app_state.ledsettings.key_in_scale["green"] = rgb[1]
        app_state.ledsettings.key_in_scale["blue"] = rgb[2]

        app_state.usersettings.change_setting_value("key_in_scale_red", rgb[0])
        app_state.usersettings.change_setting_value("key_in_scale_green", rgb[1])
        app_state.usersettings.change_setting_value("key_in_scale_blue", rgb[2])

        return jsonify(success=True, reload_sequence=reload_sequence)

    if setting_name == "key_not_in_scale_color":
        rgb = wc.hex_to_rgb("#" + value)
        app_state.ledsettings.key_not_in_scale["red"] = rgb[0]
        app_state.ledsettings.key_not_in_scale["green"] = rgb[1]
        app_state.ledsettings.key_not_in_scale["blue"] = rgb[2]

        app_state.usersettings.change_setting_value("key_not_in_scale_red", rgb[0])
        app_state.usersettings.change_setting_value("key_not_in_scale_green", rgb[1])
        app_state.usersettings.change_setting_value("key_not_in_scale_blue", rgb[2])

        return jsonify(success=True, reload_sequence=reload_sequence)

    if setting_name == "scale_key":
        app_state.ledsettings.scale_key = int(value)
        app_state.usersettings.change_setting_value("scale_key", int(value))

        return jsonify(success=True, reload_sequence=reload_sequence)

    if setting_name == "next_step":
        app_state.ledsettings.set_sequence(0, 1, False)
        return jsonify(success=True, reload_sequence=reload_sequence)

    if setting_name == "screen_on":
        if int(value) == 0:
            app_state.menu.disable_screen()
        else:
            app_state.menu.enable_screen()

    if setting_name == "display_type":
        # Validate the value
        if value in ['1in44', '1in3']:
            app_state.usersettings.change_setting_value("display_type", value)
            # Restart visualizer to apply the LCD type change
            app_state.platform.restart_visualizer()
            return jsonify(success=True, restart_required=True, message="LCD type changed. Restarting visualizer...")
        else:
            return jsonify(success=False, error="Invalid display type")

    if setting_name == "led_pin":
        # Validate the pin value
        valid_pins = ['12', '13', '18', '19', '41', '45', '53']
        pin_value = str(value)
        if pin_value not in valid_pins:
            return jsonify(success=False, error="Invalid LED pin. Valid pins are: " + ", ".join(valid_pins))
        
        # Auto-determine channel based on pin
        # Channel 0: pins 12, 18
        # Channel 1: pins 13, 19, 41, 45, 53
        pin_int = int(pin_value)
        if pin_int in [12, 18]:
            channel_value = 0
        elif pin_int in [13, 19, 41, 45, 53]:
            channel_value = 1
        else:
            return jsonify(success=False, error="Invalid LED pin")
        
        # Save both pin and channel settings
        app_state.usersettings.change_setting_value("led_pin", pin_value)
        app_state.usersettings.change_setting_value("led_channel", channel_value)
        
        # Restart visualizer to apply the LED pin change
        app_state.platform.restart_visualizer()
        return jsonify(success=True, restart_required=True, message="LED pin changed. Restarting visualizer...")

    if setting_name == "reset_to_default":
        app_state.usersettings.reset_to_default()

    if setting_name == "timezone":
        if hasattr(app_state.platform, 'set_timezone'):
            success = app_state.platform.set_timezone(value)
            if success:
                return jsonify(success=True, message="Timezone changed successfully.")
            else:
                return jsonify(success=False, error="Failed to change timezone.")
        else:
            return jsonify(success=False, error="Timezone change not supported on this platform.")

    if setting_name == "practice_tool_url":
        app_state.usersettings.change_setting_value("practice_tool_url", value)

    if setting_name == "restart_rpi":
        app_state.platform.reboot()

    if setting_name == "restart_visualizer":
        app_state.platform.restart_visualizer()

    if setting_name == "turnoff_rpi":
        app_state.platform.shutdown()

    if setting_name == "update_rpi":
        result = app_state.platform.update_visualizer()
        if isinstance(result, dict):
            status_code = 202 if result.get("success") else 409
            return jsonify(result), status_code

    if setting_name == "connect_ports":
        if getattr(app_state.midiports, 'learning_bridge_enabled', False):
            return jsonify(success=False, error='Connect all is disabled while the Learning bridge is active'), 409
        app_state.midiports.connectall()
        return jsonify(success=True, reload_ports=True)

    if setting_name == "disconnect_ports":
        if hasattr(app_state.midiports, "disconnect_all_ports"):
            app_state.midiports.disconnect_all_ports()
        else:
            call("sudo aconnect -x", shell=True)
            if getattr(app_state.midiports, "learning_bridge_enabled", False) and getattr(app_state.midiports, "learning_bridge", None) is not None:
                app_state.midiports.learning_bridge.reset_after_alsa_flush()
                app_state.midiports.setup_ports()
        return jsonify(success=True, reload_ports=True)

    if setting_name == "restart_rtp":
        app_state.platform.restart_rtpmidid()

    if setting_name == "show_midi_events":
        value = int(value == 'true')
        app_state.usersettings.change_setting_value("midi_logging", value)

    if setting_name == "multicolor_iteration":
        value = int(value == 'true')
        app_state.usersettings.change_setting_value("multicolor_iteration", value)
        app_state.ledsettings.multicolor_iteration = value

    if setting_name == "start_recording":
        app_state.saving.start_recording()
        return jsonify(success=True, reload_songs=True)

    if setting_name == "cancel_recording":
        app_state.saving.cancel_recording()
        return jsonify(success=True, reload_songs=True)

    if setting_name == "save_recording":
        now = datetime.datetime.now()
        current_date = now.strftime("%Y-%m-%d_%H-%M-%S")
        try:
            app_state.saving.save(current_date)
        except (SongFileError, MutationBlockedError, OSError) as error:
            status = 503 if isinstance(error, MutationBlockedError) else None
            return _song_error(error, status, reload_songs=True)
        return jsonify(success=True, reload_songs=True)

    if setting_name == "songs_per_page":
        value = int(value)
        app_state.usersettings.change_setting_value("songs_per_page", value)
        app_state.learning.songs_per_page = value
        return jsonify(success=True)

    if setting_name == "sort_by":
        new_sort = str(value)
        app_state.usersettings.change_setting_value("sort_by", new_sort)
        app_state.learning.sort_by = new_sort
        return jsonify(success=True)

    if setting_name == "change_song_name":
        try:
            current_name = validate_song_filename(value, allowed_extensions={"mid"})
            new_name = validate_song_filename(second_value, allowed_extensions={"mid"})
            rename_song(current_name, new_name, SONGS_DIR, app_state.profile_manager,
                        grouped=is_bundle_main(current_name), check_active=_assert_catalog_idle,
                        rebind=_rebind_catalog_song)
        except (SongFileError, MutationBlockedError) as error:
            status = 503 if isinstance(error, MutationBlockedError) else None
            return _song_error(error, status, reload_songs=True)
        return jsonify(success=True, reload_songs=True)

    if setting_name == "remove_song":
        try:
            with catalog_lock:
                require_catalog_writable(SONGS_DIR)
                song_name = validate_song_filename(value, allowed_extensions={"mid"})
                if (Path(SONGS_DIR) / song_name).is_symlink():
                    raise SongFileError("Cannot remove a linked song")
                song_path = resolve_song_path(song_name, base_dir=SONGS_DIR, must_exist=True,
                                              allowed_extensions={"mid"})
                paths = (bundle_member_paths(song_name, base_dir=SONGS_DIR) if is_bundle_main(song_name)
                         else [song_path, *(path for path in _sidecar_paths(song_path)
                                            if not path.is_symlink() and path.is_file())])
                removed = dict.fromkeys(path.name for path in paths if path.suffix.lower() == ".mid")
                _assert_catalog_idle(removed)
                staged = _stage_song_removal(paths)
                for name in removed:
                    _delete_song_cache_if_exists(name)
                _rebind_catalog_song(removed)
        except SongFileError as error:
            return _song_error(error, reload_songs=True)
        except OSError as error:
            logger.warning("Unable to remove song: %s", error)
            return _song_error("Unable to remove song", 503, reload_songs=True)
        for path in staged:
            try:
                path.unlink()
            except OSError as error:
                logger.warning("Could not discard staged song file %s: %s", path, error)
        return jsonify(success=True, reload_songs=True)

    if setting_name == "download_song":
        try:
            require_catalog_writable(SONGS_DIR)
            song_name = validate_song_filename(value, allowed_extensions={"mid"})
            song_path = resolve_song_path(song_name, base_dir=SONGS_DIR, must_exist=True, allowed_extensions={"mid"})
        except SongFileError as e:
            return _song_error(e)

        if is_bundle_main(song_name):
            members = bundle_member_paths(song_name, base_dir=SONGS_DIR)
            if len(members) > 1:
                archive = BytesIO()
                with ZipFile(archive, "w") as zip_obj:
                    for member in members:
                        zip_obj.write(member, arcname=member.name)
                archive.seek(0)
                zip_name = Path(song_name).with_suffix(".zip").name
                return send_file(
                    archive,
                    mimetype="application/zip",
                    download_name=zip_name,
                    as_attachment=True,
                )

        return send_file(str(song_path), mimetype='application/x-csv', download_name=song_name, as_attachment=True)

    if setting_name == "download_sheet_music":
        try:
            require_catalog_writable(SONGS_DIR)
            song_name = validate_song_filename(value, allowed_extensions={"mid"})
            song_path = resolve_song_path(song_name, base_dir=SONGS_DIR, must_exist=True, allowed_extensions={"mid"})
        except SongFileError as e:
            return _song_error(e)

        for sidecar in _sidecar_paths(song_path):
            resolved = _resolve_sheet_music(sidecar)
            if resolved is not None:
                return send_file(str(resolved), mimetype='application/x-csv', download_name=sidecar.name, as_attachment=True)

        try:
            app_state.learning.convert_midi_to_abc(song_name)
        except Exception as e:
            logger.warning("Converting failed: %s", e)
        abc_path = song_path.with_suffix(".abc")
        resolved = _resolve_sheet_music(abc_path)
        if resolved is not None:
            return send_file(str(resolved), mimetype='application/x-csv', download_name=abc_path.name, as_attachment=True)
        return _song_error(SongFileError("sheet music not found", status_code=404))

    if setting_name == "start_midi_play":
        try:
            song_name = validate_song_filename(value, allowed_extensions={"mid"})
            with catalog_lock:
                source = resolve_song_path(song_name, base_dir=SONGS_DIR, must_exist=True,
                                           allowed_extensions={"mid"})
                binding = capture_song_binding(source)
        except SongFileError as e:
            return _song_error(e, reload_songs=True)
        scheduler = app_state.playback_scheduler
        if scheduler is None:
            from lib.midi_playback_scheduler import MidiPlaybackScheduler
            scheduler = MidiPlaybackScheduler(
                app_state.midiports,
                app_state.saving,
                app_state.menu,
                app_state.ledsettings,
                app_state.ledstrip,
            )
            app_state.playback_scheduler = scheduler
            app_state.saving.playback_scheduler = scheduler
        app_state.saving.t = threading.Thread(target=scheduler.play, args=(song_name, binding))
        app_state.saving.t.start()

        return jsonify(success=True, reload_songs=True)

    if setting_name == "stop_midi_play":
        stop_midi_playback(
            app_state.midiports,
            app_state.saving,
            app_state.menu,
            app_state.ledsettings,
            app_state.ledstrip,
            scheduler=app_state.playback_scheduler,
        )

        return jsonify(success=True, reload_songs=True)

    if setting_name == "learning_load_song":
        try:
            song_name = validate_song_filename(value, allowed_extensions={"mid"})
            with catalog_lock:
                source = resolve_song_path(song_name, base_dir=SONGS_DIR, must_exist=True,
                                           allowed_extensions={"mid"})
                binding = capture_song_binding(source)
        except SongFileError as e:
            return _song_error(e, reload_learning_settings=True)
        app_state.learning.t = threading.Thread(target=app_state.learning.load_midi, args=(song_name, binding))
        app_state.learning.t.start()

        return jsonify(success=True, reload_learning_settings=True)

    if setting_name == "start_learning_song":
        app_state.learning.t = threading.Thread(target=app_state.learning.learn_midi)
        app_state.learning.t.start()

        return jsonify(success=True)

    if setting_name == "stop_learning_song":
        app_state.learning.stop_learning()
        fastColorWipe(app_state.ledstrip.strip, True, app_state.ledsettings)

        return jsonify(success=True)

    if setting_name in LEARNING_SETTING_ACTIONS:
        restart_requests = []
        try:
            with catalog_lock:
                response = _change_loaded_learning_setting(setting_name, value, restart_requests)
        except SongFileError as error:
            return _song_error(error, reload_learning_settings=True)
        except MutationBlockedError as error:
            return _song_error(error, 503, reload_learning_settings=True)
        for learning, binding in restart_requests:
            learning.restart_learning(expected_binding=binding)
        return response

    if setting_name == "connect_to_wifi":
        logger.info("Controller: connecting to wifi")
        try:
            response = app_state.platform.connect_to_wifi(value, second_value, app_state.hotspot, app_state.usersettings)
        except:
            response = False

        return jsonify(success=response)

    if setting_name == "disconnect_wifi":
        try:
            app_state.platform.disconnect_from_wifi(app_state.hotspot, app_state.usersettings)
        except:
            return jsonify(success=False)

    if setting_name == "animation_delay":
        value = max(int(value), 0)
        app_state.menu.led_animation_delay = value
        if app_state.menu.led_animation_delay < 0:
            app_state.menu.led_animation_delay = 0
        app_state.usersettings.change_setting_value("led_animation_delay", app_state.menu.led_animation_delay)
        return jsonify(success=True)

    if setting_name == "idle_timeout_minutes":
        value = max(int(value), 1)
        app_state.menu.idle_timeout_minutes = value
        app_state.usersettings.change_setting_value("idle_timeout_minutes", app_state.menu.idle_timeout_minutes)
        # Reload state manager config
        if app_state.state_manager:
            app_state.state_manager.reload_config()
        return jsonify(success=True)

    if setting_name == "screensaver_delay":
        value = max(int(value), 0)
        app_state.menu.screensaver_delay = value
        app_state.usersettings.change_setting_value("screensaver_delay", app_state.menu.screensaver_delay)
        # Reload state manager config
        if app_state.state_manager:
            app_state.state_manager.reload_config()
        return jsonify(success=True)

    if setting_name == "screen_off_delay":
        value = max(int(value), 0)
        app_state.menu.screen_off_delay = value
        app_state.usersettings.change_setting_value("screen_off_delay", app_state.menu.screen_off_delay)
        # Reload state manager config
        if app_state.state_manager:
            app_state.state_manager.reload_config()

        return jsonify(success=True)

    if setting_name == "led_animation":
        app_state.menu.led_animation = value
        app_state.usersettings.change_setting_value("led_animation", value)
        return jsonify(success=True)
    
    if setting_name == "led_animation_speed":
        app_state.usersettings.change_setting_value("led_animation_speed", value)
        # Update ledsettings if it has the attribute
        if hasattr(app_state.ledsettings, 'led_animation_speed'):
            app_state.ledsettings.led_animation_speed = value
        
        # Restart animation if one is running
        if (app_state.menu.is_animation_running or app_state.menu.is_idle_animation_running) and hasattr(app_state.menu, 'current_animation_name'):
            current_name = app_state.menu.current_animation_name
            if current_name:
                # Stop current animation
                app_state.menu.is_animation_running = False
                app_state.menu.is_idle_animation_running = False
                import time
                time.sleep(0.2)  # Brief pause to let animation stop
                
                # Restart with new speed
                registry = get_registry()
                is_idle = getattr(app_state.menu, 'was_idle_animation', False)
                param = getattr(app_state.menu, 'current_animation_param', None)
                
                registry.start_animation(
                    name=current_name,
                    ledstrip=app_state.ledstrip,
                    ledsettings=app_state.ledsettings,
                    menu=app_state.menu,
                    param=param,
                    usersettings=app_state.usersettings,
                    is_idle=is_idle
                )
        
        return jsonify(success=True)

    if setting_name == "led_gamma":
        app_state.usersettings.change_setting_value("led_gamma", value)
        app_state.ledstrip.change_gamma(float(value))

        return jsonify(success=True)

    if setting_name in POWER_DEFAULTS:
        try:
            calibration = parse_power_setting(setting_name, value)
        except ValueError:
            return jsonify(success=False, error="Use a finite nonnegative number; voltage must be positive"), 400
        app_state.usersettings.change_setting_value(setting_name, calibration)
        return jsonify(success=True)

    if setting_name == "hotspot_password":
        new_password = str(value)
        if len(new_password) < 8:
            return jsonify(success=False, error="Password must be at least 8 characters long")
        success = app_state.platform.change_hotspot_password(new_password)
        if success:
            app_state.usersettings.change_setting_value("hotspot_password", new_password)
            return jsonify(success=True)
        else:
            return jsonify(success=False, error="Failed to change hotspot password")

    if setting_name == "midi_bridge_mode":
        if hasattr(app_state.midiports, "set_learning_bridge_mode"):
            app_state.midiports.set_learning_bridge_mode(value)
        else:
            app_state.usersettings.change_setting_value("midi_bridge_mode", value)
        return jsonify(success=True, reload_ports=True)

    if setting_name in (
        "learning_piano_input",
        "learning_piano_output",
        "learning_computer_input",
        "learning_computer_output",
        "learning_block_control",
    ):
        app_state.usersettings.change_setting_value(setting_name, value)
        if getattr(app_state.midiports, "learning_bridge", None) is not None:
            app_state.midiports.learning_bridge.refresh_settings(app_state.usersettings)
            if getattr(app_state.midiports, "learning_bridge_enabled", False):
                app_state.midiports.setup_ports()
        return jsonify(success=True, reload_ports=True)

    return jsonify(success=True)


@webinterface.route('/api/get_sequence_setting', methods=['GET'])
def get_sequence_setting():
    response = {}

    color_mode = app_state.ledsettings.color_mode

    light_mode = app_state.ledsettings.mode

    # Get mode-specific speed
    if light_mode == "Fading":
        fading_speed = app_state.ledsettings.fadingspeed
    elif light_mode == "Velocity":
        fading_speed = app_state.ledsettings.velocity_speed
    elif light_mode == "Pedal":
        fading_speed = app_state.ledsettings.pedal_speed
    else:
        fading_speed = app_state.ledsettings.fadingspeed

    red = app_state.ledsettings.red
    green = app_state.ledsettings.green
    blue = app_state.ledsettings.blue
    led_color = wc.rgb_to_hex((int(red), int(green), int(blue)))

    multicolor = app_state.ledsettings.multicolor
    multicolor_range = app_state.ledsettings.multicolor_range

    rainbow_scale = app_state.ledsettings.rainbow_scale
    rainbow_offset = app_state.ledsettings.rainbow_offset
    rainbow_timeshift = app_state.ledsettings.rainbow_timeshift
    rainbow_colormap = getattr(app_state.ledsettings, "rainbow_colormap_safe", app_state.ledsettings.rainbow_colormap)

    velocityrainbow_scale = app_state.ledsettings.velocityrainbow_scale
    velocityrainbow_offset = app_state.ledsettings.velocityrainbow_offset
    velocityrainbow_curve = app_state.ledsettings.velocityrainbow_curve
    velocityrainbow_colormap = getattr(app_state.ledsettings, "velocityrainbow_colormap_safe",
                                       app_state.ledsettings.velocityrainbow_colormap)

    speed_slowest_red = app_state.ledsettings.speed_slowest["red"]
    speed_slowest_green = app_state.ledsettings.speed_slowest["green"]
    speed_slowest_blue = app_state.ledsettings.speed_slowest["blue"]
    speed_slowest_color = wc.rgb_to_hex((int(speed_slowest_red), int(speed_slowest_green), int(speed_slowest_blue)))
    response["speed_slowest_color"] = speed_slowest_color

    speed_fastest_red = app_state.ledsettings.speed_fastest["red"]
    speed_fastest_green = app_state.ledsettings.speed_fastest["green"]
    speed_fastest_blue = app_state.ledsettings.speed_fastest["blue"]
    speed_fastest_color = wc.rgb_to_hex((int(speed_fastest_red), int(speed_fastest_green), int(speed_fastest_blue)))
    response["speed_fastest_color"] = speed_fastest_color

    gradient_start_red = app_state.ledsettings.gradient_start["red"]
    gradient_start_green = app_state.ledsettings.gradient_start["green"]
    gradient_start_blue = app_state.ledsettings.gradient_start["blue"]
    gradient_start_color = wc.rgb_to_hex((int(gradient_start_red), int(gradient_start_green), int(gradient_start_blue)))
    response["gradient_start_color"] = gradient_start_color

    gradient_end_red = app_state.ledsettings.gradient_end["red"]
    gradient_end_green = app_state.ledsettings.gradient_end["green"]
    gradient_end_blue = app_state.ledsettings.gradient_end["blue"]
    gradient_end_color = wc.rgb_to_hex((int(gradient_end_red), int(gradient_end_green), int(gradient_end_blue)))
    response["gradient_end_color"] = gradient_end_color

    key_in_scale_red = app_state.ledsettings.key_in_scale["red"]
    key_in_scale_green = app_state.ledsettings.key_in_scale["green"]
    key_in_scale_blue = app_state.ledsettings.key_in_scale["blue"]
    key_in_scale_color = wc.rgb_to_hex((int(key_in_scale_red), int(key_in_scale_green), int(key_in_scale_blue)))
    response["key_in_scale_color"] = key_in_scale_color

    key_not_in_scale_red = app_state.ledsettings.key_not_in_scale["red"]
    key_not_in_scale_green = app_state.ledsettings.key_not_in_scale["green"]
    key_not_in_scale_blue = app_state.ledsettings.key_not_in_scale["blue"]
    key_not_in_scale_color = wc.rgb_to_hex(
        (int(key_not_in_scale_red), int(key_not_in_scale_green), int(key_not_in_scale_blue)))
    response["key_not_in_scale_color"] = key_not_in_scale_color

    response["scale_key"] = app_state.ledsettings.scale_key

    response["led_color"] = led_color
    response["color_mode"] = color_mode
    response["light_mode"] = light_mode
    response["fading_speed"] = fading_speed
    response["multicolor"] = multicolor
    response["multicolor_range"] = multicolor_range
    response["rainbow_scale"] = rainbow_scale
    response["rainbow_offset"] = rainbow_offset
    response["rainbow_timeshift"] = rainbow_timeshift
    response["rainbow_colormap"] = rainbow_colormap
    response["velocityrainbow_scale"] = velocityrainbow_scale
    response["velocityrainbow_offset"] = velocityrainbow_offset
    response["velocityrainbow_curve"] = velocityrainbow_curve
    response["velocityrainbow_colormap"] = velocityrainbow_colormap
    response["speed_max_notes"] = app_state.ledsettings.speed_max_notes
    response["speed_period_in_seconds"] = app_state.ledsettings.speed_period_in_seconds
    response["pulse_animation_speed"] = app_state.ledsettings.pulse_animation_speed
    response["pulse_animation_distance"] = app_state.ledsettings.pulse_animation_distance
    response["pulse_flicker_strength"] = app_state.ledsettings.pulse_flicker_strength
    response["pulse_flicker_speed"] = app_state.ledsettings.pulse_flicker_speed
    return jsonify(response)


@webinterface.route('/api/get_idle_animation_settings', methods=['GET'])
def get_idle_animation_settings():
    # Get schedule and parse JSON if it exists
    schedule_json = app_state.usersettings.get_setting_value("idle_animation_schedule")
    schedule_list = []
    if schedule_json:
        try:
            schedule_list = json.loads(schedule_json)
        except (json.JSONDecodeError, TypeError):
            schedule_list = []
    
    response = {"led_animation_delay": app_state.usersettings.get_setting_value("led_animation_delay"),
                "led_animation": app_state.usersettings.get_setting_value("led_animation"),
                "led_animation_brightness_percent": app_state.ledsettings.led_animation_brightness_percent,
                "led_animation_speed": app_state.usersettings.get_setting_value("led_animation_speed") or "",
                "idle_timeout_minutes": app_state.usersettings.get_setting_value("idle_timeout_minutes"),
                "screensaver_delay": app_state.usersettings.get_setting_value("screensaver_delay"),
                "screen_off_delay": app_state.usersettings.get_setting_value("screen_off_delay"),
                "idle_animation_schedule": schedule_list}
    return jsonify(response)

@webinterface.route('/api/save_idle_animation_schedule', methods=['POST'])
def save_idle_animation_schedule():
    try:
        data = request.get_json()
        if data is None:
            return jsonify(success=False, error="Invalid JSON data")
        
        schedule_list = data.get('schedule', [])
        
        # Validate schedule list structure
        if not isinstance(schedule_list, list):
            return jsonify(success=False, error="Schedule must be a list")
        
        # Validate each schedule entry
        for schedule in schedule_list:
            if not isinstance(schedule, dict):
                return jsonify(success=False, error="Each schedule entry must be a dictionary")
            if 'startTime' not in schedule or 'endTime' not in schedule:
                return jsonify(success=False, error="Each schedule must have startTime and endTime")
            if 'days' not in schedule or not isinstance(schedule['days'], list):
                return jsonify(success=False, error="Each schedule must have a days list")
            if not schedule['days']:
                return jsonify(success=False, error="Each schedule must have at least one weekday selected")
        
        # Validate for overlaps
        is_valid, error_msg = validate_schedule_overlaps(schedule_list)
        if not is_valid:
            return jsonify(success=False, error=error_msg)
        
        # Save schedule as JSON string
        schedule_json = json.dumps(schedule_list)
        app_state.usersettings.change_setting_value("idle_animation_schedule", schedule_json)
        app_state.usersettings.save_changes()
        
        return jsonify(success=True)
    except Exception as e:
        logger.error(f"Error saving idle animation schedule: {e}")
        return jsonify(success=False, error=f"Error saving schedule: {str(e)}")

@webinterface.route('/api/get_system_time', methods=['GET'])
def get_system_time():
    """Get current system time from Linux date command."""
    try:
        result = subprocess.run(['date'], capture_output=True, text=True, check=True)
        return jsonify(success=True, time=result.stdout.strip())
    except Exception as e:
        # Fallback to Python datetime if date command fails
        now = datetime.datetime.now()
        return jsonify(success=True, time=now.strftime("%a %b %d %H:%M:%S %Z %Y"))

@webinterface.route('/api/get_settings', methods=['GET'])
def get_settings():
    response = {}

    red = app_state.usersettings.get_setting_value("red")
    green = app_state.usersettings.get_setting_value("green")
    blue = app_state.usersettings.get_setting_value("blue")
    led_color = wc.rgb_to_hex((int(red), int(green), int(blue)))

    backlight_red = app_state.usersettings.get_setting_value("backlight_red")
    backlight_green = app_state.usersettings.get_setting_value("backlight_green")
    backlight_blue = app_state.usersettings.get_setting_value("backlight_blue")
    backlight_color = wc.rgb_to_hex((int(backlight_red), int(backlight_green), int(backlight_blue)))

    sides_red = app_state.usersettings.get_setting_value("adjacent_red")
    sides_green = app_state.usersettings.get_setting_value("adjacent_green")
    sides_blue = app_state.usersettings.get_setting_value("adjacent_blue")
    sides_color = wc.rgb_to_hex((int(sides_red), int(sides_green), int(sides_blue)))

    light_mode = app_state.usersettings.get_setting_value("mode")
    # Get mode-specific speed
    if light_mode == "Fading":
        fading_speed = app_state.usersettings.get_setting_value("fadingspeed")
    elif light_mode == "Velocity":
        fading_speed = app_state.usersettings.get_setting_value("velocity_speed")
        if not fading_speed:
            fading_speed = app_state.usersettings.get_setting_value("fadingspeed")  # Fallback
    elif light_mode == "Pedal":
        fading_speed = app_state.usersettings.get_setting_value("pedal_speed")
        if not fading_speed:
            fading_speed = app_state.usersettings.get_setting_value("fadingspeed")  # Fallback
    else:
        fading_speed = app_state.usersettings.get_setting_value("fadingspeed")

    brightness = app_state.usersettings.get_setting_value("brightness_percent")
    backlight_brightness = app_state.usersettings.get_setting_value("backlight_brightness_percent")
    disable_backlight_on_idle = app_state.usersettings.get_setting_value("disable_backlight_on_idle")

    response["led_color"] = led_color
    response["light_mode"] = light_mode
    response["fading_speed"] = fading_speed
    response["pulse_animation_speed"] = app_state.usersettings.get_setting_value("pulse_animation_speed")
    response["pulse_animation_distance"] = app_state.usersettings.get_setting_value("pulse_animation_distance")
    response["pulse_flicker_strength"] = app_state.usersettings.get_setting_value("pulse_flicker_strength")
    response["pulse_flicker_speed"] = app_state.usersettings.get_setting_value("pulse_flicker_speed")

    response["brightness"] = brightness
    response["backlight_brightness"] = backlight_brightness
    response["backlight_color"] = backlight_color
    response["disable_backlight_on_idle"] = disable_backlight_on_idle
    response["disable_logs"] = app_state.usersettings.get_setting_value("disable_logs")
    response["led_gamma"] = app_state.usersettings.get_setting_value("led_gamma")

    response["sides_color_mode"] = app_state.usersettings.get_setting_value("adjacent_mode")
    response["sides_color"] = sides_color

    response["input_port"] = app_state.midiports.actual_input_port or app_state.usersettings.get_setting_value("input_port")
    response["play_port"] = app_state.midiports.actual_play_port or app_state.usersettings.get_setting_value("play_port")

    response["skipped_notes"] = app_state.usersettings.get_setting_value("skipped_notes")
    response["note_offsets"] = app_state.usersettings.get_setting_value("note_offsets")
    response["led_count"] = app_state.usersettings.get_setting_value("led_count")
    response["leds_per_meter"] = app_state.usersettings.get_setting_value("leds_per_meter")
    response["led_shift"] = app_state.usersettings.get_setting_value("shift")
    response["led_reverse"] = app_state.usersettings.get_setting_value("reverse")

    response["color_mode"] = app_state.usersettings.get_setting_value("color_mode")

    response["multicolor"] = app_state.usersettings.get_setting_value("multicolor")
    response["multicolor_range"] = app_state.usersettings.get_setting_value("multicolor_range")
    response["multicolor_iteration"] = app_state.usersettings.get_setting_value("multicolor_iteration")

    response["rainbow_offset"] = app_state.usersettings.get_setting_value("rainbow_offset")
    response["rainbow_scale"] = app_state.usersettings.get_setting_value("rainbow_scale")
    response["rainbow_timeshift"] = app_state.usersettings.get_setting_value("rainbow_timeshift")
    response["rainbow_colormap"] = getattr(app_state.ledsettings, "rainbow_colormap_safe",
                                           app_state.usersettings.get_setting_value("rainbow_colormap"))

    response["velocityrainbow_offset"] = app_state.usersettings.get_setting_value("velocityrainbow_offset")
    response["velocityrainbow_scale"] = app_state.usersettings.get_setting_value("velocityrainbow_scale")
    response["velocityrainbow_curve"] = app_state.usersettings.get_setting_value("velocityrainbow_curve")
    response["velocityrainbow_colormap"] = getattr(app_state.ledsettings, "velocityrainbow_colormap_safe",
                                                   app_state.usersettings.get_setting_value("velocityrainbow_colormap"))

    speed_slowest_red = app_state.usersettings.get_setting_value("speed_slowest_red")
    speed_slowest_green = app_state.usersettings.get_setting_value("speed_slowest_green")
    speed_slowest_blue = app_state.usersettings.get_setting_value("speed_slowest_blue")
    speed_slowest_color = wc.rgb_to_hex((int(speed_slowest_red), int(speed_slowest_green), int(speed_slowest_blue)))
    response["speed_slowest_color"] = speed_slowest_color

    speed_fastest_red = app_state.usersettings.get_setting_value("speed_fastest_red")
    speed_fastest_green = app_state.usersettings.get_setting_value("speed_fastest_green")
    speed_fastest_blue = app_state.usersettings.get_setting_value("speed_fastest_blue")
    speed_fastest_color = wc.rgb_to_hex((int(speed_fastest_red), int(speed_fastest_green), int(speed_fastest_blue)))
    response["speed_fastest_color"] = speed_fastest_color

    gradient_start_red = app_state.usersettings.get_setting_value("gradient_start_red")
    gradient_start_green = app_state.usersettings.get_setting_value("gradient_start_green")
    gradient_start_blue = app_state.usersettings.get_setting_value("gradient_start_blue")
    gradient_start_color = wc.rgb_to_hex((int(gradient_start_red), int(gradient_start_green), int(gradient_start_blue)))
    response["gradient_start_color"] = gradient_start_color

    gradient_end_red = app_state.usersettings.get_setting_value("gradient_end_red")
    gradient_end_green = app_state.usersettings.get_setting_value("gradient_end_green")
    gradient_end_blue = app_state.usersettings.get_setting_value("gradient_end_blue")
    gradient_end_color = wc.rgb_to_hex((int(gradient_end_red), int(gradient_end_green), int(gradient_end_blue)))
    response["gradient_end_color"] = gradient_end_color

    key_in_scale_red = app_state.usersettings.get_setting_value("key_in_scale_red")
    key_in_scale_green = app_state.usersettings.get_setting_value("key_in_scale_green")
    key_in_scale_blue = app_state.usersettings.get_setting_value("key_in_scale_blue")
    key_in_scale_color = wc.rgb_to_hex((int(key_in_scale_red), int(key_in_scale_green), int(key_in_scale_blue)))
    response["key_in_scale_color"] = key_in_scale_color

    key_not_in_scale_red = app_state.usersettings.get_setting_value("key_not_in_scale_red")
    key_not_in_scale_green = app_state.usersettings.get_setting_value("key_not_in_scale_green")
    key_not_in_scale_blue = app_state.usersettings.get_setting_value("key_not_in_scale_blue")
    key_not_in_scale_color = wc.rgb_to_hex(
        (int(key_not_in_scale_red), int(key_not_in_scale_green), int(key_not_in_scale_blue)))
    response["key_not_in_scale_color"] = key_not_in_scale_color

    response["scale_key"] = app_state.usersettings.get_setting_value("scale_key")

    response["speed_max_notes"] = app_state.usersettings.get_setting_value("speed_max_notes")
    response["speed_period_in_seconds"] = app_state.usersettings.get_setting_value("speed_period_in_seconds")
    response["practice_tool_url"] = app_state.usersettings.get_setting_value("practice_tool_url") or "https://piano-visualizer.pages.dev"

    return jsonify(response)


@webinterface.route('/api/get_recording_status', methods=['GET'])
def get_recording_status():
    response = {"input_port": app_state.midiports.actual_input_port or app_state.usersettings.get_setting_value("input_port"),
                "play_port": app_state.midiports.actual_play_port or app_state.usersettings.get_setting_value("play_port"),
                "isrecording": app_state.saving.is_recording, "isplaying": app_state.saving.is_playing_midi}

    return jsonify(response)


@webinterface.route('/api/get_playback_status', methods=['GET'])
def get_playback_status():
    """Return current playback & learning state for frontend sync."""
    # Playback state
    playing_song = None
    is_playing = False
    if app_state.saving.is_playing_midi:
        playing_song = next(iter(app_state.saving.is_playing_midi), None)
        is_playing = playing_song is not None

    # Learning state
    is_learning = getattr(app_state.learning, 'is_started_midi', False)
    learning_song = getattr(app_state.learning, 'current_song_name', None)
    learning_loaded = app_state.learning.loading == 4  # 4 = loaded/ready

    return jsonify({
        "is_playing": is_playing,
        "playing_song": playing_song,
        "is_learning": is_learning,
        "learning_song": learning_song,
        "learning_loaded": learning_loaded,
    })


def get_learning_status():
    # Update learning settings for current song from DB in case we changed the song
    try:
        with catalog_lock:
            profile_id = getattr(app_state, 'current_profile_id', None)
            learning_song = getattr(app_state.learning, 'current_song_name', None)
            if profile_id and learning_song:
                # Use ProfileManager directly if available
                pm = getattr(app_state, 'profile_manager', None)
                if pm:
                    section_list = pm.get_learning_settings(int(profile_id), learning_song,
                                                            song_binding=getattr(app_state.learning, 'song_binding', None))
                    app_state.learning.is_loop_active = section_list["loop"]
                    app_state.learning.practice = section_list["practice"]
                    app_state.learning.hands = section_list["hands"]
                    app_state.learning.mute_hand = section_list["mute_hands"]
                    app_state.learning.show_wrong_notes = section_list["wrong_notes"]
                    app_state.learning.show_future_notes = section_list["future_notes"]
                    app_state.learning.number_of_mistakes = section_list["mistakes"]
                    app_state.learning.start_point = section_list["start"]
                    app_state.learning.end_point = section_list["end"]
                    app_state.learning.hand_colorR = section_list["rh_color"]
                    app_state.learning.hand_colorL = section_list["lh_color"]
                    app_state.learning.prev_hand_colorR = section_list["prev_rh_color"]
                    app_state.learning.prev_hand_colorL = section_list["prev_lh_color"]
                    app_state.learning.is_led_activeR = section_list["rh_active"]
                    app_state.learning.is_led_activeL = section_list["lh_active"]
    except Exception as e:
        logger.warning(f"Failed to get learning status: {e}")
    response = {"loading": app_state.learning.loading,
                "is_loop_active": app_state.learning.is_loop_active,
                "practice": app_state.learning.practice,
                "hands": app_state.learning.hands,
                "mute_hand": app_state.learning.mute_hand,
                "show_wrong_notes": app_state.learning.show_wrong_notes,
                "show_future_notes": app_state.learning.show_future_notes,
                "number_of_mistakes": app_state.learning.number_of_mistakes,
                "start_point": app_state.learning.start_point,
                "end_point": app_state.learning.end_point,
                "set_tempo": app_state.learning.set_tempo,
                "hand_colorR": app_state.learning.hand_colorR,
                "hand_colorL": app_state.learning.hand_colorL,
                "prev_hand_colorR": app_state.learning.prev_hand_colorR,
                "prev_hand_colorL": app_state.learning.prev_hand_colorL,
                "is_led_activeL": app_state.learning.is_led_activeL,
                "is_led_activeR": app_state.learning.is_led_activeR,
                "hand_colorList": ast.literal_eval(app_state.usersettings.get_setting_value("hand_colorList"))}

    return jsonify(response)

@webinterface.route('/api/get_song_list_setting', methods=['GET'])
def get_song_list_setting():
    response = {"songs_per_page": app_state.usersettings.get_setting_value("songs_per_page"),
                "sort_by": app_state.usersettings.get_setting_value("sort_by")
    }
    return jsonify(response)

@webinterface.route('/api/get_songs', methods=['GET'])
def get_songs():
    try:
        require_catalog_writable(SONGS_DIR)
    except SongFileError as error:
        return _song_error(error)
    listing = list_songs_page(
        SONGS_DIR,
        page=request.args.get('page'),
        length=request.args.get('length'),
        sortby=request.args.get('sortby'),
        search=request.args.get('search'),
    )
    songs_list_dict = listing["songs"]
    return render_template('songs_list.html', len=len(songs_list_dict), songs_list_dict=songs_list_dict,
                           page=listing["page_index"], max_page=listing["max_page"],
                           total_songs=listing["total_songs"])


LEARNING_BRIDGE_KEYS = (
    "learning_piano_input", "learning_piano_output",
    "learning_computer_input", "learning_computer_output",
)


@webinterface.route('/api/learning_bridge', methods=['GET', 'POST'])
def learning_bridge_settings():
    from lib.learning_bridge import alsa_id, resolve_unique
    settings = app_state.usersettings
    bridge = getattr(app_state.midiports, "learning_bridge", None)
    if request.method == 'GET':
        try:
            inputs = list(dict.fromkeys(mido.get_input_names()))
            outputs = list(dict.fromkeys(mido.get_output_names()))
        except Exception:
            inputs, outputs = [], []
        status = bridge.status if bridge else 'off'
        # The monitor reconciles asynchronously and may be busy with RTP.
        # Avoid presenting its last successful status as current if this fresh
        # port scan already shows that an active endpoint has disappeared.
        snapshot = getattr(bridge, '_settings', None)
        if bridge and status == 'connected' and snapshot:
            available = (inputs, outputs, inputs, outputs)
            if any(resolve_unique(snapshot.get(key), names) is None
                   for key, names in zip(LEARNING_BRIDGE_KEYS, available)):
                status = 'configured port unavailable; reconciliation pending'
        return jsonify(
            mode=settings.get_setting_value('midi_bridge_mode') or 'off',
            ports={key: settings.get_setting_value(key) or 'None' for key in LEARNING_BRIDGE_KEYS},
            block_control=str(settings.get_setting_value('learning_block_control')) != '0',
            inputs=inputs, outputs=outputs,
            active=bool(getattr(app_state.midiports, 'learning_bridge_enabled', False)),
            status=status,
        )
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(success=False, error='Expected JSON object'), 400
    mode = data.get('mode')
    ports = data.get('ports')
    block = data.get('block_control')
    if mode not in ('off', 'learning') or not isinstance(ports, dict) or not isinstance(block, bool):
        return jsonify(success=False, error='Invalid Learning settings'), 400
    values = []
    for key in LEARNING_BRIDGE_KEYS:
        value = ports.get(key)
        if not isinstance(value, str) or len(value) > 512 or not value:
            return jsonify(success=False, error='Invalid port selection'), 400
        values.append(value)
    if mode == 'learning':
        try:
            inputs, outputs = mido.get_input_names(), mido.get_output_names()
        except Exception:
            return jsonify(success=False, error='Cannot enumerate MIDI ports'), 503
        if values[0] not in inputs or values[2] not in inputs or values[1] not in outputs or values[3] not in outputs:
            return jsonify(success=False, error='Select four currently available MIDI ports'), 400
        ids = [alsa_id(value) for value in values]
        if (any(item is None for item in ids) or ids[0] == ids[2] or ids[1] == ids[3]
                or ids[0] == ids[3] or ids[2] == ids[1]):
            return jsonify(success=False, error='Piano and computer ALSA endpoints must be distinct'), 400
    for key, value in zip(LEARNING_BRIDGE_KEYS, values):
        settings.change_setting_value(key, value)
    settings.change_setting_value('learning_block_control', '1' if block else '0')
    settings.change_setting_value('midi_bridge_mode', mode)
    settings.save_changes()
    return jsonify(success=True, restart_required=True)


def read_aconnect_listing():
    """`aconnect -i -l` as the str() of its raw output, or an empty listing.

    The ports page must keep working when aconnect is missing, fails or stalls.
    """
    try:
        return str(subprocess.check_output(["aconnect", "-i", "-l"], timeout=3))
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("aconnect listing unavailable: %s", exc)
        return str(b"")


@webinterface.route('/api/get_ports', methods=['GET'])
def get_ports():
    configured_input = app_state.usersettings.get_setting_value("input_port")
    configured_secondary_input = app_state.usersettings.get_setting_value("secondary_input_port")
    configured_play = app_state.usersettings.get_setting_value("play_port")
    raw_input_ports = list(dict.fromkeys(mido.get_input_names()))
    raw_output_ports = list(dict.fromkeys(mido.get_output_names()))
    diagnostics = app_state.midiports.get_rtp_diagnostics() if app_state.midiports else {}
    runtime_diagnostics = app_state.midiports.get_runtime_diagnostics() if app_state.midiports else {}
    actual_play_port = diagnostics.get("actual_play_port") or configured_play
    rtpmidi_network_diagnostics = get_rtpmidid_network_diagnostics(actual_play_port)
    rtp_autoconnect = app_state.usersettings.get_setting_value("rtp_autoconnect") if app_state.usersettings else "None"
    response = build_get_ports_response(
        raw_input_ports=raw_input_ports,
        raw_output_ports=raw_output_ports,
        configured_input=configured_input,
        configured_secondary_input=configured_secondary_input,
        configured_play=configured_play,
        midi_logging=app_state.usersettings.get_setting_value("midi_logging"),
        connected_ports=read_aconnect_listing(),
        rtp_diagnostics=diagnostics,
        runtime_diagnostics=runtime_diagnostics,
        rtpmidi_network_diagnostics=rtpmidi_network_diagnostics,
        rtp_autoconnect=rtp_autoconnect,
    )

    return jsonify(response)


@webinterface.route('/api/rtpmidi_peers', methods=['GET'])
def api_rtpmidi_peers():
    peers = get_rtpmidi_peers()
    return jsonify(peers)


@webinterface.route('/api/rtpmidi_connect', methods=['POST', 'GET'])
def api_rtpmidi_connect():
    payload = request.get_json(silent=True) or {}
    hostname = payload.get("hostname") or request.values.get("hostname")
    port = payload.get("port") or request.values.get("port", 5004)
    name = payload.get("name") or request.values.get("name")
    result = connect_rtpmidi_peer(hostname, port, name)
    if result.get("success"):
        if hostname and app_state.usersettings:
            app_state.usersettings.change_setting_value("reliable_midi_host", str(hostname))
        if app_state.midiports:
            app_state.midiports.reconnect_ports(force=True)
    status_code = 200 if result.get("success") else 400
    return jsonify(result), status_code


@webinterface.route('/api/rtpmidi_disconnect', methods=['POST', 'GET'])
def api_rtpmidi_disconnect():
    payload = request.get_json(silent=True) or {}
    peer_id = payload.get("peer_id") if payload.get("peer_id") is not None else request.values.get("peer_id")
    result = disconnect_rtpmidi_peer(peer_id)
    if result.get("success") and app_state.midiports:
        app_state.midiports.reconnect_ports(force=True)
    status_code = 200 if result.get("success") else 400
    return jsonify(result), status_code


@webinterface.route('/api/set_rtp_autoconnect', methods=['POST', 'GET'])
def api_set_rtp_autoconnect():
    payload = request.get_json(silent=True) or {}
    target = payload.get("target") or request.values.get("target", "None")
    target_str = str(target).strip()
    if app_state.usersettings:
        app_state.usersettings.change_setting_value("rtp_autoconnect", target_str)

    res = reconcile_rtpmidi_autoconnect(app_state.usersettings)
    if app_state.midiports:
        app_state.midiports.reconnect_ports(force=False)
    return jsonify(dict(res, target=target_str)), 200 if res.get('success') else 503


@webinterface.route('/api/get_runtime_diagnostics', methods=['GET'])
def get_runtime_diagnostics():
    rtp_diagnostics = app_state.midiports.get_rtp_diagnostics() if app_state.midiports else {}
    runtime_diagnostics = app_state.midiports.get_runtime_diagnostics() if app_state.midiports else {}
    state_info = app_state.state_manager.get_state_info() if app_state.state_manager else {}
    return jsonify(
        {
            "rtp_diagnostics": rtp_diagnostics,
            "runtime_diagnostics": runtime_diagnostics,
            "state_info": state_info,
        }
    )


@webinterface.route('/api/reset_runtime_diagnostics', methods=['POST', 'GET'])
def reset_runtime_diagnostics():
    if app_state.midiports:
        app_state.midiports.reset_runtime_diagnostics()
    return jsonify(success=True)


@webinterface.route('/api/switch_ports', methods=['GET'])
def switch_ports():
    mode = request.args.get('mode', '').strip().lower()
    if mode in ('bridge', 'learning', 'midi_mode'):
        currently_enabled = bool(getattr(app_state.midiports, 'learning_bridge_enabled', False))
        if hasattr(app_state.midiports, 'set_learning_bridge_mode'):
            app_state.midiports.set_learning_bridge_mode(not currently_enabled)
        return jsonify(
            success=True,
            learning_bridge_enabled=bool(getattr(app_state.midiports, 'learning_bridge_enabled', False)),
            reload_ports=True,
        )

    if getattr(app_state.midiports, 'learning_bridge_enabled', False):
        return jsonify(
            success=False,
            error="Active/Secondary port switching is disabled while Synthesia Learning Bridge mode is active.",
        ), 409

    active_port = app_state.usersettings.get_setting_value("input_port")
    secondary_port = app_state.usersettings.get_setting_value("secondary_input_port")
    app_state.midiports.change_port("inport", secondary_port, async_notice=True)
    app_state.usersettings.change_setting_value("secondary_input_port", active_port)
    app_state.usersettings.change_setting_value("input_port", secondary_port)
    fastColorWipe(app_state.ledstrip.strip, True, app_state.ledsettings)
    return jsonify(success=True, reload_ports=True)


def _select_sequence(value, reload_sequence):
    settings = app_state.ledsettings
    try:
        index = sequence_store.parse_index(value, "sequence", allow_zero=True)
        if index == 0:
            menu, ledstrip = settings.menu, settings.ledstrip
            settings.__init__(app_state.usersettings)
            settings.menu, settings.ledstrip = menu, ledstrip
            settings.sequence_active = False
        elif settings.set_sequence(index - 1, 0, raise_lookup_errors=True) is False:
            return jsonify(success=False, error="Invalid sequence data"), 500
    except sequence_store.SequenceInputError as error:
        return jsonify(success=False, error=str(error)), 404
    except sequence_store.SequenceFileError as error:
        return jsonify(success=False, error=str(error)), 500

    settings.incoming_setting_change = True
    return jsonify(success=True, reload_sequence=reload_sequence)


def _sequence_step_fields(settings):
    color_mode = settings.color_mode
    light_mode = settings.mode
    fields = {"color": color_mode, "light_mode": light_mode}
    speed_field = {"Fading": "fadingspeed", "Velocity": "velocity_speed", "Pedal": "pedal_speed"}.get(light_mode)
    if speed_field is not None:
        fields[speed_field] = getattr(settings, speed_field)

    if color_mode == "Single":
        fields.update(Red=settings.red, Green=settings.green, Blue=settings.blue)
    elif color_mode == "Multicolor":
        fields.update(
            (f"color_{index}", ", ".join(map(str, color)))
            for index, color in enumerate(settings.multicolor, 1)
        )
        fields.update(
            (f"color_range_{index}", ", ".join(map(str, note_range)))
            for index, note_range in enumerate(settings.multicolor_range, 1)
        )
    elif color_mode == "Rainbow":
        fields.update(Offset=settings.rainbow_offset, Scale=settings.rainbow_scale,
                      Timeshift=settings.rainbow_timeshift, Colormap=settings.rainbow_colormap)
    elif color_mode == "VelocityRainbow":
        fields.update(Offset=settings.velocityrainbow_offset, Scale=settings.velocityrainbow_scale,
                      Curve=settings.velocityrainbow_curve, Colormap=settings.velocityrainbow_colormap)
    elif color_mode == "Speed":
        for tag in ("speed_slowest", "speed_fastest"):
            color = getattr(settings, tag)
            fields.update((f"{tag}_{channel}", color[channel]) for channel in ("red", "green", "blue"))
        fields.update(speed_max_notes=settings.speed_max_notes,
                      speed_period_in_seconds=settings.speed_period_in_seconds)
    elif color_mode == "Gradient":
        for tag in ("gradient_start", "gradient_end"):
            color = getattr(settings, tag)
            fields.update((f"{tag}_{channel}", color[channel]) for channel in ("red", "green", "blue"))
    elif color_mode == "Scale":
        for tag in ("key_in_scale", "key_not_in_scale"):
            color = getattr(settings, tag)
            fields.update((f"{tag}_{channel}", color[channel]) for channel in ("red", "green", "blue"))
        fields["scale_key"] = settings.scale_key
    return fields


def _change_sequence_file(setting, value, second_value, reload_sequence, disable_sequence):
    response = {"success": True, "reload_sequence": reload_sequence}
    try:
        with sequence_store.edit() as document:
            if setting == "add_sequence":
                document.add_sequence()
            else:
                number = sequence_store.parse_index(value, "sequence")
                sequence = document.sequence(number)
                if setting in _SEQUENCE_SETTING_FIELDS:
                    document.set_setting(sequence, _SEQUENCE_SETTING_FIELDS[setting], second_value)
                elif setting == "remove_sequence":
                    document.remove_sequence(sequence)
                elif setting == "add_step":
                    response["set_sequence_step_number"] = document.add_step(sequence)
                    response["reload_steps_list"] = True
                else:
                    index = sequence_store.parse_index(second_value, "step", allow_zero=True)
                    step = document.step(sequence, index + 1)
                    if setting == "remove_step":
                        document.remove_step(sequence, step)
                    else:
                        document.replace_step(sequence, step, _sequence_step_fields(app_state.ledsettings))
                    response["reload_steps_list"] = True
    except sequence_store.SequenceInputError as error:
        return jsonify(success=False, error=str(error)), 400
    except sequence_store.SequenceFileError as error:
        return jsonify(success=False, error=str(error)), 500

    if disable_sequence == "true":
        app_state.ledsettings.sequence_active = False
    if setting not in _SEQUENCE_SETTING_FIELDS:
        app_state.ledsettings.incoming_setting_change = True
    return jsonify(response)


@webinterface.route('/api/get_sequences', methods=['GET'])
def get_sequences():
    try:
        names = sequence_store.read().names()
    except sequence_store.SequenceFileError:
        names = []
    return jsonify(sequences_list=names, sequence_number=app_state.ledsettings.sequence_number)


@webinterface.route('/api/get_steps_list', methods=['GET'])
def get_steps_list():
    try:
        number = sequence_store.parse_index(request.args.get("sequence"), "sequence")
        document = sequence_store.read()
        return jsonify(document.steps(document.sequence(number)))
    except sequence_store.SequenceInputError as error:
        return jsonify(success=False, error=str(error)), 404
    except sequence_store.SequenceFileError as error:
        return jsonify(success=False, error=str(error)), 500


@webinterface.route('/api/set_step_properties', methods=['GET'])
def set_step_properties():
    sequence = request.args.get("sequence")
    step = request.args.get("step")
    try:
        sequence_store.parse_index(sequence, "sequence", allow_zero=True)
        sequence_store.parse_index(step, "step", allow_zero=True)
        if app_state.ledsettings.set_sequence(sequence, step, True, raise_lookup_errors=True) is False:
            return jsonify(success=False, error="Invalid sequence data"), 500
    except sequence_store.SequenceInputError as error:
        return jsonify(success=False, error=str(error)), 404
    except sequence_store.SequenceFileError as error:
        return jsonify(success=False, error=str(error)), 500
    app_state.ledsettings.incoming_setting_change = True
    return jsonify(success=True)


@webinterface.route('/api/get_wifi_list', methods=['GET'])
def get_wifi_list():
    wifi_list = app_state.platform.get_wifi_networks()
    success, wifi_ssid, address = app_state.platform.get_current_connections()

    response = {"wifi_list": wifi_list,
                "connected_wifi": wifi_ssid,
                "connected_wifi_address": address}
    return jsonify(response)

@webinterface.route('/api/get_local_address', methods=['GET'])
def get_local_address():
    result = app_state.platform.get_local_address()
    if result["success"]:
        return jsonify({
            "success": True,
            "local_address": result["local_address"],
            "ip_address": result["ip_address"]
        })
    else:
        return jsonify({
            "success": False,
            "error": result["error"]
        }), 500

@webinterface.route('/api/change_local_address', methods=['POST'])
def change_local_address():
    new_name = request.json.get('new_name')
    if not new_name:
        return jsonify({"success": False, "error": "No name provided"}), 400

    try:
        success = app_state.platform.change_local_address(new_name)
        if success:
            return jsonify({"success": True, "new_address": f"{new_name}.local"})
        else:
            return jsonify({"success": False, "error": "Failed to change address"}), 500
    except ValueError as e:
        return jsonify({"success": False, "error": str(e)}), 400


@webinterface.route('/api/get_logs', methods=['GET'])
def get_logs():
    last_logs = request.args.get('last_logs')
    return get_last_logs(last_logs)

@webinterface.route('/api/get_colormap_gradients', methods=['GET'])
def get_colormap_gradients():
    # Ensure previews exist for all loaded gradients (lightweight operation)
    try:
        cmap.ensure_colormap_previews()
    except Exception as e:
        logger.warning(f"Failed to refresh colormap previews: {e}")
    return jsonify(cmap.colormaps_preview)

# ---------------------- Profiles & Highscores API ----------------------
@webinterface.route('/api/get_profiles', methods=['GET'])
def api_get_profiles():
    if app_state.profile_manager is None:
        return jsonify({"profiles": []})
    profiles = app_state.profile_manager.get_profiles()
    return jsonify({"profiles": profiles})

@webinterface.route('/api/create_profile', methods=['POST'])
def api_create_profile():
    if app_state.profile_manager is None:
        abort(500, description="Profile manager not initialized")
    data = request.get_json(silent=True) or {}
    name = data.get('name', '').strip()
    if not name:
        return jsonify(success=False, error="Name required"), 400
    try:
        profile_id = app_state.profile_manager.create_profile(name)
    except SongFileError as error:
        return _song_error(error)
    except MutationBlockedError as error:
        return _song_error(error, 503)
    except ValueError as ve:
        return jsonify(success=False, error=str(ve)), 400
    except Exception as e:
        logger.warning(f"Failed creating profile: {e}")
        return jsonify(success=False, error="Internal error"), 500
    return jsonify(success=True, profile={"id": profile_id, "name": name})

@webinterface.route('/api/delete_profile', methods=['POST'])
def api_delete_profile():
    if app_state.profile_manager is None:
        abort(500, description="Profile manager not initialized")
    data = request.get_json(silent=True) or {}
    try:
        profile_id = int(data.get('profile_id'))
    except (TypeError, ValueError):
        return jsonify(success=False, error="profile_id must be integer"), 400
    try:
        app_state.profile_manager.delete_profile(profile_id)
        # If the deleted profile was the current one, clear it
        if getattr(app_state, 'current_profile_id', None) == profile_id:
            app_state.current_profile_id = None
        return jsonify(success=True)
    except SongFileError as error:
        return _song_error(error)
    except MutationBlockedError as error:
        return _song_error(error, 503)
    except Exception as e:
        logger.warning(f"Failed deleting profile {profile_id}: {e}")
        return jsonify(success=False, error="Internal error"), 500

@webinterface.route('/api/get_highscores', methods=['GET'])
def api_get_highscores():
    if app_state.profile_manager is None:
        abort(500, description="Profile manager not initialized")
    profile_id = request.args.get('profile_id')
    if not profile_id:
        return jsonify(success=False, error="profile_id required"), 400
    try:
        profile_id = int(profile_id)
    except ValueError:
        return jsonify(success=False, error="profile_id must be integer"), 400
    highscores = app_state.profile_manager.get_highscores(profile_id)
    return jsonify(success=True, highscores=highscores)

@webinterface.route('/api/update_highscore', methods=['POST'])
def api_update_highscore():
    if app_state.profile_manager is None:
        abort(500, description="Profile manager not initialized")
    data = request.get_json(silent=True) or {}
    try:
        profile_id = int(data.get('profile_id'))
        song_name = data.get('song_name', '')
        new_score = int(data.get('score'))
    except (TypeError, ValueError):
        return jsonify(success=False, error="Invalid payload"), 400
    try:
        with catalog_lock:
            song_name = validate_song_filename(song_name, allowed_extensions={"mid"})
            binding = capture_song_binding(Path(app_state.profile_manager.songs_dir).absolute() / song_name)
            changed = app_state.profile_manager.update_highscore(
                profile_id, song_name, new_score, song_binding=binding)
    except SongFileError as error:
        return _song_error(error)
    except MutationBlockedError as error:
        return _song_error(error, 503)
    return jsonify(success=True, updated=changed)

# ========== Port Manager Helper Functions ==========

def configured_ports_missing_from_available(available_ports, *configured_ports):
    ports = set(available_ports or [])
    missing = []
    for configured_port in configured_ports:
        if not configured_port or configured_port == "default" or is_port_disabled(configured_port):
            continue
        if configured_port not in ports and configured_port not in missing:
            missing.append(configured_port)
    return missing


def build_get_ports_response(
    *,
    raw_input_ports,
    raw_output_ports,
    configured_input,
    configured_secondary_input,
    configured_play,
    midi_logging,
    connected_ports,
    rtp_diagnostics,
    runtime_diagnostics,
    rtpmidi_network_diagnostics=None,
    rtp_autoconnect=None,
):
    raw_input_ports = list(dict.fromkeys(raw_input_ports or []))
    raw_output_ports = list(dict.fromkeys(raw_output_ports or []))
    input_ports = filter_valid_input_ports(raw_input_ports)
    output_ports = filter_valid_output_ports(
        raw_output_ports,
        available_inputs=raw_input_ports,
        preferred_port=configured_play,
    )
    rtp_diagnostics = dict(rtp_diagnostics or {})
    network_diagnostics = dict(rtpmidi_network_diagnostics or {})
    rtp_diagnostics.update(network_diagnostics)

    response = {
        "ports_list": input_ports,  # legacy alias for existing UI paths
        "input_ports": input_ports,
        "output_ports": output_ports,
        "input_port": configured_input,
        "secondary_input_port": configured_secondary_input,
        "play_port": configured_play,
        "rtp_autoconnect": str(rtp_autoconnect or "None"),
        "unavailable_configured_input_ports": configured_ports_missing_from_available(
            input_ports,
            configured_input,
            configured_secondary_input,
        ),
        "unavailable_configured_output_ports": configured_ports_missing_from_available(
            output_ports,
            configured_play,
        ),
        "actual_input_port": rtp_diagnostics.get("actual_input_port"),
        "actual_play_port": rtp_diagnostics.get("actual_play_port"),
        "connected_ports": connected_ports,
        "midi_logging": str(midi_logging),
        "rtp_diagnostics": rtp_diagnostics,
        "runtime_diagnostics": runtime_diagnostics or {},
    }
    response.update(network_diagnostics)
    return response


def parse_aconnect_ports(output, port_type="input"):
    """
    Parse aconnect output to extract port information.
    Returns a list of dicts with port info: {id, client_id, port_id, name, full_name}
    """
    ports = []
    current_client = None
    current_client_name = ""
    
    for line in output.split('\n'):
        line = line.strip()
        
        # Match client lines: "client 20: 'Midi Through' [type=kernel]"
        client_match = re.match(r"client (\d+):\s+'([^']+)'", line)
        if client_match:
            current_client = client_match.group(1)
            current_client_name = client_match.group(2)
            
            # Skip system/meta clients that should not be user-connectable in the graph.
            if current_client == "0" or "Through" in current_client_name:
                current_client = None
            continue
        
        # Match port lines: "    0 'Midi Through Port-0'"
        if current_client and line and not line.startswith('client'):
            port_match = re.match(r"(\d+)\s+'([^']+)'", line)
            if port_match:
                port_id = port_match.group(1)
                port_name = port_match.group(2)
                if is_fake_rtp_port(f"{current_client_name}:{port_name.strip()}"):
                    continue
                full_id = f"{current_client}:{port_id}"
                
                ports.append({
                    'id': full_id,
                    'client_id': current_client,
                    'port_id': port_id,
                    'name': port_name,
                    'client_name': current_client_name,
                    'full_name': f"{current_client_name} - {port_name}"
                })
    
    return ports


def parse_aconnect_connections(output):
    """
    Parse aconnect -l output to extract current connections.
    Returns a list of dicts: {source, destination, source_name, dest_name}
    """
    connections = []
    current_client = None
    current_port = None
    current_client_name = ""
    current_port_name = ""
    
    for line in output.split('\n'):
        line_stripped = line.strip()
        
        # Match client lines
        client_match = re.match(r"client (\d+):\s+'([^']+)'", line_stripped)
        if client_match:
            current_client = client_match.group(1)
            current_client_name = client_match.group(2)
            current_port = None
            continue
        
        # Match port lines with connections: "    0 'port name'"
        if current_client and line.startswith('    ') and not line.startswith('\t'):
            port_match = re.match(r"\s+(\d+)\s+'([^']+)'", line)
            if port_match:
                current_port = port_match.group(1)
                current_port_name = port_match.group(2)
                continue
        
        # Match connection lines: "\tConnecting To: 130:0" or "\tConnecting To: 130:0, 131:0, 132:0"
        if current_client and current_port and '\t' in line:
            # Only process "Connecting To:" to avoid duplicates
            if "Connecting To:" in line:
                # Find all port connections in the line (handles multiple connections)
                conn_matches = re.findall(r"(\d+):(\d+)", line_stripped)
                source_id = f"{current_client}:{current_port}"
                
                for conn_match in conn_matches:
                    dest_id = f"{conn_match[0]}:{conn_match[1]}"
                    connections.append({
                        'source': source_id,
                        'destination': dest_id,
                        'source_name': f"{current_client_name} - {current_port_name}",
                    })
    
    return connections


def get_all_available_ports():
    """
    Get all available MIDI input and output ports.
    Returns dict with 'inputs' and 'outputs' lists.
    """
    try:
        input_output = subprocess.check_output(["aconnect", "-l"], text=True)
        input_ports = subprocess.check_output(["aconnect", "-i", "-l"], text=True)
        output_ports = subprocess.check_output(["aconnect", "-o", "-l"], text=True)
        
        return {
            'inputs': parse_aconnect_ports(input_ports, "input"),
            'outputs': parse_aconnect_ports(output_ports, "output"),
            'all': parse_aconnect_ports(input_output, "all")
        }
    except subprocess.CalledProcessError as e:
        return {'inputs': [], 'outputs': [], 'all': []}


def get_all_current_connections():
    """
    Get all current MIDI port connections.
    Returns list of connection dicts.
    """
    try:
        output = subprocess.check_output(["aconnect", "-l"], text=True)
        return parse_aconnect_connections(output)
    except subprocess.CalledProcessError:
        return []


def create_midi_port_connection(source, destination):
    """
    Create a connection between two MIDI ports.
    Args:
        source: Source port in format "client:port" (e.g., "20:0")
        destination: Destination port in format "client:port"
    Returns:
        True if successful, False otherwise
    """
    try:
        result = subprocess.call(["aconnect", source, destination])
        return result == 0
    except Exception as e:
        print(f"Error creating connection: {e}")
        return False


def delete_midi_port_connection(source, destination):
    """
    Delete a connection between two MIDI ports.
    Args:
        source: Source port in format "client:port"
        destination: Destination port in format "client:port"
    Returns:
        True if successful, False otherwise
    """
    try:
        result = subprocess.call(["aconnect", "-d", source, destination])
        return result == 0
    except Exception as e:
        print(f"Error deleting connection: {e}")
        return False


# ========== Port Connection API Endpoints ==========

@webinterface.route('/api/get_available_ports', methods=['GET'])
def get_available_ports():
    """Get all available MIDI ports (inputs and outputs)"""
    ports = get_all_available_ports()
    return jsonify(ports)


@webinterface.route('/api/get_port_connections', methods=['GET'])
def get_port_connections():
    """Get all current MIDI port connections"""
    connections = get_all_current_connections()
    return jsonify({'connections': connections})


@webinterface.route('/api/create_port_connection', methods=['POST'])
def create_port_connection():
    """Create a connection between two MIDI ports"""
    data = request.get_json()
    source = data.get('source')
    destination = data.get('destination')
    
    if not source or not destination:
        return jsonify({'success': False, 'error': 'Missing source or destination'}), 400
    
    # Prevent self-connection
    if source == destination:
        return jsonify({'success': False, 'error': 'Cannot connect a port to itself'}), 400
    
    success = create_midi_port_connection(source, destination)
    return jsonify({'success': success})


@webinterface.route('/api/delete_port_connection', methods=['POST'])
def delete_port_connection():
    """Delete a connection between two MIDI ports"""
    data = request.get_json()
    source = data.get('source')
    destination = data.get('destination')
    
    if not source or not destination:
        return jsonify({'success': False, 'error': 'Missing source or destination'}), 400
    
    success = delete_midi_port_connection(source, destination)
    return jsonify({'success': success})


# Track currently selected profile on the backend for use by learning logic
@webinterface.route('/api/set_current_profile', methods=['POST'])
def api_set_current_profile():
    data = request.get_json(silent=True) or {}
    pid = data.get('profile_id')
    try:
        app_state.current_profile_id = int(pid) if pid is not None and pid != '' else None
    except (TypeError, ValueError):
        return jsonify(success=False, error="profile_id must be integer or empty"), 400
    return jsonify(success=True, profile_id=app_state.current_profile_id)

@webinterface.route('/api/get_current_profile', methods=['GET'])
def api_get_current_profile():
    return jsonify(success=True, profile_id=app_state.current_profile_id)
# Presets API
PRESETS_DIR = "config/presets"

# LED settings that should be included in presets (Color Modes, Light Modes, Brightness only)
LED_SETTINGS_ALLOWLIST = {
    # Color Mode Settings
    'color_mode', 'red', 'green', 'blue',
    'rainbow_offset', 'rainbow_scale', 'rainbow_timeshift', 'rainbow_colormap',
    'velocityrainbow_offset', 'velocityrainbow_scale', 'velocityrainbow_curve', 'velocityrainbow_colormap',
    'multicolor', 'multicolor_range', 'multicolor_iteration',
    'gradient_start_red', 'gradient_start_green', 'gradient_start_blue',
    'gradient_end_red', 'gradient_end_green', 'gradient_end_blue',
    'key_in_scale_red', 'key_in_scale_green', 'key_in_scale_blue',
    'key_not_in_scale_red', 'key_not_in_scale_green', 'key_not_in_scale_blue',
    'scale_key',
    'speed_slowest_red', 'speed_slowest_green', 'speed_slowest_blue',
    'speed_fastest_red', 'speed_fastest_green', 'speed_fastest_blue',
    'speed_max_notes', 'speed_period_in_seconds',
    # Light Mode Settings
    'mode', 'fadingspeed', 'velocity_speed', 'pedal_speed',
    'pulse_animation_speed', 'pulse_animation_distance', 'pulse_flicker_strength', 'pulse_flicker_speed',
    'fadepedal_notedrop',
    # Brightness Settings
    'backlight_brightness', 'backlight_brightness_percent',
    'led_animation_brightness_percent',
    # Other LED Settings
    'backlight_red', 'backlight_green', 'backlight_blue',
    'adjacent_mode', 'adjacent_red', 'adjacent_green', 'adjacent_blue',
    'led_animation', 'led_animation_delay', 'led_animation_speed',
    'animation_speed_slow', 'animation_speed_medium', 'animation_speed_fast',
    'led_gamma',
    'sequence_active'
}

@webinterface.route('/api/presets', methods=['GET'])
def list_presets():
    files = glob.glob(os.path.join(PRESETS_DIR, "*.xml"))
    presets = [os.path.basename(f) for f in files]
    presets.sort()
    return jsonify(success=True, presets=presets)

@webinterface.route('/api/presets', methods=['POST'])
def save_preset():
    data = request.get_json()
    name = data.get('name')
    if not name:
        return jsonify(success=False, error="Name is required")
    
    if not name.endswith('.xml'):
        name += '.xml'
        
    # Sanitize name
    name = os.path.basename(name)
    path = os.path.join(PRESETS_DIR, name)
    
    # Ensure presets directory exists
    try:
        if not os.path.exists(PRESETS_DIR):
            os.makedirs(PRESETS_DIR, exist_ok=True)
    except Exception as e:
        return jsonify(success=False, error=f"Failed to create directory: {e}")
    
    try:
        # Ensure pending changes are written to disk
        app_state.usersettings.save_changes()
        
        # Load current settings
        current_tree = ET.parse("config/settings.xml")
        current_root = current_tree.getroot()
        
        # Create new preset XML with only LED settings
        preset_root = ET.Element("settings")
        
        # Copy only LED settings from current settings
        for elem in current_root:
            if elem.tag in LED_SETTINGS_ALLOWLIST:
                # Create a copy of the element
                new_elem = ET.SubElement(preset_root, elem.tag)
                new_elem.text = elem.text
                
        # Write the minimal preset file
        preset_tree = ET.ElementTree(preset_root)
        preset_tree.write(path)
        
        return jsonify(success=True)
    except Exception as e:
        return jsonify(success=False, error=str(e))

@webinterface.route('/api/presets/load', methods=['POST'])
def load_preset():
    data = request.get_json()
    name = data.get('name')
    if not name:
        return jsonify(success=False, error="Name is required")
        
    path = os.path.join(PRESETS_DIR, os.path.basename(name))
    if not os.path.exists(path):
        return jsonify(success=False, error="Preset not found")
        
    try:
        # Load preset
        preset_tree = ET.parse(path)
        preset_root = preset_tree.getroot()
        
        # Load current settings
        current_tree = ET.parse("config/settings.xml")
        current_root = current_tree.getroot()
        
        # Helper to find or create element in current root
        def get_or_create(root, tag):
            elem = root.find(tag)
            if elem is None:
                elem = ET.SubElement(root, tag)
            return elem
            
        # Update only LED settings from preset
        for preset_elem in preset_root:
            # Only update settings that are in the LED allowlist
            if preset_elem.tag in LED_SETTINGS_ALLOWLIST:
                current_elem = get_or_create(current_root, preset_elem.tag)
                current_elem.text = preset_elem.text
            
        current_tree.write("config/settings.xml")
        
        # Reload application state
        reload_app_state()
        
        return jsonify(success=True)
    except Exception as e:
        logger.error(f"Error loading preset: {e}")
        return jsonify(success=False, error=str(e))

@webinterface.route('/api/presets/delete', methods=['POST'])
def delete_preset():
    data = request.get_json()
    name = data.get('name')
    if not name:
        return jsonify(success=False, error="Name is required")
        
    path = os.path.join(PRESETS_DIR, os.path.basename(name))
    if os.path.exists(path):
        os.remove(path)
        return jsonify(success=True)
    return jsonify(success=False, error="Preset not found")

@webinterface.route('/api/presets/rename', methods=['POST'])
def rename_preset():
    data = request.get_json()
    old_name = data.get('old_name')
    new_name = data.get('new_name')
    
    if not old_name or not new_name:
        return jsonify(success=False, error="Both names required")
        
    if not new_name.endswith('.xml'):
        new_name += '.xml'
        
    old_path = os.path.join(PRESETS_DIR, os.path.basename(old_name))
    new_path = os.path.join(PRESETS_DIR, os.path.basename(new_name))
    
    if os.path.exists(old_path):
        if os.path.exists(new_path):
             return jsonify(success=False, error="New name already exists")
        os.rename(old_path, new_path)
        return jsonify(success=True)
    return jsonify(success=False, error="Preset not found")

@webinterface.route('/api/presets/upload', methods=['POST'])
def upload_preset():
    if 'file' not in request.files:
        return jsonify(success=False, error="No file part")
    file = request.files['file']
    if file.filename == '':
        return jsonify(success=False, error="No selected file")
    if file and file.filename.endswith('.xml'):
        filename = os.path.basename(file.filename)
        
        # Ensure presets directory exists
        try:
            if not os.path.exists(PRESETS_DIR):
                os.makedirs(PRESETS_DIR, exist_ok=True)
        except Exception as e:
            return jsonify(success=False, error=f"Failed to create directory: {e}")
            
        file.save(os.path.join(PRESETS_DIR, filename))
        return jsonify(success=True)
    return jsonify(success=False, error="Invalid file type")

@webinterface.route('/api/presets/download', methods=['GET'])
def download_preset():
    name = request.args.get('name')
    if not name:
        return abort(404)
    path = os.path.join(PRESETS_DIR, os.path.basename(name))
    if os.path.exists(path):
        return send_file(path, as_attachment=True)
    return abort(404)

def reload_app_state():
    from lib.usersettings import UserSettings
    
    # Reload UserSettings
    app_state.usersettings = UserSettings()
    
    # Update existing LedSettings object properties instead of creating new one
    # This ensures VisualizerApp.ci.ledsettings still references the same object
    ls = app_state.ledsettings
    
    # Update usersettings reference and reload all settings
    ls.usersettings = app_state.usersettings
    ls.reload_settings()
    
    # Trigger color mode refresh in VisualizerApp main loop
    ls.incoming_setting_change = True
    
    # Update component references to use new UserSettings and LedSettings instances
    app_state.ledstrip.usersettings = app_state.usersettings
    app_state.ledstrip.ledsettings = app_state.ledsettings
    
    app_state.menu.usersettings = app_state.usersettings
    app_state.menu.ledsettings = app_state.ledsettings
    
    # Update menu multicolor if it exists
    if hasattr(ls, 'menu') and ls.menu:
        ls.menu.update_multicolor(ls.multicolor)
    
    app_state.midiports.usersettings = app_state.usersettings
    
    if hasattr(app_state, 'learning') and app_state.learning:
        app_state.learning.usersettings = app_state.usersettings
        app_state.learning.ledsettings = app_state.ledsettings


@webinterface.route('/api/set_practice_active', methods=['POST'])
def set_practice_active():
    """Set the practice_active flag to enable/disable websocket MIDI priority."""
    try:
        data = request.get_json()
        if data and 'active' in data:
            app_state.practice_active = bool(data['active'])
            logger.info(f"Practice mode {'activated' if app_state.practice_active else 'deactivated'}")
            return jsonify(success=True, practice_active=app_state.practice_active)
        else:
            return jsonify(success=False, error="Missing 'active' parameter"), 400
    except Exception as e:
        logger.error(f"Error setting practice active: {e}")
        return jsonify(success=False, error=str(e)), 500


@webinterface.route('/api/clear_websocket_midi_queue', methods=['POST'])
def clear_websocket_midi_queue():
    """Clear the websocket MIDI queue."""
    try:
        if app_state.midiports:
            app_state.midiports.clear_websocket_midi_queue()
            logger.info("Websocket MIDI queue cleared")
            return jsonify(success=True)
        else:
            return jsonify(success=False, error="midiports not available"), 500
    except Exception as e:
        logger.error(f"Error clearing websocket MIDI queue: {e}")
        return jsonify(success=False, error=str(e)), 500


PRACTICE_BACKUP_FOLDER = "config/practice-backup"

@webinterface.route('/api/save_practice_backup', methods=['POST'])
def save_practice_backup():
    import time
    try:
        if not os.path.exists(PRACTICE_BACKUP_FOLDER):
            os.makedirs(PRACTICE_BACKUP_FOLDER)

        data = request.json
        if not data:
            return jsonify(success=False, error="No data received")

        backup_data = data.get('data')
        config = data.get('config', {})
        
        if not backup_data:
             return jsonify(success=False, error="No backup data received")

        timestamp = config.get('timestamp', int(time.time() * 1000))
        is_auto = config.get('isAuto', False)
        backup_type = "auto" if is_auto else "manual"
        
        filename = f"practice_backup_{timestamp}_{backup_type}.json"
        filepath = os.path.join(PRACTICE_BACKUP_FOLDER, filename)
        
        with open(filepath, 'w') as f:
            json.dump(data, f)

        # Retention policy
        retention_count = config.get('retentionCount', 5)
        if is_auto:
            files = glob.glob(os.path.join(PRACTICE_BACKUP_FOLDER, "practice_backup_*_*.json"))
            
            def get_timestamp(f):
                try:
                    parts = os.path.basename(f).split('_')
                    return int(parts[2])
                except:
                    return 0
            
            files.sort(key=get_timestamp)
            
            auto_files = [f for f in files if "_auto.json" in f]
            while len(auto_files) > retention_count:
                oldest = auto_files.pop(0)
                try:
                    os.remove(oldest)
                except OSError as e:
                    logger.error(f"Error deleting old backup {oldest}: {e}")

        return jsonify(success=True, id=filename)
    except Exception as e:
        logger.error(f"Error saving practice backup: {e}")
        return jsonify(success=False, error=str(e))

@webinterface.route('/api/get_practice_backup_list', methods=['GET'])
def get_practice_backup_list():
    try:
        if not os.path.exists(PRACTICE_BACKUP_FOLDER):
             return jsonify(success=True, data=[])

        backups = []
        files = glob.glob(os.path.join(PRACTICE_BACKUP_FOLDER, "practice_backup_*_*.json"))
        
        for f in files:
            try:
                basename = os.path.basename(f)
                parts = basename.split('_')
                timestamp = int(parts[2])
                type_part = parts[3].replace('.json', '')
                is_auto = (type_part == 'auto')
                size = os.path.getsize(f)
                
                backups.append({
                    "id": basename,
                    "timestamp": timestamp,
                    "isAuto": is_auto,
                    "size": size
                })
            except Exception as e:
                logger.error(f"Error parsing backup file {f}: {e}")
                continue
                
        # Sort by timestamp descending
        backups.sort(key=lambda x: x['timestamp'], reverse=True)
        
        return jsonify(success=True, data=backups)
    except Exception as e:
        logger.error(f"Error listing practice backups: {e}")
        return jsonify(success=False, error=str(e))

@webinterface.route('/api/get_practice_backup', methods=['GET'])
def get_practice_backup():
    backup_id = request.args.get('id')
    if not backup_id:
        return jsonify(success=False, error="No backup ID provided")
        
    try:
        # Sanitize backup_id to prevent directory traversal
        if os.path.sep in backup_id or '..' in backup_id:
             return jsonify(success=False, error="Invalid backup ID")
             
        filepath = os.path.join(PRACTICE_BACKUP_FOLDER, backup_id)
        if not os.path.exists(filepath):
             return jsonify(success=False, error="Backup not found")
             
        with open(filepath, 'r') as f:
            data = json.load(f)
            
        return jsonify(success=True, data=data.get('data'))
    except Exception as e:
        logger.error(f"Error retrieving practice backup: {e}")
        return jsonify(success=False, error=str(e))

