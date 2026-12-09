"""Sessions and integration jobs: run a :class:`BoundWorkflow`, read results by name.

A :class:`Session` wraps one core client (:class:`~comfy_sdk.Comfy`). It
materializes a bound workflow (values written in, seeds drawn, files turned
into lazy assets) and submits it through that client, so idempotency, 429
backoff and asset upload stay exactly as the core client does them.

What comes back is an :class:`IntegrationJob`: the core job plus the interface
and values it ran with, so a result can be read by its interface name
(``job.output("albedo")``) instead of by node id.

:class:`AsyncSession` and :class:`AsyncIntegrationJob` mirror both over
:class:`~comfy_sdk.AsyncComfy`.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator, Mapping
from typing import Any, Generic, TypeVar

from ..client import AsyncComfy, Comfy
from ..events import Event
from ..jobs import AsyncJob, Job
from ..outputs import AsyncOutput, Output
from .interface import WorkflowInterface
from .workflow import BoundWorkflow, Materialized

_O = TypeVar("_O", Output, AsyncOutput)


class _Named(Generic[_O]):
    """Name-based output lookup shared by the sync and async job wrappers."""

    interface: WorkflowInterface
    _outputs: Any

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

    def __init__(self, job: Job, interface: WorkflowInterface, run: Materialized) -> None:
        self.job = job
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

    def __init__(self, job: AsyncJob, interface: WorkflowInterface, run: Materialized) -> None:
        self.job = job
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
    """Runs bound workflows through one :class:`~comfy_sdk.Comfy` client."""

    def __init__(self, client: Comfy) -> None:
        self.client = client

    def submit(
        self,
        workflow: BoundWorkflow,
        *,
        api_key: str | None = None,
        idempotency_key: str | None = None,
        metadata: Mapping[str, str] | None = None,
    ) -> IntegrationJob:
        """Materialize ``workflow`` and submit it; returns at once.

        The arguments mean what they mean on :meth:`Comfy.submit`.
        """
        run = workflow.materialize(file_factory=self.client.assets.from_file)
        job = self.client.submit(
            run.workflow, api_key=api_key, idempotency_key=idempotency_key, metadata=metadata
        )
        return IntegrationJob(job, workflow.interface, run)

    def run(
        self,
        workflow: BoundWorkflow,
        *,
        api_key: str | None = None,
        timeout: float | None = None,
    ) -> IntegrationJob:
        """Submit, then wait for the job to succeed. Raises ``JobFailed`` otherwise."""
        run = workflow.materialize(file_factory=self.client.assets.from_file)
        job = self.client.run(run.workflow, api_key=api_key, timeout=timeout)
        return IntegrationJob(job, workflow.interface, run)

    def __repr__(self) -> str:
        return f"Session({self.client!r})"


class AsyncSession:
    """Asynchronous :class:`Session` over :class:`~comfy_sdk.AsyncComfy`."""

    def __init__(self, client: AsyncComfy) -> None:
        self.client = client

    async def submit(
        self,
        workflow: BoundWorkflow,
        *,
        api_key: str | None = None,
        idempotency_key: str | None = None,
        metadata: Mapping[str, str] | None = None,
    ) -> AsyncIntegrationJob:
        """Materialize ``workflow`` and submit it; returns at once."""
        run = workflow.materialize(file_factory=self.client.assets.from_file)
        job = await self.client.submit(
            run.workflow, api_key=api_key, idempotency_key=idempotency_key, metadata=metadata
        )
        return AsyncIntegrationJob(job, workflow.interface, run)

    async def run(
        self,
        workflow: BoundWorkflow,
        *,
        api_key: str | None = None,
        timeout: float | None = None,
    ) -> AsyncIntegrationJob:
        """Submit, then wait for the job to succeed. Raises ``JobFailed`` otherwise."""
        run = workflow.materialize(file_factory=self.client.assets.from_file)
        job = await self.client.run(run.workflow, api_key=api_key, timeout=timeout)
        return AsyncIntegrationJob(job, workflow.interface, run)

    def __repr__(self) -> str:
        return f"AsyncSession({self.client!r})"


__all__ = ["AsyncIntegrationJob", "AsyncSession", "IntegrationJob", "Session"]
