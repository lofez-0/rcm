"""모든 테스트를 실제 설정·마운트와 분리한다."""

import pytest

from rcm import winsys


@pytest.fixture(autouse=True)
def isolated_env(tmp_path, monkeypatch):
    monkeypatch.setenv("RCM_HOME", str(tmp_path / "home"))
    # 실제 PC의 예약 작업·프로세스를 PowerShell로 조회하지 않게 한다 (느리고 환경마다 결과가 다름).
    monkeypatch.setattr(winsys, "detect_mounts", lambda: [])
