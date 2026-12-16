"""Find a local ComfyUI, and start comfy-api-proxy in front of it.

The SDK speaks Comfy API v2. A local ComfyUI speaks its native routes, so an
integration reaches it through comfy-api-proxy, which serves ``/api/v2`` in
front of ComfyUI. Two helpers remove the setup:

* :func:`discover_local` finds a running proxy or ComfyUI: the proxy's port
  first, then the port Comfy Desktop records for a running build, then the
  ports in Desktop's launch arguments, then the usual ports.
* :func:`start_proxy` runs comfy-api-proxy as a child process bound to
  loopback, reusing one that already serves the same ComfyUI, and stops it
  when the host app exits.

Both make only loopback (or Desktop-configured) requests and never send a key.
"""

from __future__ import annotations

import atexit
import importlib.util
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from ._catalog import key_accepted
from .backends import DEFAULT_PROXY_URL, Backend
from .errors import ProxyError, ProxyNotInstalled

#: The ports a ComfyUI usually listens on: Comfy Desktop's default, then the
#: manual or portable install's.
DEFAULT_COMFYUI_PORTS = (8000, 8188)
DESKTOP_DIR_NAME = "Comfy Desktop"
_LOOPBACK = "127.0.0.1"


@dataclass(frozen=True)
class LocalInstall:
    """A local ComfyUI that answered, and the proxy in front of it, if any."""

    #: ComfyUI's own base URL, such as ``http://127.0.0.1:8188``.
    comfyui_url: str
    #: A comfy-api-proxy serving this ComfyUI, or ``None`` when none answers.
    proxy_url: str | None
    #: How it was found: ``"proxy"``, ``"desktop"`` or ``"port"``.
    source: str
    #: ComfyUI's version from ``/system_stats``, when it reports one.
    version: str | None = None

    def backend(self, *, name: str = "local") -> Backend:
        """A local :class:`Backend` for the proxy. Raises if there is none yet."""
        if self.proxy_url is None:
            raise ProxyError(
                "no comfy-api-proxy is serving this ComfyUI; start one with "
                "start_proxy(install.comfyui_url)"
            )
        return Backend.local(self.proxy_url, name=name)


# --- Comfy Desktop ---------------------------------------------------------


#: Comfy Desktop's folder name on Linux, where it follows the XDG layout.
DESKTOP_XDG_NAME = "comfyui-desktop-2"


def desktop_data_dir() -> Path:
    """Where Comfy Desktop keeps ``installations.json`` on this platform.

    On Linux that is ``$XDG_DATA_HOME/comfyui-desktop-2``; elsewhere it is the
    app's own settings folder, which also holds its port locks.
    """
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / DESKTOP_DIR_NAME
    if sys.platform.startswith("win"):
        appdata = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
        return Path(appdata) / DESKTOP_DIR_NAME
    data = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(data) / DESKTOP_XDG_NAME


def desktop_state_dir() -> Path:
    """Where Comfy Desktop keeps ``port-locks/``: ``$XDG_STATE_HOME`` on Linux."""
    if sys.platform == "darwin" or sys.platform.startswith("win"):
        return desktop_data_dir()
    state = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(state) / DESKTOP_XDG_NAME


_PORT_ARG = re.compile(r"--port(?:=|\s+)(\d+)")
_LOCK_NAME = re.compile(r"^port-(\d+)\.json$")


#: The largest process id any supported OS hands out; above it, os.kill
#: raises OverflowError instead of answering.
_PID_MAX = 2**31 - 1


def _pid_alive(pid: Any) -> bool:
    if not isinstance(pid, int) or isinstance(pid, bool) or not 0 < pid <= _PID_MAX:
        return False
    if sys.platform.startswith("win"):
        # os.kill(pid, 0) terminates the process on Windows; don't probe there,
        # the HTTP check that follows is the real test.
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def desktop_candidates(data_dir: str | os.PathLike[str] | None = None) -> list[str]:
    """Base URLs Comfy Desktop's files point at, most likely first.

    Reads ``port-locks/port-<N>.json`` (the port a running build holds, with
    its process id) and then ``installations.json`` (``--port`` in each local
    build's launch arguments, and any remote URL that is not Comfy Cloud).
    Missing or malformed files are skipped. ``data_dir`` holds both files
    when given; by default each is read from where Desktop writes it
    (:func:`desktop_data_dir`, :func:`desktop_state_dir`).
    """
    root = Path(data_dir) if data_dir is not None else desktop_data_dir()
    state = Path(data_dir) if data_dir is not None else desktop_state_dir()
    urls: list[str] = []

    locks = state / "port-locks"
    if locks.is_dir():
        for lock in sorted(locks.iterdir()):
            match = _LOCK_NAME.match(lock.name)
            if not match:
                continue
            try:
                data = json.loads(lock.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                data = {}
            if isinstance(data, dict) and "pid" in data and not _pid_alive(data["pid"]):
                continue
            urls.append(f"http://{_LOOPBACK}:{match.group(1)}")

    try:
        installs = json.loads((root / "installations.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        installs = []
    remotes: list[str] = []
    for entry in installs if isinstance(installs, list) else []:
        if not isinstance(entry, dict) or entry.get("sourceId") == "cloud":
            continue
        remote = entry.get("remoteUrl")
        if isinstance(remote, str) and remote.strip():
            if "comfy.org" not in remote:
                remotes.append(remote.strip().rstrip("/"))
            continue
        args = entry.get("launchArgs")
        match = _PORT_ARG.search(args) if isinstance(args, str) else None
        if match:
            urls.append(f"http://{_LOOPBACK}:{match.group(1)}")
    return _dedupe(urls + remotes)


def _dedupe(urls: Sequence[str]) -> list[str]:
    seen: set[str] = set()
    out = []
    for url in urls:
        if url not in seen:
            seen.add(url)
            out.append(url)
    return out


# --- probing ---------------------------------------------------------------


def _get_json(url: str, timeout: float) -> Any:
    try:
        response = httpx.get(url, timeout=timeout)
    except httpx.HTTPError:
        return None
    if response.status_code != 200:
        return None
    try:
        return response.json()
    except ValueError:
        return None


def probe_proxy(proxy_url: str, timeout: float = 1.0) -> str | None:
    """The upstream ComfyUI URL a healthy proxy at ``proxy_url`` reports, else ``None``."""
    body = _get_json(proxy_url.rstrip("/") + "/api/v2/health", timeout)
    if isinstance(body, dict) and body.get("status") == "healthy":
        upstream = body.get("upstream")
        return upstream.rstrip("/") if isinstance(upstream, str) else ""
    return None


def probe_comfyui(comfyui_url: str, timeout: float = 1.0) -> dict[str, Any] | None:
    """ComfyUI's ``/system_stats`` ``system`` object, or ``None`` if it doesn't answer."""
    body = _get_json(comfyui_url.rstrip("/") + "/system_stats", timeout)
    if isinstance(body, dict) and isinstance(body.get("system"), dict):
        system: dict[str, Any] = body["system"]
        return system
    return None


def _version(system: dict[str, Any] | None) -> str | None:
    value = (system or {}).get("comfyui_version")
    return value if isinstance(value, str) else None


def discover_local(
    timeout: float = 1.0,
    *,
    proxy_url: str = DEFAULT_PROXY_URL,
    data_dir: str | os.PathLike[str] | None = None,
    ports: Sequence[int] = DEFAULT_COMFYUI_PORTS,
) -> LocalInstall | None:
    """Find a running local ComfyUI, and a proxy in front of it if one answers.

    Tries, in order, each with ``timeout`` seconds per request:

    1. a comfy-api-proxy at ``proxy_url`` (``GET /api/v2/health``), which also
       names its ComfyUI;
    2. the URLs Comfy Desktop's files point at (:func:`desktop_candidates`);
    3. ``127.0.0.1`` on each of ``ports`` (``GET /system_stats``).

    Returns ``None`` when nothing answers.
    """
    upstream = probe_proxy(proxy_url, timeout)
    if upstream:
        system = probe_comfyui(upstream, timeout)
        return LocalInstall(upstream, proxy_url.rstrip("/"), "proxy", _version(system))

    for source, urls in (
        ("desktop", desktop_candidates(data_dir)),
        ("port", [f"http://{_LOOPBACK}:{p}" for p in ports]),
    ):
        for url in urls:
            system = probe_comfyui(url, timeout)
            if system is not None:
                return LocalInstall(url, None, source, _version(system))
    return None


# --- the proxy -------------------------------------------------------------


def _same_url(a: str, b: str) -> bool:
    # The path counts: the proxy appends routes to its upstream URL, so
    # http://host/a and http://host/b can be different ComfyUIs.
    def norm(url: str) -> tuple[str, str, int | None, str]:
        parts = urlsplit(url.rstrip("/"))
        host = (parts.hostname or "").lower()
        if host in ("localhost", "::1"):
            host = _LOOPBACK
        return parts.scheme, host, parts.port, parts.path.rstrip("/")

    return norm(a) == norm(b)


#: An authenticated proxy route that is cheap to ask for: an asset id that
#: doesn't exist answers 404 when the request is let in, 401 when it isn't.
#: The health check can't tell, because it skips authentication.
_AUTH_PROBE_PATH = "/api/v2/assets/comfy-sdk-auth-probe"


def _lets_in(proxy_url: str, token: str | None, timeout: float = 2.0) -> bool | None:
    """Whether the proxy accepts a request with ``token`` (``None``: no token).

    ``None`` when the answer says nothing either way: no response, or a status
    other than 2xx/404 (let in) or 401/403 (refused).
    """
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    try:
        response = httpx.get(proxy_url + _AUTH_PROBE_PATH, headers=headers, timeout=timeout)
    except httpx.HTTPError:
        return None
    return key_accepted(response.status_code)


def _check_reuse_auth(url: str, port: int, token: str | None) -> None:
    """Refuse to reuse a proxy whose authentication isn't what was asked for.

    Reuse needs a clear answer: a probe that can't tell refuses too.
    """
    unclear = (
        f"couldn't confirm how the comfy-api-proxy on port {port} checks tokens; "
        "stop it, or start one on another port"
    )
    open_to_all = _lets_in(url, None)
    if open_to_all is None:
        raise ProxyError(unclear)
    if token:
        if open_to_all:
            raise ProxyError(
                f"the comfy-api-proxy on port {port} accepts requests without a token; "
                "stop it, or start it again with the token, before using one"
            )
        accepted = _lets_in(url, token)
        if accepted is None:
            raise ProxyError(unclear)
        if not accepted:
            raise ProxyError(f"the comfy-api-proxy on port {port} rejects this token")
    elif not open_to_all:
        raise ProxyError(
            f"the comfy-api-proxy on port {port} requires a token; pass token= to use it"
        )


def _port_in_use(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.5)
        return sock.connect_ex((_LOOPBACK, port)) == 0


def _proxy_command() -> list[str]:
    if importlib.util.find_spec("comfy_api_proxy") is not None:
        return [sys.executable, "-m", "comfy_api_proxy.cli"]
    found = shutil.which("comfy-api-proxy")
    if found:
        return [found]
    raise ProxyNotInstalled()


def _child_env() -> dict[str, str] | None:
    """The environment for ``python -m comfy_api_proxy.cli``, or ``None`` to inherit.

    A host app may import packages from folders it adds to ``sys.path`` at run
    time (Blender's extension wheels, for one). A child interpreter doesn't
    see those, so put the folders this process imports the proxy and its
    dependencies from on the child's ``PYTHONPATH``.
    """
    spec = importlib.util.find_spec("comfy_api_proxy")
    if spec is None or not spec.submodule_search_locations:
        return None
    site = str(Path(next(iter(spec.submodule_search_locations))).parent)
    env = dict(os.environ)
    paths = [site, *(p for p in sys.path if p and p != site)]
    if env.get("PYTHONPATH"):
        paths.append(env["PYTHONPATH"])
    env["PYTHONPATH"] = os.pathsep.join(paths)
    return env


class ProxyProcess:
    """A comfy-api-proxy serving one ComfyUI on loopback.

    When :func:`start_proxy` started it, :meth:`stop` (or leaving a ``with``
    block, or the host app exiting) stops it. When it reused a proxy that was
    already running, :meth:`stop` leaves that proxy alone.
    """

    def __init__(
        self,
        url: str,
        comfyui_url: str,
        *,
        process: subprocess.Popen[bytes] | None = None,
        token: str | None = None,
    ) -> None:
        self.url = url
        self.comfyui_url = comfyui_url
        self._process = process
        self._token = token
        if process is not None:
            atexit.register(self.stop)

    @property
    def reused(self) -> bool:
        """Whether this wraps a proxy that was already running."""
        return self._process is None

    @property
    def pid(self) -> int | None:
        """The child process id, or ``None`` for a reused proxy."""
        return self._process.pid if self._process is not None else None

    @property
    def running(self) -> bool:
        """Whether the proxy answers its health check right now."""
        return probe_proxy(self.url) is not None

    def backend(self, *, name: str = "local") -> Backend:
        """A local :class:`Backend` for this proxy, carrying its token if it has one."""
        return Backend.local(self.url, token=self._token, name=name)

    def stop(self, timeout: float = 5.0) -> None:
        """Stop the child process, if this object started it. Safe to call twice."""
        process, self._process = self._process, None
        if process is None:
            return
        atexit.unregister(self.stop)
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=timeout)

    def __enter__(self) -> ProxyProcess:
        return self

    def __exit__(self, *exc: object) -> None:
        self.stop()

    def __repr__(self) -> str:
        return (
            f"ProxyProcess(url={self.url!r}, comfyui_url={self.comfyui_url!r}, "
            f"reused={self.reused})"
        )


def start_proxy(
    comfyui_url: str,
    port: int = 8189,
    *,
    token: str | None = None,
    timeout: float = 15.0,
    command: Sequence[str] | None = None,
) -> ProxyProcess:
    """Serve ``comfyui_url`` through comfy-api-proxy on ``127.0.0.1:port``.

    Reuses a proxy already on that port when it serves the same ComfyUI
    (same URL, path included) with the authentication asked for: with
    ``token``, one that refuses requests without it and accepts it; without,
    one that needs no token.
    Otherwise starts one as a child process, bound to loopback only, and
    waits up to ``timeout`` seconds for its health check.

    ``token`` makes the proxy require it as a bearer token. comfy-api-proxy
    takes the token as a command-line argument, so other users of this
    computer can read it in the process list; on a shared computer, rely on
    the loopback bind instead. ``command`` replaces the proxy executable
    (for tests, or a bundled copy).

    Raises :class:`ProxyNotInstalled` when comfy-api-proxy isn't available,
    and :class:`ProxyError` when the port is taken by something else or the
    proxy doesn't come up.
    """
    url = f"http://{_LOOPBACK}:{port}"
    comfyui_url = comfyui_url.rstrip("/")
    upstream = probe_proxy(url)
    if upstream is not None:
        if upstream and not _same_url(upstream, comfyui_url):
            raise ProxyError(
                f"a comfy-api-proxy on port {port} already serves {upstream}, "
                f"not {comfyui_url}; stop it or pick another port"
            )
        _check_reuse_auth(url, port, token)
        return ProxyProcess(url, comfyui_url, token=token)
    if _port_in_use(port):
        raise ProxyError(f"port {port} is in use by something other than comfy-api-proxy")

    argv = [*(command or _proxy_command()), "run", "--comfyui", comfyui_url]
    argv += ["--host", _LOOPBACK, "--port", str(port)]
    if token:
        argv += ["--token", token]
    # stdout carries only the startup banner; stderr is kept to explain a
    # failed start, in an unlinked temp file closed on every way out.
    with tempfile.TemporaryFile() as log:
        process = subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=log,
            env=_child_env() if command is None else None,
        )
        proxy = ProxyProcess(url, comfyui_url, process=process, token=token)

        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if process.poll() is not None:
                log.seek(0)
                tail = log.read()[-800:].decode("utf-8", "replace").strip()
                proxy.stop()
                raise ProxyError(
                    f"comfy-api-proxy exited with code {process.returncode}"
                    + (f": {tail}" if tail else "")
                )
            if probe_proxy(url, timeout=0.5) is not None:
                return proxy
            time.sleep(0.2)
        proxy.stop()
    raise ProxyError(f"comfy-api-proxy did not answer on {url} within {timeout}s")


__all__ = [
    "DEFAULT_COMFYUI_PORTS",
    "LocalInstall",
    "ProxyProcess",
    "desktop_candidates",
    "desktop_data_dir",
    "desktop_state_dir",
    "discover_local",
    "probe_comfyui",
    "probe_proxy",
    "start_proxy",
]
