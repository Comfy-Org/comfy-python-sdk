"""Router model interfaces pulled from Partner Nodes, against the stub server.

The fixtures are the two Partner Node definitions exactly as ComfyUI 0.47.5's
node catalog serves them. The stub serves them at ``/api/object_info``, the
catalog a Router session reads with its key.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from comfy_sdk import AsyncComfy, Comfy
from comfy_sdk.integrations import AsyncSession, Backend, Session
from comfy_sdk.integrations.partner import BINDINGS, build_body, interface_from_partner_node

NODES = Path(__file__).parent / "fixtures" / "partner_nodes"
ROUTER = Path(__file__).parent / "fixtures" / "router"


def _node(name: str) -> dict[str, Any]:
    data: dict[str, Any] = json.loads((NODES / f"{name}.json").read_text(encoding="utf-8"))
    return data


HAPPYWAN = _node("HappyWanReferenceToVideoApi")
BANANA = _node("GeminiNanoBanana3")


def _interface(model: str) -> Any:
    binding = BINDINGS[model]
    nodes = HAPPYWAN if binding.node in HAPPYWAN else BANANA
    return interface_from_partner_node(nodes[binding.node], binding)


# --- interface from the node -------------------------------------------------------------


def test_happywan_interface_comes_from_the_node() -> None:
    interface = _interface("wan/happywan")
    assert interface.origin == "partner_node"
    assert interface.display_name == "HappyWan Reference to Video"
    names = [i.name for i in interface.inputs]
    assert names == ["prompt", "resolution", "ratio", "duration", "audio", "watermark"]
    by = {i.name: i for i in interface.inputs}
    # What the raw schema missed: resolution is required and defaults to 720P.
    assert by["resolution"].hints["required"] and by["resolution"].default == "720P"
    assert by["duration"].options is not None and by["duration"].options[0] == "auto"
    assert by["duration"].default == "5" and by["ratio"].default == "adaptive"
    assert by["watermark"].hints.get("advanced")
    assert "seed" not in names  # only a re-run trigger in ComfyUI
    assert [(o.name, o.kind) for o in interface.outputs] == [
        ("video", "Video"),
        ("last_frame", "Image"),
    ]
    assert interface.hints["partner"]["skipped_inputs"] == [
        "reference_images",
        "reference_videos",
        "reference_audios",
    ]


def test_nano_banana_interface_keeps_the_nodes_branches() -> None:
    interface = _interface("vertexai/gemini-nano-banana-pro-3")
    by = {i.name: i for i in interface.inputs}
    assert by["resolution"].options == ("1K", "2K", "4K", "8K", "custom")
    assert by["aspect_ratio"].hints["visible_when"] == {"resolution": ["1K", "2K", "4K", "8K"]}
    assert by["width"].hints["visible_when"] == {"resolution": ["custom"]}
    assert (by["width"].min, by["width"].max, by["width"].step) == (512, 5632, 32)
    assert by["background"].options == ("auto", "opaque", "transparent")
    assert by["thinking_level"].default == "MEDIUM"
    assert [(o.name, o.kind) for o in interface.outputs] == [("images", "Image"), ("text", "Text")]


# --- the request the node would send ------------------------------------------------------------


def test_happywan_body_matches_the_node() -> None:
    interface = _interface("wan/happywan")
    values = {i.name: i.default for i in interface.inputs} | {"prompt": "a heroic corgi"}
    assert build_body(BINDINGS["wan/happywan"], values) == {
        "input": {"prompt": "a heroic corgi"},
        "parameters": {
            "reference_task_type": "auto",
            "resolution": "720P",
            "ratio": "adaptive",
            "duration": 5,
            "audio": True,
            "watermark": False,
        },
    }
    values["duration"] = "auto"
    body = build_body(BINDINGS["wan/happywan"], values)
    assert body["parameters"]["duration"] == -1


def test_nano_banana_body_matches_the_node() -> None:
    binding = BINDINGS["vertexai/gemini-nano-banana-pro-3"]
    base = {
        "prompt": "a heroic corgi",
        "resolution": "2K",
        "aspect_ratio": "16:9",
        "background": "transparent",
        "thinking_level": "HIGH",
        "response_modalities": "IMAGE+TEXT",
        "system_prompt": "",
    }
    body = build_body(binding, base)
    assert body["contents"] == [{"role": "user", "parts": [{"text": "a heroic corgi"}]}]
    assert body["generationConfig"] == {
        "imageConfig": {"imageSize": "2K", "aspectRatio": "16:9", "background": "TRANSPARENT"},
        "thinkingConfig": {"thinkingLevel": "HIGH"},
        "responseModalities": ["TEXT", "IMAGE"],
    }
    assert "systemInstruction" not in body
    custom = build_body(binding, base | {"resolution": "custom", "width": 2048, "height": 1024})
    assert custom["generationConfig"]["imageConfig"]["imageSize"] == "2048x1024"
    auto = build_body(binding, base | {"aspect_ratio": "auto"})
    assert "aspectRatio" not in auto["generationConfig"]["imageConfig"]


# --- through a Session: Router picked, manifest pulled from the node -----------------------------


def test_bind_model_pulls_the_interface_from_the_node_catalog(server: Any) -> None:
    server.state.object_info = {**HAPPYWAN, **BANANA}
    server.state.model_run_result = {
        "output": {
            "task_status": "SUCCEEDED",
            "video_url": f"{server.base_url}/api/v2/assets/v/content",
            "last_frame_url": f"{server.base_url}/api/v2/assets/f/content",
        },
        "request_id": "req-1",
    }
    with Comfy(api_key="key") as client:
        router = Session(client)
        happywan = router.bind_model("wan/happywan", source="auto")
        assert happywan.interface.origin == "partner_node"
        happywan.set("prompt", "a heroic corgi")
        happywan.set("duration", "5")
        run = router.run(happywan)
    sent = server.state.last_model_run_body
    assert sent["parameters"]["resolution"] == "720P"  # the node's default, sent
    assert sent["parameters"]["ratio"] == "adaptive"
    assert run.output("video").read() == server.state.content_bytes
    assert run.output("last_frame").kind == "Image"
    assert server.state.object_info_hits == 1


def test_nano_banana_results_take_the_nodes_output_names(server: Any) -> None:
    import base64

    server.state.object_info = {**BANANA}
    png = b"\x89PNG-corgi"
    server.state.model_run_result = {
        "candidates": [
            {
                "content": {
                    "parts": [
                        {"text": "A corgi."},
                        {
                            "inlineData": {
                                "mimeType": "image/png",
                                "data": base64.b64encode(png).decode(),
                            }
                        },
                    ]
                }
            }
        ]
    }
    with Comfy(api_key="key") as client:
        router = Session(client)
        banana = router.bind_model("vertexai/gemini-nano-banana-pro-3", source="auto")
        banana.update({"prompt": "a heroic corgi", "response_modalities": "IMAGE+TEXT"})
        run = router.run(banana)
    assert run.output("images").read() == png and run.output("text").text == "A corgi."


def test_falls_back_to_the_schema_when_the_node_is_missing(server: Any) -> None:
    server.state.object_info = {**HAPPYWAN}  # like Cloud today: no Nano Banana 3 node
    server.state.schema_models.add("vertexai/gemini-nano-banana-pro-3")
    server.state.schema_document = json.loads(
        (ROUTER / "gemini_nano_banana_pro_3.json").read_text(encoding="utf-8")
    )
    with Comfy(api_key="key") as client:
        router = Session(client)
        banana = router.bind_model("vertexai/gemini-nano-banana-pro-3", source="auto")
        assert banana.interface.origin == "model_schema"
        assert banana.interface.hints["router"]["partner_fallback"] == (
            "GeminiNanoBanana3 not in the catalog"
        )
        with pytest.raises(LookupError, match="isn't in this backend's node catalog"):
            router.bind_model("vertexai/gemini-nano-banana-pro-3", source="partner_node")
        with pytest.raises(ValueError, match="source must be"):
            router.bind_model("wan/happywan", source="nope")


def test_source_schema_skips_the_catalog(server: Any) -> None:
    server.state.object_info = {**HAPPYWAN}  # the node is there, and still not read
    server.state.schema_models.add("wan/happywan")
    server.state.schema_document = json.loads((ROUTER / "wan_happywan.json").read_text("utf-8"))
    with Comfy(api_key="key") as client:
        model = Session(client).bind_model("wan/happywan", source="schema")
    assert model.interface.origin == "model_schema" and model.binding is None
    assert "partner_fallback" not in model.interface.hints["router"]  # nothing fell back
    assert server.state.object_info_hits == 0


async def test_async_bind_from_the_node(server: Any) -> None:
    server.state.object_info = {**HAPPYWAN}
    async with AsyncComfy(api_key="key") as client:
        model = await AsyncSession(client).bind_model("wan/happywan", source="auto")
    assert model.interface.origin == "partner_node" and model.binding is not None


def test_the_schema_is_the_default_source(server: Any) -> None:
    server.state.object_info = {**HAPPYWAN}
    server.state.schema_models.add("wan/happywan")
    server.state.schema_document = json.loads((ROUTER / "wan_happywan.json").read_text("utf-8"))
    with Comfy(api_key="key") as client:
        model = Session(client).bind_model("wan/happywan")
    assert model.interface.origin == "model_schema" and model.binding is None
    assert server.state.object_info_hits == 0


def test_a_custom_router_profile_keeps_its_key_off_cloud(server: Any) -> None:
    server.state.object_info = {**HAPPYWAN, **BANANA}
    server.state.schema_models.add("wan/happywan")
    server.state.schema_document = json.loads((ROUTER / "wan_happywan.json").read_text("utf-8"))
    custom = Backend.router(api_key="router-only-key", base_url=server.base_url, name="mine")
    with Session(custom) as router:
        model = router.bind_model("wan/happywan", source="auto")
        assert model.interface.origin == "model_schema"
        with pytest.raises(LookupError, match="custom Router"):
            router.bind_model("wan/happywan", source="partner_node")
    assert server.state.object_info_hits == 0
