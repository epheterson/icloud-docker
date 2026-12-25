"""An edit has the photo's own name and its original waits beside it as ``.original.bak``."""

import base64
import hashlib
import io
import types
from datetime import UTC, datetime
from unittest.mock import patch

import pytest

from src import config_parser, photo_change_tokens, photo_ownership, sync_photos
from src.album_sync_orchestrator import _collect_photo_download_tasks
from src.photo_download_manager import execute_download_task
from src.photo_path_utils import (
    set_adjusted_suffix,
    set_default_filename_format,
    set_edits_only_for,
    set_preserve_originals_as_bak,
)
from src.shared_albums import photo_index
from src.shared_albums.photo_index import PhotoIndex, Recorder

HEIC, JPEG = "public.heic", "public.jpeg"


def fingerprint(content):
    """What iCloud gives as the fingerprint of these bytes."""
    salted = b"com.apple.XattrObjectSalt\0com.apple.DataObjectSalt\0" + content
    return base64.b64encode(b"\x01" + hashlib.sha1(salted).digest()).decode()


def version_fields(prefix, content):
    return {f"{prefix}Res": {"value": 1}, f"{prefix}Fingerprint": {"value": fingerprint(content)}}


@pytest.fixture(autouse=True)
def ledger(tmp_path_factory):
    """A ledger of its own for each test, outside the photos folder."""
    path = tmp_path_factory.mktemp("config") / "ledger.jsonl"
    with patch.object(photo_ownership, "_ledger_path", return_value=str(path)):
        yield path


class Photo:
    """An iCloud photo whose downloads are the bytes given here."""

    item_type = "image"
    PHOTO_VERSION_LOOKUP = {"original": "resOriginal", "full": "resJPEGFull"}  # noqa: RUF012
    created = datetime(2026, 11, 4, tzinfo=UTC)
    asset_date = added_date = created
    dimensions = (1, 1)

    def __init__(self, photo_id, original, edit=None, filename="IMG_1.HEIC", original_type=HEIC):
        self.id = photo_id
        self.filename = filename
        self.bytes = {"original": original}
        self.types = {"original": original_type, "full": JPEG}
        self._master_record = {"recordName": photo_id, "fields": version_fields("resOriginal", original)}
        self.edit(edit)

    def edit(self, content):
        self.bytes.pop("full", None)
        fields = {}
        if content is not None:
            self.bytes["full"] = content
            fields = version_fields("resJPEGFull", content)
        self._asset_record = {"recordName": f"asset-{self.id}", "fields": fields}

    @property
    def versions(self):
        return {k: {"size": len(v), "type": self.types[k], "url": "u"} for k, v in self.bytes.items()}

    def download(self, version, **_):
        return types.SimpleNamespace(raw=io.BytesIO(self.bytes[version]))


@pytest.fixture(params=[None, "%Y/%m"], ids=["flat", "dated"])
def folder(request, tmp_path):
    config = {
        "photos": {
            "destination": "p",
            "filename_format": "simple",
            "preserve_originals_as_bak": True,
            "filters": {"file_sizes": ["full", "original"]},
        },
    }
    photos = tmp_path / "2026" / "11" if request.param else tmp_path
    photos.mkdir(parents=True, exist_ok=True)
    sizes = sync_photos.apply_naming_settings(config)["file_sizes"]
    yield types.SimpleNamespace(path=photos, root=tmp_path, format=request.param, sizes=sizes)
    set_preserve_originals_as_bak(False)
    set_edits_only_for(None)
    set_adjusted_suffix(False)
    set_default_filename_format("metadata")


def run(folder, *photos, download=True):
    """One pass: returns the paths it owns and how many files it queued."""
    files, claimed, tasks = set(), set(), []
    for photo in photos:
        tasks += _collect_photo_download_tasks(
            photo, str(folder.root), folder.sizes, None, files, folder.format, None, claimed,
        )
    if download:
        assert all([execute_download_task(t) for t in tasks])
    return files, len(tasks)


def on_disk(folder):
    return {p.name: p.read_bytes() for p in folder.path.iterdir()}


def test_an_original_already_on_disk_is_renamed_not_downloaded(folder):
    (folder.path / "IMG_1.HEIC").write_bytes(b"original")
    files, downloads = run(folder, Photo("A", b"original", b"edit"))
    assert on_disk(folder) == {"IMG_1.HEIC.original.bak": b"original", "IMG_1.jpeg": b"edit"}
    assert downloads == 1
    assert {str(folder.path / name) for name in on_disk(folder)} == files
    assert run(folder, Photo("A", b"original", b"edit"))[1] == 0


def test_an_edit_in_the_same_format_has_exactly_the_original_name(folder):
    (folder.path / "IMG_1.JPG").write_bytes(b"original")
    run(folder, Photo("A", b"original", b"edit", "IMG_1.JPG", JPEG))
    assert on_disk(folder) == {"IMG_1.JPG.original.bak": b"original", "IMG_1.JPG": b"edit"}


@pytest.mark.parametrize(("name", "kind"), [("IMG_1.HEIC", HEIC), ("IMG_1.JPG", JPEG)])
def test_editing_again_replaces_the_main_file(folder, name, kind):
    photo = Photo("A", b"original", b"edit", name, kind)
    run(folder, photo)
    before = set(on_disk(folder))
    photo.edit(b"a second edit")
    files, _ = run(folder, photo, download=False)
    assert b"edit" in on_disk(folder).values()
    assert {str(folder.path / n) for n in before} == files  # kept if the download never comes
    assert run(folder, photo)[1] == 1
    assert set(on_disk(folder)) == before
    assert sorted(on_disk(folder).values()) == [b"a second edit", b"original"]


@pytest.mark.parametrize(("name", "kind"), [("IMG_1.HEIC", HEIC), ("IMG_1.JPG", JPEG)])
def test_reverting_gives_the_original_its_name_back(folder, name, kind):
    photo = Photo("A", b"original", b"edit", name, kind)
    run(folder, photo)
    photo.edit(None)
    files, downloads = run(folder, photo)
    assert downloads == 0
    assert on_disk(folder)[name] == b"original"
    assert f"{name}.original.bak" not in on_disk(folder)
    assert files == {str(folder.path / name)}  # a HEIC's old edit is left to obsolete cleanup


def test_an_original_kept_under_a_long_name_is_renamed_too(folder):
    run(folder, Photo("A", b"first"), Photo("B", b"the second"))
    assert len(on_disk(folder)) == 2
    _, downloads = run(folder, Photo("A", b"first"), Photo("B", b"the second", b"edit"))
    assert downloads == 1
    assert on_disk(folder) == {
        "IMG_1.HEIC": b"first",
        "IMG_1.HEIC.original.bak": b"the second",
        "IMG_1.jpeg": b"edit",
    }


def test_another_photos_hidden_original_is_never_replaced(folder):
    (folder.path / "IMG_1.HEIC").write_bytes(b"mine")
    (folder.path / "IMG_1.HEIC.original.bak").write_bytes(b"another photo's")
    _, downloads = run(folder, Photo("B", b"mine", b"edit"))
    assert downloads == 1
    assert on_disk(folder) == {
        "IMG_1.HEIC.original.bak": b"another photo's",
        "IMG_1__original__Qg==.HEIC.original.bak": b"mine",
        "IMG_1.jpeg": b"edit",
    }


def test_two_edited_photos_of_one_name_never_take_each_others_files(folder):
    first, second = Photo("A", b"first", b"edit one"), Photo("B", b"the second", b"edit number two")
    run(folder, first, second)
    assert sorted(on_disk(folder).values()) == sorted([b"first", b"edit one", b"the second", b"edit number two"])
    assert run(folder, first, second)[1] == 0
    second.edit(b"changed again")
    run(folder, first, second)
    assert on_disk(folder)["IMG_1.jpeg"] == b"edit one"
    assert b"changed again" in on_disk(folder).values()


def test_copies_sharing_one_original_settle(folder):
    plain, edited = Photo("A", b"original"), Photo("A", b"original", b"edit")
    for order in ((plain, edited), (edited, plain)):
        run(folder, *order)
        assert sorted(on_disk(folder).values()) == [b"edit", b"original", b"original"]
        assert run(folder, *order)[1] == 0


def test_an_edit_without_an_original_does_not_replace_a_file(folder):
    (folder.path / "IMG_1.jpeg").write_bytes(b"someone else's")
    photo = Photo("A", b"x", b"edit")
    del photo.bytes["original"]
    run(folder, photo)
    assert on_disk(folder)["IMG_1.jpeg"] == b"someone else's"


@pytest.mark.parametrize(("name", "kind", "edited"), [("IMG_1.HEIC", HEIC, "IMG_1.jpeg"), ("IMG_1.JPG", JPEG, "IMG_1.JPG")])
def test_a_trial_changes_only_the_named_photos_and_can_be_undone(folder, name, kind, edited):
    chosen = Photo("A", b"original", b"edit", name, kind)
    other = Photo("B", b"the other", b"its edit", name.replace("1", "2"), kind)
    untouched = {name: b"original", other.filename: b"the other"}
    for file, content in untouched.items():
        (folder.path / file).write_bytes(content)

    sync_photos.apply_naming_settings({"photos": {"preserve_originals_as_bak": True, "edits_only_for": ["A"], "filename_format": "simple", "filters": {"file_sizes": ["original", "full"]}}})
    assert run(folder, chosen, other)[1] == 1
    assert on_disk(folder) == {f"{name}.original.bak": b"original", edited: b"edit", other.filename: b"the other"}
    assert run(folder, chosen, other)[1] == 0

    set_edits_only_for([])
    files, downloads = run(folder, chosen, other)
    assert downloads == 0
    assert files == {str(folder.path / file) for file in untouched}  # a HEIC's edit is left to obsolete cleanup
    assert {file: on_disk(folder)[file] for file in untouched} == untouched


def test_the_trial_setting_is_a_list_of_ids():
    assert config_parser.get_photos_edits_only_for({}) is None
    assert config_parser.get_photos_edits_only_for({"photos": {"edits_only_for": "A"}}) == ["A"]
    assert config_parser.get_photos_edits_only_for({"photos": {"edits_only_for": []}}) == []


def _index(photo, folder):
    recorder = Recorder(PhotoIndex("unused"), root=str(folder.path), hearts=True)
    recorder.set_library("SharedSync-1")
    photo._asset_record["fields"]["isFavorite"] = {"value": 1}
    recorder.record(photo, "original", str(folder.path / "IMG_1.HEIC.original.bak"))
    recorder.record(photo, "full", str(folder.path / "IMG_1.jpeg"))
    recorder.index.mark_complete({"SharedSync-1"})
    return recorder.index


def test_the_heart_goes_to_the_visible_file(folder):
    assert _index(Photo("A", b"o", b"e"), folder).hearts() == [("SharedSync-1", "A", "IMG_1.jpeg", True)]


def test_a_second_edit_runs_the_pass(folder):
    photo = Photo("A", b"o", b"e")
    index = _index(photo, folder)
    extra = {
        "assetDate": {"value": photo.created.timestamp() * 1000},
        "masterRef": {"value": {"recordName": "A"}},
        "isFavorite": {"value": 1},
    }

    def why():
        record = {"recordType": "CPLAsset", "fields": {**photo._asset_record["fields"], **extra}}
        return photo_change_tokens._touches_files(record, "SharedSync-1", lambda: index)

    assert why() == ""
    photo.edit(b"again")
    assert why() == "new edit"
    master = {"recordType": "CPLMaster", **photo._master_record}
    assert photo_change_tokens._touches_files(master, "SharedSync-1", lambda: index) == ""
    assert photo_index.edit_fingerprint({}) is None
