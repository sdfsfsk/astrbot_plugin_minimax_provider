# Adapted from piexian/astrbot_plugin_mmx_cli_tool (AGPL-3.0).
"""Helpers for AstrBot FunctionTool return values."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, cast

from astrbot.api import logger
from astrbot.core.agent.tool import ToolExecResult
from astrbot.core.message import components as Comp
from astrbot.core.message.message_event_result import MessageChain

if TYPE_CHECKING:
    from astrbot.api.event import AstrMessageEvent


def tool_result(value: str) -> ToolExecResult:
    """Return a plain tool result while preserving AstrBot's type annotation."""
    return cast(ToolExecResult, value)


async def notify(event: "AstrMessageEvent | None", text: str) -> None:
    """Best-effort progress notice; never breaks the tool call."""
    if event is None:
        return
    try:
        await event.send(event.plain_result(text))
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[minimax] 进度提示发送失败: {e}")


async def send_local_outputs(
    event: "AstrMessageEvent | None", result: str, *, video: bool = False
) -> bool:
    """Directly send saved local images/video to the user; True when sent."""
    if event is None:
        return False
    try:
        payload = json.loads(result)
    except (TypeError, ValueError):
        return False
    if not isinstance(payload, dict) or not payload.get("ok"):
        return False
    paths = payload.get("file_paths") or (
        [payload["file_path"]] if payload.get("file_path") else []
    )
    if not paths:
        return False
    try:
        if video:
            await event.send(
                MessageChain(chain=[Comp.Video.fromFileSystem(paths[0])])
            )
        else:
            for path in paths:
                await event.send(event.image_result(str(path)))
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[minimax] 成果直发失败: {e}")
        return False
    return True
