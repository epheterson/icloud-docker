"""Tests for Shared Albums state and folder names."""

import json
import os
import types
from unittest.mock import patch

import pytest

from src.shared_albums.state import (
    FALLBACK_FOLDER_NAME,
    AlbumState,
    SharedAlbumsState,
    assign_folder,
    clean_folder_name,
    rename_on_disk,
)


def _album(guid="A1", name="Beach Week", owner="Sam"):
    return types.SimpleNamespace(guid=guid, name=name, owner_first_name=owner)


def _known(guid, name, folder, owner="Sam", removed=None):
    return AlbumState(
        guid=guid,
        name=name,
        folder=folder,
        ctag="t1",
        owner=owner,
        created="2024-06-30T19:04:00Z",
        added="2026-12-01",
        removed=removed,
    )


def _state(*albums):
    state = SharedAlbumsState(path="unused")
    state.albums = {a.guid: a for a in albums}
    return state


class TestAssignFolder:
    def test_new_album_gets_its_name(self):
        assert assign_folder(_state(), _album()) == "Beach Week"

    def test_same_name_gets_owner_suffix(self):
        state = _state(_known("A1", "Beach Week", "Beach Week", owner="Sam"))
        assert assign_folder(state, _album("A2", "Beach Week", owner="Alex")) == "Beach Week (Alex)"

    def test_same_name_same_owner_gets_number(self):
        state = _state(
            _known("A1", "Beach Week", "Beach Week"),
            _known("A2", "Beach Week", "Beach Week (Sam)"),
        )
        assert assign_folder(state, _album("A3", "Beach Week", owner="Sam")) == "Beach Week (Sam) (2)"
        state.albums["A3"] = _known("A3", "Beach Week", "Beach Week (Sam) (2)")
        assert assign_folder(state, _album("A4", "Beach Week", owner="Sam")) == "Beach Week (Sam) (3)"

    def test_unknown_owner_gets_number_directly(self):
        state = _state(_known("A1", "Beach Week", "Beach Week"))
        assert assign_folder(state, _album("A2", "Beach Week", owner=None)) == "Beach Week (2)"

    def test_clash_ignores_case(self):
        state = _state(_known("A1", "beach week", "beach week"))
        assert assign_folder(state, _album("A2", "Beach Week", owner="Alex")) == "Beach Week (Alex)"

    def test_folder_of_a_removed_album_stays_reserved(self):
        state = _state(_known("A1", "Beach Week", "Beach Week", removed="2026-12-05"))
        assert assign_folder(state, _album("A2", "Beach Week", owner="Alex")) == "Beach Week (Alex)"

    def test_known_album_keeps_its_folder(self):
        state = _state(_known("A1", "Beach Week", "Beach Week (Sam)"))
        assert assign_folder(state, _album("A1", "Beach Week")) == "Beach Week (Sam)"

    def test_renamed_album_gets_a_new_folder(self):
        state = _state(_known("A1", "Beach Week", "Beach Week"))
        assert assign_folder(state, _album("A1", "Beach Week 2025")) == "Beach Week 2025"

    def test_rename_to_its_own_cleaned_folder_does_not_clash_with_itself(self):
        state = _state(_known("A1", "Beach: Week", "Beach_ Week"))
        assert assign_folder(state, _album("A1", "Beach/ Week")) == "Beach_ Week"

    def test_rename_onto_another_albums_folder_is_suffixed(self):
        state = _state(_known("A1", "Beach Week", "Beach Week"), _known("A2", "Hike", "Hike"))
        assert assign_folder(state, _album("A2", "Beach Week", owner="Alex")) == "Beach Week (Alex)"

    def test_assign_does_not_change_state(self):
        state = _state()
        assign_folder(state, _album())
        assert state.albums == {}


class TestCleanFolderName:
    @pytest.mark.parametrize(
        ("raw", "clean"),
        [
            ("Grandma's 90th", "Grandma's 90th"),
            ("Beach/Week", "Beach_Week"),
            ('A:B*C?D"E<F>G|H\\I', "A_B_C_D_E_F_G_H_I"),
            ("  spaced   out  ", "spaced out"),
            ("trailing dots...", "trailing dots"),
            ("tab\tand\x00nul", "tab_and_nul"),
            ("Café", "Café"),
            ("..", FALLBACK_FOLDER_NAME),
            ("", FALLBACK_FOLDER_NAME),
            (None, FALLBACK_FOLDER_NAME),
        ],
    )
    def test_unsafe_characters_cleaned(self, raw, clean):
        assert clean_folder_name(raw) == clean

    def test_long_names_are_cut(self):
        assert len(clean_folder_name("x" * 500)) == 120


class TestRenameOnDisk:
    def test_rename_moves_folder_and_manifest(self, tmp_path):
        (tmp_path / "Beach Week").mkdir()
        (tmp_path / "Beach Week" / "IMG_1.JPG").write_bytes(b"x")
        (tmp_path / "Beach Week.json").write_text("{}")
        assert rename_on_disk(str(tmp_path), "Beach Week", "Beach Week 2025") is True
        assert (tmp_path / "Beach Week 2025" / "IMG_1.JPG").read_bytes() == b"x"
        assert (tmp_path / "Beach Week 2025.json").read_text() == "{}"
        assert not (tmp_path / "Beach Week").exists()
        assert not (tmp_path / "Beach Week.json").exists()

    def test_rename_refuses_existing_target(self, tmp_path):
        (tmp_path / "Beach Week").mkdir()
        (tmp_path / "Beach Week.json").write_text("{}")
        (tmp_path / "Other").mkdir()
        assert rename_on_disk(str(tmp_path), "Beach Week", "Other") is False
        assert (tmp_path / "Beach Week").is_dir()
        assert (tmp_path / "Beach Week.json").exists()

    def test_rename_refuses_existing_target_manifest(self, tmp_path):
        (tmp_path / "Beach Week").mkdir()
        (tmp_path / "Other.json").write_text("{}")
        assert rename_on_disk(str(tmp_path), "Beach Week", "Other") is False
        assert (tmp_path / "Beach Week").is_dir()

    def test_same_name_is_a_no_op(self, tmp_path):
        assert rename_on_disk(str(tmp_path), "Beach Week", "Beach Week") is True

    def test_nothing_on_disk_is_fine(self, tmp_path):
        assert rename_on_disk(str(tmp_path), "Beach Week", "Beach Week 2025") is True

    def test_manifest_only_is_moved(self, tmp_path):
        (tmp_path / "Beach Week.json").write_text("{}")
        assert rename_on_disk(str(tmp_path), "Beach Week", "New") is True
        assert (tmp_path / "New.json").exists()

    def test_failed_second_move_puts_the_folder_back(self, tmp_path):
        (tmp_path / "Beach Week").mkdir()
        (tmp_path / "Beach Week.json").write_text("{}")
        real_rename = os.rename

        def flaky(source, target):
            if str(source).endswith(".json"):
                msg = "busy"
                raise OSError(msg)
            real_rename(source, target)

        with patch("src.shared_albums.state.os.rename", side_effect=flaky):
            assert rename_on_disk(str(tmp_path), "Beach Week", "New") is False
        assert (tmp_path / "Beach Week").is_dir()
        assert not (tmp_path / "New").exists()


class TestStateFile:
    def test_state_round_trip(self, tmp_path):
        path = str(tmp_path / "shared-albums.json")
        state = SharedAlbumsState(path=path, rootctag="r1")
        state.albums["A1"] = _known("A1", "Beach Week", "Beach Week")
        state.albums["A2"] = _known("A2", "Hike", "Hike", owner=None, removed="2026-12-05")
        state.save()
        loaded = SharedAlbumsState.load(path)
        assert loaded.rootctag == "r1"
        assert loaded.albums == state.albums
        assert os.listdir(tmp_path) == ["shared-albums.json"]

    def test_missing_file_gives_empty_state(self, tmp_path):
        loaded = SharedAlbumsState.load(str(tmp_path / "shared-albums.json"))
        assert loaded.rootctag is None
        assert loaded.albums == {}

    def test_default_path_is_beside_the_other_state_files(self):
        from src.web_signals import _state_path

        assert os.path.dirname(SharedAlbumsState().path) == os.path.dirname(_state_path())
        assert SharedAlbumsState().path.endswith("shared-albums.json")

    def test_load_without_a_path_uses_the_default(self, tmp_path):
        with patch("src.shared_albums.state.state_file_path", return_value=str(tmp_path / "s.json")):
            assert SharedAlbumsState.load().path == str(tmp_path / "s.json")

    @pytest.mark.parametrize(
        "content",
        [
            "{not json",
            "[]",
            json.dumps({"version": 2, "rootctag": None, "albums": {}}),
            json.dumps({"version": 1, "rootctag": None, "albums": {"A1": {"guid": "A1"}}}),
        ],
    )
    def test_unreadable_state_is_set_aside_and_starts_empty(self, tmp_path, content, caplog):
        path = tmp_path / "shared-albums.json"
        path.write_text(content)
        loaded = SharedAlbumsState.load(str(path))
        assert loaded.albums == {}
        assert not path.exists()
        assert (tmp_path / "shared-albums.json.corrupt").read_text() == content
        assert "could not be read" in caplog.text

    def test_unreadable_state_that_cannot_be_moved_still_starts_empty(self, tmp_path, caplog):
        path = tmp_path / "shared-albums.json"
        path.write_text("{not json")
        with patch("src.shared_albums.state.os.replace", side_effect=OSError("read-only")):
            assert SharedAlbumsState.load(str(path)).albums == {}
        assert "Could not set the unreadable" in caplog.text

    def test_unknown_album_keys_are_ignored(self, tmp_path):
        path = tmp_path / "shared-albums.json"
        album = {
            "guid": "A1",
            "name": "Beach Week",
            "folder": "Beach Week",
            "ctag": None,
            "owner": None,
            "created": None,
            "added": "2026-12-01",
            "later": 1,
        }
        path.write_text(json.dumps({"version": 1, "rootctag": None, "albums": {"A1": album}}))
        assert SharedAlbumsState.load(str(path)).albums["A1"].removed is None

    def test_failed_save_leaves_no_temp_file(self, tmp_path):
        state = SharedAlbumsState(path=str(tmp_path / "shared-albums.json"))
        with patch("src.shared_albums.state.os.replace", side_effect=OSError("disk full")), pytest.raises(OSError):
            state.save()
        assert os.listdir(tmp_path) == []
