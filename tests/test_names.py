"""'영상.mp4의 사본' 이름 고치기를 검증한다 (로컬 임시 폴더만 사용)."""

import json
import os
from pathlib import Path

import pytest
from typer.testing import CliRunner

from rcm import names, rclone
from rcm.cli import app
from rcm.diff import DIFFER, SAME, Filters, scan
from rcm.names import fixed_path
from rcm.paths import Location, Target
from rcm.sync import execute, plan_union

BAD, GOOD = "영상.mp4의 사본", "영상의 사본.mp4"


@pytest.fixture
def pair(tmp_path):
    """로컬 폴더와, rclone을 거쳐 드라이브처럼 다루는 폴더."""
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    target = Target(Location(str(a), False), Location(f":local:{b.as_posix()}", True), "로컬", "드라이브", key="test")
    return a, b, target


def tree(root: Path) -> dict[str, bytes]:
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def run(t: Target):
    return execute(plan_union(scan(t, "size", Filters())), t)


@pytest.mark.parametrize(("before", "after"), [
    ("영상.mp4의 사본", "영상의 사본.mp4"),
    ("폴더.v1/2025-05-09-(25).MP4의 사본", "폴더.v1/2025-05-09-(25)의 사본.MP4"),
    ("문서.hwpx의 사본의 사본", "문서의 사본의 사본.hwpx"),
    ("압축.7z의 사본 (1)", "압축의 사본 (1).7z"),
    ("백업.tar.gz의 사본", "백업의 사본.tar.gz"),
    ("영상의 사본.mp4", None),
    ("보고서의 사본", None),
    ("버전 1.5의 사본", None),
    ("영상.mp4", None),
])
def test_fixed_path(before, after):
    assert fixed_path(before) == after


def test_renames_both_sides_without_changing_data(pair):
    a, b, t = pair
    data = os.urandom(200_000)
    for root in (a, b):
        (root / "sub").mkdir()
        (root / "sub" / BAD).write_bytes(data)
    stamp = (a / "sub" / BAD).stat().st_mtime_ns
    before = scan(t, "size", Filters())
    out = execute(plan_union(before), t)
    assert not out.errors and len(out.renamed) == 1 and out.copied_to_a == out.copied_to_b == 0
    assert tree(a) == tree(b) == {f"sub/{GOOD}": data}
    assert (a / "sub" / GOOD).stat().st_mtime_ns == stamp
    assert names.unverified(out.renamed, before, scan(t, "size", Filters())) == []


def test_renames_then_copies_file_missing_on_other_side(pair):
    a, b, t = pair
    (b / BAD).write_bytes(b"drive")
    out = run(t)
    assert not out.errors and out.copied_to_a == 1
    assert tree(a) == tree(b) == {GOOD: b"drive"}


def test_other_side_already_has_fixed_name(pair):
    a, b, t = pair
    (a / GOOD).write_bytes(b"same")
    (b / BAD).write_bytes(b"same")
    plan = plan_union(scan(t, "size", Filters()))
    assert len(plan.renames) == 1 and not plan.to_a and not plan.to_b
    assert not execute(plan, t).errors
    assert tree(a) == tree(b) == {GOOD: b"same"}


def test_different_content_is_not_overwritten(pair):
    a, b, t = pair
    (a / GOOD).write_bytes(b"local version")
    (b / BAD).write_bytes(b"drive")
    plan = plan_union(scan(t, "size", Filters()))
    assert [e.cat for e in plan.conflicts] == [DIFFER]
    execute(plan, t)
    assert tree(a) == {GOOD: b"local version"} and tree(b) == {GOOD: b"drive"}


def test_existing_name_is_never_overwritten(pair):
    a, b, t = pair
    for root in (a, b):
        (root / BAD).write_bytes(b"bad")
        (root / GOOD.replace("mp4", "MP4")).write_bytes(b"keep")  # 대소문자만 다른 이름
    plan = plan_union(scan(t, "size", Filters()))
    assert not plan.renames and len(plan.skipped_names) == 1
    execute(plan, t)
    assert sorted(tree(a).values()) == sorted(tree(b).values()) == [b"bad", b"keep"]


def test_name_hidden_by_filter_still_blocks_rename(pair):
    a, b, t = pair
    for root in (a, b):
        (root / BAD).write_bytes(b"x" * 100)
        (root / GOOD).write_bytes(b"small")
    plan = plan_union(scan(t, "size", Filters(min_size=50)))
    assert not plan.renames and plan.skipped_names


def test_failure_on_one_side_is_rolled_back(pair, monkeypatch):
    a, b, t = pair
    for root in (a, b):
        (root / BAD).write_bytes(b"data")

    def fail(src, dst):
        raise rclone.RcloneError([], "ERROR : 연결 끊김")

    monkeypatch.setattr(rclone, "moveto", fail)
    out = run(t)
    assert len(out.errors) == 1 and not out.renamed
    assert tree(a) == tree(b) == {BAD: b"data"}


def test_cli_preview_keep_names_and_sync(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    for root in (a, b):
        root.mkdir()
        (root / BAD).write_bytes(b"data")
    runner = CliRunner()
    result = runner.invoke(app, ["diff", str(a), str(b), "--json"])
    data = json.loads(result.stdout)
    assert data["in_sync"] and data["fixable_names"] == [{"path": BAD, "new_path": GOOD}]
    for option in ("--dry-run", "--keep-names"):
        assert runner.invoke(app, ["sync", str(a), str(b), "--yes", option]).exit_code == 0
        assert tree(a) == tree(b) == {BAD: b"data"}
    result = runner.invoke(app, ["sync", str(a), str(b), "--yes"])
    assert result.exit_code == 0, result.output
    assert tree(a) == tree(b) == {GOOD: b"data"}
    assert "이름 고침 1개" in runner.invoke(app, ["history"]).output
    after = json.loads(runner.invoke(app, ["diff", str(a), str(b), "--json"]).stdout)
    assert after["summary"][SAME]["count"] == 1 and after["fixable_names"] == []
