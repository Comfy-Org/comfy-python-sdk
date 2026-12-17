import pytest

from comfy_sdk import AsyncComfy, Comfy

MODEL = "acme/fast-sdxl"
INPUT = {"prompt": "a red bicycle"}


@pytest.mark.parametrize("cancel_status", ("ALREADY_COMPLETED", "IN_FLIGHT"))
@pytest.mark.parametrize("async_client", (False, True))
@pytest.mark.asyncio
async def test_timeout_drops_handle_after_cancel_refusal(server, cancel_status, async_client):
    state = server.state
    state.queue_cancel_refusal = (
        409,
        {
            "request_id": state.queue_request_id,
            "status": cancel_status,
        },
    )
    state.queue_polls_to_complete = 10_000

    if async_client:
        async with AsyncComfy(api_key="comfyui-test-key") as client:
            with pytest.raises(TimeoutError) as raised:
                await client.models.subscribe(MODEL, INPUT, timeout=0)
            state.queue_polls_to_complete = 0
            handle = await client.models.handle(MODEL, state.queue_request_id)
            assert await handle.get() == state.queue_result
    else:
        with Comfy(api_key="comfyui-test-key") as client:
            with pytest.raises(TimeoutError) as raised:
                client.models.subscribe(MODEL, INPUT, timeout=0)
            state.queue_polls_to_complete = 0
            assert client.models.handle(MODEL, state.queue_request_id).get() == state.queue_result

    assert not hasattr(raised.value, "request_id")
    assert state.queue_cancel_count == 1
    assert not state.queue_canceled
