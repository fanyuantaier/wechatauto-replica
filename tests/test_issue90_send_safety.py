"""issue #90 回归：群 @ 的会话/提交结果、严格回读与日志脱敏（不连接微信）。"""

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wechatauto import guia, uia_driver  # noqa: E402
from wechatauto.guia import WeChatGUI, VK_A, VK_DELETE, VK_V  # noqa: E402
from wechatauto.param import WxParam  # noqa: E402
from wechatauto.uia_driver import WeChatUIA  # noqa: E402


class _Pattern:
    def __init__(self, value):
        self.Value = value


class _StubEdit:
    """假输入框：按序列返回 Value，并记录收到的 SendKeys。"""

    def __init__(self, value):
        self._values = list(value) if isinstance(value, list) else [value]
        self._index = 0
        self.keys = []

    def _next_value(self):
        value = self._values[min(self._index, len(self._values) - 1)]
        self._index += 1
        return value

    def SendKeys(self, keys, waitTime=0):
        self.keys.append(keys)

    def GetValuePattern(self):
        value = self._next_value()
        return None if value is None else _Pattern(value)

    def GetLegacyIAccessiblePattern(self):
        return None


def _make_engine(read_back):
    engine = object.__new__(WeChatUIA)
    box = _StubEdit(read_back)
    engine.ensure_window = lambda: True
    engine._chat_input = lambda win=None: box
    engine._paste_into = lambda ctrl, text, clear=True: None
    return engine, box


class _FakeUIA:
    """OCR/坐标路径用的假 UIA；只实现 _chat_input/_paste_landed。"""

    def __init__(self, result=None, ctrl=True, raises=False):
        self.result = result
        self.ctrl = ctrl
        self.raises = raises

    def _chat_input(self, win=None):
        return object() if self.ctrl else None

    def _paste_landed(self, ctrl, text, strict=None):
        if self.raises:
            raise RuntimeError("探测炸了")
        return self.result if self.result is not None else (True, "", 1.0)


class _FakeInput:
    def __init__(self):
        self.keys = []
        self.typed = []

    def key(self, vk, ctrl=False):
        self.keys.append((vk, ctrl))

    def type_unicode(self, text):
        self.typed.append(text)

    def type_pinyin(self, text):
        self.typed.append(text)


class _MentionUIA:
    """@ 回读用的假 UIA：value 可被 wx_click / input_text 的副作用改写。"""

    def __init__(self, value=""):
        self.value = value
        self.ctrl = object()

    def _chat_input(self, win=None):
        return self.ctrl

    def _read_edit_value(self, ctrl):
        return self.value


class SendSafetyBase(unittest.TestCase):
    def setUp(self):
        self._saved = {
            name: getattr(WxParam, name)
            for name in ("SEND_CONTENT_RATIO", "SEND_STRICT_READBACK",
                         "SEND_READBACK_TIMEOUT", "ENABLE_FILE_LOGGER")
        }
        WxParam.ENABLE_FILE_LOGGER = False
        WxParam.SEND_CONTENT_RATIO = 0.6
        WxParam.SEND_STRICT_READBACK = False
        WxParam.SEND_READBACK_TIMEOUT = 0.0
        patches = [
            patch.object(uia_driver.rhythm, "gate", lambda *a, **k: None),
            patch.object(uia_driver.rhythm, "nap", lambda *a, **k: None),
            patch.object(guia.rhythm, "point", lambda box: (box[0], box[1])),
            patch("time.sleep", lambda *a, **k: None),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def tearDown(self):
        for name, value in self._saved.items():
            setattr(WxParam, name, value)


class StrictReadbackTests(SendSafetyBase):
    def test_strict_rejects_half_pasted_text_without_enter_or_clear(self):
        engine, box = _make_engine("12345")
        self.assertFalse(engine.send_text("1234567890", strict_readback=True))
        self.assertNotIn("{Enter}", box.keys)
        self.assertEqual(box.keys, [])
        self.assertFalse(engine._send_attempted)

    def test_default_mode_also_rejects_truncated_readback(self):
        # 旧阈值 0.6 下 5/10 位数字 ratio=0.667 会放行；长度不足必须拦下
        engine, box = _make_engine("12345")
        self.assertFalse(engine.send_text("1234567890"))
        self.assertNotIn("{Enter}", box.keys)
        self.assertFalse(engine._send_attempted)

    def test_strict_rejects_unreadable_value_without_touching_draft(self):
        engine, box = _make_engine(None)
        self.assertFalse(engine.send_text("你好", strict_readback=True))
        self.assertEqual(box.keys, [])
        self.assertFalse(engine._send_attempted)

    def test_strict_accepts_newline_and_inline_emoji_rendering(self):
        engine, box = _make_engine("你好\ufffc世界")
        self.assertTrue(engine.send_text("你好\n[微笑]世界", strict_readback=True))
        self.assertEqual(box.keys, ["{Enter}"])
        self.assertTrue(engine._send_attempted)

    def test_strict_polls_briefly_until_value_settles(self):
        WxParam.SEND_READBACK_TIMEOUT = 5.0
        engine, box = _make_engine(["12345", "1234567890"])
        self.assertTrue(engine.send_text("1234567890", strict_readback=True))
        self.assertEqual(box.keys, ["{Enter}"])

    def test_global_strict_switch_applies_without_per_call_argument(self):
        WxParam.SEND_STRICT_READBACK = True
        engine, box = _make_engine("12345")
        self.assertFalse(engine.send_text("1234567890"))
        self.assertNotIn("{Enter}", box.keys)

    def test_default_mode_keeps_legacy_unreadable_passthrough(self):
        engine, box = _make_engine(None)
        self.assertTrue(engine.send_text("你好"))
        self.assertEqual(box.keys, ["{Enter}"])

    def test_strict_empty_want_does_not_accept_nonempty_draft(self):
        engine, box = _make_engine("旧草稿")
        self.assertFalse(engine.send_text("", strict_readback=True))
        self.assertEqual(box.keys, [])

    def test_warning_redacts_input_content_and_reports_structure(self):
        engine, box = _make_engine("XXXX")
        with self.assertLogs("wechatauto", level="WARNING") as captured:
            self.assertFalse(engine.send_text("BODY"))
        text = "\n".join(captured.output)
        self.assertNotIn("BODY", text)
        self.assertNotIn("XXXX", text)
        self.assertIn("mismatch", text)
        self.assertIn("期望长度=4", text)
        self.assertIn("读回长度=4", text)
        self.assertIn("相似度=0.00", text)
        # 旧路径仍会清空没落对的输入框
        self.assertIn("{Ctrl}a{Delete}", box.keys)


class _Rect:
    def __init__(self, left, top, right, bottom):
        self.left, self.top, self.right, self.bottom = left, top, right, bottom

    def width(self):
        return self.right - self.left

    def height(self):
        return self.bottom - self.top


class MentionListTests(SendSafetyBase):
    def _engine(self, cells):
        engine = object.__new__(WeChatUIA)
        engine._mention_cells = lambda: cells
        clicks = []
        engine._click_at = lambda x, y, right=False: clicks.append((x, y))
        return engine, clicks

    def test_exact_name_clicked_in_text_area_not_avatar(self):
        cells = [
            SimpleNamespace(Name="陈自强", BoundingRectangle=_Rect(919, 787, 1162, 835)),
            SimpleNamespace(Name="小白", BoundingRectangle=_Rect(919, 835, 1162, 883)),
        ]
        engine, clicks = self._engine(cells)
        self.assertTrue(engine.click_mention("小白", timeout=0))
        self.assertEqual(len(clicks), 1)
        x, y = clicks[0]
        # 名字区在行内偏右；避免点到左侧头像（实测点头像不会选中）
        self.assertGreaterEqual(x, 970)
        self.assertLessEqual(x, 1030)
        self.assertTrue(835 <= y <= 883)

    def test_missing_member_returns_false(self):
        cells = [SimpleNamespace(Name="小白", BoundingRectangle=_Rect(919, 835, 1162, 883))]
        engine, clicks = self._engine(cells)
        self.assertFalse(engine.click_mention("不存在", timeout=0))
        self.assertEqual(clicks, [])


class PendingTextGateTests(SendSafetyBase):
    def _make_gui(self, uia=None):
        g = object.__new__(WeChatGUI)
        g._input = _FakeInput()
        g._get_uia = lambda refresh=False: uia
        g._pending_text = None
        g._send_attempted = False
        return g

    def test_normal_unavailable_probe_keeps_legacy_pass(self):
        self.assertTrue(self._make_gui(None)._pending_text_ok("正文"))
        self.assertTrue(self._make_gui(_FakeUIA(raises=True))._pending_text_ok("正文"))

    def test_strict_requires_readable_value(self):
        g = self._make_gui(None)
        self.assertFalse(g._pending_text_ok("正文", strict_readback=True))
        g = self._make_gui(_FakeUIA(raises=True))
        self.assertFalse(g._pending_text_ok("正文", strict_readback=True))
        g = self._make_gui(_FakeUIA((False, "", 0.0)))
        self.assertFalse(g._pending_text_ok("正文", strict_readback=True))
        g = self._make_gui(_FakeUIA((True, "正文", 1.0)))
        self.assertTrue(g._pending_text_ok("正文", strict_readback=True))

    def test_strict_empty_pending_is_not_auto_passed(self):
        g = self._make_gui(None)
        self.assertFalse(g._pending_text_ok("", strict_readback=True))
        g = self._make_gui(_FakeUIA((False, "", 0.0)))
        self.assertFalse(g._pending_text_ok("", strict_readback=True))
        g = self._make_gui(_FakeUIA((True, "", 1.0)))
        self.assertTrue(g._pending_text_ok("", strict_readback=True))

    def test_warning_redacts_input_content(self):
        g = self._make_gui(_FakeUIA((False, "SECRET-PARTIAL", 0.25)))
        with self.assertLogs("wechatauto", level="WARNING") as captured:
            self.assertFalse(g._pending_text_ok("SECRET-WANT"))
        text = "\n".join(captured.output)
        self.assertNotIn("SECRET", text)
        self.assertIn("mismatch", text)
        self.assertIn("期望长度=", text)
        self.assertIn("读回长度=", text)
        self.assertIn("相似度=0.25", text)


class AtMemberTests(SendSafetyBase):
    def _make_gui(self, uia="default"):
        if uia == "default":
            uia = _MentionUIA()
        g = object.__new__(WeChatGUI)
        g._input = _FakeInput()
        g.origin_x = g.origin_y = 0
        g.render_w, g.render_h = 1000, 800
        g.right_pane_left = 300
        g.main_hwnd = 67092
        g._pending_text = None
        g._send_attempted = False
        g.ensure_visible = Mock(return_value=True)
        g.open_chat = Mock(return_value=True)
        g.focus_input = Mock(return_value=True)
        g.get_input_box = Mock(return_value=(0, 0, 600, 200))
        g.ocr = Mock(return_value=[("张三", 10, 10, 40, 20)])
        g.wx_click = Mock()
        g.input_text = Mock(return_value=True)
        g.click_send = Mock(return_value=True)
        g._get_uia = Mock(return_value=uia)
        return g

    def test_open_chat_failure_stops_before_typing_at(self):
        g = self._make_gui()
        g.open_chat.return_value = False
        result = g.at_member("张三", "正文", who="群")
        self.assertFalse(result.is_success)
        self.assertIn("无法打开会话", result["message"])
        self.assertEqual(g._input.typed, [])
        g.focus_input.assert_not_called()
        g.input_text.assert_not_called()
        g.click_send.assert_not_called()

    def test_pre_submit_rejection_is_reported_as_failure(self):
        uia = _MentionUIA()
        g = self._make_gui(uia)
        g.wx_click.side_effect = lambda *a: setattr(uia, "value", "@张三 ")
        g.input_text = Mock(side_effect=lambda text, **kw: setattr(uia, "value", uia.value + text) or True)
        g.click_send.return_value = False
        result = g.at_member("张三", "正文", who="群")
        self.assertFalse(result.is_success)
        self.assertFalse(result["data"]["attempted"])
        self.assertIn("未发送", result["message"])
        g.click_send.assert_called_once()

    def test_uncertain_submit_is_explicit_and_not_retryable_success(self):
        uia = _MentionUIA()
        g = self._make_gui(uia)
        g.wx_click.side_effect = lambda *a: setattr(uia, "value", "@张三 ")
        g.input_text = Mock(side_effect=lambda text, **kw: setattr(uia, "value", uia.value + text) or True)

        def fail_after_enter(**_kwargs):
            g._send_attempted = True
            return False

        g.click_send = Mock(side_effect=fail_after_enter)
        result = g.at_member("张三", "正文", who="群")
        self.assertFalse(result.is_success)
        self.assertTrue(result["data"]["attempted"])
        self.assertIn("未确认", result["message"])
        self.assertIn("重复", result["message"])

    def test_empty_input_then_at_and_body_appends_without_select_all(self):
        uia = _MentionUIA()
        g = self._make_gui(uia)
        g.wx_click.side_effect = lambda *a: setattr(uia, "value", "@张三 ")

        def append_body(text, box=None, fast=False, clear=True):
            self.assertFalse(clear)
            uia.value += text
            return True

        g.input_text = Mock(side_effect=append_body)
        result = g.at_member("张三", "你好", who="群")
        self.assertTrue(result.is_success, result)
        # 输入框已确认为空，直接键入 @；不再有全选删除
        self.assertEqual(g._input.keys, [])
        self.assertEqual(g._input.typed, ["@"])
        g.input_text.assert_called_once()
        self.assertFalse(g.input_text.call_args.kwargs["clear"])
        # 点击发送前应把「@标记 + 正文」整体交给提交前回读
        self.assertEqual(g._pending_text, "@张三 你好")
        g.click_send.assert_called_once_with()

    def test_existing_draft_is_left_untouched_and_not_sent(self):
        uia = _MentionUIA(value="旧草稿")
        g = self._make_gui(uia)
        result = g.at_member("张三", "你好", who="群")
        self.assertFalse(result.is_success)
        self.assertIn("草稿", result["message"])
        self.assertEqual(uia.value, "旧草稿")
        self.assertEqual(g._input.typed, [])
        g.input_text.assert_not_called()
        g.click_send.assert_not_called()

    def test_unreadable_input_fails_before_touching_draft(self):
        uia = _MentionUIA(value=None)
        g = self._make_gui(uia)
        result = g.at_member("张三", "你好", who="群")
        self.assertFalse(result.is_success)
        self.assertIn("无法回读", result["message"])
        self.assertEqual(g._input.typed, [])
        self.assertEqual(g._input.keys, [])
        g.input_text.assert_not_called()
        g.click_send.assert_not_called()

    def test_unreadable_mention_after_click_aborts_before_body(self):
        uia = _MentionUIA()

        def lose_readback(*_a):
            uia.value = None

        g = self._make_gui(uia)
        g.wx_click.side_effect = lose_readback
        result = g.at_member("张三", "你好", who="群")
        self.assertFalse(result.is_success)
        self.assertIn("无法回读", result["message"])
        g.input_text.assert_not_called()
        g.click_send.assert_not_called()

    def test_select_all_that_drops_mention_is_caught_before_send(self):
        uia = _MentionUIA()
        g = self._make_gui(uia)
        g.wx_click.side_effect = lambda *a: setattr(uia, "value", "@张三 ")

        def replace_body(text, box=None, fast=False, clear=True):
            # 模拟旧 input_text 的 Ctrl+A+Delete：@ 标记被整段删掉
            uia.value = text
            return True

        g.input_text = Mock(side_effect=replace_body)
        with self.assertLogs("wechatauto", level="WARNING") as captured:
            result = g.at_member("张三", "你好", who="群")
        self.assertFalse(result.is_success)
        self.assertIn("未能确认", result["message"])
        self.assertNotIn("你好", "\n".join(captured.output))
        g.click_send.assert_not_called()

    def test_strict_readback_option_is_forwarded_to_click_send(self):
        uia = _MentionUIA()
        g = self._make_gui(uia)
        g.wx_click.side_effect = lambda *a: setattr(uia, "value", "@张三 ")

        def append_body(text, box=None, fast=False, clear=True):
            uia.value += text
            return True

        g.input_text = Mock(side_effect=append_body)
        result = g.at_member("张三", "正文", who="群", strict_readback=True)
        self.assertTrue(result.is_success, result)
        g.click_send.assert_called_once_with(strict_readback=True)

    def test_uia_mention_list_is_used_before_ocr(self):
        class _UIA(_MentionUIA):
            def click_mention(self, member, timeout=1.2):
                self.clicked = member
                self.value = "@张三 "
                return True

        uia = _UIA()
        g = self._make_gui(uia)
        g.ocr = Mock(side_effect=AssertionError("UIA 已命中时不应再调 OCR"))

        def append_body(text, box=None, fast=False, clear=True):
            uia.value += text
            return True

        g.input_text = Mock(side_effect=append_body)
        result = g.at_member("张三", "正文", who="群")
        self.assertTrue(result.is_success, result)
        self.assertEqual(uia.clicked, "张三")
        g.wx_click.assert_not_called()

    def test_bare_at_after_member_click_is_rejected_before_body_and_send(self):
        uia = _MentionUIA(value="")
        g = self._make_gui(uia)
        g.wx_click.side_effect = lambda *a: setattr(uia, "value", "@")  # 点了头像/没命中
        result = g.at_member("张三", "正文", who="群")
        self.assertFalse(result.is_success)
        self.assertIn("@ 标记", result["message"])
        g.input_text.assert_not_called()
        g.click_send.assert_not_called()


class SendMsgStrictTests(SendSafetyBase):
    def _make_gui(self):
        g = object.__new__(WeChatGUI)
        g._current_chat = "测试会话"
        g._last_input_box = None
        g._input = _FakeInput()
        g._pending_text = None
        g._send_attempted = False
        g._get_uia = Mock()
        g._window_kind = Mock(return_value="main")
        g.ensure_visible = Mock(return_value=True)
        g.input_text = Mock(return_value=True)
        g.click_send = Mock(return_value=False)
        g.open_chat = Mock(return_value=True)
        g._chat_is_open = Mock(return_value=True)
        return g

    def test_uia_strict_failure_does_not_retry_or_fall_back_to_ocr(self):
        g = self._make_gui()
        uia = Mock()
        uia.current_chat.return_value = "测试会话"
        uia.send_text.return_value = False
        uia._send_attempted = False
        uia.back_to_chat_tab = Mock(return_value=True)
        g._get_uia.return_value = uia
        result = g.send_msg("正文", who="测试会话", strict_readback=True)
        self.assertFalse(result.is_success)
        self.assertFalse(result["data"]["attempted"])
        self.assertIn("严格回读", result["message"])
        uia.send_text.assert_called_once_with("正文", strict_readback=True)
        uia.back_to_chat_tab.assert_not_called()
        g.input_text.assert_not_called()

    def test_ocr_strict_failure_stops_without_second_clear(self):
        g = self._make_gui()
        g._get_uia.return_value = None
        result = g.send_msg("正文", who=None, strict_readback=True)
        self.assertFalse(result.is_success)
        self.assertFalse(result["data"]["attempted"])
        self.assertIn("严格回读", result["message"])
        g.input_text.assert_called_once()
        g.click_send.assert_called_once()


class InputTextClearFlagTests(SendSafetyBase):
    def _make_gui(self):
        g = object.__new__(WeChatGUI)
        g._input = _FakeInput()
        g._pending_text = None
        g._last_input_box = None
        g.set_clipboard = Mock(return_value=True)
        g.focus_input = Mock(return_value=True)
        g.get_input_box = Mock(return_value=(0, 0, 900, 200))
        g._input_box_has_text = Mock(return_value=True)
        return g

    def test_clear_false_skips_select_all_in_full_path(self):
        g = self._make_gui()
        self.assertTrue(g.input_text("正文", clear=False))
        self.assertEqual(g._input.keys, [(VK_V, True)])

    def test_clear_false_skips_select_all_in_fast_path(self):
        g = self._make_gui()
        self.assertTrue(g.input_text("正文", box=(0, 0, 900, 200), fast=True, clear=False))
        self.assertEqual(g._input.keys, [(VK_V, True)])

    def test_clear_true_keeps_select_all(self):
        g = self._make_gui()
        self.assertTrue(g.input_text("正文"))
        self.assertEqual(g._input.keys,
                         [(VK_A, True), (VK_DELETE, False), (VK_V, True)])


if __name__ == "__main__":
    unittest.main()
