"""Serialize catalog changes and recover an interrupted song rename."""

import ctypes
import errno
import hashlib
import json
import os
import re
import sqlite3
import stat
import sys
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4
from weakref import WeakValueDictionary

from lib.activation_guard import MutationBlockedError, ensure_mutations_allowed
from lib.song_file_security import (
    ALLOWED_SONG_EXTENSIONS,
    SongFileError,
    validate_song_filename,
)

catalog_lock = threading.RLock()
_SIDECAR_EXTENSIONS = ALLOWED_SONG_EXTENSIONS - {"mid"}
_INTENT_VERSION = 1


def intent_path(songs_dir):
    return Path(songs_dir).absolute().parent / "data" / "song-rename.pending.json"


def _stat_if_present(path):
    try:
        return path.lstat()
    except FileNotFoundError:
        return None


def require_catalog_writable(songs_dir):
    try:
        pending = _stat_if_present(intent_path(songs_dir))
    except OSError as exc:
        raise SongFileError("Cannot verify the song rename recovery record", 503) from exc
    if pending is not None:
        raise SongFileError("A pending song rename must be recovered before using the catalog", 503)


@dataclass(frozen=True)
class SongBinding:
    path: Path
    identity: tuple[int, int, int, int, int]
    generation: object


class _BindingGeneration:
    pass


# Only bindings still in use need to detect a rename away and back to the same path.
_bindings = WeakValueDictionary()


def _metadata(info):
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def capture_song_binding(path):
    path = Path(path).absolute()
    with catalog_lock:
        require_catalog_writable(path.parent)
        info = _stat_if_present(path)
        if info is None or not stat.S_ISREG(info.st_mode):
            raise SongFileError(f"{path.name} not found", 404)
        generation = _bindings.get(path)
        if generation is None:
            generation = _BindingGeneration()
            _bindings[path] = generation
        return SongBinding(path, _metadata(info), generation)


def validate_song_binding(path, token):
    path = Path(path).absolute()
    with catalog_lock:
        require_catalog_writable(path.parent)
        if token.path == path and _bindings.get(path) is token.generation:
            info = _stat_if_present(path)
            if info is not None and stat.S_ISREG(info.st_mode) and _metadata(info) == token.identity:
                return
        raise SongFileError(f"The binding for {path.name} has changed", 409)


def _file_identity(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise SongFileError(f"{path.name} is not a regular file", 409)
    flags = (os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
             | getattr(os, "O_NONBLOCK", 0))
    with os.fdopen(os.open(path, flags), "rb") as handle:
        # Windows reports the path's creation time and the handle's change time.
        if _metadata(os.fstat(handle.fileno()))[:4] != _metadata(info)[:4]:
            raise SongFileError(f"{path.name} changed while preparing the rename", 409)
        digest = hashlib.file_digest(handle, "sha256").hexdigest()
        if _metadata(path.lstat()) != _metadata(info):
            raise SongFileError(f"{path.name} changed while preparing the rename", 409)
    return {"device": info.st_dev, "inode": info.st_ino, "size": info.st_size, "sha256": digest}


def _validated_name(name, *, legacy=False, extensions=ALLOWED_SONG_EXTENSIONS):
    if type(name) is not str:
        raise SongFileError("invalid song name")
    checked = name.replace(":", "-") if legacy and os.name != "nt" else name
    if validate_song_filename(checked, allowed_extensions=extensions) != checked:
        raise SongFileError("invalid song name")
    is_reserved = getattr(os.path, "isreserved", None)
    if os.name == "nt" and (is_reserved(name) if is_reserved else Path(name).is_reserved()):
        raise SongFileError("invalid song name")
    return name


def _member_destination(name, old_name, new_name, grouped, legacy):
    if not grouped:
        if name == old_name:
            return new_name
        member = Path(name)
        if (Path(old_name).suffix.lower() == ".mid" and member.stem == Path(old_name).stem
                and member.suffix[1:] in _SIDECAR_EXTENSIONS):
            return str(Path(new_name).with_suffix(member.suffix))
        return None

    old_prefix = Path(old_name).stem.removesuffix("_main")
    if name.startswith(old_prefix + "_") and Path(name).suffix[1:].lower() in ALLOWED_SONG_EXTENSIONS:
        if legacy:
            return name.replace(":", "-")
        return Path(new_name).stem + name[len(old_prefix):]
    return None


def _plan_moves(songs_dir, old_name, new_name, grouped, legacy):
    primary = songs_dir / old_name
    if _stat_if_present(primary) is None:
        raise SongFileError(f"{old_name} not found", 404)

    members = [primary]
    if grouped:
        members.extend(path for path in sorted(songs_dir.iterdir()) if path != primary
                       and (path.is_symlink() or path.is_file())
                       and _member_destination(path.name, old_name, new_name, grouped, legacy) is not None)
    elif Path(old_name).suffix.lower() == ".mid":
        for extension in sorted(_SIDECAR_EXTENSIONS):
            sidecar = primary.with_suffix(f".{extension}")
            if _stat_if_present(sidecar) is not None:
                members.append(sidecar)

    moves = []
    for source in members:
        _validated_name(source.name, legacy=legacy)
        destination_name = _member_destination(source.name, old_name, new_name, grouped, legacy)
        if destination_name is None:
            raise SongFileError("grouped rename requires a bundle main song")
        _validated_name(destination_name)
        if _stat_if_present(songs_dir / destination_name) is not None:
            raise SongFileError(f"{destination_name} already exists", 409)
        moves.append({"source": source.name, "destination": destination_name,
                      "identity": _file_identity(source), "destination_absent": True})
    return moves


def _move_mapping(moves):
    return {move["source"]: move["destination"] for move in moves}


def _sync_directory(path):
    if os.name == "nt":
        # Windows does not expose a directory file descriptor through os.open.
        return
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _atomic_rename_noreplace(source, destination):
    if os.name == "nt":
        os.rename(source, destination)
        return

    libc = ctypes.CDLL(None, use_errno=True)
    old, new = os.fsencode(source), os.fsencode(destination)
    if sys.platform == "darwin":
        # RENAME_EXCL from <stdio.h>.
        result = libc.renamex_np(old, new, 0x00000004)
    else:
        # renameat2 with AT_FDCWD and RENAME_NOREPLACE.
        renameat2 = getattr(libc, "renameat2", None)
        if renameat2 is None:
            raise OSError(errno.ENOTSUP, "Atomic no-replace rename is unavailable")
        result = renameat2(-100, old, -100, new, 1)
    if result != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), str(destination))


def _move_noreplace(source, destination):
    _atomic_rename_noreplace(source, destination)


def _publish_intent(path, document):
    path.parent.mkdir(exist_ok=True)
    if not stat.S_ISDIR(path.parent.lstat().st_mode):
        raise SongFileError("The song rename recovery directory is not a directory", 503)
    _sync_directory(path.parent.parent)
    descriptor, temporary = tempfile.mkstemp(prefix=".song-rename-", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(_encode_record(document))
            handle.flush()
            os.fsync(handle.fileno())
        _atomic_rename_noreplace(temporary, path)
        _sync_directory(path.parent)
    finally:
        Path(temporary).unlink(missing_ok=True)


def _remove_intent(path):
    path.unlink()
    _sync_directory(path.parent)


def _unique_json_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate {key} in the song rename recovery record")
        result[key] = value
    return result


def _encode_record(document):
    return json.dumps(document, ensure_ascii=True, allow_nan=False, sort_keys=True, separators=(",", ":"))


def _record_digest(document):
    return hashlib.sha256(_encode_record(document).encode("ascii")).hexdigest()


def _read_intent(path):
    if (not stat.S_ISDIR(path.parent.lstat().st_mode)
            or not stat.S_ISREG(path.lstat().st_mode)):
        raise ValueError("Invalid song rename recovery record path")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(path, flags), "r", encoding="utf-8") as handle:
        envelope = json.load(handle, object_pairs_hook=_unique_json_object)
    if type(envelope) is not dict or set(envelope) != {"checksum", "record"}:
        raise ValueError("Invalid song rename recovery record")
    document = envelope["record"]
    if envelope["checksum"] != _record_digest(document):
        raise ValueError("Song rename recovery checksum does not match")
    return document


def _validate_intent(document):
    from lib.profile_manager import derive_song_rename_rows

    if (type(document) is not dict or set(document) != {
            "version", "operation_id", "old_name", "new_name", "grouped", "legacy", "moves", "profile_rows"}
            or type(document["version"]) is not int or document["version"] != _INTENT_VERSION
            or not isinstance(document["operation_id"], str)
            or not re.fullmatch(r"[0-9a-f]{32}", document["operation_id"])
            or type(document["grouped"]) is not bool or type(document["legacy"]) is not bool
            or not isinstance(document["moves"], list) or not document["moves"]):
        raise ValueError("Invalid song rename recovery record")

    legacy = document["legacy"]
    grouped = document["grouped"]
    extensions = ALLOWED_SONG_EXTENSIONS if legacy else {"mid"}
    old_name = _validated_name(document["old_name"], legacy=legacy, extensions=extensions)
    new_name = _validated_name(document["new_name"], extensions=extensions)
    if legacy and new_name != old_name.replace(":", "-"):
        raise ValueError("Invalid legacy song normalization")
    used_paths = set()
    sources = set()
    for move in document["moves"]:
        if (type(move) is not dict or set(move) != {"source", "destination", "identity", "destination_absent"}
                or move["destination_absent"] is not True):
            raise ValueError("Invalid song rename move")
        source = _validated_name(move["source"], legacy=legacy)
        target = _validated_name(move["destination"])
        if target != _member_destination(source, old_name, new_name, grouped, legacy):
            raise ValueError("Song rename move does not match the recorded song")
        for name in (source, target):
            normalized = os.path.normcase(name)
            if normalized in used_paths:
                raise ValueError("Song rename paths overlap")
            used_paths.add(normalized)
        sources.add(source)

        identity = move["identity"]
        if (type(identity) is not dict or set(identity) != {"device", "inode", "size", "sha256"}
                or any(type(identity[field]) is not int or identity[field] < 0 for field in ("device", "inode", "size"))
                or type(identity["sha256"]) is not str or not re.fullmatch(r"[0-9a-f]{64}", identity["sha256"])):
            raise ValueError("Invalid song rename file identity")

    if old_name not in sources:
        raise ValueError("Song rename is missing its main file")
    rows = document["profile_rows"]
    if (type(rows) is not dict or set(rows) != {"before", "after"}
            or derive_song_rename_rows(_move_mapping(document["moves"]), rows["before"]) != rows["after"]):
        raise ValueError("Invalid song rename profile snapshots")


def _remaining_moves(songs_dir, document):
    remaining = []
    candidates = set()
    for move in document["moves"]:
        source, target = songs_dir / move["source"], songs_dir / move["destination"]
        candidates.update((source.name, target.name))
        source_exists = _stat_if_present(source) is not None
        target_exists = _stat_if_present(target) is not None
        if source_exists == target_exists:
            raise ValueError(f"Cannot identify one location for {source.name}")
        identity_path = source if source_exists else target
        if _file_identity(identity_path) != move["identity"]:
            raise ValueError(f"File identity differs for {identity_path.name}")
        if source_exists:
            remaining.append((source, target))

    for path in songs_dir.iterdir():
        if (path.name not in candidates and (path.is_symlink() or path.is_file())
                and _member_destination(path.name, document["old_name"], document["new_name"],
                                        document["grouped"], document["legacy"]) is not None):
            raise ValueError(f"Unrecorded song member {path.name}")
    return remaining


def _maintain_caches(songs_dir, mapping):
    cache_dir = songs_dir / "cache"
    try:
        info = _stat_if_present(cache_dir)
    except OSError:
        return
    if info is None or not stat.S_ISDIR(info.st_mode):
        return
    for source, target in mapping.items():
        if Path(source).suffix.lower() != ".mid":
            continue
        old_cache = cache_dir / f"{source}.p"
        new_cache = cache_dir / f"{target}.p"
        try:
            info = _stat_if_present(old_cache)
            if info is not None and stat.S_ISREG(info.st_mode):
                os.replace(old_cache, new_cache)
                continue
        except OSError:
            pass
        for path in (old_cache, new_cache):
            try:
                path.unlink(missing_ok=True)
            except OSError:
                # The cache reader still validates entries that could not be removed.
                pass


def _complete_rename(songs_dir, profiles, document):
    from lib.profile_manager import empty_song_rename_rows

    mapping = _move_mapping(document["moves"])
    before = document["profile_rows"]["before"]
    after = document["profile_rows"]["after"]
    remaining = _remaining_moves(songs_dir, document)
    current = profiles.read_song_rename_rows(mapping) if profiles is not None else empty_song_rename_rows()
    if current != before and (current != after or remaining):
        raise ValueError("The affected profile rows do not match the recorded rename state")

    for source, target in remaining:
        _move_noreplace(source, target)
    _sync_directory(songs_dir)

    if current != after:
        profiles.apply_song_rename(mapping, before, after)
    if _remaining_moves(songs_dir, document):
        raise ValueError("The song rename still has incomplete file moves")
    if profiles is not None and profiles.read_song_rename_rows(mapping) != after:
        raise ValueError("The affected profile rows do not match the completed rename state")

    for name in mapping.keys() | mapping.values():
        _bindings.pop(songs_dir / name, None)
    _maintain_caches(songs_dir, mapping)
    _remove_intent(intent_path(songs_dir))
    return mapping


def rename_song(old_name, new_name, songs_dir, profiles, *, grouped=False, legacy=False,
                check_active=None, rebind=None):
    from lib.profile_manager import empty_song_rename_rows

    songs_dir = Path(songs_dir).absolute()
    with catalog_lock:
        require_catalog_writable(songs_dir)
        extensions = ALLOWED_SONG_EXTENSIONS if legacy else {"mid"}
        if not legacy:
            old_name = validate_song_filename(old_name, allowed_extensions=extensions)
            new_name = validate_song_filename(new_name, allowed_extensions=extensions)
        old_name = _validated_name(old_name, legacy=legacy, extensions=extensions)
        new_name = _validated_name(new_name, extensions=extensions)
        grouped = grouped or (not legacy and Path(old_name).stem.endswith("_main"))
        if grouped and not Path(old_name).stem.endswith("_main"):
            raise SongFileError("grouped rename requires a bundle main song")
        try:
            ensure_mutations_allowed(songs_dir.parent)
            directory = _stat_if_present(songs_dir)
            if directory is None:
                raise SongFileError(f"{old_name} not found", 404)
            if not stat.S_ISDIR(directory.st_mode):
                raise SongFileError("Invalid Songs directory", 503)
            moves = _plan_moves(songs_dir, old_name, new_name, grouped, legacy)
            mapping = _move_mapping(moves)
            if check_active is not None:
                check_active(mapping)
            if profiles is None:
                rows = {"before": empty_song_rename_rows(), "after": empty_song_rename_rows()}
            else:
                rows = profiles.prepare_song_rename(mapping)
            document = {"version": _INTENT_VERSION, "operation_id": uuid4().hex,
                        "old_name": old_name, "new_name": new_name, "grouped": grouped, "legacy": legacy,
                        "moves": moves, "profile_rows": rows}
            _validate_intent(document)
            envelope = {"checksum": _record_digest(document), "record": document}
            _publish_intent(intent_path(songs_dir), envelope)
            mapping = _complete_rename(songs_dir, profiles, document)
        except MutationBlockedError as exc:
            raise SongFileError(str(exc), 503) from exc
        except SongFileError:
            raise
        except (OSError, sqlite3.Error, ValueError) as exc:
            raise SongFileError(f"Unable to complete song rename: {exc}", 503) from exc
        if rebind is not None:
            rebind(mapping)
        return mapping


def recover_song_rename(songs_dir, profiles):
    songs_dir = Path(songs_dir).absolute()
    with catalog_lock:
        path = intent_path(songs_dir)
        try:
            if _stat_if_present(path) is None:
                return
            ensure_mutations_allowed(songs_dir.parent)
            if not stat.S_ISDIR(songs_dir.lstat().st_mode):
                raise ValueError("Invalid Songs directory")
            document = _read_intent(path)
            _validate_intent(document)
            _complete_rename(songs_dir, profiles, document)
        except (OSError, ValueError, TypeError, sqlite3.Error, RecursionError, MutationBlockedError) as exc:
            raise SongFileError(f"Pending song rename requires recovery: {exc}", 503) from exc
