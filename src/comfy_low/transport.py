"""Thin ``comfy_low`` transport over httpx — sync and async.

One function per ``operationId`` in ``spec/openapi.yaml``, plus the mandatory
escape hatches the hand-written ``comfy_sdk`` layer builds on:

* **raw response access** — ``raw_request`` returns the fully-read ``httpx.Response``;
* **unbuffered / streaming bodies** — ``open`` yields a streaming response, and
  ``post_assets`` streams its multipart body instead of buffering the file;
* **all headers** — every method that needs them exposes the response headers;
* **per-request timeout / abort** — every method takes ``timeout`` and the raw
  httpx cancellation applies.

One family of bindings is *not* backed by an ``operationId`` *in this module's
sense*: the model bindings. ``post_model_run`` targets a different surface —
Comfy Router, on its own host
(:data:`ROUTER_BASE_URL`) — rather than the ``/api/v2`` deployment the rest
of these methods speak to, and it is declared by a *second* vendored contract,
``spec/router-openapi.yaml`` (``operationId: runRouterModel``, path
``/v2/models/{provider}/{model}``). Nothing is generated from that second file
yet, so the binding is still hand-written; what changed is that it is no longer
hand-*invented*. It stays out of ``comfy_low.OPERATION_IDS`` (which is the
``spec/openapi.yaml`` set, exactly) and stays confined to ``model_run_request``
/ :data:`_MODEL_RUN_PATH_TEMPLATE`, so a Router spec sync is a one-place change
— and ``tests/test_router_spec_contract.py`` plus ``scripts/check_drift.py``
fail if that constant and the vendored path disagree.

It is also the one binding whose success may not be JSON: that route's ``200``
declares a ``*/*`` ``format: binary`` branch beside its ``application/json``
one, so it returns ``dict | BinaryResult`` and parses through
:meth:`_Prepared.parse_run_result` rather than :meth:`_Prepared.parse_or_raise`.

The four ``post_model_submit`` / ``get_model_request_status`` /
``get_model_request_result`` / ``put_model_request_cancel`` bindings are the
same story one step earlier: they are the *queued* form of that one operation,
and the contract declaring them is authored but held, so the vendored Router
spec does not carry them yet and there is nothing for the contract test to pin
them against. Their routes are confined to the ``_MODEL_REQUEST*`` constants
for exactly the reason the run path was, and they are the one part of this
change a spec sync is expected to correct.

``get_model_catalog`` / ``get_model_schema`` bind the two discovery reads of
the same contract (``listRouterModels``, ``getRouterModelInputSchema``), and
follow the run path's rule: their routes live in :data:`_MODEL_CATALOG_PATH` /
:data:`_MODEL_SCHEMA_PATH_TEMPLATE` alone, pinned against the vendored file.

This layer contains no orchestration, retries, hashing, or reconnection — those
live in ``comfy_sdk``.
"""

from __future__ import annotations

import asyncio
import platform
import re
import secrets
import sys
from collections.abc import AsyncGenerator, AsyncIterator, Generator, Iterator, Mapping
from contextlib import asynccontextmanager, contextmanager, suppress
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as _pkg_version
from typing import Annotated, Any, BinaryIO, NoReturn, cast
from urllib.parse import parse_qs, quote, urlencode, urlsplit, urlunsplit
from uuid import UUID

import httpx
from pydantic import BeforeValidator, create_model

from . import _multipart
from .errors import (
    ApiError,
    _RouterCancelRefusal,
    clean_body_excerpt,
    clean_request_id,
    error_from_envelope,
)
from .models import (
    Asset,
    AssetLineageResponse,
    AssetLineageSourcesResponse,
    Job,
    JobInputsResponse,
    JobLogs,
    JobWorkflowResponse,
)
from .sse import RawEvent, SSEDecoder

_API = "/api/v2"
_UNSET = object()

# SSE read-idle timeout. The server sends keepalive comments roughly every 15s,
# so no data at all for ~3x that means the connection has silently stalled
# ("zombie": open but delivering nothing) rather than being legitimately idle.
# Applying a read timeout makes that case raise a ReadTimeout, which
# comfy_sdk.Job.events() catches and turns into a poll/reconnect — instead of
# blocking iter_lines() forever. (Pass timeout=None to opt out of the timeout.)
_SSE_IDLE_TIMEOUT = httpx.Timeout(10.0, read=45.0)

#: Default timeout for a model run. A run is *awaited server-side*: the server
#: holds the connection until the generation is complete, polling the upstream
#: provider itself when that provider is submit/poll. So the client has to be
#: willing to wait minutes, not the tens of seconds a normal API call gets —
#: the client's own default (30s) would abort a perfectly healthy generation.
#: ``connect`` stays short: an unreachable host is not a slow generation.
MODEL_RUN_TIMEOUT = httpx.Timeout(600.0, connect=10.0)

#: Base URL of Comfy Router — the surface ``post_model_run`` targets, and the
#: ``servers[0].url`` of ``spec/router-openapi.yaml``. It is a *different host*
#: from the ``/api/v2`` deployment ``base_url`` names: the v2 surface serves
#: jobs and assets, Router serves the model-ID-addressed invocation routes. A
#: caller redirects it with ``COMFY_ROUTER_BASE_URL`` (see
#: :data:`comfy_sdk.client.ROUTER_BASE_URL_ENV_VAR`), which is deliberately a
#: second variable rather than a reuse of ``COMFY_BASE_URL`` — pointing one
#: variable at both would send jobs to Router or model runs to the v2 API.
ROUTER_BASE_URL = "https://api.comfy.org"

#: Route for a model run, verbatim from ``spec/router-openapi.yaml`` — the path
#: whose ``post.operationId`` is ``runRouterModel``. It is NOT an ``operationId``
#: from ``spec/openapi.yaml`` (a different contract), so this binding is
#: deliberately absent from ``comfy_low.OPERATION_IDS`` (the spec-coverage test
#: asserts that set equals *that* spec's, exactly) and is still hand-bound
#: rather than generated — nothing generates from the Router spec yet.
#: Everything about the wire shape is confined to this constant and
#: :func:`model_run_request`, and ``tests/test_router_spec_contract.py`` /
#: ``scripts/check_drift.py`` fail when the vendored spec's path moves and this
#: constant does not follow it.
_MODEL_RUN_PATH_TEMPLATE = "/v2/models/{provider}/{model}"

#: Routes for the *queued* form of a model request — submit, poll, collect,
#: cancel. They extend :data:`_MODEL_RUN_PATH_TEMPLATE` with a ``requests``
#: collection under the same model-ID-addressed prefix, because a queued
#: request is the same operation on the same model, reached without holding the
#: connection open for it.
#:
#: **These four are not in the vendored contract yet.** The queue operations
#: are authored upstream but held, and the one-way sync into
#: ``spec/router-openapi.yaml`` strips a held operation — so unlike
#: :data:`_MODEL_RUN_PATH_TEMPLATE`, which
#: ``tests/test_router_spec_contract.py`` pins against the vendored file, these
#: are hand-bound with nothing to pin them to. They are gathered here, in one
#: place and nowhere else, precisely so the sync that publishes them is a
#: four-line diff plus the assertion that pins them — exactly as the run path
#: was hand-bound before its own spec arrived.
_MODEL_REQUESTS_PATH_TEMPLATE = _MODEL_RUN_PATH_TEMPLATE + "/requests"
_MODEL_REQUEST_PATH_TEMPLATE = _MODEL_REQUESTS_PATH_TEMPLATE + "/{request_id}"
_MODEL_REQUEST_STATUS_PATH_TEMPLATE = _MODEL_REQUEST_PATH_TEMPLATE + "/status"
_MODEL_REQUEST_CANCEL_PATH_TEMPLATE = _MODEL_REQUEST_PATH_TEMPLATE + "/cancel"

#: Routes for model *discovery* — the catalog (``operationId:
#: listRouterModels``) and one model's input/output schema document
#: (``operationId: getRouterModelInputSchema``), verbatim from
#: ``spec/router-openapi.yaml``. Pinned against the vendored file by
#: ``tests/test_router_spec_contract.py`` exactly as
#: :data:`_MODEL_RUN_PATH_TEMPLATE` is, so a sync that moves either route fails.
_MODEL_CATALOG_PATH = "/v2/models"
_MODEL_SCHEMA_PATH_TEMPLATE = _MODEL_RUN_PATH_TEMPLATE + "/openapi.json"

#: Route for a model's pre-flight cost estimate (``operationId:
#: estimateRouterModelCost``), verbatim from ``spec/router-openapi.yaml``.
#: Pinned against the vendored file by ``tests/test_router_spec_contract.py``
#: exactly as :data:`_MODEL_RUN_PATH_TEMPLATE` is.
_MODEL_ESTIMATE_PATH_TEMPLATE = _MODEL_RUN_PATH_TEMPLATE + "/estimate"

#: Default timeout for a discovery read. Both routes answer from a catalog the
#: server already holds, so nothing here waits on a generation — the bound is
#: the client's ordinary 30s, stated here so it does not silently follow a
#: client configured with a much longer (or shorter) timeout for other calls.
DISCOVERY_TIMEOUT = httpx.Timeout(30.0)

#: Longest request id accepted into a path. The contract mints UUIDs (36
#: characters); the bound exists so a server-controlled value that is NOT one
#: cannot reach the public handle, a log line or an exception message unbounded.
_MAX_REQUEST_ID_LENGTH = 256

_DEFAULT_PORTS = {"http": 80, "https": 443}

#: Longest ``Content-Type`` kept on a :class:`BinaryResult`. Generous next to
#: any real media type and its parameters (``audio/L16; rate=16000; channels=1``
#: is 34 characters), short enough that a partner-controlled header cannot
#: flood the log line or REPL echo that prints it.
_CONTENT_TYPE_LIMIT = 128

#: Request header naming the project a call acts in. Sent only by the four
#: calls the server reads it on; see :meth:`_Prepared.project_headers`.
PROJECT_ID_HEADER = "X-Comfy-Project-ID"
_PROJECT_ID_RE = re.compile(r"[\x21-\x7e]{1,128}")
_PROJECTS_PATH = "/projects"


def _shape(value: object) -> str:
    # Type and length only: a rejected id may be a pasted secret or carry control bytes.
    if isinstance(value, str):
        return f"a str of length {len(value)}"
    return f"a {type(value).__name__}"


def validate_project_id(project_id: str) -> str:
    """``project_id`` unchanged if it is 1-128 visible ASCII characters.

    Raises ``ValueError`` otherwise, before any request is built: the value
    goes into a header and a path segment, so a space or CR/LF must never
    reach the wire.
    """
    if not isinstance(project_id, str) or not _PROJECT_ID_RE.fullmatch(project_id):
        raise ValueError(
            f"project_id must be 1-128 visible ASCII characters; got {_shape(project_id)}"
        )
    return project_id


def optional_project_id(project_id: str | None) -> str | None:
    """A validated project id, or ``None`` when ``project_id`` is ``None`` or empty."""
    if project_id is None or project_id == "":
        return None
    return validate_project_id(project_id)


def _path_segment(name: str, value: str) -> str:
    # `.` and `..` would be collapsed by URL normalization into a different route.
    if not isinstance(value, str) or not value or value in (".", ".."):
        raise ValueError(
            f"{name} must be a non-empty string other than '.' or '..'; got {_shape(value)}"
        )
    return quote(value, safe="")


@dataclass(frozen=True)
class BinaryResult:
    """A completed model run whose native output is bytes rather than JSON.

    What ``post_model_run`` and ``get_model_request_result`` — and so
    ``comfy_sdk.models.run`` and the queued surface's own result fetch — return
    instead of a ``dict`` when Comfy Router answers under a media type that is
    not JSON. Router forwards the partner model's output *unchanged*, and for a
    model whose partner answers a generation directly as bytes (the ElevenLabs
    audio models are the first in the catalog) that output is raw audio under
    the partner's own ``Content-Type``. Both routes' ``200`` declare the same
    two branches — ``application/json`` and a ``*/*`` ``format: binary`` one —
    and the spec tells clients to branch on the response ``Content-Type``.

    The bytes are handed over exactly as they arrived: not base64-encoded, not
    wrapped in a dict, not decoded or transcoded. The point of the surface is
    that the partner's native output comes back unchanged, so writing
    ``result.content`` to a file gives you the file the partner produced.

    Frozen because it is a value, not a handle: two runs that produced the same
    bytes under the same media type are the same result.
    """

    #: The response body verbatim — the partner's own file bytes.
    content: bytes
    #: The response's ``Content-Type`` as sent, parameters included
    #: (``audio/mpeg``, ``audio/L16; rate=16000``, ...), because for some
    #: partner media types the parameters are part of what the bytes are.
    #: Bounded and stripped of unprintable characters, which no real media type
    #: has. Empty string when the response carried no ``Content-Type`` at all.
    content_type: str
    #: The server-minted ``X-Comfy-Request-Id`` for the call, or ``None`` when
    #: the response named none. The id to quote in a support request — the same
    #: one a failure of this call would have carried on ``exc.request_id``.
    #:
    #: ``None`` is also the one signal that distinguishes a partner's native
    #: output from an intermediary's error page. Router's contract marks this
    #: header ``required`` on every answer it sends, so a 200 that omits it did
    #: not come from Router — it is the ``text/html`` interstitial or the
    #: ``no healthy upstream`` text a proxy served in its place. The SDK hands
    #: those back rather than raising (see :meth:`_Prepared.parse_run_result`),
    #: so a caller who would rather not write one to disk should check this
    #: before trusting ``content``.
    request_id: str | None

    def __repr__(self) -> str:
        # Written out rather than inherited: the dataclass default would render
        # the whole body, and this object lands in tracebacks, REPL echoes and
        # CI logs holding a multi-megabyte audio file. The length is the part
        # anyone reading a repr actually wants.
        return (
            f"{type(self).__name__}(content=<{len(self.content)} bytes>, "
            f"content_type={self.content_type!r}, request_id={self.request_id!r})"
        )


@dataclass(frozen=True)
class RunHandoff:
    """A model run Router answered ``202``: handed to its queue, not finished.

    What ``post_model_run`` returns in place of a result when Comfy Router
    accepts the run but answers before the generation is done. Router does
    that only for a caller that asked for it with ``Prefer: respond-async``
    (RFC 7240) on a model it is configured to hand off; every other run keeps
    the ``200`` that carries the finished output. The answer to the ``Prefer``
    is ``Preference-Applied: respond-async`` on the response, which this
    carrier does not read -- the response headers travel beside it, as they do
    for every run, so the layer above decides what a ``202`` without it means.

    The body is the queue handle -- the same ``request_id`` / ``status_url`` /
    ``response_url`` the queued submit answers with -- kept as the decoded
    JSON object rather than modelled, so a field the server adds reaches the
    caller untouched. It is a separate type rather than a ``dict`` so a handle
    can never be mistaken for a partner's native output, which is also a
    ``dict``.
    """

    #: The ``202`` body verbatim: the queue handle for the handed-off run.
    handle: dict[str, Any]


def media_type(content_type: str | None) -> str:
    """The bare, lowercased media type of a ``Content-Type`` header value.

    ``"application/json; charset=utf-8"`` -> ``"application/json"``. Returns
    ``""`` for ``None`` or for a header that names no type at all, which is the
    "the response said nothing" case callers branch on separately from "the
    response said something that is not JSON".

    A comma ends the type as surely as a semicolon does. ``httpx.Headers.get``
    joins a header sent *twice* with ``", "`` — the same joining
    :func:`comfy_low.errors.clean_request_id` already has to allow for — and
    intermediaries do duplicate ``Content-Type``, so a perfectly ordinary JSON
    answer can arrive as ``"application/json, application/json"``. Splitting on
    the semicolon alone would read that as a type of its own, decide it is not
    JSON, and hand a decodable result back as opaque bytes.
    """
    if not content_type:
        return ""
    head = content_type.split(";", 1)[0]
    return head.split(",", 1)[0].strip().lower()


def is_json_media_type(media: str) -> bool:
    """Whether ``media`` (a bare media type) denotes a JSON document.

    ``application/json`` and the ``+json`` structured suffix (RFC 6839), which
    is what the run route's ``application/json`` branch covers and what a
    partner returning a JSON-shaped result arrives under. Everything else is
    the ``*/*`` binary branch as far as this SDK is concerned — deliberately
    including ``text/plain`` and ``text/html``: the SDK cannot tell a partner's
    native text output from a proxy interstitial, and on this route the
    contract says the body is the partner's, so it hands the bytes back rather
    than throwing away a generation the caller was billed for. The same holds
    for ``text/event-stream``, the route's stream-direct answer to a body
    sending ``stream: true``: the event stream is read whole and returned as
    bytes, not parsed.
    """
    return media == "application/json" or media.endswith("+json")


def parse_model_id(model: str) -> tuple[str, str]:
    """Split a canonical ``{provider}/{model}`` id into its two path segments.

    Mirrors the TypeScript SDK's ``parseModelId`` so the same id is accepted,
    and rejected, identically on both. The id is not an opaque string here: it
    *is* the tail of the request path (``/v2/models/{provider}/{model}``), so a
    malformed one has to fail locally rather than be pasted into a URL and
    answered by whatever route it happens to land on.

    Raises ``TypeError`` when ``model`` is not a ``str`` (a wrong *type*) and
    ``ValueError`` when it is a string of the wrong shape (a wrong *value*) —
    Python's own split of the two, so ``except ValueError`` around a call that
    formats user input does not also swallow a plain programming error.
    """
    if not isinstance(model, str):
        raise TypeError(f"model id must be a str, got {type(model).__name__}")
    segments = model.split("/")
    shape = (
        f"model id must be '{{provider}}/{{model}}' — exactly two non-empty "
        f"segments separated by '/'; got {model!r}"
    )
    # Emptiness first: 'a//b' splits into three segments, and reporting it as
    # the variant case below would send the caller looking for a variant they
    # never wrote.
    if not all(segments):
        raise ValueError(shape)
    if len(segments) == 3:
        raise ValueError(
            f"model id {model!r} carries a variant segment, which is not addressable on "
            f"POST {_MODEL_RUN_PATH_TEMPLATE} yet — that route takes the two-segment "
            f"'{{provider}}/{{model}}' id. Pass the id the catalog lists."
        )
    if len(segments) != 2:
        raise ValueError(shape)
    provider, name = segments
    # Refused rather than encoded: `quote` leaves `.` alone (it is unreserved),
    # so a `.`/`..` segment would survive into the path and let an id walk the
    # route — `acme/..` resolving to `/v2/models/acme` on any intermediary that
    # normalizes dot segments, which most do.
    if provider in (".", "..") or name in (".", ".."):
        raise ValueError(
            f"model id segments must not be '.' or '..' — they would traverse the "
            f"request path rather than name a model; got {model!r}"
        )
    return provider, name


def _router_run_query(
    model_provider: str | None,
    strict_mode: bool | None,
    fallback_provider: bool | str | None,
) -> str:
    """The Comfy Router alt-provider query string for a model run, or ``""``.

    Each field is sent only when the caller set it (``None`` means "send
    nothing"), so a call that names none is byte-for-byte the request this route
    has always made -- the server applies its own defaults rather than being
    handed ``model_provider=default`` / ``strict_mode=false`` spelled out on the
    wire.

    ``strict_mode`` and ``fallback_provider`` are both rendered ``true``/
    ``false`` from a ``bool``, and that is a correctness requirement rather than
    a convenience on ``fallback_provider``. The spec reads it as "omitted, or
    ANY value other than ``false``, turns fallback on", so Python's ``str(False)``
    -- ``"False"``, capitalised -- is not the off switch a caller writing
    ``fallback_provider=False`` is plainly asking for: it is a value other than
    ``false``, so it would leave fallback ON, the exact opposite, and silently.
    Normalising here is what makes the boolean spelling mean what it reads as.
    A ``str`` still passes through as given, so ``"false"`` keeps working and a
    future non-boolean vocabulary on this parameter needs no change here.
    """
    params: list[tuple[str, str]] = []
    if model_provider is not None:
        params.append(("model_provider", model_provider))
    if strict_mode is not None:
        params.append(("strict_mode", "true" if strict_mode else "false"))
    if fallback_provider is not None:
        params.append(
            (
                "fallback_provider",
                ("true" if fallback_provider else "false")
                if isinstance(fallback_provider, bool)
                else fallback_provider,
            )
        )
    return urlencode(params)


def model_run_request(
    model: str,
    arguments: Mapping[str, Any],
    idempotency_key: str | None,
    *,
    model_provider: str | None = None,
    strict_mode: bool | None = None,
    fallback_provider: bool | str | None = None,
    respond_async: bool = False,
) -> tuple[str, dict[str, Any], dict[str, str]]:
    """Sans-IO ``(path, json_body, headers)`` for one model run.

    The model id *addresses* the request: it is the two path segments of
    ``/v2/models/{provider}/{model}``, not a body field. That is Router's
    contract — the request body is the partner model's OWN native JSON input,
    forwarded to the provider unchanged, so there is no room in it for a
    Comfy-shaped ``{model, arguments}`` envelope. A caller can therefore move
    between the partner's API and Router by changing the host, which is the
    whole point of the surface.

    Each segment is percent-encoded with ``safe=""`` so nothing in it can add a
    path segment, a query, or a fragment. The path is still the one the
    vendored spec declares — see :data:`_MODEL_RUN_PATH_TEMPLATE`.

    ``arguments`` is copied into a plain dict so any ``Mapping`` is accepted and
    the caller's object is never handed to the JSON encoder directly.

    ``respond_async`` adds ``Prefer: respond-async`` (RFC 7240), the opt-in
    under which Router may answer ``202`` with a queue handle instead of
    holding the connection for the result. Off, no ``Prefer`` is sent at all,
    so the request is byte-for-byte the one this route has always made.
    """
    provider, name = parse_model_id(model)
    path = _MODEL_RUN_PATH_TEMPLATE.format(
        provider=quote(provider, safe=""), model=quote(name, safe="")
    )
    query = _router_run_query(model_provider, strict_mode, fallback_provider)
    if query:
        path = f"{path}?{query}"
    body: dict[str, Any] = dict(arguments)
    headers = {"Idempotency-Key": idempotency_key} if idempotency_key else {}
    if respond_async:
        headers["Prefer"] = "respond-async"
    return path, body, headers


def model_estimate_request(
    model: str,
    arguments: Mapping[str, Any],
    *,
    model_provider: str | None = None,
) -> tuple[str, dict[str, Any]]:
    """Sans-IO ``(path, json_body)`` for one pre-flight cost estimate.

    Same model-id addressing and the same verbatim body as
    :func:`model_run_request` — the point of the route is to price the body
    :meth:`ComfyLow.post_model_run` would send for the same call, so the two
    builders stay in lockstep. ``model_provider`` is the one query parameter
    this route takes, sent only when given.

    Unlike :func:`model_run_request` and :func:`model_submit_request`, this
    builder returns no headers: the estimate route reserves no
    ``Idempotency-Key`` (nothing is dispatched or charged, so there is nothing
    for one to protect), and it takes no ``Prefer``.
    """
    provider, name = parse_model_id(model)
    path = _MODEL_ESTIMATE_PATH_TEMPLATE.format(
        provider=quote(provider, safe=""), model=quote(name, safe="")
    )
    if model_provider is not None:
        path = f"{path}?{urlencode([('model_provider', model_provider)])}"
    return path, dict(arguments)


def parse_request_id(request_id: str) -> str:
    """``request_id`` unchanged, or an error for one that cannot address a route.

    A queued request's id is the last segment of
    ``/v2/models/{provider}/{model}/requests/{request_id}``, so it is subject to
    exactly the discipline :func:`parse_model_id` applies to the two segments
    before it: a wrong *type* raises ``TypeError``, a wrong *value* raises
    ``ValueError``, and both fail locally rather than being pasted into a URL
    and answered by whatever route they land on. ``.``/``..`` are refused rather
    than encoded for the same reason they are there — ``quote`` leaves ``.``
    alone, so a dot segment would survive into the path and walk the route on
    any intermediary that normalizes it.
    """
    if not isinstance(request_id, str):
        raise TypeError(f"request id must be a str, got {type(request_id).__name__}")
    if not request_id:
        raise ValueError("request id must not be empty")
    if "/" in request_id:
        raise ValueError(
            f"request id must be a single path segment — it addresses "
            f"{_MODEL_REQUEST_PATH_TEMPLATE}; got {request_id!r}"
        )
    if request_id in (".", ".."):
        raise ValueError(
            f"request id must not be '.' or '..' — it would traverse the request path "
            f"rather than name a request; got {request_id!r}"
        )
    if len(request_id) > _MAX_REQUEST_ID_LENGTH:
        raise ValueError(
            f"request id must be at most {_MAX_REQUEST_ID_LENGTH} characters; got {len(request_id)}"
        )
    if not request_id.isprintable():
        # It is displayed and interpolated into exception messages as well as
        # into the path, so a control character is refused rather than encoded.
        raise ValueError(f"request id must not contain control characters; got {request_id!r}")
    return request_id


def model_submit_request(
    model: str,
    arguments: Mapping[str, Any],
    idempotency_key: str | None,
) -> tuple[str, dict[str, Any], dict[str, str]]:
    """Sans-IO ``(path, json_body, headers)`` for one *queued* model request.

    Identical in shape to :func:`model_run_request` — the model id addresses the
    request and the body is the partner model's own native JSON input, verbatim
    — differing only in the route it targets. That sameness is deliberate: a
    caller moves between the awaited and the queued form by choosing a method,
    not by rewriting the request.
    """
    provider, name = parse_model_id(model)
    path = _MODEL_REQUESTS_PATH_TEMPLATE.format(
        provider=quote(provider, safe=""), model=quote(name, safe="")
    )
    body: dict[str, Any] = dict(arguments)
    headers = {"Idempotency-Key": idempotency_key} if idempotency_key else {}
    return path, body, headers


def model_request_path(model: str, request_id: str, template: str) -> str:
    """Sans-IO path for one queued request, from ``template``.

    ``template`` is one of the ``_MODEL_REQUEST_*`` constants; passing it in
    rather than branching on an operation name keeps every route this family
    reaches spelled in exactly one place. Each of the three segments is
    percent-encoded with ``safe=""`` so nothing in it can add a path segment, a
    query or a fragment.
    """
    provider, name = parse_model_id(model)
    return template.format(
        provider=quote(provider, safe=""),
        model=quote(name, safe=""),
        request_id=quote(parse_request_id(request_id), safe=""),
    )


def model_catalog_path(cursor: str | None = None, limit: int | None = None) -> str:
    """Sans-IO path (with query) for one page of the Router model catalog.

    Each parameter is sent only when given, so a bare call is the first page at
    the server's default size. ``limit`` is passed through unchanged, including
    a value above the declared maximum of 100: the route clamps rather than
    rejects it and echoes the size it actually served, so refusing it here would
    only disagree with the server.
    """
    params: list[tuple[str, str]] = []
    if cursor is not None:
        params.append(("cursor", cursor))
    if limit is not None:
        params.append(("limit", str(limit)))
    query = urlencode(params)
    return f"{_MODEL_CATALOG_PATH}?{query}" if query else _MODEL_CATALOG_PATH


def model_schema_path(model: str) -> str:
    """Sans-IO path for one model's input/output schema document.

    Addressed by the same ``{provider}/{model}`` id, validated and
    percent-encoded exactly as :func:`model_run_request` does it, so an id that
    runs is an id whose schema can be read.
    """
    provider, name = parse_model_id(model)
    return _MODEL_SCHEMA_PATH_TEMPLATE.format(
        provider=quote(provider, safe=""), model=quote(name, safe="")
    )


def model_schema_headers(etag: str | None) -> dict[str, str] | None:
    """``If-None-Match`` for a conditional schema read, or ``None`` for a plain one.

    Raises ``ValueError`` before any request for an empty or non-ASCII tag: an
    empty header makes the read effectively unconditional, so a ``304`` to it
    could not honestly mean "your copy is current", and a non-ASCII value would
    fail inside httpx's header encoding as an untyped ``UnicodeEncodeError``.
    """
    if etag is None:
        return None
    if not isinstance(etag, str):
        raise TypeError(f"etag must be a str, got {type(etag).__name__}")
    if not etag or not etag.isascii():
        raise ValueError(f"etag must be a non-empty ASCII string; got {etag!r}")
    return {"If-None-Match": etag}


def model_schema_answer(
    p: _Prepared, resp: httpx.Response, etag: str | None
) -> dict[str, Any] | None:
    """The schema document, or ``None`` for a ``304`` to a conditional read.

    ``None`` is reserved for the ``304`` so the SDK can read it as "unchanged":
    a ``200`` whose body decodes to anything but a JSON object (``null``, a list,
    a scalar) is raised as ``invalid_response`` rather than passed through.
    """
    # Only an answer to a conditional read: a 304 to a request that sent no tag
    # cannot mean "your copy is current", so it falls through and is raised
    # like any other unexpected status.
    if resp.status_code == 304 and etag is not None:
        return None
    body: Any = p.parse_or_raise(resp, (200,))
    if not isinstance(body, dict):
        raise ApiError(
            f"The {resp.status_code} schema response is not a JSON object",
            code="invalid_response",
            http_status=resp.status_code,
            request_id=_request_id(resp),
            body_excerpt=_body_excerpt(resp),
        )
    return body


def _build_user_agent(client_info: str | None) -> str:
    """SDK identity sent on every request. This is request metadata (not
    telemetry — no phone-home), so adoption is measurable server-side from
    request logs. An optional caller-set ``app/{client_info}`` token lets an
    integration attribute its own traffic.
    """
    try:
        ver = _pkg_version("comfy-sdk")
    except PackageNotFoundError:
        ver = "0"
    ua = (
        f"comfy-sdk-python/{ver} "
        f"({platform.python_implementation()} {sys.version_info.major}.{sys.version_info.minor})"
    )
    if client_info:
        # A caller-set token goes verbatim into a header value; reject CR/LF so
        # it can never split/inject headers (httpx would reject it anyway, but
        # fail fast with a clear message at construction).
        if "\r" in client_info or "\n" in client_info:
            raise ValueError("client_info must not contain CR or LF characters")
        ua += f" app/{client_info}"
    return ua


def _retry_after(resp: httpx.Response) -> int | None:
    raw = resp.headers.get("Retry-After")
    if raw is None:
        return None
    try:
        return int(raw)
    except ValueError:
        return None


#: Response header carrying the server-minted id for the call. Spelled here as
#: well as in :data:`comfy_sdk.router_exceptions.REQUEST_ID_HEADER` because the
#: two layers read it independently — the router surface off its own error
#: response, this one off the shared error envelope — and ``comfy_low`` never
#: imports from ``comfy_sdk``. ``tests/test_error_contract.py`` asserts the two
#: spellings agree, so they cannot drift apart.
REQUEST_ID_HEADER = "X-Comfy-Request-Id"


def _request_id(resp: httpx.Response) -> str | None:
    """``X-Comfy-Request-Id`` as a bounded, printable string, or ``None``.

    Filtered rather than kept verbatim — see
    :func:`comfy_low.errors.clean_request_id`, which both error surfaces share
    so the id cannot be safe to display on one and not the other.
    """
    return clean_request_id(resp.headers.get(REQUEST_ID_HEADER))


def origin(url: str) -> tuple[str, str, int | None]:
    """Normalized ``(scheme, host, port)`` — the parts that define same-origin.

    Public because it is the single definition of "same target" in the SDK: the
    transport decides here whether a URL may carry the bearer token, and
    ``comfy_sdk.client`` compares against it to recognize Comfy Cloud however
    the caller spelled it. Two spellings that differ only in case or in an
    explicitly written default port are the same origin.
    """
    parts = urlsplit(url)
    scheme = (parts.scheme or "").lower()
    port = parts.port
    if port is None:
        port = _DEFAULT_PORTS.get(scheme)
    return (scheme, (parts.hostname or "").lower(), port)


def redact_userinfo(url: str) -> str:
    """``url`` with any userinfo replaced by ``***`` — the form safe to render.

    A base URL may legitimately carry credentials in its netloc
    (``https://user:token@proxy.example`` for an authenticating proxy), and a
    client is exactly the object that ends up in a traceback, a debugger frame
    or a CI log. So every ``repr`` renders this form while the URL the
    transport actually requests against keeps the userinfo intact — the
    credential is hidden from display, not taken away from the caller.
    """
    parts = urlsplit(url)
    if "@" not in parts.netloc:
        return url
    host = parts.netloc.rsplit("@", 1)[1]
    return urlunsplit((parts.scheme, f"***@{host}", parts.path, parts.query, parts.fragment))


class _Prepared:
    """Sans-IO request building shared by both transports."""

    def __init__(
        self,
        base_url: str,
        api_key: str | None,
        client_info: str | None = None,
        router_base_url: str = ROUTER_BASE_URL,
        project_id: str | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        #: Default for :meth:`project_headers`.
        self.project_id = optional_project_id(project_id)
        #: ``base_url`` with any userinfo redacted — what every ``repr`` shows.
        self.safe_base_url = redact_userinfo(self.base_url)
        self._base_origin = origin(self.base_url)
        parts = urlsplit(self.base_url)
        self._origin_url = f"{parts.scheme}://{parts.netloc}"
        #: Comfy Router's base URL — a *second* target, used only by
        #: ``post_model_run``, which builds an absolute URL against it rather
        #: than going through :meth:`url` (that method prepends ``/api/v2``,
        #: which is the other surface's mount prefix, not Router's).
        self.router_base_url = router_base_url.rstrip("/")
        # Checked here rather than left to httpx: `url()` passes a string
        # through only when it starts with `http`, so a non-http router base
        # would silently fall through to the `base_url + /api/v2 + ...` branch
        # and send the run to the wrong surface under a mangled URL instead of
        # failing with a sentence that names the setting.
        if not self.router_base_url.startswith(("http://", "https://")):
            raise ValueError(f"router_base_url must be an http(s) URL; got {router_base_url!r}")
        self.safe_router_base_url = redact_userinfo(self.router_base_url)
        self._router_origin = origin(self.router_base_url)
        self._user_agent = _build_user_agent(client_info)

    def __repr__(self) -> str:
        # This object holds the bearer token, so its repr is written out rather
        # than inherited: `authenticated` reports only whether one is set, and
        # the base URL is the redacted form so a credential embedded *in it*
        # does not leak either.
        return (
            f"{type(self).__name__}(base_url={self.safe_base_url!r}, "
            f"authenticated={bool(self.api_key)})"
        )

    def url(self, path: str) -> str:
        # A server link (job.urls.*, marked by containing /api/) already carries
        # the server's mount prefix, so it resolves against the origin — joining
        # it to base_url would double the prefix on a prefix-mounted surface.
        if path.startswith("http"):
            return path
        if path.startswith("/") and "/api/" in path:
            return self._origin_url + path
        return self.base_url + _API + path

    def headers(self, url: str, extra: dict[str, str] | None = None) -> dict[str, str]:
        # User-Agent goes on every request (all origins — it is not a
        # credential); a caller-supplied one in ``extra`` still wins.
        h: dict[str, str] = {"User-Agent": self._user_agent}
        # Only authenticate when a key is set: a local proxy fronts a ComfyUI
        # with no auth, so we never leak credentials it does not want. And only
        # attach it when the resolved request URL is same-origin as one of this
        # client's own *configured* targets: server-returned absolute follow-up
        # links (job.urls.self/cancel/events) must not carry the key to a
        # different scheme/host/port. Relative paths are always resolved under
        # base_url, so they are unaffected.
        #
        # There are two configured targets rather than one because the SDK
        # speaks to two surfaces: the ``/api/v2`` deployment (`base_url`) and
        # Comfy Router (`router_base_url`), which is a different host by
        # default. Both come from the client's own construction — a constant, or
        # an environment variable the operator set — never from a server
        # response, so trusting the router origin does not widen what a
        # malicious server can point the credential at. A third origin still
        # gets nothing; ``tests/test_transport_security.py`` asserts it.
        if self.api_key and origin(url) in (self._base_origin, self._router_origin):
            h["Authorization"] = f"Bearer {self.api_key}"
        if extra:
            h.update(extra)
        return h

    def project_headers(self, project_id: str | None, use_default: bool = True) -> dict[str, str]:
        """``X-Comfy-Project-ID`` for one of the four calls the server reads it on.

        The per-call value, else the client default; empty when neither is
        set. ``use_default=False`` means ``project_id`` is already resolved, so
        ``None`` sends no header (the workspace default project). Only job
        submission and the asset create/lookup calls add this: any other request
        (a download especially, which redirects to a storage host that would
        receive a custom header) must not carry it.
        """
        pid = optional_project_id(project_id) or (self.project_id if use_default else None)
        return {PROJECT_ID_HEADER: pid} if pid else {}

    def parse_or_raise(self, resp: httpx.Response, ok: tuple[int, ...]) -> dict[str, Any]:
        if resp.status_code in ok:
            return self._decode_json(resp)
        self._raise_for_response(resp)

    def parse_router_cancel(self, resp: httpx.Response, request_id: str) -> dict[str, Any]:
        cancel_status = {409: "ALREADY_COMPLETED", 422: "IN_FLIGHT"}.get(resp.status_code)
        body = None
        has_error_header = "X-Comfy-Error-Type" in resp.headers
        if cancel_status is not None:
            try:
                body = resp.json()
            except (ValueError, RecursionError):
                body = None
            returned_id = body.get("request_id") if isinstance(body, dict) else None
            matches_request = returned_id == request_id
            if not matches_request and isinstance(returned_id, str):
                with suppress(ValueError):
                    matches_request = UUID(returned_id) == UUID(request_id)
            if (
                isinstance(body, dict)
                and not has_error_header
                and matches_request
                and body.get("status") == cancel_status
                and "error" not in body
                and "error_type" not in body
            ):
                raise _RouterCancelRefusal(
                    f"HTTP {resp.status_code}: {cancel_status}",
                    http_status=resp.status_code,
                    code=cancel_status.lower(),
                    request_id=_request_id(resp),
                )
        try:
            return self.parse_or_raise(resp, (200, 202, 204))
        except ApiError as exc:
            # Preserve the historical bare 409 response for older deployments.
            legacy = (
                isinstance(body, dict)
                and not has_error_header
                and "request_id" not in body
                and "error" not in body
                and "error_type" not in body
                and isinstance(body.get("status"), str)
                and body["status"].upper() == "ALREADY_COMPLETED"
            )
            if resp.status_code == 409 and exc.code == "already_completed" and not legacy:
                exc.code = "http_409"
                if exc.error_type == "already_completed":
                    exc.error_type = None
            raise

    def parse_run_outcome(self, resp: httpx.Response) -> dict[str, Any] | BinaryResult | RunHandoff:
        """A model run's answer: its finished result, or the ``202`` handoff.

        The ``202`` body is the queue handle, which is JSON whatever the model
        produces, so it is decoded as :meth:`parse_or_raise` decodes any
        document; everything else is :meth:`parse_run_result`'s, unchanged.
        """
        if resp.status_code == 202:
            handle: Any = self.parse_or_raise(resp, (202,))
            if not isinstance(handle, dict):
                raise ApiError(
                    "The 202 model run handoff is not a JSON object",
                    code="invalid_response",
                    http_status=resp.status_code,
                    request_id=_request_id(resp),
                    body_excerpt=_body_excerpt(resp),
                )
            return RunHandoff(handle=handle)
        return self.parse_run_result(resp, (200, 201))

    def parse_run_result(
        self, resp: httpx.Response, ok: tuple[int, ...]
    ) -> dict[str, Any] | BinaryResult:
        """:meth:`parse_or_raise` for an operation whose success may not be JSON.

        Used by ``post_model_run`` and ``get_model_request_result`` — the
        awaited and the queued routes for collecting a model run's result —
        and nothing else. Comfy Router forwards the partner model's native
        output **under the partner's own media type** on both: each route's
        ``200`` declares an ``application/json`` branch *and* a ``*/*``
        ``format: binary`` branch, and the spec says in as many words that a
        client MUST branch on the response ``Content-Type`` rather than assume
        a JSON document. So this is the one place that does, and every other
        operation keeps :meth:`parse_or_raise` — including its reading of an
        undecodable success as an interstitial, which stays correct for a
        route whose only declared success media type is JSON.

        The branch is on the declared type, not on whether the bytes happen to
        parse: an ``audio/mpeg`` body that coincidentally started with ``{``
        would still be audio, and JSON that arrived under ``application/json``
        but will not parse is still the truncated/interstitial failure the
        caller needs raised rather than handed back as opaque bytes.

        **A non-JSON 2xx is handed back even when it looks like an error page,
        and even when it is empty.** A ``text/html`` interstitial and a
        zero-length ``audio/mpeg`` body both reach the caller as a
        :class:`BinaryResult` rather than raising. That is deliberate and it is
        the asymmetry that decides it: this route's 200 means a generation ran
        and was billed, so raising on a body the SDK merely finds suspicious
        destroys something the caller paid for and cannot get back, while
        returning an inspectable object costs them a check. The check is cheap
        and it is exact — ``request_id is None`` means no Router answer was
        seen at all (the header is ``required`` on every one it sends), and
        ``not content`` means nothing was delivered. Gating the branch on
        either instead would make this SDK discard a real generation whenever
        an intermediary stripped a header or a partner served an empty file,
        which is the failure the whole surface exists to stop.

        A success carrying no ``Content-Type`` at all is the one case with
        nothing to branch on. An empty body stays ``{}`` (what every other
        operation does with one) and a body that parses as a JSON **object**
        stays a dict; anything else non-empty becomes a :class:`BinaryResult`,
        with ``content_type=""`` to say the response never named one.

        "Object", not merely "valid JSON", because this branch is a *probe* of
        arbitrary bytes rather than a decode of a document the response
        promised. ``null``, ``[...]`` and a bare number are all valid JSON and
        none of them is the run result this method is declared to return, so
        accepting one would hand back a ``None``/``list``/``int`` from a
        ``dict | BinaryResult`` signature and break the caller who narrowed with
        ``isinstance(result, BinaryResult)``. It would also re-open the very
        failure this method exists to fix: a short binary body that happens to
        be all ASCII digits parses as an ``int``, and the generation's bytes are
        gone. Only a dict is a result; everything else is bytes.
        """
        if resp.status_code in ok:
            media = media_type(resp.headers.get("Content-Type"))
            if media:
                if is_json_media_type(media):
                    return self._decode_json(resp)
                return self._binary_result(resp)
            if not resp.content:
                return {}
            try:
                probed = resp.json()
            except (ValueError, RecursionError):
                # `RecursionError` beside `ValueError` because this probes bytes
                # that were never claimed to be JSON: a long run of `[` is
                # syntactically valid and nests until the decoder blows the
                # stack, which is not a `ValueError` and would escape as a raw
                # exception instead of falling through to the bytes.
                return self._binary_result(resp)
            if isinstance(probed, dict):
                return cast("dict[str, Any]", probed)
            return self._binary_result(resp)
        self._raise_for_response(resp)

    def _binary_result(self, resp: httpx.Response) -> BinaryResult:
        # The whole header rather than the bare media type: the partner's
        # parameters are part of what the bytes are (`audio/L16; rate=16000`
        # says nothing without its `rate`), and the whole point of the surface
        # is that the native output comes back unchanged.
        #
        # Filtered the way every other server-supplied string this SDK surfaces
        # is — `request_id` through `clean_request_id`, body text through
        # `clean_body_excerpt` — because the README tells callers to print this
        # one, and a partner-controlled header is unbounded and can carry the
        # C1/ESC bytes that repaint the terminal reading it. For every media
        # type this route actually serves the filter is a no-op, so the value
        # stays verbatim exactly where "verbatim" means anything.
        return BinaryResult(
            content=resp.content,
            content_type=clean_body_excerpt(
                resp.headers.get("Content-Type"), limit=_CONTENT_TYPE_LIMIT
            )
            or "",
            request_id=_request_id(resp),
        )

    def _decode_json(self, resp: httpx.Response) -> dict[str, Any]:
        if not resp.content:
            return {}
        try:
            return cast("dict[str, Any]", resp.json())
        except (ValueError, RecursionError) as exc:
            # A success status whose body will not decode — a proxy
            # interstitial served as 200, a response truncated mid-stream.
            # Raised as an ApiError rather than escaping as the raw
            # `json.JSONDecodeError` so it lands on the surface the SDK
            # translates and stamps: on `models.run` this is a generation
            # that ran and was billed with the result lost, which is
            # exactly the failure the Idempotency-Key has to ride out on.
            raise ApiError(
                f"Could not decode the {resp.status_code} response body as JSON",
                code="invalid_response",
                http_status=resp.status_code,
                request_id=_request_id(resp),
                # Whatever was served instead is the only description of
                # what answered — the interstitial's own text names the
                # proxy, and it is discarded with the response otherwise.
                body_excerpt=_body_excerpt(resp),
            ) from exc

    def _raise_for_response(self, resp: httpx.Response) -> NoReturn:
        body: dict[str, Any] | None
        try:
            body = resp.json()
        except Exception:
            body = None
        raise error_from_envelope(
            resp.status_code,
            body,
            retry_after=_retry_after(resp),
            request_id=_request_id(resp),
            # Router repeats its coarse bucket on this header, and the model-run
            # route answers in Router's body shape rather than the envelope's.
            # Passing it here is what keeps the bucket alive across the layer
            # boundary; see `error_from_envelope`.
            error_type=resp.headers.get("X-Comfy-Error-Type"),
            # Passed for every error response; `error_from_envelope` keeps it
            # only when it found no message in the body, because it is the one
            # place that knows — `{"message": "no healthy upstream"}` is a JSON
            # object and still not an envelope. For such a response the text is
            # the only statement of the cause it made.
            body_excerpt=_body_excerpt(resp),
        )


def _body_excerpt(resp: httpx.Response) -> str | None:
    """A bounded, single-line excerpt of ``resp``'s body text, or ``None``.

    Read off every error response and off a success whose body would not
    decode, and kept (by ``error_from_envelope``) only where the body stated no
    message of its own — there the text served is the sole statement of what
    answered: a load balancer in front of the deployment answering a ``503``
    with ``no healthy upstream`` or ``upstream connect error or disconnect/reset
    before headers``, as plain text with no JSON and no ``X-Comfy-Request-Id``;
    a proxy interstitial served with a success status. Both used to discard
    that text with the response.

    Never raises, for the same reason the ``resp.json()`` above is guarded:
    ``resp.text`` decodes the *buffered* body and raises ``ResponseNotRead`` on a
    streaming response nothing has read yet, and a failure while composing an
    error message must not replace the error it was describing.
    """
    try:
        return clean_body_excerpt(resp.text)
    except Exception:
        return None


def parse_expiry(url: str) -> datetime | None:
    """Expiry of a GCS V4 signed URL from its ``X-Goog-Date``/``X-Goog-Expires``
    query params — mirrors the server's own signed-URL-expiry computation.

    Returns ``None`` when either param is missing or malformed, which is the
    normal case for a same-origin content URL (self-hosted backend) rather than
    a signed one.
    """
    query = parse_qs(urlsplit(url).query)
    date_vals = query.get("X-Goog-Date")
    expires_vals = query.get("X-Goog-Expires")
    if not date_vals or not expires_vals:
        return None
    try:
        issued = datetime.strptime(date_vals[0], "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
        seconds = int(expires_vals[0])
        return issued + timedelta(seconds=seconds)
    except (ValueError, OverflowError):
        # A malformed date/expires, or an ``expires`` so large the resulting
        # datetime overflows, is treated as "no expiry" rather than raising.
        return None


def _new_boundary() -> str:
    return "----comfy" + secrets.token_hex(16)


async def _async_multipart_body(chunks: Iterator[bytes]) -> AsyncIterator[bytes]:
    """Bridge the sync multipart chunk generator into an async byte stream.

    ``_multipart.build_multipart`` reads the file with blocking ``read()`` calls
    (it has to — file objects are sync). ``httpx.AsyncClient`` requires an async
    iterable body, so each ``next()`` (which may block on a file read) is run in
    a worker thread via ``asyncio.to_thread`` — that keeps the event loop free
    while still streaming chunk-by-chunk instead of buffering the whole file.
    """
    it = iter(chunks)
    while True:
        chunk = await asyncio.to_thread(next, it, None)
        if chunk is None:
            return
        yield chunk


def job_labels(raw: Any) -> dict[str, str]:
    """A job's ``metadata`` as string labels, read leniently.

    Anything that is not an object reads as ``{}``, and a pair whose value is
    not a string is dropped. Never raises: a submit answer is read after the
    server created the job, and a self-hosted proxy sends its own ``metadata``
    as a plain string.
    """
    if not isinstance(raw, dict):
        return {}
    return {k: v for k, v in raw.items() if isinstance(k, str) and isinstance(v, str)}


def _with_lenient_metadata(base: type[Job]) -> type[Job]:
    """``base`` with a ``metadata`` field that reads through :func:`job_labels`.

    The generated ``Job`` types ``metadata`` strictly as a map of strings, but a
    self-hosted proxy sends its own as a string. This overrides that field in
    the hand-written layer, so such a job still validates and the labels read
    leniently.

    The class is named ``_<base>WithMetadata``, so for ``Job`` its name is the
    module attribute it is bound to below, which is what pickle looks up.
    """
    lenient = Annotated[dict[str, str] | None, BeforeValidator(job_labels)]
    return create_model(f"_{base.__name__}WithMetadata", __base__=base, metadata=(lenient, None))


_JobWithMetadata = _with_lenient_metadata(Job)


def _job(data: dict[str, Any]) -> Job:
    """A job response body as a ``Job`` that keeps its ``metadata``."""
    return _JobWithMetadata.model_validate(data)


def _jobs_body(
    workflow: dict[str, Any],
    extra_data: dict[str, Any] | None,
    metadata: Mapping[str, str] | None,
) -> dict[str, Any]:
    """The ``POST /jobs`` body. Optional fields are omitted when empty, so a
    caller that passes none of them sends exactly the body it always did.
    """
    body: dict[str, Any] = {"workflow": workflow}
    if extra_data:
        body["extra_data"] = extra_data
    if metadata:
        body["metadata"] = dict(metadata)
    return body


def _query_text(value: Any) -> str:
    # Bytes as their UTF-8 text, anything else as `str()`, so the pair sent is
    # the pair the caller meant: `b"x"` is `x`, not `b'x'`.
    return value.decode("utf-8", "replace") if isinstance(value, bytes) else str(value)


def metadata_filter_pairs(metadata: Mapping[Any, Any] | None) -> list[tuple[str, str]]:
    """Each ``list_jobs`` metadata filter as the (key, value) text the query sends.

    The one place that turns a filter into text: the query is built from these
    pairs, and the client-side check of each list item compares against them,
    so the two cannot disagree (``{1: "a"}`` is the key ``"1"``).
    """
    return [(_query_text(k), _query_text(v)) for k, v in (metadata or {}).items()]


def _jobs_list_path(
    *,
    metadata: Mapping[str, str] | None = None,
    limit: int | None = None,
    cursor: str | None = None,
) -> str:
    """Sans-IO path (with query) for one page of ``GET /api/v2/jobs``.

    Each metadata filter is sent as ``metadata[<key>]=<value>``, the
    ``deepObject`` style the v2 contract's ``listJobs`` declares. Nothing is
    checked here: the server owns the filter rules and answers a bad filter
    with its own error.
    """
    params = [(f"metadata[{k}]", v) for k, v in metadata_filter_pairs(metadata)]
    if limit is not None:
        params.append(("limit", str(limit)))
    if cursor is not None:
        params.append(("cursor", cursor))
    query = urlencode(params)
    return f"/jobs?{query}" if query else "/jobs"


def _lineage_path(collection: str, name: str, value: str | UUID, leaf: str) -> str:
    # Only a UUID is stringified: str(None) would pass as a real segment.
    segment = _path_segment(name, str(value) if isinstance(value, UUID) else value)
    return f"/{collection}/{segment}/{leaf}"


def _lineage_sources_path(
    asset_id: str | UUID, slot_ref: str, *, cursor: str | None = None, limit: int | None = None
) -> str:
    if not isinstance(slot_ref, str) or not slot_ref:
        raise ValueError(f"slot_ref must be a non-empty string; got {_shape(slot_ref)}")
    params = [("slot_ref", slot_ref)]
    if cursor is not None:
        params.append(("cursor", cursor))
    if limit is not None:
        params.append(("limit", str(limit)))
    path = _lineage_path("assets", "asset_id", asset_id, "lineage/sources")
    return f"{path}?{urlencode(params)}"


def _project_path(project_id: str, *rest: str) -> str:
    segment = _path_segment("project_id", validate_project_id(project_id))
    return "/".join((_PROJECTS_PATH, segment, *rest))


def _member_path(project_id: str, user_id: str) -> str:
    return _project_path(project_id, "members", _path_segment("user_id", user_id))


def _project_body(name: str, description: str | None) -> dict[str, Any]:
    if not isinstance(name, str) or not name.strip():
        raise ValueError(f"name must be a non-empty string; got {_shape(name)}")
    body: dict[str, Any] = {"name": name}
    if description is not None:
        body["description"] = description
    return body


def _role_body(role: str) -> dict[str, Any]:
    if not isinstance(role, str) or not role:
        raise ValueError(f"role must be a non-empty string; got {_shape(role)}")
    return {"role": role}


class ComfyLow:
    """Synchronous protocol bindings."""

    def __init__(
        self,
        base_url: str,
        api_key: str | None = None,
        *,
        client: httpx.Client | None = None,
        timeout: float | None = 30.0,
        client_info: str | None = None,
        router_base_url: str = ROUTER_BASE_URL,
        project_id: str | None = None,
    ) -> None:
        self._p = _Prepared(base_url, api_key, client_info, router_base_url, project_id)
        self._own_client = client is None
        self._client = client or httpx.Client(timeout=timeout, follow_redirects=True)

    # -- configuration ----------------------------------------------------
    # Read-only views of the settings this transport was built with, so a layer
    # above (a ``comfy_sdk`` client namespace) can report the configuration it
    # shares without reaching into private attributes. Both read through to the
    # live objects, so a later change to either is reflected here.
    @property
    def base_url(self) -> str:
        """Base URL every relative API path is resolved against."""
        return self._p.base_url

    @property
    def safe_base_url(self) -> str:
        """:attr:`base_url` with any userinfo redacted — the form safe to log."""
        return self._p.safe_base_url

    @property
    def router_base_url(self) -> str:
        """Comfy Router's base URL — where :meth:`post_model_run` sends its request.

        A second target, not a view of :attr:`base_url`: model runs are
        model-ID-addressed routes on Router's own host, while jobs and assets
        are ``/api/v2`` routes on the deployment :attr:`base_url` names.
        """
        return self._p.router_base_url

    @property
    def safe_router_base_url(self) -> str:
        """:attr:`router_base_url` with any userinfo redacted — safe to log."""
        return self._p.safe_router_base_url

    @property
    def timeout(self) -> httpx.Timeout:
        """The httpx client's default timeout. A per-request ``timeout=`` still wins."""
        return self._client.timeout

    @property
    def authenticated(self) -> bool:
        """Whether a credential is attached to same-origin requests.

        The key itself is deliberately not exposed here: this is the read a
        layer above (or a ``repr``) needs, and it cannot leak the credential.
        """
        return bool(self._p.api_key)

    @property
    def project_id(self) -> str | None:
        """The default project sent when a call names none, or ``None``."""
        return self._p.project_id

    def __repr__(self) -> str:
        return (
            f"{type(self).__name__}(base_url={self.safe_base_url!r}, "
            f"authenticated={self.authenticated})"
        )

    # -- lifecycle --------------------------------------------------------
    def close(self) -> None:
        if self._own_client:
            self._client.close()

    def __enter__(self) -> ComfyLow:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # -- escape hatches ---------------------------------------------------
    def raw_request(
        self,
        method: str,
        path: str,
        *,
        headers: dict[str, str] | None = None,
        json: Any = None,
        content: Any = None,
        timeout: Any = _UNSET,
    ) -> httpx.Response:
        """Fully-read raw response — headers, status, and body all accessible."""
        kw: dict[str, Any] = {}
        if timeout is not _UNSET:
            kw["timeout"] = timeout
        url = self._p.url(path)
        return self._client.request(
            method,
            url,
            headers=self._p.headers(url, headers),
            json=json,
            content=content,
            **kw,
        )

    @contextmanager
    def open(
        self,
        method: str,
        path: str,
        *,
        headers: dict[str, str] | None = None,
        json: Any = None,
        content: Any = None,
        timeout: Any = _UNSET,
    ) -> Iterator[httpx.Response]:
        """Streaming (unbuffered) response for binary and SSE bodies."""
        kw: dict[str, Any] = {}
        if timeout is not _UNSET:
            kw["timeout"] = timeout
        url = self._p.url(path)
        with self._client.stream(
            method,
            url,
            headers=self._p.headers(url, headers),
            json=json,
            content=content,
            **kw,
        ) as resp:
            yield resp

    # -- assets -----------------------------------------------------------
    def post_assets(
        self,
        file: BinaryIO,
        content_type: str,
        file_path: str,
        *,
        expected_hash: str | None = None,
        tags: list[str] | None = None,
        idempotency_key: str | None = None,
        file_size: int | None = None,
        project_id: str | None = None,
        use_default_project: bool = True,
        timeout: Any = _UNSET,
    ) -> Asset:
        """POST /api/v2/assets — streaming multipart upload."""
        project_headers = self._p.project_headers(project_id, use_default_project)
        if file_size is None:
            file_size = _multipart.file_size_of(file)
        fields: list[tuple[str, str]] = [
            ("content_type", content_type),
            ("file_path", file_path),
        ]
        if expected_hash is not None:
            fields.append(("expected_hash", expected_hash))
        if tags:
            # One part per tag — repeating the field name is the multipart/form
            # convention for a list, and a dict would silently drop all but one.
            fields.extend(("tags", t) for t in tags)
        boundary = _new_boundary()
        body, length = _multipart.build_multipart(
            boundary,
            fields=fields,
            file_name=file_path,
            file_obj=file,
            file_content_type=content_type,
            file_size=file_size,
        )
        headers = {"Content-Type": f"multipart/form-data; boundary={boundary}"}
        if length is not None:
            headers["Content-Length"] = str(length)
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        headers.update(project_headers)
        resp = self.raw_request("POST", "/assets", headers=headers, content=body, timeout=timeout)
        data = self._p.parse_or_raise(resp, (200, 201, 202))
        return Asset.model_validate(data)

    def asset_from_hash(
        self,
        hash: str,
        *,
        file_path: str | None = None,
        tags: list[str] | None = None,
        project_id: str | None = None,
        use_default_project: bool = True,
        timeout: Any = _UNSET,
    ) -> Asset:
        """POST /api/v2/assets/from-hash — dedup mint over existing bytes."""
        payload: dict[str, Any] = {"hash": hash}
        if file_path is not None:
            payload["file_path"] = file_path
        if tags is not None:
            payload["tags"] = tags
        resp = self.raw_request(
            "POST",
            "/assets/from-hash",
            headers=self._p.project_headers(project_id, use_default_project),
            json=payload,
            timeout=timeout,
        )
        data = self._p.parse_or_raise(resp, (200, 201))
        return Asset.model_validate(data)

    def head_asset_by_hash(
        self,
        hash: str,
        *,
        project_id: str | None = None,
        use_default_project: bool = True,
        timeout: Any = _UNSET,
    ) -> bool:
        """HEAD /api/v2/assets/by-hash/{hash} — existence probe."""
        resp = self.raw_request(
            "HEAD",
            f"/assets/by-hash/{hash}",
            headers=self._p.project_headers(project_id, use_default_project),
            timeout=timeout,
        )
        if resp.status_code == 200:
            return True
        if resp.status_code == 404:
            return False
        return bool(self._p.parse_or_raise(resp, (200,)))  # raises typed error

    def get_asset(self, asset_id: str, *, timeout: Any = _UNSET) -> Asset:
        """GET /api/v2/assets/{id} — metadata with a fresh content URL."""
        resp = self.raw_request("GET", f"/assets/{asset_id}", timeout=timeout)
        return Asset.model_validate(self._p.parse_or_raise(resp, (200,)))

    def delete_asset(self, asset_id: str, *, timeout: Any = _UNSET) -> None:
        """DELETE /api/v2/assets/{id} — removes the asset record and its content."""
        resp = self.raw_request("DELETE", f"/assets/{asset_id}", timeout=timeout)
        self._p.parse_or_raise(resp, (204,))

    @contextmanager
    def get_asset_content(
        self,
        asset_id: str,
        *,
        range: tuple[int, int] | None = None,
        timeout: Any = _UNSET,
    ) -> Iterator[httpx.Response]:
        """GET /api/v2/assets/{id}/content — raw, streamed, range-aware body.

        Yields the streaming response (escape hatch); the caller iterates bytes.
        """
        headers: dict[str, str] = {}
        if range is not None:
            headers["Range"] = f"bytes={range[0]}-{range[1]}"
        with self.open(
            "GET", f"/assets/{asset_id}/content", headers=headers, timeout=timeout
        ) as resp:
            if resp.status_code not in (200, 206):
                resp.read()
                self._p.parse_or_raise(resp, (200, 206))
            yield resp

    def get_asset_content_url(
        self, asset_id: str, *, timeout: Any = _UNSET
    ) -> tuple[str, datetime | None]:
        """GET /api/v2/assets/{id}/content without following a redirect.

        A Cloud/serverless backend answers with a redirect to a short-lived
        signed URL (object storage); a self-hosted backend serves the bytes
        inline (200/206), with no redirect at all. Either way this never reads
        the body — only headers are needed to resolve the URL, so a large
        asset's bytes are never pulled through this call.

        ``follow_redirects=False`` is passed per-request (the shared client
        otherwise follows redirects for every other call) because the
        ``Location`` *is* the answer here — following it would fetch bytes we
        don't want, and would also run the client's auth-header logic against
        the redirect target, which must never see our bearer token.
        """
        path = f"/assets/{asset_id}/content"
        url = self._p.url(path)
        kw: dict[str, Any] = {}
        if timeout is not _UNSET:
            kw["timeout"] = timeout
        with self._client.stream(
            "GET", url, headers=self._p.headers(url), follow_redirects=False, **kw
        ) as resp:
            if resp.has_redirect_location:
                location = resp.headers["Location"]
                return location, parse_expiry(location)
            if resp.status_code in (200, 206):
                return url, None
            resp.read()
            self._p.parse_or_raise(resp, (200, 206))
        raise AssertionError("unreachable: parse_or_raise always raises for a non-ok status")

    def get_asset_lineage(
        self, asset_id: str | UUID, *, timeout: Any = _UNSET
    ) -> AssetLineageResponse:
        """GET /api/v2/assets/{id}/lineage — where an asset came from, one step back.

        Comfy Cloud only, and enabled per workspace: where it is not enabled the
        answer is ``404 asset_not_found``, the same as for an unknown asset.
        Self-hosted servers and deployments answer ``501 not_implemented``, except
        self-hosted versions released before this route, which answer ``404``.
        """
        path = _lineage_path("assets", "asset_id", asset_id, "lineage")
        resp = self.raw_request("GET", path, timeout=timeout)
        return AssetLineageResponse.model_validate(self._p.parse_or_raise(resp, (200,)))

    def get_asset_lineage_sources(
        self,
        asset_id: str | UUID,
        slot_ref: str,
        *,
        cursor: str | None = None,
        limit: int | None = None,
        timeout: Any = _UNSET,
    ) -> AssetLineageSourcesResponse:
        """GET /api/v2/assets/{id}/lineage/sources — one page of an input's possible sources.

        ``slot_ref`` is an input's opaque token from :meth:`get_asset_lineage`; a bad
        one is ``404 job_not_found``. Pass ``next_cursor`` back as ``cursor`` until it
        is ``None``. The server caps ``limit`` at 50. Availability is as on
        :meth:`get_asset_lineage`.
        """
        path = _lineage_sources_path(asset_id, slot_ref, cursor=cursor, limit=limit)
        resp = self.raw_request("GET", path, timeout=timeout)
        return AssetLineageSourcesResponse.model_validate(self._p.parse_or_raise(resp, (200,)))

    # -- jobs -------------------------------------------------------------
    def post_jobs(
        self,
        workflow: dict[str, Any],
        *,
        idempotency_key: str | None = None,
        extra_data: dict[str, Any] | None = None,
        metadata: Mapping[str, str] | None = None,
        project_id: str | None = None,
        timeout: Any = _UNSET,
    ) -> Job:
        """POST /api/v2/jobs.

        ``extra_data`` (e.g. ``{"api_key_comfy_org": "..."}``) is a sibling of
        ``workflow`` in the body, never nested inside it. Omitted from the
        request entirely when ``None`` — the server rejects an empty
        ``extra_data`` object, and a caller with no partner key should never
        send one. ``metadata`` (string labels stored on the job) is also a
        sibling, sent as given and omitted when ``None`` or empty.
        """
        headers = self._p.project_headers(project_id)
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        resp = self.raw_request(
            "POST",
            "/jobs",
            headers=headers,
            json=_jobs_body(workflow, extra_data, metadata),
            timeout=timeout,
        )
        data = self._p.parse_or_raise(resp, (201,))
        return _job(data)

    def list_jobs(
        self,
        *,
        metadata: Mapping[str, str] | None = None,
        limit: int | None = None,
        cursor: str | None = None,
        timeout: Any = _UNSET,
    ) -> dict[str, Any]:
        """GET /api/v2/jobs — one page of jobs, newest first, as the raw body.

        The body is ``{"jobs": [...], "next_cursor": "..."}``; ``next_cursor``
        is absent on the last page. List items are returned as dicts rather
        than ``Job`` models because they are a lighter shape than a full job.
        """
        path = _jobs_list_path(metadata=metadata, limit=limit, cursor=cursor)
        resp = self.raw_request("GET", path, timeout=timeout)
        return self._p.parse_or_raise(resp, (200,))

    def get_job(self, job_id_or_url: str, *, timeout: Any = _UNSET) -> Job:
        """GET /api/v2/jobs/{id} (or an absolute self link)."""
        path = job_id_or_url if _looks_like_path(job_id_or_url) else f"/jobs/{job_id_or_url}"
        resp = self.raw_request("GET", path, timeout=timeout)
        return _job(self._p.parse_or_raise(resp, (200,)))

    def get_job_logs(self, job_id_or_url: str, *, timeout: Any = _UNSET) -> JobLogs | None:
        """GET /api/v2/jobs/{id}/logs — what the run printed, or ``None``.

        ``None`` (a ``204``) is the normal answer for a job with no log: the
        surface captures none, the job has not finished, or the run was killed
        before it reported one. The text is untrusted: render it as plain text.
        """
        path = job_id_or_url if _looks_like_path(job_id_or_url) else f"/jobs/{job_id_or_url}/logs"
        resp = self.raw_request("GET", path, timeout=timeout)
        if resp.status_code == 204:
            return None
        return JobLogs.model_validate(self._p.parse_or_raise(resp, (200,)))

    def get_job_events(
        self, job_id_or_url: str, *, timeout: Any = _UNSET
    ) -> Generator[RawEvent, None, None]:
        """GET /api/v2/jobs/{id}/events — raw live SSE iterator (escape hatch).

        No reconnection here; a single connection's frames. ``comfy_sdk`` adds the
        reconnect loop. Defaults to a read-idle timeout (``_SSE_IDLE_TIMEOUT``, well
        above the server's keepalive interval) so a silently-stalled connection
        raises instead of blocking forever; pass ``timeout=None`` to disable.
        """
        path = job_id_or_url if _looks_like_path(job_id_or_url) else f"/jobs/{job_id_or_url}/events"
        headers = {"Accept": "text/event-stream"}
        decoder = SSEDecoder()
        eff_timeout = _SSE_IDLE_TIMEOUT if timeout is _UNSET else timeout
        with self.open("GET", path, headers=headers, timeout=eff_timeout) as resp:
            if resp.status_code != 200:
                resp.read()
                self._p.parse_or_raise(resp, (200,))
            for line in resp.iter_lines():
                yield from decoder.push(line)

    def cancel_job(self, job_id_or_url: str, *, timeout: Any = _UNSET) -> Job:
        """POST /api/v2/jobs/{id}/cancel — idempotent."""
        path = job_id_or_url if _looks_like_path(job_id_or_url) else f"/jobs/{job_id_or_url}/cancel"
        resp = self.raw_request("POST", path, timeout=timeout)
        return _job(self._p.parse_or_raise(resp, (200,)))

    def get_job_workflow(self, job_id_or_url: str, *, timeout: Any = _UNSET) -> JobWorkflowResponse:
        """GET /api/v2/jobs/{id}/workflow — the workflow graph behind a job."""
        path = (
            job_id_or_url if _looks_like_path(job_id_or_url) else f"/jobs/{job_id_or_url}/workflow"
        )
        resp = self.raw_request("GET", path, timeout=timeout)
        return JobWorkflowResponse.model_validate(self._p.parse_or_raise(resp, (200,)))

    def get_job_inputs(self, job_id: str | UUID, *, timeout: Any = _UNSET) -> JobInputsResponse:
        """GET /api/v2/jobs/{id}/inputs — a job's recorded inputs and their origins.

        Comfy Cloud only, and enabled per workspace: where it is not enabled the
        answer is ``404 job_not_found``, the same as for an unknown job. Other
        surfaces answer as on :meth:`get_asset_lineage`.
        """
        path = _lineage_path("jobs", "job_id", job_id, "inputs")
        resp = self.raw_request("GET", path, timeout=timeout)
        return JobInputsResponse.model_validate(self._p.parse_or_raise(resp, (200,)))

    # -- projects (preview) -----------------------------------------------
    # Not in spec/openapi.yaml yet, so outside OPERATION_IDS; routes live under
    # _PROJECTS_PATH alone so the spec sync that adds them is a one-place change.
    def list_projects(self, *, timeout: Any = _UNSET) -> dict[str, Any]:
        """GET /api/v2/projects — the raw ``{projects, quota, ...}`` body."""
        resp = self.raw_request("GET", _PROJECTS_PATH, timeout=timeout)
        return self._p.parse_or_raise(resp, (200,))

    def create_project(
        self, name: str, *, description: str | None = None, timeout: Any = _UNSET
    ) -> dict[str, Any]:
        """POST /api/v2/projects — the created project."""
        resp = self.raw_request(
            "POST", _PROJECTS_PATH, json=_project_body(name, description), timeout=timeout
        )
        return self._p.parse_or_raise(resp, (200, 201))

    def get_project(self, project_id: str, *, timeout: Any = _UNSET) -> dict[str, Any]:
        """GET /api/v2/projects/{project_id}."""
        resp = self.raw_request("GET", _project_path(project_id), timeout=timeout)
        return self._p.parse_or_raise(resp, (200,))

    def list_project_members(self, project_id: str, *, timeout: Any = _UNSET) -> dict[str, Any]:
        """GET /api/v2/projects/{project_id}/members — the raw ``{members, ...}`` body."""
        resp = self.raw_request("GET", _project_path(project_id, "members"), timeout=timeout)
        return self._p.parse_or_raise(resp, (200,))

    def put_project_member(
        self, project_id: str, user_id: str, role: str, *, timeout: Any = _UNSET
    ) -> dict[str, Any]:
        """PUT /api/v2/projects/{project_id}/members/{user_id} — add or re-role."""
        path = _member_path(project_id, user_id)
        resp = self.raw_request("PUT", path, json=_role_body(role), timeout=timeout)
        return self._p.parse_or_raise(resp, (200, 201))

    def delete_project_member(
        self, project_id: str, user_id: str, *, timeout: Any = _UNSET
    ) -> None:
        """DELETE /api/v2/projects/{project_id}/members/{user_id}."""
        resp = self.raw_request("DELETE", _member_path(project_id, user_id), timeout=timeout)
        self._p.parse_or_raise(resp, (200, 204))

    # -- models -----------------------------------------------------------
    def post_model_run(
        self,
        model: str,
        arguments: Mapping[str, Any],
        *,
        idempotency_key: str | None = None,
        model_provider: str | None = None,
        strict_mode: bool | None = None,
        fallback_provider: bool | str | None = None,
        respond_async: bool = False,
        timeout: Any = MODEL_RUN_TIMEOUT,
    ) -> tuple[dict[str, Any] | BinaryResult | RunHandoff, Mapping[str, str]]:
        """POST ``{router_base_url}/v2/models/{provider}/{model}`` — awaited server-side.

        Addressed to Comfy Router, not to the ``/api/v2`` deployment
        :attr:`base_url` names: the URL is built absolute against
        :attr:`router_base_url` precisely so it does not pick up the ``/api/v2``
        prefix ``_Prepared.url`` adds to a relative path.

        One request, one response: unless ``respond_async`` asks otherwise (see
        below), the server does not answer until the generation is complete, so
        the decoded body *is* the finished result.
        That holds for a submit/poll provider too — the polling happens server
        side, inside this call, which is why the default ``timeout`` is
        :data:`MODEL_RUN_TIMEOUT` rather than the client's own.

        ``arguments`` is sent as the body verbatim (the partner model's native
        JSON input) and the response body is returned verbatim (its native
        output), with no model class layered over either — a non-JSON output
        reaches the caller as the :class:`BinaryResult` carrier described
        below, which holds the bytes rather than modelling them. This is not an
        ``operationId`` of ``spec/openapi.yaml``; it is ``runRouterModel`` of
        ``spec/router-openapi.yaml``, hand-bound — see
        :data:`_MODEL_RUN_PATH_TEMPLATE`.

        **"Verbatim" includes not being JSON.** Router forwards the partner's
        output under the partner's own media type, so the return type is
        ``dict`` *or* :class:`BinaryResult`, decided by the response's
        ``Content-Type``: ``application/json`` (or a ``+json`` suffix type)
        decodes to a dict as before, anything else comes back as a
        ``BinaryResult`` holding the bytes unchanged. That is the route's
        published ``200``, which declares an ``application/json`` branch and a
        ``*/*`` ``format: binary`` one; the models whose partner answers a
        generation directly as bytes are the ElevenLabs audio models. See
        :meth:`_Prepared.parse_run_result` for the no-``Content-Type`` case.

        Returns ``(body, headers)`` rather than the bare body, matching the four
        ``*_model_request*`` queue methods beside it. The response headers are
        not incidental on this route: ``X-Comfy-Router-Fallback-Provider`` is the
        ONLY disclosure that a fallback retry served the call rather than the
        provider asked for, and ``X-Comfy-Router-Dropped-Params`` the only
        disclosure that translating a native body onto an alternate provider's
        schema could not carry every field. Returning the body alone discarded
        both, so a caller could not tell an alt-provider run from a native one.

        ``respond_async`` sends ``Prefer: respond-async``. A ``202`` -- which
        Router sends only to a caller that asked, on a model it hands off --
        comes back as a :class:`RunHandoff` holding the queue handle rather
        than as a result; following it is the caller's. A ``202`` is accepted
        whether or not this call asked, because a resend under an
        ``Idempotency-Key`` whose first request was handed off can be answered
        with that handoff again, and raising on it would leave the caller no
        way back to a generation it already started.

        Raises ``TypeError``/``ValueError`` from :func:`parse_model_id` before
        any request when ``model`` is not a ``{provider}/{model}`` id.
        """
        path, body, headers = model_run_request(
            model,
            arguments,
            idempotency_key,
            model_provider=model_provider,
            strict_mode=strict_mode,
            fallback_provider=fallback_provider,
            respond_async=respond_async,
        )
        url = self._p.router_base_url + path
        resp = self.raw_request("POST", url, headers=headers, json=body, timeout=timeout)
        return self._p.parse_run_outcome(resp), resp.headers

    def post_model_estimate(
        self,
        model: str,
        arguments: Mapping[str, Any],
        *,
        model_provider: str | None = None,
        timeout: Any = _UNSET,
    ) -> tuple[dict[str, Any], httpx.Headers]:
        """POST ``{router_base_url}/v2/models/{provider}/{model}/estimate`` — a pre-flight quote.

        Prices ``arguments`` on the ``model_provider`` leg, or on the model's
        own provider when that is omitted -- a run that omits it may be served
        by another provider, at that provider's rate. Nothing runs and nothing
        is charged, and the body is
        validated against the model's own input schema first, so a body that
        fails it answers the same ``422`` here as on the run.

        The timeout is the client's ordinary default rather than
        :data:`MODEL_RUN_TIMEOUT` — like :meth:`post_model_submit`, nothing
        here waits on a generation.

        Returns ``(body, headers)`` for symmetry with the rest of this family,
        though the body alone — a ``RouterCostEstimate`` — is the whole
        answer; this route's ``200`` carries no disclosure header the body
        does not already state.

        Raises ``TypeError``/``ValueError`` from :func:`parse_model_id` before
        any request when ``model`` is not a ``{provider}/{model}`` id.
        """
        path, body = model_estimate_request(model, arguments, model_provider=model_provider)
        url = self._p.router_base_url + path
        resp = self.raw_request("POST", url, json=body, timeout=timeout)
        return self._p.parse_or_raise(resp, (200,)), resp.headers

    # -- models: the queued form ------------------------------------------
    #
    # These four return the response HEADERS alongside the decoded body, which
    # nothing else in this transport does. The reason is specific to the queue
    # rather than a change of house style: a poll's whole job is to say when to
    # ask again, and the server says it on `Retry-After` — a header, on a
    # SUCCESS response, which `parse_or_raise` has no way to hand back. Reading
    # it is what makes the layer above pace itself against the server's own
    # answer instead of only against a local backoff schedule. The same channel
    # carries `X-Comfy-Request-Id`, which is what a failure reported inside a
    # 200 body has to be attributable by.
    def post_model_submit(
        self,
        model: str,
        arguments: Mapping[str, Any],
        *,
        idempotency_key: str | None = None,
        timeout: Any = _UNSET,
    ) -> tuple[dict[str, Any], httpx.Headers]:
        """POST ``{router_base_url}/v2/models/{provider}/{model}/requests`` — queued.

        The queued sibling of :meth:`post_model_run`: same host, same
        model-ID-addressed prefix, same verbatim body, but the server answers as
        soon as the request is *accepted* rather than holding the connection
        until the generation is finished. The response names the request id
        every later call in this family is addressed by.

        The timeout is therefore the client's ordinary default rather than
        :data:`MODEL_RUN_TIMEOUT` — nothing here waits on a generation.

        Returns ``(body, headers)`` rather than the bare body, matching the four
        ``*_model_request*`` queue methods beside it. The response headers are
        not incidental on this route: ``X-Comfy-Router-Fallback-Provider`` is the
        ONLY disclosure that a fallback retry served the call rather than the
        provider asked for, and ``X-Comfy-Router-Dropped-Params`` the only
        disclosure that translating a native body onto an alternate provider's
        schema could not carry every field. Returning the body alone discarded
        both, so a caller could not tell an alt-provider run from a native one.

        Raises ``TypeError``/``ValueError`` from :func:`parse_model_id` before
        any request when ``model`` is not a ``{provider}/{model}`` id.
        """
        path, body, headers = model_submit_request(model, arguments, idempotency_key)
        url = self._p.router_base_url + path
        resp = self.raw_request("POST", url, headers=headers, json=body, timeout=timeout)
        return self._p.parse_or_raise(resp, (200, 201, 202)), resp.headers

    def get_model_request_status(
        self, model: str, request_id: str, *, timeout: Any = _UNSET
    ) -> tuple[dict[str, Any], httpx.Headers]:
        """GET the queue status of one submitted request — the authoritative read.

        This is the source of truth for how far a queued request has got, and
        the only one: there is no stream to reconcile against on this surface.
        """
        url = self._p.router_base_url + model_request_path(
            model, request_id, _MODEL_REQUEST_STATUS_PATH_TEMPLATE
        )
        resp = self.raw_request("GET", url, timeout=timeout)
        return self._p.parse_or_raise(resp, (200,)), resp.headers

    def get_model_request_result(
        self, model: str, request_id: str, *, timeout: Any = _UNSET
    ) -> tuple[dict[str, Any] | BinaryResult, httpx.Headers]:
        """GET the finished result of one submitted request.

        The body is the provider's own payload, exactly as
        :meth:`post_model_run` returns it — this route is where a queued
        request's result is collected, not a differently-shaped one. That
        includes the same ``dict`` / :class:`BinaryResult` branch: this route's
        published ``200`` declares the identical ``application/json`` and
        ``*/*`` ``format: binary`` pair, so a model whose partner answers a
        generation directly as bytes is not a JSON document here either. See
        :meth:`_Prepared.parse_run_result`.
        """
        url = self._p.router_base_url + model_request_path(
            model, request_id, _MODEL_REQUEST_PATH_TEMPLATE
        )
        resp = self.raw_request("GET", url, timeout=timeout)
        return self._p.parse_run_result(resp, (200,)), resp.headers

    def put_model_request_cancel(
        self, model: str, request_id: str, *, timeout: Any = _UNSET
    ) -> tuple[dict[str, Any], httpx.Headers]:
        """PUT a cancellation for one submitted request.

        A request, not a guarantee — a deployment that answers ``204`` gives an
        empty body, which ``parse_or_raise`` returns as ``{}``. The
        authoritative state is whatever :meth:`get_model_request_status` says
        next, exactly as it is for a job.
        """
        url = self._p.router_base_url + model_request_path(
            model, request_id, _MODEL_REQUEST_CANCEL_PATH_TEMPLATE
        )
        resp = self.raw_request("PUT", url, timeout=timeout)
        return self._p.parse_router_cancel(resp, request_id), resp.headers

    # -- models: discovery ------------------------------------------------
    def get_model_catalog(
        self,
        *,
        cursor: str | None = None,
        limit: int | None = None,
        timeout: Any = DISCOVERY_TIMEOUT,
    ) -> tuple[dict[str, Any], httpx.Headers]:
        """GET ``{router_base_url}/v2/models`` — one page of the model catalog.

        ``listRouterModels`` of ``spec/router-openapi.yaml``, hand-bound — see
        :data:`_MODEL_CATALOG_PATH`. Returns ``(body, headers)`` so the caller
        can read ``X-Comfy-Request-Id`` off a success.
        """
        url = self._p.router_base_url + model_catalog_path(cursor, limit)
        resp = self.raw_request("GET", url, timeout=timeout)
        return self._p.parse_or_raise(resp, (200,)), resp.headers

    def get_model_schema(
        self,
        model: str,
        *,
        etag: str | None = None,
        timeout: Any = DISCOVERY_TIMEOUT,
    ) -> tuple[dict[str, Any] | None, httpx.Headers]:
        """GET ``{router_base_url}/v2/models/{provider}/{model}/openapi.json``.

        ``getRouterModelInputSchema`` of ``spec/router-openapi.yaml``. With
        ``etag`` the request carries ``If-None-Match``, and a ``304`` — the
        document is unchanged — is a success, returned as a ``None`` body
        rather than raised: it is the answer the caller asked for.

        Raises ``TypeError``/``ValueError`` before any request when ``model``
        is not a ``{provider}/{model}`` id (:func:`parse_model_id`) or ``etag``
        is not a non-empty ASCII string (:func:`model_schema_headers`).
        """
        url = self._p.router_base_url + model_schema_path(model)
        headers = model_schema_headers(etag)
        resp = self.raw_request("GET", url, headers=headers, timeout=timeout)
        return model_schema_answer(self._p, resp, etag), resp.headers


class AsyncComfyLow:
    """Asynchronous protocol bindings — mirrors :class:`ComfyLow`."""

    def __init__(
        self,
        base_url: str,
        api_key: str | None = None,
        *,
        client: httpx.AsyncClient | None = None,
        timeout: float | None = 30.0,
        client_info: str | None = None,
        router_base_url: str = ROUTER_BASE_URL,
        project_id: str | None = None,
    ) -> None:
        self._p = _Prepared(base_url, api_key, client_info, router_base_url, project_id)
        self._own_client = client is None
        self._client = client or httpx.AsyncClient(timeout=timeout, follow_redirects=True)

    # -- configuration (mirrors :class:`ComfyLow`) -------------------------
    @property
    def base_url(self) -> str:
        """Base URL every relative API path is resolved against."""
        return self._p.base_url

    @property
    def safe_base_url(self) -> str:
        """:attr:`base_url` with any userinfo redacted — the form safe to log."""
        return self._p.safe_base_url

    @property
    def router_base_url(self) -> str:
        """Comfy Router's base URL — mirrors :attr:`ComfyLow.router_base_url`."""
        return self._p.router_base_url

    @property
    def safe_router_base_url(self) -> str:
        """:attr:`router_base_url` with any userinfo redacted — safe to log."""
        return self._p.safe_router_base_url

    @property
    def timeout(self) -> httpx.Timeout:
        """The httpx client's default timeout. A per-request ``timeout=`` still wins."""
        return self._client.timeout

    @property
    def authenticated(self) -> bool:
        """Whether a credential is attached — mirrors :attr:`ComfyLow.authenticated`."""
        return bool(self._p.api_key)

    @property
    def project_id(self) -> str | None:
        """Mirrors :attr:`ComfyLow.project_id`."""
        return self._p.project_id

    def __repr__(self) -> str:
        return (
            f"{type(self).__name__}(base_url={self.safe_base_url!r}, "
            f"authenticated={self.authenticated})"
        )

    async def aclose(self) -> None:
        if self._own_client:
            await self._client.aclose()

    async def __aenter__(self) -> AsyncComfyLow:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    async def raw_request(
        self,
        method: str,
        path: str,
        *,
        headers: dict[str, str] | None = None,
        json: Any = None,
        content: Any = None,
        timeout: Any = _UNSET,
    ) -> httpx.Response:
        kw: dict[str, Any] = {}
        if timeout is not _UNSET:
            kw["timeout"] = timeout
        url = self._p.url(path)
        return await self._client.request(
            method,
            url,
            headers=self._p.headers(url, headers),
            json=json,
            content=content,
            **kw,
        )

    @asynccontextmanager
    async def open(
        self,
        method: str,
        path: str,
        *,
        headers: dict[str, str] | None = None,
        json: Any = None,
        content: Any = None,
        timeout: Any = _UNSET,
    ) -> AsyncIterator[httpx.Response]:
        kw: dict[str, Any] = {}
        if timeout is not _UNSET:
            kw["timeout"] = timeout
        url = self._p.url(path)
        async with self._client.stream(
            method,
            url,
            headers=self._p.headers(url, headers),
            json=json,
            content=content,
            **kw,
        ) as resp:
            yield resp

    async def post_assets(
        self,
        file: BinaryIO,
        content_type: str,
        file_path: str,
        *,
        expected_hash: str | None = None,
        tags: list[str] | None = None,
        idempotency_key: str | None = None,
        file_size: int | None = None,
        project_id: str | None = None,
        use_default_project: bool = True,
        timeout: Any = _UNSET,
    ) -> Asset:
        project_headers = self._p.project_headers(project_id, use_default_project)
        if file_size is None:
            file_size = _multipart.file_size_of(file)
        fields: list[tuple[str, str]] = [
            ("content_type", content_type),
            ("file_path", file_path),
        ]
        if expected_hash is not None:
            fields.append(("expected_hash", expected_hash))
        if tags:
            # One part per tag — see the sync ``post_assets`` for why a dict is wrong.
            fields.extend(("tags", t) for t in tags)
        boundary = _new_boundary()
        body, length = _multipart.build_multipart(
            boundary,
            fields=fields,
            file_name=file_path,
            file_obj=file,
            file_content_type=content_type,
            file_size=file_size,
        )
        headers = {"Content-Type": f"multipart/form-data; boundary={boundary}"}
        if length is not None:
            headers["Content-Length"] = str(length)
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        headers.update(project_headers)
        # AsyncClient requires an async-iterable body: build_multipart only ever
        # produces a sync generator (file reads are inherently sync), so bridge
        # it — see _async_multipart_body — instead of handing httpx a sync
        # generator, which raises RuntimeError the moment it tries to send.
        resp = await self.raw_request(
            "POST",
            "/assets",
            headers=headers,
            content=_async_multipart_body(body),
            timeout=timeout,
        )
        data = self._p.parse_or_raise(resp, (200, 201, 202))
        return Asset.model_validate(data)

    async def asset_from_hash(
        self,
        hash: str,
        *,
        file_path: str | None = None,
        tags: list[str] | None = None,
        project_id: str | None = None,
        use_default_project: bool = True,
        timeout: Any = _UNSET,
    ) -> Asset:
        payload: dict[str, Any] = {"hash": hash}
        if file_path is not None:
            payload["file_path"] = file_path
        if tags is not None:
            payload["tags"] = tags
        resp = await self.raw_request(
            "POST",
            "/assets/from-hash",
            headers=self._p.project_headers(project_id, use_default_project),
            json=payload,
            timeout=timeout,
        )
        data = self._p.parse_or_raise(resp, (200, 201))
        return Asset.model_validate(data)

    async def head_asset_by_hash(
        self,
        hash: str,
        *,
        project_id: str | None = None,
        use_default_project: bool = True,
        timeout: Any = _UNSET,
    ) -> bool:
        resp = await self.raw_request(
            "HEAD",
            f"/assets/by-hash/{hash}",
            headers=self._p.project_headers(project_id, use_default_project),
            timeout=timeout,
        )
        if resp.status_code == 200:
            return True
        if resp.status_code == 404:
            return False
        return bool(self._p.parse_or_raise(resp, (200,)))

    async def get_asset(self, asset_id: str, *, timeout: Any = _UNSET) -> Asset:
        resp = await self.raw_request("GET", f"/assets/{asset_id}", timeout=timeout)
        return Asset.model_validate(self._p.parse_or_raise(resp, (200,)))

    async def delete_asset(self, asset_id: str, *, timeout: Any = _UNSET) -> None:
        """DELETE /api/v2/assets/{id} — removes the asset record and its content."""
        resp = await self.raw_request("DELETE", f"/assets/{asset_id}", timeout=timeout)
        self._p.parse_or_raise(resp, (204,))

    @asynccontextmanager
    async def get_asset_content(
        self,
        asset_id: str,
        *,
        range: tuple[int, int] | None = None,
        timeout: Any = _UNSET,
    ) -> AsyncIterator[httpx.Response]:
        headers: dict[str, str] = {}
        if range is not None:
            headers["Range"] = f"bytes={range[0]}-{range[1]}"
        async with self.open(
            "GET", f"/assets/{asset_id}/content", headers=headers, timeout=timeout
        ) as resp:
            if resp.status_code not in (200, 206):
                await resp.aread()
                self._p.parse_or_raise(resp, (200, 206))
            yield resp

    async def get_asset_content_url(
        self, asset_id: str, *, timeout: Any = _UNSET
    ) -> tuple[str, datetime | None]:
        """See the sync ``get_asset_content_url`` for the redirect/inline split."""
        path = f"/assets/{asset_id}/content"
        url = self._p.url(path)
        kw: dict[str, Any] = {}
        if timeout is not _UNSET:
            kw["timeout"] = timeout
        async with self._client.stream(
            "GET", url, headers=self._p.headers(url), follow_redirects=False, **kw
        ) as resp:
            if resp.has_redirect_location:
                location = resp.headers["Location"]
                return location, parse_expiry(location)
            if resp.status_code in (200, 206):
                return url, None
            await resp.aread()
            self._p.parse_or_raise(resp, (200, 206))
        raise AssertionError("unreachable: parse_or_raise always raises for a non-ok status")

    async def get_asset_lineage(
        self, asset_id: str | UUID, *, timeout: Any = _UNSET
    ) -> AssetLineageResponse:
        """Async :meth:`ComfyLow.get_asset_lineage`."""
        path = _lineage_path("assets", "asset_id", asset_id, "lineage")
        resp = await self.raw_request("GET", path, timeout=timeout)
        return AssetLineageResponse.model_validate(self._p.parse_or_raise(resp, (200,)))

    async def get_asset_lineage_sources(
        self,
        asset_id: str | UUID,
        slot_ref: str,
        *,
        cursor: str | None = None,
        limit: int | None = None,
        timeout: Any = _UNSET,
    ) -> AssetLineageSourcesResponse:
        """Async :meth:`ComfyLow.get_asset_lineage_sources`."""
        path = _lineage_sources_path(asset_id, slot_ref, cursor=cursor, limit=limit)
        resp = await self.raw_request("GET", path, timeout=timeout)
        return AssetLineageSourcesResponse.model_validate(self._p.parse_or_raise(resp, (200,)))

    async def post_jobs(
        self,
        workflow: dict[str, Any],
        *,
        idempotency_key: str | None = None,
        extra_data: dict[str, Any] | None = None,
        metadata: Mapping[str, str] | None = None,
        project_id: str | None = None,
        timeout: Any = _UNSET,
    ) -> Job:
        """POST /api/v2/jobs — see the sync ``post_jobs`` for ``extra_data`` and ``metadata``."""
        headers = self._p.project_headers(project_id)
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        resp = await self.raw_request(
            "POST",
            "/jobs",
            headers=headers,
            json=_jobs_body(workflow, extra_data, metadata),
            timeout=timeout,
        )
        data = self._p.parse_or_raise(resp, (201,))
        return _job(data)

    async def list_jobs(
        self,
        *,
        metadata: Mapping[str, str] | None = None,
        limit: int | None = None,
        cursor: str | None = None,
        timeout: Any = _UNSET,
    ) -> dict[str, Any]:
        """GET /api/v2/jobs — see the sync ``list_jobs``."""
        path = _jobs_list_path(metadata=metadata, limit=limit, cursor=cursor)
        resp = await self.raw_request("GET", path, timeout=timeout)
        return self._p.parse_or_raise(resp, (200,))

    async def get_job(self, job_id_or_url: str, *, timeout: Any = _UNSET) -> Job:
        path = job_id_or_url if _looks_like_path(job_id_or_url) else f"/jobs/{job_id_or_url}"
        resp = await self.raw_request("GET", path, timeout=timeout)
        return _job(self._p.parse_or_raise(resp, (200,)))

    async def get_job_logs(self, job_id_or_url: str, *, timeout: Any = _UNSET) -> JobLogs | None:
        """Async :meth:`ComfyLow.get_job_logs`."""
        path = job_id_or_url if _looks_like_path(job_id_or_url) else f"/jobs/{job_id_or_url}/logs"
        resp = await self.raw_request("GET", path, timeout=timeout)
        if resp.status_code == 204:
            return None
        return JobLogs.model_validate(self._p.parse_or_raise(resp, (200,)))

    async def get_job_events(
        self, job_id_or_url: str, *, timeout: Any = _UNSET
    ) -> AsyncGenerator[RawEvent, None]:
        # Read-idle timeout by default (see the sync get_job_events); a stalled
        # connection raises so comfy_sdk falls back to poll/reconnect.
        path = job_id_or_url if _looks_like_path(job_id_or_url) else f"/jobs/{job_id_or_url}/events"
        headers = {"Accept": "text/event-stream"}
        decoder = SSEDecoder()
        eff_timeout = _SSE_IDLE_TIMEOUT if timeout is _UNSET else timeout
        async with self.open("GET", path, headers=headers, timeout=eff_timeout) as resp:
            if resp.status_code != 200:
                await resp.aread()
                self._p.parse_or_raise(resp, (200,))
            async for line in resp.aiter_lines():
                for event in decoder.push(line):
                    yield event

    async def cancel_job(self, job_id_or_url: str, *, timeout: Any = _UNSET) -> Job:
        path = job_id_or_url if _looks_like_path(job_id_or_url) else f"/jobs/{job_id_or_url}/cancel"
        resp = await self.raw_request("POST", path, timeout=timeout)
        return _job(self._p.parse_or_raise(resp, (200,)))

    async def get_job_workflow(
        self, job_id_or_url: str, *, timeout: Any = _UNSET
    ) -> JobWorkflowResponse:
        """Async :meth:`ComfyLow.get_job_workflow`."""
        path = (
            job_id_or_url if _looks_like_path(job_id_or_url) else f"/jobs/{job_id_or_url}/workflow"
        )
        resp = await self.raw_request("GET", path, timeout=timeout)
        return JobWorkflowResponse.model_validate(self._p.parse_or_raise(resp, (200,)))

    async def get_job_inputs(
        self, job_id: str | UUID, *, timeout: Any = _UNSET
    ) -> JobInputsResponse:
        """Async :meth:`ComfyLow.get_job_inputs`."""
        path = _lineage_path("jobs", "job_id", job_id, "inputs")
        resp = await self.raw_request("GET", path, timeout=timeout)
        return JobInputsResponse.model_validate(self._p.parse_or_raise(resp, (200,)))

    # -- projects (preview; mirrors :class:`ComfyLow`) ----------------------
    async def list_projects(self, *, timeout: Any = _UNSET) -> dict[str, Any]:
        resp = await self.raw_request("GET", _PROJECTS_PATH, timeout=timeout)
        return self._p.parse_or_raise(resp, (200,))

    async def create_project(
        self, name: str, *, description: str | None = None, timeout: Any = _UNSET
    ) -> dict[str, Any]:
        resp = await self.raw_request(
            "POST", _PROJECTS_PATH, json=_project_body(name, description), timeout=timeout
        )
        return self._p.parse_or_raise(resp, (200, 201))

    async def get_project(self, project_id: str, *, timeout: Any = _UNSET) -> dict[str, Any]:
        resp = await self.raw_request("GET", _project_path(project_id), timeout=timeout)
        return self._p.parse_or_raise(resp, (200,))

    async def list_project_members(
        self, project_id: str, *, timeout: Any = _UNSET
    ) -> dict[str, Any]:
        resp = await self.raw_request("GET", _project_path(project_id, "members"), timeout=timeout)
        return self._p.parse_or_raise(resp, (200,))

    async def put_project_member(
        self, project_id: str, user_id: str, role: str, *, timeout: Any = _UNSET
    ) -> dict[str, Any]:
        path = _member_path(project_id, user_id)
        resp = await self.raw_request("PUT", path, json=_role_body(role), timeout=timeout)
        return self._p.parse_or_raise(resp, (200, 201))

    async def delete_project_member(
        self, project_id: str, user_id: str, *, timeout: Any = _UNSET
    ) -> None:
        resp = await self.raw_request("DELETE", _member_path(project_id, user_id), timeout=timeout)
        self._p.parse_or_raise(resp, (200, 204))

    # -- models -----------------------------------------------------------
    async def post_model_run(
        self,
        model: str,
        arguments: Mapping[str, Any],
        *,
        idempotency_key: str | None = None,
        model_provider: str | None = None,
        strict_mode: bool | None = None,
        fallback_provider: bool | str | None = None,
        respond_async: bool = False,
        timeout: Any = MODEL_RUN_TIMEOUT,
    ) -> tuple[dict[str, Any] | BinaryResult | RunHandoff, Mapping[str, str]]:
        """Async :meth:`ComfyLow.post_model_run` — same ``dict | BinaryResult`` body."""
        path, body, headers = model_run_request(
            model,
            arguments,
            idempotency_key,
            model_provider=model_provider,
            strict_mode=strict_mode,
            fallback_provider=fallback_provider,
            respond_async=respond_async,
        )
        url = self._p.router_base_url + path
        resp = await self.raw_request("POST", url, headers=headers, json=body, timeout=timeout)
        return self._p.parse_run_outcome(resp), resp.headers

    async def post_model_estimate(
        self,
        model: str,
        arguments: Mapping[str, Any],
        *,
        model_provider: str | None = None,
        timeout: Any = _UNSET,
    ) -> tuple[dict[str, Any], httpx.Headers]:
        """Async :meth:`ComfyLow.post_model_estimate`."""
        path, body = model_estimate_request(model, arguments, model_provider=model_provider)
        url = self._p.router_base_url + path
        resp = await self.raw_request("POST", url, json=body, timeout=timeout)
        return self._p.parse_or_raise(resp, (200,)), resp.headers

    # -- models: the queued form ------------------------------------------
    async def post_model_submit(
        self,
        model: str,
        arguments: Mapping[str, Any],
        *,
        idempotency_key: str | None = None,
        timeout: Any = _UNSET,
    ) -> tuple[dict[str, Any], httpx.Headers]:
        """Async :meth:`ComfyLow.post_model_submit`."""
        path, body, headers = model_submit_request(model, arguments, idempotency_key)
        url = self._p.router_base_url + path
        resp = await self.raw_request("POST", url, headers=headers, json=body, timeout=timeout)
        return self._p.parse_or_raise(resp, (200, 201, 202)), resp.headers

    async def get_model_request_status(
        self, model: str, request_id: str, *, timeout: Any = _UNSET
    ) -> tuple[dict[str, Any], httpx.Headers]:
        """Async :meth:`ComfyLow.get_model_request_status`."""
        url = self._p.router_base_url + model_request_path(
            model, request_id, _MODEL_REQUEST_STATUS_PATH_TEMPLATE
        )
        resp = await self.raw_request("GET", url, timeout=timeout)
        return self._p.parse_or_raise(resp, (200,)), resp.headers

    async def get_model_request_result(
        self, model: str, request_id: str, *, timeout: Any = _UNSET
    ) -> tuple[dict[str, Any] | BinaryResult, httpx.Headers]:
        """Async :meth:`ComfyLow.get_model_request_result`."""
        url = self._p.router_base_url + model_request_path(
            model, request_id, _MODEL_REQUEST_PATH_TEMPLATE
        )
        resp = await self.raw_request("GET", url, timeout=timeout)
        return self._p.parse_run_result(resp, (200,)), resp.headers

    async def put_model_request_cancel(
        self, model: str, request_id: str, *, timeout: Any = _UNSET
    ) -> tuple[dict[str, Any], httpx.Headers]:
        """Async :meth:`ComfyLow.put_model_request_cancel`."""
        url = self._p.router_base_url + model_request_path(
            model, request_id, _MODEL_REQUEST_CANCEL_PATH_TEMPLATE
        )
        resp = await self.raw_request("PUT", url, timeout=timeout)
        return self._p.parse_router_cancel(resp, request_id), resp.headers

    # -- models: discovery ------------------------------------------------
    async def get_model_catalog(
        self,
        *,
        cursor: str | None = None,
        limit: int | None = None,
        timeout: Any = DISCOVERY_TIMEOUT,
    ) -> tuple[dict[str, Any], httpx.Headers]:
        """Async :meth:`ComfyLow.get_model_catalog`."""
        url = self._p.router_base_url + model_catalog_path(cursor, limit)
        resp = await self.raw_request("GET", url, timeout=timeout)
        return self._p.parse_or_raise(resp, (200,)), resp.headers

    async def get_model_schema(
        self,
        model: str,
        *,
        etag: str | None = None,
        timeout: Any = DISCOVERY_TIMEOUT,
    ) -> tuple[dict[str, Any] | None, httpx.Headers]:
        """Async :meth:`ComfyLow.get_model_schema` — a ``304`` is a ``None`` body."""
        url = self._p.router_base_url + model_schema_path(model)
        headers = model_schema_headers(etag)
        resp = await self.raw_request("GET", url, headers=headers, timeout=timeout)
        return model_schema_answer(self._p, resp, etag), resp.headers


def _looks_like_path(s: str) -> bool:
    return s.startswith("http") or s.startswith("/")


__all__ = ["ComfyLow", "AsyncComfyLow", "ApiError", "BinaryResult", "RunHandoff"]
