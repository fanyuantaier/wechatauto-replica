"""4.2 聊天页的定向输入和单次提交。只使用窗口公开的 UIA 和窗口消息。"""
import os
import re
import threading
import time
from contextlib import contextmanager

import win32api
import win32con as wc
import win32gui as gui

from . import rhythm
from ._file_drop import ClipboardError, file_drop
from .uia_driver import (CHAT_WINDOW_CLASSES, MAIN_CLASSES, _clean_chat_name,
                         _control_key, _layout)


WAIT_READY = 3.0
WAIT_CLEAR = 3.0
_lock = threading.RLock()


class SendError(Exception):
    """可以直接返回给调用方的失败原因，不带联系人、正文或路径。"""


def _wait(probe, timeout, reason):
    end = time.monotonic() + timeout
    while True:
        result = probe()
        if result:
            return result
        if time.monotonic() >= end:
            raise SendError(reason)
        time.sleep(.08)


class _Window:
    def __init__(self, uia, background):
        self.uia = uia
        self.background = background
        if not uia.hwnd and uia._win is None:
            raise SendError('后台发送请先绑定微信窗口句柄')
        self.hwnd = uia.hwnd or int(uia._win.NativeWindowHandle)
        self.pid = uia._bound_pid or uia._pid_from_hwnd(self.hwnd)
        self.foreground = gui.GetForegroundWindow()
        self.focused = False
        self.last_click = None

    def _owned(self):
        return (self.pid and self.uia._pid_from_hwnd(self.hwnd) == self.pid
                and gui.IsWindowVisible(self.hwnd))

    def _wechat_active(self):
        foreground = gui.GetForegroundWindow()
        return not foreground or self.uia._pid_from_hwnd(foreground) == self.pid

    def check(self):
        if not self._owned() or gui.IsIconic(self.hwnd) or not gui.IsWindowEnabled(self.hwnd):
            raise SendError('绑定窗口已变化、不可见或有模态对话框')
        if self.background and self._wechat_active():
            raise SendError('微信进入前台，已停止后台操作')
        if not self.background:
            fg = gui.GetForegroundWindow()
            if fg != self.hwnd and (not fg or self.uia._pid_from_hwnd(fg) != self.pid
                                    or gui.GetWindow(fg, wc.GW_OWNER) != self.hwnd):
                raise SendError('微信已失去前台，停止操作')

    @contextmanager
    def session(self):
        """普通最小化可无激活还原；托盘隐藏时不尝试快捷键或切换账号。"""
        if not self._owned():
            raise SendError('绑定窗口不可见，请将微信从托盘恢复至任务栏')
        if self.background and (not self.foreground
                                or self.uia._pid_from_hwnd(self.foreground) == self.pid):
            raise SendError('后台模式要求微信处于其他应用后方')
        minimized = gui.IsIconic(self.hwnd)
        try:
            if minimized:
                gui.ShowWindow(self.hwnd, wc.SW_SHOWNOACTIVATE)
                time.sleep(.4)
            self.check()
            root = self.uia._find_main()
            if (root is None or root.NativeWindowHandle != self.hwnd or root.ProcessId != self.pid
                    or root.ClassName not in MAIN_CLASSES + CHAT_WINDOW_CLASSES):
                raise SendError('没有可用的聊天窗口')
            self.uia._win = root
            yield
        finally:
            if self._owned() and not self._wechat_active():
                if self.focused:
                    gui.PostMessage(self.hwnd, wc.WM_KILLFOCUS, 0, 0)
                if minimized and not gui.IsIconic(self.hwnd):
                    gui.ShowWindow(self.hwnd, wc.SW_SHOWMINNOACTIVE)

    def focus(self):
        # 只通知 Qt 本窗口处理输入，不调用 SetForegroundWindow 或发送全局按键。
        self.check()
        if not self.focused and self.foreground != self.hwnd:
            self.focused = True
            gui.PostMessage(self.hwnd, wc.WM_SETFOCUS, 0, 0)
            time.sleep(.1)

    def click(self, control, *, popup=None, right=False):
        self.check()
        h = popup or self.hwnd
        if (self.uia._pid_from_hwnd(h) != self.pid or control.ProcessId != self.pid
                or control.IsOffscreen or not control.IsEnabled
                or (popup and (not gui.IsWindowVisible(h) or gui.GetWindow(h, wc.GW_OWNER) != self.hwnd))):
            raise SendError('控件不可用或窗口归属已变化')
        r = control.BoundingRectangle
        x, y = gui.ScreenToClient(h, ((r.left+r.right)//2, (r.top+r.bottom)//2))
        _, _, width, height = gui.GetClientRect(h)
        if not (r.right > r.left and r.bottom > r.top and 0 <= x < width and 0 <= y < height):
            raise SendError('控件已超出目标窗口')
        point = (y << 16) | x
        down, up, button = ((wc.WM_RBUTTONDOWN, wc.WM_RBUTTONUP, wc.MK_RBUTTON)
                            if right else (wc.WM_LBUTTONDOWN, wc.WM_LBUTTONUP, wc.MK_LBUTTON))
        # Qt 在后台收不到真实的鼠标进入事件，需先更新命中位置。
        self.last_click = win32api.GetLastInputInfo()
        gui.PostMessage(h, wc.WM_MOUSEMOVE, 0, point)
        gui.PostMessage(h, down, button, point)
        try:
            time.sleep(.1)
        finally:
            if self.uia._pid_from_hwnd(h) == self.pid:
                gui.PostMessage(h, up, 0, point)
        if not right:
            time.sleep(.1)

    def escape(self, hwnd):
        self.check()
        if self.uia._pid_from_hwnd(hwnd) == self.pid:
            gui.PostMessage(hwnd, wc.WM_KEYDOWN, wc.VK_ESCAPE, 1)
            gui.PostMessage(hwnd, wc.WM_KEYUP, wc.VK_ESCAPE, 0xc0000001)

    def select(self, who):
        u = self.uia
        anchors, stats = _layout(u._win, diagnostic=True)
        if stats['truncated'] or stats['ambiguous']:
            raise SendError('窗口控件不完整或不唯一')
        current = _chat_name(u._win, anchors)
        if anchors.get('chat_input') and not current:
            raise SendError('会话标题与编辑框暂不一致')
        if not who or who == current:
            return current
        if who == 'filehelper' and current in ('文件传输助手', 'File Transfer'):
            return current
        if u._win.ClassName in CHAT_WINDOW_CLASSES:
            if u._win.AutomationId == 'ChatSingleWindow' + who:
                return current
            raise SendError('目标与独立聊天窗口不符')
        if self.background:
            raise SendError('后台发送要求先打开指定会话，不自动点击搜索浮层或切换聊天')
        if not u.open_chat(who):
            raise SendError('无法确认目标会话')
        return getattr(u, '_selected_name', None) or who


def _chat_name(root, anchors):
    if root.ClassName in CHAT_WINDOW_CLASSES:
        return root.Name
    edit, title = anchors.get('chat_input'), anchors.get('chat_title')
    if edit is None or title is None:
        return None
    name = _clean_chat_name(edit.Name)
    label = (title.Name or '').strip()
    if label != name and not (name and re.fullmatch(re.escape(name) + r'\s*[(（]\d+[)）]', label)):
        return None
    return name


def _value(edit):
    """两个可访问接口在重绘期间可能短暂不一致；无法读取不能当成空草稿。"""
    try:
        text = edit.GetValuePattern().Value
        legacy = edit.GetLegacyIAccessiblePattern().Value
        if isinstance(text, str) and text == legacy:
            return text.replace('\r\n', '\n')
    except Exception:
        pass
    return None


class _Composer:
    def __init__(self, window, target):
        self.window = window
        self.target = target
        self.identity = None
        self.written = False
        self.pasted = False

    def controls(self):
        w = self.window
        w.check()
        root = w.uia._find_main()
        if (root is None or root.NativeWindowHandle != w.hwnd or root.ProcessId != w.pid
                or root.ClassName not in MAIN_CLASSES + CHAT_WINDOW_CLASSES):
            raise SendError('窗口已变化')
        anchors, stats = _layout(root)
        edit, button = anchors.get('chat_input'), anchors.get('send_button')
        if (stats['truncated'] or stats['ambiguous'] or not self.target or not edit
                or not button or not edit.IsEnabled or edit.ProcessId != w.pid
                or button.ProcessId != w.pid or _chat_name(root, anchors) != self.target):
            raise SendError('无法确认会话、编辑框或发送按钮')
        identity = _control_key(edit)
        if identity[0] != 'uia' or (self.identity and self.identity != identity):
            raise SendError('编辑框已重建，停止操作')
        self.identity = identity
        w.check()
        return edit, button

    def empty(self):
        edit, button = self.controls()
        if _value(edit) != '' or button.IsEnabled:
            raise SendError('输入框已有草稿或内容无法确认')
        return edit

    def _ready(self, expected):
        edit, button = self.controls()
        if _value(edit) == expected and button.IsEnabled:
            return button

    def _cleared(self):
        edit, button = self.controls()
        return _value(edit) == '' and not button.IsEnabled

    def _paste_file(self, path):
        """只点击本次右键产生的所属菜单；粘贴仅一次，等附件对象实际出现。"""
        w = self.window
        u = w.uia

        def menu():
            menus = u._owned_menus()
            if len(menus) > 1:
                raise SendError('输入框菜单不唯一')
            return menus[0] if menus else None

        if menu() is not None:
            raise SendError('已有菜单打开，未粘贴附件')
        original = os.stat(path)
        with file_drop(path) as verify:
            w.focus()
            w.click(self.empty(), right=True)
            root = _wait(menu, 1.5, '未检测到粘贴菜单')
            h = root.NativeWindowHandle
            try:
                w.check()
                time.sleep(.12)
                self.empty()
                current = menu()
                if current is None or current.NativeWindowHandle != h:
                    raise SendError('粘贴菜单已变化')
                item = u._menu_item(current, '粘贴')
                current_file = os.stat(path)
                if (item is None or item.ControlTypeName != 'MenuItemControl'
                        or not os.path.samestat(original, current_file)
                        or current_file.st_mtime_ns != original.st_mtime_ns
                        or current_file.st_size != original.st_size):
                    raise SendError('粘贴项或文件不可用')
                verify()
                w.click(item, popup=h)
                _wait(lambda: menu() is None and _value(self.controls()[0]) == '\ufffc',
                      WAIT_READY, '未确认唯一附件草稿')
                verify()
                self.pasted = True
            finally:
                current = menu()
                if current is not None and current.NativeWindowHandle == h:
                    w.escape(h)

    def _restore(self, expected):
        # U+FFFC 不携带文件身份，只有从本次粘贴到回滚都无用户输入时才可撤回。
        for _ in range(2):
            time.sleep(.08)
            edit, _ = self.controls()
            if _value(edit) != expected or (self.pasted and (
                    self.window.last_click != win32api.GetLastInputInfo()
                    or self.window.uia._send_attempted)):
                return
        edit.GetLegacyIAccessiblePattern().SetValue('')
        _wait(self._cleared, WAIT_CLEAR, '未确认清空本次文字草稿')

    def submit(self, text=None, path=None):
        w = self.window
        expected = '\ufffc' if path else (text or '').replace('\r\n', '\n')
        if not path and (not expected.strip() or '\x00' in expected or '\ufffc' in expected):
            raise SendError('正文为空或含不可直接输入的对象')
        self.empty()
        rhythm.gate('send-file' if path else 'send')
        try:
            if path:
                self._paste_file(path)
            else:
                edit = self.empty()
                self.written = True
                # ValuePattern.SetValue 会置前微信，Legacy 整段写入能保留代理对。
                edit.GetLegacyIAccessiblePattern().SetValue(expected)
            w.focus()
            _wait(lambda: self._ready(expected), WAIT_READY, '正文或发送按钮未就绪')
            button = self._ready(expected)
            if not button:
                raise SendError('提交前草稿发生变化')
            w.uia._send_attempted = True
            w.click(button)
            _wait(self._cleared, WAIT_CLEAR, '已提交但未确认清空，为避免重复不再重试')
            return True
        except BaseException:
            if self.written or self.pasted:
                self._restore(expected)
            raise


def background_ready(uia, who):
    """ChatWith 在后台只确认已打开的会话，不点击搜索、导航或输入控件。"""
    if not who:
        return False
    try:
        with _lock:
            w = _Window(uia, True)
            with w.session():
                _Composer(w, w.select(who)).controls()
        return True
    except Exception:
        return False


def send(uia, who, *, text=None, path=None, background=False, before_send=None):
    """返回 None 仅表示旧版缺少新版发送区，且尚未对输入框做过任何操作。"""
    uia._send_attempted = False
    uia._send_error = ''
    try:
        if not background:
            win = getattr(uia, '_win', None)
            if win is None:
                return None
            _, stats = _layout(win)
            if not stats['modern'] and not stats['ambiguous'] and not stats['truncated']:
                return None
            if gui.GetForegroundWindow() != win.NativeWindowHandle and not uia.ensure_window():
                raise SendError('无法确认前台微信窗口')
        elif path is not None:
            # 4.2.2.13 处理附件本身即可主动置前，检测到置前再拦截已无法保护用户输入。
            raise SendError('后台模式不粘贴附件：微信可能主动置前，请在前台模式发送')
        if path is not None and not os.path.isfile(path):
            raise SendError('本地文件不存在')
        with _lock:
            w = _Window(uia, background)
            with w.session():
                target = w.select(who)
                if before_send is not None:
                    before_send(target)
                return _Composer(w, target).submit(text, path)
    except (SendError, ClipboardError) as exc:
        uia._send_error = str(exc)
    except Exception as exc:
        uia._send_error = f'操作聊天控件失败（{type(exc).__name__}）'
    return False
