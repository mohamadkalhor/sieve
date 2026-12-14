"""What has gone quiet, said out loud.

The scores went stale for weeks once and nothing said so: every scheduled run
finished, the status bar said when *a* source was last pulled, and the one
source that was answering 403 on every call was invisible behind the others.
This module turns the pull record and the run history into short sentences
that `/v1/status` publishes, so the thing that stopped is named.

Two kinds of alert:

- a source whose last good pull is older than `SIEVE_STALE_DAYS` (default 3),
  or that has failed `FAILURES_TO_ALERT` pulls in a row;
- the last `FAILURES_TO_ALERT` scheduled runs all failed.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from typing import Any

from sieve.config import Config
from sieve.contracts import PullResult
from sieve.store import Store

FAILURES_TO_ALERT = 3
DEFAULT_STALE_DAYS = 3.0


def stale_after() -> timedelta:
    raw = os.environ.get("SIEVE_STALE_DAYS", "")
    try:
        days = float(raw) if raw else DEFAULT_STALE_DAYS
    except ValueError:
        days = DEFAULT_STALE_DAYS
    return timedelta(days=max(days, 0.01))


def pull_error(result: PullResult) -> str | None:
    """A failed pull's reason, from what the source warned about, or None if it worked."""
    if result.ok:
        return None
    said = [w for w in result.warnings if w]
    return "; ".join(said[-2:]) if said else "could not be read"


def _when(raw: str | None) -> datetime | None:
    if not raw:
        return None
    parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _age(delta: timedelta) -> str:
    hours = delta.total_seconds() / 3600
    if hours < 48:
        whole = max(int(hours), 1)
        return f"{whole} hour{'s' if whole != 1 else ''}"
    days = int(hours // 24)
    return f"{days} days"


def sources_block(cfg: Config, store: Store, at: datetime | None = None) -> list[dict[str, Any]]:
    """One entry per enabled source: when it last worked, and whether it is stale."""
    moment = at or datetime.now(UTC)
    limit = stale_after()
    record = {row["source"]: row for row in store.source_pulls()}
    out: list[dict[str, Any]] = []
    for source in cfg.enabled_sources():
        row = record.get(source.name, {})
        ok_at = _when(row.get("last_ok_at"))
        failures = int(row.get("failures_in_row") or 0)
        never = not row
        stale = not never and (
            ok_at is None or moment - ok_at > limit or failures >= FAILURES_TO_ALERT
        )
        out.append(
            {
                "source": source.name,
                "last_ok_at": row.get("last_ok_at"),
                "last_failed_at": row.get("last_failed_at"),
                "last_error": row.get("last_error"),
                "failures_in_row": failures,
                "stale": stale,
            }
        )
    return out


def alerts(cfg: Config, store: Store, at: datetime | None = None) -> list[str]:
    """Short sentences for everything that needs a look, worst first. Empty is good."""
    moment = at or datetime.now(UTC)
    said: list[str] = []
    for entry in sources_block(cfg, store, moment):
        if not entry["stale"]:
            continue
        ok_at = _when(entry["last_ok_at"])
        if ok_at is None:
            line = f"{entry['source']}: no good pull on record"
        else:
            line = f"{entry['source']}: scores last refreshed {_age(moment - ok_at)} ago"
        if entry["failures_in_row"]:
            line += f", {entry['failures_in_row']} failed pulls in a row"
        if entry["last_error"] and entry["failures_in_row"]:
            line += f" ({entry['last_error']})"
        said.append(line)

    rows = store.db.execute(
        "SELECT ok, error FROM runs WHERE requested_by = 'schedule' AND finished IS NOT NULL"
        " ORDER BY finished DESC LIMIT ?",
        (FAILURES_TO_ALERT,),
    ).fetchall()
    if len(rows) == FAILURES_TO_ALERT and all(not row["ok"] for row in rows):
        reason = rows[0]["error"]
        line = f"the last {FAILURES_TO_ALERT} scheduled runs failed"
        said.append(f"{line} ({reason})" if reason else line)
    return said
