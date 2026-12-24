"""Carry iCloud Shared Library hearts into Immich.

Runs after the photo pass. Immich reads the folder this app writes, so a photo is
found by its path, never by time or name. A small ledger remembers every heart
seen, so only a heart this step set is ever cleared, and one someone cleared in
Immich is not put back.

.. code-block:: yaml

    photos:
      immich_hearts:
        mode: dry_run                    # or on; anything else is off
        url: http://immich.example:2283
        folder: /photos                  # Immich's path of the photos destination
        api_key_file: /config/immich_api_key   # needs asset.read and asset.update

A dry run only reads. Without a key it can still count the hearts in iCloud.
"""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass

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

# Ledger values: we set it, it was there before us, or we were about to set it
# when the run stopped (so the next run sets it again).
OURS, THEIRS, SETTING = "ours", "theirs", "setting"


@dataclass(frozen=True)
class Settings:
    """The ``photos.immich_hearts`` setting once it is on."""

    write: bool
    url: str
    folder: str
    api_key_file: str


def settings(config: dict) -> Settings | None:
    """The setting, or None when it is off or not usable (which logs a warning)."""
    raw = config_parser.get_config_value_or_none(config=config, config_path=["photos", "immich_hearts"])
    if not raw:
        return None
    mode = raw.get("mode") if isinstance(raw, dict) else None
    # YAML reads a bare ``on`` as true and ``off`` as false.
    if mode in (None, False, "off"):
        return None
    if mode not in (True, "on", "dry_run") or not raw.get("url") or not raw.get("folder"):
        LOGGER.warning("photos.immich_hearts needs mode (on, dry_run or off), url and folder; leaving it off.")
        return None
    return Settings(
        write=mode != "dry_run",
        url=str(raw["url"]).rstrip("/"),
        folder=str(raw["folder"]).rstrip("/"),
        api_key_file=str(raw.get("api_key_file") or "/config/immich_api_key"),
    )


class Immich:
    """The two Immich calls this needs."""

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

    def heart(self, ids: list[str], value: bool) -> None:
        """Set or clear the heart on these assets."""
        answer = requests.put(
            f"{self._url}/api/assets",
            headers=self._headers,
            json={"ids": ids, "isFavorite": value},
            timeout=_TIMEOUT,
        )
        answer.raise_for_status()


def _batches(items: list) -> list[list]:
    return [items[i : i + _BATCH] for i in range(0, len(items), _BATCH)]


def _load_ledger() -> dict[str, dict]:
    """Every heart seen, by iCloud photo id. A ledger that can't be read raises, so nothing is written."""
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
    # A renamed file is a new photo to Immich, so its heart is set afresh.
    to_set = {
        photo: path
        for photo, (path, hearted) in hearts.items()
        if hearted and (photo not in ledger or ledger[photo]["path"] != path or ledger[photo]["by"] == SETTING)
    }
    # Only a photo iCloud says is not hearted; one missing from the pass is left alone.
    unhearted = [photo for photo in ledger if photo in hearts and not hearts[photo][1]]
    key = _read_key(chosen.api_key_file)
    if key is None:
        LOGGER.warning(
            f"Immich hearts: no API key in {chosen.api_key_file}, so nothing was looked up. "
            f"iCloud has {sum(h for _, h in hearts.values())} hearts, {len(to_set)} not yet carried over.",
        )
        return
    immich = Immich(chosen.url, key)
    _set(chosen, immich, ledger, to_set)
    _clear(chosen, immich, ledger, unhearted)


def _set(chosen: Settings, immich: Immich, ledger: dict, to_set: dict[str, str]) -> None:
    """Heart the photos that are not hearted in Immich yet."""
    done = already = missing = 0
    for batch in _batches(list(to_set)):
        found = immich.find([f"{chosen.folder}/{to_set[photo]}" for photo in batch])
        new = {}
        for photo in batch:
            asset = found.get(f"{chosen.folder}/{to_set[photo]}")
            if asset is None:
                missing += 1  # Immich has not scanned it yet; the next run asks again
                continue
            stopped_midway = ledger.get(photo, {}).get("by") == SETTING
            if asset["isFavorite"] and not stopped_midway:
                already += 1
                entry = {"path": to_set[photo], "asset": asset["id"], "by": THEIRS}
            else:
                entry = new[photo] = {"path": to_set[photo], "asset": asset["id"], "by": SETTING}
            if chosen.write:
                ledger[photo] = entry
        done += len(new)
        if chosen.write:
            _save_ledger(ledger)
            if new:
                immich.heart([e["asset"] for e in new.values()], True)
                for entry in new.values():
                    entry["by"] = OURS
                _save_ledger(ledger)
    verb = "set" if chosen.write else "would set"
    LOGGER.info(f"Immich hearts: {verb} {done}, {already} already hearted, {missing} not in Immich yet")


def _clear(chosen: Settings, immich: Immich, ledger: dict, unhearted: list[str]) -> None:
    """Clear the hearts this step set whose photo is no longer hearted in iCloud."""
    ours = [photo for photo in unhearted if ledger[photo]["by"] != THEIRS]
    if len(ours) > MAX_CLEARS:
        LOGGER.warning(
            f"Immich hearts: {len(ours)} un-hearted at once is over the limit of {MAX_CLEARS}; clearing none.",
        )
        return
    if chosen.write and unhearted:
        if ours:
            _unheart(chosen, immich, ledger, ours)
        for photo in unhearted:
            del ledger[photo]
        _save_ledger(ledger)
    if unhearted:
        verb = "cleared" if chosen.write else "would clear"
        LOGGER.info(f"Immich hearts: {verb} {len(ours)}, left {len(unhearted) - len(ours)} that Immich had already")


def _unheart(chosen: Settings, immich: Immich, ledger: dict, photos: list[str]) -> None:
    """Clear these hearts, skipping assets Immich no longer has: one unknown id fails the whole call."""
    found = immich.find([f"{chosen.folder}/{ledger[photo]['path']}" for photo in photos])
    still_there = {asset["id"] for asset in found.values()}
    if ids := [ledger[photo]["asset"] for photo in photos if ledger[photo]["asset"] in still_there]:
        immich.heart(ids, False)


def undo(config: dict) -> int:
    """Clear every heart this step set, and forget them. Returns how many."""
    chosen = settings(config)
    key = _read_key(chosen.api_key_file) if chosen else None
    if key is None:
        msg = "photos.immich_hearts must be configured, with a key, to undo it."
        raise SystemExit(msg)
    ledger = _load_ledger()
    ours = [photo for photo, entry in ledger.items() if entry["by"] != THEIRS]
    immich = Immich(chosen.url, key)
    for batch in _batches(ours):
        _unheart(chosen, immich, ledger, batch)
        for photo in batch:
            del ledger[photo]
        _save_ledger(ledger)
    return len(ours)


if __name__ == "__main__":  # pragma: no cover - python -m src.immich_hearts undo
    if sys.argv[1:] != ["undo"]:
        msg = "usage: python -m src.immich_hearts undo"
        raise SystemExit(msg)
    from src import read_config

    print(f"Cleared {undo(read_config())} hearts.")  # noqa: T201
