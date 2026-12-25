"""Tests for carrying iCloud hearts into Immich, against a fake Immich server."""

import json
import types
from unittest.mock import patch

import pytest
import requests

from src import accounts, immich_hearts, photo_change_tokens, sync, sync_photos, web_signals
from src.shared_albums import photo_index
from src.shared_albums.photo_index import PhotoIndex, Recorder
from tests.shared_albums_fakes import TAKEN, entry

LIBRARY = "SharedSync-1"
FOLDER = "/nas/photos"


class FakeImmich:
    """Answers the three calls; like Immich, an unknown id fails the whole update."""

    def __init__(self):
        self.assets = {}
        self.trash = {}
        self.refuse = set()
        self.puts = []
        self.fail_put = False

    def add(self, path, favorite=False, asset_id=None):
        asset_id = asset_id or f"id-{path}"
        self.assets[f"{FOLDER}/{path}"] = {"id": asset_id, "originalPath": f"{FOLDER}/{path}", "isFavorite": favorite}

    def hearted(self):
        return sorted(p.removeprefix(f"{FOLDER}/") for p, a in self.assets.items() if a["isFavorite"])

    def hide(self, path):
        """Trash the asset, or take its library offline: search no longer returns it."""
        self.trash[f"{FOLDER}/{path}"] = self.assets.pop(f"{FOLDER}/{path}")

    def restore(self, path):
        self.assets[f"{FOLDER}/{path}"] = self.trash.pop(f"{FOLDER}/{path}")

    def get(self, url, headers, timeout):
        asset_id = url.removeprefix("http://immich:2283/api/assets/")
        for asset in [*self.assets.values(), *self.trash.values()]:
            if asset["id"] == asset_id:
                return self._reply(dict(asset))
        return self._reply(error="400", status=400)

    def _reply(self, body=None, error=None, status=200):
        def raise_for_status():
            if error:
                raise requests.HTTPError(error)

        return types.SimpleNamespace(raise_for_status=raise_for_status, json=lambda: body, status_code=status)

    def post(self, url, headers, json, timeout):
        assert url == "http://immich:2283/api/search/metadata"
        assert headers["x-api-key"] == "secret"
        assert json["filter"]["trashedAt"] == {"eq": None}
        items = [dict(self.assets[p]) for p in json["filter"]["originalPath"]["in"] if p in self.assets]
        return self._reply({"assets": {"items": items}})

    def put(self, url, headers, json, timeout):
        assert url == "http://immich:2283/api/assets"
        known = {a["id"]: a for a in [*self.assets.values(), *self.trash.values()]}
        if self.fail_put:
            return self._reply(error="500", status=500)
        if any(i not in known or i in self.refuse for i in json["ids"]):
            return self._reply(error="400", status=400)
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
    monkeypatch.setattr(immich_hearts.requests, "get", fake.get)
    (tmp_path / "key").write_text("secret\n")
    fake.dir = tmp_path
    return fake


def config(immich, mode="on", **overrides):
    values = {"hearts": mode, "url": "http://immich:2283/", "folder": FOLDER, "api_key_file": str(immich.dir / "key")}
    return {"photos": {"immich": {**values, **overrides}}}


def icloud(hearts, complete=(LIBRARY,), library=LIBRARY):
    """Write the index a pass would: ``hearts`` maps a photo id to its heart."""
    index = PhotoIndex(photo_index.default_path())
    for photo, favorite in hearts.items():
        index.add(entry(library=library, path=f"{photo}.HEIC", asset_id=photo, favorite=favorite))
    index.mark_complete(set(complete))
    index.save()


def files(*rows):
    """Write an index of (photo id, path, heart) rows, in this order."""
    index = PhotoIndex(photo_index.default_path())
    for second, (photo, path, favorite) in enumerate(rows):
        taken = int(TAKEN.timestamp()) + second
        index.add(entry(library=LIBRARY, path=path, asset_id=photo, favorite=favorite, taken=taken))
    index.mark_complete({LIBRARY})
    index.save()


def ledger():
    return {k.removesuffix(".HEIC"): v["by"] for k, v in immich_hearts._load_ledger().items()}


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
    [{"complete": ()}, {"favorite": None}, None],
)
def test_without_a_complete_pass_nothing_happens(immich, state):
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
    assert (immich.hearted(), ledger()) == ([], {"A": "ours"})


def test_undo_clears_exactly_what_we_set(immich):
    immich.add("A.HEIC")
    immich.add("B.HEIC", True)
    immich.add("Gone.HEIC")
    icloud({"A": True, "B": True, "Gone": True})
    immich_hearts.sync_hearts(config(immich))
    immich.hide("Gone.HEIC")
    with pytest.raises(SystemExit, match="off or dry_run"):
        immich_hearts.undo(config(immich))
    lost = immich.assets.pop(f"{FOLDER}/A.HEIC")
    assert immich_hearts.undo(config(immich, "off")) == (1, 1)
    assert ledger() == {"A": "ours", "B": "theirs"}
    immich.assets[f"{FOLDER}/A.HEIC"] = lost
    assert immich_hearts.undo(config(immich, "dry_run")) == (1, 0)
    immich.restore("Gone.HEIC")
    assert (immich.hearted(), ledger()) == (["B.HEIC"], {"B": "theirs"})
    with pytest.raises(SystemExit):
        immich_hearts.undo({})


def test_a_bad_listing_does_not_forget_what_someone_cleared(immich):
    names = [f"P{n}" for n in range(immich_hearts.MAX_CLEARS + 1)]
    for name in names:
        immich.add(f"{name}.HEIC")
    icloud(dict.fromkeys(names, True))
    immich_hearts.sync_hearts(config(immich))
    immich.add("P0.HEIC", False)
    immich_hearts.sync_hearts(config(immich))
    before = ledger()
    icloud(dict.fromkeys(names, False))
    immich_hearts.sync_hearts(config(immich))
    assert ledger() == before
    icloud(dict.fromkeys(names, True))
    immich_hearts.sync_hearts(config(immich))
    assert "P0.HEIC" not in immich.hearted()


def test_the_undo_command_reads_the_config_the_sync_uses(immich, monkeypatch, capsys):
    immich.add("A.HEIC")
    icloud({"A": True})
    immich_hearts.sync_hearts(config(immich))
    path = immich.dir / "elsewhere.yaml"
    path.write_text(json.dumps({"app": {"credentials": {"username": "me@example.com"}}, **config(immich, "off")}))
    monkeypatch.setenv("ENV_CONFIG_FILE_PATH", str(path))
    immich_hearts.main(["undo"])
    assert "Cleared 1 hearts" in capsys.readouterr().out
    assert immich.hearted() == []
    with pytest.raises(SystemExit, match="usage"):
        immich_hearts.main([])


def test_a_key_pasted_as_the_file_name_is_not_logged(immich, caplog):
    icloud({"A": True})
    immich_hearts.sync_hearts(config(immich, api_key_file="pasted-key"))
    assert "no API key" in caplog.text
    assert "pasted-key" not in caplog.text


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
    assert immich_hearts.settings({"photos": {"immich": True}}) is None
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
    assert "immich" not in accounts.member_config(whole, member)["photos"]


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
    assert index.hearts() == [(LIBRARY, "A", "A.HEIC", True)]


@pytest.mark.parametrize(
    ("library", "known", "now", "why"),
    [
        (LIBRARY, False, 1, "heart"),
        (LIBRARY, True, 0, "heart"),
        (LIBRARY, True, 1, ""),
        (LIBRARY, None, 1, ""),
        ("PrimarySync", False, 1, "heart"),
        ("PrimarySync", None, 1, ""),
    ],
)
def test_a_changed_heart_runs_the_pass(library, known, now, why):
    index = PhotoIndex("unused")
    index.add(entry(library=library, asset_id="A", favorite=known))
    values = {"masterRef": {"recordName": "A"}, "assetDate": TAKEN.timestamp() * 1000, "isFavorite": now}
    record = {"recordType": "CPLAsset", "fields": {k: {"value": v} for k, v in values.items()}}
    assert photo_change_tokens._touches_files(record, library, lambda: index) == why


def test_an_unheart_reaches_a_trashed_photo(immich):
    immich.add("A.HEIC")
    icloud({"A": True})
    immich_hearts.sync_hearts(config(immich))
    immich.hide("A.HEIC")
    icloud({"A": False})
    immich_hearts.sync_hearts(config(immich))
    immich.restore("A.HEIC")
    immich_hearts.sync_hearts(config(immich))
    assert (immich.hearted(), ledger()) == ([], {})


def test_two_icloud_records_of_one_file_are_one_heart(immich):
    immich.add("A.HEIC")
    files(("1", "A.HEIC", True), ("2", "A.HEIC", True))
    immich_hearts.sync_hearts(config(immich))
    files(("1", "A.HEIC", False), ("2", "A.HEIC", True))
    immich_hearts.sync_hearts(config(immich))
    assert immich.hearted() == ["A.HEIC"]
    files(("1", "A.HEIC", False), ("2", "A.HEIC", False))
    immich_hearts.sync_hearts(config(immich))
    assert immich.hearted() == []


def test_a_second_record_does_not_put_back_a_heart_someone_cleared(immich):
    immich.add("A.HEIC")
    files(("1", "A.HEIC", True))
    immich_hearts.sync_hearts(config(immich))
    immich.add("A.HEIC", False)
    files(("1", "A.HEIC", True), ("2", "A.HEIC", True))
    immich_hearts.sync_hearts(config(immich))
    assert immich.hearted() == []


@pytest.mark.parametrize("trashed", [True, False])
def test_a_rename_does_not_put_back_a_heart_someone_cleared(immich, trashed):
    immich.add("A.HEIC")
    files(("A", "A.HEIC", True))
    immich_hearts.sync_hearts(config(immich))
    immich.add("A.HEIC", False)
    if trashed:
        immich.hide("A.HEIC")
    immich.add("A.JPG")
    files(("A", "A.JPG", True))
    for _ in range(2):
        immich_hearts.sync_hearts(config(immich))
    assert immich.hearted() == []


def test_an_edit_and_its_revert_leave_no_heart_behind(immich):
    immich.add("A.HEIC")
    files(("A", "A.HEIC", True))
    immich_hearts.sync_hearts(config(immich))
    immich.hide("A.HEIC")
    immich.add("A.JPG")
    files(("A", "A.JPG", True))
    immich_hearts.sync_hearts(config(immich))
    assert immich.hearted() == ["A.JPG"]
    immich.hide("A.JPG")
    immich.restore("A.HEIC")
    files(("A", "A.HEIC", True))
    immich_hearts.sync_hearts(config(immich))
    assert ledger() == {"A": "ours", "A.JPG": "ours"}
    files(("A", "A.HEIC", False))
    immich_hearts.sync_hearts(config(immich))
    immich.restore("A.JPG")
    immich_hearts.sync_hearts(config(immich))
    assert (immich.hearted(), ledger()) == ([], {})


def test_a_heart_cleared_then_added_by_hand_is_theirs(immich):
    immich.add("A.HEIC")
    immich.add("B.HEIC")
    icloud({"A": True, "B": True})
    immich_hearts.sync_hearts(config(immich))
    immich.add("A.HEIC", False)
    immich.add("B.HEIC", False)
    immich_hearts.sync_hearts(config(immich))
    assert ledger() == {"A": "cleared", "B": "cleared"}
    immich.add("A.HEIC", True)
    immich_hearts.sync_hearts(config(immich))
    assert ledger() == {"A": "theirs", "B": "cleared"}
    immich.add("B.HEIC", True)
    icloud({"A": False, "B": False})
    immich_hearts.sync_hearts(config(immich))
    assert (immich.hearted(), ledger()) == (["A.HEIC", "B.HEIC"], {})


def test_a_new_asset_at_the_same_path_is_hearted_again(immich):
    immich.add("A.HEIC", asset_id="old")
    icloud({"A": True})
    immich_hearts.sync_hearts(config(immich))
    immich.add("A.HEIC", asset_id="new")
    immich_hearts.sync_hearts(config(immich))
    assert immich.hearted() == ["A.HEIC"]
    # Un-hearted after another re-scan: the new asset's heart is not ours to clear.
    immich.add("A.HEIC", True, asset_id="newer")
    icloud({"A": False})
    immich_hearts.sync_hearts(config(immich))
    assert immich.hearted() == ["A.HEIC"]


def test_one_refused_asset_does_not_hold_up_the_rest(immich, caplog):
    names = [f"P{n}" for n in range(immich_hearts._FIND_BATCH + 1)]
    for name in names:
        immich.add(f"{name}.HEIC")
    immich.refuse = {"id-P0.HEIC"}
    icloud(dict.fromkeys(names, True))
    with caplog.at_level("INFO"):
        immich_hearts.sync_hearts(config(immich))
    assert len(immich.hearted()) == len(names) - 1
    assert "P0" not in ledger()
    assert "1 refused" in caplog.text
    immich.refuse = {"id-P1.HEIC"}
    icloud({"P1": False, "P2": False})
    immich_hearts.sync_hearts(config(immich))
    assert ledger()["P1"] == "ours"
    assert "P2" not in ledger()


def test_a_raised_limit_lets_many_unhearts_through(immich):
    names = [f"P{n}" for n in range(immich_hearts.MAX_CLEARS + 1)]
    for name in names:
        immich.add(f"{name}.HEIC")
    icloud(dict.fromkeys(names, True))
    immich_hearts.sync_hearts(config(immich))
    icloud(dict.fromkeys(names, False))
    immich_hearts.sync_hearts(config(immich, max_clears=len(names)))
    assert (immich.hearted(), ledger()) == ([], {})


def test_a_trial_touches_only_the_listed_files(immich, caplog):
    for name in "ABC":
        immich.add(f"{name}.HEIC")
    trial = config(immich, only=["B.HEIC"])
    icloud(dict.fromkeys("ABC", True))
    with caplog.at_level("INFO"):
        immich_hearts.sync_hearts(trial)
    assert immich.hearted() == ["B.HEIC"]
    assert "2 not on the list" in caplog.text
    icloud({"A": True, "B": False, "C": True})
    immich_hearts.sync_hearts(trial)
    assert immich.hearted() == []


@pytest.mark.parametrize("bad", [{"only": "A.HEIC"}, {"max_clears": "9"}, {"max_clears": True}])
def test_an_unclear_option_is_off(immich, bad):
    assert immich_hearts.settings(config(immich, **bad)) is None


@pytest.mark.parametrize("purged", [True, False])
def test_a_heart_cleared_before_a_rename_comes_back_when_hearted_again(immich, purged):
    immich.add("A.HEIC")
    files(("A", "A.HEIC", True))
    immich_hearts.sync_hearts(config(immich))
    immich.add("A.HEIC", False)
    immich_hearts.sync_hearts(config(immich))
    immich.hide("A.HEIC")
    if purged:
        immich.trash.clear()
    immich.add("A.JPG")
    files(("A", "A.JPG", True))
    immich_hearts.sync_hearts(config(immich))
    assert immich.hearted() == []
    files(("A", "A.JPG", False))
    immich_hearts.sync_hearts(config(immich))
    files(("A", "A.JPG", True))
    immich_hearts.sync_hearts(config(immich))
    assert immich.hearted() == ["A.JPG"]


def test_a_heart_that_was_theirs_and_cleared_stays_cleared_after_a_rename(immich):
    immich.add("A.HEIC", True)
    files(("A", "A.HEIC", True))
    immich_hearts.sync_hearts(config(immich))
    immich.add("A.HEIC", False)
    immich.hide("A.HEIC")
    immich.add("A.JPG")
    files(("A", "A.JPG", True))
    immich_hearts.sync_hearts(config(immich))
    assert immich.hearted() == []


def test_another_photo_with_a_reused_name_gets_its_heart(immich):
    immich.add("A.HEIC")
    files(("old", "A.HEIC", True))
    immich_hearts.sync_hearts(config(immich))
    immich.add("A.HEIC", False)
    immich_hearts.sync_hearts(config(immich))
    files(("new", "A.HEIC", True))
    immich_hearts.sync_hearts(config(immich))
    assert immich.hearted() == ["A.HEIC"]


def test_undo_remembers_what_people_cleared(immich):
    for name in "ABC":
        immich.add(f"{name}.HEIC")
    icloud(dict.fromkeys("ABC", True))
    immich_hearts.sync_hearts(config(immich))
    immich.add("A.HEIC", False)
    immich_hearts.sync_hearts(config(immich))
    immich.add("B.HEIC", False)
    assert immich_hearts.undo(config(immich, "off")) == (1, 0)
    immich_hearts.sync_hearts(config(immich))
    assert immich.hearted() == ["C.HEIC"]


def test_a_refused_copy_does_not_replace_our_heart(immich):
    immich.add("A.HEIC", asset_id="mine")
    icloud({"A": True})
    immich_hearts.sync_hearts(config(immich))
    immich.hide("A.HEIC")
    immich.add("A.HEIC", asset_id="partners")
    immich.refuse = {"partners"}
    immich_hearts.sync_hearts(config(immich))
    icloud({"A": False})
    immich_hearts.sync_hearts(config(immich))
    immich.restore("A.HEIC")
    assert (immich.hearted(), ledger()) == ([], {})


def test_a_lost_answer_to_an_unheart_is_not_someones_clear(immich, monkeypatch):
    immich.add("A.HEIC")
    icloud({"A": True})
    immich_hearts.sync_hearts(config(immich))
    icloud({"A": False})

    def lost(*args, **kwargs):
        immich.put(*args, **kwargs)
        raise requests.Timeout

    with monkeypatch.context() as patched, pytest.raises(requests.Timeout):
        patched.setattr(immich_hearts.requests, "put", lost)
        immich_hearts.sync_hearts(config(immich))
    assert immich.hearted() == []
    icloud({"A": True})
    immich_hearts.sync_hearts(config(immich))
    assert (immich.hearted(), ledger()) == (["A.HEIC"], {"A": "ours"})


def test_the_status_is_logged(immich, caplog):
    error = requests.HTTPError("http://secret", response=types.SimpleNamespace(status_code=403))
    with patch.object(immich_hearts, "sync_hearts", side_effect=error):
        sync._perform_immich_hearts({})
    assert "status 403" in caplog.text
    assert web_signals.get_sync_state("photos")["immich_hearts"]["problem"] == "key_refused"
    assert "http://secret" not in caplog.text


def card():
    """What the Photos card is told, without its timestamp."""
    record = dict(web_signals.get_sync_state("photos")["immich_hearts"])
    assert record.pop("completed_at") > 0
    return record


def both_libraries():
    index = PhotoIndex(photo_index.default_path())
    for library, photo, favorite in (("PrimarySync", "Mine", True), (LIBRARY, "Ours", True), (LIBRARY, "Both", False)):
        index.add(entry(library=library, path=f"{photo}.HEIC", asset_id=photo, favorite=favorite))
    index.add(entry(library="PrimarySync", path="mine/Both.HEIC", asset_id="Both", favorite=True))
    index.mark_complete({"PrimarySync", LIBRARY})
    index.save()


def test_every_library_is_carried_unless_some_are_named(immich):
    for path in ("Mine.HEIC", "Ours.HEIC", "Both.HEIC", "mine/Both.HEIC"):
        immich.add(path)
    both_libraries()
    immich_hearts.sync_hearts(config(immich, libraries=[LIBRARY]))
    assert immich.hearted() == ["Ours.HEIC"]
    immich_hearts.sync_hearts(config(immich))
    assert immich.hearted() == ["Mine.HEIC", "Ours.HEIC", "mine/Both.HEIC"]


def test_a_library_taken_off_the_list_keeps_its_hearts(immich):
    for path in ("Mine.HEIC", "Ours.HEIC", "Both.HEIC", "mine/Both.HEIC"):
        immich.add(path)
    both_libraries()
    immich_hearts.sync_hearts(config(immich))
    immich_hearts.sync_hearts(config(immich, libraries=[LIBRARY]))
    assert immich.hearted() == ["Mine.HEIC", "Ours.HEIC", "mine/Both.HEIC"]


def test_the_card_is_told_the_counts(immich):
    for name, favorite in (("A", False), ("B", True)):
        immich.add(f"{name}.HEIC", favorite)
    icloud({"A": True, "B": True, "NotScanned": True})
    immich_hearts.sync_hearts(config(immich, "dry_run"))
    assert card() == {"dry_run": True, "new": 1, "total": 2, "missing": 1, "held": 0}
    immich_hearts.sync_hearts(config(immich))
    assert card() == {"dry_run": False, "new": 1, "total": 2, "missing": 1, "held": 0}
    immich_hearts.sync_hearts(config(immich))
    assert card() == {"dry_run": False, "new": 0, "total": 2, "missing": 1, "held": 0}
    icloud({"A": False, "B": True})
    immich_hearts.sync_hearts(config(immich, max_clears=0))
    assert card() == {"dry_run": False, "new": 0, "total": 1, "missing": 0, "held": 1}


def test_the_card_is_told_what_is_missing(immich):
    immich_hearts.sync_hearts(config(immich))
    assert card() == {"problem": "waiting"}
    icloud({"A": True})
    immich_hearts.sync_hearts(config(immich, api_key_file="/nope"))
    assert card() == {"problem": "no_key"}


@pytest.mark.parametrize(
    ("error", "problem"),
    [
        (requests.HTTPError(response=types.SimpleNamespace(status_code=401)), "key_refused"),
        (requests.HTTPError(response=types.SimpleNamespace(status_code=500)), "failed"),
        (requests.ConnectionError(), "unreachable"),
        (requests.Timeout(), "unreachable"),
        (KeyError("x"), "failed"),
    ],
)
def test_a_failure_is_named(error, problem):
    assert immich_hearts.problem_of(error) == problem


def test_a_card_that_cannot_be_written_never_fails_the_pass(immich):
    with (
        patch.object(immich_hearts, "sync_hearts", side_effect=KeyError("x")),
        patch.object(web_signals, "record_immich_hearts", side_effect=OSError),
    ):
        sync._perform_immich_hearts({})
