"""The shared error envelope mapped to a typed exception per ``code``.

This is the ``comfy_low`` (protocol) view of errors: one class per documented
error ``code``, plus a fallback. ``comfy_sdk`` re-raises these as its own
idiomatic exceptions where it adds value (e.g. ``JobFailed`` carrying node
details), but the protocol codes are defined here so the generated layer has a
stable, typed error surface.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping, Sequence
from typing import Any

#: The leading run of characters a request id may consist of, bounded in the
#: pattern itself. ``X-Comfy-Request-Id`` is server-controlled and the id is
#: meant to be *displayed* — rendered in a traceback, written to a log, pasted
#: into a support ticket — so it is reduced to something safe to display rather
#: than kept verbatim. Matching a leading run (rather than deleting the
#: offending bytes) also gives the right answer for the one case a well-behaved
#: server can still produce: ``httpx.Headers.get`` joins duplicate headers with
#: ``", "``, and a comma is not in the class, so ``"a1, a2"`` yields ``"a1"``
#: instead of a spliced ``"a1a2"`` that identifies no call at all.
_REQUEST_ID_RE = re.compile(r"[A-Za-z0-9._:+/=@-]{1,200}")


def clean_request_id(raw: Any) -> str | None:
    """``raw`` reduced to a bounded, printable request id, or ``None``.

    Defined here rather than beside either reader because both error surfaces
    parse the same header off their own response — ``comfy_low.transport`` off
    the shared envelope, ``comfy_sdk.router_exceptions`` off the router's — and
    an id that is safe to display on one of them has to be safe on the other.
    """
    if not isinstance(raw, str):
        return None
    match = _REQUEST_ID_RE.match(raw.strip())
    return match.group(0) if match else None


#: The whole of an organization id, bounded in the pattern itself. The value is
#: server-controlled and documented as the ``organization`` query parameter of
#: Comfy Cloud's SSO start, so it is checked against the shape of an id — no
#: URL delimiter, whitespace or control character, and a bounded length —
#: before a caller pastes it into a URL or a log line.
_ORGANIZATION_ID_RE = re.compile(r"[A-Za-z0-9._:-]{1,200}")


def clean_organization_id(raw: Any) -> str | None:
    """``raw`` if it is a bounded, id-shaped token (surrounding whitespace aside), else ``None``.

    Unlike :func:`clean_request_id` this does not keep a leading run: a
    truncated organization id would start SSO for the wrong organization, so a
    value that does not match whole reads as absent.
    """
    if not isinstance(raw, str):
        return None
    stripped = raw.strip()
    return stripped if _ORGANIZATION_ID_RE.fullmatch(stripped) else None


#: Longest body excerpt kept on an exception. Long enough for the one-line
#: reason an intermediary states (``no healthy upstream``, ``upstream connect
#: error or disconnect/reset before headers``), short enough that an HTML error
#: page cannot flood the log line that prints it.
_BODY_EXCERPT_LIMIT = 256

#: Unicode general categories replaced by a space in a body excerpt. The
#: excerpt is server-controlled text headed for a traceback or a log line, so
#: it is reduced to something safe to *display* for the same reason
#: ``clean_request_id`` bounds the id: an escape sequence in an error page must
#: not repaint the terminal reading it. ``Cc`` is the C0/C1 control range (the
#: C1 half is where a stray byte of Latin-1-decoded binary lands); ``Cf`` is the
#: format characters — bidi overrides that reverse how a log line reads,
#: zero-width joiners and spaces that hide a break, the BOM; ``Co`` and ``Cs``
#: are private-use and lone surrogates, which no error page has a reason to
#: contain and no terminal has a glyph for.
_UNPRINTABLE_CATEGORIES = frozenset({"Cc", "Cf", "Co", "Cs"})

#: How much of a body is walked to produce an excerpt, as a multiple of the
#: excerpt limit. Collapsing whitespace and mapping characters is linear in the
#: input, and an error page can be megabytes; the reduction has to cost the
#: same for a 2 KiB body and a 20 MiB one.
_BODY_EXCERPT_WINDOW = 8


def clean_body_excerpt(raw: Any, *, limit: int = _BODY_EXCERPT_LIMIT) -> str | None:
    """``raw`` reduced to a bounded single-line excerpt, or ``None``.

    Unprintable characters become spaces rather than vanishing, so ``no
    healthy\\x00upstream`` reads ``no healthy upstream`` and not ``no
    healthyupstream``. Whitespace of every kind then collapses to single spaces
    before the bound is applied, so an indented HTML error page spends its
    budget on words rather than on the margin, and the result is one line
    wherever it is printed. Truncation is deliberately silent — no ellipsis — so
    the value stays exactly what the server said, up to ``limit`` characters of
    it.

    Only a bounded head of ``raw`` is examined (leading whitespace aside, which
    is stripped first so an indented page still yields its words): a few
    kilobytes is enough to fill a 256-character excerpt of any real error page,
    and it keeps the cost of describing a huge body independent of its size.
    """
    if not isinstance(raw, str):
        return None
    head = raw.lstrip()[: limit * _BODY_EXCERPT_WINDOW]
    printable = "".join(
        " " if unicodedata.category(ch) in _UNPRINTABLE_CATEGORIES else ch for ch in head
    )
    collapsed = " ".join(printable.split())
    return collapsed[:limit] or None


class ApiError(Exception):
    """Base for every error carried by the API's error envelope."""

    code: str = "error"

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        http_status: int,
        details: dict[str, Any] | None = None,
        retry_after: int | None = None,
        request_id: str | None = None,
        body_excerpt: str | None = None,
        error_type: str | None = None,
        validation_errors: Sequence[Mapping[str, Any]] = (),
        organization_id: str | None = None,
        budget: Mapping[str, Any] | None = None,
        blocking_budgets: Sequence[Mapping[str, Any]] = (),
    ) -> None:
        super().__init__(message)
        self.message = message
        if code is not None:
            self.code = code
        self.http_status = http_status
        self.details = details
        #: The raw, decoded entries of a Router per-field validation body's
        #: ``detail`` *array*, in wire order and unconverted — every entry that
        #: decoded as a mapping, and nothing else. Empty for every other
        #: response, which is all of them on the envelope surface: ``details``
        #: above is the envelope's own per-node structure and the two never
        #: describe the same failure.
        #:
        #: Kept raw on purpose. The typed view of these entries is
        #: ``comfy_sdk.router_exceptions.ValidationErrorDetail``, and this layer
        #: may not import ``comfy_sdk`` (``tests/test_error_contract.py``), so
        #: the entries ride up untyped and are converted at the translation
        #: boundary (``comfy_sdk.exceptions.to_sdk_error``) onto
        #: ``RouterError.errors``. A caller catches the ``comfy_sdk`` exception
        #: and reads them there; this attribute is the carrier, not the surface.
        self.validation_errors: tuple[Mapping[str, Any], ...] = tuple(validation_errors)
        self.retry_after = retry_after
        #: The Router bucket the response named -- ``X-Comfy-Error-Type``, or
        #: the body's own top-level ``error_type`` -- or ``None`` when the
        #: response named none. Only Router sends one, so this doubles as the
        #: answer to "which surface produced this error": a v2 envelope carries
        #: ``error.code`` and no bucket, and an intermediary's reject carries
        #: neither.
        #:
        #: Kept even when it is the same string as :attr:`code`, because
        #: ``code`` cannot be read backwards: the four buckets both surfaces
        #: spell identically (``unauthorized``, ``forbidden``,
        #: ``insufficient_credits``, ``rate_limited``) leave ``code`` saying
        #: nothing about who answered. What it buys is at the ``comfy_sdk`` boundary — a bucket
        #: Router adds after this SDK version was built has no class to map to,
        #: and this is what lets ``to_sdk_error`` still raise a ``RouterError``
        #: for it rather than a bare ``ComfyError`` that no Router handler
        #: catches.
        #:
        #: One interaction to know about: ``comfy_sdk.retry.error_bucket_of``
        #: reads ``error_type`` *before* ``code``, so this attribute is now the
        #: one it answers with on a bucketed response. That is the same string
        #: either way — the two contracts are mutually exclusive on the wire
        #: (Router's body is ``{detail, error_type}`` and carries no
        #: ``error.code``; a v2 envelope carries ``error.code`` and no bucket),
        #: so ``code`` is *set from* the bucket whenever there is one. A
        #: response carrying both would be a shape neither contract defines.
        self.error_type = error_type
        #: Server-minted id for the call, read off ``X-Comfy-Request-Id``.
        #: ``None`` when the response carried no such header. Surfaced the same
        #: way ``retry_after`` is — a response header kept on the exception,
        #: because it is the id a user quotes in a support request and it is
        #: unreachable once the response object is gone.
        self.request_id = request_id
        #: A bounded, single-line excerpt of a response body that stated no
        #: message of its own, or ``None``. It is the only place such a response
        #: states its cause: something in front of the API — a load balancer, a
        #: proxy — answers with plain text (``no healthy upstream``, ``upstream
        #: connect error or disconnect/reset before headers``) and no JSON, and
        #: that text used to be discarded with the response, leaving the cause
        #: unrecoverable from any log. ``None`` whenever the response *did*
        #: state a message — an envelope's ``error.message``, Router's
        #: ``detail`` — because there ``message`` already carries the cause;
        #: :func:`error_from_envelope` enforces that, so a set excerpt always
        #: means ``message`` is one this SDK synthesised.
        self.body_excerpt = body_excerpt
        #: On ``sso_required``: the organization whose single sign-on governs
        #: this key — the ``organization`` query parameter of Comfy Cloud's SSO
        #: start. ``None`` on every other code and when the server does not
        #: know it. Read off the envelope's ``error.organization_id``, a
        #: sibling of ``code`` and ``message``, by :func:`error_from_envelope`,
        #: which drops a value that is not a bounded id-shaped token
        #: (:func:`clean_organization_id`). A ``HEAD`` probe has no body to
        #: read, so an ``sso_required`` refusal of one surfaces as a plain
        #: ``forbidden`` with this left ``None``.
        self.organization_id = organization_id
        #: On Router's ``budget_exceeded``: the body's ``budget`` object and the
        #: mapping members of its ``blocking_budgets`` array, raw. ``None`` and
        #: ``()`` on every other code and when the body carried none. Untyped
        #: for the reason :attr:`validation_errors` is: the typed view is
        #: ``comfy_sdk.router_exceptions.SpendBudgetDetail``, converted at the
        #: translation boundary onto ``BudgetExceeded``.
        self.budget = budget
        self.blocking_budgets: tuple[Mapping[str, Any], ...] = tuple(blocking_budgets)

    def __str__(self) -> str:
        """``message``, plus the body excerpt whenever there is one.

        An excerpt is only ever kept beside a message this SDK made up — the
        ``HTTP <status>`` of a response with no envelope, the "could not decode"
        of a success whose body was not JSON — and such a message names no
        cause. Appending the excerpt is what puts the cause into the one string
        a caller prints and a logger formats: ``HTTP 503: no healthy upstream``.
        A message the server actually sent never has an excerpt beside it (see
        :attr:`body_excerpt`), so it is returned unchanged.
        """
        if self.body_excerpt:
            return f"{self.message}: {self.body_excerpt}"
        return self.message


class InvalidWorkflow(ApiError):
    code = "invalid_workflow"


class WorkflowFormatUi(ApiError):
    code = "workflow_format_ui"


class MissingAsset(ApiError):
    code = "missing_asset"


class HashMismatch(ApiError):
    code = "hash_mismatch"


class BlobNotFound(ApiError):
    code = "blob_not_found"


class IdempotencyKeyReuse(ApiError):
    code = "idempotency_key_reuse"


class QueueFull(ApiError):
    code = "queue_full"


class RateLimited(ApiError):
    """The service is throttling the caller: usually a request allowance over a
    time window is spent, but a v2 route also answers this while a service it
    depends on is briefly unavailable. Unlike ``queue_full`` (a bounded queue
    at depth) it is not about queue depth; wait out ``Retry-After`` and retry."""

    code = "rate_limited"


class InsufficientCredits(ApiError):
    code = "insufficient_credits"


class NotFound(ApiError):
    code = "not_found"


class Unauthorized(ApiError):
    code = "unauthorized"


class Forbidden(ApiError):
    code = "forbidden"


# code -> exception class. Anything unmapped becomes a bare ApiError.
_BY_CODE: dict[str, type[ApiError]] = {
    cls.code: cls
    for cls in (
        InvalidWorkflow,
        WorkflowFormatUi,
        MissingAsset,
        HashMismatch,
        BlobNotFound,
        IdempotencyKeyReuse,
        QueueFull,
        RateLimited,
        InsufficientCredits,
        NotFound,
        Unauthorized,
        Forbidden,
    )
}
# A second wire spelling for an existing class rather than a class of its own:
# the events stream's terminal `error` frame says `credential_expired` where a
# request would have been answered `401 unauthorized`, and the caller's action
# is the same — re-authenticate. The code itself is kept on the instance.
_BY_CODE["credential_expired"] = Unauthorized
# The key is valid but the account must sign in through its organization's
# SSO. A `Forbidden` so an auth `except` sees it; `code` stays `sso_required`
# and `organization_id` names the org. Deliberately no class of its own: the
# Router exception surface is one class per bucket, and this is not a bucket.
_BY_CODE["sso_required"] = Forbidden


def _clean(value: Any) -> str | None:
    """``value`` as a non-empty string, or ``None``.

    Anything else — a missing key, a number, Router's ``detail[]`` list form —
    reads as absent rather than being coerced, so a malformed body degrades to
    the status-derived default instead of producing a nonsense code.

    The list form is dropped here, and that is right for the CODE fields: a list
    is not a code and stringifying one would put a Python repr where a caller
    expects a wire value. It is load-bearing for ``detail`` too: a Router
    validation array that produced no summary — every member a non-mapping, or
    every ``msg`` missing or blank — still reaches that fallback in
    :func:`error_from_envelope`, which spells it
    ``message = clean_body_excerpt(raw_detail)``; the guard that keeps a Python
    list repr out of the caller's message on that path is therefore
    :func:`clean_body_excerpt`'s own ``isinstance(raw, str)``, which is the same
    test as the one below and returns the same ``None``. It is *not* how a
    populated array is read: :func:`error_from_envelope` runs it through
    :func:`summarise_detail` before that fallback, because the entries carry
    both the per-field data and the messages that summarise it.

    What is left to this function is the CODE fields — ``error.code``, the
    Router bucket, a cancel refusal's ``status``. Those are wire *tokens*, not
    display text: they are compared and branched on, so the whitespace collapse
    and 256-character cap :func:`clean_body_excerpt` applies would change a
    value rather than make it safe to print. The display strings
    (``error.message``, the string ``detail``) go through
    :func:`clean_body_excerpt` instead.
    """
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    return stripped or None


def _location(raw_loc: Any) -> str:
    """A ``detail[]`` entry's ``loc`` rendered as a dotted path, or ``""``.

    :meth:`comfy_sdk.router_exceptions.ValidationErrorDetail.location` delegates
    here rather than restating the join, so a per-field failure reads the same
    whichever surface built the summary — ``body.images.0`` where an integer
    indexes into an array — and the two cannot drift apart.
    """
    if isinstance(raw_loc, Sequence) and not isinstance(raw_loc, (str, bytes)):
        # Only the scalar member types a `loc` path is made of. `str(part)` on
        # anything else would put a Python repr into the caller's message — a
        # server-controlled `{"loc": [["a", "b"]]}` rendering as `['a', 'b']:
        # ...` — which is the same leak `_clean`'s isinstance guard exists to
        # stop, and `clean_body_excerpt` does not strip brackets. `bool` is
        # excluded despite being an `int`: `True` is not an index or a field
        # name, and rendering one as a path segment would be nonsense.
        parts = [
            str(part)
            for part in raw_loc
            if isinstance(part, str) or (isinstance(part, int) and not isinstance(part, bool))
        ]
        return ".".join(parts)
    return ""


def summarise_detail(entries: Any) -> str | None:
    """A bounded, single-line, printable summary of a Router per-field validation
    body, or ``None`` when it named nothing.

    ``entries`` is the raw ``detail`` array — a sequence of ``{loc, msg, ...}``
    mappings. Each entry renders as ``<loc>: <msg>`` (the dotted ``loc`` path and
    the field's own message), or whichever one of the two it carries; the parts
    join with ``"; "``. Non-mapping members are skipped rather than coerced: this
    runs while handling a failure, and one malformed member must not cost the
    caller the others.

    Including ``loc`` is what makes two ``field required`` entries read as the
    two fields they name rather than collapsing to an unrecoverable ``field
    required; field required``. The joined line is then reduced by
    :func:`clean_body_excerpt` — the same unprintable-category reduction,
    whitespace collapse and :data:`_BODY_EXCERPT_LIMIT` cap every other
    server-controlled string headed for a traceback or a log line already gets.
    Without it a proxy-, provider- or server-supplied ``msg`` carrying newlines,
    C0/C1 controls, ANSI escapes or bidi overrides would reach ``str(exc)``
    verbatim and unbounded — the exact thing :data:`_UNPRINTABLE_CATEGORIES`
    exists to prevent — and enough long entries would make the message
    arbitrarily large.

    Defined on this lowest layer because both error surfaces summarise the same
    array off their own response and must produce one string for one wire body:
    :func:`error_from_envelope` on the awaited ``models.run`` path,
    ``comfy_sdk.router_exceptions`` on the queued one.
    """
    if not isinstance(entries, Sequence) or isinstance(entries, (str, bytes)):
        return None
    # Stop accumulating once there is provably enough SANITISED text to fill the
    # capped result, rather than rendering a server-controlled array in full and
    # slicing 256 characters off the end: anything past this budget cannot reach
    # the output, so collecting it would only grow the peak memory a failure
    # costs to describe.
    #
    # The budget bounds what is KEPT, not what is looked at. An array whose
    # every entry sanitises away is walked to the end, so the work here is
    # proportional to the body — which is the same order as the `json.loads`
    # that produced `entries` and the `validation_errors` tuple built over the
    # same array in `error_from_envelope`, and each entry costs at most the
    # `_BODY_EXCERPT_LIMIT * _BODY_EXCERPT_WINDOW` head `clean_body_excerpt`
    # reads. Bounding the walk instead would mean charging unreadable entries
    # for the budget, which is precisely the bug the per-part reduction below
    # exists to fix.
    budget = _BODY_EXCERPT_LIMIT * _BODY_EXCERPT_WINDOW
    parts: list[str] = []
    size = 0
    for entry in entries:
        if not isinstance(entry, Mapping):
            continue
        location = _location(entry.get("loc"))
        message = _clean(entry.get("msg"))
        if location and message:
            part = f"{location}: {message}"
        elif location or message:
            part = location or message or ""
        else:
            continue
        # Reduce each part BEFORE it is measured or kept, rather than only
        # reducing the joined line at the end. The budget exists to stop
        # accumulating once there is provably enough to fill the capped result,
        # and only text that survives the reduction can fill it: counting a
        # part's RAW length let a single server-controlled entry of 2,048
        # control characters — which `_clean` passes through, because `.strip()`
        # does not treat NUL as whitespace — exhaust the budget on its own,
        # break the loop, and then sanitise away to nothing. The readable entry
        # behind it never got a chance to be added, and `error_from_envelope`
        # fell through to a bare `HTTP <status>` with the per-field reasons
        # dropped on the floor — the exact failure this function was written to
        # end. A part that sanitises to nothing is skipped for the same reason:
        # it contributes nothing to the output, so it must cost nothing.
        cleaned = clean_body_excerpt(part)
        if not cleaned:
            continue
        parts.append(cleaned)
        size += len(cleaned) + 2  # the "; " this part will join on
        if size >= budget:
            break
    return clean_body_excerpt("; ".join(parts))


#: The status a cancel refusal is answered with.
_CANCEL_REFUSAL_STATUS = 409


class _RouterCancelRefusal(ApiError):
    """A typed cancellation response for the exact request sent to Router."""


#: Body ``status`` -> the ``code`` a cancel refusal is typed by. The cancel
#: route declines in a shape that fits neither of the two this module already
#: reads: a ``409`` whose body states a queue ``status`` and names no bucket and
#: no envelope ``code`` at all. Left to fall through, such a response is a bare
#: ``ApiError`` whose code is ``http_409``, and the ONLY way to tell "the work
#: had already finished" from any other ``409`` is to substring-match the
#: response body — which is how it was being done, and what a second refusal
#: shape would have to be done twice.
#:
#: Narrow on purpose, in both directions. It is consulted only for a ``409``,
#: and only after the envelope ``code`` and the Router bucket have both come up
#: empty, so it can never retype a response that identified itself. And it is a
#: table of exact values rather than a reading of ``status`` in general: a
#: ``status`` field is not an error code, and treating any value found there as
#: one would invent buckets out of a body that was only reporting state. A new
#: refusal shape is one entry here plus one class in
#: ``comfy_sdk.router_exceptions``.
_CODE_BY_CANCEL_STATUS: dict[str, str] = {
    "ALREADY_COMPLETED": "already_completed",
}


def _cancel_refusal_code(http_status: int, body: dict[str, Any] | None) -> str | None:
    """The code for a cancel-refusal response, or ``None`` if it is not one."""
    if http_status != _CANCEL_REFUSAL_STATUS or not isinstance(body, dict):
        return None
    # Upper-cased rather than matched verbatim: the value is an enum-like token
    # (`COMPLETED`, `IN_QUEUE`), so its case carries no meaning, and a
    # deployment that spells it back in another one should not silently fall
    # through to an untyped `409`.
    status = _clean(body.get("status"))
    return _CODE_BY_CANCEL_STATUS.get(status.upper()) if status else None


def raw_budgets(
    body: Any,
) -> tuple[Mapping[str, Any] | None, tuple[Mapping[str, Any], ...]]:
    """The ``budget`` and ``blocking_budgets`` a ``budget_exceeded`` body carries, raw.

    Never raises: a missing or wrongly-typed value reads as absent, and a
    member of the array that is not a mapping is dropped, because this runs
    while handling a failure and one malformed member must not cost the caller
    the others. Shared with ``comfy_sdk.router_exceptions`` so both surfaces
    read one wire body the same way.
    """
    if not isinstance(body, Mapping):
        return None, ()
    budget, blocking = body.get("budget"), body.get("blocking_budgets")
    if not isinstance(blocking, Sequence) or isinstance(blocking, (str, bytes)):
        blocking = ()
    return (
        budget if isinstance(budget, Mapping) else None,
        tuple(entry for entry in blocking if isinstance(entry, Mapping)),
    )


def error_from_envelope(
    http_status: int,
    body: dict[str, Any] | None,
    *,
    retry_after: int | None = None,
    request_id: str | None = None,
    error_type: str | None = None,
    body_excerpt: str | None = None,
) -> ApiError:
    """Build the typed exception for an error response.

    Falls back to a status-derived code when the body is missing or not a
    well-formed envelope (so a bare ``401`` with no JSON still maps to
    ``Unauthorized``).

    ``body_excerpt`` is the caller's already-reduced excerpt of the body
    (:func:`clean_body_excerpt`). It is kept on the exception only when no
    message could be read from the body — a response with no envelope states
    its cause nowhere else, while one that carried ``error.message`` or Router's
    ``detail`` has already said everything it is going to say, and a second copy
    of the same text helps nobody. The gate lives here rather than at the raise
    site because this is the function that knows whether a message was found:
    ``{"message": "no healthy upstream"}`` is a JSON object and still not an
    envelope. The text itself is the caller's to pass rather than this
    function's to read: only the caller holds the response, and only it can
    tell an unread streaming body from an empty one.

    Not every route answers in the envelope shape. ``POST {router}/v2/models/{provider}/{model}``
    is fronted by Router, whose error body is ``{detail, error_type}`` and which
    repeats the same coarse bucket on the ``X-Comfy-Error-Type`` header
    (``spec/router-openapi.yaml``). Reading only ``error["code"]`` would collapse
    every one of those to the status-derived default — for a ``504`` that
    default names only the status (``"http_504"``), and ``comfy_sdk.retry`` keys
    its default-on collect rule on the bucket, so the rule would be a silent
    no-op against every real Router ``504``. ``error_type`` (the header, passed by the
    caller) and the body's own top-level ``error_type`` are read to prevent that.

    Router also spells ``detail`` two ways, and both are read here. A
    request-level failure sends a string, which becomes the message. A per-field
    model-validation failure sends an ARRAY of ``{loc, msg, type, ...}`` entries
    instead; those land raw on :attr:`ApiError.validation_errors`, and
    :func:`summarise_detail` renders them — each ``<loc>: <msg>`` — into the
    message. Before that the array read as no message at all, so such a failure
    reached a caller as a bare ``HTTP 422`` with the raw JSON glued on as a body
    excerpt, and the per-field reasons the array exists to carry were dropped on
    the floor.

    BOTH spellings — the string form and the array summary — are reduced by
    :func:`clean_body_excerpt` before they become the message, as is the v2
    envelope's ``error.message``: bounded to :data:`_BODY_EXCERPT_LIMIT`
    characters, collapsed to a single line, and stripped of the unprintable
    categories. All three are server-, proxy- or provider-supplied display text
    headed for ``str(exc)``, a traceback and a log line, so they get exactly
    what a body excerpt gets and for exactly the same reason — a ``detail``
    carrying ANSI escapes, a bidi override and ten thousand characters of
    padding must not repaint the terminal printing it or flood the line it is
    printed on. A blank or non-string value still reads as absent, so the
    ``HTTP <status>`` fallback and the ``body_excerpt`` gate below behave as
    they did.

    The precedence is: the envelope's ``code`` always wins; then, when the
    response identifies itself as Router's — the ``X-Comfy-Error-Type`` header
    or a top-level body ``error_type`` is present — that bucket wins for EVERY
    status; only then does :data:`_CODE_BY_STATUS` fill in, for the bare and
    proxy-shaped responses it was built for; and a status that table does not
    name falls back to ``http_<status>`` (see below).

    The bucket outranking the status table is the load-bearing choice, learned
    three times on live traffic: the table turned Router's ``409`` errors into
    ``hash_mismatch`` (killing the contract's collect rule), its ``422``
    ``invalid_input`` into ``invalid_workflow`` (failing every reachability
    probe), and its ``403`` ``not_enabled`` into ``forbidden`` (so ``except
    NotEnabled`` — the one handler every pre-launch caller writes — never
    fired). ``409`` has since been dropped from the table outright (see the
    admission rule on :data:`_CODE_BY_STATUS`), so the first of those three no
    longer needs this ordering as its second line of defence; the ordering
    still decides the other two. Retyping only happens on responses that carry
    a bucket, which only Router sends, and there the bucket IS the truth; a v2
    envelope carries ``error.code`` and no top-level ``error_type``, and an
    intermediary's reject carries neither, so both keep exactly the classes
    integrators already catch.
    """
    err = (body or {}).get("error") if isinstance(body, dict) else None
    # `_clean`ed like every other code source: an empty or whitespace
    # `error.code` reads as absent rather than surviving as a code of its own.
    # Without it `{"error": {"code": ""}}` is not None, so it short-circuits
    # both the Router bucket and the status table below and a bare 401 yields
    # `ApiError(code="")` instead of `Unauthorized`.
    code = _clean((err or {}).get("code") if isinstance(err, dict) else None)
    # Through `clean_body_excerpt`, not `_clean`: `message` ends up as
    # `str(exc)`, and this is display text the server (or whatever answered for
    # it) chose. A non-string still reads as absent — `clean_body_excerpt`
    # returns `None` for one, same as `_clean` — so a list or a number here
    # cannot make `str(exc)` raise `TypeError: __str__ returned non-string` at
    # the one moment, inside a logger or a traceback, where an exception must
    # not fail. What the excerpt reduction adds is the bound: a hostile or
    # merely careless `message` reaches the caller printable, on one line, and
    # capped, instead of verbatim at whatever length it was sent.
    message = clean_body_excerpt((err or {}).get("message") if isinstance(err, dict) else None)
    details = (err or {}).get("details") if isinstance(err, dict) else None
    raw_organization_id = (err or {}).get("organization_id") if isinstance(err, dict) else None

    # Read whether or not `code` already won: the bucket is how a caller tells
    # a Router response from a v2 one, and on the four buckets both surfaces
    # spell identically the code string cannot answer that. See
    # `ApiError.error_type`.
    bucket = _clean(error_type) or _clean(
        (body or {}).get("error_type") if isinstance(body, dict) else None
    )
    if code is None:
        code = bucket
    if code is None:
        code = _cancel_refusal_code(http_status, body)
    if code is None:
        code = _CODE_BY_STATUS.get(http_status)
    if code is None:
        # Nothing identified this response: no envelope ``code``, no Router
        # bucket, and a status :data:`_CODE_BY_STATUS` does not name. ``"error"``
        # was the answer here, and it was indistinguishable from the class
        # default an exception built by hand carries — so it told a caller
        # nothing at all, on the one class of failure where the SDK has nothing
        # else to say. The status is the single fact such a response does carry,
        # so it becomes the code. The shape is deliberately prefixed rather than
        # bare: ``http_503`` reads as "no service verdict was reached — something
        # in front of the API answered", which is exactly what it means, and it
        # cannot collide with a wire ``code`` or a Router bucket, none of which
        # are spelled that way.
        code = f"http_{http_status}"
    raw_detail = body.get("detail") if isinstance(body, dict) else None
    validation_errors: tuple[Mapping[str, Any], ...] = ()
    if isinstance(raw_detail, Sequence) and not isinstance(raw_detail, (str, bytes)):
        # Router's per-field validation body: `detail` is an ARRAY of
        # `{loc, msg, type, ...}` entries rather than a string. The entries are
        # the only place the specific, provider-level reason survives — the
        # coarse bucket on the header cannot express it — so they are carried
        # up verbatim for the translation boundary to type. Non-mapping members
        # are dropped rather than coerced: this runs while handling a failure,
        # and one malformed member must not cost the caller the others.
        validation_errors = tuple(entry for entry in raw_detail if isinstance(entry, Mapping))
        if not message:
            # The entries summarised — each `<loc>: <msg>`, sanitised and bounded
            # — rather than the status-derived default: a body that named every
            # failing field would otherwise reach a caller as a bare `HTTP 422`.
            # `comfy_sdk.router_exceptions` summarises the same array the same way
            # off the queued surface, so one wire body yields one message.
            message = summarise_detail(raw_detail) or message
    if not message:
        # Router names its human-readable string `detail`, not `error.message`.
        # Reduced like `error.message` above and like the array summary: one
        # wire body's human-readable text is bounded, single-line and printable
        # whichever of the three spellings carried it. A whitespace-only or
        # non-string `detail` still reads as absent, exactly as under `_clean`,
        # so the `HTTP <status>` fallback immediately below still fires for it —
        # including for a validation array that summarised to nothing, which
        # arrives here as a list and is rejected by the same `isinstance` test
        # `_clean` used to apply.
        message = clean_body_excerpt(raw_detail)
    if message:
        # The response stated its cause; the excerpt would be a second copy of
        # it (or of the envelope around it). See the docstring.
        body_excerpt = None
    else:
        message = f"HTTP {http_status}"

    # Gated on the code so the documented contract holds: `organization_id` is
    # set only on an `sso_required` refusal. A caller that starts SSO whenever
    # it is set must not be steered by the same field on an unrelated 404 or
    # 429. Reduced to an id-shaped token, so a non-string, empty or malformed
    # value reads as absent rather than reaching a URL.
    organization_id = clean_organization_id(raw_organization_id) if code == "sso_required" else None
    budget, blocking_budgets = raw_budgets(body) if code == "budget_exceeded" else (None, ())
    cls = _BY_CODE.get(code, ApiError)
    return cls(
        message,
        code=code,
        http_status=http_status,
        details=details if isinstance(details, dict) else None,
        retry_after=retry_after,
        request_id=request_id,
        body_excerpt=body_excerpt,
        error_type=bucket,
        validation_errors=validation_errors,
        organization_id=organization_id,
        budget=budget,
        blocking_budgets=blocking_budgets,
    )


#: The HTTP status each code the events stream's terminal ``error`` frame is
#: documented to carry would have had as a response. A frame has no status of
#: its own — it arrives inside a ``200`` stream — so this is what lets
#: :attr:`ApiError.http_status` read the same on a frame as on a request.
_SSE_ERROR_STATUS: dict[str, int] = {
    "credential_expired": 401,
    "forbidden": 403,
    "job_not_found": 404,
}


def sse_error_from_frame(data: dict[str, Any]) -> ApiError | None:
    """Build the typed exception for the events stream's terminal ``error`` frame.

    The server ends a job's event stream with ``event: error`` and an error
    envelope as its data when it stops streaming for a reason other than the
    job finishing — the credential expired, access was withdrawn, or the job is
    gone. No status frame follows, so this is the only account of why the
    stream ended. The envelope is read exactly as a response body would be
    (:func:`error_from_envelope`), with the status taken from
    :data:`_SSE_ERROR_STATUS` and ``code`` kept verbatim.

    Returns ``None`` for a frame whose code that table does not name, or that
    carries no usable envelope at all. Such a frame is not known to mean the
    job's stream is over for good — a later server may end a stream to drain or
    to cap its lifetime — so the caller treats it as an ordinary end of stream
    and falls back to its poll-and-reconnect path rather than raising a failure
    it cannot type.
    """
    err = data.get("error")
    code = _clean(err.get("code")) if isinstance(err, dict) else None
    status = _SSE_ERROR_STATUS.get(code) if code is not None else None
    if status is None:
        return None
    return error_from_envelope(status, data)


#: The last resort: a code guessed from the status, consulted only when the
#: response named none of its own — no envelope ``error.code``, no Router
#: bucket. That is exactly the population this table must be sized for, and it
#: is not the compliant surface: the producers of a code-less body are Router
#: (whose error body is ``{detail, error_type}``, with no ``error.code``) and
#: the intermediaries between the caller and either surface, and neither is
#: bound by what any route documents for the status.
#:
#: **Admission rule for a new status: a status gets a typed guess only when
#: every meaning the contract gives it asks the caller for the SAME action.**
#: The guess is not "unknown, but roughly this" — it is a class the caller
#: catches and acts on, so what has to be single-valued is the action, not the
#: code. A status whose meanings span two action classes cannot be guessed.
#:
#: ``409`` is the worked example of exclusion, and it was removed from this
#: table for that reason: the contract uses it for both ``hash_mismatch``
#: (``POST /assets``) and ``asset_in_use`` (``DELETE /assets/{id}``), so even
#: on the compliant surface the status alone does not say which. A code-less
#: ``409`` therefore stays a bare ``ApiError`` carrying the real status, and
#: surfaces to the caller as a plain ``ComfyError``. A real hash mismatch is
#: unaffected *whenever its body decodes*: ``error.code`` is then present and
#: wins outright. The one path it does not cover is a body that fails to parse
#: at all — the transport sets ``body=None`` for an HTML proxy page or a
#: truncated response, so a genuine ``POST /assets`` mismatch behind a broken
#: intermediary now raises ``ComfyError`` rather than ``HashMismatch``. That is
#: the trade this table exists to make: on an unparseable body there is nothing
#: that distinguishes the two documented ``409``s, and inventing the re-upload
#: one is the guess being removed.
#:
#: ``422`` and ``429`` are kept deliberately: their misreadings stay inside one
#: action class. A ``429`` read as ``queue_full`` is still back-off-and-retry.
#: A ``422`` read as ``invalid_workflow`` is still a terminal refusal — with
#: one known exception, ``idempotency_key_reuse``, whose real answer is "your
#: first request was already accepted, do NOT resubmit". It is retained because
#: every ``422`` the contract documents arrives enveloped and is therefore
#: decided by ``error.code`` before this table is reached (``IdempotencyKeyReuse``
#: is in :data:`_BY_CODE`); only a code-less ``422`` — which no documented
#: surface emits — could reach the guess. ``HashMismatch`` failed the rule on
#: a stronger footing: it tells the caller to re-upload bytes, and ``409``
#: *is* emitted code-less by Router and intermediaries.
_CODE_BY_STATUS: dict[int, str] = {
    401: "unauthorized",
    402: "insufficient_credits",
    403: "forbidden",
    404: "not_found",
    422: "invalid_workflow",
    429: "queue_full",
}
