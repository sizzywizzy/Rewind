import threading

import pytest
import zstandard

from rewind.canonical import digest
from rewind.store import SQLiteStore


def add(store, run, lane="main", request=b"req", response=b"resp", **kw):
    return store.append_step(run, lane, kind="llm", name="m",
                             request_hash=store.put_blob(request),
                             response_hash=store.put_blob(response), **kw)


def test_round_trip(store):
    run = store.create_run(tags={"case": "c17"})
    add(store, run.id, request=b"a")
    add(store, run.id, request=b"b", latency_ms=12.5, prompt_tokens=10, output_tokens=2)
    add(store, run.id, lane="critic", request=b"c")

    loaded = store.get_run(run.id)
    assert loaded.tags == {"case": "c17"} and loaded.status == "running"
    assert [s.seq for s in store.lane_steps(run.id)] == [0, 1]
    assert store.lanes(run.id) == ["main", "critic"]
    assert len(list(store.iter_steps(run.id))) == 3
    step = store.get_step(run.id, "main", 1)
    assert step.latency_ms == 12.5 and store.get_blob(step.request_hash) == b"b"


def test_blobs_are_deduplicated_and_compressed(store):
    data = b"You are a strict critic. " * 400
    first, second = store.put_blob(data), store.put_blob(data)
    assert first == second
    rows = store._conn().execute("SELECT sha, LENGTH(data) FROM blobs").fetchall()
    assert [r[0] for r in rows] == [first]
    assert rows[0][1] < len(data) / 10 and store.blob_bytes() == rows[0][1]
    assert store.get_blob(first) == data
    assert not (store.root / "blobs").exists()


def test_blob_files_from_older_stores_still_read(store):
    data = b"written before blobs moved into the database"
    sha = digest(data)
    path = store.root / "blobs" / sha[:2] / sha[2:]
    path.parent.mkdir(parents=True)
    path.write_bytes(zstandard.ZstdCompressor().compress(data))
    assert store.get_blob(sha) == data


def test_transaction_commits_blobs_and_step_together(store):
    run = store.create_run()
    with pytest.raises(RuntimeError):
        with store.transaction():
            sha = store.put_blob(b"half written")
            store.append_step(run.id, kind="llm", request_hash=sha, source="live")
            raise RuntimeError("crash before commit")
    assert store.lane_steps(run.id) == []
    assert store.blob_bytes() == 0
    with store.transaction():
        sha = store.put_blob(b"whole")
        store.append_step(run.id, kind="llm", request_hash=sha, source="live")
    assert [s.request_hash for s in store.lane_steps(run.id)] == [sha]
    assert store.get_blob(sha) == b"whole"


def test_fork_reads_parent_without_copying(store):
    parent = store.create_run()
    for i in range(5):
        add(store, parent.id, request=b"p%d" % i)
    fork = store.create_run(mode="fork", parent_run_id=parent.id)
    store.set_cursor(fork.id, "main", 3, live=True)
    add(store, fork.id, request=b"f3")
    add(store, fork.id, request=b"f4")

    own = store._conn().execute("SELECT COUNT(*) FROM steps WHERE run_id=?", (fork.id,)).fetchone()[0]
    assert own == 2
    steps = store.lane_steps(fork.id)
    assert [s.seq for s in steps] == [0, 1, 2, 3, 4]
    assert [s.source for s in steps] == ["replayed"] * 3 + ["live"] * 2
    assert [store.get_blob(s.request_hash) for s in steps] == [b"p0", b"p1", b"p2", b"f3", b"f4"]

    # fork of a fork
    child = store.create_run(mode="fork", parent_run_id=fork.id)
    store.set_cursor(child.id, "main", 4, live=True)
    add(store, child.id, request=b"g4")
    assert [store.get_blob(s.request_hash) for s in store.lane_steps(child.id)] == [b"p0", b"p1", b"p2", b"f3", b"g4"]


def test_resolve_by_prefix(store):
    store.create_run(id="run_aa11")
    store.create_run(id="run_aa22")
    store.create_run(id="run_bb33")
    assert store.resolve("run_bb").id == "run_bb33"
    assert store.resolve("run_aa11").id == "run_aa11"
    with pytest.raises(KeyError):
        store.resolve("run_aa")
    with pytest.raises(KeyError):
        store.resolve("nope")


def test_crashed_run_is_readable_and_collected(store_dir):
    writer = SQLiteStore(store_dir)
    run = writer.create_run()
    add(writer, run.id, request=b"a")
    add(writer, run.id, request=b"b")
    # no close, no status update: the process died here

    reader = SQLiteStore(store_dir)
    assert reader.get_run(run.id).status == "running"
    assert len(reader.lane_steps(run.id)) == 2
    assert reader.gc(older_than_s=3600) == 0
    assert reader.gc(older_than_s=-1) == 1
    assert reader.get_run(run.id).status == "error"
    reader.close()
    writer.close()


def test_finish_keeps_diverged(store):
    run = store.create_run()
    store.update_run(run.id, status="diverged")
    store.finish_run(run.id, "ok")
    assert store.get_run(run.id).status == "diverged"


def test_concurrent_writers_get_unique_seq(store):
    run = store.create_run()

    def work(n):
        for i in range(25):
            add(store, run.id, request=b"%d-%d" % (n, i))

    threads = [threading.Thread(target=work, args=(n,)) for n in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert [s.seq for s in store.lane_steps(run.id)] == list(range(100))
