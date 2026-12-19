"""Tool lookup, ffprobe execution and media verification; no UI dependencies."""
from __future__ import annotations
import json
import math
import os
import sys
import shutil
import subprocess
from pathlib import Path
from typing import Callable
import yt_dlp

_PROJECT_ROOT = Path(__file__).resolve().parent

_RESOURCE_DIRS: dict[str, list[str]] = {
    "ffmpeg": ["ffmpeg"],
    "ffprobe": ["ffmpeg"],
    "deno": ["deno"],
}

FFPROBE_UNAVAILABLE = "ffprobe 不可用：请安装 ffmpeg/ffprobe 或放入 resources/ffmpeg/"

# windowed 打包的程序每次 spawn 控制台子进程都会弹出一个黑窗；ffprobe 每次下载要跑多次
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

VIDEO_EXTS = (".mp4", ".webm", ".mkv", ".mov", ".flv")

AUDIO_EXTS = (".m4a", ".mp3", ".opus", ".flac", ".wav")

def tool_filenames(name: str) -> list[str]:
    if os.name == "nt":
        return [f"{name}.exe", name]
    return [name]


def resolve_tool(name: str, root: Path | None = None) -> str | None:
    """解析可执行工具绝对路径：MEIPASS → resources/ → PATH。"""
    root = _PROJECT_ROOT if root is None else root
    for filename in tool_filenames(name):
        if getattr(sys, "frozen", False):
            bundled = os.path.join(sys._MEIPASS, filename)  # noqa: SLF001
            if os.path.isfile(bundled):
                return bundled

        for subdir in _RESOURCE_DIRS.get(name, [name]):
            local = root / "resources" / subdir / filename
            if local.is_file():
                return str(local)

    found = shutil.which(name)
    if found:
        return found
    if os.name == "nt":
        found = shutil.which(f"{name}.exe")
        if found:
            return found
    return None


def find_tool(name: str) -> str:
    """返回可执行文件路径；未找到时回退为 bare name（供 PATH 查找）。"""
    resolved = resolve_tool(name)
    return resolved if resolved else name


def run_probe(args: list[str], timeout: float = 30, executable: str | None = None) -> tuple[bool, str]:
    """运行 ffprobe，返回 (工具是否成功执行, 输出)。

    第一项为 False 表示 ffprobe 缺失/超时（无法判断文件）；文件本身无效时
    第一项仍为 True、输出为空，由调用方给出更准确的错误。
    """
    try:
        result = subprocess.run(
            [executable or find_tool("ffprobe"), *args],
            capture_output=True,
            text=True,
            timeout=timeout,
            creationflags=NO_WINDOW,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False, ""
    return True, result.stdout or ""


def valid_resume_media(
    path: Path,
    *,
    audio_only: bool = False,
    min_height: int = 0,
    probe: Callable | None = None,
) -> bool:
    """Single-probe validation for reusing a previously downloaded file.

    A filename and resolution alone cannot establish successful completion.
    Require a positive finite container duration and the requested stream.
    This remains a lightweight check, not a full decode of every media frame.
    """
    probe = probe or run_probe
    try:
        if not path.is_file() or path.stat().st_size <= 1024:
            return False
        ok, output = probe(
            [
                "-v", "error", "-show_entries",
                "format=duration:stream=codec_type,width,height",
                "-of", "json", str(path),
            ],
            timeout=10,
        )
        if not ok:
            return False
        info = json.loads(output)
        duration = float(info.get("format", {}).get("duration", 0))
        if not math.isfinite(duration) or duration <= 0:
            return False
        streams = info.get("streams") or []
        required = "audio" if audio_only else "video"
        for stream in streams:
            if not isinstance(stream, dict) or stream.get("codec_type") != required:
                continue
            if audio_only:
                return True
            width = int(stream.get("width") or 0)
            height = int(stream.get("height") or 0)
            if width > 0 and height > 0 and min(width, height) >= min_height:
                return True
    except (OSError, ValueError, TypeError, OverflowError, AttributeError, KeyError):
        return False
    return False


def has_video_stream(path: Path, probe: Callable | None = None) -> bool:
    """确认输出文件包含视频轨，避免仅音频文件被当成成功。"""
    probe = probe or run_probe
    ok, out = probe(
        [
            "-v", "quiet", "-select_streams", "v:0",
            "-show_entries", "stream=codec_type", "-of", "csv=p=0", str(path),
        ]
    )
    if not ok:
        raise yt_dlp.utils.DownloadError(FFPROBE_UNAVAILABLE)
    return out.strip() == "video"


def audio_codec(path: Path, probe: Callable | None = None) -> str | None:
    """返回首个音轨 codec_name；无音轨时返回 None。"""
    probe = probe or run_probe
    ok, out = probe(
        [
            "-v", "error", "-select_streams", "a:0",
            "-show_entries", "stream=codec_name", "-of", "csv=p=0", str(path),
        ]
    )
    if not ok:
        raise yt_dlp.utils.DownloadError(FFPROBE_UNAVAILABLE)
    return out.strip() or None


def verify_duration(path: Path, expected_duration: float | str | None, probe: Callable | None = None) -> None:
    probe = probe or run_probe
    # 校验文件是有效媒体（ffprobe 解析 + 时长比对）
    probed, duration_out = probe(
        ["-v", "quiet", "-show_entries", "format=duration",
         "-of", "csv=p=0", str(path)]
    )
    if not probed:
        raise yt_dlp.utils.DownloadError(FFPROBE_UNAVAILABLE)
    _check_duration(path, duration_out, expected_duration)


def _check_duration(path, duration_out, expected_duration):
    if not duration_out.strip():
        raise yt_dlp.utils.DownloadError(
            f"下载文件无法解析为有效媒体: {path}"
        )
    actual_duration = float(duration_out.strip())
    expected_duration = float(expected_duration or 0)
    if (
        expected_duration > 0
        and abs(actual_duration - expected_duration) / expected_duration > 0.05
    ):
        raise yt_dlp.utils.DownloadError(
            f"下载文件时长异常: 期望 {expected_duration:.0f}s,"
            f" 实际 {actual_duration:.0f}s (可能是合并中断)"
        )



def verify_height(path: Path, min_height: int = 0, expected_height: int | None = None, probe: Callable | None = None) -> None:
    probe = probe or run_probe
    # expected_height<=0 视为未指定（避免与真实分辨率做 0p 精确比对）
    if expected_height is not None and expected_height <= 0:
        expected_height = None
    if (
        expected_height is not None or (min_height and min_height > 0)
    ):
        probed, height_str = probe(
            ["-v", "error", "-select_streams", "v:0", "-show_entries",
             "stream=width,height", "-of", "csv=p=0", str(path)],
            timeout=10,
        )
        if not probed:
            raise yt_dlp.utils.DownloadError(FFPROBE_UNAVAILABLE)
        _check_height(height_str, min_height, expected_height)


def _check_height(height_str, min_height, expected_height):
    height_str = height_str.strip()
    if not height_str:
        raise yt_dlp.utils.DownloadError(
            "无法校验视频分辨率：ffprobe 未返回宽高"
        )
    try:
        parts = [p.strip() for p in height_str.split(",") if p.strip()]
        dims = [int(p) for p in parts[:2]]
        # 竖屏按短边计档（与 format_height 一致）
        actual_height = min(dims) if len(dims) >= 2 else dims[0]
        if expected_height is not None:
            tolerance = max(8, int(expected_height * 0.02))
            if abs(actual_height - expected_height) > tolerance:
                raise yt_dlp.utils.DownloadError(
                    f"下载视频分辨率 ({actual_height}p)"
                    f" 与目标档位 ({expected_height}p) 不符"
                )
        elif actual_height < min_height:
            raise yt_dlp.utils.DownloadError(
                f"下载视频分辨率 ({actual_height}p)"
                f" 低于最低要求 ({min_height}p)"
            )
    except (ValueError, IndexError) as exc:
        raise yt_dlp.utils.DownloadError(
            f"无法解析视频分辨率用于校验: {height_str!r}"
        ) from exc


def verify_download(path: Path, expected_duration, *, audio_only: bool, require_audio: bool,
                    min_height: int, expected_height: int | None, probe=None) -> None:
    """Read all tracks and duration in one ffprobe process for the completed file."""
    verify_file_size(path)
    ok, output = (probe or run_probe)([
        "-v", "error", "-show_entries", "format=duration:stream=codec_type,codec_name,width,height",
        "-of", "json", str(path),
    ])
    if not ok:
        raise yt_dlp.utils.DownloadError(FFPROBE_UNAVAILABLE)
    try:
        data = json.loads(output)
    except ValueError as exc:
        raise yt_dlp.utils.DownloadError(f"下载文件无法解析为有效媒体: {path}") from exc
    streams = data.get("streams", [])
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    audio = next((s for s in streams if s.get("codec_type") == "audio"), {})
    if not audio_only and video is None:
        raise yt_dlp.utils.DownloadError(f"下载结果只有音频或缺少视频轨: {path}")
    if (audio_only or require_audio) and not audio.get("codec_name"):
        raise yt_dlp.utils.DownloadError(f"下载结果缺少音轨: {path}")
    _check_duration(path, str(data.get("format", {}).get("duration", "")), expected_duration)
    if not audio_only and (min_height > 0 or (expected_height or 0) > 0):
        dims = f"{video.get('width', '')},{video.get('height', '')}"
        _check_height(dims, min_height, expected_height if (expected_height or 0) > 0 else None)


def verify_file_size(path: Path) -> None:
    # 校验文件大小合理（> 1KB）
    if path.stat().st_size <= 1024:
        raise yt_dlp.utils.DownloadError(
            f"下载文件过小 ({path.stat().st_size} bytes): {path}"
        )
