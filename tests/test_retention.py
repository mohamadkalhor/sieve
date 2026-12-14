"""Review PR 3: retention inside sieve, memory in status, and the small fixes.

M3: the store only grew, and the only trimming was a script on the server
deleting from outside the app. Retention now lives here: history older than
the limit goes, the latest of each thing stays however old it is.
"""

from __future__ import annotations

import io
import sys
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from sieve import memory, runs, tokens
from sieve.config import Config, Paths, StoreConfig
from sieve.store import Store
from sieve.store import db as store_db

NOW = datetime.now(UTC)


def _ago(days: float) -> str:
    return (NOW - timedelta(days=days)).isoformat()


@pytest.fixture
def cfg(tmp_path: Path) -> Config:
    return Config(
        root=tmp_path,
        store=StoreConfig(path=str(tmp_path / "sieve.db")),
        paths=Paths(axes=str(tmp_path / "axes"), profiles=str(tmp_path / "profiles")),
    )


@pytest.fixture
def store(cfg: Config) -> Store:
    return Store(cfg.db_path)


def _observe(store: Store, model: str, days: float, value: float = 1.0) -> None:
    with store.tx() as db:
        db.execute(
            "INSERT INTO observations (model_id, modality, source, field, value, unit,"
            " observed_at, pulled_at) VALUES (?,?,?,?,?,?,?,?)",
            (model, "llm", "aa_llm", "intelligence", value, "index_0_100", _ago(days), _ago(days)),
        )


def _decide(store: Store, profile: str, days: float) -> None:
    with store.tx() as db:
        db.execute(
            "INSERT INTO decisions (id, at, profile, kind, actor, reason) VALUES (?,?,?,?,?,?)",
            (f"{profile}-{days}", _ago(days), profile, "hold", "schedule", "test"),
        )


def _rank(store: Store, profile: str, days: float) -> None:
    with store.tx() as db:
        db.execute(
            "INSERT INTO rankings (snapshot, profile, modality, at, json) VALUES (?,?,?,?,?)",
            (f"snap-{days}", profile, "llm", _ago(days), "{}"),
        )


def _count(store: Store, table: str, where: str = "1=1") -> int:
    return int(store.db.execute(f"SELECT COUNT(*) AS c FROM {table} WHERE {where}").fetchone()["c"])


def test_old_history_goes_and_the_latest_of_each_stays(store: Store) -> None:
    for days in (200, 120, 95, 30, 1):
        _observe(store, "a/fresh", days)
    for days in (400, 300):
        _observe(store, "a/forgotten", days)  # nobody re-measured it: its last score stays
    for days in (100, 50):
        _decide(store, "cheap_bulk", days)
    _decide(store, "old_seat", 200)
    for days in (20, 8, 3, 0):
        _rank(store, "cheap_bulk", days)
    _rank(store, "old_seat", 60)

    removed = store.prune(history_days=90, ranking_days=7)

    assert removed["observations"] == 3 + 1
    assert _count(store, "observations", "model_id='a/fresh'") == 2
    assert _count(store, "observations", "model_id='a/forgotten'") == 1
    assert removed["decisions"] == 1
    assert _count(store, "decisions", "profile='old_seat'") == 1
    assert removed["rankings"] == 2
    assert _count(store, "rankings", "profile='old_seat'") == 1


def test_a_dry_run_counts_and_removes_nothing(store: Store) -> None:
    for days in (200, 1):
        _observe(store, "a/b", days)
    assert store.prune(dry_run=True)["observations"] == 1
    assert _count(store, "observations") == 2


def test_a_large_store_is_trimmed_in_small_writes(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(store_db, "PRUNE_BATCH", 3)
    for days in range(100, 110):
        _observe(store, "a/b", days)
    _observe(store, "a/b", 1)
    assert store.prune()["observations"] == 10
    assert _count(store, "observations") == 1


def test_a_full_run_prunes_at_the_end(cfg: Config, store: Store) -> None:
    for days in (200, 1):
        _observe(store, "a/b", days)
    log = cfg.root / "old.log"
    log.write_text("old", encoding="utf-8")
    with store.tx() as db:
        db.execute(
            "INSERT INTO runs(id,step,requested_by,started,finished,ok,summary,log_path)"
            " VALUES('old','full','schedule',?,?,1,'ok',?)",
            (_ago(40), _ago(40), str(log)),
        )
    outcome = runs.prune(cfg, store)
    assert outcome.error is None
    assert "1 observations" in outcome.summary and "1 runs" in outcome.summary
    assert not log.exists()
    assert _count(store, "runs") == 0


def test_status_reports_memory_from_proc_and_the_units_cgroup(tmp_path: Path) -> None:
    """Review M4: the cap can only be set with care if the figure is visible."""
    status = tmp_path / "status"
    status.write_text("Name:\tpython\nVmHWM:\t  512000 kB\nVmRSS:\t  204800 kB\n")
    cgroup = tmp_path / "cgroup"
    cgroup.write_text("0::/system.slice/sieve.service\n")
    unit = tmp_path / "fs" / "system.slice" / "sieve.service"
    unit.mkdir(parents=True)
    (unit / "memory.current").write_text(str(300 * 1024 * 1024))
    (unit / "memory.peak").write_text(str(979 * 1024 * 1024))
    (unit / "memory.max").write_text(str(1024 * 1024 * 1024))
    got = memory.snapshot(status, cgroup, tmp_path / "fs")
    assert got == {"rss": 200, "peak": 500, "unit": 300, "unit_peak": 979, "limit": 1024}

    nothing = memory.snapshot(tmp_path / "no", tmp_path / "no", tmp_path / "no")
    assert set(nothing.values()) == {None}


def test_a_runs_prints_stay_out_of_other_threads(monkeypatch: pytest.MonkeyPatch) -> None:
    """Review L1: a run swapped stdout for the whole process."""
    real = io.StringIO()
    monkeypatch.setattr(sys, "stdout", real)
    log = io.StringIO()
    inside = threading.Event()
    done = threading.Event()

    def other_thread() -> None:
        inside.wait()
        print("from a request")
        done.set()

    worker = threading.Thread(target=other_thread)
    worker.start()
    with runs._run_output(log):
        print("from the run")
        inside.set()
        done.wait(5)
    worker.join()
    print("after")
    assert log.getvalue() == "from the run\n"
    assert real.getvalue() == "from a request\nafter\n"


def test_a_token_can_expire(store: Store) -> None:
    """Review L4: minted keys never expired."""
    made, secret = tokens.mint(store, "u1", "short", {"read"}, expires_in_days=1)
    assert made.expires_at is not None
    assert tokens.lookup(store, secret) is not None
    with store.tx() as db:
        db.execute("UPDATE tokens SET expires_at=? WHERE id=?", (_ago(1), made.id))
    assert tokens.lookup(store, secret) is None

    _, forever = tokens.mint(store, "u1", "long", {"read"})
    assert tokens.lookup(store, forever) is not None
    with pytest.raises(ValueError):
        tokens.mint(store, "u1", "bad", {"read"}, expires_in_days=0)


def test_last_used_is_written_at_most_once_a_minute(store: Store) -> None:
    """Review L4: every request with a key was a write."""
    made, secret = tokens.mint(store, "u1", "busy", {"read"})
    tokens.lookup(store, secret)
    first = store.db.execute("SELECT last_used_at FROM tokens WHERE id=?", (made.id,)).fetchone()
    tokens.lookup(store, secret)
    again = store.db.execute("SELECT last_used_at FROM tokens WHERE id=?", (made.id,)).fetchone()
    assert first["last_used_at"] is not None
    assert again["last_used_at"] == first["last_used_at"]
