"""UIA 循环及账号边界回归；不连接真实微信。"""
import io
import sys
import time
import unittest
from contextlib import contextmanager, ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from wechatauto.uia_driver import WeChatUIA, _find_by, _title_is_main
from wechatauto.guia import WeChatGUI
from wechatauto.param import WxParam, WxResponse
from wechatauto.wx import Chat, WeChat, _find_descendant


class Node:
    def __init__(self, identity, *, aid='', cls='', kind='GroupControl', hwnd=22,
                 name='', children=()):
        self.identity = identity
        self.Name = name
        self.IsOffscreen = False
        self.IsEnabled = True
        self.AutomationId = aid
        self.ClassName = cls
        self.ControlTypeName = kind
        self.NativeWindowHandle = hwnd
        self.children = list(children)
        self.reads = 0

    def GetRuntimeId(self):
        return [42, self.identity]

    def GetChildren(self):
        raise AssertionError('GetChildren 无法在兄弟循环内检查超时')

    def GetFirstChildControl(self):
        self.reads += 1
        for index, child in enumerate(self.children):
            child.next_sibling = self.children[index+1] if index+1 < len(self.children) else None
        return self.children[0] if self.children else None

    def GetNextSiblingControl(self):
        return getattr(self, 'next_sibling', None)


class TraversalTests(unittest.TestCase):
    def test_stale_control_during_pruning_marks_the_scan_incomplete(self):
        from wechatauto.uia_driver import _walk_controls
        stats = {}
        stale = Mock(side_effect=RuntimeError('控件刚被移除'))
        root = Node(1, children=[Node(2)])
        self.assertEqual(list(_walk_controls(root, stats=stats, prune=stale)), [(root, 0)])
        self.assertTrue(stats['truncated'])

    def test_main_titles_support_unread_counts_but_not_similar_windows(self):
        for title in ('微信', '微信(2)', 'Weixin （99+）', 'WeChat'):
            self.assertTrue(_title_is_main(title))
        for title in ('登录微信', '微信聊天记录', 'WeChat - 测试', ''):
            self.assertFalse(_title_is_main(title))

    def test_runtime_identity_stops_ancestor_cycle_across_wrappers(self):
        first = Node(1)
        child = Node(2)
        wrapped_first = Node(1)
        first.children = [child]
        child.children = [wrapped_first]
        wrapped_first.children = [child]
        visited = []
        self.assertIsNone(_find_by(first, lambda n: visited.append(n.identity) or False))
        self.assertEqual(visited, [1, 2])
        self.assertEqual(wrapped_first.reads, 0)

    def test_cycle_does_not_hide_valid_sibling(self):
        root = Node(1)
        bad = Node(2)
        match = Node(3)
        root.children = [match, bad]
        bad.children = [root]
        self.assertIs(_find_by(root, lambda n: n is match), match)
        self.assertEqual(root.reads, 1)

    def test_empty_or_unavailable_runtime_id_does_not_merge_distinct_nodes(self):
        for unavailable in (False, True):
            with self.subTest(unavailable=unavailable):
                root, target = Node(1), Node(2)
                root.children = [target]
                if unavailable:
                    root.GetRuntimeId = Mock(side_effect=RuntimeError('元素已失效'))
                    target.GetRuntimeId = Mock(side_effect=RuntimeError('元素已失效'))
                else:
                    root.GetRuntimeId = target.GetRuntimeId = lambda: []
                self.assertIs(_find_by(root, lambda n: n is target), target)

    def test_sibling_cycle_across_wrappers_does_not_trap_enumeration(self):
        root, left, right, wrapped_left = Node(1), Node(2), Node(3), Node(2)
        root.GetFirstChildControl = Mock(return_value=left)
        left.next_sibling, right.next_sibling = right, wrapped_left
        wrapped_left.GetNextSiblingControl = Mock(side_effect=AssertionError('必须在重复节点处停止'))
        visited = []
        self.assertIsNone(_find_by(root, lambda n: visited.append(n.identity) or False))
        self.assertEqual(visited, [1, 3, 2])

    def test_deadline_is_checked_during_sibling_enumeration(self):
        root, first = Node(1), Node(2)
        root.GetFirstChildControl = Mock(return_value=first)
        first.GetNextSiblingControl = Mock(return_value=Node(3))
        with patch('wechatauto.uia_driver.time.monotonic', side_effect=[0, 0, 0, 2, 2]):
            self.assertIsNone(_find_by(root, lambda n: False, deadline=1))
        first.GetNextSiblingControl.assert_called_once()

    def test_moment_lookup_keeps_child_order_and_does_not_repeat_cycle(self):
        root, left, right = Node(1), Node(2), Node(3)
        root.children = [left, right]
        left.children = [root]
        seen = []
        self.assertIs(_find_descendant(root, lambda n: seen.append(n.identity) or n is right), right)
        self.assertEqual(seen, [1, 2, 3])

    def test_depth_limit_does_not_read_children_outside_limit(self):
        root = Node(1)
        root.children = [Node(2)]
        self.assertIsNone(_find_by(root, lambda n: False, max_depth=0))
        self.assertEqual(root.reads, 0)

    def test_expired_search_deadline_performs_no_tree_read(self):
        root = Node(1)
        self.assertIsNone(_find_by(root, lambda n: False, deadline=time.monotonic()-1))
        self.assertEqual(root.reads, 0)


class SearchScopeTests(unittest.TestCase):
    def setUp(self):
        self.main = Node(1, cls='mmui::MainWindow')
        self.engine = object.__new__(WeChatUIA)
        self.engine.hwnd = 22
        self.engine._bound_pid = 202
        self.engine._win = self.main
        self.engine._find_main = Mock(return_value=self.main)
        self.engine._pid_from_hwnd = Mock(side_effect=lambda h: {22:202,23:202,24:202,11:101}.get(h))
        self.engine._search_popup_hwnds = Mock(return_value=[])
        for name in ('GetRootControl', 'ListControl'):
            p = patch('wechatauto.uia_driver.auto.'+name, side_effect=AssertionError('禁止全桌面搜索'))
            p.start()
            self.addCleanup(p.stop)

    def test_new_search_anchor_is_found_inside_bound_window(self):
        result = Node(2, aid='MainView.search_list', kind='ListControl')
        self.main.children = [result]
        self.assertIs(self.engine._find_search_list(.05), result)

    def test_missing_result_never_returns_other_account_list(self):
        self.assertIsNone(self.engine._find_search_list(.01))
        self.engine._find_main.assert_called()

    def test_replaced_window_does_not_use_stale_cached_root(self):
        self.main.children = [Node(2, aid='search_list', kind='ListControl')]
        self.engine._find_main.return_value = None
        self.assertIsNone(self.engine._find_search_list(.01))
        self.assertEqual(self.main.reads, 0)

    def test_owned_popup_is_searched_but_foreign_process_is_not(self):
        popup = Node(3, hwnd=23)
        result = Node(4, aid='search_list', kind='ListControl', hwnd=23)
        popup.children = [result]
        self.engine._search_popup_hwnds.return_value = [23,11]
        with patch('wechatauto.uia_driver.auto.ControlFromHandle', return_value=popup) as anchor:
            self.assertIs(self.engine._find_search_list(.05), result)
        anchor.assert_called_once_with(23)

    def test_popup_enumeration_requires_same_process_and_owner_chain(self):
        self.engine._search_popup_hwnds = WeChatUIA._search_popup_hwnds.__get__(self.engine)
        def enum(callback, arg):
            for hwnd in (11,22,23,24):
                callback(hwnd,arg)
        with patch('wechatauto.uia_driver.win32gui.EnumWindows',side_effect=enum), \
             patch('wechatauto.uia_driver.win32gui.IsWindowVisible',return_value=True), \
             patch('wechatauto.uia_driver.win32gui.GetWindow',side_effect=lambda h,flag:{23:22,24:0}.get(h,0)):
            self.assertEqual(self.engine._search_popup_hwnds(22,202),[23])

    def test_owned_menu_filters_wrong_pid_and_ambiguous_or_disabled_actions(self):
        item = Node(10, cls='mmui::XMenuView', name='引用', kind='MenuItemControl')
        popup = Node(9, cls='mmui::XMenu', hwnd=23, children=[item])
        popup.ProcessId = 202
        self.engine._search_popup_hwnds.return_value = [23, 11]
        self.engine._anchor = Mock(return_value=popup)
        self.assertIs(self.engine._uia_find_menu_item('引用'), item)
        self.engine._anchor.assert_called_once_with(23)
        self.assertIsNone(self.engine._uia_find_menu_item('引'))
        popup.ProcessId = 101
        self.assertIsNone(self.engine._uia_find_menu_item('引用'))
        popup.ProcessId = 202
        item.IsEnabled = False
        self.assertIsNone(self.engine._uia_find_menu_item('引用'))
        item.IsEnabled = True
        popup.children.append(Node(11, cls=item.ClassName, name='引用'))
        self.assertIsNone(self.engine._uia_find_menu_item('引用'))


class ChatTree(unittest.TestCase):
    """4.2.2.13 的关键层级，省略非关键面板，不使用聊天样本。"""
    def setUp(self):
        self.edit = Node(18, cls='mmui::ChatInputField', aid='chat.chat_input_field',
                         name='会话(2)', kind='EditControl')
        self.button = Node(20, cls='mmui::XOutlineButton', name='发送', kind='ButtonControl')
        self.button.IsEnabled = False
        self.title = Node(22, aid='chat.current_chat_name_label',
                          name='会话(2)', kind='TextControl')
        self.messages = Node(116, aid='chat.chat_message_list', kind='ListControl')
        self.panel = Node(15, cls='mmui::ChatInputView')
        def wrap(child, depth, parent_depth):
            for i in reversed(range(parent_depth+1, depth)):
                child = Node((child.identity, i), children=[child])
            return child
        self.panel.children = [wrap(self.edit, 18, 15), wrap(self.button, 20, 15)]
        self.page = Node(12, cls='mmui::ChatMessagePage', children=[
            wrap(self.title, 22, 12), wrap(self.panel, 15, 12), wrap(self.messages, 16, 12)])
        self.main = Node(0, cls='mmui::MainWindow', children=[wrap(self.page, 12, 0)])
        self.u = object.__new__(WeChatUIA)
        self.u.hwnd, self.u._bound_pid, self.u._win = 22, 202, self.main
        self.u._candidate_hwnds = Mock(return_value=[22])
        self.u._find_main = Mock(return_value=self.main)
        self.u.ensure_window = Mock(return_value=True)


class ChatLayoutTests(ChatTree):
    def test_call_requires_one_bound_button_and_the_requested_menu(self):
        call = Node(48, aid='page.title.voip_button', kind='ButtonControl')
        self.page.children.append(call)
        self.main.ProcessId = call.ProcessId = 202
        item = Node(49, name='视频通话', aid='XMenuItem', kind='MenuItemControl')
        item.ProcessId = 202
        self.u._pid_from_hwnd = Mock(return_value=202)
        self.u._uia_click_menu_item = Mock(return_value=True)
        self.u._click_ctrl = Mock(return_value=True)
        self.u._uia_find_menu_item = Mock(side_effect=lambda name:
            item if name == item.Name and self.u._click_ctrl.called else None)
        with patch('wechatauto.uia_driver.win32gui') as windows, patch('time.sleep'), \
                patch('wechatauto.rhythm.gate'), patch('wechatauto.rhythm.nap'):
            windows.GetForegroundWindow.return_value = 22
            self.assertTrue(self.u.voice_call(self.edit.Name, video=True))
            self.u._click_ctrl.assert_called_once_with(call)
            self.u._uia_click_menu_item.assert_called_once_with(item)
            self.u._click_ctrl.reset_mock()
            duplicate = Node(50, aid='other.voip_button', kind='ButtonControl')
            duplicate.ProcessId = 202
            self.page.children.append(duplicate)
            self.assertFalse(self.u.voice_call(self.edit.Name))
            self.u._click_ctrl.assert_not_called()
            self.page.children.pop()
            windows.GetForegroundWindow.return_value = 11
            self.assertFalse(self.u.voice_call(self.edit.Name))
            self.u._click_ctrl.assert_not_called()

    def test_fuzzy_contact_search_cannot_expand_to_an_unrelated_name(self):
        with patch('wechatauto.db.WeChatDB') as db:
            db.return_value.search_contact.return_value = [
                dict(username='someone_else', nick_name='不应打开', remark='目标的同学'),
                dict(username='目标', nick_name='同事', remark='工作联系')]
            self.assertEqual(self.u._resolve_search_keyword('目标'), ['目标', '工作联系', '同事'])
            self.assertEqual(self.u._resolve_search_keyword('同'), ['同'])

    def test_recall_never_clicks_screen_text_when_the_owned_menu_is_missing(self):
        self.main.ProcessId = 202
        self.u._pid_from_hwnd = Mock(return_value=202)
        self.u._owned_menus = Mock(return_value=[])
        self.u._right_click_latest_row = Mock(return_value=(40, 50))
        self.u._uia_find_menu_item = Mock(return_value=None)
        self.u._uia_click_menu_item = Mock()
        self.u._set_cursor = self.u._right_click = self.u._left_click = Mock()
        with patch('wechatauto.uia_driver.win32gui') as windows, \
                patch('wechatauto.rhythm.gate'), patch('wechatauto.rhythm.nap'), \
                patch('PIL.ImageGrab.grab') as screenshot, \
                patch('wechatauto.guia.ScreenOCR.recognize', return_value=[('撤回', 0, 0, 60, 20)]):
            windows.GetForegroundWindow.return_value = 22
            self.assertFalse(self.u.recall_last_message(self.title.Name))
            screenshot.assert_not_called()
            self.u._left_click.assert_not_called()
            item = Node(91, name='撤回', kind='MenuItemControl')
            item.ProcessId = 202
            self.u._uia_find_menu_item.side_effect = [None, item]
            self.assertTrue(self.u.recall_last_message(self.title.Name))
            self.u._uia_click_menu_item.assert_called_once_with(item)

    def test_deep_dump_diagnostics_and_node_budget(self):
        out = io.StringIO()
        with patch('sys.stdout', out):
            self.u.dump(redact=True)
        self.assertIn('ChatInputField', out.getvalue())
        self.assertIn('XOutlineButton', out.getvalue())
        self.assertNotIn(self.edit.Name, out.getvalue())
        with patch('sys.stdout', io.StringIO()) as short:
            self.u.dump(max_nodes=3)
            self.assertEqual(len(short.getvalue().splitlines()), 3)
        self.u.ensure_window.assert_not_called()
        report = self.u.describe_layout()
        for anchor, depth in [('chat_input', 18), ('send_button', 20), ('chat_title', 22),
                              ('message_list', 16)]:
            self.assertEqual(report['depths'][anchor], depth)
            self.assertTrue(report['anchors'][anchor])
        self.assertFalse(report['truncated'])
        self.assertTrue(self.u.describe_layout(max_nodes=4)['truncated'])
        self.assertIs(self.u._message_list(), self.messages)

    def test_never_send_via_search_remark_or_forward_editor(self):
        for aid in ('remark', 'leave_message_view.chat_input_field', 'chat_input_field.child'):
            self.edit.ClassName = 'mmui::XValidatorTextEdit'
            self.edit.AutomationId = aid
            self.assertIsNone(self.u._chat_input())
        self.edit.Name = '搜索'
        self.assertIsNone(self.u._search_box_present(self.main))

    def test_distinct_visible_composers_and_foreign_buttons_are_ambiguous(self):
        other = Node(45, kind='EditControl', aid='chat_input_field', name='其他会话')
        self.main.children.append(other)
        self.assertIsNone(self.u._chat_input())
        other.IsOffscreen = True
        self.assertIs(self.u._chat_input(), self.edit)
        self.panel.children.pop()
        self.main.children.append(self.button)
        self.assertIsNone(self.u.describe_layout()['anchors']['send_button'])

    def test_visible_session_rows_use_exact_first_line_under_session_list(self):
        row = Node(81, cls='mmui::ChatSessionCell', kind='ListItemControl',
                   name='会话(2)\n摘要', aid='session_item_测试')
        other = Node(82, cls=row.ClassName, name='会话(2)\n其他', kind=row.ControlTypeName)
        sessions = Node(80, aid='left.session_list', cls='mmui::XTableView',
                        kind='ListControl', children=[row])
        self.main.children.extend([sessions, other])
        self.assertIs(self.u._session_row('会话(2)'), row)
        self.assertIs(self.u._session_row('测试'), row)
        self.assertIsNone(self.u._session_row('会话'))
        self.assertIsNone(self.u._session_row('摘要'))
        sessions.children.append(other)
        self.assertIsNone(self.u._session_row('会话(2)'))

    def test_search_sections_refuse_history_and_ambiguous_exact_hits(self):
        keyword = '文件传输助手'
        cell = Node(32, name=keyword, cls='mmui::XTableCell', kind='ListItemControl')
        history = Node(34, name=keyword, aid='search_item_history', kind='ListItemControl')
        results = Node(30, children=[Node(31, name='功能'), cell,
                                     Node(33, name='聊天记录'), history])
        self.u._find_search_list = Mock(return_value=results)
        self.assertEqual([r['cell'] for r in self.u._collect_results(keyword)], [cell])
        self.u._resolve_search_keyword = Mock(return_value=[keyword])
        self.u.back_to_chat_tab = self.u._set_text = Mock(return_value=True)
        self.u._search_box = Mock(return_value=Node(35))
        self.u._click_ctrl = Mock(return_value=True)
        results.children = [Node(36, name='联系人'), history,
                            Node(37, name=keyword, aid='search_item_other', kind='ListItemControl')]
        with patch('wechatauto.uia_driver.rhythm.nap'):
            for kwargs in ({}, {'index': 9}, {'section': '群聊'}):
                self.assertFalse(self.u.open_chat(keyword, **kwargs))
                self.u._click_ctrl.assert_not_called()


class BackgroundTests(ChatTree):
    def setUp(self):
        super().setUp()
        self.writes, self.clicks = [], []
        self.value = SimpleNamespace(Value='', IsReadOnly=False, SetValue=Mock())
        self.edit.GetValuePattern = lambda: self.value
        self.edit.GetLegacyIAccessiblePattern = lambda: self.legacy
        self.legacy = SimpleNamespace(SetValue=self.write, Value='')
        for c in (self.main, self.edit, self.button):
            c.ProcessId = 202
            c.BoundingRectangle = SimpleNamespace(left=60, right=100, top=50, bottom=80)
        self.u._pid_from_hwnd = lambda h: 202 if h == 22 else 101
        self.u._search_popup_hwnds = Mock(return_value=[])
        self.gui = object.__new__(WeChatGUI)
        self.gui.main_hwnd, self.gui.pid = 22, 202
        self.gui._get_uia = self.gui.ensure_visible = self.gui.input_text = Mock(
            side_effect=AssertionError('后台发送禁止置前、OCR 及键盘回退'))
        self.gui._get_pid = self.u._pid_from_hwnd
        self.gui._current_chat = self.edit.Name
        self.gui._last_input_box = (0, 0, 10, 10)
        for p in (patch.object(WxParam, 'BACKGROUND_SEND', True, create=True),
                  patch('wechatauto.uia_driver.WeChatUIA', return_value=self.u),
                  patch('wechatauto._uia_send.win32api.GetLastInputInfo', return_value=1),
                  patch('wechatauto.rhythm.gate'), patch('time.sleep')):
            p.start()
            self.addCleanup(p.stop)
        windows = patch('wechatauto._uia_send.gui')
        self.windows = windows.start()
        self.addCleanup(windows.stop)
        self.windows.IsWindowVisible.return_value = self.windows.IsWindowEnabled.return_value = True
        self.windows.IsIconic.return_value = False
        self.windows.GetForegroundWindow.return_value = 11
        self.windows.GetClientRect.return_value = (0, 0, 200, 200)
        self.windows.ScreenToClient.side_effect = lambda h, pt: pt
        self.windows.PostMessage.side_effect = self.post
        self.windows.GetWindowLong.return_value = 0
        self.windows.GetWindow.return_value = 22
        self.clock = 0
        def tick():
            self.clock += .001
            return self.clock
        p = patch('time.monotonic', tick)
        p.start()
        self.addCleanup(p.stop)

    def write(self, text):
        self.writes.append(text)
        self.value.Value = self.legacy.Value = text
        self.button.IsEnabled = bool(text)

    def post(self, hwnd, msg, key, coords):
        if msg == 0x202:
            self.clicks.append(hwnd)
            self.value.Value = self.legacy.Value = ''
            self.button.IsEnabled = False

    def send(self, text='文字🐋\n𠮷'):
        return self.gui.send_msg(text, self.title.Name)

    def test_unicode_is_written_whole_and_sent_once_without_foreground_or_enter(self):
        self.assertTrue(self.send())
        self.assertEqual(self.writes, ['文字🐋\n𠮷'])
        self.assertEqual(self.clicks, [22])
        self.value.SetValue.assert_not_called()
        self.u.ensure_window.assert_not_called()
        self.assertEqual(self.value.Value, '')

    def test_background_rejects_media_and_menus_before_any_side_effect(self):
        self.gui._send_watermark = Mock()
        with patch('wechatauto._uia_send.file_drop') as drop:
            for method in (self.gui.send_image, self.gui.send_file,
                           self.gui.quote_msg, self.gui.reply_msg):
                result = method(__file__, self.title.Name, verify=True)
                self.assertFalse(result)
                self.assertIn('前台', result['message'])
            self.assertFalse(self.gui.at_member('成员', '正文', verify=True))
        self.gui._send_watermark.assert_not_called()
        self.gui._get_uia.assert_not_called()
        self.windows.ShowWindow.assert_not_called()
        self.windows.PostMessage.assert_not_called()
        drop.assert_not_called()

    def test_background_blocks_legacy_split_input_and_submit(self):
        gui = object.__new__(WeChatGUI)
        blocked = Mock(side_effect=AssertionError('后台不能点击、粘贴或投递全局回车'))
        gui.get_input_box = gui.wx_click = gui._pending_text_ok = blocked
        gui._uia_edit_control = gui.copy_files_to_clipboard = blocked
        for method, args in ((gui.focus_input, ()), (gui.input_text, ('文字',)),
                             (gui.click_send, ()), (gui._paste_attachment_and_send, (__file__,)),
                             (gui._paste_attachment_and_send_uia, (self.edit, __file__))):
            with self.subTest(method=method.__name__):
                self.assertFalse(method(*args))
        blocked.assert_not_called()

    def test_foreground_file_requires_one_new_owned_menu_and_one_object(self):
        from wechatauto._uia_send import send
        menu = self.foreground_menu('粘贴')
        def post(hwnd, msg, key, coords):
            if msg == 0x205:
                self.u._owned_menus.return_value = [menu]
            elif hwnd == 23 and msg == 0x202:
                self.u._owned_menus.return_value = []
                self.write('\ufffc')
            else:
                self.post(hwnd, msg, key, coords)
        self.windows.PostMessage.side_effect = post
        with patch('wechatauto._uia_send.file_drop') as drop:
            self.assertTrue(send(self.u, self.title.Name, path=__file__), self.u._send_error)
            self.assertEqual(self.writes, ['\ufffc'])
            self.assertEqual(self.clicks, [22])
            self.u._owned_menus.return_value = [menu]
            self.assertFalse(send(self.u, self.title.Name, path=__file__))
            drop.assert_called_once()
            self.assertEqual(self.clicks, [22])

    def test_missing_watermark_does_not_authorize_matching_an_old_row(self):
        self.gui._send_watermark = Mock(return_value=None)
        self.gui._wait_landed = Mock(return_value=True)
        self.assertFalse(self.gui.send_msg('测试', self.edit.Name, verify=True))
        self.gui._wait_landed.assert_not_called()
        self.assertLessEqual(len(self.clicks), 1)

    def test_background_chatwith_only_confirms_the_open_panel(self):
        wx = object.__new__(WeChat)
        wx._gui, wx._db = self.gui, Mock()
        self.gui.get_input_box = Mock(side_effect=AssertionError('不能调用截图定位'))
        self.u._click_ctrl = Mock()
        with patch('wechatauto.wx._resolve_wxid', return_value='peer'):
            self.assertEqual(wx.ChatWith(self.title.Name), self.title.Name)
            self.assertIsNone(wx.ChatWith('另一会话'))
        self.u.ensure_window.assert_not_called()
        self.u._click_ctrl.assert_not_called()
        self.windows.PostMessage.assert_not_called()
        self.gui._get_uia.assert_not_called()

    def test_native_id_requires_matching_visible_row_without_clicking_it(self):
        row = Node(50, cls='mmui::ChatSessionCell', kind='ListItemControl',
                   aid='list.session_item_account', name=self.title.Name + '\n摘要')
        row.ProcessId = 202
        selected = SimpleNamespace(IsSelected=False)
        row.GetSelectionItemPattern = lambda: selected
        sessions = Node(51, aid='main.session_list', kind='ListControl', children=[row])
        self.main.children.append(sessions)
        self.assertFalse(self.gui.send_msg('内容', 'account'))
        self.assertEqual(self.writes, [])
        selected.IsSelected = True
        self.assertTrue(self.gui.send_msg('内容', 'account'))
        self.gui._send_watermark = Mock(side_effect=lambda _: setattr(selected, 'IsSelected', False))
        self.assertFalse(self.gui.send_msg('内容', 'account', verify=True))
        self.assertEqual(self.writes, ['内容'])
        selected.IsSelected = True
        sessions.children.append(Node(52, cls=row.ClassName, name=self.title.Name))
        self.assertFalse(self.gui.send_msg('内容', 'account'))
        self.assertEqual(self.clicks, [22])

    def test_file_marker_after_new_user_input_is_neither_sent_nor_erased(self):
        from wechatauto._uia_send import _Composer, send
        self.windows.GetForegroundWindow.return_value = 22
        def paste(composer, expected, **kw):
            self.write(expected)
            composer.pasted = True
            composer.window.last_click = 0
        with patch.object(_Composer, '_paste', paste):
            self.assertFalse(send(self.u, self.title.Name, path=__file__))
        self.assertIn('草稿', self.u._send_error)
        self.assertEqual(self.writes, ['\ufffc'])
        self.assertEqual(self.clicks, [])

    def test_background_public_actions_stop_before_opening_any_foreground_menu(self):
        wx = object.__new__(WeChat)
        wx._gui, wx.who = self.gui, self.edit.Name
        wx._forward = wx._labels = Mock(side_effect=AssertionError('不能打开选人窗口'))
        for action, args in ((wx.VoiceCall, ()), (wx.Poke, ()), (wx.RecallLastMessage, ()),
                             (wx.SendToLabel, ('内容', '标签')), (wx.ForwardToLabel, ('标签',)),
                             (wx.ForwardMessage, ('甲',)), (wx.ForwardFavorite, ('乙',))):
            with self.subTest(action=action.__name__):
                result = action(*args)
                self.assertFalse(result)
                self.assertIn('前台', result['message'])
        self.gui._get_uia.assert_not_called()
        self.u._right_click_latest_row = Mock(return_value=None)
        with patch('wechatauto.rhythm.nap'):
            for action in (self.u.voice_call, self.u.poke, self.u.recall_last_message):
                self.assertFalse(action())
        self.u.ensure_window.assert_not_called()
        self.u._right_click_latest_row.assert_not_called()

    def test_foreground_rechecks_who_after_ensuring_the_window(self):
        WxParam.BACKGROUND_SEND = False
        self.windows.GetForegroundWindow.return_value = 22
        wanted = self.title.Name
        def switch():
            self.edit.Name = self.title.Name = '另一会话'
            return True
        self.u.ensure_window.side_effect = switch
        self.u.open_chat = Mock(return_value=False)
        self.assertFalse(self.u.send_text_to('测试', wanted))
        self.assertEqual(self.writes, [])
        self.assertEqual(self.clicks, [])

    def foreground_menu(self, label):
        self.windows.GetForegroundWindow.return_value = 22
        self.u._pid_from_hwnd = lambda h: 202 if h in (22, 23, 24) else 101
        item = Node(29, aid='menu.XMenuItem', kind='MenuItemControl', name=label, hwnd=23)
        item.ProcessId, item.BoundingRectangle = 202, self.edit.BoundingRectangle
        menu = Node(28, cls='mmui::XMenu', hwnd=23, children=[item])
        self.u._owned_menus = Mock(return_value=[])
        return menu

    def test_mention_popup_preserves_native_token_when_appending_text(self):
        from wechatauto._uia_send import send
        menu = self.foreground_menu('粘贴')
        self.edit.HasKeyboardFocus = True
        row = Node(31, name='成员', kind='ListItemControl', hwnd=24)
        row.ProcessId, row.BoundingRectangle = 202, self.edit.BoundingRectangle
        pop = Node(30, cls='mmui::XPopover', aid='main.MentionPopover', hwnd=24,
                   children=[row])
        pop.ProcessId = 202
        self.u._anchor = Mock(return_value=pop)
        def post(hwnd, msg, key, coords):
            if msg == 0x102 and key == ord('@'):
                self.u._search_popup_hwnds.return_value = [24]
                self.write(self.value.Value + '@')
            elif hwnd == 24 and msg == 0x202:
                self.u._search_popup_hwnds.return_value = []
                self.write('@成员\u2005')
            elif msg == 0x205:
                self.u._owned_menus.return_value = [menu]
            elif hwnd == 23 and msg == 0x202:
                self.u._owned_menus.return_value = []
                self.write(self.value.Value + '答复🐋')
            elif msg == 0x202 and self.button.IsEnabled:
                self.post(hwnd, msg, key, coords)
        self.windows.PostMessage.side_effect = post
        with patch('wechatauto._uia_send.text_drop') as drop:
            self.assertTrue(send(self.u, self.title.Name, text='答复🐋', members=['成员']),
                            self.u._send_error)
            drop.assert_called_once_with('答复🐋')
        self.assertEqual(self.writes, ['@', '@成员\u2005', '@成员\u2005答复🐋'])
        self.assertEqual(self.clicks, [22])

    def test_mention_rejects_partial_and_duplicate_names(self):
        from wechatauto._uia_send import _mention_row, SendError
        for names in (['成员甲'], ['成员', '成员'], ['成员乙', '其他']):
            pop = Node(2, children=[Node(i+7, name=n, kind='ListItemControl')
                                    for i, n in enumerate(names)])
            with self.assertRaises(SendError):
                _mention_row(pop, '成员')

    def test_rich_message_entry_points_keep_ambiguous_results_out_of_ocr(self):
        self.gui._get_uia = Mock(return_value=self.u)
        with patch('wechatauto.uia_driver.WeChatUIA', WeChatUIA), \
                patch.object(WxParam, 'BACKGROUND_SEND', False), \
                patch('wechatauto._uia_send.send', return_value=False) as send:
            self.u._send_error, self.u._send_attempted = '目标不唯一', False
            result = self.gui.at_member(['甲', '@乙', '@甲'], '文本', self.title.Name)
            self.assertFalse(result)
            self.assertEqual(send.call_args.kwargs['members'], ['甲', '乙'])
            self.assertFalse(self.gui.reply_msg('正文', self.title.Name, target_text='目标'))
            self.assertEqual(send.call_args.kwargs['quote'], '目标')
            self.assertFalse(self.gui.quote_msg('正文'))
            self.assertEqual(send.call_args.kwargs['quote'], '')
            self.assertEqual(send.call_count, 3)
        self.gui.ensure_visible.assert_not_called()

    def test_quote_requires_one_visible_message_and_an_owned_quote_action(self):
        from wechatauto._uia_send import send
        menu = self.foreground_menu('引用')
        for index in range(2):
            row = Node(40+index, cls='mmui::ChatTextItemView', name='目标内容')
            row.ProcessId, row.BoundingRectangle = 202, self.edit.BoundingRectangle
            self.messages.children.append(row)
        self.u._row_content_point = Mock(return_value=(80, 65))
        self.assertFalse(send(self.u, self.title.Name, text='回复', quote='目标'))
        self.assertFalse(self.writes)
        self.windows.PostMessage.assert_not_called()
        self.messages.children.pop()
        def post(hwnd, msg, key, coords):
            if msg == 0x205:
                self.u._owned_menus.return_value = [menu]
            elif hwnd == 23 and msg == 0x202:
                self.u._owned_menus.return_value = []
            else:
                self.post(hwnd, msg, key, coords)
        self.windows.PostMessage.side_effect = post
        self.assertTrue(send(self.u, self.title.Name, text='回复', quote='目标'), self.u._send_error)
        self.assertEqual((self.writes, self.clicks), (['回复'], [22]))

    def test_existing_draft_missing_readback_or_wrong_title_prevents_any_write(self):
        for value in ('用户草稿', '\ufffc', ' ', None):
            self.value.Value = self.legacy.Value = value
            self.assertFalse(self.send())
            self.assertEqual(self.value.Value, value)
        self.value.Value = self.legacy.Value = ''
        self.title.Name = '另一会话'
        self.assertFalse(self.gui.send_msg('测试', self.edit.Name))
        self.assertEqual(self.writes, [])
        self.assertEqual(self.clicks, [])

    def test_pid_change_hidden_tray_and_foreground_takeover_are_rejected(self):
        self.gui.pid = 101
        self.assertFalse(self.send())
        self.gui.pid = 202
        self.windows.IsWindowVisible.return_value = False
        self.assertFalse(self.send())
        self.windows.IsWindowVisible.return_value = True
        self.windows.GetForegroundWindow.return_value = 22
        self.assertFalse(self.send())
        self.windows.ShowWindow.assert_not_called()
        self.assertEqual(self.writes, [])

    def test_changed_draft_is_never_erased_or_submitted(self):
        self.legacy.SetValue = lambda text: self.write(text + '用户补充')
        result = self.send()
        self.assertFalse(result)
        self.assertIn('草稿', result['message'])
        self.assertEqual(self.writes, ['文字🐋\n𠮷用户补充'])
        self.assertEqual(self.clicks, [])

    def test_unconfirmed_click_rolls_back_only_owned_draft_without_resend(self):
        self.windows.PostMessage.side_effect = lambda h, msg, *a: (
            self.clicks.append(h) if msg == 0x202 else None)
        with patch('wechatauto._uia_send.WAIT_CLEAR', .01):
            self.assertFalse(self.send())
        self.assertEqual(self.writes, ['文字🐋\n𠮷', ''])
        self.assertEqual(self.clicks, [22])
        self.assertEqual(self.value.Value, '')

    def test_delayed_input_and_disabled_button_are_polled_not_retyped(self):
        def stage(text):
            self.write(text)
            self.value.Value = ''
            self.button.IsEnabled = False
        self.legacy.SetValue = stage
        def advance(_):
            if not self.writes or self.clicks:
                return
            if not self.value.Value:
                self.value.Value = self.legacy.Value
            else:
                self.button.IsEnabled = True
        with patch('time.sleep', side_effect=advance):
            self.assertTrue(self.send())
        self.assertEqual(len(self.writes), 1)
        self.assertEqual(self.clicks, [22])

    def test_stale_editor_does_not_authorize_clearing_a_new_control(self):
        def replace(text):
            self.write(text)
            self.edit.identity = 701
        self.legacy.SetValue = replace
        self.assertFalse(self.send())
        self.assertEqual(len(self.writes), 1)
        self.assertEqual(self.clicks, [])

    def test_minimize_restore_does_not_activate_and_verify_timeout_cannot_resubmit(self):
        self.windows.IsIconic.side_effect = lambda h: not self.windows.ShowWindow.called
        self.gui._send_watermark = Mock(return_value={'seq': 1})
        self.gui._wait_landed = Mock(return_value=False)
        result = self.gui.send_msg('测试', self.edit.Name, verify=True)
        self.assertFalse(result)
        self.assertEqual(self.clicks, [22])
        self.assertEqual([a.args for a in self.windows.ShowWindow.call_args_list],
                         [(22, 4), (22, 7)])

    def test_truncated_readback_never_meets_a_similarity_threshold(self):
        self.legacy.SetValue = lambda text: self.write(text.replace('🐋', ''))
        with patch('wechatauto._uia_send.WAIT_READY', .01):
            self.assertFalse(self.send())
        self.assertEqual(self.clicks, [])

    def test_failed_write_after_setvalue_is_recovered_once(self):
        def fail(text):
            self.write(text)
            if text:
                raise RuntimeError('控件已写入但应答失败')
        self.legacy.SetValue = fail
        self.assertFalse(self.send())
        self.assertEqual(self.writes, ['文字🐋\n𠮷', ''])
        self.assertEqual(self.clicks, [])


class ClipboardTests(unittest.TestCase):
    def setUp(self):
        from wechatauto import _file_drop as drop
        self.drop = drop
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.cb = cb = stack.enter_context(patch.object(drop, 'cb'))
        self.gui = stack.enter_context(patch.object(drop, 'gui'))
        self.lib = stack.enter_context(patch.object(drop.ctypes, 'WinDLL')).return_value
        stack.enter_context(patch.object(drop.win32api, 'GetModuleHandle', return_value=1))
        self.gui.CreateWindow.return_value = cb.GetClipboardOwner.return_value = 22
        cb.GetClipboardSequenceNumber.return_value = 27
        cb.GetClipboardData.return_value = (str(Path(__file__).resolve()),)
        cb.RegisterClipboardFormat.return_value = 0xc001
        cb.EnumClipboardFormats.side_effect = [drop.wc.CF_UNICODETEXT, 0]
        cb.GetClipboardDataHandle.return_value = 42
        cb.error = OSError
        self.lib.GlobalSize.return_value = 10
        self.lib.OleDuplicateData.return_value = 43

    def test_exception_restores_all_owned_formats(self):
        with self.assertRaises(RuntimeError), self.drop.file_drop(__file__) as verify:
            verify()
            raise RuntimeError('菜单已关闭')
        self.cb.SetClipboardData.assert_called_with(self.drop.wc.CF_UNICODETEXT, 43)
        self.lib.GlobalFree.assert_not_called()
        self.gui.DestroyWindow.assert_called_once_with(22)

    def test_mention_body_round_trips_as_unicode(self):
        self.cb.GetClipboardData.return_value = '正文🐋'
        with self.drop.text_drop('正文🐋') as verify:
            verify()
        self.cb.SetClipboardData.assert_any_call(self.drop.wc.CF_UNICODETEXT, '正文🐋')
        self.cb.SetClipboardData.assert_called_with(self.drop.wc.CF_UNICODETEXT, 43)

    def test_new_user_copy_is_never_overwritten(self):
        with self.drop.file_drop(__file__) as verify:
            self.cb.GetClipboardSequenceNumber.return_value = 28
            with self.assertRaises(self.drop.ClipboardError):
                verify()
        self.cb.EmptyClipboard.assert_called_once()
        self.lib.GlobalFree.assert_called_once_with(43)

    def test_unsupported_or_busy_clipboard_is_left_intact(self):
        self.cb.EnumClipboardFormats.side_effect = [self.drop.wc.CF_BITMAP, 0]
        with self.assertRaises(self.drop.ClipboardError), self.drop.file_drop(__file__):
            self.fail('不能粘贴')
        self.cb.OpenClipboard.side_effect = OSError()
        with patch('time.monotonic', side_effect=[0, 1]), \
                self.assertRaises(self.drop.ClipboardError), self.drop.file_drop(__file__):
            self.fail('不能粘贴')
        self.cb.EmptyClipboard.assert_not_called()


class ReceiptTests(unittest.TestCase):
    def setUp(self):
        self.gui = object.__new__(WeChatGUI)
        self.db = Mock()
        self.gui._get_db = lambda: self.db
        self.db.get_self_info.return_value = {'username': 'self'}
        self.db.search_contact.return_value = [{'username':'room'}]
        self.row = dict(sort_seq=9, local_id=2, sender_id=7,
                        sender_username='self', content='测试', type='文本')
        self.db.get_messages.return_value = self.db.get_new_messages.return_value = [self.row]
        self.before = {'username': 'room', 'seq': 9, 'ids': {(9, 1)}}

    def test_text_sender_uses_resolved_account_even_when_local_numbers_differ(self):
        self.assertTrue(self.gui._verify_sent('测试', 'room', after=self.before))
        self.row.update(sender_id=2, sender_username='other')
        self.assertFalse(self.gui._verify_sent('测试', 'room', after=self.before))

    def test_fuzzy_or_ambiguous_contact_is_never_a_receipt(self):
        hits = [dict(username='one', remark='同学家人'), dict(username='two', remark='同学')]
        self.db.search_contact.return_value = hits
        self.assertEqual(self.gui._verify_usernames('同学'), ['two'])
        hits[0]['remark'] = '同学'
        self.assertIsNone(self.gui._send_watermark('同学'))
        self.assertIsNone(self.gui._send_watermark('同'))
        self.assertEqual(self.gui._verify_usernames('文件传输助手'), ['filehelper'])

    def test_watermark_covers_all_rows_in_attachment_window_and_empty_chat(self):
        rows = [dict(self.row, type='图片', local_id=i) for i in range(8)]
        self.db.get_messages.side_effect = lambda who, limit: rows[:limit]
        before = self.gui._send_watermark('room')
        with patch('time.time', side_effect=[0, 0, 99]), patch('time.sleep'):
            self.assertFalse(self.gui._verify_attachment_sent('old.png', 'room', before))
        rows.clear()
        self.assertEqual(self.gui._send_watermark('room'),
                         {'username': 'room', 'seq': 0, 'ids': set()})
        self.db.get_messages.side_effect = OSError()
        self.assertIsNone(self.gui._send_watermark('room'))

    def test_gif_can_land_as_sticker_but_old_rows_and_other_senders_do_not_confirm(self):
        self.row.update(type='动画表情')
        def verify(name):
            with patch('time.time', side_effect=[0, 0, 99]), patch('time.sleep'):
                return self.gui._verify_attachment_sent(name, 'room', self.before)
        self.assertTrue(verify('test.GIF'))
        self.assertFalse(verify('test.png'))
        self.row.update(sender_username='other')
        self.assertFalse(verify('test.gif'))
        self.row.update(sender_username='self', local_id=1)
        self.assertFalse(verify('test.gif'))
        self.row.update(type='图片', local_id=2, sort_seq=8)
        self.assertFalse(verify('test.gif'))
        self.row.update(sort_seq=10)
        self.assertTrue(verify('test.png'))


class WindowIsolationTests(unittest.TestCase):
    def setUp(self):
        self.wx = wx = object.__new__(WeChat)
        wx._gui = gui = object.__new__(WeChatGUI)
        wx._db = Mock()
        wx._db.search_contact.return_value = []
        gui.main_hwnd, gui.pid = 22, 202
        gui._input = SimpleNamespace(_user32=Mock())
        gui._get_pid = lambda h: 202 if h in (22, 23, 24) else 101
        gui._find_render_window = lambda h: h
        gui._update_render_rect = Mock()
        gui._get_uia = Mock(side_effect=AssertionError('列出独立窗不需要置前'))
        self.roots = {}
        for h in (23, 24, 25):
            row = Node(h, hwnd=h, cls='mmui::ChatSingleWindow', name='甲')
            row.ProcessId = gui._get_pid(h)
            self.roots[h] = row
        self.roots[24].ClassName = 'mmui::SearchMsgUniqueChatWindow'
        wx._list_top_windows = lambda: [dict(hwnd=h, cls='QtWindow', title='甲')
                                        for h in self.roots]
        p = patch.object(WeChatUIA, '_anchor', side_effect=self.roots.get)
        p.start()
        self.addCleanup(p.stop)

    def test_standalone_does_not_rebind_main_or_accept_history_or_foreign_pid(self):
        chats = self.wx.GetAllSubWindow()
        self.assertEqual([(c.who, c._gui.main_hwnd) for c in chats], [('甲', 23)])
        self.assertEqual(self.wx.GetSubWindow('甲')._gui.main_hwnd, 23)
        self.wx._open_chat_window = Mock(return_value=23)
        chat = self.wx.ChatWindow('甲')
        self.assertEqual(chat._gui.main_hwnd, 23)
        self.assertEqual(self.wx._gui.main_hwnd, 22)
        self.assertIsNot(chat._gui, self.wx._gui)
        self.assertFalse(chat._gui._reacquire_main_window())

    def test_ambiguous_close_and_background_open_never_send_global_keys(self):
        self.roots[24].ClassName = 'mmui::ChatSingleWindow'
        with patch('ctypes.windll.user32') as user32, patch('time.sleep'):
            self.assertFalse(self.wx.CloseChatWindow('甲'))
            self.assertIsNone(self.wx.GetSubWindow('甲'))
            with patch.object(WxParam, 'BACKGROUND_SEND', True):
                self.assertIsNone(self.wx.ChatWindow('甲'))
                self.assertIsNone(self.wx.ChatWindow('乙'))
            user32.keybd_event.assert_not_called()

    def test_similar_name_or_unrelated_rendered_panel_never_confirms_a_switch(self):
        gui = self.wx._gui
        gui._get_uia = Mock(return_value=Mock(current_chat=Mock(return_value='项目二群')))
        self.assertFalse(gui._chat_is_open('项目'))
        gui._pane_has_content = Mock(return_value=True)
        with patch('time.sleep'):
            self.assertFalse(gui._chat_open_confirmed('另一个会话'))

    def test_close_targets_the_one_confirmed_window_without_global_keystrokes(self):
        root = self.roots[23]
        root.GetWindowPattern = Mock()
        self.wx._gui._input._user32.IsWindow.return_value = False
        with patch('ctypes.windll.user32') as user32, patch('time.sleep'):
            self.assertTrue(self.wx.CloseChatWindow('甲'))
            root.GetWindowPattern.return_value.Close.assert_called_once_with()
            user32.keybd_event.assert_not_called()

    def test_auto_discovery_rejects_foreign_titles_and_multiple_accounts(self):
        gui = self.wx._gui
        u = gui._input._user32
        names = {22: '微信（2）', 23: '微信聊天记录', 25: '微信'}
        u.EnumWindows.side_effect = lambda cb, arg: [cb(h, arg) for h in names]
        u.GetWindowTextW.side_effect = lambda h, buf, size: setattr(buf, 'value', names[h])
        u.GetClassNameW.side_effect = lambda h, buf, size: setattr(buf, 'value', 'QtWindow')
        u.IsWindowVisible.return_value = u.IsWindow.return_value = u.IsIconic.return_value = True
        gui._process_name = lambda pid: 'weixin.exe' if pid == 202 else 'other.exe'
        self.assertEqual(gui._find_main_window('微信'), 22)
        names[23] = 'Weixin'
        self.assertFalse(gui._find_main_window('微信'))
        names.pop(22)
        names.pop(23)
        self.assertFalse(gui._find_main_window('微信'))


class LegacyWrapperTests(unittest.TestCase):
    def setUp(self):
        from wechatauto.ui.chatbox import ChatBox
        from wechatauto.ui.main import WeChatSubWnd
        self.root = object.__new__(WeChatSubWnd)
        self.root.root = self.root
        self.root.control = SimpleNamespace(NativeWindowHandle=22, ProcessId=202,
                                            ClassName='mmui::ChatSingleWindow', Name='甲')
        self.root._pid = 202
        self.box = self.root._chat_api = object.__new__(ChatBox)
        self.box.root = self.box.parent = self.root
        self.box.clear_edit = self.box._show = Mock(side_effect=AssertionError('不应清空或激活'))
        self.gui = Mock(pid=202, main_hwnd=22)
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch('wechatauto.guia.WeChatGUI', return_value=self.gui))
        self.pid = stack.enter_context(patch.object(WeChatUIA, '_pid_from_hwnd', return_value=202))

    def test_chatbox_delegates_once_instead_of_clearing_or_repeating_input(self):
        self.gui.send_msg.return_value = WxResponse.failure('未确认')
        self.assertFalse(self.root.send_msg('正文', '甲'))
        self.gui.send_msg.assert_called_once_with('正文', '甲')
        self.root.send_msg('正文', '甲', at=['成员'])
        self.gui.at_member.assert_called_once_with(['成员'], '正文', '甲')
        self.gui.send_file.return_value = WxResponse.failure('未确认')
        self.assertFalse(self.root.send_files(['a.png', 'b.gif'], '甲'))
        self.gui.send_file.assert_called_once_with('a.png', '甲')

    def test_chatbox_stops_when_window_is_reused(self):
        self.pid.return_value = 303
        self.assertFalse(self.box.send_text('正文'))
        self.gui.send_msg.assert_not_called()

    def test_legacy_lookup_checks_window_class_pid_and_ambiguous_titles(self):
        from wechatauto.ui.main import WeChatSubWnd
        roots = {i: Mock(NativeWindowHandle=i, ProcessId=202, Name='甲',
                         ClassName='mmui::ChatSingleWindow') for i in (22, 23, 24)}
        roots[23].ClassName = 'mmui::SearchMsgUniqueChatWindow'
        roots[24].ProcessId = 303
        with patch('wechatauto.ui.main.GetAllWindows', return_value=[
                (i, 'QtWindow', '甲') for i in roots]), \
                patch('wechatauto.ui.main.uia.ControlFromHandle', side_effect=roots.get), \
                patch('win32gui.IsWindow', return_value=True), \
                patch('win32gui.GetClassName', return_value='QtWindow'), \
                patch('win32gui.GetWindowText', return_value='甲'), \
                patch('win32gui.IsWindowVisible', return_value=True), \
                patch('wechatauto.ui.main.ChatBox'):
            self.assertIs(WeChatSubWnd('甲', self.root, timeout=0).control, roots[22])
            roots[23].ClassName = 'mmui::ChatSingleWindow'
            self.assertIsNone(WeChatSubWnd('甲', self.root, timeout=0).control)
            self.assertIsNone(WeChatSubWnd(24, self.root, timeout=0).control)

    def test_session_double_click_requires_exact_unique_row_with_bounded_wait(self):
        from wechatauto.ui.sessionbox import SessionBox
        session = object.__new__(SessionBox)
        session.root = self.root
        session.switch_chat = Mock(return_value='甲')
        session.session_list = Mock()
        row = Mock(content='甲团队')
        row.name = '甲团队'
        session.get_session = Mock(return_value=[row])
        with patch('time.sleep'), patch('time.monotonic', side_effect=[0, .1, 20]), \
                patch('wechatauto.ui.sessionbox.uia.IsElementInWindow', return_value=True):
            self.assertFalse(session.open_separate_window('甲'))
        row.double_click.assert_not_called()
        row.name = '甲'
        with patch('wechatauto.ui.sessionbox.uia.IsElementInWindow', return_value=True):
            session.get_session.return_value = [row, row]
            self.assertFalse(session.open_separate_window('甲'))
            session.get_session.return_value = [row]
            self.assertTrue(session.open_separate_window('甲'))
        row.double_click.assert_called_once_with()


class DispatchTests(unittest.TestCase):
    def test_new_messages_keep_ties_across_polls_and_batch_boundaries(self):
        chat = object.__new__(Chat)
        chat._wxid, chat._last_seq, chat._db = 'peer', None, Mock()
        chat._db.get_self_info.return_value = {'username': 'self'}
        rows = [dict(sort_seq=7, shard='a', local_id=1)]
        chat._db.get_messages.side_effect = lambda who, limit, offset=0: rows[::-1][offset:offset+limit]
        chat._db.get_new_messages.side_effect = lambda who, since_seq, limit: [
            r for r in rows if r['sort_seq'] > since_seq][:limit]
        with patch('wechatauto.wx._db_row_to_message', side_effect=lambda r, *a: r):
            self.assertEqual(chat.GetNewMessage(), [])
            rows.append(dict(sort_seq=7, shard='b', local_id=1))
            self.assertEqual(chat.GetNewMessage(), rows[-1:])
            rows.extend(dict(sort_seq=8, shard='a', local_id=i) for i in range(2, 207))
            self.assertEqual(chat.GetNewMessage(max_backlog=202), rows[2:204])
            self.assertEqual(chat.GetNewMessage(), rows[204:])
            self.assertEqual(chat.GetNewMessage(), [])
            chat._last_seq = None
            self.assertEqual(chat.GetNewMessage(), [])
            self.assertEqual(chat.GetNewMessage(), [])

    def test_failed_chat_switch_cannot_reuse_another_input(self):
        wx = object.__new__(WeChat)
        wx._gui = Mock()
        wx._db = Mock()
        wx._gui.open_chat.return_value = False
        wx._gui.get_input_box.return_value = (1, 2, 3, 4)
        with patch('wechatauto.wx.Chat'):
            self.assertIsNone(wx.ChatWith('测试'))
        wx._gui.get_input_box.assert_not_called()

    def test_send_files_stops_on_first_unconfirmed_attachment(self):
        chat = object.__new__(Chat)
        chat.who = '测试'
        chat._gui = Mock()
        failure = WxResponse.failure('提交后未确认')
        chat._gui.send_file.side_effect = [failure, WxResponse.success('成功')]
        self.assertIs(chat.SendFiles(['a.png', 'b.gif']), failure)
        chat._gui.send_file.assert_called_once_with('a.png', '测试')


class MomentBindingTests(unittest.TestCase):
    def test_deep_timeline_matches_leaf_id_only_when_unique_and_visible(self):
        from wechatauto.moment import MomentList
        timeline = Node(71, kind='ListControl', aid='page.sns_list', cls='mmui::XTableView')
        parent = SimpleNamespace(root=object(), control=timeline)
        for i in range(33):
            parent.control = Node(i, children=[parent.control])
        self.assertIs(MomentList(parent).control, timeline)
        timeline.IsOffscreen = True
        self.assertIsNone(MomentList(parent).control)
        timeline.IsOffscreen = False
        parent.control.children.append(Node(72, kind='ListControl', cls='mmui::TimeLineListView'))
        self.assertIsNone(MomentList(parent).control)

    def test_independent_moments_window_must_belong_to_current_account(self):
        from wechatauto.moment import Moment
        main = Node(1, cls='mmui::MainWindow')
        main.ProcessId = 202
        timeline = Node(3, kind='ListControl', cls='mmui::TimeLineListView')
        window = Node(2, hwnd=23, cls='mmui::SNSWindow', children=[timeline])
        window.ProcessId = timeline.ProcessId = 202
        wx = SimpleNamespace(_gui=SimpleNamespace(main_hwnd=22, pid=202))
        moment = Moment(wx)
        with patch.object(moment, '_main_window_control', return_value=main), \
                patch('wechatauto.utils.win32.GetAllWindows', return_value=[(23, 'QtWindow', '朋友圈')]), \
                patch('win32gui.IsWindowVisible', return_value=True), \
                patch.object(WeChatUIA, '_pid_from_hwnd', return_value=202), \
                patch('wechatauto.uia.ControlFromHandle', return_value=window):
            self.assertIs(moment._find_sns_window(timeout=.05), window)
            window.ProcessId = 303
            self.assertIsNone(moment._find_sns_window(timeout=.01))

    def test_old_comment_button_hint_is_confined_to_the_timeline_container(self):
        from wechatauto.moment import MomentList
        button = Node(3, kind='ButtonControl', name='评论')
        row = Node(2, kind='ListControl', children=[button])
        parent = SimpleNamespace(root=object(), control=Node(1, cls='mmui::SNSWindow',
                                                           children=[row]))
        self.assertIs(MomentList(parent).control, row)
        parent.control.ClassName = 'mmui::MainWindow'
        self.assertIsNone(MomentList(parent).control)

    def test_moment_wrapper_is_not_reused_after_account_change(self):
        client = object.__new__(WeChat)
        client._moment_api = SimpleNamespace(HWND=11, pid=101)
        client._gui = SimpleNamespace(main_hwnd=22, pid=202, _get_uia=Mock(return_value=object()))
        with patch('wechatauto.ui.main.WeChatMainWnd') as factory:
            self.assertIs(client._ensure_moment_api(), factory.return_value)
        factory.assert_called_once_with(hwnd=22)

    def test_moment_wrapper_uses_the_clients_bound_window(self):
        client = object.__new__(WeChat)
        client._moment_api = None
        client._gui = SimpleNamespace(main_hwnd=22,_get_uia=Mock(return_value=object()))
        with patch('wechatauto.ui.main.WeChatMainWnd') as factory:
            self.assertIs(client._ensure_moment_api(),factory.return_value)
        factory.assert_called_once_with(hwnd=22)


if __name__ == '__main__':
    unittest.main()
