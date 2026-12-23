"""Windows 전용 조회: rclone 마운트 프로세스, 예약 작업, WinFsp."""

from __future__ import annotations

import json
import re
import subprocess
import winreg
from dataclasses import dataclass
from pathlib import Path

from . import ui

# 명령줄(`mount gdrive: G:`)과 PowerShell 배열(`'mount', 'gdrive:', 'G:'`) 모두에서 찾는다.
_MOUNT_RE = re.compile(r"""\bmount['"]?\s*,?\s*['"]?([^\s'",]+:[^\s'",]*)['"]?\s*,?\s*['"]?([A-Za-z]:)(?![\\/\w])""")
_LOG_RE = re.compile(r"""--log-file['"]?\s*,?\s*['"]?([A-Za-z]:\\[^'"\r\n]+?\.log)""")
_LOG_VAR_RE = re.compile(r"""\$log\s*=\s*['"]([^'"]+\.log)['"]""")
_PS1_RE = re.compile(r"""-File\s+['"]?([^'"]+?\.ps1)""", re.IGNORECASE)


@dataclass
class MountInfo:
    drive: str
    remote: str
    pid: int | None = None
    log_file: str | None = None
    task_name: str | None = None
    task_state: str | None = None
    uses_wrapper: bool = False


def powershell_json(script: str, timeout: int = 60) -> list[dict]:
    command = (
        "[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding $false; "
        f"@({script}) | ConvertTo-Json -Depth 4 -Compress"
    )
    ui.debug(f"$ powershell {script}")
    proc = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", command],
        capture_output=True, encoding="utf-8", errors="replace", timeout=timeout,
    )
    out = proc.stdout.strip().lstrip("﻿")
    if not out:
        return []
    data = json.loads(out)
    return data if isinstance(data, list) else [data]


def _parse_mount(text: str) -> tuple[str, str] | None:
    m = _MOUNT_RE.search(text)
    return (m.group(1), m.group(2).upper()) if m else None


def _parse_log(text: str) -> str | None:
    m = _LOG_RE.search(text) or _LOG_VAR_RE.search(text)
    return m.group(1) if m else None


def _mount_processes() -> list[MountInfo]:
    rows = powershell_json(
        "Get-CimInstance Win32_Process -Filter \"Name='rclone.exe'\" | Select-Object ProcessId, CommandLine"
    )
    result = []
    for row in rows:
        cmdline = row.get("CommandLine") or ""
        found = _parse_mount(cmdline)
        if found:
            result.append(MountInfo(drive=found[1], remote=found[0], pid=row.get("ProcessId"),
                                    log_file=_parse_log(cmdline)))
    return result


def _mount_tasks() -> list[MountInfo]:
    rows = powershell_json(
        "Get-ScheduledTask -TaskPath '\\' | ForEach-Object { "
        "$t = $_; $a = ($t.Actions | ForEach-Object { \"$($_.Execute) $($_.Arguments)\" }) -join ' ; '; "
        "if ($a -match 'rclone|\\.ps1') { [pscustomobject]@{ Name = $t.TaskName; State = \"$($t.State)\"; Action = $a } } }"
    )
    result = []
    for row in rows:
        text = row.get("Action") or ""
        script = ""
        m = _PS1_RE.search(text)
        if m and Path(m.group(1)).exists():
            script = Path(m.group(1)).read_text(encoding="utf-8-sig", errors="replace")
        found = _parse_mount(text) or _parse_mount(script)
        if not found or "rclone" not in (text + script).lower():
            continue
        result.append(MountInfo(
            drive=found[1], remote=found[0], log_file=_parse_log(text) or _parse_log(script),
            task_name=row.get("Name"), task_state=row.get("State"),
            uses_wrapper="GetHostAddresses" in script,
        ))
    return result


def detect_mounts() -> list[MountInfo]:
    """실행 중인 마운트와 예약 작업을 드라이브 문자 기준으로 합친다."""
    merged: dict[str, MountInfo] = {}
    for info in _mount_tasks():
        merged[info.drive] = info
    for proc in _mount_processes():
        info = merged.setdefault(proc.drive, proc)
        info.pid = proc.pid
        info.log_file = info.log_file or proc.log_file
    return sorted(merged.values(), key=lambda m: m.drive)


def start_task(name: str) -> None:
    quoted = name.replace("'", "''")
    subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", f"Start-ScheduledTask -TaskName '{quoted}'"],
        capture_output=True, timeout=60, check=True,
    )


def winfsp_dir() -> str | None:
    for key in (r"SOFTWARE\WOW6432Node\WinFsp", r"SOFTWARE\WinFsp"):
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, key) as k:
                return winreg.QueryValueEx(k, "InstallDir")[0]
        except OSError:
            continue
    return None
