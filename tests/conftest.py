"""A stdlib-only stub of the Comfy API v2 server, run in a background thread.

Keeps the SDK's own test suite independent of a real v2 server or proxy. Each
test configures ``server.state`` to drive a specific scenario (dedup hit, hash
mismatch, queue-full-then-ok, SSE reconnect, ...); the ``server`` fixture points
the SDK at the stub by setting ``COMFY_BASE_URL`` *and*
``COMFY_ROUTER_BASE_URL``.

Both, because the SDK speaks to two surfaces: the ``/api/v2`` deployment (jobs,
assets) and Comfy Router (``/v2/models/{provider}/{model}``), which is a
different host in production. This one stub answers three route families — the
``/api/v2`` paths, the awaited model run, and the queued model routes under
``.../requests`` — so a test that exercises any of them gets a single server
— while a test that is *about*
the two being separate points ``COMFY_ROUTER_BASE_URL`` at ``second_server``.
"""

from __future__ import annotations

import json
import re
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

import pytest

from comfy_sdk import API_KEY_ENV_VAR, BASE_URL_ENV_VAR, ROUTER_BASE_URL_ENV_VAR


@dataclass
class ServerState:
    # Blobs the platform "already has" (for the dedup fast-path).
    known_hashes: set[str] = field(default_factory=set)
    # The authoritative server-side hash returned for uploads.
    server_hash: str = "blake3:" + "ab" * 32
    # If set, POST /assets rejects with 409 hash_mismatch.
    reject_hash_mismatch: bool = False
    # Bytes served by GET /assets/{id}/content.
    content_bytes: bytes = b"\x89PNG-stub-output-bytes-0123456789"
    # Require an Authorization header (Cloud/serverless).
    require_auth: bool = False
    # When set, every authenticated GET/POST/PUT/DELETE answers 403
    # `sso_required` (HEAD is unaffected: it has no body to carry it) — the
    # gateway's refusal of a personal key whose account an SSO organization
    # holds. `{"organization_id": "org_..."}` sends the org beside `code`
    # inside `error`; `{"organization_id": None}` omits it, as the gateway does
    # when it does not know the org. (Named after the TypeScript stub's
    # `ssoRequired` knob so the two stubs stay scenario-for-scenario.)
    sso_required: dict | None = None
    # POST /jobs returns 429 queue_full this many times before succeeding.
    queue_full_times: int = 0
    # Like `queue_full_times`, but the 429 carries no Retry-After header at
    # all — the bare-`queue_full` path, which retries using the client's
    # default pause rather than a server-given delay.
    queue_full_times_no_retry_after: int = 0
    # POST /jobs answers 429 queue_full with this literal Retry-After header
    # value once, then succeeds — for a test to send an out-of-range value
    # (e.g. a huge number, to prove the client clamps to its retry budget,
    # or a negative one, to prove a malformed header doesn't crash the
    # sync loop or busy-loop the async one).
    queue_full_retry_after_header: str | None = None
    # POST /jobs returns a 429 naming a code OTHER than `queue_full` (with a
    # Retry-After header) this many times before succeeding — the contract
    # disambiguates a retryable 429 by status + Retry-After, not by `code`
    # (e.g. `deployment_not_ready` on a serverless cold start).
    retryable_429_times: int = 0
    retryable_429_code: str = "deployment_not_ready"
    # POST /jobs returns this error envelope (status, code) instead of 201.
    job_error: tuple[int, str] | None = None
    # The message that envelope carries; None means a generic one.
    job_error_message: str | None = None
    # The `metadata` every job answer reports (GET /jobs/{id}, the cancel, and
    # the submit, which otherwise echoes what was sent), served exactly as
    # given, so a test can send a shape the SDK did not ask for. None omits the
    # field, as the server does for a job with no labels.
    job_metadata: Any = None
    # GET /jobs (the list): one entry per page, each a list of list items, or
    # None for a page with no `jobs` key at all. Page i carries `next_cursor`
    # "page-{i+1}" unless it is the last.
    job_list_pages: list[list[dict[str, Any]] | None] = field(default_factory=lambda: [[]])
    # GET /jobs answers 200 with this JSON body, exactly as given, instead of a
    # page built from job_list_pages; None serves the pages.
    job_list_body: Any = None
    # GET /jobs answers this (status, code, message) instead of a page.
    job_list_error: tuple[int, str, str] | None = None
    # GET /jobs answers 429 `rate_limited` with `Retry-After:
    # job_list_retry_after` (no header when None) to the requests at these
    # 0-based arrival indexes.
    job_list_429_at: set[int] = field(default_factory=set)
    job_list_retry_after: str | None = "0"
    # GET /jobs answers the request at each 0-based arrival index with this
    # `next_cursor`, exactly as given, instead of the page's own.
    job_list_next_cursor_at: dict[int, Any] = field(default_factory=dict)
    # The raw path (with query) and the parsed query string of every GET /jobs,
    # in arrival order.
    job_list_paths: list[str] = field(default_factory=list)
    job_list_queries: list[dict[str, list[str]]] = field(default_factory=list)
    # GET /jobs/{id} answers 404 job_not_found instead of the job.
    job_not_found: bool = False
    # GET /jobs/{id}/events answers this (status, code) instead of connecting.
    events_error: tuple[int, str] | None = None
    # Number of GET /jobs/{id} polls before the job reports succeeded.
    polls_to_succeed: int = 1
    # Terminal status the job reaches.
    terminal_status: str = "succeeded"
    # The `error` object every job answer reports while its status is `failed`
    # (the poll, the submit and cancel snapshots). The stream's own status frame
    # never carries it: the contract's `StatusEvent` declares only `status` and
    # `queue_position`. `None` is a failed job with no error detail.
    job_failure: dict[str, Any] | None = None
    # Status the POST /jobs and POST /jobs/{id}/cancel snapshots report.
    submit_status: str = "queued"
    cancel_status: str = "canceling"
    # GET /jobs/{id}/logs answers 200 with this body, or 204 when `None`, with
    # `No-Log-Reason` set to `job_logs_no_reason` when that is given.
    job_logs: dict[str, Any] | None = None
    job_logs_no_reason: str | None = None
    # Every path GET /jobs/{id}/logs was asked for, in arrival order.
    job_logs_paths: list[str] = field(default_factory=list)
    # SSE behavior: "reconnect" drops the first stream before terminal;
    # "stall" sends a couple frames then holds the connection open, silent
    # (a "zombie": no terminal, no close) for `stall_seconds`; "drop" answers
    # every connection 200 and closes it without a terminal — with no frames,
    # or with the on-connect status/progress snapshot if `sse_drop_snapshot` —
    # and the connection numbered `sse_hold_on_connect` (if set) holds open for
    # `sse_hold_seconds` before closing.
    sse_mode: str = "normal"
    sse_drop_snapshot: bool = False
    sse_hold_on_connect: int | None = None
    sse_hold_seconds: float = 0.0
    stall_seconds: float = 2.0
    # GET /jobs/{id}/events answers 501 not_implemented — a surface without SSE.
    events_not_implemented: bool = False
    # When set, GET /jobs/{id}/events sends one `running` status frame and then
    # the terminal `error` frame carrying this code, and closes — the server
    # ending the stream for a reason other than the job finishing.
    sse_error_frame_code: str | None = None
    # If set, GET /assets/{id}/content responds 302 to this URL instead of
    # serving bytes directly (simulates a signed-URL redirect to another host).
    redirect_content_to: str | None = None
    # Outputs a succeeded job reports; None means the single default `_OUTPUT`.
    # Set to a list of output dicts (see `_output_json`) to test a job with
    # multiple outputs, each backed by a distinct asset id.
    job_outputs: list[dict] | None = None
    # GET /jobs/{id}/workflow response. `job_workflow_not_found=True` answers
    # 404 job_not_found instead, for the missing-job path.
    job_workflow_graph: dict[str, Any] = field(
        default_factory=lambda: {"3": {"class_type": "KSampler", "inputs": {}}}
    )
    job_workflow_format: str = "api"
    job_workflow_not_found: bool = False
    # The lineage reads (GET /assets/{id}/lineage[/sources], GET /jobs/{id}/inputs)
    # answer 200 with this body, or with this (status, code) when it is set.
    lineage_body: dict[str, Any] = field(default_factory=dict)
    lineage_error: tuple[int, str] | None = None
    lineage_paths: list[str] = field(default_factory=list)

    # --- POST /v2/models/{provider}/{model} (the awaited model run) ---
    # The provider's native payload the run resolves to. Deliberately not a
    # Comfy-shaped envelope: the SDK must hand it back untouched.
    model_run_result: dict[str, Any] = field(
        default_factory=lambda: {
            "images": [{"url": "http://example.invalid/gen.png", "width": 1024, "height": 1024}],
            "seed": 42,
            "timings": {"inference": 3.5},
        }
    )
    # Seconds the run holds the connection before answering — stands in for a
    # generation the server polls internally, so a client whose timeout is too
    # short aborts a healthy run.
    model_run_delay: float = 0.0
    # (status, code) answered instead of the result.
    model_run_error: tuple[int, str] | None = None
    # A model run fails this many times before serving the result — the
    # transient-failure-then-success path a retry policy exists for. Decremented
    # per request, and checked *before* `model_run_error`, which is the
    # permanent-failure knob.
    model_run_fail_times: int = 0
    # (status, code) each of those transient failures answers with.
    model_run_transient_error: tuple[int, str] = (503, "internal_error")
    # Status code for a successful run (201 exercises the created-shaped path).
    model_run_status: int = 200
    # Answer a successful run with a body that is not JSON at all — a proxy
    # interstitial served under a 200, a response truncated mid-stream. The
    # generation ran and was billed; only the result is unreadable.
    model_run_undecodable_body: bool = False
    # The Content-Type that undecodable body is served under. `application/json`
    # by default, because that is the case that is still an ERROR: the response
    # promised a JSON document and did not deliver one. Point it at `text/html`
    # and the same body is instead a success carrying non-JSON bytes, which is
    # what the run route's `*/*` branch says to do with it — the SDK cannot tell
    # a proxy's interstitial from a partner's native text output, and on this
    # route the contract says the body is the partner's.
    model_run_undecodable_content_type: str = "application/json"
    # Answer a successful run with these raw bytes under
    # `model_run_binary_content_type` instead of `model_run_result` as JSON —
    # the ElevenLabs-shaped direct-return binary 200. `None` serves JSON.
    model_run_binary_body: bytes | None = None
    # Content-Type for `model_run_binary_body`. `None` sends no Content-Type
    # header at all, which is the header-stripping-intermediary case.
    model_run_binary_content_type: str | None = "audio/mpeg"
    # Model the deployment `retry_possibly_in_flight` exists for: one that
    # *replays* a repeated Idempotency-Key rather than rejecting it, so a key
    # is released rather than claimed when a request fails 5xx. Default False
    # is the vendored contract (reject-on-duplicate, no replay), under which a
    # same-key retry after a 5xx can only come back 422.
    model_run_replays_idempotency_key: bool = False
    # The stronger property the flag above does *not* model: the generation ran
    # to completion server side and only the *response* was lost (the
    # `deadline_exceeded` 504 the replay contract is written for). With this on,
    # a failed run whose outcome is unknown records its result against the key,
    # and a later request presenting that key is answered with the recorded
    # result — without running the model again. Kept separate because the flag
    # above only releases the key: on its own it lets a same-key resend *re-run*
    # the model, which is the double charge, not the replay.
    model_run_replays_lost_result: bool = False
    # The narrower carry the router contract describes for `deadline_exceeded`:
    # the reservation survives the 504 with a handle to the generation stamped
    # on it, so the SAME key presented again *collects* that generation instead
    # of being rejected 422. Only the 504 behaves that way — every other 5xx
    # still claims the key — which is what makes this distinct from
    # `model_run_replays_idempotency_key`, the whole-deployment replay the
    # `retry_possibly_in_flight` opt-in exists for.
    model_run_collects_after_deadline: bool = False
    # Seconds sent as Retry-After alongside `model_run_error` /
    # `model_run_transient_error`, for the failures the policy is allowed to
    # pace itself against (a 429, a `deadline_exceeded` 504, an in-progress
    # 409). `None` sends no header at all, which is the same failure the policy
    # must *not* retry.
    model_run_retry_after: str | None = None
    # Sent as X-Comfy-Request-Id on a model run's answer, success or failure —
    # Router stamps it on both, and `BinaryResult.request_id` is read off a
    # success. `None` sends no header, which is the response an intermediary
    # that never reached the router gives.
    model_run_request_id: str | None = None
    # Extra response headers stamped on a SUCCESSFUL model run, for the
    # disclosure headers the body cannot carry (X-Comfy-Credits-Used,
    # X-Comfy-Router-Fallback-Provider, ...). Empty by default, because Router
    # sends none of them on an ordinary run and "absent" is a case the SDK has
    # to get right in its own name. Applied to a replayed 200 as well as a
    # fresh one -- a replay carries `Idempotent-Replayed` on top of these
    # rather than instead of them.
    model_run_response_headers: dict[str, str] = field(default_factory=dict)
    # Answer a repeated model-run key with the v2 jobs rule (422
    # idempotency_key_reuse) instead of the router contract's replay-or-409.
    # Default False: the run route's vendored contract answers a consumed,
    # non-replayable key 409 invalid_input in Router's own shape. True models
    # the deployment `COMFY_ROUTER_BASE_URL` can name that applies the v2 rule.
    model_run_v2_key_rule: bool = False
    # Answer model-run failures in Router's own error shape -- the coarse bucket
    # on `X-Comfy-Error-Type` plus a `{detail, error_type}` body -- instead of
    # the v2 `{error: {code, message}}` envelope. The model-run route is
    # fronted by Router, so this is the shape a real deployment's 504 arrives
    # in, and the bucket-keyed collect rule has to read it.
    model_run_router_error_shape: bool = False
    # The human-readable string a failed run answers with, in place of the
    # generated `model run error <code>`. Exists so a test can send the kind of
    # string a server, a proxy or a provider actually can -- one carrying
    # control characters, escape sequences or kilobytes of padding -- and watch
    # what the SDK hands a caller after the whole parse chain has run on it.
    model_run_error_detail: str | None = None
    # Answer the model run with Router's *per-field* validation failure: a
    # `422` whose body is `{"detail": [...]}` -- this list, verbatim -- with the
    # coarse bucket on `X-Comfy-Error-Type` and no `error_type` in the body,
    # which is the one error shape Router sends that carries no bucket of its
    # own. Set to a list to enable; `None` leaves the run alone. Checked before
    # the other failure knobs, since it describes the whole response rather
    # than a (status, code) pair the shared `fail()` helper can render.
    model_run_validation_detail: list[Any] | None = None
    # The bucket sent on `X-Comfy-Error-Type` alongside it.
    model_run_validation_error_type: str = "invalid_input"
    # The queue handoff: a run that sends `Prefer: respond-async` is answered
    # 202 with a queue handle (addressing `queue_request_id`, so the queued
    # status/result knobs below drive the poll) instead of the finished 200.
    # Off models a deployment with the handoff flag off, or a model not on its
    # allowlist: the preference is ignored and the run answers 200 as always.
    model_run_handoff: bool = False
    # Whether that 202 echoes `Preference-Applied: respond-async`. False is a
    # 202 that does not say it is the handoff the caller asked for.
    model_run_handoff_preference_applied: bool = True

    # --- model discovery: GET /v2/models and .../openapi.json ---
    # Catalog pages keyed by the `cursor` that fetches them (`None` is the first
    # page). Each value is the whole response body, so a test states the
    # paging facts (`has_more`, `next_cursor`, `limit`) it is about.
    catalog_pages: dict[str | None, dict[str, Any]] = field(
        default_factory=lambda: {
            None: {
                "data": [
                    {
                        "id": "bfl/flux-2-pro",
                        "provider": "bfl",
                        "model": "flux-2-pro",
                        "billing": {"charges_on_policy_rejection": "unknown"},
                    }
                ],
                "has_more": False,
                "next_cursor": None,
                "limit": 20,
            }
        }
    )
    # (status, code) answered instead of a catalog page.
    catalog_error: tuple[int, str] | None = None
    # Catalog requests answered 429 rate_limited (Retry-After: 1) before one is
    # served — the transient path the client's retry policy rides out.
    catalog_fail_times: int = 0
    # Every catalog request's decoded query, in arrival order.
    catalog_queries: list[dict[str, list[str]]] = field(default_factory=list)
    # The document `.../openapi.json` serves, and the ETag it is served under.
    schema_document: dict[str, Any] = field(
        default_factory=lambda: {"openapi": "3.1.0", "info": {"title": "bfl/flux-2-pro"}}
    )
    schema_etag: str = '"schema-v1"'
    # Models the schema route knows; any other id answers 404 model_not_found.
    schema_models: set[str] = field(default_factory=lambda: {"bfl/flux-2-pro"})
    # (status, code) answered instead of the document, for every model.
    schema_error: tuple[int, str] | None = None
    # Raw request path and If-None-Match of every schema request.
    schema_paths: list[str] = field(default_factory=list)
    schema_if_none_match: list[str | None] = field(default_factory=list)
    # The `X-Comfy-Request-Id` both discovery routes stamp on their answers.
    discovery_request_id: str = "req_discovery_01"

    # --- the pre-flight cost estimate (POST .../estimate) ---
    # The RouterCostEstimate body a successful estimate answers with, sent
    # verbatim — so a test can send a shape the SDK did not ask for (a
    # malformed one included).
    estimate_result: dict[str, Any] = field(
        default_factory=lambda: {
            "source": "exact",
            "currency": "USD",
            "amount": "0.04",
            "amount_cents": 4.0,
            "credits": 8.44,
            "provider": "bfl",
            "model": "bfl/flux-2-pro",
            "pricing_as_of": "2026-01-01T00:00:00Z",
        }
    )
    # The `X-Comfy-Request-Id` stamped on a 200.
    estimate_request_id: str = "req_estimate_01"
    # Status code for a successful estimate.
    estimate_status: int = 200
    # (status, code) answered instead of a quote — permanent, in Router's own
    # error shape (the bucket on `X-Comfy-Error-Type`, a `{detail, error_type}`
    # body): the estimate route is fronted by Router like the run route, never
    # by the v2 `{error: {code, message}}` envelope.
    estimate_error: tuple[int, str] | None = None
    # The human-readable string that error answers with; None sends a generic
    # one.
    estimate_error_message: str | None = None
    # Estimates that fail transiently before one succeeds, and the (status,
    # code, Retry-After) each answers with — proves a retried estimate costs
    # nothing extra, since nothing about the route charges or dispatches.
    estimate_fail_times: int = 0
    estimate_transient_error: tuple[int, str] = (503, "service_unavailable")
    estimate_transient_retry_after: str | None = "1"
    # Router's per-field validation failure: a `422` whose body is
    # `{"detail": [...]}`, this list verbatim, with the coarse bucket on
    # `X-Comfy-Error-Type` and no `error_type` in the body — the same shape
    # `model_run_validation_detail` models for the run route, since the spec
    # says this is the identical `422` a bad body gets on either route. `None`
    # leaves the estimate alone; checked before the other failure knobs.
    estimate_validation_detail: list[Any] | None = None
    estimate_validation_error_type: str = "invalid_input"
    # Every estimate request's provider, model, raw path, decoded query and
    # body, in arrival order — so a test can assert what was actually sent.
    estimate_count: int = 0
    last_estimate_provider: str | None = None
    last_estimate_model: str | None = None
    last_estimate_path: str | None = None
    last_estimate_query: dict[str, list[str]] = field(default_factory=dict)
    last_estimate_body: dict[str, Any] | None = None
    # Whatever `Idempotency-Key` arrived on the request, verbatim — the route
    # reserves none, so this is expected to always be `None`.
    last_estimate_idempotency_key: str | None = None

    # --- the queued model surface (submit / status / result / cancel) ---
    # POST .../requests answers this status with a body naming a request id.
    queue_submit_status: int = 200
    # (status, code) answered instead of accepting the submit — permanent.
    queue_submit_error: tuple[int, str] | None = None
    # Submits that fail transiently before one is accepted, and the (status,
    # code) each answers with. Checked *before* `queue_submit_error`, exactly as
    # `model_run_fail_times` is checked before `model_run_error`.
    queue_submit_fail_times: int = 0
    queue_submit_transient_error: tuple[int, str] = (429, "rate_limited")
    queue_submit_transient_retry_after: str | None = "1"
    # Answer the submit with a body carrying no `request_id` at all — accepted
    # work the caller has no way to reach.
    queue_submit_omits_request_id: bool = False
    # The 201's `estimate` object, sent verbatim (so a test can send a malformed
    # one). None omits the field, as Router does on an idempotent replay or
    # with the cost estimate off for the caller.
    queue_submit_estimate: Any = None
    # `X-Comfy-Router-Dropped-Params` on the 201, verbatim; None sends no header.
    queue_submit_dropped_params: str | None = None
    # Extra members of the body of a `queue_submit_error` refusal.
    queue_submit_error_body: dict[str, Any] = field(default_factory=dict)
    # The id the queue hands back, and the one every later route answers for.
    queue_request_id: str = "req_stub_01"
    # Sent as `X-Comfy-Request-Id` on the queue result route's 200 — a real
    # Router stamps one on every response, distinct from the run request's.
    queue_result_request_id: str | None = None
    # Status polls that report a non-terminal state before the request reaches
    # COMPLETED. 0 means the very first poll is already complete.
    queue_polls_to_complete: int = 2
    # Non-terminal status reported by those polls, and the queue position they
    # report (decremented per poll, floored at 0).
    queue_pending_status: str = "IN_QUEUE"
    queue_start_position: int = 2
    # Sent as Retry-After on every *successful* status poll — the server naming
    # its own poll pace, which the SDK honours over its local backoff.
    queue_status_retry_after: str | None = None
    # (status, code) answered by every status poll instead of the queue state
    # — the permanent-failure knob.
    queue_status_error: tuple[int, str] | None = None
    # Status polls that fail transiently before answering normally, and the
    # (status, code) each of those answers with. Checked *before*
    # `queue_status_error`, exactly as `model_run_fail_times` is.
    queue_status_fail_times: int = 0
    # Seconds a status poll holds the connection before answering — a stalled
    # read, so a test can tell whether the poll carried an HTTP timeout.
    queue_status_delay: float = 0.0
    queue_result_delay: float = 0.0
    queue_status_transient_error: tuple[int, str] = (429, "rate_limited")
    # Retry-After sent alongside a transient status failure.
    queue_status_transient_retry_after: str | None = "1"
    # `error_type` carried by the COMPLETED status — how the server reports a
    # failed or cancelled request. `None` is the ordinary success path.
    queue_error_type: str | None = None
    # Extra fields on a completed status body (an output save's outcome, say).
    queue_status_extra: dict[str, Any] = field(default_factory=dict)
    queue_error_detail: str | None = "the model refused the request"
    # `error_type` carried by the *result* body only, with the status reporting
    # a clean completion — the other half of "a 200 is not a success".
    queue_result_error_type: str | None = None
    queue_result_unavailable: bool = False
    # Extra keys merged into the served result payload — for the case where the
    # provider's OWN native output happens to carry a field the queue envelope
    # also uses (`error_type`), with no queue envelope around it.
    queue_result_extra: dict[str, Any] = field(default_factory=dict)
    # The provider's native payload served by GET .../requests/{id}.
    queue_result: dict[str, Any] = field(
        default_factory=lambda: {
            "images": [{"url": "http://example.invalid/queued.png"}],
            "seed": 7,
        }
    )
    # Answer a completed result with these raw bytes under
    # `queue_result_binary_content_type` instead of `queue_result` as JSON —
    # the queued sibling of `model_run_binary_body`. `None` serves JSON.
    queue_result_binary_body: bytes | None = None
    # Content-Type for `queue_result_binary_body`. `None` sends no Content-Type
    # header at all, which is the header-stripping-intermediary case.
    queue_result_binary_content_type: str | None = "audio/mpeg"
    # Status code for the cancel response; 204 exercises the empty-body path.
    queue_cancel_status: int = 200
    # Cancels that answer a transient failure (status, code) before one is
    # accepted — for proving the cleanup cancel after a timeout does not ride
    # the client's retry policy.
    queue_cancel_fail_times: int = 0
    queue_cancel_transient_error: tuple[int, str] = (429, "rate_limited")
    queue_cancel_transient_retry_after: str | None = "1"
    # When set, the result read answers this JSON document verbatim instead of
    # `queue_result` — for a provider whose native output is not an object.
    queue_result_raw: Any = None
    # The status read answers a body naming no `status` at all.
    queue_status_omits_status: bool = False
    # When set, a cancel is REFUSED with this (status, body) instead of being
    # accepted -- the shape the route declines in, which is neither of the two
    # the error reader already knows: no `X-Comfy-Error-Type` header, no
    # `error_type` in the body, and no v2 `{error: {code}}` envelope either.
    # Just a status and a queue `status` value. The default models a cancel
    # that arrived after the work finished.
    queue_cancel_refusal: tuple[int, dict[str, Any]] | None = None
    # The bucket a cancelled request's completion carries.
    queue_cancel_error_type: str = "client_disconnected"
    # Set by a cancel; makes every later status poll report the cancellation.
    queue_canceled: bool = False

    # --- counters the tests assert on ---
    upload_count: int = 0
    from_hash_count: int = 0
    head_count: int = 0
    delete_count: int = 0
    deleted_assets: set[str] = field(default_factory=set)
    job_poll_count: int = 0
    events_connect_count: int = 0
    submit_count: int = 0
    last_workflow: dict[str, Any] | None = None
    # The full POST /jobs body (so a test can assert `extra_data` is present
    # with the right value, or absent entirely, without touching last_workflow).
    last_jobs_body: dict[str, Any] | None = None
    # Idempotency-Key -> job id of the first (accepted) request, so a reuse of
    # the same key can be detected and rejected (single-use, no replay).
    idempotency: dict[str, str] = field(default_factory=dict)
    # Every Idempotency-Key seen on POST /jobs, in arrival order (`None`
    # records a submit that arrived without the header at all). Distinct from
    # `idempotency`, which only records the keys an *accepted* request claimed
    # — a test about a failed submit needs the key the server actually saw.
    jobs_idempotency_keys: list[str | None] = field(default_factory=list)
    # Raw bytes of the last POST /assets multipart body (so tests can inspect
    # the parts actually sent — e.g. how many `tags` fields were included).
    last_upload_body: bytes = b""
    # Authorization header seen on the most recent request (any method).
    # `None` before any request; `""` if a request arrived without one.
    last_auth_header: str | None = None
    last_user_agent: str | None = None
    # X-Comfy-Project-ID on the most recent request (any method, HEAD
    # included): `None` before any request or when the header was absent.
    last_project_header: str | None = None
    # (method, path, X-Comfy-Project-ID or None) for every request, in order.
    project_headers: list[tuple[str, str, str | None]] = field(default_factory=list)
    # Every /api/v2/projects* request as (method, raw path, parsed JSON body).
    project_requests: list[tuple[str, str, Any]] = field(default_factory=list)
    # When set, every /api/v2/projects* route answers this
    # (status, code, message, details-or-None) envelope instead.
    projects_error: tuple[int, str, str, dict | None] | None = None
    # When set, POST /jobs answers 307 to this URL instead of creating a job.
    jobs_redirect_to: str | None = None
    # When set, POST /assets/from-hash answers this (status, code) error.
    from_hash_error: tuple[int, str] | None = None
    model_run_count: int = 0
    # The raw JSON body of the last model run — the partner model's *native*
    # input, with no `{model, arguments}` envelope around it, exactly as Router
    # forwards it upstream.
    last_model_run_body: dict[str, Any] | None = None
    # The two path segments of the last model run, percent-DECODED, so a test
    # asserts the id the caller passed rather than a particular encoding of it.
    last_model_run_provider: str | None = None
    last_model_run_model: str | None = None
    # ...and the raw, still-encoded request path, for the tests that are about
    # the encoding itself.
    last_model_run_path: str | None = None
    # Every Idempotency-Key seen on a model run, in arrival order (`None`
    # records a run that arrived without the header at all).
    model_run_idempotency_keys: list[str | None] = field(default_factory=list)
    # Keys a model run has *claimed*, so a reuse can be rejected exactly as
    # POST /jobs rejects one. Kept apart from `idempotency` only so a model
    # test cannot perturb a workflow test's bookkeeping.
    model_run_idempotency: dict[str, str] = field(default_factory=dict)
    # Idempotency-Key -> the result recorded for it under
    # `model_run_replays_lost_result`, served verbatim to a later request
    # presenting the same key.
    #
    # The whole answer is recorded, not just the JSON payload: `(payload,
    # binary_body, binary_content_type)` as they stood when the generation
    # completed. A replay has to serve *that record* rather than re-read the
    # knobs, or a test asserting the recorded result came back would pass even
    # with the per-key record wrong or empty -- on the one path where serving
    # the wrong record means double-billing.
    model_run_replay_store: dict[str, tuple[dict[str, Any], bytes | None, str | None]] = field(
        default_factory=dict
    )
    # How many times the model actually *ran*, as distinct from how many
    # requests arrived (`model_run_count`). A replay serves a recorded result
    # and does not increment this, which is what lets a test tell a real replay
    # apart from a second generation that merely returns an equal payload.
    model_run_generations: int = 0
    # The `Prefer` header of every model run, in arrival order (`None` records
    # a run that sent none) — the header the default path must never send.
    model_run_prefer_headers: list[str | None] = field(default_factory=list)
    # Keys whose run was handed off, so a resend under one — with or without
    # `Prefer` — replays that 202 rather than starting a second generation.
    model_run_handoff_keys: set[str] = field(default_factory=set)
    queue_submit_count: int = 0
    queue_status_count: int = 0
    # Status polls that were actually *answered with a queue state*, as
    # distinct from polls that arrived (`queue_status_count`). A poll answered
    # with a transient failure must not advance the request towards completion,
    # or a retry test would silently shorten the queue it is testing.
    queue_status_served: int = 0
    queue_result_count: int = 0
    queue_cancel_count: int = 0
    # The HTTP method each cancel arrived with.
    queue_cancel_methods: list[str] = field(default_factory=list)
    # Every Idempotency-Key seen on a queue submit, in arrival order.
    queue_submit_idempotency_keys: list[str | None] = field(default_factory=list)
    # The native body of the last queue submit, and the two decoded id segments.
    last_queue_submit_body: dict[str, Any] | None = None
    last_queue_provider: str | None = None
    last_queue_model: str | None = None
    # Every raw path the queue routes answered, in order — for the tests that
    # are about the routes themselves rather than about what came back.
    queue_paths: list[str] = field(default_factory=list)


def _asset_json(asset_id: str, hash_: str, created_new: bool, size: int) -> dict:
    return {
        "id": asset_id,
        "hash": hash_,
        "size_bytes": size,
        "content_type": "image/png",
        "file_path": "photo.png",
        "created_new": created_new,
        "created_at": "2026-07-10T18:00:00Z",
        "url": "http://example.invalid/blob",
        "url_expires_at": "2026-07-10T19:00:00Z",
        # When the asset's content may stop being served — distinct from url_expires_at
        # above. Omitted (-> None) for a plain upload with no producing job.
        "expires_at": "2026-08-09T18:00:00Z",
    }


def _job_json(
    job_id: str,
    status: str,
    outputs: list[dict] | None = None,
    metadata: Any = None,
    error: dict[str, Any] | None = None,
) -> dict:
    job = {
        "id": job_id,
        "status": status,
        "created_at": "2026-07-10T18:20:00Z",
        "started_at": None,
        "completed_at": None,
        "expires_at": "2026-07-11T18:20:00Z",
        "queue_position": 0,
        "progress": None,
        "outputs": outputs or [],
        "error": error,
        "metrics": {"queue_ms": 9000, "execution_ms": None},
        "urls": {
            "self": f"/api/v2/jobs/{job_id}",
            "events": f"/api/v2/jobs/{job_id}/events",
            "cancel": f"/api/v2/jobs/{job_id}/cancel",
        },
    }
    if metadata is not None:
        job["metadata"] = metadata
    return job


def _output_json(node_id: str, asset_id: str) -> dict:
    return {
        "node_id": node_id,
        "name": f"{asset_id}.png",
        "type": "image",
        "content_type": "image/png",
        "size_bytes": 33,
        "id": asset_id,
        "hash": None,
        "url": "http://example.invalid/out",
        "url_expires_at": "2026-07-10T19:20:00Z",
    }


_OUTPUT = _output_json("13", "asset_out_01")


def _make_handler(state: ServerState):
    def _failure_of(status: str) -> dict[str, Any] | None:
        return state.job_failure if status == "failed" else None

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a: Any) -> None:
            pass

        def handle_one_request(self) -> None:
            # A test that deliberately aborts a slow request (an over-short
            # client timeout against `model_run_delay`) closes the socket while
            # this thread is still writing. That is the scenario under test,
            # not a server fault — so don't dump a traceback for it. Only these
            # two exception types are swallowed; anything else still surfaces.
            try:
                super().handle_one_request()
            except (BrokenPipeError, ConnectionResetError):
                self.close_connection = True

        # -- helpers --
        def _json(self, status: int, payload: dict, headers: dict | None = None) -> None:
            body = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _raw(
            self,
            status: int,
            body: bytes,
            content_type: str | None,
            headers: dict | None = None,
        ) -> None:
            """A response whose body is *not* JSON — the case a client that
            calls ``.json()`` unguarded on a success status falls over on.

            ``content_type=None`` sends **no** ``Content-Type`` header at all,
            which is a real shape (an intermediary that strips it) and the one a
            client branching on the header has nothing to branch on."""
            self.send_response(status)
            if content_type is not None:
                self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _err(self, status: int, code: str, message: str = "err") -> None:
            self._json(status, {"error": {"code": code, "message": message}})

        def _auth_ok(self) -> bool:
            # Record what actually arrived (regardless of whether auth is
            # required) so a test can assert the bearer token was — or was
            # not — attached to a given request.
            state.last_auth_header = self.headers.get("Authorization", "")
            state.last_user_agent = self.headers.get("User-Agent", "")
            self._record_project_header()
            if not state.require_auth:
                return True
            return bool(state.last_auth_header)

        def _record_project_header(self) -> None:
            value = self.headers.get("X-Comfy-Project-ID")
            state.last_project_header = value
            state.project_headers.append((self.command, self.path, value))

        def _serve_projects(self) -> bool:
            """Answer an /api/v2/projects* route; ``True`` if the path was one."""
            path = urlsplit(self.path).path
            if not path.startswith("/api/v2/projects"):
                return False
            raw = self._read_body()
            body = json.loads(raw) if raw else None
            state.project_requests.append((self.command, self.path, body))
            if state.projects_error is not None:
                status, code, message, details = state.projects_error
                error: dict[str, Any] = {"code": code, "message": message}
                if details is not None:
                    error["details"] = details
                self._json(status, {"error": error})
                return True
            project = {"id": "p-1", "name": "Alpha", "description": None, "created_by": "u-0"}
            if path == "/api/v2/projects" and self.command == "GET":
                quota = {"max_active": 5, "active": 1, "can_create": True}
                self._json(200, {"projects": [project], "quota": quota, "projects_in_use": 1})
            elif path == "/api/v2/projects" and self.command == "POST":
                self._json(201, {**project, "id": "p-new", **(body or {})})
            elif (m := re.fullmatch(r"/api/v2/projects/([^/]+)", path)) and self.command == "GET":
                self._json(200, {**project, "id": unquote(m.group(1))})
            elif re.fullmatch(r"/api/v2/projects/[^/]+/members", path) and self.command == "GET":
                members = [{"user_id": "u-0", "role": "project_admin", "email": "a@example.com"}]
                self._json(200, {"members": members, "workspace_access": []})
            elif m := re.fullmatch(r"/api/v2/projects/[^/]+/members/([^/]+)", path):
                if self.command == "PUT":
                    self._json(200, {"user_id": unquote(m.group(1)), **(body or {})})
                elif self.command == "DELETE":
                    self.send_response(204)
                    self.end_headers()
                else:
                    self._err(405, "method_not_allowed")
            else:
                self._err(404, "not_found")
            return True

        def _sso_refused(self) -> bool:
            """Answer 403 ``sso_required`` if the knob is set; ``True`` if it did."""
            if state.sso_required is None:
                return False
            error = {
                "code": "sso_required",
                "message": "This account signs in with your organization's single sign-on",
            }
            organization_id = state.sso_required.get("organization_id")
            if organization_id is not None:
                error["organization_id"] = organization_id
            self._json(403, {"error": error})
            return True

        def _read_body(self) -> bytes:
            n = int(self.headers.get("Content-Length", 0))
            return self.rfile.read(n) if n else b""

        # -- HEAD --
        def do_HEAD(self) -> None:
            self._record_project_header()
            m = re.match(r"/api/v2/assets/by-hash/(.+)$", self.path)
            if m:
                state.head_count += 1
                hash_ = m.group(1)
                self.send_response(200 if hash_ in state.known_hashes else 404)
                self.end_headers()
                return
            self.send_response(404)
            self.end_headers()

        # -- DELETE --
        def do_DELETE(self) -> None:
            if not self._auth_ok():
                self._err(401, "unauthorized", "no key")
                return
            if self._sso_refused():
                return
            if self._serve_projects():
                return
            m = re.match(r"/api/v2/assets/([^/]+)$", self.path)
            if m:
                state.delete_count += 1
                state.deleted_assets.add(m.group(1))
                self.send_response(204)
                self.end_headers()
                return
            self._err(404, "not_found")

        # -- GET --
        def do_GET(self) -> None:
            if not self._auth_ok():
                self._err(401, "unauthorized", "no key")
                return
            if self._sso_refused():
                return
            if self._serve_projects():
                return

            m = re.match(r"/api/v2/assets/([^/]+)/content$", self.path)
            if m:
                if m.group(1) in state.deleted_assets:
                    self._err(404, "not_found")
                    return
                if state.redirect_content_to:
                    self._redirect(state.redirect_content_to)
                else:
                    self._serve_content()
                return
            m = re.match(r"/api/v2/assets/([^/]+)$", self.path)
            if m:
                if m.group(1) in state.deleted_assets:
                    self._err(404, "not_found")
                    return
                self._json(200, _asset_json(m.group(1), state.server_hash, False, 33))
                return
            if re.match(
                r"/api/v2/(assets/[^/]+/lineage(/sources)?|jobs/[^/]+/inputs)$",
                urlsplit(self.path).path,
            ):
                state.lineage_paths.append(self.path)
                if state.lineage_error is not None:
                    self._err(*state.lineage_error)
                else:
                    self._json(200, state.lineage_body)
                return
            # Comfy Router's queued model routes — the status poll and the
            # result collection. Matched before the two-segment run route
            # patterns for the same reason they are anchored: a request id is
            # a path segment, not a model name.
            m = re.match(r"/v2/models/([^/]+)/([^/]+)/requests/([^/]+)/status$", self.path)
            if m:
                self._serve_queue_status(m.group(3))
                return
            m = re.match(r"/v2/models/([^/]+)/([^/]+)/requests/([^/]+)$", self.path)
            if m:
                self._serve_queue_result(m.group(3))
                return
            # Comfy Router's discovery routes — the catalog (query-string
            # paged) and one model's schema document.
            if urlsplit(self.path).path == "/v2/models":
                self._serve_catalog()
                return
            m = re.match(r"/v2/models/([^/]+)/([^/]+)/openapi\.json$", self.path)
            if m:
                self._serve_schema(unquote(m.group(1)), unquote(m.group(2)))
                return
            if urlsplit(self.path).path == "/api/v2/jobs":
                self._serve_job_list()
                return
            m = re.match(r"/api/v2/jobs/([^/]+)/events$", self.path)
            if m:
                self._serve_events(m.group(1))
                return
            m = re.match(r"/api/v2/jobs/([^/]+)/workflow$", self.path)
            if m:
                self._serve_job_workflow(m.group(1))
                return
            if re.match(r"/api/v2/jobs/([^/]+)/logs$", self.path):
                self._serve_job_logs()
                return
            m = re.match(r"/api/v2/jobs/([^/]+)$", self.path)
            if m:
                self._serve_job(m.group(1))
                return
            self._err(404, "not_found")

        def _redirect(self, location: str) -> None:
            self.send_response(302)
            self.send_header("Location", location)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def _serve_content(self) -> None:
            data = state.content_bytes
            rng = self.headers.get("Range")
            if rng:
                mm = re.match(r"bytes=(\d+)-(\d+)", rng)
                if mm:
                    start, end = int(mm.group(1)), int(mm.group(2))
                    chunk = data[start : end + 1]
                    self.send_response(206)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Content-Length", str(len(chunk)))
                    self.send_header("Content-Range", f"bytes {start}-{end}/{len(data)}")
                    self.end_headers()
                    self.wfile.write(chunk)
                    return
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _serve_job(self, job_id: str) -> None:
            if state.job_not_found:
                self._err(404, "job_not_found", "no such job")
                return
            state.job_poll_count += 1
            if state.job_poll_count >= state.polls_to_succeed:
                status = state.terminal_status
                if status == "succeeded":
                    raw = state.job_outputs if state.job_outputs is not None else [_OUTPUT]
                    # Stamp the producing job id, same as a real server would.
                    outputs = [{**o, "job_id": job_id} for o in raw]
                else:
                    outputs = []
            else:
                status = "running"
                outputs = []
            self._json(
                200,
                _job_json(job_id, status, outputs, state.job_metadata, _failure_of(status)),
            )

        def _serve_job_logs(self) -> None:
            state.job_logs_paths.append(self.path)
            if state.job_not_found:
                self._err(404, "job_not_found", "no such job")
                return
            if state.job_logs is not None:
                self._json(200, state.job_logs)
                return
            self.send_response(204)
            if state.job_logs_no_reason is not None:
                self.send_header("No-Log-Reason", state.job_logs_no_reason)
            self.end_headers()

        def _serve_job_list(self) -> None:
            query = parse_qs(urlsplit(self.path).query)
            arrival = len(state.job_list_queries)
            state.job_list_paths.append(self.path)
            state.job_list_queries.append(query)
            if state.job_list_error is not None:
                status, code, message = state.job_list_error
                self._err(status, code, message)
                return
            if arrival in state.job_list_429_at:
                retry_after = state.job_list_retry_after
                self._json(
                    429,
                    {"error": {"code": "rate_limited", "message": "slow down"}},
                    headers={"Retry-After": retry_after} if retry_after is not None else None,
                )
                return
            if state.job_list_body is not None:
                self._json(200, state.job_list_body)
                return
            cursor = query.get("cursor", ["page-0"])[0]
            index = int(cursor.removeprefix("page-"))
            page: dict[str, Any] = {}
            if state.job_list_pages[index] is not None:
                page["jobs"] = state.job_list_pages[index]
            if index + 1 < len(state.job_list_pages):
                page["next_cursor"] = f"page-{index + 1}"
            if arrival in state.job_list_next_cursor_at:
                page["next_cursor"] = state.job_list_next_cursor_at[arrival]
            self._json(200, page)

        def _serve_job_workflow(self, job_id: str) -> None:
            if state.job_workflow_not_found:
                self._err(404, "job_not_found", "no such job")
                return
            self._json(
                200,
                {"workflow": state.job_workflow_graph, "format": state.job_workflow_format},
            )

        def _serve_events(self, job_id: str) -> None:
            state.events_connect_count += 1
            if state.events_error is not None:
                status, code = state.events_error
                self._err(status, code, f"events error {code}")
                return
            if state.events_not_implemented:
                self._err(501, "not_implemented", "SSE is not supported on this surface")
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()

            def frame(event: str, data: dict) -> None:
                self.wfile.write(f"event: {event}\ndata: {json.dumps(data)}\n\n".encode())
                self.wfile.flush()

            if state.sse_error_frame_code is not None:
                frame("status", {"status": "running"})
                frame(
                    "error",
                    {"error": {"code": state.sse_error_frame_code, "message": "Stream ended"}},
                )
                return
            if state.sse_mode == "drop":
                if state.sse_drop_snapshot:
                    frame("status", {"status": "running"})
                    frame("progress", {"value": 0.4, "nodes_done": 4, "nodes_total": 10})
                if state.events_connect_count == state.sse_hold_on_connect:
                    # Event.wait, not time.sleep: tests fake out time.sleep.
                    threading.Event().wait(state.sse_hold_seconds)
                return
            if state.sse_mode == "reconnect" and state.events_connect_count == 1:
                # First connection: a progress frame, then drop without terminal.
                frame("progress", {"value": 0.4, "nodes_done": 4, "nodes_total": 10})
                return
            if state.sse_mode == "stall" and state.events_connect_count == 1:
                # First connection: a couple frames, then hold the socket open and
                # silent (no terminal, no close) — a "zombie" the client must
                # recover from via its read-idle timeout + poll fallback.
                frame("status", {"status": "running"})
                frame("progress", {"value": 0.3, "nodes_done": 3, "nodes_total": 10})
                time.sleep(state.stall_seconds)
                return
            # Normal (or the reconnect's 2nd connection): full run to terminal.
            frame("status", {"status": "running"})
            frame("progress", {"value": 0.5, "nodes_done": 5, "nodes_total": 10})
            frame("output", _OUTPUT)
            frame("status", {"status": state.terminal_status})

        # -- POST --
        def do_PUT(self) -> None:
            if not self._auth_ok():
                self._read_body()
                self._err(401, "unauthorized", "no key")
                return
            if self._sso_refused():
                self._read_body()
                return
            if self._serve_projects():
                return
            # Comfy Router's queue cancel is a PUT (the contract's
            # `cancelRouterModelRequest`), so it is served here and nowhere
            # else: a POST to the same path is the wrong verb and gets a 404
            # like any other unrouted request.
            m = re.match(r"/v2/models/([^/]+)/([^/]+)/requests/([^/]+)/cancel$", self.path)
            if m:
                self._read_body()
                self._put_queue_cancel(m.group(3))
                return
            self._read_body()
            self._err(404, "not_found")

        def do_POST(self) -> None:
            if not self._auth_ok():
                self._read_body()
                self._err(401, "unauthorized", "no key")
                return
            if self._sso_refused():
                self._read_body()
                return
            if self._serve_projects():
                return

            if self.path == "/api/v2/assets":
                self._post_assets()
                return
            if self.path == "/api/v2/assets/from-hash":
                self._post_from_hash()
                return
            if self.path == "/api/v2/jobs":
                self._post_jobs()
                return
            # Comfy Router's invocation route — a different surface from the
            # `/api/v2` paths above (a different host in production; the same
            # stub here, with `COMFY_ROUTER_BASE_URL` pointed at it). The two
            # segments are the model id, so they are matched rather than
            # compared to a fixed string.
            # Matched against the path alone (query stripped): unlike the run
            # route above, a real call here often carries `?model_provider=`,
            # and matching `self.path` whole would let `[^/]+` swallow the
            # query into the model segment.
            m = re.match(r"/v2/models/([^/]+)/([^/]+)/estimate$", urlsplit(self.path).path)
            if m:
                self._post_model_estimate(m.group(1), m.group(2))
                return
            m = re.match(r"/v2/models/([^/]+)/([^/]+)$", self.path)
            if m:
                self._post_model_run(m.group(1), m.group(2))
                return
            m = re.match(r"/v2/models/([^/]+)/([^/]+)/requests$", self.path)
            if m:
                self._post_queue_submit(m.group(1), m.group(2))
                return
            m = re.match(r"/api/v2/jobs/([^/]+)/cancel$", self.path)
            if m:
                status = state.cancel_status
                self._json(
                    200,
                    _job_json(
                        m.group(1), status, metadata=state.job_metadata, error=_failure_of(status)
                    ),
                )
                return
            self._read_body()
            self._err(404, "not_found")

        def _post_assets(self) -> None:
            state.upload_count += 1
            body = self._read_body()
            state.last_upload_body = body
            if state.reject_hash_mismatch:
                self._err(409, "hash_mismatch", "bytes do not match expected_hash")
                return
            self._json(201, _asset_json("asset_uploaded_01", state.server_hash, True, len(body)))

        def _post_from_hash(self) -> None:
            state.from_hash_count += 1
            body = json.loads(self._read_body() or b"{}")
            if state.from_hash_error is not None:
                status, code = state.from_hash_error
                self._err(status, code, "refused")
            elif body.get("hash") in state.known_hashes:
                self._json(201, _asset_json("asset_dedup_01", body["hash"], False, 33))
            else:
                self._err(404, "blob_not_found", "no such blob")

        # -- the queued model surface --
        def _post_queue_submit(self, provider: str, model: str) -> None:
            state.queue_submit_count += 1
            state.queue_paths.append(self.path)
            state.last_queue_provider = unquote(provider)
            state.last_queue_model = unquote(model)
            state.last_queue_submit_body = json.loads(self._read_body() or b"{}")
            state.queue_submit_idempotency_keys.append(self.headers.get("Idempotency-Key"))
            if state.queue_submit_fail_times > 0:
                state.queue_submit_fail_times -= 1
                status, code = state.queue_submit_transient_error
                self._router_err(status, code, retry_after=state.queue_submit_transient_retry_after)
                return
            if state.queue_submit_error:
                status, code = state.queue_submit_error
                self._router_err(status, code, extra=state.queue_submit_error_body)
                return
            body: dict[str, Any] = {"status": state.queue_pending_status}
            if not state.queue_submit_omits_request_id:
                body["request_id"] = state.queue_request_id
            if state.queue_submit_estimate is not None:
                body["estimate"] = state.queue_submit_estimate
            headers = (
                {"X-Comfy-Router-Dropped-Params": state.queue_submit_dropped_params}
                if state.queue_submit_dropped_params is not None
                else None
            )
            self._json(state.queue_submit_status, body, headers=headers)

        def _serve_queue_status(self, request_id: str) -> None:
            state.queue_status_count += 1
            state.queue_paths.append(self.path)
            if state.queue_status_delay:
                # Event.wait, not time.sleep: tests fake out time.sleep.
                threading.Event().wait(state.queue_status_delay)
            if state.queue_status_fail_times > 0:
                state.queue_status_fail_times -= 1
                status, code = state.queue_status_transient_error
                self._router_err(status, code, retry_after=state.queue_status_transient_retry_after)
                return
            if state.queue_status_error:
                status, code = state.queue_status_error
                self._router_err(status, code)
                return
            headers = (
                {"Retry-After": state.queue_status_retry_after}
                if state.queue_status_retry_after
                else {}
            )
            body: dict[str, Any] = {"request_id": unquote(request_id)}
            if state.queue_status_omits_status:
                self._json(200, body, headers=headers)
                return
            if state.queue_canceled:
                body["status"] = "COMPLETED"
                body["error_type"] = state.queue_cancel_error_type
                body["detail"] = "the request was cancelled"
                self._json(200, body, headers=headers)
                return
            served = state.queue_status_served
            state.queue_status_served += 1
            if served < state.queue_polls_to_complete:
                body["status"] = state.queue_pending_status
                body["queue_position"] = max(state.queue_start_position - served, 0)
                self._json(200, body, headers=headers)
                return
            body["status"] = "COMPLETED"
            body.update(state.queue_status_extra)
            if state.queue_error_type:
                body["error_type"] = state.queue_error_type
                if state.queue_error_detail is not None:
                    body["detail"] = state.queue_error_detail
            self._json(200, body, headers=headers)

        def _serve_queue_result(self, request_id: str) -> None:
            state.queue_result_count += 1
            if state.queue_result_unavailable and state.queue_result_count == 1:
                self._json(
                    503,
                    {"error_type": "service_unavailable", "detail": "temporarily unavailable"},
                    headers={"Retry-After": "1", "X-Comfy-Error-Type": "service_unavailable"},
                )
                return
            if state.queue_result_delay:
                threading.Event().wait(state.queue_result_delay)
            state.queue_paths.append(self.path)
            if state.queue_result_binary_body is not None:
                self._raw(
                    200, state.queue_result_binary_body, state.queue_result_binary_content_type
                )
                return
            if state.queue_result_raw is not None:
                self._json(200, state.queue_result_raw)
                return
            if state.queue_result_error_type:
                self._json(
                    200,
                    {
                        "request_id": unquote(request_id),
                        "status": "COMPLETED",
                        "error_type": state.queue_result_error_type,
                        "detail": "the result body carried the failure",
                    },
                )
                return
            self._json(
                200,
                {**state.queue_result, **state.queue_result_extra},
                headers=(
                    {"X-Comfy-Request-Id": state.queue_result_request_id}
                    if state.queue_result_request_id
                    else None
                ),
            )

        def _put_queue_cancel(self, request_id: str) -> None:
            state.queue_cancel_count += 1
            state.queue_paths.append(self.path)
            state.queue_cancel_methods.append(self.command)
            if state.queue_cancel_fail_times > 0:
                state.queue_cancel_fail_times -= 1
                status, code = state.queue_cancel_transient_error
                self._router_err(status, code, retry_after=state.queue_cancel_transient_retry_after)
                return
            if state.queue_cancel_refusal is not None:
                status, refusal = state.queue_cancel_refusal
                self._json(status, refusal)
                return
            state.queue_canceled = True
            if state.queue_cancel_status == 204:
                self.send_response(204)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self._json(
                state.queue_cancel_status,
                {
                    "request_id": unquote(request_id),
                    "status": "COMPLETED",
                    "error_type": state.queue_cancel_error_type,
                },
            )

        def _serve_catalog(self) -> None:
            query = parse_qs(urlsplit(self.path).query)
            state.catalog_queries.append(query)
            if state.catalog_fail_times > 0:
                state.catalog_fail_times -= 1
                self._router_err(429, "rate_limited", retry_after="1")
                return
            if state.catalog_error:
                status, code = state.catalog_error
                self._router_err(status, code)
                return
            cursor = query.get("cursor", [None])[0]
            if cursor not in state.catalog_pages:
                self._router_err(400, "invalid_input", "unknown cursor")
                return
            self._json(
                200,
                state.catalog_pages[cursor],
                headers={"X-Comfy-Request-Id": state.discovery_request_id},
            )

        def _serve_schema(self, provider: str, model: str) -> None:
            state.schema_paths.append(self.path)
            state.schema_if_none_match.append(self.headers.get("If-None-Match"))
            if state.schema_error:
                status, code = state.schema_error
                self._router_err(status, code)
                return
            if f"{provider}/{model}" not in state.schema_models:
                self._router_err(404, "model_not_found", "no such model")
                return
            headers = {
                "X-Comfy-Request-Id": state.discovery_request_id,
                "ETag": state.schema_etag,
                "Cache-Control": "public, max-age=300",
            }
            if self.headers.get("If-None-Match") == state.schema_etag:
                self.send_response(304)
                for k, v in headers.items():
                    self.send_header(k, v)
                self.end_headers()
                return
            self._json(200, state.schema_document, headers=headers)

        def _router_err(
            self,
            status: int,
            code: str,
            message: str = "err",
            retry_after: str | None = None,
            extra: dict[str, Any] | None = None,
        ) -> None:
            """Router's own error shape: the bucket on the header and in the body."""
            headers = {"X-Comfy-Error-Type": code}
            if retry_after:
                headers["Retry-After"] = retry_after
            body = {"detail": message, "error_type": code, **(extra or {})}
            self._json(status, body, headers=headers)

        def _post_model_estimate(self, provider: str, model: str) -> None:
            state.estimate_count += 1
            state.last_estimate_provider = unquote(provider)
            state.last_estimate_model = unquote(model)
            state.last_estimate_path = self.path
            state.last_estimate_query = parse_qs(urlsplit(self.path).query)
            state.last_estimate_body = json.loads(self._read_body() or b"{}")
            state.last_estimate_idempotency_key = self.headers.get("Idempotency-Key")
            if state.estimate_validation_detail is not None:
                self._json(
                    422,
                    {"detail": state.estimate_validation_detail},
                    headers={"X-Comfy-Error-Type": state.estimate_validation_error_type},
                )
                return
            if state.estimate_fail_times > 0:
                state.estimate_fail_times -= 1
                status, code = state.estimate_transient_error
                self._router_err(status, code, retry_after=state.estimate_transient_retry_after)
                return
            if state.estimate_error is not None:
                status, code = state.estimate_error
                message = state.estimate_error_message or f"estimate error {code}"
                self._router_err(status, code, message)
                return
            self._json(
                state.estimate_status,
                state.estimate_result,
                headers={"X-Comfy-Request-Id": state.estimate_request_id},
            )

        def _post_model_run(self, provider: str, model: str) -> None:
            state.model_run_count += 1
            # Decoded, because the SDK percent-encodes each segment and a real
            # origin server decodes it before routing — asserting the encoded
            # form everywhere would pin tests to an encoding rather than to the
            # id the caller passed. `last_model_run_path` keeps the raw form
            # for the tests that are about the encoding.
            state.last_model_run_provider = unquote(provider)
            state.last_model_run_model = unquote(model)
            state.last_model_run_path = self.path
            state.last_model_run_body = json.loads(self._read_body() or b"{}")
            key = self.headers.get("Idempotency-Key")
            state.model_run_idempotency_keys.append(key)
            prefer = self.headers.get("Prefer")
            state.model_run_prefer_headers.append(prefer)

            if key and key in state.model_run_handoff_keys and not state.model_run_fail_times:
                # A resend under a handed-off key collects that handoff: the
                # same handle again, marked replayed, and nothing re-run —
                # whether or not this resend asked for the handoff.
                self._serve_run_handoff(provider, model, replayed=True)
                return

            # Checked before the reject-on-duplicate rule below: a deployment
            # that replays a claimed key answers with the recorded result
            # rather than rejecting the resend, and the model does not run
            # again — which is the whole point of asking under the same key.
            if key and key in state.model_run_replay_store:
                recorded_payload, recorded_body, recorded_type = state.model_run_replay_store[key]
                # `model_run_response_headers` is merged in here as well as on
                # the fresh-run path below, because a replay is the canonical
                # reported-zero and the only response where `credits_used` and
                # `replayed` are both meaningful at once. Stamped first, so the
                # replay marker itself cannot be overwritten by a test's dict.
                self._serve_run_result(
                    200,
                    recorded_payload,
                    headers={
                        **state.model_run_response_headers,
                        "Idempotent-Replayed": "true",
                    },
                    binary=(recorded_body, recorded_type),
                )
                return

            # The run route's own reuse answer (spec/router-openapi.yaml):
            # a consumed key whose record cannot be replayed is refused 409
            # invalid_input in Router's shape — never 422. The v2 jobs rule
            # stays reachable behind `model_run_v2_key_rule` for the test that
            # models a non-Router deployment.
            if key and key in state.model_run_idempotency:
                if state.model_run_v2_key_rule:
                    self._err(422, "idempotency_key_reuse", "Idempotency-Key already used")
                    return
                self._json(
                    409,
                    {
                        "detail": "Idempotency-Key already consumed; use a new key",
                        "error_type": "invalid_input",
                    },
                    headers={"X-Comfy-Error-Type": "invalid_input"},
                )
                return

            if state.model_run_delay:
                # The server holding the connection while it polls upstream.
                time.sleep(state.model_run_delay)

            def claim_if_outcome_unknown(status: int, code: str) -> None:
                # The contract releases a key for a request that definitively
                # failed without starting work (a 4xx) and keeps it claimed
                # when the outcome is unknown (a 5xx). Two exceptions: a
                # replaying deployment (what the opt-in is for), and the
                # router's `deadline_exceeded` 504, whose reservation survives
                # so the same key can collect the generation still running.
                #
                # The bucket is part of that second exception and not an
                # afterthought: the carve-out the router documents is for
                # `deadline_exceeded` specifically, not for the status, which it
                # shares with `provider_timeout`. Keying on the status alone
                # would make the stub more permissive than the contract it
                # stands in for, and an SDK regression that resent a
                # `provider_timeout` 504 would pass here while meeting a 422 on
                # a real server.
                if not key or status < 500:
                    return
                if state.model_run_replays_idempotency_key:
                    return
                if (
                    state.model_run_collects_after_deadline
                    and status == 504
                    and code == "deadline_exceeded"
                ):
                    return
                state.model_run_idempotency[key] = "claimed"

            def fail(status: int, code: str, message: str) -> None:
                if state.model_run_error_detail is not None:
                    message = state.model_run_error_detail
                claim_if_outcome_unknown(status, code)
                if state.model_run_replays_lost_result and key and status >= 500:
                    # The generation completed; only the answer was lost. Bill
                    # it once and record it, so the same key collects it.
                    state.model_run_generations += 1
                    state.model_run_replay_store[key] = (
                        state.model_run_result,
                        state.model_run_binary_body,
                        state.model_run_binary_content_type,
                    )
                headers: dict[str, str] = {}
                if state.model_run_retry_after is not None:
                    headers["Retry-After"] = state.model_run_retry_after
                if state.model_run_request_id is not None:
                    headers["X-Comfy-Request-Id"] = state.model_run_request_id
                if state.model_run_router_error_shape:
                    # What a real Router failure looks like: the coarse bucket
                    # on `X-Comfy-Error-Type` and a `{detail, error_type}` body,
                    # with no v2 `error.code` anywhere. The SDK's bucket-keyed
                    # retry rules have to survive this shape too, and nothing
                    # exercised it while the stub only ever spoke the envelope.
                    headers["X-Comfy-Error-Type"] = code
                    self._json(
                        status, {"detail": message, "error_type": code}, headers=headers or None
                    )
                    return
                self._json(
                    status,
                    {"error": {"code": code, "message": message}},
                    headers=headers or None,
                )

            if state.model_run_validation_detail is not None:
                # Router's per-field validation body. Deliberately built here
                # rather than through `fail()`: that helper always emits an
                # `{error: {code, message}}` envelope or a `{detail, error_type}`
                # string body, and the shape under test is neither.
                self._json(
                    422,
                    {"detail": state.model_run_validation_detail},
                    headers={"X-Comfy-Error-Type": state.model_run_validation_error_type},
                )
                return
            if state.model_run_fail_times > 0:
                state.model_run_fail_times -= 1
                status, code = state.model_run_transient_error
                fail(status, code, f"transient model run error {code}")
                return
            if state.model_run_error is not None:
                status, code = state.model_run_error
                fail(status, code, f"model run error {code}")
                return
            if key:
                state.model_run_idempotency[key] = "done"
            state.model_run_generations += 1
            if state.model_run_handoff and "respond-async" in (prefer or "").lower():
                if key:
                    state.model_run_handoff_keys.add(key)
                self._serve_run_handoff(provider, model, replayed=False)
                return
            if state.model_run_undecodable_body:
                self._raw(
                    state.model_run_status,
                    b"<html><body>502 from an intermediary</body></html>",
                    state.model_run_undecodable_content_type,
                )
                return
            self._serve_run_result(
                state.model_run_status,
                state.model_run_result,
                headers=state.model_run_response_headers or None,
            )

        def _serve_run_handoff(self, provider: str, model: str, *, replayed: bool) -> None:
            """The run route's 202: the queue handle for a handed-off run."""
            base = f"http://{self.headers.get('Host')}/v2/models/{provider}/{model}/requests/"
            request_url = base + state.queue_request_id
            headers: dict[str, str] = {}
            if state.model_run_handoff_preference_applied:
                headers["Preference-Applied"] = "respond-async"
            if replayed:
                headers["Idempotent-Replayed"] = "true"
            if state.model_run_request_id is not None:
                headers["X-Comfy-Request-Id"] = state.model_run_request_id
            self._json(
                202,
                {
                    "request_id": state.queue_request_id,
                    "status": "IN_QUEUE",
                    "queue_position": state.queue_start_position,
                    "status_url": request_url + "/status",
                    "response_url": request_url,
                    "cancel_url": request_url + "/cancel",
                },
                headers=headers,
            )

        def _serve_run_result(
            self,
            status: int,
            payload: dict,
            headers: dict | None = None,
            binary: tuple[bytes | None, str | None] | None = None,
        ) -> None:
            """A successful run's body — the partner's JSON, or its own bytes.

            Both shapes go through one helper so the *replay* of a claimed key
            answers in whichever shape the run itself would have: the route's
            ``Idempotent-Replayed`` 200 carries the recorded result, and a
            recorded result that was audio is still audio.

            ``binary`` is that record's own ``(body, content_type)``, passed by
            the replay branch so the replay serves what was stored against the
            key instead of whatever the knobs say *now*. A fresh run passes
            none and reads the knobs, which for it are the same thing.
            """
            body, content_type = (
                binary
                if binary is not None
                else (state.model_run_binary_body, state.model_run_binary_content_type)
            )
            if state.model_run_request_id is not None:
                # Router stamps the id on every answer, not only on failures;
                # `BinaryResult.request_id` is read off a *success*.
                headers = {**(headers or {}), "X-Comfy-Request-Id": state.model_run_request_id}
            if body is not None:
                self._raw(status, body, content_type, headers=headers)
                return
            self._json(status, payload, headers=headers)

        def _post_jobs(self) -> None:
            if state.jobs_redirect_to:
                self._read_body()
                self.send_response(307)
                self.send_header("Location", state.jobs_redirect_to)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            state.submit_count += 1
            body = json.loads(self._read_body() or b"{}")
            state.last_workflow = body.get("workflow")
            state.last_jobs_body = body
            key = self.headers.get("Idempotency-Key")
            state.jobs_idempotency_keys.append(key)

            if key and key in state.idempotency:
                # Reject-on-duplicate (single-use keys, no replay): any reuse of
                # an already-claimed key is 422 idempotency_key_reuse.
                self._err(422, "idempotency_key_reuse", "Idempotency-Key already used")
                return

            if state.queue_full_times > 0:
                state.queue_full_times -= 1
                self._json(
                    429,
                    {"error": {"code": "queue_full", "message": "full"}},
                    headers={"Retry-After": "0"},
                )
                return

            if state.queue_full_times_no_retry_after > 0:
                state.queue_full_times_no_retry_after -= 1
                self._json(429, {"error": {"code": "queue_full", "message": "full"}})
                return

            if state.queue_full_retry_after_header is not None:
                header = state.queue_full_retry_after_header
                state.queue_full_retry_after_header = None
                self._json(
                    429,
                    {"error": {"code": "queue_full", "message": "full"}},
                    headers={"Retry-After": header},
                )
                return

            if state.retryable_429_times > 0:
                state.retryable_429_times -= 1
                self._json(
                    429,
                    {"error": {"code": state.retryable_429_code, "message": "warming up"}},
                    headers={"Retry-After": "0"},
                )
                return

            if state.job_error is not None:
                status, code = state.job_error
                self._err(status, code, state.job_error_message or f"job error {code}")
                return

            job_id = f"job_{state.submit_count:02d}"
            if key:
                state.idempotency[key] = job_id
            metadata = (
                state.job_metadata if state.job_metadata is not None else body.get("metadata")
            )
            status = state.submit_status
            self._json(201, _job_json(job_id, status, metadata=metadata, error=_failure_of(status)))

    return Handler


class _Server:
    def __init__(self, httpd: ThreadingHTTPServer, state: ServerState) -> None:
        self._httpd = httpd
        self.state = state
        host, port = httpd.server_address[:2]
        self.base_url = f"http://{host}:{port}"


def _start_server() -> _Server:
    state = ServerState()
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(state))
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    srv = _Server(httpd, state)
    srv._thread = thread  # type: ignore[attr-defined]
    return srv


def _stop_server(srv: _Server) -> None:
    srv._httpd.shutdown()
    srv._thread.join(timeout=5)  # type: ignore[attr-defined]


@pytest.fixture(autouse=True)
def _no_ambient_base_url(request, monkeypatch):
    """Keep a developer's own ``COMFY_BASE_URL`` out of the suite.

    ``tests/integration`` is the exception — that suite is pointed at a live
    deployment by this very variable. Restoring it through ``monkeypatch``
    leaves the environment as it was found, either way.
    """
    if "integration" in request.path.parts:
        return
    monkeypatch.delenv(BASE_URL_ENV_VAR, raising=False)
    # The Router target too: a developer with `COMFY_ROUTER_BASE_URL` exported
    # would otherwise send every `models.run` test at their own host — and the
    # default-value assertions would pass or fail on their shell, not the code.
    monkeypatch.delenv(ROUTER_BASE_URL_ENV_VAR, raising=False)


@pytest.fixture(autouse=True)
def _no_ambient_api_key(monkeypatch):
    """Never let the developer's own ``COMFY_API_KEY`` reach a test client.

    Autouse and unconditional: the SDK now falls back to that variable, so a key
    exported in the shell (or on a CI runner running the live gateway e2e job)
    would silently authenticate clients the suite builds deliberately *without*
    one — turning the no-credentials-sent assertions green for the wrong reason.
    The gateway e2e test reads the variable at import time and passes it
    explicitly, so it is unaffected.
    """
    monkeypatch.delenv(API_KEY_ENV_VAR, raising=False)


@pytest.fixture
def server(monkeypatch):
    srv = _start_server()
    # Clients read their target from the environment, so pointing them at the
    # stub is part of standing it up: tests just construct ``Comfy()``.
    monkeypatch.setenv(BASE_URL_ENV_VAR, srv.base_url)
    # Both targets, because the SDK has two: jobs and assets resolve under
    # `COMFY_BASE_URL`, model runs under `COMFY_ROUTER_BASE_URL`. The one stub
    # serves both route families, so pointing both here keeps a `models.run`
    # test a single-server test — the *separate*-origin cases point this second
    # variable at `second_server` themselves.
    monkeypatch.setenv(ROUTER_BASE_URL_ENV_VAR, srv.base_url)
    try:
        yield srv
    finally:
        _stop_server(srv)


@pytest.fixture
def second_server():
    """A second, independent stub server on a different port.

    Gives a test a distinct *origin* from ``server`` — used to prove the
    bearer token is not attached to absolute follow-up links (job.urls.*)
    pointing somewhere other than the configured base_url.
    """
    srv = _start_server()
    try:
        yield srv
    finally:
        _stop_server(srv)
