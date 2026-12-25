"""Skip a photos pass when iCloud reports nothing changed since the last complete one.

Every photos pass lists the whole library, which on a large one takes most of
an hour even when nothing changed. iCloud keeps a change feed per library: a
sync token read now, and ``changes/zone`` answering what changed since it.

The pass itself is untouched. Before it, one ``zones/list`` reads each
library's token; if every library has a token saved by the last complete
pass and its feed since then holds nothing that touches files, the pass is
skipped.

A household library changes all day without touching a file: on-device
analysis, favourites, views, a photo moved to Recently Deleted and back. When
the last pass also wrote the photo index, each changed photo record is
compared with it, and only a new photo, a photo gone from the listing, an
edit added or removed, or a new capture date runs the pass. Without the
index, any photo record does.

Anything else -- an unknown record type, an error, a missing or rejected
token, changed photo settings, a full pass more than a week ago -- runs the
pass as before. The token saved is the one read *before* the pass, and only
once the pass succeeds, so a change made during a pass is seen by the next one.
"""

import functools
import hashlib
import json
import time
from collections import Counter
from typing import Any

from src import config_parser, get_logger, immich_hearts, photo_path_utils, web_signals
from src.shared_albums import photo_index

LOGGER = get_logger()

# A full pass runs at least this often whatever the feed says, so a file
# removed or damaged on disk, or anything the feed misses, is put right.
FULL_PASS_EVERY_SECONDS = 7 * 24 * 3600

# Record types that change on their own without touching any file this app
# writes. Anything not listed here counts as a change.
HARMLESS_RECORD_TYPES = frozenset({"CPLMemory", "CPLLibraryInfo", "CPLPerson", "CPLSharedLibraryQuota"})

# Set on a photo's record when it leaves the library listing.
_GONE_FIELDS = ("isDeleted", "isExpunged", "isHidden", "trashReason")

# Pages of the feed read before giving up and running the pass: a quiet
# library answers in one.
_MAX_PAGES = 5


def _post(photos, path: str, body: dict) -> dict:
    response = photos.session.post(
        f"{photos._service_endpoint}/{path}",  # noqa: SLF001 - icloudpy keeps no public handle
        params=photos.params,
        json=body,
        timeout=60,
    )
    response.raise_for_status()
    return response.json()


def settings_key(config: dict) -> str:
    """A short digest of the photo settings, which decide what a pass writes and where.

    The interval is left out: it only says when a pass runs.
    """
    settings = {k: v for k, v in (config.get("photos") or {}).items() if k != "sync_interval"}
    return hashlib.sha256(json.dumps(settings, sort_keys=True, default=str).encode()).hexdigest()[:16]


def current_tokens(photos, libraries) -> dict[str, str] | None:
    """Each library's sync token now, or None when any is unavailable."""
    try:
        zones = _post(photos, "zones/list", {})["zones"]
        tokens = {z["zoneID"]["zoneName"]: z.get("syncToken") for z in zones}
        wanted = {str(name): tokens.get(name) for name in libraries}
    except Exception as e:  # noqa: BLE001 - no token means a full pass, never a failure
        LOGGER.info(f"Photo change check unavailable, running a full pass: {e!s}")
        return None
    return wanted if wanted and all(isinstance(t, str) and t for t in wanted.values()) else None


def _value(fields: dict, name: str) -> Any:
    return (fields.get(name) or {}).get("value")


def _touches_files(record: dict, library: str, load_index) -> str:
    """Why a changed record could change a file on disk, or "" when it can't.

    Unsure counts as a change. ``load_index()`` gives the photo index, or None
    when there is none to trust. The reason goes in the log, so a pass that
    runs every time shows whether photos really changed or the check couldn't tell.
    """
    kind = record.get("recordType")
    if record.get("deleted"):
        return "deleted"
    if kind in HARMLESS_RECORD_TYPES:
        return ""
    if kind not in ("CPLAsset", "CPLMaster"):
        return f"other {kind}"
    if (found := load_index()) is None:
        return "no index"
    fields = record.get("fields") or {}
    if kind == "CPLMaster":
        known = found.by_asset(library, record.get("recordName"))
        if not known:
            return "new photo"
        fingerprint = _value(fields, "resOriginalFingerprint")
        originals = [e for e in known if e.variant in (photo_index.ORIGINAL, photo_index.LIVE_VIDEO)]
        return "new original" if any(e.fingerprint != fingerprint for e in originals) else ""
    master = (_value(fields, "masterRef") or {}).get("recordName")
    if master is None:
        # The owner's private stub of a Shared Library photo: on-device analysis, no file.
        return "" if _value(fields, "isSparsePrivateRecord") else "no original"
    known = found.by_asset(library, master)
    if not known:
        return "new photo"
    if any(_value(fields, name) for name in _GONE_FIELDS):
        return "removed"
    edited = any(f"{prefix}Res" in fields for prefix in photo_path_utils._EDIT_RENDITION_PREFIXES)  # noqa: SLF001
    taken = _value(fields, "assetDate")
    if any(e.edited != edited for e in known):
        return "edit"
    edit = photo_index.edit_fingerprint(record)
    if any(e.fingerprint != edit for e in known if e.variant == photo_index.EDIT):
        return "new edit"
    variants = {e.variant for e in known}
    if {photo_index.EDIT, photo_index.LIVE_VIDEO} <= variants:
        movies = {e.fingerprint for e in known if e.variant == photo_path_utils.LIVE_VIDEO_EDIT} or {None}
        if movies != {photo_index.edited_movie_fingerprint(record)}:
            return "new edit"
    if not isinstance(taken, int | float) or any(e.taken != int(taken / 1000) for e in known):
        return "capture date"
    hearted = photo_index.is_hearted(record)
    if library.startswith(immich_hearts.SHARED_LIBRARY_PREFIX) and any(
        e.favorite is not None and e.favorite != hearted for e in known if e.variant == photo_index.ORIGINAL
    ):
        return "heart"
    return ""


def _quiet_since(photos, library: str, token: str, load_index) -> bool:
    """True when nothing that touches files changed in ``library`` since ``token``."""
    zone = {"zoneName": library}
    for _ in range(_MAX_PAGES):
        answer = _post(photos, "changes/zone", {"zones": [{"zoneID": zone, "syncToken": token, "resultsLimit": 200}]})
        result = (answer.get("zones") or [{}])[0]
        if "serverErrorCode" in result:
            LOGGER.info(f"Photo change feed refused the saved token ({result['serverErrorCode']}), running a full pass")
            return False
        records = result.get("records") or []
        reasons = Counter(why for r in records if (why := _touches_files(r, library, load_index)))
        if reasons:
            summary = ", ".join(f"{n} {why}" for why, n in reasons.most_common())
            LOGGER.info(f"Photos changed in iCloud since the last complete pass ({summary}), running it")
            return False
        if not result.get("moreComing"):
            return True
        token = result.get("syncToken") or token
    return False


def nothing_changed(photos, saved: Any, now: dict[str, str] | None) -> bool:
    """True when the pass can be skipped: see the module docstring for the rules."""
    if not now or not isinstance(saved, dict):
        return False
    tokens = saved.get("tokens")
    full_at = saved.get("full_at")
    if not isinstance(tokens, dict) or not isinstance(full_at, int | float):
        return False
    if time.time() - full_at >= FULL_PASS_EVERY_SECONDS:
        return False
    if any(not tokens.get(library) for library in now):
        return False
    load_index = functools.cache(lambda: _index_for(saved, list(now)))
    try:
        return all(_quiet_since(photos, library, tokens[library], load_index) for library in now)
    except Exception as e:  # noqa: BLE001 - unsure means a full pass
        LOGGER.info(f"Photo change check failed, running a full pass: {e!s}")
        return False


def _index_for(saved: dict, libraries: list[str]):
    """The photo index, when the pass that saved these tokens wrote it for every library.

    Only the primary account's pass writes it, so a member's check never reads it.
    """
    if saved.get("indexed") is not True or web_signals.ACCOUNT.get() is not None:
        return None
    index = photo_index.PhotoIndex.load(photo_index.default_path())
    return index if index is not None and index.complete_for(set(libraries)) else None


def skip_pass(config: dict, photos) -> bool:
    """True when iCloud reports no photo change since the last complete pass.

    The caller then skips the pass, and the disk walks around it, entirely.
    """
    libraries = config_parser.get_config_value_or_none(config=config, config_path=["photos", "filters", "libraries"])
    try:
        names = list(libraries if libraries is not None else photos.libraries)
    except Exception as e:  # noqa: BLE001 - unsure means a full pass
        LOGGER.debug(f"Could not list photo libraries for the change check: {e!s}")
        return False
    saved = web_signals.get_sync_state("photos").get("change_tokens")
    if isinstance(saved, dict) and saved.get("settings") != settings_key(config):
        LOGGER.info("Photo settings changed since the last complete pass, running a full pass")
        return False
    return nothing_changed(photos, saved, current_tokens(photos, names))
