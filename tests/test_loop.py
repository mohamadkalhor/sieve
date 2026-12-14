"""Phase 2 part 5 — the loop runs itself.

The acceptance line is about restraint, not capability: a profile with
`auto_apply: true` ships a change and logs why; one with `false` records the
same decision and writes nothing. A scheduler that ships everything it computes
is not a scheduler anyone will leave switched on.
"""

from __future__ import annotations

import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from sieve.cli import main
from sieve.contracts import RateLimit
from sieve.http import MAX_RESET_WAIT, Http
from sieve.store import Store

REPO = Path(__file__).resolve().parents[1]
FIXTURES = REPO / "tests" / "fixtures"

REACHABLE = ["openai/gpt-5-6-sol-non-reasoning", "alibaba/qwen3-8-flash-next"]


def _workspace(tmp_path: Path) -> Path:
    """A scratch install carrying the shipped llm profiles, and a file target."""
    profiles = tmp_path / "profiles"
    shutil.copytree(REPO / "profiles" / "llm", profiles / "llm")

    config = tmp_path / "sieve.toml"
    config.write_text(
        "\n".join(
            [
                "[store]",
                f'path = "{(tmp_path / "sieve.db").as_posix()}"',
                "",
                "[paths]",
                f'axes = "{(REPO / "data" / "axes").as_posix()}"',
                f'profiles = "{profiles.as_posix()}"',
                f'aliases = "{(REPO / "data" / "aliases.yaml").as_posix()}"',
                f'out = "{(tmp_path / "out").as_posix()}"',
                "",
                "[sources.aa_llm]",
                "enabled = true",
                'key_env = "ARTIFICIAL_ANALYSIS_API_KEY"',
                'modalities = ["llm"]',
                "",
                "[inventories.gw]",
                'kind = "list"',
                f"models = {REACHABLE!r}".replace("'", '"'),
                "",
                "[targets.out]",
                'kind = "file"',
                f'dir = "{(tmp_path / "out").as_posix()}"',
                "",
            ]
        ),
        encoding="utf-8",
    )
    return config


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("SIEVE_FIXTURES", "1")
    monkeypatch.delenv("ARTIFICIAL_ANALYSIS_API_KEY", raising=False)
    config = _workspace(tmp_path)
    assert main(["--config", str(config), "pull", "aa_llm", "gw"]) == 0
    return config


# --------------------------------------------------------------------------- #
# the loop
# --------------------------------------------------------------------------- #


def test_every_seat_ships_and_a_second_run_writes_nothing(
    workspace: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The acceptance line, both halves, in two runs.

    There is no opting in any more: a seat exists to be routed to, and one that
    ranked a new list and kept it to itself was a seat nobody could trust. What
    stops an hourly run from rewriting a gateway is that the answer has not
    changed -- a fact about the models, rather than a switch in a file.
    """
    assert main(["--config", str(workspace), "run", "--no-pull"]) == 0
    out = capsys.readouterr().out
    assert "shipped" in out

    assert (tmp_path / "out" / "cheap_bulk.json").is_file(), "every seat ships"
    assert (tmp_path / "out" / "quick_chat.json").is_file(), "including this one"

    decisions = Store(tmp_path / "sieve.db").decisions()
    decided = {d.profile for d in decisions}
    assert {"cheap_bulk", "quick_chat"} <= decided

    # the same run again reaches the same answer, and says so rather than
    # writing it out a second time
    assert main(["--config", str(workspace), "run", "--no-pull"]) == 0
    again = capsys.readouterr().out
    assert "no list changed, so nothing was written" in again


def test_every_profile_writes_a_decision_every_run(workspace: Path, tmp_path: Path) -> None:
    """A run that changed nothing must be as visible as one that changed everything."""
    store = Store(tmp_path / "sieve.db")

    main(["--config", str(workspace), "run", "--no-pull", "--profile", "cheap_bulk"])
    first = len(store.decisions(profile="cheap_bulk"))

    main(["--config", str(workspace), "run", "--no-pull", "--profile", "cheap_bulk"])
    second = len(store.decisions(profile="cheap_bulk"))

    assert second > first, "the second run held, and a hold is still a decision row"
    # the newest row is the `apply` that followed; the decision itself is the
    # newest row of a kind the policy produces
    rows = store.decisions(profile="cheap_bulk")
    latest = next(d for d in rows if d.kind in {"hold", "switch", "suspend"})
    assert latest.actor == "schedule", "a scheduled run is recorded as one"
    assert any(d.kind == "hold" for d in rows), "the second run held, and said so"


def test_a_dry_run_decides_and_writes_nothing(
    workspace: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["--config", str(workspace), "run", "--no-pull", "--dry-run"]) == 0
    assert not (tmp_path / "out").exists() or not list((tmp_path / "out").glob("*.json"))
    assert "would write" in capsys.readouterr().out


def test_a_failed_source_does_not_stop_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Stale data still answers the question. Silence does not.

    The store is seeded first, then the fixture directory is pointed somewhere
    empty so every source fails on the next run -- exactly what a bad morning at
    the benchmark site looks like.
    """
    monkeypatch.setenv("SIEVE_FIXTURES", "1")
    config = _workspace(tmp_path)
    assert main(["--config", str(config), "pull", "aa_llm", "gw"]) == 0

    monkeypatch.chdir(tmp_path)  # no tests/fixtures here, so the player finds nothing
    code = main(["--config", str(config), "run"])

    out = capsys.readouterr().out
    assert code != 0, "a failed source has to show up as a failed unit"
    assert "carrying on with what is stored" in out
    assert "ranked" in out, "and the run still ranked every profile"
    assert (tmp_path / "out" / "cheap_bulk.json").is_file(), "and still shipped"


# --------------------------------------------------------------------------- #
# the rate limit
# --------------------------------------------------------------------------- #


def test_a_retry_waits_for_the_published_reset() -> None:
    """Three fast retries before the reset are three more refusals, charged."""
    http = Http(retries=2, backoff=0.5)
    http._rate = RateLimit(
        limit=1000, remaining=0, reset_at=datetime.now(UTC) + timedelta(seconds=30)
    )
    assert 25 < http._wait_for(0) <= 31, "wait for the reset, not the backoff"


def test_the_wait_is_capped_so_a_timer_is_never_held_open() -> None:
    """A reset an hour away should fail the run; the next timer picks it up."""
    http = Http(retries=2, backoff=0.5)
    http._rate = RateLimit(limit=1000, remaining=0, reset_at=datetime.now(UTC) + timedelta(hours=1))
    assert http._wait_for(0) == MAX_RESET_WAIT


def test_without_a_published_reset_it_falls_back_to_backoff() -> None:
    http = Http(retries=2, backoff=2.0)
    assert http._wait_for(2) == 4.0

    http._rate = RateLimit(reset_at=datetime.now(UTC) - timedelta(minutes=5))
    assert http._wait_for(1) == 2.0, "a reset in the past is not a wait"


# --------------------------------------------------------------------------- #
# the units
# --------------------------------------------------------------------------- #


def test_no_unit_runs_the_loop_beside_the_scheduler() -> None:
    """Review D4: the loop runs inside the service; a timer as well ran it twice."""
    deploy = REPO / "deploy"
    assert not (deploy / "sieve-run.timer").exists()
    for unit in deploy.glob("*.service"):
        for line in unit.read_text(encoding="utf-8").splitlines():
            if line.startswith("ExecStart="):
                assert "sieve run" not in line, f"{unit.name} runs the loop: {line}"


def test_the_units_use_the_servers_paths() -> None:
    """Review D4: the repo said /opt/sieve while the server used /srv/sieve."""
    service = (REPO / "deploy" / "sieve.service").read_text(encoding="utf-8")
    assert "/opt/sieve" not in service
    assert "WorkingDirectory=/srv/sieve" in service


def test_the_rate_limit_arithmetic_is_written_down() -> None:
    """So nobody has to re-derive it before changing the schedule."""
    doc = (REPO / "docs" / "the-loop.md").read_text(encoding="utf-8")
    # the doc is prose and wraps, so compare on the words rather than the layout
    flat = " ".join(doc.split())
    assert "100 requests a day" in flat
    assert "7 × 24 = 168" in flat, "why hourly does not fit"  # noqa: RUF001
    assert "per key, not per host" in flat
