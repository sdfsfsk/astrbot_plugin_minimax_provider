# Adapted from piexian/astrbot_plugin_mmx_cli_tool (AGPL-3.0).
"""MiniMax API 模块。"""

from .image import ImageAPI
from .video import VideoAPI
from .search import SearchAPI
from .quota import QuotaAPI

__all__ = [
    "ImageAPI",
    "VideoAPI",
    "SearchAPI",
    "QuotaAPI",
]
