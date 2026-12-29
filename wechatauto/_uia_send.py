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
from ._file_drop import ClipboardError, file_drop, text_drop
from .uia_driver import (CHAT_WINDOW_CLASSES, MAIN_CLASSES, _clean_chat_name,
                         _control_key, _layout, _leaf_id, _walk_controls)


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
        self.selection = None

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
        if self.selection is not None:
            row, aid = self.selection
            try:
                selected = (row.ProcessId == self.pid and row.AutomationId == aid
                            and not row.IsOffscreen and row.GetSelectionItemPattern().IsSelected)
            except Exception:
                selected = False
            if not selected:
                raise SendError('无法确认目标账号仍是选中会话')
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

    def click(self, control, *, popup=None, right=False, point=None):
        self.check()
        h = popup or self.hwnd
        if (self.uia._pid_from_hwnd(h) != self.pid or control.ProcessId != self.pid
                or control.IsOffscreen or not control.IsEnabled
                or (popup and (not gui.IsWindowVisible(h) or gui.GetWindow(h, wc.GW_OWNER) != self.hwnd))):
            raise SendError('控件不可用或窗口归属已变化')
        r = control.BoundingRectangle
        pos = point or ((r.left+r.right)//2, (r.top+r.bottom)//2)
        if not (r.left <= pos[0] < r.right and r.top <= pos[1] < r.bottom):
            raise SendError('点击位置已经离开目标控件')
        x, y = gui.ScreenToClient(h, pos)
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
        if current and anchors.get('session_list'):
            # 调用方可能传原生账号。账号标识与完整标题必须指向同一条可见会话行。
            row = u._session_row(who)
            if (row is not None and row.ProcessId == self.pid
                    and (row.Name or '').split('\n', 1)[0].strip() == current):
                by_name = u._session_row(current)
                key = _control_key(row)
                if by_name is not None and key[0] == 'uia' and key == _control_key(by_name):
                    self.selection = (row, row.AutomationId)
                    self.check()
                    return current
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


def _mention_row(popup, name):
    """只在 @ 专用浮层里精确匹配，不把唯一的模糊结果当成目标。"""
    stats, matches = {}, []
    for c, _ in _walk_controls(popup, deadline=time.monotonic()+1, stats=stats):
        if (c.ControlTypeName == 'ListItemControl' and not c.IsOffscreen
                and (c.Name or '').split('\n', 1)[0].strip() == name):
            matches.append(c)
    if stats['truncated'] or len(matches) != 1:
        raise SendError('未找到唯一可见的群成员，未发送')
    return matches[0]


class _Composer:
    def __init__(self, window, target):
        self.window = window
        self.target = target
        self.identity = None
        self.written = False
        self.pasted = False
        self.prefix = ''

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

    def _check_draft(self, expected):
        edit, _ = self.controls()
        if _value(edit) != expected:
            raise SendError('编辑框内容已变化，停止操作')
        return edit

    def _menu_action(self, control, label, check, *, point=None):
        """菜单必须由本次右击产生，且始终属于原来的窗口。"""
        w = self.window

        def menu():
            menus = w.uia._owned_menus()
            if len(menus) > 1:
                raise SendError('操作菜单不唯一')
            return menus[0] if menus else None

        if menu() is not None:
            raise SendError('已有菜单打开，停止操作')
        w.click(control, right=True, point=point)
        root = _wait(menu, 1.5, '未检测到所属菜单')
        h = root.NativeWindowHandle
        try:
            w.check()
            time.sleep(.12)
            current = menu()
            if current is None or current.NativeWindowHandle != h:
                raise SendError('操作菜单已变化')
            item = w.uia._menu_item(current, label)
            if item is None or item.ControlTypeName != 'MenuItemControl':
                raise SendError('没有唯一可用的菜单项')
            check()
            w.click(item, popup=h)
            _wait(lambda: menu() is None, WAIT_READY, '未确认操作菜单关闭')
        finally:
            current = menu()
            if current is not None and current.NativeWindowHandle == h:
                w.escape(h)

    def _paste(self, expected, *, path=None, text=None):
        if self.window.uia._owned_menus():
            raise SendError('已有菜单打开，未修改剪贴板')
        original = os.stat(path) if path else None
        with (file_drop(path) if path else text_drop(text)) as verify:
            def check():
                self._check_draft(self.prefix)
                if path:
                    current = os.stat(path)
                    if (not os.path.samestat(original, current)
                            or current.st_mtime_ns != original.st_mtime_ns
                            or current.st_size != original.st_size):
                        raise SendError('文件已变化，未粘贴')
                verify()

            self.window.focus()
            self._menu_action(self._check_draft(self.prefix), '粘贴', check)
            _wait(lambda: _value(self.controls()[0]) == expected,
                  WAIT_READY, '未确认完整粘贴内容')
            verify()
            self.pasted = True

    def _mention_popup(self):
        w = self.window
        w.check()
        roots = [(w.hwnd, w.uia._win)]
        for h in w.uia._search_popup_hwnds(w.hwnd, w.pid):
            if w.uia._pid_from_hwnd(h) == w.pid and gui.GetWindow(h, wc.GW_OWNER) == w.hwnd:
                roots.append((h, w.uia._anchor(h)))
        found = {}
        for h, root in roots:
            stats = {}
            for c, _ in _walk_controls(root, deadline=time.monotonic()+1, stats=stats,
                                       prune=lambda c: c.ControlTypeName == 'ListControl'):
                if (c.ClassName == 'mmui::XPopover' and _leaf_id(c) == 'MentionPopover'
                        and c.ProcessId == w.pid and not c.IsOffscreen):
                    found[_control_key(c)] = (h, c)
            if stats['truncated'] or len(found) > 1:
                raise SendError('无法确认唯一的群成员浮层')
        return next(iter(found.values()), None)

    def _mention(self, member):
        w = self.window
        if self._mention_popup():
            raise SendError('已有群成员浮层打开')
        edit = self._check_draft(self.prefix)
        if not edit.HasKeyboardFocus:
            w.click(edit)
        _wait(lambda: self._check_draft(self.prefix).HasKeyboardFocus,
              1, '群聊编辑框未获得焦点')
        previous = self.prefix
        self.prefix += '@'
        w.last_click = win32api.GetLastInputInfo()
        gui.PostMessage(w.hwnd, wc.WM_CHAR, ord('@'), 1)
        h, pop = _wait(self._mention_popup, 1.5, '群成员浮层未出现')
        try:
            row = _mention_row(pop, member)
            self._check_draft(self.prefix)
            w.click(row, popup=h if h != w.hwnd else None)
            _wait(lambda: self._mention_popup() is None, 1.5, '未确认选择群成员')
        finally:
            current = self._mention_popup()
            if current and current[0] == h and _control_key(current[1]) == _control_key(pop):
                w.escape(h)

        def token():
            value = _value(self.controls()[0])
            if value and value.startswith(previous):
                tail = value[len(previous):].rstrip()
                if tail in ('@' + member, '\ufffc'):
                    return value

        self.prefix = _wait(token, 1.5, '未确认成员标记，未发送')

    def _quote(self, target):
        uia = self.window.uia
        row = uia._message_row(target)
        if row is None:
            raise SendError('未找到唯一可见的引用目标')
        point = uia._row_content_point(row.BoundingRectangle)
        if point is None:
            raise SendError('未定位引用气泡')
        self._menu_action(row, '引用', self.empty, point=point)
        self.empty()

    def _restore(self, expected):
        # U+FFFC 不携带文件身份，只有从本次粘贴到回滚都无用户输入时才可撤回。
        for _ in range(2):
            time.sleep(.08)
            edit, _ = self.controls()
            actual = _value(edit)
            if actual == '':
                return True
            if actual != expected or ((self.pasted or self.prefix) and (
                    self.window.last_click != win32api.GetLastInputInfo()
                    or self.window.uia._send_attempted)):
                return False
        edit.GetLegacyIAccessiblePattern().SetValue('')
        return _wait(self._cleared, WAIT_CLEAR, '未确认清空本次草稿')

    def submit(self, text=None, path=None, members=(), quote=None):
        w = self.window
        expected = '\ufffc' if path else (text or '').replace('\r\n', '\n')
        if not path and ((not members and not expected.strip())
                         or '\x00' in expected or '\ufffc' in expected):
            raise SendError('正文为空或含不可直接输入的对象')
        self.empty()
        rhythm.gate('send-file' if path else 'send')
        try:
            if path:
                self._paste(expected, path=path)
            elif members:
                for member in members:
                    self._mention(member)
                body = expected
                expected = self.prefix + body
                if body:
                    # 全选或 SetValue 会抹掉群成员标记，只允许在已确认的标记后追加。
                    self._paste(expected, text=body)
            else:
                if quote is not None:
                    self._quote(quote)
                edit = self.empty()
                self.written = True
                # ValuePattern.SetValue 会置前微信，Legacy 整段写入能保留代理对。
                edit.GetLegacyIAccessiblePattern().SetValue(expected)
            w.focus()
            _wait(lambda: self._ready(expected), WAIT_READY, '正文或发送按钮未就绪')
            button = self._ready(expected)
            if not button:
                raise SendError('提交前草稿发生变化')
            if (self.pasted or self.prefix) and w.last_click != win32api.GetLastInputInfo():
                raise SendError('检测到其他输入，未提交，请检查草稿')
            w.uia._send_attempted = True
            w.click(button)
            _wait(self._cleared, WAIT_CLEAR, '已提交但未确认清空，为避免重复不再重试')
            return True
        except BaseException as exc:
            if self.written or self.pasted or self.prefix:
                try:
                    cleared = self._restore(self.prefix if self.prefix and not self.pasted else expected)
                except Exception:
                    cleared = False
                if not cleared and isinstance(exc, Exception):
                    raise SendError('无法安全清理，请检查当前会话的草稿和消息记录，不再自动重试') from exc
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


def send(uia, who, *, text=None, path=None, members=(), quote=None,
         background=False, before_send=None):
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
        elif path is not None or members or quote is not None:
            # 4.2.2.13 处理附件本身即可主动置前，检测到置前再拦截已无法保护用户输入。
            raise SendError('后台模式仅支持文字，附件和菜单操作请切换前台模式')
        if path is not None and not os.path.isfile(path):
            raise SendError('本地文件不存在')
        with _lock:
            w = _Window(uia, background)
            with w.session():
                target = w.select(who)
                if before_send is not None:
                    before_send(target)
                return _Composer(w, target).submit(text, path, members, quote)
    except (SendError, ClipboardError) as exc:
        uia._send_error = str(exc)
    except Exception as exc:
        uia._send_error = f'操作聊天控件失败（{type(exc).__name__}）'
    return False
