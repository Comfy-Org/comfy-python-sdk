"""Projects (preview) on Cloud and deployment backends.

A backend's ``project_id`` must reach the job submission and every upload its
workflow makes, so a session's assets and jobs always share one project.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from conftest import _output_json

from comfy_sdk.integrations import AsyncSession, Backend, Backends, BoundWorkflow, Session

FIXTURES = Path(__file__).parent / "fixtures" / "interface"


def _wf(tmp_path: Path) -> BoundWorkflow:
    graph = json.loads((FIXTURES / "txt2img_api.json").read_text(encoding="utf-8"))
    graph["11"] = {"class_type": "LoadImage", "inputs": {"image": ""}}
    wf = BoundWorkflow.from_json(graph)
    image = tmp_path / "ref.png"
    image.write_bytes(b"\x89PNG project")
    wf.set(next(i.name for i in wf.interface.inputs if i.type == "File"), str(image))
    return wf


def _sent(server: Any) -> list[tuple[str, str | None]]:
    """(method + path, project header) for every call that carried one."""
    return [(f"{m} {p.split('?')[0]}", v) for m, p, v in server.state.project_headers if v]


def _writes(server: Any) -> list[tuple[str, str | None]]:
    """(method + path, project header or None) for every upload and job write."""
    calls = [(f"{m} {p.split('?')[0]}", v) for m, p, v in server.state.project_headers]
    writes = [
        (c, v) for c, v in calls if c.startswith("POST /api/v2/assets") or c == "POST /api/v2/jobs"
    ]
    assert any(c.startswith("POST /api/v2/assets") for c, _ in writes), "no upload was made"
    assert any(c == "POST /api/v2/jobs" for c, _ in writes), "no job was submitted"
    return writes


# --- profiles --------------------------------------------------------------------------


def test_cloud_and_deployment_take_a_project() -> None:
    assert Backend.cloud(project_id="p-1").project_id == "p-1"
    dep = Backend.deployment("https://example.invalid/d", project_id="p-2")
    assert dep.project_id == "p-2" and "project_id='p-2'" in repr(dep)
    assert Backend.cloud(project_id="").project_id is None  # "" means unset
    assert Backend.cloud().with_project("p-3").project_id == "p-3"
    assert Backend.cloud(project_id="p-1").with_project(None).project_id is None


@pytest.mark.parametrize(
    ("make", "match"),
    [
        (lambda: Backend.local().with_project("p-1"), "only cloud and deployment"),
        (lambda: Backend.router().with_project("p-1"), "only cloud and deployment"),
        (lambda: Backend.cloud(project_id="has space"), "1-128 visible ASCII"),
        (lambda: Backend.cloud(project_id="x" * 129), "1-128 visible ASCII"),
    ],
)
def test_project_is_refused_where_it_cant_apply(make: Any, match: str) -> None:
    with pytest.raises(ValueError, match=match):
        make()


def test_project_round_trips_through_settings() -> None:
    backends = Backends.from_dict(
        {
            "backends": {
                "default": "team",
                "team": {"kind": "cloud", "project_id": "p-1"},
                "build": {"kind": "deployment", "base_url": "https://example.invalid/d"},
            }
        }
    )
    assert backends.get("team").project_id == "p-1"
    assert backends.get("build").project_id is None
    data = backends.to_dict()["backends"]
    assert data["team"]["project_id"] == "p-1" and "project_id" not in data["build"]
    with pytest.raises(ValueError, match="only cloud and deployment"):
        Backends.from_dict({"local": {"kind": "local", "project_id": "p-1"}})
    with pytest.raises(ValueError, match="must be a string"):
        Backends.from_dict({"team": {"kind": "cloud", "project_id": 7}})


# --- sessions ----------------------------------------------------------------------------


def test_session_places_the_job_and_its_uploads_in_the_project(server: Any, tmp_path: Path) -> None:
    server.state.job_outputs = [_output_json("9", "asset_a")]
    backend = Backend.deployment(server.base_url, api_key="k", name="team", project_id="p-1")
    with Session(backend) as session:
        assert session.project_id == "p-1"
        job = session.run(_wf(tmp_path))
    sent = _sent(server)
    assert any(call.startswith("POST /api/v2/assets") for call, _ in sent)
    assert any(call == "POST /api/v2/jobs" for call, _ in sent)
    assert {value for _, value in sent} == {"p-1"}
    assert job.project_id == "p-1"
    assert job.provenance()["backend"] == {
        "name": "team",
        "kind": "deployment",
        "project_id": "p-1",
    }


def test_a_per_call_project_wins_for_the_job_and_its_uploads(server: Any, tmp_path: Path) -> None:
    server.state.job_outputs = [_output_json("9", "asset_a")]
    backend = Backend.deployment(server.base_url, api_key="k", project_id="p-1")
    with Session(backend) as session:
        job = session.run(_wf(tmp_path), project_id="p-2")
    assert all(value == "p-2" for _, value in _writes(server))
    assert job.provenance()["backend"]["project_id"] == "p-2"


def test_no_project_sends_no_header_and_records_none(server: Any, tmp_path: Path) -> None:
    server.state.job_outputs = [_output_json("9", "asset_a")]
    with Session(Backend.deployment(server.base_url, api_key="k")) as session:
        assert session.project_id is None
        job = session.run(_wf(tmp_path))
    assert _sent(server) == []
    assert job.project_id is None and "project_id" not in job.provenance()["backend"]


async def test_async_session_places_the_job_in_the_project(server: Any, tmp_path: Path) -> None:
    server.state.job_outputs = [_output_json("9", "asset_a")]
    backend = Backend.deployment(server.base_url, api_key="k", project_id="p-1")
    async with AsyncSession(backend) as session:
        job = await session.submit(_wf(tmp_path))
    assert all(value == "p-1" for _, value in _writes(server))
    assert job.project_id == "p-1"
