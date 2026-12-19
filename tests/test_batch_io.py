import csv
import pytest
import threading
from pathlib import Path

from batch_io import (
    OVERVIEW_NAME,
    OverviewStore,
    discover_inputs,
    media_id_from_stem,
    output_dir_for,
    parse_pasted_text,
)
from downloader import YoutubeDownloader


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def test_discover_inputs_recurses_and_skips_result_files(tmp_path: Path) -> None:
    _write(tmp_path / "a" / "b" / "list.csv", "url\nhttps://youtu.be/dQw4w9WgXcQ\n")
    _write(tmp_path / "top.txt", "RajrwxvF4Yw\n")
    _write(tmp_path / ".hidden" / "x.csv", "url\nhttps://youtu.be/9xK8sxOIpOQ\n")
    _write(tmp_path / OVERVIEW_NAME, "来源文件,video_id\nx,dQw4w9WgXcQ\n")
    _write(tmp_path / "batch_results_20260101.csv", "video_id\ndQw4w9WgXcQ\n")
    _write(tmp_path / "cookies.txt", "# Netscape HTTP Cookie File\n")
    _write(tmp_path / "notes.md", "https://youtu.be/dQw4w9WgXcQ\n")

    inputs, errors = discover_inputs(tmp_path)

    assert [inp.rel for inp in inputs] == ["a/b/list", "top"]
    assert errors == []


def test_discover_inputs_single_file_uses_stem(tmp_path: Path) -> None:
    path = _write(tmp_path / "x.csv", "url\nhttps://youtu.be/dQw4w9WgXcQ\n")

    inputs, _ = discover_inputs(path)

    assert [inp.rel for inp in inputs] == ["x"]


def test_discover_inputs_reports_missing_and_empty(tmp_path: Path) -> None:
    _, errors = discover_inputs(tmp_path / "nope")
    assert errors and "不存在" in errors[0]

    empty = tmp_path / "empty"
    empty.mkdir()
    _, errors = discover_inputs(empty)
    assert errors


def test_load_csv_rows_keeps_original_row_numbers(tmp_path: Path) -> None:
    path = _write(
        tmp_path / "x.csv",
        "url\nhttps://youtu.be/dQw4w9WgXcQ\nnot a link\nhttps://youtu.be/RajrwxvF4Yw\n"
        "https://youtu.be/dQw4w9WgXcQ\n",
    )

    rows = YoutubeDownloader.load_csv_rows(path)

    assert [(r["media_id"], r["_row"]) for r in rows] == [
        ("dQw4w9WgXcQ", "1"), ("RajrwxvF4Yw", "3"),
    ]


def test_headerless_rows_keep_line_numbers(tmp_path: Path) -> None:
    path = _write(tmp_path / "ids.txt", "dQw4w9WgXcQ\n\nRajrwxvF4Yw\n")

    rows = YoutubeDownloader.load_csv_rows(path)

    assert [r["_row"] for r in rows][-1] in {"2", "3"}
    assert len(rows) == 2


def test_parse_pasted_text_mixed_separators() -> None:
    text = (
        "https://www.youtube.com/watch?v=dQw4w9WgXcQ, https://youtu.be/RajrwxvF4Yw\n"
        "9xK8sxOIpOQ；hello  https://youtu.be/dQw4w9WgXcQ、BV1xx411c7mD"
    )

    valid, invalid = parse_pasted_text(text)

    assert len(valid) == 4
    assert "hello" in invalid


def test_output_dir_and_stem_helpers(tmp_path: Path) -> None:
    assert output_dir_for(tmp_path, "舞蹈/擦边") == tmp_path / "舞蹈" / "擦边"
    assert output_dir_for(tmp_path, "a:b/c?d") == tmp_path / "a_b" / "c_d"
    assert media_id_from_stem("0003_AbZ9o3oWYjo") == "AbZ9o3oWYjo"
    assert media_id_from_stem("AbZ9o3oWYjo") == "AbZ9o3oWYjo"


def test_overview_upsert_dedups_and_sorts(tmp_path: Path) -> None:
    store = OverviewStore(tmp_path)
    video = tmp_path / "x" / "0002_bbb.mp4"
    video.parent.mkdir()
    video.write_bytes(b"x")
    store.upsert(source="x", row_no=2, media_id="bbb", status="failed", category="NETWORK", message="boom")
    store.upsert(source="x", row_no=1, media_id="aaa", status="skipped", message="低于 720p")
    store.upsert(source="x", row_no=2, media_id="bbb", status="success", output_file=video)

    with open(tmp_path / OVERVIEW_NAME, encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f))

    assert [r["video_id"] for r in rows] == ["aaa", "bbb"]
    assert rows[1]["状态"] == "成功"
    assert rows[1]["错误信息"] == ""
    assert rows[1]["输出文件"] == "x/0002_bbb.mp4"
    assert OverviewStore(tmp_path).completed_ids("x") == {"bbb"}

    video.unlink()
    assert OverviewStore(tmp_path).completed_ids("x") == set()


def test_completed_ids_ignores_success_without_output_file(tmp_path: Path) -> None:
    store = OverviewStore(tmp_path)
    store.upsert(source="x", row_no=1, media_id="aaa", status="success", output_file="")
    assert store.completed_ids("x") == set()


def test_overview_keeps_success_when_file_still_exists(tmp_path: Path) -> None:
    store = OverviewStore(tmp_path)
    video = tmp_path / "0001_aaa.mp4"
    video.write_bytes(b"x")
    store.upsert(source="paste", row_no=1, media_id="aaa", status="success", output_file=video)

    store.upsert(source="paste", row_no=1, media_id="aaa", status="skipped", message="低于 720p")
    assert store.status_of("paste", "aaa") == "success"
    assert store.completed_ids("paste") == {"aaa"}

    video.unlink()  # 文件没了，允许记录新的失败
    store.upsert(source="paste", row_no=1, media_id="aaa", status="failed", message="boom")
    assert store.status_of("paste", "aaa") == "failed"


def test_overview_merge_keeps_rows_from_another_store(tmp_path: Path) -> None:
    # 两个实例各自持有旧快照（模拟 GUI 与 CLI 同写一个输出根）
    first = OverviewStore(tmp_path)
    second = OverviewStore(tmp_path)

    first.upsert(source="a", row_no=1, media_id="aaa", status="failed", message="x")
    second.upsert(source="b", row_no=1, media_id="bbb", status="failed", message="y")

    rows = OverviewStore(tmp_path).rows()
    assert {r["video_id"] for r in rows} == {"aaa", "bbb"}
    assert not list(tmp_path.glob(".*.tmp"))


def test_overview_concurrent_upserts(tmp_path: Path) -> None:
    store = OverviewStore(tmp_path)

    def _job(n: int) -> None:
        store.upsert(source="s", row_no=n, media_id=f"id{n:03d}", status="failed", message="x")

    threads = [threading.Thread(target=_job, args=(n,)) for n in range(40)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(OverviewStore(tmp_path).rows()) == 40
    assert not list(tmp_path.glob(".*.tmp"))


def test_overview_external_success_survives_stale_failure(tmp_path):
    first = OverviewStore(tmp_path)
    stale = OverviewStore(tmp_path)
    video = tmp_path / "demo.mp4"
    video.write_bytes(b"video")
    first.upsert(source="a", row_no=1, media_id="a", status="success", output_file=video)
    stale.upsert(source="a", row_no=1, media_id="a", status="failed")
    assert OverviewStore(tmp_path).completed_ids("a") == {"a"}


def test_overview_write_failure_does_not_commit_cache(tmp_path, monkeypatch):
    import pytest
    store = OverviewStore(tmp_path)
    def fail():
        raise OSError("disk full")
    monkeypatch.setattr(store, "_flush", fail)
    with pytest.raises(OSError, match="disk full"):
        store.upsert(source="a", row_no=1, media_id="a", status="success")
    assert not store.status_of("a", "a")


def test_external_unreadable_overview_is_never_replaced(tmp_path):
    import pytest
    store = OverviewStore(tmp_path)
    store.path.write_bytes(b"\xffbroken")
    with pytest.raises(ValueError, match="无法完整读取下载总览"):
        store.upsert(source="a", row_no=1, media_id="a", status="success")
    assert store.path.read_bytes() == b"\xffbroken"


def test_existing_overview_with_invalid_utf8_is_not_overwritten(tmp_path: Path) -> None:
    path = tmp_path / OVERVIEW_NAME
    original = b"\xff\xfe\xffinvalid csv"
    path.write_bytes(original)
    with pytest.raises(ValueError, match="无法完整读取下载总览"):
        OverviewStore(tmp_path)
    assert path.read_bytes() == original


def test_overview_damaged_after_initial_load_blocks_writes(tmp_path: Path) -> None:
    store = OverviewStore(tmp_path)
    store.upsert(source="a", row_no=1, media_id="old", status="failed")
    path = tmp_path / OVERVIEW_NAME
    corrupt = b"not-an-overview\nrecord\n"
    path.write_bytes(corrupt)
    with pytest.raises(ValueError, match="表头缺失"):
        store.upsert(source="b", row_no=2, media_id="new", status="failed")
    assert path.read_bytes() == corrupt
    assert not list(tmp_path.glob(".*.tmp"))


def test_overview_rejects_truncated_or_extra_columns(tmp_path: Path) -> None:
    path = tmp_path / OVERVIEW_NAME
    for corrupt in (
        "来源文件,video_id\na\n",
        "来源文件,video_id\na,id,extra\n",
        '来源文件,video_id\n"a,id\n',
    ):
        path.write_text(corrupt, encoding="utf-8")
        with pytest.raises(ValueError):
            OverviewStore(tmp_path)
        assert path.read_text(encoding="utf-8") == corrupt


def test_overview_legacy_minimal_columns_remain_compatible(tmp_path: Path) -> None:
    path = tmp_path / OVERVIEW_NAME
    path.write_text("来源文件,video_id\na,old\n", encoding="utf-8")
    store = OverviewStore(tmp_path)
    assert len(store.rows()) == 1
    store.upsert(source="b", row_no=2, media_id="new", status="failed")
    assert {(row["来源文件"], row["video_id"]) for row in OverviewStore(tmp_path).rows()} == {
        ("a", "old"), ("b", "new"),
    }
