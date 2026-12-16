"""BoundWorkflow: loading shapes, setting inputs by name, and materializing.

Pure: no stub server. A materialized workflow is a plain core ``Workflow``,
so submitting it is covered by the existing client tests.
"""

from __future__ import annotations

import json
import random
from pathlib import Path
from typing import Any

import pytest

from comfy_sdk import Comfy
from comfy_sdk.integrations import (
    SEED_LIMIT,
    BoundWorkflow,
    InvalidInputValue,
    InvalidInterface,
    UnknownInput,
)
from comfy_sdk.workflows import Workflow

FIXTURES = Path(__file__).parent / "fixtures" / "interface"


def _load(name: str) -> Any:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


@pytest.fixture
def bound() -> BoundWorkflow:
    return BoundWorkflow.from_file(FIXTURES / "wrapper_comfy_interface.json")


def _canvas(extra: dict[str, Any]) -> dict[str, Any]:
    return {"nodes": [{"id": 6, "type": "CLIPTextEncode"}], "links": [], "extra": extra}


# --- loading --------------------------------------------------------------------


def test_wrapper_file(bound: BoundWorkflow) -> None:
    assert bound.interface.origin == "comfy_interface"
    assert isinstance(bound.workflow, Workflow)
    assert "3" in bound.workflow.json and "prompt" not in bound.workflow.json


def test_bare_graph_is_detected() -> None:
    bound = BoundWorkflow.from_file(FIXTURES / "txt2img_api.json")
    assert bound.interface.origin == "detected"
    assert bound.get("prompt") == "mossy cobblestone, top-down"


def test_from_str_and_from_json_agree() -> None:
    text = (FIXTURES / "wrapper_comfy_interface.json").read_text(encoding="utf-8")
    assert (
        BoundWorkflow.from_str(text).interface
        == BoundWorkflow.from_json(json.loads(text)).interface
    )


def test_only_the_comfy_interface_wrapper_key_is_read() -> None:
    graph = _load("txt2img_api.json")
    manifest = {
        "version": 1,
        "inputs": [{"name": "p", "node_id": "6", "input": "text", "type": "Text"}],
        "outputs": [{"name": "albedo", "node_id": "9", "kind": "Image", "role": "base_color"}],
    }
    for key in ("comfy_unreal", "manifest"):
        assert (
            BoundWorkflow.from_json({key: manifest, "prompt": graph}).interface.origin == "detected"
        )
    bound = BoundWorkflow.from_json({"comfy_interface": manifest, "prompt": graph})
    assert bound.interface.origin == "comfy_interface"
    assert bound.interface.output("albedo").role == "base_color"


def test_wrapper_does_not_share_the_callers_graph() -> None:
    data = _load("wrapper_comfy_interface.json")
    bound = BoundWorkflow.from_json(data)
    bound.set_input("3", "steps", 99)
    assert data["prompt"]["3"]["inputs"]["steps"] == 20


def test_canvas_and_api_pair(tmp_path: Path) -> None:
    canvas = tmp_path / "canvas.json"
    canvas.write_text(json.dumps(_canvas({"linearData": {"inputs": [[6, "text"]]}})))
    bound = BoundWorkflow.from_canvas_and_api(canvas, FIXTURES / "txt2img_api.json")
    assert bound.interface.origin == "linear_data"
    assert [i.name for i in bound.interface.inputs] == ["prompt"]

    manifest = _load("wrapper_comfy_interface.json")["comfy_interface"]
    from_objects = BoundWorkflow.from_canvas_and_api(
        _canvas({"comfy_interface": manifest}), _load("txt2img_api.json")
    )
    assert from_objects.interface.origin == "comfy_interface"


@pytest.mark.parametrize(
    "data",
    [
        _canvas({}),
        {"prompt": _canvas({})},
        {"prompt": [1, 2]},
    ],
)
def test_canvas_saves_are_refused_with_a_way_forward(data: Any) -> None:
    with pytest.raises(InvalidInterface):
        BoundWorkflow.from_json(data)


def test_canvas_alone_names_the_fix() -> None:
    with pytest.raises(InvalidInterface, match="from_canvas_and_api"):
        BoundWorkflow.from_json(_canvas({}))


def test_pair_arguments_are_checked() -> None:
    graph = _load("txt2img_api.json")
    with pytest.raises(InvalidInterface, match="canvas file"):
        BoundWorkflow.from_canvas_and_api(graph, graph)
    with pytest.raises(InvalidInterface, match="API file"):
        BoundWorkflow.from_canvas_and_api(_canvas({}), _canvas({}))


# --- values ---------------------------------------------------------------------


def test_set_get_and_reset(bound: BoundWorkflow) -> None:
    bound.set("prompt", "wet slate")
    bound.set("Steps", 12)  # case-insensitive lookup, stored under the real name
    assert bound.get("prompt") == "wet slate"
    assert bound.values == {"prompt": "wet slate", "steps": 12}
    bound.reset("prompt")
    assert bound.get("prompt") == "mossy cobblestone, top-down"
    bound.reset()
    assert bound.values == {}


def test_set_rejects_bad_names_and_values(bound: BoundWorkflow) -> None:
    with pytest.raises(UnknownInput):
        bound.set("nope", 1)
    with pytest.raises(InvalidInputValue):
        bound.set("steps", 500)
    assert bound.values == {}


def test_update_is_all_or_nothing(bound: BoundWorkflow) -> None:
    with pytest.raises(InvalidInputValue):
        bound.update({"prompt": "ok", "sampler": "ddim"})
    assert bound.values == {}


def test_presets(bound: BoundWorkflow) -> None:
    bound.apply_preset("Final")
    assert (bound.get("steps"), bound.get("sampler")) == (30, "dpmpp_2m")
    with pytest.raises(KeyError):
        bound.apply_preset("Ultra")


def test_set_input_still_works(bound: BoundWorkflow) -> None:
    bound.set_input("3", "cfg", 4.5)
    assert bound.workflow.json["3"]["inputs"]["cfg"] == 4.5


# --- materialize ----------------------------------------------------------------


def test_materialize_writes_values_into_a_copy(bound: BoundWorkflow) -> None:
    bound.set("prompt", "wet slate")
    bound.set("seed", 7)
    run = bound.materialize()
    graph = run.workflow.json
    assert graph["6"]["inputs"]["text"] == "wet slate"
    assert graph["3"]["inputs"]["seed"] == 7
    assert run.inputs["prompt"] == "wet slate" and run.inputs["seed"] == 7
    # The bound graph is untouched.
    assert bound.workflow.json["6"]["inputs"]["text"] == "mossy cobblestone, top-down"


@pytest.mark.parametrize("seed", [None, -1, -42])
def test_negative_or_missing_seed_is_random_each_run(bound: BoundWorkflow, seed: Any) -> None:
    bound.set("seed", seed)
    rng = random.Random(1)
    first = bound.materialize(rng=rng).inputs["seed"]
    second = bound.materialize(rng=rng).inputs["seed"]
    assert first != second
    assert 0 <= first < SEED_LIMIT and 0 <= second < SEED_LIMIT


def test_unset_seed_ignores_the_graphs_value() -> None:
    bound = BoundWorkflow.from_file(FIXTURES / "txt2img_api.json")
    used = bound.materialize(rng=random.Random(2)).inputs["seed"]
    assert used != 156680208700286
    assert bound.materialize(rng=random.Random(2)).inputs["seed"] == used


def test_raw_graph_edits_flow_through_unless_set_by_name(bound: BoundWorkflow) -> None:
    bound.set_input("3", "steps", 5)
    assert bound.materialize().workflow.json["3"]["inputs"]["steps"] == 5
    bound.set("steps", 9)
    assert bound.materialize().workflow.json["3"]["inputs"]["steps"] == 9


def test_file_inputs_go_through_the_factory(tmp_path: Path) -> None:
    graph = _load("txt2img_api.json")
    graph["11"] = {"class_type": "LoadImage", "inputs": {"image": "example.png"}}
    bound = BoundWorkflow.from_json(graph)
    photo = tmp_path / "photo.png"
    photo.write_bytes(b"png")
    bound.set("image", photo)

    with Comfy(api_key="k") as client:
        run = bound.materialize(file_factory=client.assets.from_file)
    handle = run.workflow.json["11"]["inputs"]["image"]
    assert type(handle).__name__ == "Asset"
    assert run.inputs["image"] == str(photo)

    plain = bound.materialize()
    assert plain.workflow.json["11"]["inputs"]["image"] == photo


def test_problems_and_validate() -> None:
    graph = _load("txt2img_api.json")
    graph["11"] = {"class_type": "LoadImage", "inputs": {"image": ""}}
    manifest = {
        "version": 1,
        "inputs": [
            {"name": "gone", "node_id": "99", "input": "text", "type": "Text"},
            {"name": "typo", "node_id": "6", "input": "txt", "type": "Text"},
            {"name": "ref", "node_id": "11", "input": "image", "type": "File"},
        ],
        "outputs": [{"name": "lost", "node_id": "77", "kind": "Image"}],
    }
    bound = BoundWorkflow.from_json({"comfy_interface": manifest, "prompt": graph})
    problems = bound.problems()
    assert len(problems) == 4
    assert any("node 99" in p for p in problems)
    assert any("'txt'" in p for p in problems)
    assert any("needs a file" in p for p in problems)
    assert any("output 'lost'" in p for p in problems)
    with pytest.raises(InvalidInterface):
        bound.materialize()


def test_repr_names_inputs_not_values(bound: BoundWorkflow) -> None:
    bound.set("prompt", "secret-ish text")
    text = repr(bound)
    assert "prompt" in text and "secret-ish" not in text


# --- one rule for the value an input runs with ---------------------------------------

_DEFAULT_OVER_GRAPH = (
    Path(__file__).parent / "fixtures" / "conformance" / ("manifest_default_over_graph.json")
)


def test_a_manifest_default_wins_over_the_saved_graph() -> None:
    wf = BoundWorkflow.from_file(_DEFAULT_OVER_GRAPH)
    assert wf.workflow.json["3"]["inputs"]["steps"] == 20
    assert wf.get("steps") == 30
    run = wf.materialize(rng=random.Random(1))
    assert run.workflow.json["3"]["inputs"]["steps"] == 30 and run.inputs["steps"] == 30


def test_a_graph_edit_wins_over_the_default_and_a_named_value_over_both() -> None:
    wf = BoundWorkflow.from_file(_DEFAULT_OVER_GRAPH)
    wf.set_input("3", "steps", 12)
    assert wf.get("steps") == 12
    assert wf.materialize(rng=random.Random(1)).inputs["steps"] == 12
    wf.set("steps", 40)
    assert wf.get("steps") == 40
    assert wf.materialize(rng=random.Random(1)).inputs["steps"] == 40


def test_a_bare_graph_runs_its_own_values() -> None:
    graph = json.loads((FIXTURES / "txt2img_api.json").read_text(encoding="utf-8"))
    wf = BoundWorkflow.from_json(graph)
    assert wf.get("steps") == graph["3"]["inputs"]["steps"]
    run = wf.materialize(rng=random.Random(1))
    assert run.workflow.json["3"]["inputs"]["steps"] == graph["3"]["inputs"]["steps"]


def test_a_file_set_on_the_graph_counts_for_problems() -> None:
    graph = json.loads((FIXTURES / "txt2img_api.json").read_text(encoding="utf-8"))
    graph["11"] = {"class_type": "LoadImage", "inputs": {"image": ""}}
    wf = BoundWorkflow.from_json(graph)
    name = next(i.name for i in wf.interface.inputs if i.type == "File")
    assert any("needs a file" in p for p in wf.problems())
    wf.set_input("11", "image", "photo.png")
    assert wf.get(name) == "photo.png"
    assert not wf.problems()
    assert wf.materialize(rng=random.Random(1)).inputs[name] == "photo.png"


def test_materialize_keeps_asset_handles_as_they_are(server: Any, tmp_path: Path) -> None:
    image = tmp_path / "ref.png"
    image.write_bytes(b"\x89PNG fake")
    graph = json.loads((FIXTURES / "txt2img_api.json").read_text(encoding="utf-8"))
    graph["11"] = {"class_type": "LoadImage", "inputs": {"image": ""}}
    wf = BoundWorkflow.from_json(graph)
    with Comfy() as client:
        handle = client.assets.from_file(str(image))  # holds a lock: not deep-copyable
        wf.set_input("11", "image", handle)
        run = wf.materialize(rng=random.Random(1))
    assert run.workflow.json["11"]["inputs"]["image"] is handle
    assert wf.workflow.json["11"]["inputs"]["image"] is handle
