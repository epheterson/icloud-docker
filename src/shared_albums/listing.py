"""Listing only the albums that changed.

Listing an album is the slow part of Shared Albums (Apple signs download
URLs for every size of every asset), so a cycle reads the cheap change tags
first and re-lists only the albums whose tag moved. An album that cannot be
listed is left exactly as it was, so the next cycle tries it again and an
error can never delete or hide anything.

The service and its albums are icloudpy's ``SharedStreamsService`` and
``SharedAlbum``, used by their attributes only: ``changes(rootctag)``,
``views(albums)``, and per album ``guid``, ``name``, ``ctag`` and ``assets()``.
"""

from __future__ import annotations

import unicodedata
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from src import get_logger

if TYPE_CHECKING:
    from collections.abc import Collection

    from src.shared_albums.state import SharedAlbumsState

LOGGER = get_logger()


@dataclass
class Listing:
    """What one cycle found.

    Attributes:
        seen: Albums Apple lists now, minus excluded ones, in Apple's order
        relisted: Assets of each album that was listed in full this cycle, by guid
        failed: Albums whose listing failed; nothing about them changes
        gone: Albums in the state that Apple no longer lists
        rootctag: The cursor to save once the whole cycle succeeds
    """

    seen: list[Any] = field(default_factory=list)
    relisted: dict[str, list[Any]] = field(default_factory=dict)
    failed: set[str] = field(default_factory=set)
    gone: set[str] = field(default_factory=set)
    rootctag: str | None = None


def _excluded(album: Any, exclude: Collection[str]) -> bool:
    """Whether the album's name is in the exclude list (compared as NFC text)."""
    return bool(exclude) and album.name is not None and unicodedata.normalize("NFC", album.name) in exclude


def needs_listing(album: Any, state: SharedAlbumsState, changed_ids: set[str]) -> bool:
    """Whether an album has to be listed again.

    That is so when it is new, when it came back after being removed, when its
    change tag moved or could not be read, or when Apple names it as changed.
    """
    known = state.albums.get(album.guid)
    return (
        known is None
        or known.removed is not None
        or known.ctag is None
        or album.ctag is None
        or album.ctag != known.ctag
        or album.guid in changed_ids
    )


def list_changes(service: Any, state: SharedAlbumsState, exclude: Collection[str]) -> Listing:
    """Read the albums and list the ones that changed.

    Args:
        service: icloudpy's shared streams service
        state: What was saved last cycle; not modified here
        exclude: Album names (NFC) that are not backed up

    Returns:
        The listing. ``getchanges`` or the tag lookup failing raises, before
        anything has been listed, so a failed cycle changes nothing.
    """
    changes = service.changes(state.rootctag)
    service.views(changes.albums)
    listing = Listing(rootctag=changes.rootctag)
    for album in changes.albums:
        if _excluded(album, exclude):
            continue
        listing.seen.append(album)
        if not needs_listing(album, state, changes.changed_ids):
            continue
        try:
            listing.relisted[album.guid] = list(album.assets())
        except Exception as e:  # noqa: BLE001 - any failure leaves the album as it was
            LOGGER.warning(f"A Shared Album could not be listed this cycle and will be tried again: {type(e).__name__}")
            listing.failed.add(album.guid)
    listed = {album.guid for album in changes.albums}
    listing.gone = {
        guid
        for guid, known in state.albums.items()
        if guid not in listed
        and known.removed is None
        and not (exclude and unicodedata.normalize("NFC", known.name) in exclude)
    }
    return listing
