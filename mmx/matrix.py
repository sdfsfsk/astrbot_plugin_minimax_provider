# Adapted from piexian/astrbot_plugin_mmx_cli_tool (AGPL-3.0).
"""Matrix MCP 网关客户端 — agent.minimax.cn / agent.minimax.io 的 /mavis/api/v1/mcp/* 工具。

对齐 @mavis/agent-tools 桌面端：Authorization: Bearer <OAuth access token>，
User-Agent: MiniMaxAgent；生成类超时 10 分钟，其他 2 分钟。
响应兼容 base_resp.status_code 与 {code, message, ...} 两种错误包装。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

from .client import MiniMaxClient
from .endpoints import matrix_mcp_endpoint
from .errors import ErrorCategory, MiniMaxError

# 工具名 → 超时秒数（生成类 10 min / 其他 2 min，对齐 MATRIX_TOOL_TIMEOUTS）
_TOOL_TIMEOUTS: dict[str, float] = {
    "image_synthesize": 600,
    "get_upload_url": 120,
}
_DEFAULT_TIMEOUT = 120.0
# get_upload_url 大文件直传场景放宽（对齐上游 1_500_000 ms）
_UPLOAD_URL_TIMEOUT = 1500.0

#: 未登录 OAuth 且无可回退凭据时的指引
LOGIN_HINT = "该功能需要 MiniMax 账号授权，请管理员发送 /minimax_login 完成绑定"


CredentialGetter = Callable[[], Awaitable[tuple[str, str]]]


class MatrixAPI:
    """MiniMax Matrix MCP 工具调用（文生图、媒体上传）。"""

    def __init__(
        self,
        client: MiniMaxClient,
        creds_getter: CredentialGetter,
        token_refresher: CredentialGetter | None = None,
    ) -> None:
        """creds_getter/token_refresher 均返回 (region, token)，供调用与 401 重试使用。"""
        self._client = client
        self._credentials = ContextVar(
            "matrix_credentials", default=(creds_getter, token_refresher)
        )

    @contextmanager
    def use_credentials(self, getter: CredentialGetter, refresher: CredentialGetter):
        """让同一调用的上传、提交和鉴权重试共用绑定的凭据来源。"""
        binding = self._credentials.set((getter, refresher))
        try:
            yield
        finally:
            self._credentials.reset(binding)

    async def _request(
        self, url: str, tool: str, body: dict[str, Any], token: str, timeout: float | None
    ) -> dict[str, Any]:
        res = await self._client.request(
            "POST",
            url,
            body=body,
            headers={"User-Agent": "MiniMaxAgent"},
            api_key_override=token,
            timeout=timeout or _TOOL_TIMEOUTS.get(tool, _DEFAULT_TIMEOUT),
        )
        return MiniMaxClient.decode_json_response(res, url)

    async def _call(self, tool: str, body: dict[str, Any], timeout: float | None = None) -> dict[str, Any]:
        """调用 Matrix 工具并展开业务错误，返回剥掉 base_resp/code 的负载。

        401/403 时若有 token_refresher 则强制刷新后重试一次，仍失败提示重新登录。
        """
        get_credentials, refresh_token = self._credentials.get()
        region, token = await get_credentials()
        if not token:
            raise MiniMaxError(ErrorCategory.AUTH, LOGIN_HINT)
        url = matrix_mcp_endpoint(region, tool)
        try:
            data = await self._request(url, tool, body, token, timeout)
        except MiniMaxError as exc:
            if exc.category is not ErrorCategory.AUTH or not refresh_token:
                raise
            region, token = await refresh_token()
            if not token:
                raise MiniMaxError(ErrorCategory.AUTH, LOGIN_HINT) from exc
            url = matrix_mcp_endpoint(region, tool)
            try:
                data = await self._request(url, tool, body, token, timeout)
            except MiniMaxError as retry_exc:
                if retry_exc.category is ErrorCategory.AUTH:
                    raise MiniMaxError(
                        ErrorCategory.AUTH, f"登录凭据已失效。{LOGIN_HINT}"
                    ) from retry_exc
                raise
        # 兼容 {code, message, ...payload} 包装
        code = data.pop("code", None)
        message = data.pop("message", None)
        if isinstance(code, int) and code != 0:
            if code == 402:
                raise MiniMaxError(
                    ErrorCategory.QUOTA,
                    "账号额度不足 (code 402)，请先充值后再试，不要重复提交相同请求。",
                )
            raise MiniMaxError(
                ErrorCategory.GENERAL, f"Matrix 工具调用被拒绝 (code {code}): {message or '未知错误'}"
            )
        return data

    async def image_synthesize(
        self,
        prompts: list[str],
        *,
        aspect_ratio: str | None = None,
        resolution: str | None = None,
    ) -> dict[str, Any]:
        """文生图 batch；模型由服务端按桌面端配置选择（当前 MiniMax-H3-Image）。

        请求契约对齐桌面端 image-synthesize：每项用 output_file（slot_i.png），
        可带 aspect_ratio/resolution；返回原始负载由调用方归一化。
        """
        requests = []
        for i, prompt in enumerate(prompts):
            item: dict[str, Any] = {
                "prompt": prompt,
                "output_file": f"slot_{i}.png",
            }
            if aspect_ratio:
                item["aspect_ratio"] = aspect_ratio
            if resolution:
                item["resolution"] = resolution
            requests.append(item)
        return await self._call("image_synthesize", {"requests": requests})

    async def get_upload_url(
        self, filename: str, mime_type: str, size_bytes: int
    ) -> dict[str, Any]:
        """获取 OSS 预签名上传地址，返回 {put_url, cdn_url, content_type?, oss_key?}。"""
        data = await self._call(
            "get_upload_url",
            {"filename": filename, "mime_type": mime_type, "size_bytes": size_bytes},
            timeout=_UPLOAD_URL_TIMEOUT,
        )
        if not data.get("put_url") or not data.get("cdn_url"):
            raise MiniMaxError(ErrorCategory.GENERAL, "get_upload_url 未返回 put_url")
        return data
