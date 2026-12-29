"""UIA 循环及账号边界回归；不连接真实微信。"""
import io
import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from wechatauto.uia_driver import WeChatUIA, _find_by, _title_is_main
from wechatauto.param import WxResponse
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


class ChatLayoutTests(unittest.TestCase):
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


class DispatchTests(unittest.TestCase):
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
    def test_moment_wrapper_uses_the_clients_bound_window(self):
        client = object.__new__(WeChat)
        client._moment_api = None
        client._gui = SimpleNamespace(main_hwnd=22,_get_uia=Mock(return_value=object()))
        with patch('wechatauto.ui.main.WeChatMainWnd') as factory:
            self.assertIs(client._ensure_moment_api(),factory.return_value)
        factory.assert_called_once_with(hwnd=22)


if __name__ == '__main__':
    unittest.main()
