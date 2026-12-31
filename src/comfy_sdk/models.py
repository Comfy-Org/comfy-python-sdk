"""The ``models`` namespace — ``client.models`` on an existing client.

Reached from a client you already constructed (``Comfy().models`` /
``AsyncComfy().models``) rather than built on its own, so it uses that client's
credentials, transport and timeout: one connection pool, one credential, one
place to configure both. A separate client object for model operations would
fork all of that, which is what namespacing avoids.

The one setting it does *not* share is the target host. Model runs go to Comfy
Router — ``POST {router_base_url}/v2/models/{provider}/{model}``, the partner
model's native JSON straight through — while the client's ``base_url`` names
the ``/api/v2`` deployment serving jobs and assets. So ``models.base_url``
reports ``COMFY_ROUTER_BASE_URL`` (default ``https://api.comfy.org``), and a
``model`` argument is the canonical two-segment ``{provider}/{model}`` id that
addresses the route.

The namespace holds the host client's transport itself — not a copy of its
settings — so a change made on the client after construction (a rotated key, a
different timeout) is visible through ``models`` with no re-wiring. v1 is the
namespace plus a read-only view of that shared configuration; model operations
are added to this object as they land, never to a parallel client.

The namespace also carries the client's retry policy, for the same reason it
carries its transport: a retry is part of how a call is made, not a per-call
decision a caller should have to repeat. See :mod:`comfy_sdk.retry` for what is
retried and why one logical call keeps one ``Idempotency-Key`` across every
attempt.

``run`` is the one model operation today, and it exists in exactly one form per
client: ``Comfy().models.run(...)`` blocks, ``AsyncComfy().models.run(...)`` is
awaited. **The awaitable form is the async client, not a suffixed method** —
there is deliberately no ``run_async``, and there never will be: two names for
one operation is a published signature that cannot be withdrawn once released.
``tests/test_models_run.py`` asserts the suffix's absence rather than leaving it
to convention.

Callers do not import anything for this: ``from comfy_sdk import Comfy`` stays
the only entry point, and ``client.models`` is the whole surface. The one name
worth importing is :class:`~comfy_low.transport.BinaryResult`, re-exported here
and from ``comfy_sdk``, for an ``isinstance`` check on a run whose model answers
in bytes rather than JSON.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from collections.abc import Awaitable, Callable, Mapping
from copy import deepcopy
from dataclasses import dataclass, replace
from decimal import Decimal, InvalidOperation
from typing import Any, Literal, cast, overload

import httpx

from comfy_low.errors import ApiError, _RouterCancelRefusal, clean_request_id
from comfy_low.errors import IdempotencyKeyReuse as ProtocolIdempotencyKeyReuse
from comfy_low.transport import (
    MODEL_RUN_TIMEOUT,
    AsyncComfyLow,
    BinaryResult,
    ComfyLow,
    RunHandoff,
    parse_model_id,
    parse_request_id,
)

from ._core import new_idempotency_key, validate_idempotency_key
from .exceptions import ComfyError, IdempotencyKeyReuse, _stamp, to_sdk_error, translating
from .model_catalog import (
    DISCOVERY_TIMEOUT,
    AsyncModelList,
    ModelList,
    SchemaResult,
    _acall,
    _call,
    aget_schema,
    get_schema,
)
from .model_requests import (
    _CANCEL_FAILURES,
    _CANCEL_TIMEOUT,
    AsyncRequestHandle,
    CostEstimate,
    DetachedRequest,
    QueueUpdate,
    RequestHandle,
    _completed,
    _estimate_of,
    _estimate_response_of,
    _last,
    _remaining,
    _request_id_of,
)
from .retry import DEFAULT_RETRY, Retrier, RetryPolicy, may_have_claimed_key
from .router_exceptions import AlreadyCompleted, InFlight, RouterError

#: Failures the policy is even asked about. A protocol ``ApiError`` is a
#: response the server sent, a ``RouterError`` is the same thing modelled by
#: this surface's own typed hierarchy, and an ``httpx.TransportError`` is no
#: response at all. Being in this tuple is not "retryable" — most of these are
#: not, and :meth:`RetryPolicy.should_retry` decides which. What it buys is
#: that anything *else* propagates untouched, so a bug in the SDK itself is
#: never mistaken for a flaky network and quietly re-run.
#:
#: ``RouterError`` is listed even though ``post_model_run`` raises ``ApiError``
#: today: the typed errors in :mod:`comfy_sdk.router_exceptions` were built for
#: this very surface and derive from ``ComfyError``, not ``ApiError``, so
#: omitting them would make :meth:`RetryPolicy.should_retry`'s router branch
#: unreachable and turn retry into a silent no-op the day this route starts
#: raising them, with no test failing.
_CANDIDATE_FAILURES = (ApiError, RouterError, httpx.TransportError)
_SUBSCRIBE_RECOVERY_FAILURES = (*_CANCEL_FAILURES, TimeoutError)

#: The answer that means the resend was never going to work: the server refused
#: the *key*, not the request. ``422`` is the v2 jobs rule
#: (single-use, reject-on-duplicate), which a deployment named by
#: ``COMFY_ROUTER_BASE_URL`` may apply to this route even though the router
#: contract does not.
_KEY_REUSE_STATUS = 422
_KEY_REUSE_CODE = "idempotency_key_reuse"

_now = time.monotonic


def _is_key_reuse(exc: BaseException) -> bool:
    """Whether ``exc`` is the server refusing a repeated ``Idempotency-Key``.

    Matched on the wire facts — ``422`` plus the ``idempotency_key_reuse``
    code — rather than on a class alone, because the retry loop runs *inside*
    ``translating()``: what it catches is the raw
    :class:`comfy_low.errors.ApiError`, and only the copy that leaves the block
    is the idiomatic :class:`~comfy_sdk.exceptions.IdempotencyKeyReuse`. Either
    layer's typed class is accepted outright so the answer does not depend on
    which one raised.

    The SDK-level :class:`~comfy_sdk.exceptions.IdempotencyKeyReuse` arm is
    deliberately defensive, not reachable from the retry loops as written:
    that class derives from ``ComfyError`` alone, so the ``except
    _CANDIDATE_FAILURES`` clauses that call this can only ever bind the
    protocol copy. It is kept so this predicate stays correct if it is ever
    called from outside those clauses.
    """
    if isinstance(exc, (IdempotencyKeyReuse, ProtocolIdempotencyKeyReuse)):
        return True
    return (
        getattr(exc, "http_status", None) == _KEY_REUSE_STATUS
        and getattr(exc, "code", None) == _KEY_REUSE_CODE
    )


def _as_sdk_error(exc: BaseException, idempotency_key: str) -> BaseException:
    """``exc`` on the surface a caller catches, carrying ``idempotency_key``.

    ``translating()`` converts and stamps the exception it is *handed*, and
    nothing else — so an ``ApiError`` chained onto that one as ``__cause__``
    would reach the caller as a raw protocol type this SDK otherwise never
    shows. Both halves of the substitution below therefore go through here
    first. Anything already idiomatic (a ``RouterError``, an ``httpx`` failure
    with no response to translate) is only stamped.

    The translated copy inherits the original's traceback, so the chain still
    points at the attempt that produced each half rather than at the one line
    of this module that re-raised them.
    """
    if not isinstance(exc, ApiError):
        return _stamp(exc, idempotency_key)
    return _stamp(to_sdk_error(exc).with_traceback(exc.__traceback__), idempotency_key)


def _resend_refused(exc: BaseException) -> BaseException:
    """Mark ``exc`` as the failure whose same-key resend the server refused.

    Set on the error that is raised, never on the ``__cause__``. An outer retry
    wrapper keyed on ``http_status`` alone cannot tell this 5xx apart from a
    fresh one, and re-entering :meth:`Models.run` mints a *new* key — the second
    billed generation. The flag is the cheap way to tell them apart without
    walking ``__cause__``; see
    :attr:`comfy_sdk.exceptions.ComfyError.resend_refused`.
    """
    exc.resend_refused = True  # type: ignore[attr-defined]
    return exc


#: The RFC 7240 preference ``respond_async=True`` sends, and the token Router
#: echoes on ``Preference-Applied`` when it honoured it.
_RESPOND_ASYNC = "respond-async"


def _preference_applied(headers: Mapping[str, str]) -> bool:
    """Whether ``Preference-Applied`` names ``respond-async``.

    Read as RFC 7240 writes it -- a comma-separated list of preferences, each
    of which may carry a value or parameters -- and compared case-insensitively,
    so ``respond-async`` beside another applied preference still counts. A
    value may be a quoted-string, so separators are only honoured outside
    quotes: ``foo="x, respond-async"`` applies ``foo``, not ``respond-async``.
    """
    raw = headers.get("Preference-Applied")
    if raw is None:
        return False
    return _RESPOND_ASYNC in _preference_names(raw)


def _preference_names(raw: str) -> list[str]:
    """The lowercased preference names in an RFC 7240 header value."""
    names: list[str] = []
    token: list[str] = []
    in_quotes = escaped = False
    in_name = True
    for ch in raw + ",":
        if in_quotes:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_quotes = False
        elif ch == '"':
            in_quotes = True
        elif ch == ",":
            names.append("".join(token).strip().lower())
            token, in_name = [], True
        elif ch in ";=":
            in_name = False
        elif in_name:
            token.append(ch)
    return names


def _handoff_request_id(handoff: RunHandoff, headers: Mapping[str, str]) -> str:
    """The queue request id a ``202`` handoff names, or a :class:`ComfyError`.

    A ``202`` counts as a handoff when it answers the preference --
    ``Preference-Applied: respond-async`` is how Router says this ``202`` is
    the queue taking the run -- or when it is ``Idempotent-Replayed``: a
    replay of a handoff answers a resend under the key, and RFC 7240 does not
    require ``Preference-Applied`` on a reply to a request that sent no
    ``Prefer``. Any other ``202`` is one this SDK has no contract for. Raised
    rather than guessed at, and never returned as a result -- the body is not
    the partner's output. The error carries the run's ``idempotency_key``, the
    ``202``'s ``X-Comfy-Request-Id`` and, on ``details["handle"]``, the body
    itself, so a queue ``request_id`` it names can still be collected through
    ``models.handle()`` rather than lost.
    """
    if not (_preference_applied(headers) or headers.get("Idempotent-Replayed") is not None):
        queue_id = handoff.handle.get("request_id")
        hint = (
            f"collect the queue request it names with models.handle(model, {queue_id!r})"
            if isinstance(queue_id, str) and queue_id
            else "resend under the same idempotency_key rather than a new one"
        )
        raise ComfyError(
            "Router answered the model run 202 without 'Preference-Applied: respond-async', "
            "so the response is neither a finished result nor a queue handoff this SDK can "
            f"follow; {hint}",
            code="invalid_response",
            http_status=202,
            request_id=clean_request_id(headers.get("X-Comfy-Request-Id")),
            details={"handle": handoff.handle},
        )
    return _request_id_of(handoff.handle)


def _handoff_headers(accepted: Mapping[str, str], collected: Mapping[str, str]) -> httpx.Headers:
    """The headers a handed-off run reports: the result's, over the ``202``'s.

    The result fetch is the response that carried the output, so where both
    name a header (the cost) it is the one reported. Two are the run
    request's own and are kept from the ``202``: ``Idempotent-Replayed`` --
    it is the run request that was replayed -- and ``X-Comfy-Request-Id``,
    the id of the request that started (and was billed for) the generation,
    which is the one to quote in a support request. Their absence is kept
    too: a ``202`` that named no request id reports none, rather than the
    result fetch's id passed off as the run's.
    """
    merged = httpx.Headers(accepted)
    merged.update(collected)
    for name in ("Idempotent-Replayed", "X-Comfy-Request-Id"):
        if name in accepted:
            merged[name] = accepted[name]
        elif name in merged:
            del merged[name]
    return merged


def _handoff_wait(
    respond_async: bool, timeout: float | httpx.Timeout | None, started: float
) -> float | None:
    """How long a followed ``202`` may be polled, in seconds, or ``None`` for unbounded.

    A caller that opted in asked for the long wait, so it is unbounded, as
    documented on :meth:`Models._run`. A caller that did not -- following a
    replayed handoff under a reused key -- asked for an ordinary bounded run,
    so it is followed only for what is left of a numeric ``timeout`` counted
    from the start of the call, and running out raises ``TimeoutError`` without
    cancelling the run.

    That window bounds the *following*, not the retries before the ``202``:
    they keep the retry policy's own budget, which outlasts ``timeout`` on
    purpose (a collect attempt exists for the answer that arrives once a full
    ``timeout`` is spent). When they have used the window up the answer is
    zero, which is one look at the queue: a run that is already done is still
    returned.
    """
    if respond_async or not isinstance(timeout, (int, float)):
        return None
    return max(0.0, started + timeout - _now())


def _handoff_timed_out(exc: TimeoutError, key: str, accepted: Mapping[str, str]) -> TimeoutError:
    """``exc``, stamped with what resending under ``key`` needs, as every run failure is.

    The poll's ``TimeoutError`` is a builtin and so outside what
    :func:`~comfy_sdk.exceptions.translating` stamps; without this a caller
    following the documented recovery -- read ``exc.idempotency_key`` and
    resend -- would hit ``AttributeError`` instead. ``request_id`` is the
    ``202``'s, the run request that started (and was billed for) the
    generation, reduced to a displayable id as on every other failure.
    """
    if not hasattr(exc, "request_id"):
        request_id = clean_request_id(accepted.get("X-Comfy-Request-Id"))
        exc.request_id = request_id  # type: ignore[attr-defined]
    return _stamp(exc, key)


class _ModelsBase:
    """Read-only view of the configuration inherited from the host client."""

    _low: ComfyLow | AsyncComfyLow
    _retry: RetryPolicy

    @property
    def base_url(self) -> str:
        """Comfy Router's base URL — where model requests are sent.

        Not the host client's ``base_url``: a model run is a model-ID-addressed
        route on Comfy Router (``https://api.comfy.org`` by default, redirected
        by ``COMFY_ROUTER_BASE_URL``), while the client's own ``base_url`` names
        the ``/api/v2`` deployment that serves jobs and assets. Read live off
        the shared transport, exactly as :attr:`timeout` is.
        """
        return self._low.router_base_url

    @property
    def timeout(self) -> httpx.Timeout:
        """The host client's HTTP timeout, read live from its transport."""
        return self._low.timeout

    @property
    def retry(self) -> RetryPolicy:
        """The host client's retry policy — what a failed attempt is worth."""
        return self._retry

    def __repr__(self) -> str:
        # Redacted like the host client's repr: a base URL may carry proxy
        # credentials in its userinfo, and this namespace lands in the same
        # tracebacks and CI logs the client does. It renders the *router* base
        # URL because that is the target this namespace actually talks to —
        # showing the client's `/api/v2` base URL here would name a host no
        # `models` call ever reaches.
        return f"{type(self).__name__}(base_url={self._low.safe_router_base_url!r})"


@dataclass(frozen=True, slots=True)
class RouterRunResult:
    """One finished model run, plus what Router disclosed about HOW it ran.

    :meth:`Models.run` returns the partner model's native output on its own,
    which is the right default: that document is the thing a caller asked for,
    and wrapping every run in an envelope to carry a handful of usually-absent
    headers would tax every caller for the few that need them. This is the
    opt-in shape for the callers that do -- :meth:`Models.run_detailed`.

    What it adds is not decoration. On an alt-provider run
    (``model_provider=...``) the response body is translated back to this
    model's native contract, so the body alone looks IDENTICAL whether the call
    was served by the model's own provider or by an alternate.
    :attr:`serving_provider` and :attr:`dropped_params` are the only disclosure
    of the difference, which makes them the only way a caller -- or a test --
    can prove which leg actually ran. :attr:`credits_used` is the same story
    about cost: the body never states what the run was priced at, so the header
    is the only place it is disclosed at all.
    """

    output: dict[str, Any] | BinaryResult
    """The partner model's native output, exactly what :meth:`Models.run` returns.

    A ``dict`` for a model whose partner answers JSON, and a
    :class:`~comfy_sdk.BinaryResult` for one whose partner answers a generation
    directly as bytes — the same two shapes, decided the same way, as
    :meth:`Models.run`. ``run_detailed`` adds the Router disclosures beside the
    output; it does not change what the output is.
    """

    serving_provider: str | None
    """``X-Comfy-Router-Fallback-Provider``: the provider that ultimately served this call.

    Present ONLY when ``fallback_provider`` retried against a second provider
    and that retry succeeded, or when a provider's own fallback chain served the
    call, named by the rung that did (for example ``secondary-gcp``) -- never a
    provider that was attempted and also failed. ``None`` therefore means "the
    provider asked for served it", which is the common case; it does not mean
    "unknown" -- except on a run that was :attr:`handed_off`, where it means
    "not disclosed".
    """

    dropped_params: tuple[str, ...] | None
    """``X-Comfy-Router-Dropped-Params``: native fields translation could not carry.

    Present only when ``model_provider`` translated the body
    (``strict_mode=False``, the default) and one or more native fields could not
    be expressed exactly on the alternate provider's schema; entries name dropped
    fields and why. The disclosure is bounded in size, so it may not be a
    complete list: an entry cut short ends in ``…``, one entry may stand for
    several fields, and entries left out are replaced by a final one stating how
    many, a lower bound on the fields affected. ``None`` when no translation ran
    or it dropped nothing -- except on a run that was :attr:`handed_off`, where
    it means "not disclosed".
    """

    replayed: bool
    """``Idempotent-Replayed``: collected from the original keyed generation.

    A replay is not billed a second time, but a recovered response may carry
    the original generation's only reported charge. The header is absent on a fresh run
    rather than sent as ``false``, so this is derived from its presence.

    The name carries no ``X-Comfy-`` prefix. The vendored contract spells it
    bare -- on this route's ``200`` and on the ``400``/``409``/``422`` that can
    also be replayed -- and reading the prefixed spelling made this field
    permanently ``False`` against a real deployment, reporting a replayed,
    unbilled response as a fresh generation.
    """

    request_id: str | None
    """``X-Comfy-Request-Id`` -- the id to quote in a support request."""

    credits_used: str | None = None
    """``X-Comfy-Credits-Used``: what Router reported this run cost.

    Three things about it, each of which a caller gets wrong by assuming the
    obvious:

    * **It is a price, not a settled ledger entry.** It is what Router priced
      this call at as it answered, not a balance, not a running total, and not
      a charge you can prove was applied. Reconcile against billing rather than
      treating this as the record.
    * **Absent means "not reported", never "free".** Router does not stamp
      every run it knows the cost of, so ``None`` says nothing about whether
      the call cost anything -- only that this response did not say. A caller
      that renders a missing value as zero is inventing a number.
    * **``0`` is a real reported cost, so branch on presence.** ``if
      result.credits_used is not None``, never on the value being non-zero: a
      run priced at nothing is a *known* cost, and folding it into the absent
      case above reports a known cost as unknown. The string form happens to
      survive a sloppy ``if result.credits_used`` -- ``"0"`` is a non-empty
      string -- but that is luck and it ends the moment you parse, because
      ``Decimal("0")`` is falsy.

    Carried as the wire string rather than parsed. The value is a decimal
    formatted to at most 6dp, and binary ``float`` is the wrong type for a
    number a caller reconciles money against -- so the digits the server sent
    are handed over intact and the caller picks the numeric type (``Decimal``)
    its own reconciliation needs.

    Handed over intact, but only when there is something to hand over: a value
    that is not a finite decimal is reported as ``None`` rather than passed
    through. That is what makes the presence test above mean what it says --
    see :func:`_credits_used`.

    The field defaults to ``None``, so this stayed an additive change: code
    that already constructed a :class:`RouterRunResult` by hand -- a fake, a
    fixture, an adapter -- still does.
    """

    handed_off: bool = False
    """Whether Router handed the run to its queue (``respond_async``) and it was polled.

    Such a run is accepted with a ``202`` before any provider is dispatched,
    and its output is collected from the queue's result route, which is not
    declared to carry ``X-Comfy-Router-Fallback-Provider`` or
    ``X-Comfy-Router-Dropped-Params``. So when this is ``True``, a ``None``
    :attr:`serving_provider` or :attr:`dropped_params` means "not disclosed",
    not "the provider asked for served it" or "nothing was dropped" -- a
    caller that has to prove which leg ran should not use the handoff.
    Defaults to ``False`` so constructing one by hand stays additive.
    """


#: Where Router discloses the native fields a translation could not carry: on a
#: run's response, and on a queued submit's.
_DROPPED_PARAMS_HEADER = "X-Comfy-Router-Dropped-Params"


def _dropped_params(raw: str | None) -> tuple[str, ...] | None:
    """Parse the ``X-Comfy-Router-Dropped-Params`` header value.

    The spec describes this header as "a JSON array of strings" in prose while
    declaring ``schema: {type: array, items: {type: string}}``, which in OpenAPI
    means the SIMPLE comma-delimited form instead. The two disagree, and the
    spec's own example settles which one the server actually sends: its single
    entry is ``moderation (fal applies its own, non-configurable safety
    filtering)`` -- which contains a comma. Splitting on commas would tear that
    one entry into two meaningless fragments, so the prose is right and the
    declared schema is the part that is wrong.

    So: parse as JSON, and fall back to the raw value as a single entry rather
    than guessing at delimiters. The fallback is deliberately not a comma split
    -- on a malformed value, one intact entry a human can read beats two
    confident fragments. A value nested deeply enough to exhaust the parser's
    recursion limit takes the same fallback: on a submit the request is already
    queued when this runs, so a bad disclosure must never cost the caller the
    handle. (The spec bug is filed separately against the server's
    own openapi.yml, which this vendored copy is synced from; correcting it
    here would be reverted by the next sync.)
    """
    if raw is None:
        return None
    with contextlib.suppress(ValueError, TypeError, RecursionError):
        parsed = json.loads(raw)
        if isinstance(parsed, list) and all(isinstance(x, str) for x in parsed):
            return tuple(parsed)
    return (raw,)


def _credits_used(raw: str | None) -> str | None:
    """Normalise the ``X-Comfy-Credits-Used`` header value, or ``None``.

    :attr:`RouterRunResult.credits_used` documents a two-step contract --
    branch on presence, then parse to ``Decimal`` -- and a value that survives
    step one only to raise ``InvalidOperation`` in step two breaks it. Three
    values do exactly that, and none needs a misbehaving server:

    * an empty or whitespace-only header, which arrives as ``""``;
    * a repeated header, which ``httpx.Headers.get`` joins with ``", "`` --
      so a doubled stamp reads ``"1.25, 1.25"``;
    * ``NaN`` / ``Infinity``, which ``Decimal`` accepts *silently* and which
      then poison every later comparison and ``quantize``.

    So "reported" is made to mean "reportable": anything that is not a finite
    decimal is reported as not reported. Dropping a malformed value rather than
    keeping it whole is the opposite of what :func:`_dropped_params` does with
    its own bad input, and deliberately: there, one intact entry is still
    readable by a human, whereas here the documented use of the value is
    arithmetic that a non-number cannot survive.

    A value that does parse is returned as the server sent it, not
    re-formatted -- the digits are the point.
    """
    if raw is None:
        return None
    candidate = raw.strip()
    if not candidate:
        return None
    try:
        parsed = Decimal(candidate)
    except InvalidOperation:
        return None
    return candidate if parsed.is_finite() else None


def _run_result(
    body: dict[str, Any] | BinaryResult, headers: Mapping[str, str], *, handed_off: bool = False
) -> RouterRunResult:
    """Build a :class:`RouterRunResult` from one run's body and response headers."""
    return RouterRunResult(
        output=body,
        serving_provider=headers.get("X-Comfy-Router-Fallback-Provider"),
        dropped_params=_dropped_params(headers.get(_DROPPED_PARAMS_HEADER)),
        replayed=headers.get("Idempotent-Replayed") is not None,
        request_id=headers.get("X-Comfy-Request-Id"),
        credits_used=_credits_used(headers.get("X-Comfy-Credits-Used")),
        handed_off=handed_off,
    )


def _estimate_policy(policy: RetryPolicy) -> RetryPolicy:
    """``policy`` with the collect budget capped at the ordinary one.

    ``collect_max_elapsed`` (twenty minutes by default) exists so a same-key
    resend can collect a generation that is still running. An estimate sends no
    key and starts no generation, so a paced ``504 deadline_exceeded`` or
    ``409 concurrency_limit_exceeded`` here is one more transient failure and
    must not hold a pricing call past ``max_elapsed``.
    """
    return replace(policy, collect_max_elapsed=min(policy.collect_max_elapsed, policy.max_elapsed))


def _estimate_result(body: Any, headers: Mapping[str, str]) -> CostEstimate:
    """The quote a cost-estimate ``200`` carries, or :class:`ComfyError`.

    Unlike :func:`comfy_sdk.model_requests._estimate_of` on a queued submit —
    where a quote is one optional extra on top of an otherwise-successful
    call, so a malformed one is read as "no quote" — this route's entire job
    is the quote: a ``200`` whose body cannot be read as one is this SDK's own
    failure to report as such, not a fake zero or a silent ``None``.
    """
    quote = _estimate_response_of(body)
    if quote is None:
        raise ComfyError(
            "the estimate route answered 200 with a body that is not a readable "
            "RouterCostEstimate, so no quote could be read from it",
            code="invalid_response",
            http_status=200,
            request_id=clean_request_id(headers.get("X-Comfy-Request-Id")),
        )
    return quote


class Models(_ModelsBase):
    """``client.models`` on :class:`~comfy_sdk.client.Comfy`.

    Constructed by the client; ``low`` is the client's own transport, which is
    what makes the configuration shared rather than duplicated.
    """

    def __init__(self, low: ComfyLow, retry: RetryPolicy = DEFAULT_RETRY) -> None:
        self._low = low
        self._retry = retry

    def _run(
        self,
        model: str,
        arguments: Mapping[str, Any],
        *,
        idempotency_key: str | None = None,
        model_provider: str | None = None,
        strict_mode: bool | None = None,
        fallback_provider: bool | str | None = None,
        respond_async: bool = False,
        timeout: float | httpx.Timeout | None = MODEL_RUN_TIMEOUT,
    ) -> tuple[dict[str, Any] | BinaryResult, Mapping[str, str], bool]:
        """Run ``model`` with ``arguments`` and return the completed result.

        ``model`` is the canonical ``{provider}/{model}`` id — exactly the two
        path segments that address the run on Comfy Router
        (``POST {router_base_url}/v2/models/{provider}/{model}``), and exactly
        what the model catalog lists. It must be two non-empty segments: a
        one-segment id, the three-segment ``{provider}/{model}/{variant}`` form
        (not addressable on this route yet), and any ``.``/``..`` segment each
        raise ``ValueError`` locally, before any request is made; a non-string
        raises ``TypeError``.

        ``arguments`` is the partner model's **own native JSON input**,
        forwarded to the provider unchanged — there is no Comfy-shaped envelope
        around it, so whatever the partner documents as its request body is
        what goes here.

        ``model_provider`` selects an alternate serving provider for this model
        (Comfy Router's ``model_provider`` query param); omitted, the model runs
        on its default provider and the request is byte-for-byte what it always
        was. Under the default ``strict_mode`` (``False``) the ``arguments`` you
        pass stay this model's own native input, and Router translates them to
        the alternate provider's schema on the way in and the response back to
        native on the way out; ``strict_mode=True`` sends and returns that
        provider's own raw shape unchanged, so no translation happens either
        way. ``fallback_provider`` controls the retry-against-another-provider
        behavior — pass ``False`` (or ``"false"``) to opt out. Each is sent only
        when set. Note that the off switch is the only value that means
        anything: Router reads *any* other value, and omission, as fallback ON,
        which is why a ``bool`` here is normalised to ``"true"``/``"false"``
        rather than str()-ed into the capitalised ``"False"`` that would read as
        "on".

        One call, one result. It blocks until the generation is finished —
        including for a provider the platform has to submit-and-poll, where the
        polling happens server side inside this call, invisible to the caller.
        There is no separate submit/await step and no ``run_async`` variant: the
        awaitable form of this method is :meth:`AsyncModels.run` on
        ``AsyncComfy``.

        **``respond_async=True`` lets Router hand a long run to its queue
        instead of holding the connection.** It sends ``Prefer:
        respond-async`` (RFC 7240). Router honours it only for a model it is
        configured to hand off; it then answers ``202`` with a queue handle and
        ``Preference-Applied: respond-async``, and this call polls that handle
        — the same status and result reads :meth:`submit`'s
        :class:`~comfy_sdk.model_requests.RequestHandle` makes — until the run
        completes, then returns exactly what it would have returned for the
        ``200``. Polling is a read and is not billed; the run is billed once,
        by the request that started it. Everywhere else the preference is
        ignored and the answer is the ordinary ``200``, returned as always, so
        the flag is safe to pass for any model. The default sends no
        ``Prefer`` header at all. On the handed-off path ``timeout`` bounds the
        run request and not the wait, which — like :meth:`RequestHandle.get`
        with no ``timeout`` — lasts until the queue says the run is done; use
        :meth:`subscribe` for a client-side bound on the whole wait. A
        completion carrying an ``error_type`` raises the typed router
        exception, as on the queued surface.

        The ``Idempotency-Key`` is sent either way, and ``Prefer`` is not part
        of what the key identifies, so a resend under the same key with or
        without the flag collects the generation the first request started. A
        ``202`` that carries ``Preference-Applied: respond-async`` or
        ``Idempotent-Replayed`` is therefore followed even on a call that did
        not ask, because it is the answer to a request under this key that
        did; on such a call it is followed only for what is left of a numeric
        ``timeout`` counted from the start of the call, then raises
        ``TimeoutError`` without cancelling. Retries before the ``202`` keep
        the retry policy's own budget; if they have used that window up, the
        queue is looked at once, and a run already done is returned. On either
        path each status and result read keeps the ``timeout`` the run was
        called with as its HTTP timeout, so an ``httpx.Timeout`` passed here
        bounds every request rather than only the first and ``None`` limits
        none of them, whatever the client's own timeout is, and that
        ``TimeoutError`` carries ``idempotency_key``, ``request_id`` and
        ``retry_after`` like every other failure of the call. A ``202``
        with neither is not a contract this SDK knows and raises
        :class:`~comfy_sdk.ComfyError` (``code="invalid_response"``) carrying
        the key and the body on ``details["handle"]``, rather than being
        returned as if it were the output.

        The return value is the provider's own payload, handed back as-is. It
        comes in **two shapes**, decided by the response's ``Content-Type``,
        because Router forwards the partner's output under the partner's own
        media type:

        * a ``dict`` — the provider's JSON document, decoded, with its own field
          names untouched. This is what all but a couple of models in the
          catalog return, and it is unchanged from previous releases.
        * a :class:`~comfy_low.transport.BinaryResult` — for a model whose
          partner answers a generation directly as bytes (the ElevenLabs audio
          models are the first of these). ``result.content`` is the file bytes
          exactly as they arrived, ``result.content_type`` the media type the
          response named, ``result.request_id`` its ``X-Comfy-Request-Id``. The
          bytes are not base64-encoded and not wrapped in a dict: write them to
          a file and you have the file the partner produced.

        Branch with ``isinstance(result, BinaryResult)`` when you call a model
        that might do either; a model's own contract (``GET
        /v2/models/{provider}/{model}/openapi.json``) says which it is, and a
        ``200`` whose ``Content-Type`` claims JSON but whose body will not parse
        is still an error rather than bytes.

        Because the server may legitimately hold the connection for minutes,
        ``timeout`` defaults to :data:`~comfy_low.transport.MODEL_RUN_TIMEOUT`
        (10 minutes) rather than the client's own default, which is sized for
        ordinary API calls and would abort a healthy run. Pass a number of
        seconds, an ``httpx.Timeout``, or ``None`` to wait indefinitely.

        An ``Idempotency-Key`` is sent on every run; a fresh one is minted per
        call unless ``idempotency_key`` is given, so an accidental exact resend
        is the server's to deduplicate rather than a second charged generation.

        A failed attempt is retried under the client's policy, backed off with
        jitter and bounded by total elapsed time. **Every attempt of this one
        call reuses the one key**, which is what stops a retry from being
        billed as a second generation; calling ``run`` again is a new call and
        mints a new key. A key presented twice is *not* re-run: on the router
        surface a resend of the same key with the same body collects the
        generation the first request started rather than dispatching another,
        and a resend with a *different* body is refused ``409``
        ``invalid_input`` (the contract says to use a NEW key) — which is why
        the body is snapshotted before the first attempt. (The single-use, reject-on-duplicate rule
        ``spec/openapi.yaml`` states is the **v2 jobs API**'s, and governs
        ``submit()``, not this route.)

        Retried by default: connect-phase failures, a ``429`` that names a
        ``Retry-After``, and the answers that name a pace for collecting work
        already running — a ``deadline_exceeded`` ``504`` and an in-flight-key
        ``concurrency_limit_exceeded`` ``409``, each carrying ``Retry-After``. One
        ``run()`` can therefore ride the collect loop through a server-side
        deadline to the finished generation. Not retried by default: a completed
        5xx that named no such pace, and a client-side timeout — those leave the
        outcome genuinely unknown and need
        ``RetryPolicy(retry_possibly_in_flight=True)``. See
        :mod:`comfy_sdk.retry`, and ``Comfy(retry=NO_RETRY)`` to switch it off.

        **When a resend is refused because the key was already claimed
        (``422`` ``idempotency_key_reuse``), what is raised is the failure that
        claimed it** — the ``504``, the ``500`` — with the key refusal chained
        onto it as ``__cause__`` and ``.resend_refused`` set to ``True``. That
        refusal is an artefact of this retry loop rather than an answer about
        the request, so surfacing it in place of the real failure would hide the
        only error worth diagnosing. Every other terminal failure is raised
        exactly as the server sent it, first or last.

        Two things narrow which failure that is, and both exist so the
        substitution never buries a *genuine* key refusal:

        * Only a failure that **could have claimed the key** is eligible. A
          never-delivered transport failure (``ConnectError``, ``ConnectTimeout``,
          ``PoolTimeout``, ``ProxyError``) never reached a server, and a ``429``
          is rejected without starting work and explicitly releases the key — so
          a ``422`` following one of those is the server refusing a key that was
          consumed somewhere else entirely, and it is raised as itself. Without
          that gate a caller-supplied key already spent elsewhere would surface
          as a transport blip, and a wrapper retrying transport blips would loop
          forever on a key that can never succeed.
        * Among eligible failures the **most recent** is kept, not the first.
          In a mixed run — a ``429`` that started nothing, then a ``504`` that
          left a generation running, then the ``422`` — the ``504`` is the one
          that describes the state the refusal implies. Raising the ``429``
          would tell the caller nothing was started and invite a fresh-key
          retry, which is the second billed generation.

        ``.resend_refused`` is there for outer retry wrappers, which typically
        key on ``http_status`` and never look at ``__cause__``; re-entering this
        method mints a fresh key, so retrying a refused resend bills twice.

        A ``deadline_exceeded`` ``504`` normally names a ``Retry-After`` and the
        advice is to resend under the same key. That advice does not survive an
        ``IdempotencyKeyReuse`` on ``__cause__``: this loop already followed it
        and the server refused the key. Treat that pairing as "stop resending" —
        the generation is unreachable under this key — rather than waiting out
        ``retry_after`` for a resend that can only be refused again.

        **Every exception this raises carries the key it sent** on
        ``.idempotency_key`` (and the server's ``.request_id`` when the response
        named one), so a caller who lost the response — a ``deadline_exceeded``
        ``504``, a dropped connection — can still collect a generation they were
        already billed for: ``client.models.run(model, arguments,
        idempotency_key=exc.idempotency_key)`` returns the original result
        (``200`` + ``Idempotent-Replayed``) against a deployment that replays a
        claimed key, or is refused while that generation is still running, with
        ``exc.retry_after`` naming when to ask again when the server sent a
        ``Retry-After``. Without that attribute an auto-minted key died with the
        call and the paid-for generation was uncollectable.

        **Resend the alt-provider controls with it.** A key's identity covers the
        query as well as the method and body, and ``model_provider`` /
        ``strict_mode`` / ``fallback_provider`` are query parameters — so a
        recovery call that drops them presents the same key under a DIFFERENT
        query and is refused, leaving the very generation it was meant to collect
        uncollectable. This bites at the server default too: ``strict_mode=False``
        is sent as ``strict_mode=false``, which is a different query from omitting
        it. Pass the call back exactly as it was made::

            client.models.run(
                model, arguments,
                idempotency_key=exc.idempotency_key,
                model_provider=model_provider,
                strict_mode=strict_mode,
                fallback_provider=fallback_provider,
            )

        Note that a dropped connection surfaces as an ``httpx`` error rather
        than a :class:`~comfy_sdk.ComfyError` — it never reached a response to
        translate — so a handler written for the replay has to catch both; see
        the README's "Collecting a generation after a lost response".

        An explicit key must be unique across the WHOLE workspace, not just
        within your own client: the keyspace is shared by every member of the
        workspace your credential carries, so a second caller reusing a stable
        label like ``"retry-1"`` is answered from the first caller's record —
        or refused ``409`` if the request differs. Mint keys with real entropy
        (the default does); never derive them from guessable labels.

        Pass ``exc.idempotency_key`` back only after checking it is not
        ``None``. This parameter treats ``None`` as "mint one", so replaying
        with a key that was never recorded silently starts a *second* billed
        generation instead of collecting the first. Every exception *this*
        method raises carries a real key, but an ``except ComfyError`` that also
        catches errors from other surfaces can hand you one that does not.
        """
        low = cast(ComfyLow, self._low)
        # Minted once, outside the loop: reusing this exact value on every
        # attempt is the whole reason a retry here is not a second charge.
        key = (
            validate_idempotency_key(idempotency_key)
            if idempotency_key is not None
            else new_idempotency_key()
        )
        # Snapshotted for the same reason the key is. Re-reading the caller's
        # mapping inside each attempt would let a mutation between attempts
        # send a different body under the *same* key, which is precisely the
        # same-key-different-body case the contract rejects outright.
        #
        # Deep, not shallow: a shallow copy leaves every nested list and dict
        # shared with the caller, so mutating `arguments["config"]["steps"]`
        # during the retry window would still change the body under the one key
        # and earn the 422 this snapshot exists to prevent. The body is JSON on
        # the wire, so everything legal in it is deep-copyable.
        payload = deepcopy(dict(arguments))
        started = _now()
        retrier = Retrier(self._retry, now=_now)
        # The first retryable failure, kept so a key refusal on a later attempt
        # cannot bury it. Only the first: every later one is the same call
        # failing again, and the one the caller has to diagnose is the one that
        # started the retrying.
        claimed: BaseException | None = None
        # The key is stamped onto whatever this raises: it is a local of this
        # frame, so an exception that propagates past it would otherwise take
        # the caller's only route back to an already-billed generation with it.
        with translating(idempotency_key=key):
            while True:
                try:
                    body, headers = low.post_model_run(
                        model,
                        payload,
                        idempotency_key=key,
                        model_provider=model_provider,
                        strict_mode=strict_mode,
                        fallback_provider=fallback_provider,
                        respond_async=respond_async,
                        timeout=timeout,
                    )
                    break
                except _CANDIDATE_FAILURES as exc:
                    if claimed is not None and _is_key_reuse(exc):
                        # The resend could never have succeeded — the server
                        # refused the key, not the request — so raising it
                        # would replace the real failure with an artefact of
                        # this loop. Chained, not discarded: the 422 stays
                        # reachable on `__cause__` and in the traceback.
                        raise _resend_refused(_as_sdk_error(claimed, key)) from _as_sdk_error(
                            exc, key
                        )
                    delay = retrier.delay_before_retry(exc)
                    if delay is None:
                        raise
                    if may_have_claimed_key(exc):
                        claimed = exc
                    time.sleep(delay)
            if not isinstance(body, RunHandoff):
                return body, headers, False
            # Inside the `translating` block on purpose: a poll that fails
            # still raises carrying the key, and resending under it collects
            # this same handed-off generation.
            handle = RequestHandle(low, model, _handoff_request_id(body, headers), self._retry)
            # Each read keeps the HTTP limits the run was called with (`None`
            # is no limit); the client's own may be looser or tighter.
            handle._request_timeout = timeout
            wait = _handoff_wait(respond_async, timeout, started)
            deadline = None if wait is None else _now() + wait
            try:
                completion = _last(handle.iter_events(timeout=wait))
                output, collected = handle._collect_with_headers(
                    completion, budget=_remaining(deadline)
                )
            except TimeoutError as exc:
                _handoff_timed_out(exc, key, headers)
                raise
            return output, _handoff_headers(headers, collected), True

    # -- the queued form: submit, hold a handle, collect ------------------
    def run(
        self,
        model: str,
        arguments: Mapping[str, Any],
        *,
        idempotency_key: str | None = None,
        model_provider: str | None = None,
        strict_mode: bool | None = None,
        fallback_provider: bool | str | None = None,
        respond_async: bool = False,
        timeout: float | httpx.Timeout | None = MODEL_RUN_TIMEOUT,
    ) -> dict[str, Any] | BinaryResult:
        """Run ``model`` with ``arguments`` and return the partner's native output.

        See :meth:`_run` for the full contract; this is that call, answering the
        result document alone.

        The result is a ``dict`` for a model whose partner answers JSON and a
        :class:`~comfy_sdk.BinaryResult` for one whose partner answers a
        generation directly as bytes, branched on the response ``Content-Type``
        exactly as the run route's published ``200`` says a client must.

        ``run`` answers the native output because that document is what a caller
        asked for; ``run_detailed`` answers a :class:`RouterRunResult`, which
        carries that same output plus what Router disclosed about HOW the call
        ran. The split exists because an alt-provider response is translated
        back to this model's native contract, so the body alone cannot tell an
        alt-provider run from a native one -- only the headers can, and most
        callers should not pay an envelope for them.

        ``respond_async=True`` opts into Router's queue handoff for a long run:
        the result is the same, collected by polling rather than over one held
        connection. Off by default — see :meth:`_run`.
        """
        return self._run(
            model,
            arguments,
            idempotency_key=idempotency_key,
            model_provider=model_provider,
            strict_mode=strict_mode,
            fallback_provider=fallback_provider,
            respond_async=respond_async,
            timeout=timeout,
        )[0]

    def run_detailed(
        self,
        model: str,
        arguments: Mapping[str, Any],
        *,
        idempotency_key: str | None = None,
        model_provider: str | None = None,
        strict_mode: bool | None = None,
        fallback_provider: bool | str | None = None,
        respond_async: bool = False,
        timeout: float | httpx.Timeout | None = MODEL_RUN_TIMEOUT,
    ) -> RouterRunResult:
        """:meth:`run`, plus what Router disclosed about how the call ran.

        ``run`` answers the native output because that document is what a caller
        asked for; ``run_detailed`` answers a :class:`RouterRunResult`, which
        carries that same output plus what Router disclosed about HOW the call
        ran. The split exists because an alt-provider response is translated
        back to this model's native contract, so the body alone cannot tell an
        alt-provider run from a native one -- only the headers can, and most
        callers should not pay an envelope for them.

        Under ``respond_async=True`` a handed-off run reports the headers of the
        result fetch that carried its output, over those of the ``202`` that
        handed it off -- except :attr:`RouterRunResult.replayed` and
        :attr:`RouterRunResult.request_id`, which stay the run request's -- and
        sets :attr:`RouterRunResult.handed_off`, under which a missing provider
        disclosure means "not disclosed".
        """
        body, headers, handed_off = self._run(
            model,
            arguments,
            idempotency_key=idempotency_key,
            model_provider=model_provider,
            strict_mode=strict_mode,
            fallback_provider=fallback_provider,
            respond_async=respond_async,
            timeout=timeout,
        )
        return _run_result(body, headers, handed_off=handed_off)

    # -- pricing: quote a call before running it ---------------------------
    def estimate(
        self,
        model: str,
        arguments: Mapping[str, Any],
        *,
        model_provider: str | None = None,
        timeout: float | httpx.Timeout | None = DISCOVERY_TIMEOUT,
    ) -> CostEstimate:
        """Price ``model`` with ``arguments`` before running it, without running it.

        ``POST {router_base_url}/v2/models/{provider}/{model}/estimate``.
        ``model`` is the same canonical ``{provider}/{model}`` id :meth:`run`
        takes, validated the same way before any request; ``arguments`` is the
        partner model's own native JSON input, identical to the body
        :meth:`run` would send for this call. Nothing is dispatched to a
        provider and nothing is charged: the body is validated against the
        model's own input schema first, exactly as a default run validates it,
        so a body that fails that schema raises the same typed validation
        failure here as on :meth:`run`. ``model_provider`` prices the body as
        Router would dispatch it on that leg, translated the same way a run
        with the same argument would be. Omitted, the quote is always for the
        model's **own** provider, while :meth:`run` may be served by another
        provider Router selects or falls back to, at that provider's rate:
        :attr:`~comfy_sdk.model_requests.CostEstimate.provider` names the leg
        that was priced.

        Because nothing runs, this sends no ``Idempotency-Key`` — the route
        reserves none, so there is no resend-safety question an
        ``Idempotency-Key`` would exist to answer — and a failed attempt is
        retried under the client's policy as a safe read is (:meth:`schema`,
        :meth:`list`), not as :meth:`run` is: a ``503`` or a read timeout here
        is retried at the policy's ordinary pace whenever it retries at all,
        rather than needing ``retry_possibly_in_flight`` opted in. No failure
        is retried past ``max_elapsed``: there is no running generation to
        collect, so the longer ``collect_max_elapsed`` never applies.

        Returns a :class:`~comfy_sdk.model_requests.CostEstimate` — the same
        type :attr:`~comfy_sdk.model_requests.RequestHandle.estimate` exposes
        on a queued submit, built here from this route's own ``200`` body
        rather than from an ``estimate`` object nested inside one. **Read**
        :attr:`~comfy_sdk.model_requests.CostEstimate.source` **before
        reading any amount**: only ``exact`` and ``free`` carry
        :attr:`~comfy_sdk.model_requests.CostEstimate.amount` (``free`` as
        ``"0"``); ``estimated`` carries
        :attr:`~comfy_sdk.model_requests.CostEstimate.min_amount` /
        :attr:`~comfy_sdk.model_requests.CostEstimate.max_amount` instead, and
        ``unknown`` carries neither, only
        :attr:`~comfy_sdk.model_requests.CostEstimate.reason`. **An absent
        amount never means free.** This is a **list-price estimate, not the
        final charge** — the settled charge in the workspace's usage and
        billing records is what is paid — and it is **not a price lock**: a
        run is charged at the rates in force when it is rated, not at
        :attr:`~comfy_sdk.model_requests.CostEstimate.pricing_as_of`. Unlike
        the queued submit's embedded quote, this route sets its own
        non-blocking :attr:`~comfy_sdk.model_requests.CostEstimate.warnings`
        on the response itself, so they land here whether or not a submit
        would have carried any.

        If estimates are switched off for the deployment, or the model cannot
        run yet, this raises :class:`~comfy_sdk.router_exceptions.NotEnabled`
        either way (``403`` ``not_enabled``) — read ``.detail`` to tell the two
        apart, exactly as :meth:`submit` documents for the same bucket. A
        ``200`` whose body cannot be read as a quote raises
        :class:`~comfy_sdk.ComfyError` (``code="invalid_response"``) rather
        than being read as a free or zero one.
        """
        low = cast(ComfyLow, self._low)
        payload = deepcopy(dict(arguments))
        body, headers = _call(
            _estimate_policy(self._retry),
            lambda: low.post_model_estimate(
                model, payload, model_provider=model_provider, timeout=timeout
            ),
        )
        return _estimate_result(body, headers)

    def submit(
        self,
        model: str,
        arguments: Mapping[str, Any],
        *,
        idempotency_key: str | None = None,
    ) -> RequestHandle:
        """Queue ``model`` with ``arguments`` and return a handle to the request.

        The queued counterpart of :meth:`run`, and the same request either way:
        ``model`` is the canonical ``{provider}/{model}`` id and ``arguments``
        is the partner model's own native JSON input, forwarded unchanged. The
        difference is when the server answers — here, as soon as the request is
        *accepted*, with the generation collected later through the returned
        :class:`~comfy_sdk.model_requests.RequestHandle`.

        Reach for it over :meth:`run` when the caller cannot hold a connection
        for the length of a generation: a web request that has to return now, a
        worker that submits in one process and collects in another, or a batch
        where the submits should all be in flight at once.

        **A fresh** ``Idempotency-Key`` **is minted per call**, which is what
        makes two deliberate submits of the same input two requests rather than
        one deduplicated request, while a transport-level retry *inside* this
        one call keeps the one key and so replays the original rather than
        queueing a second generation. Pass ``idempotency_key`` to choose the
        key yourself — the case that earns it is a lost response: the request
        may have been accepted and its id lost with the response, and resending
        under the same key is the only way back to it. The uniqueness rules are
        :meth:`run`'s, unchanged: the keyspace is the whole workspace's, so
        mint keys with real entropy and never from a guessable label.

        Every exception this raises carries that key on ``.idempotency_key``,
        for exactly that recovery.

        The surface is gated server side: a caller the queue is not switched on
        for is answered ``403`` ``not_enabled``, which arrives here as
        :class:`~comfy_sdk.router_exceptions.NotEnabled`. Nothing about the
        request is wrong in that case, and it is terminal — do not retry it.
        The same ``not_enabled`` also refuses a *model* whose partner answers a
        generation directly as bytes: such a model cannot yet be queued, nothing
        is queued or charged, and :meth:`run` serves it instead — so read
        ``detail`` before concluding the caller is not switched on. A caller
        with too many requests already waiting is refused ``429``
        ``queue_backlog_full``
        (:class:`~comfy_sdk.router_exceptions.QueueBacklogFull`), which clears
        as its own queued requests finish.

        When Router quotes the request's cost up front it arrives on the
        handle as :attr:`~comfy_sdk.model_requests.RequestHandle.estimate`, a
        :class:`~comfy_sdk.model_requests.CostEstimate`. ``None`` there means
        no quote is available — the estimate is off for the caller, or the
        submit was answered by an idempotent replay — and never "no charge".

        Router's bounded disclosure of the native fields its translation of the
        body could not carry is the handle's
        :attr:`~comfy_sdk.model_requests.RequestHandle.dropped_params`.
        """
        low = cast(ComfyLow, self._low)
        key = (
            validate_idempotency_key(idempotency_key)
            if idempotency_key is not None
            else new_idempotency_key()
        )
        # Snapshotted deeply before the first attempt, for the reason `run`
        # gives: a mutation between attempts would send a different body under
        # the one key, which is the same-key-different-body case the contract
        # refuses outright.
        payload = deepcopy(dict(arguments))
        retrier = Retrier(self._retry, now=_now)
        with translating(idempotency_key=key):
            while True:
                try:
                    body, headers = low.post_model_submit(model, payload, idempotency_key=key)
                    break
                except _CANDIDATE_FAILURES as exc:
                    delay = retrier.delay_before_retry(exc)
                    if delay is None:
                        raise
                    time.sleep(delay)
            request_id = _request_id_of(body)
            estimate = _estimate_of(body)
        return RequestHandle(
            low,
            model,
            request_id,
            self._retry,
            estimate=estimate,
            dropped_params=_dropped_params(headers.get(_DROPPED_PARAMS_HEADER)),
        )

    @overload
    def subscribe(
        self,
        model: str,
        arguments: Mapping[str, Any],
        *,
        on_queue_update: Callable[[QueueUpdate], Any] | None = None,
        timeout: None = None,
        idempotency_key: str | None = None,
        detach_on_timeout: bool = True,
    ) -> dict[str, Any] | BinaryResult: ...

    @overload
    def subscribe(
        self,
        model: str,
        arguments: Mapping[str, Any],
        *,
        on_queue_update: Callable[[QueueUpdate], Any] | None = None,
        timeout: float | None = None,
        idempotency_key: str | None = None,
        detach_on_timeout: Literal[False],
    ) -> dict[str, Any] | BinaryResult: ...

    @overload
    def subscribe(
        self,
        model: str,
        arguments: Mapping[str, Any],
        *,
        on_queue_update: Callable[[QueueUpdate], Any] | None = None,
        timeout: float | None,
        idempotency_key: str | None = None,
        detach_on_timeout: bool = True,
    ) -> dict[str, Any] | BinaryResult | DetachedRequest[RequestHandle]: ...

    def subscribe(
        self,
        model: str,
        arguments: Mapping[str, Any],
        *,
        on_queue_update: Callable[[QueueUpdate], Any] | None = None,
        timeout: float | None = None,
        idempotency_key: str | None = None,
        detach_on_timeout: bool = True,
    ) -> dict[str, Any] | BinaryResult | DetachedRequest[RequestHandle]:
        """Queue a request, follow it to completion, and return its result.

        :meth:`submit` plus polling plus
        :meth:`~comfy_sdk.model_requests.RequestHandle.get`, in one call — the
        ergonomic form for a caller who does want to wait but also wants to
        show progress while waiting. The return value is the provider's own
        payload, identical to what :meth:`run` would have returned — a ``dict``
        for JSON output, a :class:`BinaryResult` for a model whose partner
        answers a generation directly as bytes.

        ``on_queue_update`` is called with a
        :class:`~comfy_sdk.model_requests.QueueUpdate` each time the queue
        moves — first observation, every change of status or position, and the
        completion. It is called from this thread, so keep it quick; an
        exception it raises propagates and abandons the wait (the request keeps
        running server side).

        ``timeout`` is a **client-side** bound in seconds on the whole call —
        the submit's wait excluded only where its own retry policy is already
        running, then every poll, retry and pause, and the result fetch — with
        no server-side meaning: the queue's own timeouts are the server's.
        When it runs out this makes one bounded cancellation attempt.
        When Router refuses to cancel a dispatched request, a timed wait
        returns a :class:`DetachedRequest` with the original handle. Set
        ``detach_on_timeout=False`` to receive a ``TimeoutError`` with the
        original ``request_handle`` attached instead.
        If Router confirms completion, the SDK collects the result and
        reports completion through the callback. Cancellation failures are
        chained to the timeout. Recovery errors carry the original handle.

        A completion carrying an ``error_type`` — which is how the server
        reports a failure *and* a cancellation — raises the typed router
        exception rather than returning, so a ``200`` never comes back as a
        successful result.
        """
        # The clock starts here, before the submit, so ``timeout`` bounds the
        # whole call as documented and not only the polling after it.
        deadline = None if timeout is None else _now() + timeout
        handle = self.submit(model, arguments, idempotency_key=idempotency_key)
        # ``closing`` so the poll generator is finalised on every exit — the
        # completion, the timeout, and above all the one where the caller's
        # callback raises, which otherwise leaves it suspended until the
        # collector happens to reach it.
        with contextlib.closing(handle.iter_events(timeout=_remaining(deadline))) as updates:
            completion: QueueUpdate | None = None
            while True:
                # Only the *iteration* is inside the ``except TimeoutError``. A
                # callback is the caller's own code and may raise a
                # ``TimeoutError`` of its own — from an HTTP call it makes to
                # render progress, say — and catching that here would cancel a
                # perfectly healthy request on the strength of a failure that
                # had nothing to do with the wait.
                try:
                    update = next(updates)
                except StopIteration:
                    break
                except TimeoutError as timeout_error:
                    setattr(timeout_error, "request_handle", handle)
                    try:
                        handle._cancel_best_effort()
                    except InFlight as cancel_error:
                        if timeout is not None and detach_on_timeout:
                            return DetachedRequest(handle)
                        raise timeout_error from cancel_error
                    except AlreadyCompleted as cancel_error:
                        if isinstance(cancel_error.__cause__, _RouterCancelRefusal):
                            try:
                                return handle._get(_CANCEL_TIMEOUT, on_queue_update)
                            except _SUBSCRIBE_RECOVERY_FAILURES as recovery_error:
                                setattr(recovery_error, "request_handle", handle)
                                raise
                        raise timeout_error from cancel_error
                    except _CANCEL_FAILURES as cancel_error:
                        raise timeout_error from cancel_error
                    raise
                completion = update
                if on_queue_update is not None:
                    on_queue_update(update)
        return handle._collect(_completed(completion), budget=_remaining(deadline))

    def handle(self, model: str, request_id: str) -> RequestHandle:
        """Rebuild the handle for a request submitted anywhere.

        Takes no state beyond the two ids that address the request, so a
        process that never made the submit — a worker draining a queue of ids,
        a retry after a restart — reaches the same
        :class:`~comfy_sdk.model_requests.RequestHandle` the submitting process
        held, save for its
        :attr:`~comfy_sdk.model_requests.RequestHandle.estimate` and
        :attr:`~comfy_sdk.model_requests.RequestHandle.dropped_params`: both
        arrive only on the submit's response, so a rebuilt handle's are always
        ``None``, and a process that needs them must keep them with the ids. Makes
        no request of its own: an id that names nothing surfaces on
        the first :meth:`~comfy_sdk.model_requests.RequestHandle.status` or
        :meth:`~comfy_sdk.model_requests.RequestHandle.get`, as the server's
        own answer rather than as a guess made here.

        Both ids are validated locally — a malformed ``{provider}/{model}`` id
        or a ``request_id`` that is not a single path segment raises
        ``ValueError`` (a non-string raises ``TypeError``) rather than being
        pasted into a URL.
        """
        parse_model_id(model)
        parse_request_id(request_id)
        return RequestHandle(cast(ComfyLow, self._low), model, request_id, self._retry)

    # -- discovery: what can run, and what it takes ------------------------
    def list(
        self,
        *,
        cursor: str | None = None,
        limit: int | None = None,
        timeout: float | httpx.Timeout | None = DISCOVERY_TIMEOUT,
    ) -> ModelList:
        """The Router model catalog — every model this client can :meth:`run`.

        ``GET {router_base_url}/v2/models``, with the same host and credential
        as :meth:`run`. Iterate the returned
        :class:`~comfy_sdk.model_catalog.ModelList` to walk the whole catalog —
        it follows ``next_cursor`` page by page while ``has_more`` is true — or
        call its ``page()`` for exactly one page plus ``has_more``,
        ``next_cursor``, the ``limit`` actually served, and ``request_id``.
        Nothing is fetched until you do one or the other.

        ``cursor`` starts from a page an earlier walk handed you (it is opaque
        and only valid for that walk). ``limit`` is the page size, sent as
        given: the server defaults to 20 and clamps anything above 100 down to
        100 rather than rejecting it, and reports the size it served on the
        page. Each is sent only when set.

        ``timeout`` bounds each page request, defaulting to 30 seconds
        (:data:`~comfy_low.transport.DISCOVERY_TIMEOUT`); pass seconds, an
        ``httpx.Timeout``, or ``None`` to wait indefinitely. A failure raises
        the same typed :class:`~comfy_sdk.router_exceptions.RouterError`
        subclass :meth:`run` would, read off ``X-Comfy-Error-Type``.
        """
        return ModelList(
            cast(ComfyLow, self._low), self._retry, cursor=cursor, limit=limit, timeout=timeout
        )

    def schema(
        self,
        model: str,
        *,
        etag: str | None = None,
        timeout: float | httpx.Timeout | None = DISCOVERY_TIMEOUT,
    ) -> SchemaResult:
        """``model``'s input and output schemas, as a standalone OpenAPI document.

        ``GET {router_base_url}/v2/models/{provider}/{model}/openapi.json``.
        ``model`` is the same canonical ``{provider}/{model}`` id :meth:`run`
        takes, validated the same way before any request.

        Returns a :class:`~comfy_sdk.model_catalog.SchemaResult` carrying the
        parsed ``document``, its ``etag`` and the ``request_id``. Pass a stored
        ``etag`` to make the read conditional (``If-None-Match``): when the
        document has not changed the server answers ``304`` with no body, and
        this returns ``unchanged=True`` with ``document=None`` — not an
        exception. The SDK keeps no cache; storing the tag is the caller's.

        ``timeout`` defaults to 30 seconds, as on :meth:`list`. An unknown
        model raises :class:`~comfy_sdk.router_exceptions.ModelNotFound`, and
        every other failure the typed Router exception :meth:`run` would.
        """
        return get_schema(cast(ComfyLow, self._low), self._retry, model, etag=etag, timeout=timeout)


class AsyncModels(_ModelsBase):
    """``client.models`` on :class:`~comfy_sdk.client.AsyncComfy` — mirrors :class:`Models`."""

    def __init__(self, low: AsyncComfyLow, retry: RetryPolicy = DEFAULT_RETRY) -> None:
        self._low = low
        self._retry = retry

    async def _run(
        self,
        model: str,
        arguments: Mapping[str, Any],
        *,
        idempotency_key: str | None = None,
        model_provider: str | None = None,
        strict_mode: bool | None = None,
        fallback_provider: bool | str | None = None,
        respond_async: bool = False,
        timeout: float | httpx.Timeout | None = MODEL_RUN_TIMEOUT,
    ) -> tuple[dict[str, Any] | BinaryResult, Mapping[str, str], bool]:
        """Awaitable :meth:`Models.run` — same arguments, same result shape.

        This *is* the async form of ``run``: awaiting it on ``AsyncComfy`` is
        the whole difference from the sync client — including the model-id
        rule, the retry policy, the one-key-per-call rule, the failure raised
        when a resend is refused for key reuse, and the ``.idempotency_key``
        every exception it raises carries for the replay.
        See :meth:`Models.run`.
        """
        low = cast(AsyncComfyLow, self._low)
        key = (
            validate_idempotency_key(idempotency_key)
            if idempotency_key is not None
            else new_idempotency_key()
        )
        # Snapshotted deeply before the first attempt — see :meth:`Models.run`.
        # The window is wider here: the retry sleeps inside the caller's own
        # event loop, so another task is free to run and mutate `arguments`,
        # nested values included.
        payload = deepcopy(dict(arguments))
        started = _now()
        retrier = Retrier(self._retry, now=_now)
        # The most recent failure that could have claimed the key — see
        # :meth:`Models.run`.
        claimed: BaseException | None = None
        # The key is stamped onto whatever this raises: it is a local of this
        # frame, so an exception that propagates past it would otherwise take
        # the caller's only route back to an already-billed generation with it.
        with translating(idempotency_key=key):
            while True:
                try:
                    body, headers = await low.post_model_run(
                        model,
                        payload,
                        idempotency_key=key,
                        model_provider=model_provider,
                        strict_mode=strict_mode,
                        fallback_provider=fallback_provider,
                        respond_async=respond_async,
                        timeout=timeout,
                    )
                    break
                except _CANDIDATE_FAILURES as exc:
                    if claimed is not None and _is_key_reuse(exc):
                        # The rejected resend replaces nothing — see
                        # :meth:`Models.run`.
                        raise _resend_refused(_as_sdk_error(claimed, key)) from _as_sdk_error(
                            exc, key
                        )
                    delay = retrier.delay_before_retry(exc)
                    if delay is None:
                        raise
                    if may_have_claimed_key(exc):
                        claimed = exc
                    await asyncio.sleep(delay)
            if not isinstance(body, RunHandoff):
                return body, headers, False
            # Followed inside `translating` — see :meth:`Models._run`.
            handle = AsyncRequestHandle(low, model, _handoff_request_id(body, headers), self._retry)
            handle._request_timeout = timeout
            wait = _handoff_wait(respond_async, timeout, started)
            deadline = None if wait is None else _now() + wait
            completion: QueueUpdate | None = None
            try:
                async for update in handle.iter_events(timeout=wait):
                    completion = update
                output, collected = await handle._collect_with_headers(
                    _completed(completion), budget=_remaining(deadline)
                )
            except TimeoutError as exc:
                _handoff_timed_out(exc, key, headers)
                raise
            return output, _handoff_headers(headers, collected), True

    # -- the queued form: submit, hold a handle, collect ------------------
    async def run(
        self,
        model: str,
        arguments: Mapping[str, Any],
        *,
        idempotency_key: str | None = None,
        model_provider: str | None = None,
        strict_mode: bool | None = None,
        fallback_provider: bool | str | None = None,
        respond_async: bool = False,
        timeout: float | httpx.Timeout | None = MODEL_RUN_TIMEOUT,
    ) -> dict[str, Any] | BinaryResult:
        """Awaitable :meth:`Models.run` — same ``dict | BinaryResult`` result."""
        body, _, _ = await self._run(
            model,
            arguments,
            idempotency_key=idempotency_key,
            model_provider=model_provider,
            strict_mode=strict_mode,
            fallback_provider=fallback_provider,
            respond_async=respond_async,
            timeout=timeout,
        )
        return body

    async def run_detailed(
        self,
        model: str,
        arguments: Mapping[str, Any],
        *,
        idempotency_key: str | None = None,
        model_provider: str | None = None,
        strict_mode: bool | None = None,
        fallback_provider: bool | str | None = None,
        respond_async: bool = False,
        timeout: float | httpx.Timeout | None = MODEL_RUN_TIMEOUT,
    ) -> RouterRunResult:
        """Awaitable :meth:`Models.run_detailed` — same arguments, same result shape."""
        body, headers, handed_off = await self._run(
            model,
            arguments,
            idempotency_key=idempotency_key,
            model_provider=model_provider,
            strict_mode=strict_mode,
            fallback_provider=fallback_provider,
            respond_async=respond_async,
            timeout=timeout,
        )
        return _run_result(body, headers, handed_off=handed_off)

    # -- pricing: quote a call before running it ---------------------------
    async def estimate(
        self,
        model: str,
        arguments: Mapping[str, Any],
        *,
        model_provider: str | None = None,
        timeout: float | httpx.Timeout | None = DISCOVERY_TIMEOUT,
    ) -> CostEstimate:
        """Awaitable :meth:`Models.estimate` — same arguments, same result."""
        low = cast(AsyncComfyLow, self._low)
        payload = deepcopy(dict(arguments))
        body, headers = await _acall(
            _estimate_policy(self._retry),
            lambda: low.post_model_estimate(
                model, payload, model_provider=model_provider, timeout=timeout
            ),
        )
        return _estimate_result(body, headers)

    async def submit(
        self,
        model: str,
        arguments: Mapping[str, Any],
        *,
        idempotency_key: str | None = None,
    ) -> AsyncRequestHandle:
        """Awaitable :meth:`Models.submit` — same arguments, an async handle.

        Including the fresh-key-per-call rule and the ``.idempotency_key`` every
        exception carries for a lost-response recovery. See :meth:`Models.submit`.
        """
        low = cast(AsyncComfyLow, self._low)
        key = (
            validate_idempotency_key(idempotency_key)
            if idempotency_key is not None
            else new_idempotency_key()
        )
        payload = deepcopy(dict(arguments))
        retrier = Retrier(self._retry, now=_now)
        with translating(idempotency_key=key):
            while True:
                try:
                    body, headers = await low.post_model_submit(model, payload, idempotency_key=key)
                    break
                except _CANDIDATE_FAILURES as exc:
                    delay = retrier.delay_before_retry(exc)
                    if delay is None:
                        raise
                    await asyncio.sleep(delay)
            request_id = _request_id_of(body)
            estimate = _estimate_of(body)
        return AsyncRequestHandle(
            low,
            model,
            request_id,
            self._retry,
            estimate=estimate,
            dropped_params=_dropped_params(headers.get(_DROPPED_PARAMS_HEADER)),
        )

    @overload
    async def subscribe(
        self,
        model: str,
        arguments: Mapping[str, Any],
        *,
        on_queue_update: Callable[[QueueUpdate], Any] | None = None,
        timeout: None = None,
        idempotency_key: str | None = None,
        detach_on_timeout: bool = True,
    ) -> dict[str, Any] | BinaryResult: ...

    @overload
    async def subscribe(
        self,
        model: str,
        arguments: Mapping[str, Any],
        *,
        on_queue_update: Callable[[QueueUpdate], Any] | None = None,
        timeout: float | None = None,
        idempotency_key: str | None = None,
        detach_on_timeout: Literal[False],
    ) -> dict[str, Any] | BinaryResult: ...

    @overload
    async def subscribe(
        self,
        model: str,
        arguments: Mapping[str, Any],
        *,
        on_queue_update: Callable[[QueueUpdate], Any] | None = None,
        timeout: float | None,
        idempotency_key: str | None = None,
        detach_on_timeout: bool = True,
    ) -> dict[str, Any] | BinaryResult | DetachedRequest[AsyncRequestHandle]: ...

    async def subscribe(
        self,
        model: str,
        arguments: Mapping[str, Any],
        *,
        on_queue_update: Callable[[QueueUpdate], Any] | None = None,
        timeout: float | None = None,
        idempotency_key: str | None = None,
        detach_on_timeout: bool = True,
    ) -> dict[str, Any] | BinaryResult | DetachedRequest[AsyncRequestHandle]:
        """Awaitable :meth:`Models.subscribe` — same arguments, same result.

        ``on_queue_update`` may be a plain callable or a coroutine function;
        an awaitable it returns is awaited before the next poll, so an async
        callback does not need wrapping. See :meth:`Models.subscribe`.
        """
        deadline = None if timeout is None else _now() + timeout
        handle = await self.submit(model, arguments, idempotency_key=idempotency_key)
        completion: QueueUpdate | None = None
        cancellation: asyncio.Task[None] | None = None
        try:
            # ``aclosing`` for the reason ``Models.subscribe`` uses ``closing``,
            # and a sharper one: an async generator left suspended is finalised
            # by the event loop's own shutdown hook, well after this call
            # returned.
            async with contextlib.aclosing(
                handle.iter_events(timeout=_remaining(deadline))
            ) as updates:
                while True:
                    # Scoped to the iteration alone, for the reason
                    # `Models.subscribe` gives — and it bites harder here, where
                    # a callback that awaits anything under `asyncio.wait_for`
                    # raises `TimeoutError` natively.
                    try:
                        update = await anext(updates)
                    except StopAsyncIteration:
                        break
                    except TimeoutError as timeout_error:
                        setattr(timeout_error, "request_handle", handle)
                        cancellation = asyncio.create_task(
                            asyncio.wait_for(handle._cancel_best_effort(), _CANCEL_TIMEOUT + 1.0)
                        )
                        try:
                            await asyncio.shield(cancellation)
                        except InFlight as cancel_error:
                            if timeout is not None and detach_on_timeout:
                                return DetachedRequest(handle)
                            raise timeout_error from cancel_error
                        except AlreadyCompleted as cancel_error:
                            if isinstance(cancel_error.__cause__, _RouterCancelRefusal):
                                try:
                                    return await handle._get(_CANCEL_TIMEOUT, on_queue_update)
                                except _SUBSCRIBE_RECOVERY_FAILURES as recovery_error:
                                    setattr(recovery_error, "request_handle", handle)
                                    raise
                            raise timeout_error from cancel_error
                        except (*_CANCEL_FAILURES, asyncio.TimeoutError) as cancel_error:
                            raise timeout_error from cancel_error
                        raise
                    completion = update
                    if on_queue_update is not None:
                        outcome = on_queue_update(update)
                        if isinstance(outcome, Awaitable):
                            await outcome
        except asyncio.CancelledError:
            # Finish the same bounded cancellation if timeout recovery already
            # started one. Caller cancellation still propagates.
            if cancellation is None:
                cancellation = asyncio.create_task(
                    asyncio.wait_for(handle._cancel_best_effort(), _CANCEL_TIMEOUT + 1.0)
                )
            with contextlib.suppress(*_SUBSCRIBE_RECOVERY_FAILURES, asyncio.TimeoutError):
                await asyncio.shield(cancellation)
            raise
        return await handle._collect(_completed(completion), budget=_remaining(deadline))

    async def handle(self, model: str, request_id: str) -> AsyncRequestHandle:
        """Awaitable :meth:`Models.handle` — rebuild a handle from the two ids.

        Awaited for symmetry with the rest of the async client rather than
        because it does any I/O; it makes no request, exactly as the sync form
        makes none. See :meth:`Models.handle`.
        """
        parse_model_id(model)
        parse_request_id(request_id)
        return AsyncRequestHandle(cast(AsyncComfyLow, self._low), model, request_id, self._retry)

    # -- discovery: what can run, and what it takes ------------------------
    def list(
        self,
        *,
        cursor: str | None = None,
        limit: int | None = None,
        timeout: float | httpx.Timeout | None = DISCOVERY_TIMEOUT,
    ) -> AsyncModelList:
        """The Router model catalog on ``AsyncComfy`` — see :meth:`Models.list`.

        Not itself awaited: it returns an
        :class:`~comfy_sdk.model_catalog.AsyncModelList` at once, which
        ``async for`` walks page by page and whose ``page()`` is awaited for a
        single page. That keeps ``async for m in client.models.list():`` the
        one-liner it is in the sync client.
        """
        return AsyncModelList(
            cast(AsyncComfyLow, self._low), self._retry, cursor=cursor, limit=limit, timeout=timeout
        )

    async def schema(
        self,
        model: str,
        *,
        etag: str | None = None,
        timeout: float | httpx.Timeout | None = DISCOVERY_TIMEOUT,
    ) -> SchemaResult:
        """Awaitable :meth:`Models.schema` — same arguments, same result."""
        return await aget_schema(
            cast(AsyncComfyLow, self._low), self._retry, model, etag=etag, timeout=timeout
        )


__all__ = ["Models", "AsyncModels", "BinaryResult", "DetachedRequest", "RouterRunResult"]
