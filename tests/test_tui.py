"""전체 화면 메뉴가 열리고 기본 화면으로 이동하는지 확인한다."""

import asyncio

from rcm.tui import HomeScreen, PairsScreen, RcmApp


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
