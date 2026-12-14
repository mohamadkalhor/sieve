"""deploy/sieve-backup.py (review H2): a checked copy of what cannot be pulled again."""

from __future__ import annotations

import importlib.util
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType

import pytest

from sieve.store import Store

SCRIPT = Path(__file__).resolve().parent.parent / "deploy" / "sieve-backup.py"


def load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("sieve_backup", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def fill(db: sqlite3.Connection, table: str) -> None:
    """One row of placeholder values: what is in it does not matter here."""
    info = [(r[1], str(r[2]).upper()) for r in db.execute(f'PRAGMA table_info("{table}")')]
    columns = [name for name, _type in info]
    marks = ", ".join("?" for _ in columns)
    names = ", ".join(f'"{c}"' for c in columns)
    values: list[object] = [
        "private" if name == "visibility" else 1 if "INT" in kind or "REAL" in kind else "x"
        for name, kind in info
    ]
    db.execute(f'INSERT INTO "{table}" ({names}) VALUES ({marks})', values)


@pytest.fixture
def store(tmp_path: Path) -> Path:
    """A store at the current schema with one seat and one row in each re-pullable table."""
    path = tmp_path / "data" / "sieve.db"
    path.parent.mkdir()
    live = Store(path)
    db = live.db
    db.execute("PRAGMA foreign_keys=OFF")
    for table in ("profiles", "observations", "prices", "rankings"):
        fill(db, table)
    db.commit()
    live.close()
    return path


def raw_rows(path: Path, table: str) -> int:
    db = sqlite3.connect(path)
    try:
        return int(db.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0])
    finally:
        db.close()


def test_a_copy_keeps_the_seats_and_is_checked(store: Path, tmp_path: Path) -> None:
    backup = load()
    dest = tmp_path / "backups"
    assert backup.main(["--store", str(store), "--dest", str(dest)]) == 0
    (made,) = sorted(dest.glob("sieve-*.db"))
    assert raw_rows(made, "profiles") == 1
    assert backup.check(made)["profiles"] == 1
    assert not list(dest.glob("*.partial"))
    assert backup.main(["--check", str(made)]) == 0


def test_a_slim_copy_drops_what_a_pull_brings_back(store: Path, tmp_path: Path) -> None:
    backup = load()
    db = sqlite3.connect(store)
    db.execute("CREATE TABLE IF NOT EXISTS rankings_probe(x)")  # an unrelated table stays
    db.execute("INSERT INTO rankings_probe VALUES (1)")
    db.commit()
    db.close()
    slim = backup.backup(store, tmp_path / "slim", full=False, now=datetime.now(UTC))
    full = backup.backup(store, tmp_path / "full", full=True, now=datetime.now(UTC))
    for made in (slim, full):
        assert raw_rows(made, "rankings_probe") == 1
        assert raw_rows(made, "profiles") == 1
    for name in backup.REPULLABLE:
        assert raw_rows(slim, name) == 0
        assert raw_rows(full, name) == 1


def test_only_the_newest_copies_stay(store: Path, tmp_path: Path) -> None:
    backup = load()
    dest = tmp_path / "backups"
    start = datetime(2026, 12, 1, tzinfo=UTC)
    for day in range(4):
        backup.backup(store, dest, full=False, now=start + timedelta(days=day))
    gone = backup.rotate(dest, 2)
    assert [p.name for p in gone] == ["sieve-20261201-000000.db", "sieve-20261202-000000.db"]
    assert len(list(dest.glob("sieve-*.db"))) == 2


def test_a_damaged_or_foreign_file_fails_the_check(tmp_path: Path) -> None:
    backup = load()
    other = tmp_path / "other.db"
    db = sqlite3.connect(other)
    db.execute("CREATE TABLE notes(x)")
    db.commit()
    db.close()
    with pytest.raises(RuntimeError, match="not a sieve store"):
        backup.check(other)
    assert backup.main(["--check", str(other)]) == 1
    assert backup.main(["--store", str(tmp_path / "missing.db"), "--dest", str(tmp_path)]) == 1
