"""Handles for *queued* model requests — ``client.models.submit`` and friends.

The queued form of a model run. ``models.run`` holds one connection open until
the generation is finished; ``models.submit`` hands back a
:class:`RequestHandle` the moment the server accepts the request, and the
generation is collected later — from another coroutine, another process, or
another machine, since a handle is rehydratable from nothing but the model id
and the request id (``client.models.handle``).

**The server owns the queue.** Ordering, admission, retries, timeouts, billing
and expiry are all decided server side; this module adds polling and ergonomics
and nothing else. Anything here that looked like queue *behaviour* — a local
position estimate, a client-side retry of a rejected submit, an expiry clock —
would be a second, disagreeing implementation of a decision that has already
been made somewhere authoritative.

The shape is deliberately the one :mod:`comfy_sdk.jobs` already uses for
workflow jobs — submit, hold a handle, poll to a terminal state with adaptive
backoff, collect or cancel — rather than a second idiom for the same thing. Two
differences follow from the surface rather than from taste:

* **Terminal means ``COMPLETED``, and a failure is a completion.** The server
  reports a failed or cancelled request as ``COMPLETED`` carrying an
  ``error_type``, so a ``200`` is not the same thing as a success. Every path
  that reads a completion runs it through
  :func:`~comfy_sdk.router_exceptions.error_from_completion` and raises the
  typed router exception, which is what keeps a failed generation from being
  returned as a result. A status this SDK version has never heard of is treated
  as *not yet terminal* — the set grows on the server's release cycle, and
  guessing that an unknown state is finished would collect a result that does
  not exist yet.

* **There is no event stream.** :meth:`RequestHandle.iter_events` is the poll
  loop with its updates exposed, not SSE — the queue's streaming surfaces are
  not part of this. Polls are paced by the server's own ``Retry-After`` when it
  names one and by an adaptive backoff when it does not.
"""

from __future__ import annotations

import asyncio
import math
import re
import time
from collections.abc import AsyncGenerator, Awaitable, Callable, Generator, Iterator, Mapping
from dataclasses import dataclass, field, replace
from decimal import Decimal
from typing import Any, Generic, TypeVar

import httpx

from comfy_low.errors import ApiError, clean_body_excerpt
from comfy_low.transport import AsyncComfyLow, BinaryResult, ComfyLow, parse_request_id

from . import _core
from .exceptions import ComfyError, translating
from .retry import DEFAULT_RETRY, NO_RETRY, Retrier, RetryPolicy
from .router_exceptions import RouterError, error_from_completion

#: The one terminal queue status. Deliberately a single value rather than a
#: :data:`comfy_sdk._core.TERMINAL`-style set: the server does not express a
#: cancel or a failure as its own status, it expresses them as this status plus
#: an ``error_type``. Adding "CANCELED" here on the assumption it exists would
#: strand a caller whose request really did reach ``COMPLETED``.
COMPLETED = "COMPLETED"

#: Failures a poll is retried through, matching ``models.run``'s tuple exactly.
#: Being listed is not "retryable" — :meth:`~comfy_sdk.retry.RetryPolicy.should_retry`
#: decides that. What it buys is that anything else propagates untouched.
_CANDIDATE_FAILURES = (ApiError, RouterError, httpx.TransportError)

#: Expected failures from a best-effort cancel. Preserve them as the cause
#: of a subscribe timeout, or let an external async cancellation proceed.
#: An unexpected SDK failure still propagates.
_CANCEL_FAILURES = (ComfyError, httpx.HTTPError)

#: Ceiling, in seconds, on a server-named ``Retry-After`` between two polls.
#: The header is honoured because the server knows its own pace, but it is a
#: hint and not a bound, and taking it verbatim would let one ``Retry-After:
#: 86400`` park a thread for a day -- or an absurd-but-parseable value overflow
#: ``float()``. A minute is long enough that a request told to wait longer is
#: still polled rarely, and short enough that nothing is parked.
_MAX_PACE = 60

#: Floor, in seconds, on the per-request HTTP timeout derived from a caller's
#: remaining deadline. A sub-second bound cannot complete a TLS handshake, so
#: without the floor the last poll before a deadline would be a certain
#: transport failure rather than an answer.
_MIN_HTTP_TIMEOUT = 1.0

#: "No HTTP timeout of its own: use the client's." Distinct from ``None``, which
#: is a caller's explicit "no limit" and has to reach the request as that.
_INHERIT_TIMEOUT: Any = object()

#: HTTP timeout, in seconds, for the best-effort cleanup cancel ``subscribe``
#: issues after its own timeout -- see ``RequestHandle._cancel_best_effort``.
_CANCEL_TIMEOUT = 10.0

_now = time.monotonic


@dataclass(frozen=True)
class QueueUpdate:
    """One observation of a queued request's place in the queue.

    What :meth:`RequestHandle.status` returns, what
    :meth:`RequestHandle.iter_events` yields, and what ``subscribe``'s
    ``on_queue_update`` callback is handed.

    ``status`` is an **open string**, not an enum: a status added server side
    has to reach the caller as itself rather than as a decoding failure. Compare
    it against :data:`COMPLETED`, or read :attr:`is_completed`.
    """

    #: The request id this update is about — the same id
    #: ``client.models.handle`` rehydrates from.
    request_id: str
    #: The server's status for the request, verbatim. ``""`` when the response
    #: named none at all (a cancel answered ``204``, say).
    status: str
    #: Position in the queue when the server reported one, else ``None``. It is
    #: the server's number, never computed here.
    queue_position: int | None = None
    #: The failure bucket a completion carries, when it carries one. Present
    #: here as data; the raising is done by the methods that collect a result.
    error_type: str | None = None
    #: Seconds the server asked the caller to wait before polling again, from
    #: ``Retry-After``. ``None`` when it named no pace, in which case the
    #: adaptive backoff decides.
    retry_after: int | None = None
    #: The decoded response body, unmodified — the escape hatch for a field
    #: this dataclass does not model yet.
    raw: Mapping[str, Any] = field(default_factory=dict)

    @property
    def is_completed(self) -> bool:
        """Whether the request has reached the queue's one terminal status."""
        return self.status == COMPLETED

    def __repr__(self) -> str:
        position = "" if self.queue_position is None else f", queue_position={self.queue_position}"
        error = "" if self.error_type is None else f", error_type={self.error_type!r}"
        return (
            f"QueueUpdate(request_id={self.request_id!r}, status={self.status!r}{position}{error})"
        )


#: The ``source`` values that carry a figure. Anything else -- ``unknown`` or a
#: value added server side after this SDK version -- is read as no figure,
#: which is the spec's own rule for the field.
_QUOTED_SOURCES = ("exact", "estimated", "free")

#: A money string as the spec writes one: a plain non-negative decimal. Any
#: other string -- blank, ``NaN``, ``-1``, ``1e9`` -- is no figure, so a caller
#: can always hand :attr:`CostEstimate.amount` to ``Decimal``.
_DECIMAL_AMOUNT = re.compile(r"[0-9]+(?:\.[0-9]+)?")

#: Longest string kept on a :class:`RouterWarning`. Generous beside the error
#: excerpt's own limit, because the message is an explanation meant to be shown
#: whole, yet still bounded so one note cannot flood a log line.
_WARNING_TEXT_LIMIT = 1024


@dataclass(frozen=True)
class RouterWarning:
    """A non-blocking note about how the inputs of an accepted request combine.

    Plain data, not a Python :class:`Warning`: nothing is raised or emitted.
    Each string is the server's, made safe to print: unprintable characters
    become spaces, whitespace collapses, and the length is bounded.
    :attr:`CostEstimate.raw` keeps the text as it was sent.
    """

    #: A stable reason code such as ``setting_conflict``, and an open string:
    #: treat one you do not recognise as a generic warning.
    code: str
    #: The request field the note is about, as a path such as ``body.duration``.
    field: str
    #: A human-readable explanation. Do not parse it.
    message: str


@dataclass(frozen=True)
class CostEstimate:
    """Router's pre-flight cost quote for one model call.

    Returned by :meth:`comfy_sdk.models.Models.estimate`, which prices a call
    without running it, and exposed as :attr:`RequestHandle.estimate` on a
    queued submit, where it is read from the ``estimate`` object on the
    ``201`` body. It is priced before dispatch, in
    US dollars, at Comfy's standard **list price** -- or, for a model billed
    the cost its vendor reports, estimated from the vendor's published price
    list. It does not reflect negotiated or customer-specific rates, and it is
    not the final charge: the settled charge in the workspace's usage and
    billing records is what is paid.

    ``source`` is an **open string** and says how much to trust the figure:
    ``exact`` carries :attr:`amount` (exact *at list price*, not the
    workspace's charge); ``free`` carries an :attr:`amount` of ``"0"``, because
    the rate card prices the request at zero; ``estimated`` carries
    :attr:`min_amount` and :attr:`max_amount` and no :attr:`amount`;
    ``unknown`` carries neither, and a :attr:`reason`. Any other value is read
    as ``unknown`` (:attr:`is_unknown`), as the spec directs, and its figures
    are dropped (they stay in :attr:`raw`). Only :attr:`is_free` means free --
    an absent :attr:`amount` never does. Each ``source`` keeps only the figures
    it promises -- an ``estimated`` quote never carries an :attr:`amount`, an
    ``exact`` one never carries bounds -- and those are always present: an
    ``exact`` or ``free`` quote whose :attr:`amount`, or an ``estimated`` one
    whose bounds, cannot be read is no quote at all, and so is a ``free`` quote
    any of whose figures is non-zero.

    Money is the server's decimal **string**, kept verbatim and never coerced
    to a float, so ``"0.04"`` stays exactly ``"0.04"``; the ``*_cents`` and
    :attr:`credits` fields are the server's numbers for arithmetic.

    It is **not a price lock**: the run is charged at the rates in force when
    it is rated, not at :attr:`pricing_as_of`.
    """

    #: ``exact`` | ``estimated`` | ``free`` | ``unknown``, verbatim — and
    #: possibly a value this SDK version has never heard of. Branch on
    #: :attr:`is_exact`, :attr:`is_estimated`, :attr:`is_free` and
    #: :attr:`is_unknown` rather than comparing.
    source: str
    #: Always ``USD`` today.
    currency: str
    #: The provider leg the quote is for — on a queued submit, the leg that runs.
    provider: str
    #: The canonical ``{provider}/{model}`` id the quote is for.
    model: str
    #: When the rate card the quote was priced from was fetched (or, when no
    #: card was read, when the quote was answered), as the server's string.
    pricing_as_of: str
    #: Dollars as a decimal string. Present only when ``source`` is ``exact``
    #: or ``free`` (where it is ``"0"``).
    amount: str | None = None
    #: The lower bound in dollars as a decimal string; ``estimated`` only.
    min_amount: str | None = None
    #: The upper bound in dollars as a decimal string; ``estimated`` only.
    max_amount: str | None = None
    #: :attr:`amount` in US cents, unrounded.
    amount_cents: float | None = None
    #: :attr:`min_amount` in US cents, unrounded.
    min_amount_cents: float | None = None
    #: :attr:`max_amount` in US cents.
    max_amount_cents: float | None = None
    #: :attr:`amount` in Comfy credits, rounded to two decimals.
    credits: float | None = None
    #: Why no figure could be given — present only when ``source`` is
    #: ``unknown``: ``not_quotable``, ``unpriced_model``, ``byok`` or
    #: ``pricing_unavailable``, and an open string like :attr:`source`.
    reason: str | None = None
    #: The decoded quote object, unmodified — the escape hatch for a
    #: field this dataclass does not model yet. Left out of the hash, so a
    #: quote stays hashable like the frozen value it is.
    raw: Mapping[str, Any] = field(default_factory=dict, hash=False)
    #: Non-blocking notes about the request's inputs, from the quote object
    #: itself. Router sets them there only on its standalone estimate route
    #: (:meth:`comfy_sdk.models.Models.estimate`); a queued submit returns its
    #: warnings beside the ``estimate``, not in it, so on
    #: :attr:`RequestHandle.estimate` this is expected to be empty and does
    #: **not** mean the submit had no warnings.
    warnings: tuple[RouterWarning, ...] = ()

    @property
    def is_exact(self) -> bool:
        """Whether the quote is a single figure, in :attr:`amount`."""
        return self.source == "exact"

    @property
    def is_estimated(self) -> bool:
        """Whether the quote is a range, in :attr:`min_amount` / :attr:`max_amount`."""
        return self.source == "estimated"

    @property
    def is_free(self) -> bool:
        """Whether the rate card prices the request at zero — a known zero
        :attr:`amount`, as opposed to :attr:`is_unknown`'s absent one."""
        return self.source == "free"

    @property
    def is_unknown(self) -> bool:
        """Whether the quote carries no figure — ``unknown``, or any unrecognised
        ``source``."""
        return self.source not in _QUOTED_SOURCES

    def __repr__(self) -> str:
        amounts = "".join(
            f", {name}={value!r}"
            for name, value in (
                ("amount", self.amount),
                ("min_amount", self.min_amount),
                ("max_amount", self.max_amount),
                ("reason", self.reason),
            )
            if value is not None
        )
        return f"CostEstimate(source={self.source!r}{amounts})"


def _retry_after_seconds(headers: httpx.Headers) -> int | None:
    """``Retry-After`` as a positive whole number of seconds, or ``None``.

    Non-positive and unparseable values are dropped rather than honoured, for
    the reason :class:`~comfy_sdk.retry.Retrier` gives for the same check: a
    pace of zero names no pace, and taking it verbatim turns a server that
    keeps answering it into a zero-delay poll loop.
    """
    raw = headers.get("Retry-After")
    if raw is None:
        return None
    try:
        seconds = int(raw)
    except ValueError:
        return None
    return seconds if seconds > 0 else None


def _text(value: Any) -> str | None:
    """A body field as a non-empty, stripped string, or ``None``.

    The same reading :func:`~comfy_sdk.router_exceptions.error_from_completion`
    gives ``error_type``, so an update and the raising path cannot disagree
    about whether a blank bucket is a failure.
    """
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    return stripped or None


def _update_from(
    payload: Any, headers: httpx.Headers, *, request_id: str, require_status: bool = False
) -> QueueUpdate:
    """Build a :class:`QueueUpdate` from one response.

    ``request_id`` is the id the call was addressed by, and it is the one the
    update carries: the body's copy is server-controlled and unvalidated, and
    an update that named a different request from the one it was asked about
    would be wrong in exactly the place a caller pastes into a support ticket.
    It is also what keeps an update from a body-less ``204`` cancel still
    identifying the request it is about.

    ``require_status`` is set by the authoritative status read, where a body
    naming no status is not a state to poll again but a response this SDK
    cannot act on -- treating it as "not yet terminal" would poll a ``200 {}``
    forever. It stays off for the cancel, whose ``204`` legitimately names none.
    """
    if not isinstance(payload, Mapping):
        raise ComfyError(
            "the queue answered with a body that is not a JSON object, so the request's "
            "state cannot be read from it",
            code="invalid_response",
        )
    status = payload.get("status")
    if not isinstance(status, str):
        status = ""
    if require_status and not status.strip():
        raise ComfyError(
            "the status read answered without naming a status, so the request's state is unknown",
            code="invalid_response",
        )
    position = payload.get("queue_position")
    return QueueUpdate(
        request_id=request_id,
        status=status,
        queue_position=position
        if isinstance(position, int) and not isinstance(position, bool)
        else None,
        error_type=_text(payload.get("error_type")),
        retry_after=_retry_after_seconds(headers),
        raw=dict(payload),
    )


def _request_id_of(payload: Any) -> str:
    """The request id a submit response names, or a :class:`ComfyError`.

    A submit whose response carries no usable id is unusable in the specific
    way that matters here: the work may well have been accepted and billed, and
    the caller has been left with no way to reach it. That is a failure of the
    call, so it is raised rather than papered over with a placeholder id that
    would 404 on the first poll.
    """
    if not isinstance(payload, Mapping):
        raise ComfyError(
            "the queue accepted the request but answered with a body that is not a JSON "
            "object, so no request_id could be read from it",
            code="invalid_response",
        )
    request_id = payload.get("request_id")
    if not isinstance(request_id, str) or not request_id:
        raise ComfyError(
            "the queue accepted the request but its response named no request_id, so the "
            "request cannot be polled, collected or cancelled",
            code="invalid_response",
        )
    try:
        # The id becomes a path segment on every later call, so it is held to
        # the same rule a caller-supplied one is. Failing here rather than on
        # the first poll keeps the failure next to the response that caused it
        # — and next to the `Idempotency-Key` that can recover the request.
        return parse_request_id(request_id)
    except ValueError as exc:
        raise ComfyError(
            f"the queue named a request_id that cannot address a route: {exc}",
            code="invalid_response",
        ) from exc


def _warnings_of(value: Any) -> tuple[RouterWarning, ...]:
    """The readable entries of a ``warnings`` array; never raises.

    An entry missing one of its three required strings, or naming a blank one,
    is dropped on its own: the notes are advisory, so a malformed one must not
    cost the caller the quote it arrived with. The strings are server-controlled
    text meant for display, so they are cleaned as error messages are.
    """
    if not isinstance(value, list):
        return ()
    found: list[RouterWarning] = []
    for entry in value:
        if not isinstance(entry, Mapping):
            continue
        code, where, message = (
            clean_body_excerpt(entry.get(name), limit=_WARNING_TEXT_LIMIT)
            for name in ("code", "field", "message")
        )
        if code is not None and where is not None and message is not None:
            found.append(RouterWarning(code=code, field=where, message=message))
    return tuple(found)


def _estimate_of(payload: Any) -> CostEstimate | None:
    """The cost quote a submit response carries, or ``None``.

    Never raises: by the time this runs the submit has succeeded and the
    request is queued, so a quote that is absent or malformed is "no quote",
    not a failure of the call. The quote itself is nested under the body's
    ``estimate`` object; see :func:`_parse_cost_estimate` for how it is read.
    """
    if not isinstance(payload, Mapping):
        return None
    estimate = payload.get("estimate")
    if not isinstance(estimate, Mapping):
        return None
    return _parse_cost_estimate(estimate)


def _estimate_response_of(payload: Any) -> CostEstimate | None:
    """The quote on the standalone estimate route's own ``200`` body, or ``None``.

    That route answers the quote directly as its body — unlike the queued
    submit, which nests it under an ``estimate`` object — so this reads
    ``payload`` itself rather than one of its fields. Still never raises, for
    the reason :func:`_estimate_of` gives: a malformed body is "no quote", and
    it is :meth:`~comfy_sdk.models.Models.estimate` that turns that into the
    SDK's own failure, because on this route — unlike a submit — an unreadable
    ``200`` has no quote to fall back on.
    """
    if not isinstance(payload, Mapping):
        return None
    return _parse_cost_estimate(payload)


def _parse_cost_estimate(estimate: Mapping[str, Any]) -> CostEstimate | None:
    """A :class:`CostEstimate` read field by field out of ``estimate``, or ``None``.

    Shared by :func:`_estimate_of` (the queued submit's nested object) and
    :func:`_estimate_response_of` (the standalone estimate route's own body) —
    same shape, two places it shows up on the wire. An optional field of the
    wrong type is left ``None`` rather than coerced, and a missing or
    mistyped required field drops the whole quote — a half-read quote is
    worse than none.
    """

    def text(name: str) -> str | None:
        value = estimate.get(name)
        return value if isinstance(value, str) and value.strip() else None

    def money(name: str) -> str | None:
        value = estimate.get(name)
        if isinstance(value, str) and _DECIMAL_AMOUNT.fullmatch(value):
            return value
        return None

    def number(name: str) -> float | None:
        value = estimate.get(name)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        try:
            result = float(value)
        except OverflowError:  # an integer too large for a float is no figure
            return None
        # NaN slips past every comparison a spend guard makes, and a negative
        # charge is no figure either.
        return result if math.isfinite(result) and result >= 0 else None

    source = text("source")
    currency = text("currency")
    provider = text("provider")
    model = text("model")
    pricing_as_of = text("pricing_as_of")
    if (
        source is None
        or currency is None
        or provider is None
        or model is None
        or pricing_as_of is None
    ):
        return None
    base = CostEstimate(
        source=source,
        currency=currency,
        provider=provider,
        model=model,
        pricing_as_of=pricing_as_of,
        raw=dict(estimate),
        warnings=_warnings_of(estimate.get("warnings")),
    )
    if source not in _QUOTED_SOURCES:
        # Read as `unknown`, which carries no figure whatever else arrived.
        return replace(base, reason=text("reason"))
    # Each source keeps only the figures it promises; anything else it arrived
    # with stays in `raw`, so an `estimated` quote can never be read as exact.
    if source == "estimated":
        min_amount, max_amount = money("min_amount"), money("max_amount")
        if min_amount is None or max_amount is None:
            return None
        # Both already match `_DECIMAL_AMOUNT`, so `Decimal` cannot raise; a
        # reversed range is a quote nobody can act on.
        if Decimal(min_amount) > Decimal(max_amount):
            return None
        return replace(
            base,
            min_amount=min_amount,
            max_amount=max_amount,
            min_amount_cents=number("min_amount_cents"),
            max_amount_cents=number("max_amount_cents"),
        )
    amount = money("amount")
    if amount is None:
        return None
    # A `free` quote that names a non-zero price in any of its three figures
    # contradicts itself, and reading any one of them would be a guess. The
    # cents and credits are checked as they arrived: `number` reads a negative,
    # non-finite or wrong-typed figure as absent, and an absent figure must not
    # pass for a zero one.
    amount_cents, credits = number("amount_cents"), number("credits")
    if source == "free" and (
        Decimal(amount) != 0
        or any(
            estimate.get(name) is not None and figure != 0
            for name, figure in (("amount_cents", amount_cents), ("credits", credits))
        )
    ):
        return None
    return replace(base, amount=amount, amount_cents=amount_cents, credits=credits)


def _raise_for_completion(payload: Any, *, request_id: str, envelope_only: bool = False) -> None:
    """Raise the typed router exception a completion reports, if it reports one.

    The gate behind "a ``200`` with an error payload is never returned as
    success". It runs on the terminal status read *and* on the collected
    result, because either can be the response that carries the ``error_type``
    and checking only one leaves the other handing a failure back as data.

    ``envelope_only`` is for the result route, and it is a deliberate
    narrowing rather than caution. That route's body is the **provider's own
    payload**, forwarded verbatim — a partner model is free to have a field
    called ``error_type`` in its native output, and turning one of those into a
    raised exception would fail a generation that succeeded. So on that body an
    ``error_type`` only counts when it arrives inside the queue's own envelope,
    which is what a ``COMPLETED`` status alongside it identifies. The status
    read has no such ambiguity and is checked unconditionally, so the failure
    the server reports where it is authoritative is never the one that gets
    missed.
    """
    if not isinstance(payload, Mapping):
        # A partner's native output is whatever JSON document the partner
        # answers with -- an array or a bare value is a result, not an
        # envelope, and there is nothing in it the queue could have reported.
        return
    if envelope_only and payload.get("status") != COMPLETED:
        return
    error = error_from_completion(payload, request_id=request_id)
    if error is not None:
        raise error


def _changed(previous: QueueUpdate | None, current: QueueUpdate) -> bool:
    """Whether ``current`` is worth reporting given ``previous``.

    The first observation always is. After that, only a change in the two
    fields a caller renders — the status and the queue position — counts, so a
    progress bar is not redrawn once a second for a request that has not moved.
    """
    if previous is None:
        return True
    return (previous.status, previous.queue_position) != (current.status, current.queue_position)


def _pace(update: QueueUpdate, backoff: Iterator[float]) -> float:
    """Seconds to wait before the next poll.

    A pace the server named beats the schedule guessed here — that is the whole
    point of ``Retry-After`` — and the adaptive backoff carries the interval
    when it named none. The backoff is advanced either way so the schedule does
    not restart from its floor the moment the server stops naming a pace. The
    named pace is capped at :data:`_MAX_PACE`: a hint, honoured, but not a bound
    a single header can park the caller behind.
    """
    scheduled = next(backoff)
    if update.retry_after is None:
        return scheduled
    return float(min(update.retry_after, _MAX_PACE))


def _remaining(deadline: float | None) -> float | None:
    """Seconds left before ``deadline``, or ``None`` when there is no deadline."""
    return None if deadline is None else deadline - _now()


def _completed(update: QueueUpdate | None) -> QueueUpdate:
    """The terminal update the poll loop ended on.

    ``iter_events`` always yields the completion — the status it carries
    differs from every update before it, and the loop only returns once it has
    seen one — so ``None`` here is unreachable rather than a state to handle. It
    is still checked, because the alternative is a ``None`` dereference in the
    middle of collecting a result if that ever stops being true.
    """
    if update is None:  # pragma: no cover - unreachable; see the docstring
        raise ComfyError(
            "the poll loop ended without observing a completion", code="invalid_response"
        )
    return update


def _last(updates: Iterator[QueueUpdate]) -> QueueUpdate:
    """Drain ``updates`` and return the final one — the completion."""
    final: QueueUpdate | None = None
    for update in updates:
        final = update
    return _completed(final)


def _timed_out(request_id: str, timeout: float | None, update: QueueUpdate | None) -> TimeoutError:
    status = "unknown" if update is None else update.status
    return TimeoutError(
        f"model request {request_id} not complete after {timeout}s (status={status!r})"
    )


def _bounded(policy: RetryPolicy, budget: float | None) -> RetryPolicy:
    """``policy`` with both of its elapsed budgets capped at ``budget`` seconds.

    How a caller's deadline reaches the retrier: a poll made with two seconds
    left must not be allowed a minute of retries, and one made with nothing
    left gets exactly one attempt (a zero ``max_elapsed`` is ``NO_RETRY``).
    """
    if budget is None:
        return policy
    left = max(budget, 0.0)
    return replace(
        policy,
        max_elapsed=min(policy.max_elapsed, left),
        collect_max_elapsed=min(policy.collect_max_elapsed, left),
    )


def _http_timeout(budget: float | None, fallback: Any = _INHERIT_TIMEOUT) -> dict[str, Any]:
    """Keyword arguments bounding one low-level call's HTTP timeout by ``budget``.

    With no budget, ``fallback`` applies -- ``None`` included, which is an
    explicit "no limit" -- unless it is :data:`_INHERIT_TIMEOUT`, when the
    client's own timeout does. A budget is floored at
    :data:`_MIN_HTTP_TIMEOUT` for the reason given there.
    """
    if budget is None:
        return {} if fallback is _INHERIT_TIMEOUT else {"timeout": fallback}
    return {"timeout": max(budget, _MIN_HTTP_TIMEOUT)}


class _RequestHandleBase:
    """State and read-only views shared by the sync and async handles."""

    _model: str
    _request_id: str
    _retry: RetryPolicy
    _estimate: CostEstimate | None
    _dropped_params: tuple[str, ...] | None
    #: The per-request HTTP timeout a poll or result fetch uses when it has no
    #: budget of its own. :data:`_INHERIT_TIMEOUT` -- every handle a caller
    #: builds -- is the client's timeout; ``models.run`` following a ``202``
    #: handoff sets the run's own ``timeout`` here (``None``, no limit,
    #: included), so each read keeps the limits the run was called with rather
    #: than falling back to the client's.
    _request_timeout: Any = _INHERIT_TIMEOUT

    @property
    def model(self) -> str:
        """The canonical ``{provider}/{model}`` id this request was submitted to.

        Part of the handle's identity rather than a convenience: every route in
        this family is addressed by the model id *and* the request id, which is
        why ``client.models.handle`` takes both.
        """
        return self._model

    @property
    def request_id(self) -> str:
        """The server-minted id for this request — all a rehydration needs."""
        return self._request_id

    @property
    def estimate(self) -> CostEstimate | None:
        """Router's pre-flight cost quote for this request, or ``None``.

        ``None`` means **no quote is available — never "no charge"**. It is
        ``None`` when the estimate is not enabled for the caller; when the
        submit was answered by an idempotent replay (``Idempotent-Replayed:
        true``), because the original quote is not stored — and the SDK's own
        transport-level retry inside one ``submit`` can be answered by such a
        replay; and always on a handle rebuilt with ``client.models.handle``.

        Branch on ``is not None``; when a quote is present,
        :attr:`CostEstimate.source` says how much to trust the figure. It is a
        list-price quote, not the workspace's final charge (the settled usage
        and billing records are), and not a price lock: the run is charged at
        the rates in force when rated.
        """
        return self._estimate

    @property
    def dropped_params(self) -> tuple[str, ...] | None:
        """Router's disclosure of what translation could not carry, or ``None``.

        Read from ``X-Comfy-Router-Dropped-Params`` on the submit's own
        response; entries name dropped native fields and why, as
        :attr:`~comfy_sdk.RouterRunResult.dropped_params` does for a run. Like
        it, the disclosure is bounded in size, so it may not be a complete list:
        an entry may be cut (it ends in ``…``) or stand for several fields, and
        a final entry may state how many were left out, a lower bound on the
        fields affected.

        On a handle ``client.models.submit`` returned, ``None`` means no
        translation ran or it dropped nothing. The queue's status and result
        responses do not carry the header, so it is always ``None``, meaning
        "not disclosed", on a handle rebuilt with ``client.models.handle``. A
        same-key replay of the submit carries the original's value, unlike
        :attr:`estimate`.
        """
        return self._dropped_params

    def __repr__(self) -> str:
        estimate = "" if self._estimate is None else f", estimate={self._estimate.source!r}"
        return (
            f"{type(self).__name__}(model={self._model!r}, "
            f"request_id={self._request_id!r}{estimate})"
        )


class RequestHandle(_RequestHandleBase):
    """A queued model request on :class:`~comfy_sdk.client.Comfy`.

    Built by ``client.models.submit`` and by ``client.models.handle``; there is
    nothing to construct by hand, and nothing in it that a second process
    cannot rebuild from :attr:`model` and :attr:`request_id` -- except
    :attr:`estimate` and :attr:`dropped_params`, which arrive only on the
    submit's response. Keep them alongside the two ids if a later process needs
    them.
    """

    def __init__(
        self,
        low: ComfyLow,
        model: str,
        request_id: str,
        retry: RetryPolicy = DEFAULT_RETRY,
        *,
        estimate: CostEstimate | None = None,
        dropped_params: tuple[str, ...] | None = None,
    ) -> None:
        self._low = low
        self._model = model
        self._request_id = request_id
        self._retry = retry
        self._estimate = estimate
        self._dropped_params = dropped_params

    # -- polling (authoritative) ------------------------------------------
    def status(self) -> QueueUpdate:
        """Poll the queue once and return what it said.

        One request, no waiting — the queued surface's counterpart to
        :meth:`comfy_sdk.jobs.Job.refresh`. It reports a completion carrying an
        ``error_type`` as data on :attr:`QueueUpdate.error_type` rather than
        raising: this is the read a caller uses to *look*, and the raising
        belongs to :meth:`get`, which is the one that hands back a result.
        """
        return self._status(budget=None)

    def _status(self, *, budget: float | None) -> QueueUpdate:
        """One authoritative poll, bounded by ``budget`` seconds when one is given.

        The bound covers the whole call — the HTTP request and any retry of it
        — so a caller's ``timeout`` on :meth:`iter_events` is a bound on the
        loop and not only on the pauses between its polls.
        """
        with translating():
            payload, headers = self._call(
                lambda: self._low.get_model_request_status(
                    self._model, self._request_id, **_http_timeout(budget, self._request_timeout)
                ),
                budget=budget,
            )
        return _update_from(payload, headers, request_id=self._request_id, require_status=True)

    def iter_events(self, timeout: float | None = None) -> Generator[QueueUpdate, None, None]:
        """Poll to completion, yielding an update whenever the queue moves.

        The first observation is always yielded; after that only a change in
        status or queue position is. The final yield is the completion itself,
        after which the iterator stops — it does *not* raise for a completion
        carrying an ``error_type``, because this is a view of the queue's
        progress and a caller who wants the result calls :meth:`get`, which
        does raise.

        ``timeout`` is a client-side bound in seconds on the whole loop — the
        polls, their retries and the pauses between them, not the pauses alone
        — and ``None`` polls until the server says the request is done. The
        first poll is always made, so ``timeout=0`` reads "look once". Past the
        bound no further poll is started, and the last one is held to what is
        left of it (with a floor of :data:`_MIN_HTTP_TIMEOUT` so it can still
        complete a handshake), so the loop overruns its bound by at most one
        such request. Exceeding it raises ``TimeoutError`` and leaves the
        request running — the queue is the server's, so a local clock running
        out says nothing about it. Cancelling on the way out is
        ``models.subscribe``'s behaviour, deliberately not this one's: an
        iterator that cancelled the work it was iterating would make a ``for``
        loop with a ``break`` destructive.
        """
        deadline = None if timeout is None else _now() + timeout
        backoff = _core.backoff_schedule()
        previous: QueueUpdate | None = None
        while True:
            remaining = _remaining(deadline)
            if previous is not None and remaining is not None and remaining <= 0:
                raise _timed_out(self._request_id, timeout, previous)
            update = self._status(budget=remaining)
            if _changed(previous, update):
                yield update
            previous = update
            if update.is_completed:
                return
            remaining = _remaining(deadline)
            if remaining is not None and remaining <= 0:
                raise _timed_out(self._request_id, timeout, update)
            delay = _pace(update, backoff)
            time.sleep(delay if remaining is None else min(delay, remaining))

    def get(self, timeout: float | None = None) -> dict[str, Any] | BinaryResult:
        """Wait for the request to complete and return the provider's payload.

        The result is a ``dict`` for a model whose partner answers JSON and a
        :class:`~comfy_sdk.BinaryResult` for one whose partner answers a
        generation directly as bytes — the same ``dict | BinaryResult`` branch
        ``models.run`` returns for the same model and arguments, since this
        route's ``200`` declares the identical ``application/json`` / ``*/*``
        pair. A partner's JSON output that is an array or a bare value rather
        than an object is still handed back unchanged rather than rejected,
        since the payload is the partner's and not this SDK's to reshape — but
        that is robustness against an off-contract payload, not a third
        supported return type.

        Raises the typed router exception
        (:mod:`comfy_sdk.router_exceptions`) when the completion carries an
        ``error_type``, which is how the server reports a failed *or* cancelled
        request. ``timeout`` bounds the wait exactly as it does on
        :meth:`iter_events`, the result fetch included, and raises
        ``TimeoutError`` without cancelling.

        Calling it on a request that has already completed is one status poll
        and one fetch, so collecting a result twice — or from a second process
        — costs no more than the first time.
        That holds only while the server still stores the result: once it has
        aged out, the fetch raises
        :class:`~comfy_sdk.router_exceptions.ResultExpired`, which is permanent
        for that request — submit a new one to run the model again. Under a
        zero-data-retention workspace the result is removed shortly after the
        first collect, so a second collect is not safe to rely on there: keep
        the result you got the first time.
        """
        return self._get(timeout)

    def _get(
        self, timeout: float | None, on_completed: Callable[[QueueUpdate], None] | None = None
    ) -> dict[str, Any] | BinaryResult:
        deadline = None if timeout is None else _now() + timeout
        completion = _last(self.iter_events(timeout=timeout))
        if on_completed is not None:
            on_completed(completion)
        return self._collect(completion, budget=_remaining(deadline))

    def _collect(
        self, completion: QueueUpdate, *, budget: float | None = None
    ) -> dict[str, Any] | BinaryResult:
        """Turn an observed completion into a result, or into the typed error.

        Split out of :meth:`get` so ``models.subscribe`` — which has already
        polled its way to the completion — can collect from the update it is
        holding instead of spending one more status request re-discovering it.
        ``budget`` is what is left of the caller's deadline, and bounds the
        fetch the way :meth:`_status` bounds a poll.
        """
        return self._collect_with_headers(completion, budget=budget)[0]

    def _collect_with_headers(
        self, completion: QueueUpdate, *, budget: float | None = None
    ) -> tuple[dict[str, Any] | BinaryResult, httpx.Headers]:
        """:meth:`_collect`, plus the result fetch's response headers.

        For ``models.run_detailed`` following a ``202`` handoff, whose
        :class:`~comfy_sdk.models.RouterRunResult` is read off the headers of
        the response that carried the output.
        """
        _raise_for_completion(completion.raw, request_id=self._request_id)
        deadline = None if budget is None else _now() + budget
        with translating():
            payload, headers = self._call(
                lambda: self._low.get_model_request_result(
                    self._model,
                    self._request_id,
                    **_http_timeout(_remaining(deadline), self._request_timeout),
                ),
                budget=budget,
                result_read=True,
            )
        # Checked again on the result body: which of the two responses carries
        # the `error_type` is the server's choice, and reading only one of them
        # is how a failure gets returned as a result. A `BinaryResult` is not a
        # `Mapping` and so never carries one -- it is bytes, not an envelope.
        _raise_for_completion(payload, request_id=self._request_id, envelope_only=True)
        return payload, headers

    def cancel(self) -> QueueUpdate:
        """Ask the server to cancel this request.

        A request, not a guarantee — exactly as it is for a workflow job. A
        request that has already completed stays completed, so read the returned
        update's :attr:`~QueueUpdate.status`, or poll :meth:`status`, rather
        than assuming the work stopped. A deployment that answers with no body
        gives an update whose ``status`` is ``""``; the authoritative state is
        the next :meth:`status`.
        """
        with translating():
            payload, headers = self._call(
                lambda: self._low.put_model_request_cancel(self._model, self._request_id)
            )
        return _update_from(payload, headers, request_id=self._request_id)

    def _cancel_best_effort(self) -> None:
        """The cleanup cancel ``models.subscribe`` issues after its own timeout.

        One attempt under :data:`~comfy_sdk.retry.NO_RETRY` and a short HTTP
        bound, because it runs inside the handling of a ``TimeoutError`` the
        caller is about to see: a cancel that rode the client's full retry
        policy could hold that caller for the whole of ``max_elapsed`` — or
        ``collect_max_elapsed``, if the cancel were answered with a paced
        ``429`` — after they had already stopped waiting.
        """
        with translating():
            self._call(
                lambda: self._low.put_model_request_cancel(
                    self._model, self._request_id, timeout=_CANCEL_TIMEOUT
                ),
                policy=NO_RETRY,
            )

    def _call(
        self,
        send: Callable[[], tuple[dict[str, Any] | BinaryResult, httpx.Headers]],
        *,
        budget: float | None = None,
        policy: RetryPolicy | None = None,
        result_read: bool = False,
    ) -> tuple[dict[str, Any] | BinaryResult, httpx.Headers]:
        """Run one queue call under the client's retry policy.

        The same ``Retrier`` ``models.run`` uses, constructed per call because
        its budget runs from its construction: a poll loop that shared one
        would spend the whole budget on its first hour of polling and then
        surface the next blip as a hard failure. What it buys here is that a
        ``429`` naming a ``Retry-After`` paces the poll instead of ending it.
        ``budget`` caps that policy's elapsed budgets at what is left of the
        caller's deadline; ``policy`` substitutes another policy outright.
        """
        retrier = Retrier(
            _bounded(policy or self._retry, budget), now=_now, result_read=result_read
        )
        while True:
            try:
                return send()
            except _CANDIDATE_FAILURES as exc:
                delay = retrier.delay_before_retry(exc)
                if delay is None:
                    raise
                time.sleep(delay)


class AsyncRequestHandle(_RequestHandleBase):
    """A queued model request on :class:`~comfy_sdk.client.AsyncComfy` — mirrors
    :class:`RequestHandle`."""

    def __init__(
        self,
        low: AsyncComfyLow,
        model: str,
        request_id: str,
        retry: RetryPolicy = DEFAULT_RETRY,
        *,
        estimate: CostEstimate | None = None,
        dropped_params: tuple[str, ...] | None = None,
    ) -> None:
        self._low = low
        self._model = model
        self._request_id = request_id
        self._retry = retry
        self._estimate = estimate
        self._dropped_params = dropped_params

    async def status(self) -> QueueUpdate:
        """Awaitable :meth:`RequestHandle.status` — one authoritative poll."""
        return await self._status(budget=None)

    async def _status(self, *, budget: float | None) -> QueueUpdate:
        """Async :meth:`RequestHandle._status` — one poll, bounded by ``budget``."""
        with translating():
            payload, headers = await self._call(
                lambda: self._low.get_model_request_status(
                    self._model, self._request_id, **_http_timeout(budget, self._request_timeout)
                ),
                budget=budget,
            )
        return _update_from(payload, headers, request_id=self._request_id, require_status=True)

    async def iter_events(self, timeout: float | None = None) -> AsyncGenerator[QueueUpdate, None]:
        """Async :meth:`RequestHandle.iter_events` — ``async for`` over the updates."""
        deadline = None if timeout is None else _now() + timeout
        backoff = _core.backoff_schedule()
        previous: QueueUpdate | None = None
        while True:
            remaining = _remaining(deadline)
            if previous is not None and remaining is not None and remaining <= 0:
                raise _timed_out(self._request_id, timeout, previous)
            update = await self._status(budget=remaining)
            if _changed(previous, update):
                yield update
            previous = update
            if update.is_completed:
                return
            remaining = _remaining(deadline)
            if remaining is not None and remaining <= 0:
                raise _timed_out(self._request_id, timeout, update)
            delay = _pace(update, backoff)
            await asyncio.sleep(delay if remaining is None else min(delay, remaining))

    async def get(self, timeout: float | None = None) -> dict[str, Any] | BinaryResult:
        """Async :meth:`RequestHandle.get` — wait, then collect or raise."""
        return await self._get(timeout)

    async def _get(
        self,
        timeout: float | None,
        on_completed: Callable[[QueueUpdate], Awaitable[None] | None] | None = None,
    ) -> dict[str, Any] | BinaryResult:
        deadline = None if timeout is None else _now() + timeout
        completion: QueueUpdate | None = None
        async for update in self.iter_events(timeout=timeout):
            completion = update
        completed = _completed(completion)
        if on_completed is not None:
            outcome = on_completed(completed)
            if isinstance(outcome, Awaitable):
                await outcome
        return await self._collect(completed, budget=_remaining(deadline))

    async def _collect(
        self, completion: QueueUpdate, *, budget: float | None = None
    ) -> dict[str, Any] | BinaryResult:
        """Async :meth:`RequestHandle._collect`."""
        return (await self._collect_with_headers(completion, budget=budget))[0]

    async def _collect_with_headers(
        self, completion: QueueUpdate, *, budget: float | None = None
    ) -> tuple[dict[str, Any] | BinaryResult, httpx.Headers]:
        """Async :meth:`RequestHandle._collect_with_headers`."""
        _raise_for_completion(completion.raw, request_id=self._request_id)
        deadline = None if budget is None else _now() + budget
        with translating():
            payload, headers = await self._call(
                lambda: self._low.get_model_request_result(
                    self._model,
                    self._request_id,
                    **_http_timeout(_remaining(deadline), self._request_timeout),
                ),
                budget=budget,
                result_read=True,
            )
        _raise_for_completion(payload, request_id=self._request_id, envelope_only=True)
        return payload, headers

    async def cancel(self) -> QueueUpdate:
        """Async :meth:`RequestHandle.cancel` — a request, not a guarantee."""
        with translating():
            payload, headers = await self._call(
                lambda: self._low.put_model_request_cancel(self._model, self._request_id)
            )
        return _update_from(payload, headers, request_id=self._request_id)

    async def _cancel_best_effort(self) -> None:
        """Async :meth:`RequestHandle._cancel_best_effort` — one bounded attempt."""
        with translating():
            await self._call(
                lambda: self._low.put_model_request_cancel(
                    self._model, self._request_id, timeout=_CANCEL_TIMEOUT
                ),
                policy=NO_RETRY,
            )

    async def _call(
        self,
        send: Callable[[], Awaitable[tuple[dict[str, Any] | BinaryResult, httpx.Headers]]],
        *,
        budget: float | None = None,
        policy: RetryPolicy | None = None,
        result_read: bool = False,
    ) -> tuple[dict[str, Any] | BinaryResult, httpx.Headers]:
        """Async :meth:`RequestHandle._call` — one queue call under the retry policy."""
        retrier = Retrier(
            _bounded(policy or self._retry, budget), now=_now, result_read=result_read
        )
        while True:
            try:
                return await send()
            except _CANDIDATE_FAILURES as exc:
                delay = retrier.delay_before_retry(exc)
                if delay is None:
                    raise
                await asyncio.sleep(delay)


_Handle = TypeVar("_Handle", RequestHandle, AsyncRequestHandle)


@dataclass(frozen=True)
class DetachedRequest(Generic[_Handle]):
    """A dispatched request that continues after the caller's wait expires."""

    handle: _Handle

    @property
    def request_id(self) -> str:
        return self.handle.request_id

    @property
    def model(self) -> str:
        return self.handle.model


__all__ = [
    "COMPLETED",
    "AsyncRequestHandle",
    "CostEstimate",
    "DetachedRequest",
    "QueueUpdate",
    "RequestHandle",
    "RouterWarning",
]
