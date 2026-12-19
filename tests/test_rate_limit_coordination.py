"""Phase 1 回归：限流退避、重试预算、平台闸门与可取消等待。"""

from __future__ import annotations

import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
import yt_dlp

import batch_runner
from batch_runner import BatchRunner
from download_errors import classify_error, retry_after_from_error
from pacing import AdaptivePacer, PlatformGate, interruptible_wait


class FakeDownloader:
    def __init__(self, errors: list[str] | None = None):
        self._cancelled = False
        self.calls: list[dict] = []
        self.errors = list(errors or [])

    def clear_cancel(self):
        self._cancelled = False

    def _is_cancelled(self):
        return self._cancelled

    def has_cookie_for_source(self, source):
        return False

    def uses_browser_cookies_only(self):
        return False

    def clone_for_worker(self, brutal=False):
        return self

    def get_info(self, source, use_cookies=False, **kwargs):
        self.calls.append(("info", source, use_cookies))
        if self.errors:
            raise yt_dlp.utils.DownloadError(self.errors.pop(0))
        return {"title": "demo", "_platform": "generic", "formats": []}

    def list_formats(self, **kwargs):
        return []

    def download(self, **kwargs):
        self.calls.append(("download", kwargs["video_id"], kwargs["use_cookies"]))
        return kwargs["output_dir"] / "fake.mp4"


def make_runner(tmp_path: Path, downloader=None):
    r = BatchRunner(downloader or FakeDownloader(), ["a"], "auto", tmp_path)
    r._make_pacer = lambda: SimpleNamespace(
        on_success=lambda: None, on_skip=lambda: None,
        on_bot_or_rate_limit=lambda **k: None, wait=lambda **k: None,
        delay_since=lambda *a, **k: 0.0,
    )
    # 测试用短冷却，避免真实长睡眠
    r._rate_gate = PlatformGate(base_cooldown=0.05, max_cooldown=0.1)
    return r


def fast_gate(**kwargs):
    return PlatformGate(base_cooldown=0.05, max_cooldown=0.1, **kwargs)


# ---- Retry-After 解析 -------------------------------------------------

def test_retry_after_seconds_parsed(monkeypatch):
    assert retry_after_from_error("HTTP Error 429. Retry-After: 17") == 17.0
    assert retry_after_from_error("retry-after: 5 seconds") == 5.0
    assert retry_after_from_error("no header here") is None
    monkeypatch.setattr(time, "time", lambda: 1445412470)
    assert retry_after_from_error("Retry-After: Wed, 21 Oct 2015 07:28:00 GMT") == 10
    assert retry_after_from_error("Retry-After: 86400") == 86400


# ---- 重试预算（不做嵌套放大） ------------------------------------------

def test_persistent_429_is_bounded_in_sequential(tmp_path):
    dl = FakeDownloader(errors=["HTTP Error 429: Too Many Requests"] * 10)
    r = make_runner(tmp_path, dl)
    status, _cu, cat, _msg, _t = r._try_download("a", 0, 1)
    assert status == "failed" and cat.code == "RATE_LIMIT"
    # 预算 = 1 次初始 + RATE_LIMIT_EXTRA_RETRIES 次，不再嵌套放大
    info_calls = [c for c in dl.calls if c[0] == "info"]
    assert len(info_calls) == 1 + batch_runner.RATE_LIMIT_EXTRA_RETRIES


def test_persistent_429_is_bounded_in_brutal(tmp_path):
    dl = FakeDownloader(errors=["HTTP Error 429: Too Many Requests"] * 10)
    r = make_runner(tmp_path, dl)
    r._brutal_max_workers = lambda: 1
    row = r._process_one_video_brutal(0, "a", 1)
    assert row["error_category"] == "RATE_LIMIT"
    info_calls = [c for c in dl.calls if c[0] == "info"]
    # 1 初始 + 2 次暴力重试（限流重试层关闭，不嵌套）
    assert len(info_calls) == 3


def test_final_classification_reflects_latest_failure(tmp_path):
    dl = FakeDownloader(errors=["HTTP Error 429: Too Many Requests", "Video unavailable"])
    r = make_runner(tmp_path, dl)
    status, _cu, cat, msg, _t = r._try_download("a", 0, 1)
    assert status == "failed" and cat.code == "VIDEO_UNAVAILABLE"
    assert "unavailable" in msg.lower()


def test_cookie_context_survives_rate_limit_retry(tmp_path):
    dl = FakeDownloader(errors=["HTTP Error 429: Too Many Requests"])
    r = make_runner(tmp_path, dl)
    status, cookie_used, _cat, _msg, _t = r._try_download("a", 0, 1, use_cookies=True)
    assert status == "success" and cookie_used is True
    info_calls = [c for c in dl.calls if c[0] == "info"]
    assert [c[2] for c in info_calls] == [True, True]


def test_cancel_during_gate_cooldown_prevents_extraction(tmp_path, monkeypatch):
    dl = FakeDownloader(errors=["HTTP Error 429: Too Many Requests"])
    r = make_runner(tmp_path, dl)
    r._rate_gate = PlatformGate(base_cooldown=30.0)
    monkeypatch.setattr(
        time, "sleep", lambda s: setattr(r._downloader, "_cancelled", True),
    )
    r._try_download("a", 0, 1)
    assert [c for c in dl.calls if c[0] == "info"] == [("info", "a", False)]


def test_interruptible_wait_returns_false_on_cancel():
    assert interruptible_wait(60.0, stop=lambda: True) is False
    assert interruptible_wait(0.1, stop=lambda: False) is True


# ---- 平台闸门 ---------------------------------------------------------

def test_gate_pauses_same_platform_and_releases_after_cooldown():
    gate = fast_gate()
    gate.hit("youtube", retry_after=0.2)
    assert gate.cooldown_remaining("youtube") > 0
    assert gate.admit("youtube") is True  # 冷却很短，阻塞后放行
    assert gate.cooldown_remaining("youtube") == 0


def test_gate_other_platform_unaffected():
    gate = fast_gate()
    gate.hit("youtube")
    assert gate.cooldown_remaining("bilibili") == 0
    assert gate.admit("bilibili") is True


def test_gate_reduces_concurrency_then_recovers_gradually():
    gate = fast_gate()
    assert gate.worker_ceiling("youtube", 4) == 4
    gate.hit("youtube")
    assert gate.worker_ceiling("youtube", 4) == 1
    # 冷却结束后随健康结果逐步恢复
    gate._until["youtube"] = time.monotonic() - 1
    assert 1 <= gate.worker_ceiling("youtube", 4) < 4
    for _ in range(gate.recover_streak * 4):
        gate.on_success("youtube")
    assert gate.worker_ceiling("youtube", 4) == 4


def test_gate_retry_after_overrides_penalty():
    gate = fast_gate(clock=lambda: 100.0)
    gate.hit("youtube", retry_after=0.3)
    assert gate.cooldown_remaining("youtube") == pytest.approx(0.3)


def test_gate_admit_cancellable_during_cooldown():
    gate = fast_gate()
    gate.hit("youtube", retry_after=30.0)
    cancelled = threading.Event()
    result: list[bool] = []
    t = threading.Thread(
        target=lambda: result.append(gate.admit("youtube", stop=cancelled.is_set)),
    )
    t.start()
    time.sleep(0.05)
    cancelled.set()
    t.join(2)
    assert result == [False]


# ---- 顺序批量的节奏一致性 ----------------------------------------------

class RecordingPacer:
    def __init__(self):
        self.delays = []

    def delay_since(self, last_ts, **kwargs):
        self.delays.append(last_ts)
        return 0.0

    def on_success(self):
        pass

    def on_skip(self):
        pass

    def on_bot_or_rate_limit(self, **kwargs):
        pass

    def wait(self, **kwargs):
        pass


def _sequencer(tmp_path, ids, dl=None):
    r = make_runner(tmp_path, dl or FakeDownloader())
    r.run()  # 先走完整路径初始化 _batch_results 等运行态
    pacer = RecordingPacer()
    r._make_pacer = lambda: pacer
    r._video_ids = list(ids)
    r._indices = {vid: i for i, vid in enumerate(ids)}
    r._row_numbers = {vid: i + 1 for i, vid in enumerate(ids)}
    r._seen_ids = set(ids)
    r._expected = len(ids)
    r._process_one_video = lambda index, vid, total: r._result_row(
        vid, "success", "SUCCESS", "fake.mp4", False, "",
    )
    return r, pacer


def test_initial_pending_jobs_respect_pacing_with_live_queue(tmp_path):
    r, pacer = _sequencer(tmp_path, ["a", "b"])
    r._idle_exit_seconds = 0
    r.enable_live_queue()
    r._run_batch()
    # 首条不等待（last_ts=None），第二条基于完成时间节流
    assert len(pacer.delays) == 2
    assert pacer.delays[0] is None and pacer.delays[1] is not None


def test_appended_jobs_respect_pacing(tmp_path):
    r, pacer = _sequencer(tmp_path, ["a"])
    r._idle_exit_seconds = 0
    r.enable_live_queue()
    original = r._process_one_video

    def fake(index, vid, total):
        if vid == "a" and not r._live:
            r.enqueue(["b"])
        return original(index, vid, total)

    r._process_one_video = fake
    r._run_batch()
    assert len(pacer.delays) == 2
    assert pacer.delays[0] is None and pacer.delays[1] is not None


def test_no_pacing_wait_after_final_job(tmp_path):
    r, pacer = _sequencer(tmp_path, ["a"])
    r._run_batch()
    assert pacer.delays == [None]


def test_pacer_delay_since_sleeps_remaining_interval():
    pacer = AdaptivePacer(0.05, 0.05)
    waited = pacer.delay_since(time.monotonic())
    assert 0.03 <= waited <= 0.2
    assert pacer.delay_since(None) == 0.0
    # 上次完成早在采样间隔之前：无需等待
    assert pacer.delay_since(time.monotonic() - 100) == 0.0


def test_wrapped_429_reads_header_before_message():
    from urllib.error import HTTPError
    cause = HTTPError("https://example.com", 429, "opaque", {"Retry-After": "91"}, None)
    error = yt_dlp.utils.DownloadError("Retry-After: 7", exc_info=(type(cause), cause, None))
    assert classify_error(error).code == "RATE_LIMIT"
    assert retry_after_from_error(error) == 91


def test_overlapping_rate_limits_do_not_shorten_cooldown_or_accept_stale_success():
    now = [100.0]
    gate = PlatformGate(clock=lambda: now[0], recover_streak=2)
    old = gate.acquire("youtube")
    gate.hit("youtube", 120)
    now[0] += 1
    gate.hit("youtube", 5)
    assert gate.cooldown_remaining("youtube") == 119
    now[0] = 220
    gate.on_success("youtube", old)
    gate.release("youtube")
    gate.on_success("youtube")
    assert gate.worker_ceiling("youtube", 4) == 1
    gate.on_success("youtube")
    assert gate.worker_ceiling("youtube", 4) == 2


def test_actual_parallel_queue_defers_cooling_platform_and_drains(tmp_path):
    now = [1.0]
    r = make_runner(tmp_path)
    r._rate_gate = PlatformGate(clock=lambda: now[0])
    r._rate_gate.hit("youtube", 30)
    r._platform_for_source = lambda v: "youtube" if v.startswith("y") else "bilibili"
    r._brutal_max_workers = lambda: 2
    calls = []

    def job(index, vid, total):
        calls.append(vid)
        now[0] = 32
        return r._result_row(vid, "success", "SUCCESS", "", False, "")

    r._process_one_video_brutal = job
    rows = []
    assert r._run_brutal_parallel(list(enumerate(["y1", "y2", "b1"])), 3, rows) == (3, 0, 0, rows)
    assert len(rows) == 3
    assert calls == ["b1", "y1", "y2"]


def test_permanent_failure_ends_outer_retries(tmp_path):
    dl = FakeDownloader(["HTTP Error 429", "Video unavailable"])
    row = make_runner(tmp_path, dl)._process_one_video_brutal(0, "a", 1)
    assert row["error_category"] == "VIDEO_UNAVAILABLE"
    assert len(dl.calls) == 2


def test_cli_cooldown_preserves_retry_after_and_cookie(tmp_path, monkeypatch):
    now = [0.0]
    gate = PlatformGate(clock=lambda: now[0])
    monkeypatch.setattr(time, "sleep", lambda s: now.__setitem__(0, now[0] + s + 1e-10))
    starts = []

    class Direct:
        def download(self, **opts):
            starts.append((now[0], opts["use_cookies"]))
            if len(starts) == 1:
                raise Exception("HTTP Error 429 Retry-After: 17")
            return tmp_path / "ok.mp4"

    result = batch_runner.download_direct_item(Direct(), "a", tmp_path, 0, gate=gate)
    assert result["status"] == "success"
    assert starts[1][0] == pytest.approx(17)
    assert [entry[1] for entry in starts] == [True, True]


def test_profile_retry_budget_and_start_spacing(tmp_path, monkeypatch):
    from pacing import PROFILES
    now = [0.0]
    monkeypatch.setattr(time, "sleep", lambda s: now.__setitem__(0, now[0] + s + 1e-10))
    dl = FakeDownloader(["HTTP Error 429 Retry-After: 1"] * 5)
    r = make_runner(tmp_path, dl)
    gate = PlatformGate(profile=PROFILES["balanced"], clock=lambda: now[0])
    r.configure_profile("balanced", gate)
    row = r._process_one_video_brutal(0, "a", 1)
    assert row["error_category"] == "RATE_LIMIT"
    assert len(dl.calls) == 2
    assert 2 <= now[0] <= 4.01


def test_low_user_limit_disables_throttle_detector():
    from downloader import YoutubeDownloader
    dl = YoutubeDownloader(cookies_from_browser="", ydl_opt_overrides={"ratelimit": 65536})
    opts = dl._make_opts(use_cookies=False)
    assert opts["ratelimit"] == 65536
    assert "throttledratelimit" not in opts


@pytest.mark.parametrize("height,status", [(720, "success"), (1080, "success"), (2160, "skipped")])
def test_single_extraction_and_quality(tmp_path, monkeypatch, height, status):
    import downloader
    from downloader import YoutubeDownloader
    dl = YoutubeDownloader(cookies_from_browser="")
    r = BatchRunner(dl, [], "auto", tmp_path, min_height=height)
    calls = []
    probes = []

    def extract(ydl, url, download=True):
        calls.append(download)
        selected = list(ydl.format_selector({
            "formats": [dict(format_id="18", url=url, ext="mp4", width=1280, height=720,
                             vcodec="avc1", acodec="mp4a")],
            "has_merged_format": True, "incomplete_formats": False,
        }))
        assert selected[0]["format_id"] == "18"
        (tmp_path / "dQw4w9WgXcQ.mp4").write_bytes(b"x" * 2048)
        return {"id": "dQw4w9WgXcQ", "title": "sample", "ext": "mp4", "duration": 10}

    def probe(args, **kwargs):
        probes.append(args)
        return True, ('{"streams":[{"codec_type":"video","width":1280,"height":720},'
                      '{"codec_type":"audio","codec_name":"aac"}],"format":{"duration":"10"}}')

    monkeypatch.setattr(yt_dlp.YoutubeDL, "extract_info", extract)
    monkeypatch.setattr(downloader, "_run_probe", probe)
    result = r._try_download("dQw4w9WgXcQ", 0, 1)
    assert result[0] == status, result
    assert calls == [True]
    assert len(probes) == int(status == "success")
    if status == "success":
        assert result[-1] == "sample"


def test_media_probe_consolidated_checks(tmp_path):
    import json
    import media_probe
    path = tmp_path / "clip.mp4"
    path.write_bytes(b"x" * 2048)
    data = {"streams": [{"codec_type": "video", "width": 720, "height": 1280}],
            "format": {"duration": "100"}}

    def verify():
        media_probe.verify_download(path, 100, audio_only=False, require_audio=True,
                                    min_height=0, expected_height=720,
                                    probe=lambda args: (True, json.dumps(data)))

    with pytest.raises(yt_dlp.utils.DownloadError, match="音轨"):
        verify()
    data["streams"].append({"codec_type": "audio", "codec_name": "aac"})
    verify()
    data["format"]["duration"] = "106"
    with pytest.raises(yt_dlp.utils.DownloadError, match="时长异常"):
        verify()
    data["format"]["duration"] = "100"
    data["streams"][0]["width"] = 360
    with pytest.raises(yt_dlp.utils.DownloadError, match="目标档位"):
        verify()


def test_browser_429_does_not_fall_back_to_anonymous(monkeypatch):
    import downloader
    from contextlib import contextmanager
    dl = downloader.YoutubeDownloader(cookies_from_browser="chrome")
    calls = []

    @contextmanager
    def fake_open(opts, platform):
        calls.append("cookiesfrombrowser" in opts)
        raise yt_dlp.utils.DownloadError("HTTP Error 429 Retry-After: 33")
        yield

    monkeypatch.setattr(downloader, "_open_ydl", fake_open)
    with pytest.raises(yt_dlp.utils.DownloadError) as error:
        dl.get_info("dQw4w9WgXcQ", use_cookies=True)
    assert calls == [True]
    assert retry_after_from_error(error.value) == 33
