"""두 위치를 비교해서 파일마다 분류한다."""

from __future__ import annotations

import fnmatch
import re
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from rich.progress import BarColumn, Progress, TextColumn, TimeRemainingColumn

from . import rclone, ui
from .paths import Location, Target

SAME, ONLY_A, ONLY_B, DIFFER, EMPTY_A, EMPTY_B, DOC = (
    "same", "only_a", "only_b", "differ", "empty_a", "empty_b", "doc",
)
ORDER = [ONLY_A, ONLY_B, DIFFER, EMPTY_A, EMPTY_B, DOC, SAME]
MODE_LABEL = {"size": "크기", "modtime": "크기 + 수정 시각", "hash": "크기 + 내용 해시(MD5)"}
MODTIME_TOLERANCE = timedelta(seconds=1)

_SIZE_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([KMGT]?)i?B?\s*$", re.IGNORECASE)
_AGE_RE = re.compile(r"^\s*(\d+)\s*([mhdw])\s*$", re.IGNORECASE)


def parse_size(text: str) -> int:
    """'100M', '1.5G' → 바이트 (1024 단위)."""
    m = _SIZE_RE.match(text)
    if not m:
        raise ValueError(f"크기 형식이 아닙니다: {text} (예: 100M, 1.5G)")
    power = " KMGT".index(m.group(2).upper() or " ")
    return int(float(m.group(1)) * 1024**power)


def parse_age(text: str) -> timedelta:
    """'30m', '12h', '7d', '2w' → 기간."""
    m = _AGE_RE.match(text)
    if not m:
        raise ValueError(f"기간 형식이 아닙니다: {text} (예: 12h, 7d)")
    unit = {"m": "minutes", "h": "hours", "d": "days", "w": "weeks"}[m.group(2).lower()]
    return timedelta(**{unit: int(m.group(1))})


@dataclass
class Filters:
    exclude: list[str] = field(default_factory=list)  # rclone --exclude로 넘긴다
    include: list[str] = field(default_factory=list)  # 대소문자 무시, 파이썬에서 검사
    min_size: int | None = None
    newer_than: timedelta | None = None

    def rclone_flags(self) -> list[str]:
        flags = ["--ignore-case"]
        for pattern in self.exclude:
            flags += ["--exclude", pattern]
        return flags

    @property
    def narrowing(self) -> bool:
        return bool(self.include or self.min_size or self.newer_than)

    def accepts(self, path: str, size: int, mtime: datetime | None) -> bool:
        if self.include:
            lowered = path.lower()
            name = lowered.rsplit("/", 1)[-1]
            if not any(fnmatch.fnmatchcase(lowered if "/" in p else name, p.lower()) for p in self.include):
                return False
        if self.min_size is not None and size < self.min_size:
            return False
        if self.newer_than is not None:
            if mtime is None or mtime < datetime.now(timezone.utc) - self.newer_than:
                return False
        return True


@dataclass
class Entry:
    path: str  # 표시·비교용 (유니코드 NFC)
    cat: str
    path_a: str | None = None  # A쪽 실제 경로
    path_b: str | None = None
    size_a: int | None = None
    size_b: int | None = None
    mtime_a: datetime | None = None
    mtime_b: datetime | None = None
    reason: str = ""

    @property
    def is_dir(self) -> bool:
        return self.cat in (EMPTY_A, EMPTY_B)

    @property
    def bytes(self) -> int:
        size = self.size_a if self.size_a is not None else self.size_b
        return max(size or 0, 0)

    @property
    def group(self) -> str:
        parts = self.path.split("/")
        folders = parts if self.is_dir else parts[:-1]
        return "/".join(folders[:2]) or "(최상위)"


@dataclass
class DiffResult:
    target: Target
    mode: str
    entries: list[Entry]
    warnings: list[str]
    created: datetime
    # 조건으로 거르기 전의 모든 파일 경로와, 한쪽에 두 개 이상 있는 경로
    paths_a: set[str] = field(default_factory=set)
    paths_b: set[str] = field(default_factory=set)
    dupes: set[str] = field(default_factory=set)

    def of(self, cat: str) -> list[Entry]:
        return [e for e in self.entries if e.cat == cat]

    def count(self, cat: str) -> int:
        return sum(1 for e in self.entries if e.cat == cat)

    def bytes(self, cat: str) -> int:
        return sum(e.bytes for e in self.entries if e.cat == cat)

    @property
    def diff_count(self) -> int:
        return sum(1 for e in self.entries if e.cat not in (SAME, DOC))

    @property
    def in_sync(self) -> bool:
        return self.diff_count == 0

    def cat_label(self, cat: str) -> str:
        la, lb = self.target.label_a, self.target.label_b
        return {
            ONLY_A: f"{la}에만 있음",
            ONLY_B: f"{lb}에만 있음",
            DIFFER: "내용 다름",
            EMPTY_A: f"빈 폴더 ({la}에만)",
            EMPTY_B: f"빈 폴더 ({lb}에만)",
            DOC: "Google 문서 (비교 제외)",
            SAME: "같음",
        }[cat]


def _parse_time(text: str | None) -> datetime | None:
    if not text:
        return None
    # rclone은 소수점 아래 9자리까지 주므로 6자리로 자른다.
    text = re.sub(r"(\.\d{6})\d+", r"\1", text).replace("Z", "+00:00")
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def _index(items: list[dict] | None, label: str,
           warnings: list[str]) -> tuple[dict[str, dict], dict[str, str], list[str]]:
    files: dict[str, dict] = {}
    dirs: dict[str, str] = {}
    dupes: list[str] = []
    for item in items or []:
        key = unicodedata.normalize("NFC", item["Path"])
        if item.get("IsDir"):
            dirs[key] = item["Path"]
        elif key in files:
            dupes.append(key)
        else:
            files[key] = item
    if dupes:
        shown = ", ".join(dupes[:3]) + (f" 외 {len(dupes) - 3}개" if len(dupes) > 3 else "")
        warnings.append(f"{label}에 같은 이름의 파일이 2개 이상 있습니다 (첫 번째 것만 비교): {shown}")
    return files, dirs, dupes


def _empty_leaf_dirs(dirs_x: dict[str, str], files_x: dict[str, dict], dirs_y: dict[str, str]) -> list[str]:
    """x쪽에만 있고 안에 파일도 하위 폴더도 없는 폴더."""
    has_content = set()
    for path in [*files_x, *dirs_x]:
        parts = path.split("/")
        for i in range(1, len(parts)):
            has_content.add("/".join(parts[:i]))
    return sorted(d for d in dirs_x if d not in dirs_y and d not in has_content)


def scan(t: Target, mode: str, filters: Filters) -> DiffResult:
    warnings: list[str] = []
    flags = filters.rclone_flags()
    with ui.status("양쪽 목록을 읽는 중..."):
        with ThreadPoolExecutor(2) as pool:
            fa = pool.submit(rclone.lsjson, t.a.path, is_remote=t.a.is_remote, flags=flags)
            fb = pool.submit(rclone.lsjson, t.b.path, is_remote=t.b.is_remote, flags=flags)
            items_a, items_b = fa.result(), fb.result()
    for items, loc in ((items_a, t.a), (items_b, t.b)):
        if items is None:
            warnings.append(f"{loc.path} 폴더가 없어서 빈 폴더로 보고 비교했습니다.")

    files_a, dirs_a, dupes_a = _index(items_a, t.label_a, warnings)
    files_b, dirs_b, dupes_b = _index(items_b, t.label_b, warnings)

    entries: list[Entry] = []
    for key in sorted(files_a.keys() | files_b.keys()):
        ia, ib = files_a.get(key), files_b.get(key)
        e = Entry(
            path=key, cat=SAME,
            path_a=ia["Path"] if ia else None, path_b=ib["Path"] if ib else None,
            size_a=ia["Size"] if ia else None, size_b=ib["Size"] if ib else None,
            mtime_a=_parse_time(ia.get("ModTime")) if ia else None,
            mtime_b=_parse_time(ib.get("ModTime")) if ib else None,
        )
        mtimes = [m for m in (e.mtime_a, e.mtime_b) if m]
        if not filters.accepts(key, max(e.size_a or 0, e.size_b or 0), max(mtimes) if mtimes else None):
            continue
        if (e.size_a is not None and e.size_a < 0) or (e.size_b is not None and e.size_b < 0):
            e.cat = DOC
        elif ib is None:
            e.cat = ONLY_A
        elif ia is None:
            e.cat = ONLY_B
        elif e.size_a != e.size_b:
            e.cat, e.reason = DIFFER, "크기 다름"
        elif mode == "modtime" and e.mtime_a and e.mtime_b and abs(e.mtime_a - e.mtime_b) > MODTIME_TOLERANCE:
            e.cat, e.reason = DIFFER, "수정 시각 다름"
        entries.append(e)

    # 파일 조건으로 걸러 볼 때는 빈 폴더 차이가 의미 없으므로 뺀다.
    if not filters.narrowing:
        entries += [Entry(path=d, cat=EMPTY_A, path_a=dirs_a[d]) for d in _empty_leaf_dirs(dirs_a, files_a, dirs_b)]
        entries += [Entry(path=d, cat=EMPTY_B, path_b=dirs_b[d]) for d in _empty_leaf_dirs(dirs_b, files_b, dirs_a)]

    if mode == "hash":
        _compare_hashes(t, [e for e in entries if e.cat == SAME], flags, warnings)

    return DiffResult(target=t, mode=mode, entries=entries, warnings=warnings, created=datetime.now(),
                      paths_a=set(files_a), paths_b=set(files_b), dupes={*dupes_a, *dupes_b})


def _compare_hashes(t: Target, same: list[Entry], flags: list[str], warnings: list[str]) -> None:
    if not same:
        return
    columns = (TextColumn("{task.description}"), BarColumn(), ui.AmountColumn(), TimeRemainingColumn())
    with Progress(*columns, console=ui.err, disable=ui.state["quiet"] or ui.state["tui"]) as progress:

        def side(loc: Location, attr: str, label: str) -> dict[str, str]:
            if loc.is_remote:
                # Drive 같은 리모트는 해시를 메타데이터로 갖고 있어 목록만 읽으면 된다.
                # 처리한 용량이 없으므로 읽은 파일 수를 보여준다.
                desc = f"{label} 해시 읽는 중"
                task = progress.add_task(desc, total=None, note="")
                ui.progress(desc, 0, None)
                items = rclone.lsjson(loc.path, is_remote=True, flags=flags, hashes=True, files_only=True) or []
                note = f"파일 {len(items):,}개"
                progress.update(task, total=1, completed=1, note=note)
                ui.progress(desc, 1, 1, note)
                return {unicodedata.normalize("NFC", it["Path"]): (it.get("Hashes") or {}).get("md5", "")
                        for it in items}
            sizes = {getattr(e, attr): e.bytes for e in same}
            desc, total = f"{label} 해시 계산 중", sum(sizes.values())
            task = progress.add_task(desc, total=total)
            done = [0]
            ui.progress(desc, 0, total)

            def on_file(p: str) -> None:
                done[0] += sizes.get(p, 0)
                progress.advance(task, sizes.get(p, 0))
                ui.progress(desc, done[0], total)

            got = rclone.md5sum(loc.path, list(sizes), on_file=on_file)
            return {unicodedata.normalize("NFC", k): v for k, v in got.items()}

        with ThreadPoolExecutor(2) as pool:
            fa = pool.submit(side, t.a, "path_a", t.label_a)
            fb = pool.submit(side, t.b, "path_b", t.label_b)
            hashes_a, hashes_b = fa.result(), fb.result()

    missing = 0
    for e in same:
        ha, hb = hashes_a.get(e.path, ""), hashes_b.get(e.path, "")
        if not ha or not hb:
            missing += 1
        elif ha.lower() != hb.lower():
            e.cat, e.reason = DIFFER, "내용(해시) 다름"
    if missing:
        warnings.append(f"해시를 구하지 못한 파일 {missing}개는 크기로만 비교했습니다.")
