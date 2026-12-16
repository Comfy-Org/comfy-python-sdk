"""Provenance records on integration jobs."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from conftest import _output_json

from comfy_sdk import Comfy
from comfy_sdk.integrations import AsyncSession, Backend, BoundWorkflow, Session
from comfy_sdk.integrations.provenance import PROVENANCE_VERSION, graph_sha256

FIXTURES = Path(__file__).parent / "fixtures" / "interface"


def _wf() -> BoundWorkflow:
    wf = BoundWorkflow.from_file(FIXTURES / "txt2img_api.json")
    wf.set("prompt", "a heroic corgi")
    wf.set("seed", 42)
    return wf


def test_job_provenance(server: Any) -> None:
    server.state.job_outputs = [_output_json("9", "asset_a")]
    backend = Backend.deployment(server.base_url, api_key="secret-key-123", name="stub")
    with Session(backend) as session:
        job = session.run(_wf())
    record = job.provenance()
    assert record["provenance_version"] == PROVENANCE_VERSION
    assert record["job_id"] == job.id
    assert record["backend"] == {"name": "stub", "kind": "deployment"}
    assert record["inputs"]["prompt"] == "a heroic corgi" and record["inputs"]["seed"] == 42
    assert record["graph_sha256"] == graph_sha256(server.state.last_jobs_body["workflow"])
    assert record["sdk_version"]
    assert record["created_at"].startswith(job.job.created_at.isoformat()[:10])
    assert "output_name" not in record
    text = json.dumps(record)  # JSON-serializable as returned
    assert "secret-key-123" not in text


def test_output_provenance(server: Any) -> None:
    server.state.job_outputs = [_output_json("9", "asset_a")]
    with Comfy() as client:
        job = Session(client).run(_wf())
    record = job.provenance("albedo")
    assert record["output_name"] == "albedo"
    assert record["output"] == {"name": "albedo", "node_id": "9", "kind": "Image"}
    assert record["backend"]["kind"] == "local"  # the stub is on loopback
    with pytest.raises(KeyError):
        job.provenance("nope")


def test_graph_digest_is_canonical() -> None:
    a = {"1": {"class_type": "X", "inputs": {"a": 1, "b": "é"}}}
    b = {"1": {"inputs": {"b": "é", "a": 1}, "class_type": "X"}}
    assert graph_sha256(a) == graph_sha256(b)
    assert graph_sha256(a) != graph_sha256({"1": {"class_type": "X", "inputs": {"a": 2}}})


def test_file_inputs_record_path_and_asset_id(server: Any, tmp_path: Path) -> None:
    graph = json.loads((FIXTURES / "txt2img_api.json").read_text(encoding="utf-8"))
    graph["11"] = {"class_type": "LoadImage", "inputs": {"image": ""}}
    wf = BoundWorkflow.from_json(graph)
    name = next(i.name for i in wf.interface.inputs if i.type == "File")
    image = tmp_path / "ref.png"
    image.write_bytes(b"\x89PNG fake")
    wf.set(name, str(image))
    with Comfy() as client:
        job = Session(client).run(wf)
    recorded = job.provenance()["inputs"][name]
    assert recorded["file_path"].endswith("ref.png") and recorded["asset_id"]
    json.dumps(job.provenance())


async def test_async_provenance(server: Any) -> None:
    server.state.job_outputs = [_output_json("9", "asset_a")]
    backend = Backend.deployment(server.base_url, api_key="k", name="stub")
    async with AsyncSession(backend) as session:
        job = await session.run(_wf())
    record = job.provenance("image")
    assert record["backend"]["name"] == "stub" and record["output_name"] == "image"


def test_the_digest_is_of_the_graph_the_job_request_carried(server: Any, tmp_path: Path) -> None:
    graph = json.loads((FIXTURES / "txt2img_api.json").read_text(encoding="utf-8"))
    graph["11"] = {"class_type": "LoadImage", "inputs": {"image": ""}}
    wf = BoundWorkflow.from_json(graph)
    name = next(i.name for i in wf.interface.inputs if i.type == "File")
    image = tmp_path / "ref.png"
    image.write_bytes(b"\x89PNG fake")
    wf.set(name, str(image))
    with Comfy() as client:
        job = Session(client).run(wf)
    sent = server.state.last_workflow
    assert sent["11"]["inputs"]["image"]["__type"] == "core/ASSET"
    assert job.provenance()["graph_sha256"] == graph_sha256(sent)


def _file_workflow(tmp_path: Path) -> BoundWorkflow:
    graph = json.loads((FIXTURES / "txt2img_api.json").read_text(encoding="utf-8"))
    graph["11"] = {"class_type": "LoadImage", "inputs": {"image": ""}}
    wf = BoundWorkflow.from_json(graph)
    image = tmp_path / "ref.png"
    image.write_bytes(b"\x89PNG fake")
    wf.set(next(i.name for i in wf.interface.inputs if i.type == "File"), str(image))
    return wf


def _handle(job: Any) -> Any:
    return job._run.workflow.json["11"]["inputs"]["image"]


def test_the_digest_still_names_the_sent_graph_after_the_asset_is_deleted(
    server: Any, tmp_path: Path
) -> None:
    with Comfy() as client:
        job = Session(client).run(_file_workflow(tmp_path))
        sent = graph_sha256(server.state.last_workflow)
        asset_id = _handle(job).id
        _handle(job).delete()  # clears the handle's id
        assert _handle(job).id is None
    record = job.provenance()
    assert record["graph_sha256"] == sent
    assert next(v for v in record["inputs"].values() if isinstance(v, dict))["asset_id"] == asset_id


async def test_the_async_digest_still_names_the_sent_graph_after_the_asset_is_deleted(
    server: Any, tmp_path: Path
) -> None:
    server.state.job_outputs = [_output_json("9", "asset_a")]
    backend = Backend.deployment(server.base_url, api_key="k")
    async with AsyncSession(backend) as session:
        job = await session.submit(_file_workflow(tmp_path))
        sent = graph_sha256(server.state.last_workflow)
        await _handle(job).delete()
    assert job.provenance()["graph_sha256"] == sent
