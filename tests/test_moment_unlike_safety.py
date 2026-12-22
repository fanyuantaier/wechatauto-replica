"""取消朋友圈点赞的安全策略离线回归（不连接真实微信）。"""
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wechatauto import rhythm
from wechatauto.languages import MOMENTS, get_lang
from wechatauto.moment import Moment, MomentActionMenu
from wechatauto.param import WxParam


class _Button:
    ControlTypeName = 'ButtonControl'

    def __init__(self, name):
        self.Name = name
        self.clicked = False

    def Click(self):
        self.clicked = True


class _MenuControl:
    def __init__(self, names):
        self.buttons = [_Button(n) for n in names]

    def GetChildren(self):
        return self.buttons


class MomentUnlikeSafetyTests(unittest.TestCase):
    def setUp(self):
        self.gate = patch.object(rhythm, 'gate').start()
        self.addCleanup(self.gate.stop)

    def test_explicit_cancel_button_is_clicked(self):
        menu = object.__new__(MomentActionMenu)
        menu.control = _MenuControl([get_lang(MOMENTS, '取消'), '评论'])
        r = menu.like(cancel=True)
        self.assertTrue(r)
        self.assertEqual(r['data']['state'], 'cancelled')
        self.assertTrue(menu.control.buttons[0].clicked)

    def test_toggle_button_refused_by_default(self):
        menu = object.__new__(MomentActionMenu)
        menu.control = _MenuControl([get_lang(MOMENTS, '赞'), '评论'])
        r = menu.like(cancel=True)
        self.assertFalse(r)
        self.assertEqual(r['data']['state'], 'unknown')
        self.assertFalse(any(b.clicked for b in menu.control.buttons))

    def test_toggle_button_allowed_explicitly(self):
        menu = object.__new__(MomentActionMenu)
        menu.control = _MenuControl([get_lang(MOMENTS, '赞'), '评论'])
        r = menu.like(cancel=True, allow_toggle=True)
        self.assertTrue(r)
        self.assertEqual(r['data']['state'], 'toggle_cancelled')
        self.assertTrue(menu.control.buttons[0].clicked)

    def test_toggle_button_allowed_by_param(self):
        menu = object.__new__(MomentActionMenu)
        menu.control = _MenuControl([get_lang(MOMENTS, '赞')])
        with patch.object(WxParam, 'MOMENT_UNLIKE_TOGGLE_FALLBACK', True):
            r = menu.like(cancel=True)
        self.assertTrue(r)
        self.assertEqual(r['data']['state'], 'toggle_cancelled')

    def test_missing_buttons_reports_failed(self):
        menu = object.__new__(MomentActionMenu)
        menu.control = _MenuControl(['评论'])
        r = menu.like(cancel=True, allow_toggle=True)
        self.assertFalse(r)
        self.assertEqual(r['data']['state'], 'failed')

    def test_like_normal_path_unchanged(self):
        menu = object.__new__(MomentActionMenu)
        menu.control = _MenuControl([get_lang(MOMENTS, '赞')])
        r = menu.like(cancel=False)
        self.assertTrue(r)
        self.assertEqual(r['data']['state'], 'liked')

    def test_float_unknown_state_never_clicks_like(self):
        m = object.__new__(Moment)
        clicked = []

        def fake_click(name, timeout=2.0):
            if name == get_lang(MOMENTS, '取消'):
                return False  # 浮层里没有明确「取消」入口
            clicked.append(name)
            return True

        m._click_float_button = fake_click
        with patch.object(WxParam, 'MOMENT_UNLIKE_TOGGLE_FALLBACK', False):
            self.assertEqual(m._like_open_status(cancel=True), 'unknown')
            self.assertEqual(clicked, [])
            self.assertEqual(m._like_open_status(cancel=False), 'liked')
            self.assertEqual(clicked, ['赞'])

    def test_float_cancel_button_present(self):
        m = object.__new__(Moment)
        clicked = []

        def fake_click(name, timeout=2.0):
            clicked.append(name)
            return True

        m._click_float_button = fake_click
        self.assertEqual(m._like_open_status(cancel=True), 'cancelled')
        self.assertEqual(clicked, [get_lang(MOMENTS, '取消')])

    def test_float_toggle_fallback_only_when_allowed(self):
        m = object.__new__(Moment)
        clicked = []

        def fake_click(name, timeout=2.0):
            clicked.append(name)
            return name != get_lang(MOMENTS, '取消')  # 只有「赞」切换按钮

        m._click_float_button = fake_click
        with patch.object(WxParam, 'MOMENT_UNLIKE_TOGGLE_FALLBACK', False):
            self.assertEqual(m._like_open_status(cancel=True), 'unknown')
            self.assertEqual(clicked, [get_lang(MOMENTS, '取消')])
            clicked.clear()
            self.assertEqual(m._like_open_status(cancel=True, allow_toggle=True),
                             'toggle_cancelled')
            self.assertEqual(clicked, [get_lang(MOMENTS, '取消'),
                                       get_lang(MOMENTS, '赞')])


if __name__ == '__main__':
    unittest.main()
