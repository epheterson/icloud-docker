"""Whose file is this? Proof, for ``photos.preserve_originals_as_bak``.

With that setting an edit takes its original's name and the original is renamed,
so a pass renames and replaces files that are already there. Photos can share a
name, a size and a time, so none of those says whose file it is. Two things do:

- Apple's fingerprint of a version is a hash of its bytes, so a file on disk can
  be checked against the photo iCloud describes now.
- An older edit's fingerprint is gone from iCloud. So every file written while
  the setting is on is noted in a ledger: the path, whose it is, and the file's
  size and time.

A file neither can vouch for is unproven: it is left alone.

The ledger is one JSON object per line, the last one for a path counts. Adding a
line costs the same however long the file is, and a line cut short by a crash
loses only itself. A lost ledger costs hashing, never a photo.
"""

import base64
import hashlib
import json
import os
import sys
import threading

from src import get_logger
from src.photo_path_utils import LIVE_VIDEO_EDIT

LOGGER = get_logger()

EDITS = frozenset({"full", LIVE_VIDEO_EDIT})
ORIGINALS = frozenset({"original", "live_video_original"})

_FILENAME = ".photo-files.jsonl"
_LOCK = threading.Lock()
_entries_by_path: dict[str, dict[str, list]] = {}
_unwritable: set[str] = set()  # ledgers the log already complained about

# What Apple hashes in front of a file's bytes, and the byte it puts before the digest.
_SALT = b"com.apple.XattrObjectSalt\0com.apple.DataObjectSalt\0"
_VERSION = b"\x01"


def _record_fields(photo, name: str) -> dict:
    record = getattr(photo, name, None)
    return (record.get("fields") or {}) if isinstance(record, dict) else {}


def fingerprint(photo, file_size: str) -> str | None:
    """Apple's fingerprint of this version, from the record icloudpy reads the version from."""
    prefix = {
        "original": "resOriginal",
        "live_video_original": "resOriginalVidCompl",
        "full": "resVidFull" if photo.item_type == "movie" else "resJPEGFull",
        LIVE_VIDEO_EDIT: "resVidCompl",
    }[file_size]
    fields = _record_fields(photo, "_asset_record")
    if f"{prefix}Res" not in fields:
        fields = _record_fields(photo, "_master_record")
    return (fields.get(f"{prefix}Fingerprint") or {}).get("value")


def file_fingerprint(path: str) -> str:
    """The fingerprint Apple would give the file at ``path``."""
    with open(path, "rb") as f:
        digest = hashlib.file_digest(f, lambda: hashlib.sha1(_SALT, usedforsecurity=False))
    return base64.b64encode(_VERSION + digest.digest()).decode()


def is_proven(photo, file_size: str, path: str) -> bool:
    """Whether the bytes at ``path`` are this version of this photo. Reads the whole file."""
    expected = fingerprint(photo, file_size)
    try:
        return expected is not None and file_fingerprint(path) == expected
    except OSError:
        return False


def _owner(photo, file_size: str) -> str:
    """Copies of one photo share its original, but each has its own edit."""
    record = getattr(photo, "_asset_record", None)
    asset_id = record.get("recordName") if isinstance(record, dict) else None
    return asset_id if asset_id and file_size in EDITS else photo.id


def _ledger_path() -> str:
    """Resolve the ledger path under the config directory, as ``served_size_ledger`` does."""
    cookie_dir = sys.modules["src"].DEFAULT_COOKIE_DIRECTORY
    return os.path.join(os.path.dirname(cookie_dir) or "/config", _FILENAME)


def _parse(line: str) -> tuple[str, list] | None:
    """[path, owner, version, fingerprint, size, mtime], or [path] once that file is gone; None for anything else."""
    try:
        path, *entry = json.loads(line)
    except (ValueError, TypeError):
        return None
    is_entry = len(entry) == 5 and isinstance(entry[0], str) and isinstance(entry[1], str)
    return (path, entry) if isinstance(path, str) and (is_entry or not entry) else None


def _entries(ledger: str) -> dict[str, list]:
    """Load and cache the ledger; unreadable lines are skipped. Call with the lock held."""
    if ledger not in _entries_by_path:
        entries: dict[str, list] = {}
        try:
            with open(ledger, encoding="utf-8", errors="replace") as f:
                entries.update(filter(None, map(_parse, f)))
        except FileNotFoundError:
            pass
        except OSError as e:
            LOGGER.warning(f"Could not read {ledger}, checking photos by their contents instead: {e!s}")
        _entries_by_path[ledger] = entries
    return _entries_by_path[ledger]


def _write(path: str, entry: list) -> bool:
    """Add a line to the ledger; False, said once in the log, when it cannot be written."""
    ledger = _ledger_path()
    with _LOCK:
        if _entries(ledger).get(path) == entry:
            return True
        try:
            os.makedirs(os.path.dirname(ledger), exist_ok=True)
            with open(ledger, "a", encoding="utf-8") as f:
                # A line cut short by a crash must not swallow this one.
                f.write(f"\n{json.dumps([path, *entry])}\n")
        except OSError as e:
            if ledger not in _unwritable:
                LOGGER.warning(
                    f"Could not write {ledger}: {e!s}. Until it can be written, no photo file is renamed or replaced.",
                )
            _unwritable.add(ledger)
            return False
        _unwritable.discard(ledger)
        _entries(ledger)[path] = entry
        return True


def _stamp(path: str) -> list[int]:
    stat = os.stat(path)
    return [stat.st_size, stat.st_mtime_ns]


def _identity(photo, file_size: str) -> list:
    return [_owner(photo, file_size), file_size, fingerprint(photo, file_size)]


def note(photo, file_size: str, path: str) -> None:
    """Remember that the file at ``path`` is this version of this photo."""
    _write(path, [*_identity(photo, file_size), *_stamp(path)])


def forget(path: str) -> bool:
    """Before another file lands on this name: note that whose it is, is not known yet.

    If the app stops between writing the file and noting it, the name must not
    be trusted by its size, nor by an old note about the file that had it before.
    False when that could not be written: then the old note stands, and the file
    it is about has to stay.
    """
    return _write(path, [])


def _noted(path: str) -> list | None:
    """[owner, version, fingerprint] of the file at ``path``, when it is still the noted one."""
    with _LOCK:
        entry = _entries(_ledger_path()).get(path)
    try:
        return entry[:3] if entry and entry[3:] == _stamp(path) else None
    except OSError:
        return None


def is_mentioned(path: str) -> bool:
    """Whether the ledger has anything on this name, even if about another file."""
    with _LOCK:
        return path in _entries(_ledger_path())


def noted_as(photo, file_size: str, path: str, taken: bool = False) -> bool | None:
    """Whether the ledger says the file is this version of this photo; None when it does not know the file.

    The same bytes under another ID also count (a photo that was imported again,
    or moved to another library), unless this pass gave the file to another photo.
    """
    noted = _noted(path)
    if noted is None:
        return None
    wanted = _identity(photo, file_size)
    return noted == wanted or (not taken and wanted[2] is not None and noted[1:] == wanted[1:])


def is_own_edit(photo, path: str) -> bool:
    """Whether the file at ``path`` is an edit of this photo, current or older."""
    noted = _noted(path)
    return noted is not None and noted[1] in EDITS and noted[0] == _owner(photo, noted[1])
