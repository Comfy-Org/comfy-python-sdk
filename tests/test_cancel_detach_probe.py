import asyncio

import httpx
import pytest

import comfy_sdk.models
from comfy_sdk import AsyncComfy, AsyncRequestHandle, Comfy, ComfyError, DetachedRequest, InFlight
from comfy_sdk.router_exceptions import ProviderError

MODEL = "acme/fast-sdxl"
INPUT = {"prompt": "a red bicycle"}


@pytest.mark.parametrize("cancel_status", ("ALREADY_COMPLETED", "IN_FLIGHT"))
@pytest.mark.parametrize("async_client", (False, True))
@pytest.mark.asyncio
async def test_subscribe_recovers_after_cancel_refusal(server, cancel_status, async_client):
    state = server.state
    state.queue_cancel_refusal = (
        422 if cancel_status == "IN_FLIGHT" else 409,
        {
            "request_id": state.queue_request_id,
            "status": cancel_status,
            "detail": "in-flight tasks cannot be cancelled",
        },
    )
    state.queue_polls_to_complete = 10_000

    statuses = []

    def on_update(update):
        statuses.append(update.status)
        if cancel_status == "ALREADY_COMPLETED":
            state.queue_polls_to_complete = 0

    if async_client:
        async with AsyncComfy(api_key="comfyui-test-key") as client:
            result = await client.models.subscribe(
                MODEL, INPUT, timeout=0, on_queue_update=on_update
            )
            if cancel_status == "IN_FLIGHT":
                assert isinstance(result, DetachedRequest)
                assert result.request_id == state.queue_request_id
                assert result.model == MODEL
                state.queue_polls_to_complete = 0
                handle = await client.models.handle(result.model, result.request_id)
                assert await handle.get() == state.queue_result
            else:
                assert result == state.queue_result
    else:
        with Comfy(api_key="comfyui-test-key") as client:
            result = client.models.subscribe(MODEL, INPUT, timeout=0, on_queue_update=on_update)
            if cancel_status == "IN_FLIGHT":
                assert isinstance(result, DetachedRequest)
                assert result.request_id == state.queue_request_id
                assert result.model == MODEL
                state.queue_polls_to_complete = 0
                assert (
                    client.models.handle(result.model, result.request_id).get()
                    == state.queue_result
                )
            else:
                assert result == state.queue_result

    if cancel_status == "ALREADY_COMPLETED":
        assert statuses[-1] == "COMPLETED"
    assert state.queue_cancel_count == 1
    assert not state.queue_canceled
    assert state.queue_submit_count == 1


@pytest.mark.parametrize("async_client", (False, True))
@pytest.mark.parametrize(
    "cancel_body",
    (
        {"status": "IN_FLIGHT"},
        {"status": "ALREADY_COMPLETED", "request_id": "another-request"},
        {"error": {"code": "in_flight"}},
        {"error": {"code": "already_completed"}},
        {"status": "IN_FLIGHT", "request_id": "original"},
        {"status": "in_flight", "request_id": "original"},
        {"status": "IN_FLIGHT", "request_id": "original", "error_type": "in_flight"},
    ),
)
@pytest.mark.asyncio
async def test_subscribe_preserves_timeout_for_unverified_cancel_response(
    server, async_client, cancel_body
):
    state = server.state
    if cancel_body.get("request_id") == "original":
        cancel_body = {**cancel_body, "request_id": state.queue_request_id}
    state.queue_cancel_refusal = (409, cancel_body)
    state.queue_polls_to_complete = 10_000

    with pytest.raises(TimeoutError) as caught:
        if async_client:
            async with AsyncComfy(api_key="comfyui-test-key") as client:
                await client.models.subscribe(MODEL, INPUT, timeout=0)
        else:
            with Comfy(api_key="comfyui-test-key") as client:
                client.models.subscribe(MODEL, INPUT, timeout=0)

    assert caught.value.__cause__ is not None
    assert caught.value.__cause__.http_status == 409
    assert state.queue_cancel_count == 1


def test_cancel_matches_canonical_request_id(server):
    state = server.state
    request_id = "62a8970a-31f5-46ca-939c-434c986d8310"
    state.queue_request_id = request_id
    state.queue_cancel_refusal = (422, {"request_id": request_id.upper(), "status": "IN_FLIGHT"})
    with Comfy(api_key="comfyui-test-key") as client:
        handle = client.models.handle(MODEL, request_id)
        with pytest.raises(InFlight):
            handle.cancel()


def test_cancel_after_failed_completion_returns_the_original_provider_error(server):
    state = server.state
    state.queue_cancel_refusal = (
        409,
        {"request_id": state.queue_request_id, "status": "ALREADY_COMPLETED"},
    )
    state.queue_polls_to_complete = 10_000
    state.queue_error_type = "provider_error"

    def on_update(_update):
        state.queue_polls_to_complete = 0

    with Comfy(api_key="comfyui-test-key") as client, pytest.raises(ProviderError) as caught:
        client.models.subscribe(MODEL, INPUT, timeout=0, on_queue_update=on_update)
    assert caught.value.request_handle.request_id == state.queue_request_id
    assert state.queue_submit_count == 1
    assert state.queue_cancel_count == 1


def test_subscribe_keeps_timeout_on_cancel_decoder_recursion_error(server, monkeypatch):
    state = server.state
    state.queue_cancel_refusal = (409, {"status": "IN_FLIGHT"})
    state.queue_polls_to_complete = 10_000
    decode_json = httpx.Response.json

    def fail_cancel_decode(response, **kwargs):
        if response.status_code == 409 and response.request.url.path.endswith("/cancel"):
            raise RecursionError("decoder depth exceeded")
        return decode_json(response, **kwargs)

    monkeypatch.setattr(httpx.Response, "json", fail_cancel_decode)
    with Comfy(api_key="comfyui-test-key") as client, pytest.raises(TimeoutError) as caught:
        client.models.subscribe(MODEL, INPUT, timeout=0)
    assert caught.value.__cause__.http_status == 409
    assert state.queue_cancel_count == 1


async def test_async_subscribe_does_not_cancel_twice_when_recovery_callback_aborts(server):
    state = server.state
    state.queue_cancel_refusal = (
        409,
        {"request_id": state.queue_request_id, "status": "ALREADY_COMPLETED"},
    )
    state.queue_polls_to_complete = 10_000

    async def on_update(update):
        if update.is_completed:
            raise asyncio.CancelledError
        state.queue_polls_to_complete = 0

    async with AsyncComfy(api_key="comfyui-test-key") as client:
        with pytest.raises(asyncio.CancelledError):
            await client.models.subscribe(MODEL, INPUT, timeout=0, on_queue_update=on_update)
    assert state.queue_cancel_count == 1


@pytest.mark.parametrize("async_client", (False, True))
async def test_subscribe_can_keep_timeout_and_original_request_handle(server, async_client):
    state = server.state
    state.queue_cancel_refusal = (
        422,
        {"request_id": state.queue_request_id, "status": "IN_FLIGHT"},
    )
    state.queue_polls_to_complete = 10_000
    with pytest.raises(TimeoutError) as caught:
        if async_client:
            async with AsyncComfy(api_key="comfyui-test-key") as client:
                await client.models.subscribe(MODEL, INPUT, timeout=0, detach_on_timeout=False)
        else:
            with Comfy(api_key="comfyui-test-key") as client:
                client.models.subscribe(MODEL, INPUT, timeout=0, detach_on_timeout=False)
    assert caught.value.request_handle.request_id == state.queue_request_id
    assert isinstance(caught.value.__cause__, InFlight)


async def test_async_cancel_finishes_if_caller_aborts_before_dispatch(server, monkeypatch):
    state = server.state
    state.queue_polls_to_complete = 10_000
    started = asyncio.Event()
    release = asyncio.Event()
    send_cancel = AsyncRequestHandle._cancel_best_effort

    async def delayed_cancel(handle):
        started.set()
        await release.wait()
        await send_cancel(handle)

    monkeypatch.setattr(AsyncRequestHandle, "_cancel_best_effort", delayed_cancel)
    async with AsyncComfy(api_key="comfyui-test-key") as client:
        task = asyncio.create_task(client.models.subscribe(MODEL, INPUT, timeout=0))
        await asyncio.wait_for(started.wait(), timeout=5)
        task.cancel()
        await asyncio.sleep(0)
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert state.queue_cancel_count == 1


@pytest.mark.parametrize("caller_cancels", (False, True))
async def test_async_timeout_recovery_bounds_a_stalled_cancel(server, monkeypatch, caller_cancels):
    state = server.state
    state.queue_polls_to_complete = 10_000
    started = asyncio.Event()
    stalled = asyncio.Event()

    async def stalled_cancel(_handle):
        started.set()
        await stalled.wait()

    monkeypatch.setattr(comfy_sdk.models, "_CANCEL_TIMEOUT", 0)
    monkeypatch.setattr(AsyncRequestHandle, "_cancel_best_effort", stalled_cancel)
    async with AsyncComfy(api_key="comfyui-test-key") as client:
        if caller_cancels:
            task = asyncio.create_task(client.models.subscribe(MODEL, INPUT, timeout=0))
            await asyncio.wait_for(started.wait(), timeout=5)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            with pytest.raises(TimeoutError) as caught:
                await client.models.subscribe(MODEL, INPUT, timeout=0)
            assert caught.value.request_handle.request_id == state.queue_request_id
            assert isinstance(caught.value.__cause__, asyncio.TimeoutError)
    assert started.is_set()


def test_recovery_keeps_handle_when_result_decoder_fails(server, monkeypatch):
    state = server.state
    state.queue_cancel_refusal = (
        409,
        {"request_id": state.queue_request_id, "status": "ALREADY_COMPLETED"},
    )
    state.queue_polls_to_complete = 10_000
    decode_json = httpx.Response.json

    def fail_result_decode(response, **kwargs):
        if response.request.url.path.endswith("/requests/" + state.queue_request_id):
            raise RecursionError("decoder depth exceeded")
        return decode_json(response, **kwargs)

    def on_update(_update):
        state.queue_polls_to_complete = 0

    monkeypatch.setattr(httpx.Response, "json", fail_result_decode)
    with Comfy(api_key="comfyui-test-key") as client, pytest.raises(ComfyError) as caught:
        client.models.subscribe(MODEL, INPUT, timeout=0, on_queue_update=on_update)
    assert caught.value.code == "invalid_response"
    assert caught.value.request_handle.request_id == state.queue_request_id
    assert state.queue_cancel_count == 1
