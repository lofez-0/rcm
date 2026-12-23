"""전체 화면(TUI) 모드. `rcm`을 인자 없이 실행하면 열린다.

비교·맞추기 같은 실제 일은 cli.py의 함수를 그대로 쓰고, 그 함수들이 찍는 출력은
ui.redirect()로 받아 지금 화면의 로그 창에 그린다. 오래 걸리는 일은 스레드에서 돌린다.
"""

from __future__ import annotations

import asyncio
import os
import threading
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from rich.cells import cell_len
from rich.console import RenderableType
from rich.markup import escape
from rich.text import Text
from textual import on, work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Center, Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen, Screen
from textual.theme import Theme
from textual.widgets import (Button, DataTable, Footer, Input, Label, LoadingIndicator, OptionList, ProgressBar,
                             RichLog, Select, Static)
from textual.widgets.option_list import Option

from . import __version__, cli, config, doctor as doctor_, rclone, report, ui
from .config import COMPARE_MODES
from .diff import MODE_LABEL, scan
from .logo import drive_logo
from .paths import Target, parse_location, resolve_target
from .sync import plan_union

# 2026 드라이브 아이콘의 색
GREEN, YELLOW, BLUE, RED = "#12B76A", "#FFC400", "#3C8CFF", "#F0524A"

THEME = Theme(
    name="rcm-drive",
    primary=BLUE, secondary=GREEN, accent=YELLOW,
    warning=YELLOW, error=RED, success=GREEN,
    foreground="#E4E7EC", background="#12151A", surface="#191D24", panel="#222833",
    dark=True,
)

MODE_HINT = {"size": "빠름 · 추천", "modtime": "수정 시각까지", "hash": "정확 · 로컬 파일을 전부 읽어 느림"}


def _pad(text: str, cells: int) -> str:
    """한글 폭을 고려해 오른쪽을 공백으로 채운다."""
    return text + " " * max(cells - cell_len(text), 0)


def _dots() -> Text:
    return Text.assemble(("●", GREEN), ("●", YELLOW), ("●", BLUE))


# ── 공통 위젯 ────────────────────────────────────────────

class TopBar(Static):
    """화면 맨 위 줄: ●●● rcm › 화면 이름"""

    def __init__(self, crumb: str) -> None:
        super().__init__(Text.assemble(_dots(), "  ", ("rcm", f"bold {BLUE}"), ("  ›  ", "dim"), (crumb, "bold")))


class BaseScreen(Screen):
    CRUMB = ""
    BINDINGS = [Binding("escape", "back", "뒤로")]

    def compose(self) -> ComposeResult:
        yield TopBar(self.CRUMB)
        yield from self.body()
        yield Footer()

    def body(self) -> ComposeResult:
        yield from ()

    def action_back(self) -> None:
        self.app.pop_screen()


class LogScreen(BaseScreen):
    """출력이 쌓이는 로그 창 + 진행 상태 표시줄을 가진 화면."""

    def body(self) -> ComposeResult:
        with Horizontal(id="status-row", classes="hidden"):
            yield LoadingIndicator()
            yield Label("", id="status-text")
        yield Vertical(id="progress-area")
        yield RichLog(id="log", wrap=True, markup=False, highlight=False, min_width=40)

    # ui.redirect()가 부르는 쪽
    def write_log(self, renderable: RenderableType) -> None:
        self.query_one("#log", RichLog).write(renderable)

    def clear_log(self) -> None:
        self.query_one("#log", RichLog).clear()
        self.query_one("#progress-area").remove_children()
        self._bars: dict[str, tuple[ProgressBar, Label]] = {}

    def set_status(self, msg: str | None) -> None:
        row = self.query_one("#status-row")
        row.set_class(msg is None, "hidden")
        if msg:
            self.query_one("#status-text", Label).update(msg)

    def set_progress(self, key: str, done: int, total: int | None, note: str | None = None) -> None:
        bars = getattr(self, "_bars", None)
        if bars is None:
            bars = self._bars = {}
        if key not in bars:
            bar, amount = ProgressBar(total=total, show_eta=False), Label("", classes="amount")
            row = Horizontal(Label(_pad(key, 22), classes="desc"), bar, amount, classes="progress-row")
            self.query_one("#progress-area").mount(row)
            bars[key] = (bar, amount)
        bar, amount = bars[key]
        bar.update(total=total or None, progress=done)
        if note is None:
            note = f"{ui.human(done)} / {ui.human(total)}" if total else ""
        amount.update(note)

    async def run_blocking(self, fn: Callable, *args):
        """스레드에서 실행. 알려진 오류는 로그에 찍고 None을 돌려준다."""
        try:
            return await asyncio.to_thread(fn, *args)
        except cli.HANDLED as e:
            cli.print_error(e)
            return None


# ── 대화상자 ─────────────────────────────────────────────

class ChoiceModal(ModalScreen):
    """목록에서 하나 고르기. Esc면 None."""

    BINDINGS = [Binding("escape", "cancel", "취소")]

    def __init__(self, title: str, choices: list[tuple[RenderableType, object]], default: object = None) -> None:
        super().__init__()
        self.title_text, self.choices, self.default = title, choices, default

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield Label(self.title_text, classes="dialog-title")
            yield OptionList(*(Option(prompt) for prompt, _ in self.choices), id="choices")
            yield Label("↑↓ 이동 · Enter 선택 · Esc 취소", classes="dialog-help")

    def on_mount(self) -> None:
        values = [v for _, v in self.choices]
        if self.default in values:
            self.query_one(OptionList).highlighted = values.index(self.default)

    @on(OptionList.OptionSelected)
    def chosen(self, event: OptionList.OptionSelected) -> None:
        self.dismiss(self.choices[event.option_index][1])

    def action_cancel(self) -> None:
        self.dismiss(None)


class ConfirmModal(ModalScreen[bool]):
    BINDINGS = [Binding("escape,n", "answer(False)", "아니오"), Binding("y", "answer(True)", "예")]

    def __init__(self, question: str, *, danger: bool = False) -> None:
        super().__init__()
        self.question, self.danger = question, danger

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog narrow"):
            yield Label(self.question, classes="dialog-title")
            with Horizontal(classes="buttons"):
                yield Button("예 (Y)", id="yes", variant="error" if self.danger else "primary")
                yield Button("아니오 (N)", id="no")

    def on_mount(self) -> None:
        self.query_one("#no" if self.danger else "#yes", Button).focus()

    @on(Button.Pressed)
    def pressed(self, event: Button.Pressed) -> None:
        self.dismiss(event.button.id == "yes")

    def action_answer(self, value: bool) -> None:
        self.dismiss(value)


class InputModal(ModalScreen):
    BINDINGS = [Binding("escape", "cancel", "취소")]

    def __init__(self, title: str, default: str = "") -> None:
        super().__init__()
        self.title_text, self.default = title, default

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield Label(self.title_text, classes="dialog-title")
            yield Input(self.default)
            yield Label("Enter 확인 · Esc 취소", classes="dialog-help")

    @on(Input.Submitted)
    def submitted(self, event: Input.Submitted) -> None:
        self.dismiss(event.value.strip() or None)

    def action_cancel(self) -> None:
        self.dismiss(None)


_PICK, _UP, _ADHOC = "\0pick", "\0up", "\0adhoc"


class FolderPicker(ModalScreen):
    """로컬 또는 드라이브 폴더를 방향키로 고른다. root가 있으면 그 밖으로 못 나간다."""

    BINDINGS = [Binding("escape", "cancel", "취소"), Binding("backspace", "up", "상위 폴더")]

    def __init__(self, *, remote: bool, title: str, start: str | None = None, root: str | None = None) -> None:
        super().__init__()
        self.remote, self.title_text, self.root = remote, title, root
        self.path: str | None = start
        self.ids: list[str] = []

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog tall"):
            yield Label(self.title_text, classes="dialog-title")
            yield Label("", id="where")
            with Horizontal(id="picker-loading", classes="hidden"):
                yield LoadingIndicator()
                yield Label("폴더 목록을 읽는 중...")
            yield OptionList(id="folders")
            if self.root is None:
                yield Input(placeholder="경로를 직접 입력하고 Enter", id="typed")
            yield Label("Enter 들어가기 · Backspace 상위 · Esc 취소", classes="dialog-help")

    def on_mount(self) -> None:
        if not self.remote and self.path and not os.path.isdir(self.path):
            self.path = None
        self.load()

    # 목록 읽기
    def _list(self, path: str | None) -> list[str]:
        if self.remote:
            if path is None:
                return [f"{n}:" for n in rclone.remotes()]
            out = rclone.run(["lsf", "--dirs-only", "--max-depth", "1", path], timeout=120).stdout
            return sorted((ln.rstrip("/") for ln in out.splitlines() if ln.strip()), key=str.lower)
        if path is None:
            return os.listdrives()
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

    def _at_root(self) -> bool:
        if self.path is None:
            return True
        if self.root is not None:
            return os.path.normcase(self.path) == os.path.normcase(self.root) if not self.remote else self.path == self.root
        return False

    @work(exclusive=True)
    async def load(self) -> None:
        self.query_one("#picker-loading").remove_class("hidden")
        try:
            names = await asyncio.to_thread(self._list, self.path)
        except (OSError, rclone.RcloneError) as e:
            self.notify(str(getattr(e, "strerror", None) or e), severity="error", title="폴더를 읽지 못했습니다")
            names = []
        finally:
            self.query_one("#picker-loading").add_class("hidden")
        # 리모트가 하나뿐이면 바로 들어간다.
        if self.remote and self.path is None and len(names) == 1:
            self.path = names[0]
            self.load()
            return
        self.query_one("#where", Label).update(
            Text.assemble(("위치  ", "dim"), (self.path or ("리모트를 고르세요" if self.remote else "드라이브를 고르세요"), "bold")))
        options: list[Option | None] = []
        self.ids = []
        if self.path is not None:
            options.append(Option(Text.assemble(("✔  ", GREEN), ("이 폴더 선택", "bold"))))
            self.ids.append(_PICK)
            if not self._at_root():
                options.append(Option(Text("⬆  상위 폴더", "dim")))
                self.ids.append(_UP)
        for name in names:
            icon = "☁  " if self.remote and self.path is None else "💾 " if not self.remote and self.path is None else "📁 "
            options.append(Option(icon + name))
            self.ids.append(name)
        if not names and self.path is not None:
            options.append(Option(Text("   (하위 폴더 없음)", "dim"), disabled=True))
            self.ids.append("")
        folders = self.query_one("#folders", OptionList)
        folders.clear_options()
        folders.add_options(options)
        folders.highlighted = 0 if options else None
        folders.focus()

    def _parent(self) -> str | None:
        if self.path is None:
            return None
        if self.remote:
            name, _, rest = self.path.partition(":")
            if not rest:
                return None
            return f"{name}:{rest.rsplit('/', 1)[0]}" if "/" in rest else f"{name}:"
        parent = os.path.dirname(self.path.rstrip("\\")) if len(self.path) > 3 else None
        return parent if parent and parent != self.path else None

    @on(OptionList.OptionSelected, "#folders")
    def chosen(self, event: OptionList.OptionSelected) -> None:
        choice = self.ids[event.option_index]
        if choice == _PICK:
            self.dismiss(self.path)
        elif choice == _UP:
            self.action_up()
        elif choice:
            if self.path is None:
                self.path = choice
            elif self.remote:
                self.path = self.path + ("" if self.path.endswith((":", "/")) else "/") + choice
            else:
                self.path = os.path.join(self.path, choice)
            self.load()

    def action_up(self) -> None:
        if isinstance(self.focused, Input) or self._at_root():
            return
        self.path = self._parent()
        self.load()

    @on(Input.Submitted, "#typed")
    def typed(self, event: Input.Submitted) -> None:
        text = event.value.strip().strip('"')
        if not text:
            return
        if self.remote or os.path.isdir(text):
            self.path = text if self.remote else os.path.abspath(text)
            event.input.value = ""
            self.load()
        else:
            self.notify(f"폴더가 없습니다: {text}", severity="error")

    def action_cancel(self) -> None:
        self.dismiss(None)


class PairForm(ModalScreen):
    """페어 추가·수정 양식. 저장하면 dict, 취소하면 None."""

    BINDINGS = [Binding("escape", "cancel", "취소"), Binding("ctrl+s", "save", "저장")]

    def __init__(self, pair: config.Pair | None = None) -> None:
        super().__init__()
        self.pair = pair

    def compose(self) -> ComposeResult:
        p = self.pair
        with Vertical(classes="dialog wide"):
            yield Label("페어 수정" if p else "새 페어", classes="dialog-title")
            yield Label("이름", classes="field")
            yield Input(p.name if p else "", placeholder="예: archive2026", id="name")
            yield Label("로컬 폴더", classes="field")
            with Horizontal(classes="with-button"):
                yield Input(p.local if p else "", placeholder=r"예: D:\99_Archive\2026", id="local")
                yield Button("찾기", id="browse-local")
            yield Label("드라이브 폴더", classes="field")
            with Horizontal(classes="with-button"):
                yield Input(p.remote if p else "", placeholder="예: gdrive:Public/99_Archive/2026", id="remote")
                yield Button("찾기", id="browse-remote")
            yield Label("기본 비교 기준", classes="field")
            yield Select([(f"{MODE_LABEL[m]}  ({MODE_HINT[m]})", m) for m in COMPARE_MODES],
                         value=p.compare if p else "size", allow_blank=False, id="compare")
            yield Label("제외 패턴 (쉼표로 구분)", classes="field")
            yield Input(", ".join(p.ignore if p else config.DEFAULT_IGNORE), id="ignore")
            with Horizontal(classes="buttons"):
                yield Button("저장 (Ctrl+S)", id="save", variant="primary")
                yield Button("취소", id="cancel")

    @on(Button.Pressed, "#browse-local")
    def browse_local(self) -> None:
        start = self.query_one("#local", Input).value.strip() or None
        self.app.push_screen(FolderPicker(remote=False, title="로컬 폴더 고르기", start=start),
                             lambda path: path and setattr(self.query_one("#local", Input), "value", path))

    @on(Button.Pressed, "#browse-remote")
    def browse_remote(self) -> None:
        start = self.query_one("#remote", Input).value.strip()
        start = start if ":" in start and not start[1:2] == ":" else None
        self.app.push_screen(FolderPicker(remote=True, title="드라이브 폴더 고르기", start=start),
                             lambda path: path and setattr(self.query_one("#remote", Input), "value", path))

    @on(Button.Pressed, "#save")
    def action_save(self) -> None:
        name = self.query_one("#name", Input).value.strip()
        local = self.query_one("#local", Input).value.strip()
        remote = self.query_one("#remote", Input).value.strip()
        if not name or not local or not remote:
            self.notify("이름, 로컬 폴더, 드라이브 폴더를 모두 채워 주세요.", severity="warning")
            return
        if not self.pair or name != self.pair.name:
            problem = cli.check_pair_name(config.load(), name)
            if problem:
                self.notify(problem, severity="error")
                return
        ignore = [p.strip() for p in self.query_one("#ignore", Input).value.split(",") if p.strip()]
        self.dismiss({"name": name, "local": local, "remote": remote,
                      "compare": self.query_one("#compare", Select).value, "ignore": ignore})

    @on(Button.Pressed, "#cancel")
    def action_cancel(self) -> None:
        self.dismiss(None)


# ── 대상 고르기 (비교·맞추기 공통) ──────────────────────────

async def pick_target(app: App, verb: str) -> Target | None:
    cfg = config.load()
    state = config.load_state()
    choices: list[tuple[RenderableType, object]] = [
        (Text.assemble(("● ", BLUE), (_pad(p.name, 18), "bold"), cli.pair_status(p.name, state)), p.name)
        for p in cfg.pairs.values()
    ]
    choices.append((Text.assemble(("＋ ", YELLOW), "두 경로 직접 고르기"), _ADHOC))
    answer = await app.push_screen_wait(ChoiceModal(f"무엇을 {verb}할까요?", choices))
    if answer is None:
        return None
    try:
        if answer == _ADHOC:
            local = await app.push_screen_wait(FolderPicker(remote=False, title="첫 번째(로컬) 폴더"))
            if not local:
                return None
            remote = await app.push_screen_wait(FolderPicker(remote=True, title="두 번째(드라이브) 폴더"))
            if not remote:
                return None
            return await asyncio.to_thread(resolve_target, [local, remote], cfg)

        pair = cfg.pairs[answer]
        scope = await app.push_screen_wait(ChoiceModal(f"{pair.name} — 범위", [
            (Text.assemble(("전체", "bold"), ("   페어 전체를 " + verb, "dim")), "all"),
            (Text.assemble(("하위 폴더만", "bold"), ("   폴더를 골라서 " + verb, "dim")), "sub"),
        ]))
        if scope is None:
            return None
        if scope == "all":
            return await asyncio.to_thread(resolve_target, [pair.name], cfg)
        base = await asyncio.to_thread(parse_location, pair.local, cfg)
        picked = await app.push_screen_wait(FolderPicker(remote=base.is_remote, title=f"{pair.name} 안의 폴더",
                                                         start=base.path, root=base.path))
        if not picked:
            return None
        sub = picked[len(base.path):].strip("\\/")
        return await asyncio.to_thread(resolve_target, [f"{pair.name}/{sub}" if sub else pair.name], cfg)
    except cli.HANDLED as e:
        app.notify(str(e), severity="error")
        return None


# ── 화면 ────────────────────────────────────────────────

MENU = [
    ("diff", "비교하기", "차이가 있는지 확인"),
    ("sync", "맞추기", "한쪽에만 있는 파일을 서로 복사"),
    ("pairs", "페어 관리", "로컬 ↔ 드라이브 폴더 쌍 등록·수정"),
    ("history", "작업 기록", "지금까지 맞춘 기록"),
    ("doctor", "환경 점검", "rclone·드라이브 연결·마운트 상태"),
]


class HomeScreen(Screen):
    BINDINGS = [
        Binding("q", "app.quit", "종료"),
        *(Binding(str(i), f"open('{key}')", name, show=False) for i, (key, name, _) in enumerate(MENU, 1)),
    ]

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="home"):
            with Center():
                yield Static(drive_logo(26), id="logo")
            with Center():
                yield Static(Text.assemble(("r c m", f"bold {BLUE}"), ("   v" + __version__, "dim")), id="title")
            with Center():
                yield Static(Text("로컬 폴더와 구글 드라이브를 비교하고 맞추는 도구", "dim"), id="subtitle")
            with Center():
                yield Static("", id="home-status")
            with Center():
                yield OptionList(*(Option(self._menu_item(i, name, desc)) for i, (_, name, desc) in enumerate(MENU, 1)),
                                 id="menu")
        yield Footer()

    @staticmethod
    def _menu_item(i: int, name: str, desc: str) -> Text:
        return Text.assemble((f" {i} ", f"bold {YELLOW}"), "  ", (_pad(name, 12), "bold"), (desc, "#8B93A1"))

    def on_mount(self) -> None:
        self.query_one("#menu").focus()

    def on_screen_resume(self) -> None:
        cfg = config.load()
        parts = [Text.assemble(("페어 ", "dim"), (str(len(cfg.pairs)), "bold"), ("개", "dim"))]
        for drive in cfg.mounts:
            alive = os.path.exists(drive + "\\")
            parts.append(Text.assemble((drive + " ", "bold"), ("● 연결됨", GREEN) if alive else ("● 끊김", RED)))
        if not cfg.mounts:
            parts.append(Text("마운트 정보 없음 (환경 점검에서 찾기)", "dim"))
        self.query_one("#home-status", Static).update(Text("   ·   ", "dim").join(parts))

    @on(OptionList.OptionSelected, "#menu")
    def chosen(self, event: OptionList.OptionSelected) -> None:
        self.action_open(MENU[event.option_index][0])

    def action_open(self, key: str) -> None:
        screens = {"diff": DiffScreen, "sync": SyncScreen, "pairs": PairsScreen,
                   "history": HistoryScreen, "doctor": DoctorScreen}
        self.app.push_screen(screens[key]())


class DiffScreen(LogScreen):
    CRUMB = "비교하기"
    BINDINGS = [
        Binding("d", "toggle_detail", "파일 목록"),
        Binding("c", "csv", "CSV 저장"),
        Binding("s", "sync", "맞추기"),
        Binding("r", "rescan", "다시 비교"),
    ]

    def __init__(self, target: Target | None = None) -> None:
        super().__init__()
        self.target, self.mode, self.result, self.detail = target, None, None, False

    def on_mount(self) -> None:
        self.start()

    def check_action(self, action: str, parameters) -> bool | None:
        # False면 Footer에서 숨긴다 (None은 흐리게 표시).
        has_result = self.result is not None
        if action == "csv":
            return has_result
        if action == "toggle_detail":
            return has_result and not self.result.in_sync
        if action == "sync":
            return has_result and (not self.result.in_sync or bool(plan_union(self.result).renames))
        if action == "rescan":
            return self.mode is not None and (has_result or not self.is_running)
        return True

    @property
    def is_running(self) -> bool:
        return any(w.is_running for w in self.workers)

    @work(exclusive=True)
    async def start(self) -> None:
        if self.target is None:
            self.target = await pick_target(self.app, "비교")
            if self.target is None:
                self.app.pop_screen()
                return
        default = self.target.pair.compare if self.target.pair else "size"
        self.mode = await self.app.push_screen_wait(ChoiceModal("비교 기준", [
            (Text.assemble((_pad(MODE_LABEL[m], 22), "bold"), (MODE_HINT[m], "dim")), m) for m in COMPARE_MODES
        ], default=default))
        if self.mode is None:
            self.app.pop_screen()
            return
        await self._scan()

    async def _scan(self) -> None:
        t, mode = self.target, self.mode
        self.result, self.detail = None, False
        self.clear_log()
        self.refresh_bindings()
        filters = cli.make_filters(t)
        r = await self.run_blocking(scan, t, mode, filters)
        if r is None:
            return
        cli.record_state(t, filters, r.in_sync, r.diff_count)
        self.result = r
        self._show()
        self.refresh_bindings()

    def _show(self) -> None:
        r = self.result
        self.clear_log()
        report.print_summary(r)
        if self.detail:
            report.print_detail(r)
        tip = cli.command_hint("diff", _targets_for_tip(self.target)) + ("" if self.mode == "size" else f" --{self.mode}")
        ui.info(f"\n[dim]명령어로는: {escape(tip)}[/]")

    def action_toggle_detail(self) -> None:
        self.detail = not self.detail
        self._show()

    @work
    async def action_csv(self) -> None:
        t = self.target
        name = f"rcm_{t.title.replace('/', '_').replace(' ↔ ', '_')}_{datetime.now():%Y%m%d-%H%M}.csv"
        path = await self.app.push_screen_wait(InputModal("저장할 CSV 파일 경로", str(Path.home() / "Desktop" / name)))
        if path:
            try:
                report.export_csv(self.result, Path(path))
            except OSError as e:
                self.notify(str(e), severity="error", title="저장하지 못했습니다")
                return
            self.notify(str(Path(path).resolve()), title="CSV 저장 완료")

    def action_sync(self) -> None:
        self.app.switch_screen(SyncScreen(self.target))

    @work(exclusive=True)
    async def action_rescan(self) -> None:
        await self._scan()


def _targets_for_tip(t: Target) -> list[str]:
    if t.pair:
        return [f"{t.pair.name}/{t.sub.replace(chr(92), '/')}" if t.sub else t.pair.name]
    return [t.a.path, t.b.path]


class SyncScreen(LogScreen):
    CRUMB = "맞추기"

    def __init__(self, target: Target | None = None) -> None:
        super().__init__()
        self.target = target

    def on_mount(self) -> None:
        self.start()

    @work(exclusive=True)
    async def start(self) -> None:
        if self.target is None:
            self.target = await pick_target(self.app, "맞추기")
            if self.target is None:
                self.app.pop_screen()
                return
        t = self.target
        self.clear_log()
        await self.run_blocking(lambda: cli.do_sync(t, cli.make_filters(t), confirm=self._confirm))
        ui.info(f"\n[dim]명령어로는: {escape(cli.command_hint('sync', _targets_for_tip(t)))}[/]")

    def _confirm(self, question: str) -> bool:
        """작업 스레드에서 불린다: 대화상자를 띄우고 답이 올 때까지 기다린다."""
        done, box = threading.Event(), {}

        def answered(value: bool | None) -> None:
            box["value"] = bool(value)
            done.set()

        self.app.call_from_thread(self.app.push_screen, ConfirmModal(question), answered)
        done.wait()
        return box["value"]


class HistoryScreen(LogScreen):
    CRUMB = "작업 기록"

    def on_mount(self) -> None:
        cli.print_history(50)


class DoctorScreen(LogScreen):
    CRUMB = "환경 점검"
    BINDINGS = [Binding("f", "fix", "고치기"), Binding("r", "recheck", "다시 점검")]

    def __init__(self) -> None:
        super().__init__()
        self.checks: list[doctor_.Check] = []
        self.busy = False

    def on_mount(self) -> None:
        self.action_recheck()

    def check_action(self, action: str, parameters) -> bool | None:
        if action == "fix":
            return not self.busy and any(c.fix for c in self.checks)
        if action == "recheck":
            return not self.busy
        return True

    @work(exclusive=True)
    async def action_recheck(self) -> None:
        self.busy = True
        self.refresh_bindings()
        self.clear_log()
        with ui.status("점검하는 중..."):
            self.checks = await self.run_blocking(doctor_.run_checks, config.load()) or []
        cli.print_checks(self.checks)
        fixable = sum(1 for c in self.checks if c.fix)
        if fixable:
            ui.info(f"\n[yellow]고칠 수 있는 항목이 {fixable}개 있습니다.[/] [dim]F 키로 고칩니다.[/]")
        self.busy = False
        self.refresh_bindings()

    @work(exclusive=True)
    async def action_fix(self) -> None:
        self.busy = True
        self.refresh_bindings()
        ui.info("")
        await self.run_blocking(cli.apply_fixes, self.checks)
        self.busy = False
        self.action_recheck()


class PairsScreen(BaseScreen):
    CRUMB = "페어 관리"
    BINDINGS = [
        Binding("a", "add", "추가"),
        Binding("e", "edit", "수정"),
        Binding("x", "remove", "삭제"),
    ]

    def body(self) -> ComposeResult:
        yield DataTable(id="pairs", cursor_type="row", zebra_stripes=True)
        yield Static("", id="pair-detail")
        with Horizontal(id="pairs-busy", classes="hidden"):
            yield LoadingIndicator()
            yield Label("확인하는 중...")

    def on_mount(self) -> None:
        table = self.query_one(DataTable)
        table.add_columns("이름", "로컬", "드라이브", "기준", "상태")
        self.reload()

    def reload(self, select: str | None = None) -> None:
        table = self.query_one(DataTable)
        table.clear()
        cfg, state = config.load(), config.load_state()
        for p in cfg.pairs.values():
            table.add_row(Text(p.name, "bold"), p.local, p.remote, MODE_LABEL[p.compare],
                          cli.pair_status(p.name, state), key=p.name)
        if select in cfg.pairs:
            table.move_cursor(row=list(cfg.pairs).index(select))
        self._update_detail()
        table.focus()

    def _selected(self) -> str | None:
        table = self.query_one(DataTable)
        if table.row_count == 0:
            return None
        return table.coordinate_to_cell_key(table.cursor_coordinate).row_key.value

    @on(DataTable.RowHighlighted)
    def _update_detail(self) -> None:
        name = self._selected()
        detail = self.query_one("#pair-detail", Static)
        if name is None:
            detail.update(Text.assemble(("등록된 페어가 없습니다. ", "dim"), ("A", f"bold {YELLOW}"), (" 키로 추가하세요.", "dim")))
            return
        p = config.load().pairs[name]
        detail.update(Text.assemble(("제외 패턴  ", "dim"), ", ".join(p.ignore) or "(없음)"))

    @on(DataTable.RowSelected)
    def _selected_row(self) -> None:
        self.action_edit()

    async def _busy(self, fn: Callable, *args):
        self.query_one("#pairs-busy").remove_class("hidden")
        try:
            return await asyncio.to_thread(fn, *args)
        except cli.HANDLED as e:
            self.notify(str(e), severity="error")
            return None
        finally:
            self.query_one("#pairs-busy").add_class("hidden")

    @work(exclusive=True)
    async def action_add(self) -> None:
        data = await self.app.push_screen_wait(PairForm())
        if data:
            pair = await self._busy(cli.add_pair, config.load(), data["name"], data["local"], data["remote"],
                                    data["compare"])
            if pair:
                if data["ignore"] != pair.ignore:
                    cfg = config.load()
                    cfg.pairs[pair.name].ignore = data["ignore"]
                    config.save(cfg)
                self.reload(select=pair.name)

    @work(exclusive=True)
    async def action_edit(self) -> None:
        name = self._selected()
        if name is None:
            return
        data = await self.app.push_screen_wait(PairForm(config.load().pairs[name]))
        if data:
            await self._busy(_apply_pair_edit, name, data)
            self.reload(select=data["name"])

    @work(exclusive=True)
    async def action_remove(self) -> None:
        name = self._selected()
        if name and await self.app.push_screen_wait(
                ConfirmModal(f"'{name}' 페어를 설정에서 지울까요?\n파일은 그대로 둡니다.", danger=True)):
            cli.remove_pair(config.load(), name)
            self.reload()


def _apply_pair_edit(old: str, data: dict) -> None:
    cfg = config.load()
    name = old
    if data["name"] != old:
        cli.rename_pair(cfg, old, data["name"])
        name = data["name"]
    pair = cfg.pairs[name]
    local, remote = parse_location(data["local"], cfg).path, parse_location(data["remote"], cfg).path
    moved = (local, remote) != (pair.local, pair.remote)
    pair.local, pair.remote, pair.compare, pair.ignore = local, remote, data["compare"], data["ignore"]
    config.save(cfg)
    if moved:
        config.drop_state(name)
    ui.ok(f"'{escape(name)}' 저장했습니다.")


# ── 앱 ──────────────────────────────────────────────────

class RcmApp(App):
    TITLE = "rcm"
    ENABLE_COMMAND_PALETTE = False
    CSS = """
    Screen { background: $background; }
    * {
        scrollbar-size-vertical: 1;
        scrollbar-background: $surface; scrollbar-background-hover: $surface; scrollbar-background-active: $surface;
        scrollbar-color: $primary 35%; scrollbar-color-hover: $primary 60%; scrollbar-color-active: $primary;
        scrollbar-corner-color: $surface;
    }
    .hidden { display: none; }

    TopBar { dock: top; height: 1; padding: 0 2; background: $panel; color: $foreground; }
    Footer { background: $panel; }

    /* 홈 */
    #home { align-vertical: middle; height: 1fr; }
    #home Center { height: auto; }
    /* rich-pixels는 자기 폭을 알려주지 않아 칸 수를 직접 준다 (drive_logo(26)) */
    #logo { width: 26; height: auto; margin-bottom: 1; }
    #title { width: auto; }
    #subtitle { width: auto; margin-top: 0; }
    #home-status { width: auto; margin: 1 0 1 0; padding: 0 2; background: $surface; }
    #menu {
        width: 58; height: auto; margin-top: 1; padding: 0 1;
        border: round $primary 60%; background: $surface;
    }
    #menu:focus { border: round $primary; }
    #menu > .option-list--option { padding: 0 1; }
    #menu > .option-list--option-highlighted { background: $primary 25%; text-style: none; }
    #menu:focus > .option-list--option-highlighted { background: $primary 35%; }

    /* 로그 화면 */
    #status-row { height: 1; margin: 1 2 0 2; }
    #status-row LoadingIndicator { width: 6; height: 1; min-height: 1; color: $accent; background: transparent; }
    #status-text { color: $accent; }
    #progress-area { height: auto; margin: 0 2; }
    .progress-row { height: 1; margin-top: 1; }
    .progress-row .desc { width: 24; color: $foreground; }
    .progress-row ProgressBar { width: 1fr; }
    .progress-row .amount { width: 22; content-align: right middle; color: $text-muted; }
    #log {
        margin: 1 2; padding: 0 1; height: 1fr; background: $surface;
        border: round $primary 40%; scrollbar-size-vertical: 1;
    }

    /* 페어 */
    #pairs { margin: 1 2 0 2; height: auto; max-height: 1fr; border: round $primary 40%; background: $surface; }
    #pairs:focus { border: round $primary; }
    #pair-detail { margin: 1 3; height: auto; }
    #pairs-busy { height: 1; margin: 0 3; }
    #pairs-busy LoadingIndicator { width: 6; height: 1; min-height: 1; background: transparent; color: $accent; }

    /* 대화상자 */
    ModalScreen { align: center middle; background: $background 70%; }
    .dialog {
        width: 72; max-width: 95%; height: auto; max-height: 90%;
        padding: 1 2; border: round $primary; background: $surface;
    }
    .dialog.narrow { width: 56; }
    .dialog.wide { width: 84; }
    .dialog.tall { height: 80%; }
    .dialog-title { text-style: bold; color: $primary; margin-bottom: 1; width: 100%; }
    .dialog-help { color: $text-muted; margin-top: 1; }
    .dialog OptionList { height: auto; max-height: 20; background: $surface; border: none; padding: 0; }
    .dialog.tall #folders { height: 1fr; max-height: 100%; }
    .dialog OptionList > .option-list--option-highlighted { background: $primary 30%; text-style: none; }
    #where { margin-bottom: 1; }
    #picker-loading { height: 1; }
    #picker-loading LoadingIndicator { width: 6; height: 1; min-height: 1; background: transparent; color: $accent; }
    #typed { margin-top: 1; }
    .field { color: $text-muted; margin-top: 1; }
    .with-button { height: auto; }
    .with-button Input { width: 1fr; }
    .with-button Button { min-width: 8; margin-left: 1; }
    .buttons { height: auto; margin-top: 1; align-horizontal: right; }
    .buttons Button { margin-left: 1; }
    """

    def __init__(self, notice: tuple[bool, str] | None = None) -> None:
        super().__init__()
        self._notice = notice  # 지난 업데이트 결과 (성공 여부, 알림)

    def on_mount(self) -> None:
        self.register_theme(THEME)
        self.theme = "rcm-drive"
        self._main_thread = threading.get_ident()
        ui.redirect(self._sink, status=self._status, progress=self._progress)
        self.push_screen(HomeScreen())
        if self._notice:
            done, message = self._notice
            self.notify(message, severity="information" if done else "warning", timeout=10)

    # ── ui.redirect() 연결: 작업 스레드에서 불려도 안전하게 ──
    def _on_main(self, fn: Callable, *args) -> None:
        if threading.get_ident() == self._main_thread:
            fn(*args)
        else:
            self.call_from_thread(fn, *args)

    def _log_screen(self) -> LogScreen | None:
        for screen in reversed(self.screen_stack):
            if isinstance(screen, ModalScreen):
                continue
            return screen if isinstance(screen, LogScreen) else None
        return None

    def _sink(self, renderable: RenderableType, is_err: bool) -> None:
        self._on_main(self._emit, renderable)

    def _emit(self, renderable: RenderableType) -> None:
        screen = self._log_screen()
        if screen is not None:
            screen.write_log(renderable)
        elif isinstance(renderable, Text) and renderable.plain.strip():
            plain = renderable.plain.strip()
            severity = "error" if plain.startswith("✘") else "warning" if plain.startswith("⚠") else "information"
            self.notify(plain.lstrip("✔⚠✘ "), severity=severity)

    def _status(self, msg: str | None) -> None:
        self._on_main(lambda: (s := self._log_screen()) and s.set_status(msg))

    def _progress(self, key: str, done: int, total: int | None, note: str | None = None) -> None:
        self._on_main(lambda: (s := self._log_screen()) and s.set_progress(key, done, total, note))


def run(notice: tuple[bool, str] | None = None) -> None:
    RcmApp(notice).run()
