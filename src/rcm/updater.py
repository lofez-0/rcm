"""rcm이 끝나기를 기다렸다가 새 버전으로 바꾼다.

rcm과 따로 실행되고 자기 자신도 교체 대상이므로 표준 라이브러리만 쓴다.
update.py가 이 파일을 설정 폴더로 복사해 실행한다.
"""

import json
import os
import subprocess
import sys
import time

WAIT_SECONDS = 600
ATTEMPTS = 3
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def in_use(path: str) -> bool:
    """실행 중인 프로그램 파일은 쓰기용으로 열 수 없다."""
    try:
        with open(path, "r+b"):
            return False
    except FileNotFoundError:
        return False
    except OSError:
        return True


def wait_until_free(paths: list, seconds: float = WAIT_SECONDS) -> bool:
    deadline = time.monotonic() + seconds
    while any(in_use(p) for p in paths):
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.5)
    return True


def installed_version(exe: str) -> str:
    try:
        proc = subprocess.run([exe, "--version"], stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8",
                              errors="replace", timeout=60, creationflags=NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return proc.stdout.strip().removeprefix("rcm ") if proc.returncode == 0 else ""


def install(job: dict) -> dict:
    env = os.environ | {"UV_TOOL_DIR": job["tool_dir"], "UV_TOOL_BIN_DIR": os.path.dirname(job["exe"])}
    message = ""
    for attempt in range(ATTEMPTS):
        if attempt:
            time.sleep(3)
        if not wait_until_free([job["exe"], job["python"]]):
            return {"status": "busy"}
        try:
            proc = subprocess.run([job["uv"], "tool", "install", "--force", "--no-config", job["source"]], env=env,
                                  stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8", errors="replace",
                                  timeout=600, creationflags=NO_WINDOW)
        except (OSError, subprocess.TimeoutExpired) as e:
            message = str(e)
            continue
        if proc.returncode == 0 and installed_version(job["exe"]) == job["version"]:
            return {"status": "ok", "version": job["version"]}
        lines = proc.stderr.strip().splitlines()
        message = lines[-1].strip() if lines else f"uv 종료 코드 {proc.returncode}"
    return {"status": "failed", "message": message[:300]}


def main() -> None:
    job = json.loads(sys.argv[1])
    result = install(job)
    try:
        with open(job["state"], encoding="utf-8") as f:
            state = json.load(f)
    except (OSError, ValueError):
        state = {}
    state["result"] = result
    with open(job["state"], "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


if __name__ == "__main__":
    main()
