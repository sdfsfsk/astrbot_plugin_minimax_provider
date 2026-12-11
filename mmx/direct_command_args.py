# Adapted from piexian/astrbot_plugin_mmx_cli_tool (AGPL-3.0).
"""Parsers for direct ``/minimax_image`` and ``/minimax_video`` commands."""

from __future__ import annotations

import re
from dataclasses import dataclass
from types import EllipsisType

from .utils import split_command_tokens


class DirectCommandError(ValueError):
    """Raised when direct command arguments are invalid."""


@dataclass(frozen=True)
class ImageCommandArgs:
    prompt: str
    model: str | None = None
    aspect_ratio: str | None = None
    resolution: str | None = None
    n: int = 1
    seed: int | None = None
    width: int | None = None
    height: int | None = None
    prompt_optimizer: bool = True
    aigc_watermark: bool = False
    subject_ref: str | None = None
    reference_images: list[str] | EllipsisType = ...
    size: str | None = None
    area: str | None = None
    response_format: str = "url"


@dataclass(frozen=True)
class VideoCommandArgs:
    prompt: str
    model: str | None = None
    first_frame: str | None = None
    last_frame: str | None = None
    subject_image: str | None = None
    callback_url: str | None = None
    no_wait: bool = False
    poll_interval: int | None = None
    # V2 (MiniMax-H3)
    duration: int | None = None
    ratio: str | None = None
    reference_images: tuple[str, ...] = ()
    reference_videos: tuple[str, ...] = ()
    reference_audios: tuple[str, ...] = ()
    resolution: str | None = None


def parse_image_command(raw: str) -> ImageCommandArgs:
    values, positional = _parse_cli_args(
        raw,
        bool_flags={
            "--prompt-optimizer": "prompt_optimizer",
            "--promptOptimizer": "prompt_optimizer",
            "--aigc-watermark": "aigc_watermark",
            "--aigcWatermark": "aigc_watermark",
        },
        value_flags={
            "--prompt": "prompt",
            "--model": "model",
            "--aspect-ratio": "aspect_ratio",
            "--aspectRatio": "aspect_ratio",
            "--resolution": "resolution",
            "--n": "n",
            "--seed": "seed",
            "--width": "width",
            "--height": "height",
            "--subject-ref": "subject_ref",
            "--subjectRef": "subject_ref",
            "--reference-image": "reference_images",
            "--size": "size",
            "--area": "area",
            "--response-format": "response_format",
            "--responseFormat": "response_format",
        },
        optional_value_flags={"--subject-ref", "--subjectRef"},
        array_value_flags={"--reference-image"},
        unsupported={
            "--out": "AstrBot 会自动保存并发送图片，不支持 --out 指定服务器路径。",
            "--out-dir": "AstrBot 会自动保存并发送图片，不支持 --out-dir。",
            "--out-prefix": "AstrBot 会自动保存并发送图片，不支持 --out-prefix。",
        },
        usage=_image_usage(),
    )
    prompt = str(values.get("prompt") or " ".join(positional)).strip()
    if not prompt:
        raise DirectCommandError(_image_usage())
    values["prompt"] = prompt
    _coerce_ints(values, ("n", "seed", "width", "height"))
    if "subject_ref" in values and "reference_images" in values:
        raise DirectCommandError("--subject-ref 和 --reference-image 不能同时使用")
    return ImageCommandArgs(**values)


def parse_video_command(raw: str) -> VideoCommandArgs:
    values, positional = _parse_cli_args(
        raw,
        bool_flags={"--no-wait": "no_wait", "--async": "no_wait"},
        value_flags={
            "--prompt": "prompt",
            "--model": "model",
            "--first-frame": "first_frame",
            "--firstFrame": "first_frame",
            "--last-frame": "last_frame",
            "--lastFrame": "last_frame",
            "--subject-image": "subject_image",
            "--subjectImage": "subject_image",
            "--callback-url": "callback_url",
            "--callbackUrl": "callback_url",
            "--poll-interval": "poll_interval",
            "--pollInterval": "poll_interval",
            "--duration": "duration",
            "--ratio": "ratio",
            "--resolution": "resolution",
        },
        optional_value_flags={
            "--first-frame",
            "--firstFrame",
            "--last-frame",
            "--lastFrame",
            "--subject-image",
            "--subjectImage",
        },
        unsupported={
            "--download": "AstrBot 会自动下载并发送视频，不支持 --download 指定服务器路径。",
        },
        usage=_video_usage(),
    )
    prompt = str(values.get("prompt") or " ".join(positional)).strip()
    if not prompt:
        raise DirectCommandError(_video_usage())
    values["prompt"] = prompt
    _coerce_ints(values, ("poll_interval", "duration"))
    args = VideoCommandArgs(**values)
    if args.subject_image and (args.first_frame or args.last_frame):
        raise DirectCommandError(
            "--subject-image 不能与 --first-frame/--last-frame 同时使用"
        )
    return args


def _parse_cli_args(
    raw: str,
    *,
    bool_flags: dict[str, str],
    value_flags: dict[str, str],
    unsupported: dict[str, str],
    usage: str,
    optional_value_flags: set[str] | None = None,
    array_value_flags: set[str] | None = None,
) -> tuple[dict[str, object], list[str]]:
    optional_value_flags = optional_value_flags or set()
    array_value_flags = array_value_flags or set()
    all_flags = [*bool_flags, *value_flags, *unsupported]
    if optional_value_flags:
        all_flags.extend(optional_value_flags)
    names = sorted(
        (flag.removeprefix("--") for flag in all_flags), key=len, reverse=True
    )
    pattern = re.compile(rf"(?<!\s)(--(?:{'|'.join(map(re.escape, names))})\b)")
    text = pattern.sub(r" \1", raw.strip())
    try:
        tokens = split_command_tokens(text)
    except ValueError as exc:
        raise DirectCommandError(f"参数解析失败: {exc}\n\n{usage}") from exc

    values: dict[str, object] = {}
    positional: list[str] = []
    index = 0
    while index < len(tokens):
        token = tokens[index]
        flag, inline_value = _split_inline_value(token)
        if not flag.startswith("--"):
            positional.append(token)
            index += 1
            continue
        if flag in unsupported:
            raise DirectCommandError(unsupported[flag])
        if flag in bool_flags:
            values[bool_flags[flag]] = (
                _parse_bool(inline_value) if inline_value else True
            )
            index += 1
            continue
        if flag not in value_flags:
            raise DirectCommandError(f"不支持的参数: {flag}\n\n{usage}")
        attr = value_flags[flag]
        if inline_value is None:
            parts: list[str] = []
            index += 1
            while index < len(tokens) and not tokens[index].startswith("--"):
                parts.append(tokens[index])
                index += 1
            if not parts:
                if flag in optional_value_flags:
                    values[attr] = ""
                    continue
                raise DirectCommandError(f"{flag} 需要一个值。\n\n{usage}")
            value = " ".join(parts)
        else:
            value = inline_value
            index += 1
        value = value.strip()
        if flag in array_value_flags:
            existing = values.get(attr)
            if isinstance(existing, list):
                existing.append(value)
            else:
                values[attr] = [value]
        else:
            values[attr] = value
    return values, positional


def _split_inline_value(token: str) -> tuple[str, str | None]:
    if token.startswith("--") and "=" in token:
        flag, value = token.split("=", 1)
        return flag, value
    return token, None


def _parse_bool(value: str) -> bool:
    normalized = value.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    raise DirectCommandError(f"布尔参数值无效: {value}")


def _coerce_ints(values: dict[str, object], names: tuple[str, ...]) -> None:
    for name in names:
        if name not in values:
            continue
        try:
            values[name] = int(str(values[name]))
        except ValueError as exc:
            raise DirectCommandError(f"{name} 必须是整数: {values[name]}") from exc


def _image_usage() -> str:
    return (
        "用法: /minimax_image <描述> [--model <模型>] [--resolution 2K] "
        "[--subject-ref [图片] 或可重复的 --reference-image <图片>]"
    )


def _video_usage() -> str:
    return (
        "用法: /minimax_video <描述> [--first-frame <图片>] [--last-frame <图片>] "
        "[--subject-image <图片>] [--model <模型>] [--duration <秒>] [--resolution <分辨率>] [--no-wait]"
    )
