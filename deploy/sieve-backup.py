#!/usr/bin/env python3
"""Nightly copy of sieve's store (review H2).

What cannot be pulled again is kept: the seats with their weights and
settings, decisions, aliases, cost multipliers, hand scores, connectors, keys
(stored as hashes), people, telemetry and run history. What the next pull
brings back by itself -- scores, prices and rankings -- is left out by default,
which keeps a copy a few megabytes instead of the whole file. `--full` keeps
everything.

It uses only the standard library and reads the store through SQLite's online
backup, so it runs on any version of sieve, while sieve is running, without
stopping it. Each copy is checked before it counts: it must open read-only,
pass `PRAGMA integrity_check` and hold the profiles table. The newest `--keep`
copies stay; older ones are removed.

    sieve-backup.py --store /srv/sieve/data/sieve.db --dest /srv/sieve/backups
    sieve-backup.py --check /srv/sieve/backups/sieve-20261215-034500.db

Restoring: stop sieve, copy a backup over `data/sieve.db`, start sieve, then
run a pull (the `full` step) to bring the scores back.
"""

from __future__ import annotations

import argparse
import os
import sqlite3
import sys
from datetime import UTC, datetime
from pathlib import Path

#: Tables the next pull refills, emptied in a default (slim) copy.
REPULLABLE = ("observations", "prices", "rankings")
PREFIX, SUFFIX = "sieve-", ".db"


def tables(db: sqlite3.Connection) -> set[str]:
    return {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def check(path: Path) -> dict[str, int]:
    """Open a copy read-only and prove it is whole. Raises on any fault."""
    db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        verdict = db.execute("PRAGMA integrity_check").fetchone()[0]
        if verdict != "ok":
            raise RuntimeError(f"{path.name}: integrity_check says {verdict}")
        present = tables(db)
        if "profiles" not in present:
            raise RuntimeError(f"{path.name}: no profiles table; not a sieve store")
        counted = ("profiles", "decisions", "aliases", "users", "connectors", "tokens")
        return {
            name: db.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0]
            for name in counted
            if name in present
        }
    finally:
        db.close()


def backup(store: Path, dest: Path, *, full: bool, now: datetime) -> Path:
    dest.mkdir(parents=True, exist_ok=True)
    final = dest / f"{PREFIX}{now:%Y%m%d-%H%M%S}{SUFFIX}"
    partial = final.with_name(final.name + ".partial")
    partial.unlink(missing_ok=True)
    source = sqlite3.connect(f"file:{store}?mode=ro", uri=True)
    target = sqlite3.connect(partial)
    try:
        source.backup(target)
        if not full:
            for name in REPULLABLE:
                if name in tables(target):
                    target.execute(f'DELETE FROM "{name}"')
            target.commit()
        target.execute("PRAGMA journal_mode=DELETE")
        target.execute("VACUUM")
    finally:
        target.close()
        source.close()
    check(partial)
    os.replace(partial, final)
    return final


def rotate(dest: Path, keep: int) -> list[Path]:
    copies = sorted(p for p in dest.glob(f"{PREFIX}*{SUFFIX}") if p.is_file())
    gone = copies[:-keep] if keep > 0 else []
    for path in gone:
        path.unlink()
    return gone


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--store", type=Path, help="sieve's database file")
    parser.add_argument("--dest", type=Path, help="folder the copies go in")
    parser.add_argument("--keep", type=int, default=7, help="copies to keep (default 7)")
    parser.add_argument("--full", action="store_true", help="keep scores, prices and rankings")
    parser.add_argument("--check", type=Path, help="only check this copy, and say what it holds")
    args = parser.parse_args(argv)

    try:
        if args.check:
            counts = check(args.check)
            print(f"{args.check.name}: ok, " + ", ".join(f"{k} {v}" for k, v in counts.items()))
            return 0
        if not args.store or not args.dest:
            parser.error("--store and --dest are needed to make a copy")
        if not args.store.is_file():
            raise RuntimeError(f"no store at {args.store}")
        made = backup(args.store, args.dest, full=args.full, now=datetime.now(UTC))
        counts = check(made)
        gone = rotate(args.dest, args.keep)
        size = made.stat().st_size / 1_048_576
        print(
            f"{made.name}: {size:.1f} MiB, "
            + ", ".join(f"{k} {v}" for k, v in counts.items())
            + (f"; removed {len(gone)} older" if gone else "")
        )
        return 0
    except (OSError, sqlite3.Error, RuntimeError) as exc:
        print(f"backup failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
