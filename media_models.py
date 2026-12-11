"""从 MiniMax 官方公开页实时发现图片/视频模型（无需任何凭据）。

模式改编自 astrbot_plugin_codex_provider/image_models.py：
目录发现 + asyncio.Lock 并发合并 + 成功 TTL / 失败重试 + official/stale/builtin
三级回退。解析算法针对 https://platform.minimax.cn/docs/guides/models-intro
的实测结构：去标签后是纯文本表格，章节标题行恰好等于类别名。

安全约定：日志与 warning 只记录 HTTP 状态码或异常类型名，
绝不回显响应体、代理地址或任何凭据。
"""

from __future__ import annotations

import asyncio
import html
import re
import time

import httpx

try:
    from astrbot.api import logger
except Exception:  # 离线测试或框架未就绪时降级为标准 logging
    import logging

    logger = logging.getLogger("astrbot_plugin_minimax_provider.media_models")

# H3 视频区域能力表由 mmx 子包提供；若该模块尚未就绪（另一路正在复制），
# 降级为不做区域过滤，保证 auto 选择仍可用。
try:
    from .mmx.video_business import h3_video_model
except ImportError:  # mmx 子包缺失或相对导入不可用时不过滤
    h3_video_model = None

MEDIA_MODEL_CATALOG_URL = "https://platform.minimax.cn/docs/guides/models-intro"
MEDIA_MODEL_CACHE_SECONDS = 6 * 60 * 60  # 成功 TTL：6 小时
MEDIA_MODEL_RETRY_SECONDS = 5 * 60  # 失败后 5 分钟重试
MEDIA_MODEL_CATALOG_MAX_BYTES = 2 * 1024 * 1024  # 2MiB 上限

# builtin 回退常量：当前旗舰在前，历史模型在后
FALLBACK_IMAGE_MODELS = (
    "MiniMax-H3-Image",
    "MiniMax-H3-Image-Highspeed",
    "image-01",
    "image-01-live",
)
FALLBACK_VIDEO_MODELS = (
    "MiniMax-H3",
    "MiniMax-H3-Highspeed",
    "MiniMax-H3-Lite",
    "MiniMax-H3-Max",
    "MiniMax-Hailuo-2.3",
    "MiniMax-Hailuo-2.3-Fast",
    "MiniMax-Hailuo-02",
)

# 手动模型 ID 校验：大小写不敏感，但返回保留原始大小写
MODEL_ID_RE = re.compile(
    r"^(?:MiniMax-[A-Za-z0-9][A-Za-z0-9.\-]*|image-01(?:-live)?|S2V-01)$",
    re.IGNORECASE,
)
# 视频历史段显示名（空格分隔）→ API ID 的转换正则
HAILUO_DISPLAY_RE = re.compile(r"^MiniMax Hailuo ([0-9.]+)( Fast)?$")

# 四大类章节标题 → 内部类别标记
_SECTION_TITLES = {
    "语言模型": "language",
    "视频模型": "video",
    "图片模型": "image",
    "语音模型": "voice",
}
_KIND_LABELS = {"image": "图片", "video": "视频"}


def normalize_media_model(value: str, kind: str) -> str:
    """校验手动模型 ID 或 auto 设置；非法输入抛中文 ValueError。

    "auto"/空白 → "auto"；手动 ID 用 re.IGNORECASE 校验，
    但返回 strip 后的原值（保留大小写）。
    """
    if kind not in _KIND_LABELS:
        raise ValueError("kind 必须为 image 或 video。")
    label = _KIND_LABELS[kind]
    if not isinstance(value, str):
        raise ValueError(f"{label}模型必须填写 auto 或有效的模型 ID。")
    model = value.strip()
    if not model or model.lower() == "auto":
        return "auto"
    if len(model) > 100 or not MODEL_ID_RE.fullmatch(model):
        example = (
            "MiniMax-H3-Image、image-01" if kind == "image" else "MiniMax-H3、MiniMax-Hailuo-2.3"
        )
        raise ValueError(
            f"{label}模型必须填写 auto 或有效的模型 ID（如 {example}）；不能填写对话模型。"
        )
    return model


def _html_to_lines(html_text: str) -> list[str]:
    """去掉 script/style，把标签替换为换行，反转义后按行 strip 去空。"""
    text = re.sub(
        r"<(script|style)\b[^>]*>.*?</\1>", "\n", html_text, flags=re.S | re.I
    )
    text = re.sub(r"<[^>]+>", "\n", text)
    text = html.unescape(text)
    return [line for line in (raw.strip() for raw in text.splitlines()) if line]


def parse_media_models(html_text: str) -> dict[str, dict[str, list[str]]]:
    """解析官方页纯文本表格，返回图片/视频两类的当前段与历史段名单。

    正文从第一次出现 "模型名称" 的行开始（导航区没有该表头）；
    遇到四大类标题切换类别，遇到 "历史模型" 进入该类别历史段；
    当前段保持官方顺序（旗舰第一）。历史视频显示名
    "MiniMax Hailuo 2.3[ Fast]" 转换为 API ID "MiniMax-Hailuo-2.3[-Fast]"。
    未解析出任何图片/视频模型时抛 ValueError（交由发现器回退）。
    """
    lines = _html_to_lines(html_text)
    sections: dict[str, dict[str, list[str]]] = {
        "image": {"current": [], "history": []},
        "video": {"current": [], "history": []},
    }
    try:
        start = lines.index("模型名称")
    except ValueError:
        raise ValueError("官方页面缺少模型表格（未找到“模型名称”表头）") from None

    kind: str | None = None
    # 表头前一行若恰好是类别标题，先恢复类别，避免漏掉首个章节
    if start > 0 and lines[start - 1] in _SECTION_TITLES:
        kind = _SECTION_TITLES[lines[start - 1]]
    in_history = False
    for line in lines[start:]:
        if line in _SECTION_TITLES:
            kind = _SECTION_TITLES[line]
            in_history = False
            continue
        if line == "历史模型":
            in_history = True
            continue
        if line in ("模型名称", "介绍"):
            continue
        if kind not in ("image", "video"):
            continue
        name: str | None = None
        if MODEL_ID_RE.fullmatch(line):
            name = line
        elif kind == "video" and in_history:
            match = HAILUO_DISPLAY_RE.fullmatch(line)
            if match:
                name = f"MiniMax-Hailuo-{match.group(1)}"
                if match.group(2):
                    name += "-Fast"
        if name:
            bucket = sections[kind]["history" if in_history else "current"]
            if name not in bucket:
                bucket.append(name)
    if not any(s["current"] or s["history"] for s in sections.values()):
        raise ValueError("官方页面未解析出任何图片或视频模型")
    return sections


class MediaModelDiscovery:
    """缓存公开目录并合并并发发现请求；失败时保留 stale 或 builtin。"""

    def __init__(
        self,
        *,
        catalog_url: str = MEDIA_MODEL_CATALOG_URL,
        cache_seconds: float = MEDIA_MODEL_CACHE_SECONDS,
        retry_seconds: float = MEDIA_MODEL_RETRY_SECONDS,
        max_bytes: int = MEDIA_MODEL_CATALOG_MAX_BYTES,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._lock = asyncio.Lock()
        self._catalog_url = catalog_url
        self._cache_seconds = cache_seconds
        self._retry_seconds = retry_seconds
        self._max_bytes = max_bytes
        self._transport = transport  # 测试注入 MockTransport；生产为 None
        self._sections: dict[str, dict[str, list[str]]] = {}
        self._next_refresh = 0.0
        self._source = "builtin"
        self._warning = ""

    async def _fetch(self, proxy: str | None) -> dict[str, dict[str, list[str]]]:
        """流式 GET 官方页（不带任何凭据），限 2MiB，解析两类名单。"""
        async with httpx.AsyncClient(
            proxy=proxy or None,
            timeout=15,
            follow_redirects=False,
            transport=self._transport,
        ) as client:
            async with client.stream(
                "GET",
                self._catalog_url,
                headers={"Accept": "text/html"},
            ) as response:
                response.raise_for_status()
                content = bytearray()
                async for chunk in response.aiter_bytes():
                    content.extend(chunk)
                    if len(content) > self._max_bytes:
                        raise ValueError("官方页面超出大小限制")
        return parse_media_models(content.decode("utf-8"))

    async def get_catalog(
        self,
        kind: str,
        proxy: str | None = None,
        *,
        force_refresh: bool = False,
    ) -> dict:
        """获取指定类别目录；失败时按 official→stale→builtin 三级回退。

        返回 {"models", "current", "history", "source", "warning"}：
        models 为自动选择候选（当前段官方顺序；当前段为空则历史段+builtin）。
        """
        if kind not in _KIND_LABELS:
            raise ValueError("kind 必须为 image 或 video。")
        async with self._lock:
            if force_refresh or time.monotonic() >= self._next_refresh:
                try:
                    sections = await self._fetch(proxy)
                except (httpx.HTTPError, ValueError) as exc:
                    # 只记录状态码/异常类型名，绝不回显响应体或代理地址
                    detail = (
                        f"HTTP {exc.response.status_code}"
                        if isinstance(exc, httpx.HTTPStatusError)
                        else type(exc).__name__
                    )
                    self._source = "stale" if self._sections else "builtin"
                    self._warning = f"在线媒体模型目录获取失败（{detail}）"
                    self._next_refresh = time.monotonic() + self._retry_seconds
                    logger.warning("[minimax] 媒体模型目录发现失败: %s", detail)
                else:
                    self._sections = sections
                    self._source = "official"
                    self._warning = ""
                    self._next_refresh = time.monotonic() + self._cache_seconds
            entry = self._sections.get(kind) or {"current": [], "history": []}
            current = list(entry["current"])
            history = list(entry["history"])
            builtin = (
                FALLBACK_IMAGE_MODELS if kind == "image" else FALLBACK_VIDEO_MODELS
            )
            models = (
                list(current)
                if current
                else list(dict.fromkeys([*history, *builtin]))
            )
            return {
                "models": models,
                "current": current,
                "history": history,
                "source": self._source,
                "warning": self._warning,
            }


media_model_discovery = MediaModelDiscovery()


async def resolve_image_model(setting: str, proxy: str | None = None) -> str:
    """auto 时取目录当前段第一个；手动 ID 直接返回，不联网。"""
    model = normalize_media_model(setting, "image")
    if model != "auto":
        return model
    catalog = await media_model_discovery.get_catalog("image", proxy)
    return catalog["models"][0]


async def resolve_video_model(
    setting: str, proxy: str | None = None, region: str = "cn"
) -> str:
    """auto 时取当前段第一个经 H3 区域能力过滤的候选；手动 ID 不联网。"""
    model = normalize_media_model(setting, "video")
    if model != "auto":
        return model
    catalog = await media_model_discovery.get_catalog("video", proxy)
    candidates = catalog["models"]
    if h3_video_model is None or region not in ("cn", "global"):
        # mmx 能力表缺失或未知区域：降级为不过滤
        return candidates[0]
    for name in candidates:
        try:
            h3_video_model(name, region)
        except ValueError:
            # 该区域不支持此 H3 模型（或未知 H3 变体），跳过
            continue
        return name
    # 理论上 builtin 候选总有可用项；兜底返回第一个，避免 auto 无结果
    return candidates[0]