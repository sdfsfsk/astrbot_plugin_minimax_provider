# Adapted from piexian/astrbot_plugin_mmx_cli_tool (AGPL-3.0).
"""全员媒体指令的参数解析、聊天媒体提取与编排决策。

指令是既有 LLM 工具的薄包装：这里把「描述文本 + --flag 参数」解析成工具 kwargs，
从消息/引用链提取图片视频引用，并决定交给哪个工具执行；
不重复实现任何推理或校验逻辑，模型默认值、进度提示与成果直发全部沿用工具本身。
"""

from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING, Any

from ..mmx.utils import split_command_tokens

if TYPE_CHECKING:
    from astrbot.api.event import AstrMessageEvent


class CommandArgsError(ValueError):
    """指令参数错误：消息可直接回复给用户。"""


#: flag → (工具参数名, 类型)；类型 string/int/bool/list（list 逗号分隔）
IMAGE_FLAG_MAP: dict[str, tuple[str, str]] = {
    "--model": ("model", "string"),
    "--area": ("area", "string"),
    "--resolution": ("resolution", "string"),
    "--ratio": ("aspectRatio", "string"),
    "--aspect-ratio": ("aspectRatio", "string"),
    "--size": ("size", "string"),
    "--width": ("width", "int"),
    "--height": ("height", "int"),
    "--n": ("n", "int"),
    "--seed": ("seed", "int"),
    "--subject-ref": ("subjectRef", "string"),
    "--ref": ("referenceImages", "list"),
    "--reference-image": ("referenceImages", "list"),
    "--watermark": ("aigcWatermark", "bool"),
    "--no-watermark": ("aigcWatermark", "bool"),
    "--response-format": ("responseFormat", "string"),
    "--no-optimize": ("promptOptimizer", "bool"),
}

VIDEO_FLAG_MAP: dict[str, tuple[str, str]] = {
    "--model": ("model", "string"),
    "--first-frame": ("firstFrame", "string"),
    "--last-frame": ("lastFrame", "string"),
    "--subject-image": ("subjectImage", "string"),
    "--ref": ("referenceImages", "list"),
    "--reference-image": ("referenceImages", "list"),
    "--reference-video": ("referenceVideos", "list"),
    "--reference-audio": ("referenceAudios", "list"),
    "--duration": ("duration", "int"),
    "--resolution": ("resolution", "string"),
    "--ratio": ("ratio", "string"),
    "--no-wait": ("noWait", "bool"),
    "--poll-interval": ("pollInterval", "int"),
    "--callback-url": ("callbackUrl", "string"),
}

#: 出现在正文中的 http(s) 链接：仅匹配 RFC 3986 合法 ASCII 字符，
#: 中文/全角标点天然截断（URL 中的非 ASCII 字符应已百分号编码）；
#: 尾部 ASCII 标点再由 _URL_TRAILING 剥离。
URL_RE = re.compile(r"https?://[A-Za-z0-9\-._~:/?#\[\]@!$&()*+,;=%]+")
_URL_TRAILING = ".,;:!?。，；：！？、）)】」』>"
_VIDEO_EXT_RE = re.compile(r"\.(mp4|mov|webm|mkv|avi|m4v|flv|wmv)(?:[?#]|$)", re.I)


def _dedupe(values: list[str]) -> list[str]:
    return list(dict.fromkeys(v for v in values if v))


def is_video_url(url: str) -> bool:
    """按扩展名粗分视频链接（带查询参数也识别）；其余按图片处理。"""
    return bool(_VIDEO_EXT_RE.search(url))


def parse_media_args(
    raw: str, flag_map: dict[str, tuple[str, str]]
) -> tuple[str, dict[str, Any]]:
    """把指令尾部文本解析为 (prompt, 工具 kwargs)。

    - 非 flag 词按原顺序拼回 prompt（支持双引号包裹带空格参数）；
    - list 型 flag 可重复或逗号分隔，按序合并去重；
    - --watermark/--no-wait 为真开关，--no-watermark/--no-optimize 置 False；
    - 未知 flag、缺值、整数非法都抛 CommandArgsError。
    """
    try:
        tokens = split_command_tokens(raw)
    except ValueError as exc:
        raise CommandArgsError(f"指令参数解析失败（双引号需成对）: {exc}") from exc
    kwargs: dict[str, Any] = {}
    prompt_parts: list[str] = []
    i = 0
    while i < len(tokens):
        token = tokens[i]
        if not token.startswith("--"):
            prompt_parts.append(token)
            i += 1
            continue
        name, sep, inline = token.partition("=")
        spec = flag_map.get(name)
        if spec is None:
            raise CommandArgsError(
                f"未知参数 {name}，可用: {' '.join(sorted(flag_map))}"
            )
        key, kind = spec
        if kind == "bool":
            if sep:
                raise CommandArgsError(f"{name} 是开关参数，不接受取值")
            kwargs[key] = name not in ("--no-watermark", "--no-optimize")
            i += 1
            continue
        if sep:
            value = inline
            i += 1
        else:
            if i + 1 >= len(tokens) or tokens[i + 1].startswith("--"):
                raise CommandArgsError(f"{name} 缺少取值")
            value = tokens[i + 1]
            i += 2
        if not value:
            raise CommandArgsError(f"{name} 取值不能为空")
        if kind == "int":
            try:
                kwargs[key] = int(value)
            except ValueError as exc:
                raise CommandArgsError(f"{name} 需要整数，收到: {value}") from exc
        elif kind == "list":
            items = [part.strip() for part in value.split(",") if part.strip()]
            if not items:
                raise CommandArgsError(f"{name} 取值不能为空")
            merged = kwargs.setdefault(key, [])
            for item in items:
                if item not in merged:
                    merged.append(item)
        else:
            kwargs[key] = value
    return " ".join(prompt_parts).strip(), kwargs


def strip_media_urls(text: str) -> tuple[str, list[str]]:
    """从正文剥离 http(s) 链接，返回 (剩余描述, 按序去重的链接)。"""
    urls: list[str] = []
    for match in URL_RE.finditer(text):
        url = match.group(0).rstrip(_URL_TRAILING)
        if url not in urls:
            urls.append(url)
    cleaned = URL_RE.sub(" ", text)
    return re.sub(r"\s+", " ", cleaned).strip(), urls


def collect_media_refs(
    components: list, *, images: bool = True, videos: bool = False
) -> list[str]:
    """从消息组件（含引用链）按序提取去重的图片/视频引用。

    返回原始引用（URL / file:// / 本地路径 / base64://），
    统一交给 resolve_image 归一，不在这里做下载或转换。
    """
    from astrbot.core.message import components as Comp

    refs: list[str] = []
    seen: set[str] = set()

    def add(comp: Any) -> None:
        if images and isinstance(comp, Comp.Image):
            pass
        elif videos and isinstance(comp, Comp.Video):
            pass
        else:
            return
        ref = (
            getattr(comp, "url", "")
            or getattr(comp, "file", "")
            or getattr(comp, "path", "")
            or ""
        )
        if ref and ref not in seen:
            seen.add(ref)
            refs.append(ref)

    def walk(chain: Any) -> None:
        for comp in chain or []:
            add(comp)
            reply_chain = getattr(comp, "chain", None) if isinstance(comp, Comp.Reply) else None
            if reply_chain:
                walk(reply_chain)

    walk(components)
    return refs


async def resolve_message_media(
    refs: list[str],
    *,
    data_dir: str | None = None,
    extra_allowed_dirs: list[str] | None = None,
    allow_trusted_local_path: bool = True,
) -> list[str]:
    """把聊天媒体引用归一为工具可用输入（URL 原样 / 本地图转 data URI）。

    聊天附件是用户主动提供的素材，本地路径默认按可信处理；
    单条读取失败仅告警跳过，全部失败时抛 CommandArgsError，避免空参考误生成。
    """
    from astrbot.api import logger

    from ..mmx.utils import resolve_image

    resolved: list[str] = []
    for ref in refs:
        try:
            value = await resolve_image(
                ref,
                data_dir=data_dir,
                extra_allowed_dirs=extra_allowed_dirs,
                allow_trusted_local_path=allow_trusted_local_path,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[minimax] 读取聊天参考媒体失败: {exc}")
            continue
        if value not in resolved:
            resolved.append(value)
    if refs and not resolved:
        raise CommandArgsError(
            "检测到参考图片，但全部读取失败，已取消本次操作以避免误生成。"
        )
    return resolved


def plan_media_command(
    mode: str,
    prompt: str,
    kwargs: dict[str, Any],
    urls: list[str],
    chat_images: list[str],
    chat_videos: list[str],
) -> tuple[str, dict[str, Any]]:
    """决定指令交给哪个工具并组装最终 kwargs（纯函数，便于离线测试）。

    - image：有参考图（flag/正文 URL/聊天附图）自动转改图；--subject-ref 与参考图互斥；
    - edit_image：必须有参考图；
    - video：无显式帧参数时，图片 URL/附图依次作首帧、尾帧；视频链接作参考视频；
    - edit_video：按扩展名把 URL 分到参考视频/参考图，与聊天媒体合并，至少一项。

    chat_images 应传已归一的引用（URL 原样、本地图 data URI）；
    chat_videos 传原始引用，仅 http(s)/mm_file:// 可用作参考视频，
    本地视频无法被上游拉取，忽略并告警，全部不可用时给出明确提示。
    """
    from astrbot.api import logger

    from ..mmx.utils import is_url

    kwargs = dict(kwargs)
    kwargs["prompt"] = prompt
    usable_videos: list[str] = []
    skipped_videos = 0
    for ref in chat_videos:
        if is_url(ref) or ref.startswith("mm_file://"):
            usable_videos.append(ref)
        else:
            skipped_videos += 1
    if skipped_videos:
        logger.warning(
            f"[minimax] {skipped_videos} 个聊天本地视频无法直接用作参考视频，已忽略"
        )
    if mode == "image":
        refs = _dedupe(
            list(kwargs.pop("referenceImages", [])) + list(urls) + list(chat_images)
        )
        if refs and kwargs.get("subjectRef"):
            raise CommandArgsError("--subject-ref 与参考图不能同时使用")
        if refs:
            kwargs["referenceImages"] = refs
            return "minimax_edit_image", kwargs
        return "minimax_generate_image", kwargs
    if mode == "edit_image":
        refs = _dedupe(
            list(kwargs.pop("referenceImages", [])) + list(urls) + list(chat_images)
        )
        if not refs:
            raise CommandArgsError(
                "改图需要参考图：附带/引用图片，或在指令中给出图片 URL / --ref"
            )
        kwargs["referenceImages"] = refs
        return "minimax_edit_image", kwargs
    if mode == "video":
        img_urls = [u for u in urls if not is_video_url(u)]
        vid_urls = [u for u in urls if is_video_url(u)]
        explicit = any(
            k in kwargs
            for k in ("firstFrame", "lastFrame", "subjectImage", "referenceImages")
        )
        if not explicit:
            images = _dedupe(img_urls + list(chat_images))
            if images:
                kwargs.setdefault("firstFrame", images[0])
            if len(images) > 1:
                kwargs.setdefault("lastFrame", images[1])
        videos = _dedupe(
            list(kwargs.pop("referenceVideos", [])) + vid_urls + usable_videos
        )
        if videos:
            kwargs["referenceVideos"] = videos
        return "minimax_generate_video", kwargs
    if mode == "edit_video":
        vid_refs = _dedupe(
            list(kwargs.pop("referenceVideos", []))
            + [u for u in urls if is_video_url(u)]
            + usable_videos
        )
        img_refs = _dedupe(
            list(kwargs.pop("referenceImages", []))
            + [u for u in urls if not is_video_url(u)]
            + list(chat_images)
        )
        if not vid_refs and not img_refs:
            if skipped_videos:
                raise CommandArgsError(
                    "聊天中的本地视频无法直接用作参考视频：请提供 http(s) 视频链接"
                    "或 mm_file:// ID（--reference-video），或改用参考图片"
                )
            raise CommandArgsError(
                "改视频需要参考媒体：附带/引用图片或视频，或给出 URL / --reference-video / --ref"
            )
        if vid_refs:
            kwargs["referenceVideos"] = vid_refs
        if img_refs:
            kwargs["referenceImages"] = img_refs
        return "minimax_edit_video", kwargs
    raise CommandArgsError(f"未知媒体指令模式: {mode}")


def tool_payload(raw: str) -> dict | None:
    """解析工具返回：直发哨兵是纯文本返回 None，JSON dict 原样返回。"""
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def payload_reply_lines(payload: dict) -> list[str]:
    """把工具 JSON 结果转成指令回复文本行（错误优先，成功给兜底信息）。"""
    if not payload.get("ok"):
        lines = [f"❌ {payload.get('error') or '操作失败'}"]
        if payload.get("hint"):
            lines.append(str(payload["hint"]))
        return lines
    lines: list[str] = []
    if payload.get("message"):
        lines.append(str(payload["message"]))
    if payload.get("task_id"):
        lines.append(f"任务 ID: {payload['task_id']}")
    if payload.get("file_path"):
        lines.append(f"本地视频文件: {payload['file_path']}")
    elif payload.get("video_url"):
        lines.append(f"视频链接: {payload['video_url']}")
    urls = payload.get("image_urls") or []
    if urls and not payload.get("file_paths"):
        lines.append("远程图片链接: " + " ".join(str(u) for u in urls))
    if (
        payload.get("task_id")
        and not payload.get("file_path")
        and not payload.get("video_url")
        and payload.get("hint")
    ):
        lines.append(str(payload["hint"]))
    return lines or ["✅ 已完成。"]


def event_components(event: "AstrMessageEvent") -> list:
    """安全取消息组件列表（异常时视为空）。"""
    try:
        return list(event.get_messages() or [])
    except Exception:  # noqa: BLE001
        return []
