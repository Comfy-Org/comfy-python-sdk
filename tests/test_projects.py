"""Projects (preview): the ``X-Comfy-Project-ID`` header and ``client.projects``.

The header goes only on the four calls the server reads it on (job submission,
asset upload, from-hash and the by-hash probe) — never on reads, downloads,
the projects routes or Comfy Router — and a per-call project wins over the
client default. With no project anywhere no request carries it at all.
"""

from __future__ import annotations

import io

import pytest

from comfy_low.transport import _Prepared
from comfy_sdk import (
    AsyncComfy,
    Comfy,
    ComfyError,
    Forbidden,
    NotFound,
    Project,
    ProjectList,
    ProjectMember,
    ProjectMemberList,
    RateLimited,
    Unauthorized,
)

_GRAPH = {"3": {"class_type": "KSampler", "inputs": {}}}


def _jobs_headers(server) -> list[str | None]:
    return [v for (m, p, v) in server.state.project_headers if m == "POST" and p == "/api/v2/jobs"]


# -- the header --------------------------------------------------------------


def test_no_project_sends_no_header_and_headers_are_unchanged(server) -> None:
    with Comfy() as client:
        client.submit(client.workflows.from_json(_GRAPH)).refresh()
    assert all(v is None for (_, _, v) in server.state.project_headers)
    p = _Prepared("https://cloud.example", "k")
    assert p.headers("https://cloud.example/api/v2/jobs") == {
        "User-Agent": p._user_agent,
        "Authorization": "Bearer k",
    }


@pytest.mark.parametrize("empty", [None, ""])
def test_empty_project_means_unset(server, empty) -> None:
    with Comfy(project_id=empty) as client:
        client.submit(client.workflows.from_json(_GRAPH), project_id=empty)
    assert _jobs_headers(server) == [None]


def test_header_only_on_submit_not_on_job_reads(server) -> None:
    with Comfy(project_id="p-default") as client:
        job = client.run(client.workflows.from_json(_GRAPH))
        job.get_outputs("13")[0].to_bytes()
        job.refresh()
    sent = [(m, p) for (m, p, v) in server.state.project_headers if v is not None]
    assert sent == [("POST", "/api/v2/jobs")]
    assert len(server.state.project_headers) > 2


def test_per_call_project_overrides_default(server) -> None:
    with Comfy(project_id="p-default") as client:
        client.submit(client.workflows.from_json(_GRAPH), project_id="p-call")
        client.submit(client.workflows.from_json(_GRAPH))
    assert _jobs_headers(server) == ["p-call", "p-default"]


def test_run_passes_project(server) -> None:
    with Comfy() as client:
        client.run(client.workflows.from_json(_GRAPH), project_id="p-run")
    assert _jobs_headers(server) == ["p-run"]


async def test_async_submit_and_run_project(server) -> None:
    async with AsyncComfy(project_id="p-default") as client:
        await client.submit(client.workflows.from_json(_GRAPH), project_id="p-call")
        await client.run(client.workflows.from_json(_GRAPH))
    assert _jobs_headers(server) == ["p-call", "p-default"]


def test_no_header_to_router(server, second_server, monkeypatch) -> None:
    monkeypatch.setenv("COMFY_ROUTER_BASE_URL", second_server.base_url)
    with Comfy(project_id="p-default") as client:
        client.models.run("acme/m", {"prompt": "x"})
    assert second_server.state.model_run_count == 1
    assert second_server.state.last_project_header is None


def test_default_project_is_not_a_general_header() -> None:
    p = _Prepared("https://cloud.example", "k", project_id="p-default")
    assert "X-Comfy-Project-ID" not in p.headers("https://cloud.example/api/v2/jobs/j")
    assert p.project_headers(None) == {"X-Comfy-Project-ID": "p-default"}
    assert p.project_headers("") == {"X-Comfy-Project-ID": "p-default"}
    assert p.project_headers("p-call") == {"X-Comfy-Project-ID": "p-call"}
    assert _Prepared("https://cloud.example", "k").project_headers(None) == {}


@pytest.mark.parametrize("via", ["to_bytes", "to_file"])
def test_download_redirect_carries_no_project(server, second_server, tmp_path, via) -> None:
    server.state.redirect_content_to = (
        f"{second_server.base_url}/api/v2/assets/asset_out_01/content"
    )
    second_server.state.content_bytes = b"from-storage"
    with Comfy(project_id="p-default") as client:
        job = client.run(client.workflows.from_json(_GRAPH), project_id="p-call")
        out = job.get_outputs("13")[0]
        if via == "to_bytes":
            assert out.to_bytes() == b"from-storage"
        else:
            assert out.to_file(tmp_path / "o.bin").read_bytes() == b"from-storage"
    assert second_server.state.project_headers  # the redirect was followed
    assert second_server.state.last_project_header is None
    content = [v for (m, p, v) in server.state.project_headers if p.endswith("/content")]
    assert content == [None]


def test_projects_routes_carry_no_project(server) -> None:
    with Comfy(project_id="p-default") as client:
        client.projects.list()
        client.projects.get("p-1")
    assert [v for (_, _, v) in server.state.project_headers] == [None, None]


def test_asset_project_precedence(server) -> None:
    with Comfy(project_id="p-default") as client:
        own = client.assets.from_bytes(b"one", filename="a.png", project_id="p-asset")
        inherits = client.assets.from_bytes(b"two", filename="b.png")
        wf = client.workflows.from_json(
            {"1": {"class_type": "LoadImage", "inputs": {"a": own, "b": inherits}}}
        )
        client.submit(wf, project_id="p-asset")
    by_route = [(m, p, v) for (m, p, v) in server.state.project_headers if "/assets" in p]
    # from-hash probe + upload for each handle, in workflow order.
    assert [v for (_, _, v) in by_route] == ["p-asset"] * 4
    assert _jobs_headers(server) == ["p-asset"]


@pytest.mark.parametrize(("client_default", "call"), [(None, "p-other"), (None, None)])
def test_handle_own_project_must_match_the_job(server, client_default, call) -> None:
    with Comfy(project_id=client_default) as client:
        own = client.assets.from_bytes(b"one", filename="a.png", project_id="p-asset")
        wf = client.workflows.from_json({"1": {"class_type": "LoadImage", "inputs": {"a": own}}})
        with pytest.raises(ValueError, match="asset_project_mismatch"):
            client.submit(wf, project_id=call)
    assert server.state.project_headers == []
    assert server.state.submit_count == 0


def test_handle_own_project_matches_the_client_default(server) -> None:
    with Comfy(project_id="p-asset") as client:
        own = client.assets.from_bytes(b"one", filename="a.png", project_id="p-asset")
        wf = client.workflows.from_json({"1": {"class_type": "LoadImage", "inputs": {"a": own}}})
        client.submit(wf)
    assert _jobs_headers(server) == ["p-asset"]


def test_a_later_mismatched_handle_stops_earlier_uploads(server) -> None:
    with Comfy() as client:
        first = client.assets.from_bytes(b"one", filename="a.png")
        other = client.assets.from_bytes(b"two", filename="b.png", project_id="p-other")
        wf = client.workflows.from_json(
            {"1": {"class_type": "LoadImage", "inputs": {"a": first, "b": other}}}
        )
        with pytest.raises(ValueError, match="asset_project_mismatch"):
            client.submit(wf, project_id="p-job")
        assert server.state.project_headers == []
        assert first.id is None
        lone = client.workflows.from_json(
            {"1": {"class_type": "LoadImage", "inputs": {"a": first}}}
        )
        client.submit(lone, project_id="p-job")  # unbound, so it can still go there
    assert _jobs_headers(server) == ["p-job"]


async def test_async_a_later_mismatched_handle_stops_earlier_uploads(server) -> None:
    async with AsyncComfy() as client:
        first = client.assets.from_bytes(b"one", filename="a.png")
        other = client.assets.from_bytes(b"two", filename="b.png", project_id="p-other")
        wf = client.workflows.from_json(
            {"1": {"class_type": "LoadImage", "inputs": {"a": first, "b": other}}}
        )
        with pytest.raises(ValueError, match="asset_project_mismatch"):
            await client.submit(wf, project_id="p-job")
        assert server.state.project_headers == []
        assert first.id is None
        lone = client.workflows.from_json(
            {"1": {"class_type": "LoadImage", "inputs": {"a": first}}}
        )
        await client.submit(lone, project_id="p-job")
    assert _jobs_headers(server) == ["p-job"]


async def test_async_handle_own_project_must_match_the_job(server) -> None:
    async with AsyncComfy() as client:
        own = client.assets.from_bytes(b"one", filename="a.png", project_id="p-asset")
        wf = client.workflows.from_json({"1": {"class_type": "LoadImage", "inputs": {"a": own}}})
        with pytest.raises(ValueError, match="asset_project_mismatch"):
            await client.submit(wf, project_id="p-other")
        with pytest.raises(ValueError, match="asset_project_mismatch"):
            await client.submit(wf)
        await client.submit(wf, project_id="p-asset")
    assert _jobs_headers(server) == ["p-asset"]


def test_asset_commit_outside_submit_uses_handle_then_default(server) -> None:
    server.state.known_hashes = set()
    with Comfy(project_id="p-default") as client:
        client.assets.from_bytes(b"x", project_id="p-asset").commit()
        client.assets.from_bytes(b"y").commit()
    assert [v for (_, _, v) in server.state.project_headers] == [
        "p-asset",
        "p-asset",
        "p-default",
        "p-default",
    ]


async def test_async_asset_project(server) -> None:
    async with AsyncComfy() as client:
        await client.assets.from_bytes(b"x", project_id="p-asset").commit()
    assert [v for (_, _, v) in server.state.project_headers] == ["p-asset", "p-asset"]


def test_from_hash_carries_project(server) -> None:
    with Comfy() as client:
        asset = client.assets.from_bytes(b"x", project_id="p-asset")
        server.state.known_hashes = {asset.hash}
        asset.commit()
    # With a project the body-less HEAD probe is skipped: from-hash alone.
    assert server.state.project_headers == [("POST", "/api/v2/assets/from-hash", "p-asset")]
    assert server.state.head_count == 0


@pytest.mark.parametrize(
    ("status", "code", "cls"),
    [(403, "project_frozen", Forbidden), (404, "not_found", NotFound)],
)
def test_project_refusal_on_asset_keeps_code_and_skips_upload(server, status, code, cls) -> None:
    server.state.from_hash_error = (status, code)
    with Comfy(project_id="p-default") as client, pytest.raises(cls) as info:
        client.assets.from_bytes(b"x").commit()
    assert info.value.code == code
    assert server.state.upload_count == 0


async def test_project_refusal_on_asset_async(server) -> None:
    server.state.from_hash_error = (403, "project_frozen")
    async with AsyncComfy() as client:
        with pytest.raises(Forbidden) as info:
            await client.assets.from_bytes(b"x", project_id="p-asset").commit()
    assert info.value.code == "project_frozen"
    assert server.state.upload_count == 0


def test_handle_from_another_client_uploads_into_the_submitting_project(server) -> None:
    with Comfy(project_id="p-maker") as maker, Comfy(project_id="p-submitter") as submitter:
        handle = maker.assets.from_bytes(b"x", filename="a.png")
        wf = submitter.workflows.from_json(
            {"1": {"class_type": "LoadImage", "inputs": {"image": handle}}}
        )
        submitter.submit(wf)
    assert {v for (_, _, v) in server.state.project_headers} == {"p-submitter"}


def test_concurrent_commits_upload_once(server) -> None:
    from concurrent.futures import ThreadPoolExecutor

    with Comfy() as client:
        handle = client.assets.from_bytes(b"x", filename="a.png")
        with ThreadPoolExecutor(4) as pool:
            ids = set(pool.map(lambda _: handle.commit(), range(4)))
    assert len(ids) == 1
    assert server.state.upload_count == 1


async def test_concurrent_async_commits_upload_once(server) -> None:
    import asyncio

    async with AsyncComfy() as client:
        handle = client.assets.from_bytes(b"x", filename="a.png")
        ids = set(await asyncio.gather(*(handle.commit() for _ in range(4))))
    assert len(ids) == 1
    assert server.state.upload_count == 1


def test_two_threads_submitting_one_handle_upload_once(server) -> None:
    from concurrent.futures import ThreadPoolExecutor

    with Comfy() as client:
        handle = client.assets.from_bytes(b"x", filename="a.png")
        wf = client.workflows.from_json(
            {"1": {"class_type": "LoadImage", "inputs": {"image": handle}}}
        )
        with ThreadPoolExecutor(2) as pool:
            list(pool.map(lambda _: client.submit(wf, project_id="p-call"), range(2)))
    assert server.state.upload_count == 1
    assert server.state.submit_count == 2


def test_async_handle_commits_in_a_later_event_loop(server) -> None:
    import asyncio

    async def make() -> tuple[AsyncComfy, object]:
        client = AsyncComfy()
        return client, client.assets.from_bytes(b"x", filename="a.png")

    async def commit(client: AsyncComfy, handle) -> str:
        try:
            return await handle.commit()
        finally:
            await client.aclose()

    client, handle = asyncio.run(make())
    assert asyncio.run(commit(client, handle))
    assert server.state.upload_count == 1


def _one_handle_workflow(client):
    handle = client.assets.from_bytes(b"x", filename="a.png")
    wf = client.workflows.from_json({"1": {"class_type": "LoadImage", "inputs": {"image": handle}}})
    return handle, wf


def test_committed_handle_refuses_another_project(server) -> None:
    with Comfy() as client:
        _, wf = _one_handle_workflow(client)
        client.submit(wf, project_id="p-a")
        with pytest.raises(ValueError, match="asset_project_mismatch"):
            client.submit(wf, project_id="p-b")
    assert server.state.upload_count == 1
    assert _jobs_headers(server) == ["p-a"]


def test_refused_lookup_does_not_pin_the_project(server) -> None:
    server.state.from_hash_error = (403, "project_frozen")
    with Comfy() as client:
        _, wf = _one_handle_workflow(client)
        with pytest.raises(Forbidden):
            client.submit(wf, project_id="p-a")
        server.state.from_hash_error = None
        client.submit(wf, project_id="p-b")
    assert _jobs_headers(server) == ["p-b"]


def test_failed_upload_pins_the_project(server) -> None:
    server.state.reject_hash_mismatch = True
    with Comfy() as client:
        _, wf = _one_handle_workflow(client)
        with pytest.raises(ComfyError):
            client.submit(wf, project_id="p-a")
        server.state.reject_hash_mismatch = False
        with pytest.raises(ValueError, match="asset_project_mismatch"):
            client.submit(wf, project_id="p-b")
        assert server.state.upload_count == 1
        client.submit(wf, project_id="p-a")
    assert server.state.upload_count == 2
    assert _jobs_headers(server) == ["p-a"]


def test_pinned_handle_still_reads_without_a_project(server) -> None:
    with Comfy() as client:
        handle, wf = _one_handle_workflow(client)
        client.submit(wf, project_id="p-a")
        assert handle.commit() == handle.id
        assert handle.as_reference()["info"]["id"] == handle.id
        assert handle.get_download_url().url
        with pytest.raises(ValueError, match="asset_project_mismatch"):
            client.submit(wf, project_id="p-b")
        with pytest.raises(ValueError, match="asset_project_mismatch"):
            client.submit(wf)  # the workspace default project is a project too
    assert server.state.upload_count == 1


async def test_async_pinned_handle_still_reads_without_a_project(server) -> None:
    async with AsyncComfy() as client:
        handle = client.assets.from_bytes(b"x", filename="a.png")
        wf = client.workflows.from_json(
            {"1": {"class_type": "LoadImage", "inputs": {"image": handle}}}
        )
        await client.submit(wf, project_id="p-a")
        assert await handle.commit() == handle.id
        assert (await handle.as_reference())["info"]["id"] == handle.id
        assert (await handle.get_download_url()).url
        with pytest.raises(ValueError, match="asset_project_mismatch"):
            await client.submit(wf, project_id="p-b")
        with pytest.raises(ValueError, match="asset_project_mismatch"):
            await client.submit(wf)
        await client.submit(wf, project_id="p-a")
    assert server.state.upload_count == 1


def test_submit_into_the_workspace_default_ignores_the_handle_clients_default(server) -> None:
    with Comfy(project_id="p-a") as maker, Comfy() as submitter:
        handle = maker.assets.from_bytes(b"x", filename="a.png")
        wf = submitter.workflows.from_json(
            {"1": {"class_type": "LoadImage", "inputs": {"image": handle}}}
        )
        submitter.submit(wf)
        assert [v for (_, _, v) in server.state.project_headers] == [None, None, None]
        assert server.state.upload_count == 1
        with pytest.raises(ValueError, match="asset_project_mismatch"):
            submitter.submit(wf, project_id="p-a")  # pinned to the workspace default
        # A plain commit of a fresh handle still uses its own client's default.
        maker.assets.from_bytes(b"y").commit()
    assert server.state.project_headers[-1][2] == "p-a"


async def test_async_submit_into_the_workspace_default(server) -> None:
    async with AsyncComfy(project_id="p-a") as maker, AsyncComfy() as submitter:
        handle = maker.assets.from_bytes(b"x", filename="a.png")
        wf = submitter.workflows.from_json(
            {"1": {"class_type": "LoadImage", "inputs": {"image": handle}}}
        )
        await submitter.submit(wf)
        assert [v for (_, _, v) in server.state.project_headers] == [None, None, None]
        with pytest.raises(ValueError, match="asset_project_mismatch"):
            await submitter.submit(wf, project_id="p-a")
        await maker.assets.from_bytes(b"y").commit()
    assert server.state.project_headers[-1][2] == "p-a"


def test_same_project_reuses_the_committed_asset(server) -> None:
    with Comfy(project_id="p-a") as client:
        handle, wf = _one_handle_workflow(client)
        first = handle.commit()
        client.submit(wf)
        client.submit(wf, project_id="p-a")
        assert handle.commit() == first
    assert server.state.upload_count == 1


async def test_async_committed_handle_refuses_another_project(server) -> None:
    async with AsyncComfy() as client:
        handle = client.assets.from_bytes(b"x", project_id="p-a")
        await handle.commit()
        wf = client.workflows.from_json(
            {"1": {"class_type": "LoadImage", "inputs": {"image": handle}}}
        )
        with pytest.raises(ValueError, match="asset_project_mismatch"):
            await client.submit(wf, project_id="p-b")  # its own project is not the job's
        other = client.assets.from_bytes(b"y")
        await other.commit()
        wf2 = client.workflows.from_json(
            {"1": {"class_type": "LoadImage", "inputs": {"image": other}}}
        )
        with pytest.raises(ValueError, match="asset_project_mismatch"):
            await client.submit(wf2, project_id="p-b")
    assert server.state.upload_count == 2


def test_rehydrated_handle_is_not_pinned(server) -> None:
    with Comfy() as client:
        handle = client.assets.get("asset_out_01")
        wf = client.workflows.from_json(
            {"1": {"class_type": "LoadImage", "inputs": {"image": handle}}}
        )
        client.submit(wf, project_id="p-a")
        client.submit(wf, project_id="p-b")
    assert server.state.upload_count == 0


def test_bad_name_and_role_do_not_echo_the_value(server) -> None:
    with Comfy() as client:
        with pytest.raises(ValueError) as info:
            client.projects.create("   ")
        assert "length 3" in str(info.value)
        with pytest.raises(ValueError) as info:
            client.projects.set_member("p-1", "u-1", "")
        assert "length 0" in str(info.value)


# -- local validation ----------------------------------------------------------


_BAD_IDS = ["has space", "a\r\nX-Evil: 1", "x" * 129, "café", "\t"]


@pytest.mark.parametrize("bad", _BAD_IDS)
def test_bad_project_id_raises_before_any_request(server, bad) -> None:
    with pytest.raises(ValueError):
        Comfy(project_id=bad)
    with Comfy() as client:
        with pytest.raises(ValueError):
            client.submit(client.workflows.from_json(_GRAPH), project_id=bad)
        with pytest.raises(ValueError):
            client.assets.from_bytes(b"x", project_id=bad)
        stream = io.BytesIO(b"x")
        with pytest.raises(ValueError):
            client.assets.from_stream(stream, project_id=bad)
        assert stream.tell() == 0  # refused before the stream was read
        with pytest.raises(ValueError):
            client.projects.get(bad)
        with pytest.raises(ValueError):
            client.projects.list_members(bad)
    assert server.state.project_headers == []
    assert server.state.submit_count == 0


_DOT_CALLS = [
    ("get", lambda pr, d: pr.get(d)),
    ("list_members", lambda pr, d: pr.list_members(d)),
    ("set_member project", lambda pr, d: pr.set_member(d, "u-1", "viewer")),
    ("set_member user", lambda pr, d: pr.set_member("p-1", d, "viewer")),
    ("remove_member project", lambda pr, d: pr.remove_member(d, "u-1")),
    ("remove_member user", lambda pr, d: pr.remove_member("p-1", d)),
]


@pytest.mark.parametrize("dot", [".", ".."])
@pytest.mark.parametrize(("name", "call"), _DOT_CALLS, ids=[n for n, _ in _DOT_CALLS])
def test_dot_segments_refused_before_any_request(server, dot, name, call) -> None:
    with Comfy() as client, pytest.raises(ValueError):
        call(client.projects, dot)
    assert server.state.project_requests == []


@pytest.mark.parametrize("dot", [".", ".."])
@pytest.mark.parametrize(("name", "call"), _DOT_CALLS, ids=[n for n, _ in _DOT_CALLS])
async def test_dot_segments_refused_async(server, dot, name, call) -> None:
    async with AsyncComfy() as client:
        with pytest.raises(ValueError):
            await call(client.projects, dot)
    assert server.state.project_requests == []


@pytest.mark.parametrize("bad", _BAD_IDS)
async def test_bad_project_id_raises_before_any_request_async(server, bad, tmp_path) -> None:
    path = tmp_path / "a.png"
    path.write_bytes(b"x")
    with pytest.raises(ValueError):
        AsyncComfy(project_id=bad)
    async with AsyncComfy() as client:
        with pytest.raises(ValueError):
            await client.submit(client.workflows.from_json(_GRAPH), project_id=bad)
        with pytest.raises(ValueError):
            client.assets.from_bytes(b"x", project_id=bad)
        with pytest.raises(ValueError):
            client.assets.from_file(path, project_id=bad)
        stream = io.BytesIO(b"x")
        with pytest.raises(ValueError):
            client.assets.from_stream(stream, project_id=bad)
        assert stream.tell() == 0
        with pytest.raises(ValueError):
            await client.assets.from_url(f"{server.base_url}/unused", project_id=bad)
    assert server.state.project_headers == []
    assert server.state.submit_count == 0


def test_invalid_id_error_does_not_echo_the_value() -> None:
    secret = "sk-live " + "z" * 20
    with pytest.raises(ValueError) as info:
        Comfy(api_key="k", project_id=secret)
    assert secret not in str(info.value)
    assert "length 28" in str(info.value)


def test_jobs_redirect_keeps_project_header(server, second_server) -> None:
    # Deliberate: like Idempotency-Key, the header follows a 307 from POST /jobs
    # because only the trusted API origin can issue that redirect.
    server.state.jobs_redirect_to = f"{second_server.base_url}/api/v2/jobs"
    with Comfy() as client:
        client.submit(client.workflows.from_json(_GRAPH), project_id="p-call")
    assert second_server.state.submit_count == 1
    assert second_server.state.last_project_header == "p-call"


def test_path_segments_are_escaped(server) -> None:
    with Comfy() as client:
        client.projects.set_member("p-1", "user/../x", "viewer")
        with pytest.raises(ValueError):
            client.projects.set_member("p-1", "u-1", "")
        with pytest.raises(ValueError):
            client.projects.create("  ")
    assert [p for (_, p, _) in server.state.project_requests] == [
        "/api/v2/projects/p-1/members/user%2F..%2Fx"
    ]


def test_max_length_id_is_accepted(server) -> None:
    pid = "p" + "-" * 127
    with Comfy() as client:
        assert client.projects.get(pid).id == pid


# -- client.projects -------------------------------------------------------------


def test_projects_methods_sync(server) -> None:
    with Comfy() as client:
        listed = client.projects.list()
        created = client.projects.create("Beta", description="d")
        got = client.projects.get("p-1")
        members = client.projects.list_members("p-1")
        member = client.projects.set_member("p-1", "u-2", "editor")
        assert client.projects.remove_member("p-1", "u-2") is None

    assert isinstance(listed, ProjectList)
    assert [p.id for p in listed.projects] == ["p-1"]
    assert listed.quota is not None and listed.quota.can_create is True
    assert listed.model_extra == {"projects_in_use": 1}
    assert listed.projects[0].model_extra == {"created_by": "u-0"}
    assert isinstance(created, Project) and (created.name, created.description) == ("Beta", "d")
    assert got.id == "p-1"
    assert isinstance(members, ProjectMemberList)
    assert members.members[0].role == "project_admin"
    assert members.members[0].model_extra == {"email": "a@example.com"}
    assert isinstance(member, ProjectMember) and (member.user_id, member.role) == ("u-2", "editor")
    assert server.state.project_requests == [
        ("GET", "/api/v2/projects", None),
        ("POST", "/api/v2/projects", {"name": "Beta", "description": "d"}),
        ("GET", "/api/v2/projects/p-1", None),
        ("GET", "/api/v2/projects/p-1/members", None),
        ("PUT", "/api/v2/projects/p-1/members/u-2", {"role": "editor"}),
        ("DELETE", "/api/v2/projects/p-1/members/u-2", None),
    ]


async def test_projects_methods_async(server) -> None:
    async with AsyncComfy() as client:
        listed = await client.projects.list()
        created = await client.projects.create("Beta")
        got = await client.projects.get("p-1")
        members = await client.projects.list_members("p-1")
        member = await client.projects.set_member("p-1", "u-2", "viewer")
        assert await client.projects.remove_member("p-1", "u-2") is None

    assert listed.projects[0].name == "Alpha"
    assert created.name == "Beta"
    assert got.id == "p-1"
    assert members.members[0].user_id == "u-0"
    assert member.role == "viewer"
    assert [(m, p) for (m, p, _) in server.state.project_requests] == [
        ("GET", "/api/v2/projects"),
        ("POST", "/api/v2/projects"),
        ("GET", "/api/v2/projects/p-1"),
        ("GET", "/api/v2/projects/p-1/members"),
        ("PUT", "/api/v2/projects/p-1/members/u-2"),
        ("DELETE", "/api/v2/projects/p-1/members/u-2"),
    ]
    assert server.state.project_requests[1][2] == {"name": "Beta"}


# -- errors ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("status", "code", "cls"),
    [
        (403, "projects_not_available", Forbidden),
        (403, "permission_denied", Forbidden),
        (403, "project_frozen", Forbidden),
        (404, "not_found", NotFound),
        (409, "project_name_taken", ComfyError),
        (409, "project_limit_reached", ComfyError),
        (422, "not_workspace_member", ComfyError),
        (400, "project_id_invalid", ComfyError),
        (400, "invalid_request", ComfyError),
        (401, "unauthorized", Unauthorized),
        (429, "rate_limited", RateLimited),
        (500, "upstream_error", ComfyError),
    ],
)
def test_error_mapping(server, status, code, cls) -> None:
    server.state.projects_error = (status, code, "server says no", {"user_ids": ["u-9"]})
    with Comfy() as client, pytest.raises(ComfyError) as info:
        client.projects.list()
    assert type(info.value) is cls
    assert info.value.code == code
    assert info.value.http_status == status
    assert info.value.details == {"user_ids": ["u-9"]}


def test_projects_not_available_message(server) -> None:
    server.state.projects_error = (403, "projects_not_available", "disabled", None)
    with Comfy() as client, pytest.raises(Forbidden) as info:
        client.projects.create("x")
    assert "Projects is not enabled for this workspace" in str(info.value)


def test_projects_not_available_prefix_not_repeated(server) -> None:
    prefix = "Projects is not enabled for this workspace"
    server.state.projects_error = (403, "projects_not_available", prefix, None)
    with Comfy() as client, pytest.raises(Forbidden) as info:
        client.projects.list()
    assert str(info.value).count(prefix) == 1


async def test_projects_not_available_async(server) -> None:
    server.state.projects_error = (403, "projects_not_available", "disabled", None)
    async with AsyncComfy() as client:
        with pytest.raises(Forbidden, match="Projects is not enabled for this workspace"):
            await client.projects.list_members("p-1")
