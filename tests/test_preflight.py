"""Preflight and the spend guard, against the stub server and small local stubs.

The ``server`` stub plays Cloud (``/api/object_info`` behind the key). For a
local backend, one tiny stub plays comfy-api-proxy (``/api/v2/health``) and
another plays ComfyUI (``/object_info``), so the proxy-to-ComfyUI hop is
tested without either installed.
"""

from __future__ import annotations

import copy
import json
import socket
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from comfy_sdk import Comfy
from comfy_sdk.integrations import (
    AsyncSession,
    Backend,
    BoundWorkflow,
    NodeCatalog,
    Preflight,
    Session,
    SpendNotAllowed,
)

FIXTURES = Path(__file__).parent / "fixtures" / "interface"
_GRAPH = json.loads((FIXTURES / "txt2img_api.json").read_text(encoding="utf-8"))
_CLASSES = sorted({n["class_type"] for n in _GRAPH.values()})


def _catalog(*, partner: bool = True, drop: tuple[str, ...] = ()) -> dict[str, Any]:
    nodes: dict[str, Any] = {c: {"display_name": c, "input": {}} for c in _CLASSES if c not in drop}
    if partner:
        nodes["FluxProNode"] = {"display_name": "Flux Pro", "api_node": True}
    return nodes


def _wf(*, partner: bool = False) -> BoundWorkflow:
    graph = copy.deepcopy(_GRAPH)
    if partner:
        graph["20"] = {"class_type": "FluxProNode", "inputs": {"prompt": "x"}}
    return BoundWorkflow.from_json(graph)


def _cloud(server: Any) -> Backend:
    return Backend.deployment(server.base_url, api_key="test-key", name="stub-cloud")


def _closed_url() -> str:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return f"http://127.0.0.1:{sock.getsockname()[1]}"


# --- NodeCatalog -----------------------------------------------------------


def test_node_catalog_lookups() -> None:
    cat = NodeCatalog.from_object_info({**_catalog(), "junk": 3})
    assert "KSampler" in cat and "junk" not in cat
    assert cat.missing(["KSampler", "Nope", "Nope"]) == ("Nope",)
    assert cat.partner(["FluxProNode", "KSampler", "Nope"]) == ("FluxProNode",)
    assert cat.display_names()["FluxProNode"] == "Flux Pro"
    with pytest.raises(ValueError):
        NodeCatalog.from_object_info([1, 2])


# --- preflight on a Cloud-shaped backend -----------------------------------------


def test_preflight_all_clear(server: Any) -> None:
    server.state.object_info = _catalog()
    with Session(_cloud(server)) as session:
        result = session.preflight(_wf())
    assert isinstance(result, Preflight)
    assert (result.reachable, result.key_ok, result.catalog_checked) == (True, True, True)
    assert result.missing_nodes == () and result.partner_nodes == ()
    assert result.spends_credits  # every run on a deployment is billed
    assert result.ok and result.messages() == ["Runs on stub-cloud spend Comfy Credits."]
    assert server.state.last_auth_header == "Bearer test-key"


def test_preflight_reports_missing_and_partner_nodes(server: Any) -> None:
    server.state.object_info = _catalog(drop=("SaveImage",))
    with Session(_cloud(server)) as session:
        result = session.preflight(_wf(partner=True))
    assert result.missing_nodes == ("SaveImage",)
    assert result.partner_nodes == ("FluxProNode",) and result.spends_credits
    assert not result.ok
    text = " ".join(result.messages())
    assert "missing nodes: SaveImage" in text and "spend Comfy Credits" in text


def test_preflight_reports_a_rejected_key(server: Any) -> None:
    server.state.object_info = _catalog()
    server.state.sso_required = {"organization_id": None}
    with Session(_cloud(server)) as session:
        result = session.preflight(_wf())
    assert result.reachable and result.key_ok is False
    assert not result.catalog_checked and not result.ok
    assert server.state.object_info_hits == 0  # no catalog request with a bad key
    assert result.messages() == ["stub-cloud rejected the API key."]


def test_preflight_reports_an_unreachable_backend() -> None:
    backend = Backend.deployment(_closed_url(), api_key="k", name="gone")
    with Session(backend) as session:
        result = session.preflight(_wf())
    assert (result.reachable, result.key_ok, result.catalog_checked) == (False, None, False)
    assert result.messages() == ["gone did not answer."]


def test_preflight_without_a_catalog_says_nodes_were_not_checked(server: Any) -> None:
    with Session(_cloud(server)) as session:
        result = session.preflight(_wf())
    assert result.ok and not result.catalog_checked
    assert "weren't checked" in result.messages()[0]
    assert result.spends_credits and result.backend_kind == "deployment"


def test_preflight_includes_input_problems(server: Any) -> None:
    server.state.object_info = _catalog()
    graph = copy.deepcopy(_GRAPH)
    wf = BoundWorkflow.from_json(graph)
    del wf.workflow.json["6"]  # the prompt input's node disappears
    with Session(_cloud(server)) as session:
        result = session.preflight(wf)
    assert result.input_problems and not result.ok


def test_catalog_is_read_once_per_session(server: Any) -> None:
    server.state.object_info = _catalog()
    with Session(_cloud(server)) as session:
        session.preflight(_wf())
        session.preflight(_wf())
        assert server.state.object_info_hits == 1
        session.preflight(_wf(), refresh=True)
        assert server.state.object_info_hits == 2


def test_preflight_refuses_a_router_backend() -> None:
    with Session(Backend.router(api_key="k")) as session, pytest.raises(ValueError):
        session.preflight(_wf())


def test_a_session_built_from_a_client(server: Any) -> None:
    server.state.object_info = _catalog()
    with Comfy(api_key="client-key") as client:
        result = Session(client).preflight(_wf(partner=True))
    assert result.partner_nodes == ("FluxProNode",)
    assert server.state.last_auth_header == "Bearer client-key"


# --- the spend guard ---------------------------------------------------------------
#
# The stub server is on loopback, so ``Backend.local(server.base_url)`` is a
# local backend that isn't a proxy: its catalog falls back to /api/object_info.


def _local(server: Any) -> Backend:
    return Backend.local(server.base_url)


def test_guard_refuses_any_run_on_a_charging_backend(server: Any) -> None:
    server.state.object_info = _catalog()
    with Session(_cloud(server), allow_spend=False) as session:
        with pytest.raises(SpendNotAllowed, match="runs on stub-cloud spend") as err:
            session.run(_wf())
    assert err.value.partner_nodes == () and err.value.code == "spend_not_allowed"
    assert server.state.last_jobs_body is None
    assert server.state.object_info_hits == 0  # refused without reading the catalog


def test_guard_refuses_partner_nodes_locally_before_any_job(server: Any) -> None:
    server.state.object_info = _catalog()
    with Session(_local(server), allow_spend=False) as session:
        with pytest.raises(SpendNotAllowed) as err:
            session.run(_wf(partner=True))
        with pytest.raises(SpendNotAllowed):
            session.submit(_wf(partner=True))
    assert err.value.partner_nodes == ("FluxProNode",)
    assert "allow_spend=True" in str(err.value)
    assert server.state.last_jobs_body is None


def test_guard_lets_a_free_local_workflow_run(server: Any) -> None:
    server.state.object_info = _catalog()
    with Session(_local(server), allow_spend=False) as session:
        assert not session.preflight(_wf()).spends_credits
        job = session.run(_wf())
    assert job.status == "succeeded" and server.state.last_jobs_body is not None


def test_guard_fails_closed_without_a_catalog(server: Any) -> None:
    with Session(_local(server), allow_spend=False) as session:
        with pytest.raises(SpendNotAllowed, match="couldn't read") as err:
            session.run(_wf())
    assert err.value.partner_nodes == ()
    assert server.state.last_jobs_body is None


def test_spend_is_allowed_by_default(server: Any) -> None:
    server.state.object_info = _catalog()
    with Session(_cloud(server)) as session:
        session.run(_wf(partner=True))
    assert server.state.object_info_hits == 0  # no guard, no catalog read


# --- a local backend: proxy, then ComfyUI's own catalog ---------------------------------


class _Stub:
    def __init__(self, routes: dict[str, Any]) -> None:
        self.routes = routes
        self.auth: list[str] = []
        stub = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                stub.auth.append(self.headers.get("Authorization", ""))
                body = stub.routes.get(self.path.split("?")[0])
                data = json.dumps(body).encode() if body is not None else b"{}"
                self.send_response(200 if body is not None else 404)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args: Any) -> None:
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def local_pair() -> Iterator[tuple[_Stub, _Stub]]:
    comfyui = _Stub({"/object_info": _catalog()})
    proxy = _Stub({"/api/v2/health": {"status": "healthy", "upstream": comfyui.url}})
    yield proxy, comfyui
    proxy.close()
    comfyui.close()


def test_local_reads_comfyuis_catalog_without_the_token(local_pair: Any) -> None:
    proxy, comfyui = local_pair
    with Session(Backend.local(proxy.url, token="proxy-token")) as session:
        result = session.preflight(_wf(partner=True))
    assert result.catalog_checked and result.partner_nodes == ("FluxProNode",)
    assert result.key_ok is True  # the proxy answered without 401
    assert comfyui.auth == [""]  # ComfyUI never saw the proxy token
    assert "Bearer proxy-token" in proxy.auth


def test_local_without_a_token_needs_no_key(local_pair: Any) -> None:
    proxy, _ = local_pair
    with Session(Backend.local(proxy.url)) as session:
        result = session.preflight(_wf())
    assert result.key_ok is None and result.ok


# --- async mirror ----------------------------------------------------------------------


async def test_async_preflight_and_guard(server: Any, local_pair: Any) -> None:
    server.state.object_info = _catalog()
    async with AsyncSession(_cloud(server), allow_spend=False) as cloud:
        with pytest.raises(SpendNotAllowed, match="runs on stub-cloud"):
            await cloud.run(_wf())
    async with AsyncSession(_local(server), allow_spend=False) as session:
        result = await session.preflight(_wf(partner=True))
        assert result.partner_nodes == ("FluxProNode",) and result.key_ok is None
        with pytest.raises(SpendNotAllowed):
            await session.run(_wf(partner=True))
        job = await session.run(_wf())
        assert job.status == "succeeded"
    assert server.state.object_info_hits == 1

    proxy, comfyui = local_pair
    async with AsyncSession(Backend.local(proxy.url)) as local:
        assert (await local.catalog()) is not None
    assert comfyui.auth == [""]


# --- catalog freshness ---------------------------------------------------------------


def test_a_failed_refresh_drops_the_old_catalog(server: Any) -> None:
    server.state.object_info = _catalog()
    with Session(_local(server), allow_spend=False) as session:
        assert session.catalog() is not None
        server.state.object_info = None  # the next read fails
        assert session.catalog(refresh=True) is None
        with pytest.raises(SpendNotAllowed, match="couldn't read"):
            session.run(_wf())
    assert server.state.last_jobs_body is None


def test_an_empty_catalog_replaces_the_old_one(server: Any) -> None:
    server.state.object_info = _catalog()
    with Session(_local(server)) as session:
        session.catalog()
        server.state.object_info = {}
        refreshed = session.catalog(refresh=True)
    assert refreshed is not None and len(refreshed) == 0


def test_preflight_keeps_a_catalog_it_did_not_read(server: Any) -> None:
    server.state.object_info = _catalog()
    with Session(_local(server)) as session:
        first = session.catalog()
        session.preflight(_wf())
        assert session.catalog() is first


def test_guard_rereads_the_catalog_for_an_unknown_node(server: Any) -> None:
    server.state.object_info = _catalog(partner=False)
    with Session(_local(server), allow_spend=False) as session:
        session.catalog()
        # The backend gains a Partner Node after the session read its list.
        server.state.object_info = _catalog()
        with pytest.raises(SpendNotAllowed) as err:
            session.run(_wf(partner=True))
    assert err.value.partner_nodes == ("FluxProNode",)
    assert server.state.object_info_hits == 2
    assert server.state.last_jobs_body is None


def test_guard_refuses_a_node_the_catalog_still_lacks(server: Any) -> None:
    server.state.object_info = _catalog(partner=False)
    with Session(_local(server), allow_spend=False) as session:
        with pytest.raises(SpendNotAllowed, match="has no FluxProNode"):
            session.run(_wf(partner=True))
    assert server.state.last_jobs_body is None
