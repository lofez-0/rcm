"""화면 출력 공통 도구.

명령어 모드에서는 터미널에 바로 찍고, 전체 화면(TUI) 모드에서는 `redirect()`로
출력·진행 상황을 TUI 쪽 함수로 넘긴다. 다른 모듈은 항상 `ui.console`처럼 모듈
속성으로 접근하므로 바꿔 끼운 콘솔이 그대로 쓰인다.
"""

from __future__ import annotations

from collections.abc import Callable
from contextlib import contextmanager, nullcontext

from rich.console import Console, Group, RenderableType
from rich.markup import escape
from rich.progress import DownloadColumn, Task
from rich.prompt import Confirm
from rich.text import Text

console = Console()
# 진행 표시·경고는 stderr로 보내서 --json 출력과 섞이지 않게 한다.
err = Console(stderr=True)
state = {"verbose": False, "quiet": False, "tui": False}

# TUI가 채워 넣는 연결점
hooks: dict[str, Callable | None] = {"status": None, "progress": None}


class SinkConsole(Console):
    """print()를 화면에 찍지 않고 sink(renderable, is_err)로 넘기는 콘솔."""

    def __init__(self, sink: Callable[[RenderableType, bool], None], *, stderr: bool = False) -> None:
        super().__init__(stderr=stderr, force_terminal=True, width=120)
        self._sink = sink

    def print(self, *objects, sep: str = " ", end: str = "\n", style=None, **kwargs) -> None:  # noqa: ARG002
        if not objects:
            renderable: RenderableType = Text("")
        elif all(isinstance(o, str) for o in objects):
            renderable = Text.from_markup(sep.join(objects), style=style or "")
        elif len(objects) == 1:
            renderable = objects[0]
        else:
            renderable = Group(*(Text.from_markup(o) if isinstance(o, str) else o for o in objects))
        self._sink(renderable, self.stderr)


def redirect(sink: Callable[[RenderableType, bool], None], *, status=None, progress=None) -> None:
    """TUI 모드로 바꾼다: 모든 출력·상태·진행률을 넘겨받을 함수를 등록."""
    global console, err
    console = SinkConsole(sink)
    err = SinkConsole(sink, stderr=True)
    state["tui"] = True
    hooks.update(status=status, progress=progress)


def human(n: int | None) -> str:
    """바이트 수를 '1.2 GB' 형태로 바꾼다 (탐색기와 같은 1024 단위)."""
    if n is None or n < 0:
        return "-"
    value = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024:
            return f"{int(value)} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} TB"


def info(msg: str) -> None:
    if not state["quiet"]:
        console.print(msg)


def ok(msg: str) -> None:
    info(f"[green]✔[/] {msg}")


def warn(msg: str) -> None:
    err.print(f"[yellow]⚠[/] {msg}")


def fail(msg: str) -> None:
    err.print(f"[red]✘[/] {msg}")


def debug(msg: str) -> None:
    if state["verbose"]:
        err.print(f"[dim]{escape(msg)}[/]")


def clear() -> None:
    """화면과 스크롤 기록을 지워 새로 그린 것처럼 만든다. 터미널이 아니면 아무것도 안 한다."""
    if state["tui"] or not console.is_terminal or console.is_dumb_terminal:
        return
    console.clear()
    console.file.write("\x1b[3J")  # 스크롤 기록까지 지운다 (Windows Terminal 등)
    console.file.flush()


@contextmanager
def _hooked_status(msg: str):
    hooks["status"](msg)
    try:
        yield
    finally:
        hooks["status"](None)


def status(msg: str):
    if hooks["status"]:
        return _hooked_status(msg)
    return nullcontext() if state["quiet"] or state["tui"] else err.status(msg)


class AmountColumn(DownloadColumn):
    """처리한 용량. 작업에 note가 있으면 용량 대신 그 글을 보여준다."""

    def __init__(self) -> None:
        super().__init__(binary_units=True)

    def render(self, task: Task) -> Text:
        note = task.fields.get("note")
        return super().render(task) if note is None else Text(note, style="progress.download")


def progress(key: str, completed: int, total: int | None, note: str | None = None) -> None:
    """진행률을 TUI에 알린다 (명령어 모드에서는 rich Progress가 따로 그린다).

    용량으로 셀 수 없는 작업은 note에 용량 대신 보여줄 글을 넣는다.
    """
    if hooks["progress"]:
        hooks["progress"](key, completed, total, note)


def confirm(question: str, default: bool = False) -> bool:
    return Confirm.ask(question, default=default, console=console)
