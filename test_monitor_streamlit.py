import unittest
from unittest.mock import AsyncMock, Mock, patch

import monitor_streamlit as monitor


def make_frame(*, content="", exception=False):
    frame = Mock()
    frame.is_detached.return_value = False
    frame.get_by_role.return_value.count = AsyncMock(return_value=0)
    app = Mock()
    app.first = app
    app.count = AsyncMock(return_value=int(bool(content)))
    app.is_visible = AsyncMock(return_value=bool(content))
    app.inner_text = AsyncMock(return_value=content)
    error = Mock()
    error.count = AsyncMock(return_value=int(exception))
    frame.locator.side_effect = lambda selector: (
        error if selector == '[data-testid="stException"]' else app
    )
    return frame


class ReadinessTests(unittest.IsolatedAsyncioTestCase):
    async def check_ready(self, frames):
        page = Mock(frames=frames)
        page.wait_for_timeout = AsyncMock()
        with patch.object(monitor, "confirm_page_is_available", new_callable=AsyncMock) as confirm:
            result = await monitor.wait_until_app_is_ready(page)
        return result, confirm

    async def test_app_in_main_frame(self):
        frame = make_frame(content="Login")
        result, confirm = await self.check_ready([frame])
        self.assertFalse(result)
        confirm.assert_awaited_once_with(frame)

    async def test_app_in_cloud_iframe(self):
        app = make_frame(content="Login")
        result, confirm = await self.check_ready([make_frame(), app])
        self.assertFalse(result)
        confirm.assert_awaited_once_with(app)

    async def test_exception_in_iframe(self):
        with self.assertRaisesRegex(RuntimeError, "exceção"):
            await self.check_ready([make_frame(), make_frame(exception=True)])

    async def test_empty_shell_times_out(self):
        with patch.object(monitor, "monotonic", side_effect=[0, 0, 181]):
            with self.assertRaisesRegex(RuntimeError, "180 segundos"):
                await self.check_ready([make_frame()])

    async def test_wake_then_render_in_iframe(self):
        app = make_frame(content="Login")
        button = Mock(click=AsyncMock())
        with patch.object(monitor, "find_wake_button", new_callable=AsyncMock,
                          side_effect=[button, None]):
            result, confirm = await self.check_ready([app])
        self.assertTrue(result)
        button.click.assert_awaited_once()
        confirm.assert_awaited_once_with(app)


if __name__ == "__main__":
    unittest.main()
