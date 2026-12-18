"""独立聊天窗的双击时序和右键回退（不操作真实微信）。"""
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from wechatauto.uia_driver import WeChatUIA
from wechatauto.wx import WeChat


class ChatWindowTests(unittest.TestCase):
    def setUp(self):
        self.uia = object.__new__(WeChatUIA)
        self.uia.ensure_window = Mock(return_value=True)
        self.uia.open_chat = Mock(return_value=True)
        self.uia._find_main = Mock()
        self.uia.ensure_materialized = Mock()
        self.uia._set_cursor = Mock()
        self.uia._clear_transparent = Mock(return_value=[(1, 2)])
        self.uia._restore_transparent = Mock()
        self.wx = object.__new__(WeChat)
        self.wx._gui = SimpleNamespace(main_hwnd=1, _get_uia=lambda: self.uia)
        self.window = dict(hwnd=2, title='测试', cls='Qt51514QWindowIcon')
        rect = SimpleNamespace(left=0, top=0, right=100, bottom=40)
        self.row = SimpleNamespace(AutomationId='session_item_测试', BoundingRectangle=rect)
        self.menu = SimpleNamespace(ClassName='mmui::XMenuView', Name='独立窗口显示',
                                    BoundingRectangle=rect)

    def test_double_click_includes_first_button_hold_in_interval(self):
        now = 0.0
        events = []

        def sleep(seconds):
            nonlocal now
            now += seconds

        # 模拟 calm 档最长按住时间（90 ms），实际调用两次底层单击。
        self.wx._list_top_windows = Mock(side_effect=[[], [], [self.window]])
        with patch('uiautomation.WalkControl', return_value=[(self.row, 0)]), \
             patch('time.sleep', sleep), patch('time.perf_counter', lambda: now), \
             patch('wechatauto.rhythm.nap', lambda base: sleep(base * 1.8)), \
             patch('ctypes.windll.user32.mouse_event',
                   side_effect=lambda flag, *args: events.append((flag, now))):
            self.assertEqual(self.wx._open_chat_window('测试'), 2)
        self.assertEqual([flag for flag, _ in events], [2, 4, 2, 4])
        self.assertAlmostEqual(events[2][1] - events[0][1], 0.1)
        self.uia._set_cursor.assert_called_once_with(60, 20)
        self.uia._clear_transparent.assert_called_once_with(60, 20)
        self.uia._restore_transparent.assert_called_once_with([(1, 2)])
        self.uia.ensure_materialized.assert_not_called()

    def test_existing_window_skips_clicks(self):
        self.wx._list_top_windows = Mock(return_value=[self.window])
        self.assertEqual(self.wx._open_chat_window('测试'), 2)
        self.uia._set_cursor.assert_not_called()

    def test_timeout_still_opens_from_context_menu(self):
        self.wx._list_top_windows = Mock(side_effect=[[], [], [], [self.window]])
        self.uia._right_click = Mock()
        self.uia._left_click = Mock()
        with patch('uiautomation.WalkControl', side_effect=[[(self.row, 0)], [(self.menu, 0)]]), \
             patch('time.sleep'), patch('time.time', side_effect=[0, 0, 2, 2, 2]):
            self.assertEqual(self.wx._open_chat_window('测试', timeout=1), 2)
        self.uia._right_click.assert_called_once_with()
        self.assertEqual(self.uia._left_click.call_count, 3)


if __name__ == '__main__':
    unittest.main()
