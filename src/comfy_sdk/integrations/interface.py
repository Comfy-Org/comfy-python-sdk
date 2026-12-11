"""The workflow interface: named, typed inputs and outputs for an API graph.

An API-format graph addresses everything by node id and widget name
(``"10"`` / ``"text"``), and both change whenever someone edits the graph. A
:class:`WorkflowInterface` gives each input and output a stable name and a
type, so an integration builds its form from the interface and sets values by
name.

An interface comes from the first of these a workflow carries:

1. a ``comfy_interface`` manifest (version 1);
2. a ``comfy_unreal`` manifest, converted;
3. App Mode's ``linearData`` (the inputs and outputs picked in the editor);
4. detection from the graph itself.

:meth:`WorkflowInterface.resolve` applies that order. Everything here is pure:
no network, no file I/O.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from os import PathLike
from typing import Any

from .errors import InvalidInputValue, InvalidInterface, UnknownInput

#: The input types a manifest may name.
INPUT_TYPES = ("String", "Text", "Int", "Float", "Bool", "Seed", "File", "Enum", "Model")
#: The output kinds a manifest may name.
OUTPUT_KINDS = ("Image", "Audio", "Video", "Mesh", "Text", "File")
#: Where an interface came from, as reported by :attr:`WorkflowInterface.origin`.
ORIGINS = ("comfy_interface", "comfy_unreal", "linear_data", "detected")

MANIFEST_KEY = "comfy_interface"
UNREAL_MANIFEST_KEY = "comfy_unreal"
LINEAR_DATA_KEY = "linearData"


# --- model -----------------------------------------------------------------


@dataclass(frozen=True)
class InterfaceInput:
    """One named input: a widget on one node."""

    name: str
    node_id: str
    input: str
    type: str
    label: str | None = None
    tooltip: str | None = None
    #: The starting value. ``None`` when neither the manifest nor the graph
    #: gives one.
    default: Any = None
    options: tuple[str, ...] | None = None
    min: float | None = None
    max: float | None = None
    step: float | None = None
    prefer: tuple[str, ...] = ()
    family: str | None = None
    download: Mapping[str, Any] | None = field(default=None, compare=False)
    source: str = "user"
    hints: Mapping[str, Any] = field(default_factory=dict, compare=False)

    @property
    def display_label(self) -> str:
        """``label`` when set, else ``name``."""
        return self.label or self.name


@dataclass(frozen=True)
class InterfaceOutput:
    """One named output: a save or preview node."""

    name: str
    node_id: str
    kind: str
    role: str | None = None
    hints: Mapping[str, Any] = field(default_factory=dict, compare=False)


@dataclass(frozen=True)
class Preset:
    """A named set of input values."""

    name: str
    values: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class WorkflowInterface:
    """The named inputs, outputs and presets of one workflow."""

    inputs: tuple[InterfaceInput, ...] = ()
    outputs: tuple[InterfaceOutput, ...] = ()
    presets: tuple[Preset, ...] = ()
    display_name: str | None = None
    description: str | None = None
    category: str | None = None
    hints: Mapping[str, Any] = field(default_factory=dict, compare=False)
    #: Which source this interface was read from: one of :data:`ORIGINS`.
    origin: str = "detected"

    # -- lookup -----------------------------------------------------------

    def input(self, name: str) -> InterfaceInput:
        """The input called ``name``; raises :class:`UnknownInput` otherwise.

        An exact match wins. Failing that, a case-insensitive one is accepted,
        so ``"Prompt"`` finds ``prompt``.
        """
        found = _lookup(self.inputs, name)
        if found is None:
            raise UnknownInput(name, [i.name for i in self.inputs])
        return found

    def output(self, name: str) -> InterfaceOutput:
        """The output called ``name``; raises ``KeyError`` listing the valid names."""
        found = _lookup(self.outputs, name)
        if found is None:
            valid = ", ".join(o.name for o in self.outputs) or "(none)"
            raise KeyError(f"unknown output {name!r}; this workflow's outputs are: {valid}")
        return found

    def preset(self, name: str) -> Preset:
        """The preset called ``name``; raises ``KeyError`` listing the valid names."""
        for p in self.presets:
            if p.name == name:
                return p
        valid = ", ".join(p.name for p in self.presets) or "(none)"
        raise KeyError(f"unknown preset {name!r}; this workflow's presets are: {valid}")

    def outputs_of_kind(self, kind: str) -> tuple[InterfaceOutput, ...]:
        """Every output whose ``kind`` is ``kind`` (``"Image"``, ``"Audio"``, ...)."""
        return tuple(o for o in self.outputs if o.kind == kind)

    # -- values -----------------------------------------------------------

    def coerce(self, name: str, value: Any) -> Any:
        """Check ``value`` against input ``name`` and return it in its wire form.

        Raises :class:`UnknownInput` for a name the interface lacks and
        :class:`InvalidInputValue` for a value that does not fit. ``None`` is
        accepted only for a ``Seed`` (meaning a new random seed). A ``File``
        input accepts a path or an asset handle; the caller uploads it.
        """
        return _coerce(self.input(name), value)

    # -- export -----------------------------------------------------------

    def to_json_schema(self) -> dict[str, Any]:
        """A JSON Schema (draft 2020-12) object describing the inputs.

        Meant for agents and form builders. ``File`` inputs are described as a
        string path. ``Seed`` inputs accept any integer; a negative one means a
        new random seed.
        """
        properties: dict[str, Any] = {}
        for i in self.inputs:
            properties[i.name] = _input_schema(i)
        schema: dict[str, Any] = {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": properties,
            "additionalProperties": False,
        }
        if self.display_name:
            schema["title"] = self.display_name
        if self.description:
            schema["description"] = self.description
        return schema

    def to_manifest(self) -> dict[str, Any]:
        """This interface as a ``comfy_interface`` version 1 manifest.

        The inverse of :meth:`from_manifest`: parsing the result gives back an
        equal interface. A detected interface saved this way can be edited and
        shipped beside its graph. Only fields that are set are written, in the
        order the manifest documents them. ``origin`` is not part of a
        manifest and is left out.
        """
        manifest: dict[str, Any] = {"version": 1}
        for key in ("display_name", "description", "category"):
            if getattr(self, key) is not None:
                manifest[key] = getattr(self, key)
        manifest["inputs"] = [_input_manifest(i) for i in self.inputs]
        manifest["outputs"] = [_output_manifest(o) for o in self.outputs]
        if self.presets:
            manifest["presets"] = [{"name": p.name, "values": dict(p.values)} for p in self.presets]
        if self.hints:
            manifest["hints"] = dict(self.hints)
        return manifest

    # -- construction -----------------------------------------------------

    @classmethod
    def from_manifest(
        cls,
        manifest: Mapping[str, Any],
        graph: Mapping[str, Any] | None = None,
        *,
        display_names: Mapping[str, str] | None = None,
    ) -> WorkflowInterface:
        """Parse a ``comfy_interface`` manifest.

        With ``graph``, an input that has no ``default`` takes the widget's
        value from the graph, and an absent ``inputs`` or ``outputs`` list
        falls back to detection. Raises :class:`InvalidInterface` naming the
        bad field.
        """
        return _parse_manifest(manifest, graph, display_names, origin="comfy_interface")

    @classmethod
    def from_comfy_unreal(
        cls,
        manifest: Mapping[str, Any],
        graph: Mapping[str, Any] | None = None,
        *,
        display_names: Mapping[str, str] | None = None,
    ) -> WorkflowInterface:
        """Convert a ``comfy_unreal`` (version 1) manifest.

        Text defaults are parsed to their input's type, ``Texture`` outputs
        become ``Image``, ``Sound`` and ``Music`` become ``Audio``, a texture
        ``slot`` becomes a ``role``, and Unreal-only sources are prefixed
        ``unreal.``.
        """
        return _parse_manifest(
            _convert_unreal(manifest), graph, display_names, origin="comfy_unreal"
        )

    @classmethod
    def from_linear_data(
        cls,
        linear_data: Mapping[str, Any],
        graph: Mapping[str, Any],
        *,
        display_names: Mapping[str, str] | None = None,
    ) -> WorkflowInterface:
        """Build an interface from App Mode's ``linearData`` and the graph.

        A picked widget that detection also finds keeps the detected name and
        type. Any other becomes an input named ``<widget>_<node_id>``, typed
        from its value in the graph.
        """
        return _from_linear_data(linear_data, graph, display_names)

    @classmethod
    def detect(
        cls, graph: Mapping[str, Any], *, display_names: Mapping[str, str] | None = None
    ) -> WorkflowInterface:
        """Guess an interface from an API-format graph with no tags.

        ``display_names`` maps node classes to their default titles, as a node
        catalog (``/object_info``) gives them. With it, detection tells a
        custom node title from a default one exactly; without it, it guesses.
        """
        inputs, outputs = _detect(graph, display_names)
        return cls(inputs=inputs, outputs=outputs, origin="detected")

    @classmethod
    def resolve(
        cls,
        graph: Mapping[str, Any],
        extra: Mapping[str, Any] | None = None,
        *,
        display_names: Mapping[str, str] | None = None,
    ) -> WorkflowInterface:
        """The interface for ``graph``, from the first source ``extra`` carries.

        ``extra`` is a canvas save's ``extra`` object, or a wrapper file's
        top level: anything that may hold ``comfy_interface``,
        ``comfy_unreal`` or ``linearData``. Without any of them, the interface
        is detected from the graph. ``display_names`` (class name to default
        title, from a node catalog) makes every detection step exact.
        """
        extra = extra or {}
        names = display_names
        manifest = extra.get(MANIFEST_KEY)
        if manifest is not None:
            return cls.from_manifest(
                _require_mapping(manifest, MANIFEST_KEY), graph, display_names=names
            )
        unreal = extra.get(UNREAL_MANIFEST_KEY)
        if unreal is not None:
            return cls.from_comfy_unreal(
                _require_mapping(unreal, UNREAL_MANIFEST_KEY), graph, display_names=names
            )
        linear = extra.get(LINEAR_DATA_KEY)
        if linear is not None:
            return cls.from_linear_data(
                _require_mapping(linear, LINEAR_DATA_KEY), graph, display_names=names
            )
        return cls.detect(graph, display_names=names)


def _lookup(items: Iterable[Any], name: str) -> Any:
    items = tuple(items)
    for item in items:
        if item.name == name:
            return item
    folded = name.casefold()
    for item in items:
        if item.name.casefold() == folded:
            return item
    return None


# --- values ----------------------------------------------------------------


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _check_range(spec: InterfaceInput, value: float) -> None:
    if spec.min is not None and value < spec.min:
        raise InvalidInputValue(spec.name, f"{value!r} is below the minimum {spec.min!r}")
    if spec.max is not None and value > spec.max:
        raise InvalidInputValue(spec.name, f"{value!r} is above the maximum {spec.max!r}")


def _is_asset_handle(value: Any) -> bool:
    # Imported lazily: assets pulls in the transport, which this pure module
    # otherwise has no need for.
    from ..assets import Asset, AsyncAsset

    return isinstance(value, (Asset, AsyncAsset))


def _coerce(spec: InterfaceInput, value: Any) -> Any:
    t = spec.type
    if t in ("String", "Text", "Model"):
        if not isinstance(value, str):
            raise InvalidInputValue(spec.name, f"expected a string, got {type(value).__name__}")
        return value
    if t == "Enum":
        if not isinstance(value, str):
            raise InvalidInputValue(spec.name, f"expected a string, got {type(value).__name__}")
        if spec.options is not None and value not in spec.options:
            allowed = ", ".join(repr(o) for o in spec.options)
            raise InvalidInputValue(spec.name, f"{value!r} is not one of {allowed}")
        return value
    if t in ("Int", "Seed"):
        if t == "Seed" and value is None:
            return None
        if not _is_number(value) or (isinstance(value, float) and not value.is_integer()):
            raise InvalidInputValue(spec.name, f"expected a whole number, got {value!r}")
        as_int = int(value)
        if t == "Int":
            _check_range(spec, as_int)
        return as_int
    if t == "Float":
        if not _is_number(value):
            raise InvalidInputValue(spec.name, f"expected a number, got {value!r}")
        as_float = float(value)
        _check_range(spec, as_float)
        return as_float
    if t == "Bool":
        if not isinstance(value, bool):
            raise InvalidInputValue(spec.name, f"expected true or false, got {value!r}")
        return value
    if t == "File":
        if isinstance(value, (str, PathLike)) or _is_asset_handle(value):
            return value
        raise InvalidInputValue(
            spec.name, f"expected a file path or an asset, got {type(value).__name__}"
        )
    raise InvalidInputValue(spec.name, f"unsupported input type {t!r}")  # pragma: no cover


_SCHEMA_TYPES = {
    "String": "string",
    "Text": "string",
    "Model": "string",
    "File": "string",
    "Enum": "string",
    "Int": "integer",
    "Seed": "integer",
    "Float": "number",
    "Bool": "boolean",
}


def _input_schema(i: InterfaceInput) -> dict[str, Any]:
    prop: dict[str, Any] = {"type": _SCHEMA_TYPES[i.type], "title": i.display_label}
    description = i.tooltip
    if i.type == "Seed":
        description = (description + " " if description else "") + (
            "A negative value means a new random seed."
        )
    elif i.type == "File":
        description = (description + " " if description else "") + "Path to a local file."
    if description:
        prop["description"] = description
    if i.type == "Enum" and i.options is not None:
        prop["enum"] = list(i.options)
    if i.min is not None:
        prop["minimum"] = i.min
    if i.max is not None:
        prop["maximum"] = i.max
    if i.type == "Text":
        prop["x-multiline"] = True
    if i.default is not None and i.type != "File":
        prop["default"] = i.default
    return prop


# --- manifest parsing ------------------------------------------------------


def _require_mapping(value: Any, path: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise InvalidInterface(f"{path} must be an object", path=path)
    return value


def _opt_str(obj: Mapping[str, Any], key: str, path: str) -> str | None:
    value = obj.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise InvalidInterface(f"{path}.{key} must be a string", path=f"{path}.{key}")
    return value


def _req_str(obj: Mapping[str, Any], key: str, path: str) -> str:
    value = _opt_str(obj, key, path)
    if not value:
        raise InvalidInterface(f"{path}.{key} is required", path=f"{path}.{key}")
    return value


def _node_id(obj: Mapping[str, Any], path: str) -> str:
    value = obj.get("node_id")
    # Canvas saves store node ids as numbers; the API graph keys them as strings.
    if isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    if isinstance(value, str) and value:
        return value
    raise InvalidInterface(f"{path}.node_id is required", path=f"{path}.node_id")


def _opt_number(obj: Mapping[str, Any], key: str, path: str) -> float | None:
    value = obj.get(key)
    if value is None:
        return None
    if not _is_number(value):
        raise InvalidInterface(f"{path}.{key} must be a number", path=f"{path}.{key}")
    return float(value)


def _hints(obj: Mapping[str, Any], path: str) -> Mapping[str, Any]:
    value = obj.get("hints")
    if value is None:
        return {}
    return dict(_require_mapping(value, f"{path}.hints"))


def _list(obj: Mapping[str, Any], key: str, path: str) -> list[Any] | None:
    value = obj.get(key)
    if value is None:
        return None
    if not isinstance(value, list):
        raise InvalidInterface(f"{path}.{key} must be an array", path=f"{path}.{key}")
    return value


def _str_tuple(obj: Mapping[str, Any], key: str, path: str) -> tuple[str, ...] | None:
    values = _list(obj, key, path)
    if values is None:
        return None
    if not all(isinstance(v, str) for v in values):
        raise InvalidInterface(f"{path}.{key} must be an array of strings", path=f"{path}.{key}")
    return tuple(values)


def _graph_value(graph: Mapping[str, Any] | None, node_id: str, widget: str) -> Any:
    if graph is None:
        return None
    node = graph.get(node_id)
    if not isinstance(node, Mapping):
        return None
    inputs = node.get("inputs")
    if not isinstance(inputs, Mapping):
        return None
    value = inputs.get(widget)
    return None if _is_link(value) else value


def _parse_input(raw: Any, path: str, graph: Mapping[str, Any] | None) -> InterfaceInput:
    obj = _require_mapping(raw, path)
    type_ = _req_str(obj, "type", path)
    if type_ not in INPUT_TYPES:
        raise InvalidInterface(
            f"{path}.type {type_!r} is not one of {', '.join(INPUT_TYPES)}", path=f"{path}.type"
        )
    node_id = _node_id(obj, path)
    widget = _req_str(obj, "input", path)
    options = _str_tuple(obj, "options", path)
    if type_ == "Enum" and options is None:
        raise InvalidInterface(f"{path}.options is required for an Enum", path=f"{path}.options")
    download = obj.get("download")
    if download is not None:
        download = dict(_require_mapping(download, f"{path}.download"))
    default = obj.get("default")
    if default is None:
        default = _graph_value(graph, node_id, widget)
    spec = InterfaceInput(
        name=_req_str(obj, "name", path),
        node_id=node_id,
        input=widget,
        type=type_,
        label=_opt_str(obj, "label", path),
        tooltip=_opt_str(obj, "tooltip", path),
        default=default,
        options=options,
        min=_opt_number(obj, "min", path),
        max=_opt_number(obj, "max", path),
        step=_opt_number(obj, "step", path),
        prefer=_str_tuple(obj, "prefer", path) or (),
        family=_opt_str(obj, "family", path),
        download=download,
        source=_opt_str(obj, "source", path) or "user",
        hints=_hints(obj, path),
    )
    if spec.default is not None and spec.type != "File":
        try:
            _coerce(spec, spec.default)
        except InvalidInputValue as exc:
            raise InvalidInterface(
                f"{path}.default: {exc.reason}", path=f"{path}.default"
            ) from None
    return spec


def _input_manifest(spec: InterfaceInput) -> dict[str, Any]:
    """One input as manifest JSON: required fields, then each optional one that is set."""
    out: dict[str, Any] = {
        "name": spec.name,
        "node_id": spec.node_id,
        "input": spec.input,
        "type": spec.type,
    }
    optional = (
        ("label", spec.label),
        ("tooltip", spec.tooltip),
        ("default", spec.default),
        ("options", list(spec.options) if spec.options is not None else None),
        ("min", spec.min),
        ("max", spec.max),
        ("step", spec.step),
        ("prefer", list(spec.prefer) if spec.prefer else None),
        ("family", spec.family),
        ("download", dict(spec.download) if spec.download is not None else None),
        ("source", spec.source if spec.source != "user" else None),
        ("hints", dict(spec.hints) if spec.hints else None),
    )
    out.update((key, value) for key, value in optional if value is not None)
    return out


def _output_manifest(spec: InterfaceOutput) -> dict[str, Any]:
    out: dict[str, Any] = {"name": spec.name, "node_id": spec.node_id, "kind": spec.kind}
    if spec.role is not None:
        out["role"] = spec.role
    if spec.hints:
        out["hints"] = dict(spec.hints)
    return out


def _parse_output(raw: Any, path: str) -> InterfaceOutput:
    obj = _require_mapping(raw, path)
    kind = _req_str(obj, "kind", path)
    if kind not in OUTPUT_KINDS:
        raise InvalidInterface(
            f"{path}.kind {kind!r} is not one of {', '.join(OUTPUT_KINDS)}", path=f"{path}.kind"
        )
    return InterfaceOutput(
        name=_req_str(obj, "name", path),
        node_id=_node_id(obj, path),
        kind=kind,
        role=_opt_str(obj, "role", path),
        hints=_hints(obj, path),
    )


def _unique(items: Iterable[Any], what: str) -> None:
    seen: set[str] = set()
    for item in items:
        if item.name in seen:
            raise InvalidInterface(f"{what} name {item.name!r} appears twice", path=what)
        seen.add(item.name)


def _parse_presets(raw: list[Any] | None, inputs: tuple[InterfaceInput, ...]) -> tuple[Preset, ...]:
    if raw is None:
        return ()
    by_name = {i.name: i for i in inputs}
    presets: list[Preset] = []
    for n, item in enumerate(raw):
        path = f"presets[{n}]"
        obj = _require_mapping(item, path)
        values = dict(_require_mapping(obj.get("values") or {}, f"{path}.values"))
        for key, value in values.items():
            spec = by_name.get(key)
            if spec is None:
                raise InvalidInterface(
                    f"{path}.values names unknown input {key!r}", path=f"{path}.values.{key}"
                )
            try:
                values[key] = _coerce(spec, value)
            except InvalidInputValue as exc:
                raise InvalidInterface(
                    f"{path}.values.{key}: {exc.reason}", path=f"{path}.values.{key}"
                ) from None
        presets.append(Preset(name=_req_str(obj, "name", path), values=values))
    _unique(presets, "presets")
    return tuple(presets)


def _parse_manifest(
    manifest: Mapping[str, Any],
    graph: Mapping[str, Any] | None,
    display_names: Mapping[str, str] | None,
    *,
    origin: str,
) -> WorkflowInterface:
    version = manifest.get("version")
    if not isinstance(version, int) or isinstance(version, bool) or version < 1:
        raise InvalidInterface("version must be a positive integer", path="version")
    # A later version only adds fields, so a version-1 reader reads it as far
    # as it understands and ignores the rest.

    raw_inputs = _list(manifest, "inputs", "")
    raw_outputs = _list(manifest, "outputs", "")
    detected: tuple[tuple[InterfaceInput, ...], tuple[InterfaceOutput, ...]] | None = None
    if graph is not None and (raw_inputs is None or raw_outputs is None):
        detected = _detect(graph, display_names)

    if raw_inputs is not None:
        inputs = tuple(
            _parse_input(item, f"inputs[{n}]", graph) for n, item in enumerate(raw_inputs)
        )
    else:
        inputs = detected[0] if detected else ()
    if raw_outputs is not None:
        outputs = tuple(_parse_output(item, f"outputs[{n}]") for n, item in enumerate(raw_outputs))
    else:
        outputs = detected[1] if detected else ()
    _unique(inputs, "inputs")
    _unique(outputs, "outputs")

    return WorkflowInterface(
        inputs=inputs,
        outputs=outputs,
        presets=_parse_presets(_list(manifest, "presets", ""), inputs),
        display_name=_opt_str(manifest, "display_name", ""),
        description=_opt_str(manifest, "description", ""),
        category=_opt_str(manifest, "category", ""),
        hints=_hints(manifest, ""),
        origin=origin,
    )


# --- comfy_unreal conversion -----------------------------------------------

_UNREAL_KINDS = {"Texture": "Image", "Sound": "Audio", "Music": "Audio"}
_UNREAL_ROLES = {
    "BaseColor": "base_color",
    "AO": "ambient_occlusion",
    "ORM": "orm",
}
_UNREAL_SOURCES = {"Prompt": "user", "Constant": "constant"}


def _parse_text_default(type_: str, text: Any) -> Any:
    """``comfy_unreal`` stores every default as text; read it as its type."""
    if not isinstance(text, str):
        return text
    stripped = text.strip()
    try:
        if type_ in ("Int", "Seed"):
            return int(stripped) if stripped else None
        if type_ == "Float":
            return float(stripped) if stripped else None
    except ValueError:
        return None
    if type_ == "Bool":
        return stripped.lower() in ("true", "1", "yes", "on")
    return text


def _convert_unreal(manifest: Mapping[str, Any]) -> dict[str, Any]:
    out = dict(manifest)
    inputs = manifest.get("inputs")
    if isinstance(inputs, list):
        converted_inputs = []
        for raw in inputs:
            if not isinstance(raw, Mapping):
                converted_inputs.append(raw)
                continue
            item = dict(raw)
            type_ = item.get("type")
            if "default" in item and isinstance(type_, str):
                item["default"] = _parse_text_default(type_, item["default"])
            source = item.get("source")
            if isinstance(source, str) and source:
                item["source"] = _UNREAL_SOURCES.get(source, "unreal." + _snake(source))
            converted_inputs.append(item)
        out["inputs"] = converted_inputs
    outputs = manifest.get("outputs")
    if isinstance(outputs, list):
        converted_outputs = []
        for raw in outputs:
            if not isinstance(raw, Mapping):
                converted_outputs.append(raw)
                continue
            item = dict(raw)
            kind = item.get("kind")
            if isinstance(kind, str):
                item["kind"] = _UNREAL_KINDS.get(kind, kind)
            slot = item.pop("slot", None)
            if isinstance(slot, str) and slot and "role" not in item:
                item["role"] = _UNREAL_ROLES.get(slot, _snake(slot))
            item.pop("import", None)
            converted_outputs.append(item)
        out["outputs"] = converted_outputs
    # comfy_unreal keeps preset values as text too.
    presets = manifest.get("presets")
    if isinstance(presets, list) and isinstance(inputs, list):
        types = {i.get("name"): i.get("type") for i in inputs if isinstance(i, Mapping)}
        converted_presets = []
        for raw in presets:
            if not isinstance(raw, Mapping) or not isinstance(raw.get("values"), Mapping):
                converted_presets.append(raw)
                continue
            item = dict(raw)
            item["values"] = {
                k: _parse_text_default(t, v) if isinstance(t := types.get(k), str) else v
                for k, v in raw["values"].items()
            }
            converted_presets.append(item)
        out["presets"] = converted_presets
    return out


# --- detection -------------------------------------------------------------

_TEXT_WIDGETS = ("text", "prompt", "negative_prompt", "tags", "lyrics")
_SEED_WIDGETS = ("seed", "noise_seed")
_INT_WIDGETS = ("steps", "width", "height", "batch_size", "length")
_FLOAT_WIDGETS = ("cfg", "denoise", "seconds", "duration")
_MODEL_WIDGETS = ("ckpt_name", "unet_name", "lora_name", "vae_name")
#: Loader class -> the widget holding its file.
_FILE_LOADERS = {
    "LoadImage": "image",
    "LoadImageMask": "image",
    "LoadImageOutput": "image",
    "LoadAudio": "audio",
    "LoadVideo": "file",
    "Load3D": "model_file",
    "Load3DModel": "model_file",
}
_PREVIEW_CLASSES = ("PreviewImage", "PreviewAudio", "Preview3D", "PreviewVideo")
_DEFAULT_OUTPUT_NAMES = {
    "Image": "image",
    "Audio": "audio",
    "Video": "video",
    "Mesh": "mesh",
    "Text": "text",
    "File": "file",
}


def _is_link(value: Any) -> bool:
    return (
        isinstance(value, list)
        and len(value) == 2
        and isinstance(value[0], str)
        and _is_number(value[1])
    )


def _snake(text: str) -> str:
    """``"Base Color"`` / ``"BaseColor"`` -> ``"base_color"``; never empty.

    CamelCase is split only in text with no spaces: a title such as
    ``"Turbo LoRA"`` already separates its words, and splitting ``LoRA`` would
    give ``lo_ra``.
    """
    spaced = text
    if not re.search(r"\s", text):
        spaced = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", spaced)
        spaced = re.sub(r"(?<=[A-Z])(?=[A-Z][a-z])", "_", spaced)
    snake = re.sub(r"[^0-9a-zA-Z]+", "_", spaced).strip("_").lower()
    return snake or "input"


def _node_sort_key(node_id: str) -> tuple[int, ...]:
    """Numeric ids in numeric order; subgraph ids (``"12:5"``) by each part."""
    parts = node_id.split(":")
    if all(p.isdigit() for p in parts):
        return (0, *(int(p) for p in parts))
    return (1,)


#: Node classes whose default title the word rule in :func:`_custom_title`
#: would read as custom. A snapshot of ComfyUI 0.47.5's ``/object_info``; a
#: node catalog passed as ``display_names`` replaces it.
_DEFAULT_TITLES = {
    "APG": "Adaptive Projected Guidance",
    "BuildPoseFile": "Create 3D Animation File",
    "ByteDance2ReferenceNodeV2": "ByteDance Seedance 2.5 Reference to Video",
    "ColorToRGBInt": "Color Picker",
    "ComfyAndNode": "And",
    "ComfyNotNode": "Not",
    "ComfyOrNode": "Or",
    "ComfySwitchNode": "If/Else Switch",
    "ConditioningSetProperties": "Cond Set Props",
    "ConditioningSetPropertiesAndCombine": "Cond Set Props Combine",
    "ControlNetApplySD3": "Apply Controlnet with VAE",
    "DA3Inference": "Run Depth Anything 3",
    "File3DToSplat": "Get Splat",
    "Flux2ImageNode": "Flux.2 Image",
    "Flux31ImageNode": "FLUX 3.1 Image",
    "Flux3ImageNode": "FLUX 3 Image",
    "FluxKontextMultiReferenceLatentMethod": "Edit Model Reference Method",
    "FluxVTONode": "Flux Virtual Try-On",
    "GeminiImage2Node": "Nano Banana Pro (Google Gemini Image)",
    "GeminiNanoBanana2": "Nano Banana 2",
    "GeminiNanoBanana2V2": "Nano Banana 2.1",
    "GeminiNodeV2": "Google Gemini",
    "GeminiNodeV3": "Google Gemini",
    "Kling4ImageNode": "Kling 4.0 Image",
    "Krea2ImageNode": "Krea 2 Image",
    "Krea3ImageNode": "Krea 3 Image",
    "LoadDA3Model": "Load Depth Anything 3",
    "Mahiro": "Positive-Biased Guidance",
    "OpenAIGPTImage1": "OpenAI GPT Image 2",
    "OpenAIGPTImageNodeV2": "OpenAI GPT Image",
    "OpenAIGPTImageNodeV3": "OpenAI GPT Image 2.6",
    "PrimitiveString": "Text",
    "PrimitiveStringMultiline": "Text (Multiline)",
    "RTDETR_detect": "Run Real-Time Detection (RT-DETR)",
    "Rodin3D_Gen2": "Rodin 3D Generate - Gen-2 Generate",
    "TCFG": "Tangential Damping CFG",
    "TencentHunyuan3D36ImageToModelNode": "Hy3D 3.6: Image(s) to Model",
    "TencentHunyuan3D36TextToModelNode": "Hy3D 3.6: Text to Model",
    "TencentModelTo3DUVNode": "Hy3D: Model to UV",
    "TripoConversionNode": "Tripo: Convert model",
}


def _custom_title(
    node: Mapping[str, Any], display_names: Mapping[str, str] | None = None
) -> str | None:
    """The node's title, when someone changed it from the class's own name.

    API exports always carry a ``_meta.title``; untouched, it is the class's
    display name. With ``display_names`` (class name to display name, as a
    node catalog gives it) the comparison is exact. Without it, a title
    counts as custom when it holds fewer than half of the class name's words
    and is not one of the known defaults in :data:`_DEFAULT_TITLES`.
    """
    meta = node.get("_meta")
    title = meta.get("title") if isinstance(meta, Mapping) else None
    class_type = node.get("class_type")
    if not isinstance(title, str) or not title.strip() or not isinstance(class_type, str):
        return None
    if display_names is not None and class_type in display_names:
        return None if title == display_names[class_type] else title
    if title == _DEFAULT_TITLES.get(class_type) or title == class_type:
        return None
    squashed_title = re.sub(r"[^0-9a-z]", "", title.lower())
    squashed_class = re.sub(r"[^0-9a-z]", "", class_type.lower())
    if squashed_class in squashed_title:
        return None
    class_words = _title_words(class_type, camel=True)
    title_words = _title_words(title, camel=False) | _title_words(title, camel=True)
    # A default title spells out most of the class name ("Load Checkpoint"
    # for CheckpointLoaderSimple); a custom one rarely shares half of it.
    if 2 * len(class_words & title_words) >= len(class_words):
        return None
    return title


def _raw_title(node: Mapping[str, Any]) -> str:
    meta = node.get("_meta")
    title = meta.get("title") if isinstance(meta, Mapping) else None
    return title if isinstance(title, str) else ""


def _stem(word: str) -> str:
    for suffix in ("ers", "er", "ing", "s"):
        if len(word) > 4 and word.endswith(suffix):
            return word[: -len(suffix)]
    return word


def _title_words(text: str, *, camel: bool) -> set[str]:
    """Lowercased, stemmed words; ``camel`` also splits ``CamelCase``."""
    if camel:
        text = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", text)
        text = re.sub(r"(?<=[A-Z])(?=[A-Z][a-z])", "_", text)
    return {_stem(w) for w in re.split(r"[^0-9a-z]+", text.lower()) if w}


def _output_kind(class_type: str) -> str:
    if "Audio" in class_type:
        return "Audio"
    if any(m in class_type for m in ("GLB", "3D", "Mesh")):
        return "Mesh"
    if any(m in class_type for m in ("Video", "Animated", "WEBM")):
        return "Video"
    if any(m in class_type for m in ("Text", "String")):
        return "Text"
    return "Image"


def _is_output_node(class_type: str) -> bool:
    return class_type.startswith("Save") or class_type in _PREVIEW_CLASSES


class _Namer:
    """Hands out names, adding ``_2``, ``_3`` ... to repeats."""

    def __init__(self) -> None:
        self._used: set[str] = set()

    def take(self, base: str) -> str:
        name, n = base, 1
        while name in self._used:
            n += 1
            name = f"{base}_{n}"
        self._used.add(name)
        return name


def _value_type(value: Any) -> str | None:
    if isinstance(value, bool):
        return "Bool"
    if isinstance(value, int):
        return "Int"
    if isinstance(value, float):
        return "Float"
    if isinstance(value, str):
        return "String"
    return None


def _detect_widget(
    node_id: str,
    widget: str,
    value: Any,
    title: str | None,
    raw_title: str,
    namer: _Namer,
) -> InterfaceInput | None:
    """The input detection makes of one widget, or ``None`` if it skips it.

    ``title`` is the node's custom title (or ``None``); ``raw_title`` is its
    title as exported, custom or not, which still says "Negative Prompt" on an
    untouched negative encoder.
    """
    if _is_link(value):
        return None
    label = f"{title} · {widget}" if title else None
    if widget in _TEXT_WIDGETS:
        if not isinstance(value, str):
            return None
        if widget in ("tags", "lyrics"):
            base = f"{_snake(title)}_{widget}" if title else widget
        elif "negative" in widget or "negative" in raw_title.lower():
            base = "negative_prompt"
        elif title:
            base = _snake(title)
        else:
            base = "prompt"
        return InterfaceInput(
            name=namer.take(base), node_id=node_id, input=widget, type="Text",
            label=label, default=value,
        )  # fmt: skip
    if widget in _SEED_WIDGETS:
        if not _is_number(value):
            return None
        return InterfaceInput(
            name=namer.take("seed"), node_id=node_id, input=widget, type="Seed",
            label=label, default=int(value),
        )  # fmt: skip
    for widgets, type_, check in (
        (_INT_WIDGETS, "Int", _is_number),
        (_FLOAT_WIDGETS, "Float", _is_number),
        (_MODEL_WIDGETS, "Model", lambda v: isinstance(v, str)),
    ):
        if widget in widgets:
            if not check(value):
                return None
            base = f"{_snake(title)}_{widget}" if title else widget
            default = value
            if type_ == "Int":
                default = int(value)
            elif type_ == "Float":
                default = float(value)
            return InterfaceInput(
                name=namer.take(base), node_id=node_id, input=widget, type=type_,
                label=label, default=default,
            )  # fmt: skip
    return None


def _iter_nodes(graph: Mapping[str, Any]) -> list[tuple[str, Mapping[str, Any]]]:
    nodes = [(str(k), v) for k, v in graph.items() if isinstance(v, Mapping)]
    nodes.sort(key=lambda kv: (_node_sort_key(kv[0]), kv[0]))
    return nodes


def _detect(
    graph: Mapping[str, Any], display_names: Mapping[str, str] | None = None
) -> tuple[tuple[InterfaceInput, ...], tuple[InterfaceOutput, ...]]:
    input_names, output_names = _Namer(), _Namer()
    inputs: list[InterfaceInput] = []
    outputs: list[InterfaceOutput] = []
    for node_id, node in _iter_nodes(graph):
        class_type = node.get("class_type")
        if not isinstance(class_type, str):
            continue
        title = _custom_title(node, display_names)
        widgets = node.get("inputs")
        widgets = widgets if isinstance(widgets, Mapping) else {}

        if _is_output_node(class_type):
            kind = _output_kind(class_type)
            base = _snake(title) if title else _DEFAULT_OUTPUT_NAMES[kind]
            outputs.append(
                InterfaceOutput(name=output_names.take(base), node_id=node_id, kind=kind)
            )
            continue

        loader_widget = _FILE_LOADERS.get(class_type)
        if loader_widget is not None:
            value = widgets.get(loader_widget)
            if not _is_link(value):
                inputs.append(
                    InterfaceInput(
                        name=input_names.take(_snake(title) if title else loader_widget),
                        node_id=node_id,
                        input=loader_widget,
                        type="File",
                        label=f"{title} · {loader_widget}" if title else None,
                        default=value if isinstance(value, str) else None,
                    )
                )
            continue

        for widget, value in widgets.items():
            found = _detect_widget(
                node_id, str(widget), value, title, _raw_title(node), input_names
            )
            if found is not None:
                inputs.append(found)
    return tuple(inputs), tuple(outputs)


# --- App Mode linearData ---------------------------------------------------


def _linear_pair(raw: Any) -> tuple[str, str] | None:
    """``(node_id, widget)`` from either App Mode input shape, else ``None``."""
    if isinstance(raw, list) and len(raw) >= 2:
        node, widget = raw[0], raw[1]
    elif isinstance(raw, Mapping):
        node = next((raw[k] for k in ("nodeId", "node_id", "node") if k in raw), None)
        widget = next((raw[k] for k in ("widgetName", "name", "input") if k in raw), None)
    else:
        return None
    if isinstance(node, bool) or not isinstance(node, (int, str)) or not isinstance(widget, str):
        return None
    return str(node), widget


def _from_linear_data(
    linear_data: Mapping[str, Any],
    graph: Mapping[str, Any],
    display_names: Mapping[str, str] | None = None,
) -> WorkflowInterface:
    detected_inputs, detected_outputs = _detect(graph, display_names)
    by_widget = {(i.node_id, i.input): i for i in detected_inputs}
    by_node = {o.node_id: o for o in detected_outputs}

    inputs: tuple[InterfaceInput, ...] = detected_inputs
    raw_inputs = linear_data.get("inputs")
    if isinstance(raw_inputs, list):
        namer = _Namer()
        picked: list[InterfaceInput] = []
        for raw in raw_inputs:
            pair = _linear_pair(raw)
            if pair is None:
                continue
            known = by_widget.get(pair)
            if known is not None:
                picked.append(_rename(known, namer.take(known.name)))
                continue
            node_id, widget = pair
            value = _graph_value(graph, node_id, widget)
            picked.append(
                InterfaceInput(
                    name=namer.take(f"{_snake(widget)}_{_snake(node_id)}"),
                    node_id=node_id,
                    input=widget,
                    type=_value_type(value) or "String",
                    default=value,
                )
            )
        inputs = tuple(picked)

    outputs: tuple[InterfaceOutput, ...] = detected_outputs
    raw_outputs = linear_data.get("outputs")
    if isinstance(raw_outputs, list):
        namer = _Namer()
        chosen: list[InterfaceOutput] = []
        for raw in raw_outputs:
            if isinstance(raw, bool) or not isinstance(raw, (int, str)):
                continue
            node_id = str(raw)
            known_output = by_node.get(node_id)
            if known_output is not None:
                chosen.append(
                    InterfaceOutput(
                        name=namer.take(known_output.name),
                        node_id=node_id,
                        kind=known_output.kind,
                    )
                )
                continue
            node = graph.get(node_id)
            class_type = node.get("class_type") if isinstance(node, Mapping) else None
            kind = _output_kind(class_type) if isinstance(class_type, str) else "File"
            chosen.append(
                InterfaceOutput(
                    name=namer.take(_DEFAULT_OUTPUT_NAMES[kind]), node_id=node_id, kind=kind
                )
            )
        outputs = tuple(chosen)

    return WorkflowInterface(inputs=inputs, outputs=outputs, origin="linear_data")


def _rename(spec: InterfaceInput, name: str) -> InterfaceInput:
    return spec if spec.name == name else replace(spec, name=name)


__all__ = [
    "INPUT_TYPES",
    "OUTPUT_KINDS",
    "InterfaceInput",
    "InterfaceOutput",
    "Preset",
    "WorkflowInterface",
]
