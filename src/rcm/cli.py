"""명령어 정의. 대화형 모드(interactive.py)도 여기 있는 함수를 그대로 쓴다."""

from __future__ import annotations

import functools
import json
import re
import sys
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Annotated, Optional

import typer
from rich.markup import escape
from rich.table import Table
from rich.text import Text

from . import __version__, config, doctor as doctor_, history as history_, names, rclone, report, ui
from . import sync as sync_
from . import update as update_
from .config import COMPARE_MODES, DEFAULT_IGNORE, Config, Pair
from .diff import EMPTY_A, EMPTY_B, ONLY_A, ONLY_B, Filters, parse_age, parse_size, scan
from .lock import LockBusy, target_lock
from .paths import Target, TargetError, mount_drive_for, parse_location, resolve_target

# 파이프로 출력할 때도 한글이 깨지지 않게 (도움말은 콜백보다 먼저 출력되므로 여기서 설정)
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8")

app = typer.Typer(
    help="rclone 관리 도구. 로컬 폴더와 드라이브를 비교하고 맞춥니다. 인자 없이 실행하면 메뉴 화면이 열립니다.",
    rich_markup_mode="rich", context_settings={"help_option_names": ["-h", "--help"]},
)
pair_app = typer.Typer(help="페어(로컬 ↔ 드라이브 경로 쌍) 관리", no_args_is_help=True)
app.add_typer(pair_app, name="pair")

PAIR_NAME_RE = re.compile(r"^[\w.\-]+$")

TargetsArg = Annotated[list[str], typer.Argument(help="페어 이름(예: archive2026, archive2026/하위폴더) 또는 경로 두 개")]
IncludeOpt = Annotated[Optional[list[str]], typer.Option("--include", "-i", help="이 패턴의 파일만 (예: *.mp4, 대소문자 무시)")]
ExcludeOpt = Annotated[Optional[list[str]], typer.Option("--exclude", "-x", help="이 패턴은 제외")]
MinSizeOpt = Annotated[Optional[str], typer.Option("--min-size", help="이 크기 이상만 (예: 100M)")]
NewerOpt = Annotated[Optional[str], typer.Option("--newer-than", help="이 기간 안에 바뀐 것만 (예: 7d, 12h)")]

HANDLED = (TargetError, LockBusy, rclone.RcloneMissing, rclone.RcloneError, ValueError, KeyboardInterrupt)


def print_error(e: BaseException) -> None:
    if isinstance(e, KeyboardInterrupt):
        ui.fail("중단했습니다.")
        return
    ui.fail(escape(str(e)))
    if isinstance(e, rclone.RcloneError) and e.hint:
        ui.err.print(f"  → {escape(e.hint)}")


def handle_errors(func):
    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        try:
            return func(*args, **kwargs)
        except HANDLED as e:
            print_error(e)
        raise typer.Exit(1)

    return wrapper


def _version(value: bool) -> None:
    if value:
        ui.console.print(f"rcm {__version__}")
        raise typer.Exit()


@app.callback(invoke_without_command=True)
def main(
    ctx: typer.Context,
    verbose: Annotated[bool, typer.Option("--verbose", "-v", help="실행하는 rclone 명령도 보여줌")] = False,
    quiet: Annotated[bool, typer.Option("--quiet", "-q", help="결과 외 출력 줄이기")] = False,
    version: Annotated[bool, typer.Option("--version", callback=_version, is_eager=True, help="버전")] = False,
    classic: Annotated[bool, typer.Option("--classic", help="전체 화면 대신 예전 질문형 메뉴로 열기")] = False,
) -> None:
    ui.state.update(verbose=verbose, quiet=quiet)
    full_screen = ctx.invoked_subcommand is None and not classic and sys.stdout.isatty()
    notice = None if ctx.invoked_subcommand == "update" else _start_auto_update(ctx)
    if notice and not full_screen:
        print_update_notice(*notice)
    if full_screen:
        from .tui import run
        run(notice)
    elif ctx.invoked_subcommand is None:
        from .interactive import run
        run()


def _start_auto_update(ctx: typer.Context) -> tuple[bool, str] | None:
    """때가 됐으면 새 버전을 확인하고, 지난 업데이트 결과를 돌려준다. 실패해도 명령은 그대로 실행한다."""
    try:
        notice = update_.take_notice()
        auto = update_.begin_auto()
    except Exception as e:  # 업데이트 때문에 본래 명령이 막히면 안 된다.
        ui.debug(f"자동 업데이트 확인 실패: {e}")
        return None
    if auto:
        ctx.call_on_close(lambda: _finish_auto_update(auto))
    return notice


def print_update_notice(done: bool, message: str) -> None:
    """--json 출력과 섞이지 않게 stderr로 알린다."""
    if not done:
        ui.warn(escape(message))
    elif not ui.state["quiet"]:
        ui.err.print(f"[green]✔[/] {escape(message)}")


def _finish_auto_update(auto: update_.AutoUpdate) -> None:
    try:
        version = auto.finish()
    except Exception as e:
        ui.debug(f"자동 업데이트 시작 실패: {e}")
        return
    if version and not ui.state["quiet"]:
        # 메뉴 화면이 ui.err를 바꿔 놓았을 수 있어 stderr에 바로 쓴다.
        print(f"새 버전 {version}을 설치합니다. 잠시 뒤 다음 실행부터 적용됩니다.", file=sys.stderr)


def make_filters(t: Target, include=None, exclude=None, min_size=None, newer_than=None) -> Filters:
    ignore = t.pair.ignore if t.pair else DEFAULT_IGNORE
    return Filters(
        exclude=[*ignore, *(exclude or [])],
        include=list(include or []),
        min_size=parse_size(min_size) if min_size else None,
        newer_than=parse_age(newer_than) if newer_than else None,
    )


def record_state(t: Target, filters: Filters, in_sync: bool, diff_count: int) -> None:
    # 페어 전체를 조건 없이 비교했을 때만 페어 상태로 남긴다.
    if t.pair and not t.sub and not filters.narrowing:
        config.update_state(t.key, last_check=datetime.now().isoformat(timespec="seconds"),
                            in_sync=in_sync, diff_count=diff_count)


# ── doctor ──────────────────────────────────────────────

_ICON = {"ok": "[green]✔[/]", "warn": "[yellow]⚠[/]", "fail": "[red]✘[/]", "info": "[blue]ℹ[/]"}


def print_checks(checks: list[doctor_.Check]) -> None:
    table = Table(show_header=False, box=None, pad_edge=False)
    table.add_column(width=2)
    table.add_column(style="bold", no_wrap=True)
    table.add_column(overflow="fold")
    for c in checks:
        table.add_row(_ICON[c.status], Text(c.title), Text(c.detail))
        if c.hint:
            table.add_row("", "", Text(f"→ {c.hint}", style="dim"))
    ui.console.print(table)


def apply_fixes(checks: list[doctor_.Check]) -> list[doctor_.Check]:
    """고칠 수 있는 항목을 고치고, 여전히 실패한 항목을 돌려준다."""
    fails = [c for c in checks if c.status == "fail"]
    for c in [c for c in checks if c.fix]:
        ui.info(f"고치는 중: {escape(c.fix_label)}")
        if c.fix():
            ui.ok(f"{escape(c.title)} 해결")
            fails.remove(c)
        else:
            ui.fail(f"{escape(c.title)}: 고치지 못했습니다.")
    return fails


@app.command()
@handle_errors
def doctor(
    fix: Annotated[bool, typer.Option("--fix", help="고칠 수 있는 문제를 자동으로 고침")] = False,
    as_json: Annotated[bool, typer.Option("--json", help="JSON으로 출력")] = False,
) -> None:
    """rclone·리모트·마운트 상태를 점검합니다."""
    cfg = config.load()
    with ui.status("점검하는 중..."):
        checks = doctor_.run_checks(cfg)
    if as_json:
        print(json.dumps([{"status": c.status, "title": c.title, "detail": c.detail, "hint": c.hint or None}
                          for c in checks], ensure_ascii=False, indent=2))
    else:
        print_checks(checks)
    fixable = [c for c in checks if c.fix]
    if fix:
        fails = apply_fixes(checks)
    else:
        fails = [c for c in checks if c.status == "fail"]
        if fixable and not as_json:
            ui.info(f"\n`rcm doctor --fix`로 고칠 수 있는 항목이 {len(fixable)}개 있습니다.")
    if fails:
        raise typer.Exit(1)


# ── pair ────────────────────────────────────────────────

def check_pair_name(cfg: Config, name: str) -> str | None:
    """이름이 쓸 수 없으면 이유를 돌려준다."""
    if not PAIR_NAME_RE.match(name):
        return "페어 이름에는 영문·숫자·한글과 _ - . 만 쓸 수 있습니다."
    if name in cfg.pairs:
        return f"'{name}' 페어가 이미 있습니다."
    return None


def add_pair(cfg: Config, name: str, local: str, remote: str, compare: str = "size") -> Pair:
    problem = check_pair_name(cfg, name)
    if problem:
        raise ValueError(problem)
    if compare not in COMPARE_MODES:
        raise ValueError(f"비교 기준은 {', '.join(COMPARE_MODES)} 중 하나여야 합니다.")
    loc_local, loc_remote = parse_location(local, cfg), parse_location(remote, cfg)
    for loc in (loc_local, loc_remote):
        if rclone.lsjson(loc.path, is_remote=loc.is_remote, flags=["--max-depth", "1"]) is None:
            ui.warn(f"{escape(loc.path)} 폴더가 아직 없습니다. 맞추기 때 만들어집니다.")
    pair = Pair(name=name, local=loc_local.path, remote=loc_remote.path, compare=compare)
    cfg.pairs[name] = pair
    config.save(cfg)
    ui.ok(f"페어 '{escape(name)}' 등록: {escape(pair.local)} ↔ {escape(pair.remote)}")
    return pair


def pair_status(name: str, state: dict) -> Text:
    s = state.get(name)
    if not s:
        return Text("아직 비교 안 함", "dim")
    when = datetime.fromisoformat(s["last_check"]).strftime("%m-%d %H:%M")
    if s.get("in_sync"):
        return Text(f"일치 · {when}", "green")
    return Text(f"차이 {s.get('diff_count', 0):,}개 · {when}", "yellow")


def print_pairs(cfg: Config) -> None:
    if not cfg.pairs:
        ui.info("등록된 페어가 없습니다.")
        return
    state = config.load_state()
    table = Table(show_edge=False, pad_edge=False)
    for col in ("이름", "로컬", "드라이브", "기준", "상태"):
        table.add_column(col, overflow="fold")
    for p in cfg.pairs.values():
        table.add_row(Text(p.name, "bold"), Text(p.local), Text(p.remote), p.compare, pair_status(p.name, state))
    ui.console.print(table)


def rename_pair(cfg: Config, old: str, new: str) -> None:
    if old not in cfg.pairs:
        raise TargetError(f"'{old}' 페어가 없습니다.")
    problem = check_pair_name(cfg, new)
    if problem:
        raise ValueError(problem)
    pair = cfg.pairs.pop(old)
    pair.name = new
    cfg.pairs[new] = pair
    config.save(cfg)
    state = config.load_state().get(old)
    config.drop_state(old)
    if state:
        config.update_state(new, **state)
    ui.ok(f"'{escape(old)}' → '{escape(new)}'")


def remove_pair(cfg: Config, name: str) -> None:
    del cfg.pairs[name]
    config.save(cfg)
    config.drop_state(name)
    ui.ok(f"'{escape(name)}' 페어를 지웠습니다. 파일은 그대로입니다.")


@pair_app.command("add")
@handle_errors
def pair_add(
    name: Annotated[str, typer.Argument(help="페어 이름 (영문·숫자·한글·_ - .)")],
    local: Annotated[str, typer.Argument(help="로컬 경로 (예: D:\\99_Archive\\2026)")],
    remote: Annotated[str, typer.Argument(help="드라이브 경로 (예: gdrive:Public/99_Archive/2026 또는 G:\\Public\\...)")],
    compare: Annotated[str, typer.Option("--compare", help="기본 비교 기준: size | modtime | hash")] = "size",
) -> None:
    """페어를 등록합니다."""
    add_pair(config.load(), name, local, remote, compare)


@pair_app.command("list")
@handle_errors
def pair_list(as_json: Annotated[bool, typer.Option("--json", help="JSON으로 출력")] = False) -> None:
    """등록된 페어와 마지막 비교 결과를 보여줍니다."""
    cfg = config.load()
    if as_json:
        state = config.load_state()
        print(json.dumps([{"name": p.name, "local": p.local, "remote": p.remote, "compare": p.compare,
                           "ignore": p.ignore, "state": state.get(p.name)} for p in cfg.pairs.values()],
                         ensure_ascii=False, indent=2))
        return
    print_pairs(cfg)
    if not cfg.pairs:
        ui.info("`rcm pair add <이름> <로컬> <드라이브>`로 추가하세요.")


@pair_app.command("edit")
@handle_errors
def pair_edit(
    name: str,
    local: Annotated[Optional[str], typer.Option("--local", help="로컬 경로 바꾸기")] = None,
    remote: Annotated[Optional[str], typer.Option("--remote", help="드라이브 경로 바꾸기")] = None,
    compare: Annotated[Optional[str], typer.Option("--compare", help="기본 비교 기준 바꾸기")] = None,
    ignore_add: Annotated[Optional[list[str]], typer.Option("--ignore-add", help="제외 패턴 추가")] = None,
    ignore_remove: Annotated[Optional[list[str]], typer.Option("--ignore-remove", help="제외 패턴 빼기")] = None,
) -> None:
    """페어 설정을 바꿉니다."""
    cfg = config.load()
    pair = cfg.pairs.get(name)
    if pair is None:
        raise TargetError(f"'{name}' 페어가 없습니다.")
    if local:
        pair.local = parse_location(local, cfg).path
    if remote:
        pair.remote = parse_location(remote, cfg).path
    if compare:
        if compare not in COMPARE_MODES:
            raise ValueError(f"비교 기준은 {', '.join(COMPARE_MODES)} 중 하나여야 합니다.")
        pair.compare = compare
    for pattern in ignore_add or []:
        if pattern not in pair.ignore:
            pair.ignore.append(pattern)
    for pattern in ignore_remove or []:
        if pattern in pair.ignore:
            pair.ignore.remove(pattern)
    config.save(cfg)
    if local or remote:
        config.drop_state(name)
    ui.ok(f"'{escape(name)}' 수정: {escape(pair.local)} ↔ {escape(pair.remote)} · 기준 {pair.compare}")
    ui.info(f"[dim]제외 패턴: {escape(', '.join(pair.ignore) or '(없음)')}[/]")


@pair_app.command("remove")
@handle_errors
def pair_remove(name: str, yes: Annotated[bool, typer.Option("--yes", "-y", help="확인 없이 삭제")] = False) -> None:
    """페어를 설정에서 지웁니다 (파일은 건드리지 않음)."""
    cfg = config.load()
    if name not in cfg.pairs:
        raise TargetError(f"'{name}' 페어가 없습니다.")
    if not yes and not ui.confirm(f"'{name}' 페어를 설정에서 지울까요? 파일은 그대로 둡니다."):
        ui.info("취소했습니다.")
        return
    remove_pair(cfg, name)


@pair_app.command("rename")
@handle_errors
def pair_rename(old: str, new: str) -> None:
    """페어 이름을 바꿉니다."""
    rename_pair(config.load(), old, new)


# ── diff ────────────────────────────────────────────────

def command_hint(cmd: str, targets: list[str]) -> str:
    quoted = " ".join(f'"{x}"' if " " in x else x for x in targets)
    return f"rcm {cmd} {quoted}"


@app.command()
@handle_errors
def diff(
    targets: TargetsArg,
    size: Annotated[bool, typer.Option("--size", help="크기로 비교 (빠름)")] = False,
    modtime: Annotated[bool, typer.Option("--modtime", help="크기 + 수정 시각으로 비교")] = False,
    hash_: Annotated[bool, typer.Option("--hash", help="내용 해시(MD5)까지 비교 (정확, 느림)")] = False,
    detail: Annotated[bool, typer.Option("--detail", "-d", help="파일 단위 목록도 표시")] = False,
    include: IncludeOpt = None,
    exclude: ExcludeOpt = None,
    min_size: MinSizeOpt = None,
    newer_than: NewerOpt = None,
    export: Annotated[Optional[Path], typer.Option("--export", "-o", help="결과를 CSV 파일로 저장")] = None,
    as_json: Annotated[bool, typer.Option("--json", help="JSON으로 출력")] = False,
) -> None:
    """두 위치를 비교해서 차이를 보여줍니다."""
    if as_json:
        ui.state["quiet"] = True
    cfg = config.load()
    t = resolve_target(targets, cfg)
    mode = "hash" if hash_ else "modtime" if modtime else "size" if size else (t.pair.compare if t.pair else "size")
    filters = make_filters(t, include, exclude, min_size, newer_than)
    r = scan(t, mode, filters)
    record_state(t, filters, r.in_sync, r.diff_count)

    if as_json:
        print(json.dumps(report.to_dict(r), ensure_ascii=False, indent=2))
    else:
        report.print_summary(r)
        if detail and not r.in_sync:
            report.print_detail(r)
        elif not r.in_sync:
            ui.info(f"\n[dim]파일 목록: --detail · 맞추기: {escape(command_hint('sync', targets))}[/]")
    if export:
        report.export_csv(r, export)
        ui.ok(f"CSV 저장: {escape(str(export.resolve()))}")


# ── sync ────────────────────────────────────────────────

def do_sync(t: Target, filters: Filters, *, confirm: Callable[[str], bool], dry_run: bool = False,
            verify: bool = True, fix_names: bool = True) -> bool:
    """맞추기 전체 흐름. 오류 없이 끝나면 True."""
    cfg = config.load()
    with target_lock(t.key):
        r = scan(t, "size", filters)
        report.print_header(r)
        plan = sync_.plan_union(r, fix_names=fix_names)
        if plan.empty:
            record_state(t, filters, r.in_sync, r.diff_count)
            ui.ok("복사할 것이 없습니다." + (" 양쪽이 일치합니다." if r.in_sync else ""))
            if plan.conflicts or plan.skipped_names:
                sync_.print_plan(plan, t)
            return True
        sync_.print_plan(plan, t)

        errors, warnings = sync_.preflight(plan, t)
        for w in warnings:
            ui.warn(escape(w))
        for e in errors:
            ui.fail(escape(e))
        if errors:
            return False
        if dry_run:
            ui.info("\n미리보기만 했습니다. 아무것도 복사하지 않았습니다.")
            return True
        if not confirm("위 내용대로 맞출까요?"):
            ui.info("취소했습니다.")
            return True

        started = time.monotonic()
        out = sync_.execute(plan, t)
        sync_.print_outcome(out, t)

        verify_note = None
        if verify:
            r2 = scan(t, "size", filters)
            remaining = sum(r2.count(c) for c in (ONLY_A, ONLY_B, EMPTY_A, EMPTY_B))
            verify_note = "ok" if remaining == 0 else f"remaining {remaining}"
            record_state(t, filters, r2.in_sync, r2.diff_count)
            wrong = names.unverified(out.renamed, r, r2)
            if wrong:
                verify_note = f"이름 확인 필요 {len(wrong)}"
                ui.warn(escape(f"이름을 바꾼 뒤 확인하지 못한 파일이 {len(wrong)}개 있습니다: {', '.join(wrong[:3])}"))
            if remaining == 0:
                ui.ok("다시 비교한 결과 한쪽에만 있는 항목이 없습니다." + ("" if r2.in_sync else " (내용이 다른 파일은 그대로)"))
            else:
                ui.warn(f"다시 비교했더니 아직 한쪽에만 있는 항목이 {remaining}개 있습니다. 비교하기로 확인하세요.")

        drive = mount_drive_for(t.b, cfg) or mount_drive_for(t.a, cfg)
        if drive and (out.copied_to_b or out.copied_to_a or out.dirs_made or out.renamed):
            ui.info(f"[dim]{drive} 탐색기에는 마운트 캐시 때문에 새 파일이 늦게(최대 1시간) 보일 수 있습니다.[/]")

        history_.append({
            "time": datetime.now().isoformat(timespec="seconds"), "target": t.title,
            "label_a": t.label_a, "label_b": t.label_b, "a": t.a.path, "b": t.b.path,
            "copied_to_b": out.copied_to_b, "bytes_to_b": out.bytes_to_b,
            "copied_to_a": out.copied_to_a, "bytes_to_a": out.bytes_to_a,
            "dirs_made": out.dirs_made, "renamed": [[rn.old, rn.new] for rn in out.renamed], "errors": [f"{o}: {m}" if o else m for o, m in out.errors],
            "skipped_conflicts": len(plan.conflicts), "verify": verify_note,
            "seconds": round(time.monotonic() - started), "logs": out.logs,
        })
    return not out.errors


@app.command()
@handle_errors
def sync(
    targets: TargetsArg,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="확인 질문 없이 실행")] = False,
    dry_run: Annotated[bool, typer.Option("--dry-run", "-n", help="할 일만 보여주고 실행하지 않음")] = False,
    no_verify: Annotated[bool, typer.Option("--no-verify", help="끝난 뒤 다시 비교하지 않음")] = False,
    keep_names: Annotated[bool, typer.Option("--keep-names", help="'영상.mp4의 사본' 같은 이름을 고치지 않음")] = False,
    include: IncludeOpt = None,
    exclude: ExcludeOpt = None,
    min_size: MinSizeOpt = None,
    newer_than: NewerOpt = None,
) -> None:
    """한쪽에만 있는 파일을 반대쪽으로 복사해서 맞춥니다. 삭제·덮어쓰기는 하지 않습니다.

    드라이브에서 만든 사본의 이름은 확장자가 끝에 오게 고칩니다 (영상.mp4의 사본 → 영상의 사본.mp4).
    """
    t = resolve_target(targets, config.load())
    filters = make_filters(t, include, exclude, min_size, newer_than)
    ok = do_sync(t, filters, confirm=lambda q: yes or ui.confirm("\n" + q), dry_run=dry_run, verify=not no_verify,
                 fix_names=not keep_names)
    if not ok:
        raise typer.Exit(1)


# ── history ─────────────────────────────────────────────

def print_history(limit: int = 20) -> None:
    records = history_.load(limit)
    if not records:
        ui.info("기록이 없습니다.")
        return
    table = Table(show_edge=False, pad_edge=False)
    for col in ("시각", "대상", "복사", "소요", "오류", "검증"):
        table.add_column(col, overflow="fold")
    for h in reversed(records):
        moved = []
        if h["copied_to_b"]:
            moved.append(f"{h['label_a']}→{h['label_b']} {h['copied_to_b']:,}개 {ui.human(h['bytes_to_b'])}")
        if h["copied_to_a"]:
            moved.append(f"{h['label_b']}→{h['label_a']} {h['copied_to_a']:,}개 {ui.human(h['bytes_to_a'])}")
        if h.get("renamed"):
            moved.append(f"이름 고침 {len(h['renamed'])}개")
        if h.get("dirs_made"):
            moved.append(f"빈 폴더 {h['dirs_made']}개")
        verify = {"ok": Text("일치", "green"), None: "-"}.get(h.get("verify"), Text(str(h.get("verify")), "yellow"))
        minutes, seconds = divmod(h.get("seconds", 0), 60)
        table.add_row(
            datetime.fromisoformat(h["time"]).strftime("%m-%d %H:%M"), Text(h["target"]),
            Text("\n".join(moved) or "-"), f"{minutes}분 {seconds}초" if minutes else f"{seconds}초",
            Text(str(len(h["errors"])), "red") if h["errors"] else "0", verify,
        )
    ui.console.print(table)


@app.command()
@handle_errors
def history(limit: Annotated[int, typer.Option("--limit", "-n", help="보여줄 개수")] = 20) -> None:
    """맞추기 작업 기록을 보여줍니다."""
    print_history(limit)


# ── update ──────────────────────────────────────────────

@app.command()
@handle_errors
def update(
    check: Annotated[bool, typer.Option("--check", help="새 버전이 있는지 확인만 함")] = False,
    auto: Annotated[Optional[str], typer.Option("--auto", metavar="on|off", help="자동 업데이트 켜기/끄기")] = None,
) -> None:
    """rcm을 새 버전으로 업데이트합니다."""
    if auto is not None:
        if auto not in ("on", "off"):
            raise ValueError("--auto에는 on 또는 off를 넣으세요.")
        cfg = config.load()
        cfg.auto_update = auto == "on"
        config.save(cfg)
        ui.ok("자동 업데이트를 켰습니다." if cfg.auto_update else "자동 업데이트를 껐습니다. `rcm update`로 직접 업데이트할 수 있습니다.")
        return
    release = update_.fetch_latest(timeout=15)
    if not update_.is_newer(release.version):
        ui.ok(f"최신 버전입니다 ({__version__}).")
        return
    ui.info(f"새 버전이 있습니다: {__version__} → {release.version}")
    if check:
        return
    install = update_.find_install()
    if install is None:
        raise ValueError(f"uv로 설치한 rcm이 아니라서 직접 설치해야 합니다: uv tool install {release.wheel}")
    update_.start_install(release.wheel, release.version, install)
    ui.ok("설치를 시작했습니다. 잠시 뒤 `rcm --version`으로 확인하세요.")
