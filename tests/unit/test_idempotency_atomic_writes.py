"""var/vm_dispatch/idempotency.json writes are atomic, use a unique temp file per write,
run under the store lock file, and resolve relative paths against the runtime root."""
from __future__ import annotations

import json
import multiprocessing as mp
import os
import pathlib

from orchestrator import vm_dispatch as v

ROOT = pathlib.Path(__file__).resolve().parents[2]


def _writer(args):
    path, worker, count = args
    for i in range(count):
        v._save_idempotency_record(pathlib.Path(path), f"W{worker}-{i}", {"status": "ok", "worker": worker})
    return True


def test_relative_state_path_resolves_against_runtime_root_not_cwd(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    resolved = v._resolve_state_file("var/vm_dispatch/idempotency.json")
    assert resolved.is_absolute()
    assert resolved == ROOT / "var/vm_dispatch/idempotency.json"
    assert v._resolve_state_file(tmp_path / "x.json") == tmp_path / "x.json"


def test_each_write_uses_a_unique_temp_file_and_leaves_none_behind(tmp_path, monkeypatch):
    store = tmp_path / "idempotency.json"
    seen = []
    real_replace = os.replace

    def spy(src, dst):
        seen.append(str(src))
        return real_replace(src, dst)

    monkeypatch.setattr(v.os, "replace", spy)
    for i in range(5):
        v._save_idempotency_record(store, f"K{i}", {"status": "ok"})
    assert len(seen) == 5 and len(set(seen)) == 5
    assert all(pathlib.Path(s).parent == tmp_path for s in seen)
    assert not list(tmp_path.glob("*.tmp"))
    assert (tmp_path / "idempotency.json.lock").exists()
    assert len(json.loads(store.read_text())) == 5


def test_concurrent_writers_lose_no_records_and_never_corrupt_the_store(tmp_path):
    store = tmp_path / "vm_dispatch" / "idempotency.json"
    workers, per_worker = 8, 25
    ctx = mp.get_context("fork")
    with ctx.Pool(workers) as pool:
        assert all(pool.map(_writer, [(str(store), w, per_worker) for w in range(workers)]))
    data = json.loads(store.read_text())
    assert len(data) == workers * per_worker
    assert not list(store.parent.glob("*.tmp"))


def test_reader_never_sees_partial_file_during_concurrent_writes(tmp_path):
    store = tmp_path / "idempotency.json"
    v._save_idempotency_record(store, "seed", {"status": "ok", "blob": "x" * 20000})
    ctx = mp.get_context("fork")
    with ctx.Pool(4) as pool:
        pending = pool.map_async(_writer, [(str(store), w, 15) for w in range(4)])
        reads = 0
        while not pending.ready():
            json.loads(store.read_text())
            reads += 1
        pending.get()
    assert reads > 0
    assert len(json.loads(store.read_text())) == 1 + 60
