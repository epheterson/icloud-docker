"""Tests for the photo index and its recording during the photo pass."""

import json
import os
import types
from datetime import UTC, datetime
from unittest.mock import patch

import pytest

import tests
from src import read_config, sync_photos
from src.photo_download_manager import collect_download_task, generate_photo_path
from src.shared_albums import photo_index
from src.shared_albums.photo_index import PhotoIndex
from tests import data

TAKEN = datetime(2025, 7, 4, 13, 22, 10, tzinfo=UTC)
SECOND = int(TAKEN.timestamp())


@pytest.fixture(autouse=True)
def _stop_recording():
    """A recorder left active by one test must not leak into the next."""
    photo_index.start_pass(None)
    yield
    photo_index.start_pass(None)


def _add(index, **overrides):
    values = {
        "library": "PrimarySync",
        "path": "Sam/2025/07/04/IMG_8812.HEIC",
        "taken": TAKEN,
        "stem": "IMG_8812",
        "kind": "photo",
        "fingerprint": "fp-beach-1",
        "pixels": 12_000_000,
    }
    values.update(overrides)
    index.add(**values)


def _photo(
    name="IMG_8812.JPG",
    size=4,
    item_type="image",
    fingerprint="fp-beach-1",
    created=TAKEN,
    dimensions=(4000, 3000),
):
    fields = {}
    if fingerprint is not None:
        fields["resOriginalFingerprint"] = {"value": fingerprint}
    return types.SimpleNamespace(
        id=f"ID-{name}",
        filename=name,
        created=created,
        item_type=item_type,
        dimensions=dimensions,
        versions={"original": {"type": "public.jpeg", "size": size}},
        _master_record={"recordName": f"ID-{name}", "fields": fields},
    )


class TestPhotoIndexFile:
    def test_index_round_trip(self, tmp_path):
        path = str(tmp_path / "photo-index.json")
        index = PhotoIndex(path)
        _add(index)
        _add(index, path="Alex/IMG_0001.MOV", stem="IMG_0001", kind="video", fingerprint=None, pixels=0)
        index.mark_complete({"PrimarySync"})
        index.save()
        loaded = PhotoIndex.load(path)
        assert [e.path for e in loaded.by_second(SECOND)] == ["Sam/2025/07/04/IMG_8812.HEIC", "Alex/IMG_0001.MOV"]
        assert loaded.by_fingerprint("fp-beach-1")[0].stem == "IMG_8812"
        assert loaded.by_fingerprint("nothing") == []
        assert loaded.by_second(SECOND + 1) == []
        assert loaded.complete_for({"PrimarySync"})
        assert not loaded.complete_for({"PrimarySync", "SharedLibrary"})
        assert [os.path.basename(p) for p in os.listdir(tmp_path)] == ["photo-index.json"]

    def test_adding_the_same_file_twice_keeps_one_entry(self):
        index = PhotoIndex("unused")
        _add(index)
        _add(index)
        assert len(index.by_second(SECOND)) == 1

    def test_index_other_version_loads_none(self, tmp_path):
        path = tmp_path / "photo-index.json"
        path.write_text(json.dumps({"version": 99, "complete": [], "entries": {}}))
        assert PhotoIndex.load(str(path)) is None

    @pytest.mark.parametrize(
        "content",
        ["{not json", "[]", '{"version": 1}', '{"version":1,"complete":[],"entries":{"1":[{"x":1}]}}'],
    )
    def test_index_corrupt_loads_none(self, tmp_path, content):
        path = tmp_path / "photo-index.json"
        path.write_text(content)
        assert PhotoIndex.load(str(path)) is None

    def test_missing_index_loads_none(self, tmp_path):
        assert PhotoIndex.load(str(tmp_path / "nope.json")) is None

    def test_failed_save_leaves_no_temp_file(self, tmp_path):
        index = PhotoIndex(str(tmp_path / "photo-index.json"))
        with (
            patch("src.shared_albums.photo_index.os.replace", side_effect=OSError("disk full")),
            pytest.raises(OSError),
        ):
            index.save()
        assert os.listdir(tmp_path) == []

    def test_default_path_is_beside_the_other_state_files(self):
        from src.web_signals import _state_path

        assert os.path.dirname(photo_index.default_path()) == os.path.dirname(_state_path())
        assert photo_index.default_path().endswith("photo-index.json")


class TestRecording:
    def test_photo_pass_records_existing_and_new_photos(self, tmp_path):
        root = str(tmp_path / "photos")
        index = PhotoIndex("unused")
        photo_index.start_pass(index, root=root)
        photo_index.set_library("PrimarySync")
        existing = _photo(
            "IMG_0001.JPG",
            size=4,
            fingerprint="fp-existing",
            created=datetime(2025, 7, 4, 13, 22, 11, tzinfo=UTC),
        )
        new = _photo("IMG_0002.JPG", size=9, fingerprint="fp-new", created=datetime(2025, 7, 4, 13, 22, 12, tzinfo=UTC))
        existing_path = generate_photo_path(existing, "original", root, None)
        os.makedirs(root, exist_ok=True)
        with open(existing_path, "wb") as f:
            f.write(b"data")

        assert collect_download_task(existing, "original", root, set(), None, None) is None
        task = collect_download_task(new, "original", root, set(), None, None)

        assert task is not None
        existing_entry = index.by_fingerprint("fp-existing")[0]
        assert existing_entry.path == os.path.relpath(existing_path, root)
        assert existing_entry.library == "PrimarySync"
        assert existing_entry.stem == "IMG_0001"
        assert existing_entry.kind == "photo"
        assert existing_entry.pixels == 12_000_000
        assert existing_entry.taken == SECOND + 1
        assert index.by_fingerprint("fp-new")[0].path == os.path.relpath(task.photo_path, root)

    def test_collision_branch_records_the_existing_suffix_copy(self, tmp_path):
        root = str(tmp_path)
        index = PhotoIndex("unused")
        photo_index.start_pass(index, root=root)
        photo_index.set_library("PrimarySync")
        photo = _photo("IMG_0003.JPG", size=4, fingerprint="fp-clash")
        from src.photo_path_utils import generate_photo_filename_with_metadata, set_default_filename_format

        set_default_filename_format("simple")
        try:
            plain = os.path.join(root, "IMG_0003.JPG")
            with open(plain, "wb") as f:
                f.write(b"another photo with the same name")
            suffix = os.path.join(root, generate_photo_filename_with_metadata(photo, "original", "metadata"))
            with open(suffix, "wb") as f:
                f.write(b"data")
            assert collect_download_task(photo, "original", root, set(), None, None) is None
        finally:
            set_default_filename_format("metadata")
        assert index.by_fingerprint("fp-clash")[0].path == os.path.basename(suffix)

    def test_recording_is_off_without_a_pass(self):
        photo_index.set_library("PrimarySync")
        photo_index.record_photo(_photo(), "original", "x/IMG_8812.JPG")  # no index, nothing to assert but no error

    def test_recording_needs_a_library(self):
        index = PhotoIndex("unused")
        photo_index.start_pass(index)
        photo_index.record_photo(_photo(), "original", "IMG_8812.JPG")
        assert index.by_second(SECOND) == []

    def test_live_video_is_not_a_photo_of_its_own(self):
        index = PhotoIndex("unused")
        photo_index.start_pass(index)
        photo_index.set_library("PrimarySync")
        photo_index.record_photo(_photo(), "live_video_original", "IMG_8812.MOV")
        assert index.by_second(SECOND) == []

    def test_photo_without_a_capture_time_is_skipped(self):
        index = PhotoIndex("unused")
        photo_index.start_pass(index)
        photo_index.set_library("PrimarySync")
        photo_index.record_photo(_photo(created=datetime.fromtimestamp(0, tz=UTC)), "original", "IMG_8812.JPG")
        assert index.entries() == []

    def test_movie_is_a_video_and_missing_details_are_tolerated(self):
        index = PhotoIndex("unused")
        photo_index.start_pass(index)
        photo_index.set_library("PrimarySync")
        photo = _photo("MOV_0001.MOV", item_type="movie", fingerprint=None, dimensions=None)
        photo_index.record_photo(photo, "original", "MOV_0001.MOV")
        entry = index.by_second(SECOND)[0]
        assert (entry.kind, entry.fingerprint, entry.pixels) == ("video", None, 0)

    def test_unreadable_photo_is_skipped_quietly(self):
        index = PhotoIndex("unused")
        photo_index.start_pass(index)
        photo_index.set_library("PrimarySync")
        photo_index.record_photo(_photo(name=None), "original", "x")  # no filename (some GoPro videos)
        assert index.entries() == []

    def test_without_a_root_the_path_is_kept_as_given(self):
        index = PhotoIndex("unused")
        photo_index.start_pass(index)
        photo_index.set_library("PrimarySync")
        photo_index.record_photo(_photo(), "original", "Sam/IMG_8812.JPG")
        assert index.by_second(SECOND)[0].path == "Sam/IMG_8812.JPG"


class TestFinishPass:
    def test_finish_marks_only_libraries_that_finished_and_saves(self, tmp_path):
        index = PhotoIndex(str(tmp_path / "photo-index.json"))
        photo_index.start_pass(index)
        photo_index.finish_pass(["PrimarySync", "SharedSync-1"], {"SharedSync-1"})
        loaded = PhotoIndex.load(index.path)
        assert loaded.complete_for({"PrimarySync"})
        assert not loaded.complete_for({"SharedSync-1"})
        # Recording stopped with the pass.
        photo_index.set_library("PrimarySync")
        photo_index.record_photo(_photo(), "original", "x")
        assert index.by_second(SECOND) == []

    def test_finish_with_no_pass_does_nothing(self):
        photo_index.finish_pass(["PrimarySync"], set())

    def test_unwritable_index_warns_and_does_not_raise(self, tmp_path, caplog):
        index = PhotoIndex(str(tmp_path / "photo-index.json"))
        photo_index.start_pass(index)
        with patch.object(PhotoIndex, "save", side_effect=OSError("read-only")):
            photo_index.finish_pass(["PrimarySync"], set())
        assert "Could not write the photo index" in caplog.text


class TestPhotoPass:
    """The whole photo pass, against the mocked iCloud service."""

    @pytest.fixture
    def run(self, tmp_path):
        config = read_config(config_path=tests.CONFIG_PATH)
        config["photos"]["destination"] = str(tmp_path / "photos")
        config["photos"]["filters"]["libraries"] = ["PrimarySync"]
        index_path = str(tmp_path / "state" / "photo-index.json")

        def _run(shared_albums, sync_albums=None):
            config["photos"]["shared_albums"] = shared_albums
            service = data.ICloudPyServiceMock(data.AUTHENTICATED_USER, data.VALID_PASSWORD)
            with patch("src.shared_albums.photo_index.default_path", return_value=index_path):
                if sync_albums is None:
                    sync_photos.sync_photos(config=config, photos=service.photos)
                else:
                    with patch("src.sync_photos._sync_albums_by_configuration", side_effect=sync_albums):
                        sync_photos.sync_photos(config=config, photos=service.photos)
            return index_path

        yield _run
        if os.path.isdir(tests.TEMP_DIR):
            import shutil

            shutil.rmtree(tests.TEMP_DIR)

    def test_pass_writes_the_index_when_on(self, run):
        path = run(True)
        index = PhotoIndex.load(path)
        assert index is not None
        assert index.complete_for({"PrimarySync"})
        assert index.entries(), "the mocked library's photos are indexed"
        assert all(not os.path.isabs(e.path) for e in index.entries())

    def test_photo_pass_writes_no_index_when_off(self, run):
        for value in (False, None):
            path = run(value)
            assert not os.path.exists(path)

    def test_index_incomplete_when_a_library_failed(self, run):
        def fail(*args, **kwargs):
            kwargs["failed_libraries"].add("PrimarySync")
            return 0, 0

        index = PhotoIndex.load(run(True, sync_albums=fail))
        assert not index.complete_for({"PrimarySync"})
