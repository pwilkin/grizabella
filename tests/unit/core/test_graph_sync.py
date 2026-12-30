"""The graph is brought back in step with SQLite after a crash or a failed write."""

import os
import threading
import time
from pathlib import Path
from uuid import uuid4

import pytest

from grizabella.api.client import Grizabella
from grizabella.core.graph_sync import lost_since, note_lost_log
from grizabella.core.models import (
    ObjectInstance,
    ObjectTypeDefinition,
    PropertyDataType,
    PropertyDefinition,
    RelationInstance,
    RelationTypeDefinition,
)


@pytest.fixture
def background(monkeypatch):
    monkeypatch.setenv("GRIZABELLA_LANCEDB_MAINTENANCE_INTERVAL_S", "60")


def open_db(tmp_path: Path) -> Grizabella:
    gb = Grizabella(db_name_or_path=tmp_path / "db", create_if_not_exists=True)
    gb.connect()
    return gb


def settled(gb: Grizabella) -> None:
    thread = gb._db_manager._instance_manager._repair_thread
    thread.join(timeout=20)
    assert not thread.is_alive()


def note(gb: Grizabella, text: str, object_id=None):
    obj = ObjectInstance(id=object_id or uuid4(), object_type_name="Note", properties={"text": text})
    gb.upsert_object(obj)
    return obj.id


def link(gb: Grizabella, a, b):
    rel = RelationInstance(id=uuid4(), relation_type_name="FOLLOWS", source_object_instance_id=a, target_object_instance_id=b, properties={})
    gb.add_relation(rel)
    return rel.id


def kuzu(gb: Grizabella):
    return gb._db_manager._connection_helper.kuzu_adapter


def rows(gb: Grizabella, query: str) -> list:
    result, out = kuzu(gb).connection.execute(query), []
    while result.has_next():
        out.append(result.get_next())
    return sorted(out, key=str)


def texts(gb: Grizabella) -> list[str]:
    return [r[0] for r in rows(gb, "MATCH (n:Note) RETURN n.text")]


def seeded(tmp_path: Path):
    gb = open_db(tmp_path)
    gb.create_object_type(ObjectTypeDefinition(name="Note", properties=[PropertyDefinition(name="text", data_type=PropertyDataType.TEXT)]))
    gb.create_relation_type(RelationTypeDefinition(name="FOLLOWS", source_object_type_names=["Note"], target_object_type_names=["Note"], properties=[]))
    a, b = note(gb, "a"), note(gb, "b")
    link(gb, b, a)
    settled(gb)
    return gb, a, b


def test_writes_the_graph_missed_come_back_at_the_next_start(tmp_path, background):
    gb, a, b = seeded(tmp_path)
    adapter = kuzu(gb)
    kept, gone = adapter.upsert_object_instance, note(gb, "gone")
    adapter.upsert_object_instance = lambda _obj: (_ for _ in ()).throw(RuntimeError("graph down"))
    c = note(gb, "c")
    adapter.upsert_object_instance = kept
    link(gb, c, b)  # no node "c", so no edge either
    gb._db_manager._connection_helper.sqlite_adapter.delete_object_instance("Note", gone)
    assert texts(gb) == ["a", "b", "gone"]
    gb.close()

    gb = open_db(tmp_path)
    settled(gb)
    assert texts(gb) == ["a", "b", "c"]
    assert len(rows(gb, "MATCH ()-[r:FOLLOWS]->() RETURN r.id")) == 2
    gb.close()


def test_a_lost_log_brings_back_updates_too(tmp_path, background):
    gb, a, b = seeded(tmp_path)
    gb.close()
    graph = next((tmp_path / "db").glob("kuzu_data.db"))
    checkpointed = graph.read_bytes()
    gb = open_db(tmp_path)
    settled(gb)
    note(gb, "a, changed", a)
    gb.close()
    # The state after a crash whose log cannot be replayed: the last checkpoint and a broken log.
    graph.write_bytes(checkpointed)
    Path(f"{graph}.wal").write_bytes(b"\xff" * 4096)
    old = time.time() - 60
    os.utime(graph, (old, old))

    gb = open_db(tmp_path)
    settled(gb)
    assert texts(gb) == ["a, changed", "b"]
    assert lost_since(str(graph)) is None
    gb.close()


def test_the_earliest_loss_is_the_one_remembered(tmp_path):
    graph = str(tmp_path / "g.db")
    assert lost_since(graph) is None
    note_lost_log(graph, 2_000_000)
    note_lost_log(graph, 1_000_000)
    note_lost_log(graph, 3_000_000)
    assert lost_since(graph).timestamp() == 1_000_000 - 120


def test_clients_write_while_another_thread_does(tmp_path):
    gb, *_ = seeded_without_background(tmp_path)
    adapter = kuzu(gb)
    errors = []

    def write(prefix):
        try:
            for i in range(30):
                adapter.upsert_object_instance(ObjectInstance(id=uuid4(), object_type_name="Note", properties={"text": f"{prefix}{i}"}))
        except Exception as e:  # noqa: BLE001
            errors.append(e)

    threads = [threading.Thread(target=write, args=(p,)) for p in "xyz"]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    assert len(texts(gb)) == 91
    gb.close()


def seeded_without_background(tmp_path: Path):
    gb = open_db(tmp_path)
    gb._db_manager._instance_manager.stop_background_repair()
    gb.create_object_type(ObjectTypeDefinition(name="Note", properties=[PropertyDefinition(name="text", data_type=PropertyDataType.TEXT)]))
    return gb, note(gb, "a")
