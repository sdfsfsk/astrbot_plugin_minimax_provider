# Adapted from piexian/astrbot_plugin_mmx_cli_tool (AGPL-3.0).
"""tools/command_args.py 纯函数离线测试：不发起网络请求、不依赖真实推理。

覆盖：flag 解析（string/int/bool/list、引号、内联值、错误分支）、
正文 URL 剥离、消息组件媒体提取（含引用链与去重）、四模式编排决策、
工具返回解析与指令回执文本。
"""

from __future__ import annotations

import types

import pytest

from astrbot.core.message import components as Comp

from astrbot_plugin_minimax_provider.tools.command_args import (
    IMAGE_FLAG_MAP,
    VIDEO_FLAG_MAP,
    CommandArgsError,
    collect_media_refs,
    event_components,
    is_video_url,
    parse_media_args,
    payload_reply_lines,
    plan_media_command,
    resolve_message_media,
    strip_media_urls,
    tool_payload,
)


# ---------------------------------------------------------------------------
# parse_media_args
# ---------------------------------------------------------------------------


def test_parse_prompt_and_flags():
    prompt, kw = parse_media_args(
        "一只 cat's 猫 --model auto --n 2 --ratio 16:9 --watermark", IMAGE_FLAG_MAP
    )
    assert prompt == "一只 cat's 猫"
    assert kw == {"model": "auto", "n": 2, "aspectRatio": "16:9", "aigcWatermark": True}


def test_parse_quoted_value_and_inline():
    prompt, kw = parse_media_args(
        '画 "赛博 城市" --model="image-01" --no-watermark --no-optimize',
        IMAGE_FLAG_MAP,
    )
    assert prompt == "画 赛博 城市"
    assert kw["model"] == "image-01"
    assert kw["aigcWatermark"] is False
    assert kw["promptOptimizer"] is False


def test_parse_list_merge_dedupe():
    _, kw = parse_media_args(
        "--ref a.png,b.png --ref b.png --reference-image c.png", IMAGE_FLAG_MAP
    )
    assert kw["referenceImages"] == ["a.png", "b.png", "c.png"]


def test_parse_video_flags():
    prompt, kw = parse_media_args(
        "让画面动起来 --first-frame https://f.png --duration 6 --no-wait --ratio 16:9",
        VIDEO_FLAG_MAP,
    )
    assert prompt == "让画面动起来"
    assert kw == {
        "firstFrame": "https://f.png",
        "duration": 6,
        "noWait": True,
        "ratio": "16:9",
    }


def test_parse_errors():
    for raw in (
        "--bogus 1",          # 未知 flag
        "--model",            # 缺值
        "--n abc",            # 非整数
        "--watermark=true",   # 开关不接受取值
        '描述 "未闭合',        # 引号不成对
        "--ref ,",            # list 取值为空
    ):
        with pytest.raises(CommandArgsError):
            parse_media_args(raw, IMAGE_FLAG_MAP)


# ---------------------------------------------------------------------------
# strip_media_urls / is_video_url
# ---------------------------------------------------------------------------


def test_strip_urls_dedupe():
    prompt, urls = strip_media_urls(
        "把 https://a.com/x.png 改成夜景，重复 https://a.com/x.png 结尾"
    )
    assert urls == ["https://a.com/x.png"]
    assert prompt == "把 改成夜景，重复 结尾"


def test_strip_urls_trailing_punct():
    _, urls = strip_media_urls("看 https://a.com/x.png。还有 (https://b.com/y.jpg)")
    assert urls == ["https://a.com/x.png", "https://b.com/y.jpg"]


@pytest.mark.parametrize(
    "url,expected",
    [
        ("https://a.com/v.mp4", True),
        ("https://a.com/v.MP4?x=1", True),
        ("https://a.com/v.mov#f", True),
        ("https://a.com/i.png", False),
        ("https://a.com/v.mp4x", False),
    ],
)
def test_is_video_url(url, expected):
    assert is_video_url(url) is expected


# ---------------------------------------------------------------------------
# collect_media_refs（真实组件或 conftest 桩，构造签名一致）
# ---------------------------------------------------------------------------


def test_collect_images_and_reply_chain_dedupe():
    a = Comp.Image(file="https://a.png")
    b = Comp.Image(file="https://b.png")
    dup = Comp.Image(file="https://a.png")
    reply = Comp.Reply(chain=[b])
    refs = collect_media_refs([a, reply, dup], images=True, videos=False)
    assert refs == ["https://a.png", "https://b.png"]


def test_collect_videos_only():
    v = Comp.Video(file="https://v.mp4")
    i = Comp.Image(file="https://i.png")
    assert collect_media_refs([i, v], images=False, videos=True) == ["https://v.mp4"]
    assert collect_media_refs([i, v], images=True, videos=True) == [
        "https://i.png",
        "https://v.mp4",
    ]


def test_collect_url_priority_and_empty():
    img = Comp.Image(file="local.png", url="https://u.png")
    assert collect_media_refs([img]) == ["https://u.png"]
    assert collect_media_refs([]) == []


# ---------------------------------------------------------------------------
# plan_media_command
# ---------------------------------------------------------------------------


def test_plan_image_plain():
    name, kw = plan_media_command("image", "画猫", {}, [], [], [])
    assert name == "minimax_generate_image"
    assert kw == {"prompt": "画猫"}


def test_plan_image_with_refs_becomes_edit():
    name, kw = plan_media_command(
        "image",
        "改夜景",
        {"referenceImages": ["r.png"]},
        ["https://u.png"],
        ["data:image/png;base64,AA"],
        [],
    )
    assert name == "minimax_edit_image"
    assert kw["referenceImages"] == ["r.png", "https://u.png", "data:image/png;base64,AA"]


def test_plan_image_subject_conflict():
    with pytest.raises(CommandArgsError):
        plan_media_command(
            "image", "x", {"subjectRef": "s.png"}, ["https://u.png"], [], []
        )


def test_plan_edit_image_requires_refs():
    with pytest.raises(CommandArgsError):
        plan_media_command("edit_image", "x", {}, [], [], [])
    name, kw = plan_media_command("edit_image", "x", {}, [], ["https://c.png"], [])
    assert name == "minimax_edit_image"
    assert kw["referenceImages"] == ["https://c.png"]


def test_plan_video_auto_frames():
    name, kw = plan_media_command(
        "video", "动起来", {}, ["https://f.png", "https://l.png"], [], []
    )
    assert name == "minimax_generate_video"
    assert kw["firstFrame"] == "https://f.png"
    assert kw["lastFrame"] == "https://l.png"


def test_plan_video_explicit_frames_not_overridden():
    _, kw = plan_media_command(
        "video",
        "x",
        {"firstFrame": "https://own.png"},
        ["https://f.png"],
        ["https://chat.png"],
        [],
    )
    assert kw["firstFrame"] == "https://own.png"
    assert "lastFrame" not in kw


def test_plan_video_reference_videos():
    _, kw = plan_media_command(
        "video",
        "x",
        {},
        ["https://v.mp4"],
        [],
        ["https://chat.mp4", "mm_file://123", "C:/local/v.mp4"],
    )
    assert kw["referenceVideos"] == ["https://v.mp4", "https://chat.mp4", "mm_file://123"]


def test_plan_edit_video_split_and_require():
    name, kw = plan_media_command(
        "edit_video", "换个风格", {}, ["https://v.mp4", "https://i.png"], [], []
    )
    assert name == "minimax_edit_video"
    assert kw["referenceVideos"] == ["https://v.mp4"]
    assert kw["referenceImages"] == ["https://i.png"]
    with pytest.raises(CommandArgsError):
        plan_media_command("edit_video", "x", {}, [], [], [])
    with pytest.raises(CommandArgsError, match="本地视频"):
        plan_media_command("edit_video", "x", {}, [], [], ["C:/v.mp4"])


def test_plan_unknown_mode():
    with pytest.raises(CommandArgsError):
        plan_media_command("bogus", "x", {}, [], [], [])


# ---------------------------------------------------------------------------
# tool_payload / payload_reply_lines
# ---------------------------------------------------------------------------


def test_tool_payload_sentinel_and_json():
    assert tool_payload("图片已生成并直接发送给用户，无需在回复中描述。") is None
    assert tool_payload('{"ok": true}') == {"ok": True}
    assert tool_payload("[1,2]") is None
    assert tool_payload(None) is None


def test_payload_reply_lines_error():
    lines = payload_reply_lines(
        {"ok": False, "error": "模型不存在", "hint": "用 /minimax_models 查看"}
    )
    assert lines[0] == "❌ 模型不存在"
    assert "minimax_models" in lines[1]


def test_payload_reply_lines_video():
    lines = payload_reply_lines({"ok": True, "task_id": "t1", "file_path": "/tmp/v.mp4"})
    assert any("t1" in line for line in lines)
    assert any("/tmp/v.mp4" in line for line in lines)
    lines2 = payload_reply_lines({"ok": True, "task_id": "t2", "video_url": "https://v.mp4"})
    assert any("https://v.mp4" in line for line in lines2)
    lines3 = payload_reply_lines({"ok": True, "task_id": "t3", "hint": "稍后用工具查询"})
    assert any("稍后" in line for line in lines3)


def test_payload_reply_lines_images_and_empty():
    lines = payload_reply_lines({"ok": True, "image_urls": ["https://i.png"]})
    assert any("https://i.png" in line for line in lines)
    # 已有本地成品时不再重复贴远程链接；无信息时给兜底完成语
    assert payload_reply_lines(
        {"ok": True, "file_paths": ["/a.png"], "image_urls": ["https://i.png"]}
    ) == ["✅ 已完成。"]


# ---------------------------------------------------------------------------
# resolve_message_media / event_components
# ---------------------------------------------------------------------------


async def test_resolve_message_media_url_and_local(tmp_path):
    img = tmp_path / "ref.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 16)
    resolved = await resolve_message_media(
        ["https://a.png", str(img), "base64://QUJD"], data_dir=str(tmp_path)
    )
    assert resolved[0] == "https://a.png"
    assert resolved[1].startswith("data:image/png;base64,")
    assert resolved[2] == "data:image/jpeg;base64,QUJD"


async def test_resolve_message_media_all_fail(tmp_path):
    with pytest.raises(CommandArgsError):
        await resolve_message_media(
            [str(tmp_path / "missing.png")], data_dir=str(tmp_path)
        )
    assert await resolve_message_media([], data_dir=str(tmp_path)) == []


async def test_resolve_message_media_partial_fail(tmp_path):
    resolved = await resolve_message_media(
        ["https://ok.png", str(tmp_path / "missing.png")], data_dir=str(tmp_path)
    )
    assert resolved == ["https://ok.png"]


def test_event_components_safe():
    ev = types.SimpleNamespace(get_messages=lambda: [1, 2])
    assert event_components(ev) == [1, 2]

    class Boom:
        def get_messages(self):
            raise RuntimeError("broken")

    assert event_components(Boom()) == []
