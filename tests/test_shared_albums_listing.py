"""Tests for listing only the Shared Albums that changed."""

import types

import pytest

from src.shared_albums.listing import list_changes, needs_listing
from src.shared_albums.state import AlbumState, SharedAlbumsState


class FakeAlbum:
    """Duck-typed stand-in for icloudpy's SharedAlbum."""

    def __init__(self, guid, name="Beach Week", ctag="t1", assets=("a1", "a2"), error=None):
        self.guid = guid
        self.name = name
        self.ctag = ctag
        self._assets = list(assets)
        self._error = error
        self.listed = 0

    def assets(self, page_size=500):
        self.listed += 1
        yield from self._assets[:1]
        if self._error:
            raise self._error
        yield from self._assets[1:]


class FakeService:
    def __init__(self, albums, changed_ids=(), rootctag="r2", error=None):
        self.albums = albums
        self.changed_ids = set(changed_ids)
        self.rootctag = rootctag
        self.error = error
        self.asked_with = "unset"
        self.viewed = None

    def changes(self, rootctag=None):
        self.asked_with = rootctag
        if self.error:
            raise self.error
        return types.SimpleNamespace(albums=self.albums, rootctag=self.rootctag, changed_ids=self.changed_ids)

    def views(self, albums):
        self.viewed = list(albums)


def _known(guid, name="Beach Week", ctag="t1", removed=None):
    return AlbumState(
        guid=guid, name=name, folder=name, ctag=ctag, owner=None, created=None, added="2026-12-01", removed=removed,
    )


def _state(*albums, rootctag="r1"):
    state = SharedAlbumsState(path="unused", rootctag=rootctag)
    state.albums = {a.guid: a for a in albums}
    return state


def test_unchanged_tags_list_nothing():
    albums = [FakeAlbum("A1"), FakeAlbum("A2", name="Hike")]
    service = FakeService(albums)
    listing = list_changes(service, _state(_known("A1"), _known("A2", "Hike")), set())
    assert listing.relisted == {}
    assert [a.guid for a in listing.seen] == ["A1", "A2"]
    assert all(a.listed == 0 for a in albums)
    assert service.asked_with == "r1"
    assert service.viewed == albums
    assert listing.rootctag == "r2"


def test_changed_tag_relists_that_album_only():
    unchanged, changed = FakeAlbum("A1"), FakeAlbum("A2", name="Hike", ctag="t9")
    listing = list_changes(FakeService([unchanged, changed]), _state(_known("A1"), _known("A2", "Hike")), set())
    assert list(listing.relisted) == ["A2"]
    assert listing.relisted["A2"] == ["a1", "a2"]
    assert unchanged.listed == 0


def test_new_album_is_listed():
    listing = list_changes(FakeService([FakeAlbum("A1")]), _state(), set())
    assert list(listing.relisted) == ["A1"]


def test_unreadable_tag_relists():
    listing = list_changes(FakeService([FakeAlbum("A1", ctag=None)]), _state(_known("A1")), set())
    assert list(listing.relisted) == ["A1"]


def test_album_without_a_saved_tag_relists():
    listing = list_changes(FakeService([FakeAlbum("A1")]), _state(_known("A1", ctag=None)), set())
    assert list(listing.relisted) == ["A1"]


def test_album_apple_names_as_changed_relists_even_with_the_same_tag():
    listing = list_changes(FakeService([FakeAlbum("A1")], changed_ids={"A1"}), _state(_known("A1")), set())
    assert list(listing.relisted) == ["A1"]


def test_album_that_came_back_relists():
    listing = list_changes(FakeService([FakeAlbum("A1")]), _state(_known("A1", removed="2026-12-05")), set())
    assert list(listing.relisted) == ["A1"]


def test_page_error_marks_failed_and_keeps_old_tag():
    # Timeout on a later page: the album is unchanged this cycle and its tag is not saved.
    broken = FakeAlbum("A1", ctag="t9", error=TimeoutError("page 3"))
    fine = FakeAlbum("A2", name="Hike", ctag="t9")
    state = _state(_known("A1"), _known("A2", "Hike"))
    listing = list_changes(FakeService([broken, fine]), state, set())
    assert listing.failed == {"A1"}
    assert "A1" not in listing.relisted, "a half-read listing is never used"
    assert list(listing.relisted) == ["A2"]
    assert state.albums["A1"].ctag == "t1"
    assert [a.guid for a in listing.seen] == ["A1", "A2"]
    # The next cycle, with the same tags, tries the broken one again.
    assert needs_listing(broken, state, set())


def test_album_missing_from_changes_is_gone():
    state = _state(_known("A1"), _known("A2", "Hike"), _known("A3", "Old", removed="2026-11-01"))
    listing = list_changes(FakeService([FakeAlbum("A1")]), state, set())
    assert listing.gone == {"A2"}, "an album already marked removed is not reported again"


def test_excluded_album_neither_listed_nor_gone():
    skipped = FakeAlbum("A1", name="Work offsite", ctag="t9")
    state = _state(_known("A1", "Work offsite"), _known("A2", "Work offsite 2"))
    listing = list_changes(FakeService([skipped]), state, {"Work offsite", "Work offsite 2"})
    assert listing.seen == []
    assert listing.relisted == {}
    assert listing.gone == set()


def test_exclude_compares_names_as_nfc():
    album = FakeAlbum("A1", name="Café night")
    listing = list_changes(FakeService([album]), _state(), {"Café night"})
    assert listing.seen == []


def test_album_without_a_name_is_not_excluded():
    listing = list_changes(FakeService([FakeAlbum("A1", name=None)]), _state(), {"Beach Week"})
    assert [a.guid for a in listing.seen] == ["A1"]


@pytest.mark.parametrize("fails", ["changes", "views"])
def test_getchanges_error_raises_and_changes_nothing(fails):
    albums = [FakeAlbum("A1", ctag="t9")]
    service = FakeService(albums, error=OSError("down") if fails == "changes" else None)
    if fails == "views":
        service.views = lambda _albums: (_ for _ in ()).throw(OSError("down"))
    state = _state(_known("A1"))
    with pytest.raises(OSError):
        list_changes(service, state, set())
    assert albums[0].listed == 0
    assert state.albums["A1"].ctag == "t1"
    assert state.rootctag == "r1"
