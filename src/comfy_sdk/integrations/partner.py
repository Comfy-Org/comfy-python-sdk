"""Router model interfaces pulled from their Partner Nodes.

A Partner Node is ComfyUI's hand-curated front end for a partner model, and
many call the very Router route the SDK calls (``router_op("wan/happywan")``).
Its definition, in the node catalog (``/object_info``), already holds what a
raw model schema lacks: the fields that are really required, sensible
defaults, choices with labels, per-model branches and named outputs.

Experimental. :meth:`Session.bind_model` reads a model's published schema by
default; ``source="partner_node"`` (or ``"auto"``, Partner Node first) pulls
the interface from the model's Partner Node in Cloud's node catalog instead,
readable with the same Comfy API key.

The catalog does not yet say which Router model a node calls, nor how each
node input becomes a field of the native request. Until Partner Nodes publish
that, a :class:`PartnerBinding` per model says it here, read off the node's
source. Only bindings ship in the SDK; the interface itself is always read
live, so a node's new option or default reaches hosts without an SDK release.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from .interface import InterfaceInput, InterfaceOutput, WorkflowInterface

_MEDIA_KINDS = {"IMAGE": "Image", "VIDEO": "Video", "AUDIO": "Audio", "MESH": "Mesh"}


@dataclass(frozen=True)
class Send:
    """One node input sent as one field of the native request.

    ``path`` is dotted; a number segment indexes a list (``contents.0.parts``).
    ``transform`` maps the input's value to the wire value; returning
    :data:`OMIT` leaves the field out.
    """

    input: str
    path: str
    transform: Callable[[Any, Mapping[str, Any]], Any] | None = None


#: Returned by a :class:`Send` transform to leave the field out of the request.
OMIT = object()


@dataclass(frozen=True)
class PartnerBinding:
    """How one Router model is driven by one Partner Node."""

    #: The Router model id, ``wan/happywan``.
    model: str
    #: The node class in the catalog, ``HappyWanReferenceToVideoApi``.
    node: str
    #: Dynamic-combo choices fixed by this model: ``{"model": "happywan"}``.
    #: Their branch's inputs are shown; the combo itself is not.
    fixed: Mapping[str, str] = field(default_factory=dict)
    #: Node inputs the request sends, in order.
    sends: tuple[Send, ...] = ()
    #: Fields every request carries, whatever the inputs (dotted path to value).
    constants: Mapping[str, Any] = field(default_factory=dict)
    #: Node inputs the SDK doesn't send (re-run triggers like ``seed``).
    hidden: tuple[str, ...] = ("seed",)
    #: Output name to a dotted path in the response, for URL results.
    output_paths: Mapping[str, str] = field(default_factory=dict)
    #: Or a result family the model module reads (``"gemini"``).
    output_family: str | None = None
    #: Where in the node's source this binding was read from, for upkeep.
    source: str = ""


# --- the two pilot bindings -----------------------------------------------------------


def _duration(value: Any, _: Mapping[str, Any]) -> Any:
    return -1 if value == "auto" else int(value)


def _image_size(value: Any, values: Mapping[str, Any]) -> Any:
    if value == "custom":
        return f"{values.get('width', 1536)}x{values.get('height', 1024)}"
    return value


def _omit_auto(value: Any, _: Mapping[str, Any]) -> Any:
    return OMIT if value in (None, "", "auto") else value


def _upper(value: Any, _: Mapping[str, Any]) -> Any:
    return str(value).upper()


def _modalities(value: Any, _: Mapping[str, Any]) -> Any:
    return ["IMAGE"] if value == "IMAGE" else ["TEXT", "IMAGE"]


def _system(value: Any, _: Mapping[str, Any]) -> Any:
    return {"parts": [{"text": value}]} if value else OMIT


BINDINGS: dict[str, PartnerBinding] = {
    b.model: b
    for b in (
        PartnerBinding(
            model="wan/happywan",
            node="HappyWanReferenceToVideoApi",
            fixed={"model": "happywan"},
            sends=(
                Send("prompt", "input.prompt"),
                Send("resolution", "parameters.resolution"),
                Send("ratio", "parameters.ratio"),
                Send("duration", "parameters.duration", _duration),
                Send("audio", "parameters.audio"),
                Send("watermark", "parameters.watermark"),
            ),
            # Text only: no reference media, so the model picks the task.
            constants={"parameters.reference_task_type": "auto"},
            output_paths={"video": "output.video_url", "last_frame": "output.last_frame_url"},
            source="comfy_api_nodes/nodes_wan.py: _happywan_generate",
        ),
        PartnerBinding(
            model="vertexai/gemini-nano-banana-pro-3",
            node="GeminiNanoBanana3",
            sends=(
                Send("prompt", "contents.0.parts.0.text"),
                Send("resolution", "generationConfig.imageConfig.imageSize", _image_size),
                Send("aspect_ratio", "generationConfig.imageConfig.aspectRatio", _omit_auto),
                Send("background", "generationConfig.imageConfig.background", _upper),
                Send("thinking_level", "generationConfig.thinkingConfig.thinkingLevel"),
                Send("response_modalities", "generationConfig.responseModalities", _modalities),
                Send("system_prompt", "systemInstruction", _system),
            ),
            constants={"contents.0.role": "user"},
            output_family="gemini",
            source="comfy_api_nodes/nodes_gemini.py: GeminiNanoBanana3.execute",
        ),
    )
}


# --- node definition to interface ------------------------------------------------------


def _spec(raw: Any) -> tuple[Any, Mapping[str, Any]]:
    if not isinstance(raw, Sequence) or not raw:
        return None, {}
    opts = raw[1] if len(raw) > 1 and isinstance(raw[1], Mapping) else {}
    return raw[0], opts


def _ordered(node_inputs: Mapping[str, Any], order: Any) -> list[tuple[str, str, Any]]:
    """(group, name, raw spec) in the node's own input order."""
    out = []
    for group in ("required", "optional"):
        specs = node_inputs.get(group) or {}
        names = list((order or {}).get(group) or specs)
        names += [n for n in specs if n not in names]
        out += [(group, n, specs[n]) for n in names if n in specs]
    return out


def _input(name: str, kind: Any, opts: Mapping[str, Any], required: bool) -> InterfaceInput | None:
    options = opts.get("options")
    hints: dict[str, Any] = {"required": True} if required else {}
    if opts.get("advanced"):
        hints["advanced"] = True
    if isinstance(kind, list) or (kind == "COMBO" and isinstance(options, list)):
        choices: list[Any] = kind if isinstance(kind, list) else list(options or ())
        type_, choice = "Enum", tuple(str(c) for c in choices)
    elif kind == "STRING":
        type_, choice = ("Text" if opts.get("multiline") or name == "prompt" else "String"), None
    elif kind == "INT":
        type_, choice = ("Seed" if name == "seed" else "Int"), None
    elif kind == "FLOAT":
        type_, choice = "Float", None
    elif kind == "BOOLEAN":
        type_, choice = "Bool", None
    elif kind in _MEDIA_KINDS:
        type_, choice = "File", None
        hints["media"] = _MEDIA_KINDS[kind]
    else:
        return None
    default = opts.get("default")
    if type_ == "Enum" and default is None and choice:
        default = choice[0]  # ComfyUI shows the first choice when none is set
    return InterfaceInput(
        name=name,
        node_id="",
        input=name,
        type=type_,
        tooltip=opts.get("tooltip") if isinstance(opts.get("tooltip"), str) else None,
        default=default,
        options=choice,
        min=opts.get("min") if isinstance(opts.get("min"), (int, float)) else None,
        max=opts.get("max") if isinstance(opts.get("max"), (int, float)) else None,
        step=opts.get("step") if isinstance(opts.get("step"), (int, float)) else None,
        hints=hints,
    )


def _walk(
    node_inputs: Mapping[str, Any],
    order: Any,
    fixed: Mapping[str, str],
    found: list[InterfaceInput],
    skipped: list[str],
    visible_when: Mapping[str, Sequence[str]] | None = None,
) -> None:
    for group, name, raw in _ordered(node_inputs, order):
        kind, opts = _spec(raw)
        required = group == "required"
        if kind == "COMFY_DYNAMICCOMBO_V3":
            branches = [o for o in opts.get("options") or () if isinstance(o, Mapping)]
            if name in fixed:  # this model fixes the choice: inline its branch only
                for branch in branches:
                    if branch.get("key") == fixed[name]:
                        _walk(branch.get("inputs") or {}, None, fixed, found, skipped)
                continue
            keys = tuple(str(b.get("key")) for b in branches)
            found.append(
                InterfaceInput(
                    name=name,
                    node_id="",
                    input=name,
                    type="Enum",
                    tooltip=opts.get("tooltip") if isinstance(opts.get("tooltip"), str) else None,
                    default=opts.get("default") or (keys[0] if keys else None),
                    options=keys,
                    hints={"required": True} if required else {},
                )
            )
            # Each branch's inputs are shown only while that choice is picked.
            seen = {i.name for i in found}
            for branch in branches:
                for _, sub, sub_raw in _ordered(branch.get("inputs") or {}, None):
                    if sub in seen:
                        continue
                    when = [str(b.get("key")) for b in branches if sub in _names(b)]
                    sub_kind, sub_opts = _spec(sub_raw)
                    spec = _input(sub, sub_kind, sub_opts, False)
                    if spec is None:
                        skipped.append(sub)
                        continue
                    found.append(_with_hint(spec, "visible_when", {name: when}))
                    seen.add(sub)
            continue
        if kind == "COMFY_AUTOGROW_V3":
            skipped.append(name)  # repeatable media slots: a follow-up for the SDK
            continue
        spec = _input(name, kind, opts, required)
        if spec is None:
            skipped.append(name)
        else:
            found.append(_with_hint(spec, "visible_when", visible_when) if visible_when else spec)


def _names(branch: Mapping[str, Any]) -> set[str]:
    inputs = branch.get("inputs") or {}
    return {n for g in ("required", "optional") for n in (inputs.get(g) or {})}


def _with_hint(spec: InterfaceInput, key: str, value: Any) -> InterfaceInput:
    from dataclasses import replace

    return replace(spec, hints={**spec.hints, key: value})


def interface_from_partner_node(
    node_def: Mapping[str, Any], binding: PartnerBinding
) -> WorkflowInterface:
    """The interface of ``binding.model``, read from its Partner Node's definition.

    ``origin`` is ``"partner_node"``; ``hints["router"]`` names the model and
    node, and ``hints["partner"]`` lists node inputs the SDK can't show yet.
    """
    found: list[InterfaceInput] = []
    skipped: list[str] = []
    _walk(node_def.get("input") or {}, node_def.get("input_order"), binding.fixed, found, skipped)
    hidden = set(binding.hidden)
    inputs = tuple(i for i in found if i.name not in hidden)
    outputs = []
    for out_name, kind in zip(node_def.get("output_name") or (), node_def.get("output") or ()):
        oname = str(out_name).lower()
        okind = _MEDIA_KINDS.get(str(kind)) or ("Text" if kind == "STRING" else "File")
        outputs.append(InterfaceOutput(name=oname, node_id="", kind=okind))
    return WorkflowInterface(
        inputs=inputs,
        outputs=tuple(outputs),
        display_name=str(node_def.get("display_name") or binding.model),
        description=node_def.get("description")
        if isinstance(node_def.get("description"), str)
        else None,
        hints={
            "router": {
                "model": binding.model,
                "input_family": "partner",
                "output_family": binding.output_family or "partner",
                "input_schema_authored": True,
            },
            "partner": {"node": binding.node, "skipped_inputs": skipped, "source": binding.source},
        },
        origin="partner_node",
    )


# --- building the request and reading results ------------------------------------------------


def _put(body: dict[str, Any], path: str, value: Any) -> None:
    parts = path.split(".")
    target: Any = body
    for here, nxt in zip(parts, parts[1:]):
        key: Any = int(here) if here.isdigit() else here
        empty: Any = [] if nxt.isdigit() else {}
        if isinstance(target, list):
            while len(target) <= key:
                target.append({} if not nxt.isdigit() else [])
            target = target[key]
        else:
            target = target.setdefault(key, empty)
    last: Any = int(parts[-1]) if parts[-1].isdigit() else parts[-1]
    if isinstance(target, list):
        while len(target) <= last:
            target.append(None)
    target[last] = value


def build_body(binding: PartnerBinding, values: Mapping[str, Any]) -> dict[str, Any]:
    """The native request for ``values`` (every shown input, defaults filled)."""
    body: dict[str, Any] = {}
    for path, value in binding.constants.items():
        _put(body, path, value)
    for send in binding.sends:
        if send.input not in values:
            continue
        value = values[send.input]
        if send.transform is not None:
            value = send.transform(value, values)
        if value is not OMIT and value is not None:
            _put(body, send.path, value)
    return body


def read_path(response: Any, path: str) -> Any:
    target = response
    for part in path.split("."):
        if isinstance(target, Mapping):
            target = target.get(part)
        elif isinstance(target, list) and part.isdigit() and int(part) < len(target):
            target = target[int(part)]
        else:
            return None
    return target


__all__ = [
    "BINDINGS",
    "OMIT",
    "PartnerBinding",
    "Send",
    "build_body",
    "interface_from_partner_node",
]
