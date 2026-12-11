"""改图/改视频工具、默认档位注入与九工具注册的离线测试。

直接调用工具 _run（BackgroundMediaTool 的后台包装在 call 中，测试无需 context）；
API 层用 AsyncMock 打桩，不发起任何网络请求。
"""

from __future__ import annotations

import json
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

from astrbot_plugin_minimax_provider.mmx.apis.image import ImageAPI
from astrbot_plugin_minimax_provider.mmx.apis.video import VideoAPI
from astrbot_plugin_minimax_provider.mmx.client import MiniMaxClient
from astrbot_plugin_minimax_provider.tools import (
    CheckQuotaTool,
    DownloadVideoTool,
    EditImageTool,
    EditVideoTool,
    GenerateImageTool,
    GenerateVideoTool,
    QueryVideoTaskTool,
    WaitVideoTaskTool,
    WebSearchTool,
    validate_tool_schema,
)
from astrbot_plugin_minimax_provider.tools.image_tools import _apply_image_defaults


@contextmanager
def _noop_operation():
    yield


def _image_api(default_model: str = "MiniMax-H3-Image") -> ImageAPI:
    return ImageAPI(MiniMaxClient(api_key="test-key", region="cn"), default_model=default_model)


def _video_api(default_model: str = "MiniMax-H3") -> VideoAPI:
    return VideoAPI(MiniMaxClient(api_key="test-key", region="cn"), default_model=default_model)


def _image_stub_result() -> dict:
    return {
        "data": {"image_urls": ["https://example.com/out.png"], "image_base64": []},
        "meta": {"route": "open", "model": "MiniMax-H3-Image", "failed_items": []},
    }


def _edit_image_tool(api=None, **kwargs) -> EditImageTool:
    return EditImageTool(
        api or _image_api(), cache_dir=".", operation=_noop_operation, **kwargs
    )


def _edit_video_tool(api=None) -> EditVideoTool:
    return EditVideoTool(api or _video_api(), data_dir=".", operation=_noop_operation)


def _payload(raw: str) -> dict:
    return json.loads(raw)


# ---------- _apply_image_defaults ----------


def test_defaults_fill_area_for_h3_default_model():
    overrides = _apply_image_defaults(
        {"prompt": "猫"}, _image_api(), default_area="2K", default_aspect_ratio="16:9"
    )
    assert overrides == {"area": "2K", "aspectRatio": "16:9"}


def test_defaults_fill_area_for_explicit_h3_model():
    overrides = _apply_image_defaults(
        {"prompt": "猫", "model": "MiniMax-H3-Image-Highspeed"},
        _image_api(default_model="image-01"),
        default_area="4K",
        default_aspect_ratio="",
    )
    assert overrides == {"area": "4K"}


def test_defaults_skip_area_for_non_h3_model():
    overrides = _apply_image_defaults(
        {"prompt": "猫"}, _image_api(default_model="image-01"),
        default_area="2K", default_aspect_ratio="16:9",
    )
    assert overrides == {"aspectRatio": "16:9"}


def test_defaults_skip_when_explicit_width():
    overrides = _apply_image_defaults(
        {"prompt": "猫", "width": 1024, "height": 1024}, _image_api(),
        default_area="2K", default_aspect_ratio="16:9",
    )
    assert overrides == {}


def test_defaults_skip_when_explicit_size():
    overrides = _apply_image_defaults(
        {"prompt": "猫", "size": "2720x1536"}, _image_api(),
        default_area="2K", default_aspect_ratio="16:9",
    )
    assert overrides == {}


def test_defaults_respect_explicit_area_and_ratio():
    overrides = _apply_image_defaults(
        {"prompt": "猫", "area": "1K", "aspectRatio": "9:16"}, _image_api(),
        default_area="2K", default_aspect_ratio="16:9",
    )
    assert overrides == {}


def test_defaults_respect_explicit_resolution():
    overrides = _apply_image_defaults(
        {"prompt": "猫", "resolution": "4K"}, _image_api(),
        default_area="2K", default_aspect_ratio="",
    )
    assert overrides == {}


# ---------- GenerateImageTool 默认注入 ----------


async def test_generate_image_tool_applies_config_defaults():
    api = _image_api()
    api.generate = AsyncMock(return_value=_image_stub_result())
    api.save = AsyncMock(return_value=["/tmp/mmx_image_0.png"])
    tool = GenerateImageTool(
        api, cache_dir=".", operation=_noop_operation,
        default_area="2K", default_aspect_ratio="16:9",
    )
    resp = _payload(await tool._run(prompt="月光下的猫"))
    assert resp["ok"] is True
    assert resp["file_paths"] == ["/tmp/mmx_image_0.png"]
    kwargs = api.generate.await_args.kwargs
    assert kwargs["area"] == "2K"
    assert kwargs["aspect_ratio"] == "16:9"


# ---------- EditImageTool ----------


async def test_edit_image_missing_prompt():
    resp = _payload(await _edit_image_tool()._run(referenceImages=["https://example.com/a.jpg"]))
    assert resp["ok"] is False
    assert "prompt" in resp["error"]


async def test_edit_image_missing_references():
    resp = _payload(await _edit_image_tool()._run(prompt="改成水彩"))
    assert resp["ok"] is False
    assert "referenceImages" in resp["error"]


async def test_edit_image_empty_references():
    resp = _payload(await _edit_image_tool()._run(prompt="改成水彩", referenceImages=[]))
    assert resp["ok"] is False
    assert "referenceImages" in resp["error"]


async def test_edit_image_non_list_references():
    resp = _payload(
        await _edit_image_tool()._run(prompt="改成水彩", referenceImages="https://example.com/a.jpg")
    )
    assert resp["ok"] is False
    assert "referenceImages" in resp["error"]


async def test_edit_image_rejects_non_h3_default():
    resp = _payload(
        await _edit_image_tool(_image_api(default_model="image-01"))._run(
            prompt="改成水彩", referenceImages=["https://example.com/a.jpg"]
        )
    )
    assert resp["ok"] is False
    assert "H3" in resp["hint"]


async def test_edit_image_explicit_h3_model_overrides_default():
    api = _image_api(default_model="image-01")
    api.generate = AsyncMock(return_value=_image_stub_result())
    api.save = AsyncMock(return_value=["/tmp/mmx_image_0.png"])
    resp = _payload(
        await _edit_image_tool(api)._run(
            prompt="改成水彩",
            referenceImages=["https://example.com/a.jpg"],
            model="MiniMax-H3-Image",
        )
    )
    assert resp["ok"] is True
    kwargs = api.generate.await_args.kwargs
    assert kwargs["model"] == "MiniMax-H3-Image"
    assert kwargs["prompt_optimizer"] is True
    assert kwargs["reference_images"] == ["https://example.com/a.jpg"]


async def test_edit_image_success_forces_prompt_optimizer_and_defaults():
    api = _image_api()
    api.generate = AsyncMock(return_value=_image_stub_result())
    api.save = AsyncMock(return_value=["/tmp/mmx_image_0.png"])
    tool = _edit_image_tool(api, default_area="2K", default_aspect_ratio="16:9")
    resp = _payload(
        await tool._run(prompt="改成水彩", referenceImages=["https://example.com/a.jpg"])
    )
    assert resp["ok"] is True
    assert resp["file_paths"] == ["/tmp/mmx_image_0.png"]
    kwargs = api.generate.await_args.kwargs
    assert kwargs["prompt_optimizer"] is True
    assert kwargs["reference_images"] == ["https://example.com/a.jpg"]
    assert kwargs["area"] == "2K"
    assert kwargs["aspect_ratio"] == "16:9"


async def test_edit_image_rejects_unknown_parameter():
    api = _image_api()
    api.generate = AsyncMock()
    resp = _payload(
        await _edit_image_tool(api)._run(
            prompt="改成水彩", referenceImages=["https://example.com/a.jpg"], bogus=1
        )
    )
    assert resp["ok"] is False
    assert "bogus" in resp["error"]
    api.generate.assert_not_awaited()


# ---------- EditVideoTool ----------


async def test_edit_video_missing_prompt():
    resp = _payload(
        await _edit_video_tool()._run(referenceVideos=["https://example.com/clip.mp4"])
    )
    assert resp["ok"] is False
    assert "prompt" in resp["error"]


async def test_edit_video_missing_reference_media():
    resp = _payload(await _edit_video_tool()._run(prompt="改成水彩动画"))
    assert resp["ok"] is False
    assert "参考媒体" in resp["error"]


async def test_edit_video_rejects_non_h3_model():
    resp = _payload(
        await _edit_video_tool(_video_api(default_model="MiniMax-Hailuo-2.3"))._run(
            prompt="改成水彩动画", referenceVideos=["https://example.com/clip.mp4"]
        )
    )
    assert resp["ok"] is False
    assert "H3" in resp["hint"]


async def test_edit_video_nowait_returns_task():
    api = _video_api()
    api.generate = AsyncMock(return_value={"task_id": "task_1", "status": "Processing"})
    resp = _payload(
        await _edit_video_tool(api)._run(
            prompt="改成水彩动画",
            referenceVideos=["https://example.com/clip.mp4"],
            noWait=True,
        )
    )
    assert resp["ok"] is True
    assert resp["task_id"] == "task_1"
    assert resp["model"] == "MiniMax-H3"
    kwargs = api.generate.await_args.kwargs
    assert kwargs["reference_videos"] == ["https://example.com/clip.mp4"]


async def test_edit_video_resolves_reference_images():
    api = _video_api()
    api.generate = AsyncMock(return_value={"task_id": "task_2", "status": "Processing"})
    resp = _payload(
        await _edit_video_tool(api)._run(
            prompt="让这张图动起来",
            referenceImages=["https://example.com/a.jpg"],
            noWait=True,
        )
    )
    assert resp["ok"] is True
    kwargs = api.generate.await_args.kwargs
    assert kwargs["reference_images"] == ["https://example.com/a.jpg"]


async def test_edit_video_rejects_too_many_videos():
    api = _video_api()
    api.generate = AsyncMock()
    urls = [f"https://example.com/{i}.mp4" for i in range(4)]
    resp = _payload(await _edit_video_tool(api)._run(prompt="改视频", referenceVideos=urls))
    assert resp["ok"] is False
    assert "最多支持 3 项" in resp["error"]
    api.generate.assert_not_awaited()


async def test_edit_video_rejects_non_bool_nowait():
    resp = _payload(
        await _edit_video_tool()._run(
            prompt="改视频", referenceVideos=["https://example.com/clip.mp4"], noWait="yes"
        )
    )
    assert resp["ok"] is False
    assert "noWait" in resp["error"]


# ---------- 九工具注册一致性 ----------


def test_all_nine_tools_unique_names_and_valid_schemas():
    image_api = _image_api()
    video_api = _video_api()
    stub = SimpleNamespace()
    tools = [
        GenerateImageTool(image_api, operation=_noop_operation),
        EditImageTool(image_api, operation=_noop_operation),
        GenerateVideoTool(video_api, operation=_noop_operation),
        EditVideoTool(video_api, operation=_noop_operation),
        QueryVideoTaskTool(video_api),
        WaitVideoTaskTool(video_api, 5, 600, ".", operation=_noop_operation),
        DownloadVideoTool(video_api),
        WebSearchTool(stub),
        CheckQuotaTool(stub),
    ]
    names = [t.name for t in tools]
    assert names == [
        "minimax_generate_image",
        "minimax_edit_image",
        "minimax_generate_video",
        "minimax_edit_video",
        "minimax_video_task_get",
        "minimax_video_task_wait",
        "minimax_video_download",
        "minimax_web_search",
        "minimax_check_quota",
    ]
    assert len(set(names)) == len(names)
    for tool in tools:
        validate_tool_schema(tool.parameters)
    for tool in (tools[0], tools[1], tools[2], tools[3], tools[5]):
        assert tool.is_background_task is True
    assert _edit_image_tool().parameters["required"] == ["prompt", "referenceImages"]
    assert _edit_video_tool().parameters["required"] == ["prompt"]