"""Building blocks for integrating Comfy into another app. **Experimental.**

Everything under ``comfy_sdk.integrations`` may change in any release while the
layer is piloted, without a deprecation period. The rest of ``comfy_sdk`` keeps
its usual compatibility promise; nothing here changes how ``Comfy`` or
``AsyncComfy`` behave.

The layer wraps the core client rather than extending it. Today it provides:

* :class:`WorkflowInterface`: named, typed inputs and outputs for a workflow,
  read from a ``comfy_interface`` manifest, App Mode's ``linearData``, or
  detected from the graph.
* :class:`BoundWorkflow`: a workflow file loaded with its interface, so
  inputs are set by name and each run gets fresh random seeds.
* :class:`Backend` / :class:`Backends`: Local, Cloud, a deployment or Router
  as named profiles, loadable from host preferences.
* :func:`discover_local` / :func:`start_proxy`: find a local ComfyUI and put
  comfy-api-proxy in front of it (the proxy needs the ``local`` extra).
* :meth:`Session.preflight` and ``allow_spend=False``: check a workflow
  against a backend, and refuse Partner Node spend, before any job exists.
* :class:`BoundModel`: a Comfy Router model with the same interface, from its
  published schema (``session.bind_model(model)``).
* :class:`HostBridge`: run calls off a host app's main thread and get results
  back on it.
* :class:`Session` / :class:`AsyncSession`: run a bound workflow on a backend
  and read its results by name from an :class:`IntegrationJob`.
"""

from __future__ import annotations

from ._catalog import NodeCatalog
from .backends import BACKEND_KINDS, DEFAULT_PROXY_URL, Backend, Backends
from .errors import (
    InvalidInputValue,
    InvalidInterface,
    ProxyError,
    ProxyNotInstalled,
    SpendNotAllowed,
    UnknownInput,
)
from .host import HostBridge, Task
from .interface import (
    INPUT_TYPES,
    OUTPUT_KINDS,
    InterfaceInput,
    InterfaceOutput,
    Preset,
    WorkflowInterface,
)
from .local import LocalInstall, ProxyProcess, discover_local, start_proxy
from .model import BoundModel, ModelOutput, ModelRun
from .preflight import Preflight
from .session import AsyncIntegrationJob, AsyncSession, IntegrationJob, Session
from .workflow import SEED_LIMIT, BoundWorkflow, Materialized

__all__ = [
    "BACKEND_KINDS",
    "DEFAULT_PROXY_URL",
    "Backend",
    "Backends",
    "SEED_LIMIT",
    "AsyncIntegrationJob",
    "AsyncSession",
    "BoundModel",
    "BoundWorkflow",
    "HostBridge",
    "INPUT_TYPES",
    "OUTPUT_KINDS",
    "IntegrationJob",
    "InterfaceInput",
    "InterfaceOutput",
    "InvalidInputValue",
    "InvalidInterface",
    "LocalInstall",
    "Materialized",
    "ModelOutput",
    "ModelRun",
    "NodeCatalog",
    "Preflight",
    "Preset",
    "ProxyError",
    "ProxyNotInstalled",
    "ProxyProcess",
    "Session",
    "SpendNotAllowed",
    "Task",
    "UnknownInput",
    "WorkflowInterface",
    "discover_local",
    "start_proxy",
]
