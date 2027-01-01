"""Issue #8: prewarm request set converges with LRU scope eviction (contract §4).

Invariants:
  I1  steady state: warm_scope_keys ⊆ scope_cache and len <= MAX_SCOPE_CACHE
  I2  LRU eviction (_publish_scope_state cap loop) also drops the key from the
      request set at the same moment the new state is published; invalidation
      (_drop_scope/_clear_scopes/full rebuild) does NOT (prewarm rebuilds)
  I3  a stable request set <= cap converges: worker `missing` reaches [] and
      exits (no 8-attempt retry loop)
  I4  every reader iterates a locked snapshot (warm_scope_keys_snapshot);
      no bare-set iteration under concurrent update
"""

from __future__ import annotations

import threading
import time

from core import _backend
from core.index_registry import Entry
from core.store import LedgerStore


def _seed(db, scopes, per_scope=8):
    st = LedgerStore(db, force_branch="bigram")
    try:
        with st.batch():
            n = 0
            for scope in scopes:
                for i in range(per_scope):
                    st.add(
                        kind="fact",
                        tags=[scope],
                        text=f"部署 脚本 日志 条目 {n} {scope.replace(':', ' ')} warmkey",
                    )
                    n += 1
    finally:
        st.close()


def _spy_builds(monkeypatch):
    calls: list[int] = []
    orig = LedgerStore._build_scope_index

    def spy(self, members, tokens_map):
        calls.append(len(members))
        return orig(self, members, tokens_map)

    monkeypatch.setattr(LedgerStore, "_build_scope_index", spy)
    return calls


def _scope_key(st, tag):
    return st._scope_key([tag], None)


def test_cap2_sequential_three_scopes_and_request_set_sync(tmp_path, monkeypatch):
    db = tmp_path / "s1.db"
    _seed(db, ["session:s0", "session:s1", "session:s2"])
    calls = _spy_builds(monkeypatch)
    monkeypatch.setattr(LedgerStore, "MAX_SCOPE_CACHE", 2)
    st = LedgerStore(db, force_branch="bigram")
    try:
        st.prepare(warm_wait_ms=4000)
        assert st.wait_warm(10)
        before = len(calls)
        for i in range(3):
            out = st.prepare(warm_wait_ms=4000, scopes=[([f"session:s{i}"], None)], detail=True)
            assert out.ready_scopes >= {_scope_key(st, f"session:s{i}")}
            assert st.wait_warm(10)
        keys = st._warm_scope_keys
        assert isinstance(keys, frozenset)
        assert len(keys) <= 2
        assert _scope_key(st, "session:s0") not in keys  # evicted out of the request set
        assert set(keys) <= set(st._scope_cache)
        assert len(calls) - before == 3
        assert st._warming is False
    finally:
        st.close()


def test_rerequest_evicted_scope_builds_exactly_once(tmp_path, monkeypatch):
    db = tmp_path / "s2.db"
    _seed(db, ["session:s0", "session:s1", "session:s2"])
    calls = _spy_builds(monkeypatch)
    monkeypatch.setattr(LedgerStore, "MAX_SCOPE_CACHE", 2)
    st = LedgerStore(db, force_branch="bigram")
    try:
        st.prepare(warm_wait_ms=4000)
        st.wait_warm(10)
        for i in range(3):
            st.prepare(warm_wait_ms=4000, scopes=[([f"session:s{i}"], None)], detail=True)
            st.wait_warm(10)
        before = len(calls)
        out = st.prepare(warm_wait_ms=4000, scopes=[(["session:s0"], None)], detail=True)
        assert st.wait_warm(10)
        assert len(calls) - before == 1
        assert len(st._warm_scope_keys) <= 2
        assert out.ready_scopes >= {_scope_key(st, "session:s0")}
    finally:
        st.close()


def test_one_prepare_four_scopes_over_cap_no_eviction_storm(tmp_path, monkeypatch):
    db = tmp_path / "s3.db"
    _seed(db, [f"session:s{i}" for i in range(4)])
    calls = _spy_builds(monkeypatch)
    monkeypatch.setattr(LedgerStore, "MAX_SCOPE_CACHE", 2)
    st = LedgerStore(db, force_branch="bigram")
    try:
        st.prepare(warm_wait_ms=4000)
        assert st.wait_warm(10)
        before = len(calls)
        t0 = time.perf_counter()
        out = st.prepare(
            warm_wait_ms=4000,
            scopes=[([f"session:s{i}"], None) for i in range(4)],
            detail=True,
        )
        elapsed = time.perf_counter() - t0
        assert st.wait_warm(10)
        assert len(calls) - before == 4  # one build per scope, no storm
        assert len(st._warm_scope_keys) <= 2
        assert elapsed < 2.0  # converged, did not spin to the deadline
        assert out.global_ready is True
    finally:
        st.close()


def test_invalidation_keeps_request_set_and_prewarm_rebuilds(tmp_path, monkeypatch):
    db = tmp_path / "s4.db"
    _seed(db, ["session:s0", "session:s1"])
    calls = _spy_builds(monkeypatch)
    st = LedgerStore(db, force_branch="bigram")
    try:
        st.prepare(warm_wait_ms=4000, scopes=[(["session:s0"], None), (["session:s1"], None)])
        assert st.wait_warm(10)
        keys_before = set(st._warm_scope_keys)
        st._clear_scopes()
        assert set(st._warm_scope_keys) == keys_before
        st._drop_scope(_scope_key(st, "session:s0"))
        assert set(st._warm_scope_keys) == keys_before
        before = len(calls)
        st.start_prewarm(scopes=[(["session:s0"], None)])
        assert st.wait_warm(10)
        assert len(calls) - before >= 1
        assert _scope_key(st, "session:s0") in st._scope_cache
        assert set(st._warm_scope_keys) <= set(st._scope_cache)
    finally:
        st.close()


def test_concurrent_requests_never_raise_and_worker_converges(tmp_path):
    db = tmp_path / "s5.db"
    _seed(db, [f"session:s{i}" for i in range(6)])
    st = LedgerStore(db, force_branch="bigram")
    errors: list[str] = []
    try:
        st.prepare(warm_wait_ms=4000)
        assert st.wait_warm(10)
        for i in range(3):
            st.prepare(warm_wait_ms=4000, scopes=[([f"session:s{i}"], None)])
        stop = threading.Event()

        def requester():
            i = 0
            while not stop.is_set():
                tag = f"session:s{i % 6}"
                try:
                    st.start_prewarm(scopes=[([tag], None)])
                except Exception as exc:  # noqa: BLE001
                    errors.append(f"{type(exc).__name__}: {exc}")
                i += 1
                time.sleep(0.002)

        t = threading.Thread(target=requester, daemon=True)
        t.start()
        t_end = time.time() + 1.0
        while time.time() < t_end:
            try:
                st.wait_warm(0.05)
                snapshot = st._entry.warm_scope_keys_snapshot()
                assert isinstance(snapshot, frozenset)
                _ = [k for k in snapshot]
            except Exception as exc:  # noqa: BLE001
                errors.append(f"wait: {type(exc).__name__}: {exc}")
        stop.set()
        t.join(timeout=5)
        assert not errors, errors[:3]
        assert st.wait_warm(5.0) is True
        assert st._warming is False
        assert len(st._warm_scope_keys) <= st.MAX_SCOPE_CACHE
        assert set(st._warm_scope_keys) <= set(st._scope_cache)
    finally:
        st.close()


def test_b1_empty_scopes_over_cap_ready_without_build(tmp_path, monkeypatch):
    db = tmp_path / "s6.db"
    st0 = LedgerStore(db, force_branch="bigram")
    try:
        with st0.batch():
            for i in range(4):
                st0.add(kind="fact", tags=["project:p1"], text=f"全局 行 部署 脚本 {i}")
    finally:
        st0.close()
    monkeypatch.setattr(LedgerStore, "MAX_SCOPE_CACHE", 2)
    calls = _spy_builds(monkeypatch)
    st = LedgerStore(db, force_branch="bigram")
    try:
        st.prepare(warm_wait_ms=4000)
        assert st.wait_warm(10)
        before = len(calls)
        out = st.prepare(
            warm_wait_ms=4000,
            scopes=[([f"session:nope{i}"], None) for i in range(3)],
            detail=True,
        )
        st.wait_warm(10)
        assert len(calls) - before == 0  # zero-member scopes never build
        assert set(out.requested) <= set(out.ready_scopes)
        assert len(st._warm_scope_keys) <= 2
    finally:
        st.close()


def test_entry_helpers_and_lock_contract():
    entry = Entry(("db", "bigram"))
    assert isinstance(entry.warm_keys_lock, type(threading.Lock()))
    k1, k2 = (("session:a",), None), (("session:b",), None)
    entry.add_warm_scope_keys([k1])
    entry.add_warm_scope_keys([k2, (("session:c",), None)])
    assert entry.warm_scope_keys_snapshot() == frozenset({k1, k2, (("session:c",), None)})
    entry.discard_warm_scope_keys([k1])
    snap = entry.warm_scope_keys_snapshot()
    assert isinstance(snap, frozenset) and k1 not in snap and k2 in snap
    # the snapshot is a copy: mutating the internal set is not visible
    entry.discard_warm_scope_keys(k2)
    assert k2 in snap
