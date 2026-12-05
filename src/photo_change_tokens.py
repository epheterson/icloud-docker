"""Skip a photos pass when iCloud reports nothing changed since the last complete one.

Every photos pass lists the whole library, which on a large one takes most of
an hour even when nothing changed. iCloud keeps a change feed per library: a
sync token read now, and ``changes/zone`` answering what changed since it.

The pass itself is untouched. Before it, one ``zones/list`` reads each
library's token; if every library has a token saved by the last complete
pass and its feed since then holds nothing that touches files, the pass is
skipped. Anything else -- a change, an unknown record type, an error, a
missing or rejected token, a full pass more than a week ago -- runs the pass
as before. The token saved is the one read *before* the pass, and only once
the pass succeeds, so a change made during a pass is seen by the next one.
"""

import time
from typing import Any

from src import config_parser, get_logger, web_signals

LOGGER = get_logger()

# A full pass runs at least this often whatever the feed says, so a file
# removed or damaged on disk, or anything the feed misses, is put right.
FULL_PASS_EVERY_SECONDS = 7 * 24 * 3600

# Record types that change on their own without touching any file this app
# writes. Anything not listed here counts as a change.
HARMLESS_RECORD_TYPES = frozenset({"CPLMemory", "CPLLibraryInfo"})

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


def _quiet_since(photos, library: str, token: str) -> bool:
    """True when nothing that touches files changed in ``library`` since ``token``."""
    zone = {"zoneName": library}
    for _ in range(_MAX_PAGES):
        answer = _post(photos, "changes/zone", {"zones": [{"zoneID": zone, "syncToken": token, "resultsLimit": 200}]})
        result = (answer.get("zones") or [{}])[0]
        if "serverErrorCode" in result:
            LOGGER.info(f"Photo change feed refused the saved token ({result['serverErrorCode']}), running a full pass")
            return False
        changed = sorted({r.get("recordType") for r in result.get("records") or []} - HARMLESS_RECORD_TYPES, key=str)
        if changed:
            LOGGER.info(f"Photos changed in iCloud since the last complete pass ({', '.join(map(str, changed))}), running it")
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
    try:
        return all(_quiet_since(photos, library, tokens[library]) for library in now)
    except Exception as e:  # noqa: BLE001 - unsure means a full pass
        LOGGER.info(f"Photo change check failed, running a full pass: {e!s}")
        return False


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
    return nothing_changed(photos, saved, current_tokens(photos, names))
