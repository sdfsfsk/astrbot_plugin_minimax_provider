"""OAuth 设备码流程与凭据存储离线测试（MockTransport，不联网）。

改编自 mmx 参考仓库 tests/test_oauth.py，兼容增强后的存储实现：
Windows DPAPI 信封 / POSIX 0600 / filelock 跨进程锁 / compare_and_save CAS。
"""

from __future__ import annotations

import base64
import hashlib
import importlib.util
import json
import os
import time
from urllib.parse import parse_qs

import httpx
import pytest

oauth = pytest.importorskip("astrbot_plugin_minimax_provider.mmx.oauth")

ApiKeyStore = oauth.ApiKeyStore
DeviceAuthInfo = oauth.DeviceAuthInfo
OAuthClient = oauth.OAuthClient
OAuthError = oauth.OAuthError
OAuthToken = oauth.OAuthToken
TokenStore = oauth.TokenStore
generate_pkce = oauth.generate_pkce


def _dpapi_available() -> bool:
    return os.name == "nt" and importlib.util.find_spec("win32crypt") is not None


def _form(request: httpx.Request) -> dict[str, str]:
    return {k: v[0] for k, v in parse_qs(request.content.decode()).items()}


async def _no_sleep(seconds: float) -> None:
    return None


def _make_client(handler, sleep=None) -> OAuthClient:
    transport = httpx.MockTransport(handler)
    return OAuthClient(
        http=httpx.AsyncClient(transport=transport), sleep=sleep or _no_sleep
    )


def _auth_info(**overrides) -> DeviceAuthInfo:
    base = dict(
        device_code="dc-1",
        user_code="UC-1",
        code_verifier="verifier-1",
        verification_uri="https://example.com/device",
        verification_uri_complete="https://example.com/device?code=UC-1",
        expires_in=600,
        interval=1.0,
    )
    base.update(overrides)
    return DeviceAuthInfo(**base)


_TOKEN_BODY = {
    "access_token": "mmoat_abc",
    "refresh_token": "mmort_xyz",
    "token_type": "Bearer",
    "expires_in": 3600,
    "scope": "agent.default",
}


# ---------------------------------------------------------------------------
# PKCE
# ---------------------------------------------------------------------------


def test_pkce_s256():
    verifier, challenge = generate_pkce()
    assert len(verifier) == 43
    assert "=" not in verifier and "=" not in challenge
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    assert base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii") == challenge


def test_pkce_random():
    assert generate_pkce() != generate_pkce()


# ---------------------------------------------------------------------------
# 设备授权发起
# ---------------------------------------------------------------------------


async def test_standard_flow_request_and_parse():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(_form(request))
        assert str(request.url) == "https://account.minimax.cn/oauth2/device/code"
        return httpx.Response(
            200,
            json={
                "device_code": "dc-123",
                "user_code": "ABCD-EFGH",
                "verification_uri": "https://account.minimax.cn/device",
                "verification_uri_complete": "https://account.minimax.cn/device?code=ABCD-EFGH",
                "expires_in": 600,
                "interval": 5,
            },
        )

    client = _make_client(handler)
    info = await client.start_device_authorization("cn")
    assert seen["client_id"] == "mcode-public"
    assert seen["scope"] == "agent.default"
    assert seen["audience"] == "agent-backend"
    assert seen["code_challenge_method"] == "S256"
    assert seen["code_challenge"]
    assert info.device_code == "dc-123"
    assert info.user_code == "ABCD-EFGH"
    assert info.expires_in == 600
    assert info.interval == 5.0
    assert info.use_user_code_polling is False
    assert info.verification_uri_complete == "https://account.minimax.cn/device?code=ABCD-EFGH"


async def test_global_region_endpoint_and_error_code():
    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://account.minimax.io/oauth2/device/code"
        return httpx.Response(400, json={"error": "unauthorized"})

    client = _make_client(handler)
    with pytest.raises(OAuthError) as ctx:
        await client.start_device_authorization("global")
    assert ctx.value.code == "unauthorized"


async def test_account_user_code_variant():
    """无 device_code 且带 expired_in(ms) 时切换 user_code 轮询。"""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "user_code": "XY-99",
                "verification_url": "https://account.minimax.cn/active",
                "expired_in": 300000,
                "interval": 2000,
            },
        )

    client = _make_client(handler)
    info = await client.start_device_authorization("cn")
    assert info.use_user_code_polling is True
    assert info.device_code == "XY-99"
    assert info.expires_in == 300  # 毫秒 → 秒
    assert info.interval == 2.0
    assert info.verification_uri == "https://account.minimax.cn/active"


async def test_account_variant_absolute_ms_timestamp():
    future_ms = time.time() * 1000 + 120_000

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "user_code": "TS-1",
                "verification_url": "https://account.minimax.cn/active",
                "expired_in": future_ms,
            },
        )

    client = _make_client(handler)
    info = await client.start_device_authorization("cn")
    assert info.use_user_code_polling is True
    assert info.expires_in in (119, 120)


async def test_invalid_device_response_rejected():
    client = _make_client(lambda _: httpx.Response(200, json={"user_code": "only"}))
    with pytest.raises(OAuthError) as ctx:
        await client.start_device_authorization("cn")
    assert ctx.value.code == "invalid_device_authorization_response"


# ---------------------------------------------------------------------------
# 设备码轮询
# ---------------------------------------------------------------------------


async def test_pending_then_success():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(_form(request))
        if len(calls) < 3:
            return httpx.Response(200, json={"status": "pending"})
        return httpx.Response(200, json=_TOKEN_BODY)

    client = _make_client(handler)
    token = await client.poll_device_token(_auth_info(), "cn")
    assert token.access_token == "mmoat_abc"
    assert token.refresh_token == "mmort_xyz"
    assert token.region == "cn"
    assert token.expires_at > time.time()
    assert len(calls) == 3
    for form in calls:
        assert form["grant_type"] == "urn:ietf:params:oauth:grant-type:device_code"
        assert form["device_code"] == "dc-1"
        assert form["code_verifier"] == "verifier-1"


async def test_user_code_polling_parameter():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(_form(request))
        return httpx.Response(200, json=_TOKEN_BODY)

    client = _make_client(handler)
    await client.poll_device_token(_auth_info(use_user_code_polling=True), "cn")
    assert calls[0]["user_code"] == "UC-1"
    assert "device_code" not in calls[0]


@pytest.mark.parametrize("style", ["status", "error"])
async def test_slow_down_increases_interval(style):
    sleeps: list[float] = []
    state = {"n": 0}

    async def record_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    def handler(request: httpx.Request) -> httpx.Response:
        state["n"] += 1
        if state["n"] == 1:
            if style == "status":
                return httpx.Response(200, json={"status": "slow_down"})
            return httpx.Response(400, json={"error": "slow_down"})
        return httpx.Response(200, json=_TOKEN_BODY)

    client = _make_client(handler, sleep=record_sleep)
    await client.poll_device_token(_auth_info(interval=2.0), "cn")
    assert sleeps == [7.0]  # 2 + 5


@pytest.mark.parametrize(
    ("status", "code"), [("denied", "access_denied"), ("expired", "expired_token")]
)
async def test_denied_and_expired(status, code):
    client = _make_client(lambda _: httpx.Response(200, json={"status": status}))
    with pytest.raises(OAuthError) as ctx:
        await client.poll_device_token(_auth_info(), "cn")
    assert ctx.value.code == code


async def test_oauth_error_style_pending_then_success():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        if len(calls) == 1:
            return httpx.Response(400, json={"error": "authorization_pending"})
        return httpx.Response(200, json=_TOKEN_BODY)

    client = _make_client(handler)
    token = await client.poll_device_token(_auth_info(), "cn")
    assert token.access_token == "mmoat_abc"


async def test_timeout_raises_expired():
    client = _make_client(lambda _: httpx.Response(200, json={"status": "pending"}))
    with pytest.raises(OAuthError) as ctx:
        await client.poll_device_token(
            _auth_info(expires_in=3600), "cn", max_wait=0
        )
    assert ctx.value.code == "expired_token"


async def test_invalid_token_response_rejected():
    client = _make_client(
        lambda _: httpx.Response(200, json={"access_token": "x", "token_type": "Bearer"})
    )
    with pytest.raises(OAuthError) as ctx:
        await client.poll_device_token(_auth_info(), "cn")
    assert ctx.value.code == "invalid_token_response"


# ---------------------------------------------------------------------------
# 刷新与登录 epoch
# ---------------------------------------------------------------------------


async def test_refresh_keeps_refresh_token_and_login_epoch():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(_form(request))
        return httpx.Response(
            200,
            json={"access_token": "mmoat_new", "token_type": "Bearer", "expires_in": 3600},
        )

    client = _make_client(handler)
    token = await client.refresh("mmort_old", "cn", login_epoch="login-1")
    assert seen["grant_type"] == "refresh_token"
    assert seen["refresh_token"] == "mmort_old"
    assert token.access_token == "mmoat_new"
    assert token.refresh_token == "mmort_old"
    assert token.login_epoch == "login-1"


def test_new_grants_have_independent_login_epochs():
    client = _make_client(lambda _: httpx.Response(500))
    body = {
        "access_token": "a",
        "refresh_token": "r",
        "token_type": "Bearer",
        "expires_in": 3600,
    }
    first = client._parse_token_grant(body, "cn")
    second = client._parse_token_grant(body, "cn")
    assert first.login_epoch != second.login_epoch
    assert len(first.login_epoch) == 32


# ---------------------------------------------------------------------------
# TokenStore（兼容 DPAPI 信封 / 明文 / filelock）
# ---------------------------------------------------------------------------


def test_token_store_save_load_clear(tmp_path):
    if os.name == "nt" and not _dpapi_available():
        pytest.skip("Windows 缺少 pywin32，无法测试加密存储")
    path = tmp_path / "auth.json"
    store = TokenStore(path)
    assert store.load() is None
    token = OAuthToken(
        access_token="a",
        refresh_token="r",
        expires_at=9999999999.0,
        region="global",
        scopes=["agent.default"],
        login_epoch="login-1",
    )
    store.save(token)
    if os.name != "nt":
        assert path.stat().st_mode & 0o777 == 0o600
    loaded = store.load()
    assert loaded is not None
    assert loaded.access_token == "a"
    assert loaded.region == "global"
    assert loaded.scopes == ["agent.default"]
    assert loaded.login_epoch == "login-1"
    store.clear()
    assert store.load() is None
    store.clear()  # 幂等


@pytest.mark.skipif(
    os.name != "nt" or not _dpapi_available(),
    reason="仅 Windows + pywin32 可验证 DPAPI 信封",
)
def test_windows_save_writes_dpapi_envelope(tmp_path):
    path = tmp_path / "auth.json"
    TokenStore(path).save(OAuthToken("a", "r", 9999999999.0))
    document = json.loads(path.read_text(encoding="utf-8"))
    assert document["protection"] == "windows-dpapi-current-user"
    assert document["version"] == 1
    assert "access_token" not in document  # 明文不落盘
    assert TokenStore(path).load().access_token == "a"


@pytest.mark.skipif(
    os.name != "nt" or not _dpapi_available(),
    reason="仅 Windows + pywin32 可验证明文自动升级",
)
def test_windows_legacy_plaintext_load_upgrades_to_envelope(tmp_path):
    path = tmp_path / "auth.json"
    token = OAuthToken("a", "r", 9999999999.0, login_epoch="login-1")
    path.write_text(json.dumps(token.to_dict()), encoding="utf-8")
    loaded = TokenStore(path).load()
    assert loaded is not None and loaded.access_token == "a"
    document = json.loads(path.read_text(encoding="utf-8"))
    assert document["protection"] == "windows-dpapi-current-user"


def test_legacy_login_epoch_migration_is_persistent(tmp_path):
    if os.name == "nt" and not _dpapi_available():
        pytest.skip("Windows 缺少 pywin32，无法测试加密存储")
    store = TokenStore(tmp_path / "auth.json")
    token = OAuthToken("a", "r", expires_at=9999999999.0)
    assert token.ensure_login_epoch() is True
    store.save(token)
    epoch = store.load().login_epoch
    assert len(epoch) == 32
    loaded = store.load()
    assert loaded.ensure_login_epoch() is False
    assert loaded.login_epoch == epoch


def test_load_invalid_json_returns_none(tmp_path):
    path = tmp_path / "auth.json"
    path.write_text("not json", encoding="utf-8")
    assert TokenStore(path).load() is None
    path.write_text(json.dumps({"access_token": "only"}), encoding="utf-8")
    assert TokenStore(path).load() is None


def test_token_expiry_margin():
    token = OAuthToken("a", "r", expires_at=time.time() + 30)
    assert token.is_expired() is True
    assert token.is_expired(margin=10) is False


# ---------------------------------------------------------------------------
# compare_and_save CAS（single-flight 刷新）
# ---------------------------------------------------------------------------

_cas_required = pytest.mark.skipif(
    not hasattr(TokenStore, "compare_and_save"), reason="存储实现未提供 CAS 方法"
)


@_cas_required
def test_compare_and_save_success(tmp_path):
    if os.name == "nt" and not _dpapi_available():
        pytest.skip("Windows 缺少 pywin32，无法测试加密存储")
    store = TokenStore(tmp_path / "auth.json")
    store.save(OAuthToken("a", "r", 9999999999.0, login_epoch="login-1"))
    new = OAuthToken("a2", "r2", 9999999999.0, login_epoch="login-1")
    assert store.compare_and_save("a", "r", new) is True
    loaded = store.load()
    assert loaded.access_token == "a2"
    assert loaded.refresh_token == "r2"
    assert loaded.login_epoch == "login-1"


@_cas_required
def test_compare_and_save_conflict_keeps_current(tmp_path):
    if os.name == "nt" and not _dpapi_available():
        pytest.skip("Windows 缺少 pywin32，无法测试加密存储")
    store = TokenStore(tmp_path / "auth.json")
    store.save(OAuthToken("other", "r", 9999999999.0))
    new = OAuthToken("a2", "r2", 9999999999.0)
    assert store.compare_and_save("a", "r", new) is False
    assert store.load().access_token == "other"
    # refresh 不同同样视为冲突（指纹覆盖 access+refresh）
    store.save(OAuthToken("a", "other-refresh", 9999999999.0))
    assert store.compare_and_save("a", "r", new) is False


@_cas_required
def test_compare_and_save_missing_file_returns_false(tmp_path):
    store = TokenStore(tmp_path / "auth.json")
    assert store.compare_and_save("a", "r", OAuthToken("a2", "r2", 9999999999.0)) is False
    assert not (tmp_path / "auth.json").exists()


# ---------------------------------------------------------------------------
# ApiKeyStore
# ---------------------------------------------------------------------------


def test_api_key_store_roundtrip_and_clear(tmp_path):
    if os.name == "nt" and not _dpapi_available():
        pytest.skip("Windows 缺少 pywin32，无法测试加密存储")
    path = tmp_path / "open_api_key.json"
    store = ApiKeyStore(path)
    assert store.load("epoch-1") == ""
    store.save("epoch-1", "sk-cp-fake-key")
    assert store.load("epoch-1") == "sk-cp-fake-key"
    store.clear()
    assert not path.exists()
    assert store.load("epoch-1") == ""
    store.clear()  # 文件不存在时同样不报错


def test_api_key_store_epoch_binding(tmp_path):
    if os.name == "nt" and not _dpapi_available():
        pytest.skip("Windows 缺少 pywin32，无法测试加密存储")
    store = ApiKeyStore(tmp_path / "open_api_key.json")
    store.save("epoch-1", "sk-cp-old")
    store.save("epoch-2", "sk-cp-new")
    assert store.load("epoch-1") == ""
    assert store.load("epoch-2") == "sk-cp-new"
    assert store.load("") == ""


def test_api_key_store_rejects_empty_epoch_or_key(tmp_path):
    store = ApiKeyStore(tmp_path / "open_api_key.json")
    with pytest.raises(ValueError):
        store.save("", "sk-cp-fake-key")
    with pytest.raises(ValueError):
        store.save("epoch-1", "")
    assert not (tmp_path / "open_api_key.json").exists()


def test_api_key_store_ignores_corrupt_file(tmp_path):
    path = tmp_path / "open_api_key.json"
    store = ApiKeyStore(path)
    for content in (
        "not json",
        json.dumps(["epoch-1", "sk-cp-fake-key"]),
        json.dumps({"login_epoch": "epoch-1"}),
        json.dumps({"login_epoch": "epoch-1", "api_key": ""}),
        json.dumps({"login_epoch": "epoch-1", "api_key": 123}),
    ):
        path.write_text(content, encoding="utf-8")
        assert store.load("epoch-1") == ""