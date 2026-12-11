# Adapted from piexian/astrbot_plugin_mmx_cli_tool (AGPL-3.0).
"""MiniMax 图片生成与编辑 FunctionTool。"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import TYPE_CHECKING

from astrbot.api import logger
from astrbot.core.agent.tool import ToolExecResult

from ..mmx.apis.image import ImageAPI, _H3_MODELS
from .background import BackgroundMediaTool, MediaOperation
from .result import notify, send_local_outputs, tool_result

if TYPE_CHECKING:
    from astrbot.api.event import AstrMessageEvent
from .schema import array_param, boolean_param, integer_param, object_parameters, string_param


def _apply_image_defaults(
    kwargs: dict, api: ImageAPI, *, default_area: str, default_aspect_ratio: str
) -> dict:
    """LLM 未指定尺寸时套用配置默认档位。

    面积档位仅对 H3 图片模型生效（image-01 系列不支持 resolution）；
    显式 width/size 时不注入任何默认，避免与显式尺寸冲突。
    """
    overrides: dict = {}
    if kwargs.get("width") is not None or kwargs.get("size") is not None:
        return overrides
    effective_model = kwargs.get("model") or api._default_model
    if (
        kwargs.get("area") is None
        and kwargs.get("resolution") is None
        and effective_model in _H3_MODELS
        and default_area
    ):
        overrides["area"] = default_area
    if kwargs.get("aspectRatio") is None and default_aspect_ratio:
        overrides["aspectRatio"] = default_aspect_ratio
    return overrides


async def _save_image_result(
    api: ImageAPI, result: dict, cache_dir: str
) -> ToolExecResult:
    """归一化响应并下载到本地；下载失败时回退远程链接。"""
    data = result.get("data", {})
    image_urls = data.get("image_urls", [])
    resp: dict = {
        "ok": True,
        "image_urls": image_urls,
        "task_id": data.get("task_id", ""),
        "count": len(image_urls) + len(data.get("image_base64", [])),
    }
    failures = result.get("meta", {}).get("failed_items")
    if failures:
        resp["failed_items"] = failures
    # 先下载到 AstrBot 临时目录，失败才回退远程链接
    try:
        saved = await api.save(result, out_dir=cache_dir, prefix="mmx_image")
    except Exception as e:
        logger.warning(f"[minimax] 图片下载到本地失败，仅返回远程链接: {e}")
    else:
        if saved:
            resp["file_paths"] = saved
            resp["hint"] = (
                "图片已保存到本地。发送图片时必须使用 file_paths 中的本地路径，"
                "不要使用 image_urls 远程链接（接收端可能无法下载）。"
            )
    return tool_result(json.dumps(resp, ensure_ascii=False))


@dataclass
class GenerateImageTool(BackgroundMediaTool):
    """LLM 工具：调用 MiniMax 图片生成 API。"""

    def __init__(
        self,
        api: ImageAPI,
        cache_dir: str = ".",
        *,
        operation: MediaOperation,
        default_area: str = "",
        default_aspect_ratio: str = "",
    ):
        super().__init__(
            operation=operation,
            name="minimax_generate_image",
            description=(
                "Generate images from text with MiniMax (文生图). Supports H3 image models "
                "and image-01. To edit images the user provides, use minimax_edit_image instead. "
                "Generated images are downloaded to the local AstrBot temp directory; the result includes "
                "file_paths (local paths) and image_urls (remote URLs). Always send images via the local "
                "file_paths — do not pass the remote image_urls to sending tools."
            ),
            parameters=object_parameters(
                {
                    "prompt": string_param(
                        "Detailed image description in English or Chinese"
                    ),
                    "aspectRatio": string_param(
                        "Aspect ratio, e.g. 16:9. Open H3 also accepts auto; do not combine its explicit dimensions with an aspect ratio."
                    ),
                    "resolution": string_param(
                        "1K, 2K or 4K on Matrix or open H3. Do not combine with explicit dimensions."
                    ),
                    "area": string_param("Alias for resolution; provide only one."),
                    "size": string_param("Open H3: auto or WIDTHxHEIGHT, e.g. 2720x1536. Do not combine with width/height."),
                    "n": integer_param("Image count: open H3 1-10; Matrix and image-01 1-9."),
                    "seed": integer_param(
                        "Random seed for image-01 only."
                    ),
                    "width": integer_param(
                        "Set both width and height. Open H3: 655360-20000000 pixels, ratio 1:3 to 3:1. Image-01: 512-2048, multiple of 8."
                    ),
                    "height": integer_param(
                        "Custom height in pixels; see width for model limits."
                    ),
                    "promptOptimizer": boolean_param(
                        "Default true. H3 edits require true. H3 text-to-image with false needs explicit dimensions or a non-auto aspectRatio."
                    ),
                    "aigcWatermark": boolean_param(
                        "Embed a visible watermark (open-platform route)."
                    ),
                    "responseFormat": string_param(
                        "Response format: url (default) or base64."
                    ),
                    "model": string_param(
                        "Explicit models use the open platform. Omit for Matrix text-to-image when available, otherwise default_image_model. H3 edits require MiniMax-H3-Image or MiniMax-H3-Image-Highspeed, explicitly or as the configured default."
                    ),
                    "subjectRef": string_param(
                        "Image-01 character reference or H3 single-image edit. Accepts an image or type=character,image=...; conflicts with referenceImages."
                    ),
                    "referenceImages": array_param(
                        "H3 edit: 1-16 image references in Picture order. Omit for generation; empty is invalid. For dedicated image editing prefer minimax_edit_image.",
                        string_param("HTTP(S) URL, image data URI, mm_file:// ID or allowed local image path"),
                    ),
                },
                required=["prompt"],
            ),
        )
        self._api = api
        self._cache_dir = cache_dir
        self._default_area = default_area
        self._default_aspect_ratio = default_aspect_ratio

    async def _run(
        self, event: "AstrMessageEvent | None" = None, **kwargs
    ) -> ToolExecResult:
        prompt = kwargs.get("prompt", "")
        if not prompt:
            return tool_result(
                json.dumps(
                    {
                        "ok": False,
                        "error": "缺少 prompt 参数",
                        "hint": "请提供 prompt 参数描述想要生成的图片内容",
                        "example": {"prompt": "A cat in a spacesuit, digital art"},
                    },
                    ensure_ascii=False,
                )
            )

        try:
            unknown = kwargs.keys() - self.parameters["properties"].keys()
            if unknown:
                raise ValueError(f"不支持的图片参数: {', '.join(sorted(unknown))}")
            params = {
                **kwargs,
                **_apply_image_defaults(
                    kwargs,
                    self._api,
                    default_area=self._default_area,
                    default_aspect_ratio=self._default_aspect_ratio,
                ),
            }
            await notify(
                event,
                f"🎨 图片生成中（{params.get('model') or self._api._default_model or 'auto'}），"
                "一般需要 30 秒到 2 分钟，请稍等喵～",
            )
            result = await self._api.generate(
                prompt=prompt,
                model=params.get("model"),
                n=params.get("n", 1),
                aspect_ratio=params.get("aspectRatio"),
                area=params.get("area"),
                size=params.get("size"),
                resolution=params.get("resolution"),
                width=params.get("width"),
                height=params.get("height"),
                prompt_optimizer=params.get("promptOptimizer", True),
                aigc_watermark=params.get("aigcWatermark", False),
                response_format=params.get("responseFormat", "url"),
                subject_ref=params.get("subjectRef"),
                reference_images=params.get("referenceImages", ...),
                seed=params.get("seed"),
            )
        except Exception as e:
            logger.error(f"[minimax] 图片生成失败: {e}")
            return tool_result(
                json.dumps(
                    {"ok": False, "error": f"图片生成失败: {e}"}, ensure_ascii=False
                )
            )

        saved_result = await _save_image_result(self._api, result, self._cache_dir)
        if await send_local_outputs(event, saved_result):
            return tool_result(
                "图片已生成并直接发送给用户，无需在回复中描述图片内容或声称无法发送。"
            )
        return saved_result


@dataclass
class EditImageTool(BackgroundMediaTool):
    """LLM 工具：H3 参考图编辑（改图）。"""

    def __init__(
        self,
        api: ImageAPI,
        cache_dir: str = ".",
        *,
        operation: MediaOperation,
        default_area: str = "",
        default_aspect_ratio: str = "",
    ):
        super().__init__(
            operation=operation,
            name="minimax_edit_image",
            description=(
                "Edit existing images with MiniMax H3 image models (改图): restyle, modify or "
                "combine 1-16 reference images according to the prompt. Use this whenever the "
                "user provides images to edit, instead of minimax_generate_image. "
                "Requires an H3 image model (MiniMax-H3-Image or MiniMax-H3-Image-Highspeed); "
                "omit model to use the configured default. Edited images are downloaded locally; "
                "always send images via file_paths, never the remote image_urls."
            ),
            parameters=object_parameters(
                {
                    "prompt": string_param(
                        "Edit instruction describing the desired result, in English or Chinese"
                    ),
                    "referenceImages": array_param(
                        "1-16 images to edit, in Picture order. Required.",
                        string_param("HTTP(S) URL, image data URI, mm_file:// ID or allowed local image path"),
                    ),
                    "model": string_param(
                        "H3 image model override (MiniMax-H3-Image or MiniMax-H3-Image-Highspeed); omit for the configured default."
                    ),
                    "aspectRatio": string_param(
                        "Aspect ratio, e.g. 16:9 or auto. Do not combine with explicit dimensions."
                    ),
                    "resolution": string_param(
                        "1K, 2K or 4K. Do not combine with explicit dimensions."
                    ),
                    "area": string_param("Alias for resolution; provide only one."),
                    "size": string_param("auto or WIDTHxHEIGHT, e.g. 2720x1536. Do not combine with width/height."),
                    "width": integer_param(
                        "Set both width and height: 655360-20000000 pixels, ratio 1:3 to 3:1."
                    ),
                    "height": integer_param("Custom height in pixels; see width for limits."),
                    "n": integer_param("Edited image count: 1-10."),
                    "aigcWatermark": boolean_param("Embed a visible watermark."),
                    "responseFormat": string_param("Response format: url (default) or base64."),
                },
                required=["prompt", "referenceImages"],
            ),
        )
        self._api = api
        self._cache_dir = cache_dir
        self._default_area = default_area
        self._default_aspect_ratio = default_aspect_ratio

    async def _run(
        self, event: "AstrMessageEvent | None" = None, **kwargs
    ) -> ToolExecResult:
        prompt = kwargs.get("prompt", "")
        if not prompt:
            return tool_result(
                json.dumps(
                    {
                        "ok": False,
                        "error": "缺少 prompt 参数",
                        "hint": "请提供 prompt 参数描述想要的改图效果",
                        "example": {
                            "prompt": "把这张图改成水彩风格",
                            "referenceImages": ["https://example.com/photo.jpg"],
                        },
                    },
                    ensure_ascii=False,
                )
            )
        refs = kwargs.get("referenceImages")
        if not isinstance(refs, list) or not refs:
            return tool_result(
                json.dumps(
                    {
                        "ok": False,
                        "error": "缺少 referenceImages 参数",
                        "hint": "改图需要 1-16 张参考图（URL、data URI、mm_file:// 或允许的本地路径）",
                        "example": {
                            "prompt": "把这张图改成水彩风格",
                            "referenceImages": ["https://example.com/photo.jpg"],
                        },
                    },
                    ensure_ascii=False,
                )
            )
        effective_model = kwargs.get("model") or self._api._default_model
        if effective_model not in _H3_MODELS:
            return tool_result(
                json.dumps(
                    {
                        "ok": False,
                        "error": f"当前图片模型 {effective_model or '(未设置)'} 不支持参考图编辑",
                        "hint": "改图需要 H3 图片模型：请指定 model 为 MiniMax-H3-Image 或 "
                        "MiniMax-H3-Image-Highspeed，或用 /minimax_image_model 切换默认模型",
                    },
                    ensure_ascii=False,
                )
            )

        try:
            unknown = kwargs.keys() - self.parameters["properties"].keys()
            if unknown:
                raise ValueError(f"不支持的改图参数: {', '.join(sorted(unknown))}")
            params = {
                **kwargs,
                **_apply_image_defaults(
                    kwargs,
                    self._api,
                    default_area=self._default_area,
                    default_aspect_ratio=self._default_aspect_ratio,
                ),
            }
            await notify(
                event,
                f"🎨 图片编辑中（{effective_model}），一般需要 30 秒到 2 分钟，请稍等喵～",
            )
            result = await self._api.generate(
                prompt=prompt,
                model=params.get("model"),
                n=params.get("n", 1),
                aspect_ratio=params.get("aspectRatio"),
                area=params.get("area"),
                size=params.get("size"),
                resolution=params.get("resolution"),
                width=params.get("width"),
                height=params.get("height"),
                # H3 编辑必须开启提示词优化，不向 LLM 暴露该开关
                prompt_optimizer=True,
                aigc_watermark=params.get("aigcWatermark", False),
                response_format=params.get("responseFormat", "url"),
                reference_images=refs,
            )
        except Exception as e:
            logger.error(f"[minimax] 图片编辑失败: {e}")
            return tool_result(
                json.dumps(
                    {"ok": False, "error": f"图片编辑失败: {e}"}, ensure_ascii=False
                )
            )

        saved_result = await _save_image_result(self._api, result, self._cache_dir)
        if await send_local_outputs(event, saved_result):
            return tool_result(
                "图片已编辑并直接发送给用户，无需在回复中描述图片内容或声称无法发送。"
            )
        return saved_result
