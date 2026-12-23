"""대화형 모드: 방향키·숫자키로 조작하는 메뉴. `rcm`을 인자 없이 실행하면 열린다."""

from __future__ import annotations

import os
from datetime import datetime
from pathlib import Path

import questionary
from questionary import Choice, Separator, Style
from rich.align import Align
from rich.markup import escape
from rich.text import Text

from . import __version__, cli, config, doctor as doctor_, rclone, report, ui
from .config import COMPARE_MODES
from .diff import MODE_LABEL, scan
from .paths import Location, Target, parse_location, resolve_target

STYLE = Style([
    ("qmark", "fg:#5f87ff bold"),
    ("question", "bold"),
    ("pointer", "fg:#5f87ff bold"),
    ("highlighted", "fg:#5f87ff bold"),
    ("selected", "fg:#5fd75f"),
    ("answer", "fg:#5fd75f bold"),
    ("instruction", "fg:#808080"),
    ("separator", "fg:#606060"),
])
HELP = "(↑↓ 이동 · 숫자로 바로 이동 · Enter 선택)"
MAX_SHORTCUTS = 35

_BACK, _PICK, _UP, _INPUT, _ADHOC = "__back__", "__pick__", "__up__", "__input__", "__adhoc__"
_NO_SUBDIRS = Separator("   (하위 폴더 없음)")


# ── 입력 도구 ────────────────────────────────────────────

def select(message: str, choices: list, *, back: str | None = "← 뒤로", default=None):
    """선택지를 고른다. '뒤로'나 Ctrl+C면 None."""
    items = list(choices)
    if back:
        items += [Separator(), Choice(back, _BACK, shortcut_key="0")]
    # questionary는 구분선까지 세어 36개를 넘으면 숫자키를 쓸 수 없다.
    shortcuts = len(items) <= MAX_SHORTCUTS
    if not shortcuts and back:
        items[-1] = Choice(back, _BACK)
    try:
        answer = questionary.select(
            message, choices=items, default=default, style=STYLE, qmark="●",
            use_shortcuts=shortcuts, instruction=HELP,
        ).unsafe_ask()
    except KeyboardInterrupt:
        return None
    return None if answer == _BACK else answer


def ask_text(message: str, *, default: str = "", validate=None) -> str | None:
    try:
        answer = questionary.text(message, default=default, style=STYLE, qmark="●",
                                  validate=validate, instruction="(Ctrl+C 취소)").unsafe_ask()
    except KeyboardInterrupt:
        return None
    return answer.strip() or None


def yes_no(message: str, *, default_yes: bool = False) -> bool:
    choices = [Choice("예", True, shortcut_key="1"), Choice("아니오", False, shortcut_key="2")]
    return bool(select(message, choices, back=None, default=default_yes))


def section(title: str) -> None:
    """새 화면을 연다: 지우고 맨 위에 화면 이름을 띄운다."""
    ui.clear()
    ui.console.rule(f"[bold #5f87ff]rcm[/] [dim]›[/] [bold]{title}[/]", style="#5f87ff")
    ui.console.print()


def pause(message: str = "아무 키나 누르면 메인 메뉴로 돌아갑니다") -> None:
    """화면을 지우기 전에 결과를 읽을 시간을 준다."""
    ui.console.print()
    try:
        questionary.press_any_key_to_continue(f"  {message}", style=STYLE).unsafe_ask()
    except KeyboardInterrupt:
        pass


def command_tip(cmd: str) -> None:
    ui.console.print(f"[dim]명령어로는: {escape(cmd)}[/]")


# ── 폴더 탐색기 ──────────────────────────────────────────

def _local_dirs(path: str) -> list[str]:
    names = []
    with os.scandir(path) as it:
        for entry in it:
            if entry.name.startswith(("$", ".")) or entry.name == "System Volume Information":
                continue
            try:
                if entry.is_dir():
                    names.append(entry.name)
            except OSError:
                continue
    return sorted(names, key=str.lower)


def _remote_dirs(path: str) -> list[str]:
    with ui.status("폴더 목록을 읽는 중..."):
        out = rclone.run(["lsf", "--dirs-only", "--max-depth", "1", path], timeout=120).stdout
    return sorted((line.rstrip("/") for line in out.splitlines() if line.strip()), key=str.lower)


def _remote_parent(path: str) -> str | None:
    name, _, rest = path.partition(":")
    if not rest:
        return None
    return f"{name}:{rest.rsplit('/', 1)[0]}" if "/" in rest else f"{name}:"


def browse_local(start: str | None = None, *, root: str | None = None, title: str = "로컬 폴더") -> str | None:
    """방향키로 로컬 폴더를 고른다. root가 있으면 그 밖으로는 못 나간다."""
    path = start if start and os.path.isdir(start) else None
    while True:
        if path is None:
            drives = os.listdrives()
            answer = select(f"{title} — 드라이브를 고르세요",
                            [Choice(d, d) for d in drives] + [Separator(), Choice("⌨  경로 직접 입력", _INPUT)])
        else:
            try:
                subdirs = _local_dirs(path)
            except OSError as e:
                ui.fail(escape(f"{path}: {e.strerror or e}"))
                path = None if root is None else root
                continue
            at_root = root is not None and os.path.normcase(path) == os.path.normcase(root)
            head = [Choice(f"✔  이 폴더 선택   {path}", _PICK)]
            if not at_root:
                head.append(Choice("⬆  상위 폴더", _UP))
            body = [Choice(f"📁 {d}", d) for d in subdirs] or [_NO_SUBDIRS]
            tail = [] if root else [Separator(), Choice("⌨  경로 직접 입력", _INPUT)]
            answer = select(f"{title}: {path}", [*head, Separator(), *body, *tail])
        if answer is None:
            return None
        if answer == _PICK:
            return path
        if answer == _UP:
            parent = os.path.dirname(path.rstrip("\\")) if len(path) > 3 else None
            path = parent if parent and parent != path else None
        elif answer == _INPUT:
            typed = ask_text("경로를 입력하세요")
            if typed and os.path.isdir(typed.strip('"')):
                path = os.path.abspath(typed.strip('"'))
            elif typed:
                ui.fail(escape(f"폴더가 없습니다: {typed}"))
        else:
            path = answer if path is None else os.path.join(path, answer)


def browse_remote(start: str | None = None, *, root: str | None = None, title: str = "드라이브 폴더") -> str | None:
    """방향키로 리모트(드라이브) 폴더를 고른다."""
    path = start
    while True:
        if path is None:
            remotes = rclone.remotes()
            if len(remotes) == 1:
                path = next(iter(remotes)) + ":"
                continue
            answer = select(f"{title} — 리모트를 고르세요", [Choice(f"{n}:  ({k})", f"{n}:") for n, k in remotes.items()])
            if answer is None:
                return None
            path = answer
            continue
        try:
            subdirs = _remote_dirs(path)
        except rclone.RcloneError as e:
            cli.print_error(e)
            path = root or _remote_parent(path)
            if path is None:
                return None
            continue
        at_root = path == root or (root is None and _remote_parent(path) is None and len(rclone.remotes()) == 1)
        head = [Choice(f"✔  이 폴더 선택   {path}", _PICK)]
        if not at_root:
            head.append(Choice("⬆  상위 폴더", _UP))
        body = [Choice(f"📁 {d}", d) for d in subdirs] or [_NO_SUBDIRS]
        answer = select(f"{title}: {path}", [*head, Separator(), *body])
        if answer is None:
            return None
        if answer == _PICK:
            return path
        if answer == _UP:
            path = _remote_parent(path)
        else:
            path = path + ("" if path.endswith((":", "/")) else "/") + answer


def browse(loc: Location, *, root: bool, title: str) -> str | None:
    if loc.is_remote:
        return browse_remote(loc.path, root=loc.path if root else None, title=title)
    return browse_local(loc.path, root=loc.path if root else None, title=title)


# ── 대상 고르기 ──────────────────────────────────────────

def pick_target(verb: str) -> Target | None:
    cfg = config.load()
    state = config.load_state()
    choices = [Choice(f"{p.name}   ({cli.pair_status(p.name, state).plain})", p.name) for p in cfg.pairs.values()]
    if not choices:
        ui.info("[dim]등록된 페어가 없습니다. '페어 관리'에서 추가하거나 두 경로를 직접 고르세요.[/]")
    choices += [Separator(), Choice("📂 두 경로 직접 고르기", _ADHOC)]
    answer = select(f"무엇을 {verb}할까요?", choices)
    if answer is None:
        return None

    if answer == _ADHOC:
        local = browse_local(title="첫 번째(로컬) 폴더")
        if not local:
            return None
        remote = browse_remote(title="두 번째(드라이브) 폴더")
        if not remote:
            return None
        return resolve_target([local, remote], cfg)

    pair = cfg.pairs[answer]
    scope = select("범위를 고르세요", [Choice("전체", "all", shortcut_key="1"),
                                       Choice("하위 폴더만 고르기", "sub", shortcut_key="2")])
    if scope is None:
        return None
    if scope == "all":
        return resolve_target([pair.name], cfg)
    base = parse_location(pair.local, cfg)
    picked = browse(base, root=True, title=f"{pair.name} 안의 폴더")
    if not picked:
        return None
    sub = picked[len(base.path):].strip("\\/")
    return resolve_target([f"{pair.name}/{sub}" if sub else pair.name], cfg)


def _targets_for_tip(t: Target) -> list[str]:
    if t.pair:
        return [f"{t.pair.name}/{t.sub.replace(chr(92), '/')}" if t.sub else t.pair.name]
    return [t.a.path, t.b.path]


# ── 화면 ────────────────────────────────────────────────

def diff_screen() -> None:
    section("비교하기")
    t = pick_target("비교")
    if t is None:
        return
    default = t.pair.compare if t.pair else "size"
    hints = {"size": "빠름, 추천", "modtime": "", "hash": "정확, 로컬 파일을 전부 읽어 느림"}
    mode = select("비교 기준", [Choice(f"{MODE_LABEL[m]}" + (f"  ({hints[m]})" if hints[m] else ""), m)
                                for m in COMPARE_MODES], default=default)
    if mode is None:
        return
    filters = cli.make_filters(t)
    r = scan(t, mode, filters)
    cli.record_state(t, filters, r.in_sync, r.diff_count)
    report.print_summary(r)
    tip = cli.command_hint("diff", _targets_for_tip(t)) + ("" if mode == "size" else f" --{mode}")
    command_tip(tip)
    if r.in_sync:
        pause()
        return

    while True:
        action = select("다음으로 무엇을 할까요?", [
            Choice("파일 목록 보기", "detail"),
            Choice("CSV 파일로 저장 (엑셀)", "csv"),
            Choice("이 대상 맞추기", "sync"),
        ], back="← 메인 메뉴")
        if action is None:
            return
        if action == "detail":
            report.print_detail(r)
        elif action == "csv":
            name = f"rcm_{t.title.replace('/', '_').replace(' ↔ ', '_')}_{datetime.now():%Y%m%d-%H%M}.csv"
            default_path = str(Path.home() / "Desktop" / name)
            path = ask_text("저장할 파일 경로", default=default_path)
            if path:
                report.export_csv(r, Path(path))
                ui.ok(f"CSV 저장: {escape(str(Path(path).resolve()))}")
        elif action == "sync":
            section("맞추기")
            sync_target(t)
            return


def sync_target(t: Target) -> None:
    cli.do_sync(t, cli.make_filters(t), confirm=lambda q: yes_no(q))
    command_tip(cli.command_hint("sync", _targets_for_tip(t)))
    pause()


def sync_screen() -> None:
    section("맞추기")
    t = pick_target("맞추기")
    if t is not None:
        sync_target(t)


def _validate_new_name(cfg):
    def check(text: str):
        return True if not text.strip() else (cli.check_pair_name(cfg, text.strip()) or True)
    return check


def add_pair_screen() -> None:
    cfg = config.load()
    name = ask_text("새 페어 이름 (예: archive2026)", validate=_validate_new_name(cfg))
    if not name:
        return
    local = browse_local(title="로컬 폴더")
    if not local:
        return
    remote = browse_remote(title="드라이브 폴더")
    if not remote:
        return
    mode = select("기본 비교 기준", [Choice(MODE_LABEL[m], m) for m in COMPARE_MODES], default="size")
    if mode is None:
        return
    cli.add_pair(cfg, name, local, remote, mode)
    command_tip(f'rcm pair add {name} "{local}" "{remote}"')


def edit_pair_screen(name: str) -> None:
    while True:
        cfg = config.load()
        pair = cfg.pairs.get(name)
        if pair is None:
            return
        ui.console.print(f"\n[bold]{escape(pair.name)}[/]  {escape(pair.local)} ↔ {escape(pair.remote)}")
        ui.console.print(f"[dim]  비교 기준 {MODE_LABEL[pair.compare]} · 제외 {escape(', '.join(pair.ignore) or '(없음)')}[/]")
        action = select("무엇을 바꿀까요?", [
            Choice("로컬 폴더 바꾸기", "local"),
            Choice("드라이브 폴더 바꾸기", "remote"),
            Choice("기본 비교 기준 바꾸기", "compare"),
            Choice("제외 패턴 추가", "ignore_add"),
            Choice("제외 패턴 빼기", "ignore_remove"),
            Choice("이름 바꾸기", "rename"),
            Choice("페어 삭제 (파일은 그대로)", "remove"),
        ])
        if action is None:
            return
        if action == "local":
            picked = browse_local(pair.local, title="새 로컬 폴더")
            if picked:
                pair.local = parse_location(picked, cfg).path
                config.save(cfg)
                config.drop_state(name)
                ui.ok(f"로컬 폴더: {escape(pair.local)}")
        elif action == "remote":
            picked = browse_remote(pair.remote, title="새 드라이브 폴더")
            if picked:
                pair.remote = parse_location(picked, cfg).path
                config.save(cfg)
                config.drop_state(name)
                ui.ok(f"드라이브 폴더: {escape(pair.remote)}")
        elif action == "compare":
            mode = select("기본 비교 기준", [Choice(MODE_LABEL[m], m) for m in COMPARE_MODES], default=pair.compare)
            if mode:
                pair.compare = mode
                config.save(cfg)
                ui.ok(f"비교 기준: {MODE_LABEL[mode]}")
        elif action == "ignore_add":
            pattern = ask_text("제외할 패턴 (예: *.lrprev, 임시/**)")
            if pattern and pattern not in pair.ignore:
                pair.ignore.append(pattern)
                config.save(cfg)
                ui.ok(f"제외 패턴 추가: {escape(pattern)}")
        elif action == "ignore_remove":
            if not pair.ignore:
                ui.info("제외 패턴이 없습니다.")
                continue
            try:
                removed = questionary.checkbox(
                    "뺄 패턴을 고르세요", choices=pair.ignore, style=STYLE, qmark="●",
                    instruction="(Space 선택 · Enter 확인)").unsafe_ask()
            except KeyboardInterrupt:
                removed = []
            if removed:
                pair.ignore = [p for p in pair.ignore if p not in removed]
                config.save(cfg)
                ui.ok(f"제외 패턴 {len(removed)}개 뺌")
        elif action == "rename":
            new = ask_text("새 이름", default=name, validate=_validate_new_name(cfg))
            if new and new != name:
                cli.rename_pair(cfg, name, new)
                name = new
        elif action == "remove":
            if yes_no(f"'{name}' 페어를 설정에서 지울까요? 파일은 그대로 둡니다."):
                cli.remove_pair(cfg, name)
                return


def pairs_screen() -> None:
    while True:
        section("페어 관리")
        cfg = config.load()
        cli.print_pairs(cfg)
        choices = [Choice("➕ 새 페어 추가", _ADHOC)]
        choices += [Choice(f"✎  {p.name}", p.name) for p in cfg.pairs.values()]
        answer = select("무엇을 할까요?", choices, back="← 메인 메뉴")
        if answer is None:
            return
        _guard(add_pair_screen if answer == _ADHOC else lambda: edit_pair_screen(answer))


def history_screen() -> None:
    section("작업 기록")
    cli.print_history(20)
    pause()


def doctor_screen() -> None:
    section("환경 점검")
    cfg = config.load()
    with ui.status("점검하는 중..."):
        checks = doctor_.run_checks(cfg)
    cli.print_checks(checks)
    fixable = [c for c in checks if c.fix]
    if fixable and yes_no(f"고칠 수 있는 항목이 {len(fixable)}개 있습니다. 지금 고칠까요?", default_yes=True):
        cli.apply_fixes(checks)
    pause()


# 구글 드라이브 로고 (G 초록 · Y 노랑 · B 파랑)
LOGO = (
    "     GGGGYYYY     ",
    "    GGGG  YYYY    ",
    "   GGGG    YYYY   ",
    "  GGGG      YYYY  ",
    " GGGG BBBBBBBBBBB ",
    "GGGG BBBBBBBBBBBBB",
)
LOGO_COLORS = {"G": "#0F9D58", "Y": "#F4B400", "B": "#4285F4"}


def _logo() -> Text:
    text = Text()
    for i, row in enumerate(LOGO):
        if i:
            text.append("\n")
        for ch in row:
            text.append("█" if ch in LOGO_COLORS else " ", style=LOGO_COLORS.get(ch))
    return text


def _banner() -> None:
    """메인 화면: 지우고 로고와 상태를 가운데에 띄운다."""
    cfg = config.load()
    mounts = " · ".join(
        f"{d} {'연결됨' if os.path.exists(d + chr(92)) else '[red]끊김[/]'}" for d in cfg.mounts
    ) or "마운트 정보 없음 (환경 점검에서 찾기)"
    ui.clear()
    ui.console.print()
    ui.console.print(Align.center(_logo()))
    ui.console.print()
    for line in (f"[bold #5f87ff]rcm[/] [dim]{__version__}[/]",
                 "rclone 관리 도구",
                 f"[dim]페어 {len(cfg.pairs)}개 · {mounts}[/]"):
        ui.console.print(Align.center(Text.from_markup(line)))
    ui.console.print()


def _guard(fn) -> None:
    """화면 하나를 실행하고, 오류가 나도 메뉴로 돌아온다."""
    try:
        fn()
    except cli.HANDLED as e:
        cli.print_error(e)
        pause()


def run() -> None:
    screens = {
        "diff": diff_screen, "sync": sync_screen, "pairs": pairs_screen,
        "history": history_screen, "doctor": doctor_screen,
    }
    while True:
        _banner()
        answer = select("무엇을 할까요?", [
            Choice("비교하기       차이가 있는지 확인", "diff"),
            Choice("맞추기         한쪽에만 있는 파일을 서로 복사", "sync"),
            Choice("페어 관리      로컬 ↔ 드라이브 폴더 쌍 등록·수정", "pairs"),
            Choice("작업 기록      지금까지 맞춘 기록", "history"),
            Choice("환경 점검      rclone·드라이브 연결·마운트 상태", "doctor"),
        ], back="종료")
        if answer is None:
            ui.console.print("[dim]종료합니다.[/]")
            return
        _guard(screens[answer])
