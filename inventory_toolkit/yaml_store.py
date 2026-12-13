"""Safe YAML I/O and durable, per-document writes for the local catalog."""

import fcntl
import os
import tempfile
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any, Iterator, Type

import yaml

# PyYAML wheels usually include LibYAML. Keep source installs usable without it.
_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
_DUMPER = getattr(yaml, "CSafeDumper", yaml.SafeDumper)


def parse_yaml(source: Any) -> Any:
    return yaml.load(source, Loader=_LOADER)


def read_yaml(path: Path, error_type: Type[ValueError]) -> Any:
    try:
        with path.open("r", encoding="utf-8") as handle:
            return parse_yaml(handle)
    except FileNotFoundError as exc:
        raise error_type(["missing file: {}".format(path)]) from exc
    except (yaml.YAMLError, UnicodeError) as exc:
        raise error_type(["{}: invalid YAML: {}".format(path.name, exc)]) from exc


def dump_yaml(document: Any) -> str:
    return yaml.dump(
        document, Dumper=_DUMPER, allow_unicode=True, default_flow_style=False,
        sort_keys=False, width=1000,
    )


@contextmanager
def write_lock(path: Path) -> Iterator[None]:
    """Lock a stable sibling file so replacing the document keeps the lock."""
    with path.open("a+", encoding="utf-8") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        yield


def atomic_replace(path: Path, payload: str) -> None:
    """Publish an already validated document and sync its directory entry."""
    mode = path.stat().st_mode
    temporary_name = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", prefix="." + path.stem + "-", suffix=".yaml",
            dir=str(path.parent), delete=False,
        ) as handle:
            temporary_name = handle.name
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary_name, mode)
        os.replace(temporary_name, path)
        temporary_name = None
        directory_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        if temporary_name is not None:
            with suppress(FileNotFoundError):
                os.unlink(temporary_name)
