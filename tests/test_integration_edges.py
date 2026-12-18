"""Edge cases in the integrations layer: preflight answers, Router bodies, binding rules."""

from __future__ import annotations

import asyncio
import base64
import copy
import json
import random
from pathlib import Path
from typing import Any

import httpx
import pytest
from conftest import _output_json
from test_local import _Stub

from comfy_sdk import Comfy
from comfy_sdk.integrations import (
    AsyncSession,
    Backend,
    Backends,
    BoundModel,
    BoundWorkflow,
    InvalidInputValue,
    InvalidInterface,
    NodeCatalog,
    ProxyError,
    Session,
    WorkflowInterface,
)
from comfy_sdk.integrations import local as local_mod
from comfy_sdk.integrations import session as session_mod
from comfy_sdk.integrations._catalog import acatalog_url, key_accepted
from comfy_sdk.integrations.model import extract_outputs
from comfy_sdk.integrations.preflight import Preflight, _Conn, _finish, _key_status

FIXTURES = Path(__file__).parent / "fixtures"
GRAPH = json.loads((FIXTURES / "interface" / "txt2img_api.json").read_text(encoding="utf-8"))
WAN = json.loads((FIXTURES / "router" / "wan_happywan.json").read_text(encoding="utf-8"))
GEMINI = json.loads((FIXTURES / "router" / "gemini_nano_banana_pro_3.json").read_text("utf-8"))


# --- preflight -----------------------------------------------------------------------


def test_only_a_clear_answer_says_anything_about_the_key() -> None:
    assert key_accepted(404) is True and key_accepted(200) is True
    assert key_accepted(401) is False and key_accepted(403) is False
    assert key_accepted(503) is None and key_accepted(500) is None


def test_a_tokenless_local_profile_hears_the_proxys_refusal() -> None:
    local = _Conn("local", "http://127.0.0.1:8189", "local", None)
    assert _key_status(local, 401) is False
    assert _key_status(local, 404) is None
    assert _key_status(local, 503) is None


def test_unread_local_catalog_means_spend_is_unknown() -> None:
    def pre(**kw: Any) -> Preflight:
        return Preflight(backend="local", backend_kind="local", reachable=True, key_ok=None, **kw)

    assert pre(catalog_checked=False).spends_credits is None
    assert pre(catalog_checked=True).spends_credits is False
    assert pre(catalog_checked=True, partner_nodes=("FluxProNode",)).spends_credits is True


def test_an_empty_catalog_reports_every_node_missing() -> None:
    conn = _Conn("local", "http://127.0.0.1:8189", "local", None)
    result = _finish(conn, BoundWorkflow.from_json(GRAPH), True, None, NodeCatalog({}))
    assert result.catalog_checked and "KSampler" in result.missing_nodes and not result.ok


async def test_async_catalog_falls_back_when_the_proxy_names_no_upstream() -> None:
    stub = _Stub({"/api/v2/health": {"status": "healthy", "upstream": "/"}})
    try:
        async with httpx.AsyncClient() as client:
            url = await acatalog_url(stub.url, "local", client)
    finally:
        stub.close()
    assert url == f"{stub.url}/api/object_info"


# --- sessions ------------------------------------------------------------------------


def test_provenance_keeps_the_path_the_caller_gave(server: Any, tmp_path: Path) -> None:
    graph = copy.deepcopy(GRAPH)
    graph["11"] = {"class_type": "LoadImage", "inputs": {"image": ""}}
    wf = BoundWorkflow.from_json(graph)
    name = next(i.name for i in wf.interface.inputs if i.type == "File")
    image = tmp_path / "textures" / "photo.png"
    image.parent.mkdir()
    image.write_bytes(b"\x89PNG fake")
    wf.set(name, str(image))
    with Comfy() as client:
        job = Session(client).run(wf)
    recorded = job.provenance()["inputs"][name]
    assert recorded["file_path"] == str(image) and recorded["asset_id"]


async def test_async_submit_keeps_the_interface_it_materialized_with(server: Any) -> None:
    server.state.job_outputs = [_output_json("9", "asset_a")]
    wf = BoundWorkflow.from_json(copy.deepcopy(GRAPH))
    used = wf.interface
    async with AsyncSession(Backend.deployment(server.base_url, api_key="k")) as session:
        pending = asyncio.create_task(session.submit(wf))
        await asyncio.sleep(0)  # the task materializes, then waits on the request
        wf.interface = WorkflowInterface()  # the host swaps it while the request is out
        job = await pending
    assert job.interface is used


async def test_closing_the_events_wrapper_closes_the_core_stream(
    server: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    closed: list[bool] = []

    async def core_events() -> Any:
        try:
            yield "first"
            yield "second"
        finally:
            closed.append(True)

    async with AsyncSession(Backend.deployment(server.base_url, api_key="k")) as session:
        job = await session.submit(BoundWorkflow.from_json(copy.deepcopy(GRAPH)))
        monkeypatch.setattr(job.job, "events", core_events)
        events = job.events()
        assert await events.__anext__() == "first"
        await events.aclose()
    assert closed == [True]


def test_a_bad_router_url_in_the_environment_doesnt_stop_a_workflow_session(
    server: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("COMFY_ROUTER_BASE_URL", "not-a-url")
    with Session(Backend.deployment(server.base_url, api_key="k")) as session:
        assert session.client._low.base_url.startswith(server.base_url)


# --- bound workflows -----------------------------------------------------------------


def test_a_file_default_must_be_a_path() -> None:
    manifest = {
        "version": 1,
        "inputs": [
            {"name": "image", "node_id": "1", "input": "image", "type": "File", "default": 3}
        ],
        "outputs": [],
    }
    with pytest.raises(InvalidInterface) as err:
        WorkflowInterface.from_manifest(manifest)
    assert err.value.path == "inputs[0].default"


def test_two_inputs_on_one_widget_is_a_problem() -> None:
    doc = {
        "comfy_interface": {
            "version": 1,
            "inputs": [
                {"name": "a", "node_id": "3", "input": "steps", "type": "Int"},
                {"name": "b", "node_id": "3", "input": "steps", "type": "Int"},
            ],
            "outputs": [],
        },
        "prompt": copy.deepcopy(GRAPH),
    }
    wf = BoundWorkflow.from_json(doc)
    assert any("both point at widget 'steps'" in p for p in wf.problems())
    with pytest.raises(InvalidInterface):
        wf.materialize()


def test_a_wrapper_keeps_its_linear_data() -> None:
    doc = {"prompt": copy.deepcopy(GRAPH), "linearData": {"inputs": [["6", "text"]]}}
    wf = BoundWorkflow.from_json(doc)
    assert wf.interface.origin == "linear_data"
    assert [i.name for i in wf.interface.inputs] == ["prompt"]


def test_materialize_leaves_the_bound_graph_unchanged() -> None:
    wf = BoundWorkflow.from_json(copy.deepcopy(GRAPH))
    before = copy.deepcopy(wf.workflow.json)
    wf.set("seed", 7)
    wf.set("steps", 3)
    wf.materialize(rng=random.Random(1))
    assert wf.workflow.json == before


# --- Router models -------------------------------------------------------------------


def test_a_prompt_over_the_schemas_length_is_refused() -> None:
    model = BoundModel.from_schema(WAN)
    limit = model.interface.input("prompt").hints["max_length"]
    model.set("prompt", "x" * limit)
    with pytest.raises(InvalidInputValue, match="characters long"):
        model.set("prompt", "x" * (limit + 1))


def test_a_required_object_is_sent_even_when_empty() -> None:
    model = BoundModel.from_schema(WAN)
    model.set("resolution", "720P")
    body, _ = model.body()
    assert body["input"] == {} and body["parameters"]["resolution"] == "720P"


def test_gemini_takes_a_url_as_file_data_and_a_data_uri_inline() -> None:
    model = BoundModel.from_schema(GEMINI)
    model.update({"prompt": "x", "image": "https://example.invalid/ref.jpg"})
    part = model.body()[0]["contents"][0]["parts"][1]
    assert part == {
        "fileData": {"mimeType": "image/jpeg", "fileUri": "https://example.invalid/ref.jpg"}
    }
    model.set("image", "data:image/webp;base64,UklGRg==")
    part = model.body()[0]["contents"][0]["parts"][1]
    assert part == {"inlineData": {"mimeType": "image/webp", "data": "UklGRg=="}}


def test_a_router_model_refuses_an_uploaded_asset(server: Any, tmp_path: Path) -> None:
    image = tmp_path / "ref.png"
    image.write_bytes(b"\x89PNG fake")
    model = BoundModel.from_schema(GEMINI)
    with Comfy() as client:
        handle = client.assets.from_file(str(image))
        with pytest.raises(InvalidInputValue, match="not an uploaded asset"):
            model.set("image", handle)
    model.set("image", str(image))  # a local path still works


def test_one_bad_gemini_part_keeps_the_others() -> None:
    good = base64.b64encode(b"png bytes").decode()
    response = {
        "candidates": [
            {
                "content": {
                    "parts": [
                        {"inlineData": {"mimeType": "image/png", "data": "A"}},
                        {"inlineData": {"mimeType": "image/png", "data": good}},
                    ]
                }
            }
        ]
    }
    outputs = extract_outputs("gemini", response)
    assert [o.data for o in outputs] == [b"png bytes"]


# --- second review -------------------------------------------------------------------


def test_app_mode_never_offers_a_connection_or_a_missing_output() -> None:
    doc = {
        "prompt": copy.deepcopy(GRAPH),
        "linearData": {"inputs": [["6", "text"], ["6", "clip"]], "outputs": [9, "42"]},
    }
    interface = BoundWorkflow.from_json(doc).interface
    assert [(i.node_id, i.input) for i in interface.inputs] == [("6", "text")]
    assert [o.node_id for o in interface.outputs] == ["9"]


async def test_overlapping_first_reads_each_get_their_own_catalog(
    server: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    first_in = asyncio.Event()
    release = asyncio.Event()
    lists = iter([NodeCatalog({"KSampler": {}}), NodeCatalog({"SaveImage": {}})])

    async def fetch(conn: Any, http: Any) -> NodeCatalog:
        found = next(lists)
        if not first_in.is_set():
            first_in.set()
            await release.wait()  # the first read is still out when the second starts
        return found

    monkeypatch.setattr(session_mod, "afetch_catalog", fetch)
    async with AsyncSession(Backend.deployment(server.base_url, api_key="k")) as session:
        first = asyncio.create_task(session.catalog())
        await first_in.wait()
        second = await session.catalog()
        release.set()
        assert (await first) is not None and "KSampler" in (await first).nodes
        assert second is not None and "SaveImage" in second.nodes


def test_a_seed_linked_to_another_node_keeps_its_link() -> None:
    wf = BoundWorkflow.from_json(copy.deepcopy(GRAPH))
    seed = wf.interface.input("seed")
    wf.set_input(seed.node_id, seed.input, ["12", 0])
    run = wf.materialize(rng=random.Random(1))
    assert run.workflow.json[seed.node_id]["inputs"][seed.input] == ["12", 0]


def test_a_local_profile_keeps_its_own_token_source_through_a_save() -> None:
    backends = Backends()
    backends.add(Backend(name="proxy", kind="local", base_url="http://127.0.0.1:8189",
                         api_key_env="MY_PROXY_TOKEN"))  # fmt: skip
    data = json.loads(json.dumps(backends.to_dict()))
    assert data["backends"]["proxy"]["api_key_env"] == "MY_PROXY_TOKEN"
    assert Backends.from_dict(data).get("proxy").api_key_env == "MY_PROXY_TOKEN"
    shared = {"backends": {"p": {"kind": "local", "api_key_env": "COMFY_API_KEY"}}}
    assert Backends.from_dict(shared).get("p").api_key_env is None


@pytest.mark.parametrize(
    "token,answers,refused",
    [
        (None, {None: None}, "couldn't confirm"),  # no answer, or a 500
        ("t", {None: False, "t": None}, "couldn't confirm"),
        ("t", {None: True, "t": True}, "without a token"),
        ("t", {None: False, "t": False}, "rejects this token"),
        (None, {None: False}, "requires a token"),
    ],
)
def test_proxy_reuse_needs_a_clear_answer(
    monkeypatch: pytest.MonkeyPatch, token: str | None, answers: dict[Any, Any], refused: str
) -> None:
    monkeypatch.setattr(local_mod, "_lets_in", lambda url, tok: answers[tok])
    with pytest.raises(ProxyError, match=refused):
        local_mod._check_reuse_auth("http://127.0.0.1:8189", 8189, token)


def test_proxy_reuse_goes_ahead_on_a_clear_yes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(local_mod, "_lets_in", lambda url, tok: tok == "t")
    local_mod._check_reuse_auth("http://127.0.0.1:8189", 8189, "t")
    monkeypatch.setattr(local_mod, "_lets_in", lambda url, tok: True)
    local_mod._check_reuse_auth("http://127.0.0.1:8189", 8189, None)


def test_regeneration_fails_when_an_old_file_cant_be_removed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import sys

    sys.path.insert(0, str(Path(__file__).parent.parent / "scripts"))
    try:
        import gen_conformance as gen
    finally:
        sys.path.pop(0)

    def refuse(path: Any) -> None:
        raise PermissionError(f"read-only: {path}")

    monkeypatch.setattr(gen, "OUT", tmp_path)
    monkeypatch.setattr(gen, "build", lambda: {"index.json": "{}"})
    monkeypatch.setattr(gen.shutil, "rmtree", refuse)
    monkeypatch.setattr(sys, "argv", ["gen_conformance.py"])
    with pytest.raises(PermissionError):
        gen.main()
    assert not (tmp_path / "index.json").exists()
    # every key --check compares is a POSIX path
    (tmp_path / "cases").mkdir()
    (tmp_path / "cases" / "bind.json").write_text("{}", encoding="utf-8")
    assert list(gen._committed()) == ["cases/bind.json"]
