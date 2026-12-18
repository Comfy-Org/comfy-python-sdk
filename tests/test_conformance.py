"""The committed cross-SDK conformance suite matches this SDK's behavior.

The suite under ``conformance/`` is generated from the Python SDK, the
reference implementation. If this fails, a behavior change was made without
regenerating it: run ``python scripts/gen_conformance.py`` and commit the
result, which is what the other SDKs then catch up with.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from types import ModuleType

from comfy_sdk.integrations import BoundWorkflow, WorkflowInterface

ROOT = Path(__file__).resolve().parent.parent


def _generator() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "gen_conformance", ROOT / "scripts" / "gen_conformance.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_committed_suite_is_current() -> None:
    gen = _generator()
    expected = gen.build()
    committed = gen._committed()
    assert sorted(committed) == sorted(expected), "files added or removed: regenerate"
    stale = [path for path, text in expected.items() if committed[path] != text]
    assert not stale, f"stale conformance files {stale}: run scripts/gen_conformance.py"


def test_every_case_names_a_known_feature() -> None:
    features = json.loads((ROOT / "conformance" / "features.json").read_text(encoding="utf-8"))
    known = {f["id"] for f in features["features"]}
    for suite in ("interface", "bind", "provenance", "model"):
        cases = json.loads((ROOT / "conformance" / "cases" / f"{suite}.json").read_text("utf-8"))
        for case in cases["cases"]:
            assert case["feature"] in known, case["id"]


def test_every_feature_with_a_suite_has_a_case_there() -> None:
    features = json.loads((ROOT / "conformance" / "features.json").read_text(encoding="utf-8"))
    for feature in features["features"]:
        suite = feature.get("suite")
        if suite is None:
            continue
        cases = json.loads((ROOT / "conformance" / "cases" / f"{suite}.json").read_text("utf-8"))
        tagged = [c for c in cases["cases"] if c["feature"] == feature["id"]]
        assert tagged, f"{feature['id']} names suite {suite!r} but no case there proves it"


def test_every_expect_is_ok_or_error() -> None:
    for path in sorted((ROOT / "conformance" / "cases").glob("*.json")):
        for case in json.loads(path.read_text(encoding="utf-8"))["cases"]:
            assert list(case["expect"]) in (["ok"], ["error"]), case["id"]


def test_case_ids_are_unique() -> None:
    seen: set[str] = set()
    for path in sorted((ROOT / "conformance" / "cases").glob("*.json")):
        for case in json.loads(path.read_text(encoding="utf-8"))["cases"]:
            assert case["id"] not in seen, f"duplicate case id {case['id']}"
            seen.add(case["id"])


def test_to_manifest_round_trips_every_workflow() -> None:
    for path in sorted((ROOT / "conformance" / "workflows").glob("*.json")):
        wf = BoundWorkflow.from_file(path)
        manifest = json.loads(json.dumps(wf.interface.to_manifest()))
        back = WorkflowInterface.from_manifest(manifest, wf.workflow.json)
        assert back.inputs == wf.interface.inputs, path.name
        assert back.outputs == wf.interface.outputs, path.name
        assert back.presets == wf.interface.presets, path.name
        for field in ("display_name", "description", "category"):
            assert getattr(back, field) == getattr(wf.interface, field), (path.name, field)
        assert [dict(i.hints) for i in back.inputs] == [dict(i.hints) for i in wf.interface.inputs]
        # hints don't take part in equality, so compare them on their own
        assert [dict(o.hints) for o in back.outputs] == [
            dict(o.hints) for o in wf.interface.outputs
        ], path.name
        assert dict(back.hints) == dict(wf.interface.hints), path.name


def test_host_hints_survive_the_round_trip_at_every_level() -> None:
    graph = {"9": {"class_type": "SaveImage", "inputs": {"images": ["8", 0]}}}
    manifest = {
        "version": 1,
        "inputs": [],
        "outputs": [{"name": "image", "node_id": "9", "kind": "Image",
                     "hints": {"blender": {"colorspace": "Non-Color"}}}],
        "hints": {"unreal": {"group": "Starter"}},
    }  # fmt: skip
    first = WorkflowInterface.from_manifest(manifest, graph)
    back = WorkflowInterface.from_manifest(json.loads(json.dumps(first.to_manifest())), graph)
    assert dict(back.outputs[0].hints) == {"blender": {"colorspace": "Non-Color"}}
    assert dict(back.hints) == {"unreal": {"group": "Starter"}}
