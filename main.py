# Adapted from piexian/astrbot_plugin_mmx_cli_tool (AGPL-3.0).
"""MiniMax 统一账号接入 — AstrBot 插件入口。

OAuth 设备码登录 MiniMax 账号，注册 minimax_account 对话供应商；
生图/改图/视频/改视频/联网搜索/额度查询全部注册为 LLM 工具，由模型在对话中自主调用；
另提供全员可用的生图/改图/视频/改视频指令（LLM 工具的薄包装，附图自动识别）；
管理指令仅保留登录/登出/签到/额度/推理档位/模型目录与切换。
模型不硬编码：聊天目录实时读取官方公开接口，图片/视频目录实时读取官方文档页，
失败时按 official→stale→builtin 三级回退。所有网络出口支持可选代理。
"""

from __future__ import annotations

import asyncio
import time as _time
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import (
    AsyncExitStack,
    asynccontextmanager,
    contextmanager,
)
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

import httpx

from astrbot.api import FunctionTool, logger, star
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.util import SessionController, session_waiter
from astrbot.core.config.astrbot_config import AstrBotConfig
from astrbot.core.message import components as Comp
from astrbot.core.message.message_event_result import MessageChain
from astrbot.core.resource_settings import tool_ref

from .media_models import (
    FALLBACK_IMAGE_MODELS,
    FALLBACK_VIDEO_MODELS,
    MEDIA_MODEL_CATALOG_URL,
    media_model_discovery,
    normalize_media_model,
    resolve_image_model,
    resolve_video_model,
)
from .mmx import MiniMaxClient
from .mmx.account import MiniMaxCodeAccount
from .mmx.apis.image import ImageAPI
from .mmx.apis.quota import QuotaAPI
from .mmx.apis.search import SearchAPI
from .mmx.apis.video import VideoAPI
from .mmx.endpoints import REGIONS
from .mmx.errors import ErrorCategory, MiniMaxError, friendly_message
from .mmx.keypool import KeyPool, unique_keys
from .mmx.lifecycle import cancel_tasks
from .mmx.llm_provider import (
    API_BASE_PLACEHOLDER,
    API_KEY_NOTICE,
    DEFAULT_MODELS,
    MANAGED_BY,
    MODEL_CONTEXT_TOKENS,
    PROVIDER_ID,
    PROVIDER_SOURCE_ID,
    PROVIDER_TYPE,
    MiniMaxCodeProvider,
    clear_token_source,
    fetch_available_models,
    owns_provider_adapter_type,
    register_provider_adapter_type,
    set_token_source,
    unregister_provider_adapter_type,
)
from .mmx.matrix import LOGIN_HINT, MatrixAPI
from .mmx.media_transfer import MatrixMediaClient
from .mmx.model_catalog import set_catalog_proxy
from .mmx.oauth import ApiKeyStore, OAuthClient, OAuthError, OAuthToken, TokenStore
from .mmx.quota_usage import (
    format_quota_reset_time,
    format_quota_usage,
    is_video_quota_model,
    normalize_model_quota,
    normalize_quota_models,
    quota_window_label,
)
from .mmx.utils import get_shared_temp_dir
from .tools import (
    CheckQuotaTool,
    DownloadVideoTool,
    EditImageTool,
    EditVideoTool,
    GenerateImageTool,
    GenerateVideoTool,
    QueryVideoTaskTool,
    WaitVideoTaskTool,
    WebSearchTool,
)
from .tools.command_args import (
    IMAGE_FLAG_MAP,
    VIDEO_FLAG_MAP,
    CommandArgsError,
    collect_media_refs,
    event_components,
    parse_media_args,
    payload_reply_lines,
    plan_media_command,
    resolve_message_media,
    strip_media_urls,
    tool_payload,
)

if TYPE_CHECKING:
    from astrbot.core.agent.tool import ToolExecResult

#: 刷新令牌被服务端明确拒绝的错误码（仅这些才清除本地登录态）
_REFRESH_FATAL_CODES = {
    "invalid_grant",
    "invalid_token",
    "access_denied",
    "unauthorized_client",
}

#: ProviderManager 上的热重载标记：terminate 打点、initialize 消费（不写入用户配置）
_PROVIDER_HOT_FLAG = "_minimax_provider_hot"

#: 推理档位：default 交由官方目录的 M4 默认策略，其余为显式档位
EFFORT_LEVELS = ("default", "low", "medium", "high", "xhigh", "max")

#: 主体参考视频（S2V）当前唯一官方模型，仅在未配置时兜底
_SUBJECT_FALLBACK_MODEL = "S2V-01"

_PLUGIN_NAME = "astrbot_plugin_minimax_provider"


def _format_quota_window(label: str, window: dict, *, is_video: bool = False) -> str:
    text = f"{label}: {format_quota_usage(window, is_video=is_video)}"
    if window.get("unlimited") or window.get("unavailable"):
        return text
    reset = format_quota_reset_time(window.get("remains_time"))
    if reset:
        text += "（即将重置）" if reset == "即将" else f"（{reset}后重置）"
    return text


def _format_model_quota_windows(model: dict) -> tuple[str, str]:
    current, weekly = model["current"], model["weekly"]
    is_video = is_video_quota_model(model["model"])
    return (
        _format_quota_window(quota_window_label(current), current, is_video=is_video),
        _format_quota_window("周额度", weekly, is_video=is_video),
    )


def _format_account_balance(result: dict) -> list[str]:
    """格式化账户余额（sk-api- Key 的 query_balance 响应）。"""
    fields = [
        ("可用余额", "available_amount"),
        ("现金", "cash_balance"),
        ("代金券", "voucher_balance"),
        ("信用额度", "credit_balance"),
        ("欠费", "owed_amount"),
    ]
    lines = ["账户余额:"]
    for label, key in fields:
        value = result.get(key)
        lines.append(f"  {label}: {value if value is not None else '未知'}")
    if result.get("balance_alert_switch") is not None:
        alert = "开" if result.get("balance_alert_switch") else "关"
        lines.append(f"  余额提醒: {alert}")
    return lines


def _command_tail(event: AstrMessageEvent, fallback: str = "") -> str:
    """取扁平指令名之后的完整文本：普通 str 参数只能拿到首个词。"""
    parts = event.message_str.strip().split(maxsplit=1)
    return (parts[1] if len(parts) > 1 else "").strip() or fallback.strip()


def _media_catalog_lines(catalog: dict, *, kind_label: str) -> list[str]:
    """媒体模型目录展示：来源、当前段、历史段与告警。"""
    source = catalog.get("source", "builtin")
    source_text = {
        "official": "官方在线目录",
        "stale": "缓存目录（在线获取失败，沿用上次结果）",
        "builtin": "内置回退目录（在线获取失败）",
    }.get(source, source)
    lines = [f"{kind_label}模型目录（{source_text}）:"]
    current = catalog.get("current") or []
    history = catalog.get("history") or []
    if current:
        lines.append("  当前: " + " / ".join(current))
    if history:
        lines.append("  历史: " + " / ".join(history))
    if not current and not history:
        fallback = (
            FALLBACK_IMAGE_MODELS if kind_label == "图片" else FALLBACK_VIDEO_MODELS
        )
        lines.append("  回退: " + " / ".join(fallback))
    if catalog.get("warning"):
        lines.append(f"  ⚠️ {catalog['warning']}")
    return lines


class Main(star.Star):
    """MiniMax 统一账号插件：OAuth 登录、对话供应商、LLM 媒体/搜索工具、额度签到。"""

    def __init__(self, context: star.Context, config: AstrBotConfig) -> None:
        super().__init__(context)

        # ---- 读取配置 ----
        self._config = config
        raw_keys = config.get("api_key", [])
        keys = unique_keys(
            [str(k) for k in raw_keys] if isinstance(raw_keys, list) else []
        )
        region = str(config.get("region", "cn")).strip().lower()
        self._region = region if region in REGIONS else "cn"
        base_url_override = str(config.get("base_url", "")).strip() or None
        timeout = float(config.get("timeout", 300))
        self._proxy = str(config.get("proxy", "")).strip()
        effort = str(config.get("thinking_effort", "default")).strip().lower()
        self._thinking_effort = effort if effort in EFFORT_LEVELS else "default"
        self._video_poll_interval = max(1, int(config.get("video_poll_interval", 5)))
        self._video_timeout = max(10, int(config.get("video_timeout", 600)))
        self._image_model_setting = str(config.get("image_model", "auto")).strip() or "auto"
        self._video_model_setting = str(config.get("video_model", "auto")).strip() or "auto"
        self._video_sef_setting = str(config.get("video_sef_model", "")).strip()
        self._video_subject_setting = str(config.get("video_subject_model", "")).strip()
        self._image_area = str(config.get("image_area", "2K")).strip().upper()
        if self._image_area not in ("1K", "2K", "4K"):
            self._image_area = "2K"
        self._image_aspect_ratio = str(config.get("image_aspect_ratio", "")).strip()
        self._force_minimax_search = bool(config.get("force_minimax_search", True))

        self._plugin_data_dir = star.StarTools.get_data_dir(_PLUGIN_NAME)
        # 缓存目录：生成的媒体文件只作中转，统一放 AstrBot 临时目录
        self._cache_dir = Path(get_shared_temp_dir())
        self._allow_temp_dir_reads = bool(config.get("allow_astrbot_temp_dir", True))
        self._extra_dirs = [str(self._cache_dir)] if self._allow_temp_dir_reads else []

        # ---- 开放平台客户端（单 Key / 多 Key 池 / 登录自动获取） ----
        if not keys:
            logger.info(
                "[minimax] api_key 未配置：/minimax_login 登录账号后会自动获取 API Key，"
                "在此之前开放平台功能（生图/视频/搜索/额度）不可用"
            )
            self._key_pool = None
            client_kwargs: dict = {
                "api_key": "",
                "base_url": base_url_override,
                "region": self._region,
                "timeout": timeout,
                "proxy": self._proxy or None,
            }
        elif len(keys) > 1:
            self._key_pool = KeyPool(keys, self._region)
            logger.info(f"[minimax] 多 Key 模式已启用，共 {len(keys)} 个 Key")
            client_kwargs = {
                "key_getter": self._key_pool.get_key,
                "pool_error_handler": self._on_pool_error,
                "base_url": base_url_override,
                "region": self._region,
                "timeout": timeout,
                "proxy": self._proxy or None,
            }
        else:
            self._key_pool = None
            client_kwargs = {
                "api_key": keys[0],
                "base_url": base_url_override,
                "region": self._region,
                "timeout": timeout,
                "proxy": self._proxy or None,
            }

        self._client = MiniMaxClient(**client_kwargs)
        self._base_url_override = base_url_override
        self._default_base_url = self._client.base_url

        # ---- OAuth 登录态（注入的 http 由本插件负责关闭） ----
        self._static_keys = keys
        self._oauth_http = httpx.AsyncClient(
            proxy=self._proxy or None, timeout=30, follow_redirects=True
        )
        self._oauth = OAuthClient(http=self._oauth_http)
        self._token_store = TokenStore(self._plugin_data_dir / "auth.json")
        self._api_key_store = ApiKeyStore(self._plugin_data_dir / "open_api_key.json")
        self._matrix = MatrixAPI(
            self._client, self._matrix_credentials, self._refresh_matrix_token
        )
        self._media_http = httpx.AsyncClient(
            proxy=self._proxy or None, timeout=300, follow_redirects=True
        )
        self._matrix_media = MatrixMediaClient(self._matrix, http=self._media_http)
        self._login_sessions: set[str] = set()
        self._login_generation = 0
        self._refresh_lock = asyncio.Lock()

        # ---- 账号（签到/积分/余量）与 LLM Provider 状态 ----
        self._account = MiniMaxCodeAccount(
            self._client, self._matrix_credentials, self._refresh_matrix_token
        )
        self._llm_provider = None
        self._llm_provider_login_epoch = ""
        self._llm_provider_region = ""
        self._auto_signin_task: asyncio.Task | None = None
        self._key_quota_task: asyncio.Task | None = None
        self._started = False
        self._auto_signin_enabled = bool(config.get("auto_signin", False))
        self._signin_claimed_day = ""
        self._provider_source_warning = ""
        # 提供商源状态：managed / user_managed / conflict / disabled（未判定为空）
        self._provider_source_state = ""
        self._auto_create_provider_source = bool(
            config.get("auto_create_provider_source", True)
        )

        # ---- 业务 API ----
        self._image = ImageAPI(
            self._client,
            self._matrix,
            self._matrix_login,
            "",  # initialize 时按在线目录解析 auto 默认
            data_dir=str(self._plugin_data_dir),
            extra_allowed_dirs=self._extra_dirs,
            proxy=self._proxy or None,
        )
        self._video = VideoAPI(
            self._client,
            default_model="",
            default_sef_model="",
            default_subject_model="",
            proxy=self._proxy or None,
        )
        self._search = SearchAPI(self._client)
        self._quota = QuotaAPI(self._client)

        # ---- 轻量媒体操作跟踪（替代上游 service，卸载时可取消） ----
        self._media_tasks: set[asyncio.Task] = set()
        self._closing = False
        self._terminate_task: asyncio.Task | None = None

        # ---- LLM 工具（生图/改图/视频/改视频/搜索/额度全部交给 LLM 调用） ----
        _data_dir = str(self._plugin_data_dir)
        _cache_dir = str(self._cache_dir)
        media_operation = self._media_operation
        self._tools = [
            GenerateImageTool(
                self._image,
                cache_dir=_cache_dir,
                operation=media_operation,
                default_area=self._image_area,
                default_aspect_ratio=self._image_aspect_ratio,
            ),
            EditImageTool(
                self._image,
                cache_dir=_cache_dir,
                operation=media_operation,
                default_area=self._image_area,
                default_aspect_ratio=self._image_aspect_ratio,
            ),
            GenerateVideoTool(
                self._video,
                self._video_poll_interval,
                self._video_timeout,
                data_dir=_data_dir,
                cache_dir=_cache_dir,
                extra_allowed_dirs=self._extra_dirs,
                operation=media_operation,
            ),
            EditVideoTool(
                self._video,
                self._video_poll_interval,
                self._video_timeout,
                data_dir=_data_dir,
                cache_dir=_cache_dir,
                extra_allowed_dirs=self._extra_dirs,
                operation=media_operation,
            ),
            QueryVideoTaskTool(self._video),
            WaitVideoTaskTool(
                self._video,
                self._video_poll_interval,
                self._video_timeout,
                _cache_dir,
                operation=media_operation,
            ),
            DownloadVideoTool(self._video, _data_dir, cache_dir=_cache_dir),
            WebSearchTool(self._search),
            CheckQuotaTool(self._quota, keys),
        ]
        # 装饰器注册把 handler 写入插件元数据（仪表板「LLM 工具」可见）；
        # 这里用既有工具的精确 schema/描述/后台标记覆写运行时工具，执行体不变。
        manager = context.get_llm_tool_manager()
        for tool in self._tools:
            registered = manager.get_func(tool.name)
            if registered is None:
                raise RuntimeError(f"LLM 工具 {tool.name} 装饰器注册缺失")
            # 原始工具也要带上模块归属：mark_background_media 用 tool_ref(original)
            # 与权限包装的 resource_ref 比对，缺了会匹配不上导致后台标志补不回。
            tool.handler_module_path = tool.handler_module_path or __name__
            registered.parameters = tool.parameters
            registered.description = tool.description
            registered.is_background_task = tool.is_background_task
            registered.handler_module_path = tool.handler_module_path
        self._background_tools = {t.name: t for t in self._tools if t.is_background_task}

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------

    @contextmanager
    def _media_operation(self):
        """登记当前媒体操作任务；terminate 时统一取消。"""
        if self._closing:
            raise RuntimeError("插件已停止，媒体操作不再受理")
        task = asyncio.current_task()
        if task is not None:
            self._media_tasks.add(task)
        try:
            yield
        finally:
            if task is not None:
                self._media_tasks.discard(task)

    @filter.on_using_llm_tool()
    async def mark_background_media(
        self, event: AstrMessageEvent, tool: FunctionTool, tool_args: dict | None
    ) -> None:
        """按资源归属为宿主选中的权限包装补回后台标志。"""
        original = self._background_tools.get(tool.name)
        if original is None or tool is original:
            return
        ref = tool_ref(tool)
        if ref.source == "plugin" and ref.name == tool.name and ref == tool_ref(original):
            # 同一事件按序复用权限包装，每次都按本次参数设置模式。
            tool.is_background_task = not (
                isinstance(original, (GenerateVideoTool, EditVideoTool))
                and (tool_args or {}).get("noWait") is True
            )

    # ------------------------------------------------------------------
    # LLM 工具入口（装饰器注册，仪表板「LLM 工具」可见）
    # 描述/参数 schema/后台标记在 __init__ 中用既有工具覆写，
    # 这里仅承担注册与转发；可选参数默认 None 并在转发前过滤。
    # ------------------------------------------------------------------

    @filter.llm_tool(name="minimax_generate_image")
    async def minimax_generate_image(
        self,
        event: AstrMessageEvent,
        prompt: str | None = None,
        aspectRatio: str | None = None,
        resolution: str | None = None,
        area: str | None = None,
        size: str | None = None,
        n: int | None = None,
        seed: int | None = None,
        width: int | None = None,
        height: int | None = None,
        promptOptimizer: bool | None = None,
        aigcWatermark: bool | None = None,
        responseFormat: str | None = None,
        model: str | None = None,
        subjectRef: str | None = None,
        referenceImages: list[str] | None = None,
    ) -> "ToolExecResult":
        """Generate images from text with MiniMax (文生图). Supports H3 image models and image-01. To edit images the user provides, use minimax_edit_image instead. Generated images are downloaded to the local AstrBot temp directory; the result includes file_paths (local paths) and image_urls (remote URLs). Always send images via the local file_paths — do not pass the remote image_urls to sending tools.

        Args:
            prompt(string): Detailed image description in English or Chinese
            aspectRatio(string): Aspect ratio, e.g. 16:9. Open H3 also accepts auto; do not combine its explicit dimensions with an aspect ratio.
            resolution(string): 1K, 2K or 4K on Matrix or open H3. Do not combine with explicit dimensions.
            area(string): Alias for resolution; provide only one.
            size(string): Open H3: auto or WIDTHxHEIGHT, e.g. 2720x1536. Do not combine with width/height.
            n(number): Image count: open H3 1-10; Matrix and image-01 1-9.
            seed(number): Random seed for image-01 only.
            width(number): Set both width and height. Open H3: 655360-20000000 pixels, ratio 1:3 to 3:1. Image-01: 512-2048, multiple of 8.
            height(number): Custom height in pixels; see width for model limits.
            promptOptimizer(bool): Default true. H3 edits require true. H3 text-to-image with false needs explicit dimensions or a non-auto aspectRatio.
            aigcWatermark(bool): Embed a visible watermark (open-platform route).
            responseFormat(string): Response format: url (default) or base64.
            model(string): Explicit models use the open platform. Omit for Matrix text-to-image when available, otherwise default_image_model. H3 edits require MiniMax-H3-Image or MiniMax-H3-Image-Highspeed, explicitly or as the configured default.
            subjectRef(string): Image-01 character reference or H3 single-image edit. Accepts an image or type=character,image=...; conflicts with referenceImages.
            referenceImages(array[string]): H3 edit: 1-16 image references in Picture order. Omit for generation; empty is invalid. For dedicated image editing prefer minimax_edit_image.
        """
        tool = next(t for t in self._tools if t.name == "minimax_generate_image")
        kwargs = {
            k: v
            for k, v in locals().items()
            if k not in ("self", "event", "tool") and v is not None
        }
        return await tool.call(None, event=event, **kwargs)

    @filter.llm_tool(name="minimax_edit_image")
    async def minimax_edit_image(
        self,
        event: AstrMessageEvent,
        prompt: str | None = None,
        referenceImages: list[str] | None = None,
        model: str | None = None,
        aspectRatio: str | None = None,
        resolution: str | None = None,
        area: str | None = None,
        size: str | None = None,
        width: int | None = None,
        height: int | None = None,
        n: int | None = None,
        aigcWatermark: bool | None = None,
        responseFormat: str | None = None,
    ) -> "ToolExecResult":
        """Edit existing images with MiniMax H3 image models (改图): restyle, modify or combine 1-16 reference images according to the prompt. Use this whenever the user provides images to edit, instead of minimax_generate_image. Requires an H3 image model (MiniMax-H3-Image or MiniMax-H3-Image-Highspeed); omit model to use the configured default. Edited images are downloaded locally; always send images via file_paths, never the remote image_urls.

        Args:
            prompt(string): Edit instruction describing the desired result, in English or Chinese
            referenceImages(array[string]): 1-16 images to edit, in Picture order. Required.
            model(string): H3 image model override (MiniMax-H3-Image or MiniMax-H3-Image-Highspeed); omit for the configured default.
            aspectRatio(string): Aspect ratio, e.g. 16:9 or auto. Do not combine with explicit dimensions.
            resolution(string): 1K, 2K or 4K. Do not combine with explicit dimensions.
            area(string): Alias for resolution; provide only one.
            size(string): auto or WIDTHxHEIGHT, e.g. 2720x1536. Do not combine with width/height.
            width(number): Set both width and height: 655360-20000000 pixels, ratio 1:3 to 3:1.
            height(number): Custom height in pixels; see width for limits.
            n(number): Edited image count: 1-10.
            aigcWatermark(bool): Embed a visible watermark.
            responseFormat(string): Response format: url (default) or base64.
        """
        tool = next(t for t in self._tools if t.name == "minimax_edit_image")
        kwargs = {
            k: v
            for k, v in locals().items()
            if k not in ("self", "event", "tool") and v is not None
        }
        return await tool.call(None, event=event, **kwargs)

    @filter.llm_tool(name="minimax_generate_video")
    async def minimax_generate_video(
        self,
        event: AstrMessageEvent,
        prompt: str | None = None,
        model: str | None = None,
        firstFrame: str | None = None,
        lastFrame: str | None = None,
        subjectImage: str | None = None,
        callbackUrl: str | None = None,
        noWait: bool | None = None,
        pollInterval: int | None = None,
        duration: int | None = None,
        resolution: str | None = None,
        ratio: str | None = None,
        referenceImages: list[str] | None = None,
        referenceVideos: list[str] | None = None,
        referenceAudios: list[str] | None = None,
    ) -> "ToolExecResult":
        """Generate a video using MiniMax AI (文生视频/图生视频).
        To edit or transform videos/images the user provides, use minimax_edit_video instead.
        In chat, generation and download run in the background by default. Do not resubmit after acknowledgment.
        Modes:
          T2V: text prompt only
          I2V: firstFrame image
          SEF: firstFrame + lastFrame (start-end frame interpolation)
          S2V: subjectImage (character consistency)
          H3 video models: text, first/last frame, or reference media; duration, resolution and ratio.
        Model selection follows plugin configuration unless explicitly set.

        Args:
            prompt(string): Video description (required)
            model(string): Model override. Omit to use plugin default_video_model or the configured SEF/S2V model. H3 video models use V2; available variants depend on the open platform region.
            firstFrame(string): First frame image (URL, plugin-data path, or AstrBot temp path).
            lastFrame(string): Last frame image. H3 accepts a last frame alone; V1 also requires firstFrame.
            subjectImage(string): Subject reference image for character consistency (URL, plugin-data path, or AstrBot temp path).
            callbackUrl(string): Webhook URL for completion notification
            noWait(bool): Return the MiniMax task_id immediately. Pass it and the returned model to minimax_video_task_wait to finish later.
            pollInterval(number): Polling interval in seconds when waiting.
            duration(number): H3 duration in whole seconds: 5-15 for Max/Max-Turbo, otherwise 4-15.
            resolution(string): H3 output resolution: 480P, 768P or 2K, depending on the model and region.
            ratio(string): H3 aspect ratio: adaptive, 21:9, 16:9, 4:3, 1:1, 3:4, 9:16. Frames use adaptive; text and Lite/NC reference media need a concrete ratio.
            referenceImages(array[string]): Reference images for MiniMax-H3 (URL, plugin-data path, or AstrBot temp path). Up to 9.
            referenceVideos(array[string]): Reference videos for MiniMax-H3 (URL or mm_file:// ID). Up to 3.
            referenceAudios(array[string]): Reference audios for MiniMax-H3 (URL or mm_file:// ID). Up to 3. Requires a reference image or video.
        """
        tool = next(t for t in self._tools if t.name == "minimax_generate_video")
        kwargs = {
            k: v
            for k, v in locals().items()
            if k not in ("self", "event", "tool") and v is not None
        }
        return await tool.call(None, event=event, **kwargs)

    @filter.llm_tool(name="minimax_edit_video")
    async def minimax_edit_video(
        self,
        event: AstrMessageEvent,
        prompt: str | None = None,
        referenceVideos: list[str] | None = None,
        referenceImages: list[str] | None = None,
        referenceAudios: list[str] | None = None,
        model: str | None = None,
        duration: int | None = None,
        resolution: str | None = None,
        ratio: str | None = None,
        callbackUrl: str | None = None,
        noWait: bool | None = None,
        pollInterval: int | None = None,
    ) -> "ToolExecResult":
        """Edit or transform existing videos/images with MiniMax H3 video models (改视频): restyle, extend or re-compose reference videos and images according to the prompt. Use this whenever the user provides videos or images to edit, instead of minimax_generate_video. Requires an H3 video model (e.g. MiniMax-H3); omit model to use the configured default. In chat, generation and download run in the background by default. Do not resubmit after acknowledgment.

        Args:
            prompt(string): Edit instruction describing the desired video, in English or Chinese
            referenceVideos(array[string]): Videos to edit (URL or mm_file:// ID). Up to 3. Provide referenceVideos or referenceImages.
            referenceImages(array[string]): Reference images to edit/animate (URL, plugin-data path, or AstrBot temp path). Up to 9.
            referenceAudios(array[string]): Reference audios (URL or mm_file:// ID). Up to 3. Requires a reference image or video.
            model(string): H3 video model override; omit for the configured default_video_model.
            duration(number): H3 duration in whole seconds: 5-15 for Max/Max-Turbo, otherwise 4-15.
            resolution(string): H3 output resolution: 480P, 768P or 2K, depending on the model and region.
            ratio(string): H3 aspect ratio: adaptive, 21:9, 16:9, 4:3, 1:1, 3:4, 9:16.
            callbackUrl(string): Webhook URL for completion notification
            noWait(bool): Return the MiniMax task_id immediately. Pass it and the returned model to minimax_video_task_wait to finish later.
            pollInterval(number): Polling interval in seconds when waiting.
        """
        tool = next(t for t in self._tools if t.name == "minimax_edit_video")
        kwargs = {
            k: v
            for k, v in locals().items()
            if k not in ("self", "event", "tool") and v is not None
        }
        return await tool.call(None, event=event, **kwargs)

    @filter.llm_tool(name="minimax_video_task_get")
    async def minimax_video_task_get(
        self,
        event: AstrMessageEvent,
        taskId: str | None = None,
        model: str | None = None,
    ) -> "ToolExecResult":
        """Query a video task. Completed H3 tasks return video_url; V1 tasks return file_id.

        Args:
            taskId(string): Video generation task ID (returned by minimax_generate_video)
            model(string): Use the same model as generation; omit to use the configured default_video_model.
        """
        tool = next(t for t in self._tools if t.name == "minimax_video_task_get")
        kwargs = {
            k: v
            for k, v in locals().items()
            if k not in ("self", "event", "tool") and v is not None
        }
        return await tool.call(None, event=event, **kwargs)

    @filter.llm_tool(name="minimax_video_task_wait")
    async def minimax_video_task_wait(
        self,
        event: AstrMessageEvent,
        taskId: str | None = None,
        model: str | None = None,
        pollInterval: int | None = None,
    ) -> "ToolExecResult":
        """Wait for an existing MiniMax video task and download the result. Never submits a new generation. Send the local file_path when available.

        Args:
            taskId(string): MiniMax task_id from minimax_generate_video, not the AstrBot background task ID.
            model(string): Use the model returned at submission, including an empty string for V1. Omit to use default_video_model.
            pollInterval(number): Positive polling interval in seconds. Defaults to the plugin setting.
        """
        tool = next(t for t in self._tools if t.name == "minimax_video_task_wait")
        kwargs = {
            k: v
            for k, v in locals().items()
            if k not in ("self", "event", "tool") and v is not None
        }
        return await tool.call(None, event=event, **kwargs)

    @filter.llm_tool(name="minimax_video_download")
    async def minimax_video_download(
        self,
        event: AstrMessageEvent,
        fileId: str | None = None,
        videoUrl: str | None = None,
        out: str | None = None,
    ) -> "ToolExecResult":
        """Download a completed video by file ID or V2 video URL. Returns the local file path.

        Args:
            fileId(string): File ID of the completed V1 video (from minimax_video_task_get result)
            videoUrl(string): Direct URL of the completed H3 video (from minimax_video_task_get result)
            out(string): Output file path under the plugin data directory (optional; saves to the AstrBot temp directory if omitted)
        """
        tool = next(t for t in self._tools if t.name == "minimax_video_download")
        kwargs = {
            k: v
            for k, v in locals().items()
            if k not in ("self", "event", "tool") and v is not None
        }
        return await tool.call(None, event=event, **kwargs)

    @filter.llm_tool(name="minimax_web_search")
    async def minimax_web_search(
        self,
        event: AstrMessageEvent,
        q: str | None = None,
    ) -> "ToolExecResult":
        """Search the web using MiniMax's search engine. Returns relevant results with titles, URLs, and snippets.

        Args:
            q(string): Search query string
        """
        tool = next(t for t in self._tools if t.name == "minimax_web_search")
        kwargs = {
            k: v
            for k, v in locals().items()
            if k not in ("self", "event", "tool") and v is not None
        }
        return await tool.call(None, event=event, **kwargs)

    @filter.llm_tool(name="minimax_check_quota")
    async def minimax_check_quota(
        self,
        event: AstrMessageEvent,
    ) -> "ToolExecResult":
        """Check MiniMax API quota and usage. Returns merged quota for configured keys."""
        tool = next(t for t in self._tools if t.name == "minimax_check_quota")
        return await tool.call(None, event=event)

    async def initialize(self) -> None:
        if self._closing:
            raise RuntimeError("插件正在停止")
        async with AsyncExitStack() as rollback:
            rollback.push_async_callback(self.terminate)
            # 目录抓取与业务请求共用同一代理
            set_catalog_proxy(self._proxy)
            # 先按登录账号补全 API Key，就绪状态才能反映真实可用性
            await self._sync_login_key()
            if self._closing:
                raise RuntimeError("插件正在停止")
            self._ensure_token_login_epoch()
            register_provider_adapter_type(self)
            logger.info("[minimax] 已注册 MiniMax 统一账号供应商适配器")
            set_token_source(
                self._provider_token,
                self._provider_refresh,
                credentials_getter=self._provider_credentials,
                region_getter=self._provider_region,
                effort_getter=self._provider_effort,
            )
            await self._refresh_media_defaults()
            await self._sync_provider_source()
            await self._apply_web_search_policy()
            if self._closing:
                raise RuntimeError("插件正在停止")
            if not owns_provider_adapter_type(self):
                raise ValueError(f"供应商类型 {PROVIDER_TYPE} 已被其他实例接管")
            if self._auto_signin_enabled:
                self._auto_signin_task = asyncio.create_task(self._auto_signin_loop())
            self._started = True
            self._ensure_key_quota_task()
            rollback.pop_all()

    async def _refresh_media_defaults(self) -> None:
        """按在线目录解析 auto 默认模型，并写入 API 默认属性。

        LLM 工具省略 model 参数时即使用这些默认值；目录不可用时
        resolve_* 内部按 official→stale→builtin 回退，不会抛错。
        """
        try:
            resolved_image = await resolve_image_model(
                self._image_model_setting, self._proxy or None
            )
            resolved_video = await resolve_video_model(
                self._video_model_setting, self._proxy or None, self._region
            )
        except Exception as e:
            logger.warning(f"[minimax] 媒体默认模型解析失败，使用内置回退: {e}")
            resolved_image = FALLBACK_IMAGE_MODELS[0]
            resolved_video = FALLBACK_VIDEO_MODELS[0]
        try:
            sef = (
                normalize_media_model(self._video_sef_setting, "video")
                if self._video_sef_setting
                else "auto"
            )
        except ValueError:
            logger.warning("[minimax] video_sef_model 配置非法，回退自动解析结果")
            sef = "auto"
        sef = resolved_video if sef == "auto" else sef
        subject = self._video_subject_setting or _SUBJECT_FALLBACK_MODEL
        # 同插件内直接更新 API 默认属性（无公开 setter，initialize/模型切换时调用）
        self._image._default_model = resolved_image
        self._video._default_model = resolved_video
        self._video._default_sef_model = sef
        self._video._default_subject_model = subject
        logger.info(
            f"[minimax] 媒体默认模型：图片 {resolved_image}，视频 {resolved_video}，"
            f"首尾帧 {sef}，主体参考 {subject}"
        )

    async def terminate(self) -> None:
        if self._terminate_task is None:
            self._closing = True
            self._started = False
            if owns_provider_adapter_type(self):
                # 在最后一个模型退出实例表前标记热重载，供并行启动的新实例恢复配置。
                setattr(self.context.provider_manager, _PROVIDER_HOT_FLAG, True)
            self._terminate_task = asyncio.create_task(self._terminate())
        await asyncio.shield(self._terminate_task)

    async def _terminate(self) -> None:
        async with AsyncExitStack() as cleanup:
            cleanup.push_async_callback(self._client.close)
            cleanup.push_async_callback(self._matrix_media.close)
            cleanup.push_async_callback(self._oauth.close)
            cleanup.push_async_callback(self._oauth_http.aclose)
            cleanup.push_async_callback(self._media_http.aclose)
            cleanup.push_async_callback(self._stop_integrations)
            cleanup.push_async_callback(self._restore_web_search_policy)
            await cancel_tasks(*list(self._media_tasks))
            self._media_tasks.clear()

    async def _stop_integrations(self) -> None:
        await cancel_tasks(self._auto_signin_task, self._key_quota_task)
        self._auto_signin_task = self._key_quota_task = None
        try:
            await self._unregister_llm_provider()
            if owns_provider_adapter_type(self):
                await self._sweep_native_provider_instances()
        finally:
            try:
                clear_token_source(self._provider_token)
            except Exception as e:
                logger.warning(f"[minimax] 清理模块级令牌来源失败: {e}")
            try:
                if unregister_provider_adapter_type(self):
                    logger.info("[minimax] 已注销 MiniMax 统一账号供应商适配器")
            except Exception as e:
                logger.warning(f"[minimax] 注销供应商适配器失败: {e}")
            try:
                set_catalog_proxy(None)
            except Exception:
                pass

    # ------------------------------------------------------------------
    # OAuth 登录态与凭据
    # ------------------------------------------------------------------

    @asynccontextmanager
    async def _matrix_login(self) -> AsyncIterator[bool]:
        """在一次 Matrix 业务内只使用开始时的 OAuth 登录。"""
        login = self._token_store.load()
        if login is None or not login.login_epoch:
            yield False
            return

        credentials = partial(
            self._matrix_oauth_credentials, expected_epoch=login.login_epoch
        )
        _, token = await credentials()
        refresh = partial(credentials, force_refresh=True)
        with self._matrix.use_credentials(credentials, refresh):
            yield bool(token)

    async def _matrix_credentials(self) -> tuple[str, str]:
        region, token = await self._matrix_oauth_credentials()
        if not token and self._static_keys:
            return self._region, self._static_keys[0]
        return region, token

    async def _refresh_matrix_token(self) -> tuple[str, str]:
        return await self._matrix_oauth_credentials(force_refresh=True)

    def _load_matrix_login(self, expected_epoch: str | None) -> OAuthToken | None:
        token = self._token_store.load()
        if expected_epoch is not None:
            if token is None:
                raise MiniMaxError(ErrorCategory.AUTH, LOGIN_HINT)
            if token.login_epoch != expected_epoch:
                raise MiniMaxError(ErrorCategory.AUTH, "MiniMax 账号已切换，请重新发起调用")
        return token

    async def _matrix_oauth_credentials(
        self, *, force_refresh: bool = False, expected_epoch: str | None = None
    ) -> tuple[str, str]:
        token = self._load_matrix_login(expected_epoch)
        if token is None:
            return self._region, ""
        if not force_refresh and not token.is_expired():
            return token.region, token.access_token

        async with self._refresh_lock:
            current = self._load_matrix_login(expected_epoch)
            if current is None or current.login_epoch != token.login_epoch:
                return self._region, ""
            if current != token and not current.is_expired():
                return current.region, current.access_token
            try:
                refreshed = await self._oauth.refresh(
                    current.refresh_token, current.region, login_epoch=current.login_epoch
                )
            except OAuthError as exc:
                same_login = self._load_matrix_login(expected_epoch) == current
                if same_login and exc.code in _REFRESH_FATAL_CODES:
                    self._token_store.clear()
                logger.warning(f"[minimax] OAuth Token 刷新失败: {exc}")
                return self._region, ""
            # 刷新期间发生登出或换账号时，旧响应不能恢复或覆盖当前登录。
            if self._load_matrix_login(expected_epoch) != current:
                return self._region, ""
            self._token_store.save(refreshed)
            return refreshed.region, refreshed.access_token

    def _ensure_token_login_epoch(self) -> None:
        """为旧登录态持久化一次登录 epoch。"""
        token = self._token_store.load()
        if token and token.ensure_login_epoch():
            self._token_store.save(token)

    def _has_open_key(self) -> bool:
        """是否有可用于开放平台的 Key（配置的 Key 池/固定 Key，或登录获取的 Key）。"""
        return self._key_pool is not None or bool(self._client.api_key)

    async def _sync_login_key(self, *, refetch: bool = False) -> bool:
        """把登录账号的开放平台 Key 与配置的 Key 合并去重，多于 1 个时进 Key 池。

        Key 按登录 epoch 持久化一次；重新登录（epoch 变化）或 refetch 时重新获取，
        区域跟随登录。返回当前是否有可用的开放平台 Key。
        """
        generation = self._login_generation
        self._ensure_token_login_epoch()
        token = self._token_store.load()
        key = ""
        if token is not None:
            key = "" if refetch else self._api_key_store.load(token.login_epoch)
            # 配置了 Key 时启动不主动请求账户接口（避免启动期依赖登录态），
            # 登录动作（refetch）仍会获取并并入池
            if not key and (refetch or not self._static_keys):
                try:
                    key = await self._account.fetch_api_key()
                except (MiniMaxError, httpx.HTTPError) as e:
                    # 网络故障同样只记录：启动期不能因账户接口不可达而中断插件初始化
                    logger.warning(f"[minimax] 获取登录账号的开放平台 API Key 失败: {e}")
                if (
                    not self._login_is_current(generation)
                    or self._load_matrix_login(token.login_epoch) is None
                ):
                    return self._has_open_key()
                if key:
                    self._api_key_store.save(token.login_epoch, key)

        keys = unique_keys([*self._static_keys, key])
        if token is None or not key:
            # 没有登录 Key：回到配置默认地址，登录 Key 已从池里移除
            base_url = self._default_base_url
        else:
            base_url = self._base_url_override or REGIONS.get(token.region, REGIONS["cn"])

        if len(keys) > 1:
            pool = self._key_pool or KeyPool(keys, self._region)
            pool.set_keys(keys)
            self._key_pool = pool
            self._client.set_key_getter(pool.get_key)
            self._client.set_credentials("", base_url)
        else:
            self._key_pool = None
            self._client.set_key_getter(None)
            self._client.set_credentials(keys[0] if keys else "", base_url)
        self._ensure_key_quota_task()
        return bool(keys)

    def _ensure_key_quota_task(self) -> None:
        """池存在且插件已启动时，确保额度刷新循环在跑。"""
        if not self._started or self._key_pool is None:
            return
        if self._key_quota_task is not None and not self._key_quota_task.done():
            return
        self._key_quota_task = asyncio.create_task(self._key_quota_loop())

    async def _key_quota_loop(self) -> None:
        """后台按 TTL 刷新 Key 池额度，选 Key 时才能优先用剩余额度多的那个。"""
        while True:
            pool = self._key_pool
            if pool is None:
                return
            try:
                failures = await pool.refresh_if_stale(self._quota.info, force=True)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                failures = [f"额度刷新失败: {e}"]
            for failure in failures:
                logger.debug(f"[minimax] {failure}")
            await asyncio.sleep(KeyPool.QUOTA_CACHE_TTL)

    async def _on_pool_error(
        self, key_index: int, model: str, error: MiniMaxError
    ) -> None:
        """请求遇额度或鉴权错误时更新 Key 池，避免继续选中同一个 Key。"""
        if self._key_pool is None:
            return
        if error.category is ErrorCategory.QUOTA:
            await self._key_pool.mark_model_exhausted(key_index, model)
        elif error.category is ErrorCategory.AUTH:
            await self._key_pool.mark_key_invalid(key_index)

    def _login_key_notice(self, has_key: bool) -> str:
        """登录成功回复里追加的 API Key 获取结果。"""
        if not has_key:
            return "\n未能自动获取 API Key，图片、视频、搜索等功能请在插件配置中填写 api_key。"
        if self._static_keys:
            return "\n已登录账号获取的 API Key 已并入 Key 池，与配置的 Key 去重后统一按额度轮换。"
        return "\n已自动获取 API Key，图片、视频、搜索等功能无需再填写 api_key。"

    # ------------------------------------------------------------------
    # LLM Provider（minimax_account）
    # ------------------------------------------------------------------

    def _provider_credentials(self) -> tuple[str, str]:
        """从同一份登录态读取 access token 与登录 epoch。"""
        token = self._token_store.load()
        if not token:
            return "", ""
        return token.access_token, token.login_epoch

    def _provider_token(self) -> str:
        """LLM Provider 当前访问令牌（每次请求读取，令牌轮换即时生效）。"""
        token = self._token_store.load()
        return token.access_token if token else ""

    def _provider_region(self) -> str:
        """LLM Provider 当前请求区域（跟随登录态，未登录返回空串由兜底区域接管）。"""
        token = self._token_store.load()
        return token.region if token else ""

    def _provider_effort(self) -> str:
        """LLM Provider 当前推理档位（指令实时改档，下一请求生效）。"""
        return self._thinking_effort

    async def _provider_refresh(self) -> None:
        """Provider 401 时的强制刷新钩子；失败抛 MiniMaxError 由调用方中止重试。"""
        _, token = await self._refresh_matrix_token()
        if not token:
            raise MiniMaxError(ErrorCategory.AUTH, "登录凭据已失效，请重新 /minimax_login")

    async def _register_llm_provider(self) -> bool:
        """按登录账号注册或切换运行时 MiniMax 供应商。"""
        token = self._token_store.load()
        if not token or not owns_provider_adapter_type(self):
            return False
        if token.ensure_login_epoch():
            self._token_store.save(token)
        manager = self.context.provider_manager
        if self._llm_provider is not None:
            if (
                self._llm_provider_login_epoch == token.login_epoch
                and self._llm_provider_region == token.region
                and manager.inst_map.get(PROVIDER_ID) is self._llm_provider
            ):
                return True
            await self._unregister_llm_provider()
            if not owns_provider_adapter_type(self):
                return False
        previous = manager.inst_map.get(PROVIDER_ID)
        if previous is not None:
            previous_owner = getattr(previous, "_minimax_runtime_owner", None)
            if (
                type(previous) is not MiniMaxCodeProvider
                or getattr(previous_owner, "_llm_provider", None) is not previous
            ):
                raise ValueError(f"供应商类型 {PROVIDER_TYPE} 的运行时 ID {PROVIDER_ID} 已被占用")
        provider = MiniMaxCodeProvider(
            provider_config={"proxy": self._proxy},
            region=token.region,
            token_getter=self._provider_token,
            auth_refresher=self._provider_refresh,
            credentials_getter=self._provider_credentials,
            region_getter=self._provider_region,
            effort_getter=self._provider_effort,
        )
        provider._minimax_runtime_owner = self
        self._llm_provider = provider
        self._llm_provider_login_epoch = token.login_epoch
        self._llm_provider_region = token.region
        try:
            if previous is not None:
                self._detach_provider_instance(previous)
            manager.provider_insts.append(provider)
            manager.inst_map[PROVIDER_ID] = provider
        except Exception:
            await self._unregister_llm_provider()
            raise
        logger.info(
            f"[minimax] MiniMax LLM Provider 已注册（{PROVIDER_ID}），"
            "请在 WebUI 会话/Agent 设置中选择该供应商"
        )
        return True

    def _detach_provider_instance(self, provider: MiniMaxCodeProvider) -> None:
        manager = self.context.provider_manager
        pid = provider.provider_config["id"]
        if manager.inst_map.get(pid) is provider:
            del manager.inst_map[pid]
        manager.provider_insts[:] = [
            inst for inst in manager.provider_insts if inst is not provider
        ]
        if getattr(manager, "curr_provider_inst", None) is provider:
            manager.curr_provider_inst = None

    async def _unregister_llm_provider(self) -> None:
        provider = self._llm_provider
        if provider is None:
            self._llm_provider_login_epoch = ""
            self._llm_provider_region = ""
            return
        try:
            self._detach_provider_instance(provider)
        except Exception as e:
            logger.warning(f"[minimax] 注销运行时 LLM Provider 失败: {e}")

        self._llm_provider = None
        self._llm_provider_login_epoch = ""
        self._llm_provider_region = ""
        try:
            await provider.terminate()
        except Exception as e:
            logger.warning(f"[minimax] 关闭旧 LLM Provider 失败: {e}")

    async def _sync_provider_source(self) -> None:
        """按开关同步提供商源；开关只控制配置写入，不影响实例恢复。"""
        if not owns_provider_adapter_type(self):
            return
        if not self._auto_create_provider_source:
            self._provider_source_state = "disabled"
            self._provider_source_warning = ""
        else:
            await self._ensure_provider_source()
            if self._provider_source_warning:
                await self._register_llm_provider()
        await self._recover_provider_instances()

    async def _ensure_provider_source(self) -> None:
        """把 minimax_account 提供商源与默认模型条目写入 AstrBot 配置。

        同 ID 且类型相同的非托管源视为用户自建，不接管不告警；
        其余占用（类型不同）不改写并记录告警；
        模型条目只补缺，用户自定义或修改过的条目保持原样。
        """
        self._provider_source_warning = ""
        self._provider_source_state = ""
        config = self.context.get_config()
        manager = self.context.provider_manager

        sources = config.setdefault("provider_sources", [])
        if manager.provider_sources_config is not sources:
            manager.provider_sources_config = sources

        existing = next(
            (
                s
                for s in sources
                if isinstance(s, dict) and s.get("id") == PROVIDER_SOURCE_ID
            ),
            None,
        )
        if existing is not None and existing.get("managed_by") != MANAGED_BY:
            if existing.get("type") == PROVIDER_TYPE:
                self._provider_source_state = "user_managed"
                logger.info(
                    f"[minimax] 检测到用户手动创建的提供商源 {PROVIDER_SOURCE_ID}，插件不接管"
                )
                return
            self._provider_source_state = "conflict"
            self._provider_source_warning = (
                f"提供商源 ID {PROVIDER_SOURCE_ID} 已被其他配置占用，"
                "插件未写入源；请处理重名后重载插件。"
            )
            logger.warning(f"[minimax] {self._provider_source_warning}")
            return

        self._provider_source_state = "managed"
        dirty = False
        if existing is None:
            sources.append(
                {
                    "id": PROVIDER_SOURCE_ID,
                    "type": PROVIDER_TYPE,
                    "provider_type": "chat_completion",
                    "provider": "minimax",
                    "enable": True,
                    "key": [API_KEY_NOTICE],
                    "api_base": API_BASE_PLACEHOLDER,
                    "timeout": 120,
                    "proxy": self._proxy,
                    "custom_headers": {},
                    "managed_by": MANAGED_BY,
                }
            )
            dirty = True

        providers = config.setdefault("provider", [])
        for model, context_tokens in MODEL_CONTEXT_TOKENS.items():
            entry_id = f"{PROVIDER_SOURCE_ID}/{model}"
            if any(isinstance(p, dict) and p.get("id") == entry_id for p in providers):
                continue
            providers.append(
                {
                    "id": entry_id,
                    "enable": True,
                    "provider_source_id": PROVIDER_SOURCE_ID,
                    "model": model,
                    "modalities": ["text", "tool_use"],
                    "custom_extra_body": {},
                    "max_context_tokens": context_tokens,
                }
            )
            dirty = True

        if dirty:
            saved = await config.save_config_async()
            if saved and existing is None:
                logger.info("[minimax] 已保存提供商源 %s", PROVIDER_SOURCE_ID)

    async def _retire_native_providers(self, *, stale_only: bool) -> tuple[int, int]:
        """按类的来源识别旧模块，只关闭仍占有该 ID 的原生实例。"""
        manager = self.context.provider_manager
        terminated = failed = 0
        for inst in list(manager.provider_insts):
            if not owns_provider_adapter_type(self):
                break
            cls = type(inst)
            if (
                cls.__module__ != MiniMaxCodeProvider.__module__
                or cls.__qualname__ != MiniMaxCodeProvider.__qualname__
                or (stale_only and cls is MiniMaxCodeProvider)
                or getattr(inst, "_minimax_runtime_owner", None) is not None
            ):
                continue
            pid = inst.provider_config["id"]
            if manager.inst_map.get(pid) is not inst:
                continue
            # 宿主按 ID 在 await 后删除映射；这里先摘下旧对象，再等待它关闭。
            self._detach_provider_instance(inst)
            try:
                await inst.terminate()
                terminated += 1
            except Exception as e:
                if owns_provider_adapter_type(self) and pid not in manager.inst_map:
                    manager.inst_map[pid] = inst
                    manager.provider_insts.append(inst)
                failed += 1
                logger.warning(f"[minimax] 终止旧供应商实例 {pid} 失败: {e}")
        return terminated, failed

    async def _sweep_native_provider_instances(self) -> None:
        terminated, failed = await self._retire_native_providers(stale_only=False)
        if terminated or failed:
            failures = f"{failed} 个终止失败，" if failed else ""
            logger.info(
                f"[minimax] 已终止 {terminated} 个旧供应商实例，{failures}重载后自动恢复"
            )

    async def _recover_provider_instances(self) -> None:
        """热环境（插件重载或登录同步）下恢复原生供应商实例。

        终止旧模块残留实例，按启用的 minimax_account 来源下仍启用的模型条目补加载；
        健康实例跳过；冷启动交给 AstrBot 原生加载。
        """
        if not owns_provider_adapter_type(self):
            return
        manager = self.context.provider_manager
        config = self.context.get_config()
        hot = getattr(manager, _PROVIDER_HOT_FLAG, False) or bool(
            manager.provider_insts or manager.inst_map
        )
        if not hot:
            logger.debug("[minimax] 冷启动：供应商实例交由 AstrBot 原生加载")
            return
        provider_sources = config.get("provider_sources")
        provider_entries = config.get("provider")
        if not isinstance(provider_sources, list) or not isinstance(
            provider_entries, list
        ):
            logger.warning(
                "[minimax] provider 配置格式异常（应为列表），跳过供应商实例恢复"
            )
            return
        source_types = {}
        disabled_sources = set()
        for source in provider_sources:
            if not isinstance(source, dict):
                continue
            source_types[source.get("id")] = source.get("type")
            if source.get("enable", True) is False:
                disabled_sources.add(source.get("id"))
        entries = [
            entry
            for entry in provider_entries
            if isinstance(entry, dict)
            and source_types.get(entry.get("provider_source_id")) == PROVIDER_TYPE
            and entry.get("provider_source_id") not in disabled_sources
        ]
        terminated, terminated_failed = await self._retire_native_providers(stale_only=True)
        loaded = load_failed = 0
        for entry in entries:
            if not owns_provider_adapter_type(self):
                return
            pid = str(entry.get("id") or "")
            if not entry.get("enable", True):
                continue
            if pid in manager.inst_map:
                continue
            try:
                await manager.load_provider(dict(entry))
            except Exception as e:
                load_failed += 1
                logger.warning(
                    f"[minimax] 恢复模型 {pid} 失败（下次同步或重载插件可重试）: {e}"
                )
                continue
            if pid not in manager.inst_map:
                load_failed += 1
                logger.warning(f"[minimax] 模型 {pid} 加载后未进入实例表（可能被 AstrBot 跳过）")
                continue
            loaded += 1
        pending = terminated_failed + load_failed
        if pending:
            logger.warning(
                f"[minimax] 供应商实例恢复结果：成功终止 {terminated} 个旧实例，"
                f"成功加载 {loaded} 个模型，{pending} 项待重试失败"
            )
        elif terminated or loaded:
            logger.info(
                f"[minimax] 供应商实例恢复完成：终止 {terminated} 个旧实例，加载 {loaded} 个模型"
            )
        else:
            logger.debug("[minimax] 供应商实例均为最新，无需恢复")
        # 有待恢复失败项时保留热标记，下次同步或显式恢复可重试
        if owns_provider_adapter_type(self):
            setattr(manager, _PROVIDER_HOT_FLAG, bool(pending))

    # ------------------------------------------------------------------
    # 自动签到
    # ------------------------------------------------------------------

    async def _auto_signin_loop(self) -> None:
        """自动签到：启动即巡检一次，此后每 30 分钟一次；上游按天幂等。"""
        logger.info("[minimax] 自动签到已开启（每 30 分钟巡检）")
        while True:
            try:
                await self._auto_signin_once()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning(f"[minimax] 自动签到任务异常: {e}")
            await asyncio.sleep(30 * 60)

    async def _auto_signin_once(self) -> None:
        today = _time.strftime("%Y-%m-%d")
        if self._signin_claimed_day == today:
            return
        if not self._token_store.load():
            return
        try:
            result = await self._account.signin_claim()
        except MiniMaxError as e:
            logger.warning(f"[minimax] 自动签到失败: {e}")
            return
        self._signin_claimed_day = today
        logger.info(
            f"[minimax] 自动签到完成：第 {result.get('day_no')} 天，积分 {result.get('points')}"
        )

    @staticmethod
    def _matrix_error_text(exc: MiniMaxError) -> str:
        """AUTH 错误保留 /minimax_login 指引，其余走友好文案。"""
        if exc.category is ErrorCategory.AUTH:
            return str(exc)
        return friendly_message(exc)

    # ------------------------------------------------------------------
    # 账号指令：登录 / 登出 / 签到 / 用量
    # ------------------------------------------------------------------

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("minimax_login")
    async def minimax_login(self, event: AstrMessageEvent):
        """登录 MiniMax 账号（OAuth 设备授权），解锁对话供应商与全部功能。"""
        session_key = getattr(event, "unified_msg_origin", "") or event.message_str
        if session_key in self._login_sessions:
            yield event.plain_result("当前会话已有进行中的登录流程，请先完成或等待超时。")
            return
        self._login_sessions.add(session_key)
        try:
            async for result in self._run_login_flow(event):
                yield result
        finally:
            self._login_sessions.discard(session_key)

    async def _run_login_flow(self, event: AstrMessageEvent):
        """两阶段登录：1) 会话内选择区域；2) 设备授权 + 自动轮询绑定。"""
        generation = self._login_generation
        yield event.plain_result(
            "请选择 MiniMax 账号服务区域：\n"
            "1. 国内站 (cn) - account.minimax.cn\n"
            "2. 国际站 (global) - account.minimax.io\n"
            "输入 1 或 2 继续，输入 c 取消。（60 秒内有效）"
        )
        choice: dict[str, str] = {}
        initiator_id = event.get_sender_id()

        @session_waiter(timeout=60)
        async def region_waiter(controller: SessionController, ev: AstrMessageEvent):
            if ev.get_sender_id() != initiator_id:
                controller.keep(60, reset_timeout=False)  # 群聊中忽略非发起人的回复
                return
            text = ev.message_str.strip().lower()
            if text in {"1", "cn", "国内", "国内站"}:
                choice["region"] = "cn"
            elif text in {"2", "global", "en", "国际", "国际站", "海外"}:
                choice["region"] = "global"
            elif text in {"c", "cancel", "取消"}:
                choice["region"] = ""
            else:
                await ev.send(ev.plain_result("输入无效，请输入 1、2 或 c。"))
                controller.keep(60, reset_timeout=True)
                return
            controller.stop()

        try:
            await region_waiter(event)
        except TimeoutError:
            yield event.plain_result("登录已超时取消。")
            return
        region = choice.get("region")
        if region is None:
            yield event.plain_result("登录流程已结束。")
            return
        if not region:
            yield event.plain_result("已取消登录。")
            return

        if not self._login_is_current(generation):
            yield event.plain_result("本次登录已取消。")
            return
        try:
            auth_info = await self._oauth.start_device_authorization(region)
        except OAuthError as e:
            yield event.plain_result(f"发起设备授权失败: {e}")
            return
        yield event.plain_result(
            "请打开链接完成 MiniMax 账号授权：\n"
            f"{auth_info.verification_uri_complete}\n"
            f"验证码：{auth_info.user_code}\n"
            f"有效期：{max(1, auth_info.expires_in // 60)} 分钟\n"
            "授权完成后，Bot 将自动完成登录绑定。"
        )
        if not self._login_is_current(generation):
            yield event.plain_result("本次登录已取消。")
            return
        try:
            token = await self._oauth.poll_device_token(auth_info, region, max_wait=600)
        except OAuthError as e:
            if e.code == "access_denied":
                yield event.plain_result("授权已被拒绝。")
            elif e.code == "expired_token":
                yield event.plain_result("授权已超时，请重新发起 /minimax_login。")
            else:
                yield event.plain_result(f"登录失败: {e}")
            return
        if not self._login_is_current(generation):
            yield event.plain_result("本次登录已取消。")
            return
        self._token_store.save(token)
        has_key = await self._sync_login_key(refetch=True)
        if self._login_is_current(generation):
            await self._sync_provider_source()
            await self._refresh_media_defaults()
        if not self._login_is_current(generation):
            yield event.plain_result("本次登录已取消。")
            return
        state = self._provider_source_state
        if state == "user_managed":
            extra = (
                f"\n检测到已手动创建的提供商源 {PROVIDER_SOURCE_ID}，"
                "插件不会接管，请在会话或 Agent 设置中选择它。"
            )
        elif state == "conflict":
            extra = (
                f"\n提供商源 ID {PROVIDER_SOURCE_ID} 已被其他配置占用，已回退为运行时注册，"
                f"会话/Agent 设置中仍可直接选择 {PROVIDER_ID}。"
            )
        elif state == "disabled":
            extra = (
                "\n已关闭自动创建提供商源：请管理员前往 WebUI「模型供应商 → 新增供应商」，"
                f"选择 {PROVIDER_TYPE} 并添加提供商源与模型；请求区域会自动跟随本次登录。"
            )
        elif state == "managed":
            extra = (
                f"\n已在「模型供应商」页注册提供商源 {PROVIDER_SOURCE_ID}"
                f"（默认模型 {' / '.join(DEFAULT_MODELS)}，可继续添加自定义模型），"
                "会话或 Agent 设置选择后对话走 MiniMax 官方通道（消耗订阅额度与签到积分）。"
            )
        else:
            extra = "\n提供商源同步未完成，详见日志。"
        yield event.plain_result(
            f"MiniMax 账号登录成功（{'国内站' if region == 'cn' else '国际站'}）！\n"
            "已解锁对话供应商、生图、视频、联网搜索与签到积分能力。"
            + extra
            + self._login_key_notice(has_key)
        )

    def _login_is_current(self, generation: int) -> bool:
        return self._terminate_task is None and generation == self._login_generation

    async def _logout(self) -> bool:
        self._login_generation += 1
        token = self._token_store.load()
        self._token_store.clear()
        self._api_key_store.clear()
        await self._sync_login_key()
        if token is None:
            return False
        await self._oauth.revoke(token.refresh_token, token.region)
        return True

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("minimax_logout")
    async def minimax_logout(self, event: AstrMessageEvent):
        """退出 MiniMax 账号登录并清除本地 Token。"""
        if not await self._logout():
            yield event.plain_result("当前未登录 MiniMax 账号。")
            return
        await self._unregister_llm_provider()
        yield event.plain_result(
            "已退出 MiniMax 账号登录。\n"
            f"若默认聊天模型为 {PROVIDER_SOURCE_ID}，请在 WebUI 切换其他供应商，"
            "否则对话会因未登录而失败。"
        )

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("minimax_signin")
    async def minimax_signin(self, event: AstrMessageEvent):
        """领取今日 MiniMax 签到积分（按天幂等，重复领取不叠加）。"""
        if not self._token_store.load():
            yield event.plain_result(
                "签到需要已登录的 MiniMax 账号，请管理员先发送 /minimax_login 完成绑定。"
            )
            return
        try:
            result = await self._account.signin_claim()
        except MiniMaxError as e:
            yield event.plain_result(f"签到失败：{self._matrix_error_text(e)}")
            return
        lines = [
            f"签到成功（第 {result.get('day_no')} 天），积分 +{result.get('points')}。"
        ]
        try:
            status = await self._account.signin_status()
            days = status.get("days")
            if isinstance(days, list) and days:
                lines.append(
                    f"签到周期共 {len(days)} 天，可用 /minimax_usage 查看积分详情。"
                )
        except MiniMaxError:
            pass
        yield event.plain_result("\n".join(lines))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("minimax_usage")
    async def minimax_usage(self, event: AstrMessageEvent):
        """查询 MiniMax 账号积分与套餐余量（需已登录）。"""
        if not self._token_store.load():
            yield event.plain_result(
                "用量查询需要已登录的 MiniMax 账号，请管理员先发送 /minimax_login 完成绑定。"
            )
            return
        lines: list[str] = []
        identity = None
        try:
            identity = await self._account.identity()
            lines.append(
                f"账号：{identity.user_name or identity.real_user_id}"
                f"（{identity.email or '邮箱未公开'}）"
            )
        except MiniMaxError as e:
            lines.append(f"账号信息获取失败：{self._matrix_error_text(e)}")

        fallback_text = "未知"
        try:
            pool = await self._account.credit_pool()
            fallback = pool.get("token_plan_credit_fallback_enabled")
            if fallback is not None:
                fallback_text = "已开启" if fallback else "未开启"
        except MiniMaxError as e:
            fallback_text = f"查询失败（{self._matrix_error_text(e)}）"
        balance = identity.credit_balance if identity else ""
        lines.append(f"积分余额：{balance or '未知'}（积分兜底：{fallback_text}）")

        try:
            details = await self._account.credit_details()
            items = details.get("details")
            if isinstance(items, list) and items:
                remain_total = 0.0
                for item in items[:3]:
                    if not isinstance(item, dict):
                        continue
                    expire = item.get("expire_at_ms")
                    expire_text = (
                        _time.strftime("%Y-%m-%d", _time.localtime(expire / 1000))
                        if isinstance(expire, (int, float))
                        else "未标注"
                    )
                    lines.append(
                        f"- 积分条目：剩余 {item.get('remaining_amount', '?')}"
                        f" / {item.get('granted_amount', '?')}，到期 {expire_text}"
                    )
                for item in items:
                    if isinstance(item, dict):
                        try:
                            remain_total += float(item.get("remaining_amount") or 0)
                        except (TypeError, ValueError):
                            pass
                lines.append(f"积分明细：共 {len(items)} 条，剩余合计 {remain_total:g}")
            else:
                lines.append("积分明细：暂无条目")
        except MiniMaxError as e:
            lines.append(f"积分明细查询失败：{self._matrix_error_text(e)}")

        try:
            group_id = identity.group_id if identity else ""
            remains = await self._account.remains(group_id)
            models = remains.get("model_remains")
            if isinstance(models, list) and models:
                for model in models[:5]:
                    if not isinstance(model, dict):
                        continue
                    normalized = normalize_model_quota(model)
                    windows = (normalized["current"], normalized["weekly"])
                    if any(
                        window["unavailable"] or window["remaining_percent"] is not None
                        for window in windows
                    ):
                        usage = "；".join(_format_model_quota_windows(normalized))
                    else:
                        usage = f"剩余 {model.get('usage_count', '?')} 次"
                    lines.append(f"- 套餐 {model.get('model_name', '?')}：{usage}")
            else:
                lines.append("套餐余量：暂无数据")
        except MiniMaxError as e:
            lines.append(f"套餐余量查询失败：{self._matrix_error_text(e)}")

        try:
            status = await self._account.signin_status()
            days = status.get("days")
            if isinstance(days, list):
                today = next(
                    (d for d in days if isinstance(d, dict) and d.get("is_today")), None
                )
                tip = (
                    f"今日第 {today.get('day_no')} 天（{today.get('points')} 积分）"
                    if today
                    else "今日暂无记录"
                )
                lines.append(f"签到：周期 {len(days)} 天，{tip}")
        except MiniMaxError:
            pass
        yield event.plain_result("\n".join(lines))

    # ------------------------------------------------------------------
    # 推理档位与模型发现指令
    # ------------------------------------------------------------------

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("minimax_effort")
    async def minimax_effort(self, event: AstrMessageEvent, level: str = ""):
        """查看或设置 MiniMax 推理档位（default/low/medium/high/xhigh/max）。"""
        raw = _command_tail(event, level).strip().lower()
        if not raw:
            yield event.plain_result(
                f"当前推理档位：{self._thinking_effort}\n"
                f"可选：{' / '.join(EFFORT_LEVELS)}\n"
                "default 跟随官方目录的 M4 默认策略；档位越高思考越深、消耗越大。\n"
                "设置示例：/minimax_effort high（改档后下一次请求生效）"
            )
            return
        if raw not in EFFORT_LEVELS:
            yield event.plain_result(
                f"无效档位：{raw}。可选：{' / '.join(EFFORT_LEVELS)}"
            )
            return
        previous = self._config.get("thinking_effort")
        self._config["thinking_effort"] = raw
        try:
            self._config.save_config()
        except OSError:
            if previous is None:
                self._config.pop("thinking_effort", None)
            else:
                self._config["thinking_effort"] = previous
            yield event.plain_result("配置保存失败，档位未修改。")
            return
        self._thinking_effort = raw
        yield event.plain_result(f"MiniMax 推理档位已设为：{raw}（下一次请求生效）")

    async def _media_model_command(
        self, event: AstrMessageEvent, raw: str, kind: str
    ) -> AsyncGenerator[MessageChain, None]:
        """图片/视频模型查看与切换的共用实现。"""
        kind_label = "图片" if kind == "image" else "视频"
        config_key = "image_model" if kind == "image" else "video_model"
        setting = (
            self._image_model_setting if kind == "image" else self._video_model_setting
        )
        raw = raw.strip()
        action = raw.lower()

        if not raw or action in {"list", "refresh"}:
            catalog = await media_model_discovery.get_catalog(
                kind, self._proxy or None, force_refresh=(action == "refresh")
            )
            lines = [f"当前{kind_label}模型设置：{setting}"]
            if setting == "auto":
                try:
                    resolved = (
                        await resolve_image_model("auto", self._proxy or None)
                        if kind == "image"
                        else await resolve_video_model(
                            "auto", self._proxy or None, self._region
                        )
                    )
                    lines.append(f"auto 实际选用：{resolved}")
                except Exception as e:
                    lines.append(f"auto 解析失败：{e}")
            lines.extend(_media_catalog_lines(catalog, kind_label=kind_label))
            lines.append(
                f"切换：/minimax_{kind}_model <模型ID>；恢复自动：/minimax_{kind}_model auto；"
                f"强制刷新目录：/minimax_{kind}_model refresh"
            )
            yield event.plain_result("\n".join(lines))
            return

        try:
            selection = normalize_media_model(raw, kind)
        except ValueError as e:
            yield event.plain_result(str(e))
            return
        previous = self._config.get(config_key)
        self._config[config_key] = selection
        try:
            self._config.save_config()
        except OSError:
            if previous is None:
                self._config.pop(config_key, None)
            else:
                self._config[config_key] = previous
            yield event.plain_result("配置保存失败，模型未修改。")
            return
        if kind == "image":
            self._image_model_setting = selection
        else:
            self._video_model_setting = selection
        await self._refresh_media_defaults()
        if selection == "auto":
            resolved = (
                self._image._default_model
                if kind == "image"
                else self._video._default_model
            )
            yield event.plain_result(
                f"{kind_label}模型已设为 auto，当前自动选用：{resolved}\n"
                "后续官方上新模型会自动跟进，无需升级插件。"
            )
        else:
            yield event.plain_result(
                f"{kind_label}模型已固定为：{selection}（不再自动替换，改回 auto 可恢复自动跟进）"
            )

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("minimax_image_model")
    async def minimax_image_model(self, event: AstrMessageEvent, model: str = ""):
        """查看/切换图片模型：auto 自动跟进官方最新，或固定模型 ID。"""
        raw = _command_tail(event, model)
        async for result in self._media_model_command(event, raw, "image"):
            yield result

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("minimax_video_model")
    async def minimax_video_model(self, event: AstrMessageEvent, model: str = ""):
        """查看/切换视频模型：auto 自动跟进官方最新，或固定模型 ID。"""
        raw = _command_tail(event, model)
        async for result in self._media_model_command(event, raw, "video"):
            yield result

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("minimax_models")
    async def minimax_models(self, event: AstrMessageEvent):
        """显示聊天/图片/视频在线模型目录（实时读取官方，失败自动回退）。"""
        region = self._provider_region() or self._region
        chat_models = await fetch_available_models(region)
        lines = [f"MiniMax 在线模型目录（区域 {region}）:"]
        if chat_models:
            lines.append("聊天模型（官方公开目录）: " + " / ".join(chat_models))
        else:
            lines.append(
                "聊天模型（目录不可用，内置回退）: " + " / ".join(DEFAULT_MODELS)
            )
        image_catalog = await media_model_discovery.get_catalog(
            "image", self._proxy or None
        )
        video_catalog = await media_model_discovery.get_catalog(
            "video", self._proxy or None
        )
        lines.extend(_media_catalog_lines(image_catalog, kind_label="图片"))
        lines.extend(_media_catalog_lines(video_catalog, kind_label="视频"))
        lines.append(f"媒体目录来源：{MEDIA_MODEL_CATALOG_URL}（缓存 6 小时，失败 5 分钟后重试）")
        yield event.plain_result("\n".join(lines))

    # ------------------------------------------------------------------
    # 额度指令
    # ------------------------------------------------------------------

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("minimax_quota")
    async def minimax_quota(self, event: AstrMessageEvent, *, index: str = ""):
        """查询 MiniMax API 额度。用法: /minimax_quota [序号] 或 /minimax_quota page <页码>"""
        all_keys: list[tuple[int, str]] = []
        if self._key_pool is not None:
            for s in self._key_pool._states:
                all_keys.append((s.index, s.key))
        else:
            all_keys.append((0, self._client.api_key or ""))

        page_size = 3
        raw_args = _command_tail(event, index)
        page = 1
        selected_index: int | None = None

        if raw_args:
            parts = raw_args.split()
            command = parts[0].lower()
            if command in {"page", "p"}:
                if len(parts) > 2:
                    yield event.plain_result("用法: /minimax_quota page <页码>")
                    return
                if len(parts) == 2:
                    try:
                        page = int(parts[1])
                    except ValueError:
                        yield event.plain_result(
                            "页码无效，请输入数字。如 /minimax_quota page 2"
                        )
                        return
                if page < 1:
                    yield event.plain_result("页码必须大于 0。")
                    return
            else:
                try:
                    selected_index = int(raw_args) - 1
                except ValueError:
                    yield event.plain_result(
                        "序号无效，请输入数字。如 /minimax_quota 1；翻页用 /minimax_quota page 2"
                    )
                    return

        if selected_index is not None:
            filtered = [(i, k) for i, k in all_keys if i == selected_index]
            if not filtered:
                yield event.plain_result(
                    f"Key 序号 {selected_index + 1} 不存在，共 {len(all_keys)} 个 Key。"
                )
                return
            keys_to_check = filtered
        else:
            total_pages = max(1, (len(all_keys) + page_size - 1) // page_size)
            if page > total_pages:
                yield event.plain_result(
                    f"页码 {page} 不存在，共 {total_pages} 页，{len(all_keys)} 个 Key。"
                )
                return
            start = (page - 1) * page_size
            keys_to_check = all_keys[start : start + page_size]

        async def _fetch(api_key: str):
            try:
                result = await self._quota.info(api_key)
                return result, normalize_quota_models(result.get("model_remains", []))
            except Exception as e:
                logger.warning(f"[minimax] 额度查询失败: {e}")
            return None, []

        tasks = [_fetch(k) for _, k in keys_to_check]
        results = await asyncio.gather(*tasks)

        lines: list[str] = []
        paged_multi_key = selected_index is None and len(all_keys) > 1
        pool_state = (
            {item["index"]: item for item in self._key_pool.get_summary()["keys"]}
            if self._key_pool is not None
            else {}
        )
        if paged_multi_key:
            total_pages = max(1, (len(all_keys) + page_size - 1) // page_size)
            lines.append(
                f"MiniMax Key 额度（第 {page}/{total_pages} 页，"
                f"每页最多 {page_size} 个，共 {len(all_keys)} 个 Key）:"
            )

        for (ki, key), (raw_result, model_remains) in zip(keys_to_check, results):
            masked = key[:4] + "..." + key[-4:] if len(key) > 8 else "***"
            if paged_multi_key:
                lines.append("")
                lines.append(f"Key [{ki + 1}] {masked}:")
            else:
                lines.append(f"Key [{ki + 1}] {masked} 额度:")
            state = pool_state.get(ki)
            if state is not None and not state["enabled"]:
                lines.append(f"  已停用：{state['disabled_reason'] or '原因未知'}")
            if (
                isinstance(raw_result, dict)
                and raw_result.get("kind") == "account_balance"
            ):
                lines.extend(_format_account_balance(raw_result))
            elif not model_remains:
                lines.append("查询失败或无额度信息。")
            else:
                for m in model_remains:
                    lines.append(f"- {m['model']}")
                    lines.extend(f"  {text}" for text in _format_model_quota_windows(m))
        if paged_multi_key:
            total_pages = max(1, (len(all_keys) + page_size - 1) // page_size)
            if page < total_pages:
                lines.append(f"\n下一页: /minimax_quota page {page + 1}")
            if page > 1:
                lines.append(f"上一页: /minimax_quota page {page - 1}")
        yield event.plain_result("\n".join(lines))

    # ------------------------------------------------------------------
    # 搜索策略：启动时禁用 AstrBot 自带搜索，强制只走 minimax_web_search
    # ------------------------------------------------------------------

    def _web_search_marker_path(self) -> Path:
        """本插件禁用自带搜索的标记文件（仅记录由本插件造成的禁用）。"""
        data_dir = Path(self._plugin_data_dir)
        data_dir.mkdir(parents=True, exist_ok=True)
        return data_dir / "websearch_force.marker"

    async def _apply_web_search_policy(self) -> None:
        """启动时按配置接管搜索入口。

        force_minimax_search 开启（默认）时关闭 AstrBot 自带联网搜索
        （provider_settings.web_search），使 minimax_web_search 成为唯一
        搜索通道；原值为开启时写标记文件，供终止/关闭开关时恢复。
        """
        if not self._force_minimax_search:
            await self._restore_web_search_policy()
            return
        try:
            conf = self.context.get_config()
            prov_settings = conf.get("provider_settings", {})
            if not isinstance(prov_settings, dict):
                logger.warning("[minimax] provider_settings 结构异常，跳过搜索策略")
                return
            if prov_settings.get("web_search", False):
                marker = self._web_search_marker_path()
                temp_marker = marker.with_suffix(".tmp")
                temp_marker.write_text("restore=true\n", encoding="utf-8")
                temp_marker.replace(marker)
                prov_settings["web_search"] = False
                conf.save_config()
                logger.info(
                    "[minimax] 已禁用 AstrBot 自带联网搜索，强制使用 minimax_web_search"
                )
            else:
                logger.info(
                    "[minimax] AstrBot 自带联网搜索本已关闭，搜索统一走 minimax_web_search"
                )
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[minimax] 应用搜索策略失败: {type(exc).__name__}")

    async def _restore_web_search_policy(self) -> None:
        """终止/关闭开关时恢复自带搜索（仅当禁用确由本插件造成）。"""
        marker = self._web_search_marker_path()
        if not marker.exists():
            return
        try:
            conf = self.context.get_config()
            prov_settings = conf.get("provider_settings", {})
            if isinstance(prov_settings, dict):
                prov_settings["web_search"] = True
                conf.save_config()
            marker.unlink(missing_ok=True)
            logger.info("[minimax] 已恢复 AstrBot 自带联网搜索开关")
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[minimax] 恢复搜索策略失败: {type(exc).__name__}")

    # ------------------------------------------------------------------
    # 全员媒体指令（LLM 工具的薄包装：解析参数 → 复用工具 → 回执兜底）
    # 进度提示与成果直发由工具本身承担；视频类默认后台执行避免阻塞会话。
    # ------------------------------------------------------------------

    async def _media_command(
        self,
        event: AstrMessageEvent,
        raw: str,
        *,
        mode: str,
        background: bool = False,
        usage: str,
    ) -> AsyncIterator:
        """四条媒体指令共用流程：解析 → 附图提取 → 编排 → 执行工具。"""
        flag_map = IMAGE_FLAG_MAP if mode in ("image", "edit_image") else VIDEO_FLAG_MAP
        try:
            prompt, kwargs = parse_media_args(raw, flag_map)
        except CommandArgsError as exc:
            yield event.plain_result(f"❌ {exc}\n用法: {usage}")
            return
        prompt, urls = strip_media_urls(prompt)
        if not prompt:
            yield event.plain_result(f"用法: {usage}")
            return
        components = event_components(event)
        try:
            chat_images = await resolve_message_media(
                collect_media_refs(components, images=True, videos=False),
                data_dir=str(self._plugin_data_dir),
                extra_allowed_dirs=self._extra_dirs,
                allow_trusted_local_path=True,
            )
        except CommandArgsError as exc:
            yield event.plain_result(f"❌ {exc}")
            return
        chat_videos = collect_media_refs(components, images=False, videos=True)
        try:
            tool_name, final_kwargs = plan_media_command(
                mode, prompt, kwargs, urls, chat_images, chat_videos
            )
        except CommandArgsError as exc:
            yield event.plain_result(f"❌ {exc}\n用法: {usage}")
            return
        tool = next(t for t in self._tools if t.name == tool_name)
        if background and not final_kwargs.get("noWait"):
            task = asyncio.create_task(
                self._run_media_command_tool(event, tool, final_kwargs)
            )
            self._media_tasks.add(task)
            task.add_done_callback(self._media_tasks.discard)
            yield event.plain_result(
                "🎬 已转入后台生成，进度与成品会自动发到本会话，无需重复提交喵～"
            )
            return
        try:
            raw_result = await tool.call(None, event=event, **final_kwargs)
        except Exception as exc:  # noqa: BLE001
            logger.error(f"[minimax] 媒体指令执行失败: {exc}")
            yield event.plain_result(f"❌ 执行失败: {exc}")
            return
        async for result in self._media_command_reply(event, raw_result):
            yield result

    async def _run_media_command_tool(
        self, event: AstrMessageEvent, tool, kwargs: dict
    ) -> None:
        """后台执行媒体指令：成品由工具直发，失败/未直发时补发回执。"""
        try:
            raw_result = await tool.call(None, event=event, **kwargs)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.error(f"[minimax] 后台媒体指令失败: {exc}")
            await self._safe_send(event, f"❌ 后台生成失败: {exc}")
            return
        payload = tool_payload(raw_result)
        if payload is None:
            return  # 直发哨兵：成品已发送
        lines = payload_reply_lines(payload)
        if payload.get("ok") and payload.get("file_path"):
            # 本地视频直发失败时的兜底：再尝试一次发送文件
            try:
                await event.send(
                    MessageChain(
                        chain=[Comp.File(name=Path(payload["file_path"]).name,
                                         file=payload["file_path"])]
                    )
                )
                return
            except Exception:  # noqa: BLE001
                pass
        await self._safe_send(event, "\n".join(lines))

    async def _safe_send(self, event: AstrMessageEvent, text: str) -> None:
        try:
            await event.send(event.plain_result(text))
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[minimax] 指令回执发送失败: {exc}")

    async def _media_command_reply(
        self, event: AstrMessageEvent, raw_result: str
    ) -> AsyncIterator:
        """工具结果 → 指令回执：哨兵不再回复；JSON 给兜底信息或图片。"""
        payload = tool_payload(raw_result)
        if payload is None:
            return  # 成果已直发
        if payload.get("ok"):
            paths = payload.get("file_paths") or []
            if paths:
                for path in paths:
                    yield event.image_result(str(path))
                return
            urls = payload.get("image_urls") or []
            if urls:
                yield event.image_result(str(urls[0]))
                return
        lines = payload_reply_lines(payload)
        if lines:
            yield event.plain_result("\n".join(lines))

    @filter.command("minimax_image")
    async def minimax_image_command(self, event: AstrMessageEvent, *, prompt: str = ""):
        """全员生图指令：/minimax_image <描述> [--model X --area 2K --ratio 16:9 --n 2 ...]；附带/引用图片或给出图片 URL 自动转改图。"""
        raw = _command_tail(event, prompt)
        async for result in self._media_command(
            event, raw, mode="image",
            usage="/minimax_image <画面描述> [--model 模型] [--area 1K|2K|4K] [--ratio 16:9] [--n 数量] [--ref 图片URL,...]；带图即改图",
        ):
            yield result

    @filter.command("minimax_edit_image")
    async def minimax_edit_image_command(self, event: AstrMessageEvent, *, prompt: str = ""):
        """全员改图指令：/minimax_edit_image <修改要求>，参考图来自附带/引用图片、正文 URL 或 --ref（需 H3 图片模型）。"""
        raw = _command_tail(event, prompt)
        async for result in self._media_command(
            event, raw, mode="edit_image",
            usage="/minimax_edit_image <修改要求> [--ref 图片URL,...] [--model H3图片模型]；参考图可附带/引用图片或直接给 URL",
        ):
            yield result

    @filter.command("minimax_video")
    async def minimax_video_command(self, event: AstrMessageEvent, *, prompt: str = ""):
        """全员视频生成指令：/minimax_video <描述> [--first-frame URL --duration 6 --resolution 768P ...]；默认后台生成，附图自动作首帧。"""
        raw = _command_tail(event, prompt)
        async for result in self._media_command(
            event, raw, mode="video", background=True,
            usage="/minimax_video <视频描述> [--model 模型] [--first-frame 图片] [--last-frame 图片] [--duration 秒] [--resolution 480P|768P|2K] [--ratio 16:9] [--no-wait]；附 1-2 张图自动作首/尾帧",
        ):
            yield result

    @filter.command("minimax_edit_video")
    async def minimax_edit_video_command(self, event: AstrMessageEvent, *, prompt: str = ""):
        """全员改视频指令：/minimax_edit_video <修改要求> --reference-video URL（或附带/引用图片、视频链接；需 H3 视频模型）。"""
        raw = _command_tail(event, prompt)
        async for result in self._media_command(
            event, raw, mode="edit_video", background=True,
            usage="/minimax_edit_video <修改要求> [--reference-video 视频URL,...] [--ref 图片URL,...] [--model H3视频模型] [--duration 秒]；参考媒体可给 URL 或附带图片",
        ):
            yield result