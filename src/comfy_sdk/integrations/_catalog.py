"""The node catalog a backend serves, read for preflight checks.

ComfyUI describes every node class it can run in ``/object_info``. Comfy
Cloud serves the same document at ``/api/object_info`` (behind the API key).
comfy-api-proxy does not forward it, so for a local backend the catalog is
read from the ComfyUI the proxy reports in its health check.

Partner Nodes are recognised by the ``api_node`` flag the catalog sets on
them, never by class name, so a newly added partner is covered without an
SDK release.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

import httpx

#: The asset id the key check asks for. No asset has it, so a working key
#: gets 404 (or any answer but 401/403) and a rejected key gets 401 or 403.
_ZERO_ASSET = "00000000-0000-0000-0000-000000000000"
_LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1")


@dataclass(frozen=True)
class NodeCatalog:
    """The node classes one backend can run, from its ``object_info``."""

    nodes: Mapping[str, Mapping[str, Any]] = field(repr=False)

    @classmethod
    def from_object_info(cls, data: Any) -> NodeCatalog:
        """Build from a parsed ``object_info`` document. Non-object entries are dropped."""
        if not isinstance(data, Mapping):
            raise ValueError("object_info must be a JSON object of node classes")
        return cls({k: v for k, v in data.items() if isinstance(v, Mapping)})

    def __contains__(self, class_type: object) -> bool:
        return class_type in self.nodes

    def __len__(self) -> int:
        return len(self.nodes)

    def missing(self, class_types: Iterable[str]) -> tuple[str, ...]:
        """The given classes this backend lacks, sorted and de-duplicated."""
        return tuple(sorted({c for c in class_types if c not in self.nodes}))

    def partner(self, class_types: Iterable[str]) -> tuple[str, ...]:
        """The given classes that are Partner Nodes (``api_node: true``)."""
        return tuple(
            sorted({c for c in class_types if c in self.nodes and self.nodes[c].get("api_node")})
        )

    def display_names(self) -> dict[str, str]:
        """Class name to display name, for :meth:`WorkflowInterface.detect`."""
        return {
            k: str(v["display_name"])
            for k, v in self.nodes.items()
            if isinstance(v.get("display_name"), str)
        }

    def __repr__(self) -> str:
        return f"NodeCatalog({len(self.nodes)} node classes)"


def graph_classes(graph: Mapping[str, Any]) -> list[str]:
    """Every ``class_type`` in an API-format graph."""
    return [
        str(node["class_type"])
        for node in graph.values()
        if isinstance(node, Mapping) and isinstance(node.get("class_type"), str)
    ]


def is_loopback(url: str) -> bool:
    """Whether ``url`` points at this computer."""
    return (urlsplit(url).hostname or "").lower() in _LOOPBACK_HOSTS


def _headers(api_key: str | None) -> dict[str, str]:
    return {"Authorization": f"Bearer {api_key}"} if api_key else {}


def catalog_url(base_url: str, kind: str) -> str:
    """Where ``object_info`` lives for a backend.

    A local backend's URL is usually a proxy, so this asks the proxy which
    ComfyUI it serves (one loopback request) and reads ComfyUI's own
    ``/object_info``. Anything else, including a local server that is not a
    proxy, is asked for ``/api/object_info`` as Cloud serves it.
    """
    base = base_url.rstrip("/")
    if kind == "local":
        from .local import probe_proxy

        upstream = probe_proxy(base)
        if upstream:
            return f"{upstream}/object_info"
    return f"{base}/api/object_info"


async def acatalog_url(base_url: str, kind: str, client: httpx.AsyncClient) -> str:
    """Asynchronous :func:`catalog_url`."""
    base = base_url.rstrip("/")
    if kind != "local":
        return f"{base}/api/object_info"
    try:
        response = await client.get(f"{base}/api/v2/health", timeout=1.0)
        body = response.json() if response.status_code == 200 else None
    except (httpx.HTTPError, ValueError):
        body = None
    upstream = body.get("upstream") if isinstance(body, dict) else None
    upstream = upstream.rstrip("/") if isinstance(upstream, str) else ""
    # An empty upstream falls back to the backend's own catalog, as catalog_url does.
    if isinstance(body, dict) and body.get("status") == "healthy" and upstream:
        return f"{upstream}/object_info"
    return f"{base}/api/object_info"


def key_check_url(base_url: str) -> str:
    return f"{base_url.rstrip('/')}/api/v2/assets/{_ZERO_ASSET}"


def key_accepted(status: int) -> bool | None:
    """``False`` for 401/403, ``True`` when the request got past authentication
    (the probe asks for an asset that doesn't exist, so 404 is the expected
    answer), and ``None`` for anything else, such as a 503, that says nothing
    about the key."""
    if status in (401, 403):
        return False
    if status == 404 or 200 <= status < 300:
        return True
    return None


__all__ = ["NodeCatalog", "graph_classes", "is_loopback"]
