"""전체 화면 메뉴가 열리고 기본 화면으로 이동하는지 확인한다."""

import asyncio

from rcm.tui import HistoryScreen, HomeScreen, PairsScreen, RcmApp


def test_home_opens_pairs_and_returns():
    async def scenario() -> None:
        app = RcmApp()
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.pause()
            assert isinstance(app.screen, HomeScreen)
            await pilot.press("3")
            await pilot.pause()
            assert isinstance(app.screen, PairsScreen)
            await pilot.press("escape")
            await pilot.pause()
            assert isinstance(app.screen, HomeScreen)

    asyncio.run(scenario())


def test_progress_note_replaces_size():
    async def scenario() -> None:
        app = RcmApp()
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.press("4")
            await pilot.pause()
            assert isinstance(app.screen, HistoryScreen)
            app._progress("드라이브", 1, 1, "파일 849개")
            app._progress("로컬", 1024, 2048)
            await pilot.pause()
            shown = [str(label.render()) for label in app.screen.query(".amount")]
            assert shown == ["파일 849개", "1.0 KB / 2.0 KB"]

    asyncio.run(scenario())


def test_update_notice_is_shown_in_menu():
    async def scenario() -> None:
        app = RcmApp((True, "rcm을 9.0.0 버전으로 업데이트했습니다."))
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.pause()
            assert [n.message for n in app._notifications] == ["rcm을 9.0.0 버전으로 업데이트했습니다."]

    asyncio.run(scenario())
