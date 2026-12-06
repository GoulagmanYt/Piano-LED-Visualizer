"""Read and update the sequence XML without changing its stored format."""

from contextlib import contextmanager
import os
from pathlib import Path
import re
import stat
import tempfile
from threading import Lock
from xml.dom import Node, minidom
from xml.parsers.expat import ExpatError


_PATH = Path("config/sequences.xml")
_LOCK = Lock()
_INDEX = re.compile(r"0|[1-9][0-9]*")
_SEQUENCE_TAG = re.compile(r"sequence_[1-9][0-9]*")
_STEP_TAG = re.compile(r"step_[1-9][0-9]*")
_INVALID_XML_CHARACTER = re.compile(r"[^\x09\x0a\x0d\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")
_DEFAULT_STEP = {"color": "RGB", "Red": "255", "Green": "255", "Blue": "255", "light_mode": "Normal"}


class SequenceFileError(Exception):
    """The sequence file could not be read or replaced."""


class SequenceInputError(ValueError):
    """A requested sequence change could not be applied."""


def parse_index(value, kind, *, allow_zero=False):
    if value is not None and _INDEX.fullmatch(value) and (allow_zero or value != "0"):
        try:
            return int(value)
        except ValueError:
            pass
    raise SequenceInputError(f"Unknown {kind}")


def _child(parent, name):
    return next(
        (node for node in parent.childNodes if node.nodeType == Node.ELEMENT_NODE and node.tagName == name),
        None,
    )


def _indexed_children(parent, tag_pattern):
    return [
        node for node in parent.childNodes
        if node.nodeType == Node.ELEMENT_NODE and tag_pattern.fullmatch(node.tagName)
    ]


def _text(element):
    if element is None:
        return ""
    return "".join(
        node.data for node in element.childNodes
        if node.nodeType in (Node.TEXT_NODE, Node.CDATA_SECTION_NODE)
    )


def _append(parent, tag):
    node = parent.ownerDocument.createElement(tag)
    parent.appendChild(node)
    return node


def _set_text(parent, tag, value):
    if _INVALID_XML_CHARACTER.search(value):
        raise SequenceInputError(f"Invalid {tag}")
    node = _child(parent, tag)
    if node is None:
        node = _append(parent, tag)
    while node.firstChild:
        node.removeChild(node.firstChild)
    if value:
        node.appendChild(parent.ownerDocument.createTextNode(value))


def _normalize_indices(nodes, prefix):
    for index, node in enumerate(nodes, 1):
        node.tagName = f"{prefix}_{index}"


class SequenceDocument:
    def __init__(self, tree):
        self.tree = tree
        self.root = tree.documentElement
        if self.root.tagName not in ("list", "sequences"):
            raise SequenceFileError("Invalid sequence file")

    def sequence(self, number):
        node = _child(self.root, f"sequence_{number}")
        if node is None:
            raise SequenceInputError("Unknown sequence")
        return node

    def step(self, sequence, number):
        node = _child(sequence, f"step_{number}")
        if node is None:
            raise SequenceInputError("Unknown step")
        return node

    def names(self):
        names = []
        sequences = _indexed_children(self.root, _SEQUENCE_TAG)
        # Web and LCD selections use the list position as the sequence number.
        by_tag = {sequence.tagName: sequence for sequence in sequences}
        for number in range(1, len(sequences) + 1):
            sequence = by_tag.get(f"sequence_{number}")
            if sequence is None:
                raise SequenceFileError("Invalid sequence numbering")
            settings = _child(sequence, "settings")
            name = _child(settings, "sequence_name") if settings is not None else None
            names.append(_text(name if name is not None else _child(sequence, "sequence_name")))
        return names

    def steps(self, sequence):
        result = {"steps_list": [step.tagName for step in _indexed_children(sequence, _STEP_TAG)]}
        settings = _child(sequence, "settings")
        if settings is not None:
            result["control_number"] = _text(_child(settings, "control_number"))
            result["next_step"] = _text(_child(settings, "next_step"))
        return result

    def set_setting(self, sequence, field, value):
        if value is None:
            raise SequenceInputError(f"Missing {field}")
        if field in ("control_number", "next_step") and not re.fullmatch(r"-?[0-9]+", value):
            raise SequenceInputError(f"Invalid {field}")
        settings = _child(sequence, "settings")
        if settings is None:
            settings = _append(sequence, "settings")
        _set_text(settings, field, value)

    def add_sequence(self):
        number = self._next_index(self.root, "sequence")
        sequence = _append(self.root, f"sequence_{number}")
        self.set_setting(sequence, "control_number", "0")
        self.set_setting(sequence, "next_step", "1")
        self.set_setting(sequence, "sequence_name", f"Sequence {number}")
        self.add_step(sequence)

    def remove_sequence(self, sequence):
        self.root.removeChild(sequence)
        _normalize_indices(_indexed_children(self.root, _SEQUENCE_TAG), "sequence")

    def add_step(self, sequence):
        number = self._next_index(sequence, "step")
        node = _append(sequence, f"step_{number}")
        for field, value in _DEFAULT_STEP.items():
            _set_text(node, field, value)
        return number

    def remove_step(self, sequence, step):
        sequence.removeChild(step)
        _normalize_indices(_indexed_children(sequence, _STEP_TAG), "step")

    def replace_step(self, sequence, step, fields):
        replacement = self.tree.createElement(step.tagName)
        for field, value in fields.items():
            _set_text(replacement, field, str(value))
        sequence.replaceChild(replacement, step)

    @staticmethod
    def _next_index(parent, prefix):
        number = 1
        while _child(parent, f"{prefix}_{number}") is not None:
            number += 1
        return number


def _read(path):
    try:
        return SequenceDocument(minidom.parse(str(path)))
    except (OSError, ExpatError, LookupError) as error:
        raise SequenceFileError("Unable to read sequence file") from error


def read(path=None):
    with _LOCK:
        return _read(_PATH if path is None else path)


def _replace(path, tree):
    mode = stat.S_IMODE(path.stat().st_mode)
    descriptor, temporary = tempfile.mkstemp(prefix=".sequences-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(tree.toxml(encoding="UTF-8"))
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, mode)
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


@contextmanager
def edit():
    with _LOCK:
        try:
            path = _PATH.resolve()
        except (OSError, RuntimeError) as error:
            raise SequenceFileError("Unable to read sequence file") from error
        document = _read(path)
        yield document
        try:
            _replace(path, document.tree)
        except OSError as error:
            raise SequenceFileError("Unable to write sequence file") from error
