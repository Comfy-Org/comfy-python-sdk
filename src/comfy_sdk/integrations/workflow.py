"""A workflow bound to its interface: load it, set inputs by name, materialize.

:class:`BoundWorkflow` wraps the core :class:`~comfy_sdk.workflows.Workflow`
rather than extending it. It keeps the values set by name apart from the
graph, so the same bound workflow can be materialized many times: each time
gives a fresh graph with the values written in and new random seeds where a
seed is unset or negative.

Loading accepts the shapes an integration meets in practice:

* a wrapper file, ``{"comfy_interface": {...}, "prompt": {...}}`` (or
  ``comfy_unreal`` / ``manifest`` in place of ``comfy_interface``);
* a bare API-format graph, whose interface is detected;
* a canvas save beside its API export (:meth:`BoundWorkflow.from_canvas_and_api`),
  since an API export carries no ``extra`` and so no manifest.

Nothing here does network I/O.
"""

from __future__ import annotations

import copy
import json
import random
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from os import PathLike, fspath
from typing import Any

from ..workflows import Workflow
from .errors import InvalidInterface
from .interface import MANIFEST_KEY, UNREAL_MANIFEST_KEY, InterfaceInput, WorkflowInterface

#: Seeds are drawn below 2**53 so they survive a round trip through any JSON
#: parser, including JavaScript's, without losing precision.
SEED_LIMIT = 2**53
#: The wrapper key the Unreal plugin's server library uses for a comfy_unreal
#: manifest.
_LEGACY_MANIFEST_KEY = "manifest"

FileFactory = Callable[[Any], Any]


def _is_canvas(data: Mapping[str, Any]) -> bool:
    return isinstance(data.get("nodes"), list) and "links" in data


def _read_json(path: str | PathLike[str]) -> Any:
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


@dataclass(frozen=True)
class Materialized:
    """One materialized run: the graph to submit and the values it used.

    ``inputs`` maps every interface input to the value written into the graph,
    with seeds already resolved, so a host can record exactly what ran. A file
    input reports the path it was given (or the asset handle's repr), never the
    file's contents.
    """

    workflow: Workflow
    inputs: Mapping[str, Any] = field(default_factory=dict)


class BoundWorkflow:
    """An API-format graph plus its :class:`WorkflowInterface`.

    Build one with :meth:`from_file`, :meth:`from_json`, :meth:`from_str` or
    :meth:`from_canvas_and_api`. Set inputs by name with :meth:`set`; the raw
    graph stays reachable as :attr:`workflow` for anything the interface does
    not cover.
    """

    def __init__(self, workflow: Workflow, interface: WorkflowInterface) -> None:
        self.workflow = workflow
        self.interface = interface
        self._values: dict[str, Any] = {}

    # -- construction -----------------------------------------------------

    @classmethod
    def from_json(
        cls, data: Mapping[str, Any], *, display_names: Mapping[str, str] | None = None
    ) -> BoundWorkflow:
        """Bind a wrapper object or a bare API-format graph.

        A wrapper holds the graph under ``prompt`` and its manifest under
        ``comfy_interface``, ``comfy_unreal`` or ``manifest`` (the last read
        as ``comfy_unreal``). A bare graph gets a detected interface;
        ``display_names`` (class name to default title, from a node catalog)
        makes that detection exact. A canvas save on its own is rejected:
        pair it with its API export through :meth:`from_canvas_and_api`.
        """
        if not isinstance(data, Mapping):
            raise InvalidInterface("a workflow file must hold a JSON object")
        if _is_canvas(data):
            raise InvalidInterface(
                "this is a canvas save (nodes and links), not an API-format graph; "
                "export it with Export (API) and load both with from_canvas_and_api()"
            )
        if "prompt" in data:
            graph = data["prompt"]
            if not isinstance(graph, Mapping) or _is_canvas(graph):
                raise InvalidInterface("the wrapper's 'prompt' must be an API-format graph")
            extra: dict[str, Any] = {}
            for key in (MANIFEST_KEY, UNREAL_MANIFEST_KEY):
                if key in data:
                    extra[key] = data[key]
            if not extra and _LEGACY_MANIFEST_KEY in data:
                extra[UNREAL_MANIFEST_KEY] = data[_LEGACY_MANIFEST_KEY]
            graph = copy.deepcopy(dict(graph))
        else:
            graph, extra = copy.deepcopy(dict(data)), {}
        return cls(Workflow(graph), _resolve(graph, extra, display_names))

    @classmethod
    def from_str(
        cls, text: str, *, display_names: Mapping[str, str] | None = None
    ) -> BoundWorkflow:
        """:meth:`from_json` on a JSON string."""
        return cls.from_json(json.loads(text), display_names=display_names)

    @classmethod
    def from_file(
        cls, path: str | PathLike[str], *, display_names: Mapping[str, str] | None = None
    ) -> BoundWorkflow:
        """:meth:`from_json` on a file."""
        return cls.from_json(_read_json(path), display_names=display_names)

    @classmethod
    def from_canvas_and_api(
        cls,
        canvas: str | PathLike[str] | Mapping[str, Any],
        api: str | PathLike[str] | Mapping[str, Any],
        *,
        display_names: Mapping[str, str] | None = None,
    ) -> BoundWorkflow:
        """Bind an API export, reading its interface from the canvas save.

        The canvas save (from **Save**) carries ``extra``, where a
        ``comfy_interface`` manifest, a ``comfy_unreal`` manifest or App
        Mode's ``linearData`` lives; the API export (from **Export (API)**)
        carries the graph to submit. Node ids match between the two. Each
        argument is a path or an already-parsed object.
        """
        canvas_data = canvas if isinstance(canvas, Mapping) else _read_json(canvas)
        api_data = api if isinstance(api, Mapping) else _read_json(api)
        if not isinstance(canvas_data, Mapping) or not _is_canvas(canvas_data):
            raise InvalidInterface("the canvas file is not a canvas save (nodes and links)")
        if not isinstance(api_data, Mapping) or _is_canvas(api_data):
            raise InvalidInterface("the API file is not an API-format graph")
        raw_extra = canvas_data.get("extra")
        extra = dict(raw_extra) if isinstance(raw_extra, Mapping) else {}
        graph = copy.deepcopy(dict(api_data))
        return cls(Workflow(graph), _resolve(graph, extra, display_names))

    # -- values -----------------------------------------------------------

    def set(self, name: str, value: Any) -> None:
        """Set input ``name``, checked against the interface.

        Raises :class:`~comfy_sdk.integrations.UnknownInput` for a name the
        interface lacks and :class:`~comfy_sdk.integrations.InvalidInputValue`
        for a value that does not fit. A ``Seed`` of ``-1`` (any negative) or
        ``None`` means a new random seed at each :meth:`materialize`.
        """
        spec = self.interface.input(name)
        self._values[spec.name] = self.interface.coerce(spec.name, value)

    def update(self, values: Mapping[str, Any]) -> None:
        """:meth:`set` each pair; nothing is changed if any pair is rejected."""
        checked = {}
        for name, value in values.items():
            spec = self.interface.input(name)
            checked[spec.name] = self.interface.coerce(spec.name, value)
        self._values.update(checked)

    def apply_preset(self, name: str) -> None:
        """Set every value the preset ``name`` lists."""
        self.update(self.interface.preset(name).values)

    def get(self, name: str) -> Any:
        """The value input ``name`` will run with: the one set, else its default."""
        spec = self.interface.input(name)
        return self._values.get(spec.name, spec.default)

    def reset(self, name: str | None = None) -> None:
        """Forget the value set for ``name`` (or for every input)."""
        if name is None:
            self._values.clear()
        else:
            self._values.pop(self.interface.input(name).name, None)

    @property
    def values(self) -> dict[str, Any]:
        """A copy of the values set by name so far."""
        return dict(self._values)

    def set_input(self, node_id: str, field: str, value: Any) -> None:
        """Set a raw graph input, as :meth:`Workflow.set_input` does.

        For graph edits the interface does not cover. A value set by name for
        the same widget still wins at :meth:`materialize`.
        """
        self.workflow.set_input(node_id, field, value)

    # -- checks -----------------------------------------------------------

    def problems(self) -> list[str]:
        """What stops this workflow from running as its interface describes.

        Each entry is one sentence: an interface entry that points at a node
        or widget the graph lacks, or a ``File`` input with no value.
        """
        found: list[str] = []
        graph = self.workflow.json
        for spec in self.interface.inputs:
            node = graph.get(spec.node_id)
            if not isinstance(node, Mapping):
                found.append(f"input {spec.name!r} points at node {spec.node_id}, not in the graph")
                continue
            inputs = node.get("inputs")
            if not isinstance(inputs, Mapping) or spec.input not in inputs:
                found.append(
                    f"input {spec.name!r} points at widget {spec.input!r}, "
                    f"which node {spec.node_id} lacks"
                )
            if spec.type == "File" and self.get(spec.name) in (None, ""):
                found.append(f"input {spec.name!r} needs a file")
        for out in self.interface.outputs:
            if not isinstance(graph.get(out.node_id), Mapping):
                found.append(f"output {out.name!r} points at node {out.node_id}, not in the graph")
        return found

    def validate(self) -> None:
        """Raise :class:`~comfy_sdk.integrations.InvalidInterface` listing every problem."""
        found = self.problems()
        if found:
            raise InvalidInterface("; ".join(found))

    # -- materialize ------------------------------------------------------

    def materialize(
        self,
        *,
        file_factory: FileFactory | None = None,
        rng: random.Random | None = None,
    ) -> Materialized:
        """A fresh :class:`Workflow` with every input value written in.

        Each call starts from a deep copy of the graph, so the bound workflow
        is never changed by it. Seeds that are unset, ``None`` or negative get
        a new random value below :data:`SEED_LIMIT` (from ``rng`` when given,
        for repeatable tests). A ``File`` input given as a path becomes
        ``file_factory(path)`` when a factory is passed (the session passes
        ``client.assets.from_file``, which uploads lazily at submit); without
        one the path is written as is.

        Calls :meth:`validate` first, so a broken interface fails here rather
        than as a server error.
        """
        self.validate()
        draw = rng or random.SystemRandom()
        graph = copy.deepcopy(self.workflow.json)
        used: dict[str, Any] = {}
        for spec in self.interface.inputs:
            value = self._resolved(spec, draw)
            if spec.type == "File":
                used[spec.name] = _describe_file(value)
                if file_factory is not None and isinstance(value, (str, PathLike)):
                    value = file_factory(value)
            else:
                used[spec.name] = value
            graph[spec.node_id].setdefault("inputs", {})[spec.input] = value
        return Materialized(workflow=Workflow(graph), inputs=used)

    def _resolved(self, spec: InterfaceInput, draw: random.Random) -> Any:
        if spec.name in self._values:
            value = self._values[spec.name]
        elif spec.type == "Seed":
            # An unset seed is random on every run, whatever the graph held:
            # a fixed seed has to be asked for.
            value = None
        else:
            value = self.workflow.json[spec.node_id].get("inputs", {}).get(spec.input)
            if value is None:
                value = spec.default
        if spec.type == "Seed" and (value is None or value < 0):
            value = draw.randrange(SEED_LIMIT)
        return value

    def __repr__(self) -> str:
        return (
            f"BoundWorkflow(nodes={len(self.workflow.json)}, "
            f"inputs={[i.name for i in self.interface.inputs]}, "
            f"origin={self.interface.origin!r})"
        )


def _describe_file(value: Any) -> Any:
    if isinstance(value, (str, PathLike)):
        return fspath(value)
    return repr(value)


def _resolve(
    graph: Mapping[str, Any],
    extra: Mapping[str, Any],
    display_names: Mapping[str, str] | None,
) -> WorkflowInterface:
    return WorkflowInterface.resolve(graph, extra, display_names=display_names)


__all__ = ["SEED_LIMIT", "BoundWorkflow", "Materialized"]
