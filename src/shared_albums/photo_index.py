"""Index of the household's library photos, for matching Shared Album photos.

The photo pass already holds everything the index needs (capture time, name,
kind, fingerprint, size and the path it computed), so building it costs no
file reads. It is written only when ``photos.shared_albums`` is on; when it is
off the recorder below is inactive and the photo pass does nothing extra.

The file is keyed by capture second. Paths are stored relative to the photos
destination so a moved mount does not break them.
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING

from src import get_logger
from src.shared_albums import state_file_path

if TYPE_CHECKING:
    from datetime import datetime

LOGGER = get_logger()

INDEX_FILENAME = "photo-index.json"
FORMAT_VERSION = 1
# Anything this early is a missing date (iCloudPy falls back to the epoch), not a capture time.
_MIN_CAPTURE_SECOND = 86400


@dataclass(frozen=True)
class Entry:
    """One library file a Shared Album photo can match.

    Attributes:
        library: Library the photo came from
        path: File path, relative to the photos destination
        taken: Capture time in whole seconds since the epoch
        stem: File name without its extension
        kind: ``photo`` or ``video``
        fingerprint: Apple's fingerprint of the original, when it has one
        pixels: Width times height of the original, 0 when unknown
    """

    library: str
    path: str
    taken: int
    stem: str
    kind: str
    fingerprint: str | None
    pixels: int


class PhotoIndex:
    """Library photos by capture second and by fingerprint."""

    def __init__(self, path: str):
        """Create an empty index that saves to ``path``."""
        self.path = path
        self._by_second: dict[int, list[Entry]] = {}
        self._by_fingerprint: dict[str, list[Entry]] = {}
        self._seen: set[tuple[str, str]] = set()
        self._complete: set[str] = set()

    def add(  # noqa: PLR0913 - one field per matching rule
        self,
        library: str,
        path: str,
        taken: datetime,
        stem: str,
        kind: str,
        fingerprint: str | None,
        pixels: int,
    ) -> None:
        """Record one library file. Adding the same library and path again is a no-op."""
        key = (library, path)
        if key in self._seen:
            return
        self._seen.add(key)
        self._insert(Entry(library, path, int(taken.timestamp()), stem, kind, fingerprint, pixels))

    def _insert(self, entry: Entry) -> None:
        """Put an entry into both lookups."""
        self._by_second.setdefault(entry.taken, []).append(entry)
        if entry.fingerprint:
            self._by_fingerprint.setdefault(entry.fingerprint, []).append(entry)

    def by_fingerprint(self, fingerprint: str) -> list[Entry]:
        """Entries whose original has this fingerprint."""
        return list(self._by_fingerprint.get(fingerprint, []))

    def by_second(self, second: int) -> list[Entry]:
        """Entries captured in this whole second."""
        return list(self._by_second.get(second, []))

    def entries(self) -> list[Entry]:
        """Every entry, in capture order."""
        return [entry for second in sorted(self._by_second) for entry in self._by_second[second]]

    def mark_complete(self, libraries: set[str]) -> None:
        """Say which libraries the pass that built this index finished."""
        self._complete = set(libraries)

    def complete_for(self, libraries: set[str]) -> bool:
        """True only when the last photo pass finished every one of ``libraries``."""
        return set(libraries) <= self._complete

    def save(self) -> None:
        """Write the index atomically (temp file, then rename)."""
        entries = {str(second): [asdict(e) for e in found] for second, found in sorted(self._by_second.items())}
        data = {"version": FORMAT_VERSION, "complete": sorted(self._complete), "entries": entries}
        folder = os.path.dirname(self.path) or "."
        os.makedirs(folder, exist_ok=True)
        fd, temp_path = tempfile.mkstemp(dir=folder, prefix=".photo-index-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f, separators=(",", ":"))
            os.replace(temp_path, self.path)
        except BaseException:
            if os.path.exists(temp_path):
                os.unlink(temp_path)
            raise

    @classmethod
    def load(cls, path: str) -> PhotoIndex | None:
        """Read an index; None when the file is missing, corrupt or another version."""
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            if data["version"] != FORMAT_VERSION:
                return None
            index = cls(path)
            index._complete = {str(name) for name in data["complete"]}
            for found in data["entries"].values():
                for raw in found:
                    entry = Entry(**raw)
                    index._seen.add((entry.library, entry.path))
                    index._insert(entry)
        except OSError, ValueError, KeyError, TypeError, AttributeError:
            return None
        return index


def default_path() -> str:
    """Where the photo index lives, beside the other state files."""
    return state_file_path(INDEX_FILENAME)


# The photo pass records into one index at a time. Photos are collected one at
# a time on the sync thread, but the lock keeps the recorder safe regardless.
_LOCK = threading.Lock()
_ACTIVE: PhotoIndex | None = None
_ROOT: str | None = None
_LIBRARY: str | None = None


def start_pass(index: PhotoIndex | None, root: str | None = None) -> None:
    """Begin a photo pass. ``None`` makes recording a no-op (the setting is off).

    Args:
        index: Index to fill, or None
        root: Photos destination; recorded paths are stored relative to it
    """
    global _ACTIVE, _ROOT, _LIBRARY
    with _LOCK:
        _ACTIVE, _ROOT, _LIBRARY = index, root, None


def set_library(library: str) -> None:
    """Name the library the photos recorded next belong to."""
    global _LIBRARY
    _LIBRARY = library


def _pixels(photo) -> int:
    """Width times height of the original, 0 when iCloud does not say."""
    try:
        width, height = photo.dimensions
        return int(width) * int(height)
    except KeyError, TypeError, ValueError:
        return 0


def record_photo(photo, file_size: str, path: str) -> None:
    """Record a library photo the pass has just seen, existing or new.

    Does nothing when no pass is recording. The paired video of a Live Photo is
    not a photo of its own and is skipped, as is anything without a capture time.
    Never raises: a record the index cannot read is simply not matched.
    """
    index = _ACTIVE
    if index is None or _LIBRARY is None or file_size.startswith("live_video_"):
        return
    try:
        taken = photo.created
        if taken.timestamp() < _MIN_CAPTURE_SECOND:
            return
        fields = photo._master_record["fields"]  # noqa: SLF001 - no public accessor for the fingerprint
        fingerprint = (fields.get("resOriginalFingerprint") or {}).get("value")
        stem = os.path.splitext(photo.filename)[0]
        kind = "video" if photo.item_type == "movie" else "photo"
        rel = os.path.relpath(path, _ROOT) if _ROOT else path
        with _LOCK:
            index.add(_LIBRARY, rel, taken, stem, kind, fingerprint, _pixels(photo))
    except KeyError, TypeError, AttributeError, ValueError, OverflowError, OSError:
        LOGGER.debug("Photo index: skipped a photo whose details could not be read.")


def finish_pass(libraries: list[str], not_finished: set[str]) -> None:
    """End a pass: mark the libraries it finished, save, and stop recording.

    Args:
        libraries: Libraries the pass synced
        not_finished: Those among them that failed or are still being indexed
    """
    index = _ACTIVE
    start_pass(None)
    if index is None:
        return
    index.mark_complete({name for name in libraries if name not in not_finished})
    try:
        index.save()
    except OSError as e:
        LOGGER.warning(f"Could not write the photo index: {e!s}")
