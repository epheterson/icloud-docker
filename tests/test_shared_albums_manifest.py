"""Tests for Shared Album manifests."""

import json
import os

import pytest

from src.shared_albums.manifest import (
    MATCH_FINGERPRINT,
    MATCH_POSSIBLE_DUPLICATE,
    MATCH_TIME_AND_NAME,
    ManifestItem,
    build_manifest,
    mark_removed,
    read_items,
    write_if_changed,
)
from src.shared_albums.state import AlbumState


def _album(removed=None):
    return AlbumState(
        guid="A1",
        name="Beach Week",
        folder="Beach Week",
        ctag="t1",
        owner="Sam",
        created="2024-06-30T19:04:00Z",
        added="2026-12-01",
        removed=removed,
    )


def _items():
    return [
        ManifestItem(
            id="S1",
            file="Shared Albums/Beach Week/IMG_8812.JPG",
            added_by="Sam",
            added="2025-07-05T18:02:11Z",
            taken="2025-07-04T13:22:10Z",
            kind="photo",
            live_video="Shared Albums/Beach Week/IMG_8812.MOV",
        ),
        ManifestItem(
            id="S2",
            file="Alex/2025/07/04/IMG_1234.HEIC",
            added_by="Alex",
            kind="photo",
            in_library=True,
            match=MATCH_TIME_AND_NAME,
        ),
        ManifestItem(id="S3", file=None, added_by="Alex", in_library=True, match=MATCH_FINGERPRINT),
        ManifestItem(id="S4", file="Shared Albums/Beach Week/IMG_9001.JPG", removed="2026-12-01"),
    ]


class TestBuildManifest:
    def test_manifest_shape_matches_spec(self):
        manifest = build_manifest(_album(), _items(), ["main", "alex"])
        assert {k: manifest[k] for k in manifest if k != "items"} == {
            "album": "Beach Week",
            "id": "A1",
            "owner": "Sam",
            "subscribed_by": ["main", "alex"],
            "created": "2024-06-30T19:04:00Z",
            "added": "2026-12-01",
            "removed": None,
        }
        first, library, missing, removed = manifest["items"]
        assert first == {
            "id": "S1",
            "file": "Shared Albums/Beach Week/IMG_8812.JPG",
            "added_by": "Sam",
            "added": "2025-07-05T18:02:11Z",
            "taken": "2025-07-04T13:22:10Z",
            "kind": "photo",
            "live_video": "Shared Albums/Beach Week/IMG_8812.MOV",
        }
        assert library == {
            "id": "S2",
            "file": "Alex/2025/07/04/IMG_1234.HEIC",
            "added_by": "Alex",
            "kind": "photo",
            "in_library": True,
            "match": "time and name",
        }
        assert missing["file"] is None
        assert missing["match"] == "fingerprint"
        assert removed == {"id": "S4", "file": "Shared Albums/Beach Week/IMG_9001.JPG", "removed": "2026-12-01"}
        assert [i["id"] for i in manifest["items"]] == ["S1", "S2", "S3", "S4"]

    def test_album_gone_sets_album_removed(self):
        manifest = build_manifest(_album(removed="2026-12-09"), [], [])
        assert manifest["removed"] == "2026-12-09"
        assert manifest["created"] == "2024-06-30T19:04:00Z"
        assert manifest["added"] == "2026-12-01"
        assert manifest["items"] == []

    def test_match_vocabulary(self):
        assert MATCH_POSSIBLE_DUPLICATE == "possible duplicate"


class TestWriteIfChanged:
    def test_writes_stable_sorted_output(self, tmp_path):
        path = str(tmp_path / "Shared Albums" / "Beach Week.json")
        manifest = build_manifest(_album(), _items(), ["main"])
        assert write_if_changed(path, manifest) is True
        text = open(path, encoding="utf-8").read()
        assert text.endswith("\n")
        assert json.loads(text) == manifest
        assert text.index('"added"') < text.index('"album"') < text.index('"items"')
        assert os.listdir(os.path.dirname(path)) == ["Beach Week.json"]

    def test_unchanged_manifest_not_rewritten(self, tmp_path):
        path = str(tmp_path / "Beach Week.json")
        manifest = build_manifest(_album(), _items(), ["main"])
        write_if_changed(path, manifest)
        os.utime(path, (1_000_000, 1_000_000))
        assert write_if_changed(path, manifest) is False
        assert os.stat(path).st_mtime == 1_000_000

    def test_changed_manifest_is_rewritten(self, tmp_path):
        path = str(tmp_path / "Beach Week.json")
        write_if_changed(path, build_manifest(_album(), _items(), ["main"]))
        os.utime(path, (1_000_000, 1_000_000))
        assert write_if_changed(path, build_manifest(_album(), _items(), ["main", "alex"])) is True
        assert os.stat(path).st_mtime > 1_000_000
        assert json.load(open(path, encoding="utf-8"))["subscribed_by"] == ["main", "alex"]

    def test_failed_write_leaves_the_old_manifest_and_no_temp_file(self, tmp_path):
        from unittest.mock import patch

        path = str(tmp_path / "Beach Week.json")
        write_if_changed(path, build_manifest(_album(), [], ["main"]))
        before = open(path, "rb").read()
        with patch("src.shared_albums.manifest.os.replace", side_effect=OSError("disk full")), pytest.raises(OSError):
            write_if_changed(path, build_manifest(_album(), _items(), ["main"]))
        assert open(path, "rb").read() == before
        assert os.listdir(tmp_path) == ["Beach Week.json"]


class TestMarkRemoved:
    def test_vanished_item_marked_once_and_kept(self):
        old = _items()[:2]
        gone = mark_removed(old, {"S2"}, "2026-12-05")
        assert [i.id for i in gone] == ["S1"]
        assert gone[0].removed == "2026-12-05"
        assert gone[0].file == "Shared Albums/Beach Week/IMG_8812.JPG"
        # Seen missing again later: the first date stands.
        again = mark_removed(gone, set(), "2026-12-20")
        assert again[0].removed == "2026-12-05"

    def test_listed_items_are_not_returned(self):
        assert mark_removed(_items(), {"S1", "S2", "S3", "S4"}, "2026-12-05") == []

    def test_deleted_album_keeps_folder_and_manifest_with_created_added_removed(self, tmp_path):
        folder = tmp_path / "Shared Albums" / "Beach Week"
        folder.mkdir(parents=True)
        photo = folder / "IMG_8812.JPG"
        photo.write_bytes(b"x")
        path = str(tmp_path / "Shared Albums" / "Beach Week.json")
        write_if_changed(path, build_manifest(_album(), _items()[:1], ["main"]))

        # The album vanishes from iCloud: nothing is listed any more.
        album = _album(removed="2026-12-09")
        gone = mark_removed(read_items(path), set(), "2026-12-09")
        assert write_if_changed(path, build_manifest(album, gone, ["main"])) is True

        manifest = json.load(open(path, encoding="utf-8"))
        assert (manifest["created"], manifest["added"], manifest["removed"]) == (
            "2024-06-30T19:04:00Z",
            "2026-12-01",
            "2026-12-09",
        )
        assert manifest["items"][0]["removed"] == "2026-12-09"
        assert photo.read_bytes() == b"x"


class TestReadItems:
    def test_round_trip(self, tmp_path):
        path = str(tmp_path / "Beach Week.json")
        write_if_changed(path, build_manifest(_album(), _items(), ["main"]))
        assert read_items(path) == _items()

    def test_missing_or_unreadable_gives_empty(self, tmp_path):
        assert read_items(str(tmp_path / "nope.json")) == []
        bad = tmp_path / "bad.json"
        bad.write_text("{not json")
        assert read_items(str(bad)) == []
        bad.write_text(json.dumps({"items": [{"no": "id"}]}))
        assert read_items(str(bad)) == []

    def test_unknown_keys_are_ignored(self, tmp_path):
        path = tmp_path / "m.json"
        path.write_text(json.dumps({"items": [{"id": "S1", "file": None, "later": 1}]}))
        assert read_items(str(path)) == [ManifestItem(id="S1", file=None)]
