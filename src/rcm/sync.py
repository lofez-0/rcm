"""맞추기(union): 한쪽에만 있는 파일을 반대쪽으로 복사한다. 삭제·덮어쓰기는 하지 않는다."""

from __future__ import annotations

import shutil
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path

from rich.markup import escape
from rich.progress import (BarColumn, DownloadColumn, Progress, TextColumn, TimeRemainingColumn,
                           TransferSpeedColumn)
from rich.table import Table
from rich.text import Text

from . import names, rclone, ui
from .config import home
from .diff import DIFFER, DOC, EMPTY_A, EMPTY_B, ONLY_A, ONLY_B, DiffResult, Entry
from .paths import Location, Target

DRIVE_DAILY_UPLOAD = 750 * 1024**3
SPACE_MARGIN = 1024**3


@dataclass
class SyncPlan:
    to_b: list[Entry]
    to_a: list[Entry]
    mkdir_b: list[Entry]
    mkdir_a: list[Entry]
    conflicts: list[Entry]
    docs: list[Entry]
    renames: list[names.Rename] = field(default_factory=list)
    skipped_names: list[tuple[str, str]] = field(default_factory=list)

    @property
    def bytes_to_b(self) -> int:
        return sum(e.bytes for e in self.to_b)

    @property
    def bytes_to_a(self) -> int:
        return sum(e.bytes for e in self.to_a)

    @property
    def empty(self) -> bool:
        return not (self.to_b or self.to_a or self.mkdir_b or self.mkdir_a or self.renames)


def plan_union(r: DiffResult, *, fix_names: bool = True) -> SyncPlan:
    renames, skipped = [], []
    if fix_names:
        # 복사할 파일은 이름을 고친 뒤의 경로로 계산한다.
        entries, renames, skipped = names.plan_renames(r)
        r = replace(r, entries=entries)
    return SyncPlan(
        to_b=r.of(ONLY_A), to_a=r.of(ONLY_B), mkdir_b=r.of(EMPTY_A), mkdir_a=r.of(EMPTY_B),
        conflicts=r.of(DIFFER), docs=r.of(DOC), renames=renames, skipped_names=skipped,
    )


def print_plan(plan: SyncPlan, t: Target) -> None:
    la, lb = t.label_a, t.label_b
    table = Table(title="할 일", title_justify="left", show_edge=False, pad_edge=False)
    table.add_column("작업")
    table.add_column("개수", justify="right")
    table.add_column("용량", justify="right")
    if plan.renames:
        table.add_row(Text("사본 이름 고치기", style="yellow"), f"{len(plan.renames):,}", "-")
    if plan.to_b:
        table.add_row(Text(f"{la} → {lb} 복사", style="cyan"), f"{len(plan.to_b):,}", ui.human(plan.bytes_to_b))
    if plan.to_a:
        table.add_row(Text(f"{lb} → {la} 복사", style="magenta"), f"{len(plan.to_a):,}", ui.human(plan.bytes_to_a))
    if plan.mkdir_b:
        table.add_row(f"{lb}에 빈 폴더 만들기", f"{len(plan.mkdir_b):,}", "-")
    if plan.mkdir_a:
        table.add_row(f"{la}에 빈 폴더 만들기", f"{len(plan.mkdir_a):,}", "-")
    if plan.conflicts:
        table.add_row(Text("건너뜀: 내용 다름", style="red"), f"{len(plan.conflicts):,}", "-")
    if plan.docs:
        table.add_row(Text("건너뜀: Google 문서", style="dim"), f"{len(plan.docs):,}", "-")
    ui.console.print(table)
    if plan.renames:
        ui.info("확장자가 끝에 오도록 이름만 바꿉니다 (내용은 그대로):")
        for rn in plan.renames[:10]:
            ui.console.print(Text(f"    {rn.old} → {rn.new.rsplit('/', 1)[-1]}"))
        if len(plan.renames) > 10:
            ui.info(f"    ... 외 {len(plan.renames) - 10}개")
    for path, reason in plan.skipped_names:
        ui.warn(escape(f"이름을 고치지 않음: {path} ({reason})"))
    if plan.conflicts:
        ui.warn("내용이 다른 파일은 어느 쪽이 맞는지 알 수 없어 건드리지 않습니다 (2단계에서 처리 예정):")
        for e in plan.conflicts[:10]:
            ui.err.print(Text(f"    {e.path}  ({la} {ui.human(e.size_a)} / {lb} {ui.human(e.size_b)})"))
        if len(plan.conflicts) > 10:
            ui.err.print(f"    ... 외 {len(plan.conflicts) - 10}개")
    ui.info("[dim]이미 있는 파일은 덮어쓰지 않고, 아무것도 지우지 않습니다.[/]")


def _free_space(loc: Location) -> int | None:
    if loc.is_remote:
        try:
            return rclone.about(loc.path).get("free")
        except rclone.RcloneError:
            return None
    path = Path(loc.path)
    while not path.exists() and path != path.parent:
        path = path.parent
    return shutil.disk_usage(path).free


def preflight(plan: SyncPlan, t: Target) -> tuple[list[str], list[str]]:
    """남은 공간과 업로드 한도를 미리 확인한다. (오류, 경고)"""
    errors: list[str] = []
    warnings: list[str] = []
    for loc, label, need in ((t.b, t.label_b, plan.bytes_to_b), (t.a, t.label_a, plan.bytes_to_a)):
        if need <= 0:
            continue
        free = _free_space(loc)
        if free is None:
            warnings.append(f"{label}의 남은 공간을 확인하지 못했습니다.")
        elif need + SPACE_MARGIN > free:
            errors.append(f"{label} 공간이 부족합니다: 필요 {ui.human(need)}, 남은 공간 {ui.human(free)}")
        if loc.is_remote and rclone.remotes().get(rclone.remote_name(loc.path)) == "drive" \
                and need > DRIVE_DAILY_UPLOAD:
            warnings.append("Google Drive 하루 업로드 한도(750 GB)를 넘습니다. 한도에 걸리면 내일 다시 실행하세요.")
    return errors, warnings


@dataclass
class Outcome:
    renamed: list[names.Rename] = field(default_factory=list)
    copied_to_b: int = 0
    bytes_to_b: int = 0
    copied_to_a: int = 0
    bytes_to_a: int = 0
    dirs_made: int = 0
    errors: list[tuple[str, str]] = field(default_factory=list)
    logs: list[str] = field(default_factory=list)


def execute(plan: SyncPlan, t: Target) -> Outcome:
    out = Outcome()
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    log_dir = home() / "logs"
    log_dir.mkdir(exist_ok=True)

    if plan.renames:
        with ui.status("이름을 고치는 중..."):
            failed = names.apply_renames(plan.renames, t)
        out.errors += [(rn.old, reason) for rn, reason in failed]
        bad = {rn.new for rn, _ in failed}
        out.renamed = [rn for rn in plan.renames if rn.new not in bad]
        # 이름을 못 바꾼 파일은 새 이름으로 찾을 수 없으므로 복사하지 않는다.
        plan = replace(plan, to_b=[e for e in plan.to_b if e.path not in bad],
                       to_a=[e for e in plan.to_a if e.path not in bad])

    jobs = []
    if plan.to_b:
        jobs.append(("b", t.a, t.b, [e.path_a for e in plan.to_b], plan.bytes_to_b, f"{t.label_a} → {t.label_b}"))
    if plan.to_a:
        jobs.append(("a", t.b, t.a, [e.path_b for e in plan.to_a], plan.bytes_to_a, f"{t.label_b} → {t.label_a}"))

    columns = (TextColumn("{task.description}"), BarColumn(), DownloadColumn(binary_units=True),
               TransferSpeedColumn(), TimeRemainingColumn())
    with Progress(*columns, console=ui.err, disable=ui.state["quiet"] or ui.state["tui"]) as progress:

        def run_job(job):
            side, src, dst, files, total, desc = job
            task = progress.add_task(desc, total=total)
            log_path = log_dir / f"{stamp}_{t.key}_to-{side}.log"
            ui.progress(desc, 0, total)

            def on_stats(s: dict) -> None:
                done, whole = s.get("bytes", 0), max(total, s.get("totalBytes") or 0)
                progress.update(task, completed=done, total=whole)
                ui.progress(desc, done, whole)

            code, errors, stats = rclone.copy_files(src.path, dst.path, files, log_path=log_path, on_stats=on_stats)
            progress.update(task, completed=stats.get("bytes", 0))
            return side, code, errors, stats, str(log_path)

        with ThreadPoolExecutor(max(len(jobs), 1)) as pool:
            results = list(pool.map(run_job, jobs))

    for side, code, errors, stats, log in results:
        if side == "b":
            out.copied_to_b, out.bytes_to_b = stats.get("transfers", 0), stats.get("bytes", 0)
        else:
            out.copied_to_a, out.bytes_to_a = stats.get("transfers", 0), stats.get("bytes", 0)
        out.errors += errors
        if code != 0 and not errors:
            out.errors.append(("", f"rclone 종료 코드 {code}"))
        out.logs.append(log)

    for entries, loc, attr in ((plan.mkdir_b, t.b, "path_a"), (plan.mkdir_a, t.a, "path_b")):
        for e in entries:
            try:
                rclone.mkdir(loc.join(getattr(e, attr)).path)
                out.dirs_made += 1
            except rclone.RcloneError as err:
                out.errors.append((e.path, str(err)))
    return out


def print_outcome(out: Outcome, t: Target) -> None:
    if out.renamed:
        ui.ok(f"사본 이름 {len(out.renamed):,}개 고침")
    if out.copied_to_b:
        ui.ok(f"{t.label_a} → {t.label_b}: {out.copied_to_b:,}개, {ui.human(out.bytes_to_b)} 복사")
    if out.copied_to_a:
        ui.ok(f"{t.label_b} → {t.label_a}: {out.copied_to_a:,}개, {ui.human(out.bytes_to_a)} 복사")
    if out.dirs_made:
        ui.ok(f"빈 폴더 {out.dirs_made:,}개 만듦")
    if out.errors:
        ui.fail(f"오류 {len(out.errors)}건:")
        for obj, msg in out.errors[:10]:
            ui.err.print(Text(f"    {obj}: {msg}" if obj else f"    {msg}"))
        if len(out.errors) > 10:
            ui.err.print(f"    ... 외 {len(out.errors) - 10}건")
    for log in out.logs:
        ui.info(f"[dim]로그: {escape(log)}[/]")
