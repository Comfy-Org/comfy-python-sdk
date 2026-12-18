"""Interface detection against real workflow templates.

The graphs in ``fixtures/interface/templates`` are templates ComfyUI ships,
converted to API format (see the README there). They cover text to image with
subgraphs, image editing with loaded images, audio, 3D and a Partner Node, so
detection is checked against graphs people actually start from rather than
only hand-written ones.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from comfy_sdk.integrations import WorkflowInterface

TEMPLATES = Path(__file__).parent / "fixtures" / "interface" / "templates"

#: template -> (input names, output (name, kind) pairs), in detection order.
EXPECTED: dict[str, tuple[list[str], list[tuple[str, str]]]] = {
    "3d_hunyuan3d-v2.1": (
        ["image", "ckpt_name", "batch_size", "seed", "steps", "cfg", "denoise"],
        [("mesh", "Mesh")],
    ),
    "api_bfl_flux3_image_edit": (["prompt", "seed", "image"], [("image", "Image")]),
    "audio_ace_step1_5_xl_base": (
        ["steps", "cfg", "denoise", "tags", "lyrics", "duration", "seconds", "batch_size"]
        + ["unet_name", "vae_name"],
        [("audio", "Audio")],
    ),
    "image_flux2_klein_image_edit_9b_distilled": (
        ["steps", "cfg", "batch_size", "unet_name", "vae_name", "seed", "prompt"]
        + ["image", "image_2"],
        [("image", "Image")],
    ),
    "image_flux2_text_to_image_9b": (
        ["steps", "cfg", "batch_size", "negative_prompt", "unet_name", "vae_name"]
        + ["seed", "prompt"],
        [("image", "Image")],
    ),
    "image_minimax_h3_t2i": (
        ["unet_name", "steps", "denoise", "vae_name", "prompt", "seed"]
        + ["turbo_lora_8_step_bypass_for_base_30_steps_lora_name", "batch_size"],
        [("image", "Image")],
    ),
    "image_moss_image_t2i": (
        ["unet_name", "vae_name", "negative_prompt", "batch_size", "seed", "steps", "cfg"]
        + ["denoise", "prompt"],
        [("image", "Image")],
    ),
}


def test_every_fixture_has_an_expectation() -> None:
    assert sorted(p.stem for p in TEMPLATES.glob("*.json")) == sorted(EXPECTED)


@pytest.mark.parametrize("name", sorted(EXPECTED))
def test_detection(name: str) -> None:
    graph = json.loads((TEMPLATES / f"{name}.json").read_text(encoding="utf-8"))
    iface = WorkflowInterface.detect(graph)
    want_inputs, want_outputs = EXPECTED[name]
    assert [i.name for i in iface.inputs] == want_inputs
    assert [(o.name, o.kind) for o in iface.outputs] == want_outputs
    # Every detected input points at a real widget holding a non-link value.
    for i in iface.inputs:
        assert i.input in graph[i.node_id]["inputs"]
    # The schema export works on every real graph.
    assert set(iface.to_json_schema()["properties"]) == set(want_inputs)


def test_custom_titles_name_inputs() -> None:
    graph = {
        "1": {
            "class_type": "UNETLoader",
            "_meta": {"title": "Load Diffusion Model"},
            "inputs": {"unet_name": "a.safetensors"},
        },
        "2": {"class_type": "CLIPTextEncode", "_meta": {"title": "Style"}, "inputs": {"text": "x"}},
        "3": {
            "class_type": "CheckpointLoaderSimple",
            "_meta": {"title": "Load Checkpoint"},
            "inputs": {"ckpt_name": "b.safetensors"},
        },
    }
    names = [i.name for i in WorkflowInterface.detect(graph).inputs]
    assert names == ["unet_name", "style", "ckpt_name"]


def test_display_names_make_title_checks_exact() -> None:
    # A class detection has never seen, whose default title shares no word
    # with its name: without a catalog the title reads as custom.
    graph = {
        "1": {
            "class_type": "AcmeSampler",
            "_meta": {"title": "Fancy Denoise"},
            "inputs": {"seed": 3},
        }
    }
    assert WorkflowInterface.detect(graph).inputs[0].label == "Fancy Denoise · seed"
    detected = WorkflowInterface.detect(graph, display_names={"AcmeSampler": "Fancy Denoise"})
    assert detected.inputs[0].label is None
