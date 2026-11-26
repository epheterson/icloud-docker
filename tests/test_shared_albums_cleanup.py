"""Obsolete-file cleanup must never enter the Shared Albums folder."""

import os
from unittest.mock import MagicMock, patch

import pytest

from src import sync_photos
from src.photo_cleanup_utils import remove_obsolete_files
from src.shared_albums import SHARED_ALBUMS_FOLDER

LAYOUTS = {
    "no library_destinations": {},
    "sample mapping": {"PrimarySync": "personal", "SharedLibrary": "shared"},
    "per-library folders": {"PrimarySync": "Sam", "SharedLibrary": "Alex"},
    "a library mapped to the photos folder itself": {"PrimarySync": ""},
}


def _write(path, content=b"x"):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(content)


class TestRemoveObsoleteExcludeDirs:
    def test_excluded_directory_is_never_entered(self, tmp_path):
        _write(str(tmp_path / "stale.jpg"))
        _write(str(tmp_path / "Shared Albums" / "Beach Week" / "IMG_1.JPG"))
        _write(str(tmp_path / "Shared Albums" / "Beach Week.json"))
        removed = remove_obsolete_files(
            str(tmp_path),
            set(),
            limit_percent=0,
            exclude_dirs={str(tmp_path / "Shared Albums")},
        )
        assert removed == {str(tmp_path / "stale.jpg")}
        assert (tmp_path / "Shared Albums" / "Beach Week" / "IMG_1.JPG").exists()
        assert (tmp_path / "Shared Albums" / "Beach Week.json").exists()

    def test_a_folder_that_only_starts_with_the_same_name_is_not_excluded(self, tmp_path):
        _write(str(tmp_path / "Shared Albums 2" / "old.jpg"))
        removed = remove_obsolete_files(
            str(tmp_path),
            set(),
            limit_percent=0,
            exclude_dirs={str(tmp_path / "Shared Albums")},
        )
        assert removed == {str(tmp_path / "Shared Albums 2" / "old.jpg")}

    def test_excluded_files_do_not_count_towards_the_delete_limit(self, tmp_path):
        # 1 obsolete of 2 library files is 50%: allowed at 60%. The 98 album files must not dilute or inflate it.
        _write(str(tmp_path / "keep.jpg"))
        _write(str(tmp_path / "stale.jpg"))
        for n in range(98):
            _write(str(tmp_path / "Shared Albums" / f"{n}.jpg"))
        removed = remove_obsolete_files(
            str(tmp_path),
            {str(tmp_path / "keep.jpg")},
            limit_percent=60,
            exclude_dirs={str(tmp_path / "Shared Albums")},
        )
        assert removed == {str(tmp_path / "stale.jpg")}

    def test_no_exclusion_by_default(self, tmp_path):
        _write(str(tmp_path / "Shared Albums" / "old.jpg"))
        assert remove_obsolete_files(str(tmp_path), set(), limit_percent=0)


@pytest.mark.parametrize("layout", LAYOUTS.values(), ids=LAYOUTS.keys())
def test_a_photo_pass_with_cleanup_leaves_shared_albums_alone(tmp_path, layout):
    """Review focus 2, in every layout: the folder survives a pass that deletes everything else."""
    base = str(tmp_path)
    library_dir = os.path.join(base, layout.get("PrimarySync", ""))
    _write(os.path.join(library_dir, "stale.jpg"))  # obsolete: proves cleanup really ran
    album_file = os.path.join(base, SHARED_ALBUMS_FOLDER, "Beach Week", "IMG_8812.JPG")
    manifest = os.path.join(base, SHARED_ALBUMS_FOLDER, "Beach Week.json")
    _write(album_file)
    _write(manifest, b"{}")
    config = {
        "photos": {
            "destination": base,
            "remove_obsolete": True,
            "obsolete_delete_limit_percent": 0,
            "library_destinations": layout,
            "filters": {"libraries": ["PrimarySync"], "file_sizes": ["original"]},
        },
    }
    photos = MagicMock()
    photos.libraries = {"PrimarySync": MagicMock(indexing_state="FINISHED")}

    with (
        patch.object(sync_photos.config_parser, "prepare_photos_destination", return_value=base),
        patch.object(sync_photos, "_sync_albums_by_configuration", return_value=(0, 0)),
    ):
        sync_photos.sync_photos(config=config, photos=photos)

    assert not os.path.exists(os.path.join(library_dir, "stale.jpg")), "cleanup ran"
    assert os.path.exists(album_file)
    assert os.path.exists(manifest)


class TestSymlinkedPhotosRoot:
    def _layout(self, tmp_path):
        real = tmp_path / "real" / "photos"
        _write(str(real / "stale.jpg"))
        _write(str(real / "Shared Albums" / "Beach Week" / "IMG_1.JPG"))
        link = tmp_path / "link"
        link.symlink_to(tmp_path / "real")
        return real, link / "photos"

    def test_folder_excluded_by_its_real_path_is_protected_when_cleaning_through_a_link(self, tmp_path):
        real, through_link = self._layout(tmp_path)
        remove_obsolete_files(str(through_link), set(), limit_percent=0, exclude_dirs={str(real / "Shared Albums")})
        assert (real / "Shared Albums" / "Beach Week" / "IMG_1.JPG").exists()
        assert not (real / "stale.jpg").exists(), "cleanup still ran"

    def test_folder_excluded_through_a_link_is_protected_when_cleaning_the_real_path(self, tmp_path):
        real, through_link = self._layout(tmp_path)
        remove_obsolete_files(str(real), set(), limit_percent=0, exclude_dirs={str(through_link / "Shared Albums")})
        assert (real / "Shared Albums" / "Beach Week" / "IMG_1.JPG").exists()
        assert not (real / "stale.jpg").exists()
