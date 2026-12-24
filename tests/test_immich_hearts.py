"""Tests for carrying iCloud hearts into Immich, against a fake Immich server."""

import json
import types
from unittest.mock import patch

import pytest
import requests

from src import accounts, immich_hearts, photo_change_tokens, sync, sync_photos
from src.shared_albums import photo_index
from src.shared_albums.photo_index import PhotoIndex, Recorder
from tests.shared_albums_fakes import TAKEN, entry

LIBRARY = "SharedSync-1"
FOLDER = "/nas/photos"


class FakeImmich:
    """Answers the two calls; like Immich, an unknown id fails the whole update."""

    def __init__(self):
        self.assets = {}
        self.puts = []
        self.fail_put = False

    def add(self, path, favorite=False, asset_id=None):
        asset_id = asset_id or f"id-{path}"
        self.assets[f"{FOLDER}/{path}"] = {"id": asset_id, "originalPath": f"{FOLDER}/{path}", "isFavorite": favorite}

    def hearted(self):
        return sorted(p.removeprefix(f"{FOLDER}/") for p, a in self.assets.items() if a["isFavorite"])

    def _reply(self, body=None, error=None):
        def raise_for_status():
            if error:
                raise requests.HTTPError(error)

        return types.SimpleNamespace(raise_for_status=raise_for_status, json=lambda: body)

    def post(self, url, headers, json, timeout):
        assert url == "http://immich:2283/api/search/metadata"
        assert headers["x-api-key"] == "secret"
        assert json["filter"]["trashedAt"] == {"eq": None}
        items = [dict(self.assets[p]) for p in json["filter"]["originalPath"]["in"] if p in self.assets]
        return self._reply({"assets": {"items": items}})

    def put(self, url, headers, json, timeout):
        assert url == "http://immich:2283/api/assets"
        known = {a["id"]: a for a in self.assets.values()}
        if self.fail_put or any(i not in known for i in json["ids"]):
            return self._reply(error="400")
        self.puts.append((json["ids"], json["isFavorite"]))
        for i in json["ids"]:
            known[i]["isFavorite"] = json["isFavorite"]
        return self._reply()


@pytest.fixture
def immich(tmp_path, monkeypatch):
    fake = FakeImmich()
    monkeypatch.setattr("src.web_signals._config_dir", lambda: str(tmp_path))
    monkeypatch.setattr(immich_hearts.requests, "post", fake.post)
    monkeypatch.setattr(immich_hearts.requests, "put", fake.put)
    (tmp_path / "key").write_text("secret\n")
    fake.dir = tmp_path
    return fake


def config(immich, mode="on", **overrides):
    values = {"mode": mode, "url": "http://immich:2283/", "folder": FOLDER, "api_key_file": str(immich.dir / "key")}
    return {"photos": {"immich_hearts": {**values, **overrides}}}


def icloud(hearts, complete=(LIBRARY,), library=LIBRARY):
    """Write the index a pass would: ``hearts`` maps a photo id to its heart."""
    index = PhotoIndex(photo_index.default_path())
    for photo, favorite in hearts.items():
        index.add(entry(library=library, path=f"{photo}.HEIC", asset_id=photo, favorite=favorite))
    index.mark_complete(set(complete))
    index.save()


def ledger():
    return {k: v["by"] for k, v in immich_hearts._load_ledger().items()}


def test_new_hearts_are_set_by_path_and_theirs_are_left(immich):
    for name, favorite in (("A", False), ("B", True), ("C", False)):
        immich.add(f"{name}.HEIC", favorite)
    icloud({"A": True, "B": True, "C": False, "NotScanned": True})
    immich_hearts.sync_hearts(config(immich))
    assert immich.hearted() == ["A.HEIC", "B.HEIC"]
    assert immich.puts == [(["id-A.HEIC"], True)]
    assert ledger() == {"A": "ours", "B": "theirs"}
    immich.add("NotScanned.HEIC")
    immich_hearts.sync_hearts(config(immich))
    assert "NotScanned.HEIC" in immich.hearted()
    assert len(immich.puts) == 2


def test_an_unheart_clears_only_ours(immich):
    immich.add("A.HEIC")
    immich.add("B.HEIC", True)
    icloud({"A": True, "B": True})
    immich_hearts.sync_hearts(config(immich))
    icloud({"A": False, "B": False})
    immich_hearts.sync_hearts(config(immich))
    assert immich.hearted() == ["B.HEIC"]
    assert ledger() == {}


def test_a_heart_cleared_in_immich_stays_cleared_until_hearted_again(immich):
    immich.add("A.HEIC")
    icloud({"A": True})
    immich_hearts.sync_hearts(config(immich))
    immich.add("A.HEIC", False)
    immich_hearts.sync_hearts(config(immich))
    assert immich.hearted() == []
    icloud({"A": False})
    immich_hearts.sync_hearts(config(immich))
    icloud({"A": True})
    immich_hearts.sync_hearts(config(immich))
    assert immich.hearted() == ["A.HEIC"]


def test_dry_run_changes_nothing(immich, caplog):
    immich.add("A.HEIC")
    icloud({"A": True})
    with caplog.at_level("INFO"):
        immich_hearts.sync_hearts(config(immich, "dry_run"))
    assert "would set 1" in caplog.text
    assert (immich.puts, ledger()) == ([], {})
    immich_hearts.sync_hearts(config(immich))
    icloud({"A": False})
    with caplog.at_level("INFO"):
        immich_hearts.sync_hearts(config(immich, "dry_run"))
    assert "would clear 1" in caplog.text
    assert (immich.hearted(), ledger()) == (["A.HEIC"], {"A": "ours"})


def test_a_photo_missing_from_the_pass_is_not_an_unheart(immich):
    immich.add("A.HEIC")
    icloud({"A": True})
    immich_hearts.sync_hearts(config(immich))
    icloud({"Z": False})
    immich_hearts.sync_hearts(config(immich))
    assert immich.hearted() == ["A.HEIC"]


@pytest.mark.parametrize(
    "state",
    [{"complete": ()}, {"library": "PrimarySync", "complete": ("PrimarySync",)}, {"favorite": None}, None],
)
def test_without_a_complete_shared_pass_nothing_happens(immich, state):
    immich.add("A.HEIC")
    if state is not None:
        state = dict(state)
        icloud({"A": state.pop("favorite", True)}, **state)
    immich_hearts.sync_hearts(config(immich))
    assert immich.puts == []


def test_many_unhearts_at_once_clear_none(immich, caplog):
    names = [f"P{n}" for n in range(immich_hearts.MAX_CLEARS + 1)]
    for name in names:
        immich.add(f"{name}.HEIC")
    icloud(dict.fromkeys(names, True))
    immich_hearts.sync_hearts(config(immich))
    icloud(dict.fromkeys(names, False))
    immich_hearts.sync_hearts(config(immich))
    assert len(immich.hearted()) == len(names)
    assert "clearing none" in caplog.text


def test_a_failed_write_is_tried_again_and_still_ours(immich):
    immich.add("A.HEIC")
    icloud({"A": True})
    immich.fail_put = True
    with pytest.raises(requests.HTTPError):
        immich_hearts.sync_hearts(config(immich))
    assert ledger() == {"A": "setting"}
    immich.fail_put = False
    # The heart may have landed before the run stopped; it is still ours.
    immich.add("A.HEIC", True)
    immich_hearts.sync_hearts(config(immich))
    assert ledger() == {"A": "ours"}


def test_a_renamed_file_is_hearted_again(immich):
    immich.add("A.HEIC")
    icloud({"A": True})
    immich_hearts.sync_hearts(config(immich))
    index = PhotoIndex(photo_index.default_path())
    index.add(entry(library=LIBRARY, path="new/A.HEIC", asset_id="A", favorite=True))
    index.mark_complete({LIBRARY})
    index.save()
    immich.add("new/A.HEIC")
    immich_hearts.sync_hearts(config(immich))
    assert "new/A.HEIC" in immich.hearted()


def test_an_unheart_for_a_photo_immich_lost_does_not_block_the_rest(immich):
    immich.add("A.HEIC")
    immich.add("B.HEIC")
    icloud({"A": True, "B": True})
    immich_hearts.sync_hearts(config(immich))
    del immich.assets[f"{FOLDER}/A.HEIC"]
    icloud({"A": False, "B": False})
    immich_hearts.sync_hearts(config(immich))
    assert (immich.hearted(), ledger()) == ([], {})


def test_undo_clears_exactly_what_we_set(immich):
    immich.add("A.HEIC")
    immich.add("B.HEIC", True)
    immich.add("Gone.HEIC")
    icloud({"A": True, "B": True, "Gone": True})
    immich_hearts.sync_hearts(config(immich))
    del immich.assets[f"{FOLDER}/Gone.HEIC"]
    assert immich_hearts.undo(config(immich)) == 2
    assert immich.hearted() == ["B.HEIC"]
    assert ledger() == {"B": "theirs"}
    with pytest.raises(SystemExit):
        immich_hearts.undo({})


def test_no_key_only_counts(immich, caplog):
    icloud({"A": True, "B": False})
    immich_hearts.sync_hearts(config(immich, api_key_file=str(immich.dir / "none")))
    assert "iCloud has 1 hearts, 1 not yet carried over" in caplog.text


def test_an_unreadable_ledger_stops_the_run(immich):
    (immich.dir / immich_hearts.LEDGER_FILENAME).write_text("{")
    icloud({"A": True})
    with pytest.raises(json.JSONDecodeError):
        immich_hearts.sync_hearts(config(immich))
    assert immich.puts == []


@pytest.mark.parametrize("mode", [None, False, "off", "yes"])
def test_off_or_unclear_is_off(immich, mode):
    icloud({"A": True})
    assert immich_hearts.settings(config(immich, mode)) is None
    assert immich_hearts.settings({"photos": {"immich_hearts": True}}) is None
    assert immich_hearts.settings(config(immich, "on", url="")) is None
    immich_hearts.sync_hearts(config(immich, mode))
    assert immich.puts == []


def test_yaml_on_means_on(immich):
    assert immich_hearts.settings(config(immich, True)).write
    assert not immich_hearts.settings(config(immich, "dry_run")).write


def test_a_failure_never_fails_the_photo_pass(immich, caplog):
    with patch.object(immich_hearts, "sync_hearts", side_effect=requests.ConnectionError("http://secret")):
        sync._perform_immich_hearts({})
    assert "ConnectionError" in caplog.text
    assert "http://secret" not in caplog.text


def test_a_members_config_has_no_hearts_step(immich):
    member = types.SimpleNamespace(id="jo", username="jo@example.com", label="Jo")
    whole = {**config(immich), "accounts": [{"id": "jo", "username": "jo@example.com"}]}
    assert "immich_hearts" not in accounts.member_config(whole, member)["photos"]


def _photo(favorite):
    return types.SimpleNamespace(
        id="A",
        filename="A.HEIC",
        created=TAKEN,
        item_type="image",
        dimensions=(1, 1),
        versions={},
        _master_record={"fields": {}},
        _asset_record={"fields": {} if favorite is None else {"isFavorite": {"value": favorite}}},
    )


@pytest.mark.parametrize(("raw", "expected"), [(1, True), (0, False), (None, False)])
def test_the_pass_records_the_heart_only_when_asked(raw, expected):
    recorder = Recorder(PhotoIndex("unused"), hearts=True)
    recorder.record(_photo(raw), "original", "A.HEIC", LIBRARY)
    assert recorder.index.by_asset(LIBRARY, "A")[0].favorite is expected
    recorder = Recorder(PhotoIndex("unused"))
    recorder.record(_photo(raw), "original", "A.HEIC", LIBRARY)
    assert recorder.index.by_asset(LIBRARY, "A")[0].favorite is None


def test_hearts_alone_turn_the_index_on(immich):
    seen = []
    with (
        patch.object(sync_photos, "_sync_photos", lambda c, p, recorder: seen.append(recorder)),
        patch.object(sync_photos.config_parser, "prepare_photos_destination", return_value="/photos"),
    ):
        sync_photos.sync_photos(config(immich), None)
        sync_photos.sync_photos({"photos": {}}, None)
    assert seen[0].hearts
    assert seen[1] is None


@pytest.mark.parametrize("seconds", [0, 60])
@pytest.mark.parametrize("order", [(True, False), (False, True)])
def test_a_heart_on_either_listing_of_one_file_counts(seconds, order):
    index = PhotoIndex("unused")
    for favorite, later in zip(order, (0, seconds), strict=True):
        taken = int(TAKEN.timestamp()) + later
        index.add(entry(library=LIBRARY, path="A.HEIC", asset_id="A", taken=taken, favorite=favorite))
    index.mark_complete({LIBRARY})
    assert index.hearts("SharedSync-") == {"A": ("A.HEIC", True)}


@pytest.mark.parametrize(
    ("library", "known", "now", "why"),
    [
        (LIBRARY, False, 1, "heart"),
        (LIBRARY, True, 0, "heart"),
        (LIBRARY, True, 1, ""),
        (LIBRARY, None, 1, ""),
        ("PrimarySync", False, 1, ""),
    ],
)
def test_a_changed_heart_runs_the_pass(library, known, now, why):
    index = PhotoIndex("unused")
    index.add(entry(library=library, asset_id="A", favorite=known))
    values = {"masterRef": {"recordName": "A"}, "assetDate": TAKEN.timestamp() * 1000, "isFavorite": now}
    record = {"recordType": "CPLAsset", "fields": {k: {"value": v} for k, v in values.items()}}
    assert photo_change_tokens._touches_files(record, library, lambda: index) == why
