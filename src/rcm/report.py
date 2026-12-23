"""비교 결과 출력과 내보내기(CSV/JSON)."""

from __future__ import annotations

import csv
from collections import defaultdict
from datetime import datetime
from pathlib import Path

from rich.markup import escape
from rich.table import Table
from rich.text import Text

from . import names, ui
from .diff import DIFFER, DOC, EMPTY_A, EMPTY_B, MODE_LABEL, ONLY_A, ONLY_B, ORDER, SAME, DiffResult, Entry

STYLE = {
    ONLY_A: "cyan", ONLY_B: "magenta", DIFFER: "red",
    EMPTY_A: "cyan dim", EMPTY_B: "magenta dim", DOC: "dim", SAME: "green",
}


def print_header(r: DiffResult) -> None:
    t = r.target
    ui.console.print(Text.assemble(("대상  ", "bold"), t.title))
    ui.console.print(Text(f"  {t.label_a}: {t.a.path}", style="dim"))
    ui.console.print(Text(f"  {t.label_b}: {t.b.path}", style="dim"))
    for w in r.warnings:
        ui.warn(escape(w))


def print_summary(r: DiffResult) -> None:
    print_header(r)
    ui.console.print(Text(f"  비교 기준: {MODE_LABEL[r.mode]}", style="dim"))

    table = Table(show_edge=False, pad_edge=False)
    table.add_column("분류")
    table.add_column("파일 수", justify="right")
    table.add_column("용량", justify="right")
    for cat in ORDER:
        n = r.count(cat)
        if n == 0 and cat != SAME:
            continue
        size = "-" if cat in (EMPTY_A, EMPTY_B, DOC) else ui.human(r.bytes(cat))
        table.add_row(Text(r.cat_label(cat), style=STYLE[cat]), f"{n:,}", size)
    ui.console.print(table)

    fixable = len(names.plan_renames(r)[1])
    if fixable:
        ui.info(f"[yellow]확장자 뒤에 '의 사본'이 붙은 파일이 {fixable:,}개 있습니다.[/] 맞추기에서 이름을 고칩니다.")
    if r.in_sync:
        ui.ok("양쪽이 일치합니다.")
        return

    groups: dict[tuple[str, str], list[Entry]] = defaultdict(list)
    for e in r.entries:
        if e.cat not in (SAME, DOC):
            groups[(e.cat, e.group)].append(e)
    detail = Table(title="폴더별 차이", title_justify="left", show_edge=False, pad_edge=False)
    detail.add_column("분류")
    detail.add_column("폴더")
    detail.add_column("파일 수", justify="right")
    detail.add_column("용량", justify="right")
    for (cat, group), items in sorted(groups.items(), key=lambda kv: (ORDER.index(kv[0][0]), kv[0][1])):
        size = "-" if cat in (EMPTY_A, EMPTY_B) else ui.human(sum(e.bytes for e in items))
        detail.add_row(Text(r.cat_label(cat), style=STYLE[cat]), Text(group), f"{len(items):,}", size)
    ui.console.print()
    ui.console.print(detail)


def print_detail(r: DiffResult) -> None:
    la, lb = r.target.label_a, r.target.label_b
    table = Table(show_edge=False, pad_edge=False)
    table.add_column("분류")
    table.add_column("경로", overflow="fold")
    table.add_column(f"{la} 크기", justify="right")
    table.add_column(f"{lb} 크기", justify="right")
    table.add_column("비고")
    for e in sorted(r.entries, key=lambda e: (ORDER.index(e.cat), e.path)):
        if e.cat == SAME:
            continue
        table.add_row(
            Text(r.cat_label(e.cat), style=STYLE[e.cat]), Text(e.path + ("/" if e.is_dir else "")),
            ui.human(e.size_a), ui.human(e.size_b), e.reason,
        )
    ui.console.print()
    ui.console.print(table)


def _fmt_time(t: datetime | None) -> str:
    return t.astimezone().strftime("%Y-%m-%d %H:%M:%S") if t else ""


def export_csv(r: DiffResult, path: Path) -> None:
    la, lb = r.target.label_a, r.target.label_b
    # 엑셀에서 한글이 깨지지 않도록 BOM을 붙인다.
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["분류", "경로", f"{la} 크기(바이트)", f"{lb} 크기(바이트)",
                    f"{la} 수정 시각", f"{lb} 수정 시각", "비고"])
        for e in sorted(r.entries, key=lambda e: (ORDER.index(e.cat), e.path)):
            w.writerow([r.cat_label(e.cat), e.path + ("/" if e.is_dir else ""),
                        "" if e.size_a is None else e.size_a, "" if e.size_b is None else e.size_b,
                        _fmt_time(e.mtime_a), _fmt_time(e.mtime_b), e.reason])


def to_dict(r: DiffResult) -> dict:
    t = r.target
    return {
        "target": t.title,
        "a": {"label": t.label_a, "path": t.a.path},
        "b": {"label": t.label_b, "path": t.b.path},
        "mode": r.mode,
        "created": r.created.isoformat(timespec="seconds"),
        "in_sync": r.in_sync,
        "summary": {cat: {"label": r.cat_label(cat), "count": r.count(cat), "bytes": r.bytes(cat)} for cat in ORDER},
        "warnings": r.warnings,
        "fixable_names": [{"path": rn.old, "new_path": rn.new} for rn in names.plan_renames(r)[1]],
        "differences": [
            {"category": e.cat, "path": e.path, "is_dir": e.is_dir, "size_a": e.size_a, "size_b": e.size_b,
             "mtime_a": _fmt_time(e.mtime_a) or None, "mtime_b": _fmt_time(e.mtime_b) or None,
             "reason": e.reason or None}
            for e in sorted(r.entries, key=lambda e: (ORDER.index(e.cat), e.path)) if e.cat != SAME
        ],
    }
