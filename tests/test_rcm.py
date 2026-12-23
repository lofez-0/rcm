"""로컬 임시 폴더 두 개로 비교·맞추기를 검증한다 (실제 드라이브는 건드리지 않음)."""

import os
import time
from datetime import timedelta
from pathlib import Path

import pytest
from rich.progress import Progress
from typer.testing import CliRunner

from rcm import rclone, ui
from rcm.cli import app
from rcm.config import DEFAULT_IGNORE, Config
from rcm.diff import DIFFER, EMPTY_A, EMPTY_B, ONLY_A, ONLY_B, SAME, Filters, parse_age, parse_size, scan
from rcm.errors import explain
from rcm.paths import Location, Target, parse_location
from rcm.sync import execute, plan_union


def make(root: Path, files: dict[str, bytes], dirs=()) -> None:
    for rel, data in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    for d in dirs:
        (root / d).mkdir(parents=True, exist_ok=True)


def target(a: Path, b: Path) -> Target:
    return Target(Location(str(a), False), Location(str(b), False), "A", "B", key="test")


def ignore() -> Filters:
    return Filters(exclude=list(DEFAULT_IGNORE))


@pytest.fixture
def trees(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    make(a, {"same.txt": b"x", "only_a/1.MP4": b"aa", "diff.txt": b"123", "한글/파일.txt": b"k",
             "Thumbs.db": b"t"}, dirs=["empty_a/sub"])
    make(b, {"same.txt": b"x", "only_b.jpg": b"bb", "diff.txt": b"12", "한글/파일.txt": b"k"}, dirs=["empty_b"])
    return a, b


def test_diff_categories(trees):
    r = scan(target(*trees), "size", ignore())
    assert {e.path: e.cat for e in r.entries} == {
        "same.txt": SAME, "only_a/1.MP4": ONLY_A, "diff.txt": DIFFER, "한글/파일.txt": SAME,
        "only_b.jpg": ONLY_B, "empty_a/sub": EMPTY_A, "empty_b": EMPTY_B,
    }
    assert r.diff_count == 5


def test_hash_mode_catches_same_size_change(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    make(a, {"f.txt": b"abc"})
    make(b, {"f.txt": b"abd"})
    assert scan(target(a, b), "size", ignore()).entries[0].cat == SAME
    entry = scan(target(a, b), "hash", ignore()).entries[0]
    assert entry.cat == DIFFER and "해시" in entry.reason


def test_drive_hash_progress_shows_file_count(tmp_path, monkeypatch):
    """드라이브 해시는 목록만 읽으므로 '1 B'가 아니라 파일 수를 보여준다."""
    a = tmp_path / "a"
    make(a, {"f.txt": b"abc", "g.txt": b"def"})
    real = rclone.lsjson

    def fake(path, *, is_remote, **kwargs):
        return real(str(a), is_remote=False, **kwargs)  # 드라이브 대신 같은 폴더를 읽는다

    monkeypatch.setattr(rclone, "lsjson", fake)
    calls = []
    monkeypatch.setitem(ui.hooks, "progress", lambda *args: calls.append(args))
    t = Target(Location(str(a), False), Location("gdrive:a", True), "로컬", "드라이브", key="test")
    assert scan(t, "hash", ignore()).in_sync
    assert [c for c in calls if c[0].startswith("드라이브")][-1][-1] == "파일 2개"
    assert [c for c in calls if c[0].startswith("로컬")][-1][1:] == (6, 6, None)


def test_amount_column_prefers_note():
    with Progress(ui.AmountColumn(), disable=True) as p:
        p.add_task("용량", total=2048, completed=1024)
        p.add_task("드라이브", total=1, completed=1, note="파일 849개")
        sizes, note = (ui.AmountColumn().render(task).plain for task in p.tasks)
    assert sizes == "1.0/2.0 KiB" and note == "파일 849개"


def test_modtime_mode(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    make(a, {"f.txt": b"abc"})
    make(b, {"f.txt": b"abc"})
    old = time.time() - 3600
    os.utime(b / "f.txt", (old, old))
    assert scan(target(a, b), "size", ignore()).entries[0].cat == SAME
    assert scan(target(a, b), "modtime", ignore()).entries[0].cat == DIFFER


def test_include_is_case_insensitive_and_drops_empty_dirs(trees):
    r = scan(target(*trees), "size", Filters(exclude=list(DEFAULT_IGNORE), include=["*.mp4"]))
    assert [(e.path, e.cat) for e in r.entries] == [("only_a/1.MP4", ONLY_A)]


def test_missing_side_is_treated_as_empty(tmp_path):
    a = tmp_path / "a"
    make(a, {"x.txt": b"1"})
    r = scan(target(a, tmp_path / "nope"), "size", ignore())
    assert [e.cat for e in r.entries] == [ONLY_A]
    assert r.warnings


def test_union_sync_copies_without_overwriting(trees):
    a, b = trees
    t = target(a, b)
    out = execute(plan_union(scan(t, "size", ignore())), t)
    assert not out.errors
    assert (out.copied_to_b, out.copied_to_a, out.dirs_made) == (1, 1, 2)
    assert (b / "only_a/1.MP4").read_bytes() == b"aa"
    assert (a / "only_b.jpg").read_bytes() == b"bb"
    assert (b / "empty_a/sub").is_dir() and (a / "empty_b").is_dir()
    # 내용이 다른 파일은 양쪽 모두 그대로여야 한다.
    assert (a / "diff.txt").read_bytes() == b"123" and (b / "diff.txt").read_bytes() == b"12"
    assert not (b / "Thumbs.db").exists()
    after = scan(t, "size", ignore())
    assert [e.cat for e in after.entries if e.cat != SAME] == [DIFFER]


def test_cli_pair_diff_sync(trees, tmp_path):
    a, b = trees
    runner = CliRunner()
    assert runner.invoke(app, ["pair", "add", "t1", str(a), str(b)]).exit_code == 0
    result = runner.invoke(app, ["diff", "t1", "--export", str(tmp_path / "r.csv")])
    assert result.exit_code == 0, result.output
    assert (tmp_path / "r.csv").read_bytes().startswith(b"\xef\xbb\xbf")
    result = runner.invoke(app, ["sync", "t1", "--dry-run"])
    assert result.exit_code == 0 and not (b / "only_a/1.MP4").exists()
    result = runner.invoke(app, ["sync", "t1", "--yes"])
    assert result.exit_code == 0, result.output
    assert (b / "only_a/1.MP4").exists()
    result = runner.invoke(app, ["history"])
    assert result.exit_code == 0 and "t1" in result.output


def test_parse_location(monkeypatch):
    monkeypatch.setattr(rclone, "remotes", lambda: {"gdrive": "drive"})
    cfg = Config(mounts={"G:": "gdrive:"}, mounts_detected=True)
    assert parse_location("G:\\Public\\Archive\\2026\\", cfg) == Location("gdrive:Public/Archive/2026", True)
    assert parse_location('"G:\\"', cfg) == Location("gdrive:", True)
    assert parse_location("gdrive:/Public\\x/", cfg) == Location("gdrive:Public/x", True)
    assert parse_location("D:", cfg) == Location("D:\\", False)
    assert parse_location("D:\\Archive\\2026\\", cfg) == Location("D:\\Archive\\2026", False)


def test_parsers_and_explain():
    assert parse_size("100M") == 100 * 1024**2
    assert parse_size("1.5G") == int(1.5 * 1024**3)
    assert parse_age("7d") == timedelta(days=7)
    assert "DNS" in explain("dial tcp: lookup oauth2.googleapis.com: no such host")
