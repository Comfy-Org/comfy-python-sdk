"""``client.models.estimate(model, arguments)`` — price a call before running it.

Driven against the stub in ``conftest.py``, never a live deployment. What each
group here is for:

* the **route** — ``POST /v2/models/{provider}/{model}/estimate``, the model
  id split the same way ``run``/``schema`` split it, the native body sent
  verbatim, ``model_provider`` as the one optional query param, and no
  ``Idempotency-Key`` at all;
* the **four quote shapes** the spec declares — ``exact``, ``estimated``,
  ``free``, ``unknown`` — plus this route's own ``warnings``, read into the
  same ``CostEstimate`` :attr:`~comfy_sdk.model_requests.RequestHandle.estimate`
  exposes on a queued submit;
* a **malformed 200** failing the way the SDK fails on an unreadable response,
  rather than reading as a free or zero quote;
* the **typed Router errors** on ``422`` / ``403`` / ``401`` / ``404`` / ``429``,
  the same mapping ``run`` and ``submit`` get;
* that a failed attempt is **retried like a discovery read**, not like ``run``;
* and that the sync and async clients agree on all of it.
"""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from comfy_low.transport import DISCOVERY_TIMEOUT, model_estimate_request, parse_model_id
from comfy_sdk import AsyncComfy, Comfy
from comfy_sdk.exceptions import ComfyError, Unauthorized
from comfy_sdk.model_requests import CostEstimate, RouterWarning
from comfy_sdk.models import AsyncModels, Models
from comfy_sdk.retry import NO_RETRY, RetryPolicy
from comfy_sdk.router_exceptions import (
    InvalidInput,
    ModelNotFound,
    NotEnabled,
    RateLimited,
)

MODEL = "bfl/flux-2-pro"
ARGS = {"prompt": "a cat"}

EXACT_ESTIMATE = {
    "source": "exact",
    "currency": "USD",
    "amount": "0.04",
    "amount_cents": 4.0,
    "credits": 8.44,
    "provider": "bfl",
    "model": MODEL,
    "pricing_as_of": "2026-10-09T00:00:00Z",
}


def _client(**kw: Any) -> Comfy:
    return Comfy(api_key="comfyui-test-key", **kw)


# --- the route: model-id addressed, native body, no Idempotency-Key --------


def test_estimate_posts_to_the_estimate_route_under_the_model_id(server) -> None:
    with _client() as client:
        quote = client.models.estimate(MODEL, ARGS)

    assert server.state.last_estimate_path == "/v2/models/bfl/flux-2-pro/estimate"
    assert (server.state.last_estimate_provider, server.state.last_estimate_model) == (
        "bfl",
        "flux-2-pro",
    )
    # The partner model's own native input, with no Comfy-shaped envelope.
    assert server.state.last_estimate_body == ARGS
    assert "model" not in server.state.last_estimate_body
    assert isinstance(quote, CostEstimate)
    assert server.state.last_auth_header == "Bearer comfyui-test-key"


async def test_the_async_client_addresses_the_route_the_same_way(server) -> None:
    async with AsyncComfy(api_key="k-async") as client:
        quote = await client.models.estimate(MODEL, ARGS)

    assert server.state.last_estimate_path == "/v2/models/bfl/flux-2-pro/estimate"
    assert server.state.last_estimate_body == ARGS
    assert isinstance(quote, CostEstimate)
    assert server.state.last_auth_header == "Bearer k-async"


def test_model_provider_is_sent_only_when_given(server) -> None:
    with _client() as client:
        client.models.estimate(MODEL, ARGS)
    assert server.state.last_estimate_query == {}

    with _client() as client:
        client.models.estimate(MODEL, ARGS, model_provider="fal")
    assert server.state.last_estimate_query == {"model_provider": ["fal"]}
    assert (
        server.state.last_estimate_path == "/v2/models/bfl/flux-2-pro/estimate?model_provider=fal"
    )


def test_no_idempotency_key_is_ever_sent(server) -> None:
    # The route reserves none: nothing is dispatched or charged, so there is no
    # resend-safety question a key would exist to answer.
    with _client() as client:
        client.models.estimate(MODEL, ARGS)
    assert server.state.last_estimate_idempotency_key is None


def test_the_sans_io_request_builder_agrees_with_the_wire() -> None:
    path, body = model_estimate_request(MODEL, ARGS)
    assert path == "/v2/models/bfl/flux-2-pro/estimate"
    assert body == ARGS

    path, body = model_estimate_request(MODEL, ARGS, model_provider="fal")
    assert path == "/v2/models/bfl/flux-2-pro/estimate?model_provider=fal"


@pytest.mark.parametrize("bad", ["flux-2-pro", "bfl/flux/pro", "bfl/..", ""])
def test_a_malformed_model_id_is_refused_locally(server, bad: str) -> None:
    with pytest.raises(ValueError):
        parse_model_id(bad)
    with _client() as client:
        with pytest.raises(ValueError):
            client.models.estimate(bad, ARGS)
    assert server.state.estimate_count == 0


def test_estimate_defaults_to_the_discovery_timeout() -> None:
    import inspect

    for cls in (Models, AsyncModels):
        default = inspect.signature(cls.estimate).parameters["timeout"].default
        assert default is DISCOVERY_TIMEOUT
    assert isinstance(DISCOVERY_TIMEOUT, httpx.Timeout)


# --- the four quote shapes, plus this route's own warnings -----------------


def test_an_exact_quote_is_read(server) -> None:
    server.state.estimate_result = EXACT_ESTIMATE
    with _client() as client:
        quote = client.models.estimate(MODEL, ARGS)

    assert quote.is_exact and not quote.is_estimated and not quote.is_unknown
    assert quote.amount == "0.04"
    assert isinstance(quote.amount, str)
    assert quote.amount_cents == 4.0
    assert quote.credits == 8.44
    assert (quote.currency, quote.provider, quote.model) == ("USD", "bfl", MODEL)
    assert quote.pricing_as_of == "2026-10-09T00:00:00Z"
    assert quote.min_amount is None and quote.reason is None
    assert quote.raw == EXACT_ESTIMATE


def test_an_estimated_range_carries_no_amount(server) -> None:
    server.state.estimate_result = {
        **{k: v for k, v in EXACT_ESTIMATE.items() if k not in ("amount", "amount_cents")},
        "source": "estimated",
        "min_amount": "0.02",
        "max_amount": "0.08",
        "min_amount_cents": 2.0,
        "max_amount_cents": 8,
    }
    with _client() as client:
        quote = client.models.estimate(MODEL, ARGS)

    assert quote.is_estimated and not quote.is_exact and not quote.is_unknown
    assert quote.amount is None
    assert (quote.min_amount, quote.max_amount) == ("0.02", "0.08")
    assert (quote.min_amount_cents, quote.max_amount_cents) == (2.0, 8.0)


def test_a_free_quote_carries_amount_zero(server) -> None:
    server.state.estimate_result = {
        **{k: v for k, v in EXACT_ESTIMATE.items() if k not in ("amount_cents", "credits")},
        "source": "free",
        "amount": "0",
    }
    with _client() as client:
        quote = client.models.estimate(MODEL, ARGS)

    assert quote.is_free and not quote.is_exact and not quote.is_estimated
    assert quote.amount == "0"


def test_an_unknown_quote_carries_a_reason_and_no_figure(server) -> None:
    server.state.estimate_result = {
        "source": "unknown",
        "reason": "not_quotable",
        "currency": "USD",
        "provider": "bfl",
        "model": MODEL,
        "pricing_as_of": "2026-10-09T00:00:00Z",
    }
    with _client() as client:
        quote = client.models.estimate(MODEL, ARGS)

    assert quote.is_unknown and not quote.is_exact and not quote.is_estimated
    assert quote.reason == "not_quotable"
    assert quote.amount is None


def test_an_absent_amount_never_reads_as_free(server) -> None:
    # The one rule every quote shape has to honour: `is_free` is the only
    # thing that means free. An `unknown` quote carries no `amount` at all,
    # and that must never be mistaken for a free one.
    server.state.estimate_result = {
        "source": "unknown",
        "reason": "pricing_unavailable",
        "currency": "USD",
        "provider": "bfl",
        "model": MODEL,
        "pricing_as_of": "2026-10-09T00:00:00Z",
    }
    with _client() as client:
        quote = client.models.estimate(MODEL, ARGS)
    assert quote.amount is None
    assert not quote.is_free


def test_warnings_on_this_route_are_always_populated_when_present(server) -> None:
    # Unlike the queued submit, whose `estimate` object never carries
    # `warnings` (Router sets them beside it instead), this route sets them on
    # the quote itself.
    note = {"code": "setting_conflict", "field": "body.duration", "message": "ignored"}
    server.state.estimate_result = {**EXACT_ESTIMATE, "warnings": [note]}
    with _client() as client:
        quote = client.models.estimate(MODEL, ARGS)

    assert quote.warnings == (RouterWarning(**note),)


def test_warning_text_is_made_safe_to_print_and_bounded(server) -> None:
    note = {
        "code": "setting_conflict",
        "field": "body.duration",
        "message": "\x1b[31mignored\n" + "x" * 5000,
    }
    blank = {**note, "message": "\x00"}
    server.state.estimate_result = {**EXACT_ESTIMATE, "warnings": [note, blank]}
    with _client() as client:
        quote = client.models.estimate(MODEL, ARGS)

    (warning,) = quote.warnings
    assert warning.message.startswith("[31mignored xxx")
    assert warning.message.isprintable()
    assert len(warning.message) == 1024
    assert quote.raw["warnings"] == [note, blank]


def test_no_warnings_on_the_response_is_an_empty_tuple(server) -> None:
    with _client() as client:
        quote = client.models.estimate(MODEL, ARGS)
    assert quote.warnings == ()


async def test_the_async_client_reads_the_same_shapes(server) -> None:
    server.state.estimate_result = EXACT_ESTIMATE
    async with AsyncComfy(api_key="k") as client:
        quote = await client.models.estimate(MODEL, ARGS)
    assert quote.is_exact
    assert quote.amount == "0.04"


# --- a 200 that is not a readable quote -------------------------------------


@pytest.mark.parametrize(
    "malformed",
    [
        {"not": "a quote"},
        {**EXACT_ESTIMATE, "source": 5},
        {**EXACT_ESTIMATE, "pricing_as_of": None},
        {key: value for key, value in EXACT_ESTIMATE.items() if key != "amount"},
        [EXACT_ESTIMATE],
        "nope",
    ],
)
def test_a_malformed_200_fails_rather_than_reading_as_a_free_quote(server, malformed: Any) -> None:
    server.state.estimate_result = malformed
    with _client() as client:
        with pytest.raises(ComfyError) as excinfo:
            client.models.estimate(MODEL, ARGS)
    assert excinfo.value.code == "invalid_response"


async def test_an_unreadable_quote_keeps_the_request_id(server) -> None:
    server.state.estimate_result = {}
    with _client() as client:
        with pytest.raises(ComfyError) as sync_error:
            client.models.estimate(MODEL, ARGS)
    async with AsyncComfy(api_key="k") as aclient:
        with pytest.raises(ComfyError) as async_error:
            await aclient.models.estimate(MODEL, ARGS)
    for error in (sync_error.value, async_error.value):
        assert error.code == "invalid_response"
        assert error.http_status == 200
        assert error.request_id == "req_estimate_01"


# --- the typed Router errors -------------------------------------------------


def test_a_per_field_validation_failure_raises_invalid_input(server) -> None:
    detail = [
        {
            "loc": ["body", "steps"],
            "msg": "ensure this value is less than or equal to 8",
            "type": "less_than_equal",
            "ctx": {"limit_value": 8},
            "input": 50,
        }
    ]
    server.state.estimate_validation_detail = detail
    with _client(retry=NO_RETRY) as client:
        with pytest.raises(InvalidInput) as excinfo:
            client.models.estimate(MODEL, ARGS)
    assert excinfo.value.http_status == 422
    assert len(excinfo.value.errors) == 1
    assert excinfo.value.errors[0].loc == ("body", "steps")


def test_not_enabled_is_the_typed_error_either_way(server) -> None:
    # 403 `not_enabled` means the deployment switched estimates off, OR that
    # this particular model cannot run yet -- `.detail` is what tells them
    # apart, but either way the SDK types it the same.
    server.state.estimate_error = (403, "not_enabled")
    with _client(retry=NO_RETRY) as client:
        with pytest.raises(NotEnabled) as excinfo:
            client.models.estimate(MODEL, ARGS)
    assert excinfo.value.http_status == 403
    assert excinfo.value.error_type == "not_enabled"


def test_unauthorized_is_the_typed_error(server) -> None:
    server.state.estimate_error = (401, "unauthorized")
    with _client(retry=NO_RETRY) as client:
        with pytest.raises(Unauthorized):
            client.models.estimate(MODEL, ARGS)


def test_model_not_found_is_the_typed_error(server) -> None:
    server.state.estimate_error = (404, "model_not_found")
    with _client(retry=NO_RETRY) as client:
        with pytest.raises(ModelNotFound) as excinfo:
            client.models.estimate(MODEL, ARGS)
    assert excinfo.value.http_status == 404


def test_rate_limited_is_the_typed_error(server) -> None:
    server.state.estimate_error = (429, "rate_limited")
    with _client(retry=NO_RETRY) as client:
        with pytest.raises(RateLimited):
            client.models.estimate(MODEL, ARGS)


def test_an_unauthenticated_call_is_refused_before_it_is_typed(server) -> None:
    # The stub's own gate, ahead of any Router shape: no key at all.
    server.state.require_auth = True
    with Comfy() as client:
        with pytest.raises(Unauthorized):
            client.models.estimate(MODEL, ARGS)


# --- retrying an estimate is always safe ------------------------------------


def test_a_transient_failure_is_retried_like_a_discovery_read(server, monkeypatch) -> None:
    # A bare 503 is normally only retried with `retry_possibly_in_flight=True`
    # (there is no key whose fate is ambiguous on `run`), but a discovery-style
    # read opts into that unconditionally -- and this route is safe to retry
    # the very same way, since nothing it does is ever billed.
    monkeypatch.setattr("comfy_sdk.model_catalog.time.sleep", lambda _s: None)
    server.state.estimate_fail_times = 1
    with Comfy() as client:
        quote = client.models.estimate(MODEL, ARGS)
    assert quote.is_exact
    assert server.state.estimate_count == 2


async def test_the_async_client_retries_the_same_way(server, monkeypatch) -> None:
    async def _no_sleep(_delay: float) -> None:
        return None

    monkeypatch.setattr("comfy_sdk.model_catalog.asyncio.sleep", _no_sleep)
    server.state.estimate_fail_times = 1
    async with AsyncComfy() as client:
        quote = await client.models.estimate(MODEL, ARGS)
    assert quote.is_exact
    assert server.state.estimate_count == 2


@pytest.mark.parametrize(
    "answer", [(504, "deadline_exceeded"), (409, "concurrency_limit_exceeded")]
)
async def test_the_collect_budget_never_applies_to_an_estimate(
    server, monkeypatch, answer: tuple[int, str]
) -> None:
    # Both answers carry `Retry-After`, so on a run they are resent under
    # `collect_max_elapsed`. An estimate has no generation to collect: once
    # the ordinary budget is spent it stops, however large the collect budget
    # is. The budget is tiny rather than zero, which would disable retries.
    async def _no_sleep(_delay: float) -> None:
        return None

    monkeypatch.setattr("comfy_sdk.model_catalog.time.sleep", lambda _s: None)
    monkeypatch.setattr("comfy_sdk.model_catalog.asyncio.sleep", _no_sleep)
    server.state.estimate_transient_error = answer
    policy = RetryPolicy(max_elapsed=1e-6, collect_max_elapsed=1200.0)

    server.state.estimate_fail_times = 1
    with _client(retry=policy) as client:
        with pytest.raises(ComfyError) as sync_error:
            client.models.estimate(MODEL, ARGS)
    assert sync_error.value.http_status == answer[0]
    assert server.state.estimate_count == 1

    server.state.estimate_fail_times = 1
    async with AsyncComfy(api_key="k", retry=policy) as aclient:
        with pytest.raises(ComfyError) as async_error:
            await aclient.models.estimate(MODEL, ARGS)
    assert async_error.value.http_status == answer[0]
    assert server.state.estimate_count == 2


@pytest.mark.parametrize(
    "answer", [(504, "deadline_exceeded"), (409, "concurrency_limit_exceeded")]
)
def test_those_answers_are_still_retried_within_the_ordinary_budget(
    server, monkeypatch, answer: tuple[int, str]
) -> None:
    monkeypatch.setattr("comfy_sdk.model_catalog.time.sleep", lambda _s: None)
    server.state.estimate_transient_error = answer
    server.state.estimate_fail_times = 1
    with _client() as client:
        assert client.models.estimate(MODEL, ARGS).is_exact
    assert server.state.estimate_count == 2
