"""Session and IntegrationJob against the stub server: run by name, read by name."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from conftest import _output_json

from comfy_sdk import AsyncComfy, Comfy
from comfy_sdk.integrations import (
    AsyncIntegrationJob,
    AsyncSession,
    BoundWorkflow,
    IntegrationJob,
    Session,
)

FIXTURES = Path(__file__).parent / "fixtures" / "interface"


def _bound() -> BoundWorkflow:
    data = json.loads((FIXTURES / "wrapper_comfy_interface.json").read_text(encoding="utf-8"))
    # A second, normal-map output on its own save node.
    data["prompt"]["12"] = {"class_type": "SaveImage", "inputs": {"images": ["8", 0]}}
    data["comfy_interface"]["outputs"].append(
        {"name": "normal", "node_id": "12", "kind": "Image", "role": "normal"}
    )
    data["comfy_interface"]["outputs"].append({"name": "hum", "node_id": "13", "kind": "Audio"})
    data["prompt"]["13"] = {"class_type": "SaveAudio", "inputs": {}}
    return BoundWorkflow.from_json(data)


def _outputs() -> list[dict]:
    return [
        _output_json("9", "asset_albedo"),
        _output_json("12", "asset_normal_a"),
        _output_json("12", "asset_normal_b"),
    ]


def test_run_sends_the_values_set_by_name(server) -> None:
    server.state.job_outputs = _outputs()
    wf = _bound()
    wf.set("prompt", "wet slate")
    wf.set("seed", 11)
    with Comfy() as client:
        job = Session(client).run(wf)
    sent = server.state.last_jobs_body["workflow"]
    assert sent["6"]["inputs"]["text"] == "wet slate"
    assert sent["3"]["inputs"]["seed"] == 11
    assert job.inputs["prompt"] == "wet slate" and job.inputs["seed"] == 11
    assert isinstance(job, IntegrationJob) and job.status == "succeeded"


def test_outputs_by_name_and_kind(server) -> None:
    server.state.job_outputs = _outputs()
    with Comfy() as client:
        job = Session(client).run(_bound())
        assert job.output("albedo").id == "asset_albedo"
        assert job.output("Normal").id == "asset_normal_a"  # first result wins
        by_name = job.outputs_by_name()
        assert {k: [o.id for o in v] for k, v in by_name.items()} == {
            "albedo": ["asset_albedo"],
            "normal": ["asset_normal_a", "asset_normal_b"],
            "hum": [],
        }
        assert list(job.outputs_of_kind("Audio")) == ["hum"]
        assert job.output("albedo").to_bytes() == server.state.content_bytes


def test_missing_and_unknown_outputs(server) -> None:
    server.state.job_outputs = _outputs()
    with Comfy() as client:
        job = Session(client).run(_bound())
        with pytest.raises(LookupError, match="no result yet"):
            job.output("hum")
        with pytest.raises(KeyError, match="albedo, normal, hum"):
            job.output("depth")


def test_submit_returns_before_done_and_wraps_the_core_job(server) -> None:
    server.state.job_outputs = _outputs()
    with Comfy() as client:
        job = Session(client).submit(_bound(), metadata={"host": "test"})
        assert job.job.id == job.id
        assert job.status == "queued"
        assert server.state.job_poll_count == 0  # submit didn't wait for the job
        job.result()
        assert job.status == "succeeded"
        assert job.output("albedo").node_id == "9"
    assert server.state.last_jobs_body.get("metadata") == {"host": "test"}


def test_each_run_draws_a_new_seed(server) -> None:
    wf = _bound()  # the manifest's seed default is -1
    seeds = []
    with Comfy() as client:
        session = Session(client)
        for _ in range(2):
            session.run(wf)
            seeds.append(server.state.last_jobs_body["workflow"]["3"]["inputs"]["seed"])
    assert seeds[0] != seeds[1]


async def test_async_session(server) -> None:
    server.state.job_outputs = _outputs()
    wf = _bound()
    wf.set("prompt", "async slate")
    async with AsyncComfy() as client:
        job = await AsyncSession(client).run(wf)
        assert isinstance(job, AsyncIntegrationJob)
        assert job.output("albedo").id == "asset_albedo"
        assert await job.output("albedo").to_bytes() == server.state.content_bytes
        submitted = await AsyncSession(client).submit(wf)
        await submitted.result()
        assert [o.id for o in submitted.outputs_by_name()["normal"]] == [
            "asset_normal_a",
            "asset_normal_b",
        ]
    assert server.state.last_jobs_body["workflow"]["6"]["inputs"]["text"] == "async slate"
