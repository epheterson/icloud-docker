"""An edited Live Photo keeps its motion: the edit's own movie goes with the edited still."""

import os
import types
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest

from src import photo_change_tokens, photo_cleanup_utils, sync_photos
from src.album_sync_orchestrator import _collect_photo_download_tasks
from src.photo_download_manager import execute_download_task
from src.photo_path_utils import (
    set_adjusted_suffix,
    set_default_filename_format,
    set_edits_only_for,
    set_preserve_originals_as_bak,
)
from src.shared_albums import photo_index, step
from src.shared_albums.photo_index import PhotoIndex, Recorder
from tests.test_edits_take_the_main_name import (  # noqa: F401 - ledger is a fixture
    HEIC,
    JPEG,
    Photo,
    ledger,
    on_disk,
    version_fields,
)

MOV = "com.apple.quicktime-movie"
SIZES = ["live_video_original", "full", "original"]


class LivePhoto(Photo):
    """A Live Photo. ``movie`` is the edit's own movie, None when the edit left the movie alone."""

    PHOTO_VERSION_LOOKUP = {
        "original": "resOriginal",
        "full": "resJPEGFull",
        "live_video_original": "resOriginalVidCompl",
        "live_video_full": "resVidCompl",
    }

    def __init__(self, photo_id, edit=None, movie=None, original=b"still", video=b"original movie", **kwargs):
        super().__init__(photo_id, original, edit, **kwargs)
        self.types |= {"live_video_original": MOV, "live_video_full": MOV}
        self.bytes["live_video_original"] = video
        self._master_record["fields"] |= version_fields("resOriginalVidCompl", video)
        self.edit(edit, movie)

    def edit(self, content, movie=None):
        super().edit(content)
        self.bytes.pop("live_video_full", None)
        if movie is not None:
            self.bytes["live_video_full"] = movie
            self._asset_record["fields"] |= version_fields("resVidCompl", movie)


def settings(**photos):
    config = {"filename_format": "simple", "preserve_originals_as_bak": True, "filters": {"file_sizes": list(SIZES)}}
    return {"photos": {**config, **photos}}


@pytest.fixture(params=[None, "%Y/%m"], ids=["flat", "dated"])
def folder(request, tmp_path):
    photos = tmp_path / "2026" / "11" if request.param else tmp_path
    photos.mkdir(parents=True, exist_ok=True)
    sizes = sync_photos.apply_naming_settings(settings())["file_sizes"]
    yield types.SimpleNamespace(path=photos, root=tmp_path, format=request.param, sizes=sizes)
    set_preserve_originals_as_bak(False)
    set_edits_only_for(None)
    set_adjusted_suffix(False)
    set_default_filename_format("metadata")


def run(folder, *photos, fail=(), clean=False):
    """One pass: returns the files it owns, by name, and the versions it downloaded."""
    files, claimed, tasks = set(), set(), []
    for photo in photos:
        tasks += _collect_photo_download_tasks(
            photo, str(folder.root), folder.sizes, None, files, folder.format, None, claimed,
        )
    for task in tasks:
        if task.file_size in fail:
            with patch.object(task.photo, "download", side_effect=OSError("gone")):
                assert not execute_download_task(task)
        else:
            assert execute_download_task(task)
    if clean:
        photo_cleanup_utils.remove_obsolete_files(str(folder.root), files, limit_percent=100)
    return {os.path.basename(f) for f in files}, [task.file_size for task in tasks]


EDITED = {
    "IMG_1.jpeg": b"edit",
    "IMG_1.HEIC.original.bak": b"still",
    "IMG_1.MOV": b"edited movie",
    "IMG_1.MOV.original.bak": b"original movie",
}
PLAIN = {"IMG_1.HEIC": b"still", "IMG_1.MOV": b"original movie"}


def test_the_edited_movie_takes_the_name_and_the_original_is_renamed(folder):
    photo = LivePhoto("A")
    run(folder, photo)
    assert on_disk(folder) == PLAIN
    photo.edit(b"edit", b"edited movie")
    owned, downloads = run(folder, photo)
    assert sorted(downloads) == ["full", "live_video_full"]  # neither original again
    assert on_disk(folder) == EDITED
    assert owned == set(EDITED)
    assert run(folder, photo) == (set(EDITED), [])


def test_an_edit_that_left_the_movie_alone_leaves_the_file_alone(folder):
    photo = LivePhoto("A")
    run(folder, photo)
    for movie in (None, b"original movie"):  # not on the record, or the same movie again
        photo.edit(b"edit", movie)
        run(folder, photo)
        assert on_disk(folder)["IMG_1.MOV"] == b"original movie"
        assert "IMG_1.MOV.original.bak" not in on_disk(folder)
        assert run(folder, photo)[1] == []


def test_a_second_edit_replaces_only_the_edited_movie(folder):
    photo = LivePhoto("A", b"edit", b"edited movie")
    run(folder, photo)
    photo.edit(b"edit", b"a second edited movie")
    owned, downloads = run(folder, photo, fail=["live_video_full"], clean=True)
    assert downloads == ["live_video_full"]
    assert on_disk(folder) == EDITED  # the first edit stays until the second arrives
    assert owned == set(EDITED)
    run(folder, photo)
    assert on_disk(folder) == EDITED | {"IMG_1.MOV": b"a second edited movie"}


@pytest.mark.parametrize("movie", [None, b"original movie"])
def test_a_second_edit_that_restores_the_movie_gives_the_original_its_name_back(folder, movie):
    photo = LivePhoto("A", b"edit", b"edited movie")
    run(folder, photo)
    photo.edit(b"another", movie)
    assert run(folder, photo, clean=True)[1] == ["full"]
    assert on_disk(folder) == {
        "IMG_1.jpeg": b"another",
        "IMG_1.HEIC.original.bak": b"still",
        "IMG_1.MOV": b"original movie",
    }


def test_reverting_brings_both_originals_back_without_a_download(folder):
    photo = LivePhoto("A", b"edit", b"edited movie")
    run(folder, photo)
    photo.edit(None)
    assert run(folder, photo, clean=True) == (set(PLAIN), [])
    assert on_disk(folder) == PLAIN


def test_a_failed_download_never_costs_the_original_movie(folder):
    photo = LivePhoto("A")
    run(folder, photo)
    photo.edit(b"edit", b"edited movie")
    run(folder, photo, fail=["live_video_full"], clean=True)
    assert on_disk(folder) == {k: v for k, v in EDITED.items() if k != "IMG_1.MOV"}
    run(folder, photo, clean=True)
    assert on_disk(folder) == EDITED


@pytest.mark.parametrize("missing", ["url", "size"])
def test_a_movie_that_cannot_be_downloaded_hides_nothing(folder, missing):
    photo = LivePhoto("A", b"edit", b"edited movie")
    broken = {**photo.versions, "live_video_full": {**photo.versions["live_video_full"], missing: None}}
    with patch.object(LivePhoto, "versions", broken):
        run(folder, photo)
    assert on_disk(folder)["IMG_1.MOV"] == b"original movie"


@pytest.mark.parametrize("order", [(0, 1), (1, 0)])
def test_photos_of_one_name_never_take_each_others_movies(folder, order):
    other = LivePhoto("A", original=b"other still", video=b"another movie entirely")
    photo = LivePhoto("B")
    photo.added_date = datetime(2026, 11, 5, tzinfo=UTC)
    pair = [other, photo]
    run(folder, *pair)  # A has IMG_1.MOV, B the long name
    everything = {b"other still", b"another movie entirely", b"still", b"original movie"}
    assert set(on_disk(folder).values()) == everything

    photo.edit(b"edit", b"edited movie")
    owned, downloads = run(folder, *(pair[i] for i in order), clean=True)
    assert sorted(downloads) == ["full", "live_video_full"]
    assert set(on_disk(folder).values()) == everything | {b"edit", b"edited movie"}
    assert on_disk(folder)["IMG_1.MOV"] == b"another movie entirely"
    assert owned == set(on_disk(folder))
    assert run(folder, *(pair[i] for i in order), clean=True)[1] == []

    photo.edit(b"edit", b"a second edited movie")
    run(folder, *(pair[i] for i in order), clean=True)
    assert on_disk(folder)["IMG_1.MOV"] == b"another movie entirely"
    photo.edit(None)
    assert run(folder, *(pair[i] for i in order), clean=True)[1] == []
    assert set(on_disk(folder).values()) == everything


@pytest.mark.parametrize("order", [(0, 1), (1, 0)])
def test_a_jpeg_edit_never_replaces_another_photo_of_the_same_name(folder, order):
    other = Photo("A", b"another photo", None, "IMG_1.JPG", JPEG)
    photo = Photo("B", b"original", None, "IMG_1.JPG", JPEG)
    photo.added_date = other.added_date + timedelta(days=1)
    pair = [other, photo]
    run(folder, *pair)
    photo.edit(b"edit")
    for _ in range(2):
        run(folder, *(pair[i] for i in order), clean=True)
        assert on_disk(folder)["IMG_1.JPG"] == b"another photo"
        assert set(on_disk(folder).values()) == {b"another photo", b"original", b"edit"}


def test_copies_sharing_one_original_movie_settle(folder):
    plain, edited = LivePhoto("A"), LivePhoto("A", b"edit", b"edited movie")
    edited.added_date = plain.added_date + timedelta(days=1)
    for order in ((plain, edited), (edited, plain)):
        run(folder, *order, clean=True)
        assert sorted(on_disk(folder).values()) == sorted([*PLAIN.values(), *EDITED.values()])
        assert run(folder, *order, clean=True)[1] == []


def test_a_trial_touches_only_the_named_photos_and_can_be_undone(folder):
    chosen = LivePhoto("A", b"edit", b"edited movie")
    other = LivePhoto("B", b"its edit", b"its edited movie", original=b"b", video=b"b movie", filename="IMG_2.HEIC")
    untouched = {"IMG_2.HEIC": b"b", "IMG_2.MOV": b"b movie"}
    set_edits_only_for([])
    run(folder, chosen, other)
    assert on_disk(folder) == PLAIN | untouched
    set_edits_only_for(["A"])
    assert sorted(run(folder, chosen, other, clean=True)[1]) == ["full", "live_video_full"]
    assert on_disk(folder) == EDITED | untouched
    set_edits_only_for([])
    assert run(folder, chosen, other, clean=True)[1] == []
    assert on_disk(folder) == PLAIN | untouched


def test_the_long_names_work_too(folder):
    set_default_filename_format("metadata")
    photo = LivePhoto("A", b"edit", b"edited movie")
    run(folder, photo)
    assert sorted(on_disk(folder)) == [
        "IMG_1__full__YXNzZXQtQQ==.jpeg",
        "IMG_1__live_video_full__YXNzZXQtQQ==.MOV",
        "IMG_1__live_video_original__QQ==.MOV.original.bak",
        "IMG_1__original__QQ==.HEIC.original.bak",
    ]
    assert run(folder, photo)[1] == []


@pytest.mark.parametrize(
    ("photos", "sizes"),
    [
        ({"preserve_originals_as_bak": False}, SIZES),
        ({"filters": {"file_sizes": ["original", "live_video_original"]}}, ["original", "live_video_original"]),
        ({"filters": {"file_sizes": ["full", "original"]}}, ["original", "full"]),
    ],
)
def test_without_the_setting_nothing_is_added_or_renamed(folder, photos, sizes):
    folder.sizes = sync_photos.apply_naming_settings(settings(**photos))["file_sizes"]
    assert folder.sizes == sizes
    run(folder, LivePhoto("A", b"edit", b"edited movie"))
    assert not any(name.endswith(".MOV.original.bak") for name in on_disk(folder))
    assert b"edited movie" not in on_disk(folder).values()


class Video(Photo):
    """A plain video, whose edit is a movie."""

    item_type = "movie"
    VIDEO_VERSION_LOOKUP = {"original": "resOriginal", "full": "resVidFull"}  # noqa: RUF012

    def __init__(self, photo_id, original, edit=None):
        super().__init__(photo_id, original, edit, "IMG_1.MOV", MOV)
        self.types["full"] = MOV

    def edit(self, content):
        super().edit(content)
        self._asset_record["fields"] = {
            key.replace("resJPEGFull", "resVidFull"): value for key, value in self._asset_record["fields"].items()
        }


def test_an_edited_plain_video_works_like_a_photo(folder):
    video = Video("A", b"original")
    run(folder, video)
    video.edit(b"trimmed")
    assert run(folder, video, clean=True)[1] == ["full"]
    assert on_disk(folder) == {"IMG_1.MOV": b"trimmed", "IMG_1.MOV.original.bak": b"original"}
    video.edit(b"trimmed again")
    run(folder, video, clean=True)
    assert on_disk(folder) == {"IMG_1.MOV": b"trimmed again", "IMG_1.MOV.original.bak": b"original"}
    video.edit(None)
    assert run(folder, video, clean=True)[1] == []
    assert on_disk(folder) == {"IMG_1.MOV": b"original"}


def test_a_video_with_only_an_edited_poster_stays_visible(folder):
    """An image edit on a video's record is no movie that could take the original's place."""
    video = Video("A", b"original")
    video._asset_record["fields"] = {"resJPEGFullRes": {"value": 1}}
    run(folder, video)
    assert on_disk(folder) == {"IMG_1.MOV": b"original"}


def _indexed(folder, photo):
    recorder = Recorder(PhotoIndex(str(folder.root / "index.json")), root=str(folder.path))
    recorder.set_library("SharedSync-1")
    with photo_index.recording(recorder):
        run(folder, photo)
    recorder.index.save()
    return PhotoIndex.load(recorder.index.path)


def _change(photo, index):
    fields = {
        "assetDate": {"value": photo.created.timestamp() * 1000},
        "masterRef": {"value": {"recordName": photo.id}},
        **photo._asset_record["fields"],
    }
    return photo_change_tokens._touches_files({"recordType": "CPLAsset", "fields": fields}, "SharedSync-1", lambda: index)


def test_the_index_keeps_the_two_movies_apart(folder):
    photo = LivePhoto("A", b"edit", b"edited movie")
    index = _indexed(folder, photo)
    second = int(photo.created.timestamp())
    assert [e.path for e in index.by_second(second, variant="live_video")] == ["IMG_1.MOV.original.bak"]
    assert [(e.path, e.kind) for e in index.by_second(second, variant="live_video_full")] == [("IMG_1.MOV", "video")]
    assert index.edit_paths() == {"IMG_1.jpeg", "IMG_1.MOV"}
    master = {"recordType": "CPLMaster", **photo._master_record}
    assert photo_change_tokens._touches_files(master, "SharedSync-1", lambda: index) == ""


def test_a_movie_that_changes_alone_runs_the_pass(folder):
    photo = LivePhoto("A", b"edit", b"edited movie")
    index = _indexed(folder, photo)
    assert _change(photo, index) == ""
    for movie in (b"another edited movie", None):
        photo.edit(b"edit", movie)
        assert _change(photo, index) == "new edit"


def test_a_movie_an_edit_adds_runs_the_pass(folder):
    photo = LivePhoto("A", b"edit")
    index = _indexed(folder, photo)
    assert _change(photo, index) == ""
    photo.edit(b"edit", b"edited movie")
    assert _change(photo, index) == "new edit"


def test_an_album_that_pointed_at_the_original_movie_is_listed_again(folder):
    index = _indexed(folder, LivePhoto("A", b"edit", b"edited movie"))
    (folder.path / "IMG_9.HEIC").write_bytes(b"x")
    item = types.SimpleNamespace(in_library=True, file="IMG_9.HEIC", live_video="IMG_1.MOV", removed=None, unavailable=None)
    album = types.SimpleNamespace(folder="a", ctag="tag")
    with patch.object(step, "read_items", return_value=[item]):
        step._force_lost_files(types.SimpleNamespace(albums={"g": album}), "root", str(folder.path), index)
    assert album.ctag is None


def test_heic_edits_keep_every_name(folder):
    photo = LivePhoto("A", b"edit", b"edited movie")
    photo.types["full"] = HEIC
    run(folder, photo)
    assert on_disk(folder) == {
        "IMG_1.HEIC": b"edit",
        "IMG_1.HEIC.original.bak": b"still",
        "IMG_1.MOV": b"edited movie",
        "IMG_1.MOV.original.bak": b"original movie",
    }
