"""A workflow bound to its interface: load it, set inputs by name, materialize.

:class:`BoundWorkflow` wraps the core :class:`~comfy_sdk.workflows.Workflow`
rather than extending it. It keeps the values set by name apart from the
graph, so the same bound workflow can be materialized many times: each time
gives a fresh graph with the values written in and new random seeds where a
seed is unset or negative.

Loading accepts the shapes an integration meets in practice:

* a wrapper file, ``{"comfy_interface": {...}, "prompt": {...}}``;
* a bare API-format graph, whose interface is detected;
* a canvas save beside its API export (:meth:`BoundWorkflow.from_canvas_and_api`),
  since an API export carries no ``extra`` and so no manifest.

Nothing here does network I/O.
"""

from __future__ import annotations

import json
import random
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from os import PathLike, fspath
from typing import Any

from ..workflows import Workflow
from .errors import InvalidInterface
from .interface import LINEAR_DATA_KEY, MANIFEST_KEY, InterfaceInput, WorkflowInterface

#: Seeds are drawn below 2**53 so they survive a round trip through any JSON
#: parser, including JavaScript's, without losing precision.
SEED_LIMIT = 2**53

FileFactory = Callable[[Any], Any]


def _is_canvas(data: Mapping[str, Any]) -> bool:
    return isinstance(data.get("nodes"), list) and "links" in data


def _copy_graph(value: Any) -> Any:
    """A copy of a graph's dicts and lists; anything else is kept as is.

    Not ``copy.deepcopy``: a graph may hold asset handles, which carry a
    client and a lock and must stay the same objects (they upload once).
    """
    if isinstance(value, Mapping):
        return {k: _copy_graph(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_copy_graph(v) for v in value]
    return value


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
        #: ``(node_id, widget)`` pairs changed with :meth:`set_input`. An edit
        #: to the graph itself wins over an interface default.
        self._graph_edits: set[tuple[str, str]] = set()

    # -- construction -----------------------------------------------------

    @classmethod
    def from_json(
        cls, data: Mapping[str, Any], *, display_names: Mapping[str, str] | None = None
    ) -> BoundWorkflow:
        """Bind a wrapper object or a bare API-format graph.

        A wrapper holds the graph under ``prompt`` and its manifest under
        ``comfy_interface``. A bare graph gets a detected interface;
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
            # resolve() gives comfy_interface precedence over linearData.
            extra = {k: data[k] for k in (MANIFEST_KEY, LINEAR_DATA_KEY) if k in data}
            graph = _copy_graph(graph)
        else:
            graph, extra = _copy_graph(data), {}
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
        ``comfy_interface`` manifest or App Mode's ``linearData`` lives; the
        API export (from **Export (API)**) carries the graph to submit. Node
        ids match between the two. Each argument is a path or an
        already-parsed object.
        """
        canvas_data = canvas if isinstance(canvas, Mapping) else _read_json(canvas)
        api_data = api if isinstance(api, Mapping) else _read_json(api)
        if not isinstance(canvas_data, Mapping) or not _is_canvas(canvas_data):
            raise InvalidInterface("the canvas file is not a canvas save (nodes and links)")
        if not isinstance(api_data, Mapping) or _is_canvas(api_data):
            raise InvalidInterface("the API file is not an API-format graph")
        raw_extra = canvas_data.get("extra")
        extra = dict(raw_extra) if isinstance(raw_extra, Mapping) else {}
        graph = _copy_graph(api_data)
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
        """The value input ``name`` will run with.

        In order: the value set by name; a value written with
        :meth:`set_input`; the interface's default (a manifest's ``default``
        wins over the value saved in the graph); the graph's value. An unset
        ``Seed`` reports its default here but is drawn at random on each
        :meth:`materialize`.
        """
        return self._effective(self.interface.input(name))

    def _effective(self, spec: InterfaceInput) -> Any:
        if spec.name in self._values:
            return self._values[spec.name]
        in_graph = self._graph_value(spec)
        if (spec.node_id, spec.input) in self._graph_edits:
            return in_graph
        return spec.default if spec.default is not None else in_graph

    def _graph_value(self, spec: InterfaceInput) -> Any:
        node = self.workflow.json.get(spec.node_id)
        inputs = node.get("inputs") if isinstance(node, Mapping) else None
        return inputs.get(spec.input) if isinstance(inputs, Mapping) else None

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

        For graph edits the interface does not cover. An edit to a widget an
        input points at wins over that input's default; a value set by name
        for the same widget still wins over the edit.
        """
        self.workflow.set_input(node_id, field, value)
        self._graph_edits.add((str(node_id), field))

    # -- checks -----------------------------------------------------------

    def problems(self) -> list[str]:
        """What stops this workflow from running as its interface describes.

        Each entry is one sentence: an interface entry that points at a node
        or widget the graph lacks, two inputs that point at the same widget,
        or a ``File`` input with no value.
        """
        found: list[str] = []
        graph = self.workflow.json
        targets: dict[tuple[str, str], str] = {}
        for spec in self.interface.inputs:
            first = targets.setdefault((spec.node_id, spec.input), spec.name)
            if first != spec.name:
                # Both would write the same widget, and only the last write would run.
                found.append(
                    f"inputs {first!r} and {spec.name!r} both point at widget "
                    f"{spec.input!r} of node {spec.node_id}"
                )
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
        graph = _copy_graph(self.workflow.json)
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
        if (
            spec.type == "Seed"
            and spec.name not in self._values
            and (spec.node_id, spec.input) not in self._graph_edits
        ):
            # An unset seed is random on every run, whatever the graph held:
            # a fixed seed has to be asked for.
            value = None
        else:
            value = self._effective(spec)
        if spec.type == "Seed" and (
            value is None
            or (isinstance(value, (int, float)) and not isinstance(value, bool) and value < 0)
        ):
            # A link (another node's output) is left as it is.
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
