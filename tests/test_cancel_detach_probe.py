import pytest

from comfy_sdk import AsyncComfy, Comfy, DetachedRequest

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
