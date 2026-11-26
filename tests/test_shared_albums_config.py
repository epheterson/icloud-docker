"""Tests for the photos.shared_albums setting."""

import pytest

from src import config_parser
from src.shared_albums import SharedAlbumsConfig


def _config(value):
    return {"photos": {"shared_albums": value}}


class TestGetPhotosSharedAlbums:
    def test_true_gives_empty_exclude(self):
        assert config_parser.get_photos_shared_albums(_config(True)) == SharedAlbumsConfig(exclude=frozenset())

    def test_false_gives_none(self):
        assert config_parser.get_photos_shared_albums(_config(False)) is None

    def test_missing_key_gives_none(self):
        assert config_parser.get_photos_shared_albums({"photos": {}}) is None
        assert config_parser.get_photos_shared_albums({}) is None

    def test_exclude_list(self):
        result = config_parser.get_photos_shared_albums(_config({"exclude": ["Beach Week", "Alex's Party"]}))
        assert result.exclude == frozenset({"Beach Week", "Alex's Party"})

    def test_exclude_names_are_nfc_normalized(self):
        result = config_parser.get_photos_shared_albums(_config({"exclude": ["Café"]}))
        assert result.exclude == frozenset({"Café"})

    def test_mapping_without_exclude_is_on(self):
        assert config_parser.get_photos_shared_albums(_config({})) == SharedAlbumsConfig()

    @pytest.mark.parametrize("bad", ["yes", 3, ["Beach Week"], {"exclude": "Beach Week"}, {"exclude": [1]}])
    def test_bad_type_warns_and_gives_none(self, bad, caplog):
        assert config_parser.get_photos_shared_albums(_config(bad)) is None
        assert "Invalid value" in caplog.text
