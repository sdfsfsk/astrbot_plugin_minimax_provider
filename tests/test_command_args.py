"""/minimax_image 与 /minimax_video 指令解析离线测试（以实际保留接口为准）。"""

from __future__ import annotations

import pytest

args_mod = pytest.importorskip("astrbot_plugin_minimax_provider.mmx.direct_command_args")

DirectCommandError = args_mod.DirectCommandError
parse_image_command = args_mod.parse_image_command
parse_video_command = args_mod.parse_video_command


# ---------------------------------------------------------------------------
# 图片指令
# ---------------------------------------------------------------------------


def test_image_prompt_positional_and_defaults():
    args = parse_image_command("一只在月光下奔跑的猫")
    assert args.prompt == "一只在月光下奔跑的猫"
    assert args.model is None
    assert args.n == 1
    assert args.prompt_optimizer is True
    assert args.aigc_watermark is False


def test_image_flags_and_inline_values():
    args = parse_image_command(
        '赛博城市 --model MiniMax-H3-Image --n 3 --aspect-ratio 16:9 '
        '--resolution 2K --seed 42 --aigc-watermark --prompt-optimizer=false'
    )
    assert args.prompt == "赛博城市"
    assert args.model == "MiniMax-H3-Image"
    assert args.n == 3
    assert args.aspect_ratio == "16:9"
    assert args.resolution == "2K"
    assert args.seed == 42
    assert args.aigc_watermark is True
    assert args.prompt_optimizer is False


def test_image_prompt_flag_multiword_and_quoted():
    args = parse_image_command('--prompt "a cat\'s dream" --model image-01')
    assert args.prompt == "a cat's dream"
    assert args.model == "image-01"
    # 多词值按空格拼接
    args = parse_image_command("--prompt 蓝色 海洋 日落")
    assert args.prompt == "蓝色 海洋 日落"


def test_image_reference_images_repeatable():
    args = parse_image_command("画一只猫 --reference-image a.png --reference-image b.png")
    assert args.reference_images == ["a.png", "b.png"]


def test_image_empty_prompt_raises_usage():
    with pytest.raises(DirectCommandError, match="用法"):
        parse_image_command("   ")
    with pytest.raises(DirectCommandError, match="用法"):
        parse_image_command("--model MiniMax-H3-Image")


def test_image_invalid_flag_raises():
    with pytest.raises(DirectCommandError, match="不支持的参数"):
        parse_image_command("画猫 --bogus 1")


def test_image_missing_value_raises():
    with pytest.raises(DirectCommandError, match="需要一个值"):
        parse_image_command("画猫 --model")


def test_image_non_integer_n_raises():
    with pytest.raises(DirectCommandError, match="整数"):
        parse_image_command("画猫 --n abc")


def test_image_unsupported_out_flag_raises():
    with pytest.raises(DirectCommandError, match="--out"):
        parse_image_command("画猫 --out /tmp/x.png")


def test_image_subject_ref_conflicts_with_reference_image():
    with pytest.raises(DirectCommandError, match="不能同时使用"):
        parse_image_command("画猫 --subject-ref a.png --reference-image b.png")


# ---------------------------------------------------------------------------
# 视频指令
# ---------------------------------------------------------------------------


def test_video_prompt_and_defaults():
    args = parse_video_command("海浪拍打礁石")
    assert args.prompt == "海浪拍打礁石"
    assert args.no_wait is False
    assert args.model is None
    assert args.duration is None
    assert args.ratio is None


def test_video_model_no_wait_duration_ratio():
    args = parse_video_command(
        "海浪拍打礁石 --model MiniMax-H3 --no-wait --duration 6 --ratio 16:9 --resolution 768P"
    )
    assert args.model == "MiniMax-H3"
    assert args.no_wait is True
    assert args.duration == 6
    assert args.ratio == "16:9"
    assert args.resolution == "768P"
    # --async 是 --no-wait 的别名
    assert parse_video_command("海浪 --async").no_wait is True


def test_video_frames_and_poll_interval():
    args = parse_video_command(
        "人物行走 --first-frame start.jpg --last-frame end.jpg --poll-interval 3"
    )
    assert args.first_frame == "start.jpg"
    assert args.last_frame == "end.jpg"
    assert args.poll_interval == 3


def test_video_subject_image_conflicts_with_frames():
    with pytest.raises(DirectCommandError, match="不能与"):
        parse_video_command("侦探 --subject-image p.jpg --first-frame f.jpg")


def test_video_empty_prompt_raises_usage():
    with pytest.raises(DirectCommandError, match="用法"):
        parse_video_command("--no-wait")


def test_video_invalid_flag_raises():
    with pytest.raises(DirectCommandError, match="不支持的参数"):
        parse_video_command("海浪 --turbo yes")


def test_video_missing_ratio_value_raises():
    with pytest.raises(DirectCommandError, match="需要一个值"):
        parse_video_command("海浪 --ratio")


def test_video_non_integer_duration_raises():
    with pytest.raises(DirectCommandError, match="整数"):
        parse_video_command("海浪 --duration 六秒")


def test_video_unsupported_download_flag_raises():
    with pytest.raises(DirectCommandError, match="--download"):
        parse_video_command("海浪 --download /tmp/x.mp4")