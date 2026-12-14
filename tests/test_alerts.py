"""A source that stops, and a run that hangs, are said out loud.

The scores once went stale for weeks behind a status bar that said all was
well: one source answered 403 on every pull and the others carried on.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from sieve import alerts, runs
from sieve.api.app import create_app
from sieve.config import Config, Paths, StoreConfig
from sieve.contracts import PullResult, SourceConfig
from sieve.store import Store

REPO = Path(__file__).resolve().parents[1]
TOKENS = "ops:read,profiles:write,apply:s3cret;watcher:read:reader"


@pytest.fixture
def cfg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Config:
    monkeypatch.setenv("SIEVE_TOKENS", TOKENS)
    monkeypatch.delenv("SIEVE_STALE_DAYS", raising=False)
    monkeypatch.delenv("SIEVE_RUN_LIMIT_MINUTES", raising=False)
    profiles = tmp_path / "profiles"
    profiles.mkdir()
    return Config(
        root=tmp_path,
        store=StoreConfig(path=str(tmp_path / "sieve.db")),
        paths=Paths(axes=str(REPO / "data" / "axes"), profiles=str(profiles)),
        sources={"aa_llm": SourceConfig(name="aa_llm", modalities=["llm"])},
    )


@pytest.fixture
def store(cfg: Config) -> Store:
    return Store(cfg.db_path)


def _source(cfg: Config) -> str:
    enabled = cfg.enabled_sources()
    assert enabled, "the default config enables at least one source"
    return enabled[0].name


def _backdate(store: Store, source: str, days: float) -> None:
    then = (datetime.now(UTC) - timedelta(days=days)).isoformat()
    with store.tx() as db:
        db.execute("UPDATE source_pulls SET last_ok_at=? WHERE source=?", (then, source))


def test_a_good_pull_is_fresh_and_quiet(cfg: Config, store: Store) -> None:
    name = _source(cfg)
    store.record_pull(name, ok=True)
    entry = next(e for e in alerts.sources_block(cfg, store) if e["source"] == name)
    assert entry["stale"] is False and entry["failures_in_row"] == 0
    assert alerts.alerts(cfg, store) == []


def test_a_source_never_pulled_is_not_an_alarm(cfg: Config, store: Store) -> None:
    assert alerts.alerts(cfg, store) == []


def test_three_failures_in_a_row_alert_and_a_good_pull_clears_them(
    cfg: Config, store: Store
) -> None:
    name = _source(cfg)
    store.record_pull(name, ok=True)
    for _ in range(2):
        store.record_pull(name, ok=False, error="HTTP 403")
    assert alerts.alerts(cfg, store) == []

    store.record_pull(name, ok=False, error="HTTP 403")
    said = alerts.alerts(cfg, store)
    assert len(said) == 1 and name in said[0] and "3 failed pulls" in said[0]
    assert "HTTP 403" in said[0]

    store.record_pull(name, ok=True)
    assert alerts.alerts(cfg, store) == []


def test_a_source_quiet_for_days_is_stale(cfg: Config, store: Store) -> None:
    name = _source(cfg)
    store.record_pull(name, ok=True)
    _backdate(store, name, days=5)
    said = alerts.alerts(cfg, store)
    assert said == [f"{name}: scores last refreshed 5 days ago"]


def test_the_stale_limit_can_be_set(
    cfg: Config, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    name = _source(cfg)
    store.record_pull(name, ok=True)
    _backdate(store, name, days=5)
    monkeypatch.setenv("SIEVE_STALE_DAYS", "7")
    assert alerts.alerts(cfg, store) == []


def test_a_failed_pull_keeps_its_reason() -> None:
    bad = PullResult(source="x", ok=False, warnings=["first", "HTTP 403 from the API"])
    assert alerts.pull_error(bad) == "first; HTTP 403 from the API"
    assert alerts.pull_error(PullResult(source="x", ok=False)) == "could not be read"
    assert alerts.pull_error(PullResult(source="x")) is None


def _scheduled_run(store: Store, ok: bool, minutes_ago: int) -> None:
    at = datetime.now(UTC) - timedelta(minutes=minutes_ago)
    with store.tx() as db:
        db.execute(
            "INSERT INTO runs(id,step,requested_by,started,finished,ok,error)"
            " VALUES(?,?,?,?,?,?,?)",
            (
                f"r{minutes_ago}",
                "full",
                "schedule",
                at.isoformat(),
                at.isoformat(),
                1 if ok else 0,
                None if ok else "pull failed",
            ),
        )


def test_three_failed_scheduled_runs_alert(cfg: Config, store: Store) -> None:
    _scheduled_run(store, ok=True, minutes_ago=40)
    _scheduled_run(store, ok=False, minutes_ago=30)
    _scheduled_run(store, ok=False, minutes_ago=20)
    assert alerts.alerts(cfg, store) == []

    _scheduled_run(store, ok=False, minutes_ago=10)
    assert alerts.alerts(cfg, store) == ["the last 3 scheduled runs failed (pull failed)"]


def test_status_carries_sources_and_alerts(cfg: Config, store: Store) -> None:
    name = _source(cfg)
    for _ in range(3):
        store.record_pull(name, ok=False, error="HTTP 403")
    client = TestClient(create_app(cfg))
    body = client.get("/v1/status", headers={"Authorization": "Bearer s3cret"}).json()
    assert any(e["source"] == name and e["stale"] for e in body["sources"])
    assert any(name in line for line in body["alerts"])


# --------------------------------------------------------------------------- #
# the watchdog
# --------------------------------------------------------------------------- #


def test_a_run_past_the_limit_is_closed_and_frees_the_slot(cfg: Config, store: Store) -> None:
    runner = runs.Runner(cfg, store, config_path="sieve.toml")
    hung = runner._open("full", "schedule", None)
    later = datetime.now(UTC) + timedelta(minutes=31)

    assert runs.expire_overdue(store, at=later) == 1
    assert runs.running_run(store) is None
    closed = runs.run_by_id(store, hung.id)
    assert closed is not None and closed.ok is False
    assert (closed.error or "").startswith("timed out")

    # The thread finishing late does not turn the verdict back into a success.
    runner._finish(hung, runs.Outcome("full done"))
    again = runs.run_by_id(store, hung.id)
    assert again is not None and again.ok is False


def test_a_run_inside_the_limit_is_left_alone(cfg: Config, store: Store) -> None:
    runner = runs.Runner(cfg, store, config_path="sieve.toml")
    runner._open("full", "schedule", None)
    assert runs.expire_overdue(store, at=datetime.now(UTC) + timedelta(minutes=10)) == 0
    assert runs.running_run(store) is not None


def test_the_scheduler_tick_runs_the_watchdog(cfg: Config, store: Store) -> None:
    runner = runs.Runner(cfg, store, config_path="sieve.toml")
    runner._open("full", "manual", None)
    scheduler = runs.Scheduler(runner)
    scheduler.tick(datetime.now(UTC) + timedelta(hours=1))
    assert runs.running_run(store) is None
