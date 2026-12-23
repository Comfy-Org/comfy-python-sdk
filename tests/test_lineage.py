"""The low layer's bindings for the three lineage reads.

The stub server in conftest.py answers them with ``server.state.lineage_body``,
or with ``server.state.lineage_error`` when that is set.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from comfy_low import ApiError, AsyncComfyLow, ComfyLow
from comfy_low.models import (
    AssetLineageResponse,
    AssetLineageSourcesResponse,
    JobInputsResponse,
)

ASSET_ID = "11111111-1111-4111-8111-111111111111"
JOB_ID = "22222222-2222-4222-8222-222222222222"

GROUP = {
    "count": 1,
    "asset_ids": [ASSET_ID],
    "sources": [{"asset_id": ASSET_ID, "job_id": None}],
    "sources_truncated": False,
    "edit": {"via": "edited", "claimed": True},
}
INPUTS = {
    "inputs_recorded": True,
    "inputs_complete": True,
    "stored_graph": "intact",
    "inputs": [
        {
            "node_id": "10",
            "slot": "image",
            "item_index": 0,
            "state": "a_state_added_later",
            "via": "upload",
            "match": "digest",
            "digest": "blake3:" + "a" * 64,
            "asset_id": None,
            "reason": None,
            "groups": [GROUP],
            "truncated": True,
            "slot_ref": "slot/1+a=",
        }
    ],
}
LINEAGE = {
    "asset": {
        "id": ASSET_ID,
        "hash": None,
        "edit": None,
        "sources": None,
        "sources_truncated": False,
    },
    "job": {
        "id": JOB_ID,
        "create_time": "2026-12-01T00:00:00Z",
        "status": "succeeded",
        "run_by": None,
    },
    "capture": None,
    **INPUTS,
}

CALLS = [
    ("get_asset_lineage", (ASSET_ID,), "asset_not_found"),
    ("get_asset_lineage_sources", (ASSET_ID, "slot"), "asset_not_found"),
    ("get_job_inputs", (JOB_ID,), "job_not_found"),
]


async def _call(server, is_async: bool, method: str, *args: Any, **kwargs: Any) -> Any:
    if is_async:
        async with AsyncComfyLow(server.base_url, api_key="ck_test") as low:
            return await getattr(low, method)(*args, **kwargs)
    with ComfyLow(server.base_url, api_key="ck_test") as sync_low:
        return getattr(sync_low, method)(*args, **kwargs)


@pytest.mark.parametrize("is_async", [False, True])
async def test_get_asset_lineage(server, is_async: bool) -> None:
    server.state.lineage_body = LINEAGE
    lineage = await _call(server, is_async, "get_asset_lineage", ASSET_ID)
    assert isinstance(lineage, AssetLineageResponse)
    assert str(lineage.asset.id) == ASSET_ID
    assert lineage.job is not None and str(lineage.job.id) == JOB_ID
    assert lineage.inputs[0].state == "a_state_added_later"
    assert server.state.lineage_paths == [f"/api/v2/assets/{ASSET_ID}/lineage"]


@pytest.mark.parametrize("is_async", [False, True])
async def test_get_asset_lineage_sources(server, is_async: bool) -> None:
    server.state.lineage_body = {"groups": [GROUP], "truncated": False, "next_cursor": "c2"}
    page = await _call(
        server,
        is_async,
        "get_asset_lineage_sources",
        ASSET_ID,
        "slot/1+a=",
        cursor="c&1",
        limit=20,
    )
    assert isinstance(page, AssetLineageSourcesResponse)
    assert page.groups[0].count == 1
    assert page.next_cursor == "c2"
    sent = urlsplit(server.state.lineage_paths[0])
    assert sent.path == f"/api/v2/assets/{ASSET_ID}/lineage/sources"
    assert parse_qs(sent.query) == {"slot_ref": ["slot/1+a="], "cursor": ["c&1"], "limit": ["20"]}


@pytest.mark.parametrize("is_async", [False, True])
async def test_get_asset_lineage_sources_omits_unset_parameters(server, is_async: bool) -> None:
    server.state.lineage_body = {"groups": [], "truncated": False}
    page = await _call(server, is_async, "get_asset_lineage_sources", ASSET_ID, "slot")
    assert page.next_cursor is None
    assert server.state.lineage_paths == [
        f"/api/v2/assets/{ASSET_ID}/lineage/sources?slot_ref=slot"
    ]


@pytest.mark.parametrize("is_async", [False, True])
@pytest.mark.parametrize("job", [JOB_ID, f"/api/v2/jobs/{JOB_ID}/inputs"])
async def test_get_job_inputs(server, is_async: bool, job: str) -> None:
    server.state.lineage_body = INPUTS
    result = await _call(server, is_async, "get_job_inputs", job)
    assert isinstance(result, JobInputsResponse)
    assert result.inputs[0].slot_ref == "slot/1+a="
    assert server.state.lineage_paths == [f"/api/v2/jobs/{JOB_ID}/inputs"]


@pytest.mark.parametrize("is_async", [False, True])
@pytest.mark.parametrize("status", [404, 501])
@pytest.mark.parametrize(("method", "args", "not_found_code"), CALLS)
async def test_lineage_refusals_keep_their_status_and_code(
    server, is_async: bool, status: int, method: str, args: tuple[str, ...], not_found_code: str
) -> None:
    code = not_found_code if status == 404 else "not_implemented"
    server.state.lineage_error = (status, code)
    with pytest.raises(ApiError) as caught:
        await _call(server, is_async, method, *args)
    assert caught.value.http_status == status
    assert caught.value.code == code
