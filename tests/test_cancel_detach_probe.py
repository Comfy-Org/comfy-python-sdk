import pytest

from comfy_sdk import AsyncComfy, Comfy, DetachedRequest
from comfy_sdk.router_exceptions import InFlight, ProviderError

MODEL = "acme/fast-sdxl"
INPUT = {"prompt": "a red bicycle"}


@pytest.mark.parametrize("cancel_status", ("ALREADY_COMPLETED", "IN_FLIGHT"))
@pytest.mark.parametrize("async_client", (False, True))
@pytest.mark.asyncio
async def test_subscribe_recovers_after_cancel_refusal(server, cancel_status, async_client):
    state = server.state
    state.queue_cancel_refusal = (
        409,
        {
            "request_id": state.queue_request_id,
            "status": cancel_status,
            "detail": "in-flight tasks cannot be cancelled",
        },
    )
    state.queue_polls_to_complete = 10_000

    def on_update(_update):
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
    state.queue_request_id = request_id.upper()
    state.queue_cancel_refusal = (409, {"request_id": request_id, "status": "IN_FLIGHT"})
    with Comfy(api_key="comfyui-test-key") as client:
        handle = client.models.handle(MODEL, request_id.upper())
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

    with Comfy(api_key="comfyui-test-key") as client, pytest.raises(ProviderError):
        client.models.subscribe(MODEL, INPUT, timeout=0, on_queue_update=on_update)
    assert state.queue_submit_count == 1
    assert state.queue_cancel_count == 1
