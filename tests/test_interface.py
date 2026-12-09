"""The workflow interface: manifest parsing, precedence, detection and values.

Everything here is pure (no stub server): the interface is read from dicts and
checks values locally, before any request.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from comfy_sdk import ComfyError
from comfy_sdk.integrations import (
    InvalidInputValue,
    InvalidInterface,
    UnknownInput,
    WorkflowInterface,
)

FIXTURES = Path(__file__).parent / "fixtures" / "interface"


def _load(name: str) -> Any:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


@pytest.fixture
def graph() -> dict[str, Any]:
    return _load("txt2img_api.json")


@pytest.fixture
def wrapper() -> dict[str, Any]:
    return _load("wrapper_comfy_interface.json")


# --- comfy_interface ---------------------------------------------------------


def test_manifest_inputs_outputs_and_presets(wrapper: dict[str, Any]) -> None:
    iface = WorkflowInterface.resolve(wrapper["prompt"], wrapper)
    assert iface.origin == "comfy_interface"
    assert iface.display_name == "Seamless texture"
    assert [i.name for i in iface.inputs] == ["prompt", "seed", "steps", "sampler", "checkpoint"]
    assert iface.input("sampler").options == ("euler", "dpmpp_2m")
    assert iface.input("checkpoint").prefer == ("sd_xl_base_1.0.safetensors",)
    albedo = iface.output("albedo")
    assert (albedo.node_id, albedo.kind, albedo.role) == ("9", "Image", "base_color")
    assert albedo.hints == {"blender": {"colorspace": "sRGB"}}
    assert iface.preset("Final").values == {"steps": 30, "sampler": "dpmpp_2m"}


def test_missing_default_is_read_from_the_graph(wrapper: dict[str, Any]) -> None:
    iface = WorkflowInterface.resolve(wrapper["prompt"], wrapper)
    assert iface.input("prompt").default == "mossy cobblestone, top-down"
    assert iface.input("steps").default == 20
    # An explicit default wins over the graph's value.
    assert iface.input("seed").default == -1


def test_manifest_without_outputs_falls_back_to_detection(graph: dict[str, Any]) -> None:
    manifest = {
        "version": 1,
        "inputs": [{"name": "p", "node_id": "6", "input": "text", "type": "Text"}],
    }
    iface = WorkflowInterface.from_manifest(manifest, graph)
    assert [i.name for i in iface.inputs] == ["p"]
    assert [o.name for o in iface.outputs] == ["albedo", "image"]


def test_numeric_node_ids_are_read_as_strings() -> None:
    iface = WorkflowInterface.from_manifest(
        {"version": 1, "inputs": [{"name": "p", "node_id": 6, "input": "text", "type": "Text"}]}
    )
    assert iface.input("p").node_id == "6"


def test_unknown_fields_and_later_versions_are_tolerated() -> None:
    iface = WorkflowInterface.from_manifest(
        {"version": 2, "future_field": {"x": 1}, "outputs": [], "inputs": []}
    )
    assert iface.inputs == () and iface.outputs == ()


def _in(**fields: Any) -> dict[str, Any]:
    """A manifest with one input built from ``fields``."""
    return {"version": 1, "inputs": [fields]}


def _out(**fields: Any) -> dict[str, Any]:
    """A manifest with one output built from ``fields``."""
    return {"version": 1, "outputs": [fields]}


_TEXT = {"name": "a", "node_id": "1", "input": "t"}


@pytest.mark.parametrize(
    ("manifest", "path"),
    [
        ({}, "version"),
        ({"version": 0}, "version"),
        ({"version": True}, "version"),
        ({"version": 1, "inputs": {}}, ".inputs"),
        (_in(node_id="1", input="t", type="Text"), "inputs[0].name"),
        (_in(name="a", input="t", type="Text"), "inputs[0].node_id"),
        (_in(**_TEXT, type="Txt"), "inputs[0].type"),
        (_in(**_TEXT, type="Enum"), "inputs[0].options"),
        (_in(**_TEXT, type="Int", default="x"), "inputs[0].default"),
        (_out(name="a", node_id="1", kind="Texture"), "outputs[0].kind"),
        (_out(name="a", node_id="1", kind="Image", hints=[]), "outputs[0].hints"),
        (
            {"version": 1, "inputs": [], "presets": [{"name": "P", "values": {"nope": 1}}]},
            "presets[0].values.nope",
        ),
    ],
)
def test_malformed_manifest_names_the_field(manifest: dict[str, Any], path: str) -> None:
    with pytest.raises(InvalidInterface) as info:
        WorkflowInterface.from_manifest(manifest)
    assert info.value.path == path
    assert info.value.code == "invalid_interface"
    assert isinstance(info.value, ComfyError)


def test_duplicate_names_are_rejected() -> None:
    item = {"name": "a", "node_id": "1", "input": "t", "type": "Text"}
    with pytest.raises(InvalidInterface, match="appears twice"):
        WorkflowInterface.from_manifest({"version": 1, "inputs": [item, item]})


# --- precedence -----------------------------------------------------------------


def _unreal_manifest() -> dict[str, Any]:
    return {
        "version": 1,
        "category": "Material",
        "inputs": [
            {"name": "prompt", "node_id": "6", "input": "text", "type": "Text", "source": "Prompt"},
            {"name": "seed", "node_id": "3", "input": "seed", "type": "Seed", "default": "-1"},
            {"name": "steps", "node_id": "3", "input": "steps", "type": "Int", "default": "12"},
            {"name": "tile", "node_id": "3", "input": "denoise", "type": "Bool", "default": "true"},
            {
                "name": "ref",
                "node_id": "11",
                "input": "image",
                "type": "File",
                "source": "SelectedTextures",
            },
        ],
        "outputs": [
            {"name": "albedo", "node_id": "9", "kind": "Texture", "slot": "BaseColor"},
            {"name": "ao", "node_id": "10", "kind": "Texture", "slot": "AO", "import": "Masks"},
            {"name": "hum", "node_id": "12", "kind": "Sound"},
        ],
        "presets": [{"name": "Fast", "values": {"steps": "4"}}],
    }


def test_precedence_order(graph: dict[str, Any]) -> None:
    ours = {"version": 1, "inputs": [], "outputs": []}
    linear = {"inputs": [[6, "text"]], "outputs": [9]}
    unreal = _unreal_manifest()

    everything = {"comfy_interface": ours, "comfy_unreal": unreal, "linearData": linear}
    assert WorkflowInterface.resolve(graph, everything).origin == "comfy_interface"
    no_ours = {"comfy_unreal": unreal, "linearData": linear}
    assert WorkflowInterface.resolve(graph, no_ours).origin == "comfy_unreal"
    assert WorkflowInterface.resolve(graph, {"linearData": linear}).origin == "linear_data"
    assert WorkflowInterface.resolve(graph, {}).origin == "detected"
    assert WorkflowInterface.resolve(graph).origin == "detected"


def test_comfy_unreal_is_converted(graph: dict[str, Any]) -> None:
    iface = WorkflowInterface.from_comfy_unreal(_unreal_manifest(), graph)
    assert iface.input("prompt").source == "user"
    assert iface.input("ref").source == "unreal.selected_textures"
    assert iface.input("seed").default == -1
    assert iface.input("steps").default == 12
    assert iface.input("tile").default is True
    assert [(o.kind, o.role) for o in iface.outputs] == [
        ("Image", "base_color"),
        ("Image", "ambient_occlusion"),
        ("Audio", None),
    ]
    assert iface.preset("Fast").values == {"steps": 4}


def test_linear_data_keeps_detected_names_and_types(graph: dict[str, Any]) -> None:
    linear = {
        "inputs": [[6, "text"], ["3", "seed", {"height": 200}], {"nodeId": 3, "widgetName": "cfg"}],
        "outputs": [9],
    }
    iface = WorkflowInterface.from_linear_data(linear, graph)
    assert [(i.name, i.type) for i in iface.inputs] == [
        ("prompt", "Text"),
        ("seed", "Seed"),
        ("cfg", "Float"),
    ]
    assert [(o.name, o.node_id) for o in iface.outputs] == [("albedo", "9")]


def test_linear_data_types_undetected_widgets_from_their_value(graph: dict[str, Any]) -> None:
    linear = {"inputs": [[3, "sampler_name"], [3, "scheduler"]]}
    iface = WorkflowInterface.from_linear_data(linear, graph)
    assert [(i.name, i.type, i.default) for i in iface.inputs] == [
        ("sampler_name_3", "String", "euler"),
        ("scheduler_3", "String", "normal"),
    ]
    # No outputs list: the detected outputs stand.
    assert [o.name for o in iface.outputs] == ["albedo", "image"]


# --- detection ----------------------------------------------------------------


def test_detection_on_a_plain_graph(graph: dict[str, Any]) -> None:
    iface = WorkflowInterface.detect(graph)
    summary = [(i.name, i.node_id, i.input, i.type) for i in iface.inputs]
    assert summary == [
        ("seed", "3", "seed", "Seed"),
        ("steps", "3", "steps", "Int"),
        ("cfg", "3", "cfg", "Float"),
        ("denoise", "3", "denoise", "Float"),
        ("ckpt_name", "4", "ckpt_name", "Model"),
        ("width", "5", "width", "Int"),
        ("height", "5", "height", "Int"),
        ("batch_size", "5", "batch_size", "Int"),
        ("prompt", "6", "text", "Text"),
        ("negative_prompt", "7", "text", "Text"),
    ]
    # "Albedo" is a custom title; "Preview Image" is the class's own name.
    assert [(o.name, o.node_id, o.kind) for o in iface.outputs] == [
        ("albedo", "9", "Image"),
        ("image", "10", "Image"),
    ]


def test_detection_names_repeats_and_custom_titles() -> None:
    graph = {
        "2": {"class_type": "CLIPTextEncode", "inputs": {"text": "b"}},
        "10": {"class_type": "CLIPTextEncode", "inputs": {"text": "c"}},
        "1": {"class_type": "CLIPTextEncode", "_meta": {"title": "Style"}, "inputs": {"text": "a"}},
        "3": {"class_type": "KSampler", "inputs": {"seed": 1, "noise_seed": 2}},
        "4": {
            "class_type": "LoadImage",
            "_meta": {"title": "Load Image"},
            "inputs": {"image": "x.png"},
        },
        "5": {"class_type": "LoadAudio", "inputs": {"audio": ["9", 0]}},
        "6": {"class_type": "SaveAudio", "inputs": {}},
        "7": {"class_type": "SaveGLB", "inputs": {}},
        "8": {"class_type": "SaveAnimatedWEBP", "inputs": {}},
        "9": {"class_type": "SaveImage", "inputs": {}},
        "11": {"class_type": "SaveImage", "inputs": {}},
        "12": {"class_type": "VAELoader", "inputs": {"vae_name": "ae.safetensors"}},
    }  # fmt: skip
    iface = WorkflowInterface.detect(graph)
    assert [(i.name, i.node_id) for i in iface.inputs] == [
        ("style", "1"),
        ("prompt", "2"),
        ("seed", "3"),
        ("seed_2", "3"),
        ("image", "4"),
        ("prompt_2", "10"),
        ("vae_name", "12"),
    ]
    assert iface.input("image").type == "File"
    assert [(o.name, o.kind) for o in iface.outputs] == [
        ("audio", "Audio"),
        ("mesh", "Mesh"),
        ("video", "Video"),
        ("image", "Image"),
        ("image_2", "Image"),
    ]


def test_detection_skips_links_and_non_nodes() -> None:
    graph = {
        "1": {"class_type": "KSampler", "inputs": {"seed": ["2", 0], "steps": 4}},
        "extra": "not a node",
        "2": {"inputs": {"seed": 3}},
    }
    iface = WorkflowInterface.detect(graph)
    assert [i.name for i in iface.inputs] == ["steps"]


# --- values ---------------------------------------------------------------------


@pytest.fixture
def iface(wrapper: dict[str, Any]) -> WorkflowInterface:
    manifest = dict(wrapper["comfy_interface"])
    manifest["inputs"] = [
        *manifest["inputs"],
        {"name": "cfg", "node_id": "3", "input": "cfg", "type": "Float", "min": 0, "max": 20},
        {"name": "tile", "node_id": "3", "input": "tile", "type": "Bool"},
        {"name": "ref", "node_id": "11", "input": "image", "type": "File"},
    ]
    return WorkflowInterface.from_manifest(manifest, wrapper["prompt"])


@pytest.mark.parametrize(
    ("name", "value", "expected"),
    [
        ("prompt", "stone", "stone"),
        ("Prompt", "stone", "stone"),
        ("steps", 12, 12),
        ("steps", 12.0, 12),
        ("seed", -1, -1),
        ("seed", None, None),
        ("cfg", 7, 7.0),
        ("tile", False, False),
        ("sampler", "dpmpp_2m", "dpmpp_2m"),
        ("checkpoint", "other.safetensors", "other.safetensors"),
        ("ref", "photo.png", "photo.png"),
        ("ref", Path("photo.png"), Path("photo.png")),
    ],
)
def test_values_that_fit(iface: WorkflowInterface, name: str, value: Any, expected: Any) -> None:
    assert iface.coerce(name, value) == expected


@pytest.mark.parametrize(
    ("name", "value", "reason"),
    [
        ("prompt", 3, "expected a string"),
        ("steps", 1.5, "whole number"),
        ("steps", True, "whole number"),
        ("steps", "12", "whole number"),
        ("steps", 0, "below the minimum"),
        ("steps", 51, "above the maximum"),
        ("cfg", "7", "expected a number"),
        ("tile", 1, "true or false"),
        ("sampler", "ddim", "not one of"),
        ("ref", 3, "file path or an asset"),
    ],
)
def test_values_that_do_not_fit(
    iface: WorkflowInterface, name: str, value: Any, reason: str
) -> None:
    with pytest.raises(InvalidInputValue, match=reason) as info:
        iface.coerce(name, value)
    assert info.value.name == iface.input(name).name


def test_unknown_input_lists_the_valid_names(iface: WorkflowInterface) -> None:
    with pytest.raises(UnknownInput) as info:
        iface.coerce("propmt", "x")
    assert "prompt" in info.value.valid
    assert "prompt, seed" in str(info.value)


def test_unknown_output_and_preset_list_the_valid_names(iface: WorkflowInterface) -> None:
    with pytest.raises(KeyError, match="albedo"):
        iface.output("normal")
    with pytest.raises(KeyError, match="Draft, Final"):
        iface.preset("Ultra")
    assert iface.outputs_of_kind("Image") == (iface.output("albedo"),)
    assert iface.outputs_of_kind("Audio") == ()


# --- JSON Schema ----------------------------------------------------------------


def test_json_schema(iface: WorkflowInterface) -> None:
    schema = iface.to_json_schema()
    assert schema["type"] == "object"
    assert schema["additionalProperties"] is False
    assert schema["title"] == "Seamless texture"
    props = schema["properties"]
    assert props["prompt"] == {
        "type": "string",
        "title": "Prompt",
        "x-multiline": True,
        "default": "mossy cobblestone, top-down",
    }
    assert props["steps"]["type"] == "integer"
    assert (props["steps"]["minimum"], props["steps"]["maximum"]) == (1, 50)
    assert props["sampler"]["enum"] == ["euler", "dpmpp_2m"]
    assert props["seed"]["default"] == -1
    assert "random" in props["seed"]["description"]
    assert props["tile"]["type"] == "boolean"
    assert props["ref"]["type"] == "string" and "default" not in props["ref"]
    # The schema is plain JSON.
    json.dumps(schema)
