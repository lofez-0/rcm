"""환경 점검: rclone, 리모트 접속, WinFsp, 마운트, 예약 작업, 마운트 로그."""

from __future__ import annotations

import os
import re
import subprocess
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from . import rclone, winsys
from .config import Config, save
from .errors import explain
from .ui import human

_LOG_LINE_RE = re.compile(r"^(\d{4}/\d{2}/\d{2} \d{2}:\d{2}:\d{2}) (ERROR|CRITICAL)\s*: (.*)$")
LOG_TAIL_BYTES = 2_000_000


@dataclass
class Check:
    status: str  # ok | warn | fail | info
    title: str
    detail: str = ""
    hint: str = ""
    fix: Callable[[], bool] | None = None
    fix_label: str = ""


def run_checks(cfg: Config) -> list[Check]:
    try:
        checks = [Check("ok", "rclone", f"{rclone.version()}  ({rclone.exe()})")]
    except rclone.RcloneMissing as e:
        return [Check("fail", "rclone", str(e))]

    conf = rclone.config_file()
    checks.append(Check("ok" if Path(conf).exists() else "fail", "설정 파일", conf))

    remotes = rclone.remotes()
    if not remotes:
        checks.append(Check("fail", "리모트", "등록된 리모트가 없습니다.", hint="`rclone config`로 추가하세요."))
    with ThreadPoolExecutor(4) as pool:
        checks += list(pool.map(_check_remote, remotes.items()))

    winfsp = winsys.winfsp_dir()
    checks.append(Check("ok", "WinFsp", winfsp) if winfsp else Check(
        "warn", "WinFsp", "설치되어 있지 않습니다.",
        hint="드라이브 마운트에 필요합니다. `winget install WinFsp.WinFsp`로 설치하세요."))

    mounts = winsys.detect_mounts()
    if not mounts:
        checks.append(Check("info", "마운트", "설정된 rclone 마운트가 없습니다."))
    for m in mounts:
        checks += _check_mount(m)

    # 찾은 마운트를 경로 변환 설정에 반영한다.
    changed = not cfg.mounts_detected
    for m in mounts:
        if cfg.mounts.get(m.drive) != m.remote:
            cfg.mounts[m.drive] = m.remote
            changed = True
    cfg.mounts_detected = True
    if changed:
        save(cfg)
    if cfg.mounts:
        checks.append(Check("info", "경로 변환", ", ".join(f"{d}\\ → {r}" for d, r in cfg.mounts.items())))
    return checks


def _check_remote(item: tuple[str, str]) -> Check:
    name, kind = item
    title = f"리모트 {name}:"
    try:
        try:
            info = rclone.about(name + ":")
        except rclone.RcloneError as e:
            if "doesn't support about" not in e.stderr:
                raise
            rclone.run(["lsf", "--max-depth", "1", name + ":"], timeout=60)
            return Check("ok", title, f"{kind} · 접속 정상")
    except rclone.RcloneError as e:
        return Check("fail", title, str(e), hint=e.hint or "")
    except subprocess.TimeoutExpired:
        return Check("fail", title, "60초 안에 응답이 없습니다.", hint="인터넷 연결을 확인하세요.")
    total, used, free = info.get("total"), info.get("used"), info.get("free")
    if not total:
        return Check("ok", title, f"{kind} · 접속 정상")
    detail = f"{kind} · 사용 {human(used)} / 전체 {human(total)} · 남음 {human(free)}"
    if info.get("trashed"):
        detail += f" · 휴지통 {human(info['trashed'])}"
    return Check("ok", title, detail)


def _start_and_wait(m: winsys.MountInfo) -> bool:
    winsys.start_task(m.task_name)
    for _ in range(30):
        if os.path.exists(m.drive + "\\"):
            return True
        time.sleep(1)
    return False


def _check_mount(m: winsys.MountInfo) -> list[Check]:
    checks = []
    if os.path.exists(m.drive + "\\"):
        pid = f" (PID {m.pid})" if m.pid else ""
        checks.append(Check("ok", f"마운트 {m.drive}", f"{m.remote} 연결됨{pid}"))
    elif m.task_name:
        checks.append(Check("fail", f"마운트 {m.drive}", f"{m.remote} 마운트되어 있지 않습니다.",
                            hint="`rcm doctor --fix`로 예약 작업을 실행해 다시 마운트할 수 있습니다.",
                            fix=lambda: _start_and_wait(m), fix_label=f"예약 작업 '{m.task_name}' 실행"))
    else:
        checks.append(Check("fail", f"마운트 {m.drive}", f"{m.remote} 마운트되어 있지 않습니다."))

    if not m.task_name:
        checks.append(Check("warn", "자동 마운트", f"{m.drive}를 로그온 때 마운트하는 예약 작업이 없습니다."))
    elif m.uses_wrapper:
        checks.append(Check("ok", "자동 마운트", f"예약 작업 '{m.task_name}' · 네트워크 대기 후 마운트"))
    else:
        checks.append(Check("warn", "자동 마운트", f"예약 작업 '{m.task_name}'이 rclone을 바로 실행합니다.",
                            hint="로그온 직후 네트워크가 늦게 잡히면 마운트에 실패할 수 있습니다."))

    if m.log_file:
        checks.append(_check_log(Path(m.log_file)))
    return checks


def _check_log(path: Path) -> Check:
    if not path.exists():
        return Check("info", "마운트 로그", f"{path} 파일이 없습니다.")
    size = path.stat().st_size
    with open(path, "rb") as f:
        f.seek(max(0, size - LOG_TAIL_BYTES))
        text = f.read().decode("utf-8", errors="replace")
    since = datetime.now() - timedelta(hours=24)
    recent = []
    for line in text.splitlines():
        m = _LOG_LINE_RE.match(line)
        if m and datetime.strptime(m.group(1), "%Y/%m/%d %H:%M:%S") >= since:
            recent.append((m.group(1), m.group(3)))
    size_note = f"로그 크기 {human(size)}"
    if not recent:
        return Check("ok", "마운트 로그", f"최근 24시간 오류 없음 · {size_note}")
    when, last = recent[-1]
    return Check("warn", "마운트 로그",
                 f"최근 24시간 오류 {len(recent)}건 · {size_note}\n마지막({when}): {last[:200]}",
                 hint=explain(last) or "")
