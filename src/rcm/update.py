"""새 버전 확인과 자동 업데이트.

실행 중인 프로그램 파일은 Windows에서 바꿀 수 없으므로, 실제 교체는 rcm이 끝난 뒤
별도 프로세스(updater.py)가 한다. uv로 설치한 rcm에서만 동작한다.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import threading
import tomllib
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from . import __version__, config

REPO = "lofez-0/rcm"
LATEST_URL = f"https://api.github.com/repos/{REPO}/releases/latest"
DOWNLOAD_PREFIX = f"https://github.com/{REPO}/releases/download/"
CHECK_EVERY = timedelta(days=1)
TIMEOUT = 3  # 초. 자동 확인이 명령을 오래 붙잡지 않게 짧게 둔다.


class UpdateError(ValueError):
    pass


@dataclass(frozen=True)
class Release:
    version: str
    wheel: str


@dataclass(frozen=True)
class Install:
    """uv tool로 설치된 위치."""

    tool_dir: Path  # UV_TOOL_DIR
    exe: Path  # rcm.exe


def parse_version(text: str) -> tuple[int, ...]:
    m = re.fullmatch(r"v?(\d+(?:\.\d+)*)", text.strip())
    if not m:
        raise UpdateError(f"버전 형식이 아닙니다: {text}")
    return tuple(int(n) for n in m.group(1).split("."))


def is_newer(version: str) -> bool:
    return parse_version(version) > parse_version(__version__)


def fetch_latest(timeout: float = TIMEOUT) -> Release:
    request = urllib.request.Request(LATEST_URL, headers={"User-Agent": "rcm", "Accept": "application/vnd.github+json"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            data = json.load(response)
    except (OSError, ValueError) as e:
        raise UpdateError(f"새 버전을 확인하지 못했습니다: {e}") from e
    version = str(data.get("tag_name", "")).removeprefix("v")
    parse_version(version)
    for asset in data.get("assets", []):
        url = asset.get("browser_download_url", "")
        if url.startswith(DOWNLOAD_PREFIX) and url.endswith(".whl"):
            return Release(version, url)
    raise UpdateError(f"{version} 릴리스에 설치 파일이 없습니다.")


def find_install(prefix: Path | None = None) -> Install | None:
    """uv tool로 설치했으면 그 위치, 아니면(개발 환경 등) None."""
    root = prefix or Path(sys.prefix)
    try:
        receipt = tomllib.loads((root / "uv-receipt.toml").read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return None
    for entry in receipt.get("tool", {}).get("entrypoints", []):
        if entry.get("name") == "rcm" and entry.get("install-path"):
            return Install(tool_dir=root.parent, exe=Path(entry["install-path"]))
    return None


# ── 상태 (update.json) ───────────────────────────────────

def _state_path() -> Path:
    return config.home() / "update.json"


def load_state() -> dict:
    try:
        data = json.loads(_state_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save_state(data: dict) -> None:
    _state_path().write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def check_due(now: datetime) -> bool:
    try:
        return now - datetime.fromisoformat(load_state()["last_check"]) >= CHECK_EVERY
    except (KeyError, TypeError, ValueError):
        return True


def take_notice() -> tuple[bool, str] | None:
    """지난 업데이트 결과를 한 번만 돌려준다. (성공 여부, 알림)"""
    state = load_state()
    result = state.pop("result", None)
    if not isinstance(result, dict):
        return None
    _save_state(state)
    if result.get("status") == "ok":
        return True, f"rcm을 {result.get('version')} 버전으로 업데이트했습니다."
    if result.get("status") == "busy":
        return False, "다른 창에서 rcm이 실행 중이라 업데이트하지 못했습니다. 모두 닫고 `rcm update`를 실행하세요."
    return False, f"업데이트하지 못했습니다. `rcm update`로 다시 시도하세요. ({result.get('message', '')})"


# ── 설치 ─────────────────────────────────────────────────

def start_install(source: str, version: str, install: Install) -> None:
    """rcm이 끝나기를 기다렸다가 설치하는 프로세스를 띄운다."""
    uv = shutil.which("uv")
    if not uv:
        raise UpdateError("uv를 찾을 수 없어 업데이트하지 못했습니다. `winget install astral-sh.uv`로 설치하세요.")
    job = {
        "uv": uv, "source": source, "version": version, "state": str(_state_path()),
        "tool_dir": str(install.tool_dir), "exe": str(install.exe),
        "python": str(install.tool_dir / "rcm" / "Scripts" / "python.exe"),
    }
    # 설치 중에 바뀌는 가상 환경이 아니라 원래 Python으로 실행한다.
    script = config.home() / "updater.py"
    shutil.copyfile(Path(__file__).with_name("updater.py"), script)
    subprocess.Popen(
        [getattr(sys, "_base_executable", sys.executable), "-I", str(script), json.dumps(job)],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True,
        cwd=config.home(), creationflags=subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP,
    )


class AutoUpdate:
    """명령이 도는 동안 뒤에서 새 버전을 확인하고, 끝날 때 설치를 시작한다."""

    def __init__(self, install: Install) -> None:
        self.install = install
        self.release: Release | None = None
        self._thread = threading.Thread(target=self._check, daemon=True)

    def _check(self) -> None:
        try:
            release = fetch_latest()
            if is_newer(release.version):
                self.release = release
        except UpdateError:
            pass  # 인터넷이 안 되는 등의 이유면 다음 날 다시 확인한다.

    def start(self) -> None:
        self._thread.start()

    def finish(self) -> str | None:
        """새 버전이 있으면 설치를 시작하고 그 버전을 돌려준다."""
        self._thread.join(TIMEOUT)
        release = self.release
        if release is None:
            return None
        start_install(release.wheel, release.version, self.install)
        return release.version


def begin_auto(now: datetime | None = None) -> AutoUpdate | None:
    """자동 업데이트를 할 때가 됐으면 확인을 시작한다 (하루 한 번)."""
    now = now or datetime.now()
    install = find_install()
    if install is None or not config.load().auto_update or not check_due(now):
        return None
    _save_state(load_state() | {"last_check": now.isoformat(timespec="seconds")})
    auto = AutoUpdate(install)
    auto.start()
    return auto
