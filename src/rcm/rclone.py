"""rclone 실행과 출력 해석. 실제 전송·비교는 모두 rclone이 한다."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import threading
from collections.abc import Callable, Iterable
from functools import lru_cache
from pathlib import Path

from . import ui
from .errors import explain


class RcloneMissing(Exception):
    pass


class RcloneError(Exception):
    def __init__(self, args: list[str], stderr: str):
        self.command = args
        self.stderr = stderr.strip()
        super().__init__(_last_message(self.stderr) or "rclone 실행에 실패했습니다.")

    @property
    def hint(self) -> str | None:
        return explain(self.stderr)


def _last_message(stderr: str) -> str:
    lines = [line for line in stderr.splitlines() if line.strip()]
    for line in reversed(lines):
        if "ERROR" in line or "CRITICAL" in line or "Failed" in line:
            return line
    return lines[-1] if lines else ""


@lru_cache(maxsize=1)
def exe() -> str:
    path = shutil.which("rclone")
    if not path:
        raise RcloneMissing("rclone을 찾을 수 없습니다. `winget install Rclone.Rclone`으로 설치하세요.")
    return path


def run(args: list[str], *, timeout: float | None = None, check: bool = True) -> subprocess.CompletedProcess[str]:
    ui.debug("$ rclone " + subprocess.list2cmdline(args))
    proc = subprocess.run(
        [exe(), *args], capture_output=True, encoding="utf-8", errors="replace", timeout=timeout
    )
    if check and proc.returncode != 0:
        raise RcloneError(args, proc.stderr)
    return proc


def version() -> str:
    return run(["version"]).stdout.splitlines()[0].strip()


def config_file() -> str:
    lines = run(["config", "file"]).stdout.strip().splitlines()
    return lines[-1].strip() if lines else ""


@lru_cache(maxsize=1)
def remotes() -> dict[str, str]:
    """리모트 이름 → 종류 (예: {"gdrive": "drive"})."""
    result = {}
    for line in run(["listremotes", "--long"]).stdout.splitlines():
        name, _, kind = line.partition(":")
        if name.strip():
            result[name.strip()] = kind.strip()
    return result


def remote_name(path: str) -> str:
    return path.split(":", 1)[0]


def about(path: str) -> dict:
    return json.loads(run(["about", remote_name(path) + ":", "--json"], timeout=60).stdout)


def _files_from(paths: Iterable[str]) -> str:
    fd, name = tempfile.mkstemp(prefix="rcm-", suffix=".txt")
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
        for p in paths:
            f.write(p + "\n")
    return name


def lsjson(path: str, *, is_remote: bool, flags: Iterable[str] = (), hashes: bool = False,
           files_only: bool = False) -> list[dict] | None:
    """재귀 목록. 폴더가 없으면 None."""
    args = ["lsjson", "-R", "--no-mimetype", path, *flags]
    if is_remote:
        args.append("--fast-list")
    if hashes:
        args += ["--hash", "--hash-type", "md5"]
    if files_only:
        args.append("--files-only")
    try:
        return json.loads(run(args).stdout or "[]")
    except RcloneError as e:
        if "directory not found" in e.stderr:
            return None
        raise


def _drain(stream, sink: list[str]) -> threading.Thread:
    thread = threading.Thread(target=lambda: sink.append(stream.read()), daemon=True)
    thread.start()
    return thread


def md5sum(path: str, files: list[str], on_file: Callable[[str], None] | None = None) -> dict[str, str]:
    """files(상대 경로)의 MD5. 파일마다 on_file(경로)을 부른다."""
    if not files:
        return {}
    list_file = _files_from(files)
    args = ["md5sum", path, "--files-from", list_file]
    ui.debug("$ rclone " + subprocess.list2cmdline(args))
    result: dict[str, str] = {}
    try:
        proc = subprocess.Popen([exe(), *args], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                encoding="utf-8", errors="replace")
        stderr: list[str] = []
        reader = _drain(proc.stderr, stderr)
        for line in proc.stdout:
            line = line.rstrip("\r\n")
            # 형식: "<32자 해시>  <경로>"
            if len(line) < 35:
                continue
            name = line[34:]
            result[name] = line[:32].strip()
            if on_file:
                on_file(name)
        proc.wait()
        reader.join()
        if proc.returncode != 0:
            raise RcloneError(args, "".join(stderr))
    finally:
        os.unlink(list_file)
    return result


def copy_files(src: str, dst: str, files: list[str], *, log_path: Path,
               on_stats: Callable[[dict], None] | None = None) -> tuple[int, list[tuple[str, str]], dict]:
    """목록에 있는 파일만 복사한다. 이미 있는 파일은 덮어쓰지 않는다.

    반환: (종료 코드, [(파일, 오류 메시지)], 마지막 통계)
    """
    list_file = _files_from(files)
    args = ["copy", src, dst, "--files-from", list_file, "--ignore-existing", "--no-traverse",
            "--use-json-log", "--log-level", "INFO", "--stats", "1s"]
    ui.debug("$ rclone " + subprocess.list2cmdline(args))
    errors: list[tuple[str, str]] = []
    stats: dict = {}
    try:
        proc = subprocess.Popen([exe(), *args], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                                encoding="utf-8", errors="replace")
        with open(log_path, "w", encoding="utf-8") as log:
            for line in proc.stderr:
                log.write(line)
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if "stats" in obj:
                    stats = obj["stats"]
                    if on_stats:
                        on_stats(stats)
                if obj.get("level") in ("error", "critical"):
                    errors.append((obj.get("object", ""), obj.get("msg", "").strip()))
        proc.wait()
    finally:
        os.unlink(list_file)
    return proc.returncode, errors, stats


def moveto(src: str, dst: str) -> None:
    """파일 이름을 바꾼다. dst가 이미 있으면 덮어쓰지 않는다."""
    run(["moveto", src, dst, "--ignore-existing"])


def mkdir(path: str) -> None:
    run(["mkdir", path])
