"""대화형 메뉴를 키 입력으로 조작해 본다 (로컬 임시 폴더만 사용)."""

from pathlib import Path

import pytest
from prompt_toolkit.application import create_app_session
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput

from rcm import config, interactive
from rcm.config import Pair

ENTER, ANY = "\r", " "


def press(keys: list[str], fn):
    """keys를 차례로 입력하면서 fn을 실행한다."""
    with create_pipe_input() as inp:
        inp.send_text("".join(keys))
        with create_app_session(input=inp, output=DummyOutput()):
            return fn()


@pytest.fixture
def pair(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    (a / "sub").mkdir(parents=True)
    (a / "sub" / "only_a.txt").write_text("a")
    b.mkdir()
    (b / "only_b.txt").write_text("b")
    cfg = config.load()
    cfg.pairs["t1"] = Pair(name="t1", local=str(a), remote=str(b))
    config.save(cfg)
    return a, b


def test_menu_diff_then_sync(pair):
    a, b = pair
    keys = [
        "1", ENTER,          # 메인: 비교하기
        "1", ENTER,          # 대상: t1
        "1", ENTER,          # 범위: 전체
        ENTER,               # 비교 기준: 기본값(크기)
        "3", ENTER,          # 다음: 이 대상 맞추기
        "1", ENTER,          # 복사할까요? 예
        ANY,                 # 결과 확인 후 메인 메뉴로
        "0", ENTER,          # 메인: 종료
    ]
    press(keys, interactive.run)
    assert (b / "sub" / "only_a.txt").read_text() == "a"
    assert (a / "only_b.txt").read_text() == "b"
    assert config.load_state()["t1"]["in_sync"] is True


def test_sync_can_be_declined(pair):
    a, b = pair
    keys = ["2", ENTER, "1", ENTER, "1", ENTER, "2", ENTER, ANY, "0", ENTER]
    press(keys, interactive.run)
    assert not (b / "sub").exists() and not (a / "only_b.txt").exists()


def test_browse_local_inside_root(pair):
    a, _ = pair
    # 루트에서는 [이 폴더 선택, 구분선, 📁 sub] → 2번으로 sub에 들어가 1번(선택)
    picked = press(["2", ENTER, "1", ENTER], lambda: interactive.browse_local(str(a), root=str(a)))
    assert Path(picked) == a / "sub"


def test_pick_subfolder_scope(pair):
    keys = ["1", ENTER, "2", ENTER, "2", ENTER, "1", ENTER]
    t = press(keys, lambda: interactive.pick_target("비교"))
    assert t.sub == "sub" and t.a.path.endswith("sub")


def test_back_returns_none(pair):
    assert press(["0", ENTER], lambda: interactive.pick_target("비교")) is None
