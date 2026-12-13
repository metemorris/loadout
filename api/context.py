"""Application configuration and catalog access for HTTP routes."""

from __future__ import annotations

import os
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from threading import Lock
from typing import Optional

from fastapi import HTTPException, Request

from inventory_toolkit.paths import default_data_directory
from inventory_toolkit.repository import CatalogRepository, CatalogSnapshot, YamlCatalogRepository


_snapshot_lock = Lock()
SNAPSHOT_FILES = (
    "schema.yaml",
    "clothes.yaml",
    "locations.yaml",
    "activity_templates.yaml",
    "trips.yaml",
    "packing_plans.yaml",
    "trip_executions.yaml",
)


def configured_data_dir() -> Path:
    """Resolve the mutable YAML catalog directory for this process."""

    configured = os.environ.get("LOADOUT_DATA_DIR")
    if configured:
        return Path(configured).expanduser().resolve()
    return default_data_directory()


@lru_cache(maxsize=1)
def _load_snapshot(directory: Path, signature: tuple) -> CatalogSnapshot:
    """The signature is part of the cache key, including atomic file replacements."""
    return YamlCatalogRepository(directory).snapshot()


def _signature(path: Path) -> Optional[tuple]:
    try:
        info = path.stat()
    except FileNotFoundError:
        # Let the responsible loader report the missing file as a validation error.
        return None
    return info.st_ino, info.st_mtime_ns, info.st_ctime_ns, info.st_size


def load_snapshot() -> CatalogSnapshot:
    """Share one load when the web client requests trips and overview together."""
    directory = configured_data_dir()
    with _snapshot_lock:
        signature = tuple(_signature(directory / name) for name in SNAPSHOT_FILES)
        return _load_snapshot(directory, signature)


@dataclass(frozen=True)
class ApiContext:
    """Provide routes with one explicit catalog and persistence boundary."""

    repository: Optional[CatalogRepository] = None

    def snapshot(self) -> CatalogSnapshot:
        """Return the latest catalog snapshot from the configured repository."""

        return self.repository.snapshot() if self.repository is not None else load_snapshot()

    def durable_data_dir(self) -> Path:
        """Return writable storage or reject operations on an in-memory repository."""

        if self.repository is None:
            return configured_data_dir()
        if self.repository.data_dir is None:
            raise HTTPException(
                status_code=501,
                detail="This operation requires a durable catalog repository",
            )
        return self.repository.data_dir


def get_context(request: Request) -> ApiContext:
    """Resolve the application context for a route dependency."""

    return request.app.state.api_context
