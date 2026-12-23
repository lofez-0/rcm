"""같은 대상에 두 작업이 동시에 돌지 않도록 잠근다. 프로세스가 끝나면 OS가 자동으로 푼다."""

from __future__ import annotations

import msvcrt
from collections.abc import Iterator
from contextlib import contextmanager

from .config import home


class LockBusy(Exception):
    pass


@contextmanager
def target_lock(key: str) -> Iterator[None]:
    path = home() / "locks" / f"{key}.lock"
    path.parent.mkdir(exist_ok=True)
    f = open(path, "a+")
    f.seek(0)
    try:
        msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError:
        f.close()
        raise LockBusy(f"'{key}'에 다른 rcm 작업이 이미 실행 중입니다. 끝난 뒤 다시 시도하세요.") from None
    try:
        yield
    finally:
        f.seek(0)
        msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
        f.close()
