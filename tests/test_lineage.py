"""The low layer's bindings for the asset-lineage and job-inputs reads.

The stub server in conftest.py answers with ``server.state.lineage_body``, or
with ``server.state.lineage_error`` when that is set.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from comfy_low import ApiError
from comfy_low.models import AssetLineageResponse, AssetLineageSourcesResponse, JobInputsResponse
from comfy_sdk import AsyncComfy, Comfy

ASSET = "11111111-1111-4111-8111-111111111111"
JOB = "22222222-2222-4222-8222-222222222222"

GROUP: dict[str, Any] = {
    "count": 1,
    "asset_ids": [ASSET],
    "sources": [{"asset_id": ASSET, "job_id": None}],
    "sources_truncated": False,
    "edit": {"via": "edited", "claimed": True},
}
INPUT: dict[str, Any] = {
    "node_id": "7",
    "slot": "image",
    "item_index": 0,
    # Not a state the spec names: the enums are open, so it must still parse.
    "state": "a_state_added_later",
    "via": None,
    "match": None,
    "digest": None,
    "asset_id": None,
    "reason": None,
    "groups": [GROUP],
    "truncated": True,
    "slot_ref": "slot+/=&token",
}
INPUTS: dict[str, Any] = {
    "inputs_recorded": True,
    "inputs_complete": False,
    "stored_graph": "intact",
    "inputs": [INPUT],
}
LINEAGE: dict[str, Any] = {
    **INPUTS,
    "asset": {"id": ASSET, "hash": None, "edit": None, "sources": None, "sources_truncated": False},
    "job": {
        "id": JOB,
        "create_time": "2026-12-20T00:00:00Z",
        "status": "succeeded",
        "run_by": None,
    },
    "capture": None,
}
# What a caller who cannot read the producing job gets.
LINEAGE_NO_JOB: dict[str, Any] = {
    **LINEAGE,
    "job": None,
    "inputs_recorded": False,
    "stored_graph": None,
    "inputs": [],
}
SOURCES: dict[str, Any] = {"groups": [GROUP], "truncated": False, "next_cursor": "c2"}


def _query(path: str) -> dict[str, list[str]]:
    return parse_qs(urlsplit(path).query)


def test_get_asset_lineage(server) -> None:
    server.state.lineage_body = LINEAGE
    with Comfy() as client:
        got = client._low.get_asset_lineage(ASSET)
    assert isinstance(got, AssetLineageResponse)
    assert got.job is not None and str(got.job.id) == JOB
    assert got.inputs[0].state == "a_state_added_later"
    assert got.inputs[0].slot_ref == "slot+/=&token"
    assert server.state.lineage_paths == [f"/api/v2/assets/{ASSET}/lineage"]


def test_get_asset_lineage_with_an_unreadable_job(server) -> None:
    server.state.lineage_body = LINEAGE_NO_JOB
    with Comfy() as client:
        got = client._low.get_asset_lineage(ASSET)
    assert got.job is None and got.capture is None and got.inputs == []


def test_get_asset_lineage_sources_sends_the_opaque_tokens_unchanged(server) -> None:
    server.state.lineage_body = SOURCES
    with Comfy() as client:
        got = client._low.get_asset_lineage_sources(ASSET, "slot+/=&token", cursor="c+1=", limit=5)
    assert isinstance(got, AssetLineageSourcesResponse)
    assert got.next_cursor == "c2"
    (path,) = server.state.lineage_paths
    assert urlsplit(path).path == f"/api/v2/assets/{ASSET}/lineage/sources"
    assert _query(path) == {"slot_ref": ["slot+/=&token"], "cursor": ["c+1="], "limit": ["5"]}


def test_get_asset_lineage_sources_last_page_and_default_query(server) -> None:
    server.state.lineage_body = {"groups": [], "truncated": False}
    with Comfy() as client:
        got = client._low.get_asset_lineage_sources(ASSET, "s")
    assert got.next_cursor is None
    assert _query(server.state.lineage_paths[0]) == {"slot_ref": ["s"]}


def test_get_job_inputs(server) -> None:
    server.state.lineage_body = INPUTS
    with Comfy() as client:
        got = client._low.get_job_inputs(JOB)
    assert isinstance(got, JobInputsResponse)
    assert got.inputs_complete is False and got.inputs[0].node_id == "7"
    assert server.state.lineage_paths == [f"/api/v2/jobs/{JOB}/inputs"]


@pytest.mark.parametrize(
    ("status", "code"),
    [(404, "asset_not_found"), (501, "not_implemented")],
)
def test_a_refusal_raises_with_its_status_and_code(server, status: int, code: str) -> None:
    server.state.lineage_error = (status, code)
    with Comfy() as client:
        for call in (
            lambda: client._low.get_asset_lineage(ASSET),
            lambda: client._low.get_asset_lineage_sources(ASSET, "s"),
            lambda: client._low.get_job_inputs(JOB),
        ):
            with pytest.raises(ApiError) as caught:
                call()
            assert (caught.value.http_status, caught.value.code) == (status, code)


async def test_async_mirrors_sync(server) -> None:
    async with AsyncComfy() as client:
        server.state.lineage_body = LINEAGE
        assert isinstance(await client._low.get_asset_lineage(ASSET), AssetLineageResponse)
        server.state.lineage_body = SOURCES
        got = await client._low.get_asset_lineage_sources(ASSET, "s&t", cursor="c", limit=2)
        assert isinstance(got, AssetLineageSourcesResponse)
        server.state.lineage_body = INPUTS
        assert isinstance(await client._low.get_job_inputs(JOB), JobInputsResponse)
        server.state.lineage_error = (404, "job_not_found")
        with pytest.raises(ApiError):
            await client._low.get_job_inputs(JOB)
    paths = server.state.lineage_paths
    assert paths[0] == f"/api/v2/assets/{ASSET}/lineage"
    assert _query(paths[1]) == {"slot_ref": ["s&t"], "cursor": ["c"], "limit": ["2"]}
    assert paths[2] == f"/api/v2/jobs/{JOB}/inputs"
