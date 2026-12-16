"""Local discovery and the proxy helper, with no real ComfyUI or proxy.

Small stdlib HTTP servers stand in for ComfyUI (``/system_stats``) and for a
proxy (``/api/v2/health``); a tiny Python script stands in for the
comfy-api-proxy executable, so ``start_proxy`` is tested end to end without
the ``local`` extra.
"""

from __future__ import annotations

import json
import os
import socket
import sys
import textwrap
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from comfy_sdk.integrations import (
    ProxyError,
    ProxyNotInstalled,
    discover_local,
    start_proxy,
)
from comfy_sdk.integrations import local as local_mod
from comfy_sdk.integrations.local import desktop_candidates, probe_proxy


class _Stub:
    def __init__(self, routes: dict[str, Any]) -> None:
        self.routes = routes
        stub = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                body = stub.routes.get(self.path)
                if body is None:
                    self.send_response(404)
                    self.end_headers()
                    return
                data = json.dumps(body).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args: Any) -> None:
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.httpd.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


def _system_stats(version: str = "0.47.5") -> dict[str, Any]:
    return {"system": {"comfyui_version": version, "os": "darwin"}, "devices": []}


@pytest.fixture
def comfyui() -> Iterator[_Stub]:
    stub = _Stub({"/system_stats": _system_stats()})
    yield stub
    stub.close()


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _closed_url() -> str:
    return f"http://127.0.0.1:{_free_port()}"


# --- Comfy Desktop files --------------------------------------------------------


def _desktop(tmp_path: Path, installs: Any = None, locks: dict[str, Any] | None = None) -> Path:
    root = tmp_path / "Comfy Desktop"
    root.mkdir()
    if installs is not None:
        (root / "installations.json").write_text(json.dumps(installs))
    if locks is not None:
        (root / "port-locks").mkdir()
        for name, body in locks.items():
            (root / "port-locks" / name).write_text(json.dumps(body))
    return root


def test_desktop_candidates_order_and_filters(tmp_path: Path) -> None:
    root = _desktop(
        tmp_path,
        installs=[
            {"sourceId": "standalone", "launchArgs": "--enable-manager --port 8001"},
            {"sourceId": "standalone", "launchArgs": "--port=8002 --listen"},
            {"sourceId": "standalone", "launchArgs": "--port abc"},
            {"sourceId": "cloud", "remoteUrl": "https://cloud.comfy.org/"},
            {"sourceId": "remote", "remoteUrl": "https://gpu.example.invalid/"},
            "not an entry",
        ],
        locks={
            "port-8188.json": {"pid": os.getpid(), "installationName": "ComfyUI"},
            "port-9999.json": {"pid": 2**22 + 12345},  # no such process
            "port-9998.json": {"pid": 2**100},  # out of range: malformed, skipped
            "notes.txt": {},
        },
    )
    # Windows has no safe liveness probe, so a lock with any valid pid counts there.
    stale = ["http://127.0.0.1:9999"] if sys.platform.startswith("win") else []
    assert desktop_candidates(root) == [
        "http://127.0.0.1:8188",
        *stale,
        "http://127.0.0.1:8001",
        "http://127.0.0.1:8002",
        "https://gpu.example.invalid",
    ]


@pytest.mark.parametrize("installs", [None, {"not": "a list"}])
def test_desktop_candidates_tolerate_missing_or_odd_files(tmp_path: Path, installs: Any) -> None:
    root = _desktop(tmp_path, installs=installs)
    assert desktop_candidates(root) == []
    assert desktop_candidates(tmp_path / "nowhere") == []


def test_desktop_data_dir_per_platform(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(local_mod.sys, "platform", "linux")
    monkeypatch.setenv("XDG_DATA_HOME", "/xdg-data")
    monkeypatch.setenv("XDG_STATE_HOME", "/xdg-state")
    assert local_mod.desktop_data_dir() == Path("/xdg-data/comfyui-desktop-2")
    assert local_mod.desktop_state_dir() == Path("/xdg-state/comfyui-desktop-2")
    monkeypatch.delenv("XDG_DATA_HOME")
    monkeypatch.delenv("XDG_STATE_HOME")
    assert local_mod.desktop_data_dir() == Path.home() / ".local/share/comfyui-desktop-2"
    assert local_mod.desktop_state_dir() == Path.home() / ".local/state/comfyui-desktop-2"
    monkeypatch.setattr(local_mod.sys, "platform", "win32")
    monkeypatch.setenv("APPDATA", "C:/Users/a/AppData/Roaming")
    assert local_mod.desktop_data_dir() == Path("C:/Users/a/AppData/Roaming/Comfy Desktop")
    assert local_mod.desktop_state_dir() == local_mod.desktop_data_dir()


def test_linux_reads_installs_and_locks_from_their_own_folders(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(local_mod.sys, "platform", "linux")
    # Faking Linux bypasses the Windows guard in _pid_alive, and on Windows
    # os.kill(pid, 0) sends Ctrl+C: never let this test probe a real process.
    monkeypatch.setattr(local_mod, "_pid_alive", lambda pid: True)
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    data = tmp_path / "data" / "comfyui-desktop-2"
    locks = tmp_path / "state" / "comfyui-desktop-2" / "port-locks"
    data.mkdir(parents=True)
    locks.mkdir(parents=True)
    (data / "installations.json").write_text(json.dumps([{"launchArgs": "--port 8001"}]))
    (locks / "port-8123.json").write_text(json.dumps({"pid": os.getpid()}))
    assert desktop_candidates() == ["http://127.0.0.1:8123", "http://127.0.0.1:8001"]


# --- discovery ------------------------------------------------------------------


def test_discover_prefers_a_running_proxy(comfyui: _Stub, tmp_path: Path) -> None:
    proxy = _Stub({"/api/v2/health": {"status": "healthy", "upstream": comfyui.url + "/"}})
    try:
        found = discover_local(proxy_url=proxy.url, data_dir=tmp_path, ports=())
    finally:
        proxy.close()
    assert found is not None
    assert (found.comfyui_url, found.proxy_url, found.source) == (comfyui.url, proxy.url, "proxy")
    assert found.version == "0.47.5"
    assert found.backend().base_url == proxy.url


def test_discover_reads_desktop_then_ports(comfyui: _Stub, tmp_path: Path) -> None:
    root = _desktop(tmp_path, locks={f"port-{comfyui.port}.json": {"pid": os.getpid()}})
    found = discover_local(proxy_url=_closed_url(), data_dir=root, ports=())
    assert found is not None and (found.source, found.proxy_url) == ("desktop", None)
    with pytest.raises(ProxyError, match="start_proxy"):
        found.backend()

    by_port = discover_local(proxy_url=_closed_url(), data_dir=tmp_path, ports=(comfyui.port,))
    assert by_port is not None and by_port.source == "port"
    assert by_port.comfyui_url == comfyui.url


def test_discover_finds_nothing(tmp_path: Path) -> None:
    assert discover_local(0.3, proxy_url=_closed_url(), data_dir=tmp_path, ports=()) is None


def test_a_non_comfyui_answer_is_not_a_match(tmp_path: Path) -> None:
    other = _Stub({"/system_stats": {"hello": "world"}})
    try:
        assert discover_local(proxy_url=_closed_url(), data_dir=tmp_path, ports=(other.port,)) is (
            None
        )
    finally:
        other.close()


# --- start_proxy ----------------------------------------------------------------

_FAKE_PROXY = textwrap.dedent(
    """
    import argparse, json, sys
    from http.server import BaseHTTPRequestHandler, HTTPServer

    p = argparse.ArgumentParser()
    p.add_argument("command")
    p.add_argument("--comfyui")
    p.add_argument("--host")
    p.add_argument("--port", type=int)
    p.add_argument("--token")
    a = p.parse_args()
    if a.comfyui.endswith("/fail"):
        print("upstream refused", file=sys.stderr)
        sys.exit(3)
    if a.host != "127.0.0.1":
        sys.exit(4)

    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path != "/api/v2/health":
                # Like comfy-api-proxy: with --token, every other /api/v2 route
                # needs it; the health check never does.
                if a.token and self.headers.get("Authorization") != "Bearer " + a.token:
                    self.send_response(401); self.end_headers(); return
                self.send_response(404); self.end_headers(); return
            body = json.dumps({"status": "healthy", "upstream": a.comfyui}).encode()
            self.send_response(200); self.end_headers(); self.wfile.write(body)
        def log_message(self, *x):
            pass

    HTTPServer((a.host, a.port), H).serve_forever()
    """
)


@pytest.fixture
def fake_proxy(tmp_path: Path) -> list[str]:
    script = tmp_path / "fake_proxy.py"
    script.write_text(_FAKE_PROXY)
    return [sys.executable, str(script)]


def test_start_and_stop(fake_proxy: list[str], comfyui: _Stub) -> None:
    port = _free_port()
    proxy = start_proxy(comfyui.url, port, command=fake_proxy, token="t0k")
    try:
        assert proxy.url == f"http://127.0.0.1:{port}"
        assert not proxy.reused and proxy.pid is not None
        assert probe_proxy(proxy.url) == comfyui.url
        assert proxy.backend().resolve_key() == "t0k"
        assert "t0k" not in repr(proxy)
        # A second start on the same port reuses the running proxy.
        again = start_proxy(comfyui.url + "/", port, command=fake_proxy, token="t0k")
        assert again.reused and again.pid is None
        again.stop()
        assert proxy.running
    finally:
        proxy.stop()
    assert not proxy.running
    proxy.stop()  # twice is fine


def test_context_manager_stops_it(fake_proxy: list[str], comfyui: _Stub) -> None:
    with start_proxy(comfyui.url, _free_port(), command=fake_proxy) as proxy:
        url = proxy.url
        assert probe_proxy(url)
    assert probe_proxy(url) is None


def test_reuse_refuses_a_proxy_for_another_comfyui(fake_proxy: list[str], comfyui: _Stub) -> None:
    port = _free_port()
    with start_proxy(comfyui.url, port, command=fake_proxy):
        with pytest.raises(ProxyError, match="already serves"):
            start_proxy("http://127.0.0.1:1", port, command=fake_proxy)


def test_port_taken_by_something_else(fake_proxy: list[str]) -> None:
    squatter = _Stub({})
    try:
        with pytest.raises(ProxyError, match="in use"):
            start_proxy("http://127.0.0.1:8188", squatter.port, command=fake_proxy)
    finally:
        squatter.close()


def test_a_failed_start_reports_the_proxys_error(fake_proxy: list[str]) -> None:
    with pytest.raises(ProxyError, match="code 3: upstream refused"):
        start_proxy("http://127.0.0.1:8188/fail", _free_port(), command=fake_proxy)


def test_a_proxy_that_never_answers_times_out(tmp_path: Path) -> None:
    sleeper = tmp_path / "sleeper.py"
    sleeper.write_text("import time\ntime.sleep(30)\n")
    with pytest.raises(ProxyError, match="did not answer"):
        start_proxy(
            "http://127.0.0.1:8188",
            _free_port(),
            command=[sys.executable, str(sleeper)],
            timeout=1.0,
        )


def test_missing_extra_names_the_install_command(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(local_mod.importlib.util, "find_spec", lambda name: None)
    monkeypatch.setattr(local_mod.shutil, "which", lambda name: None)
    with pytest.raises(ProxyNotInstalled, match=r"comfy-sdk\[local\]"):
        start_proxy("http://127.0.0.1:8188", _free_port())


def test_child_env_carries_the_folder_the_proxy_is_imported_from(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # A host that adds a folder to sys.path at run time (as Blender does for
    # extension wheels): the proxy child must be told about that folder.
    import importlib

    from comfy_sdk.integrations import local

    package = tmp_path / "comfy_api_proxy"
    package.mkdir()
    (package / "__init__.py").write_text("", encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.delitem(sys.modules, "comfy_api_proxy", raising=False)
    importlib.invalidate_caches()
    monkeypatch.setenv("PYTHONPATH", "/already/set")
    env = local._child_env()
    assert env is not None
    paths = env["PYTHONPATH"].split(os.pathsep)
    assert paths[0] == str(tmp_path) and paths[-1] == "/already/set"


def test_reuse_compares_the_upstream_path(fake_proxy: list[str], comfyui: _Stub) -> None:
    port = _free_port()
    with start_proxy(comfyui.url + "/a", port, command=fake_proxy):
        assert start_proxy(comfyui.url + "/a/", port, command=fake_proxy).reused
        with pytest.raises(ProxyError, match="already serves"):
            start_proxy(comfyui.url + "/b", port, command=fake_proxy)


def test_reuse_refuses_an_open_proxy_when_a_token_is_asked_for(
    fake_proxy: list[str], comfyui: _Stub
) -> None:
    port = _free_port()
    with start_proxy(comfyui.url, port, command=fake_proxy):
        with pytest.raises(ProxyError, match="without a token"):
            start_proxy(comfyui.url, port, command=fake_proxy, token="t0k")


def test_reuse_checks_the_token(fake_proxy: list[str], comfyui: _Stub) -> None:
    port = _free_port()
    with start_proxy(comfyui.url, port, command=fake_proxy, token="t0k"):
        with pytest.raises(ProxyError, match="rejects this token"):
            start_proxy(comfyui.url, port, command=fake_proxy, token="wrong")
        with pytest.raises(ProxyError, match="requires a token"):
            start_proxy(comfyui.url, port, command=fake_proxy)
        assert start_proxy(comfyui.url, port, command=fake_proxy, token="t0k").reused
