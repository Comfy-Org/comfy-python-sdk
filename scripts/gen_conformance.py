"""Generate the cross-SDK conformance suite from this SDK's behavior.

The Python SDK is the reference implementation. This script runs it over a
fixed set of inputs and records what it does, as plain JSON under
``conformance/``. Every other Comfy SDK vendors that folder and must produce
the same results; see ``conformance/README.md``.

    python scripts/gen_conformance.py          # rewrite conformance/
    python scripts/gen_conformance.py --check  # exit 1 if it is out of date

``tests/test_conformance.py`` runs the check, so a behavior change that is not
regenerated fails CI here, and a regenerated suite fails the other SDKs until
they catch up.
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from comfy_sdk.exceptions import ComfyError
from comfy_sdk.integrations import BoundModel, BoundWorkflow, WorkflowInterface
from comfy_sdk.integrations.provenance import _json_safe, graph_sha256

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "conformance"
FIXTURES = ROOT / "tests" / "fixtures" / "interface"
PILOT = ROOT / "tests" / "fixtures" / "conformance"
ROUTER = ROOT / "tests" / "fixtures" / "router"

#: Bumped when a case file's shape changes, not when cases are added.
CONFORMANCE_VERSION = 2

# Small graphs get the full bind suite; template graphs are interface-only.
BIND_WORKFLOWS = (
    "txt2img_api.json",
    "wrapper_comfy_interface.json",
    "restyle_scene_nb3.json",
    "remove_background_birefnet.json",
    "seamless_texture.json",
    "manifest_default_over_graph.json",
)
FIXED_SEED = 1234567
FIXED_FILE = "inputs/reference.png"


def _workflow_sources() -> dict[str, Path]:
    sources = {p.name: p for p in sorted(FIXTURES.glob("*.json"))}
    sources.update({p.name: p for p in sorted((FIXTURES / "templates").glob("*.json"))})
    sources.update({p.name: p for p in sorted(PILOT.glob("*.json"))})
    return sources


def _dump(data: Any) -> str:
    return json.dumps(data, indent=1, ensure_ascii=False, sort_keys=False) + "\n"


def _error(exc: ComfyError) -> dict[str, Any]:
    error: dict[str, Any] = {"code": exc.code}
    path = getattr(exc, "path", None)
    if path is not None:
        error["path"] = path
    return error


def _outcome(fn: Callable[[], Any]) -> dict[str, Any]:
    try:
        return {"ok": _json_safe(fn())}
    except ComfyError as exc:
        return {"error": _error(exc)}


# --- interface: resolving a workflow file to its interface ---------------------------


def _interface_cases(sources: dict[str, Path]) -> list[dict[str, Any]]:
    cases = []
    for name, path in sources.items():
        wf = BoundWorkflow.from_file(path)
        feature = {
            "comfy_interface": "interface.manifest",
            "comfy_unreal": "interface.comfy_unreal",
            "linear_data": "interface.linear_data",
            "detected": "interface.detect",
        }[wf.interface.origin]
        cases.append(
            {
                "id": f"interface/{Path(name).stem}",
                "feature": feature,
                "workflow": f"workflows/{name}",
                "expect": _outcome(lambda wf=wf: _summary(wf.interface)),
            }
        )
    cases += _invalid_manifest_cases()
    return cases


def _invalid_manifest_cases() -> list[dict[str, Any]]:
    graph = {
        "1": {"class_type": "CLIPTextEncode", "inputs": {"text": "a cat", "clip": ["2", 1]}},
        "9": {"class_type": "SaveImage", "inputs": {"images": ["8", 0]}},
    }
    good_input = {"name": "prompt", "node_id": "1", "input": "text", "type": "Text"}
    good_output = {"name": "image", "node_id": "9", "kind": "Image"}

    def manifest(**changes: Any) -> dict[str, Any]:
        base = {"version": 1, "inputs": [good_input], "outputs": [good_output]}
        base.update(changes)
        return base

    variants = {
        "version_missing": {"inputs": [good_input], "outputs": [good_output]},
        "version_zero": manifest(version=0),
        "version_bool": manifest(version=True),
        "input_type_unknown": manifest(inputs=[{**good_input, "type": "Colour"}]),
        "input_name_missing": manifest(
            inputs=[{k: v for k, v in good_input.items() if k != "name"}]
        ),
        "input_enum_without_options": manifest(inputs=[{**good_input, "type": "Enum"}]),
        "input_default_out_of_range": manifest(
            inputs=[
                {
                    "name": "steps",
                    "node_id": "1",
                    "input": "steps",
                    "type": "Int",
                    "min": 1,
                    "max": 10,
                    "default": 50,
                }
            ]  # fmt: skip
        ),
        "input_name_twice": manifest(inputs=[good_input, good_input]),
        "inputs_not_a_list": manifest(inputs={"prompt": good_input}),
        "output_kind_unknown": manifest(outputs=[{**good_output, "kind": "Picture"}]),
        "output_name_twice": manifest(outputs=[good_output, good_output]),
        "later_version_extra_fields": manifest(version=2, future_field={"x": 1}),
    }
    cases = []
    for name, man in variants.items():
        doc = {"comfy_interface": man, "prompt": graph}
        cases.append(
            {
                "id": f"interface/manifest_{name}",
                "feature": "interface.manifest",
                "document": doc,
                "expect": _outcome(lambda doc=doc: _resolved(doc)),
            }
        )
    # comfy_interface is the only manifest format: a host's own format is not
    # read, and host details travel under hints.<host> unchanged.
    host_docs = {
        "host_format_comfy_unreal_ignored": {"comfy_unreal": manifest(), "prompt": graph},
        "host_format_manifest_key_ignored": {"manifest": manifest(), "prompt": graph},
        "host_hints_round_trip": {
            "comfy_interface": manifest(
                inputs=[{**good_input, "source": "unreal.prompt",
                         "hints": {"unreal": {"widget": "multiline"}}}],
                outputs=[{**good_output, "role": "base_color",
                          "hints": {"unreal": {"slot": "BaseColor", "kind": "Texture"}}}],
                hints={"unreal": {"group": "Starter"}, "blender": {"panel": "Comfy"}},
            ),
            "prompt": graph,
        },
    }  # fmt: skip
    for name, doc in host_docs.items():
        cases.append(
            {
                "id": f"interface/{name}",
                "feature": "interface.manifest",
                "document": doc,
                "expect": _outcome(lambda doc=doc: _resolved(doc)),
            }
        )
    cases += _linear_data_cases(graph)
    cases += _to_manifest_cases()
    return cases


def _linear_data_cases(graph: dict[str, Any]) -> list[dict[str, Any]]:
    """App Mode's picks in both input shapes, with entries a reader must skip."""
    graph = {**graph, "3": {"class_type": "KSampler", "inputs": {"steps": 20, "model": ["4", 0]}}}
    variants = {
        # a link (clip, model) is a connection, not a value: never an input;
        # an output must name a node in the graph
        "linear_data_pairs_and_objects": {
            "inputs": [
                ["1", "text"],
                {"nodeId": 3, "widgetName": "steps"},
                {"nodeId": 1, "widgetName": "clip"},
                ["3", "model"],
                {"node_id": "9"},
            ],
            "outputs": [9, "42", True],
        },  # fmt: skip
        "linear_data_inputs_only": {"inputs": [[1, "text"]]},
        "linear_data_beside_a_manifest": None,  # comfy_interface wins
    }
    cases = []
    for name, linear in variants.items():
        doc: dict[str, Any] = {"prompt": graph}
        if linear is None:
            doc["linearData"] = {"inputs": [["1", "text"]], "outputs": []}
            doc["comfy_interface"] = {
                "version": 1,
                "inputs": [{"name": "prompt", "node_id": "1", "input": "text", "type": "Text"}],
                "outputs": [{"name": "image", "node_id": "9", "kind": "Image"}],
            }
        else:
            doc["linearData"] = linear
        cases.append(
            {
                "id": f"interface/{name}",
                "feature": "interface.linear_data" if linear is not None else "interface.manifest",
                "document": doc,
                "expect": _outcome(lambda doc=doc: _resolved(doc)),
            }
        )
    return cases


def _to_manifest_cases() -> list[dict[str, Any]]:
    """A detected interface written out with to_manifest() reads back unchanged."""
    cases = []
    for name in ("txt2img_api.json", "seamless_texture.json"):
        wf = BoundWorkflow.from_file(_workflow_sources()[name])
        written = wf.interface.to_manifest()
        doc = {"comfy_interface": written, "prompt": wf.workflow.json}
        # The expectation is the written manifest itself, not the reload, so a
        # field the reader drops can't be recorded as correct.
        expected = {"origin": "comfy_interface", "manifest": json.loads(json.dumps(written))}
        if _resolved(doc) != expected:
            raise SystemExit(f"to_manifest of {name} does not read back unchanged")
        cases.append(
            {
                "id": f"interface/to_manifest_{Path(name).stem}",
                "feature": "interface.to_manifest",
                "document": doc,
                "expect": {"ok": expected},
            }
        )
    return cases


def _resolved(doc: dict[str, Any]) -> dict[str, Any]:
    return _summary(BoundWorkflow.from_json(doc).interface)


def _summary(interface: WorkflowInterface) -> dict[str, Any]:
    return {"origin": interface.origin, "manifest": interface.to_manifest()}


# --- bind: setting values by name and materializing the graph ---------------------------

_PROBES: dict[str, list[Any]] = {
    "Text": ["a heroic corgi", "", 5, None, True],
    "String": ["euler", 5, None],
    "Int": [7, "7", 7.0, 7.5, True, -100000, 100000, "seven"],
    "Float": [1.5, 2, "2.5", True, "x"],
    "Seed": [42, 0, -1, "42", 2**63, 1.5, True],
    "Bool": [True, False, "true", 1, "yes"],
    "Enum": [None, "not-an-option", 1],  # None is replaced by the first option
    "File": [FIXED_FILE, 5],
    "Model": ["some_model.safetensors", 5],
}


def _bind_cases(sources: dict[str, Path]) -> list[dict[str, Any]]:
    cases = []
    for name in BIND_WORKFLOWS:
        path = sources[name]
        stem = Path(name).stem
        interface = BoundWorkflow.from_file(path).interface
        for spec in interface.inputs:
            for value in _PROBES.get(spec.type, []):
                if value is None and spec.type == "Enum":
                    value = (spec.options or ("",))[0]
                wf = BoundWorkflow.from_file(path)

                def probe(wf: BoundWorkflow = wf, n: str = spec.name, v: Any = value) -> Any:
                    wf.set(n, v)
                    return wf.get(n)

                cases.append(
                    {
                        "id": f"bind/{stem}/set_{spec.name}_{_slug(value)}",
                        "feature": "bind.set_by_name",
                        "workflow": f"workflows/{name}",
                        "set": {"name": spec.name, "value": value},
                        "expect": _outcome(probe),
                    }
                )
        wf = BoundWorkflow.from_file(path)
        cases.append(
            {
                "id": f"bind/{stem}/set_unknown_input",
                "feature": "bind.set_by_name",
                "workflow": f"workflows/{name}",
                "set": {"name": "no_such_input", "value": 1},
                "expect": _outcome(lambda wf=wf: wf.set("no_such_input", 1)),
            }
        )
        cases.append(_materialize_case(name, path))
        for preset in interface.presets:
            wf = BoundWorkflow.from_file(path)
            cases.append(
                {
                    "id": f"bind/{stem}/preset_{_slug(preset.name)}",
                    "feature": "bind.presets",
                    "workflow": f"workflows/{name}",
                    "preset": preset.name,
                    "expect": _outcome(lambda wf=wf, p=preset.name: _apply_preset(wf, p)),
                }
            )
    return cases


def _apply_preset(wf: BoundWorkflow, preset: str) -> dict[str, Any]:
    wf.apply_preset(preset)
    return wf.values


def _materialize_case(name: str, path: Path) -> dict[str, Any]:
    """Every seed and file set to a fixed value, so the result is deterministic."""
    wf = BoundWorkflow.from_file(path)
    values: dict[str, Any] = {}
    for spec in wf.interface.inputs:
        if spec.type == "Seed":
            values[spec.name] = FIXED_SEED
        elif spec.type == "File":
            values[spec.name] = FIXED_FILE
    wf.update(values)
    run = wf.materialize()
    return {
        "id": f"bind/{Path(name).stem}/materialize",
        "feature": "bind.materialize",
        "workflow": f"workflows/{name}",
        "values": values,
        "expect": {"ok": {"graph": run.workflow.json, "inputs": _json_safe(run.inputs)}},
    }


def _looks_like_json_scalar(text: str) -> bool:
    try:
        return not isinstance(json.loads(text), (str, list, dict))
    except ValueError:
        return False


def _slug(value: Any) -> str:
    text = json.dumps(value) if not isinstance(value, str) else value or "empty"
    if isinstance(value, (int, float)) and not isinstance(value, bool) and value < 0:
        text = "neg" + text[1:]  # keep -1 and 1 apart
    if isinstance(value, str) and _looks_like_json_scalar(value):
        text = "str_" + text  # keep "42" and 42 apart
    return "".join(c if c.isalnum() else "_" for c in text)[:32].strip("_") or "value"


# --- provenance: the graph digest ------------------------------------------------------


def _provenance_cases(sources: dict[str, Path]) -> list[dict[str, Any]]:
    graphs: dict[str, Any] = {}
    for name, path in sources.items():
        graphs[Path(name).stem] = BoundWorkflow.from_file(path).workflow.json
    # Shapes that trip up canonical JSON across languages.
    graphs["edge_numbers"] = {"1": {"class_type": "X", "inputs": {
        "int": 7, "float_whole": 8.0, "float": 0.1, "tiny": 1e-7, "huge": 1e21,
        "negative": -2.5, "big_int": 2**63 - 1, "zero": 0.0}}}  # fmt: skip
    graphs["edge_text"] = {"1": {"class_type": "X", "inputs": {
        "unicode": "corgi éè 猫 \U0001f415", "escapes": "line\nbreak\t\"q\" \\",
        "control": "\u0001", "slash": "a/b"}}}  # fmt: skip
    graphs["edge_order"] = {"10": {"class_type": "X", "inputs": {"b": 1, "a": 2, "B": 3}},
                            "2": {"class_type": "Y", "inputs": {"list": [3, 1, 2], "none": None,
                                                                "flag": False}}}  # fmt: skip
    cases = []
    for key, graph in graphs.items():
        canonical = json.dumps(
            _json_safe(graph), sort_keys=True, separators=(",", ":"), ensure_ascii=False
        )
        case: dict[str, Any] = {"id": f"provenance/{key}", "feature": "provenance.graph_sha256"}
        if key.startswith("edge_"):
            case["graph"] = graph
            case["expect"] = {"ok": {"canonical_json": canonical, "sha256": graph_sha256(graph)}}
        else:
            case["workflow"] = f"workflows/{key}.json"
            case["expect"] = {"ok": {"sha256": graph_sha256(graph)}}
        cases.append(case)
    return cases


# --- model: Router model schemas to interfaces and request bodies ---------------------

# Values each model is probed with. Each is chosen to hit a schema rule: a
# range, an excluded value, an enum, or a named-choice-or-pattern string.
_MODEL_PROBES: dict[str, list[tuple[str, Any]]] = {
    "flux_2_pro": [("width", 1024), ("width", 9999), ("output_format", "gif"), ("seed", 7)],
    "gemini_nano_banana_pro_3": [
        ("aspect_ratio", "16:9"), ("aspect_ratio", "7:5"), ("image_size", "2K"),
        ("image_size", "1536x1024"), ("image_size", "3K"), ("background", "TRANSPARENT"),
    ],
    "wan_happywan": [
        ("duration", 5), ("duration", -1), ("duration", 0), ("duration", 1),
        ("duration", 46), ("resolution", "720P"), ("resolution", "4K"),
    ],
}  # fmt: skip
# Values that build a deterministic request body (every seed fixed), by case suffix.
_MODEL_BODIES: dict[str, dict[str, dict[str, Any]]] = {
    "flux_2_pro": {
        "body": {"prompt": "a heroic corgi", "width": 1024, "height": 768, "seed": 42},
    },
    "gemini_nano_banana_pro_3": {
        "body": {"prompt": "a heroic corgi", "aspect_ratio": "16:9", "image_size": "2K"},
    },
    "wan_happywan": {
        "body": {"prompt": "a corgi on the moon", "resolution": "720P", "duration": 5},
        # a required object is sent even with no child set: "input": {}
        "body_required_object_empty": {"resolution": "720P"},
    },
}  # fmt: skip


def _model_cases() -> list[dict[str, Any]]:
    cases: list[dict[str, Any]] = []
    for path in sorted(ROUTER.glob("*.json")):
        stem = path.stem
        ref = f"models/{path.name}"
        doc = json.loads(path.read_text(encoding="utf-8"))
        interface = BoundModel.from_schema(doc).interface
        cases.append(
            {
                "id": f"model/{stem}/interface",
                "feature": "router.model_interface",
                "schema": ref,
                "expect": _outcome(lambda interface=interface: _summary(interface)),
            }
        )
        for name, value in _MODEL_PROBES.get(stem, []):
            model = BoundModel.from_schema(doc)

            def probe(m: BoundModel = model, n: str = name, v: Any = value) -> Any:
                m.set(n, v)
                return m.get(n)

            cases.append(
                {
                    "id": f"model/{stem}/set_{name}_{_slug(value)}",
                    "feature": "router.model_interface",
                    "schema": ref,
                    "set": {"name": name, "value": value},
                    "expect": _outcome(probe),
                }
            )
        for suffix, values in _MODEL_BODIES.get(stem, {}).items():
            model = BoundModel.from_schema(doc)
            model.update(values)
            body, used = model.body()
            cases.append(
                {
                    "id": f"model/{stem}/{suffix}",
                    "feature": "router.model_body",
                    "schema": ref,
                    "values": values,
                    "expect": {"ok": {"body": body, "inputs": _json_safe(used)}},
                }
            )
    return cases


# --- writing ---------------------------------------------------------------------------


def build() -> dict[str, str]:
    """Every file of the suite, by path relative to ``conformance/``."""
    sources = _workflow_sources()
    files: dict[str, str] = {}
    for name, path in sources.items():
        files[f"workflows/{name}"] = path.read_text(encoding="utf-8")
    for path in sorted(ROUTER.glob("*.json")):
        files[f"models/{path.name}"] = path.read_text(encoding="utf-8")
    suites = {
        "interface": _interface_cases(sources),
        "bind": _bind_cases(sources),
        "provenance": _provenance_cases(sources),
        "model": _model_cases(),
    }
    for suite, cases in suites.items():
        files[f"cases/{suite}.json"] = _dump({"suite": suite, "cases": cases})
    files["index.json"] = _dump(
        {
            "conformance_version": CONFORMANCE_VERSION,
            "reference": "comfy-python-sdk",
            "suites": {suite: len(cases) for suite, cases in suites.items()},
        }
    )
    return files


def _committed() -> dict[str, str]:
    managed = [
        OUT / "index.json",
        *(OUT / "cases").glob("*.json"),
        *(OUT / "workflows").glob("*"),
        *(OUT / "models").glob("*"),
    ]
    # POSIX keys, so Windows compares the same paths build() names
    return {
        p.relative_to(OUT).as_posix(): p.read_text(encoding="utf-8") for p in managed if p.is_file()
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check", action="store_true", help="fail if conformance/ is stale")
    args = parser.parse_args()
    files = build()
    if args.check:
        stale = sorted(set(files) ^ set(_committed()) | {
            k for k, v in files.items() if _committed().get(k) != v})  # fmt: skip
        for path in stale:
            print(f"stale: conformance/{path}")
        if stale:
            print("Run: python scripts/gen_conformance.py")
        return 1 if stale else 0
    for sub in ("cases", "workflows", "models"):
        # A missing folder is fine; any other failure would leave an obsolete
        # file behind for the next --check to trip on.
        try:
            shutil.rmtree(OUT / sub)
        except FileNotFoundError:
            pass
    for rel, text in files.items():
        target = OUT / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    print(f"wrote {len(files)} files to conformance/")
    return 0


if __name__ == "__main__":
    sys.exit(main())
