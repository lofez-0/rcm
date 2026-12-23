"""드라이브의 "사본 만들기"로 확장자 뒤에 '의 사본'이 붙은 이름을 고친다.

'영상.mp4의 사본' → '영상의 사본.mp4'. 이름만 바꾸고 파일 내용은 건드리지 않는다.
"""

from __future__ import annotations

import os
import re
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace

from . import rclone
from .diff import DIFFER, DOC, EMPTY_A, EMPTY_B, SAME, DiffResult, Entry
from .paths import Location, Target

# 확장자에는 글자가 하나는 있어야 한다 ('버전 1.5의 사본'은 확장자가 아니다).
_COPY_RE = re.compile(
    r"^(?P<stem>.+?)(?P<ext>(?:\.tar)?\.(?=[0-9]*[a-z])[a-z0-9]{1,10})(?P<copy>(?:의 사본(?: ?\(\d+\))?)+)$",
    re.IGNORECASE)


@dataclass(frozen=True)
class Rename:
    old: str  # 표시·비교용 경로 (유니코드 NFC)
    new: str
    path_a: str | None  # A쪽 실제 경로. 그쪽에 없으면 None
    path_b: str | None


def fixed_path(path: str) -> str | None:
    """고친 경로. 고칠 필요가 없으면 None."""
    folder, slash, name = path.rpartition("/")
    m = _COPY_RE.match(unicodedata.normalize("NFC", name))
    return f"{folder}{slash}{m['stem']}{m['copy']}{m['ext']}" if m else None


def plan_renames(r: DiffResult) -> tuple[list[Entry], list[Rename], list[tuple[str, str]]]:
    """(이름을 고친 뒤의 항목들, 바꿀 이름, 건너뛸 파일과 이유)"""
    used_a, used_b = ({p.casefold() for p in paths} for paths in (r.paths_a, r.paths_b))
    renames: list[Rename] = []
    skipped: list[tuple[str, str]] = []
    kept: dict[str, Entry] = {}
    moved: list[Entry] = []
    for e in r.entries:
        new = None if e.cat in (DOC, EMPTY_A, EMPTY_B) else fixed_path(e.path)
        if new is None:
            kept[e.path] = e
            continue
        key = new.casefold()
        if e.path in r.dupes:
            skipped.append((e.path, "같은 이름이 2개 이상 있음"))
        elif (e.path_a is not None and key in used_a) or (e.path_b is not None and key in used_b):
            skipped.append((e.path, "바꿀 이름의 파일이 이미 있음"))
        else:
            if e.path_a is not None:
                used_a.add(key)
            if e.path_b is not None:
                used_b.add(key)
            renames.append(Rename(e.path, new, e.path_a, e.path_b))
            moved.append(replace(e, path=new, path_a=e.path_a and fixed_path(e.path_a),
                                 path_b=e.path_b and fixed_path(e.path_b)))
            continue
        kept[e.path] = e

    for e in moved:
        other = kept.get(e.path)
        kept[e.path] = _merge(e, other) if other else e  # 반대쪽에 이미 고친 이름으로 있던 파일
    return [kept[p] for p in sorted(kept)], renames, skipped


def _merge(e: Entry, other: Entry) -> Entry:
    a, b = (e, other) if e.path_a is not None else (other, e)
    same = a.size_a == b.size_b
    return Entry(path=e.path, cat=SAME if same else DIFFER, path_a=a.path_a, path_b=b.path_b, size_a=a.size_a,
                 size_b=b.size_b, mtime_a=a.mtime_a, mtime_b=b.mtime_b, reason="" if same else "크기 다름")


def _rename(loc: Location, old: str, new: str) -> None:
    src, dst = loc.join(old).path, loc.join(new).path
    if loc.is_remote:
        rclone.moveto(src, dst)
    else:
        os.rename(src, dst)  # Windows에서는 dst가 이미 있으면 실패하므로 덮어쓰지 않는다.


def _apply(rn: Rename, t: Target) -> str | None:
    """양쪽 이름을 바꾼다. 한쪽이 실패하면 되돌리고 이유를 돌려준다."""
    done: list[tuple[Location, str, str]] = []
    try:
        for loc, path in ((t.a, rn.path_a), (t.b, rn.path_b)):
            if path is not None:
                new = fixed_path(path)
                _rename(loc, path, new)
                done.append((loc, path, new))
    except (OSError, rclone.RcloneError) as e:
        reason = (e.strerror if isinstance(e, OSError) else None) or str(e)
        for loc, path, new in done:
            try:
                _rename(loc, new, path)
            except (OSError, rclone.RcloneError):
                reason += " · 반대쪽 이름을 되돌리지 못함"
        return f"이름을 바꾸지 못함: {reason}"
    return None


def apply_renames(renames: list[Rename], t: Target) -> list[tuple[Rename, str]]:
    """이름을 바꾸고, 실패한 것과 이유를 돌려준다."""
    with ThreadPoolExecutor(4) as pool:
        results = list(pool.map(lambda rn: _apply(rn, t), renames))
    return [(rn, reason) for rn, reason in zip(renames, results) if reason]


def unverified(renames: list[Rename], before: DiffResult, after: DiffResult) -> list[str]:
    """다시 읽은 목록에서 새 이름과 크기가 맞지 않는 파일."""
    old, new = {e.path: e for e in before.entries}, {e.path: e for e in after.entries}
    bad = []
    for rn in renames:
        was, now = old[rn.old], new.get(rn.new)
        gone = rn.old not in after.paths_a and rn.old not in after.paths_b
        if not gone or now is None or (rn.path_a is not None and now.size_a != was.size_a) \
                or (rn.path_b is not None and now.size_b != was.size_b):
            bad.append(rn.new)
    return bad
