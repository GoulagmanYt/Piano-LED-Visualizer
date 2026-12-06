"""Keep persistent mutations closed until the updater commits activation."""

import json
import os
from pathlib import Path


VALIDATION_MARKER = ".plv-update-validation.json"
ACTIVATION_ENV = "PLV_UPDATE_ACTIVATION"


class MutationBlockedError(RuntimeError):
    pass


def validation_active(project_dir="."):
    try:
        (Path(project_dir) / VALIDATION_MARKER).lstat()
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return True


def _validation_record(project_dir):
    try:
        record = json.loads((Path(project_dir) / VALIDATION_MARKER).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return record if isinstance(record, dict) and record.get("version") == 1 else {}


def validation_quiescing(project_dir="."):
    return _validation_record(project_dir).get("phase") == "quiescing"


def startup_writes_allowed(project_dir="."):
    if not validation_active(project_dir):
        return True
    token = os.environ.get(ACTIVATION_ENV)
    if not token:
        return False
    record = _validation_record(project_dir)
    return (
        record.get("phase") in ("validating", "restored")
        and record.get("activation_id") == token
    )


def ensure_mutations_allowed(project_dir="."):
    if validation_active(project_dir):
        raise MutationBlockedError("Updates are being validated. Try again after validation finishes.")
