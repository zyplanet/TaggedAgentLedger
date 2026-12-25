"""WAL / busy_timeout / cross-thread connection / concurrent writes / read-only."""

import os
import sqlite3
import subprocess
import sys
import textwrap
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


def test_pragmas_are_set(store):
    assert store.conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
    assert store.conn.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
    # connection must be usable from another thread (check_same_thread=False)
    errors: list[BaseException] = []

    def worker():
        try:
            store.add(kind="fact", tags=["t"], text="其他线程写入")
            assert store.count() >= 1
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    t = threading.Thread(target=worker)
    t.start()
    t.join()
    assert not errors, errors


def test_concurrent_threads_writing_and_reading(store):
    errors: list[BaseException] = []
    n_writers, per_writer = 6, 25

    def writer(idx: int):
        try:
            for j in range(per_writer):
                store.add(kind="fact", tags=["project:p"], text=f"并发写 线程{idx} 条目{j} 延迟")
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    def reader():
        try:
            for _ in range(40):
                store.search("并发写 延迟", limit=5)
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=writer, args=(i,)) for i in range(n_writers)]
    threads += [threading.Thread(target=reader) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors, errors
    assert store.count() == n_writers * per_writer
    # index sees everything written by every thread
    res = store.search("并发写 延迟", limit=200)
    assert len(res.evidence) == n_writers * per_writer


def test_second_store_instance_sees_other_process_writes(store, db_path, tmp_path):
    """Cross-process WAL: a writer subprocess, then this instance re-reads."""
    script = textwrap.dedent(
        f"""
        import sys
        sys.path.insert(0, {str(ROOT)!r})
        from core.store import LedgerStore
        s = LedgerStore()
        for j in range(25):
            s.add(kind="fact", tags=["project:p"], text=f"子进程写入 条目{{j}} 延迟 上限")
        s.close()
        print("ok")
        """
    )
    env = {**os.environ, "HERMES_MEMORY_DB": str(db_path)}
    out = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        env=env,
        timeout=180,
    )
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "ok"
    assert store.count() == 25
    assert store.search("子进程写入 延迟", limit=30).evidence


def test_concurrent_processes_writing_same_db(db_path):
    """Four processes appending to one WAL database; busy_timeout must absorb contention."""
    worker = textwrap.dedent(
        f"""
        import sys, os
        sys.path.insert(0, {str(ROOT)!r})
        from core.store import LedgerStore
        idx = int(os.environ["LEDGER_WORKER"])
        s = LedgerStore()
        for j in range(20):
            s.add(kind="fact", tags=["project:p"], text=f"多进程 写入 p{{idx}} 条目{{j}} 延迟")
        s.close()
        """
    )
    procs = []
    for i in range(4):
        env = {
            **os.environ,
            "HERMES_MEMORY_DB": str(db_path),
            "LEDGER_WORKER": str(i),
        }
        procs.append(
            subprocess.Popen(
                [sys.executable, "-c", worker],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
        )
    # parent reads while the children write
    from core.store import LedgerStore

    parent = LedgerStore(db_path, force_branch="bigram")
    try:
        for _ in range(30):
            parent.search("多进程 写入 延迟", limit=5)
    finally:
        parent.close()
    for p in procs:
        out, err = p.communicate(timeout=240)
        assert p.returncode == 0, err
    final = LedgerStore(db_path, force_branch="bigram")
    try:
        assert final.count() == 80
    finally:
        final.close()


def test_open_readonly_reads_and_refuses_writes(store, db_path):
    from core.store import open_readonly

    store.add(kind="fact", tags=["t"], text="只读连接用例")
    ro = open_readonly(db_path)
    try:
        assert ro.execute("SELECT COUNT(*) FROM memories").fetchone()[0] == 1
        with pytest.raises(sqlite3.OperationalError):
            ro.execute("DELETE FROM memories")
    finally:
        ro.close()


def test_batch_is_one_transaction_and_index_refreshes(store):
    with store.batch():
        for i in range(10):
            store.add(kind="fact", tags=["t"], text=f"批处理 条目 {i} 延迟")
    assert store.count() == 10
    assert store.search("批处理 延迟", limit=10).evidence
