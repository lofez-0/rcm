"""업데이트 확인·설치 흐름을 검증한다 (인터넷과 실제 설치는 건드리지 않음)."""

import io
import json
from datetime import datetime, timedelta

import pytest
from typer.testing import CliRunner

from rcm import config, update, updater
from rcm.cli import app

WHEEL = update.DOWNLOAD_PREFIX + "v9.0.0/rcm-9.0.0-py3-none-any.whl"
NOW = datetime(2026, 1, 2, 12, 0)


@pytest.fixture
def github(monkeypatch):
    """GitHub 응답을 바꿔 끼운다."""
    data = {"tag_name": "v9.0.0", "assets": [{"browser_download_url": WHEEL}]}
    monkeypatch.setattr(update.urllib.request, "urlopen", lambda *a, **k: io.BytesIO(json.dumps(data).encode()))
    return data


@pytest.fixture
def installed(tmp_path, monkeypatch):
    """uv로 설치된 것처럼 꾸미고, 시작된 설치를 기록한다."""
    install = update.Install(tmp_path / "tool", tmp_path / "bin" / "rcm.exe")
    started = []
    monkeypatch.setattr(update, "find_install", lambda: install)
    monkeypatch.setattr(update, "start_install", lambda source, version, _: started.append((source, version)))
    return started


def test_versions_compare_as_numbers(monkeypatch):
    monkeypatch.setattr(update, "__version__", "0.9.0")
    assert update.is_newer("0.10.0") and update.is_newer("v1.0")
    assert not update.is_newer("0.9.0") and not update.is_newer("0.2.1")


def test_fetch_latest_only_accepts_own_releases(github):
    assert update.fetch_latest() == update.Release("9.0.0", WHEEL)
    github["assets"] = [{"browser_download_url": "https://example.com/rcm-9.0.0-py3-none-any.whl"}]
    with pytest.raises(update.UpdateError):
        update.fetch_latest()


def test_find_install_reads_uv_receipt(tmp_path):
    root = tmp_path / "tool" / "rcm"
    root.mkdir(parents=True)
    assert update.find_install(root) is None
    (root / "uv-receipt.toml").write_text(
        '[tool]\nentrypoints = [{ name = "rcm", install-path = "C:/bin/rcm.exe" }]\n', encoding="utf-8")
    found = update.find_install(root)
    assert found.tool_dir == tmp_path / "tool" and found.exe.name == "rcm.exe"


def test_auto_update_runs_once_a_day(github, installed):
    assert update.begin_auto(NOW).finish() == "9.0.0"
    assert installed == [(WHEEL, "9.0.0")]
    assert update.begin_auto(NOW + timedelta(hours=23)) is None
    assert update.begin_auto(NOW + timedelta(hours=25)) is not None


def test_auto_update_can_be_turned_off(github, installed):
    assert CliRunner().invoke(app, ["update", "--auto", "off"]).exit_code == 0
    assert config.load().auto_update is False
    assert update.begin_auto(NOW) is None
    assert CliRunner().invoke(app, ["update", "--auto", "on"]).exit_code == 0
    assert update.begin_auto(NOW) is not None


def test_offline_does_not_break_commands(installed, monkeypatch):
    def offline(*args, **kwargs):
        raise OSError("no network")

    monkeypatch.setattr(update.urllib.request, "urlopen", offline)
    result = CliRunner().invoke(app, ["pair", "list", "--json"])
    assert result.exit_code == 0 and json.loads(result.stdout) == []
    assert installed == []


def test_command_installs_after_it_ends_and_keeps_json_clean(github, installed):
    result = CliRunner().invoke(app, ["pair", "list", "--json"])
    assert result.exit_code == 0 and json.loads(result.stdout) == []
    assert installed == [(WHEEL, "9.0.0")] and "9.0.0" in result.stderr


def test_update_check_does_not_install(github, installed):
    result = CliRunner().invoke(app, ["update", "--check"])
    assert result.exit_code == 0 and "9.0.0" in result.stdout and installed == []
    assert CliRunner().invoke(app, ["update"]).exit_code == 0
    assert installed == [(WHEEL, "9.0.0")]


def test_notice_is_shown_once():
    update._save_state({"last_check": "x", "result": {"status": "ok", "version": "9.0.0"}})
    assert update.take_notice() == (True, "rcm을 9.0.0 버전으로 업데이트했습니다.")
    assert update.take_notice() is None
    assert update.load_state() == {"last_check": "x"}


def test_updater_gives_up_while_rcm_is_running(monkeypatch):
    monkeypatch.setattr(updater, "in_use", lambda path: True)
    assert updater.wait_until_free(["rcm.exe"], seconds=0) is False
