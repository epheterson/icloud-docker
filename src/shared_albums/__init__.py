"""Shared Albums backup: one household copy of every shared album, with manifests."""

import os
from dataclasses import dataclass


@dataclass(frozen=True)
class SharedAlbumsConfig:
    """The ``photos.shared_albums`` setting once it is on.

    Attributes:
        exclude: Album names that are not backed up.
    """

    exclude: frozenset[str] = frozenset()


def state_file_path(filename: str) -> str:
    """Path of a Shared Albums state file, beside the other state files.

    These live in the config directory next to ``.last-sync-state.json``, so
    they persist across container recreations.

    Args:
        filename: File name, for example ``photo-index.json``

    Returns:
        Absolute path inside the config directory
    """
    from src.web_signals import _config_dir

    return os.path.join(_config_dir(), filename)
