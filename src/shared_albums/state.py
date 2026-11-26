"""Shared Albums state: which albums are known, their folders, and the change cursor.

Lives at ``/config/shared-albums.json`` beside the other state files. Album
objects come from icloudpy and are used here by their attributes only:
``guid``, ``name`` and ``owner_first_name``.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import unicodedata
from dataclasses import asdict, dataclass, field, fields
from typing import Any

from src import get_logger
from src.shared_albums import state_file_path

LOGGER = get_logger()

STATE_FILENAME = "shared-albums.json"
FORMAT_VERSION = 1
FALLBACK_FOLDER_NAME = "Untitled album"
_MAX_FOLDER_NAME = 120
# Characters a filesystem (or an SMB share) cannot hold, plus control characters.
_UNSAFE = re.compile(r'[\x00-\x1f\x7f/\\:*?"<>|]')


@dataclass
class AlbumState:
    """What this backup knows about one album.

    Attributes:
        guid: Apple's album id
        name: The album's name as of the last cycle
        folder: Folder under ``Shared Albums/`` (also the manifest's name, plus ``.json``)
        ctag: Change tag from the last complete listing; None until one succeeds
        owner: Owner's first name, when known
        created: When the owner made the album (ISO date-time from Apple), or None
        added: Date this backup first saw the album. Never changes.
        removed: Date the album disappeared from iCloud; cleared if it comes back
    """

    guid: str
    name: str
    folder: str
    ctag: str | None
    owner: str | None
    created: str | None
    added: str
    removed: str | None = None


@dataclass
class SharedAlbumsState:
    """The change cursor and every album ever seen, kept after it disappears."""

    path: str = field(default_factory=lambda: state_file_path(STATE_FILENAME))
    rootctag: str | None = None
    albums: dict[str, AlbumState] = field(default_factory=dict)

    @classmethod
    def load(cls, path: str | None = None) -> SharedAlbumsState:
        """Read the state; an empty one when the file is missing.

        A corrupt or other-version file is moved aside as ``<name>.corrupt`` and
        an empty state is returned, so the next cycle re-lists everything rather
        than stopping. Nothing is ever deleted because of it.
        """
        path = path or state_file_path(STATE_FILENAME)
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
        except FileNotFoundError:
            return cls(path=path)
        except OSError, ValueError:
            data = None
        try:
            if data is None or data["version"] != FORMAT_VERSION:
                msg = "unreadable shared albums state"
                raise ValueError(msg)
            known = {f.name for f in fields(AlbumState)}
            albums = {
                str(guid): AlbumState(**{k: v for k, v in raw.items() if k in known})
                for guid, raw in data["albums"].items()
            }
            return cls(path=path, rootctag=data["rootctag"], albums=albums)
        except ValueError, KeyError, TypeError, AttributeError:
            LOGGER.warning("The Shared Albums state file could not be read; starting over and keeping a copy.")
            try:
                os.replace(path, path + ".corrupt")
            except OSError:
                LOGGER.warning("Could not set the unreadable Shared Albums state file aside.")
            return cls(path=path)

    def save(self) -> None:
        """Write the state atomically (temp file, then rename)."""
        data: dict[str, Any] = {
            "version": FORMAT_VERSION,
            "rootctag": self.rootctag,
            "albums": {guid: asdict(album) for guid, album in sorted(self.albums.items())},
        }
        folder = os.path.dirname(self.path) or "."
        os.makedirs(folder, exist_ok=True)
        fd, temp_path = tempfile.mkstemp(dir=folder, prefix=".shared-albums-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2, sort_keys=True, ensure_ascii=False)
                f.write("\n")
            os.replace(temp_path, self.path)
        except BaseException:
            if os.path.exists(temp_path):
                os.unlink(temp_path)
            raise


def clean_folder_name(name: str | None) -> str:
    """Make an album name safe to use as a folder name.

    Characters a filesystem cannot hold become ``_``, the result is NFC
    normalized and trimmed, and an empty or dot-only name gets a fixed
    fallback. Apostrophes, spaces and non-Latin letters are kept.
    """
    cleaned = _UNSAFE.sub("_", unicodedata.normalize("NFC", name or ""))
    cleaned = " ".join(cleaned.split())[:_MAX_FOLDER_NAME].strip(" .")
    return cleaned or FALLBACK_FOLDER_NAME


def assign_folder(state: SharedAlbumsState, album) -> str:
    """Choose the album's folder name under ``Shared Albums/``.

    An album that is already known and has not been renamed keeps its folder.
    Otherwise the cleaned name is used, and when another album already holds
    it (compared without regard to case, as macOS and SMB shares do) the
    owner's first name is added, then ``(2)``, ``(3)`` and so on. Folders of
    albums that have disappeared stay reserved. Nothing is changed in
    ``state``; the caller records the result and renames on disk.

    Args:
        state: The known albums
        album: Album from icloudpy (``guid``, ``name``, ``owner_first_name``)

    Returns:
        The folder, relative to ``Shared Albums/``
    """
    known = state.albums.get(album.guid)
    if known is not None and known.name == album.name:
        return known.folder
    taken = {a.folder.casefold() for guid, a in state.albums.items() if guid != album.guid}
    base = clean_folder_name(album.name)
    owner = clean_folder_name(album.owner_first_name) if album.owner_first_name else None
    if owner:
        base_candidates = [base, f"{base} ({owner})"]
    else:
        base_candidates = [base]
    for candidate in base_candidates:
        if candidate.casefold() not in taken:
            return candidate
    number = 2
    while f"{base_candidates[-1]} ({number})".casefold() in taken:
        number += 1
    return f"{base_candidates[-1]} ({number})"


def rename_on_disk(root: str, old: str, new: str) -> bool:
    """Move an album's folder and manifest to a new name.

    Args:
        root: The ``Shared Albums`` directory
        old: Current folder name
        new: New folder name

    Returns:
        True when the album now lives at ``new`` (including when there was
        nothing on disk to move). False, with nothing changed, when the target
        folder or manifest already exists or a move failed; the caller keeps
        ``old``.
    """
    if old == new:
        return True
    pairs = [
        (os.path.join(root, old), os.path.join(root, new)),
        (os.path.join(root, f"{old}.json"), os.path.join(root, f"{new}.json")),
    ]
    if any(os.path.lexists(target) for _, target in pairs):
        return False
    moved: list[tuple[str, str]] = []
    try:
        for source, target in pairs:
            if os.path.lexists(source):
                os.rename(source, target)
                moved.append((source, target))
    except OSError as e:
        LOGGER.warning(f"Could not rename a Shared Album folder: {e!s}")
        for source, target in reversed(moved):
            os.rename(target, source)
        return False
    return True
