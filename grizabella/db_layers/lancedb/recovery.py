"""Opening a Lance table whose newest files a crash cut short.

Lance does not sync what it writes. When the machine goes down soon after a
write, the newest manifest or data file can be left empty or half written, and
the table then refuses to open although its earlier versions are whole.
:func:`recover_table` steps back to the newest version that reads. The files it
takes out are kept in ``<table>.lance/_torn-<time>/``, never deleted.

The rows written after that version are gone from the table. SQLite still holds
their objects, so the caller embeds them again: a note beside the table
(:func:`pending_since`) says from when, and stays until that is done.
"""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)

LANCE_MAGIC = b"LANC"  # the last four bytes of every whole manifest and data file
_V2_MANIFEST_DIGITS = 20  # "V2" names count down from 2**64 - 1, so that the newest sorts first
# A commit and the object it belongs to are not written in the same instant.
_SINCE_MARGIN = timedelta(minutes=2)


def _is_torn(path: Path) -> bool:
    size = path.stat().st_size
    if size == 0:
        return True
    if path.suffix not in (".manifest", ".lance"):
        return False
    if size < len(LANCE_MAGIC):
        return True
    with path.open("rb") as f:
        f.seek(-len(LANCE_MAGIC), os.SEEK_END)
        return f.read() != LANCE_MAGIC


def _version_of(manifest: Path) -> int:
    try:
        number = int(manifest.stem)
    except ValueError:
        return -1
    return 2**64 - 1 - number if len(manifest.stem) == _V2_MANIFEST_DIGITS else number


def _manifests(table_dir: Path) -> list[Path]:
    """The table's manifests, newest version first."""
    return sorted((table_dir / "_versions").glob("*.manifest"), key=_version_of, reverse=True)


def _torn_files(table_dir: Path) -> list[Path]:
    return [
        p for p in table_dir.rglob("*")
        if p.is_file() and not p.relative_to(table_dir).parts[0].startswith("_torn-") and _is_torn(p)
    ]


def _set_aside(path: Path, table_dir: Path, aside: Path) -> None:
    target = aside / path.relative_to(table_dir)
    target.parent.mkdir(parents=True, exist_ok=True)
    os.replace(path, target)


def _note_path(db_dir: Path, table_name: str) -> Path:
    return db_dir / f"{table_name}.reembed.json"


def pending_since(db_dir: Path, table_name: str) -> Optional[datetime]:
    """From when on objects must be embedded again, or None when nothing is owed."""
    try:
        return datetime.fromisoformat(json.loads(_note_path(db_dir, table_name).read_text())["since"])
    except FileNotFoundError:
        return None
    except (OSError, ValueError, KeyError, TypeError) as e:
        logger.warning("LanceDB: Unreadable note for '%s' (%s); embedding everything again.", table_name, e)
        return datetime.min.replace(tzinfo=timezone.utc)


def _write_pending(db_dir: Path, table_name: str, since: datetime) -> None:
    earlier = pending_since(db_dir, table_name)
    path = _note_path(db_dir, table_name)
    tmp = path.with_suffix(".tmp")
    with tmp.open("w") as f:
        json.dump({"since": min(since, earlier or since).isoformat()}, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def clear_pending(db_dir: Path, table_name: str) -> None:
    _note_path(db_dir, table_name).unlink(missing_ok=True)


def recover_table(db_dir: Path, table_name: str, read: Callable[[], Any]) -> Optional[dict[str, Any]]:
    """Makes a table readable again if a crash tore its newest files.

    ``read`` must read a column of every fragment and raise when it cannot.
    Returns None for a table that reads, and otherwise what was done:
    ``version`` is the version it is back at, or None when no version was
    whole and the table was moved out of the way for the caller to recreate.
    A table that fails to read with no torn file in it is left alone, and the
    error is raised: that is a different fault.
    """
    try:
        read()
        return None
    except Exception as e:  # pylint: disable=broad-except
        error = e
    table_dir = db_dir / f"{table_name}.lance"
    torn = _torn_files(table_dir) if table_dir.is_dir() else []
    if not torn:
        raise error

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%f")
    aside = table_dir / f"_torn-{stamp}"
    logger.warning("LanceDB: '%s' does not read (%s); %d torn files, looking for the last whole version.",
                   table_name, error, len(torn))
    newest = _manifests(table_dir)
    for manifest in newest:
        if _is_torn(manifest):
            _set_aside(manifest, table_dir, aside)
    version: Optional[int] = None
    for manifest in _manifests(table_dir):
        try:
            read()
        except Exception as e:  # pylint: disable=broad-except
            logger.warning("LanceDB: Version %d of '%s' does not read either: %s", _version_of(manifest), table_name, e)
            _set_aside(manifest, table_dir, aside)
            continue
        version = _version_of(manifest)
        since = datetime.fromtimestamp(manifest.stat().st_mtime, timezone.utc) - _SINCE_MARGIN
        _write_pending(db_dir, table_name, since)
        break

    if version is None:
        lost = db_dir / f"{table_name}.torn-{stamp}"
        os.replace(table_dir, lost)
        logger.error("LanceDB: No version of '%s' was whole; its files are in %s and it starts empty.", table_name, lost)
        return {"table": table_name, "version": None, "torn_files": len(torn), "kept_in": str(lost)}

    # What is left torn belongs to no version any more; a later write must not meet it.
    for path in torn:
        if path.exists():
            _set_aside(path, table_dir, aside)
    logger.warning("LanceDB: '%s' is back at version %d; the torn files are in %s.", table_name, version, aside)
    return {"table": table_name, "version": version, "torn_files": len(torn), "kept_in": str(aside)}
