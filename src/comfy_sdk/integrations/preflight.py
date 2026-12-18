"""Check a workflow against a backend before running it.

:func:`Session.preflight` answers, before any job exists: can this backend be
reached, does it accept the key, does it have every node the graph uses,
will the run spend Comfy Credits (any run on Cloud, a deployment or
Router, and Partner Nodes anywhere), and are the
workflow's own inputs valid. Each answer is a field of :class:`Preflight`,
so a host app can show all of them at once instead of failing on the first.
"""

from __future__ import annotations

from dataclasses import dataclass

import httpx

from ._catalog import (
    NodeCatalog,
    acatalog_url,
    catalog_url,
    graph_classes,
    key_accepted,
    key_check_url,
)
from .workflow import BoundWorkflow

#: Backend kinds where every run is billed in Comfy Credits.
CHARGING_KINDS = frozenset({"cloud", "deployment", "router"})

#: The Cloud catalog is about 12 MB; give it time on a slow connection.
CATALOG_TIMEOUT = 60.0
_PROBE_TIMEOUT = 10.0


@dataclass(frozen=True)
class Preflight:
    """What a backend says about one workflow, before running it."""

    #: The backend's name, or its URL for a session built from a client.
    backend: str
    #: ``"local"``, ``"cloud"``, ``"deployment"`` or ``"router"``.
    backend_kind: str
    #: Whether the backend answered at all.
    reachable: bool
    #: ``True`` accepted, ``False`` rejected (401/403), ``None`` not needed or unknown
    #: (no answer, or one such as a 503 that says nothing about the key).
    key_ok: bool | None
    #: Whether the node catalog was read. When ``False``, the node fields are empty
    #: because they are unknown, not because nothing is missing.
    catalog_checked: bool
    #: Node classes the graph uses that the backend doesn't have.
    missing_nodes: tuple[str, ...] = ()
    #: Partner Node classes the graph uses; running it spends Comfy Credits.
    partner_nodes: tuple[str, ...] = ()
    #: The workflow's own problems, from :meth:`BoundWorkflow.problems`.
    input_problems: tuple[str, ...] = ()

    @property
    def spends_credits(self) -> bool | None:
        """Whether running it spends Comfy Credits; ``None`` when unknown.

        Always on Cloud, a deployment or Router; on a local backend, only when
        the graph uses Partner Nodes. ``None`` when a local backend's node
        list couldn't be read, so Partner Nodes weren't checked: a host should
        treat that as a run that may spend, not as a free one.
        """
        if self.backend_kind in CHARGING_KINDS or self.partner_nodes:
            return True
        return False if self.catalog_checked else None

    @property
    def ok(self) -> bool:
        """Whether nothing found stops the run. Spending credits is not a problem here."""
        return (
            self.reachable
            and self.key_ok is not False
            and not self.missing_nodes
            and not self.input_problems
        )

    def messages(self) -> list[str]:
        """One sentence per finding, for a host app's status area."""
        out: list[str] = []
        if not self.reachable:
            out.append(f"{self.backend} did not answer.")
        if self.key_ok is False:
            out.append(
                f"{self.backend} rejected the API key."
                if self.backend_kind != "local"
                else f"{self.backend} rejected the request: check the proxy token."
            )
        if self.reachable and self.key_ok is not False and not self.catalog_checked:
            out.append(f"Couldn't read {self.backend}'s node list, so nodes weren't checked.")
        if self.missing_nodes:
            out.append(f"{self.backend} is missing nodes: {', '.join(self.missing_nodes)}.")
        if self.partner_nodes:
            out.append(
                f"Uses Partner Nodes, which spend Comfy Credits: {', '.join(self.partner_nodes)}."
            )
        out.extend(self.input_problems)
        if self.reachable and self.key_ok is not False and self.backend_kind in CHARGING_KINDS:
            out.append(f"Runs on {self.backend} spend Comfy Credits.")
        return out


@dataclass(frozen=True)
class _Conn:
    label: str
    base_url: str
    kind: str
    key: str | None

    def headers(self, url: str) -> dict[str, str]:
        # The key only goes to the backend itself. A local catalog is read from
        # ComfyUI directly, which never gets the proxy's token.
        if not self.key or not url.startswith(self.base_url.rstrip("/") + "/"):
            return {}
        return {"Authorization": f"Bearer {self.key}"}

    def key_needed(self) -> bool:
        return self.kind != "local" or bool(self.key)


def _finish(
    conn: _Conn,
    workflow: BoundWorkflow,
    reachable: bool,
    key_ok: bool | None,
    catalog: NodeCatalog | None,
) -> Preflight:
    classes = graph_classes(workflow.workflow.json)
    return Preflight(
        backend=conn.label,
        backend_kind=conn.kind,
        reachable=reachable,
        key_ok=key_ok,
        catalog_checked=catalog is not None,
        missing_nodes=catalog.missing(classes) if catalog is not None else (),
        partner_nodes=catalog.partner(classes) if catalog is not None else (),
        input_problems=tuple(workflow.problems()),
    )


def _parse_catalog(response: httpx.Response) -> NodeCatalog | None:
    if response.status_code != 200:
        return None
    try:
        return NodeCatalog.from_object_info(response.json())
    except ValueError:
        return None


def fetch_catalog(conn: _Conn) -> NodeCatalog | None:
    """The backend's catalog, or ``None`` when it can't be read."""
    url = catalog_url(conn.base_url, conn.kind)
    try:
        response = httpx.get(url, headers=conn.headers(url), timeout=CATALOG_TIMEOUT)
    except httpx.HTTPError:
        return None
    return _parse_catalog(response)


async def afetch_catalog(conn: _Conn, client: httpx.AsyncClient) -> NodeCatalog | None:
    """Asynchronous :func:`fetch_catalog`."""
    url = await acatalog_url(conn.base_url, conn.kind, client)
    try:
        response = await client.get(url, headers=conn.headers(url), timeout=CATALOG_TIMEOUT)
    except httpx.HTTPError:
        return None
    return _parse_catalog(response)


def _probe(conn: _Conn) -> tuple[bool, bool | None]:
    url = key_check_url(conn.base_url)
    try:
        response = httpx.get(url, headers=conn.headers(url), timeout=_PROBE_TIMEOUT)
    except httpx.HTTPError:
        return False, None
    return True, _key_status(conn, response.status_code)


def _key_status(conn: _Conn, status: int) -> bool | None:
    accepted = key_accepted(status)
    if conn.key_needed():
        return accepted
    # A local proxy with no token configured here: only its refusal says
    # anything (it was started with a token this profile lacks).
    return False if accepted is False else None


async def _aprobe(conn: _Conn, client: httpx.AsyncClient) -> tuple[bool, bool | None]:
    url = key_check_url(conn.base_url)
    try:
        response = await client.get(url, headers=conn.headers(url), timeout=_PROBE_TIMEOUT)
    except httpx.HTTPError:
        return False, None
    return True, _key_status(conn, response.status_code)


def run_preflight(
    conn: _Conn, workflow: BoundWorkflow, catalog: NodeCatalog | None
) -> tuple[Preflight, NodeCatalog | None]:
    reachable, key_ok = _probe(conn)
    if catalog is None and reachable and key_ok is not False:
        catalog = fetch_catalog(conn)
    return _finish(conn, workflow, reachable, key_ok, catalog), catalog


async def arun_preflight(
    conn: _Conn, workflow: BoundWorkflow, catalog: NodeCatalog | None
) -> tuple[Preflight, NodeCatalog | None]:
    async with httpx.AsyncClient() as client:
        reachable, key_ok = await _aprobe(conn, client)
        if catalog is None and reachable and key_ok is not False:
            catalog = await afetch_catalog(conn, client)
    return _finish(conn, workflow, reachable, key_ok, catalog), catalog


def partner_nodes_of(workflow: BoundWorkflow, catalog: NodeCatalog) -> tuple[str, ...]:
    return catalog.partner(graph_classes(workflow.workflow.json))


__all__ = ["CATALOG_TIMEOUT", "CHARGING_KINDS", "Preflight"]
