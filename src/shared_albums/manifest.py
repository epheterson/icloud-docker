"""Album manifests: ``Shared Albums/<Album>.json``, one per album.

A manifest lists every photo in album order and says where its file is, so a
photo that is not in the album's folder (because the household's library
already holds it, or another album holds the file) can always be found.
Paths are relative to the photos destination. A manifest is rewritten only
when its content changes, so backups do not churn.
"""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass, fields, replace
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Collection

    from src.shared_albums.state import AlbumState

# How a photo was recognised in the library: an exact fingerprint, the same
# capture second and name, a visual check, or only a hint that it may be one.
MATCH_FINGERPRINT = "fingerprint"
MATCH_TIME_AND_NAME = "time and name"
MATCH_LOOKED_THE_SAME = "looked the same"
MATCH_POSSIBLE_DUPLICATE = "possible duplicate"


@dataclass(frozen=True)
class ManifestItem:
    """One photo or video of an album.

    Attributes:
        id: Apple's id for the asset; how a later cycle recognises it
        file: Path relative to the photos destination, or None when no local file holds it
        added_by: First name of the person who added it
        added: When it was added to the album (ISO date-time)
        taken: When it was captured (ISO date-time)
        kind: ``photo`` or ``video``
        live_video: Path of a Live Photo's video, relative to the photos destination
        in_library: True when the file is in a household library, not the album folder
        match: How the library file was recognised; one of the ``MATCH_*`` values
        removed: Date the item vanished from the album (YYYY-MM-DD); its file stays
    """

    id: str
    file: str | None
    added_by: str | None = None
    added: str | None = None
    taken: str | None = None
    kind: str | None = None
    live_video: str | None = None
    in_library: bool = False
    match: str | None = None
    removed: str | None = None


def _item_dict(item: ManifestItem) -> dict[str, Any]:
    """An item as it appears in the manifest: unset fields are left out."""
    result: dict[str, Any] = {"id": item.id, "file": item.file}
    for name in ("added_by", "added", "taken", "kind", "live_video", "match", "removed"):
        value = getattr(item, name)
        if value is not None:
            result[name] = value
    if item.in_library:
        result["in_library"] = True
    return result


def build_manifest(album: AlbumState, items: list[ManifestItem], subscribed_by: list[str]) -> dict[str, Any]:
    """Build an album's manifest.

    Args:
        album: The album's state (name, owner and the created, added and removed dates)
        items: Its photos in album order; vanished ones carry ``removed``
        subscribed_by: The household accounts that see the album

    Returns:
        A JSON-ready dict
    """
    return {
        "album": album.name,
        "id": album.guid,
        "owner": album.owner,
        "subscribed_by": list(subscribed_by),
        "created": album.created,
        "added": album.added,
        "removed": album.removed,
        "items": [_item_dict(item) for item in items],
    }


def read_items(path: str) -> list[ManifestItem]:
    """Read the items of an existing manifest; empty when it is missing or unreadable."""
    try:
        with open(path, encoding="utf-8") as f:
            raw_items = json.load(f)["items"]
        known = {f.name for f in fields(ManifestItem)}
        return [ManifestItem(**{k: v for k, v in raw.items() if k in known}) for raw in raw_items]
    except OSError, ValueError, KeyError, TypeError, AttributeError:
        return []


def write_if_changed(path: str, manifest: dict[str, Any]) -> bool:
    """Write the manifest atomically, but only when its bytes would change.

    Keys are sorted and the output is stable, so an unchanged album leaves the
    file (and its modification time) alone.

    Returns:
        True when the file was written, False when it already held these bytes
    """
    payload = (json.dumps(manifest, indent=2, sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8")
    try:
        with open(path, "rb") as f:
            if f.read() == payload:
                return False
    except OSError:
        pass
    folder = os.path.dirname(path) or "."
    os.makedirs(folder, exist_ok=True)
    fd, temp_path = tempfile.mkstemp(dir=folder, prefix=".manifest-", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(payload)
        os.replace(temp_path, path)
    except BaseException:
        if os.path.exists(temp_path):
            os.unlink(temp_path)
        raise
    return True


def mark_removed(old_items: list[ManifestItem], current_ids: Collection[str], today: str) -> list[ManifestItem]:
    """The items an album used to hold and no longer lists, marked removed.

    An item is stamped with ``today`` the first time it is seen missing and
    keeps that date afterwards. Their files are never touched: the caller
    appends these after the current items.

    Args:
        old_items: Items from the album's previous manifest
        current_ids: Asset ids the album lists now
        today: Date to stamp (YYYY-MM-DD)

    Returns:
        The vanished items only, in their old order
    """
    current = set(current_ids)
    return [item if item.removed else replace(item, removed=today) for item in old_items if item.id not in current]
