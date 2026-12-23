"""경로 해석: 로컬 경로, 리모트 경로, 마운트 드라이브(G:) → 리모트 변환, 비교 대상."""

from __future__ import annotations

import hashlib
import os
import re
from dataclasses import dataclass

from . import rclone
from .config import Config, Pair, save

_DRIVE_RE = re.compile(r"^([A-Za-z]:)(?:[\\/]|$)")
_REMOTE_RE = re.compile(r"^([^:\\/]+):(.*)$")


class TargetError(Exception):
    pass


@dataclass(frozen=True)
class Location:
    path: str
    is_remote: bool

    def join(self, sub: str) -> Location:
        sub = sub.strip("\\/")
        if not sub:
            return self
        if self.is_remote:
            return Location(_join_remote(self.path, sub), True)
        return Location(os.path.join(self.path, sub.replace("/", "\\")), False)


def _join_remote(base: str, rest: str) -> str:
    rest = rest.replace("\\", "/").strip("/")
    if not rest:
        return base
    return base + ("" if base.endswith((":", "/")) else "/") + rest


def _local(path: str) -> Location:
    path = os.path.abspath(os.path.expanduser(path))
    if len(path) > 3:
        path = path.rstrip("\\")
    return Location(path, False)


def ensure_mounts(cfg: Config) -> dict[str, str]:
    """마운트 매핑이 아직 없으면 한 번만 자동으로 찾아 저장한다."""
    if not cfg.mounts_detected:
        from .winsys import detect_mounts

        for m in detect_mounts():
            cfg.mounts.setdefault(m.drive, m.remote)
        cfg.mounts_detected = True
        save(cfg)
    return cfg.mounts


def parse_location(raw: str, cfg: Config) -> Location:
    s = raw.strip().strip("\"'").strip()
    m = _DRIVE_RE.match(s)
    if m:
        drive = m.group(1).upper()
        mounts = cfg.mounts if drive in cfg.mounts else ensure_mounts(cfg)
        if drive in mounts:
            # 마운트를 거치지 않고 rclone이 리모트에 직접 접근하게 한다.
            return Location(_join_remote(mounts[drive], s[2:]), True)
        return _local(s + "\\" if len(s) == 2 else s)
    m = _REMOTE_RE.match(s)
    if m and m.group(1) in rclone.remotes():
        return Location(_join_remote(m.group(1) + ":", m.group(2)), True)
    return _local(s)


def mount_drive_for(loc: Location, cfg: Config) -> str | None:
    """리모트 경로가 마운트된 드라이브 안에 있으면 그 드라이브 문자."""
    if not loc.is_remote:
        return None
    for drive, remote in cfg.mounts.items():
        if loc.path == remote or loc.path.startswith(remote if remote.endswith((":", "/")) else remote + "/"):
            return drive
    return None


@dataclass
class Target:
    a: Location
    b: Location
    label_a: str
    label_b: str
    key: str
    pair: Pair | None = None
    sub: str = ""

    @property
    def title(self) -> str:
        if self.pair:
            return f"{self.pair.name}/{self.sub}" if self.sub else self.pair.name
        return f"{_last_part(self.a)} ↔ {_last_part(self.b)}"


def _last_part(loc: Location) -> str:
    """경로의 마지막 폴더 이름 (리모트 루트면 'gdrive:')."""
    rest = loc.path.split(":", 1)[1] if loc.is_remote else loc.path
    name = re.split(r"[\\/]", rest.rstrip("\\/"))[-1]
    return name if name and not name.endswith(":") else loc.path


def _labels(a: Location, b: Location) -> tuple[str, str]:
    la = "드라이브" if a.is_remote else "로컬"
    lb = "드라이브" if b.is_remote else "로컬"
    return ("A", "B") if la == lb else (la, lb)


def resolve_target(args: list[str], cfg: Config) -> Target:
    """`페어[/하위폴더]` 하나 또는 경로 두 개를 비교 대상으로 바꾼다."""
    if len(args) == 1:
        name, _, sub = re.sub(r"[\\/]", "/", args[0].strip()).partition("/")
        pair = cfg.pairs.get(name)
        if pair is None:
            raise TargetError(
                f"'{name}' 페어가 없습니다. `rcm pair list`로 확인하거나 비교할 경로 두 개를 넣으세요."
            )
        a = parse_location(pair.local, cfg).join(sub)
        b = parse_location(pair.remote, cfg).join(sub)
        la, lb = _labels(a, b)
        return Target(a, b, la, lb, key=name, pair=pair, sub=sub.strip("/"))
    if len(args) == 2:
        a, b = (parse_location(x, cfg) for x in args)
        la, lb = _labels(a, b)
        key = "adhoc-" + hashlib.sha1(f"{a.path}|{b.path}".encode()).hexdigest()[:10]
        return Target(a, b, la, lb, key=key)
    raise TargetError("페어 이름 하나 또는 비교할 경로 두 개를 넣으세요.")
