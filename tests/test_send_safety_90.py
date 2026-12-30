"""issue #90/#91：at_member 失败传播、@ 标记保留、dump 默认深度、警告不回显正文。"""
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from wechatauto.guia import WeChatGUI
from wechatauto import guia as guia_module
from wechatauto.uia_driver import WeChatUIA


class AtMemberSafetyTests(unittest.TestCase):
    def setUp(self):
        self.gui = WeChatGUI.__new__(WeChatGUI)
        self.gui.ensure_visible = Mock(return_value=True)
        self.gui.open_chat = Mock(return_value=True)
        self.gui.focus_input = Mock(return_value=True)
        self.gui.get_input_box = Mock(return_value=(100, 200, 500, 260))
        self.gui.ocr = Mock(return_value=[('张三', 10, 10, 60, 30)])
        self.gui.wx_click = Mock()
        self.gui._send_watermark = Mock(return_value=None)
        self.gui._verify_sent = Mock(return_value=True)
        self.gui._send_attempted = False
        self.gui._input = Mock()
        self.gui._input.type_unicode = Mock()
        self.gui._input_box_has_text = Mock(return_value=True)
        self.gui.set_clipboard = Mock(return_value=None)
        self.gui._input_text_keep_mention = Mock(return_value=True)
        self.gui.input_text = Mock(return_value=True)
        self.gui.click_send = Mock(return_value=True)
        self.gui.render_h = 1000
        self.gui.render_w = 800
        self.gui.origin_x = 0
        self.gui.origin_y = 0
        self.gui.right_pane_left = 300

    def test_open_chat_failure_stops_before_typing_at(self):
        self.gui.open_chat = Mock(return_value=False)
        r = self.gui.at_member('张三', '在吗', who='项目组')
        self.assertFalse(r.is_success)
        self.assertIn('打开会话失败', r['message'])
        self.gui._input.type_unicode.assert_not_called()

    def test_click_send_false_reported_as_failure(self):
        self.gui.click_send = Mock(return_value=False)
        r = self.gui.at_member('张三', '在吗')
        self.assertFalse(r.is_success)
        self.assertIn('未发送', r['message'])

    def test_click_send_false_but_attempted_no_retry(self):
        self.gui.click_send = Mock(return_value=False)
        self.gui._send_attempted = True
        r = self.gui.at_member('张三', '在吗')
        self.assertFalse(r.is_success)
        self.assertIn('未确认', r['message'])

    def test_mention_kept_via_keep_mention_helper(self):
        self.gui.at_member('张三', '在吗', who='项目组')
        self.gui._input_text_keep_mention.assert_called_once_with('在吗')
        self.gui.input_text.assert_not_called()

    def test_member_not_found_stops(self):
        self.gui.ocr = Mock(return_value=[])
        r = self.gui.at_member('不存在', '在吗')
        self.assertFalse(r.is_success)
        self.assertIn('未在成员列表中找到', r['message'])


class PasteLandedStrictTests(unittest.TestCase):
    def test_unreadable_value_passes_by_default(self):
        ctrl = Mock()
        ctrl.GetValuePattern.return_value = None
        ctrl.GetLegacyIAccessiblePattern.return_value = None
        ok, got, score = WeChatUIA._paste_landed(ctrl, '你好')
        self.assertTrue(ok)

    def test_unreadable_value_fails_when_strict(self):
        with patch('wechatauto.uia_driver.WxParam') as wp:
            wp.SEND_CONTENT_RATIO = 0.6
            wp.SEND_STRICT_READBACK = True
            ctrl = Mock()
            ctrl.GetValuePattern.return_value = None
            ctrl.GetLegacyIAccessiblePattern.return_value = None
            ok, got, score = WeChatUIA._paste_landed(ctrl, '你好')
        self.assertFalse(ok)
        self.assertEqual(score, 0.0)


class DumpDepthTests(unittest.TestCase):
    def test_dump_default_depth_covers_input_and_send_button(self):
        import inspect
        src = inspect.getsource(WeChatUIA.dump)
        self.assertIn('max_depth: int = 30', src)
        self.assertNotIn('max_depth: int = 16', src)


class WarningNoContentTests(unittest.TestCase):
    def test_send_text_warning_hides_content(self):
        import inspect
        src = inspect.getsource(WeChatUIA.send_text)
        self.assertNotIn('读回=%r', src)
        self.assertIn('读回长度', src)

    def test_pending_text_ok_warning_hides_content(self):
        import inspect
        src = inspect.getsource(WeChatGUI._pending_text_ok)
        self.assertNotIn('读回={got!r}', src)
        self.assertIn('读回长度', src)


if __name__ == '__main__':
    unittest.main()
