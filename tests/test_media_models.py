"""媒体模型自动发现离线测试：快照解析 + MockTransport 三级回退（不联网）。"""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest

from astrbot_plugin_minimax_provider import media_models

PLUGIN_PARENT = Path(__file__).resolve().parents[2]
SNAPSHOT_PATH = PLUGIN_PARENT / ".scratch_ref_mmx" / "models-intro.html"

# 快照缺失时的内嵌最小 fixture：结构与官方页一致（导航区 + 纯文本表格）
MINIMAL_HTML = """
<html><head><style>.x{color:red}</style>
<script>var fake = "MiniMax-Should-Not-Parse";</script></head>
<body>
<nav><a>语言模型</a><a>视频模型</a><a>图片模型</a><a>语音模型</a></nav>
<h2>语言模型</h2>
<table><tr><th>模型名称</th><th>介绍</th></tr>
<tr><td>MiniMax-M4</td><td>旗舰对话模型</td></tr></table>
<h3>历史模型</h3>
<table><tr><th>模型名称</th><th>介绍</th></tr>
<tr><td>MiniMax-M3</td><td>旧对话模型</td></tr></table>
<h2>视频模型</h2>
<table><tr><th>模型名称</th><th>介绍</th></tr>
<tr><td>MiniMax-H3</td><td>新一代视频模型</td></tr></table>
<h3>历史模型</h3>
<table><tr><th>模型名称</th><th>介绍</th></tr>
<tr><td>MiniMax Hailuo 2.3</td><td>视频生成</td></tr>
<tr><td>MiniMax Hailuo 2.3 Fast</td><td>图生视频</td></tr>
<tr><td>MiniMax Hailuo 02</td><td>1080p 原生</td></tr></table>
<h2>图片模型</h2>
<table><tr><th>模型名称</th><th>介绍</th></tr>
<tr><td>MiniMax-H3-Image</td><td>文生图与图片编辑</td></tr>
<tr><td>MiniMax-H3-Image-Highspeed</td><td>高速版本</td></tr></table>
<h3>历史模型</h3>
<table><tr><th>模型名称</th><th>介绍</th></tr>
<tr><td>image-01</td><td>文生图、图生图</td></tr>
<tr><td>image-01-live</td><td>画风增强</td></tr></table>
<h2>语音模型</h2>
<table><tr><th>模型名称</th><th>介绍</th></tr>
<tr><td>Speech-2.8-HD</td><td>语音 HD</td></tr></table>
</body></html>
"""

EXPECTED_IMAGE_CURRENT = ["MiniMax-H3-Image", "MiniMax-H3-Image-Highspeed"]
EXPECTED_IMAGE_HISTORY = ["image-01", "image-01-live"]
EXPECTED_VIDEO_CURRENT = ["MiniMax-H3"]
EXPECTED_VIDEO_HISTORY = [
    "MiniMax-Hailuo-2.3",
    "MiniMax-Hailuo-2.3-Fast",
    "MiniMax-Hailuo-02",
]


def _catalog_html() -> str:
    """优先用官方页本地快照；不存在则用内嵌最小 fixture。"""
    if SNAPSHOT_PATH.is_file():
        return SNAPSHOT_PATH.read_text(encoding="utf-8")
    return MINIMAL_HTML


@pytest.fixture
def transport(monkeypatch):
    """把请求固定在 MockTransport 上，同时记录 AsyncClient 构造参数。"""
    original = httpx.AsyncClient
    calls = []

    def install(handler):
        def factory(**kwargs):
            calls.append(kwargs)
            # 注意：proxy 只记录不透传——httpx 的代理 mount 会覆盖 MockTransport
            return original(
                transport=httpx.MockTransport(handler),
                timeout=kwargs.get("timeout"),
                follow_redirects=kwargs.get("follow_redirects", False),
            )

        monkeypatch.setattr(httpx, "AsyncClient", factory)
        return calls

    return install


# ---------------------------------------------------------------------------
# 解析
# ---------------------------------------------------------------------------


def test_parse_snapshot_expected_lists():
    sections = media_models.parse_media_models(_catalog_html())
    assert sections["image"]["current"] == EXPECTED_IMAGE_CURRENT
    assert sections["image"]["history"] == EXPECTED_IMAGE_HISTORY
    assert sections["video"]["current"] == EXPECTED_VIDEO_CURRENT
    assert sections["video"]["history"] == EXPECTED_VIDEO_HISTORY


def test_parse_excludes_language_voice_script_and_nav():
    sections = media_models.parse_media_models(MINIMAL_HTML)
    collected = [
        name
        for entry in sections.values()
        for bucket in entry.values()
        for name in bucket
    ]
    # 对话/语音模型、script 内伪造名、导航区文本都不得进入候选
    for excluded in ("MiniMax-M4", "MiniMax-M3", "Speech-2.8-HD", "MiniMax-Should-Not-Parse"):
        assert excluded not in collected


def test_parse_hailuo_display_only_converted_in_history():
    html = MINIMAL_HTML.replace(
        "<tr><td>MiniMax-H3</td><td>新一代视频模型</td></tr>",
        "<tr><td>MiniMax-H3</td><td>新一代视频模型</td></tr>"
        "<tr><td>MiniMax Hailuo 9.9</td><td>当前段显示名不应被收集</td></tr>",
    )
    sections = media_models.parse_media_models(html)
    assert sections["video"]["current"] == ["MiniMax-H3"]
    assert "MiniMax-Hailuo-9.9" not in sections["video"]["history"]


def test_parse_missing_table_raises():
    with pytest.raises(ValueError):
        media_models.parse_media_models("<html><body>页面改版了</body></html>")


def test_parse_table_without_models_raises():
    html = "<h2>图片模型</h2><table><tr><th>模型名称</th><th>介绍</th></tr></table>"
    with pytest.raises(ValueError):
        media_models.parse_media_models(html)


# ---------------------------------------------------------------------------
# normalize_media_model
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("value", ["auto", " AUTO ", "", "   "])
def test_normalize_auto_and_blank(value):
    assert media_models.normalize_media_model(value, "image") == "auto"
    assert media_models.normalize_media_model(value, "video") == "auto"


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (" MiniMax-H3-Image ", "MiniMax-H3-Image"),
        ("MiniMax-H3-Image-Highspeed", "MiniMax-H3-Image-Highspeed"),
        ("image-01", "image-01"),
        (" image-01-live ", "image-01-live"),
        ("IMAGE-01", "IMAGE-01"),  # 校验大小写不敏感，返回保留原样
        ("MiniMax-H3", "MiniMax-H3"),
        ("MiniMax-Hailuo-2.3-Fast", "MiniMax-Hailuo-2.3-Fast"),
        ("s2v-01", "s2v-01"),
        ("MiniMax-H3.5", "MiniMax-H3.5"),
    ],
)
def test_normalize_valid_keeps_original_case(value, expected):
    assert media_models.normalize_media_model(value, "image") == expected
    assert media_models.normalize_media_model(value, "video") == expected


@pytest.mark.parametrize(
    "value",
    [
        "gpt-image-2",
        "MiniMax M4",
        "MiniMax-",
        "image-02",
        "https://example.com",
        "MiniMax-H3 Image",
        "x" * 101,
        None,
        42,
    ],
)
def test_normalize_invalid_raises_chinese_error(value):
    with pytest.raises(ValueError, match="模型"):
        media_models.normalize_media_model(value, "image")


def test_normalize_invalid_kind_raises():
    with pytest.raises(ValueError):
        media_models.normalize_media_model("auto", "audio")


# ---------------------------------------------------------------------------
# 发现器：official / stale / builtin、TTL、force_refresh、并发合并
# ---------------------------------------------------------------------------


async def test_official_catalog_and_client_options(transport):
    requests = []

    async def handler(request):
        requests.append(request)
        return httpx.Response(200, text=_catalog_html())

    clients = transport(handler)
    discovery = media_models.MediaModelDiscovery()
    catalog = await discovery.get_catalog("image", "http://proxy.test")
    assert catalog["source"] == "official"
    assert catalog["warning"] == ""
    assert catalog["models"] == EXPECTED_IMAGE_CURRENT
    assert catalog["current"] == EXPECTED_IMAGE_CURRENT
    assert catalog["history"] == EXPECTED_IMAGE_HISTORY
    assert clients[0]["proxy"] == "http://proxy.test"
    assert clients[0]["timeout"] == 15
    assert clients[0]["follow_redirects"] is False
    assert str(requests[0].url) == media_models.MEDIA_MODEL_CATALOG_URL
    assert requests[0].headers["accept"] == "text/html"
    # 公开页发现不得携带任何凭据
    assert "authorization" not in requests[0].headers
    assert "cookie" not in requests[0].headers


async def test_coalescing_ttl_and_force_refresh(monkeypatch, transport):
    requests = []
    clock = [100.0]
    monkeypatch.setattr(media_models.time, "monotonic", lambda: clock[0])

    async def handler(request):
        requests.append(request)
        await asyncio.sleep(0)
        return httpx.Response(200, text=_catalog_html())

    transport(handler)
    discovery = media_models.MediaModelDiscovery()
    results = await asyncio.gather(
        *(discovery.get_catalog("image") for _ in range(5))
    )
    assert len(requests) == 1  # 并发合并为一次请求
    assert all(r["models"][0] == "MiniMax-H3-Image" for r in results)
    # 视频类别共享同一次抓取
    video = await discovery.get_catalog("video")
    assert len(requests) == 1
    assert video["models"] == EXPECTED_VIDEO_CURRENT
    clock[0] += media_models.MEDIA_MODEL_CACHE_SECONDS + 1
    await discovery.get_catalog("image")
    assert len(requests) == 2  # TTL 过期后重新抓取
    await discovery.get_catalog("image", force_refresh=True)
    assert len(requests) == 3  # force_refresh 立即抓取


async def test_stale_kept_then_retry_and_recovery(monkeypatch, transport):
    clock = [100.0]
    monkeypatch.setattr(media_models.time, "monotonic", lambda: clock[0])
    responses = iter(
        [
            httpx.Response(200, text=_catalog_html()),
            httpx.Response(503, text="sensitive upstream body"),
            httpx.Response(200, text=MINIMAL_HTML),
        ]
    )
    requests = []

    def handler(request):
        requests.append(request)
        return next(responses)

    transport(handler)
    discovery = media_models.MediaModelDiscovery()
    await discovery.get_catalog("image")
    stale = await discovery.get_catalog("image", force_refresh=True)
    assert stale["source"] == "stale"
    assert stale["models"] == EXPECTED_IMAGE_CURRENT
    assert "HTTP 503" in stale["warning"]
    assert "sensitive" not in stale["warning"]  # 不回显响应体
    # 失败重试窗口内不再发请求
    assert await discovery.get_catalog("image") == stale
    assert len(requests) == 2
    clock[0] += media_models.MEDIA_MODEL_RETRY_SECONDS + 1
    recovered = await discovery.get_catalog("image")
    assert recovered["source"] == "official"
    assert recovered["warning"] == ""
    assert len(requests) == 3


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(200, text="<html><body>页面改版了</body></html>"),
        httpx.Response(302, headers={"location": "https://other.example"}),
        httpx.Response(
            200, content=b"x" * (media_models.MEDIA_MODEL_CATALOG_MAX_BYTES + 1)
        ),
    ],
)
async def test_first_failure_falls_back_to_builtin(transport, response):
    transport(lambda _: response)
    discovery = media_models.MediaModelDiscovery()
    for kind, builtin in (
        ("image", media_models.FALLBACK_IMAGE_MODELS),
        ("video", media_models.FALLBACK_VIDEO_MODELS),
    ):
        result = await discovery.get_catalog(kind)
        assert result["source"] == "builtin"
        assert result["models"] == list(builtin)
        assert result["current"] == []
        assert result["history"] == []
        assert result["warning"]


async def test_network_error_falls_back_to_builtin(transport):
    def handler(request):
        raise httpx.ConnectError("offline", request=request)

    transport(handler)
    discovery = media_models.MediaModelDiscovery()
    result = await discovery.get_catalog("video")
    assert result["source"] == "builtin"
    assert result["models"] == list(media_models.FALLBACK_VIDEO_MODELS)
    assert "ConnectError" in result["warning"]


async def test_empty_current_uses_history_plus_builtin(transport):
    html = (
        "<h2>图片模型</h2>"
        "<table><tr><th>模型名称</th><th>介绍</th></tr></table>"
        "<h3>历史模型</h3>"
        "<table><tr><th>模型名称</th><th>介绍</th></tr>"
        "<tr><td>image-01</td><td>文生图</td></tr>"
        "<tr><td>image-01-live</td><td>画风增强</td></tr></table>"
    )
    transport(lambda _: httpx.Response(200, text=html))
    discovery = media_models.MediaModelDiscovery()
    result = await discovery.get_catalog("image")
    assert result["source"] == "official"
    assert result["current"] == []
    assert result["history"] == ["image-01", "image-01-live"]
    assert result["models"] == [
        "image-01",
        "image-01-live",
        "MiniMax-H3-Image",
        "MiniMax-H3-Image-Highspeed",
    ]


async def test_custom_url_and_ttl_overrides(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(media_models.time, "monotonic", lambda: clock[0])
    requests = []

    def handler(request):
        requests.append(str(request.url))
        return httpx.Response(200, text=MINIMAL_HTML)

    discovery = media_models.MediaModelDiscovery(
        catalog_url="https://example.test/models",
        cache_seconds=10,
        retry_seconds=2,
        transport=httpx.MockTransport(handler),
    )
    await discovery.get_catalog("image")
    assert requests == ["https://example.test/models"]
    clock[0] = 9.0
    await discovery.get_catalog("image")
    assert len(requests) == 1
    clock[0] = 10.0
    await discovery.get_catalog("image")
    assert len(requests) == 2


async def test_get_catalog_invalid_kind_raises():
    discovery = media_models.MediaModelDiscovery()
    with pytest.raises(ValueError):
        await discovery.get_catalog("audio")


# ---------------------------------------------------------------------------
# resolve：手动不联网、auto 取当前段第一、视频区域过滤
# ---------------------------------------------------------------------------


async def test_manual_model_never_uses_network(monkeypatch):
    catalog = AsyncMock(side_effect=AssertionError("手动选择不应触发目录发现"))
    monkeypatch.setattr(media_models.media_model_discovery, "get_catalog", catalog)
    assert (
        await media_models.resolve_image_model(" MiniMax-H3-Image ")
        == "MiniMax-H3-Image"
    )
    assert (
        await media_models.resolve_video_model("MiniMax-Hailuo-2.3", region="global")
        == "MiniMax-Hailuo-2.3"
    )
    with pytest.raises(ValueError):
        await media_models.resolve_image_model("gpt-image-2")
    catalog.assert_not_awaited()


async def test_resolve_auto_image_takes_first_current(monkeypatch):
    catalog = AsyncMock(
        return_value={
            "models": ["MiniMax-H3-Image", "MiniMax-H3-Image-Highspeed"],
            "current": ["MiniMax-H3-Image"],
            "history": [],
            "source": "official",
            "warning": "",
        }
    )
    monkeypatch.setattr(media_models.media_model_discovery, "get_catalog", catalog)
    assert await media_models.resolve_image_model("auto", "http://proxy.test") == "MiniMax-H3-Image"
    catalog.assert_awaited_once_with("image", "http://proxy.test")


@pytest.mark.parametrize(
    ("region", "expected"),
    [("cn", "MiniMax-H3"), ("global", "MiniMax-H3-MG")],
)
async def test_resolve_video_filters_by_region(monkeypatch, region, expected):
    catalog = AsyncMock(
        return_value={
            "models": ["MiniMax-H3-MG", "MiniMax-H3"],
            "current": ["MiniMax-H3-MG", "MiniMax-H3"],
            "history": [],
            "source": "official",
            "warning": "",
        }
    )
    monkeypatch.setattr(media_models.media_model_discovery, "get_catalog", catalog)
    assert await media_models.resolve_video_model("auto", region=region) == expected


async def test_resolve_video_skips_unknown_h3_and_keeps_legacy(monkeypatch):
    catalog = AsyncMock(
        return_value={
            "models": ["MiniMax-H3-Future", "MiniMax-Hailuo-2.3"],
            "current": ["MiniMax-H3-Future", "MiniMax-Hailuo-2.3"],
            "history": [],
            "source": "official",
            "warning": "",
        }
    )
    monkeypatch.setattr(media_models.media_model_discovery, "get_catalog", catalog)
    # 未知 H3 变体被跳过；旧 Hailuo 模型走 V1，不做 H3 区域过滤
    assert await media_models.resolve_video_model("auto", region="cn") == "MiniMax-Hailuo-2.3"


async def test_resolve_video_degrades_without_mmx(monkeypatch):
    monkeypatch.setattr(media_models, "h3_video_model", None)
    catalog = AsyncMock(
        return_value={
            "models": ["MiniMax-H3-MG", "MiniMax-H3"],
            "current": ["MiniMax-H3-MG", "MiniMax-H3"],
            "history": [],
            "source": "official",
            "warning": "",
        }
    )
    monkeypatch.setattr(media_models.media_model_discovery, "get_catalog", catalog)
    # mmx 能力表缺失时降级为不过滤，直接取第一个
    assert await media_models.resolve_video_model("auto", region="cn") == "MiniMax-H3-MG"