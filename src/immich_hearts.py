"""Carry iCloud Shared Library hearts into Immich.

Runs after the photo pass. Immich reads the folder this app writes, so a photo is
found by its path, never by time or name. A small ledger remembers every heart
seen, by path, so only a heart this step set is ever cleared, and one someone
cleared in Immich is not put back.

.. code-block:: yaml

    photos:
      immich_hearts:
        mode: dry_run                    # or on; anything else is off
        url: http://immich.example:2283
        folder: /photos                  # Immich's path of the photos destination
        api_key_file: /config/immich_api_key   # needs asset.read and asset.update
        only: [2026/12/IMG_1.HEIC]       # optional: set hearts only on these files, for a trial
        max_clears: 50                   # optional: more un-hearts than this at once clears none

A dry run only reads. Without a key it can still count the hearts in iCloud.

To take back every heart this step set, turn ``mode`` to off or dry_run (while it
is on, the next pass would set them again), let a running pass finish, then run
``python -m src.immich_hearts undo``.
"""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass, field

import requests

from src import config_parser, get_logger
from src.shared_albums import atomic_write, photo_index, state_file_path

LOGGER = get_logger()

LEDGER_FILENAME = "immich-hearts.json"
SHARED_LIBRARY_PREFIX = "SharedSync-"
# More un-hearts than this in one run looks like a bad listing, not a person.
MAX_CLEARS = 50
_BATCH = 200
_TIMEOUT = 60

# Ledger values: we set it, someone set it in Immich, we set it and someone
# cleared it there, or our write to it may not have finished (so the next run
# does what iCloud says now).
OURS, THEIRS, CLEARED, SETTING = "ours", "theirs", "cleared", "setting"


@dataclass(frozen=True)
class Settings:
    """The ``photos.immich_hearts`` setting once it is on."""

    write: bool
    url: str
    folder: str
    api_key_file: str
    only: list[str] | None
    max_clears: int


def settings(config: dict, *, undo: bool = False) -> Settings | None:
    """The setting, or None when it is off or not usable (which logs a warning).

    ``undo`` asks where Immich is even while the step is off.
    """
    raw = config_parser.get_config_value_or_none(config=config, config_path=["photos", "immich_hearts"])
    if not raw:
        return None
    mode = raw.get("mode") if isinstance(raw, dict) else None
    # YAML reads a bare ``on`` as true and ``off`` as false.
    if mode in (None, False, "off") and not (undo and isinstance(raw, dict)):
        return None
    if mode not in (None, False, "off", True, "on", "dry_run") or not raw.get("url") or not raw.get("folder"):
        LOGGER.warning("photos.immich_hearts needs mode (on, dry_run or off), url and folder; leaving it off.")
        return None
    only, max_clears = raw.get("only"), raw.get("max_clears", MAX_CLEARS)
    if not isinstance(only, list | None) or type(max_clears) is not int:
        LOGGER.warning("photos.immich_hearts: only is a list of files and max_clears a number; leaving it off.")
        return None
    return Settings(
        write=mode in (True, "on"),
        url=str(raw["url"]).rstrip("/"),
        folder=str(raw["folder"]).rstrip("/"),
        api_key_file=str(raw.get("api_key_file") or "/config/immich_api_key"),
        only=only,
        max_clears=max_clears,
    )


class Immich:
    """The Immich calls this needs."""

    def __init__(self, url: str, key: str):
        """Talk to the server at ``url`` as the owner of ``key``."""
        self._url = url
        self._headers = {"x-api-key": key, "Accept": "application/json"}

    def find(self, paths: list[str]) -> dict[str, dict]:
        """The assets at exactly these paths, by path. Trashed ones are not returned."""
        found = {}
        for batch in _batches(paths):
            wanted = {"originalPath": {"in": batch}, "trashedAt": {"eq": None}}
            answer = requests.post(
                f"{self._url}/api/search/metadata",
                headers=self._headers,
                json={"filter": wanted, "size": 1000},
                timeout=_TIMEOUT,
            )
            answer.raise_for_status()
            found.update({a["originalPath"]: a for a in answer.json()["assets"]["items"]})
        return found

    def is_hearted(self, asset: str) -> bool | None:
        """Whether this asset is hearted, trashed or not; None when Immich no longer has it."""
        answer = requests.get(f"{self._url}/api/assets/{asset}", headers=self._headers, timeout=_TIMEOUT)
        if answer.status_code in (400, 404):  # Immich answers 400 for an id it does not know
            return None
        answer.raise_for_status()
        return answer.json()["isFavorite"]

    def heart(self, ids: list[str], value: bool) -> set[str]:
        """Set or clear the heart on these assets; returns the ones Immich accepted.

        One id it refuses fails the whole call, so then each is sent by itself.
        """
        accepted = set()
        for batch in _batches(ids):
            if self._put(batch, value):
                accepted.update(batch)
            else:
                accepted.update(i for i in batch if self._put([i], value))
        return accepted

    def _put(self, ids: list[str], value: bool) -> bool:
        answer = requests.put(
            f"{self._url}/api/assets",
            headers=self._headers,
            json={"ids": ids, "isFavorite": value},
            timeout=_TIMEOUT,
        )
        if answer.status_code == 400:  # noqa: PLR2004 - bad request: an id it does not know or own
            return False
        answer.raise_for_status()
        return True


def _batches(items: list) -> list[list]:
    return [items[i : i + _BATCH] for i in range(0, len(items), _BATCH)]


def _load_ledger() -> dict[str, dict]:
    """Every heart seen, by path. A ledger that can't be read raises, so nothing is written."""
    try:
        with open(state_file_path(LEDGER_FILENAME), encoding="utf-8") as f:
            return json.load(f)["hearts"]
    except FileNotFoundError:
        return {}


def _save_ledger(ledger: dict[str, dict]) -> None:
    atomic_write(state_file_path(LEDGER_FILENAME), json.dumps({"hearts": ledger}).encode("utf-8"))


def _read_key(path: str) -> str | None:
    try:
        with open(path, encoding="utf-8") as f:
            return f.read().strip() or None
    except OSError:
        return None


def sync_hearts(config: dict) -> None:
    """Bring Immich's hearts in line with the last complete photo pass."""
    chosen = settings(config)
    if chosen is None:
        return
    index = photo_index.PhotoIndex.load(photo_index.default_path())
    hearts = index.hearts(SHARED_LIBRARY_PREFIX) if index else {}
    if not hearts:
        LOGGER.info("Immich hearts: no complete Shared Library pass has recorded hearts yet; waiting for one.")
        return
    ledger = _load_ledger()
    # Two iCloud records can share one file; a heart on either counts.
    files: dict[str, _File] = {}
    for photo, (path, hearted) in hearts.items():
        file = files.setdefault(path, _File())
        file.photos.append(photo)
        file.hearted |= hearted
    key = _read_key(chosen.api_key_file)
    if key is None:
        wanted = [path for path, file in files.items() if file.hearted]
        LOGGER.warning(
            f"Immich hearts: no API key in {chosen.api_key_file}, so nothing was looked up. "
            f"iCloud has {len(wanted)} hearts, {sum(path not in ledger for path in wanted)} not yet carried over.",
        )
        return
    immich = Immich(chosen.url, key)
    _clear(chosen, immich, ledger, [path for path in ledger if _is_unhearted(path, ledger[path], files, hearts)])
    _set(chosen, immich, ledger, files)


@dataclass
class _File:
    """One file of the last pass: the iCloud photos it holds, and whether any is hearted."""

    photos: list[str] = field(default_factory=list)
    hearted: bool = False


def _is_unhearted(path: str, entry: dict, files: dict[str, _File], hearts: dict[str, tuple[str, bool]]) -> bool:
    """Whether iCloud says this heart is gone. A photo missing from the pass says nothing."""
    if path in files:
        return not files[path].hearted
    # The photo's file has another name now; its old one follows the photo.
    known = [hearts[photo][1] for photo in entry["photos"] if photo in hearts]
    return bool(known) and not any(known)


def _set(chosen: Settings, immich: Immich, ledger: dict, files: dict[str, _File]) -> None:
    """Heart the hearted photos that Immich does not have hearted yet."""
    before: dict[str, list[dict]] = {}
    for path, entry in ledger.items():
        for photo in entry["photos"]:
            if path not in files or photo not in files[path].photos:
                before.setdefault(photo, []).append(entry)

    def was_cleared(photos: list[str]) -> bool:
        """Whether someone cleared the heart of one of these photos under an earlier file name."""
        for entry in [entry for photo in photos for entry in before.get(photo, ())]:
            hearted = immich.is_hearted(entry["asset"])
            if (entry["by"] == CLEARED and not hearted) or (entry["by"] != SETTING and hearted is False):
                return True
        return False

    done = already = missing = cleared = held = refused = 0
    for batch in _batches([path for path, file in files.items() if file.hearted]):
        found = immich.find([f"{chosen.folder}/{path}" for path in batch])
        new, changed = {}, False
        for path in batch:
            asset = found.get(f"{chosen.folder}/{path}")
            if asset is None:
                missing += 1  # Immich has not scanned it yet, or has it in the trash; the next run asks again
                continue
            photos, entry = files[path].photos, ledger.get(path)
            # A new asset at a known path is a new photo to Immich, and another photo may reuse a file name.
            known = entry is not None and entry["asset"] == asset["id"]
            if known and entry["by"] != SETTING and not asset["isFavorite"]:
                known = bool(set(photos) & set(entry["photos"]))
            if known and entry["by"] != SETTING:
                by = entry["by"]
                if not asset["isFavorite"]:
                    by = CLEARED
                elif by == CLEARED:
                    by = THEIRS  # hearted again by hand
            elif asset["isFavorite"] and not known:
                already += 1
                by = THEIRS
            elif not known and was_cleared(photos):
                cleared += 1  # someone cleared it under its old name
                by = CLEARED
            elif chosen.only is not None and path not in chosen.only:
                held += 1
                continue
            else:
                by = SETTING
            fresh = {"asset": asset["id"], "by": by, "photos": photos}
            changed |= fresh != entry
            if by == SETTING:
                new[path] = fresh, entry
            if chosen.write:
                ledger[path] = fresh
        done += len(new)
        if chosen.write and changed:
            _save_ledger(ledger)
        if chosen.write and new:
            accepted = immich.heart([fresh["asset"] for fresh, _ in new.values()], True)
            for path, (fresh, entry) in new.items():
                if fresh["asset"] in accepted:
                    fresh["by"] = OURS
                    continue
                refused += 1
                del ledger[path]
                if entry is not None and entry["asset"] != fresh["asset"]:
                    ledger[path] = entry
            _save_ledger(ledger)
    verb = "set" if chosen.write else "would set"
    LOGGER.info(
        f"Immich hearts: {verb} {done - refused}, {already} already hearted, {missing} not in Immich now, "
        f"{cleared} cleared there before a rename, {held} not on the list, {refused} refused",
    )


def _clear(chosen: Settings, immich: Immich, ledger: dict, unhearted: list[str]) -> None:
    """Clear the hearts this step set whose photo is no longer hearted in iCloud."""
    if not unhearted:
        return
    theirs = [path for path in unhearted if ledger[path]["by"] in (THEIRS, CLEARED)]
    settled, ours, gone = _look_up(immich, ledger, [p for p in unhearted if ledger[p]["by"] in (OURS, SETTING)])
    if len(ours) > chosen.max_clears:
        LOGGER.warning(
            f"Immich hearts: {len(ours)} un-hearted at once is over the limit of {chosen.max_clears}; clearing none. "
            "If they are right, raise photos.immich_hearts.max_clears for one pass.",
        )
        ours = []
    if chosen.write:
        ours = _take_back(immich, ledger, ours)
        for path in theirs + settled:
            del ledger[path]
        _save_ledger(ledger)
    verb = "cleared" if chosen.write else "would clear"
    LOGGER.info(
        f"Immich hearts: {verb} {len(ours)}, left {len(theirs)} that people changed in Immich, "
        f"{len(gone)} no longer there",
    )


def _look_up(immich: Immich, ledger: dict, paths: list[str]) -> tuple[list, list, list]:
    """Sort our hearts into: already cleared by someone, still there, and gone from Immich.

    Asked by asset, not by path, so one in the trash or offline is reached too.
    """
    settled, ours, gone = [], [], []
    for path in paths:
        hearted = immich.is_hearted(ledger[path]["asset"])
        (gone if hearted is None else ours if hearted else settled).append(path)
    return settled, ours, gone


def _take_back(immich: Immich, ledger: dict, paths: list[str]) -> list[str]:
    """Clear these hearts and forget them. One Immich refuses stays in the ledger. Returns the cleared."""
    for path in paths:
        ledger[path]["by"] = SETTING
    _save_ledger(ledger)
    accepted = immich.heart([ledger[path]["asset"] for path in paths], False)
    cleared = [path for path in paths if ledger[path]["asset"] in accepted]
    for path in paths:
        ledger[path]["by"] = OURS
    for path in cleared:
        del ledger[path]
    return cleared


def undo(config: dict) -> tuple[int, int]:
    """Clear every heart this step set. Returns how many, and how many it could not reach.

    What people changed in Immich stays on record, so turning the step on again respects it.
    """
    chosen = settings(config, undo=True)
    if chosen and chosen.write:
        msg = "Set photos.immich_hearts.mode to off or dry_run first, or the next pass sets the hearts again."
        raise SystemExit(msg)
    key = _read_key(chosen.api_key_file) if chosen else None
    if key is None:
        msg = "photos.immich_hearts needs url, folder and a key to undo it."
        raise SystemExit(msg)
    ledger = _load_ledger()
    immich = Immich(chosen.url, key)
    settled, ours, _ = _look_up(immich, ledger, [p for p, e in ledger.items() if e["by"] in (OURS, SETTING)])
    cleared = _take_back(immich, ledger, ours)
    for path in settled:
        ledger[path]["by"] = CLEARED
    _save_ledger(ledger)
    return len(cleared), sum(e["by"] in (OURS, SETTING) for e in ledger.values())


if __name__ == "__main__":  # pragma: no cover - python -m src.immich_hearts undo
    if sys.argv[1:] != ["undo"]:
        msg = "usage: python -m src.immich_hearts undo"
        raise SystemExit(msg)
    from src import read_config

    cleared, left = undo(read_config())
    print(f"Cleared {cleared} hearts; {left} could not be reached and stay on the list.")  # noqa: T201
