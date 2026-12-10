"""Sessions and integration jobs: run a :class:`BoundWorkflow`, read results by name.

A :class:`Session` wraps one core client (:class:`~comfy_sdk.Comfy`). It
materializes a bound workflow (values written in, seeds drawn, files turned
into lazy assets) and submits it through that client, so idempotency, 429
backoff and asset upload stay exactly as the core client does them.

Before running, :meth:`Session.preflight` checks the backend against the
workflow (reachable, key accepted, nodes present, Partner Nodes used), and a
session created with ``allow_spend=False`` refuses, before any request, a
workflow whose Partner Nodes would spend Comfy Credits.

What comes back is an :class:`IntegrationJob`: the core job plus the interface
and values it ran with, so a result can be read by its interface name
(``job.output("albedo")``) instead of by node id.

:class:`AsyncSession` and :class:`AsyncIntegrationJob` mirror both over
:class:`~comfy_sdk.AsyncComfy`.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator, Mapping
from typing import Any, Generic, TypeVar

import httpx

from ..client import COMFY_CLOUD_BASE_URL, AsyncComfy, Comfy
from ..events import Event
from ..jobs import AsyncJob, Job
from ..models import AsyncModels, Models
from ..outputs import AsyncOutput, Output
from . import provenance as _provenance
from ._catalog import NodeCatalog, is_loopback
from .backends import Backend
from .errors import SpendNotAllowed
from .interface import WorkflowInterface
from .preflight import (
    CHARGING_KINDS,
    Preflight,
    _Conn,
    afetch_catalog,
    arun_preflight,
    fetch_catalog,
    partner_nodes_of,
    run_preflight,
)
from .workflow import BoundWorkflow, Materialized

_O = TypeVar("_O", Output, AsyncOutput)


def _target(backend: Backend) -> dict[str, Any]:
    """Construction arguments for a client that serves ``backend``."""
    key = backend.resolve_key()
    if backend.kind == "router":
        # Router is reached through client.models; the jobs surface of this
        # client is never used, so it points at Cloud rather than at Router.
        return {
            "base_url": COMFY_CLOUD_BASE_URL,
            "api_key": key,
            "router_base_url": backend.base_url,
        }
    return {"base_url": backend.base_url, "api_key": key, "project_id": backend.project_id}


def _conn(backend: Backend | None, client: Comfy | AsyncComfy) -> _Conn:
    """Where preflight requests go, and with which key."""
    if backend is not None:
        return _Conn(backend.name, backend.base_url, backend.kind, backend.resolve_key())
    low = client._low
    # A session built from a client has no profile: read the key the client's
    # transport was prepared with (same distribution, so not a foreign private).
    key = low._p.api_key
    kind = "local" if is_loopback(low.base_url) else "cloud"
    return _Conn(low.safe_base_url, low.base_url, kind, key)


_UNCHECKED = "couldn't read the backend's node list to check for Partner Nodes"


def _refuse_router_jobs(backend: Backend | None) -> None:
    if backend is not None and backend.kind == "router":
        raise ValueError(
            f"backend {backend.name!r} is Comfy Router, which runs single models, not "
            "workflows; use session.models.run(), or a local, cloud or deployment backend"
        )


class _Named(Generic[_O]):
    """Name-based output lookup shared by the sync and async job wrappers."""

    interface: WorkflowInterface
    _outputs: Any
    _run: Materialized
    _backend: tuple[str, str]
    project_id: str | None
    job: Any

    def provenance(self, output_name: str | None = None) -> dict[str, Any]:
        """A JSON-serializable record of what produced this job's results.

        Keys: ``provenance_version``, ``job_id``, ``backend`` (``name`` and
        ``kind``, plus ``project_id`` when the job ran in a project),
        ``graph_sha256`` (of the graph exactly as submitted),
        ``inputs`` (by interface name, seeds resolved), ``sdk_version`` and
        ``created_at`` (the job's creation time, ISO 8601). With
        ``output_name``, also ``output_name`` and ``output`` (its node,
        kind and role). Never carries a key, a token or file contents.
        Raises ``KeyError`` for an output name the interface lacks.
        """
        output = None
        if output_name is not None:
            spec = self.interface.output(output_name)
            output = {"name": spec.name, "node_id": spec.node_id, "kind": spec.kind}
            if spec.role:
                output["role"] = spec.role
        try:
            created_at = self.job.created_at
        except (AttributeError, LookupError, TypeError):
            created_at = None
        graph = self._run.workflow.json
        inputs = dict(self._run.inputs)
        for field in self.interface.inputs:
            if field.type != "File" or field.name not in inputs:
                continue
            # The graph holds the uploaded asset handle; record its id beside the path.
            handle = graph.get(field.node_id, {}).get("inputs", {}).get(field.input)
            if hasattr(handle, "file_path") and hasattr(handle, "id"):
                inputs[field.name] = {"file_path": handle.file_path, "asset_id": handle.id}
        return _provenance.build(
            job_id=self.job.id,
            backend_name=self._backend[0],
            backend_kind=self._backend[1],
            project_id=self.project_id,
            graph=graph,
            inputs=inputs,
            created_at=created_at,
            output=output,
        )

    def _all(self) -> list[_O]:
        outputs: list[_O] = self._outputs()
        return outputs

    def _by_node(self, node_id: str) -> list[_O]:
        return [o for o in self._all() if o.node_id == node_id]

    def output(self, name: str) -> _O:
        """The first result of the output called ``name``.

        Raises ``KeyError`` for a name the interface lacks (listing the valid
        ones) and ``LookupError`` when the job produced nothing for it, which
        happens before the job succeeds or when the output node was skipped.
        """
        spec = self.interface.output(name)
        found = self._by_node(spec.node_id)
        if not found:
            raise LookupError(
                f"output {spec.name!r} (node {spec.node_id}) has no result yet; "
                "wait for the job to succeed first"
            )
        return found[0]

    def outputs_by_name(self) -> dict[str, list[_O]]:
        """Every named output mapped to its results (empty lists included)."""
        return {o.name: self._by_node(o.node_id) for o in self.interface.outputs}

    def outputs_of_kind(self, kind: str) -> dict[str, list[_O]]:
        """Like :meth:`outputs_by_name`, for outputs of one ``kind`` (``"Image"``...)."""
        return {o.name: self._by_node(o.node_id) for o in self.interface.outputs_of_kind(kind)}


class IntegrationJob(_Named[Output]):
    """A submitted job, with the interface and values it ran with.

    The core handle stays reachable as :attr:`job` for everything this wrapper
    does not repeat (events detail, metrics, logs).
    """

    def __init__(
        self,
        job: Job,
        interface: WorkflowInterface,
        run: Materialized,
        *,
        backend: tuple[str, str] = ("unknown", "unknown"),
        project_id: str | None = None,
    ) -> None:
        self.job = job
        self._backend = backend
        #: The project (preview) the job ran in; ``None`` for the workspace default.
        self.project_id = project_id
        self.interface = interface
        #: The values the graph was materialized with, seeds resolved.
        self.inputs: Mapping[str, Any] = dict(run.inputs)
        self._run = run

    def _outputs(self) -> list[Output]:
        return self.job.outputs

    @property
    def id(self) -> str:
        return self.job.id

    @property
    def status(self) -> str:
        return self.job.status

    def refresh(self) -> IntegrationJob:
        """Re-fetch the job's state once; returns ``self``."""
        self.job.refresh()
        return self

    def wait(self, timeout: float | None = None) -> IntegrationJob:
        """Poll until the job ends; returns ``self``. Raises ``TimeoutError``."""
        self.job.wait(timeout=timeout)
        return self

    def result(self) -> IntegrationJob:
        """Wait, then raise ``JobFailed`` unless the job succeeded; returns ``self``."""
        self.job.result()
        return self

    def cancel(self) -> IntegrationJob:
        """Ask the server to cancel the job; returns ``self``."""
        self.job.cancel()
        return self

    def events(self) -> Iterator[Event]:
        """The core job's live events."""
        yield from self.job.events()

    def __repr__(self) -> str:
        return f"IntegrationJob(id={self.id!r}, status={self.status!r})"


class AsyncIntegrationJob(_Named[AsyncOutput]):
    """Asynchronous :class:`IntegrationJob`."""

    def __init__(
        self,
        job: AsyncJob,
        interface: WorkflowInterface,
        run: Materialized,
        *,
        backend: tuple[str, str] = ("unknown", "unknown"),
        project_id: str | None = None,
    ) -> None:
        self.job = job
        self._backend = backend
        #: The project (preview) the job ran in; ``None`` for the workspace default.
        self.project_id = project_id
        self.interface = interface
        #: The values the graph was materialized with, seeds resolved.
        self.inputs: Mapping[str, Any] = dict(run.inputs)
        self._run = run

    def _outputs(self) -> list[AsyncOutput]:
        return self.job.outputs

    @property
    def id(self) -> str:
        return self.job.id

    @property
    def status(self) -> str:
        return self.job.status

    async def refresh(self) -> AsyncIntegrationJob:
        """Re-fetch the job's state once; returns ``self``."""
        await self.job.refresh()
        return self

    async def wait(self, timeout: float | None = None) -> AsyncIntegrationJob:
        """Poll until the job ends; returns ``self``. Raises ``TimeoutError``."""
        await self.job.wait(timeout=timeout)
        return self

    async def result(self) -> AsyncIntegrationJob:
        """Wait, then raise ``JobFailed`` unless the job succeeded; returns ``self``."""
        await self.job.result()
        return self

    async def cancel(self) -> AsyncIntegrationJob:
        """Ask the server to cancel the job; returns ``self``."""
        await self.job.cancel()
        return self

    async def events(self) -> AsyncIterator[Event]:
        """The core job's live events."""
        async for event in self.job.events():
            yield event

    def __repr__(self) -> str:
        return f"AsyncIntegrationJob(id={self.id!r}, status={self.status!r})"


class Session:
    """Runs bound workflows on one backend.

    Pass a :class:`Backend` and the session builds its own client for it
    (and closes it on :meth:`close` or when a ``with`` block ends), or pass an
    existing :class:`~comfy_sdk.Comfy` to reuse it. Two sessions on two
    backends live side by side in one process, each with its own key.

    ``allow_spend=False`` makes the session refuse, before any request, any
    run that would spend Comfy Credits: every run on Cloud, a deployment or
    Router, and on a local backend a workflow with Partner Nodes. Host apps
    can set it and ask the user before running on a session that allows
    spend. The local check reads the backend's node list once per session;
    when it can't be read, the run is refused rather than risked.
    """

    def __init__(
        self,
        target: Backend | Comfy,
        *,
        timeout: float | None = 30.0,
        client_info: str | None = None,
        allow_spend: bool = True,
    ) -> None:
        #: When ``False``, ``submit`` and ``run`` raise
        #: :class:`SpendNotAllowed` for a workflow with Partner Nodes.
        self.allow_spend = allow_spend
        self._catalog: NodeCatalog | None = None
        #: The profile this session serves; ``None`` when built from a client.
        self.backend: Backend | None
        if isinstance(target, Backend):
            self.backend = target
            self.client = Comfy._for_target(
                **_target(target), timeout=timeout, client_info=client_info
            )
            self._owns_client = True
        else:
            self.backend = None
            self.client = target
            self._owns_client = False
        self._conn = _conn(self.backend, self.client)
        self._backend_id = (self._conn.label, self._conn.kind)

    @property
    def project_id(self) -> str | None:
        """The project (preview) this session's jobs go into; ``None``: the workspace default."""
        return self.client._low.project_id

    def _project(self, per_call: str | None) -> str | None:
        return per_call or self.client._low.project_id

    @property
    def models(self) -> Models:
        """``client.models``: single Router model calls on this session's key."""
        return self.client.models

    def close(self) -> None:
        """Close the client, if this session built it."""
        if self._owns_client:
            self.client.close()

    def __enter__(self) -> Session:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def catalog(self, *, refresh: bool = False) -> NodeCatalog | None:
        """The backend's node list, read once and kept; ``None`` if it can't be read."""
        _refuse_router_jobs(self.backend)
        if self._catalog is None or refresh:
            self._catalog = fetch_catalog(self._conn) or self._catalog
        return self._catalog

    def preflight(self, workflow: BoundWorkflow, *, refresh: bool = False) -> Preflight:
        """Check ``workflow`` against this backend without running anything.

        Makes read-only requests: a key check, and the node list unless this
        session already read it (``refresh=True`` reads it again).
        """
        _refuse_router_jobs(self.backend)
        result, catalog = run_preflight(self._conn, workflow, None if refresh else self._catalog)
        self._catalog = catalog or self._catalog
        return result

    def _check_spend(self, workflow: BoundWorkflow) -> None:
        if self.allow_spend:
            return
        if self._conn.kind in CHARGING_KINDS:
            raise SpendNotAllowed(reason=f"runs on {self._conn.label} spend Comfy Credits")
        catalog = self.catalog()
        if catalog is None:
            raise SpendNotAllowed(reason=_UNCHECKED)
        partners = partner_nodes_of(workflow, catalog)
        if partners:
            raise SpendNotAllowed(partners)

    def submit(
        self,
        workflow: BoundWorkflow,
        *,
        api_key: str | None = None,
        idempotency_key: str | None = None,
        metadata: Mapping[str, str] | None = None,
        project_id: str | None = None,
    ) -> IntegrationJob:
        """Materialize ``workflow`` and submit it; returns at once.

        The arguments mean what they mean on :meth:`Comfy.submit`.
        ``project_id`` overrides the backend's project for this job; its
        uploads follow the job into the same project.
        """
        _refuse_router_jobs(self.backend)
        self._check_spend(workflow)
        run = workflow.materialize(file_factory=self.client.assets.from_file)
        job = self.client.submit(
            run.workflow,
            api_key=api_key,
            idempotency_key=idempotency_key,
            metadata=metadata,
            project_id=project_id,
        )
        return IntegrationJob(
            job, workflow.interface, run, backend=self._backend_id,
            project_id=self._project(project_id),
        )  # fmt: skip

    def run(
        self,
        workflow: BoundWorkflow,
        *,
        api_key: str | None = None,
        timeout: float | None = None,
        project_id: str | None = None,
    ) -> IntegrationJob:
        """Submit, then wait for the job to succeed. Raises ``JobFailed`` otherwise."""
        _refuse_router_jobs(self.backend)
        self._check_spend(workflow)
        run = workflow.materialize(file_factory=self.client.assets.from_file)
        job = self.client.run(run.workflow, api_key=api_key, timeout=timeout, project_id=project_id)
        return IntegrationJob(
            job, workflow.interface, run, backend=self._backend_id,
            project_id=self._project(project_id),
        )  # fmt: skip

    def __repr__(self) -> str:
        return f"Session(backend={self.backend!r}, client={self.client!r})"


class AsyncSession:
    """Asynchronous :class:`Session` over :class:`~comfy_sdk.AsyncComfy`."""

    def __init__(
        self,
        target: Backend | AsyncComfy,
        *,
        timeout: float | None = 30.0,
        client_info: str | None = None,
        allow_spend: bool = True,
    ) -> None:
        #: When ``False``, ``submit`` and ``run`` raise
        #: :class:`SpendNotAllowed` for a workflow with Partner Nodes.
        self.allow_spend = allow_spend
        self._catalog: NodeCatalog | None = None
        #: The profile this session serves; ``None`` when built from a client.
        self.backend: Backend | None
        if isinstance(target, Backend):
            self.backend = target
            self.client = AsyncComfy._for_target(
                **_target(target), timeout=timeout, client_info=client_info
            )
            self._owns_client = True
        else:
            self.backend = None
            self.client = target
            self._owns_client = False
        self._conn = _conn(self.backend, self.client)
        self._backend_id = (self._conn.label, self._conn.kind)

    @property
    def project_id(self) -> str | None:
        """The project (preview) this session's jobs go into; ``None``: the workspace default."""
        return self.client._low.project_id

    def _project(self, per_call: str | None) -> str | None:
        return per_call or self.client._low.project_id

    @property
    def models(self) -> AsyncModels:
        """``client.models``: single Router model calls on this session's key."""
        return self.client.models

    async def aclose(self) -> None:
        """Close the client, if this session built it."""
        if self._owns_client:
            await self.client.aclose()

    async def __aenter__(self) -> AsyncSession:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    async def catalog(self, *, refresh: bool = False) -> NodeCatalog | None:
        """The backend's node list, read once and kept; ``None`` if it can't be read."""
        _refuse_router_jobs(self.backend)
        if self._catalog is None or refresh:
            async with httpx.AsyncClient() as http:
                found = await afetch_catalog(self._conn, http)
            self._catalog = found or self._catalog
        return self._catalog

    async def preflight(self, workflow: BoundWorkflow, *, refresh: bool = False) -> Preflight:
        """Check ``workflow`` against this backend without running anything."""
        _refuse_router_jobs(self.backend)
        result, catalog = await arun_preflight(
            self._conn, workflow, None if refresh else self._catalog
        )
        self._catalog = catalog or self._catalog
        return result

    async def _check_spend(self, workflow: BoundWorkflow) -> None:
        if self.allow_spend:
            return
        if self._conn.kind in CHARGING_KINDS:
            raise SpendNotAllowed(reason=f"runs on {self._conn.label} spend Comfy Credits")
        catalog = await self.catalog()
        if catalog is None:
            raise SpendNotAllowed(reason=_UNCHECKED)
        partners = partner_nodes_of(workflow, catalog)
        if partners:
            raise SpendNotAllowed(partners)

    async def submit(
        self,
        workflow: BoundWorkflow,
        *,
        api_key: str | None = None,
        idempotency_key: str | None = None,
        metadata: Mapping[str, str] | None = None,
        project_id: str | None = None,
    ) -> AsyncIntegrationJob:
        """Materialize ``workflow`` and submit it; returns at once."""
        _refuse_router_jobs(self.backend)
        await self._check_spend(workflow)
        run = workflow.materialize(file_factory=self.client.assets.from_file)
        job = await self.client.submit(
            run.workflow,
            api_key=api_key,
            idempotency_key=idempotency_key,
            metadata=metadata,
            project_id=project_id,
        )
        return AsyncIntegrationJob(
            job, workflow.interface, run, backend=self._backend_id,
            project_id=self._project(project_id),
        )  # fmt: skip

    async def run(
        self,
        workflow: BoundWorkflow,
        *,
        api_key: str | None = None,
        timeout: float | None = None,
        project_id: str | None = None,
    ) -> AsyncIntegrationJob:
        """Submit, then wait for the job to succeed. Raises ``JobFailed`` otherwise."""
        _refuse_router_jobs(self.backend)
        await self._check_spend(workflow)
        run = workflow.materialize(file_factory=self.client.assets.from_file)
        job = await self.client.run(
            run.workflow, api_key=api_key, timeout=timeout, project_id=project_id
        )
        return AsyncIntegrationJob(
            job, workflow.interface, run, backend=self._backend_id,
            project_id=self._project(project_id),
        )  # fmt: skip

    def __repr__(self) -> str:
        return f"AsyncSession(backend={self.backend!r}, client={self.client!r})"


__all__ = ["AsyncIntegrationJob", "AsyncSession", "IntegrationJob", "Session"]
