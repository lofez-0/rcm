"""맞추기 작업 기록 (history.jsonl, 한 줄에 한 작업)."""

from __future__ import annotations

import json

from .config import home


def _path():
    return home() / "history.jsonl"


def append(record: dict) -> None:
    with open(_path(), "a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")


def load(limit: int) -> list[dict]:
    path = _path()
    if not path.exists():
        return []
    lines = path.read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines[-limit:] if line.strip()]
