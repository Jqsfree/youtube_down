"""多平台下载编排与兼容入口。

GUI 层不允许直接 import yt_dlp。所有视频信息获取和下载操作
必须通过本模块的 YoutubeDownloader（即 DownloaderFacade）完成。

批量下载采用两阶段策略：
  1. 默认无 Cookie（快速，覆盖绝大多数公开视频）
  2. 仅对需要登录/年龄验证的视频启用 Cookie 重试

平台差异（YouTube / Bilibili / TikTok）由 platforms/ 插件提供。
"""

from __future__ import annotations

import csv
import glob
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse

import yt_dlp
from download_errors import (ErrorCategory, clean_error, classify_error, needs_cookie_retry,
                             is_brutal_retryable, _CATEGORY_RULES, _ANSI_RE)
import media_probe as probe_ops
from media_probe import _PROJECT_ROOT, _RESOURCE_DIRS, FFPROBE_UNAVAILABLE, VIDEO_EXTS, AUDIO_EXTS
import cookies as cookie_ops
from cookies import (_COOKIE_CONFIG_DIR, _COOKIE_CONFIG, _PLATFORM_COOKIE_CONFIGS,
                     _PLATFORM_COOKIE_DOMAINS, _PLATFORM_LABELS, _NETSCAPE_MARKERS, _COOKIE_ENCODINGS)

from logger_utils import AppLogger
from yt_dlp_updater import overlay_source_label
from platforms.base import MediaInput
from platforms.facade import (
    PLATFORM_BY_KEY,
    get_platform,
    platform_cookie_config_names,
    platform_cookie_domains,
    platform_labels,
)


# CSV 列名别名（含中文表头）
_CSV_COLUMN_ALIASES: tuple[str, ...] = (
    "video_id", "videoid", "video-id", "media_id", "source", "id",
    "csvid", "csv_id", "video", "link",
    "youtube_id", "youtubeid", "bvid", "bv", "aid", "av",
    "tiktok", "tiktok_id", "aweme_id", "awemeid",
    "url", "video_url", "source_url", "watch", "uri",
    "视频链接", "视频地址", "视频id", "视频_id", "视频", "链接", "地址",
    "bv号", "bv_id", "网址", "url地址", "播放链接", "分享链接", "视频url",
)

_CSV_ENCODINGS: tuple[str, ...] = (
    "utf-8-sig", "utf-8", "utf-16", "utf-16-le", "utf-16-be",
    "gb18030", "gbk", "cp936", "latin-1",
)

_CSV_DELIMITERS: tuple[str, ...] = (",", ";", "\t", "|")



def _tool_filenames(name: str) -> list[str]:
    return probe_ops.tool_filenames(name)


def _resolve_tool(name: str) -> str | None:
    return probe_ops.resolve_tool(name, root=_PROJECT_ROOT)


def _find_tool(name: str) -> str:
    """返回可执行文件路径；未找到时回退为 bare name（供 PATH 查找）。"""
    resolved = _resolve_tool(name)
    return resolved if resolved else name





def _stash_existing_files(
    output_dir: Path, stem: str, exts: tuple[str, ...],
) -> list[tuple[Path, Path]]:
    """下载前暂存同名旧文件，失败时恢复；上次异常退出遗留的 .bak 先还原。"""
    stashed: list[tuple[Path, Path]] = []
    for bak in output_dir.glob(f".{glob.escape(stem)}.*.bak"):
        original = bak.with_name(bak.name[1:-4])
        if not original.exists():
            try:
                bak.replace(original)
            except OSError:
                pass
    for path in output_dir.glob(f"{glob.escape(stem)}.*"):
        if path.suffix.lower() not in exts:
            continue
        bak = path.with_name(f".{path.name}.bak")
        try:
            path.replace(bak)
        except OSError:
            continue
        stashed.append((path, bak))
    return stashed


def _finish_stashed_files(
    stashed: list[tuple[Path, Path]], success: bool,
) -> None:
    """成功则丢弃暂存；失败则删除半成品并恢复旧文件。"""
    if success:
        for _, bak in stashed:
            try:
                bak.unlink(missing_ok=True)
            except OSError:
                pass
        return
    for original, bak in stashed:
        try:
            original.unlink(missing_ok=True)  # 清掉本次失败产生的同名文件
            bak.replace(original)
        except OSError:
            pass


def _run_probe(args: list[str], timeout: float = 30) -> tuple[bool, str]:
    try:
        executable = _find_tool("ffprobe")
    except (OSError, subprocess.TimeoutExpired):
        return False, ""
    return probe_ops.run_probe(args, timeout, executable=executable)


_RATE_RE = re.compile(r"^(\d+(?:\.\d+)?)\s*([kmg]?)$", re.I)


def parse_rate(value: str) -> int | None:
    """'5M' / '500k' / '1048576' → bytes/s；空或非法返回 None（不限速）。"""
    match = _RATE_RE.match((value or "").strip())
    if not match:
        return None
    rate = int(float(match.group(1)) * {"": 1, "k": 1024, "m": 1024**2, "g": 1024**3}[
        match.group(2).lower()
    ])
    return rate if rate > 0 else None


_PLAYLIST_HINTS = re.compile(
    r"(?:youtube\.com/(?:playlist|@|channel/|c/|user/))|"
    r"(?:space\.bilibili\.com)|(?:bilibili\.com/(?:medialist|space))",
    re.I,
)


def looks_like_playlist(value: str) -> bool:
    """粗判播放列表/频道 URL；watch?v= 带 list= 仍按单视频处理。"""
    text = (value or "").lower()
    if "watch?v=" in text or "youtu.be/" in text:
        return False
    return bool(_PLAYLIST_HINTS.search(text))


def build_extra_options(
    *,
    subtitles: bool = False,
    subtitle_langs: list[str] | None = None,
    metadata: bool = False,
    thumbnail: bool = False,
    proxy: str = "",
    rate: str = "",
) -> dict[str, Any]:
    """字幕/元数据/封面/代理/限速 → yt-dlp 选项；GUI 与 CLI 共用。

    字幕是否启用（仅音频模式需关闭）由调用方决定。
    """
    overrides: dict[str, Any] = {}
    postprocessors: list[dict[str, Any]] = []
    if subtitles:
        overrides.update({
            "writesubtitles": True,
            "writeautomaticsub": True,
            "subtitleslangs": list(subtitle_langs or ("zh-Hans", "zh", "en")),
            "subtitlesformat": "srt",
        })
        postprocessors.append({"key": "FFmpegEmbedSubtitle"})
    if metadata:
        postprocessors.append({"key": "FFmpegMetadata", "add_metadata": True})
    if thumbnail:
        overrides["writethumbnail"] = True
        postprocessors.append({"key": "EmbedThumbnail"})
    if postprocessors:
        overrides["postprocessors"] = postprocessors
    proxy = (proxy or "").strip()
    if proxy:
        overrides["proxy"] = proxy
    rate_bytes = parse_rate(rate)
    if rate_bytes:
        overrides["ratelimit"] = rate_bytes
    return overrides


def proxy_reachable(proxy: str, timeout: float = 2.0) -> bool:
    """下载前快速探测代理端口，避免每个视频都卡在连接重试上。"""
    proxy = (proxy or "").strip()
    if not proxy:
        return True
    try:
        parsed = urlparse(proxy if "://" in proxy else f"http://{proxy}")
        port = parsed.port
    except ValueError:
        return True  # 解析不了就交给 yt-dlp 报错
    if not parsed.hostname or port is None:
        return True
    try:
        with socket.create_connection((parsed.hostname, port), timeout=timeout):
            return True
    except OSError:
        return False


def _configure_js_runtimes(opts: dict[str, Any]) -> None:
    """为 YouTube JS 挑战配置 deno/node 路径（Cookie 模式尤其需要）。"""
    runtimes: dict[str, dict[str, str]] = {}
    for name in ("deno", "node"):
        path = _resolve_tool(name)
        if path:
            runtimes[name] = {"path": path}
    if runtimes:
        opts["js_runtimes"] = runtimes

# 匹配 ANSI 转义序列（颜色码等），用于清理错误消息


class _EngineLogger:
    """Record engine phases/categories, never raw headers, responses or credentials."""

    def __init__(self, platform: str = "unknown", stage: str = "engine") -> None:
        self.platform = platform
        self.stage = stage
        self.task = next(AppLogger._task_ids)
        self.event("start")

    def event(self, stage: str, category: str = "", error: str = "") -> None:
        AppLogger.get_logger().debug(
            "task=%s platform=%s stage=%s.%s category=%s exception=%s",
            self.task, self.platform, self.stage, stage, category, error,
        )

    def debug(self, msg: str) -> None:
        phase = "debug"
        for phrase, label in (("downloading webpage", "webpage"), ("m3u8", "manifest"),
                              ("mpd", "manifest"), ("merging formats", "merge"),
                              ("destination", "download"), ("fragment", "fragment")):
            if phrase in str(msg).lower():
                phase = label
                break
        self.event(phase)

    def info(self, msg: str) -> None:
        self.event("info")

    def warning(self, msg: str) -> None:
        self.event("warning", classify_error(Exception(str(msg))).code)

    def error(self, msg: str) -> None:
        self.event("error", classify_error(Exception(str(msg))).code)

    def failure(self, exc: Exception) -> None:
        self.event("failed", classify_error(exc).code, type(exc).__name__)


# ------------------------------------------------------------------
# 环境检测
# ------------------------------------------------------------------

@dataclass
class EnvItem:
    name: str
    status: str       # "ok" | "error" | "warning"
    version: str
    message: str
    fatal: bool = False  # 致命缺失 → 不允许跳过
    install_kind: str = ""  # "pip" | "binary" | ""


def check_environment() -> tuple[bool, list[EnvItem]]:
    """启动时检查所有依赖。返回 (all_ok, items)。"""
    items: list[EnvItem] = []

    # yt-dlp (致命)
    try:
        import yt_dlp as _ydl
        ver = str(_ydl.version.__version__) if hasattr(_ydl, 'version') else "?"
        items.append(EnvItem("yt-dlp", "ok", ver, overlay_source_label(), fatal=True))
    except ImportError:
        items.append(EnvItem(
            "yt-dlp", "error", "", "未安装: pip install yt-dlp",
            fatal=True, install_kind="pip",
        ))

    # yt-dlp-ejs
    try:
        import yt_dlp_ejs  # noqa: F811
        ejs_ver = getattr(yt_dlp_ejs, "__version__", "?")
        items.append(EnvItem("yt-dlp-ejs", "ok", str(ejs_ver), ""))
    except ImportError:
        items.append(EnvItem(
            "yt-dlp-ejs", "error", "",
            "未安装: pip install yt-dlp-ejs（Cookie 模式下必需）",
            install_kind="pip",
        ))

    # ffmpeg (致命)
    ffmpeg_path = _resolve_tool("ffmpeg")
    if ffmpeg_path:
        try:
            r = subprocess.run(
                [ffmpeg_path, "-version"], capture_output=True, text=True, timeout=5,
                creationflags=probe_ops.NO_WINDOW,
            )
            ver_line = r.stdout.split("\n")[0] if r.stdout else "?"
            items.append(EnvItem("ffmpeg", "ok", ver_line, "", fatal=True))
        except Exception:
            items.append(EnvItem("ffmpeg", "ok", "?", "", fatal=True))
    else:
        hint = (
            "未找到 ffmpeg。\n"
            "Windows: winget install Gyan.FFmpeg\n"
            "或运行: powershell -ExecutionPolicy Bypass -File scripts\\setup_dev.ps1\n"
            "或将 ffmpeg.exe 放入 resources/ffmpeg/"
        )
        items.append(EnvItem(
            "ffmpeg", "error", "", hint, fatal=True, install_kind="binary",
        ))

    # ffprobe (致命：下载后校验依赖它)
    if _resolve_tool("ffprobe"):
        items.append(EnvItem("ffprobe", "ok", "", "", fatal=True))
    else:
        items.append(EnvItem(
            "ffprobe", "error", "",
            "未找到 ffprobe，无法校验下载文件。\n"
            "Windows: winget install Gyan.FFmpeg\n"
            "或运行: powershell -ExecutionPolicy Bypass -File scripts\\setup_dev.ps1\n"
            "或将 ffprobe.exe 放入 resources/ffmpeg/",
            fatal=True, install_kind="binary",
        ))

    # deno
    deno_path = _resolve_tool("deno")
    if deno_path:
        try:
            r = subprocess.run(
                [deno_path, "--version"], capture_output=True, text=True, timeout=5,
                creationflags=probe_ops.NO_WINDOW,
            )
            ver_line = r.stdout.split("\n")[0] if r.stdout else "?"
            items.append(EnvItem("deno", "ok", ver_line, ""))
        except Exception:
            items.append(EnvItem("deno", "warning", "", "deno 存在但无法获取版本"))
    else:
        items.append(EnvItem("deno", "warning", "", "未找到 deno（Cookie 模式可能需要）"))

    # 浏览器 Cookie
    browser_info = YoutubeDownloader.detect_browser()
    if browser_info:
        name, profile = browser_info
        items.append(EnvItem(f"Cookie ({name})", "ok", f"profile={profile}", ""))
    else:
        items.append(EnvItem("Cookie", "warning", "", "未检测到浏览器 Cookie 目录"))

    all_ok = all(i.status != "error" for i in items)
    return all_ok, items


# ------------------------------------------------------------------
# 错误分类
# ------------------------------------------------------------------
# 分类规则及兼容导出见 download_errors.py。

# 重试退避上限：yt-dlp 默认指数退避最高可达 600s/次，单个坏视频会卡住整批
RETRY_SLEEP_FUNCTIONS = {
    "http": lambda n: min(4 * (2 ** n), 60),
    "fragment": lambda n: min(2 * (2 ** n), 30),
    "extractor": lambda n: min(3 * (2 ** n), 30),
}

# 正常下载：分片并发与 sleep 偏快；视频间间隔交给 AdaptivePacer
NORMAL_YDL_OPTS: dict[str, Any] = {
    "concurrent_fragment_downloads": 12,
    "socket_timeout": 20,
    "file_access_retries": 5,
    "fragment_retries": 5,
    "extractor_retries": 10,
    "retries": 10,
    "sleep_interval": 1,
    "max_sleep_interval": 3,
    "sleep_interval_requests": 0.5,
    "retry_sleep_functions": RETRY_SLEEP_FUNCTIONS,
}

# 暴力下载：更高重试、更短 sleep、分片并发上限 8
BRUTAL_YDL_OPTS: dict[str, Any] = {
    "concurrent_fragment_downloads": 8,
    "socket_timeout": 20,
    "retries": 20,
    "fragment_retries": 10,
    "extractor_retries": 15,
    "file_access_retries": 10,
    "sleep_interval": 1,
    "max_sleep_interval": 3,
    "sleep_interval_requests": 0.5,
    "retry_sleep_functions": RETRY_SLEEP_FUNCTIONS,
}

BRUTAL_MAX_WORKERS = 8
BRUTAL_EXTRA_RETRIES = 2
BOT_STREAK_LIMIT = 2

def _allowed_cookie_domain(domain: str, platform: str | None) -> bool:
    return cookie_ops.allowed_cookie_domain(domain, platform)


def _open_ydl(opts: dict[str, Any], platform: str | None = None):
    return cookie_ops.open_ydl(opts, platform)


def dump_browser_cookies(browser_spec: str, dest: Path) -> Path:
    return cookie_ops.dump_browser_cookies(browser_spec, dest)












class QualitySkipped(Exception):
    """No format satisfies the requested quality."""


class YoutubeDownloader:
    """封装所有 yt-dlp 交互。

    用法::

        dl = YoutubeDownloader()
        info = dl.get_info("dQw4w9WgXcQ")
        dl.download("dQw4w9WgXcQ", "22", Path("./out"))
    """

    def __init__(
        self,
        cookies_from_browser: str | None = None,
        cookiefile: str | Path | None = None,
        ydl_opt_overrides: dict[str, Any] | None = None,
    ) -> None:
        """初始化下载器。

        Args:
            cookies_from_browser: 浏览器名称:profile 格式。
                None 时仅加载已保存文件，'' 时不使用 Cookie。
            cookiefile: Netscape 格式 cookie 文件路径。
                比 cookiesfrombrowser 更可靠，优先使用。
            ydl_opt_overrides: 覆盖 yt-dlp 默认选项（CLI 快节奏用）。
                GUI 不要传，保持原 sleep/重试。
        """
        self._cancelled: bool = False
        self._cancel_lock = threading.Lock()
        self._yt_dlp_lock = threading.RLock()
        self._cookiefile_path: Path | None = None
        self._cookiefile_platform: str | None = None
        self._platform_cookiefiles: dict[str, Path] = {}
        self._cookies_spec: str | None = cookies_from_browser
        self._browser_cookie_broken: bool = False  # 浏览器 Cookie 不可用（如 Windows Chrome 锁库）
        self._ydl_opt_overrides: dict[str, Any] = dict(ydl_opt_overrides or {})
        if cookiefile:
            self.set_cookiefile(cookiefile, persist=False)
        elif cookies_from_browser == "":
            self._cookies_spec = None
        elif cookies_from_browser is None:
            self._platform_cookiefiles = self._load_saved_cookiefiles()
            saved = self._platform_cookiefiles.get("youtube") or self._load_saved_cookiefile()
            if saved:
                self.set_cookiefile(saved, persist=False)
            else:
                self._cookies_spec = None
        else:
            self._cookies_spec = cookies_from_browser
        self._cancel_coordinator: YoutubeDownloader | None = None

    def clone_for_worker(self, brutal: bool = False) -> YoutubeDownloader:
        """复制 Cookie 配置供并行 worker 使用（独立 yt-dlp 锁）。"""
        overrides = dict(self._ydl_opt_overrides)
        if brutal:
            overrides = {**BRUTAL_YDL_OPTS, **overrides}
        clone = YoutubeDownloader(cookies_from_browser="", ydl_opt_overrides=overrides)
        clone._cookiefile_path = self._cookiefile_path
        clone._cookiefile_platform = self._cookiefile_platform
        clone._platform_cookiefiles = dict(self._platform_cookiefiles)
        clone._cookies_spec = self._cookies_spec
        clone._browser_cookie_broken = self._browser_cookie_broken
        clone._cancel_coordinator = self
        clone._impersonate_extract = getattr(self, "_impersonate_extract", False)
        return clone

    def set_ydl_opt_overrides(self, overrides: dict[str, Any]) -> None:
        """整体替换 UI/CLI 选项（字幕、代理、限速等）；每次开始下载前调用。"""
        self._ydl_opt_overrides = dict(overrides)

    def set_impersonate(self, enabled: bool) -> None:
        """仅 get_info 阶段使用 curl-cffi 浏览器指纹（实验选项）。"""
        self._impersonate_extract = enabled

    def _is_cancelled(self) -> bool:
        owner = self._cancel_coordinator or self
        with owner._cancel_lock:
            return owner._cancelled

    def uses_browser_cookies_only(self) -> bool:
        """是否仅依赖浏览器 Cookie（无 cookie 文件）。"""
        if self._cookiefile_path or self._platform_cookiefiles:
            return False
        return bool(self._cookies_spec) and not self._browser_cookie_broken

    # ------------------------------------------------------------------
    # 浏览器检测
    # ------------------------------------------------------------------

    @staticmethod
    def parse_input(value: str) -> MediaInput:
        """解析 YouTube / Bilibili / TikTok ID 或 URL，返回 yt-dlp 可直接使用的 URL。"""
        text = (value or "").strip()
        if not text:
            raise ValueError("请输入视频链接或 ID")
        text = text.replace("\\", "/")
        normalized = text
        if re.match(
            r"^(www\.|m\.|b23\.tv|bilibili\.com|youtube\.com|youtu\.be|"
            r"tiktok\.com|vm\.tiktok\.com|vt\.tiktok\.com)",
            normalized,
            re.I,
        ):
            normalized = f"https://{normalized}"

        parsed = urlparse(normalized)
        host = parsed.netloc.lower()

        # Prefer URL-host matches first (TikTok/Bili/YouTube plugins).
        for plugin in (
            PLATFORM_BY_KEY["tiktok"],
            PLATFORM_BY_KEY["bilibili"],
            PLATFORM_BY_KEY["youtube"],
        ):
            if host:
                media = plugin.try_parse(text, normalized, parsed)
                if media is not None:
                    return media

        # Bare IDs without scheme/host.
        for plugin in (
            PLATFORM_BY_KEY["bilibili"],
            PLATFORM_BY_KEY["tiktok"],
            PLATFORM_BY_KEY["youtube"],
        ):
            media = plugin.try_parse(text, normalized, parsed)
            if media is not None:
                return media

        if parsed.scheme in {"http", "https"} and host:
            return MediaInput("generic", text, normalized, normalized)

        # Preserve historical behavior: unknown bare values are treated as YouTube IDs.
        return MediaInput("youtube", text, text, f"https://www.youtube.com/watch?v={text}")

    @staticmethod
    def _platform_label(platform: str) -> str:
        return cookie_ops.platform_label(platform)

    @staticmethod
    def _cookie_platform_from_text(text: str) -> str | None:
        return cookie_ops.cookie_platform_from_text(text)

    @staticmethod
    def _chromium_cookie_profile(user_data_dir: str) -> str | None:
        return cookie_ops.chromium_cookie_profile(user_data_dir)

    @staticmethod
    def detect_browser() -> tuple[str, str] | None:
        return cookie_ops.detect_browser()

    # ------------------------------------------------------------------
    # 内部：构建 yt-dlp 选项
    # ------------------------------------------------------------------

    def prefers_cookies_for_fetch(self) -> bool:
        """是否应在「获取信息」时尝试 Cookie（有 cookie 文件或可用浏览器源）。"""
        if self._cookiefile_path or self._platform_cookiefiles:
            return True
        if self._browser_cookie_broken:
            return False
        # Windows 上 Chrome/Edge Cookie 数据库常被锁定，默认不自动读取浏览器
        if os.name == "nt":
            return False
        return bool(self._cookies_spec)

    def _has_explicit_cookie(
        self,
        media: MediaInput | None = None,
        cookiefile_override: str | Path | None = None,
        cookies_from_browser_override: str | None = None,
    ) -> bool:
        if cookiefile_override is not None or cookies_from_browser_override:
            return True
        if self._cookiefile_for_platform(media.platform if media else None):
            return True
        return False

    @staticmethod
    def build_format_selector(
        format_id: str,
        *,
        min_height: int = 0,
        needs_audio_merge: bool = True,
    ) -> str:
        """构建 yt-dlp format 字符串，避免无约束的 /best 回退到低画质。

        合并音频时优先 m4a/AAC：bestaudio 默认常选 opus，封装进 mp4 后
        多数 Windows 播放器会表现为“有画面无声音”。
        """
        height = f"[height>={min_height}]" if min_height > 0 else ""
        # 优先 AAC/m4a，再回退任意 bestaudio
        ba = "bestaudio[ext=m4a]/bestaudio[acodec^=mp4a]/bestaudio"
        if format_id == "best":
            if min_height > 0:
                # 精确目标档：横屏 height=N（如 1280x720），竖屏 width=N（如 720x1280）。
                # 不能用 height>=N：会选到 1080/4K，竖屏还会把 608x1080 当成 1080p。
                # +ba 不能直接嵌入带 / 的 ba，否则会回退成纯音频。
                h = min_height
                videos = (
                    f"bestvideo[height={h}][width>={h}]",
                    f"bestvideo[width={h}][height>={h}]",
                )
                parts: list[str] = []
                for video in videos:
                    parts.extend(
                        (
                            f"{video}+bestaudio[ext=m4a]",
                            f"{video}+bestaudio[acodec^=mp4a]",
                            f"{video}+bestaudio",
                        )
                    )
                return "/".join(parts)
            return f"bestvideo+{ba}/best"
        if needs_audio_merge:
            primary = f"{format_id}+{ba}"
            if min_height > 0:
                return f"{primary}/bestvideo{height}+{ba}"
            return primary
        return format_id

    def _make_opts(
        self,
        use_cookies: bool = True,
        media: MediaInput | None = None,
        cookiefile_override: str | Path | None = None,
        cookies_from_browser_override: str | None = None,
        for_extraction: bool = False,
        **extra: Any,
    ) -> dict[str, Any]:
        """构建 yt-dlp 通用选项。

        Args:
            use_cookies: 是否启用浏览器 Cookie。默认 True。
            for_extraction: 仅取信息时允许额外选项（如 impersonate），
                下载时不设，避免拖慢分片下载。
        """
        opts: dict[str, Any] = {
            "quiet": True,
            "no_warnings": True,
            "logger": _EngineLogger(media.platform if media else "unknown",
                                    "extract" if for_extraction else "download"),
            # 网络韧性 / 节奏：与 NORMAL_YDL_OPTS 对齐（download 路径还会再合并一次）
            "extractor_retries": NORMAL_YDL_OPTS["extractor_retries"],
            "retries": NORMAL_YDL_OPTS["retries"],
            "socket_timeout": 20,
            "sleep_interval": NORMAL_YDL_OPTS["sleep_interval"],
            "max_sleep_interval": NORMAL_YDL_OPTS["max_sleep_interval"],
            "sleep_interval_requests": NORMAL_YDL_OPTS["sleep_interval_requests"],
            # 内部重试退避
            "retry_sleep_functions": RETRY_SLEEP_FUNCTIONS,
            # 限速检测
            "throttledratelimit": 100 * 1024,
            # 版本提醒
            "warn_when_outdated": True,
        }
        ffmpeg_path = _resolve_tool("ffmpeg")
        if ffmpeg_path:
            opts["ffmpeg_location"] = str(Path(ffmpeg_path).parent)
        _configure_js_runtimes(opts)
        if media:
            plugin = get_platform(media.platform)
            headers = plugin.http_headers() if plugin else None
            if headers:
                opts["http_headers"] = headers
        cookiefile = (
            Path(cookiefile_override).expanduser().resolve()
            if cookiefile_override else self._cookiefile_for_platform(media.platform if media else None)
        )
        cookies_spec = cookies_from_browser_override or self._cookies_spec
        if use_cookies and (cookies_spec or cookiefile):
            if cookiefile:
                opts["cookiefile"] = str(cookiefile)
            elif cookies_spec:
                parts = cookies_spec.split(":")
                opts["cookiesfrombrowser"] = tuple(parts)  # type: ignore[assignment]
            # 不在此处默认强制 mweb：单独 mweb 常只返回少量格式，导致
            # min_height≥720 时出现 "Requested format is not available"。
            # 需要 mweb/PO Token 时由 CLI --pot 或 ydl_opt_overrides 显式开启。
        opts.update(extra)  # extra 中的 extractor_args 会覆盖默认值
        if for_extraction and getattr(self, "_impersonate_extract", False):
            from importlib.util import find_spec
            if find_spec("curl_cffi"):
                opts.setdefault("impersonate", "chrome")
        overrides = dict(getattr(self, "_ydl_opt_overrides", None) or {})
        if overrides:
            # 后处理器与 download() 自带的（如音频转换）叠加，而不是整表替换
            override_pp = overrides.pop("postprocessors", None)
            if override_pp:
                opts["postprocessors"] = list(opts.get("postprocessors") or []) + list(
                    override_pp
                )
            # 深层合并 youtube extractor_args，避免整表替换丢掉 player_client
            override_ea = overrides.get("extractor_args")
            if isinstance(override_ea, dict):
                merged_ea = dict(opts.get("extractor_args") or {})
                for site, site_args in override_ea.items():
                    if isinstance(site_args, dict):
                        base_site = dict(merged_ea.get(site) or {})
                        base_site.update(site_args)
                        merged_ea[site] = base_site
                    else:
                        merged_ea[site] = site_args
                opts.update({k: v for k, v in overrides.items() if k != "extractor_args"})
                opts["extractor_args"] = merged_ea
            else:
                opts.update(overrides)
        if opts.get("ratelimit") and opts["ratelimit"] <= opts.get("throttledratelimit", 0):
            opts.pop("throttledratelimit", None)
        return opts

    # ------------------------------------------------------------------
    # 公开接口
    # ------------------------------------------------------------------

    def get_info(
        self,
        video_id: str,
        use_cookies: bool = True,
        cookiefile_override: str | Path | None = None,
        cookies_from_browser_override: str | None = None,
    ) -> dict[str, Any]:
        """获取视频元信息和可用格式列表。

        Args:
            video_id: YouTube/Bilibili ID 或完整 URL。
            use_cookies: 是否使用浏览器 Cookie。默认 True。

        Returns:
            yt-dlp info dict（title, uploader, duration, formats 等）。

        Raises:
            yt_dlp.utils.DownloadError: yt-dlp 内部错误（由调用方分类处理）。
        """
        media = self.parse_input(video_id)
        url = media.url
        has_explicit = self._has_explicit_cookie(
            media, cookiefile_override, cookies_from_browser_override
        )
        # 仅禁用浏览器 Cookie；显式 cookie 文件/覆盖不受 _browser_cookie_broken 影响
        if self._browser_cookie_broken and not has_explicit:
            use_cookies = False
        # Cookie 模式失败时自动回退无 Cookie（Chrome 锁定等场景；cookie 文件不回退）
        last_err = None
        has_cookiefile_override = cookiefile_override is not None
        has_browser_override = bool(cookies_from_browser_override)
        platform_cookiefile = self._cookiefile_for_platform(media.platform)
        use_browser = (
            use_cookies
            and bool(self._cookies_spec)
            and platform_cookiefile is None
            and not has_cookiefile_override
            and not has_browser_override
            and not self._browser_cookie_broken
        )
        attempts = [True, False] if use_browser else [use_cookies]
        with self._yt_dlp_lock:
            for attempt in attempts:
                opts: dict[str, Any] = {}
                try:
                    opts = self._make_opts(
                        use_cookies=attempt,
                        media=media,
                        cookiefile_override=cookiefile_override,
                        cookies_from_browser_override=cookies_from_browser_override,
                        for_extraction=True,
                    )
                    with _open_ydl(opts, media.platform) as ydl:
                        info = ydl.extract_info(url, download=False)
                        if info and len(info.get("formats", [])) > 0:
                            info.setdefault("_platform", media.platform)
                            info.setdefault("_source_url", media.url)
                            info.setdefault("_media_id", media.media_id)
                            if attempt != use_cookies:  # 浏览器 Cookie 回退成功 → 标记
                                self._browser_cookie_broken = True
                            if isinstance(opts.get("logger"), _EngineLogger):
                                opts["logger"].event("done", "SUCCESS")
                            return info
                        if info:
                            last_err = yt_dlp.utils.DownloadError(
                                f"{media.label} 返回了视频信息但格式列表为空"
                            )
                except Exception as exc:
                    if isinstance(opts.get("logger"), _EngineLogger):
                        opts["logger"].failure(exc)
                    if "copy chrome cookie" in str(exc).lower():
                        self._browser_cookie_broken = True  # 锁库，后续跳过浏览器 Cookie
                    last_err = exc
                    if classify_error(exc).code in {"RATE_LIMIT", "BOT_VERIFICATION", "CANCELLED"}:
                        break
        if last_err:
            detail = clean_error(last_err)
            raise yt_dlp.utils.DownloadError(
                f"No formats available for: {video_id} ({detail})"
            ) from last_err
        raise yt_dlp.utils.DownloadError(f"No formats available for: {video_id}")

    def list_formats(
        self,
        video_id: str = "",
        info: dict[str, Any] | None = None,
        min_height: int | None = None,
    ) -> list[dict[str, Any]]:
        """获取所有可用格式（过滤后）。

        Args:
            video_id: YouTube/Bilibili ID 或 URL。如提供 info 则可省略。
            info: 预先获取的 info dict（避免重复请求）。

        Returns:
            格式列表，每项含 format_id, resolution, codec, container,
            fps, filesize, filesize_str, type, note。
        """
        if info is None:
            if not video_id:
                raise ValueError("必须提供 video_id 或 info 参数")
            info = self.get_info(video_id)

        raw_formats: list[dict[str, Any]] = info.get("formats", [])

        def _height(resolution: str) -> int:
            try:
                return int(resolution.split("x")[-1].replace("p", ""))
            except (ValueError, IndexError):
                return 0

        results: list[dict[str, Any]] = []
        _VIDEO_EXTS = {"mp4", "m4a", "webm", "flv", "mkv", "mov", "m4s", "fmp4"}
        for fmt in raw_formats:
            if fmt.get("ext") not in _VIDEO_EXTS:
                continue
            resolution = fmt.get("resolution") or ""
            if resolution == "audio only":
                continue
            height = fmt.get("height") or 0
            if not resolution and height:
                resolution = f"{fmt.get('width', '?')}x{height}"
            elif not resolution:
                continue

            fmt_type = self._format_type(fmt)
            if fmt_type == "Audio":
                continue

            if min_height is not None:
                w = fmt.get("width") or 0
                try:
                    w_i = int(w) if w else 0
                except (TypeError, ValueError):
                    w_i = 0
                res_height = height or _height(resolution)
                if w_i > 0 and res_height > 0:
                    res_height = min(int(res_height), w_i)
                if res_height < min_height:
                    continue

            results.append({
                "format_id": fmt.get("format_id", ""),
                "resolution": resolution,
                "height": int(height) if height else _height(resolution),
                "width": fmt.get("width") or 0,
                "codec": fmt.get("vcodec") or fmt.get("acodec") or "—",
                "container": fmt.get("ext") or "—",
                "fps": fmt.get("fps"),
                "filesize": fmt.get("filesize"),
                "filesize_str": self._human_size(fmt.get("filesize")),
                "type": self._format_type(fmt),
                "note": self._format_note(fmt),
            })

        # 每档分辨率只保留最优版本：Video Only > Video+Audio，大文件 > 小文件
        return self._dedup_formats(results)

    def expand_playlist(
        self, url: str, limit: int | None = None, use_cookies: bool = False,
    ) -> list[str]:
        """展开播放列表/频道为单条视频来源；普通视频或失败时返回 [url]。

        只展开一层（``extract_flat``），不递归；去重后按 limit 截断。
        播放列表本身展开失败/为空时返回 []，避免把整条列表当成单视频排队。
        """
        fallback = [] if looks_like_playlist(url) else [url]
        opts = self._make_opts(
            use_cookies=use_cookies,
            extract_flat="in_playlist",
            skip_download=True,
            noplaylist=True,
            for_extraction=True,
        )
        try:
            with self._yt_dlp_lock:
                with _open_ydl(opts) as ydl:
                    info = ydl.extract_info(url, download=False)
        except Exception:
            return fallback
        entries = (info or {}).get("entries") or []
        results: list[str] = []
        seen: set[str] = set()
        for entry in entries:
            target = str(
                (entry or {}).get("webpage_url") or (entry or {}).get("url") or ""
            ).strip()
            if not target or target in seen:
                continue
            seen.add(target)
            results.append(target)
            if limit and len(results) >= limit:
                break
        return results or fallback

    @staticmethod
    def _has_video_stream(path: Path) -> bool:
        return probe_ops.has_video_stream(path, probe=_run_probe)

    @staticmethod
    def _audio_codec(path: Path) -> str | None:
        return probe_ops.audio_codec(path, probe=_run_probe)

    def download(
        self,
        video_id: str,
        format_id: str,
        output_dir: Path,
        progress_callback: Callable[[dict[str, Any]], None] | None = None,
        use_cookies: bool = True,
        needs_audio_merge: bool = True,
        min_height: int = 0,
        expected_height: int | None = None,
        strict_quality: bool = False,
        cookiefile_override: str | Path | None = None,
        cookies_from_browser_override: str | None = None,
        brutal: bool = False,
        filename_stem: str | None = None,
        audio_only: bool = False,
        audio_format: str = "m4a",
        format_resolver: Callable[[dict], tuple[str | None, bool, int | None]] | None = None,
        metadata: dict[str, str] | None = None,
    ) -> Path:
        """下载指定格式的视频。

        Args:
            video_id: YouTube/Bilibili ID 或完整 URL。
            format_id: yt-dlp format ID（audio_only 时忽略）。
            output_dir: 输出目录。
            progress_callback: 进度回调。
            use_cookies: 是否使用浏览器 Cookie。
            needs_audio_merge: Video Only 格式才需要合并音频，
                Video+Audio 格式传 False 避免双音轨。
            filename_stem: 输出文件名（不含扩展名）；为空时用媒体 ID。
            audio_only: 只取最佳音轨并转成 audio_format。
            audio_format: 仅音频输出格式（m4a / mp3 / opus）。
        """
        output_dir.mkdir(parents=True, exist_ok=True)

        output_template = str(output_dir / f"{filename_stem or '%(id)s'}.%(ext)s")
        media = self.parse_input(video_id)
        url = media.url
        # 与 get_info 一致：浏览器 Cookie 已坏且无显式 cookie 文件时禁用
        has_explicit = self._has_explicit_cookie(
            media, cookiefile_override, cookies_from_browser_override
        )
        if self._browser_cookie_broken and not has_explicit:
            use_cookies = False

        started = time.monotonic()
        first_byte = transfer_end = None

        def _progress_hook(d: dict[str, Any]) -> None:
            nonlocal first_byte, transfer_end
            if first_byte is None and d.get("status") == "downloading":
                first_byte = time.monotonic()
            if d.get("status") == "finished":
                transfer_end = time.monotonic()
            if progress_callback:
                progress_callback(d)
            if self._is_cancelled():
                raise yt_dlp.utils.DownloadError("下载已取消")

        selector_min_height = min_height if format_id == "best" else 0
        fmt_str = self.build_format_selector(
            format_id,
            min_height=selector_min_height,
            needs_audio_merge=needs_audio_merge,
        )
        download_extras: dict[str, Any] = {
            "format": fmt_str,
            "outtmpl": output_template,
            "progress_hooks": [_progress_hook],
            "buffersize": 4 * 1024 * 1024,
            "keep_fragments": False,
            "prefer_ffmpeg": True,
        }
        if audio_only:
            download_extras["format"] = "bestaudio/best"
            download_extras["postprocessors"] = [{
                "key": "FFmpegExtractAudio",
                "preferredcodec": audio_format,
                "preferredquality": "0",
            }]
        else:
            download_extras["merge_output_format"] = "mp4"
            download_extras["format_sort"] = ["acodec:aac", "vcodec:h264"]
        if brutal:
            download_extras.update(BRUTAL_YDL_OPTS)
        else:
            download_extras.update(NORMAL_YDL_OPTS)
        opts = self._make_opts(
            use_cookies=use_cookies,
            media=media,
            cookiefile_override=cookiefile_override,
            cookies_from_browser_override=cookies_from_browser_override,
            **download_extras,
        )

        if format_resolver and not audio_only:
            # yt-dlp calls this with normalized formats before transferring media.
            def select_format(context):
                nonlocal expected_height, needs_audio_merge, min_height
                selected, needs_audio_merge, expected_height = format_resolver(
                    {"formats": context["formats"], "_platform": media.platform},
                )
                if selected is None:
                    raise QualitySkipped(f"低于 {min_height}p，跳过下载: {video_id}")
                if expected_height is not None:
                    min_height = 0
                spec = self.build_format_selector(
                    selected, min_height=min_height if selected == "best" else 0,
                    needs_audio_merge=needs_audio_merge,
                )
                return ydl.build_format_selector(spec)(context)

            opts["format"] = select_format

        protected: list[tuple[Path, Path]] = []
        exts = AUDIO_EXTS if audio_only else VIDEO_EXTS
        if filename_stem:
            protected = _stash_existing_files(output_dir, filename_stem, exts)
        ok = False
        try:
            with self._yt_dlp_lock:
                with _open_ydl(opts, media.platform) as ydl:
                    try:
                        info = ydl.extract_info(url, download=True)
                    except QualitySkipped:
                        raise
                    except Exception as exc:
                        AppLogger.log_exception(exc, f"下载失败: {video_id}")
                        raise
                    if info is None:
                        raise yt_dlp.utils.DownloadError("下载失败：无法获取视频信息")
                    if metadata is not None:
                        metadata["title"] = info.get("title") or ""
                    filename: str = ydl.prepare_filename(info)
                    path = Path(filename)
                    preferred_exts = AUDIO_EXTS if audio_only else VIDEO_EXTS
                    if not path.exists() or path.suffix.lower() not in preferred_exts:
                        stem = path.stem
                        candidates = list(output_dir.glob(f"{glob.escape(stem)}.*"))
                        preferred = [
                            c for c in candidates if c.suffix.lower() in preferred_exts
                        ]
                        if preferred:
                            path = max(preferred, key=lambda p: p.stat().st_size)
                        elif candidates:
                            path = candidates[0]
                        else:
                            raise yt_dlp.utils.DownloadError(
                                f"下载完成但找不到输出文件: {path}"
                            )
                    validation_start = time.monotonic()
                    probe_ops.verify_download(
                        path, info.get("duration"), audio_only=audio_only, require_audio=needs_audio_merge,
                        min_height=min_height, expected_height=expected_height, probe=_run_probe,
                    )

                ok = True
                if first_byte and transfer_end:
                    AppLogger.get_logger().debug(
                        "platform=%s startup_s=%.3f transfer_s=%.3f postprocess_s=%.3f validation_s=%.3f",
                        media.platform, first_byte - started, transfer_end - first_byte,
                        validation_start - transfer_end, time.monotonic() - validation_start,
                    )
                if isinstance(opts.get("logger"), _EngineLogger):
                    opts["logger"].event("done", "SUCCESS")
                return path
        except QualitySkipped:
            raise
        except Exception as exc:
            if isinstance(opts.get("logger"), _EngineLogger):
                opts["logger"].failure(exc)
            raise
        finally:
            if filename_stem:
                _finish_stashed_files(protected, ok)

    @staticmethod
    def cleanup_partial_files(output_dir: Path) -> None:
        """清理下载中残留的分片/临时文件，避免占满磁盘。"""
        if not output_dir.exists():
            return
        fragment_pattern = re.compile(r".*\.f\d+\..+")
        for path in output_dir.iterdir():
            if not path.is_file():
                continue
            name = path.name.lower()
            if name.endswith(".part") or fragment_pattern.match(name):
                path.unlink(missing_ok=True)

    def clear_cancel(self) -> None:
        """清除取消标志。仅在新会话（单视频/批跑）开始时调用，勿在 download() 内调用。"""
        owner = self._cancel_coordinator or self
        with owner._cancel_lock:
            owner._cancelled = False

    def cancel(self) -> None:
        """取消当前下载（线程安全；协调器会取消所有 clone）。"""
        owner = self._cancel_coordinator or self
        with owner._cancel_lock:
            owner._cancelled = True

    # ------------------------------------------------------------------
    # Cookie 管理
    # ------------------------------------------------------------------

    @staticmethod
    def _load_saved_cookiefile() -> Path | None:
        return cookie_ops.load_saved_cookiefile(_COOKIE_CONFIG)

    @staticmethod
    def _load_saved_cookiefiles() -> dict[str, Path]:
        return cookie_ops.load_saved_cookiefiles(_PLATFORM_COOKIE_CONFIGS, YoutubeDownloader._load_saved_cookiefile)

    @staticmethod
    def _persist_cookiefile(path: Path | None) -> None:
        return cookie_ops.persist_cookiefile(path, _COOKIE_CONFIG)

    @staticmethod
    def _persist_platform_cookiefile(platform: str, path: Path | None) -> None:
        return cookie_ops.persist_platform_cookiefile(platform, path, _PLATFORM_COOKIE_CONFIGS)

    def _cookiefile_for_platform(self, platform: str | None) -> Path | None:
        if platform and platform in self._platform_cookiefiles:
            return self._platform_cookiefiles[platform]
        if (
            self._cookiefile_path
            and (self._cookiefile_platform is None or platform is None or self._cookiefile_platform == platform)
        ):
            return self._cookiefile_path
        return None

    def has_cookie_for_source(self, source: str) -> bool:
        """Return whether a cookie source is available for a media input."""
        try:
            media = self.parse_input(source)
        except ValueError:
            media = None
        if self._cookiefile_for_platform(media.platform if media else None):
            return True
        return bool(self._cookies_spec)

    def cookie_source(self) -> str:
        """当前 Cookie 来源描述（用于 UI 显示）。"""
        if self._cookiefile_path:
            prefix = self._platform_label(self._cookiefile_platform) if self._cookiefile_platform else "file"
            return f"{prefix}:{self._cookiefile_path.name}"
        if self._cookies_spec:
            return f"browser:{self._cookies_spec}"
        return ""

    @staticmethod
    def _read_cookie_text(path: Path) -> str:
        return cookie_ops.read_cookie_text(path)

    @staticmethod
    def is_netscape_cookie_file(path: str | Path) -> bool:
        return cookie_ops.is_netscape_cookie_file(path)

    @staticmethod
    def validate_cookie_file(path: str | Path, platform: str | None = None) -> tuple[bool, str]:
        return cookie_ops.validate_cookie_file(path, platform)

    def set_cookiefile(
        self,
        path: str | Path,
        *,
        persist: bool = True,
        preferred_platform: str | None = None,
    ) -> None:
        """设置 Netscape 格式 cookie 文件（优先于浏览器 Cookie）。

        preferred_platform: GUI 当前选中平台；有值时按该平台校验域名并入库。
        """
        cookie_path = Path(path).expanduser().resolve()
        if not cookie_path.is_file():
            raise ValueError(f"文件不存在: {cookie_path}")
        try:
            text = self._read_cookie_text(cookie_path)
        except OSError as exc:
            raise ValueError(f"无法读取文件: {exc}") from exc
        detected = self._cookie_platform_from_text(text)
        platform = preferred_platform or detected
        ok, msg = self.validate_cookie_file(cookie_path, platform=platform)
        if not ok:
            raise ValueError(msg)
        self._cookiefile_path = cookie_path
        self._cookiefile_platform = platform
        if platform:
            self._platform_cookiefiles[platform] = cookie_path
        self._cookies_spec = None
        self._browser_cookie_broken = False
        if persist:
            if platform:
                self._persist_platform_cookiefile(platform, cookie_path)
            # Keep legacy config for YouTube so existing installs continue to work.
            if platform in (None, "youtube"):
                self._persist_cookiefile(cookie_path)


    def clear_cookiefile(self, *, persist: bool = True) -> None:
        """清除 Cookie 文件，不自动启用浏览器读取。"""
        old_platform = self._cookiefile_platform
        self._cookiefile_path = None
        self._cookiefile_platform = None
        self._browser_cookie_broken = False
        if persist:
            if old_platform:
                self._platform_cookiefiles.pop(old_platform, None)
                self._persist_platform_cookiefile(old_platform, None)
            self._persist_cookiefile(None)
        self._cookies_spec = None

    def validate_cookies(self) -> tuple[bool, str]:
        """联网探测 Cookie 是否能让当前平台返回格式列表。"""
        if not self._cookiefile_path and not self._cookies_spec:
            return False, "未配置 Cookie"

        using_file = bool(self._cookiefile_path)
        platform = self._cookiefile_platform or "youtube"
        label = self._platform_label(platform)

        plugin = get_platform(platform)
        if plugin and using_file and plugin.requires_js_runtime_for_cookie_file():
            if not _resolve_tool("deno") and not _resolve_tool("node"):
                return False, (
                    "未检测到 deno 或 node.js。\n"
                    "Cookie 模式需要 JS 运行时才能通过 YouTube 验证。\n"
                    "请运行: powershell -ExecutionPolicy Bypass -File scripts\\setup_dev.ps1\n"
                    "或: winget install Denoland.Deno\n"
                    "安装后重启应用再试。"
                )
        test_source = plugin.probe_source if plugin else "dQw4w9WgXcQ"
        cookie_err: Exception | None = None
        try:
            info = self.get_info(test_source, use_cookies=True)
            n = len(info.get("formats", []))
            return True, f"Cookie 验证通过 ({n} formats, {self.cookie_source()})"
        except Exception as exc:
            cookie_err = exc

        # 对比：无 Cookie 是否能获取格式
        try:
            info_no = self.get_info(test_source, use_cookies=False)
            if len(info_no.get("formats", [])) > 0:
                detail = clean_error(cookie_err) if cookie_err else "未知错误"
                return False, (
                    f"Cookie 未能改善访问（不使用 Cookie 反而能获取格式）。\n"
                    f"可能 cookies.txt 已过期或导出不完整。\n"
                    f"详情: {detail}\n"
                    f"请重新登录 {label} 后导出新的 cookies.txt。"
                )
        except Exception:
            pass

        detail = clean_error(cookie_err) if cookie_err else f"{label} 未返回格式"
        hints: list[str] = []
        if using_file:
            hints.append(f"确认 cookies.txt 来自已登录 {label} 的浏览器（扩展 Get cookies.txt LOCALLY）")
        if platform == "bilibili" and using_file:
            hints.append("Bilibili 高画质通常需要 cookies.txt 中包含 SESSDATA")
        if "bot" in detail.lower() or "sign in" in detail.lower():
            hints.append(f"{label} 仍要求验证，请重新导出 Cookie 或换网络/IP 后重试")
        if _resolve_tool("deno") or _resolve_tool("node"):
            hints.append("已检测到 JS 运行时，若仍失败多为 Cookie 过期")
        hint_text = "\n".join(f"- {h}" for h in hints) if hints else ""
        msg = f"Cookie 验证失败: {detail}"
        if hint_text:
            msg += f"\n{hint_text}"
        msg += "\n\nCookie 文件已加载，可导入 CSV 后开始批量下载。"
        return False, msg

    # ------------------------------------------------------------------
    # CSV
    # ------------------------------------------------------------------

    @staticmethod
    def _clean_fieldname(name: str) -> str:
        return (name or "").strip().strip("\ufeff").strip()

    @staticmethod
    def _normalize_column_key(name: str) -> str:
        return YoutubeDownloader._clean_fieldname(name).lower().replace(" ", "_").replace("-", "_")

    @staticmethod
    def load_csv(filepath: Path, column: str = "") -> list[str]:
        """从 CSV/TSV/TXT 读取媒体来源列表（自动去重、支持 URL 提取）。"""
        rows = YoutubeDownloader.load_csv_rows(filepath, column=column)
        return [row["video_id"] for row in rows]

    @staticmethod
    def load_csv_rows(filepath: Path, column: str = "") -> list[dict[str, str]]:
        """从 CSV/TSV/TXT 读取带原始字段的记录，保留 output_dir 等信息。"""
        if not filepath.exists():
            raise FileNotFoundError(f"文件不存在: {filepath}")

        ext = filepath.suffix.lower()
        if ext == ".tsv":
            delimiters: tuple[str, ...] = ("\t",)
        else:
            delimiters = _CSV_DELIMITERS

        last_err: Exception | None = None
        last_value_err: Exception | None = None
        for encoding in _CSV_ENCODINGS:
            for delimiter in delimiters:
                try:
                    rows = YoutubeDownloader._load_csv_rows_with_delimiter(
                        filepath, encoding=encoding, delimiter=delimiter, column=column,
                    )
                    if rows:
                        return rows
                except UnicodeDecodeError as exc:
                    last_err = exc
                    break
                except UnicodeError as exc:
                    last_err = exc
                    break
                except ValueError as exc:
                    last_value_err = exc
                    continue
                except csv.Error:
                    continue

        if last_value_err:
            raise last_value_err
        raise ValueError(
            f"无法识别文件编码或格式: {filepath}"
            + (f"（{last_err}）" if last_err else "")
        ) from last_err

    @staticmethod
    def _load_csv_rows_with_delimiter(
        filepath: Path,
        *,
        encoding: str,
        delimiter: str,
        column: str,
    ) -> list[dict[str, str]]:
        with open(filepath, "r", encoding=encoding, newline="") as f:
            sample = f.read(4096)
            f.seek(0)
            if not sample.strip():
                return []

            reader = csv.DictReader(f, delimiter=delimiter)
            fieldnames = [
                YoutubeDownloader._clean_fieldname(name)
                for name in (reader.fieldnames or [])
            ]
            fieldnames = [name for name in fieldnames if name]
            if len(fieldnames) == 1 and any(ch in fieldnames[0] for ch in (";", "\t", "|")):
                embedded = fieldnames[0]
                for alt in (";", "\t", "|"):
                    if alt in embedded:
                        f.seek(0)
                        nested = YoutubeDownloader._load_csv_rows_with_delimiter(
                            filepath,
                            encoding=encoding,
                            delimiter=alt,
                            column=column,
                        )
                        if nested:
                            return nested
                        break

            if not fieldnames:
                f.seek(0)
                return YoutubeDownloader._read_headerless_column(f, delimiter)

            if len(fieldnames) == 1 and YoutubeDownloader._looks_like_media_cell(fieldnames[0]):
                f.seek(0)
                headerless = YoutubeDownloader._read_headerless_column(f, delimiter)
                if headerless:
                    return headerless

            raw_rows = list(reader)
            used_column, rows = YoutubeDownloader._detect_best_column(
                fieldnames, raw_rows, column,
            )
            if rows:
                for record in rows:
                    record["_import_column"] = used_column or ""
                return rows

            f.seek(0)
            headerless = YoutubeDownloader._read_headerless_column(f, delimiter)
            if headerless:
                for record in headerless:
                    record["_import_column"] = ""
                return headerless

            preview_cols = ", ".join(fieldnames[:8])
            if len(fieldnames) > 8:
                preview_cols += ", ..."
            raise ValueError(
                f"未在表头 [{preview_cols}] 中找到有效视频 ID/链接。"
                f"请确认列内为 YouTube ID、BV 号或完整 URL"
            )

    @staticmethod
    def _detect_best_column(
        fieldnames: list[str],
        raw_rows: list[dict[str, str]],
        preferred: str,
    ) -> tuple[str | None, list[dict[str, str]]]:
        target = YoutubeDownloader._resolve_column(fieldnames, preferred)
        if target:
            rows = YoutubeDownloader._extract_rows_from_raw(raw_rows, target)
            if rows:
                return target, rows

        best_column: str | None = None
        best_rows: list[dict[str, str]] = []
        best_score = -1
        for col in fieldnames:
            rows = YoutubeDownloader._extract_rows_from_raw(raw_rows, col)
            score = sum(
                YoutubeDownloader._media_cell_score(row.get(col, "") or "")
                for row in raw_rows
            )
            if len(rows) > len(best_rows) or (len(rows) == len(best_rows) and score > best_score):
                best_rows = rows
                best_column = col
                best_score = score
        return best_column, best_rows

    @staticmethod
    def _looks_like_media_cell(value: str) -> bool:
        return YoutubeDownloader._media_cell_score(value) > 0

    @staticmethod
    def _media_cell_score(value: str) -> int:
        text = (value or "").strip()
        if not text:
            return 0
        lower = text.lower()
        if (
            "://" in text
            or "youtu" in lower
            or "bilibili" in lower
            or "b23.tv" in lower
            or "tiktok" in lower
        ):
            return 3
        if re.search(r"\b(?:BV[0-9A-Za-z]{10}|av\d+)_p\d+\b", text, flags=re.I):
            return 3
        if re.search(r"\bBV[0-9A-Za-z]{10}\b", text, flags=re.I):
            return 3
        if re.search(r"\bav\d+\b", text, flags=re.I):
            return 2
        if re.fullmatch(r"\d{15,25}", text):
            return 2
        if re.fullmatch(r"[A-Za-z0-9_-]{11}", text):
            return 2
        return 0

    @staticmethod
    def _extract_rows_from_raw(
        raw_rows: list[dict[str, str]],
        target_column: str,
    ) -> list[dict[str, str]]:
        rows: list[dict[str, str]] = []
        seen: set[str] = set()
        target_key = YoutubeDownloader._normalize_column_key(target_column)
        for row_no, row in enumerate(raw_rows, start=1):
            raw_value = row.get(target_column, "") or ""
            media_value = raw_value
            if target_key in {"aid", "av"} and raw_value.strip().isdigit():
                media_value = f"av{raw_value.strip()}"
            vid = YoutubeDownloader._normalize_video_id(media_value)
            if not vid or vid in seen:
                continue
            if target_key not in {"aid", "av"} and YoutubeDownloader._media_cell_score(raw_value) <= 0:
                continue
            seen.add(vid)
            media = YoutubeDownloader.parse_input(media_value)
            record = {key: (value or "") for key, value in row.items() if value is not None}
            record["video_id"] = vid
            record["platform"] = media.platform
            record["source_url"] = media.url
            record["media_id"] = media.media_id
            record["_row"] = str(row_no)
            cookiefile = (
                record.get("cookiefile")
                or record.get("cookies_file")
                or record.get("cookie_file")
                or ""
            ).strip()
            if cookiefile:
                record["cookiefile"] = cookiefile
            browser_cookie = (record.get("cookies_from_browser") or "").strip()
            if browser_cookie:
                record["cookies_from_browser"] = browser_cookie
            rows.append(record)
        return rows

    @staticmethod
    def _read_headerless_column(handle: Any, delimiter: str) -> list[dict[str, str]]:
        """解析无表头单列文件（每行一个 ID/URL）。"""
        reader = csv.reader(handle, delimiter=delimiter)
        rows: list[dict[str, str]] = []
        seen: set[str] = set()
        for row_no, line in enumerate(reader, start=1):
            if not line:
                continue
            for raw_value in line:
                text = (raw_value or "").strip()
                if not text or text.startswith("#"):
                    continue
                vid = YoutubeDownloader._normalize_video_id(text)
                if not vid or vid in seen:
                    continue
                if YoutubeDownloader._media_cell_score(text) <= 0:
                    continue
                seen.add(vid)
                media = YoutubeDownloader.parse_input(text)
                rows.append({
                    "video_id": vid,
                    "platform": media.platform,
                    "source_url": media.url,
                    "media_id": media.media_id,
                    "_row": str(row_no),
                })
        return rows

    @staticmethod
    def _resolve_column(fieldnames: list[str], preferred: str) -> str | None:
        """在表头中匹配视频 ID 列，支持中英文别名。"""
        normalized = {
            YoutubeDownloader._normalize_column_key(name): name
            for name in fieldnames
            if YoutubeDownloader._clean_fieldname(name)
        }
        if preferred:
            key = YoutubeDownloader._normalize_column_key(preferred)
            if key in normalized:
                return normalized[key]

        for alias in _CSV_COLUMN_ALIASES:
            key = YoutubeDownloader._normalize_column_key(alias)
            if key in normalized:
                return normalized[key]
        return None

    @staticmethod
    def _normalize_video_id(value: str) -> str:
        """从原始单元格内容中提取可下载媒体来源。"""
        text = (value or "").strip()
        if not text:
            return ""
        media = YoutubeDownloader.parse_input(text)
        if media.platform == "youtube":
            if "youtube" in text.lower() or "youtu.be" in text.lower() or re.fullmatch(
                r"[A-Za-z0-9_-]{11}", media.media_id
            ):
                return media.media_id
            return ""
        if media.platform == "bilibili":
            parsed = urlparse(media.original if "://" in media.original else media.url)
            if parsed.netloc.lower().endswith("b23.tv"):
                return media.url
            # 分P 的 ?p=N 必须保留，否则永远只下第 1 集；p=1 等同于无参数
            page = (parse_qs(parsed.query).get("p") or [""])[0]
            if (
                page.isdigit()
                and int(page) > 1
                and not re.search(r"_p\d+$", media.media_id, re.I)
            ):
                return f"{media.media_id}_p{page}"
            return media.media_id
        if "://" in text:
            return media.url
        return ""

    def redetect_browser(self) -> bool:
        """按用户操作重新检测浏览器，不导出 Cookie 文件。

        返回 True 表示检测到了可用的 Cookie 源（文件或浏览器）。
        """
        info = self.detect_browser()
        self._cookies_spec = f"{info[0]}:{info[1]}" if info else None
        self._browser_cookie_broken = False
        if not self._cookies_spec:
            return False
        return True

    # ------------------------------------------------------------------
    # 内部辅助
    # ------------------------------------------------------------------

    @staticmethod
    def format_height(fmt: dict[str, Any]) -> int:
        """从格式条目解析清晰度档位高度（像素）。

        竖屏视频（如 720x1280）按短边计档（720p），避免被当成 1280p 而误跳过。
        若只有 height、缺少 width，仍优先从 resolution 的 WxH 取短边。
        """
        def _as_int(value: Any) -> int:
            try:
                return int(value) if value not in (None, "", "none") else 0
            except (TypeError, ValueError):
                return 0

        def _from_resolution(resolution: str) -> int:
            resolution = (resolution or "").strip().lower()
            if "x" not in resolution:
                try:
                    return int(resolution.replace("p", "").strip())
                except (ValueError, AttributeError):
                    return 0
            try:
                left, right = resolution.replace("p", "").split("x", 1)
                dims = [_as_int(left), _as_int(right)]
                if dims[0] > 0 and dims[1] > 0:
                    return min(dims)
            except (ValueError, IndexError):
                pass
            return 0

        h = _as_int(fmt.get("height"))
        w = _as_int(fmt.get("width"))
        if h > 0 and w > 0:
            tier = min(h, w)
        else:
            tier = _from_resolution(str(fmt.get("resolution") or ""))
            if tier <= 0 and h > 0:
                tier = h

        if tier <= 0:
            note = str(fmt.get("note") or fmt.get("format_note") or "").lower()
            m = re.search(r"(\d{3,4})\s*p", note)
            if m:
                tier = int(m.group(1))

        return tier

    @staticmethod
    def resolve_format_id(
        formats: list[dict[str, Any]],
        target_height: int = 720,
        *,
        min_height: int | None = None,
        strict: bool = True,
    ) -> str | None:
        """按目标清晰度选择格式。

        strict=True 时优先精确匹配目标档位；仅当该档位不存在时，
        才回退到最接近的可用分辨率。strict=False 时选择不低于目标的最佳格式。
        """
        if min_height is not None:
            target_height = min_height

        video_formats = [
            fmt for fmt in formats
            if fmt.get("container") in {"mp4", "webm", "flv", "mkv", "mov", "m4s", "fmp4"}
            and fmt.get("type") in {"Video+Audio", "Video Only"}
        ]
        if not video_formats:
            return None

        def _pick_best(candidates: list[dict[str, Any]]) -> str | None:
            if not candidates:
                return None
            candidates.sort(
                key=lambda fmt: (
                    0 if fmt.get("type") == "Video+Audio" else 1,
                    -(fmt.get("filesize") or 0),
                )
            )
            return candidates[0].get("format_id")

        heights = {YoutubeDownloader.format_height(fmt) for fmt in video_formats}
        heights.discard(0)
        if not heights:
            return None

        if strict:
            # 严格档位：只下载所选清晰度。
            # 特例：1080 缺失时，允许向下兼容 720；其他档位不兼容。
            target_height = max(720, target_height)
            exact = [
                fmt for fmt in video_formats
                if YoutubeDownloader.format_height(fmt) == target_height
            ]
            chosen = _pick_best(exact)
            if chosen:
                return chosen

            if target_height == 1080:
                fallback_720 = [
                    fmt for fmt in video_formats
                    if YoutubeDownloader.format_height(fmt) == 720
                ]
                return _pick_best(fallback_720)

            return None

        if target_height <= 720:
            candidates = [
                fmt for fmt in video_formats
                if YoutubeDownloader.format_height(fmt) >= 720
            ]
            if candidates:
                candidates.sort(
                    key=lambda fmt: YoutubeDownloader.format_height(fmt),
                    reverse=True,
                )
                return candidates[0].get("format_id", None)
            return None

        candidates = [
            fmt for fmt in video_formats
            if YoutubeDownloader.format_height(fmt) >= target_height
        ]
        if candidates:
            candidates.sort(
                key=lambda fmt: YoutubeDownloader.format_height(fmt),
                reverse=True,
            )
            return candidates[0].get("format_id", None)

        fallback = [
            fmt for fmt in video_formats
            if YoutubeDownloader.format_height(fmt) >= 720
        ]
        if fallback:
            fallback.sort(
                key=lambda fmt: YoutubeDownloader.format_height(fmt),
                reverse=True,
            )
            return fallback[0].get("format_id", None)

        return None

    @staticmethod
    def _dedup_formats(formats: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """每档分辨率只保留最优版本：Video Only 优先（画质更高），再按文件大小。"""
        best: dict[str, dict[str, Any]] = {}
        for f in formats:
            key = f["resolution"]
            if key not in best:
                best[key] = f
                continue
            # Video Only > Video+Audio
            cur_type = 0 if f["type"] == "Video Only" else 1
            old_type = 0 if best[key]["type"] == "Video Only" else 1
            if cur_type < old_type or (
                cur_type == old_type
                and (f["filesize"] or 0) > (best[key]["filesize"] or 0)
            ):
                best[key] = f
        def _sort_key(f: dict[str, Any]) -> int:
            res = f.get("resolution", "")
            try:
                return int(res.split("x")[-1])
            except (ValueError, IndexError):
                return 0
        return sorted(best.values(), key=_sort_key, reverse=True)

    @staticmethod
    def _format_note(fmt: dict[str, Any]) -> str:
        note = fmt.get("format_note", "")
        if note and note != "unknown":
            return note
        res = fmt.get("resolution") or ""
        if res and res != "audio only":
            return res
        return ""

    @staticmethod
    def _format_type(fmt: dict[str, Any]) -> str:
        vcodec = fmt.get("vcodec", "none")
        acodec = fmt.get("acodec", "none")
        has_video = vcodec and vcodec != "none"
        has_audio = acodec and acodec != "none"
        if has_video and has_audio:
            return "Video+Audio"
        if has_video:
            return "Video Only"
        return "Audio"

    @staticmethod
    def _human_size(size_bytes: int | None) -> str:
        if size_bytes is None:
            return "—"
        if size_bytes < 1024:
            return f"{size_bytes}B"
        if size_bytes < 1024 * 1024:
            return f"{size_bytes / 1024:.1f}KB"
        if size_bytes < 1024 * 1024 * 1024:
            return f"{size_bytes / (1024 * 1024):.1f}MB"
        return f"{size_bytes / (1024 * 1024 * 1024):.2f}GB"
