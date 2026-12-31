from .base import BaseUISubWnd, BaseUIWnd
from .navigationbox import NavigationBox
from .sessionbox import SessionBox
from .chatbox import ChatBox
from wechatauto.utils.win32 import (
    GetAllWindows,
    GetPathByHwnd,
    get_windows_by_pid
)
from wechatauto.param import WxParam, WxResponse, PROJECT_NAME
from wechatauto import uia
from typing import (
    Union,
    List,
    Literal
)
import os
import re
import time
import win32gui


def find_wechat_windows(ui_cls_name: str) -> List[uia.Control]:
    """从所有顶层窗口中查找指定 UIA 类名的微信窗口控件。

    Args:
        ui_cls_name: 目标 UIA 类名，如 ``mmui::MainWindow``

    Returns:
        匹配到的窗口控件列表
    """
    targets = []
    for hwnd, clsname, winname in GetAllWindows():
        # 跳过 Qt 内部消息泵等隐藏窗口，其 UIA 服务可能阻塞调用
        if clsname.startswith(uia.QT_INTERNAL_WIN_CLASS_PREFIX):
            continue
        if uia.GetUiClassNameWithTimeout(hwnd) != ui_cls_name:
            continue
        try:
            control = uia.ControlFromHandle(hwnd)
        except Exception:
            continue
        if control is not None:
            targets.append(control)
    return targets


class WeChatSubWnd(BaseUISubWnd):
    """微信独立聊天子窗口"""

    _ui_cls_name: str = 'mmui::ChatSingleWindow'
    _win_cls_name: str = 'Qt51514QWindowIcon'
    _chat_api: ChatBox = None
    nickname: str = ''

    @staticmethod
    def _chat_controls(pid, key=None):
        from wechatauto.uia_driver import CHAT_WINDOW_CLASSES, WeChatUIA
        if isinstance(key, int):
            if not win32gui.IsWindow(key):
                return
            candidates = [(key, win32gui.GetClassName(key), win32gui.GetWindowText(key))]
        else:
            candidates = GetAllWindows()
        for hwnd, cls, title in candidates:
            if (not title or not cls.startswith('Qt') or (key is not None and key not in (hwnd, title))
                    or not win32gui.IsWindowVisible(hwnd) or WeChatUIA._pid_from_hwnd(hwnd) != pid):
                continue
            try:
                root = uia.ControlFromHandle(hwnd)
                if (root is not None and root.ClassName in CHAT_WINDOW_CLASSES
                        and root.ProcessId == pid and root.NativeWindowHandle == hwnd and root.Name == title):
                    yield root
            except Exception:
                continue

    def __init__(
            self,
            key: Union[str, int],
            parent: 'WeChatMainWnd',
            timeout: int = 3
        ):
        self.root = self
        self.parent = parent
        self.control = None
        self._pid = parent.pid
        deadline = time.monotonic() + timeout
        while key and self._pid:
            matches = list(self._chat_controls(self._pid, key))
            if matches:
                self.control = matches[0] if len(matches) == 1 else None
                break
            if not isinstance(key, str) or time.monotonic() >= deadline:
                break
            time.sleep(.1)
        if self.control is not None:
            chatbox_control = self.control.\
                GroupControl(ClassName="mmui::ChatMessagePage").\
                CustomControl(ClassName="mmui::XSplitterView")
            self._chat_api = ChatBox(chatbox_control, self)
            self.nickname = self.control.Name

    def __repr__(self):
        return f'<{PROJECT_NAME} - {self.__class__.__name__} object("{self.nickname}")>'

    @property
    def pid(self):
        if not hasattr(self, '_pid'):
            self._pid = self.control.ProcessId
        return self._pid

    def _get_chatbox(
            self,
            nickname: str = None,
            exact: bool = False
        ) -> ChatBox:
        return self._chat_api

    def _get_windows(self):
        wins = []
        for hwnd in get_windows_by_pid(self.pid):
            try:
                wins.append(uia.ControlFromHandle(hwnd))
            except Exception:
                pass
        ignore_cls = ['basepopupshadow', 'popupshadow']
        return [win for win in wins if win.ClassName not in ignore_cls]

    def chat_info(self):
        return self._chat_api.get_info()

    def send_msg(
            self,
            msg: str,
            who: str = None,
            clear: bool = True,
            at: Union[str, List[str]] = None,
            exact: bool = False,
        ) -> WxResponse:
        chatbox = self._chat_api
        if chatbox is None:
            return WxResponse.failure(f"未找到聊天窗口：{who}")
        return chatbox.send_msg(msg, clear, at, who=who)

    def send_files(
            self,
            filepath,
            who=None,
            exact=False
        ) -> WxResponse:
        chatbox = self._chat_api
        if chatbox is None:
            return WxResponse.failure(f"未找到聊天窗口：{who}")
        return chatbox.send_file(filepath, who=who)

    def get_msgs(self):
        chatbox = self._get_chatbox()
        if chatbox:
            return chatbox.get_msgs()
        return []

    def get_new_msgs(self):
        box = self._get_chatbox()
        return box.get_new_msgs() if box is not None else []

    def get_msg_by_id(self, msg_id):
        chatbox = self._get_chatbox()
        if chatbox:
            return chatbox.get_msg_by_id(msg_id)

    def get_msg_by_hash(self, msg_hash: str):
        chatbox = self._get_chatbox()
        if chatbox:
            return chatbox.get_msg_by_hash(msg_hash)

    def get_last_msg(self):
        chatbox = self._get_chatbox()
        if chatbox:
            return chatbox.get_last_msg()


class WeChatMainWnd(WeChatSubWnd):
    """微信主窗口"""

    _ui_cls_name: str = 'mmui::MainWindow'
    _win_cls_name: str = 'Qt51514QWindowIcon'
    _ui_name: str = '微信'

    def __init__(self, nickname: str = None, hwnd: int = None):
        self.root = self
        self.parent = self
        if hwnd:
            self._setup_ui(hwnd)
        else:
            # 优先按 UIA 类名定位主窗口，兼容不同 Qt 版本的客户端
            controls = find_wechat_windows(self._ui_cls_name)
            if not controls:
                controls = find_wechat_windows(self._ui_cls_name.replace('MainWindow', 'FramelessMainWindow'))
            if not controls:
                raise Exception('未找到已登录的微信主窗口')
            matches = [c for c in controls if not nickname or c.Name == nickname]
            if len(matches) != 1:
                raise RuntimeError('未找到唯一的微信主窗口，请显式传入 hwnd')
            self._setup_ui(matches[0].NativeWindowHandle)

    def _setup_ui(self, hwnd: int):
        self.HWND = hwnd
        self.control = uia.ControlFromHandle(hwnd)
        if self.control is not None:
            self._pid = self.control.ProcessId
            navigation_control = self.control.\
                ToolBarControl(ClassName="mmui::MainTabBar")
            sessionbox_control = self.control.\
                GroupControl(ClassName="mmui::ChatMasterView")
            chatbox_control = self.control.\
                GroupControl(ClassName="mmui::ChatMessagePage").\
                CustomControl(ClassName="mmui::XSplitterView")
            self._navigation_api = NavigationBox(navigation_control, self)
            self._session_api = SessionBox(sessionbox_control, self)
            self._chat_api = ChatBox(chatbox_control, self)
            self.nickname = self.control.Name

    def __repr__(self):
        return f'<{PROJECT_NAME} - {self.__class__.__name__} object("{self.nickname}")>'

    def _get_wx_path(self):
        return GetPathByHwnd(self.HWND)

    def _get_wx_dir(self):
        wxdir = os.path.dirname(self._get_wx_path())
        for d in os.listdir(wxdir):
            if re.match(r'\d+\.\d+\.\d+\.\d+', d):
                return os.path.join(wxdir, d)

    def _get_chatbox(
            self,
            nickname: str = None,
            exact: bool = False
        ) -> ChatBox:
        if nickname and (chatbox := WeChatSubWnd(nickname, self, timeout=0)).control:
            return chatbox._chat_api
        else:
            if nickname:
                switch_result = self._session_api.switch_chat(keywords=nickname, exact=exact)
                if not switch_result:
                    return None
            if self._chat_api.msgbox.Exists(0.5):
                return self._chat_api

    def switch_chat(
            self,
            keywords: str,
            exact: bool = True,
            force: bool = False,
            force_wait: Union[float, int] = 0.5
        ):
        return self._session_api.switch_chat(keywords, exact, force, force_wait)

    def get_all_sub_wnds(self):
        return [win for root in self._chat_controls(self.pid)
                if (win := WeChatSubWnd(root.NativeWindowHandle, self, timeout=0)).control is not None]

    def get_sub_wnd(self, who: str):
        win = WeChatSubWnd(who, self, timeout=0)
        return win if win.control is not None else None

    def open_separate_window(self, keywords: str) -> WeChatSubWnd:
        existing = list(self._chat_controls(self.pid, keywords))
        if existing or WxParam.BACKGROUND_SEND:
            return self.get_sub_wnd(keywords) if len(existing) == 1 else None
        if result := self._session_api.open_separate_window(keywords):
            find_nickname = result['data'].get('nickname', keywords)
            win = WeChatSubWnd(find_nickname, self)
            return win if win.control is not None else None
