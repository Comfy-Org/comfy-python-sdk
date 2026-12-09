"""Building blocks for integrating Comfy into another app. **Experimental.**

Everything under ``comfy_sdk.integrations`` may change in any release while the
layer is piloted, without a deprecation period. The rest of ``comfy_sdk`` keeps
its usual compatibility promise; nothing here changes how ``Comfy`` or
``AsyncComfy`` behave.

The layer wraps the core client rather than extending it. Today it provides:

* :class:`WorkflowInterface`: named, typed inputs and outputs for a workflow,
  read from a ``comfy_interface`` manifest, a ``comfy_unreal`` manifest, App
  Mode's ``linearData``, or detected from the graph.
* :class:`BoundWorkflow`: a workflow file loaded with its interface, so
  inputs are set by name and each run gets fresh random seeds.
* :class:`Session` / :class:`AsyncSession`: run a bound workflow through a
  core client and read its results by name from an :class:`IntegrationJob`.
"""

from __future__ import annotations

from .errors import InvalidInputValue, InvalidInterface, UnknownInput
from .interface import (
    INPUT_TYPES,
    OUTPUT_KINDS,
    InterfaceInput,
    InterfaceOutput,
    Preset,
    WorkflowInterface,
)
from .session import AsyncIntegrationJob, AsyncSession, IntegrationJob, Session
from .workflow import SEED_LIMIT, BoundWorkflow, Materialized

__all__ = [
    "SEED_LIMIT",
    "AsyncIntegrationJob",
    "AsyncSession",
    "BoundWorkflow",
    "INPUT_TYPES",
    "OUTPUT_KINDS",
    "IntegrationJob",
    "InterfaceInput",
    "InterfaceOutput",
    "InvalidInputValue",
    "InvalidInterface",
    "Materialized",
    "Preset",
    "Session",
    "UnknownInput",
    "WorkflowInterface",
]
