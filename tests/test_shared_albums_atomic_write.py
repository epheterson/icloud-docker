"""Tests for the atomic, durable write the Shared Albums files use."""

import os
import stat
from unittest.mock import patch

import pytest

from src.shared_albums import atomic_write


def test_writes_and_replaces(tmp_path):
    path = str(tmp_path / "sub" / "state.json")
    atomic_write(path, b"one")
    atomic_write(path, b"two")
    with open(path, "rb") as f:
        assert f.read() == b"two"
    assert os.listdir(tmp_path / "sub") == ["state.json"]


def test_file_and_folder_are_fsynced_before_returning(tmp_path):
    path = str(tmp_path / "state.json")
    synced = []
    real_fsync = os.fsync

    def spy(fd):
        synced.append(os.fstat(fd).st_mode)
        real_fsync(fd)

    with patch("src.shared_albums.os.fsync", side_effect=spy):
        atomic_write(path, b"x")
    assert len(synced) == 2
    assert stat.S_ISREG(synced[0])
    assert stat.S_ISDIR(synced[1])


def test_content_is_synced_before_the_rename(tmp_path):
    order = []
    with (
        patch("src.shared_albums.os.fsync", side_effect=lambda fd: order.append("fsync")),
        patch("src.shared_albums.os.replace", side_effect=lambda a, b: order.append("replace")),
    ):
        atomic_write(str(tmp_path / "state.json"), b"x")
    assert order == ["fsync", "replace", "fsync"]


def test_failed_replace_leaves_old_file_and_no_temp(tmp_path):
    path = str(tmp_path / "state.json")
    atomic_write(path, b"old")
    with patch("src.shared_albums.os.replace", side_effect=OSError("disk full")), pytest.raises(OSError):
        atomic_write(path, b"new")
    assert os.listdir(tmp_path) == ["state.json"]
    with open(path, "rb") as f:
        assert f.read() == b"old"


def test_folder_that_cannot_be_synced_is_not_an_error(tmp_path):
    real_open = os.open

    def no_folders(path, flags, *args):
        if os.path.isdir(path):
            msg = "unsupported"
            raise OSError(msg)
        return real_open(path, flags, *args)

    with patch("src.shared_albums.os.open", side_effect=no_folders):
        atomic_write(str(tmp_path / "state.json"), b"x")
    assert (tmp_path / "state.json").read_bytes() == b"x"
