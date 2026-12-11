# Adapted from piexian/astrbot_plugin_mmx_cli_tool (AGPL-3.0).
"""搜索策略离线测试：启动禁用自带搜索、标记记录、终止/关开关恢复。

main.py 依赖完整框架运行期包，离线不可导入；这里用 ast 从真实源码抽取
三个策略方法编译进哑宿主类执行，保证测的是仓库真实代码而非副本。
不依赖 pytest-asyncio：协程用例由 _run 的最小事件循环驱动。
"""

from __future__ import annotations

import ast
import asyncio
import inspect
from pathlib import Path
from types import SimpleNamespace

import pytest

_MAIN_SRC = Path(__file__).resolve().parents[1] / "main.py"
_METHODS = (
    "_web_search_marker_path",
    "_apply_web_search_policy",
    "_restore_web_search_policy",
)


def _build_policy_host():
    tree = ast.parse(_MAIN_SRC.read_text(encoding="utf-8"))
    cls = next(
        n
        for n in tree.body
        if isinstance(n, ast.ClassDef)
        and any(
            isinstance(m, ast.AsyncFunctionDef) and m.name == "_apply_web_search_policy"
            for m in n.body
        )
    )
    picked = [
        m
        for m in cls.body
        if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef)) and m.name in _METHODS
    ]
    assert len(picked) == len(_METHODS)
    host = ast.ClassDef(
        name="PolicyHost",
        bases=[],
        keywords=[],
        body=picked,
        decorator_list=[],
        type_params=[],
    )
    module = ast.Module(body=[host], type_ignores=[])
    ast.fix_missing_locations(module)
    from astrbot.api import logger

    ns = {"Path": Path, "logger": logger}
    exec(compile(module, str(_MAIN_SRC), "exec"), ns)
    return ns["PolicyHost"]


PolicyHost = _build_policy_host()


def _run(coro):
    """最小事件循环驱动协程用例（不依赖 pytest-asyncio）。"""
    if not inspect.iscoroutine(coro):
        return coro
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


class _FakeConf(dict):
    def __init__(self, provider_settings):
        super().__init__(provider_settings=provider_settings)
        self.saved = 0

    def save_config(self):
        self.saved += 1


def _make(tmp_path, *, force=True, web_search=True):
    conf = _FakeConf({"web_search": web_search})
    host = PolicyHost()
    host._force_minimax_search = force
    host._plugin_data_dir = tmp_path
    host.context = SimpleNamespace(get_config=lambda: conf)
    return host, conf


def test_apply_disables_builtin_and_writes_marker(tmp_path):
    host, conf = _make(tmp_path)
    _run(host._apply_web_search_policy())
    assert conf["provider_settings"]["web_search"] is False
    assert conf.saved == 1
    assert (tmp_path / "websearch_force.marker").exists()


def test_apply_already_off_no_marker(tmp_path):
    host, conf = _make(tmp_path, web_search=False)
    _run(host._apply_web_search_policy())
    assert conf.saved == 0
    assert not (tmp_path / "websearch_force.marker").exists()


def test_restore_with_marker(tmp_path):
    host, conf = _make(tmp_path)
    _run(host._apply_web_search_policy())
    _run(host._restore_web_search_policy())
    assert conf["provider_settings"]["web_search"] is True
    assert conf.saved == 2
    assert not (tmp_path / "websearch_force.marker").exists()


def test_restore_without_marker_noop(tmp_path):
    host, conf = _make(tmp_path, web_search=False)
    _run(host._restore_web_search_policy())
    assert conf.saved == 0
    assert conf["provider_settings"]["web_search"] is False


def test_force_off_restores_previous_disable(tmp_path):
    host, conf = _make(tmp_path)
    _run(host._apply_web_search_policy())
    host._force_minimax_search = False
    _run(host._apply_web_search_policy())
    assert conf["provider_settings"]["web_search"] is True
    assert not (tmp_path / "websearch_force.marker").exists()


def test_apply_tolerates_broken_config(tmp_path):
    host, _ = _make(tmp_path)
    host.context = SimpleNamespace(
        get_config=lambda: (_ for _ in ()).throw(RuntimeError("boom"))
    )
    _run(host._apply_web_search_policy())  # 不抛错，仅告警
    assert not (tmp_path / "websearch_force.marker").exists()


def test_apply_reapply_idempotent(tmp_path):
    host, conf = _make(tmp_path)
    _run(host._apply_web_search_policy())
    _run(host._apply_web_search_policy())
    assert conf.saved == 1  # 第二次已关闭，不再重复保存/写标记
    assert (tmp_path / "websearch_force.marker").exists()


@pytest.mark.parametrize("missing", [True, False])
def test_marker_path_creates_data_dir(tmp_path, missing):
    target = tmp_path / "sub" if missing else tmp_path
    host, _ = _make(target)
    marker = host._web_search_marker_path()
    assert marker.parent.is_dir()
    assert marker.name == "websearch_force.marker"
