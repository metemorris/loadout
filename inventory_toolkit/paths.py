"""Resolve source-checkout and installed-package data locations."""

from pathlib import Path
import sys
from typing import Optional


def default_data_directory() -> Path:
    """Return the writable catalog bundled for the current installation."""

    source_data = Path(__file__).resolve().parents[1] / "data"
    if (source_data / "schema.yaml").is_file():
        return source_data
    return Path(sys.prefix) / "share" / "loadout"


def data_directory(data_dir: Optional[Path]) -> Path:
    return Path(data_dir) if data_dir is not None else default_data_directory()
