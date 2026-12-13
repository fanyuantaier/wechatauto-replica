"""拍一拍的头像落点和菜单边界回归（不操作真实微信）。"""
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from wechatauto.uia_driver import WeChatUIA


def rect(left, top, right, bottom):
    return SimpleNamespace(left=left, top=top, right=right, bottom=bottom)


class Node:
    def __init__(self, name='', *, cls='', aid='', kind='', offscreen=False):
        self.Name, self.ClassName, self.AutomationId = name, cls, aid
        self.ControlTypeName, self.IsOffscreen = kind, offscreen
        self.children = []

    def GetFirstChildControl(self):
        for node, next_node in zip(self.children, self.children[1:] + [None]):
            node.next_sibling = next_node
        return self.children[0] if self.children else None

    def GetNextSiblingControl(self):
        return self.next_sibling


class PokeTests(unittest.TestCase):
    def setUp(self):
        self.uia = object.__new__(WeChatUIA)
        self.uia._win = Node()
        self.uia._win.NativeWindowHandle = 22
        self.uia.ensure_window = Mock(return_value=True)
        self.uia.current_chat = Mock(return_value='测试好友')
        self.uia._click_at = Mock()
        self.uia._uia_click_menu_item = Mock(return_value=True)
        self.uia._message_list = Mock(return_value=SimpleNamespace(
            GetChildren=lambda: [SimpleNamespace(ClassName='mmui::ChatTextItemView',
                                                 BoundingRectangle=rect(300, 100, 700, 400))],
            BoundingRectangle=rect(300, 100, 700, 400)))

    def test_long_row_clicks_the_avatar_at_same_vertical_offset(self):
        received = Image.new('RGB', (400, 300), 'white')
        received.paste('black', (20, 5, 61, 51))
        received.paste('#ddd', (65, 5, 250, 80))
        with patch('PIL.ImageGrab.grab', return_value=received):
            self.assertEqual(self.uia._find_friend_avatar(96), (338, 124))
            self.assertEqual(self.uia._find_friend_avatar(144), (357, 136))

    def test_own_message_or_scrolled_out_avatar_is_not_clickable(self):
        sent = Image.new('RGB', (400, 300), 'white')
        sent.paste('#aaa', (304, 5, 400, 100))
        with patch('PIL.ImageGrab.grab', return_value=sent):
            self.assertIsNone(self.uia._find_friend_avatar(96))
        self.uia._message_list.return_value.BoundingRectangle.top = 125
        with patch('PIL.ImageGrab.grab') as grab:
            self.assertIsNone(self.uia._find_friend_avatar(96))
            grab.assert_not_called()

    def test_menu_lookup_accepts_exact_visible_menu_items_only(self):
        foreign = Node()
        foreign.children = [Node('拍一拍', cls='mmui::XMenuView')]
        self.uia._win.children = [
            Node('拍一拍', cls='mmui::ChatTextItemView'),
            Node('双击拍一拍', cls='mmui::XMenuView'),
            Node('拍一拍', cls='mmui::XMenuView', offscreen=True),
            Node('复制', kind='MenuItemControl', aid='XMenuItem'),
        ]
        with patch('wechatauto.uia_driver.auto.GetRootControl', return_value=foreign) as root:
            self.assertIsNone(self.uia._poke_menu_item())
            root.assert_not_called()
        for hit in (Node('拍一拍', cls='mmui::XMenuView'),
                    Node('拍一拍', kind='MenuItemControl', aid='Test.XMenuItem')):
            with self.subTest(hit=hit):
                self.uia._win.children.append(hit)
                self.assertIs(self.uia._poke_menu_item(), hit)
                self.uia._win.children.pop()

    def test_only_menu_appearing_after_right_click_is_used(self):
        with patch('wechatauto.uia_driver.rhythm'), \
             patch('wechatauto.uia_driver.win32gui') as windows:
            self.uia._find_friend_avatar = Mock(return_value=(338, 124))
            windows.IsWindowEnabled.return_value = True
            windows.GetForegroundWindow.return_value = 22
            windows.GetAncestor.return_value = 22
            item = Node('拍一拍', cls='mmui::XMenuView')
            self.uia._win.children = [item]
            self.assertFalse(self.uia.poke('测试好友'))
            self.uia._click_at.assert_not_called()
            self.uia._win.children.clear()
            self.uia._click_at.side_effect = lambda *a, **kw: self.uia._win.children.append(item)
            self.assertTrue(self.uia.poke('测试好友'))
            self.uia._click_at.assert_called_once_with(338, 124, right=True)
            self.uia._uia_click_menu_item.assert_called_once_with(item)

    def test_blocked_or_wrong_window_never_receives_a_right_click(self):
        with patch('wechatauto.uia_driver.rhythm'), \
             patch('wechatauto.uia_driver.win32gui') as windows:
            self.uia._find_friend_avatar = Mock(return_value=(338, 124))
            for enabled, foreground, owner in ((False, 22, 22), (True, 11, 22), (True, 22, 11)):
                windows.IsWindowEnabled.return_value = enabled
                windows.GetForegroundWindow.return_value = foreground
                windows.GetAncestor.return_value = owner
                self.assertFalse(self.uia.poke('测试好友'))
            self.uia._click_at.assert_not_called()
            self.uia._uia_click_menu_item.assert_not_called()
