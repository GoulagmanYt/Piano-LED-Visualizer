from contextlib import closing
import io
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tarfile

import pytest

from scripts import reliable_update


@pytest.fixture(autouse=True)
def isolate_service_drop_in(tmp_path, monkeypatch):
    monkeypatch.setattr(reliable_update, "SERVICE_DROP_IN", tmp_path / "systemd/90-plv-update.conf", raising=False)


def git(project, *args):
    return subprocess.run(
        ["git", "-C", str(project), *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def init_repo(project):
    project.mkdir()
    git(project, "init")
    git(project, "config", "user.email", "tests@example.invalid")
    git(project, "config", "user.name", "Tests")
    (project / "config").mkdir()
    (project / "lib").mkdir()
    (project / "webinterface").mkdir()
    (project / "visualizer.py").write_text("print('ok')\n", encoding="utf-8")
    (project / "requirements.txt").write_text("", encoding="utf-8")
    (project / "lib/platform.py").write_text("VALUE = 1\n", encoding="utf-8")
    (project / "webinterface/views_api.py").write_text("VALUE = 1\n", encoding="utf-8")
    (project / "config/sequences.xml").write_text("<sequences/>\n", encoding="utf-8")
    git(project, "add", ".")
    git(project, "commit", "-m", "initial")


def create_update_fixture(tmp_path, compatibility_probe=False):
    source = tmp_path / "source"
    init_repo(source)
    if compatibility_probe:
        from lib import sequence_store

        scripts = source / "scripts"
        scripts.mkdir()
        (source / "lib/activation_guard.py").write_text("# Guard supported by this test release\n")
        (source / "lib/sequence_store.py").write_bytes(Path(sequence_store.__file__).read_bytes())
        (scripts / "reliable_update.py").write_text(
            "from pathlib import Path\n"
            "import sqlite3\n"
            "import sys\n"
            "assert sys.argv[1] == '--check-compatibility'\n"
            "assert Path('Songs/renamed.mid').read_bytes() == b'new song'\n"
            "assert not Path('Songs/original.mid').exists()\n"
            "with sqlite3.connect('profiles.db') as db:\n"
            "    assert db.execute('SELECT song, tempo FROM profile').fetchall() == [('renamed.mid', 81)]\n"
            "Path('Songs/probe-only.mid').write_bytes(b'copy')\n"
        )
        git(source, "add", ".")
        git(source, "commit", "--amend", "--no-edit")
    git(source, "branch", "-M", "master")
    previous_revision = git(source, "rev-parse", "HEAD")

    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", str(remote)], check=True, capture_output=True)
    git(source, "remote", "add", "origin", str(remote))
    git(source, "push", "-u", "origin", "master")

    project = tmp_path / "installed"
    subprocess.run(["git", "clone", "--branch", "master", str(remote), str(project)], check=True, capture_output=True)
    (project / "config/sequences.xml").write_text("<user-sequences/>\n", encoding="utf-8")

    (source / "visualizer.py").write_text("print('new release')\n", encoding="utf-8")
    git(source, "add", "visualizer.py")
    git(source, "commit", "-m", "new release")
    git(source, "push", "origin", "master")
    target_revision = git(source, "rev-parse", "HEAD")
    return project, remote, previous_revision, target_revision


def isolate_system_commands(monkeypatch):
    real_run = reliable_update.run

    def fake_run(command, **kwargs):
        if command[0] == "systemctl":
            output = ""
            if command[1] == "show":
                output = "ActiveState=inactive\nMainPID=0\nControlPID=0\nKillMode=control-group\nControlGroup=\n"
            return subprocess.CompletedProcess(command, 0, output, "")
        return real_run(command, **kwargs)

    monkeypatch.setattr(reliable_update, "run", fake_run)
    monkeypatch.setattr(reliable_update, "install_requirements", lambda requirements: None)


@pytest.mark.parametrize("elements, compatible", [
    ("<sequence_1/><sequence_2/>", True),
    ("<sequence_2/>", False),
])
def test_downgrade_checks_sequences_with_runtime_reader(tmp_path, elements, compatible):
    config = tmp_path / "config"
    config.mkdir()
    (config / "sequences.xml").write_text(f"<sequences>{elements}</sequences>", encoding="utf-8")

    if compatible:
        reliable_update.verify_data_compatibility(tmp_path)
    else:
        with pytest.raises(reliable_update.UpdateError, match="Invalid sequence numbering"):
            reliable_update.verify_data_compatibility(tmp_path)


def test_activation_marker_fails_closed(tmp_path):
    from lib.activation_guard import (
        MutationBlockedError, ensure_mutations_allowed, startup_writes_allowed, validation_active,
    )

    assert not validation_active(tmp_path)
    assert startup_writes_allowed(tmp_path)
    ensure_mutations_allowed(tmp_path)
    (tmp_path / ".plv-update-validation.json").write_text("unreadable record")
    assert validation_active(tmp_path)
    assert not startup_writes_allowed(tmp_path)
    with pytest.raises(MutationBlockedError):
        ensure_mutations_allowed(tmp_path)


def test_activation_startup_writes_require_current_token(tmp_path, monkeypatch):
    from lib.activation_guard import startup_writes_allowed, validation_active

    marker = tmp_path / ".plv-update-validation.json"
    record = {"version": 1, "phase": "validating", "activation_id": "current"}
    marker.write_text(json.dumps(record))
    monkeypatch.setenv("PLV_UPDATE_ACTIVATION", "previous")
    assert not startup_writes_allowed(tmp_path)
    monkeypatch.setenv("PLV_UPDATE_ACTIVATION", "current")
    assert startup_writes_allowed(tmp_path)
    assert validation_active(tmp_path)
    marker.write_text(json.dumps({**record, "phase": "quiescing"}))
    assert not startup_writes_allowed(tmp_path)


def test_health_must_come_from_the_running_visualizer(tmp_path, monkeypatch):
    replies = iter([
        {"success": True, "service": "piano-led-visualizer", "pid": 410},
        {"success": True, "service": "piano-led-visualizer", "pid": 411},
    ])
    checked = []

    class Response(io.BytesIO):
        status = 200

    def request(url, timeout):
        payload = next(replies)
        checked.append(payload["pid"])
        return Response(json.dumps(payload).encode())

    def systemctl(command, **kwargs):
        stdout = "411\n" if "show" in command else ""
        return subprocess.CompletedProcess(command, 0, stdout, "")

    monkeypatch.setattr(reliable_update, "urlopen", request)
    monkeypatch.setattr(reliable_update, "run", systemctl)
    monkeypatch.setattr(reliable_update.time, "sleep", lambda _: None)
    assert reliable_update.wait_for_health(tmp_path, timeout=1)
    assert checked == [410, 411]


def test_backup_round_trip_restores_persistent_data(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    (project / "config/presets").mkdir(parents=True)
    (project / "Songs").mkdir()
    settings = project / "config/settings.xml"
    preset = project / "config/presets/custom.xml"
    profile = project / "profiles.db"
    song = project / "Songs/user-song.mid"
    settings.write_text("before", encoding="utf-8")
    preset.write_text("preset", encoding="utf-8")
    with closing(sqlite3.connect(profile)) as db, db:
        db.execute("CREATE TABLE profiles (name TEXT)")
        db.execute("INSERT INTO profiles VALUES ('before')")
    original_database = profile.read_bytes()
    song.write_bytes(b"midi")

    backup = reliable_update.create_backup(project, tmp_path / "backups", "a" * 40)
    settings.write_text("after", encoding="utf-8")
    preset.unlink()
    profile.unlink()
    song.unlink()
    (project / "Songs/new-candidate-song.mid").write_bytes(b"new")
    (project / "data").mkdir()
    (project / "data/candidate-only").write_bytes(b"new")
    reliable_update.restore_backup(project, backup)

    assert settings.read_text(encoding="utf-8") == "before"
    assert preset.read_text(encoding="utf-8") == "preset"
    assert profile.read_bytes() == original_database
    assert song.read_bytes() == b"midi"
    assert sorted(path.name for path in song.parent.iterdir()) == [song.name]
    assert not (project / "data").exists()


def test_restore_rejects_path_traversal(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    archive_path = tmp_path / "bad.tar.gz"
    with tarfile.open(archive_path, "w:gz") as archive:
        content = b"unsafe"
        member = tarfile.TarInfo("../outside.txt")
        member.size = len(content)
        archive.addfile(member, io.BytesIO(content))

    with pytest.raises(reliable_update.UpdateError, match="Unsafe backup member"):
        reliable_update.restore_backup(project, archive_path)
    assert not (tmp_path / "outside.txt").exists()


def test_backup_space_check_rejects_insufficient_disk(tmp_path, monkeypatch):
    project = tmp_path / "project"
    (project / "Songs").mkdir(parents=True)
    (project / "Songs/large.mid").write_bytes(b"x" * 1024)
    usage = reliable_update.shutil._ntuple_diskusage(total=2048, used=2048, free=0)
    monkeypatch.setattr(reliable_update.shutil, "disk_usage", lambda path: usage)

    with pytest.raises(reliable_update.UpdateError, match="Not enough space"):
        reliable_update.ensure_backup_space(project, tmp_path / "backups")


def test_changed_source_files_allows_persistent_config_only(tmp_path):
    project = tmp_path / "repo"
    init_repo(project)
    (project / "config/sequences.xml").write_text("<changed/>\n", encoding="utf-8")
    assert reliable_update.changed_source_files(project) == []

    (project / "Songs").mkdir()
    (project / "Songs/example.mid").write_bytes(b"midi")
    git(project, "add", "Songs/example.mid")
    git(project, "commit", "-m", "song")
    (project / "Songs/example.mid").write_bytes(b"changed")
    assert reliable_update.changed_source_files(project) == []

    (project / "visualizer.py").write_text("print('changed')\n", encoding="utf-8")
    assert reliable_update.changed_source_files(project) == ["visualizer.py"]


def test_git_command_scopes_safe_directory_to_repository(tmp_path):
    project = tmp_path / "repo"

    command = reliable_update.git_command(project, "status", "--short")

    assert command[:3] == ["git", "-c", f"safe.directory={project.resolve()}"]
    assert command[3:] == ["-C", str(project.resolve()), "status", "--short"]


def test_validate_release_compiles_required_python_files(tmp_path):
    project = tmp_path / "repo"
    init_repo(project)
    reliable_update.validate_release(project)

    (project / "lib/platform.py").write_text("def broken(:\n", encoding="utf-8")
    with pytest.raises(reliable_update.UpdateError, match="Command failed"):
        reliable_update.validate_release(project)


def test_perform_update_activates_validated_release_and_preserves_config(tmp_path, monkeypatch):
    project, remote, _, target_revision = create_update_fixture(tmp_path)
    isolate_system_commands(monkeypatch)
    monkeypatch.setattr(reliable_update, "wait_for_health", lambda project_dir: True)
    status = reliable_update.StatusWriter(tmp_path / "state/status.json")

    result = reliable_update.perform_update(
        project,
        status,
        tmp_path / "backups",
        str(remote),
        "master",
    )

    assert result == 0
    assert git(project, "rev-parse", "HEAD") == target_revision
    assert (project / "config/sequences.xml").read_text(encoding="utf-8") == "<user-sequences/>\n"
    assert status.payload["state"] == "success"
    assert status.payload["rolled_back"] is False


def test_perform_update_rolls_back_when_health_check_fails(tmp_path, monkeypatch):
    project, remote, previous_revision, _ = create_update_fixture(tmp_path)
    isolate_system_commands(monkeypatch)
    health_results = iter((False, True))
    monkeypatch.setattr(reliable_update, "wait_for_health", lambda project_dir: next(health_results))
    status = reliable_update.StatusWriter(tmp_path / "state/status.json")

    result = reliable_update.perform_update(
        project,
        status,
        tmp_path / "backups",
        str(remote),
        "master",
    )

    assert result == 2
    assert git(project, "rev-parse", "HEAD") == previous_revision
    assert (project / "config/sequences.xml").read_text(encoding="utf-8") == "<user-sequences/>\n"
    assert status.payload["state"] == "rolled_back"
    assert status.payload["rollback_healthy"] is True


@pytest.mark.parametrize("before_stopping", [True, False])
def test_pending_song_rename_refuses_update(tmp_path, monkeypatch, before_stopping):
    project, remote, previous, _ = create_update_fixture(tmp_path)
    isolate_system_commands(monkeypatch)
    monkeypatch.setattr(reliable_update, "wait_for_health", lambda project_dir: True)
    real_run = reliable_update.run
    operations = []

    def create_pending_rename():
        marker = project / "data/song-rename.pending.json"
        marker.parent.mkdir(exist_ok=True)
        marker.write_text("pending")

    def run(command, **kwargs):
        if command[:2] == ["systemctl", "stop"]:
            operations.append("stop")
            create_pending_rename()
        return real_run(command, **kwargs)

    monkeypatch.setattr(reliable_update, "run", run)
    status = reliable_update.StatusWriter(tmp_path / "state/status.json")
    if before_stopping:
        create_pending_rename()
    with pytest.raises(reliable_update.UpdateError, match="song rename"):
        reliable_update.perform_update(project, status, tmp_path / "backups", str(remote), "master")
    assert git(project, "rev-parse", "HEAD") == previous
    assert operations == ([] if before_stopping else ["stop"])
    assert not list((tmp_path / "backups").glob("*.tar.gz"))


def test_interrupted_activation_resumes_exact_restore_before_old_service_starts(tmp_path, monkeypatch):
    project, remote, previous, target = create_update_fixture(tmp_path)
    isolate_system_commands(monkeypatch)
    marker = project / ".plv-update-validation.json"
    sequence = project / "config/sequences.xml"
    profile = project / "profiles.db"
    with closing(sqlite3.connect(profile)) as db, db:
        db.execute("CREATE TABLE profile (name)")
        db.execute("INSERT INTO profile VALUES ('original')")
    profile_contents = profile.read_bytes()
    candidate_only = project / "score_log.txt"

    def interrupt_during_health(project_dir):
        assert marker.exists()
        assert git(project, "rev-parse", "HEAD") == target
        candidate_only.write_text("created by the candidate")
        sequence.unlink()
        with closing(sqlite3.connect(profile)) as db, db:
            db.execute("UPDATE profile SET name='candidate'")
        raise SystemExit(4)

    monkeypatch.setattr(reliable_update, "wait_for_health", interrupt_during_health)
    status = reliable_update.StatusWriter(tmp_path / "state/status.json")
    with pytest.raises(SystemExit):
        reliable_update.perform_update(project, status, tmp_path / "backups", str(remote), "master")
    assert marker.exists()

    real_run = reliable_update.run
    stops = []

    def run(command, **kwargs):
        if command[:2] == ["systemctl", "stop"]:
            stops.append(git(project, "rev-parse", "HEAD"))
        if command[:2] == ["systemctl", "restart"]:
            assert git(project, "rev-parse", "HEAD") == previous
            assert sequence.read_text() == "<user-sequences/>\n"
            assert profile.read_bytes() == profile_contents
            assert not candidate_only.exists()
        return real_run(command, **kwargs)

    monkeypatch.setattr(reliable_update, "run", run)
    monkeypatch.setattr(reliable_update, "wait_for_health", lambda project_dir: True)
    status = reliable_update.StatusWriter(tmp_path / "state/status.json")
    assert reliable_update.perform_update(project, status, tmp_path / "backups", str(remote), "master") == 2
    assert stops == [target]
    assert status.payload["rollback_healthy"] is True
    assert not marker.exists()


def test_rollback_leaves_candidate_and_snapshot_when_writers_cannot_be_stopped(tmp_path, monkeypatch):
    project, remote, _, target = create_update_fixture(tmp_path)
    isolate_system_commands(monkeypatch)
    real_run = reliable_update.run
    operations = []

    def run(command, **kwargs):
        if command[:2] in (["systemctl", "stop"], ["systemctl", "restart"]):
            operations.append(command[1])
        if command[:2] == ["systemctl", "show"] and operations.count("stop") == 2:
            return subprocess.CompletedProcess(command, 0, "ActiveState=active\nMainPID=20\n", "")
        return real_run(command, **kwargs)

    monkeypatch.setattr(reliable_update, "run", run)
    monkeypatch.setattr(reliable_update, "wait_for_health", lambda project_dir: False)
    assert reliable_update.main([
        "--project-dir", str(project), "--state-dir", str(tmp_path / "state"),
        "--backup-dir", str(tmp_path / "backups"), "--remote-url", str(remote),
    ]) == 1
    assert operations == ["stop", "restart", "stop"]
    assert git(project, "rev-parse", "HEAD") == target
    assert (project / ".plv-update-validation.json").exists()
    assert len(list((tmp_path / "backups").glob("*.tar.gz"))) == 1
    recovery = tmp_path / "state/reliable-update-recovery.py"
    assert recovery.is_file()
    assert "def recover_activation(" in recovery.read_text(encoding="utf-8")


@pytest.mark.parametrize(("profile_compatible", "sequences_compatible"), [(True, True), (False, True), (True, False)])
def test_planned_downgrade_checks_copy_and_preserves_post_activation_changes(
        tmp_path, monkeypatch, profile_compatible, sequences_compatible):
    project, remote, previous, target = create_update_fixture(tmp_path, compatibility_probe=True)
    isolate_system_commands(monkeypatch)
    monkeypatch.setattr(reliable_update, "wait_for_health", lambda project_dir: True)
    monkeypatch.setattr(reliable_update, "prepare_probe_python", lambda staging: sys.executable, raising=False)
    backup_dir = tmp_path / "backups"
    status = reliable_update.StatusWriter(tmp_path / "state/status.json")
    songs = project / "Songs"
    songs.mkdir()
    original = songs / "original.mid"
    original.write_bytes(b"new song")
    profile = project / "profiles.db"
    with closing(sqlite3.connect(profile)) as db, db:
        db.execute("CREATE TABLE profile (song TEXT, tempo INTEGER)")
        db.execute("INSERT INTO profile VALUES ('original.mid', 100)")
    assert reliable_update.perform_update(project, status, backup_dir, str(remote), "master") == 0

    renamed = songs / "renamed.mid"
    original.rename(renamed)
    with closing(sqlite3.connect(profile)) as db, db:
        db.execute("UPDATE profile SET song='renamed.mid', tempo=?", (81 if profile_compatible else 77,))
    sequences = project / "config/sequences.xml"
    sequence_text = "<sequences><sequence_1/></sequences>" if sequences_compatible else "<sequences><sequence_2/></sequences>"
    sequences.write_text(sequence_text, encoding="utf-8")
    current_profile = profile.read_bytes()
    status = reliable_update.StatusWriter(tmp_path / "state/status.json")
    if profile_compatible and sequences_compatible:
        assert reliable_update.perform_update(project, status, backup_dir, str(remote), "master", downgrade=previous) == 0
        assert git(project, "rev-parse", "HEAD") == previous
    else:
        with pytest.raises(reliable_update.UpdateError, match="Downgrade compatibility could not be verified"):
            reliable_update.perform_update(project, status, backup_dir, str(remote), "master", downgrade=previous)
        assert git(project, "rev-parse", "HEAD") == target
    assert len(list(backup_dir.glob("*.tar.gz"))) == 2
    assert renamed.read_bytes() == b"new song"
    assert not original.exists()
    assert not (songs / "probe-only.mid").exists()
    assert profile.read_bytes() == current_profile
    assert sequences.read_text(encoding="utf-8") == sequence_text


def test_install_requirements_uses_running_virtualenv_without_system_override(tmp_path, monkeypatch):
    requirements = tmp_path / 'requirements.txt'
    requirements.write_text('mido\n')
    commands = []
    monkeypatch.setattr(reliable_update.sys, 'prefix', '/app/.venv')
    monkeypatch.setattr(reliable_update.sys, 'base_prefix', '/usr')
    monkeypatch.setattr(reliable_update.sys, 'executable', '/app/.venv/bin/python')
    monkeypatch.setattr(reliable_update, 'run', lambda command, **kwargs: (
        commands.append(command) or subprocess.CompletedProcess(command, 0, '', '')
    ))
    reliable_update.install_requirements(requirements)
    assert commands == [['/app/.venv/bin/python', '-m', 'pip', 'install', '-r', str(requirements)]]


def test_install_requirements_legacy_python_falls_back_for_older_pip(tmp_path, monkeypatch):
    requirements = tmp_path / 'requirements.txt'
    requirements.write_text('mido\n')
    commands = []
    monkeypatch.setattr(reliable_update.sys, 'prefix', '/usr')
    monkeypatch.setattr(reliable_update.sys, 'base_prefix', '/usr')
    def run(command, **kwargs):
        commands.append(command)
        return subprocess.CompletedProcess(command, 1 if len(commands) == 1 else 0, '',
                                           'no such option: --break-system-packages')
    monkeypatch.setattr(reliable_update, 'run', run)
    reliable_update.install_requirements(requirements)
    assert commands[0][-1] == '--break-system-packages'
    assert '--break-system-packages' not in commands[1]


def test_dependency_failure_after_backup_restores_old_release(tmp_path, monkeypatch):
    project, remote, previous_revision, _ = create_update_fixture(tmp_path)
    isolate_system_commands(monkeypatch)
    monkeypatch.setattr(reliable_update, 'wait_for_health', lambda project_dir: True)
    installs = []
    def install(requirements):
        installs.append(requirements)
        if len(installs) == 1:
            raise reliable_update.UpdateError('pip failed')
    monkeypatch.setattr(reliable_update, 'install_requirements', install)
    status = reliable_update.StatusWriter(tmp_path / 'state/status.json')
    assert reliable_update.perform_update(project, status, tmp_path / 'backups', str(remote), 'master') == 2
    assert git(project, 'rev-parse', 'HEAD') == previous_revision
    assert installs[1] == project / 'requirements.txt'
    assert status.payload['state'] == 'rolled_back'
    assert status.payload['rollback_healthy'] is True
