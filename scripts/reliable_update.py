#!/usr/bin/env python3
"""Transactional updater for Piano LED Visualizer.

The updater runs outside visualizer.service so it can safely restart the
application, verify the HTTP health endpoint and roll back without depending
on the newly installed code.
"""

from __future__ import annotations

import argparse
from contextlib import closing, contextmanager, ExitStack
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import sqlite3
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
from typing import Iterable
from urllib.error import URLError
from urllib.request import urlopen
from uuid import UUID, uuid4
from xml.etree import ElementTree as ET

try:
    import fcntl
except ImportError:  # pragma: no cover - the updater itself only runs on Linux
    fcntl = None


DEFAULT_REMOTE = "https://github.com/GoulagmanYt/Piano-LED-Visualizer.git"
DEFAULT_BRANCH = "master"
DEFAULT_STATE_DIR = Path("/var/lib/piano-led-visualizer")
DEFAULT_BACKUP_DIR = Path("/var/backups/piano-led-visualizer")
VALIDATION_MARKER = ".plv-update-validation.json"
WRITER_LOCK = ".plv-writers.lock"
UPDATE_LOCK = ".plv-update.lock"
ACTIVATION_ENV = "PLV_UPDATE_ACTIVATION"
SERVICE = "visualizer.service"
SERVICE_DROP_IN = Path(f"/run/systemd/system/{SERVICE}.d/90-plv-update.conf")
SNAPSHOT_MANIFEST = "plv-snapshot.json"
TERMINAL_STATES = {"success", "no_update", "rolled_back", "failed"}
PERSISTENT_PATHS = (
    "Songs",
    "config/settings.xml",
    "config/sequences.xml",
    "config/presets",
    "config/practice-backup",
    "config/wpa_disable_ap.conf",
    "data",
    "profiles.db",
    "profiles.db-journal",
    "profiles.db-shm",
    "profiles.db-wal",
    "score_log.txt",
    "score_log.txt.1",
    "score_log.txt.2",
    "score_log.txt.3",
)


class UpdateError(RuntimeError):
    pass


def run(command: list[str], *, cwd: Path | None = None, check: bool = True) -> subprocess.CompletedProcess:
    result = subprocess.run(
        command,
        cwd=str(cwd) if cwd else None,
        capture_output=True,
        text=True,
    )
    if check and result.returncode:
        detail = (result.stderr or result.stdout).strip()
        raise UpdateError(f"Command failed ({result.returncode}): {' '.join(command)}: {detail}")
    return result


def atomic_json_write(path: Path, payload: dict) -> None:
    atomic_write(path, json.dumps(payload, indent=2, sort_keys=True))


def sync_directory(path: Path) -> None:
    if os.name == "posix":
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def atomic_write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as output:
            output.write(content)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
        sync_directory(path.parent)
    finally:
        Path(temporary).unlink(missing_ok=True)


class StatusWriter:
    def __init__(self, path: Path):
        self.path = path
        self.payload: dict = {
            "state": "starting",
            "message": "Initializing the update",
            "started_at": int(time.time()),
            "updated_at": int(time.time()),
        }
        atomic_json_write(self.path, self.payload)

    def update(self, state: str, message: str, **extra) -> None:
        self.payload.update(extra)
        self.payload.update(state=state, message=message, updated_at=int(time.time()))
        atomic_json_write(self.path, self.payload)


def git_command(project_dir: Path, *arguments: str) -> list[str]:
    resolved = project_dir.resolve()
    return ["git", "-c", f"safe.directory={resolved}", "-C", str(resolved), *arguments]


def git_output(project_dir: Path, *arguments: str) -> str:
    return run(git_command(project_dir, *arguments)).stdout.strip()


def changed_source_files(project_dir: Path) -> list[str]:
    changed = set()
    for args in (("diff", "--name-only"), ("diff", "--cached", "--name-only")):
        output = git_output(project_dir, *args)
        changed.update(line.strip() for line in output.splitlines() if line.strip())

    persistent = tuple(path.rstrip("/") for path in PERSISTENT_PATHS)
    return sorted(
        path for path in changed
        if not any(path == item or path.startswith(item + "/") for item in persistent)
    )


def check_managed_parents(project_dir: Path) -> None:
    # A release may track config/ contents, so inspect its parent before walking them.
    config = project_dir / "config"
    try:
        if not stat.S_ISDIR(config.lstat().st_mode):
            raise UpdateError(f"Managed paths require a regular directory: {config}")
    except FileNotFoundError:
        pass


def file_hash(source: Path) -> str:
    digest = hashlib.sha256()
    with source.open("rb") as handle:
        for data in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(data)
    return digest.hexdigest()


def snapshot_entries(root: Path) -> dict:
    check_managed_parents(root)
    entries = {}

    def visit(path: Path) -> None:
        key = path.relative_to(root).as_posix()
        try:
            info = path.lstat()
        except FileNotFoundError:
            entries[key] = {"kind": "absent"}
            return
        entry = {
            "mode": stat.S_IMODE(info.st_mode),
            "uid": info.st_uid,
            "gid": info.st_gid,
            "mtime_ns": info.st_mtime_ns,
        }
        if stat.S_ISDIR(info.st_mode):
            entries[key] = {"kind": "directory", **entry}
            for child in sorted(path.iterdir()):
                visit(child)
        elif stat.S_ISREG(info.st_mode):
            entries[key] = {"kind": "file", "sha256": file_hash(path), **entry}
        else:
            raise UpdateError(f"Unsupported entry in managed data: {path}")

    for relative in PERSISTENT_PATHS:
        visit(root / relative)
    return entries


def create_backup(project_dir: Path, backup_dir: Path, revision: str) -> Path:
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    destination = backup_dir / f"plv-{stamp}-{revision[:8]}-{uuid4().hex[:8]}.tar.gz"
    entries = snapshot_entries(project_dir)
    manifest = json.dumps({"version": 1, "revision": revision, "entries": entries}).encode("utf-8")
    fd, temporary = tempfile.mkstemp(prefix=".plv-backup-", dir=backup_dir)
    try:
        with os.fdopen(fd, "wb") as handle:
            with tarfile.open(fileobj=handle, mode="w:gz", dereference=True) as archive:
                header = tarfile.TarInfo(SNAPSHOT_MANIFEST)
                header.size = len(manifest)
                archive.addfile(header, io.BytesIO(manifest))
                for relative, entry in entries.items():
                    if entry["kind"] != "absent":
                        archive.add(project_dir / relative, arcname=relative, recursive=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, destination)
        sync_directory(backup_dir)
    finally:
        Path(temporary).unlink(missing_ok=True)
    return destination


def ensure_backup_space(project_dir: Path, backup_dir: Path) -> None:
    backup_dir.mkdir(parents=True, exist_ok=True)
    content_size = 0
    for relative in PERSISTENT_PATHS:
        source = project_dir / relative
        if source.is_file():
            content_size += source.stat().st_size
        elif source.is_dir():
            content_size += sum(
                path.stat().st_size for path in source.rglob("*")
                if path.is_file() and not path.is_symlink()
            )
    required = int(content_size * 1.1) + 16 * 1024 * 1024
    free = shutil.disk_usage(backup_dir).free
    if free < required:
        raise UpdateError(
            f"Not enough space for a safe backup: {required} bytes required, {free} bytes available"
        )


def is_managed_name(name: str) -> bool:
    path = PurePosixPath(name)
    return (
        path.as_posix() == name
        and ".." not in path.parts
        and "\\" not in name
        and any(name == root or name.startswith(root + "/") for root in PERSISTENT_PATHS)
    )


def apply_metadata(path: Path, entry: dict) -> None:
    if os.name == "posix":
        info = path.stat()
        if (info.st_uid, info.st_gid) != (entry["uid"], entry["gid"]):
            os.chown(path, entry["uid"], entry["gid"])
    path.chmod(entry["mode"])
    os.utime(path, ns=(entry["mtime_ns"], entry["mtime_ns"]))


def verify_sqlite(root: Path) -> None:
    for path in (root / "profiles.db", root / "data/profiles.db"):
        if not path.exists():
            continue
        # A read-only connection can still initialize the WAL index. Let SQLite
        # do that against a separate copy and leave the snapshot bytes intact.
        with tempfile.TemporaryDirectory(prefix="plv-sqlite-") as temporary:
            copy = Path(temporary) / path.name
            for suffix in ("", "-wal", "-shm", "-journal"):
                source = path.with_name(path.name + suffix)
                if source.is_file():
                    shutil.copyfile(source, copy.with_name(copy.name + suffix))
            try:
                with closing(sqlite3.connect(copy)) as db:
                    rows = db.execute("PRAGMA integrity_check").fetchall()
                if rows != [("ok",)]:
                    raise UpdateError(f"SQLite integrity check failed for {path.name}")
            except sqlite3.Error as error:
                raise UpdateError(f"SQLite integrity check failed for {path.name}: {error}") from error


@contextmanager
def prepared_backup(backup_path: Path, revision: str | None = None):
    with tempfile.TemporaryDirectory(prefix="plv-restore-") as temporary:
        root = Path(temporary)
        with tarfile.open(backup_path, "r:gz") as archive:
            members = {}
            for member in archive.getmembers():
                name = member.name
                if (
                    (name != SNAPSHOT_MANIFEST and not is_managed_name(name))
                    or not (member.isfile() or member.isdir())
                    or name in members
                ):
                    raise UpdateError(f"Unsafe backup member: {name}")
                members[name] = member
            header = members.pop(SNAPSHOT_MANIFEST, None)
            if header is None or not header.isfile():
                raise UpdateError("Backup has no snapshot manifest")
            with archive.extractfile(header) as stream:
                manifest = json.load(stream)
            if manifest.get("version") != 1 or (revision and manifest.get("revision") != revision):
                raise UpdateError("Backup manifest does not match the expected version or revision")
            entries = manifest["entries"]
            if {name for name, entry in entries.items() if entry["kind"] != "absent"} != members.keys():
                raise UpdateError("Backup file set does not match its manifest")
            for name in sorted(members, key=lambda value: (value.count("/"), value)):
                member = members[name]
                kind = entries[name]["kind"]
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                if member.isdir() and kind == "directory":
                    path.mkdir()
                elif member.isfile() and kind == "file":
                    with archive.extractfile(member) as source, path.open("xb") as output:
                        shutil.copyfileobj(source, output)
                else:
                    raise UpdateError(f"Backup entry type does not match its manifest: {name}")
            for name in sorted(members, key=lambda value: value.count("/"), reverse=True):
                apply_metadata(root / name, entries[name])
        if snapshot_entries(root) != entries:
            raise UpdateError("Backup contents do not match its manifest")
        verify_sqlite(root)
        yield root, entries


def reconcile_backup(project_dir: Path, prepared: Path, entries: dict) -> None:
    check_managed_parents(project_dir)
    for relative in PERSISTENT_PATHS:
        destination = project_dir / relative
        if destination.is_symlink() or destination.is_file():
            destination.unlink()
        elif destination.is_dir():
            shutil.rmtree(destination)
        elif destination.exists():
            destination.unlink()
        kind = entries[relative]["kind"]
        if kind == "absent":
            continue
        destination.parent.mkdir(parents=True, exist_ok=True)
        if kind == "directory":
            shutil.copytree(prepared / relative, destination)
        else:
            shutil.copy2(prepared / relative, destination)
    for name in sorted(entries, key=lambda value: value.count("/"), reverse=True):
        if entries[name]["kind"] != "absent":
            apply_metadata(project_dir / name, entries[name])
    if snapshot_entries(project_dir) != entries:
        raise UpdateError("Restored paths do not match the snapshot manifest")
    verify_sqlite(project_dir)


def restore_backup(project_dir: Path, backup_path: Path) -> None:
    with prepared_backup(backup_path) as (prepared, entries):
        reconcile_backup(project_dir, prepared, entries)


def prune_backups(backup_dir: Path, keep: int = 5) -> None:
    backups = sorted(backup_dir.glob("plv-*.tar.gz"), key=lambda path: path.stat().st_mtime, reverse=True)
    for obsolete in backups[keep:]:
        obsolete.unlink(missing_ok=True)


def install_requirements(requirements: Path) -> None:
    if not requirements.exists():
        raise UpdateError(f"Missing requirements file: {requirements}")
    base_command = [sys.executable, "-m", "pip", "install", "-r", str(requirements)]
    # The updater is launched with the same interpreter as visualizer.service.
    # Never install into the system Python when that service uses a venv.
    in_venv = sys.prefix != sys.base_prefix
    result = run(base_command if in_venv else base_command + ["--break-system-packages"], check=False)
    if not in_venv and result.returncode and "no such option: --break-system-packages" in result.stderr:
        result = run(base_command, check=False)
    if result.returncode:
        detail = (result.stderr or result.stdout).strip()
        raise UpdateError(f"Dependency installation failed: {detail}")


def validate_release(release_dir: Path) -> None:
    required = (
        release_dir / "visualizer.py",
        release_dir / "requirements.txt",
        release_dir / "lib" / "platform.py",
        release_dir / "webinterface" / "views_api.py",
    )
    missing = [str(path.relative_to(release_dir)) for path in required if not path.is_file()]
    if missing:
        raise UpdateError(f"Release is incomplete: {', '.join(missing)}")
    run(
        [sys.executable, "-m", "compileall", "-q", "-f", "visualizer.py", "lib", "webinterface"],
        cwd=release_dir,
    )


def configured_web_port(project_dir: Path) -> int:
    for settings in (project_dir / "config/settings.xml", project_dir / "config/default_settings.xml"):
        try:
            value = ET.parse(settings).getroot().findtext("web_listen_port")
            if value:
                return int(value)
        except (OSError, ValueError, ET.ParseError):
            continue
    return 80


def wait_for_health(project_dir: Path, timeout: float = 45.0) -> bool:
    deadline = time.monotonic() + timeout
    url = f"http://127.0.0.1:{configured_web_port(project_dir)}/api/health"
    while time.monotonic() < deadline:
        service = run(["systemctl", "is-active", "--quiet", SERVICE], check=False)
        if service.returncode == 0:
            try:
                with urlopen(url, timeout=2) as response:
                    payload = json.loads(response.read().decode("utf-8"))
                    ok = response.status == 200 and isinstance(payload, dict) and payload.get("success") is True
                if ok and payload.get("service") == "piano-led-visualizer":
                    main = run(["systemctl", "show", "--property=MainPID", "--value", SERVICE], check=False)
                    if main.returncode == 0 and int(main.stdout) == payload.get("pid") and int(main.stdout) > 0:
                        return True
            except (OSError, URLError, ValueError):
                pass
        time.sleep(1)
    return False


def restart_visualizer() -> None:
    run(["systemctl", "restart", SERVICE])


def configure_service_start(*, blocked: bool = False, activation_id: str | None = None) -> None:
    if blocked:
        atomic_write(SERVICE_DROP_IN, "[Unit]\nConditionPathExists=!/\n[Service]\nRestart=no\n")
    elif activation_id:
        atomic_write(SERVICE_DROP_IN, f"[Service]\nEnvironment={ACTIVATION_ENV}={activation_id}\n")
    else:
        SERVICE_DROP_IN.unlink(missing_ok=True)
    run(["systemctl", "daemon-reload"])


def stop_visualizer() -> None:
    configure_service_start(blocked=True)
    run(["systemctl", "stop", SERVICE])
    output = run([
        "systemctl", "show", "--property=ActiveState,MainPID,ControlPID,KillMode,ControlGroup", SERVICE,
    ]).stdout
    unit = dict(line.split("=", 1) for line in output.splitlines() if "=" in line)
    if (
        unit.get("ActiveState") not in {"inactive", "failed"}
        or unit.get("MainPID") != "0"
        or unit.get("ControlPID") != "0"
        or unit.get("KillMode") not in {"control-group", "mixed"}
        or "ControlGroup" not in unit
    ):
        raise UpdateError("Could not confirm the visualizer and all of its writers are stopped")
    group = unit["ControlGroup"].lstrip("/")
    if group:
        try:
            for mount in (Path("/sys/fs/cgroup"), Path("/sys/fs/cgroup/systemd")):
                for member in (mount / group).rglob("cgroup.procs"):
                    if member.read_text().strip():
                        raise UpdateError("The visualizer service still has processes in its control group")
        except FileNotFoundError:
            # The kernel can remove an empty cgroup while we're checking it.
            pass


@contextmanager
def stopped_writers(project_dir: Path):
    stop_visualizer()
    # Older releases take only the visualizer.py flock. Current ones also take
    # an independent lock that continues to cover a checkout replacing that file.
    if fcntl is None:  # Linux is required to deploy; Windows runs updater tests.
        yield None
        return
    with ExitStack() as stack:
        stable = stack.enter_context((project_dir / WRITER_LOCK).open("a+b"))
        lock_writer(stable)
        try:
            legacy = stack.enter_context((project_dir / "visualizer.py").open("rb"))
        except FileNotFoundError:
            # An interrupted checkout may leave the script temporarily absent.
            yield None
        else:
            lock_writer(legacy)
            yield os.fstat(legacy.fileno())


def lock_writer(handle) -> None:
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError as error:
        raise UpdateError("Another visualizer still owns the application writer lock") from error


def reject_pending_rename(project_dir: Path) -> None:
    try:
        (project_dir / "data/song-rename.pending.json").lstat()
    except FileNotFoundError:
        return
    raise UpdateError("A pending song rename must be recovered before updating")


def clear_activation(project_dir: Path) -> None:
    (project_dir / VALIDATION_MARKER).unlink()
    sync_directory(project_dir)


def read_activation(project_dir: Path) -> dict | None:
    marker = project_dir / VALIDATION_MARKER
    try:
        marker.lstat()
    except FileNotFoundError:
        return None
    try:
        record = json.loads(marker.read_text(encoding="utf-8"))
        if (
            record["version"] != 1
            or record["phase"] not in {"quiescing", "validating", "restored"}
            or UUID(record["activation_id"]).hex != record["activation_id"]
            or not all(
                len(record[key]) in {40, 64} and all(char in "0123456789abcdef" for char in record[key])
                for key in ("previous_revision", "target_revision")
            )
            or (record["phase"] == "validating" and not Path(record["backup"]).is_absolute())
        ):
            raise ValueError("unsupported activation record")
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        raise UpdateError(f"Invalid activation record at {marker}: {error}") from error
    return record


def prepare_staging(project_dir: Path, target_revision: str) -> Path:
    staging_root = Path(tempfile.mkdtemp(prefix="plv-update-"))
    staging = staging_root / "release"
    try:
        run(git_command(project_dir, "worktree", "add", "--detach", str(staging), target_revision))
        validate_release(staging)
        return staging
    except Exception:
        shutil.rmtree(staging_root, ignore_errors=True)
        raise


def remove_staging(project_dir: Path, staging: Path | None) -> None:
    if staging is None:
        return
    run(git_command(project_dir, "worktree", "remove", "--force", str(staging)), check=False)
    shutil.rmtree(staging.parent, ignore_errors=True)
    run(git_command(project_dir, "worktree", "prune"), check=False)


def prepare_probe_python(staging: Path) -> Path:
    environment = staging.parent / "compatibility-venv"
    run([sys.executable, "-m", "venv", str(environment)])
    interpreter = environment / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    run([str(interpreter), "-m", "pip", "install", "-r", str(staging / "requirements.txt")])
    return interpreter


def check_downgrade_copy(staging: Path, prepared: Path, entries: dict) -> None:
    script = staging / "scripts/reliable_update.py"
    if not script.is_file() or not (staging / "lib/activation_guard.py").is_file():
        raise UpdateError("Downgrade compatibility could not be verified: the target has no activation check")
    reconcile_backup(staging, prepared, entries)
    try:
        interpreter = prepare_probe_python(staging)
        # Some compatible-era releases only parsed the XML in their probe.
        # Invoke their runtime reader independently on the original copy.
        if (staging / "config/sequences.xml").is_file():
            sequence_probe = """import sys
from pathlib import Path
sys.path.insert(0, str(Path.cwd()))
from lib import sequence_store
sequence_store.read().names()
"""
            run([str(interpreter), "-I", "-c", sequence_probe], cwd=staging)
        run([str(interpreter), "-I", str(script), "--check-compatibility"], cwd=staging)
    except UpdateError as error:
        raise UpdateError(f"Downgrade compatibility could not be verified: {error}") from error


def verify_profile_compatibility(database: Path, songs: Path) -> None:
    from lib.profile_manager import ProfileManager

    with closing(sqlite3.connect(database)) as db:
        db.row_factory = sqlite3.Row
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        profiles = [dict(row) for row in db.execute("SELECT * FROM profiles")] if "profiles" in tables else []
        scores = [dict(row) for row in db.execute("SELECT * FROM highscores")] if "highscores" in tables else []
        settings = [dict(row) for row in db.execute("SELECT * FROM learning_settings")] if "learning_settings" in tables else []
    if {name for name in tables if not name.startswith("sqlite_")} - {"profiles", "highscores", "learning_settings"}:
        raise UpdateError("The target has no compatibility check for all current profile tables")

    manager = ProfileManager(db_path=str(database), songs_dir=str(songs))
    current_profiles = {profile["id"]: profile for profile in manager.get_profiles()}
    if current_profiles != {profile["id"]: profile for profile in profiles}:
        raise UpdateError("The target cannot read the current profiles")
    current_scores = {key: manager.get_highscores(key) for key in current_profiles}
    for row in scores:
        if (
            set(row) != {"id", "profile_id", "song_name", "high_score"}
            or current_scores[row["profile_id"]].get(row["song_name"]) != row["high_score"]
        ):
            raise UpdateError(f"The target cannot read the high score for {row['song_name']}")
    for row in settings:
        profile_id = row.pop("profile_id")
        song_name = row.pop("song_name")
        row.pop("id")
        values = manager.get_learning_settings(profile_id, song_name)
        if any(key not in values or values[key] != value for key, value in row.items()):
            raise UpdateError(f"The target cannot read the learning settings for {song_name}")


def verify_data_compatibility(project_dir: Path) -> None:
    # This runs inside the target worktree with its interpreter and libraries.
    from mido import MidiFile
    from lib import sequence_store
    from lib.usersettings import UserSettings

    settings = project_dir / "config/settings.xml"
    if settings.is_file():
        saved = ET.parse(settings).getroot()
        loaded = UserSettings(str(settings), str(project_dir / "config/default_settings.xml"))

        def verify_settings(tree, keys=()):
            for element in tree:
                path = (*keys, element.tag)
                if len(element):
                    verify_settings(element, path)
                elif loaded.root.find("/".join(path)) is None or loaded.get(path) != element.text:
                    raise UpdateError(f"The target cannot retain the setting {'/'.join(path)}")

        verify_settings(saved)

    for directory in ("Songs", "config/presets", "config/practice-backup"):
        for path in (project_dir / directory).rglob("*"):
            if path.is_file() and path.suffix.casefold() in {".xml", ".musicxml"}:
                ET.parse(path)
            if directory == "Songs" and path.is_file() and path.suffix.casefold() in {".mid", ".midi"}:
                MidiFile(str(path), clip=True)
    sequences = project_dir / "config/sequences.xml"
    if sequences.is_file():
        try:
            sequence_store.read(sequences).names()
        except sequence_store.SequenceFileError as error:
            raise UpdateError(f"The target cannot read the current sequences: {error}") from error
    for path in (project_dir / "profiles.db", project_dir / "data/profiles.db"):
        if path.is_file():
            verify_profile_compatibility(path, project_dir / "Songs")


def activate_revision(
    project_dir: Path, revision: str, prepared: Path, entries: dict, locked: os.stat_result | None,
) -> None:
    run(git_command(project_dir, "reset", "--hard", revision))
    # Current versions remain locked throughout. Check for a legacy writer
    # again if checkout replaced the script inode covered by the old lock.
    with (project_dir / "visualizer.py").open("rb") as legacy:
        if fcntl is not None:
            info = os.fstat(legacy.fileno())
            if locked is None or (info.st_dev, info.st_ino) != (locked.st_dev, locked.st_ino):
                lock_writer(legacy)
        reconcile_backup(project_dir, prepared, entries)


def recover_activation(project_dir: Path, status: StatusWriter, record: dict, error: str) -> int:
    previous_revision = record["previous_revision"]
    phase = record["phase"]
    if phase == "validating":
        status.update("rolling_back", "Failure detected; restoring the previous version", error=error)
        with stopped_writers(project_dir) as locked:
            with prepared_backup(Path(record["backup"]), previous_revision) as (prepared, entries):
                activate_revision(project_dir, previous_revision, prepared, entries, locked)
            install_requirements(project_dir / "requirements.txt")
            record = {**record, "phase": "restored"}
            atomic_json_write(project_dir / VALIDATION_MARKER, record)
    else:
        if git_output(project_dir, "rev-parse", "HEAD") != previous_revision:
            raise UpdateError("The running revision does not match the activation recovery record")
        if phase == "quiescing":
            record = {**record, "phase": "restored"}
            atomic_json_write(project_dir / VALIDATION_MARKER, record)

    configure_service_start(activation_id=record["activation_id"])
    restart_visualizer()
    if phase != "quiescing":
        healthy = wait_for_health(project_dir)
    clear_activation(project_dir)
    configure_service_start()
    if phase == "quiescing":
        return 1
    status.update(
        "rolled_back",
        "Update rolled back; previous version restored",
        current_revision=previous_revision,
        rolled_back=True,
        rollback_healthy=healthy,
        error=error,
    )
    return 2


def resume_interrupted_update(project_dir: Path, status: StatusWriter, record: dict) -> int:
    result = recover_activation(project_dir, status, record, "The updater was interrupted")
    if result == 1:
        status.update("failed", "Interrupted update cleared before activation", rolled_back=False)
    return result


def perform_update(
    project_dir: Path,
    status: StatusWriter,
    backup_dir: Path,
    remote_url: str,
    branch: str,
    *,
    downgrade: str | None = None,
) -> int:
    staging: Path | None = None
    record = read_activation(project_dir)
    if record:
        return resume_interrupted_update(project_dir, status, record)

    reject_pending_rename(project_dir)
    previous_revision = git_output(project_dir, "rev-parse", "HEAD")
    status.update("fetching", "Checking for a new version", previous_revision=previous_revision)

    dirty_sources = changed_source_files(project_dir)
    if dirty_sources:
        raise UpdateError(
            "Local source changes must be committed or removed first: " + ", ".join(dirty_sources[:10])
        )

    if downgrade:
        target_revision = git_output(project_dir, "rev-parse", "--verify", "--end-of-options", f"{downgrade}^{{commit}}")
        status.update("fetched", "Downgrade target resolved", target_revision=target_revision)
    else:
        run(git_command(project_dir, "remote", "set-url", "origin", remote_url))
        run(git_command(project_dir, "fetch", "--prune", "origin", branch))
        target_revision = git_output(project_dir, "rev-parse", f"origin/{branch}")
        status.update("fetched", "Remote version fetched", target_revision=target_revision)
    if target_revision == previous_revision:
        status.update("no_update", "The visualizer is already up to date", current_revision=previous_revision)
        return 0
    ancestry = run(git_command(project_dir, "merge-base", "--is-ancestor", target_revision, previous_revision), check=False)
    if ancestry.returncode not in {0, 1}:
        raise UpdateError(f"Could not determine whether the target is an earlier revision: {ancestry.stderr.strip()}")
    if downgrade and ancestry.returncode != 0:
        raise UpdateError("The downgrade target must be an earlier revision of this installation")
    if not downgrade and ancestry.returncode == 0:
        raise UpdateError("The remote points to an earlier revision; use --downgrade to check compatibility first")

    try:
        status.update("validating", "Validating the new version")
        staging = prepare_staging(project_dir, target_revision)

        status.update("backing_up", "Backing up the configuration")
        ensure_backup_space(project_dir, backup_dir)
        record = {
            "version": 1,
            "phase": "quiescing",
            "activation_id": uuid4().hex,
            "previous_revision": previous_revision,
            "target_revision": target_revision,
        }
        atomic_json_write(project_dir / VALIDATION_MARKER, record)
        with stopped_writers(project_dir) as locked:
            reject_pending_rename(project_dir)
            backup_path = create_backup(project_dir, backup_dir, previous_revision).resolve()
            with prepared_backup(backup_path, previous_revision) as (prepared, entries):
                if downgrade:
                    status.update("validating", "Checking downgrade compatibility on copied data")
                    check_downgrade_copy(staging, prepared, entries)
                record = {**record, "phase": "validating", "backup": str(backup_path)}
                atomic_json_write(project_dir / VALIDATION_MARKER, record)
                # Installing dependencies mutates the running interpreter environment.
                status.update("installing_dependencies", "Installing dependencies")
                install_requirements(staging / "requirements.txt")
                status.update("activating", "Activating the new version", backup=str(backup_path))
                activate_revision(project_dir, target_revision, prepared, entries, locked)
                validate_release(project_dir)

        status.update("health_check", "Restarting and checking service health")
        configure_service_start(activation_id=record["activation_id"])
        restart_visualizer()
        if not wait_for_health(project_dir):
            raise UpdateError("The updated visualizer did not pass its service and HTTP health checks")
    except Exception as update_error:
        record = read_activation(project_dir)
        if record is None:
            raise
        try:
            result = recover_activation(project_dir, status, record, str(update_error))
        except Exception as rollback_error:
            raise UpdateError(f"Update failed ({update_error}); rollback also failed ({rollback_error})") from rollback_error
        if result == 1:
            raise
        return result
    else:
        # Removing the durable gate commits activation. Nothing after this may
        # restore the old snapshot, because candidate writes can now be admitted.
        clear_activation(project_dir)
        configure_service_start()
        prune_backups(backup_dir)
        status.update(
            "success",
            "Update completed and verified",
            current_revision=target_revision,
            rolled_back=False,
        )
        return 0
    finally:
        remove_staging(project_dir, staging)


def parse_args(argv: Iterable[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Reliably update Piano LED Visualizer")
    parser.add_argument("--project-dir", type=Path, required=True)
    parser.add_argument("--state-dir", type=Path, default=DEFAULT_STATE_DIR)
    parser.add_argument("--backup-dir", type=Path, default=DEFAULT_BACKUP_DIR)
    parser.add_argument("--remote-url", default=DEFAULT_REMOTE)
    parser.add_argument("--branch", default=DEFAULT_BRANCH)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--downgrade", metavar="REVISION", help="Check and activate an earlier local revision")
    mode.add_argument("--recover", action="store_true", help="Resume an interrupted update without fetching")
    return parser.parse_args(argv)


def main(argv: Iterable[str] | None = None) -> int:
    # The target's own updater exposes this entry point for an isolated data check.
    arguments = list(sys.argv[1:] if argv is None else argv)
    if arguments == ["--check-compatibility"]:
        project_dir = Path.cwd()
        sys.path.insert(0, str(project_dir))
        verify_data_compatibility(project_dir)
        return 0
    args = parse_args(arguments)
    project_dir = args.project_dir.resolve()
    args.state_dir.mkdir(parents=True, exist_ok=True)
    lock_path = args.state_dir / "update.lock"
    with lock_path.open("a+b") as lock_file, (project_dir / UPDATE_LOCK).open("a+b") as project_lock:
        try:
            if fcntl is not None:
                for handle in (lock_file, project_lock):
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 3

        status = StatusWriter(args.state_dir / "update-status.json")
        try:
            record = read_activation(project_dir)
            if record:
                return resume_interrupted_update(project_dir, status, record)
            if args.recover:
                status.update("no_update", "No interrupted update to recover")
                return 0
            # Checkout can replace this script before activation is accepted.
            # Preserve the implementation that created the transaction for recovery.
            atomic_write(args.state_dir / "reliable-update-recovery.py", Path(__file__).read_text(encoding="utf-8"))
            return perform_update(project_dir, status, args.backup_dir, args.remote_url, args.branch, downgrade=args.downgrade)
        except Exception as error:
            status.update("failed", "Update failed", error=str(error), rolled_back=False)
            return 1


if __name__ == "__main__":
    raise SystemExit(main())
