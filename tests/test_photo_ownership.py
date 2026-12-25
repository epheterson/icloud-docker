"""No photo's file is renamed, replaced or claimed on a guess about whose it is."""

import os
import random
from datetime import timedelta
from unittest.mock import patch

import pytest

from src import photo_cleanup_utils, photo_download_manager, photo_ownership
from src.album_sync_orchestrator import _collect_photo_download_tasks
from src.photo_download_manager import execute_download_task
from src.photo_path_utils import set_edits_only_for, set_preserve_originals_as_bak
from src.shared_albums import photo_index
from src.shared_albums.photo_index import PhotoIndex, Recorder
from tests.test_edited_live_photos import LivePhoto, Video, folder, run  # noqa: F401 - folder is a fixture
from tests.test_edits_take_the_main_name import HEIC, JPEG, Photo, fingerprint, ledger, on_disk  # noqa: F401 - fixture

LEDGER_PATH = photo_ownership._ledger_path  # before the fixture replaces it


class Crash(BaseException):
    """The app is killed: nothing after this point runs, not even an ``except Exception``."""


def restart():
    """What the app remembers after a restart is only what it wrote down."""
    photo_ownership._entries_by_path.clear()
    photo_ownership._unwritable.clear()


def still(photo_id, original, edit=None, seconds=0):
    """A HEIC photo whose edits are HEIC too, so that they share a name."""
    photo = Photo(photo_id, original, edit)
    photo.types["full"] = HEIC
    photo.added_date = Photo.added_date + timedelta(seconds=seconds)
    return photo


def movie(photo_id, original, edit=None, seconds=0):
    """A Live Photo whose movie is the version under test."""
    photo = LivePhoto(photo_id, edit and b"still edit " + edit, edit, b"still " + original, original)
    photo.types["full"] = HEIC
    photo.added_date = Photo.added_date + timedelta(seconds=seconds)
    return photo


def change(photo, content):
    """Edit the photo again, or revert it."""
    if isinstance(photo, LivePhoto):
        photo.edit(content and b"still edit " + content, content)
    else:
        photo.edit(content)


kinds = pytest.mark.parametrize("make", [still, movie])
times = pytest.mark.parametrize("seconds", [0, 1, 3600], ids=["same time", "near time", "far apart"])
originals = pytest.mark.parametrize(
    ("first", "second"), [(b"A-only-original", b"B-orig"), (b"AAAAAA", b"BBBBBB")], ids=["two sizes", "same size"],
)


@kinds
@times
@originals
@pytest.mark.parametrize("restarts", [False, True])
@pytest.mark.parametrize("known", [True, False], ids=["noted", "not noted"])
def test_an_edit_and_its_revert_never_cost_another_photo_its_original(
    folder, ledger, make, seconds, first, second, restarts, known,  # noqa: F811
):
    a, b = make("A", first), make("B", second, seconds=seconds)
    run(folder, a, b)
    if not known:
        ledger.unlink()
        restart()
    for content in (b"B-edited!", b"B-edited again", b"BBBBBC", None):
        change(b, content)
        for _ in range(2):
            run(folder, b, a, clean=True)
            assert {first, second} <= set(on_disk(folder).values())
            if restarts:
                restart()
    assert run(folder, b, a, clean=True)[1] == []


@kinds
def test_an_edit_as_long_as_its_original_is_still_told_apart(folder, make):  # noqa: F811
    photo = make("B", b"ORIG", b"EDIT")
    run(folder, photo, clean=True)
    change(photo, b"EDI2")
    run(folder, photo, clean=True)
    assert {b"ORIG", b"EDI2"} <= set(on_disk(folder).values())
    change(photo, None)
    owned, downloads = run(folder, photo, clean=True)
    assert downloads == []
    main = "IMG_1.MOV" if make is movie else "IMG_1.HEIC"
    assert on_disk(folder)[main] == b"ORIG"
    assert owned == set(on_disk(folder))
    assert not any(name.endswith(".bak") for name in owned)


@kinds
def test_a_new_photo_is_not_taken_for_the_one_already_there(folder, make):  # noqa: F811
    a, b = make("A", b"AAAAAA"), make("B", b"BBBBBB")
    run(folder, a)
    run(folder, b, a, clean=True)
    assert {b"AAAAAA", b"BBBBBB"} <= set(on_disk(folder).values())


@kinds
def test_a_new_photo_taken_for_an_older_one_is_put_right_by_the_next_pass(folder, ledger, make):  # noqa: F811
    """The older photo was backed up before there was a ledger, so only its size speaks for it at first."""
    a, b = make("A", b"AAAAAA"), make("B", b"BBBBBB")
    run(folder, a)
    ledger.unlink()
    restart()
    for _ in range(2):
        run(folder, b, a, clean=True)
        assert b"AAAAAA" in on_disk(folder).values()
    assert b"BBBBBB" in on_disk(folder).values()


@kinds
def test_a_file_written_just_before_a_crash_is_not_taken_for_another_photo(folder, make):  # noqa: F811
    a, b = make("A", b"AAAAAA"), make("B", b"BBBBBB")
    with patch.object(photo_ownership, "note", side_effect=Crash), pytest.raises(Crash):
        run(folder, a)
    restart()
    run(folder, b)
    assert b"BBBBBB" in on_disk(folder).values()


@kinds
@pytest.mark.parametrize(("content", "later"), [(b"another size", 0), (b"EDIT", 5)], ids=["size", "time"])
def test_a_file_changed_from_outside_is_not_this_photos_edit_any_more(folder, make, content, later):  # noqa: F811
    b = make("B", b"BBBB", b"EDIT")
    run(folder, b)
    main = folder.path / ("IMG_1.MOV" if make is movie else "IMG_1.HEIC")
    time = main.stat().st_mtime + later
    main.write_bytes(content)
    os.utime(main, (time, time))
    change(b, b"EDI2")
    run(folder, b, clean=True)
    assert main.read_bytes() == content
    assert b"EDI2" in on_disk(folder).values()


def test_two_copies_with_the_same_edit_do_not_share_a_file_about_to_change(folder):  # noqa: F811
    first, second = still("A", b"original", b"EDIT"), still("A", b"original", b"EDIT")
    second._asset_record["recordName"] = "copy"
    run(folder, first, second)
    first.edit(b"EDI2")
    run(folder, first, second, clean=True)
    assert {b"original", b"EDIT", b"EDI2"} <= set(on_disk(folder).values())


@kinds
@pytest.mark.parametrize("before", [None, b"EDIT"], ids=["first edit", "revert"])
def test_a_crash_between_the_rename_and_the_download(folder, make, before):  # noqa: F811
    a, b = make("A", b"AAAA"), make("B", b"BBBB", before)
    b.filename = "IMG_2.HEIC"
    run(folder, a, b)
    change(b, None if before else b"EDIT")
    _collect_photo_download_tasks(b, str(folder.root), folder.sizes, None, set(), folder.format, None, set())
    restart()
    for order in ((b, a), (a, b)):
        run(folder, *order, clean=True)
        assert {b"AAAA", b"BBBB"} <= set(on_disk(folder).values())
    assert (b"EDIT" in on_disk(folder).values()) == (before is None)


@kinds
@pytest.mark.parametrize("after", [0, 1, 2, 3])
def test_a_crash_between_the_file_and_its_note(folder, make, after):  # noqa: F811
    a, b = make("A", b"AAAA"), make("B", b"BBBB", b"EDIT")
    run(folder, a, b)
    change(b, b"EDI2")
    real, calls = photo_ownership.note, []

    def note(*args):
        calls.append(args)
        if len(calls) > after:
            raise Crash
        real(*args)

    with patch.object(photo_ownership, "note", note):
        try:
            run(folder, b, a)
        except Crash:
            pass
    restart()
    for content in (b"EDI2", b"EDI3", None):
        change(b, content)
        run(folder, b, a, clean=True)
        assert {b"AAAA", b"BBBB", content or b"BBBB"} <= set(on_disk(folder).values())


def test_a_crash_leaves_no_note_from_the_file_that_had_the_name_before(folder):  # noqa: F811
    """Same name, size and time: only the dropped note says that the file is not A's any more."""
    a, b = still("A", b"AAAA"), still("B", b"BBBB")
    run(folder, a)
    (folder.path / "IMG_1.HEIC").unlink()
    with patch.object(photo_ownership, "note", side_effect=Crash), pytest.raises(Crash):
        run(folder, b)
    restart()
    run(folder, a, b, clean=True)
    run(folder, a, b, clean=True)
    assert set(on_disk(folder).values()) == {b"AAAA", b"BBBB"}


@kinds
@pytest.mark.parametrize(
    "damage",
    [
        lambda path: path.unlink(),
        lambda path: path.write_bytes(b"\xff\x00 not json\n[]\n{}\n3\n[1]\n" + b'["x", [], "full", null, 1, 2]\n'),
        lambda path: path.write_bytes(path.read_bytes()[:-40]),
        lambda path: (path.unlink(), path.mkdir()),
    ],
    ids=["lost", "garbage", "cut short", "unreadable"],
)
@pytest.mark.parametrize("content", [b"EDIT 2", None], ids=["edited again", "reverted"])
def test_a_damaged_ledger_costs_no_photo(folder, ledger, make, damage, content):  # noqa: F811
    a, b = make("A", b"AAAA"), make("B", b"BBBB", b"EDIT")
    run(folder, a, b)
    damage(ledger)
    restart()
    change(b, content)
    for _ in range(3):
        run(folder, b, a, clean=True)
        assert {b"AAAA", b"BBBB", content or b"BBBB"} <= set(on_disk(folder).values())
    assert run(folder, b, a, clean=True)[1] == []


@kinds
def test_a_different_photo_on_a_vacated_name_is_not_replaced(folder, make):  # noqa: F811
    """B's edit is gone from the main name, and a new photo with its size and time is there instead."""
    b = make("B", b"BBBB", b"EDIT")
    run(folder, b)
    main = folder.path / ("IMG_1.MOV" if make is movie else "IMG_1.HEIC")
    main.unlink()
    a = make("A", b"AAAA")
    run(folder, a, b, clean=True)
    assert main.read_bytes() == b"AAAA"
    for content in (b"EDI2", None):
        change(b, content)
        run(folder, b, a, clean=True)
        assert {b"AAAA", b"BBBB", content or b"BBBB"} <= set(on_disk(folder).values())


@kinds
@pytest.mark.parametrize("fields", [None, {"value": None}, {"value": "an unknown kind"}])
def test_without_a_known_fingerprint_nothing_is_moved_and_nothing_is_lost(folder, make, fields):  # noqa: F811
    photo = make("A", b"AAAA")
    for name in ("resOriginalFingerprint", "resOriginalVidComplFingerprint"):
        photo._master_record["fields"][name] = fields
    run(folder, photo)
    change(photo, b"EDIT")
    version = "live_video_original" if make is movie else "original"
    assert version in run(folder, photo, fail=[version], clean=True)[1]
    assert b"AAAA" in on_disk(folder).values()
    run(folder, photo, clean=True)
    assert {b"AAAA", b"EDIT"} <= set(on_disk(folder).values())


@kinds
def test_an_original_nobody_can_vouch_for_is_kept_until_it_arrives_again(folder, make):  # noqa: F811
    """A revert cannot move the hidden original without proof, and the download fails."""
    photo = make("A", b"AAAA", b"EDIT")
    for name in ("resOriginalFingerprint", "resOriginalVidComplFingerprint"):
        photo._master_record["fields"][name] = None
    run(folder, photo, clean=True)
    change(photo, None)
    version = "live_video_original" if make is movie else "original"
    for _ in range(2):
        assert version in run(folder, photo, fail=["live_video_original", "original"], clean=True)[1]
        assert b"AAAA" in on_disk(folder).values()
    run(folder, photo, clean=True)
    run(folder, photo, clean=True)
    assert b"AAAA" in {content for name, content in on_disk(folder).items() if not name.endswith(".bak")}


def locked(path):
    """The ledger can be read but not written, as on a full or read-only disk."""

    def fake(file, mode="r", *args, **kwargs):
        if str(file) == str(path) and mode == "a":
            raise PermissionError("read-only")
        return open(file, mode, *args, **kwargs)

    return patch.object(photo_ownership, "open", fake, create=True)


@kinds
@pytest.mark.parametrize("edit", [b"EDIT", b"longer edit"])
def test_while_the_ledger_cannot_be_written_nothing_is_renamed_or_replaced(folder, ledger, make, edit):  # noqa: F811
    main = "IMG_1.MOV" if make is movie else "IMG_1.HEIC"
    photo = make("B", b"ORIG")
    run(folder, photo, clean=True)
    change(photo, edit)
    with locked(ledger), patch.object(photo_ownership.LOGGER, "warning") as warning:
        for _ in range(2):
            run(folder, photo, clean=True)
            assert on_disk(folder)[main] == b"ORIG"
    assert warning.call_count == 1
    restart()
    change(photo, None)
    run(folder, photo, clean=True)
    assert on_disk(folder)[main] == b"ORIG"

    change(photo, edit)
    run(folder, photo, clean=True)
    before = on_disk(folder)
    assert before[main] == edit
    change(photo, None)
    with locked(ledger):
        assert run(folder, photo, clean=True)[1] == []
    assert on_disk(folder) == before  # the revert waits
    restart()
    run(folder, photo, clean=True)
    assert on_disk(folder)[main] == b"ORIG"


@pytest.mark.parametrize("there", [True, False], ids=["replaces the edit", "name with an old note"])
def test_a_download_waits_when_the_old_note_cannot_be_dropped(folder, ledger, there):  # noqa: F811
    photo = still("B", b"ORIG", b"EDIT")
    run(folder, photo)
    (folder.path / "IMG_1.HEIC.original.bak").unlink()
    if not there:
        (folder.path / "IMG_1.HEIC").unlink()
    before = on_disk(folder)
    photo.edit(None)
    recorder = Recorder(PhotoIndex("unused"), root=str(folder.path))
    recorder.set_library("SharedSync-1")
    with locked(ledger), photo_index.recording(recorder), patch.object(recorder, "note_failure") as failure:
        assert refused(folder, photo)
    assert failure.called
    with locked(ledger):
        assert refused(folder, photo)
    assert on_disk(folder) == before
    run(folder, photo, clean=True)
    assert on_disk(folder) == {"IMG_1.HEIC": b"ORIG"}


def refused(folder, photo):  # noqa: F811
    tasks = _collect_photo_download_tasks(
        photo, str(folder.root), folder.sizes, None, set(), folder.format, None, set(),
    )
    return tasks and not any([execute_download_task(task) for task in tasks])


@kinds
@pytest.mark.parametrize("edit", [b"longer edit", b"EDIT"])
@pytest.mark.parametrize("reverted", [False, True])
def test_with_the_setting_removed_a_hidden_original_stays_until_the_visible_one_is_there(
    folder, make, edit, reverted,  # noqa: F811
):
    photo = make("A", b"ORIG", edit)
    run(folder, photo)
    set_preserve_originals_as_bak(False)
    folder.sizes = ["original", "live_video_original"]
    if reverted:
        change(photo, None)
    for _ in range(2):
        run(folder, photo, fail=folder.sizes, clean=True)
        assert b"ORIG" in on_disk(folder).values()
    for _ in range(2):
        run(folder, photo, clean=True)
        assert b"ORIG" in on_disk(folder).values()
    if len(edit) != len(b"ORIG"):  # with one size the edit passes for the original, as ever, so both stay
        assert not any(name.endswith(".bak") for name in on_disk(folder))


def test_a_photo_with_a_new_id_keeps_its_file(folder):  # noqa: F811
    run(folder, still("A", b"original"))
    assert run(folder, still("B", b"original"), clean=True)[1] == []
    assert on_disk(folder) == {"IMG_1.HEIC": b"original"}


def test_the_name_an_old_version_gave_a_movie_is_checked_too(folder):  # noqa: F811
    """With B's still hidden, IMG_1.HEIC is A's, whatever its size says."""
    a, b = still("A", b"AAAAAA"), LivePhoto("B", b"an edit", original=b"BB", video=b"BBBBBB")
    run(folder, a)
    run(folder, b, a, clean=True)
    assert {b"AAAAAA", b"BB", b"BBBBBB"} <= set(on_disk(folder).values())


def test_a_file_that_vanishes_is_not_proven(tmp_path):
    photo = still("A", b"original")
    assert not photo_ownership.is_proven(photo, "original", str(tmp_path / "gone"))
    (tmp_path / "here").write_bytes(b"original")
    assert photo_ownership.is_proven(photo, "original", str(tmp_path / "here"))
    assert photo_ownership.file_fingerprint(str(tmp_path / "here")) == fingerprint(b"original")


def test_the_ledger_lives_in_the_config_folder(tmp_path):
    with patch("src.DEFAULT_COOKIE_DIRECTORY", str(tmp_path / "session_data")):
        assert LEDGER_PATH() == str(tmp_path / ".photo-files.jsonl")


def test_with_the_setting_off_nothing_is_read_or_noted(folder, ledger):  # noqa: F811
    set_preserve_originals_as_bak(False)
    folder.sizes = ["original", "live_video_original"]
    pair = [movie("A", b"AAAAAA"), movie("B", b"BBBBBB")]
    with (
        patch.object(photo_ownership, "file_fingerprint", side_effect=AssertionError),
        patch.object(photo_ownership, "_write", side_effect=AssertionError),
        patch.object(photo_ownership, "_noted", side_effect=AssertionError),
    ):
        for _ in range(2):
            run(folder, *pair)
    assert not ledger.exists()


def test_an_untouched_library_is_not_read_to_the_end(folder, ledger):  # noqa: F811
    """Turning the setting on must not hash every photo there is."""
    photos = [still(str(n), b"original %d" % n) for n in range(5)]
    for n, photo in enumerate(photos):
        photo.filename = f"IMG_{n}.HEIC"
    run(folder, *photos)
    ledger.unlink()
    restart()
    with patch.object(photo_ownership, "file_fingerprint", side_effect=AssertionError):
        assert run(folder, *photos)[1] == []


# --- many short histories, each checked after every pass


class World:
    """Photos in iCloud that share names, sizes and times, and the folder that backs them up."""

    def __init__(self, seed, folder, ledger):  # noqa: F811
        self.random = random.Random(seed)
        self.folder, self.ledger = folder, ledger
        self.photos, self.count, self.log = [], 0, [f"seed {seed}"]
        # A ledger that is lost once in a while: then a photo that was never backed up
        # can be taken for another one, but no original may be lost.
        self.loses_ledger = self.random.random() < 0.3

    def content(self):
        """Bytes nothing else has, in one of two lengths."""
        self.count += 1
        return b"%04d" % self.count + b"." * self.random.choice([0, 0, 1])

    def add(self):
        kind, name = self.random.choice([Photo, still, Video, LivePhoto]), str(self.count)
        if kind is Photo:
            photo = Photo(name, self.content(), None, "IMG_1.JPG", JPEG)
        elif kind is LivePhoto:
            photo = LivePhoto(name, original=self.content(), video=self.content())
            photo.types["full"] = self.random.choice([HEIC, JPEG])
        else:
            photo = kind(name, self.content())
        if self.random.random() < 0.1:  # iCloud does not say what its files are
            photo._master_record["fields"] = {k: v for k, v in photo._master_record["fields"].items() if "Finger" not in k}
        photo.added_date = Photo.added_date + timedelta(seconds=self.random.choice([0, 0, 1, 3600]))
        self.photos.append(photo)
        return photo

    def copy(self, photo):
        """Photos' Duplicate: a second asset with the same original."""
        twin = object.__new__(type(photo))
        twin.__dict__.update(photo.__dict__, bytes=dict(photo.bytes))
        self.count += 1
        twin.edit(None)
        twin._asset_record = {"recordName": f"copy-{self.count}", "fields": {}}
        self.photos.append(twin)

    def edit(self, photo, revert=False):
        name = photo._asset_record["recordName"]
        if revert:
            photo.edit(None)
        elif isinstance(photo, LivePhoto):
            own = self.random.choice([None, photo.bytes["live_video_original"], self.content(), self.content()])
            photo.edit(self.content(), own)
        else:
            photo.edit(self.content())
        photo._asset_record["recordName"] = name

    def step(self):
        """Something happens in iCloud."""
        what = self.random.choice(["add", "edit", "edit", "edit", "revert", "delete", "copy", "nothing"])
        if what == "add" or not self.photos:
            what, photo = "add", self.add()
        else:
            photo = self.random.choice(self.photos)
            if what in ("edit", "revert"):
                self.edit(photo, what == "revert")
            elif what == "delete":
                self.photos.remove(photo)
            elif what == "copy":
                self.copy(photo)
        self.log.append(f"{what} {photo.id} {photo._asset_record['recordName']} {photo.bytes}")

    def originals(self):
        """Every original that is in iCloud now."""
        return {photo.bytes[v] for photo in self.photos for v in ("original", "live_video_original") if v in photo.bytes}

    def sync(self):
        """One pass with real cleanup, or a crash in the middle of it."""
        rnd = self.random
        rnd.shuffle(self.photos)
        ids = rnd.choice([None, None, [], [p.id for p in self.photos if rnd.random() < 0.5]])
        set_edits_only_for(ids)
        failing = rnd.choice([0, 0, 0.3, 1])
        crash_at = rnd.randrange(6) if rnd.random() < 0.15 else None
        if self.loses_ledger and rnd.random() < 0.3 and self.ledger.exists():
            self.ledger.unlink()
            restart()
            self.log.append("ledger lost")
        before = set(on_disk(self.folder).values())
        self.log.append(f"pass over {[p._asset_record['recordName'] for p in self.photos]}, edits {ids}, failing {failing}")
        files, claimed, claims, failed = set(), set(), [], False
        own, note, notes = photo_download_manager._own, photo_ownership.note, []

        def watch(photo, file_size, path, *args):
            claims.append((photo.bytes[file_size], path))
            own(photo, file_size, path, *args)

        def noting(*args):
            notes.append(args)
            if len(notes) - 1 == crash_at:
                raise Crash
            note(*args)

        with patch.object(photo_download_manager, "_own", watch), patch.object(photo_ownership, "note", noting):
            try:
                half = rnd.randrange(len(self.photos) + 1)
                for chunk in (self.photos[:half], self.photos[half:]):
                    tasks = []
                    for photo in chunk:
                        tasks += _collect_photo_download_tasks(
                            photo, str(self.folder.root), self.folder.sizes, None, files, self.folder.format, None, claimed,
                        )
                    for task in tasks:
                        if rnd.random() < failing:
                            failed = True
                            with patch.object(task.photo, "download", side_effect=OSError("gone")):
                                assert not execute_download_task(task)
                        else:
                            assert execute_download_task(task)
            except Crash:
                restart()
                self.log.append(f"crashed at {notes[-1][1:]}")
                self.check(before)
                return
        self.log.append(f"on disk {on_disk(self.folder)}, kept {sorted(os.path.basename(f) for f in files)}")
        photo_cleanup_utils.remove_obsolete_files(str(self.folder.root), files, limit_percent=0)
        self.check(before)
        after = {str(path): path.read_bytes() for path in self.folder.path.iterdir()}
        for content, path in claims:
            assert path in after, self.story(f"{path} was claimed and is gone")
            if not self.loses_ledger:
                assert after[path] == content, self.story(f"{path} holds another photo's bytes, not {content}")
        if not failed and not self.loses_ledger:
            missing = self.originals() - set(after.values())
            assert not missing, self.story(f"never backed up: {missing}")

    def check(self, before):
        lost = (self.originals() & before) - set(on_disk(self.folder).values())
        assert not lost, self.story(f"lost {lost}")

    def story(self, problem):
        return "\n".join([problem, *self.log])


def play(seed, folder, ledger):  # noqa: F811
    """One history of a few photos and a few passes."""
    for path in folder.path.iterdir():
        path.unlink()
    ledger.unlink(missing_ok=True)
    restart()
    world = World(seed, folder, ledger)
    for _ in range(world.random.randint(1, 3)):
        world.add()
    for _ in range(world.random.randint(3, 8)):
        world.sync()
        for _ in range(world.random.randint(0, 3)):
            world.step()
    world.sync()


def test_no_history_loses_an_original(folder, ledger):  # noqa: F811
    """SEEDS=100000-200000 runs a larger share of them."""
    first, last = map(int, os.environ.get("SEEDS", "0-60").split("-"))
    for seed in range(first, last):
        play(seed, folder, ledger)
