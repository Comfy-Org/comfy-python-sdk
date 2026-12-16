"""Router models with an interface, from real published schemas, against the stub.

The two fixtures are the schemas Comfy Router publishes for ``bfl/flux-2-pro``
(a flat input) and ``vertexai/gemini-nano-banana-pro-3`` (Gemini's nested
``contents`` input), saved unchanged.
"""

from __future__ import annotations

import base64
import json
import random
from pathlib import Path
from typing import Any

import pytest

from comfy_sdk.integrations import (
    AsyncSession,
    Backend,
    BoundModel,
    BoundWorkflow,
    InvalidInputValue,
    InvalidInterface,
    ModelOutput,
    Session,
    SpendNotAllowed,
    UnknownInput,
    WorkflowInterface,
)
from comfy_sdk.integrations.model import extract_outputs

ROUTER = Path(__file__).parent / "fixtures" / "router"
FLUX = json.loads((ROUTER / "flux_2_pro.json").read_text(encoding="utf-8"))
GEMINI = json.loads((ROUTER / "gemini_nano_banana_pro_3.json").read_text(encoding="utf-8"))
PNG = b"\x89PNG\r\n\x1a\n-corgi-bytes"


def _router(server: Any) -> Backend:
    return Backend.router(api_key="router-key", base_url=server.base_url)


# --- detection from the schema ------------------------------------------------------


def test_flat_schema_maps_property_by_property() -> None:
    interface = WorkflowInterface.from_model_schema(FLUX)
    assert interface.origin == "model_schema"
    assert interface.hints["router"]["model"] == "bfl/flux-2-pro"
    assert interface.hints["router"]["output_family"] == "bfl"
    by_name = {i.name: i for i in interface.inputs}
    assert interface.inputs[0].name == "prompt"  # required first
    assert by_name["prompt"].type == "Text" and by_name["prompt"].hints["required"]
    assert (by_name["width"].type, by_name["width"].min, by_name["width"].max) == (
        "Int",
        256.0,
        2048.0,
    )
    assert by_name["width"].default == 1024
    assert by_name["output_format"].type == "Enum"
    assert by_name["output_format"].options == ("jpeg", "png")
    assert by_name["seed"].type == "Seed"
    assert by_name["prompt_upsampling"].type == "Bool"
    assert by_name["input_image"].type == "File"
    assert by_name["input_image"].hints["encoding"] == "base64"
    assert [(o.name, o.kind) for o in interface.outputs] == [("image", "Image")]


def test_gemini_schema_gets_a_flat_face() -> None:
    interface = WorkflowInterface.from_model_schema(GEMINI)
    names = [i.name for i in interface.inputs]
    assert names == ["prompt", "image", "aspect_ratio", "image_size", "background"]
    # Read from the schema's imageConfig, with no invented default.
    aspect = interface.input("aspect_ratio")
    assert aspect.options is not None and "21:9" in aspect.options and "8:1" in aspect.options
    assert aspect.default is None
    assert [o.name for o in interface.outputs] == ["image", "text"]
    assert interface.hints["router"]["input_family"] == "gemini"


def test_gemini_image_size_is_a_named_size_or_an_exact_size() -> None:
    model = BoundModel.from_schema(GEMINI)
    assert model.interface.input("image_size").hints["choices"] == ["1K", "2K", "4K", "8K"]
    model.set("image_size", "2K")
    model.set("image_size", "1536x1024")
    with pytest.raises(InvalidInputValue, match="must match"):
        model.set("image_size", "3K")


def test_gemini_body_sends_only_the_image_config_that_was_set() -> None:
    model = BoundModel.from_schema(GEMINI)
    model.set("prompt", "a corgi")
    assert "imageConfig" not in model.body()[0]["generationConfig"]
    model.update({"aspect_ratio": "16:9", "image_size": "2K"})
    config = model.body()[0]["generationConfig"]["imageConfig"]
    assert config == {"aspectRatio": "16:9", "imageSize": "2K"}


def test_all_of_refinements_win_over_the_shared_base() -> None:
    doc = {
        "components": {"schemas": {"Base": {"properties": {"size": {"type": "string"}},
                                            "required": ["a"]}}},
        "x": {"allOf": [{"$ref": "#/components/schemas/Base"},
                        {"properties": {"size": {"enum": ["S", "M"]}}, "required": ["b"]}]},
    }  # fmt: skip
    from comfy_sdk.integrations.model import _resolve

    merged = _resolve(doc, doc["x"])
    assert merged["properties"]["size"] == {"type": "string", "enum": ["S", "M"]}
    assert merged["required"] == ["a", "b"]


def test_happywan_duration_excludes_zero_and_one() -> None:
    happywan = json.loads((ROUTER / "wan_happywan.json").read_text(encoding="utf-8"))
    model = BoundModel.from_schema(happywan)
    assert model.interface.input("resolution").hints.get("required") is True
    for ok in (-1, 2, 45):
        model.set("duration", ok)
    for bad in (0, 1):
        with pytest.raises(InvalidInputValue, match="not allowed"):
            model.set("duration", bad)
    with pytest.raises(InvalidInputValue):
        model.set("duration", 46)


def test_same_ux_as_a_workflow() -> None:
    """set / get / update / problems / to_json_schema behave as on BoundWorkflow."""
    model = BoundModel.from_schema(FLUX)
    with pytest.raises(UnknownInput):
        model.set("promt", "x")
    with pytest.raises(InvalidInputValue):
        model.set("width", 9999)  # above the schema's maximum
    with pytest.raises(InvalidInputValue):
        model.set("output_format", "gif")
    assert model.problems() == ["input 'prompt' is required"]
    with pytest.raises(InvalidInterface):
        model.validate()
    model.update({"prompt": "a heroic corgi", "width": 768})
    assert model.get("width") == 768 and model.get("height") == 1024
    assert model.problems() == []
    schema = model.interface.to_json_schema()
    assert "prompt" in schema["properties"]


def test_flat_body_sends_only_what_was_set() -> None:
    model = BoundModel.from_schema(FLUX)
    model.set("prompt", "a heroic corgi")
    model.set("seed", -1)
    body, used = model.body(rng=random.Random(7))
    assert set(body) == {"prompt", "seed"} and body["seed"] >= 0
    assert used["seed"] == body["seed"]


def test_file_inputs_are_sent_as_base64(tmp_path: Path) -> None:
    image = tmp_path / "ref.png"
    image.write_bytes(PNG)
    model = BoundModel.from_schema(FLUX)
    model.update({"prompt": "x", "input_image": str(image)})
    body, used = model.body()
    assert base64.b64decode(body["input_image"]) == PNG
    assert used["input_image"] == str(image)  # the path is recorded, not the bytes
    model.set("input_image", str(tmp_path / "missing.png"))
    assert any("no file" in p for p in model.problems())


def test_gemini_body(tmp_path: Path) -> None:
    image = tmp_path / "ref.png"
    image.write_bytes(PNG)
    model = BoundModel.from_schema(GEMINI)
    model.update({"prompt": "a heroic corgi", "aspect_ratio": "16:9", "image": str(image)})
    body, _ = model.body()
    parts = body["contents"][0]["parts"]
    assert parts[0] == {"text": "a heroic corgi"}
    assert parts[1]["inlineData"]["mimeType"] == "image/png"
    assert base64.b64decode(parts[1]["inlineData"]["data"]) == PNG
    assert body["generationConfig"] == {
        "responseModalities": ["IMAGE"],
        "imageConfig": {"aspectRatio": "16:9"},
    }


# --- reading results ------------------------------------------------------------------


def test_extract_bfl_and_gemini_outputs() -> None:
    bfl = {"id": "t1", "status": "Ready", "result": {"sample": "https://x.invalid/a.png?sig=1"}}
    [out] = extract_outputs("bfl", bfl)
    assert (out.name, out.kind, out.url, out.content_type) == (
        "image",
        "Image",
        "https://x.invalid/a.png?sig=1",
        "image/png",
    )
    gemini = {
        "candidates": [
            {
                "content": {
                    "parts": [
                        {"text": "thinking", "thought": True},
                        {"text": "Here is your corgi."},
                        {
                            "inlineData": {
                                "mimeType": "image/png",
                                "data": base64.b64encode(PNG).decode(),
                            }
                        },
                        {
                            "fileData": {
                                "mimeType": "image/jpeg",
                                "fileUri": "https://x.invalid/b.jpg",
                            }
                        },
                    ]
                }
            }
        ]
    }
    outs = extract_outputs("gemini", gemini)
    assert [(o.name, o.kind) for o in outs] == [
        ("text", "Text"),
        ("image", "Image"),
        ("image", "Image"),
    ]
    assert outs[0].text == "Here is your corgi." and outs[1].read() == PNG
    assert outs[2].url == "https://x.invalid/b.jpg"
    assert extract_outputs("unknown", {"anything": 1}) == []


def test_model_output_downloads_without_credentials(server: Any, tmp_path: Path) -> None:
    out = ModelOutput(
        "image", "Image", "image/png", url=f"{server.base_url}/api/v2/assets/a/content"
    )
    target = out.to_file(tmp_path / "corgi.png")
    assert target.read_bytes() == server.state.content_bytes
    assert server.state.last_auth_header == ""  # the URL authorizes itself


# --- running through a Session --------------------------------------------------------------


def test_bind_and_run_flux(server: Any) -> None:
    server.state.schema_document = FLUX
    server.state.model_run_result = {
        "id": "task-1",
        "status": "Ready",
        "result": {"sample": f"{server.base_url}/api/v2/assets/a/content", "seed": 5},
    }
    with Session(_router(server)) as router:
        model = router.bind_model("bfl/flux-2-pro")
        model.set("prompt", "a heroic corgi")
        model.set("seed", 5)
        run = router.run(model)
    assert server.state.last_model_run_body == {"prompt": "a heroic corgi", "seed": 5}
    assert server.state.last_model_run_model == "flux-2-pro"
    assert run.request_id == "task-1" and run.inputs == {"prompt": "a heroic corgi", "seed": 5}
    assert run.output("image").read() == server.state.content_bytes
    with pytest.raises(LookupError, match=r"\.response"):
        run.output("video")
    record = run.provenance("image")
    assert record["model"] == "bfl/flux-2-pro" and record["output_name"] == "image"
    assert record["backend"]["kind"] == "router" and "router-key" not in json.dumps(record)


def test_run_gemini(server: Any) -> None:
    server.state.schema_models.add("vertexai/gemini-nano-banana-pro-3")
    server.state.schema_document = GEMINI
    server.state.model_run_result = {
        "responseId": "r-9",
        "candidates": [
            {
                "content": {
                    "parts": [
                        {
                            "inlineData": {
                                "mimeType": "image/png",
                                "data": base64.b64encode(PNG).decode(),
                            }
                        }
                    ]
                }
            }
        ],
    }
    with Session(_router(server)) as router:
        model = router.bind_model("vertexai/gemini-nano-banana-pro-3")
        model.set("prompt", "a heroic corgi")
        run = router.run(model)
    assert run.output("image").read() == PNG and run.request_id == "r-9"
    assert server.state.last_model_run_body["contents"][0]["parts"] == [{"text": "a heroic corgi"}]


def test_models_need_a_router_session_and_workflows_refuse_it(server: Any) -> None:
    model = BoundModel.from_schema(FLUX)
    model.set("prompt", "x")
    with Session(Backend.deployment(server.base_url, api_key="k")) as cloud:
        with pytest.raises(ValueError, match="Router session"):
            cloud.run(model)
        with pytest.raises(ValueError, match="Router session"):
            cloud.bind_model("bfl/flux-2-pro")
    wf = BoundWorkflow.from_file(Path(__file__).parent / "fixtures/interface/txt2img_api.json")
    with Session(_router(server)) as router, pytest.raises(ValueError, match="bind_model"):
        router.run(wf)


def test_spend_guard_refuses_model_runs(server: Any) -> None:
    model = BoundModel.from_schema(FLUX)
    model.set("prompt", "x")
    with Session(_router(server), allow_spend=False) as router:
        with pytest.raises(SpendNotAllowed, match="Router model runs"):
            router.run(model)
    assert server.state.last_model_run_body is None


async def test_async_bind_and_run(server: Any) -> None:
    server.state.schema_document = FLUX
    server.state.model_run_result = {"id": "t", "result": {"sample": "https://x.invalid/a.jpg"}}
    async with AsyncSession(_router(server)) as router:
        model = await router.bind_model("bfl/flux-2-pro")
        model.set("prompt", "a heroic corgi")
        run = await router.run(model)
    assert run.output("image").url == "https://x.invalid/a.jpg"


def test_a_model_without_a_published_schema_says_so() -> None:
    doc = {
        "x-comfy-router-model-id": "fal/fal-nano-banana-pro",
        "x-comfy-input-schema-authored": False,
        "paths": {
            "/v2/models/fal/fal-nano-banana-pro": {
                "post": {
                    "requestBody": {
                        "content": {
                            "application/json": {
                                "schema": {"type": "object", "additionalProperties": True}
                            }
                        }
                    }
                }
            }
        },
    }
    model = BoundModel.from_schema(doc)
    assert model.interface.inputs == () and not model.schema_authored
    assert "hasn't published an input schema" in model.problems()[0]
    with pytest.raises(InvalidInterface):
        model.body()
