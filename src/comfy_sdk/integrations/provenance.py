"""Provenance: a JSON record of what produced a result.

A host app stamps it onto whatever it imports (a Blender image's custom
properties, an Unreal asset's metadata) so the result can be traced back and
reproduced: which graph ran, on which backend, with which values, and which
job made it.

The record never carries a key or token, and never a file's contents. A file
input is recorded as the path the user gave and, once uploaded, its asset id.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from datetime import datetime, timezone
from os import PathLike, fspath
from typing import Any

#: Bumped when a field changes meaning or is removed. Adding a field doesn't bump it.
PROVENANCE_VERSION = 1


def _json_safe(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, PathLike):
        return fspath(value)
    if isinstance(value, Mapping):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    if hasattr(value, "file_path") and hasattr(value, "id"):
        # A lazy asset handle: where it came from, and its id once uploaded.
        return {"file_path": value.file_path, "asset_id": value.id}
    return str(value)


def graph_sha256(graph: Mapping[str, Any]) -> str:
    """SHA-256 of a graph's canonical JSON (sorted keys, no spaces).

    The same graph with the same values always gives the same digest, so two
    results with equal digests ran the same graph.
    """
    canonical = json.dumps(
        _json_safe(graph), sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def build(
    *,
    job_id: str,
    backend_name: str,
    backend_kind: str,
    graph: Mapping[str, Any] | None = None,
    graph_digest: str | None = None,
    project_id: str | None = None,
    inputs: Mapping[str, Any],
    created_at: datetime | None,
    output: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    from .. import __version__

    if graph_digest is None:
        if graph is None:
            raise TypeError("build() needs graph or graph_digest")
        graph_digest = graph_sha256(graph)
    stamp = created_at or datetime.now(timezone.utc)
    record: dict[str, Any] = {
        "provenance_version": PROVENANCE_VERSION,
        "job_id": job_id,
        "backend": {"name": backend_name, "kind": backend_kind},
        "graph_sha256": graph_digest,
        "inputs": _json_safe(dict(inputs)),
        "sdk_version": __version__,
        "created_at": stamp.isoformat(),
    }
    if project_id:
        record["backend"]["project_id"] = project_id
    if output is not None:
        record["output_name"] = output["name"]
        record["output"] = _json_safe(dict(output))
    return record


__all__ = ["PROVENANCE_VERSION", "build", "graph_sha256"]
