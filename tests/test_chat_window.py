"""独立聊天窗的双击时序和右键回退（不操作真实微信）。"""
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from wechatauto import rhythm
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
        self.wx._gui = SimpleNamespace(main_hwnd=1, pid=202, _get_uia=lambda: self.uia)
        self.window = dict(hwnd=2, title='测试', cls='Qt51514QWindowIcon')
        rect = SimpleNamespace(left=0, top=0, right=100, bottom=40)
        self.row = SimpleNamespace(AutomationId='session_item_测试', BoundingRectangle=rect)
        self.menu = SimpleNamespace(ClassName='mmui::XMenuView', Name='独立窗口显示',
                                    BoundingRectangle=rect)
        self.uia._session_row = Mock(return_value=self.row)
        self.uia._uia_find_menu_item = Mock(return_value=self.menu)
        self.uia._anchor = Mock(return_value=SimpleNamespace(
            ClassName='mmui::ChatSingleWindow', NativeWindowHandle=2, Name='测试', ProcessId=202))

    def test_double_click_off_uses_base_interval(self):
        self.check_double_click('off', 0.100)

    def test_double_click_natural_includes_first_button_hold(self):
        self.check_double_click('natural', 0.145)

    def test_double_click_calm_uses_its_own_interval(self):
        self.check_double_click('calm', 0.180)

    def check_double_click(self, profile, expected):
        now = 0.0
        events = []

        def sleep(seconds):
            nonlocal now
            now += seconds

        # 按住时间和双击总间隔都取该档上限，检查首次按住耗时没有重复计入。
        self.wx._list_top_windows = Mock(side_effect=[[], [], [self.window]])
        with patch('time.sleep', sleep), patch('time.perf_counter', lambda: now), \
             patch.object(rhythm, 'profile', return_value=rhythm.PROFILES[profile]), \
             patch.object(rhythm._rng, 'uniform', lambda lo, hi: hi), \
             patch('ctypes.windll.user32.mouse_event',
                   side_effect=lambda flag, *args: events.append((flag, now))):
            self.assertEqual(self.wx._open_chat_window('测试'), 2)
        self.assertEqual([flag for flag, _ in events], [2, 4, 2, 4])
        self.assertAlmostEqual(events[1][1] - events[0][1], expected / 2)
        self.assertAlmostEqual(events[2][1] - events[0][1], expected)
        self.uia._set_cursor.assert_called_once_with(60, 20)
        self.uia._clear_transparent.assert_called_once_with(60, 20)
        self.uia._restore_transparent.assert_called_once_with([(1, 2)])
        self.uia.ensure_materialized.assert_not_called()

    def test_existing_window_skips_clicks(self):
        self.wx._list_top_windows = Mock(return_value=[self.window])
        self.assertEqual(self.wx._open_chat_window('测试'), 2)
        self.uia._set_cursor.assert_not_called()

    def test_duplicate_standalone_windows_are_not_picked_by_enumeration_order(self):
        self.wx._list_top_windows = Mock(return_value=[self.window, dict(self.window, hwnd=3)])
        self.uia._anchor.side_effect = lambda h: SimpleNamespace(
            ClassName='mmui::ChatSingleWindow', NativeWindowHandle=h, Name='测试', ProcessId=202)
        self.assertIsNone(self.wx._open_chat_window('测试'))
        self.uia._set_cursor.assert_not_called()

    def test_timeout_still_opens_from_context_menu(self):
        self.wx._list_top_windows = Mock(side_effect=[[], [], [], [self.window]])
        self.uia._right_click = Mock()
        self.uia._left_click = Mock()
        with patch('time.sleep'), patch('time.time', side_effect=[0, 0, 2, 2, 2]):
            self.assertEqual(self.wx._open_chat_window('测试', timeout=1), 2)
        self.uia._right_click.assert_called_once_with()
        self.assertEqual(self.uia._left_click.call_count, 3)


if __name__ == '__main__':
    unittest.main()
