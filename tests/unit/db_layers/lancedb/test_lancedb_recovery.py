"""A crash that leaves the newest files of a vector table empty or cut must not cost the table."""

import hashlib
import threading
import time
from pathlib import Path
from uuid import uuid4

import pytest

lancedb = pytest.importorskip("lancedb")

from grizabella.api.client import Grizabella  # noqa: E402
from grizabella.core.models import (  # noqa: E402
    EmbeddingDefinition,
    EmbeddingInstance,
    ObjectInstance,
    ObjectTypeDefinition,
    PropertyDataType,
    PropertyDefinition,
)
from grizabella.db_layers.lancedb.lancedb_adapter import LanceDBAdapter  # noqa: E402
from grizabella.db_layers.lancedb.recovery import _manifests  # noqa: E402

DIM = 16
ED = EmbeddingDefinition(
    name="note_search", object_type_name="Note", source_property_name="text",
    embedding_model="huggingface/test-model", dimensions=DIM,
)


class FakeModel:
    """A vector that depends on the text alone."""

    broken = False

    def compute_source_embeddings(self, texts):
        if FakeModel.broken:
            msg = "model down"
            raise RuntimeError(msg)
        return [[b / 255 for b in hashlib.md5(t.encode()).digest()] for t in texts]

    compute_query_embeddings = compute_source_embeddings


@pytest.fixture(autouse=True)
def fake_model(monkeypatch):
    FakeModel.broken = False
    monkeypatch.setattr(LanceDBAdapter, "_load_embedding_model", staticmethod(lambda _name, _device: FakeModel()))


def adapter_at(tmp_path: Path, **config) -> LanceDBAdapter:
    return LanceDBAdapter(db_uri=str(tmp_path / "lance"), config={"maintenance_interval_s": 0, "compact_after_writes": 0, **config})


def write(adapter, n=1):
    ids = []
    for _ in range(n):
        ids.append(uuid4())
        adapter.upsert_embedding_instance(EmbeddingInstance(
            object_instance_id=ids[-1], embedding_definition_name=ED.name, vector=[0.1 * len(ids)] * DIM), ED)
    return [str(i) for i in ids]


def newest(directory: Path) -> Path:
    return max(directory.iterdir(), key=lambda p: p.stat().st_mtime_ns)


def tear_like_a_crash(table: Path) -> None:
    """The last commit's three files, all empty, as found after a real one."""
    for path in (_manifests(table)[0], newest(table / "data"), newest(table / "_transactions")):
        path.write_bytes(b"")


@pytest.fixture
def table(tmp_path):
    adapter = adapter_at(tmp_path)
    adapter.create_embedding_table(ED)
    ids = write(adapter, 4)
    adapter.close()
    return tmp_path / "lance" / f"{ED.name}.lance", ids


def test_a_whole_table_is_left_alone(tmp_path, table):
    before = sorted(str(p) for p in (tmp_path / "lance").rglob("*"))
    adapter = adapter_at(tmp_path)
    assert adapter.embedded_object_ids(ED.name) == set(table[1])
    assert adapter.reembed_since(ED.name) is None
    adapter.close()
    assert sorted(str(p) for p in (tmp_path / "lance").rglob("*")) == before


def test_empty_newest_files_cost_only_the_last_commit(tmp_path, table):
    path, ids = table
    tear_like_a_crash(path)
    adapter = adapter_at(tmp_path)
    assert adapter.embedded_object_ids(ED.name) == set(ids[:3])
    assert adapter.reembed_since(ED.name) is not None
    assert len([p for p in path.glob("_torn-*/**/*") if p.is_file()]) == 3
    new = write(adapter, 2)
    adapter.optimize_table(ED.name, 0)
    assert adapter.embedded_object_ids(ED.name) == set(ids[:3] + new)
    adapter.close()


@pytest.mark.parametrize("keep", [0, 3, 40])
def test_a_cut_manifest_and_a_cut_data_file(tmp_path, table, keep):
    path, ids = table
    for find in (lambda: _manifests(path)[0], lambda: newest(path / "data")):
        victim = find()
        original = victim.read_bytes()
        victim.write_bytes(original[:keep] + b"\0" * keep)
        adapter = adapter_at(tmp_path)
        assert adapter.embedded_object_ids(ED.name) == set(ids[:3])
        ids[3:] = write(adapter)
        adapter.close()


def test_with_no_whole_version_the_files_are_kept_and_the_table_is_gone(tmp_path, table):
    path, _ = table
    for manifest in _manifests(path):
        manifest.write_bytes(b"")
    adapter = adapter_at(tmp_path)
    assert adapter.list_embedding_tables() == []
    assert len(list((tmp_path / "lance").glob(f"{ED.name}.torn-*/_versions"))) == 1
    adapter.close()


def test_a_failure_with_no_torn_file_changes_nothing(tmp_path, table):
    path, ids = table
    victim = newest(path / "data")
    victim.rename(tmp_path / "elsewhere")
    adapter = adapter_at(tmp_path)  # opens; only this table fails
    with pytest.raises(Exception):  # noqa: B017
        adapter.embedded_object_ids(ED.name)
    adapter.close()
    (tmp_path / "elsewhere").rename(victim)
    adapter = adapter_at(tmp_path)
    assert adapter.embedded_object_ids(ED.name) == set(ids)
    adapter.close()


def test_a_torn_index_is_dropped(tmp_path):
    adapter = adapter_at(tmp_path, index_min_rows=512)
    adapter.create_embedding_table(ED)
    adapter.upsert_embedding_instances_bulk([
        EmbeddingInstance(object_instance_id=uuid4(), embedding_definition_name=ED.name, vector=[(i * j % 97) / 97 for j in range(1, DIM + 1)])
        for i in range(600)
    ], ED)
    assert adapter.optimize_table(ED.name)["index_built"]
    adapter.close()
    for path in (tmp_path / "lance" / f"{ED.name}.lance" / "_indices").rglob("*"):
        if path.is_file():
            path.write_bytes(b"")
    adapter = adapter_at(tmp_path, index_min_rows=512)
    assert len(adapter.query_similar_embeddings(ED.name, [0.5] * DIM, limit=5)) == 5
    assert adapter.optimize_table(ED.name)["index_built"]
    adapter.close()


# --- the whole engine: SQLite fills in what the table lost ---


@pytest.fixture
def background(monkeypatch):
    monkeypatch.setenv("GRIZABELLA_LANCEDB_MAINTENANCE_INTERVAL_S", "3600")


def open_db(tmp_path) -> Grizabella:
    gb = Grizabella(db_name_or_path=tmp_path / "db", create_if_not_exists=True)
    gb.connect()
    return gb


def note(gb, text, object_id=None):
    obj = ObjectInstance(id=object_id or uuid4(), object_type_name="Note", properties={"text": text})
    gb.upsert_object(obj)
    return str(obj.id)


def vectors(gb):
    rows = gb._db_manager.lancedb_adapter.db.open_table(ED.name).to_arrow().to_pylist()
    return {r["object_instance_id"]: r["source_text_preview"] for r in rows}


def settled(gb, timeout=15):
    thread = gb._db_manager._instance_manager._repair_thread
    thread.join(timeout)
    assert not thread.is_alive()
    return vectors(gb)


def seeded(tmp_path):
    gb = open_db(tmp_path)
    gb.create_object_type(ObjectTypeDefinition(name="Note", properties=[
        PropertyDefinition(name="text", data_type=PropertyDataType.TEXT, is_nullable=True)]))
    gb.create_embedding_definition(ED)
    ids = [note(gb, t) for t in ("one", "two", "three")]
    note(gb, "  ")  # nothing to embed
    return gb, ids


def lance_dir(tmp_path) -> Path:
    return next((tmp_path / "db").rglob(f"{ED.name}.lance"))


def test_vectors_lost_in_a_crash_come_back(tmp_path, background):
    gb, ids = seeded(tmp_path)
    note(gb, "two, corrected", ids[1])
    gb.close()
    tear_like_a_crash(lance_dir(tmp_path))
    gb = open_db(tmp_path)
    assert settled(gb) == dict(zip(ids, ("one", "two, corrected", "three")))
    assert gb._db_manager.lancedb_adapter.reembed_since(ED.name) is None
    gb.close()


def test_a_table_with_no_whole_version_is_rebuilt(tmp_path, background):
    gb, ids = seeded(tmp_path)
    gb.close()
    for manifest in _manifests(lance_dir(tmp_path)):
        manifest.write_bytes(b"")
    gb = open_db(tmp_path)
    assert settled(gb) == dict(zip(ids, ("one", "two", "three")))
    gb.close()


def test_an_object_saved_while_the_model_failed_is_embedded_at_the_next_start(tmp_path, background):
    gb, ids = seeded(tmp_path)
    FakeModel.broken = True
    ids.append(note(gb, "four"))
    assert ids[3] not in vectors(gb)
    gb.close()
    gb = open_db(tmp_path)  # still broken: it gives up and keeps what it has
    assert set(settled(gb)) == set(ids[:3])
    gb.close()
    FakeModel.broken = False
    gb = open_db(tmp_path)
    assert settled(gb)[ids[3]] == "four"
    gb.close()


def test_an_interrupted_refill_is_owed_until_it_is_done(tmp_path, background, monkeypatch):
    gb, ids = seeded(tmp_path)
    note(gb, "two, corrected", ids[1])
    gb.close()
    tear_like_a_crash(lance_dir(tmp_path))
    FakeModel.broken = True
    gb = open_db(tmp_path)
    settled(gb)
    assert gb._db_manager.lancedb_adapter.reembed_since(ED.name) is not None
    gb.close()
    FakeModel.broken = False
    gb = open_db(tmp_path)
    assert settled(gb)[ids[1]] == "two, corrected"
    gb.close()


def test_closing_does_not_wait_for_the_whole_refill(tmp_path, background, monkeypatch):
    gb, _ = seeded(tmp_path)
    FakeModel.broken = True
    for i in range(20):
        note(gb, f"late {i}")
    gb.close()
    FakeModel.broken = False
    slow = FakeModel.compute_source_embeddings
    monkeypatch.setattr(FakeModel, "compute_source_embeddings", lambda self, t: (time.sleep(0.2), slow(self, t))[1])
    gb = open_db(tmp_path)
    started = time.monotonic()
    gb.close()
    assert time.monotonic() - started < 3


def test_two_threads_load_a_model_once_and_never_while_one_embeds(tmp_path, monkeypatch):
    adapter = adapter_at(tmp_path)
    busy, clashes, loads = [], [], []

    def exclusive(name):
        if busy:
            clashes.append((name, list(busy)))
        busy.append(name)
        time.sleep(0.02)
        busy.remove(name)

    def load(identifier, _device):
        loads.append(identifier)
        exclusive("load")
        return FakeModel()

    def embed(identifier):
        adapter.get_embedding_model(identifier)
        with adapter.embedding_lock:
            exclusive("embed")

    monkeypatch.setattr(LanceDBAdapter, "_load_embedding_model", staticmethod(load))
    threads = [threading.Thread(target=embed, args=(m,)) for m in ("a", "a", "b", "b", "c")]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert clashes == []
    assert sorted(loads) == ["a", "b", "c"]


def test_an_unreadable_note_means_everything_is_embedded_again(tmp_path, table):
    (tmp_path / "lance" / f"{ED.name}.reembed.json").write_text("{")
    adapter = adapter_at(tmp_path)
    assert adapter.reembed_since(ED.name).year == 1
    adapter.reembedded(ED.name)
    assert adapter.reembed_since(ED.name) is None
    adapter.close()
