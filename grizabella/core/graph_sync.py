"""Bringing the graph tier back in step with SQLite, which holds every object and relation.

A graph write is allowed to fail, and a crash can cost the graph everything since its last
checkpoint: the write-ahead log is folded into the database file only by a bulk import or a
clean close, so a log that cannot be replayed may hold weeks of writes.
"""

import json
import logging
import time
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Event
from typing import Any, Optional
from uuid import UUID

logger = logging.getLogger(__name__)

MAX_FAILURES = 5
"""Failed writes in a row after which the rest waits for the next start."""

MARGIN = timedelta(minutes=2)


def _note(graph_file: str) -> Path:
    return Path(f"{graph_file}.resync.json")


def note_lost_log(graph_file: str, checkpointed_at: float) -> None:
    """Remembers that writes since ``checkpointed_at`` (epoch seconds) may be missing, across restarts."""
    since = datetime.fromtimestamp(checkpointed_at, timezone.utc) - MARGIN
    earlier = lost_since(graph_file)
    note = _note(graph_file)
    partial = note.with_suffix(".tmp")
    partial.write_text(json.dumps({"since": min(since, earlier or since).isoformat()}))
    partial.replace(note)


def lost_since(graph_file: str) -> Optional[datetime]:
    """When the writes the graph may have lost began; None when none are owed."""
    try:
        return datetime.fromisoformat(json.loads(_note(graph_file).read_text())["since"])
    except FileNotFoundError:
        return None
    except (OSError, ValueError, KeyError, TypeError):
        return datetime.min.replace(tzinfo=timezone.utc)


def _rows(kuzu: Any, query: str) -> list[list[Any]]:
    result = kuzu.connection.execute(query)
    if isinstance(result, list):
        result = result[0] if result else None
    out = []
    while result is not None and result.has_next():
        out.append(result.get_next())
    return out


def _sync_one_type(
    kuzu: Any, pattern: str, dates: dict[str, datetime], since: Optional[datetime],
    write: Callable[[UUID], None], drop: Callable[[UUID], None], stop: Event,
) -> dict[str, int]:
    """Writes what the graph lacks and what changed since ``since``, and drops what SQLite does not hold."""
    report = {"written": 0, "dropped": 0, "failed": 0}
    have = {str(row[0]) for row in _rows(kuzu, f"MATCH {pattern} RETURN x.id")}
    todo = [(i, write, "written") for i, d in dates.items() if i not in have or (since is not None and d >= since)]
    todo += [(i, drop, "dropped") for i in have if i not in dates]
    in_a_row = 0
    for key, act, outcome in todo:
        if stop.is_set():
            break
        started = time.monotonic()
        try:
            act(UUID(key))
            report[outcome] += 1
            in_a_row = 0
        except Exception as e:  # pylint: disable=broad-except
            report["failed"] += 1
            in_a_row += 1
            logger.error("Graph: %s could not be synced from SQLite: %s", key, e)
            if in_a_row >= MAX_FAILURES:
                break
        stop.wait(time.monotonic() - started)
    return report


def sync_graph(helper: Any, schema: Any, stop: Event) -> dict[str, dict[str, int]]:
    """Syncs every object type, then every relation type. Returns what changed, by type name."""
    sqlite, kuzu = helper.sqlite_adapter, helper.kuzu_adapter
    since = lost_since(kuzu.db_file)
    reports: dict[str, dict[str, int]] = {}

    # SQLite is read under the graph's write lock: a client writes SQLite first and then waits
    # for that lock, so its newer version always lands last.
    def write_node(name: str, key: UUID) -> None:
        with kuzu.write_lock:
            obj = sqlite.get_object_instance(name, key)
            if obj is not None:
                kuzu.upsert_object_instance(obj)

    def drop_node(name: str, key: UUID) -> None:
        with kuzu.write_lock:
            if sqlite.get_object_instance(name, key) is None:
                kuzu.delete_object_instance(name, key)

    def write_edge(rtd: Any, key: UUID) -> None:
        with kuzu.write_lock:
            rel = sqlite.get_relation_instance(rtd.name, key)
            # An edge needs both its nodes; the adapter answers a bare id when one is not there.
            if rel is not None and not isinstance(kuzu.upsert_relation_instance(rel, rtd), type(rel)):
                logger.debug("Graph: relation %s has an end that does not exist.", key)

    def drop_edge(name: str, key: UUID) -> None:
        with kuzu.write_lock:
            if sqlite.get_relation_instance(name, key) is None:
                kuzu.delete_relation_instance(name, key)

    for otd in schema.list_object_type_definitions():
        name = otd.name
        reports[name] = _sync_one_type(
            kuzu, f"(x:{name})", sqlite.get_object_dates(name), since,
            lambda key, name=name: write_node(name, key), lambda key, name=name: drop_node(name, key), stop,
        )
    for rtd in schema.list_relation_type_definitions():
        reports[rtd.name] = _sync_one_type(
            kuzu, f"()-[x:{rtd.name}]->()", sqlite.get_relation_dates(rtd.name), since,
            lambda key, rtd=rtd: write_edge(rtd, key), lambda key, name=rtd.name: drop_edge(name, key), stop,
        )
    if since is not None and not stop.is_set() and not any(r["failed"] for r in reports.values()):
        _note(kuzu.db_file).unlink(missing_ok=True)
    changed = {name: r for name, r in reports.items() if any(r.values())}
    if changed:
        logger.warning("Graph brought in step with SQLite: %s", changed)
    return changed
