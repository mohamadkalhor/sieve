"""The free Artificial Analysis list: its shape, its pages, and its tiers.

The key issued for the new Data API answers 403 at the old
`/api/v2/data/llms/models` and at the paid `/api/v2/language/models`; the
free list takes any key. Its rows carry the headline indexes, prices and
`performance_v3` means, with the per-benchmark scores and the medians absent
or null. The rows below follow the shape of the example in AA's OpenAPI
document (read 2026-12-14); the numbers are made up and nothing here scores.
"""

from __future__ import annotations

from typing import Any

from sieve.contracts import HttpResponse, RateLimit, SourceConfig
from sieve.sources.aa_llm import FREE_URL, PRO_URL, AALLMSource


def _row(slug: str, creator: str) -> dict[str, Any]:
    return {
        "id": f"id-{slug}",
        "name": slug.upper(),
        "slug": slug,
        "release_date": "2026-08-18",
        "model_creator": {"id": "c1", "name": creator, "color": "#000000"},
        "evaluations": {
            "artificial_analysis_intelligence_index": 32,
            "artificial_analysis_coding_index": None,
            "artificial_analysis_agentic_index": None,
            "artificial_analysis_legal_index": 39,
        },
        "pricing": {"price_1m_input_tokens": 1.4, "price_1m_output_tokens": 4.4},
        "performance": {
            "median_output_tokens_per_second": None,
            "median_time_to_first_token_seconds": None,
        },
        "performance_v3": {
            "mean_output_tokens_per_second": 62,
            "mean_time_to_first_token_seconds": 3.45,
            "mean_time_to_first_answer_token_seconds": 79.11,
        },
    }


class Pages:
    """Hands out one page per call, and can be told to fail a page."""

    def __init__(self, pages: list[list[dict[str, Any]]], fail_page: int | None = None) -> None:
        self.pages = pages
        self.fail_page = fail_page
        self.calls: list[tuple[str, dict[str, str] | None]] = []

    def get(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        params: dict[str, str] | None = None,
    ) -> HttpResponse:
        self.calls.append((url, params))
        page = int((params or {}).get("page", "1"))
        if page == self.fail_page:
            return HttpResponse(url=url, status=429, body={"error": "rate limited"})
        body = {
            "tier": "free",
            "pagination": {
                "page": page,
                "page_size": 200,
                "total_pages": len(self.pages),
                "has_more": page < len(self.pages),
            },
            "data": self.pages[page - 1],
        }
        return HttpResponse(url=url, status=200, body=body)

    def rate_limit(self) -> RateLimit:
        return RateLimit()


def _cfg(**options: Any) -> SourceConfig:
    return SourceConfig(name="aa_llm", options=options)


def test_every_page_is_read_and_the_free_list_is_the_default() -> None:
    http = Pages([[_row("glm-5-3", "Z AI")], [_row("kimi-k3", "Moonshot")]])
    result = AALLMSource().pull(_cfg(), http)

    assert result.ok
    assert [c[0] for c in http.calls] == [FREE_URL, FREE_URL]
    assert [c[1] for c in http.calls] == [{"page": "1"}, {"page": "2"}]
    assert len(result.models) == 2


def test_the_free_row_feeds_intelligence_price_and_speed() -> None:
    result = AALLMSource().pull(_cfg(), Pages([[_row("glm-5-3", "Z AI")]]))
    fields = {o.field: o.value for o in result.observations}

    assert fields["artificial_analysis_intelligence_index"] == 32
    assert fields["mean_output_tokens_per_second"] == 62
    assert fields["mean_time_to_first_token_seconds"] == 3.45
    # null in the free list, so not stored as a zero
    assert "artificial_analysis_coding_index" not in fields
    assert "median_output_tokens_per_second" not in fields
    price = result.prices[0]
    assert (price.input, price.output, price.source_url) == (1.4, 4.4, FREE_URL)


def test_a_paid_key_reads_the_full_list() -> None:
    http = Pages([[_row("glm-5-3", "Z AI")]])
    AALLMSource().pull(_cfg(tier="pro"), http)
    assert http.calls[0][0] == PRO_URL


def test_a_later_page_failing_keeps_the_first_and_fails_the_pull() -> None:
    http = Pages([[_row("glm-5-3", "Z AI")], [_row("kimi-k3", "Moonshot")]], fail_page=2)
    result = AALLMSource().pull(_cfg(), http)

    assert not result.ok
    assert len(result.models) == 1
    assert any("HTTP 429" in w and "page 2" in w for w in result.warnings)


def test_a_first_page_failing_is_a_failed_pull_with_nothing() -> None:
    result = AALLMSource().pull(_cfg(), Pages([[_row("glm-5-3", "Z AI")]], fail_page=1))
    assert not result.ok and result.models == []
