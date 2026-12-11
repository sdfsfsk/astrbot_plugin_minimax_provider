"""离线测试环境：路径注入、隔离 ASTRBOT_ROOT、astrbot.api 日志桩。

参考 codex tests/conftest.py 与 mmx tests/support.py 的做法：
- 插件父目录插入 sys.path[0]，保证 `astrbot_plugin_minimax_provider` 可导入；
- AstrBot 源码目录插入 sys.path（运行命令也可经 PYTHONPATH 提供）；
- ASTRBOT_ROOT 指向临时目录，测试结束恢复并清理；
- 完整 astrbot.api 依赖 opentelemetry 等运行期包，离线测试环境未安装时
  注入最小桩（astrbot 包本体仍来自真实源码，仅 api 子模块用 logging 替代）。
"""

from __future__ import annotations

import importlib.util
import logging
import os
import sys
import types
from pathlib import Path
from tempfile import TemporaryDirectory

PLUGIN_PARENT = Path(__file__).resolve().parents[2]
if str(PLUGIN_PARENT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_PARENT))

ASTRBOT_SRC = PLUGIN_PARENT / "AstrBot"
if ASTRBOT_SRC.is_dir() and str(ASTRBOT_SRC) not in sys.path:
    sys.path.insert(1, str(ASTRBOT_SRC))

_PREVIOUS_ASTRBOT_ROOT = os.environ.get("ASTRBOT_ROOT")
_TEST_ROOT = TemporaryDirectory(prefix="astrbot-minimax-tests-")
os.environ["ASTRBOT_ROOT"] = _TEST_ROOT.name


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


_ensure_astrbot_api_logger()


def pytest_sessionfinish() -> None:
    """恢复调用方环境并清理隔离的 AstrBot 测试数据目录。"""
    if _PREVIOUS_ASTRBOT_ROOT is None:
        os.environ.pop("ASTRBOT_ROOT", None)
    else:
        os.environ["ASTRBOT_ROOT"] = _PREVIOUS_ASTRBOT_ROOT
    _TEST_ROOT.cleanup()