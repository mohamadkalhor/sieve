"""Artificial Analysis — image, video and speech models.

Five arena boards, each its own modality. By default they are read from the
free lists, `/api/v2/media/<board>/models/free`: the overall Elo and its
interval, nothing else. With `tier = "pro"` in `[sources.aa_media]` they are
read from `/api/v2/media/<board>/models?include_categories=true`, which adds
per-category Elo, sample counts and prices. (The old `/api/v2/data/media/`
paths answer 410 Gone.) An arena Elo comes with `appearances` and a `ci95` that
the API writes as a string like `"-12/12"`; both are kept, because a model with
200 votes and a wide interval is not a safe primary and the `maturity` axis is
how a profile says so.

Each published category becomes its own field, `elo:<slug>` -- `elo:physics`,
`elo:moving_camera` -- so an axis can name one without this file knowing which
categories exist.

The free-tier music and speech endpoints are probed only when switched on in
`sieve.toml`; their shape is not documented, so whatever is numeric is stored
and anything else is a warning. They never raise. Their modality comes from
the URL alone, so an answer that is really another board is refused rather
than stored under it -- see `copied_board`.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any, ClassVar, NamedTuple

from sieve.catalog.registry import canonical_id
from sieve.contracts import (
    HttpClient,
    Modality,
    ModelRef,
    Observation,
    Price,
    PullResult,
    SourceConfig,
    Unit,
)
from sieve.sources.base import as_float, as_int, make_observation, slugify, utcnow

FREE_BASE = "https://artificialanalysis.ai/api/v2/media"
#: The paid boards: the same paths without `/free`.
BASE = FREE_BASE

#: endpoint path -> the modality it measures.
ENDPOINTS: dict[str, Modality] = {
    "text-to-image": "text-to-image",
    "image-editing": "image-editing",
    "text-to-video": "text-to-video",
    "image-to-video": "image-to-video",
    "text-to-speech": "text-to-speech",
}


class FreeSpec(NamedTuple):
    """What one free-tier endpoint really publishes, measured 2026-09-08.

    `scores` maps the API's key to the field name Sieve stores. `interval` names
    the key holding the confidence interval, which belongs in the Elo row's own
    `ci95` and is not a measurement of its own.
    """

    modality: Modality
    scores: dict[str, str]
    interval: str | None
    unit: Unit


#: The free tier, off unless `sieve.toml` turns it on. Every response is
#: `{"tier": "free", "data": [...]}` and the interval key is `ci_95`, not
#: `ci95`. There is no `rank`, no `appearances` and no `release_date`, and the
#: music and speech-to-text rows carry no `slug` either.
#:
#: `text-to-speech` is deliberately absent. It is served by both this tier and
#: the documented arena endpoint, and running both wrote two rows for one
#: (model, source, field). The arena one wins: it publishes `rank`, it is the
#: documented endpoint, and -- checked against the recording -- the free tier's
#: only advantage is one extra model (96 against 95). One row of coverage is not
#: worth two sources disagreeing about the same number.
FREE_ENDPOINTS: dict[str, FreeSpec] = {
    # Two leaderboards, one modality, and they are not the same contest:
    # Suno V5.5 scores 1186 with vocals and 1170 without. Writing both as `elo`
    # meant one silently lost to the (model, source, field, observed_at) key.
    "music/instrumental": FreeSpec("music", {"elo": "elo:instrumental"}, "ci_95", "elo"),
    "music/with-vocals": FreeSpec("music", {"elo": "elo:with_vocals"}, "ci_95", "elo"),
    # A word error rate, not an index: the published leaderboard ranks lowest
    # first and calls it "% of words transcribed incorrectly". See
    # data/axes/speech-to-text/accuracy.yaml for why that axis is weighted the
    # way it is.
    "speech-to-text": FreeSpec(
        "speech-to-text", {"aa_wer_index": "aa_wer_index"}, None, "fraction"
    ),
    # Three scores that are not interchangeable: bba_score is published for 34
    # of 38 models, fdb_score for 26, tau_voice_score for 21. An axis over them
    # needs the coverage rule, never a silent zero.
    "speech-to-speech": FreeSpec(
        "speech-to-speech",
        {
            "bba_score": "bba_score",
            "fdb_score": "fdb_score",
            "tau_voice_score": "tau_voice_score",
        },
        None,
        "index_0_100",
    ),
}


#: the per-unit price key each modality publishes, and its unit.
PRICE_UNITS: dict[Modality, Unit] = {
    "text-to-image": "usd_per_image",
    "image-editing": "usd_per_image",
    "text-to-video": "usd_per_second",
    "image-to-video": "usd_per_second",
    "text-to-speech": "usd_per_1m_chars",
    "speech-to-text": "usd_per_1m_chars",
    "music": "usd_per_second",
}

PRICE_KEYS = (
    "price_per_image",
    "price_per_1k_images",
    "price_1k_images",
    "price_per_second",
    "price_1m_characters",
    "price_1m_chars",
    "price",
)

CATEGORY_KEYS = ("style_category", "subject_matter_category", "format_category", "categories")

_CI = re.compile(r"[-+]?\s*([0-9]*\.?[0-9]+)\s*/\s*[-+]?\s*([0-9]*\.?[0-9]+)")


#: The fields the free boards publish. Everything else this source files --
#: the per-category `elo:<label>` and the maturity counts -- comes from the paid
#: boards only.
FREE_FIELDS = frozenset({"elo"})


def is_pro(options: Mapping[str, Any]) -> bool:
    """Whether `[sources.aa_media]` asks for the paid boards (`tier = "pro"`)."""
    return str(options.get("tier", "free")).lower() in {"pro", "paid", "full"}


def parse_ci95(raw: Any) -> float | None:
    """`"-12/12"` -> 12.0. A lopsided interval reports its wider half."""
    if raw is None:
        return None
    value = as_float(raw)
    if value is not None:
        return abs(value)
    found = _CI.search(str(raw))
    if not found:
        return None
    return max(abs(float(found.group(1))), abs(float(found.group(2))))


_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)


def model_id_of(entry: dict[str, Any]) -> str | None:
    """`<creator>/<slug>` for one published row.

    The music and speech-to-text free-tier rows carry **no `slug`**, and their
    `id` is a UUID. Falling through to it produced a canonical id like
    `suno/8a999846-4c1d-4ce7-a8b7-1310a7166fd7`, which matches nothing and never
    will. So the order is slug, then name, and the UUID is refused outright
    rather than used as a last resort.
    """
    for key in ("slug", "name", "id"):
        candidate = str(entry.get(key) or "").strip()
        if key == "name":
            # the free tier writes names as "Cloud Speech-To-Text (Chirp), Google"
            # -- the creator again, after a comma. Keeping it produces a slug that
            # repeats the creator and matches nothing.
            candidate = candidate.rsplit(",", 1)[0].strip() if "," in candidate else candidate
        if candidate and not _UUID.match(candidate):
            break
    else:
        return None
    if not candidate or _UUID.match(candidate):
        return None

    creator = entry.get("model_creator") or entry.get("creator") or {}
    creator_slug = ""
    if isinstance(creator, dict):
        creator_slug = str(creator.get("slug") or creator.get("name") or "").strip()
    elif isinstance(creator, str):
        creator_slug = creator.strip()
    return canonical_id(creator_slug, candidate)


def identities(entry: dict[str, Any]) -> set[str]:
    """What names one published row as AA's model, on whichever board it sits.

    AA gives a model one `id` across every board -- GPT Image 2 carries the same
    UUID on text-to-image and image-editing -- and one display name. Both are
    kept, so a board that ever stops publishing the UUID is still recognised.
    """
    out: set[str] = set()
    uuid = str(entry.get("id") or "").strip()
    if _UUID.match(uuid):
        out.add(f"id:{uuid.lower()}")
    name = str(entry.get("name") or "").strip().lower()
    if name:
        creator = entry.get("model_creator") or entry.get("creator") or {}
        if isinstance(creator, dict):
            creator = creator.get("name") or creator.get("slug") or ""
        out.add(f"name:{str(creator).strip().lower()}/{name}")
    return out


#: The share of an answer's rows that, found on one board of another modality,
#: makes the answer that board. Measured, not guessed: on 2026-09-21 every row
#: of `music/with-vocals` was on the text-to-image board and every row of
#: `music/instrumental` on image-editing, while in the 2026-09-08 recordings the
#: real music, speech-to-text and speech-to-speech boards share no row, by id
#: or by name, with any board of another modality (arenas trimmed to 40 rows).
#: Boards of one modality overlap by design (the two music votes share 15 of 18
#: models) and are never compared.
COPIED_SHARE = 0.5


def copied_board(
    rows: list[dict[str, Any]], modality: Modality, boards: dict[Modality, set[str]]
) -> tuple[Modality, int] | None:
    """`(modality, rows shared)` when `rows` is really a board of another modality.

    A model can sit on two boards of different modalities, so one shared row
    proves nothing. An answer made mostly of one other board's models is that
    board served at the wrong URL.
    """
    keyed = [identities(row) for row in rows]
    found: tuple[Modality, int] | None = None
    for other, seen in boards.items():
        if other == modality:
            continue
        shared = sum(1 for keys in keyed if keys & seen)
        if shared > COPIED_SHARE * len(keyed) and (found is None or shared > found[1]):
            found = (other, shared)
    return found


class Category(NamedTuple):
    """One published per-category Elo, with its own sample size and interval."""

    field: str
    elo: float | None
    appearances: int | None
    ci95: float | None


def _categories(entry: dict[str, Any]) -> list[Category]:
    """Every published per-category Elo for one model.

    The arena endpoints return `categories` as a list, and each item names its
    category in exactly one of three columns -- `format_category`,
    `style_category`, `subject_matter_category` -- leaving the other two null.
    The parser used to look for a `name`/`category`/`slug` key, found none, and
    silently produced nothing at all, which is why per-category Elo looked like
    it worked against a hand-built fixture and vanished against the real API.

    Each item also carries its *own* `appearances` and `ci95`. Those are the
    honest ones: a model can have 1,056 votes on Physics and 392 on Moving
    camera, so reusing the model's overall figures would overstate both.

    The dict and flat forms below are kept because a `<key>: {name: elo}` shape
    is what a `style_category` column would look like if the API ever inlined
    it, and reading it costs nothing.
    """
    out: list[Category] = []
    seen: set[str] = set()

    def add(name: Any, elo: Any, appearances: Any = None, ci: Any = None) -> None:
        field = slugify(str(name))
        if not field or field in seen:
            return
        seen.add(field)
        out.append(Category(field, as_float(elo), as_int(appearances), parse_ci95(ci)))

    for key in CATEGORY_KEYS:
        block = entry.get(key)
        if isinstance(block, dict):
            for name, value in block.items():
                add(name, value)
        elif isinstance(block, str):
            add(block, entry.get("elo"), entry.get("appearances"), entry.get("ci95"))
        elif isinstance(block, list):
            for item in block:
                if not isinstance(item, dict):
                    continue
                name = (
                    item.get("label")
                    or item.get("format_category")
                    or item.get("style_category")
                    or item.get("subject_matter_category")
                    or item.get("name")
                    or item.get("category")
                    or item.get("slug")
                )
                value = item.get("elo", item.get("score", item.get("value")))
                if name is not None:
                    add(
                        name,
                        value,
                        item.get("appearances", item.get("samples")),
                        item.get("ci95", item.get("ci_95")),
                    )
    return out


def _price_of(entry: dict[str, Any], model_id: str, modality: Modality, at: Any) -> Price | None:
    pricing = entry.get("pricing") if isinstance(entry.get("pricing"), dict) else entry
    for key in PRICE_KEYS:
        value = as_float(pricing.get(key)) if isinstance(pricing, dict) else None
        if value is None:
            continue
        if key in ("price_1k_images", "price_per_1k_images"):
            value /= 1000.0
        return Price(
            model_id=model_id,
            source="aa_media",
            unit=PRICE_UNITS.get(modality, "usd_per_second"),
            per_unit=value,
            source_url=f"{BASE}/{modality}/models",
            observed_at=at,
        )
    return None


class AAMediaSource:
    name = "aa_media"
    modality: ClassVar[list[Modality]] = list(ENDPOINTS.values())
    needs_key = True

    def pull(self, cfg: SourceConfig, http: HttpClient) -> PullResult:
        at = utcnow()
        result = PullResult(source=self.name)
        key = cfg.key()
        headers = {"x-api-key": key} if key else {}

        wanted = [m for m in (cfg.modalities or list(ENDPOINTS.values()))]
        # every model each board of this pull published, by modality -- what a
        # free-tier answer is checked against before its URL is believed
        boards: dict[Modality, set[str]] = {}
        pro = is_pro(cfg.options)
        for path, modality in ENDPOINTS.items():
            if modality not in wanted:
                continue
            if pro:
                self._pull_arena(http, headers, path, modality, at, result, boards)
            else:
                # The free list carries the overall Elo and its interval. Arena
                # boards share models by design (one image model sits on both
                # image boards), so they are not checked against each other.
                spec = FreeSpec(modality, {"elo": "elo"}, "ci_95", "elo")
                self._pull_free(http, headers, path, spec, at, result, boards, vet=False)

        free = [
            (path, spec)
            for path, spec in FREE_ENDPOINTS.items()
            if cfg.options.get(f"free_{slugify(path)}", False) and spec.modality in wanted
        ]
        if free and not boards:
            result.warnings.append(
                "aa_media: no arena board was read in this pull, so the free tier's "
                "modalities rest on their URLs alone"
            )
        for path, spec in free:
            self._pull_free(http, headers, path, spec, at, result, boards)

        result.rate_limit = http.rate_limit()
        return result

    # -- the documented arena endpoints --------------------------------- #

    def _pull_arena(
        self,
        http: HttpClient,
        headers: dict[str, str],
        path: str,
        modality: Modality,
        at: Any,
        result: PullResult,
        boards: dict[Modality, set[str]],
    ) -> None:
        url = f"{BASE}/{path}/models"
        response = http.get(url, headers=headers, params={"include_categories": "true"})
        if response.status != 200:
            result.warnings.append(f"aa_media: HTTP {response.status} from {url}")
            result.ok = False
            return

        body = response.body if isinstance(response.body, dict) else {}
        raw = body.get("data")
        entries: list[Any] = raw if isinstance(raw, list) else []
        if not entries:
            result.warnings.append(f"aa_media: {path} carried no `data` list")
            return

        for entry in entries:
            if not isinstance(entry, dict):
                continue
            boards.setdefault(modality, set()).update(identities(entry))
            model_id = model_id_of(entry)
            if model_id is None:
                continue

            aliases = {str(entry.get("slug") or ""), str(entry.get("id") or "")} - {"", model_id}
            result.models.append(
                ModelRef(
                    id=model_id,
                    modality=modality,
                    name=str(entry.get("name") or model_id),
                    creator=model_id.split("/", 1)[0],
                    aliases=sorted(aliases),
                )
            )
            result.observations.extend(self._arena_observations(entry, model_id, modality, at))

            price = _price_of(entry, model_id, modality, at)
            if price is not None:
                result.prices.append(price)

    def _arena_observations(
        self, entry: dict[str, Any], model_id: str, modality: Modality, at: Any
    ) -> list[Observation]:
        appearances = as_int(entry.get("appearances") or entry.get("samples") or entry.get("votes"))
        ci95 = parse_ci95(entry.get("ci95") or entry.get("ci_95") or entry.get("confidence"))

        out: list[Observation] = []
        for field, value, unit, n, ci in (
            ("elo", entry.get("elo") or entry.get("arena_elo"), "elo", appearances, ci95),
            ("rank", entry.get("rank"), "count", None, None),
            ("appearances", appearances, "count", None, None),
            ("ci95", ci95, "elo", None, None),
        ):
            observation = make_observation(
                model_id=model_id,
                modality=modality,
                source=self.name,
                field=field,
                value=value,
                unit=unit,  # type: ignore[arg-type]
                n=n,
                ci95=ci,
                observed_at=at,
                pulled_at=at,
            )
            if observation is not None:
                out.append(observation)

        for category in _categories(entry):
            observation = make_observation(
                model_id=model_id,
                modality=modality,
                source=self.name,
                field=f"elo:{category.field}",
                value=category.elo,
                unit="elo",
                # the category's own sample size and interval, not the model's
                n=category.appearances if category.appearances is not None else appearances,
                ci95=category.ci95 if category.ci95 is not None else ci95,
                observed_at=at,
                pulled_at=at,
            )
            if observation is not None:
                out.append(observation)

        return out

    # -- the undocumented free tier ------------------------------------- #

    def _pull_free(
        self,
        http: HttpClient,
        headers: dict[str, str],
        path: str,
        spec: FreeSpec,
        at: Any,
        result: PullResult,
        boards: dict[Modality, set[str]],
        *,
        vet: bool = True,
    ) -> None:
        """One free-tier endpoint, read to the shape it really returns.

        The old version stored *every* numeric key it found, which put the
        confidence interval in beside the Elo as if it were a second
        measurement, and wrote two different leaderboards to one field name.
        This reads only the keys the spec names.

        Nothing in a row says what it measures; only the URL does. From
        2026-09-16 AA answered both music URLs with its image arenas, and every
        row went into the catalogue as a music model. So an answer that is
        another modality's board is refused whole, named, and the pull marked
        unreadable, which is what it is.
        """
        url = f"{FREE_BASE}/{path}/models/free"
        try:
            response = http.get(url, headers=headers)
        except Exception as exc:  # a probe must not take the pull down
            result.warnings.append(f"aa_media: {path} free tier unreachable: {exc}")
            if not vet:
                result.ok = False  # an arena board is the source, not a probe
            return
        if response.status != 200:
            result.warnings.append(f"aa_media: {path} free tier answered HTTP {response.status}")
            result.ok = False
            return

        body = response.body
        entries = body.get("data") if isinstance(body, dict) else body
        if not isinstance(entries, list):
            result.warnings.append(f"aa_media: {path} free tier returned an unexpected shape")
            return

        rows = [entry for entry in entries if isinstance(entry, dict)]
        copied = copied_board(rows, spec.modality, boards) if vet else None
        if copied is not None:
            other, shared = copied
            result.warnings.append(
                f"aa_media: {path} free tier answered with the {other} board -- {shared} of "
                f"{len(rows)} rows are models this pull read there -- refused; nothing from "
                f"it is stored as {spec.modality}"
            )
            result.ok = False
            return
        for entry in rows:
            boards.setdefault(spec.modality, set()).update(identities(entry))

        stored = 0
        unmatched = 0
        for entry in rows:
            model_id = model_id_of(entry)
            if model_id is None:
                unmatched += 1
                continue

            aliases = {str(entry.get("slug") or ""), str(entry.get("name") or "")} - {"", model_id}
            result.models.append(
                ModelRef(
                    id=model_id,
                    modality=spec.modality,
                    name=str(entry.get("name") or model_id),
                    creator=model_id.split("/", 1)[0],
                    aliases=sorted(aliases),
                )
            )

            # the interval describes the score; it is not a score
            ci95 = parse_ci95(entry.get(spec.interval)) if spec.interval else None

            for key, field in spec.scores.items():
                observation = make_observation(
                    model_id=model_id,
                    modality=spec.modality,
                    source=self.name,
                    field=field,
                    value=entry.get(key),
                    unit=spec.unit,
                    ci95=ci95,
                    observed_at=at,
                    pulled_at=at,
                )
                if observation is not None:
                    result.observations.append(observation)
                    stored += 1

        if unmatched:
            result.warnings.append(
                f"aa_media: {path} free tier: {unmatched} row(s) had no usable id "
                "(no slug, no name, and a UUID is not an id) -- skipped rather than guessed"
            )
        if not stored:
            result.warnings.append(
                f"aa_media: {path} free tier published none of {sorted(spec.scores)} "
                "-- the shape has changed; check it before trusting an axis on it"
            )
