"""Router models with an interface: set inputs by name, read results by name.

A Comfy Router model publishes a JSON Schema for its input
(``client.models.schema(model).document``). That schema says the same things
a workflow manifest says: names, types, defaults, ranges and choices. This
module reads it into the same :class:`WorkflowInterface` a workflow gets, so a
host app draws one input panel for both.

* A **flat** schema (Flux, most image and video partners) maps property by
  property: ``prompt`` is Text, ``width`` is Int with its limits, an ``enum``
  is a choice, ``seed`` is Seed, a base64 image is File.
* A **nested** native input (Gemini's ``contents`` parts) has no flat prompt,
  so a small adapter for that family exposes ``prompt``, ``aspect_ratio`` and
  ``image`` and builds the native body from them.

Results come back in each provider's own shape. Output adapters find them:
BFL's ``result.sample`` URL and Gemini's ``inlineData`` parts. Anything else
is still available raw, as :attr:`ModelRun.response`.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import logging
import mimetypes
import random
import re
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from os import PathLike, fspath
from pathlib import Path
from typing import Any

import httpx

from .errors import InvalidInputValue, InvalidInterface
from .interface import InterfaceInput, InterfaceOutput, WorkflowInterface
from .partner import PartnerBinding, build_body, read_path
from .provenance import PROVENANCE_VERSION

_MODALITY_KINDS = {
    "image": "Image",
    "video": "Video",
    "audio": "Audio",
    "text": "Text",
    "3d": "Mesh",
    "mesh": "Mesh",
}
_MEDIA_WORDS = ("image", "mask", "video", "audio")
_SEED_MAX = 2**31 - 1
_log = logging.getLogger("comfy_sdk")


# --- reading the schema document -------------------------------------------------


def _resolve(doc: Mapping[str, Any], schema: Any) -> dict[str, Any]:
    """Follow ``$ref`` and merge ``allOf`` into one schema object."""
    if not isinstance(schema, Mapping):
        return {}
    if "$ref" in schema:
        ref = str(schema["$ref"])
        target: Any = doc
        for part in ref.removeprefix("#/").split("/"):
            target = target.get(part, {}) if isinstance(target, Mapping) else {}
        merged = _resolve(doc, target)
        merged.update({k: v for k, v in schema.items() if k != "$ref"})
        return merged
    if "allOf" not in schema:
        return dict(schema)
    # Every part applies; a later part refines an earlier one, property by
    # property (Router adds enums to a shared base schema this way), and the
    # keywords beside ``allOf`` refine them all.
    out: dict[str, Any] = {}
    for part in (*schema["allOf"], {k: v for k, v in schema.items() if k != "allOf"}):
        out = _merge(doc, out, _resolve(doc, part))
    return out


def _merge(doc: Mapping[str, Any], base: dict[str, Any], more: dict[str, Any]) -> dict[str, Any]:
    out = {**base, **more}
    if "properties" in base or "properties" in more:
        props = dict(base.get("properties", {}))
        for name, prop in more.get("properties", {}).items():
            if name in props:
                props[name] = {**_resolve(doc, props[name]), **_resolve(doc, prop)}
            else:
                props[name] = prop
        out["properties"] = props
    required = [*base.get("required", ()), *more.get("required", ())]
    if required:
        out["required"] = list(dict.fromkeys(required))
    return out


def _operation(doc: Mapping[str, Any]) -> tuple[str, Mapping[str, Any]]:
    paths = doc.get("paths")
    if not isinstance(paths, Mapping):
        raise InvalidInterface("model schema has no paths", path="paths")
    for path, ops in paths.items():
        if isinstance(ops, Mapping) and isinstance(ops.get("post"), Mapping):
            return str(path), ops["post"]
    raise InvalidInterface("model schema has no POST operation", path="paths")


def _request_schema(doc: Mapping[str, Any]) -> dict[str, Any]:
    _, op = _operation(doc)
    content = op.get("requestBody", {}).get("content", {}).get("application/json", {})
    return _resolve(doc, content.get("schema"))


def _response_schema(doc: Mapping[str, Any]) -> dict[str, Any]:
    _, op = _operation(doc)
    content = op.get("responses", {}).get("200", {}).get("content", {})
    return _resolve(doc, content.get("application/json", {}).get("schema"))


def _model_id(doc: Mapping[str, Any]) -> str:
    declared = doc.get("x-comfy-router-model-id")
    if isinstance(declared, str) and declared:
        return declared
    path, _ = _operation(doc)
    return path.removeprefix("/v2/models/")


def input_family(doc: Mapping[str, Any]) -> str:
    """``"gemini"`` for a ``contents``-parts input, else ``"flat"``."""
    return "gemini" if "contents" in _request_schema(doc).get("properties", {}) else "flat"


def output_family(doc: Mapping[str, Any]) -> str:
    """``"bfl"``, ``"gemini"`` or ``"unknown"``, from the response schema's shape."""
    props = _response_schema(doc).get("properties", {})
    if "candidates" in props:
        return "gemini"
    result = _resolve(doc, props.get("result"))
    if "sample" in result.get("properties", {}):
        return "bfl"
    return "unknown"


# --- schema properties to interface inputs --------------------------------------------


def _number(value: Any) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _flat_input(name: str, prop: Mapping[str, Any], required: bool) -> InterfaceInput | None:
    kind = prop.get("type")
    description = prop.get("description")
    text = description.lower() if isinstance(description, str) else ""
    hints: dict[str, Any] = {"required": True} if required else {}
    excluded = prop.get("not", {}).get("enum") if isinstance(prop.get("not"), Mapping) else None
    if isinstance(excluded, list) and excluded:
        hints["excluded"] = list(excluded)  # e.g. duration: -1..45 but not 0 or 1
    max_length = prop.get("maxLength")
    if isinstance(max_length, int) and not isinstance(max_length, bool):
        hints["max_length"] = max_length  # e.g. a 25,000-character prompt cap
    variants = prop.get("anyOf") or prop.get("oneOf")
    if kind in (None, "string") and isinstance(variants, list):
        # A named choice or a free form, e.g. imageSize: "1K" ... or "1536x1024".
        strings = [v for v in variants if isinstance(v, Mapping) and v.get("type") == "string"]
        if strings and len(strings) == len(variants):
            kind = "string"
            choices = [c for v in strings for c in v.get("enum", ())]
            patterns = [v["pattern"] for v in strings if "pattern" in v]
            if choices:
                hints["choices"] = choices
            if patterns:
                hints["pattern"] = patterns[0]
    enum = prop.get("enum")
    if isinstance(enum, list) and enum and all(isinstance(v, str) for v in enum):
        type_ = "Enum"
    elif kind == "boolean":
        type_ = "Bool"
    elif kind == "integer":
        type_ = "Seed" if name == "seed" else "Int"
    elif kind == "number":
        type_ = "Float"
    elif kind == "string":
        lname = name.lower()
        if prop.get("format") in ("byte", "binary") or "base64" in text:
            type_ = "File"
            hints["encoding"] = "base64"
        elif prop.get("format") == "uri" and any(w in lname for w in _MEDIA_WORDS):
            type_ = "File"
            hints["encoding"] = "url"
        elif "prompt" in lname or lname == "text":
            type_ = "Text"
        else:
            type_ = "String"
    else:
        return None  # objects and arrays need a family adapter
    return InterfaceInput(
        name=name,
        node_id="",
        input=name,
        type=type_,
        label=prop.get("title") if isinstance(prop.get("title"), str) else None,
        tooltip=description if isinstance(description, str) else None,
        default=prop.get("default"),
        options=tuple(str(v) for v in enum) if type_ == "Enum" and enum else None,
        min=_number(prop.get("minimum")),
        max=_number(prop.get("maximum")),
        hints=hints,
    )


def _is_router_filled(name: str, prop: Mapping[str, Any]) -> bool:
    # Some native bodies repeat the model id; Router fills it from the URL path.
    text = str(prop.get("description", "")).lower()
    return name == "model" and ("router fills" in text or "omits it" in text)


def _flat_inputs(
    doc: Mapping[str, Any], schema: Mapping[str, Any]
) -> tuple[list[InterfaceInput], list[str], list[str]]:
    """One input per scalar property; objects one level deep are opened.

    ``{"input": {"prompt": ...}, "parameters": {"duration": ...}}`` gives
    ``prompt`` and ``duration``, sent back under their own paths. A leaf
    name used twice gets its parent's name as a prefix. Also returns the
    required objects, which every request body carries.
    """
    found: list[InterfaceInput] = []
    skipped: list[str] = []
    required_objects: list[str] = []
    top_required = set(schema.get("required", ()))
    for name, raw in schema.get("properties", {}).items():
        prop = _resolve(doc, raw)
        if _is_router_filled(str(name), prop):
            continue
        children = prop.get("properties") if prop.get("type", "object") == "object" else None
        if isinstance(children, Mapping) and children:
            if name in top_required:
                required_objects.append(str(name))  # sent as {} when no child is set
            # Required inside only counts when the object itself is required.
            inner_required = set(prop.get("required", ())) if name in top_required else set()
            for child, child_raw in children.items():
                spec = _flat_input(str(child), _resolve(doc, child_raw), child in inner_required)
                if spec is None:
                    skipped.append(f"{name}.{child}")
                else:
                    found.append(replace(spec, input=f"{name}.{child}"))
            continue
        spec = _flat_input(str(name), prop, name in top_required)
        if spec is None:
            skipped.append(str(name))
        else:
            found.append(spec)
    seen: dict[str, int] = {}
    for spec in found:
        seen[spec.name] = seen.get(spec.name, 0) + 1
    found = [replace(s, name=s.input.replace(".", "_")) if seen[s.name] > 1 else s for s in found]
    found.sort(key=lambda i: not i.hints.get("required"))  # required first, stable
    return found, skipped, required_objects


def _snake(name: str) -> str:
    return "".join("_" + c.lower() if c.isupper() else c for c in name).lstrip("_")


#: Gemini ``imageConfig`` fields offered as inputs; the rest stay at Router's defaults.
GEMINI_IMAGE_FIELDS = ("aspectRatio", "imageSize", "background")


def _gemini_inputs(
    doc: Mapping[str, Any], schema: Mapping[str, Any]
) -> tuple[list[InterfaceInput], list[str]]:
    """``prompt`` and ``image`` fill ``contents``; the rest come from ``imageConfig``."""
    inputs = [
        InterfaceInput(
            name="prompt", node_id="", input="contents", type="Text", hints={"required": True}
        ),
        InterfaceInput(
            name="image",
            node_id="",
            input="contents",
            type="File",
            tooltip="An optional reference image.",
            hints={"encoding": "base64"},
        ),
    ]
    config = _resolve(doc, schema.get("properties", {}).get("generationConfig"))
    image = _resolve(doc, config.get("properties", {}).get("imageConfig"))
    fields = image.get("properties", {})
    for name in GEMINI_IMAGE_FIELDS:
        if name not in fields:
            continue
        spec = _flat_input(_snake(name), _resolve(doc, fields[name]), False)
        if spec is not None:
            inputs.append(replace(spec, input=f"generationConfig.imageConfig.{name}"))
    skipped = [f"generationConfig.imageConfig.{n}" for n in fields if n not in GEMINI_IMAGE_FIELDS]
    return inputs, skipped


def _outputs(doc: Mapping[str, Any]) -> list[InterfaceOutput]:
    modalities = doc.get("x-comfy-router-output-modalities") or ["image"]
    outs: list[InterfaceOutput] = []
    for modality in modalities:
        kind = _MODALITY_KINDS.get(str(modality).lower())
        if kind and all(o.kind != kind for o in outs):
            outs.append(InterfaceOutput(name=kind.lower(), node_id="", kind=kind))
    return outs


def interface_from_model_schema(document: Any) -> WorkflowInterface:
    """See :meth:`WorkflowInterface.from_model_schema`."""
    doc = getattr(document, "document", document)
    if not isinstance(doc, Mapping):
        raise InvalidInterface("a model schema must be a JSON object")
    family = input_family(doc)
    inputs: list[InterfaceInput]
    skipped: list[str]
    required_objects: list[str] = []
    if family == "gemini":
        inputs, skipped = _gemini_inputs(doc, _request_schema(doc))
    else:
        inputs, skipped, required_objects = _flat_inputs(doc, _request_schema(doc))
    hints: dict[str, Any] = {
        "router": {
            "model": _model_id(doc),
            "input_family": family,
            "output_family": output_family(doc),
            "skipped_inputs": skipped,
            # Objects the schema requires: sent, empty if need be, with every request.
            "required_objects": required_objects,
            # False when Router forwards any body unchanged: nothing to detect yet.
            "input_schema_authored": doc.get("x-comfy-input-schema-authored", True) is not False,
        }
    }
    return WorkflowInterface(
        inputs=tuple(inputs),
        outputs=tuple(_outputs(doc)),
        display_name=_model_id(doc),
        hints=hints,
        origin="model_schema",
    )


# --- results --------------------------------------------------------------------------


@dataclass(frozen=True)
class ModelOutput:
    """One result of a Router model: bytes in hand, or a URL to fetch them from."""

    name: str
    kind: str
    content_type: str | None = None
    #: Where to download it. These links expire, some within minutes: download promptly.
    url: str | None = None
    data: bytes | None = field(default=None, repr=False)

    @property
    def text(self) -> str:
        """The result as text, for a Text output."""
        return (self.data or b"").decode("utf-8")

    def read(self, timeout: float = 120.0) -> bytes:
        """The result's bytes, downloading them if they're behind a URL.

        The download sends no credentials: the URL authorizes itself.
        """
        if self.data is not None:
            return self.data
        if self.url is None:
            raise LookupError(f"output {self.name!r} has neither data nor a URL")
        response = httpx.get(self.url, timeout=timeout, follow_redirects=True)
        response.raise_for_status()
        return response.content

    async def aread(self, timeout: float = 120.0) -> bytes:
        """Asynchronous :meth:`read`."""
        if self.data is not None:
            return self.data
        if self.url is None:
            raise LookupError(f"output {self.name!r} has neither data nor a URL")
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
            response = await client.get(self.url)
        response.raise_for_status()
        return response.content

    def to_file(self, path: str | PathLike[str], timeout: float = 120.0) -> Path:
        """Write the result to ``path`` and return it."""
        target = Path(path)
        target.write_bytes(self.read(timeout))
        return target

    async def ato_file(self, path: str | PathLike[str], timeout: float = 120.0) -> Path:
        """Asynchronous :meth:`to_file`."""
        target = Path(path)
        target.write_bytes(await self.aread(timeout))
        return target


def _kind_of(content_type: str | None) -> str:
    major = (content_type or "").split("/")[0]
    return {"image": "Image", "video": "Video", "audio": "Audio", "text": "Text"}.get(major, "File")


def _guess_type(url: str) -> str | None:
    return mimetypes.guess_type(url.split("?")[0])[0]


_URL_KEYS = ("url", "uri", "sample")


def _kind_from_key(key: str, fallback: str) -> str:
    lowered = key.lower()
    for word, kind in (
        ("video", "Video"),
        ("audio", "Audio"),
        ("image", "Image"),
        ("frame", "Image"),
    ):
        if word in lowered:
            return kind
    return fallback


def _find_urls(node: Any, key: str = "") -> list[tuple[str, str]]:
    if isinstance(node, Mapping):
        return [pair for k, v in node.items() for pair in _find_urls(v, str(k))]
    if isinstance(node, list):
        return [pair for v in node for pair in _find_urls(v, key)]
    if (
        isinstance(node, str)
        and node.startswith(("http://", "https://"))
        and key.lower().endswith(_URL_KEYS)
    ):
        return [(key, node)]
    return []


def extract_outputs(family: str, response: Any, fallback_kind: str = "File") -> list[ModelOutput]:
    """Find the results in a provider's native response."""
    found: list[ModelOutput] = []
    content = getattr(response, "content", None)
    if isinstance(content, bytes):  # a provider that answered with raw bytes
        ctype = getattr(response, "content_type", None)
        kind = _kind_of(ctype)
        return [ModelOutput(kind.lower(), kind, ctype, data=content)]
    if not isinstance(response, Mapping):
        return found
    if family == "bfl":
        result = response.get("result")
        sample = result.get("sample") if isinstance(result, Mapping) else None
        if isinstance(sample, str):
            ctype = _guess_type(sample)
            found.append(ModelOutput("image", "Image", ctype or "image/jpeg", url=sample))
    elif family == "gemini":
        for candidate in response.get("candidates") or ():
            parts = (candidate.get("content") or {}).get("parts") or ()
            for part in parts:
                if "inlineData" in part:
                    blob = part["inlineData"]
                    ctype = blob.get("mimeType")
                    kind = _kind_of(ctype)
                    try:
                        raw = base64.b64decode(blob.get("data") or "")
                    except (binascii.Error, ValueError):
                        # One bad part must not lose the others or the run; the
                        # raw response stays on ModelRun.response.
                        _log.warning("skipped a Gemini inlineData part that isn't valid base64")
                        continue
                    found.append(ModelOutput(kind.lower(), kind, ctype, data=raw))
                elif "fileData" in part:
                    ref = part["fileData"]
                    ctype = ref.get("mimeType")
                    kind = _kind_of(ctype)
                    found.append(ModelOutput(kind.lower(), kind, ctype, url=ref.get("fileUri")))
                elif isinstance(part.get("text"), str) and not part.get("thought"):
                    found.append(
                        ModelOutput("text", "Text", "text/plain", data=part["text"].encode())
                    )
    else:
        # Unknown provider: any http(s) value under a key ending in url/uri/sample,
        # typed by its key (video_url is a Video), else by the model's first output.
        for key, url in _find_urls(response):
            kind = _kind_from_key(key, fallback_kind)
            ctype = _guess_type(url)
            found.append(ModelOutput(kind.lower(), kind, ctype, url=url))
    return found


# --- the bound model --------------------------------------------------------------------


def _encode_file(value: Any, encoding: str) -> Any:
    if not isinstance(value, (str, PathLike)):
        return value
    text = fspath(value)
    if text.startswith(("http://", "https://", "data:")):
        return text
    if encoding == "url":
        raise InvalidInputValue("file", f"{text!r}: this model takes a URL, not a local file")
    return base64.b64encode(Path(text).read_bytes()).decode("ascii")


def _check_schema_rules(spec: InterfaceInput, value: Any) -> Any:
    """The schema rules an interface input can't express: excluded values, patterns."""
    if value is None:
        return value
    excluded = spec.hints.get("excluded")
    if excluded and value in excluded:
        shown = ", ".join(repr(v) for v in excluded)
        raise InvalidInputValue(spec.name, f"{value!r} is not allowed (excluded: {shown})")
    max_length = spec.hints.get("max_length")
    if isinstance(max_length, int) and isinstance(value, str) and len(value) > max_length:
        raise InvalidInputValue(
            spec.name, f"is {len(value)} characters long; the most allowed is {max_length}"
        )
    pattern = spec.hints.get("pattern")
    choices = spec.hints.get("choices", ())
    if pattern and isinstance(value, str) and value not in choices:
        if re.fullmatch(pattern, value) is None:
            listed = ", ".join(repr(c) for c in choices)
            also = f" or one of {listed}" if listed else ""
            raise InvalidInputValue(spec.name, f"{value!r} must match {pattern}{also}")
    return value


def _gemini_image_part(text: str) -> dict[str, Any]:
    """A Gemini ``contents`` part for an image: a URL as ``fileData``, else ``inlineData``."""
    if text.startswith(("http://", "https://")):
        return {"fileData": {"mimeType": _guess_type(text) or "image/png", "fileUri": text}}
    if text.startswith("data:"):
        header, _, data = text.partition(",")
        if not header.endswith(";base64") or not data:
            raise InvalidInputValue("image", "a data URI for this model must be base64")
        mime = header[len("data:") : -len(";base64")] or "image/png"
        return {"inlineData": {"mimeType": mime, "data": data}}
    return {
        "inlineData": {
            "mimeType": _guess_type(text) or "image/png",
            "data": _encode_file(text, "base64"),
        }
    }


class BoundModel:
    """A Router model plus its interface and the values set on it.

    Build one with :meth:`Session.bind_model`, or from a schema document you
    already have with :meth:`from_schema`. Then set inputs by name and run it
    with :meth:`Session.run`, exactly as with a :class:`BoundWorkflow`.
    """

    def __init__(
        self, model: str, interface: WorkflowInterface, *, binding: PartnerBinding | None = None
    ) -> None:
        self.model = model
        self.interface = interface
        #: Set when the interface came from a Partner Node: how to build the request.
        self.binding = binding
        self._values: dict[str, Any] = {}
        router = interface.hints.get("router", {})
        self.input_family: str = router.get("input_family", "flat")
        self.output_family: str = router.get("output_family", "unknown")
        #: False when Router hasn't published this model's input schema yet.
        self.schema_authored: bool = router.get("input_schema_authored", True)

    @classmethod
    def from_schema(cls, document: Any) -> BoundModel:
        """From ``client.models.schema(model)`` (or its ``.document``)."""
        interface = interface_from_model_schema(document)
        return cls(interface.hints["router"]["model"], interface)

    def set(self, name: str, value: Any) -> None:
        """Set input ``name``. Raises ``UnknownInput`` or ``InvalidInputValue``."""
        self.update({name: value})

    def update(self, values: Mapping[str, Any]) -> None:
        """Set several inputs; if any value is invalid, none is set."""
        checked = {}
        for name, value in values.items():
            spec = self.interface.input(name)
            value = self.interface.coerce(spec.name, value)
            if spec.type == "File" and value is not None and not isinstance(value, (str, PathLike)):
                raise InvalidInputValue(
                    spec.name,
                    "Router models take a file path, a URL or base64 data, not an uploaded asset",
                )
            checked[spec.name] = _check_schema_rules(spec, value)
        self._values.update(checked)

    def get(self, name: str) -> Any:
        """The value set for ``name``, else its default."""
        spec = self.interface.input(name)
        return self._values.get(spec.name, spec.default)

    def reset(self, name: str | None = None) -> None:
        """Forget the value set for ``name``, or for every input."""
        if name is None:
            self._values.clear()
        else:
            self._values.pop(self.interface.input(name).name, None)

    def values(self) -> dict[str, Any]:
        """The values set so far (defaults not included)."""
        return dict(self._values)

    def problems(self) -> list[str]:
        """What stops this model from running: missing required inputs, unreadable files."""
        out = []
        if not self.schema_authored:
            out.append(
                f"Router hasn't published an input schema for {self.model} yet; call "
                "session.models.run() with the partner's own documented input instead"
            )
        for spec in self.interface.inputs:
            value = self._values.get(spec.name, spec.default)
            if spec.hints.get("required") and value in (None, ""):
                out.append(f"input {spec.name!r} is required")
            if spec.type == "File" and isinstance(value, (str, PathLike)):
                text = fspath(value)
                if (
                    not text.startswith(("http://", "https://", "data:"))
                    and not Path(text).is_file()
                ):
                    out.append(f"input {spec.name!r}: no file at {text!r}")
        return out

    def validate(self) -> None:
        """Raise :class:`InvalidInterface` listing every problem."""
        found = self.problems()
        if found:
            raise InvalidInterface("; ".join(found))

    def body(self, *, rng: random.Random | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
        """The native request body, and the values it was built from (seeds drawn)."""
        self.validate()
        if self.binding is not None:
            # A Partner Node sends every input it shows, defaults included.
            shown = {i.name: self._values.get(i.name, i.default) for i in self.interface.inputs}
            sent = {k: v for k, v in shown.items() if v is not None}
            return build_body(self.binding, sent), sent
        rng = rng or random.Random()
        used: dict[str, Any] = {}
        for spec in self.interface.inputs:
            if spec.name in self._values:
                value = self._values[spec.name]
            elif spec.hints.get("required") and spec.default is not None:
                value = spec.default
            else:
                continue
            if spec.type == "Seed" and (value is None or value < 0):
                value = rng.randint(0, int(spec.max) if spec.max is not None else _SEED_MAX)
            used[spec.name] = value
        if self.input_family == "gemini":
            return self._gemini_body(used), used
        body: dict[str, Any] = {
            name: {} for name in self.interface.hints.get("router", {}).get("required_objects", ())
        }
        for spec in self.interface.inputs:
            if spec.name in used:
                value = used[spec.name]
                if spec.type == "File":
                    value = _encode_file(value, spec.hints.get("encoding", "base64"))
                target = body
                *parents, leaf = spec.input.split(".")
                for parent in parents:
                    target = target.setdefault(parent, {})
                target[leaf] = value
        return body, used

    def _gemini_body(self, used: Mapping[str, Any]) -> dict[str, Any]:
        parts: list[dict[str, Any]] = [{"text": used["prompt"]}]
        image = used.get("image")
        if image is not None:
            parts.append(_gemini_image_part(fspath(image)))
        modalities = [o.kind.upper() for o in self.interface.outputs if o.kind in ("Image", "Text")]
        config: dict[str, Any] = {
            "responseModalities": ["IMAGE"] if "IMAGE" in modalities else ["TEXT"]
        }
        image_config = {
            spec.input.rsplit(".", 1)[1]: used[spec.name]
            for spec in self.interface.inputs
            if spec.input.startswith("generationConfig.imageConfig.") and spec.name in used
        }
        if image_config:
            config["imageConfig"] = image_config
        return {"contents": [{"role": "user", "parts": parts}], "generationConfig": config}

    def __repr__(self) -> str:
        names = ", ".join(i.name for i in self.interface.inputs)
        return f"BoundModel({self.model!r}, inputs=[{names}])"


def _outputs_for(model: BoundModel, response: Any) -> list[ModelOutput]:
    declared = model.interface.outputs
    binding = model.binding
    if binding is not None and binding.output_paths:
        kinds = {o.name: o.kind for o in declared}
        found = []
        for name, path in binding.output_paths.items():
            url = read_path(response, path)
            if isinstance(url, str) and url.startswith(("http://", "https://")):
                found.append(ModelOutput(name, kinds.get(name, "File"), _guess_type(url), url=url))
        return found
    family = binding.output_family if binding is not None else model.output_family
    first = declared[0].kind if declared else "File"
    found = extract_outputs(family or "unknown", response, first)
    if binding is None:
        return found
    # Name each result after the node's output of the same kind ("images", "text").
    by_kind = {o.kind: o.name for o in declared}
    return [replace(o, name=by_kind.get(o.kind, o.name)) for o in found]


def _request_id(response: Any) -> str | None:
    if isinstance(response, Mapping):
        for key in ("id", "responseId", "request_id"):
            if isinstance(response.get(key), str):
                return str(response[key])
    value = getattr(response, "request_id", None)
    return value if isinstance(value, str) else None


class ModelRun:
    """A finished Router model call: its raw response, and its results by name."""

    def __init__(
        self,
        model: BoundModel,
        body: Mapping[str, Any],
        inputs: Mapping[str, Any],
        response: Any,
        *,
        backend: tuple[str, str] = ("unknown", "unknown"),
    ) -> None:
        self.model = model.model
        self.interface = model.interface
        #: The values the request was built from, seeds drawn.
        self.inputs: Mapping[str, Any] = dict(inputs)
        #: The provider's native response, exactly as Router returned it.
        self.response = response
        self.request_id = _request_id(response)
        self._body = dict(body)
        self._backend = backend
        self._outputs = _outputs_for(model, response)
        self._created_at = datetime.now(timezone.utc)

    @property
    def outputs(self) -> list[ModelOutput]:
        """Every result found, in the order the provider returned them."""
        return list(self._outputs)

    def output(self, name: str) -> ModelOutput:
        """The first result called ``name`` (``"image"``, ``"text"``...).

        Raises ``LookupError`` when the response has none; read
        :attr:`response` for a provider shape the SDK doesn't recognise yet.
        """
        for out in self._outputs:
            if out.name == name:
                return out
        found = sorted({o.name for o in self._outputs})
        raise LookupError(
            f"no {name!r} result in this response (found: {', '.join(found) or 'none'}); "
            "the raw response is in .response"
        )

    def outputs_by_name(self) -> dict[str, list[ModelOutput]]:
        """Every result grouped by name."""
        grouped: dict[str, list[ModelOutput]] = {}
        for out in self._outputs:
            grouped.setdefault(out.name, []).append(out)
        return grouped

    def outputs_of_kind(self, kind: str) -> list[ModelOutput]:
        """Every result of one kind (``"Image"``...)."""
        return [o for o in self._outputs if o.kind == kind]

    def provenance(self, output_name: str | None = None) -> dict[str, Any]:
        """A JSON-serializable record of this call, like :meth:`IntegrationJob.provenance`.

        ``request_sha256`` replaces ``graph_sha256``: the digest of the
        request body. A file sent inline is recorded by its path, not its
        bytes, in ``inputs``.
        """
        from .. import __version__

        canonical = json.dumps(self._body, sort_keys=True, separators=(",", ":"), default=str)
        record: dict[str, Any] = {
            "provenance_version": PROVENANCE_VERSION,
            "model": self.model,
            "request_id": self.request_id,
            "backend": {"name": self._backend[0], "kind": self._backend[1]},
            "request_sha256": hashlib.sha256(canonical.encode("utf-8")).hexdigest(),
            "inputs": {
                k: fspath(v) if isinstance(v, PathLike) else v for k, v in self.inputs.items()
            },
            "sdk_version": __version__,
            "created_at": self._created_at.isoformat(),
        }
        if output_name is not None:
            out = self.output(output_name)
            record["output_name"] = out.name
            record["output"] = {
                "name": out.name,
                "kind": out.kind,
                "content_type": out.content_type,
            }
        return record

    def __repr__(self) -> str:
        names = ", ".join(o.name for o in self._outputs)
        return f"ModelRun({self.model!r}, outputs=[{names}])"


__all__ = [
    "BoundModel",
    "ModelOutput",
    "ModelRun",
    "extract_outputs",
    "input_family",
    "interface_from_model_schema",
    "output_family",
]
