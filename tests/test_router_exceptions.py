"""The router exception hierarchy, raised and caught from stubbed error responses.

Each case builds the response the router would actually send -- status, headers,
decoded JSON body -- hands it to ``error_from_response``, raises the result, and
catches it by name. That is the contract a caller depends on, so it is the thing
under test rather than the lookup table on its own.
"""

from __future__ import annotations

from dataclasses import FrozenInstanceError
from typing import Any

import pytest

from comfy_sdk import AsyncComfy, Comfy
from comfy_sdk.exceptions import ComfyError
from comfy_sdk.retry import NO_RETRY
from comfy_sdk.router_exceptions import (
    ERROR_TYPE_HEADER,
    REQUEST_ID_HEADER,
    ROUTER_ERROR_TYPES,
    ROUTER_EXCEPTIONS,
    BudgetCheckUnavailable,
    BudgetExceeded,
    ByokCredentialRejected,
    Cancelled,
    ClientDisconnected,
    ConcurrencyLimitExceeded,
    ContentPolicyViolation,
    DeadlineExceeded,
    Forbidden,
    InsufficientCredits,
    InternalError,
    InvalidInput,
    ModelNotFound,
    NoOutput,
    NotEnabled,
    PersistOutputsForbidden,
    PersistOutputsSaveFailed,
    ProviderError,
    ProviderTimeout,
    QueueBacklogFull,
    QueueTimeout,
    RateLimited,
    RequestNotFound,
    ResultExpired,
    RouterError,
    ServiceUnavailable,
    SpendBudgetDetail,
    Unauthorized,
    ValidationErrorDetail,
    error_from_completion,
    error_from_response,
    exception_for,
)

REQUEST_ID = "6f1a1a6e-6a53-4a5f-9d3a-2b3b0a1f9c21"

# (error_type, the status the router returns with it, the class it must raise).
# The statuses are part of the case on purpose: they document the pairing a
# retry policy keys on (502 provider_error vs 504 provider_timeout), and the
# four status collisions the widened set introduced -- 403 forbidden vs
# not_enabled (and, since, persist_outputs_forbidden), 429
# concurrency_limit_exceeded vs rate_limited (and, since, queue_backlog_full), 504
# provider_timeout vs deadline_exceeded, 500 internal_error vs the 503
# service_unavailable it is deliberately NOT merged with.
CASES: list[tuple[str, int, type[RouterError]]] = [
    ("invalid_input", 400, InvalidInput),
    ("content_policy_violation", 400, ContentPolicyViolation),
    ("provider_error", 502, ProviderError),
    ("provider_timeout", 504, ProviderTimeout),
    ("insufficient_credits", 402, InsufficientCredits),
    ("budget_exceeded", 402, BudgetExceeded),
    ("budget_check_unavailable", 503, BudgetCheckUnavailable),
    ("model_not_found", 404, ModelNotFound),
    ("unauthorized", 401, Unauthorized),
    ("forbidden", 403, Forbidden),
    ("concurrency_limit_exceeded", 429, ConcurrencyLimitExceeded),
    ("client_disconnected", 499, ClientDisconnected),
    ("internal_error", 500, InternalError),
    ("deadline_exceeded", 504, DeadlineExceeded),
    ("not_enabled", 403, NotEnabled),
    ("service_unavailable", 503, ServiceUnavailable),
    ("rate_limited", 429, RateLimited),
    ("cancelled", 409, Cancelled),
    ("queue_timeout", 504, QueueTimeout),
    ("request_not_found", 404, RequestNotFound),
    ("queue_backlog_full", 429, QueueBacklogFull),
    ("result_expired", 410, ResultExpired),
    ("byok_credential_rejected", 401, ByokCredentialRejected),
    ("no_output", 502, NoOutput),
    ("persist_outputs_forbidden", 403, PersistOutputsForbidden),
    # No failing status of its own: the contract reports it only on a lookup of
    # a run that was answered 200, so the 200 here is the lookup's.
    ("persist_outputs_save_failed", 200, PersistOutputsSaveFailed),
]

# Deliberately not in the set this SDK version knows: a later milestone adds it,
# and until then it must arrive as the base class rather than crash a client.
# `cancelled` and `queue_timeout` used to sit here too; the vendored Router spec
# now declares them (x-comfy-error-types), so they are typed above rather than
# deferred -- a bucket in the contract is one the SDK types.
DEFERRED_ERROR_TYPES = ["file_download_error"]


def stub_error_response(
    error_type: str | None,
    status: int,
    *,
    detail: Any = "Something went wrong.",
    request_id: str | None = REQUEST_ID,
) -> tuple[int, dict[str, str], dict[str, Any]]:
    """A router error response: the two headers plus the request-level body."""
    headers = {}
    if error_type is not None:
        headers[ERROR_TYPE_HEADER] = error_type
    if request_id is not None:
        headers[REQUEST_ID_HEADER] = request_id

    body: dict[str, Any] = {"detail": detail}
    if error_type is not None:
        body["error_type"] = error_type
    return status, headers, body


# -- one class per error_type, raised and caught -----------------------------


@pytest.mark.parametrize(("error_type", "status", "expected"), CASES)
def test_each_error_type_raises_and_catches_its_own_class(
    error_type: str, status: int, expected: type[RouterError]
) -> None:
    status, headers, body = stub_error_response(error_type, status)

    with pytest.raises(expected) as caught:
        raise error_from_response(status, headers, body)

    exc = caught.value
    assert exc.error_type == error_type
    assert exc.http_status == status
    assert exc.detail == "Something went wrong."
    assert str(exc) == "Something went wrong."


@pytest.mark.parametrize(("error_type", "status", "expected"), CASES)
def test_every_class_is_catchable_as_the_router_base(
    error_type: str, status: int, expected: type[RouterError]
) -> None:
    status, headers, body = stub_error_response(error_type, status)

    with pytest.raises(RouterError) as caught:
        raise error_from_response(status, headers, body)

    assert type(caught.value) is expected


def test_the_router_base_is_a_comfy_error() -> None:
    # A caller who wants everything the SDK can raise keeps one except clause.
    assert issubclass(RouterError, ComfyError)


def test_the_closed_set_is_exactly_the_declared_error_types() -> None:
    assert list(ROUTER_ERROR_TYPES) == [error_type for error_type, _, _ in CASES]
    assert len(ROUTER_EXCEPTIONS) == len(ROUTER_ERROR_TYPES)


@pytest.mark.parametrize("error_type", DEFERRED_ERROR_TYPES)
def test_deferred_error_types_are_not_in_the_closed_set(error_type: str) -> None:
    # Adding one is a decision someone makes on purpose, not a constant that
    # quietly widens a set two SDKs generate from.
    assert error_type not in ROUTER_ERROR_TYPES


def test_class_names_are_the_pascal_case_of_the_wire_value() -> None:
    # The naming rule is what keeps this list and the TypeScript SDK's identical
    # without either side maintaining a second table.
    for cls in ROUTER_EXCEPTIONS:
        expected = "".join(part.capitalize() for part in cls.error_type.split("_"))
        assert cls.__name__ == expected


# -- forward compatibility ---------------------------------------------------


@pytest.mark.parametrize("error_type", [*DEFERRED_ERROR_TYPES, "something_invented_later"])
def test_an_unrecognised_error_type_raises_the_base_class(error_type: str) -> None:
    status, headers, body = stub_error_response(error_type, 500)

    with pytest.raises(RouterError) as caught:
        raise error_from_response(status, headers, body)

    # Base class, not a crash, and the raw value survives for the caller to log.
    assert type(caught.value) is RouterError
    assert caught.value.error_type == error_type
    assert caught.value.request_id == REQUEST_ID


def test_exception_for_maps_known_and_unknown_values() -> None:
    assert exception_for("content_policy_violation") is ContentPolicyViolation
    assert exception_for("file_download_error") is RouterError
    assert exception_for(None) is RouterError


# -- the request id is on every exception ------------------------------------


@pytest.mark.parametrize(("error_type", "status", "expected"), CASES)
def test_the_request_id_is_attached_to_every_exception(
    error_type: str, status: int, expected: type[RouterError]
) -> None:
    status, headers, body = stub_error_response(error_type, status)
    assert error_from_response(status, headers, body).request_id == REQUEST_ID


def test_the_request_id_header_is_matched_case_insensitively() -> None:
    # Header names are case-insensitive on the wire, and an httpx.Headers is not
    # the only mapping this is handed.
    exc = error_from_response(
        403,
        {"x-comfy-request-id": REQUEST_ID, "x-comfy-error-type": "forbidden"},
        {"detail": "No access.", "error_type": "forbidden"},
    )
    assert isinstance(exc, Forbidden)
    assert exc.request_id == REQUEST_ID


def test_a_missing_request_id_is_none_rather_than_an_error() -> None:
    status, headers, body = stub_error_response("forbidden", 403, request_id=None)
    assert error_from_response(status, headers, body).request_id is None


def test_a_body_without_code_has_no_refusal_code() -> None:
    status, headers, body = stub_error_response("forbidden", 403)
    assert "code" not in body
    assert error_from_response(status, headers, body).refusal_code is None
    assert error_from_response(503, {}, None).refusal_code is None


def test_a_string_code_in_the_body_is_the_refusal_code() -> None:
    status, headers, body = stub_error_response("concurrency_limit_exceeded", 429)
    body = {**body, "code": "router.realtime.session_already_live"}
    exc = error_from_response(status, headers, body)
    assert isinstance(exc, ConcurrencyLimitExceeded)
    assert exc.refusal_code == "router.realtime.session_already_live"
    assert exc.error_type == "concurrency_limit_exceeded"


@pytest.mark.parametrize("code", [7, None, "", "  ", ["x"]])
def test_a_non_string_or_blank_code_is_no_refusal_code(code: Any) -> None:
    status, headers, body = stub_error_response("forbidden", 403)
    assert error_from_response(status, headers, {**body, "code": code}).refusal_code is None


# -- the 422: structured detail[] entries ------------------------------------

VALIDATION_BODY: dict[str, Any] = {
    "detail": [
        {
            "loc": ["body", "image_url"],
            "msg": "image is smaller than the model's minimum",
            "type": "image_too_small",
            "ctx": {"min_width": 512},
            "input": "https://example.com/tiny.png",
        },
        {
            "loc": ["body", "images", 0],
            "msg": "field required",
            "type": "missing",
        },
    ]
}


def test_validation_detail_entries_are_readable_as_data() -> None:
    # The per-field branch a caller writes has to survive: loc, msg, type and
    # ctx are attributes, not substrings of the message.
    exc = error_from_response(
        422,
        {ERROR_TYPE_HEADER: "invalid_input", REQUEST_ID_HEADER: REQUEST_ID},
        VALIDATION_BODY,
    )

    assert isinstance(exc, InvalidInput)
    assert len(exc.errors) == 2

    first, second = exc.errors
    assert first == ValidationErrorDetail(
        loc=("body", "image_url"),
        msg="image is smaller than the model's minimum",
        type="image_too_small",
        ctx={"min_width": 512},
        input="https://example.com/tiny.png",
    )
    assert first.ctx is not None and first.ctx["min_width"] == 512
    assert first.location == "body.image_url"

    assert second.loc == ("body", "images", 0)  # an integer index stays an int
    assert second.type == "missing"
    assert second.ctx is None and second.input is None
    assert second.location == "body.images.0"


def test_the_validation_message_summarises_without_replacing_the_entries() -> None:
    exc = error_from_response(422, {ERROR_TYPE_HEADER: "invalid_input"}, VALIDATION_BODY)

    assert str(exc) == (
        "body.image_url: image is smaller than the model's minimum; body.images.0: field required"
    )
    assert [e.type for e in exc.errors] == ["image_too_small", "missing"]


def test_the_422_bucket_is_read_off_the_header_the_body_does_not_carry_one() -> None:
    # The per-field body has no error_type field at all, so the header is the
    # only place the bucket appears.
    assert "error_type" not in VALIDATION_BODY
    exc = error_from_response(422, {ERROR_TYPE_HEADER: "invalid_input"}, VALIDATION_BODY)
    assert type(exc) is InvalidInput


def test_a_request_level_failure_carries_no_detail_entries() -> None:
    status, headers, body = stub_error_response("forbidden", 403)
    assert error_from_response(status, headers, body).errors == ()


# -- where the bucket is read from -------------------------------------------


def test_the_header_wins_over_the_body() -> None:
    # One value is written to both by the server, so they cannot normally
    # disagree; if they ever do, the header is the one the contract calls
    # authoritative and the only one the 422 has.
    exc = error_from_response(
        400,
        {ERROR_TYPE_HEADER: "content_policy_violation"},
        {"detail": "Refused.", "error_type": "invalid_input"},
    )
    assert type(exc) is ContentPolicyViolation


def test_the_body_is_used_when_the_header_is_absent() -> None:
    exc = error_from_response(
        402, {}, {"detail": "No credits.", "error_type": "insufficient_credits"}
    )
    assert type(exc) is InsufficientCredits
    assert exc.detail == "No credits."


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (401, Unauthorized),
        (402, InsufficientCredits),
        (403, Forbidden),
        (404, ModelNotFound),
        (429, ConcurrencyLimitExceeded),
        (499, ClientDisconnected),
        (502, ProviderError),
        (504, ProviderTimeout),
    ],
)
def test_a_response_with_no_bucket_falls_back_to_the_status(
    status: int, expected: type[RouterError]
) -> None:
    # A proxy or gateway that rejects the call before it reaches the router
    # answers with a status and none of the router's headers; `except
    # Unauthorized` should still fire for a rejected key.
    exc = error_from_response(status, {}, None)
    assert type(exc) is expected
    assert exc.detail == f"HTTP {status}"


@pytest.mark.parametrize("status", [400, 422, 503])
def test_an_ambiguous_status_with_no_bucket_stays_the_base_class(status: int) -> None:
    # 400 is either invalid_input or content_policy_violation, and those differ
    # in whether a retry can ever succeed -- guessing would tell a caller to
    # retry a deterministic refusal. 422 is pinned to no bucket at all. 503 is
    # the same shape of problem one layer out: an intermediary's bare 503 says
    # nothing about whether the request ever reached the router, and only the
    # router's own `service_unavailable` is the bucket the contract says clears
    # on its own.
    exc = error_from_response(status, {}, None)
    assert type(exc) is RouterError
    assert exc.error_type == ""


# -- the buckets that share a status with an older one -----------------------


def test_a_not_enabled_403_is_not_the_forbidden_403() -> None:
    # The refusal every caller sees until the rollout reaches them. `forbidden`
    # is an entitlement decision about the caller; this is a state of the
    # rollout, and a caller that cannot tell them apart cannot tell "ask for
    # access" from "wait".
    exc = error_from_response(
        403,
        {ERROR_TYPE_HEADER: "not_enabled", REQUEST_ID_HEADER: REQUEST_ID},
        {
            "detail": "Comfy Router is not switched on for this caller yet.",
            "error_type": "not_enabled",
        },
    )
    assert type(exc) is NotEnabled
    assert not isinstance(exc, Forbidden)
    assert exc.detail == "Comfy Router is not switched on for this caller yet."
    assert exc.request_id == REQUEST_ID
    assert exc.http_status == 403


def test_a_header_less_403_is_still_the_forbidden_403() -> None:
    # Adding `not_enabled` must not make the status fallback ambiguous: the
    # router repeats the bucket on the header on every error it sends, so a
    # 403 without one is an intermediary's, and `forbidden` stays the reading.
    exc = error_from_response(403, {}, None)
    assert type(exc) is Forbidden


def test_a_service_unavailable_503_is_its_own_bucket_not_internal_error() -> None:
    exc = error_from_response(
        503,
        {ERROR_TYPE_HEADER: "service_unavailable", REQUEST_ID_HEADER: REQUEST_ID},
        {"detail": "A dependency is briefly unavailable.", "error_type": "service_unavailable"},
    )
    assert type(exc) is ServiceUnavailable
    assert not isinstance(exc, InternalError)
    assert exc.detail == "A dependency is briefly unavailable."
    assert exc.request_id == REQUEST_ID


def test_a_deadline_exceeded_504_is_not_the_provider_timeout_504() -> None:
    # Same status, opposite cause: one says the partner ran out of time, the
    # other says Comfy stopped holding the connection.
    exc = error_from_response(
        504,
        {ERROR_TYPE_HEADER: "deadline_exceeded"},
        {"detail": "Comfy stopped waiting.", "error_type": "deadline_exceeded"},
    )
    assert type(exc) is DeadlineExceeded
    assert type(error_from_response(504, {}, None)) is ProviderTimeout


def test_a_rate_limited_429_is_not_the_concurrency_429() -> None:
    # One clears when the caller's own in-flight call finishes; nothing the
    # caller does drains the other early.
    exc = error_from_response(
        429,
        {ERROR_TYPE_HEADER: "rate_limited"},
        {"detail": "10 requests per minute.", "error_type": "rate_limited"},
    )
    assert type(exc) is RateLimited
    assert type(error_from_response(429, {}, None)) is ConcurrencyLimitExceeded


def test_a_queue_backlog_full_429_is_not_the_concurrency_429() -> None:
    # The queue parks a submit at the in-flight limit; this is the separate
    # bound on how many a caller may leave waiting, and it clears only as the
    # caller's own queued requests finish -- not when one sync call returns.
    exc = error_from_response(
        429,
        {ERROR_TYPE_HEADER: "queue_backlog_full"},
        {"detail": "Too many queued requests.", "error_type": "queue_backlog_full"},
    )
    assert type(exc) is QueueBacklogFull
    assert not isinstance(exc, ConcurrencyLimitExceeded)
    # A bare 429 from an intermediary still reads as plain throttling: the
    # backlog bound is Router's own claim, which a proxy cannot be making.
    assert type(error_from_response(429, {}, None)) is ConcurrencyLimitExceeded


# -- never crash the client on a malformed response --------------------------


@pytest.mark.parametrize(
    "body",
    [
        None,
        "<html>502 Bad Gateway</html>",
        b"",
        [],
        {},
        {"detail": None},
        {"detail": 42},
        {"detail": []},
        {"detail": ["not an object", None, 7]},
        {"detail": [{}]},
        {"detail": [{"loc": "body", "msg": None, "type": 3, "ctx": "nope"}]},
        {"error_type": 7, "detail": {"nested": "object"}},
    ],
)
def test_a_malformed_body_degrades_instead_of_raising(body: Any) -> None:
    exc = error_from_response(500, {REQUEST_ID_HEADER: REQUEST_ID}, body)
    assert isinstance(exc, RouterError)
    assert exc.request_id == REQUEST_ID
    assert isinstance(exc.detail, str) and exc.detail
    for entry in exc.errors:
        assert isinstance(entry, ValidationErrorDetail)
        assert isinstance(entry.msg, str)
        assert isinstance(entry.type, str)


def test_a_malformed_entry_keeps_the_fields_that_did_arrive() -> None:
    exc = error_from_response(
        422,
        {ERROR_TYPE_HEADER: "invalid_input"},
        {"detail": [{"msg": "field required", "type": "missing", "loc": None}]},
    )
    entry = exc.errors[0]
    assert entry.msg == "field required"
    assert entry.type == "missing"
    assert entry.loc == ()


def test_an_empty_header_value_is_treated_as_absent() -> None:
    exc = error_from_response(403, {ERROR_TYPE_HEADER: "  ", REQUEST_ID_HEADER: " "}, None)
    assert type(exc) is Forbidden  # from the status fallback, not the blank header
    assert exc.request_id is None


def test_no_headers_at_all_still_produces_an_exception() -> None:
    exc = error_from_response(500, None, None)
    assert type(exc) is RouterError
    assert exc.request_id is None
    assert exc.http_status == 500


# -- the shared names are ONE hierarchy, not two -----------------------------


def test_the_shared_names_are_the_workflow_surface_classes() -> None:
    # These three buckets are spelled identically by both surfaces, and both
    # modules export them -- so they have to be the same class object. They
    # were not, and that is the whole of the defect this asserts against: the
    # class `to_sdk_error` raised for a router refusal was the `exceptions`
    # one, which did not descend from `RouterError`, so the broad catch every
    # careful caller writes fired for none of them.
    #
    # `tests/test_exception_modules.py` is the general form of this -- it
    # enumerates both modules rather than naming three classes. This stays
    # because these three are the ones that actually collided.
    from comfy_sdk import exceptions as workflow_exceptions

    for router_cls, workflow_cls in (
        (Unauthorized, workflow_exceptions.Unauthorized),
        (Forbidden, workflow_exceptions.Forbidden),
        (InsufficientCredits, workflow_exceptions.InsufficientCredits),
    ):
        assert router_cls is workflow_cls
        assert issubclass(router_cls, RouterError)


# -- Retry-After survives onto the exception ---------------------------------
#
# Not a cosmetic attribute: `RetryPolicy.should_retry` decides a 429 with
# `retry_after_of(exc) is not None`, so a router error that dropped the header
# would make the 429 branch permanently False -- and the throttled buckets are
# the ones the default policy exists to retry. These assert the wiring end to
# end rather than just the parse.


@pytest.mark.parametrize("error_type", ["rate_limited", "concurrency_limit_exceeded"])
def test_retry_after_is_preserved_on_the_throttled_buckets(error_type: str) -> None:
    status, headers, body = stub_error_response(error_type, 429)
    exc = error_from_response(status, {**headers, "Retry-After": "30"}, body)
    assert exc.retry_after == 30


def test_retry_after_is_preserved_on_a_deadline_exceeded_504() -> None:
    # The bucket whose contract tells the caller to retry with the SAME key and
    # whose Retry-After says when. The default policy makes that retry, so the
    # header being dropped here would silently disable it.
    from comfy_sdk.retry import RetryPolicy

    status, headers, body = stub_error_response("deadline_exceeded", 504)
    exc = error_from_response(status, {**headers, "Retry-After": "5"}, body)
    assert isinstance(exc, DeadlineExceeded)
    assert exc.retry_after == 5
    assert RetryPolicy().should_retry(exc) is True
    # ...and without the pace there is no generation to collect, so it is not.
    unpaced = error_from_response(status, headers, body)
    assert RetryPolicy().should_retry(unpaced) is False


def test_the_retry_after_header_is_matched_case_insensitively() -> None:
    exc = error_from_response(
        429, {"retry-after": "12", "x-comfy-error-type": "rate_limited"}, None
    )
    assert isinstance(exc, RateLimited)
    assert exc.retry_after == 12


@pytest.mark.parametrize("raw", ["", "   ", "soon", "Wed, 21 Oct 2015 07:28:00 GMT", "1.5", "-3"])
def test_an_unusable_retry_after_is_absent_rather_than_trusted(raw: str) -> None:
    # Including the HTTP-date form the RFC permits: it is deliberately not
    # parsed here (guessing at clock skew is worse than the local backoff
    # schedule), and a negative value would otherwise be waited on.
    exc = error_from_response(429, {ERROR_TYPE_HEADER: "rate_limited", "Retry-After": raw}, None)
    assert exc.retry_after is None


def test_no_retry_after_header_is_none() -> None:
    status, headers, body = stub_error_response("rate_limited", 429)
    assert error_from_response(status, headers, body).retry_after is None


def test_the_default_policy_retries_a_throttled_bucket_that_named_a_pace() -> None:
    # The end-to-end property the parse exists for. Without the header the 429
    # is not asking to be asked again, so the same policy declines it.
    from comfy_sdk.retry import RetryPolicy

    policy = RetryPolicy()
    paced = error_from_response(429, {ERROR_TYPE_HEADER: "rate_limited", "Retry-After": "7"}, None)
    unpaced = error_from_response(429, {ERROR_TYPE_HEADER: "rate_limited"}, None)

    assert isinstance(paced, RateLimited)
    assert policy.should_retry(paced) is True
    assert policy.should_retry(unpaced) is False


def test_the_location_rendering_is_shared_with_the_summariser() -> None:
    """`.location` and the summary must never disagree about a field's name."""
    from comfy_low.errors import summarise_detail
    from comfy_sdk.router_exceptions import _detail_from

    # A non-scalar `loc` member is dropped by both, so neither renders a repr.
    entry = {"loc": ["body", ["a", "b"], 0], "msg": "bad"}
    assert _detail_from(entry).location == "body.0"
    assert summarise_detail([entry]) == "body.0: bad"


# --- the string `detail` form is reduced, not merely stripped ---
#
# A request-level `detail` is a string the server, a proxy or a provider chose,
# and it becomes both `.detail` and `str(exc)`. It used to reach them verbatim.

#: Every category the reduction exists for, plus enough padding to flood a log
#: line: an ANSI colour sequence, a newline, a right-to-left override, a NUL.
HOSTILE = "\x1b[31mBAD\x1b[0m\n\u202ereversed\x00" + "x" * 10_000


def _assert_bounded_and_printable(text: str) -> None:
    """``text`` is one printable line no longer than the excerpt limit."""
    import unicodedata

    from comfy_low.errors import _BODY_EXCERPT_LIMIT

    assert "\n" not in text
    assert "\x1b" not in text
    assert "\u202e" not in text
    assert len(text) <= _BODY_EXCERPT_LIMIT
    assert all(unicodedata.category(ch) not in {"Cc", "Cf", "Co", "Cs"} for ch in text)


@pytest.mark.parametrize(
    "build",
    [
        pytest.param(
            lambda detail: error_from_response(
                502, {ERROR_TYPE_HEADER: "provider_error"}, {"detail": detail}
            ),
            id="from-response",
        ),
        pytest.param(
            lambda detail: error_from_completion(
                {"status": "COMPLETED", "error_type": "provider_error", "detail": detail},
                request_id="req_1",
            ),
            id="from-completion",
        ),
    ],
)
def test_a_hostile_string_detail_is_bounded_and_printable(build: Any) -> None:
    from comfy_low.errors import _BODY_EXCERPT_LIMIT

    exc = build(HOSTILE)

    assert isinstance(exc, ProviderError)
    _assert_bounded_and_printable(exc.detail)
    _assert_bounded_and_printable(str(exc))
    # Exactly the cap: the padding is long enough that a reduction stopping
    # short of it would still satisfy the bound above.
    assert len(exc.detail) == _BODY_EXCERPT_LIMIT


@pytest.mark.parametrize(
    ("build", "expected"),
    [
        pytest.param(
            lambda detail: error_from_response(
                502, {ERROR_TYPE_HEADER: "provider_error"}, {"detail": detail}
            ),
            "HTTP 502",
            id="from-response",
        ),
        pytest.param(
            lambda detail: error_from_completion(
                {"status": "COMPLETED", "error_type": "provider_error", "detail": detail},
                request_id="req_1",
            ),
            "the request completed with error_type 'provider_error'",
            id="from-completion",
        ),
    ],
)
def test_a_whitespace_only_detail_reads_as_absent(build: Any, expected: str) -> None:
    # The behaviour change the reduction brings: `"   "` described nothing and
    # is now treated as the nothing it is, so the caller gets the same fallback
    # a missing `detail` produces -- and the same one `error_from_envelope`
    # already produced for it on the awaited surface.
    exc = build("   ")
    assert exc.detail == expected
    assert str(exc) == expected


def test_a_readable_detail_survives_the_reduction() -> None:
    # Reduction, not redaction: the words the server sent are still there.
    exc = error_from_response(
        502, {ERROR_TYPE_HEADER: "provider_error"}, {"detail": "no healthy\x00upstream\n"}
    )
    assert exc.detail == "no healthy upstream"


def test_the_per_field_entries_stay_raw() -> None:
    # `.errors` is data, not display text: the entries are handed to the caller
    # exactly as the server sent them, reduction or no reduction.
    exc = error_from_response(
        422,
        {ERROR_TYPE_HEADER: "invalid_input"},
        {"detail": [{"loc": ["body", "seed"], "msg": HOSTILE, "type": "value_error"}]},
    )
    assert exc.errors[0].msg == HOSTILE
    _assert_bounded_and_printable(exc.detail)


# -- budget detail on `budget_exceeded` ---------------------------------------

OWNER_BUDGET = {
    "id": "bud_1",
    "scope_kind": "workspace",
    "scope_id": "ws_1",
    "mode": "hard",
    "limit_micro_usd": 5_000_000,
    "spent_micro_usd": 5_100_000,
    "limit_credits": 1055,
    "spent_credits": 1076,
    "resets_at": "2026-12-01T00:00:00Z",
    "set_by": "owner",
}
OWNER_DETAIL = SpendBudgetDetail(**OWNER_BUDGET)  # type: ignore[arg-type]
#: What a caller who is not the workspace Owner is shown.
MEMBER_BUDGET = {key: OWNER_BUDGET[key] for key in ("scope_kind", "resets_at", "set_by")}


def _budget_bodies() -> list[RouterError]:
    """One ``budget_exceeded`` body through both builders that read a body."""
    body = {
        "detail": "cap reached",
        "error_type": "budget_exceeded",
        "budget": OWNER_BUDGET,
        "blocking_budgets": [OWNER_BUDGET, MEMBER_BUDGET],
    }
    completion = error_from_completion(body)
    assert completion is not None
    return [error_from_response(402, {ERROR_TYPE_HEADER: "budget_exceeded"}, body), completion]


def test_budget_exceeded_exposes_the_budgets_the_body_carries() -> None:
    for exc in _budget_bodies():
        assert isinstance(exc, BudgetExceeded)
        assert exc.budget == OWNER_DETAIL
        assert exc.blocking_budgets == (
            OWNER_DETAIL,
            SpendBudgetDetail(
                scope_kind="workspace", resets_at="2026-12-01T00:00:00Z", set_by="owner"
            ),
        )
        assert exc.blocking_budgets[1].limit_credits is None


def test_budget_detail_is_read_only() -> None:
    exc = _budget_bodies()[0]
    assert isinstance(exc, BudgetExceeded) and exc.budget is not None
    with pytest.raises(AttributeError):
        exc.budget = None  # type: ignore[misc]
    with pytest.raises(AttributeError):
        exc.blocking_budgets = ()  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        exc.budget.limit_credits = 1  # type: ignore[misc]


@pytest.mark.parametrize(
    "extra",
    [
        {},
        {"budget": None, "blocking_budgets": None},
        {"budget": "x", "blocking_budgets": "x"},
        {"budget": [], "blocking_budgets": [None, "x", 3]},
    ],
)
def test_budget_exceeded_without_budget_detail_is_none_and_empty(extra) -> None:
    exc = error_from_response(402, {}, {"detail": "d", "error_type": "budget_exceeded", **extra})
    assert isinstance(exc, BudgetExceeded)
    assert exc.budget is None
    assert exc.blocking_budgets == ()
    assert BudgetExceeded("by hand").budget is None


def test_a_wrongly_typed_budget_field_reads_as_absent() -> None:
    body = {
        "detail": "d",
        "error_type": "budget_exceeded",
        "budget": {**OWNER_BUDGET, "limit_credits": True, "spent_credits": "9", "id": 4},
    }
    exc = error_from_response(402, {}, body)
    assert isinstance(exc, BudgetExceeded) and exc.budget is not None
    assert (exc.budget.limit_credits, exc.budget.spent_credits, exc.budget.id) == (None, None, None)
    assert exc.budget.limit_micro_usd == 5_000_000


def test_other_buckets_ignore_budget_members() -> None:
    body = {"detail": "d", "error_type": "insufficient_credits", "budget": OWNER_BUDGET}
    exc = error_from_response(402, {}, body)
    assert type(exc) is InsufficientCredits
    assert not hasattr(exc, "budget")


async def test_the_call_paths_carry_budget_detail(server) -> None:
    # Through `comfy_low` and `to_sdk_error`, which carry the body separately
    # from the builders above.
    server.state.queue_submit_error = (402, "budget_exceeded")
    server.state.queue_submit_error_body = {
        "budget": OWNER_BUDGET,
        "blocking_budgets": [OWNER_BUDGET],
    }
    with Comfy(retry=NO_RETRY) as client:
        with pytest.raises(BudgetExceeded) as caught:
            client.models.submit("acme/m", {})
    async with AsyncComfy(retry=NO_RETRY) as aclient:
        with pytest.raises(BudgetExceeded) as acaught:
            await aclient.models.submit("acme/m", {})
    for exc in (caught.value, acaught.value):
        assert exc.budget == OWNER_DETAIL
        assert exc.blocking_budgets == (OWNER_DETAIL,)

    server.state.queue_submit_error_body = {}
    with Comfy(retry=NO_RETRY) as client:
        with pytest.raises(BudgetExceeded) as bare:
            client.models.submit("acme/m", {})
    assert bare.value.budget is None and bare.value.blocking_budgets == ()
