"""설정(config.toml)과 상태(state.json) 파일."""

from __future__ import annotations

import json
import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

import tomli_w

COMPARE_MODES = ("size", "modtime", "hash")
DEFAULT_IGNORE = ["Thumbs.db", "desktop.ini", ".DS_Store", "~$*", "*.tmp", ".rcm-backup/**"]


def home() -> Path:
    """설정·로그·기록을 두는 폴더. 테스트에서는 RCM_HOME으로 바꾼다.

    AppData는 MSIX 앱(Claude 등)에서 실행하면 앱별로 가상화되어 다른 터미널과
    설정이 갈라지므로 사용자 폴더 아래에 둔다.
    """
    base = os.environ.get("RCM_HOME")
    path = Path(base) if base else Path.home() / ".rcm"
    path.mkdir(parents=True, exist_ok=True)
    return path


@dataclass
class Pair:
    name: str
    local: str
    remote: str
    ignore: list[str] = field(default_factory=lambda: list(DEFAULT_IGNORE))
    compare: str = "size"


@dataclass
class Config:
    pairs: dict[str, Pair] = field(default_factory=dict)
    # 마운트 드라이브 문자 → 리모트 (예: "G:" → "gdrive:")
    mounts: dict[str, str] = field(default_factory=dict)
    mounts_detected: bool = False
    auto_update: bool = True


def config_path() -> Path:
    return home() / "config.toml"


def load() -> Config:
    path = config_path()
    if not path.exists():
        return Config()
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    pairs = {
        name: Pair(
            name=name,
            local=p["local"],
            remote=p["remote"],
            ignore=list(p.get("ignore", DEFAULT_IGNORE)),
            compare=p.get("compare", "size"),
        )
        for name, p in data.get("pairs", {}).items()
    }
    settings = data.get("settings", {})
    return Config(
        pairs=pairs,
        mounts=dict(data.get("mounts", {})),
        mounts_detected=settings.get("mounts_detected", False),
        auto_update=settings.get("auto_update", True),
    )


def save(cfg: Config) -> None:
    data = {
        "settings": {"mounts_detected": cfg.mounts_detected, "auto_update": cfg.auto_update},
        "mounts": cfg.mounts,
        "pairs": {
            name: {"local": p.local, "remote": p.remote, "compare": p.compare, "ignore": p.ignore}
            for name, p in cfg.pairs.items()
        },
    }
    config_path().write_text(tomli_w.dumps(data), encoding="utf-8")


def _state_path() -> Path:
    return home() / "state.json"


def load_state() -> dict:
    path = _state_path()
    if not path.exists():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def update_state(key: str, **values) -> None:
    data = load_state()
    data.setdefault(key, {}).update(values)
    _state_path().write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def drop_state(key: str) -> None:
    data = load_state()
    if data.pop(key, None) is not None:
        _state_path().write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
