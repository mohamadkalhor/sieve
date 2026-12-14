"""Review M6 and L3: a second person on the box cannot move the first one's rankings.

Aliases and linked catalogue entries are shared by everyone, so changing them
needs `admin`, the owner's alone; only the owner may hand telemetry to a
machine; a viewer only reads; and the event stream sends a person's seat and
connector names to that person alone.
"""

from __future__ import annotations

import asyncio
import shutil
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from sieve import owners
from sieve import tokens as script_tokens
from sieve.api.app import create_app
from sieve.api.auth import ROLE_SCOPES
from sieve.api.sse import EVERYONE, Events
from sieve.axes import control as axis_control
from sieve.config import Config, Paths, StoreConfig
from sieve.profiles import control
from sieve.store import Store

REPO = Path(__file__).resolve().parent.parent
OWNER_EMAIL = "mohamad@example.test"
ADA = "ada@example.test"


@pytest.fixture
def box(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Config:
    monkeypatch.setenv("SIEVE_TOKENS", "ops:read:s3cret")
    monkeypatch.setenv("SIEVE_OWNER_EMAIL", OWNER_EMAIL)
    profiles = tmp_path / "profiles"
    shutil.copytree(REPO / "profiles", profiles)
    return Config(
        root=tmp_path,
        store=StoreConfig(path=str(tmp_path / "sieve.db")),
        paths=Paths(axes=str(REPO / "data" / "axes"), profiles=str(profiles)),
    )


def people(cfg: Config) -> tuple[str, str]:
    """A token for the owner and one for a member, each holding all their role allows."""
    store = Store(cfg.db_path)
    axis_control.seed(store, cfg.axes_dir)
    boss = owners.sign_in(store, OWNER_EMAIL, "owner", cfg.profiles_dir)
    control.seed(store, cfg.profiles_dir, boss.id)
    ada = owners.sign_in(store, ADA, "member", cfg.profiles_dir)
    # A key never mints more than it holds, so each carries telemetry too: what
    # decides is the person's role, not the key in hand.
    everything = {"telemetry"}
    _t, boss_secret = script_tokens.mint(
        store, boss.id, "boss", set(ROLE_SCOPES["owner"]) | everything
    )
    _t, ada_secret = script_tokens.mint(
        store, ada.id, "ada", set(ROLE_SCOPES["member"]) | everything
    )
    store.close()
    return boss_secret, ada_secret


def auth(secret: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {secret}"}


def test_the_viewer_role_only_reads() -> None:
    assert ROLE_SCOPES["viewer"] == frozenset({"read"})
    assert "admin" not in ROLE_SCOPES["member"]


def test_only_the_owner_changes_an_alias(box: Config) -> None:
    boss, ada = people(box)
    body = {"alias": "oc/some-model", "model_id": "no/such-model"}
    with TestClient(create_app(box)) as client:
        assert client.put("/v1/aliases", json=body, headers=auth(ada)).status_code == 403
        assert client.delete("/v1/aliases/oc%2Fsome-model", headers=auth(ada)).status_code == 403
        # The owner passes the door; the model is unknown, which is the next check.
        owned = client.put("/v1/aliases", json=body, headers=auth(boss))
        assert owned.status_code == 400
        assert owned.json()["error"]["code"] == "unknown_model"


def test_only_the_owner_links_an_unscored_model(box: Config) -> None:
    boss, ada = people(box)
    body = {"local_id": "oc/omen-alpha", "modality": "llm", "name": "Omen Alpha"}
    with TestClient(create_app(box)) as client:
        assert client.post("/v1/unscored/link", json=body, headers=auth(ada)).status_code == 403
        assert client.post("/v1/unscored/link", json=body, headers=auth(boss)).status_code != 403


def test_only_the_owner_mints_a_telemetry_token(box: Config) -> None:
    boss, ada = people(box)
    wanted = {"scopes": ["read", "telemetry"]}
    with TestClient(create_app(box)) as client:
        refused = client.post("/v1/tokens", json={"name": "feed", **wanted}, headers=auth(ada))
        assert refused.status_code == 403
        assert refused.json()["error"]["code"] == "scope_refused"
        made = client.post("/v1/tokens", json={"name": "feed", **wanted}, headers=auth(boss))
        assert made.status_code == 201


def test_a_reader_gets_their_own_events_and_the_box_wide_ones() -> None:
    bus = Events()

    async def run() -> tuple[list[str], list[str]]:
        mine = bus.stream(owner_id="ada", ping_seconds=0.05)
        theirs = bus.stream(owner_id="bo", ping_seconds=0.05)
        # The first frame is the ping that registers each reader.
        await anext(mine)
        await anext(theirs)
        bus.publish("decision", {"profile": "judge"}, owner_id="ada")
        bus.publish("pull", {"source": "arena"}, owner_id=EVERYONE)
        got: dict[str, list[str]] = {"ada": [], "bo": []}
        for name, stream in (("ada", mine), ("bo", theirs)):
            for _ in range(3):
                frame = await anext(stream)
                if frame.startswith("event:"):
                    got[name].append(frame.split("\n", 1)[0])
        await mine.aclose()
        await theirs.aclose()
        return got["ada"], got["bo"]

    ada, bo = asyncio.run(run())
    assert ada == ["event: decision", "event: pull"]
    assert bo == ["event: pull"]
    assert bus.subscribers == 0
