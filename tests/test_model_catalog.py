"""聊天模型公开目录解析、推理档位与地区缓存离线回退测试（MockTransport）。"""

from __future__ import annotations

import asyncio
from functools import partial

import httpx
import pytest

catalog = pytest.importorskip("astrbot_plugin_minimax_provider.mmx.model_catalog")

EffortPolicy = catalog.EffortPolicy
ModelCatalog = catalog.ModelCatalog
RegionalCatalogCache = catalog.RegionalCatalogCache
_parse_catalog = catalog._parse_catalog
fetch_model_catalog = catalog.fetch_model_catalog


def public_catalog(models, *, ttl=300, order=None):
    """构造与桌面端一致的公开目录 payload（含无关 provider 干扰项）。"""
    config = {"models": models, "model_order": list(models) if order is None else order}
    return {
        "ttlSeconds": ttl,
        "providers": [
            {"providerId": "other", "config": {"models": {"X": {}}}},
            {"providerId": "minimax", "config": config},
        ],
    }


def _cache_transport(monkeypatch, handler):
    """把缓存内部的目录抓取固定到 MockTransport 上。"""
    fetch = partial(
        catalog.fetch_model_catalog, transport=httpx.MockTransport(handler)
    )
    monkeypatch.setattr(catalog, "fetch_model_catalog", fetch)


# ---------------------------------------------------------------------------
# _parse_catalog
# ---------------------------------------------------------------------------


def test_parse_catalog_order_dedup_and_ttl():
    order = ["MiniMax-M4", "MiniMax-M3.1-Flash", "MiniMax-M3", "catalog-only"]
    models = dict.fromkeys(reversed(order), {})
    result = _parse_catalog(public_catalog(models, order=order, ttl=7), "cn")
    assert result.models == tuple(order)
    assert result.ttl_seconds == 7


def test_parse_catalog_invalid_order_falls_back_to_model_keys():
    payload = public_catalog({"MiniMax-M4": {}, "MiniMax-M3": {}}, order=["不存在", 42])
    result = _parse_catalog(payload, "cn")
    assert result.models == ("MiniMax-M4", "MiniMax-M3")


def test_parse_catalog_rejects_malformed_payloads():
    for payload in (
        None,
        [],
        {},
        {"providers": "no"},
        {"providers": [{"providerId": "other", "config": {"models": {"X": {}}}}]},
        {"providers": [{"providerId": "minimax", "config": {"models": {}}}]},
    ):
        assert _parse_catalog(payload, "cn") is None


def test_parse_catalog_m4_effort_options_and_default():
    payload = public_catalog(
        {"MiniMax-M4": {"effort_options": ["default", "medium", "catalog-only"],
                        "default_effort": "medium"}}
    )
    result = _parse_catalog(payload, "cn")
    assert result.m4.options == ("default", "medium", "catalog-only")
    assert result.m4.default == "medium"


def test_parse_catalog_invalid_default_uses_middle_option():
    payload = public_catalog(
        {"MiniMax-M4": {"effort_options": ["max", "low", "medium", "high"],
                        "default_effort": "unlisted"}}
    )
    result = _parse_catalog(payload, "global")
    assert result.m4.default == "medium"  # 4 项取中间第 2 项


def test_parse_catalog_without_m4_keeps_region_policy():
    payload = public_catalog({"MiniMax-M3": {}})
    cn = _parse_catalog(payload, "cn")
    glob = _parse_catalog(payload, "global")
    assert cn.m4.default == "default" and "default" in cn.m4.options
    assert glob.m4.default == "max" and "default" not in glob.m4.options


@pytest.mark.parametrize("ttl", [0, -1, "300", 3.5, None])
def test_parse_catalog_invalid_ttl_uses_default(ttl):
    result = _parse_catalog(public_catalog({"MiniMax-M3": {}}, ttl=ttl), "cn")
    assert result.ttl_seconds == 300


# ---------------------------------------------------------------------------
# EffortPolicy
# ---------------------------------------------------------------------------


def test_effort_policy_resolve():
    policy = EffortPolicy(("low", "medium", "high", "default"), "medium")
    assert policy.resolve(["high", "low"]) == "high"
    assert policy.resolve(["default"]) == "medium"
    assert policy.resolve([" HIGH "]) == "high"
    assert policy.resolve(["invalid", None]) == "medium"
    assert policy.resolve([]) == "medium"


# ---------------------------------------------------------------------------
# fetch_model_catalog（MockTransport）
# ---------------------------------------------------------------------------


async def test_fetch_model_catalog_cn_request_shape():
    seen = {}

    def handler(request):
        seen["path"] = request.url.path
        seen["params"] = dict(request.url.params)
        seen["host"] = request.url.host
        return httpx.Response(
            200, json=public_catalog({"MiniMax-M4": {}, "online-only": {}})
        )

    result = await fetch_model_catalog("cn", transport=httpx.MockTransport(handler))
    assert seen["path"] == "/mavis/api/v1/models"
    assert seen["params"] == {"region": "cn", "buildEnv": "prod"}
    assert seen["host"] == "agent.minimax.cn"
    assert result.models == ("MiniMax-M4", "online-only")


async def test_fetch_model_catalog_global_uses_en_region():
    seen = {}

    def handler(request):
        seen["params"] = dict(request.url.params)
        seen["host"] = request.url.host
        return httpx.Response(200, json=public_catalog({"MiniMax-M4": {}}))

    await fetch_model_catalog("global", transport=httpx.MockTransport(handler))
    assert seen["params"]["region"] == "en"
    assert seen["host"] == "agent.minimax.io"


@pytest.mark.parametrize(
    "response",
    [httpx.Response(503), httpx.Response(200, text="not json"), httpx.Response(200, json={})],
)
async def test_fetch_model_catalog_failure_returns_none(response):
    result = await fetch_model_catalog(
        "cn", transport=httpx.MockTransport(lambda _: response)
    )
    assert result is None


async def test_fetch_model_catalog_network_error_returns_none():
    def handler(request):
        raise httpx.ConnectError("offline", request=request)

    assert await fetch_model_catalog("cn", transport=httpx.MockTransport(handler)) is None


# ---------------------------------------------------------------------------
# RegionalCatalogCache：离线回退、TTL、备用列表
# ---------------------------------------------------------------------------


async def test_cache_offline_fallback_uses_region_policy(monkeypatch):
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(503)

    _cache_transport(monkeypatch, handler)
    cache = RegionalCatalogCache(["MiniMax-M3.1-Flash", "MiniMax-M3", "MiniMax-M4"])
    cn = await cache.get("cn")
    assert cn.models == ("MiniMax-M3.1-Flash", "MiniMax-M3", "MiniMax-M4")
    assert cn.m4.default == "default"
    glob = await cache.get("global")
    assert glob.m4.default == "max"
    assert len(requests) == 2  # 每个地区各抓一次


async def test_cache_ttl_and_recovery(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(catalog, "monotonic", lambda: clock[0])
    state = {"fail": True}
    requests = []

    def handler(request):
        requests.append(request)
        if state["fail"]:
            return httpx.Response(503)
        return httpx.Response(
            200,
            json=public_catalog(
                {"MiniMax-M4": {"effort_options": ["low"], "default_effort": "low"}},
                ttl=7,
            ),
        )

    _cache_transport(monkeypatch, handler)
    cache = RegionalCatalogCache(["MiniMax-M4"])
    first = await cache.get("cn")
    assert first.m4.default == "default"  # 离线快照
    await cache.get("cn")
    assert len(requests) == 1  # 离线结果也按 TTL 缓存（默认 300s）
    state["fail"] = False
    clock[0] += 301
    second = await cache.get("cn")
    assert second.models == ("MiniMax-M4",)
    assert second.m4.default == "low"
    assert len(requests) == 2
    clock[0] += 6
    await cache.get("cn")
    assert len(requests) == 2  # 在线 TTL=7s 内不重抓
    clock[0] += 1
    await cache.get("cn")
    assert len(requests) == 3


async def test_cache_fallback_models_merge_and_dedup(monkeypatch):
    _cache_transport(monkeypatch, lambda _: httpx.Response(503))
    cache = RegionalCatalogCache(["MiniMax-M3", "MiniMax-M4"])

    async def fallback():
        return ["MiniMax-M4", "custom-model"]

    result = await cache.get("cn", fallback)
    assert result.models == ("MiniMax-M4", "custom-model", "MiniMax-M3")


async def test_cache_fallback_exception_is_swallowed(monkeypatch):
    _cache_transport(monkeypatch, lambda _: httpx.Response(503))
    cache = RegionalCatalogCache(["MiniMax-M4"])

    async def broken():
        raise RuntimeError("备用列表不可用")

    result = await cache.get("cn", broken)
    assert result.models == ("MiniMax-M4",)


async def test_cache_concurrent_requests_coalesce(monkeypatch):
    requests = []

    async def handler(request):
        requests.append(request)
        await asyncio.sleep(0)
        return httpx.Response(200, json=public_catalog({"MiniMax-M4": {}}))

    _cache_transport(monkeypatch, handler)
    cache = RegionalCatalogCache(["MiniMax-M4"])
    results = await asyncio.gather(*(cache.get("cn") for _ in range(5)))
    assert len(requests) == 1
    assert all(r.models == ("MiniMax-M4",) for r in results)