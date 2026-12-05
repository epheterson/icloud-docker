"""Tests for skipping a photos pass when iCloud reports no change (``src.photo_change_tokens``)."""

import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from src import photo_change_tokens as tokens
from src import web_signals


class _Reply:
    def __init__(self, body, status=200):
        self.body, self.status = body, status

    def raise_for_status(self):
        if self.status >= 400:
            raise OSError(f"HTTP {self.status}")

    def json(self):
        return self.body


class _Photos:
    """Answers zones/list with ``zones`` and changes/zone from ``feeds`` (library -> list of replies)."""

    def __init__(self, zones=None, feeds=None, libraries=("PrimarySync",)):
        self.zones = zones if zones is not None else {"PrimarySync": "t-now"}
        self.feeds = feeds or {}
        self.libraries = {name: object() for name in libraries}
        self._service_endpoint = "https://example.invalid/private"
        self.params = {}
        self.asked = []
        self.session = SimpleNamespace(post=self._post)

    def _post(self, url, params=None, json=None, timeout=None):
        if url.endswith("zones/list"):
            if isinstance(self.zones, Exception):
                raise self.zones
            return _Reply({"zones": [{"zoneID": {"zoneName": n}, "syncToken": t} for n, t in self.zones.items()]})
        ask = json["zones"][0]
        self.asked.append((ask["zoneID"]["zoneName"], ask["syncToken"]))
        return self.feeds[ask["zoneID"]["zoneName"]].pop(0)


def _page(records=(), more=False, token="t-next", error=None):
    zone = {"records": [{"recordType": r} for r in records], "moreComing": more, "syncToken": token}
    if error:
        zone = {"serverErrorCode": error}
    return _Reply({"zones": [zone]})


class _OwnState(unittest.TestCase):
    """Each test gets its own state file: the session's is shared by every test."""

    def setUp(self):
        import shutil
        import tempfile

        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        patcher = patch.object(web_signals, "_config_dir", return_value=tmp)
        patcher.start()
        self.addCleanup(patcher.stop)


def _saved(full_at=None, **library_tokens):
    return {"tokens": library_tokens or {"PrimarySync": "t-saved"}, "full_at": full_at or time.time()}


class TestCurrentTokens(unittest.TestCase):
    def test_each_wanted_library(self):
        photos = _Photos(zones={"PrimarySync": "a", "SharedSync-1": "b", "Other": "c"})
        self.assertEqual(tokens.current_tokens(photos, ["PrimarySync", "SharedSync-1"]), {"PrimarySync": "a", "SharedSync-1": "b"})

    def test_any_missing_token_or_error_means_none(self):
        self.assertIsNone(tokens.current_tokens(_Photos(zones={"PrimarySync": None}), ["PrimarySync"]))
        self.assertIsNone(tokens.current_tokens(_Photos(), ["PrimarySync", "SharedSync-1"]))
        self.assertIsNone(tokens.current_tokens(_Photos(), []))
        self.assertIsNone(tokens.current_tokens(_Photos(zones=OSError("down")), ["PrimarySync"]))


class TestNothingChanged(unittest.TestCase):
    NOW = {"PrimarySync": "t-now"}

    def test_a_quiet_feed_skips(self):
        photos = _Photos(feeds={"PrimarySync": [_page()]})
        self.assertTrue(tokens.nothing_changed(photos, _saved(), self.NOW))
        self.assertEqual(photos.asked, [("PrimarySync", "t-saved")])

    def test_records_that_touch_no_file_still_skip_across_pages(self):
        photos = _Photos(feeds={"PrimarySync": [_page(["CPLMemory"], more=True, token="t-2"), _page(["CPLLibraryInfo"])]})
        self.assertTrue(tokens.nothing_changed(photos, _saved(), self.NOW))
        self.assertEqual(photos.asked[1], ("PrimarySync", "t-2"))

    def test_any_other_record_runs_the_pass(self):
        for kind in ("CPLAsset", "CPLMaster", "CPLContainerRelation", None):
            photos = _Photos(feeds={"PrimarySync": [_page(["CPLMemory", kind])]})
            self.assertFalse(tokens.nothing_changed(photos, _saved(), self.NOW), kind)

    def test_the_log_says_what_changed(self):
        photos = _Photos(feeds={"PrimarySync": [_page(["CPLMemory", "CPLMaster", "CPLAsset", "CPLAsset"])]})
        with self.assertLogs(tokens.LOGGER, level="INFO") as logs:
            self.assertFalse(tokens.nothing_changed(photos, _saved(), self.NOW))
        self.assertIn("(CPLAsset, CPLMaster), running it", logs.output[0])

    def test_a_refused_token_an_error_or_an_endless_feed_runs_the_pass(self):
        refused = _Photos(feeds={"PrimarySync": [_page(error="BAD_REQUEST")]})
        self.assertFalse(tokens.nothing_changed(refused, _saved(), self.NOW))
        broken = _Photos(feeds={"PrimarySync": [_Reply({}, status=500)]})
        self.assertFalse(tokens.nothing_changed(broken, _saved(), self.NOW))
        endless = _Photos(feeds={"PrimarySync": [_page(more=True) for _ in range(9)]})
        self.assertFalse(tokens.nothing_changed(endless, _saved(), self.NOW))
        self.assertEqual(len(endless.asked), 5)

    def test_without_a_usable_saved_state_the_pass_runs(self):
        photos = _Photos()
        for saved in (None, "junk", {"tokens": "x", "full_at": 1}, {"tokens": {}, "full_at": "x"}):
            self.assertFalse(tokens.nothing_changed(photos, saved, self.NOW), saved)
        self.assertFalse(tokens.nothing_changed(photos, _saved(), None))
        # A library the last pass did not cover, such as one just added.
        self.assertFalse(tokens.nothing_changed(photos, _saved(), {**self.NOW, "SharedSync-1": "t"}))
        self.assertEqual(photos.asked, [])

    def test_a_full_pass_runs_at_least_weekly(self):
        old = time.time() - tokens.FULL_PASS_EVERY_SECONDS - 1
        self.assertFalse(tokens.nothing_changed(_Photos(), _saved(full_at=old), self.NOW))


class TestSkipPass(_OwnState):
    CONFIG = {"photos": {}}

    def test_reads_the_saved_tokens_and_asks_every_library(self):
        web_signals.record_photo_change_tokens({"PrimarySync": "t-saved", "SharedSync-1": "s-saved"})
        photos = _Photos(
            zones={"PrimarySync": "t-now", "SharedSync-1": "s-now"},
            feeds={"PrimarySync": [_page()], "SharedSync-1": [_page()]},
            libraries=("PrimarySync", "SharedSync-1"),
        )
        self.assertTrue(tokens.skip_pass(self.CONFIG, photos))
        self.assertEqual(sorted(photos.asked), [("PrimarySync", "t-saved"), ("SharedSync-1", "s-saved")])

    def test_only_the_filtered_libraries(self):
        web_signals.record_photo_change_tokens({"PrimarySync": "t-saved"})
        photos = _Photos(feeds={"PrimarySync": [_page()]}, libraries=("PrimarySync", "SharedSync-1"))
        self.assertTrue(tokens.skip_pass({"photos": {"filters": {"libraries": ["PrimarySync"]}}}, photos))

    def test_no_saved_tokens_or_no_libraries_runs_the_pass(self):
        self.assertFalse(tokens.skip_pass(self.CONFIG, _Photos()))
        broken = _Photos()
        with patch.object(_Photos, "libraries", property(lambda self: 1 / 0), create=True):
            self.assertFalse(tokens.skip_pass(self.CONFIG, broken))


if __name__ == "__main__":
    unittest.main()


class TestTheTokensAreSavedOnlyAfterACleanPass(_OwnState):
    def _run(self, albums_result=(1, 0), failing=None):
        import tempfile
        from unittest.mock import MagicMock

        from src import sync_photos

        photos = MagicMock()
        photos.libraries = {"PrimarySync": MagicMock(indexing_state="FINISHED")}
        cfg = {"app": {"root": "/icloud"}, "photos": {"destination": "photos"}}

        def fake_albums(*a, **k):
            if failing:
                k["failed_libraries"].add(failing)
            return albums_result

        with (
            patch.object(sync_photos, "_sync_albums_by_configuration", side_effect=fake_albums),
            patch.object(sync_photos.config_parser, "prepare_photos_destination", return_value=tempfile.mkdtemp()),
            patch.object(tokens, "current_tokens", return_value={"PrimarySync": "t-before"}),
        ):
            sync_photos.sync_photos(config=cfg, photos=photos)
        return web_signals.get_sync_state("photos").get("change_tokens")

    def test_a_clean_pass_saves_the_token_read_before_it(self):
        saved = self._run()
        self.assertEqual(saved["tokens"], {"PrimarySync": "t-before"})
        self.assertGreater(saved["full_at"], 0)

    def test_a_failed_download_saves_nothing(self):
        self.assertIsNone(self._run(albums_result=(1, 2)))

    def test_a_failed_library_saves_nothing(self):
        self.assertIsNone(self._run(failing="PrimarySync"))
