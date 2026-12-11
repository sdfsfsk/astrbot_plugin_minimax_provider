"""离线测试环境：路径注入、隔离 ASTRBOT_ROOT、astrbot.api 日志桩。

参考 codex tests/conftest.py 与 mmx tests/support.py 的做法：
- 插件父目录插入 sys.path[0]，保证 `astrbot_plugin_minimax_provider` 可导入；
- AstrBot 源码目录插入 sys.path（运行命令也可经 PYTHONPATH 提供）；
- ASTRBOT_ROOT 指向临时目录，测试结束恢复并清理；
- 完整 astrbot.api 依赖 opentelemetry 等运行期包，离线测试环境未安装时
  注入最小桩（astrbot 包本体仍来自真实源码，仅 api 子模块用 logging 替代）。
"""

from __future__ import annotations

import importlib
import importlib.util
import logging
import os
import sys
import types
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Generic

PLUGIN_PARENT = Path(__file__).resolve().parents[2]
if str(PLUGIN_PARENT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_PARENT))

ASTRBOT_SRC = PLUGIN_PARENT / "AstrBot"
if ASTRBOT_SRC.is_dir() and str(ASTRBOT_SRC) not in sys.path:
    sys.path.insert(1, str(ASTRBOT_SRC))

_PREVIOUS_ASTRBOT_ROOT = os.environ.get("ASTRBOT_ROOT")
_TEST_ROOT = TemporaryDirectory(prefix="astrbot-minimax-tests-")
os.environ["ASTRBOT_ROOT"] = _TEST_ROOT.name

# 离线测试不读取系统代理：本机代理变量可能含 httpx 无法解析的值（如 IPv6 写法），
# 且测试不应发起任何真实网络请求。会话结束恢复原值。
_PROXY_ENV_KEYS = (
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
    "http_proxy", "https_proxy", "all_proxy", "no_proxy",
)
_PREVIOUS_PROXY_ENV = {key: os.environ.pop(key) for key in _PROXY_ENV_KEYS if key in os.environ}


def _ensure_astrbot_api_logger() -> None:
    """确保 `from astrbot.api import logger` 可用；缺依赖时注入最小桩。"""
    try:
        from astrbot.api import logger  # noqa: F401

        return
    except Exception:
        pass
    if "astrbot" not in sys.modules:
        spec = importlib.util.spec_from_file_location(
            "astrbot",
            ASTRBOT_SRC / "astrbot" / "__init__.py",
            submodule_search_locations=[str(ASTRBOT_SRC / "astrbot")],
        )
        if spec is None or spec.loader is None:
            package = types.ModuleType("astrbot")
            package.__path__ = [str(ASTRBOT_SRC / "astrbot")]
        else:
            package = importlib.util.module_from_spec(spec)
            sys.modules["astrbot"] = package
            spec.loader.exec_module(package)
    api = types.ModuleType("astrbot.api")
    api.logger = logging.getLogger("astrbot")
    sys.modules["astrbot.api"] = api
    sys.modules["astrbot"].api = api


def _load_real_tool_module() -> bool:
    """优先加载真实 FunctionTool：core 包初始化依赖 opentelemetry 等运行期包，
    离线缺失时以最小桩替代 astrbot.core 与消息组件，工具基类本身仍来自真实源码。"""
    try:
        importlib.import_module("astrbot.core.agent.tool")
        return True
    except Exception:
        pass
    if "astrbot.core" not in sys.modules:
        core = types.ModuleType("astrbot.core")
        core.__path__ = [str(ASTRBOT_SRC / "astrbot" / "core")]
        core.astrbot_config = types.SimpleNamespace()
        core.file_token_service = types.SimpleNamespace()
        core.logger = logging.getLogger("astrbot")
        sys.modules["astrbot.core"] = core
        sys.modules["astrbot"].core = core
    if "astrbot.core.message.components" not in sys.modules:
        components = types.ModuleType("astrbot.core.message.components")
        for name in ("At", "AtAll", "BaseMessageComponent", "Json", "Plain"):
            setattr(components, name, type(name, (), {}))

        class _MediaStub:
            """离线 Image 组件桩：仅携带 url/file/path 字段，不访问网络。"""

            def __init__(self, url: str = "", file: str = "", path: str = "", **_) -> None:
                self.url = url
                self.file = file
                self.path = path

        class _VideoStub(_MediaStub):
            """离线 Video 组件桩：fromFileSystem 只做路径归一，不访问文件系统。"""

            @staticmethod
            def fromFileSystem(path, **_):
                resolved = Path(path).resolve(strict=False)
                return _VideoStub(file=resolved.as_uri(), path=str(resolved))

        class _ReplyStub:
            """离线 Reply 组件桩：chain 携带被引用消息的组件列表。"""

            def __init__(self, chain: list | None = None, **_) -> None:
                self.chain = chain or []

        class _FileStub:
            """离线 File 组件桩：与真实 File(name, file, url) 构造签名对齐。"""

            def __init__(self, name: str = "", file: str = "", url: str = "", **_) -> None:
                self.name = name
                self.file_ = file
                self.url = url

        components.Image = _MediaStub
        components.Video = _VideoStub
        components.Reply = _ReplyStub
        components.File = _FileStub
        sys.modules["astrbot.core.message.components"] = components
    try:
        importlib.import_module("astrbot.core.agent.tool")
        return True
    except Exception:
        return False


def _ensure_function_tool() -> None:
    """确保 `from astrbot.api import FunctionTool` 与工具模块的运行上下文导入可用。"""
    real = _load_real_tool_module()
    if real:
        tool_mod = sys.modules["astrbot.core.agent.tool"]
        FunctionTool = tool_mod.FunctionTool
        ToolExecResult = tool_mod.ToolExecResult
        try:
            ContextWrapper = importlib.import_module(
                "astrbot.core.agent.run_context"
            ).ContextWrapper
        except Exception:
            ContextWrapper = None
    else:
        from pydantic import Field
        from pydantic.dataclasses import dataclass

        @dataclass
        class FunctionTool:  # 与 astrbot.core.agent.tool.FunctionTool 字段对齐的最小桩
            name: str = ""
            description: str = ""
            parameters: dict[str, Any] = Field(default_factory=dict)
            handler: Any = None
            handler_module_path: str | None = None
            active: bool = True
            is_background_task: bool = False
            execution_timeout: float | None = None

            async def call(self, context: Any, **kwargs: Any) -> str:
                raise NotImplementedError

        ToolExecResult = str
        ContextWrapper = None
        tool_mod = types.ModuleType("astrbot.core.agent.tool")
        tool_mod.FunctionTool = FunctionTool
        tool_mod.ToolExecResult = ToolExecResult
        tool_mod.ToolSet = list
        tool_mod.TContext = Any
        sys.modules["astrbot.core.agent.tool"] = tool_mod

    if ContextWrapper is None:
        from typing import TypeVar

        ContextWrapper = Generic[TypeVar("TContext")]
        run_context = types.ModuleType("astrbot.core.agent.run_context")
        run_context.ContextWrapper = ContextWrapper
        sys.modules["astrbot.core.agent.run_context"] = run_context

    try:
        AstrAgentContext = importlib.import_module(
            "astrbot.core.astr_agent_context"
        ).AstrAgentContext
    except Exception:
        AstrAgentContext = type("AstrAgentContext", (), {})
        agent_context = types.ModuleType("astrbot.core.astr_agent_context")
        agent_context.AstrAgentContext = AstrAgentContext
        sys.modules["astrbot.core.astr_agent_context"] = agent_context

    api = sys.modules.get("astrbot.api")
    if api is None:
        api = types.ModuleType("astrbot.api")
        api.logger = logging.getLogger("astrbot")
        sys.modules["astrbot.api"] = api
        sys.modules["astrbot"].api = api
    api.FunctionTool = FunctionTool
    api.ToolExecResult = ToolExecResult


_ensure_astrbot_api_logger()
_ensure_function_tool()


def pytest_sessionfinish() -> None:
    """恢复调用方环境并清理隔离的 AstrBot 测试数据目录。"""
    if _PREVIOUS_ASTRBOT_ROOT is None:
        os.environ.pop("ASTRBOT_ROOT", None)
    else:
        os.environ["ASTRBOT_ROOT"] = _PREVIOUS_ASTRBOT_ROOT
    os.environ.update(_PREVIOUS_PROXY_ENV)
    _TEST_ROOT.cleanup()