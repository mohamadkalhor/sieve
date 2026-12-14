"""The loop as three named steps, each one callable alone and each one recorded.

`sieve run` used to be a single indivisible verb that only a systemd timer
called. That made three ordinary questions unanswerable: which part of the loop
is slow, which part failed, and how do I re-run only that part. So the loop is
named:

- **pull_sources** -- fetch the benchmark sources into the store.
- **harvest_connectors** -- ask every connector what it serves, refresh the
  inventory rows, and re-extract the id prefixes that carry cost multipliers.
- **ship_profiles** -- rank every profile against the current inventory, decide
  the lists, apply the combos of profiles with auto-apply on, write decisions.
- **full** -- harvest, then pull, then ship. Harvest first, because ranking
  against an inventory that was listed eight hours ago is how a model that the
  gateway dropped stays at the top of a list.

Every step writes a `runs` row: who asked, when it started and finished,
whether it worked, one line of summary, and the path to its log. One run at a
time, process-wide *and* box-wide: the in-flight row is the lock, so a run
started from the shell and a run started from the web page cannot overlap.

The cadence lives in the `schedules` table -- one row per step -- and a thread
inside the service fires due steps through exactly the code path `Run now`
uses. Nothing reads `[schedule]` out of `sieve.toml` any more.
"""

from __future__ import annotations

import argparse
import os
import sys
import threading
import traceback
import uuid
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal, TextIO
from zoneinfo import ZoneInfo

from sieve.config import DEFAULT_CONFIG, Config
from sieve.store import Store

#: The three steps a person can ask for, and the composite.
SINGLE_STEPS: tuple[str, ...] = ("pull_sources", "harvest_connectors", "ship_profiles")
STEPS: tuple[str, ...] = (*SINGLE_STEPS, "full")

#: What `full` means, in order. Harvest before pull so that a model the gateway
#: stopped serving is out of the inventory before anything is ranked against it.
FULL_ORDER: tuple[str, ...] = ("harvest_connectors", "pull_sources", "ship_profiles")

MODES: tuple[str, ...] = ("off", "hourly", "daily")

Mode = Literal["off", "hourly", "daily"]

#: The timer this replaced fired at 04:30 in the box's own timezone.
SEED_DAILY_AT = "04:30"
FALLBACK_TZ = "Europe/Amsterdam"

_LOG_TAIL = 400_000


# --------------------------------------------------------------------------- #
# time
# --------------------------------------------------------------------------- #


def local_timezone() -> str:
    """The timezone the box keeps, so a schedule reads as the wall clock does.

    A systemd `OnCalendar` is local time, so a replacement that silently used
    UTC would move the 04:30 run by several hours the first night.
    """
    named = os.environ.get("SIEVE_TZ", "").strip()
    candidates = [named] if named else []
    link = Path("/etc/localtime")
    try:
        if link.is_symlink():
            target = os.readlink(link)
            if "zoneinfo/" in target:
                candidates.append(target.split("zoneinfo/", 1)[1])
    except OSError:
        pass
    try:
        text = Path("/etc/timezone").read_text(encoding="utf-8").strip()
        if text:
            candidates.append(text)
    except OSError:
        pass
    for candidate in candidates:
        try:
            ZoneInfo(candidate)
        except Exception:  # an unknown or unreadable zone is not a zone
            continue
        return candidate
    return FALLBACK_TZ


def _zone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except Exception:
        return ZoneInfo(FALLBACK_TZ)


def _hhmm(at_time: str) -> tuple[int, int]:
    try:
        hour, _, minute = at_time.partition(":")
        return max(0, min(23, int(hour))), max(0, min(59, int(minute)))
    except ValueError:
        return 4, 30


def now() -> datetime:
    return datetime.now(UTC)


def _iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat()


def _dt(raw: str | None) -> datetime | None:
    if not raw:
        return None
    parsed = datetime.fromisoformat(raw)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


# --------------------------------------------------------------------------- #
# schedules
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Schedule:
    step: str
    mode: str
    at_minute: int
    at_time: str
    timezone: str
    last_fired: datetime | None

    def json(self, at: datetime | None = None) -> dict[str, Any]:
        upcoming = next_fire(self, at)
        return {
            "step": self.step,
            "mode": self.mode,
            "at_minute": self.at_minute,
            "at_time": self.at_time,
            "timezone": self.timezone,
            "last_fired": _iso(self.last_fired) if self.last_fired else None,
            "next_fire": _iso(upcoming) if upcoming else None,
        }


def _schedule(row: Any) -> Schedule:
    return Schedule(
        step=row["step"],
        mode=row["mode"],
        at_minute=int(row["at_minute"]),
        at_time=row["at_time"],
        timezone=row["timezone"],
        last_fired=_dt(row["last_fired"]),
    )


def ensure_schedules(store: Store) -> None:
    """Seed the four rows if they are not there: `full` daily at 04:30 local --
    what the retired timer did -- and the three single steps off."""
    zone = local_timezone()
    with store.tx() as db:
        for step in STEPS:
            db.execute(
                "INSERT OR IGNORE INTO schedules(step,mode,at_minute,at_time,timezone,last_fired)"
                " VALUES(?,?,?,?,?,NULL)",
                (
                    step,
                    "daily" if step == "full" else "off",
                    0,
                    SEED_DAILY_AT,
                    zone,
                ),
            )


def schedules(store: Store, *, ensure: bool = False) -> list[Schedule]:
    """The four rows, read.

    Reading used to seed first, which made `GET /v1/status` -- polled by the
    status box every three seconds on two pages -- a write. `INSERT OR IGNORE`
    that ignores every row still takes the write lock, so the poll collided
    with whatever else was writing and came back as a bare 500 saying "database
    is locked"; the scheduler hit the same wall from the other side. The rows
    are seeded where a write belongs: at startup (`Runner.__init__`), on the
    scheduler tick, and before a schedule is changed -- and, once, for a
    database that does not have them yet.
    """
    rows = [_schedule(r) for r in store.db.execute("SELECT * FROM schedules")]
    # A store that has never been started has no rows to read, and a reader
    # asking first is not a reason to answer nothing. That seeds once, on a
    # fresh database; a box that has run before never writes from here again.
    if ensure or len(rows) < len(STEPS):
        ensure_schedules(store)
        rows = [_schedule(r) for r in store.db.execute("SELECT * FROM schedules")]
    # The composite first: it is the row the status box leads with.
    order = {step: index for index, step in enumerate(("full", *SINGLE_STEPS))}
    return sorted(rows, key=lambda s: order.get(s.step, 99))


def schedule_for(store: Store, step: str) -> Schedule | None:
    for row in schedules(store):
        if row.step == step:
            return row
    return None


def put_schedule(
    store: Store,
    step: str,
    *,
    mode: str,
    at_minute: int | None = None,
    at_time: str | None = None,
) -> Schedule:
    """Change one step's cadence. Raises `ValueError` on anything unusable."""
    if step not in STEPS:
        raise ValueError(f"no such step {step!r}; have {', '.join(STEPS)}")
    if mode not in MODES:
        raise ValueError(f"mode must be one of {', '.join(MODES)}, not {mode!r}")
    if at_minute is not None and not 0 <= at_minute <= 59:
        raise ValueError("at_minute must be between 0 and 59")
    if at_time is not None:
        hour, minute = _hhmm(at_time)
        if f"{hour:02d}:{minute:02d}" != at_time.strip():
            raise ValueError("at_time must be HH:MM in 24-hour clock")
    ensure_schedules(store)
    current = schedule_for(store, step)
    assert current is not None  # ensure_schedules made it
    with store.tx() as db:
        db.execute(
            "UPDATE schedules SET mode=?, at_minute=?, at_time=? WHERE step=?",
            (
                mode,
                current.at_minute if at_minute is None else at_minute,
                current.at_time if at_time is None else at_time.strip(),
                step,
            ),
        )
    changed = schedule_for(store, step)
    assert changed is not None
    return changed


def mark_fired(store: Store, step: str, at: datetime) -> None:
    with store.tx() as db:
        db.execute("UPDATE schedules SET last_fired=? WHERE step=?", (_iso(at), step))


def next_fire(schedule: Schedule, at: datetime | None = None) -> datetime | None:
    """The next moment this schedule is due, in UTC, or None when it is off."""
    if schedule.mode not in ("hourly", "daily"):
        return None
    moment = (at or now()).astimezone(_zone(schedule.timezone))
    if schedule.mode == "hourly":
        minute = max(0, min(59, schedule.at_minute))
        candidate = moment.replace(minute=minute, second=0, microsecond=0)
        if candidate <= moment:
            candidate = candidate + timedelta(hours=1)
    else:
        hour, minute = _hhmm(schedule.at_time)
        candidate = moment.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if candidate <= moment:
            candidate = candidate + timedelta(days=1)
    return candidate.astimezone(UTC)


def previous_fire(schedule: Schedule, at: datetime | None = None) -> datetime | None:
    """The most recent moment this schedule was due, in UTC, or None when off."""
    if schedule.mode not in ("hourly", "daily"):
        return None
    moment = (at or now()).astimezone(_zone(schedule.timezone))
    if schedule.mode == "hourly":
        minute = max(0, min(59, schedule.at_minute))
        candidate = moment.replace(minute=minute, second=0, microsecond=0)
        if candidate > moment:
            candidate = candidate - timedelta(hours=1)
    else:
        hour, minute = _hhmm(schedule.at_time)
        candidate = moment.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if candidate > moment:
            candidate = candidate - timedelta(days=1)
    return candidate.astimezone(UTC)


# --------------------------------------------------------------------------- #
# runs
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Run:
    id: str
    step: str
    requested_by: str
    started: datetime
    finished: datetime | None = None
    ok: bool | None = None
    summary: str | None = None
    error: str | None = None
    log_path: str | None = None

    @property
    def running(self) -> bool:
        return self.finished is None

    def json(self, at: datetime | None = None) -> dict[str, Any]:
        end = self.finished or (at or now())
        return {
            "id": self.id,
            "step": self.step,
            "requested_by": self.requested_by,
            "started": _iso(self.started),
            "finished": _iso(self.finished) if self.finished else None,
            "running": self.running,
            "ok": self.ok,
            "summary": self.summary,
            "error": self.error,
            "seconds": round((end - self.started).total_seconds(), 1),
            "has_log": bool(self.log_path),
        }


def _run(row: Any) -> Run:
    started = _dt(row["started"])
    assert started is not None
    return Run(
        id=row["id"],
        step=row["step"],
        requested_by=row["requested_by"],
        started=started,
        finished=_dt(row["finished"]),
        ok=None if row["ok"] is None else bool(row["ok"]),
        summary=row["summary"],
        error=row["error"],
        log_path=row["log_path"],
    )


def recent(store: Store, limit: int = 20, step: str | None = None) -> list[Run]:
    sql = "SELECT * FROM runs"
    params: list[Any] = []
    if step:
        sql += " WHERE step = ?"
        params.append(step)
    sql += " ORDER BY started DESC LIMIT ?"
    params.append(max(1, min(limit, 200)))
    return [_run(r) for r in store.db.execute(sql, params)]


def run_by_id(store: Store, run_id: str) -> Run | None:
    row = store.db.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
    return _run(row) if row else None


def running_run(store: Store) -> Run | None:
    row = store.db.execute(
        "SELECT * FROM runs WHERE finished IS NULL ORDER BY started DESC LIMIT 1"
    ).fetchone()
    return _run(row) if row else None


def last_finished(store: Store, step: str | None = None) -> Run | None:
    sql = "SELECT * FROM runs WHERE finished IS NOT NULL"
    params: list[Any] = []
    if step:
        sql += " AND step = ?"
        params.append(step)
    sql += " ORDER BY finished DESC LIMIT 1"
    row = store.db.execute(sql, params).fetchone()
    return _run(row) if row else None


def reap(store: Store) -> int:
    """Close out rows left in flight by a restart.

    Without this one killed run makes the status box say "running" for ever and
    the 409 guard refuses every later run.
    """
    with store.tx() as db:
        cursor = db.execute(
            "UPDATE runs SET finished=?, ok=0, error=? WHERE finished IS NULL",
            (_iso(now()), "interrupted: the service restarted while this run was in flight"),
        )
    return int(cursor.rowcount or 0)


DEFAULT_RUN_LIMIT_MINUTES = 30.0


def run_limit() -> timedelta:
    """How long a run may go before the scheduler calls it hung.

    A full run takes about six minutes. One that hangs on a source that never
    answers used to hold the one run slot until the service restarted, and
    every scheduled run after it was skipped as "something is running".
    """
    raw = os.environ.get("SIEVE_RUN_LIMIT_MINUTES", "")
    try:
        minutes = float(raw) if raw else DEFAULT_RUN_LIMIT_MINUTES
    except ValueError:
        minutes = DEFAULT_RUN_LIMIT_MINUTES
    return timedelta(minutes=max(minutes, 1.0))


def expire_overdue(store: Store, at: datetime | None = None) -> int:
    """Close out runs that have gone past the limit, so the slot frees up.

    The thread itself cannot be stopped from here; it is left to finish or
    hang, and whatever it reports later does not overwrite this verdict.
    """
    moment = at or now()
    limit = run_limit()
    cutoff = _iso(moment - limit)
    minutes = int(limit.total_seconds() // 60)
    with store.tx() as db:
        cursor = db.execute(
            "UPDATE runs SET finished=?, ok=0, error=? WHERE finished IS NULL AND started < ?",
            (_iso(moment), f"timed out: still going after {minutes} minutes", cutoff),
        )
    return int(cursor.rowcount or 0)


class RunBusyError(RuntimeError):
    """A run was asked for while another is in flight."""

    def __init__(self, run_id: str) -> None:
        super().__init__(f"a run is already going: {run_id}")
        self.run_id = run_id


@dataclass(frozen=True)
class Outcome:
    summary: str
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.error is None


# --------------------------------------------------------------------------- #
# the steps themselves
# --------------------------------------------------------------------------- #


def _count(store: Store, table: str) -> int:
    row = store.db.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()
    return int(row["n"]) if row else 0


def _people(store: Store) -> list[tuple[str, str | None]]:
    """Everyone this run works for, as (name to log, owner id).

    A box where nobody has signed in yet still has exactly one seat: the rows
    the migration left unowned, which is every box running on `SIEVE_TOKENS`
    alone. Once people exist, the run visits each of them in turn, so one
    person's profiles are never ranked against another person's routers.
    """
    from sieve import owners

    return [(u.slug, u.id) for u in owners.users(store)] or [("everyone", None)]


def _pull_sources(cfg: Config, store: Store, config_path: str) -> Outcome:
    """Every enabled source, into the store. Inventories are a different step."""
    from sieve import cli

    names = [s.name for s in cfg.enabled_sources() if s.name not in cfg.inventories]
    if not names:
        return Outcome("no source is enabled")
    before_obs, before_prices = _count(store, "observations"), _count(store, "prices")
    code = cli.cmd_pull(argparse.Namespace(config=config_path, source=names))
    added = _count(store, "observations") - before_obs
    priced = _count(store, "prices") - before_prices
    summary = f"{len(names)} sources pulled, {added} rows pulled, {priced} prices"
    if code:
        # The same sentence the loop has always printed, and it means the same
        # thing: yesterday's observations are still here, and a ranking from
        # them beats no ranking at all. The run is still marked failed.
        print(f"run: {code} source(s) failed; carrying on with what is stored")
        return Outcome(summary, "at least one source could not be read; see the log")
    return Outcome(summary)


def _harvest_connectors(cfg: Config, store: Store, config_path: str) -> Outcome:
    """Ask every connector what it serves, then re-extract the cost prefixes."""
    from sieve import cli
    from sieve.http import client as http_client
    from sieve.profiles import control as profile_control

    failures = cli._refresh_inventories(cfg, store, http_client(), None)
    # A gateway is listed once however many people are on this box -- reading a
    # router is not per-person work. What is per-person is the price: a prefix
    # somebody's own gateway started serving has to get a multiplier row of
    # *theirs*, or its models are priced as though the negotiated rate were 1.0.
    people = _people(store)
    prefixes = 0
    for label, owner_id in people:
        profile_control.sync_prefixes(store, owner_id)
        mine = len(profile_control.multipliers(store, owner_id))
        prefixes += mine
        print(f"{label}: {len(store.connectors(owner_id))} connectors, {mine} cost prefixes")
    rows = store.reachable()
    matched = sum(1 for r in rows if r.model_id)
    summary = (
        f"{len(people)} users, {len(store.connectors())} connectors, "
        f"{len(rows)} models found ({matched} matched), {prefixes} cost prefixes"
    )
    if failures:
        return Outcome(summary, f"{failures} connector(s) could not be listed; see the log")
    return Outcome(summary)


def _ship_profiles(cfg: Config, store: Store, actor: str) -> Outcome:
    """Rank, decide, and ship every person's combos onto their own routers.

    A source being down does not stop it, every profile writes a decision row
    -- a hold included -- so "ran and changed nothing" is distinct from "did
    not run", and the lists that changed are shipped. There is no opt-in any
    more: a seat exists to be routed to, and one that ranked a new list and
    kept it to itself was a seat nobody could trust.
    """
    from sieve.engine import apply_targets
    from sieve.engine import run as engine_run
    from sieve.profiles.load import load_profiles

    people = _people(store)
    ranked = decided = shipped = failures = 0
    for label, owner_id in people:
        profiles = list(load_profiles(cfg.profiles_dir, store, owner_id))
        if not profiles:
            print(f"{label}: no profiles")
            continue
        result = engine_run(
            cfg, profiles=profiles, dry_run=False, actor=actor, store=store, owner_id=owner_id
        )
        ranked += len(result.rankings)
        decided += len(result.decisions)
        for decision in result.decisions:
            print(f"{label}: {decision.profile}: {decision.reason}  [{decision.actor}]")
        for warning in result.warnings:
            print(f"{label}: warning: {warning}")

        changed = {d.profile for d in result.decisions if d.kind == "switch"}
        shipping = [c for c in result.chains if c.profile in changed]
        held = sorted({c.profile for c in result.chains} - changed)

        if not shipping:
            print(f"{label}: apply: no list changed, so nothing was written")
            if held:
                print(f"{label}: unchanged: {', '.join(held)}")
            continue
        for outcome in apply_targets(
            cfg, shipping, dry_run=False, actor=actor, store=store, owner_id=owner_id
        ):
            if outcome.error:
                failures += 1
                print(f"{label}: {outcome.target}: {outcome.error}")
            else:
                print(
                    f"{label}: {outcome.target}: wrote {', '.join(outcome.written) or '(nothing)'}"
                )
        shipped += len(shipping)
        if held:
            print(f"{label}: unchanged: {', '.join(held)}")

    summary = f"{len(people)} users, {ranked} ranked, {decided} decided, {shipped} combos shipped"
    if failures:
        return Outcome(summary, f"{failures} target(s) refused the write; see the log")
    return Outcome(summary)


def prune_runs(store: Store, days: int, *, dry_run: bool = False) -> int:
    """Drop finished runs older than `days`, and their log files."""
    cutoff = _iso(now() - timedelta(days=days))
    rows = store.db.execute(
        "SELECT id, log_path FROM runs WHERE finished IS NOT NULL AND started < ?", (cutoff,)
    ).fetchall()
    if dry_run or not rows:
        return len(rows)
    for row in rows:
        if row["log_path"]:
            Path(row["log_path"]).unlink(missing_ok=True)
    with store.tx() as db:
        db.executemany("DELETE FROM runs WHERE id=?", [(row["id"],) for row in rows])
    return len(rows)


def prune(cfg: Config, store: Store, *, dry_run: bool = False) -> Outcome:
    """Retention (review M3): trim history to `[store]`'s limits, inside sieve.

    The store used to grow without end, and the only trimming was a script on
    the server deleting from outside the app, which collided with the
    scheduler. Pruning here goes through the store's own write lock, one short
    batch at a time.
    """
    kept = cfg.store
    try:
        removed = store.prune(
            history_days=kept.history_days, ranking_days=kept.ranking_days, dry_run=dry_run
        )
        removed["runs"] = prune_runs(store, kept.run_log_days, dry_run=dry_run)
        removed["telemetry"] = 0 if dry_run else store.prune_telemetry()
    except Exception as error:  # a failed prune must not hide the rest of the run
        return Outcome("not pruned", f"{type(error).__name__}: {error}")
    verb = "would remove" if dry_run else "removed"
    counts = ", ".join(f"{n:,} {table}" for table, n in removed.items() if n)
    return Outcome(f"{verb} {counts}" if counts else "nothing old enough to remove")


def execute(cfg: Config, store: Store, step: str, *, actor: str, config_path: str) -> Outcome:
    """Run one step (or `full`) here, on this thread, printing to stdout."""
    if step == "full":
        parts: list[str] = []
        errors: list[str] = []
        for one in FULL_ORDER:
            print(f"--- {one} ---")
            outcome = execute(cfg, store, one, actor=actor, config_path=config_path)
            parts.append(f"{one}: {outcome.summary}")
            if outcome.error:
                errors.append(f"{one}: {outcome.error}")
            print(outcome.summary)
        print("--- prune ---")
        pruned = prune(cfg, store)
        print(pruned.summary)
        parts.append(f"prune: {pruned.summary}")
        if pruned.error:
            errors.append(f"prune: {pruned.error}")
        return Outcome(" · ".join(parts), "; ".join(errors) or None)
    # A pull and a harvest change what a ranking would read. A pull writes a
    # new snapshot and so is a new cache key anyway; a harvest changes rows
    # under the snapshot that is already built, and that view has to go.
    if step == "pull_sources":
        try:
            return _pull_sources(cfg, store, config_path)
        finally:
            store.invalidate_views()
    if step == "harvest_connectors":
        try:
            return _harvest_connectors(cfg, store, config_path)
        finally:
            store.invalidate_views()
    if step == "ship_profiles":
        return _ship_profiles(cfg, store, actor)
    raise ValueError(f"no such step {step!r}; have {', '.join(STEPS)}")


# --------------------------------------------------------------------------- #
# the runner
# --------------------------------------------------------------------------- #


class Runner:
    """Starts runs, one at a time, and remembers where their logs went.

    A step runs on a background thread inside this process. It was measured
    first: `/usr/bin/time -v uv run sieve run` peaks at 106 MiB, the service
    sits at about 142 MiB, and the unit's cap is 400 MiB -- so a thread stays
    well inside it and there is no transient unit to supervise.
    """

    def __init__(
        self,
        cfg: Config,
        store: Store,
        *,
        config_path: str | None = None,
        reap_orphans: bool = False,
    ) -> None:
        self.cfg = cfg
        self.store = store
        self.config_path = str(config_path or os.environ.get("SIEVE_CONFIG") or DEFAULT_CONFIG)
        self.log_dir = Path(cfg.db_path).parent / "runs"
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        ensure_schedules(store)
        if reap_orphans:
            reap(store)

    # -- reading ---------------------------------------------------------- #

    def current(self) -> Run | None:
        return running_run(self.store)

    # -- starting --------------------------------------------------------- #

    def _open(self, step: str, requested_by: str, run_id: str | None) -> Run:
        """Claim the one in-flight slot, or raise `RunBusyError`."""
        if step not in STEPS:
            raise ValueError(f"no such step {step!r}; have {', '.join(STEPS)}")
        with self._lock:
            held = running_run(self.store)
            if held is not None:
                raise RunBusyError(held.id)
            run = Run(
                id=run_id or uuid.uuid4().hex[:12],
                step=step,
                requested_by=requested_by,
                started=now(),
                log_path=None,
            )
            log_path = self.log_dir / f"{run.id}.log"
            with self.store.tx() as db:
                db.execute(
                    "INSERT INTO runs(id,step,requested_by,started,log_path) VALUES(?,?,?,?,?)",
                    (run.id, run.step, run.requested_by, _iso(run.started), str(log_path)),
                )
        return replace(run, log_path=str(log_path))

    def _finish(self, run: Run, outcome: Outcome) -> None:
        with self.store.tx() as db:
            db.execute(
                "UPDATE runs SET finished=?, ok=?, summary=?, error=?"
                " WHERE id=? AND finished IS NULL",
                (_iso(now()), 1 if outcome.ok else 0, outcome.summary, outcome.error, run.id),
            )

    def _work(self, run: Run, mirror: TextIO | None = None) -> Outcome:
        """The body of a run: everything it prints lands in its own log."""
        path = Path(run.log_path) if run.log_path else self.log_dir / f"{run.id}.log"
        outcome: Outcome
        with path.open("w", encoding="utf-8") as handle:
            header = f"{run.step} · requested by {run.requested_by} · {_iso(run.started)}\n\n"
            handle.write(header)
            handle.flush()
            try:
                with _run_output(_Tee(handle, mirror)):
                    outcome = execute(
                        self.cfg,
                        self.store,
                        run.step,
                        actor=run.requested_by,
                        config_path=self.config_path,
                    )
            except Exception as exc:  # a step that raises is a failed run, not a dead service
                handle.write("\n" + traceback.format_exc())
                outcome = Outcome(f"{run.step} failed", f"{type(exc).__name__}: {exc}")
            handle.write(f"\n--\n{outcome.summary}\n")
            if outcome.error:
                handle.write(f"error: {outcome.error}\n")
        self._finish(run, outcome)
        return outcome

    def start(self, step: str, requested_by: str, run_id: str | None = None) -> Run:
        """Begin a run on a background thread and return its row immediately."""
        run = self._open(step, requested_by, run_id)
        thread = threading.Thread(
            target=self._work, args=(run,), name=f"sieve-run-{run.id}", daemon=True
        )
        self._thread = thread
        thread.start()
        return run

    def run_now(
        self, step: str, requested_by: str, run_id: str | None = None
    ) -> tuple[Run, Outcome]:
        """Begin a run and wait for it. What the command line calls.

        The output is mirrored to the real stdout as well as the log, so
        `sieve run` in a terminal -- or in the journal -- still says what it is
        doing rather than going quiet for six minutes.
        """
        run = self._open(step, requested_by, run_id)
        outcome = self._work(run, mirror=sys.stdout)
        return run, outcome


class _ThreadStdout:
    """`sys.stdout` that sends each thread's writes where that thread asked.

    A run used to swap `sys.stdout` for the whole process, so anything another
    thread printed while a run was going (a request handler, the scheduler)
    landed in that run's log (review L1). This routes by thread instead: the
    run's own thread writes to its log, every other thread to the real stdout.
    """

    def __init__(self, fallback: TextIO) -> None:
        self.fallback = fallback
        self.local = threading.local()

    def _target(self) -> TextIO:
        target: TextIO | None = getattr(self.local, "target", None)
        return target if target is not None else self.fallback

    def write(self, text: str) -> int:
        return self._target().write(text)

    def flush(self) -> None:
        self._target().flush()

    def isatty(self) -> bool:
        return self._target().isatty()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._target(), name)


_router_guard = threading.Lock()


@contextmanager
def _run_output(target: Any) -> Iterator[None]:
    """Send this thread's prints to `target` for the length of the block."""
    with _router_guard:
        router = sys.stdout
        if not isinstance(router, _ThreadStdout):
            router = _ThreadStdout(sys.stdout)
            sys.stdout = router
    previous = getattr(router.local, "target", None)
    router.local.target = target
    try:
        yield
    finally:
        router.local.target = previous


class _Tee:
    """stdout for a step: into the log, and flushed as it goes so the log route
    shows a run that is still going rather than an empty file."""

    def __init__(self, handle: TextIO, mirror: TextIO | None = None) -> None:
        self._handle = handle
        self._mirror = mirror

    def write(self, text: str) -> int:
        written = self._handle.write(text)
        self._handle.flush()
        if self._mirror is not None:
            self._mirror.write(text)
            self._mirror.flush()
        return written

    def flush(self) -> None:
        self._handle.flush()
        if self._mirror is not None:
            self._mirror.flush()

    def isatty(self) -> bool:
        return False


def read_log(run: Run, tail: int = _LOG_TAIL) -> str:
    if not run.log_path:
        return ""
    path = Path(run.log_path)
    if not path.is_file():
        return ""
    text = path.read_text(encoding="utf-8", errors="replace")
    return text if len(text) <= tail else "… earlier output trimmed …\n" + text[-tail:]


# --------------------------------------------------------------------------- #
# the scheduler
# --------------------------------------------------------------------------- #


class Scheduler(threading.Thread):
    """One thread, awake every 30 seconds, firing whatever is due.

    It fires through `Runner.start`, which is the same path `Run now` takes, so
    a scheduled run and a hand-pressed one are the same thing with a different
    `requested_by`.
    """

    def __init__(self, runner: Runner, interval: float = 30.0) -> None:
        super().__init__(name="sieve-scheduler", daemon=True)
        self.runner = runner
        self.interval = interval
        self._stop = threading.Event()

    def stop(self) -> None:
        self._stop.set()

    def run(self) -> None:  # pragma: no cover - the loop itself is a timer
        while not self._stop.wait(self.interval):
            try:
                self.tick()
            except Exception:
                traceback.print_exc()

    def tick(self, at: datetime | None = None) -> list[str]:
        """Fire every step whose moment has passed since it last fired."""
        moment = at or now()
        fired: list[str] = []
        expire_overdue(self.runner.store, moment)
        for schedule in schedules(self.runner.store, ensure=True):
            if schedule.mode == "off":
                continue
            # A schedule that has never fired starts counting now rather than
            # firing at once: a restart is not a reason to run the loop.
            if schedule.last_fired is None:
                mark_fired(self.runner.store, schedule.step, moment)
                continue
            due = previous_fire(schedule, moment)
            if due is None or schedule.last_fired >= due:
                continue
            if self.runner.current() is not None:
                # Something is running. Leave `last_fired` alone so this is
                # still due on the next wake rather than silently skipped.
                break
            mark_fired(self.runner.store, schedule.step, moment)
            try:
                self.runner.start(schedule.step, "schedule")
                fired.append(schedule.step)
            except RunBusyError:
                break
        return fired


def status_block(store: Store, at: datetime | None = None) -> dict[str, Any]:
    """What `/v1/status` publishes about runs: what is going, and what last was."""
    going = running_run(store)
    last = last_finished(store)
    return {
        "running": going.json(at) if going else None,
        "last": last.json(at) if last else None,
        "last_by_step": {
            step: (row.json(at) if (row := last_finished(store, step)) else None) for step in STEPS
        },
    }


def schedules_block(store: Store, at: datetime | None = None) -> list[dict[str, Any]]:
    return [s.json(at) for s in schedules(store)]


def cadence_of(rows: Iterable[dict[str, Any]], step: str = "full") -> str:
    for row in rows:
        if row["step"] == step:
            mode: str = row["mode"]
            return mode
    return "off"
