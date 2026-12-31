# -*- coding: utf-8 -*-
"""wechatauto.uia_driver —— 基于 UI Automation 的微信 4.x 混合驱动引擎（可选路径）

背景
----
微信 4.1.12+ 的聊天区域使用自绘渲染，冷启动时对 UIAutomation 只暴露
``Qt51514QWindowIcon`` 空壳（2 个子节点），看不到任何 ``mmui::`` 控件——
这是旧版 wxauto 的 UIA 方案失效的原因。

实测（微信 4.1.12.26 / WMPF）发现：**热激活 Qt accessibility gate 后**，
UIA 树会立即物化为 ``mmui::MainWindow``，其中：
  * 搜索框 ``mmui::XValidatorTextEdit``（Name=「搜索」）可定位；
  * 输入关键词后下拉 ``AutomationId=search_list`` 暴露结果列表
    （真实结果 aid 前缀 ``search_item_*``），点击可打开会话；
  * 打开会话后 ``AutomationId=chat_input_field`` 输入框可定位，
    其 ``.Name`` 即当前聊天对象（三重校验依据）。

相比坐标 + OCR（``wechatauto.guia``），UIA 路径更准（无 OCR 抖动/生僻字
问题）、更快（无放大/多轮投票）。本模块将其封装为与 guia 相同的调用面，
供 :meth:`WeChatGUI.open_chat` / 发送方法**优先尝试、失败自动降级到 OCR**
（见 guia.py 的混合驱动逻辑）。

热激活安全性：只写运行中 Weixin 进程的 1 个 Qt accessibility byte
（从 Weixin.dll 扫描 RVA，字节码模式匹配 + qt.accessibility.core 引用
距离过滤），不注入代码、不重启进程；该 byte 本就是系统读屏器会写入的
状态位。微信升级后扫描逻辑通常仍有效，硬编码版本表仅作兜底。

使用前提：``pip install uiautomation pywin32``。
"""

from __future__ import annotations

import ctypes
import difflib
import json
import os
import re
import struct
import time
from ctypes import wintypes
from functools import lru_cache
from typing import Dict, List, NamedTuple, Optional, Tuple

import uiautomation as auto

try:
    import win32gui, win32con, win32process, win32api
    _HAS_WIN32 = True
except Exception:                                   # pragma: no cover
    _HAS_WIN32 = False

from wechatauto import rhythm
from wechatauto import accessibility as _acc
from wechatauto.logger import wxlog
from wechatauto.param import WxParam

# ---------------------------------------------------------------------------
# 控件锚点
# ---------------------------------------------------------------------------
MAIN_CLASS = "mmui::MainWindow"
LOGIN_CLASS = "mmui::LoginWindow"
MAIN_NAMES = ("微信", "Weixin", "WeChat")
LOGIN_BTN_NAMES = ("进入微信", "登录", "进入")
LOGIN_OUTLINE_CLASS = "mmui::XOutlineButton"
SEARCH_EDIT_CLASS = "mmui::XValidatorTextEdit"
SEARCH_EDIT_NAME = "搜索"
SESSION_LIST_AID = "session_list"
SEARCH_LIST_AID = "search_list"
RESULT_AID_PREFIX = "search_item_"                 # 真实可打开结果的 aid 前缀
CHAT_INPUT_AID = "chat_input_field"                # 输入框；其 .Name == 当前聊天对象
MENTION_TABLE_AIDS = ("chat_mention_list",)         # @ 成员弹层里的列表
MENTION_CELL_CLASS = "mmui::XTableCell"             # 弹层里的每个成员行
# 输入框控件的 Name 是「会话名 + 输入占位符尾巴」拼出来的：框内为空时占位符
# 会被拼进 Name。2026-10-07 本机 4.1.15.13 实测尾巴是「按住鼠标 语音输入文字」
# （文件传输助手 → Name = "文件传输助手按住鼠标 语音输入文字"）。不剥掉的话
# 全库那些 ``current_chat() == who`` 比较统统失效：会话明明已经打开，open_chat
# 照样返回 False，发送被推去走 OCR/坐标路径（慢且更易错）。
# 2026-10-13 升到 4.1.15.53，同一颗键的文案换成「长按鼠标 语音输入」，逐字抄文案的
# 字面表整表失配、症状原样复发——所以按形状匹配这一族（(长按|按住)鼠标 + 语音输入 +
# 可选「文字」，裸的「语音输入文字」也在同一个模式里），不再记平台文案。
# 未命中任何尾巴就原样返回，行为与剥之前的版本一致。
CHAT_NAME_TAIL = re.compile(r"(?:(?:长按|按住)鼠标\s*)?语音输入(?:文字)?$")


def _clean_chat_name(name: Optional[str]) -> Optional[str]:
    if not name:
        return None
    stripped = name.strip()
    head = CHAT_NAME_TAIL.sub("", stripped).strip()
    if head:
        return head
    return stripped or None
# 行内表情码：微信输入框把 [微笑] 这类代码渲染成 1 个 U+FFFC 对象占位符
# （2026-10-04 实测 4.1.15.13），发送前回读比对时要按这个折算。
_STICKER_CODE = re.compile(r"\[[^\[\]]{1,10}\]")


class PasteCheck(NamedTuple):
    """输入框回读结果（结构化诊断字段；``got`` 仅供内部比较，不写进日志）。"""

    ok: bool
    reason: str
    want_len: int
    got_len: int
    score: float
    got: Optional[str]

# ---------------------------------------------------------------------------
# 新旧版本兼容候选
# 实测（4.1.13.65）：类名仍是上面这些，但 **AutomationId 变成了点分路径**
# （例如 MainView.main_tabbar、MainView….main_window_sub_splitter_view），
# 按短名精确等值匹配会失配。因此：单值锚点保留（兼容外部引用），
# 新增候选元组 + 容错匹配（精确 / 点分段相等 / 结尾匹配）+ 结构兜底。
# ---------------------------------------------------------------------------
MAIN_CLASSES = ("mmui::MainWindow",)
CHAT_WINDOW_CLASSES = ("mmui::ChatSingleWindow",)
HISTORY_WINDOW_CLASSES = ("mmui::SearchMsgUniqueChatWindow",)
LOGIN_CLASSES = ("mmui::LoginWindow",)
MAIN_NAME_HINTS = MAIN_NAMES
SEARCH_EDIT_CLASSES = ("mmui::XValidatorTextEdit",)
# 「搜索」输入框在 4.1.15 有三处：左上会话搜索、聊天记录搜索、群成员面板搜索。
# 只有**会话搜索**能打开会话；后两处都在 ChatDetailView 子树里，误选它们会让
# open_chat 把词打进聊天搜索/群成员搜索里，然后报「会话打不开」。
SEARCH_EDIT_EXCLUDE_ANCESTORS = (
    "mmui::ChatDetailView",
    "mmui::ChatMessagePage",
    "mmui::ChatTitleBarMasterView",
    "mmui::ChatRoomMemberInfoView",
    "mmui::ChatInfoView",
)
SESSION_LIST_AIDS = ("session_list",)
SEARCH_LIST_AIDS = ("search_list",)
CHAT_INPUT_AIDS = ("chat_input_field",)
SNS_LIST_CLASSES = ("mmui::TimeLineListView",)
SNS_LIST_AIDS = ("sns_list",)

# 左侧导航栏（4.1.13 实测）：MainTabBar 下四个 XTabBarItem，顺序固定
# 微信/通讯录/收藏/发现。tab 自己读不到选中态（ButtonControl，既不支持
# SelectionItem 模式，LegacyIAccessible.State 也恒为 0），各页控件在树里又常驻，
# 所以判不出当前页——只能无条件点一下，见 WeChatUIA.back_to_chat_tab。
MAIN_TAB_BAR_CLS = "mmui::MainTabBar"
TAB_ITEM_CLS = "mmui::XTabBarItem"
CHAT_TAB_NAME = "微信"


def _title_is_main(title: str) -> bool:
    """允许主窗标题带未读数，排除标题包含产品名的聊天窗和登录窗。"""
    return re.sub(r'\s*[(（]\d+\+?[)）]$', '', (title or '').strip()) in MAIN_NAMES


def _aid_hit(aid: str, candidates) -> bool:
    """AutomationId 容错匹配（新旧版通用）。

    旧版 aid 是短名（session_list）；新版是点分路径
    （MainView.main_tabbar…）。故：精确 / 点分段完全相等 / 结尾匹配 均算命中。
    """
    a = (aid or "").strip().lower()
    if not a:
        return False
    segs = a.split(".")
    for c in candidates:
        cl = (c or "").lower()
        if not cl:
            continue
        if a == cl or a.endswith("." + cl) or cl in segs:
            return True
    return False


def _control_key(control):
    """不同 Python 包装对象仍可能指向同一个 UIA 元素。"""
    try:
        runtime_id = tuple(control.GetRuntimeId())
        if runtime_id:
            return ('uia', runtime_id)
    except Exception:
        pass
    return ('object', id(control))


def _walk_controls(root, max_depth=40, *, deadline=None, preorder=True,
                   max_nodes=4096, stats=None, prune=None):
    """按 RuntimeId 去重；deadline 限制遍历，不中断单次底层 COM 调用。"""
    if stats is None:
        stats = {}
    stats.update(nodes=0, truncated=False)
    if root is None:
        return
    stack = [(root, 0)]
    seen = set()
    while stack:
        if len(seen) >= max_nodes or (deadline is not None and time.monotonic() >= deadline):
            stats['truncated'] = True
            break
        el, d = stack.pop()
        if d > max_depth:
            continue
        key = _control_key(el)
        if key in seen:
            wxlog.debug('跳过重复 UIA 节点，避免控件树循环')
            continue
        seen.add(key)
        stats['nodes'] = len(seen)
        yield el, d
        if d >= max_depth:
            continue
        try:
            if prune and prune(el):
                continue
        except Exception:
            # 微信可能在读取节点与决定是否展开之间重建该控件。
            stats['truncated'] = True
            continue
        if deadline is not None and time.monotonic() >= deadline:
            stats['truncated'] = True
            break
        try:
            # GetChildren 内部无界读取 NextSibling，必须在同级枚举时也检查循环。
            children = []
            siblings = set()
            child = el.GetFirstChildControl()
            while child is not None:
                if (len(seen) + len(stack) + len(siblings) >= max_nodes
                        or (deadline is not None and time.monotonic() >= deadline)):
                    stats['truncated'] = True
                    break
                child_key = _control_key(child)
                if child_key in siblings:
                    wxlog.debug('终止循环的 UIA 兄弟节点枚举')
                    stats['truncated'] = True
                    break
                siblings.add(child_key)
                if child_key not in seen:
                    children.append(child)
                child = child.GetNextSiblingControl()
        except Exception:
            stats['truncated'] = True
        for k in reversed(children) if preorder else children:
            stack.append((k, d + 1))


def _find_by(root, pred, max_depth: int = 40, *, deadline=None, preorder=False):
    for el, _ in _walk_controls(root, max_depth, deadline=deadline, preorder=preorder):
        try:
            if pred(el):
                return el
        except Exception:
            pass
    return None


def _leaf_id(c):
    """仅匹配末段，避免把带父级路径的子控件当成父级。"""
    return (c.AutomationId or '').rsplit('.', 1)[-1]


def _is_timeline(c):
    return (c.ClassName in SNS_LIST_CLASSES or
            (c.ControlTypeName == 'ListControl' and _leaf_id(c) in SNS_LIST_AIDS)) and not c.IsOffscreen


def _find_timeline(root, *, deadline=None):
    """同时用于朋友圈导航和读取，不展开时间线里的动态正文。"""
    stats, hits, legacy = {}, [], []
    sns_depth = None
    if deadline is None:
        deadline = time.monotonic() + 2
    for c, depth in _walk_controls(root, deadline=deadline, stats=stats, max_nodes=2000,
                                   prune=lambda c: c.ControlTypeName == 'ListControl'):
        if sns_depth is not None and depth <= sns_depth:
            sns_depth = None
        if c.ClassName in ('mmui::SNSContentView', 'mmui::SNSWindow') and not c.IsOffscreen:
            sns_depth = depth
        if _is_timeline(c):
            hits.append(c)
        elif sns_depth is not None and c.ControlTypeName == 'ListControl' and not c.IsOffscreen:
            # 旧版可能仅提供列表子级的评论按钮；不要在聊天记录或搜索列表里用该线索。
            if ('Moment' in c.ClassName or 'moment' in _leaf_id(c).lower()
                    or _find_by(c, lambda child: child.ControlTypeName == 'ButtonControl'
                                and child.Name in ('评论', 'Comment'), 1, deadline=deadline)):
                legacy.append(c)
    matches = hits or legacy
    return matches[0] if len(matches) == 1 and not stats['truncated'] else None


def _layout(win, *, max_nodes=1500, timeout=3.0, diagnostic=False):
    """一次遍历配对聊天输入框和发送按钮。跳过消息/会话行，避免逐条读取正文。"""
    stats, hits, path = {}, {}, []
    merged = legacy = modern = False
    panel = None
    panel_depth = -1

    def record(key, c):
        hits.setdefault(key, []).append((c, depth, panel))

    def prune(c):
        return (path[-1] in ('mmui::RecyclerListView', 'mmui::XTableView', 'mmui::TimeLineListView')
                or (diagnostic and c.ControlTypeName == 'ListControl' and _leaf_id(c) in SNS_LIST_AIDS))

    for c, depth in _walk_controls(win, deadline=time.monotonic()+timeout,
                                   max_nodes=max_nodes, stats=stats, prune=prune):
        del path[depth:]
        if depth <= panel_depth:
            panel = None
            panel_depth = -1
        try:
            cls, kind = c.ClassName, c.ControlTypeName
            path.append(cls)
            if cls == 'mmui::ChatInputView':
                modern = True
                panel, panel_depth = c, depth
            if cls in ('mmui::SNSContentView', 'mmui::TimeLineListView'):
                merged = True
            if cls == 'mmui::SNSWindow':
                legacy = True
            if diagnostic:
                if cls in MAIN_CLASSES:
                    record('main_window', c)
                if cls == MAIN_TAB_BAR_CLS:
                    record('main_tabbar', c)
                if _is_timeline(c):
                    record('sns_list', c)
                if kind == 'ListControl' and _leaf_id(c) in SESSION_LIST_AIDS:
                    record('session_list', c)
                if (kind == 'ListControl' or cls == 'mmui::RecyclerListView') and \
                        _leaf_id(c) in ('chat_message_list', 'chat_log_message_list'):
                    record('message_list', c)
            if kind not in ('EditControl', 'TextControl', 'ButtonControl') or c.IsOffscreen:
                continue
            if kind == 'TextControl' and _leaf_id(c) == 'current_chat_name_label':
                record('chat_title', c)
            if kind == 'EditControl':
                if (_leaf_id(c) in CHAT_INPUT_AIDS
                        and 'leave_message_view' not in (c.AutomationId or '').split('.')):
                    record('chat_input', c)
                elif (diagnostic and SEARCH_EDIT_NAME in (c.Name or '')
                      and not any(p in SEARCH_EDIT_EXCLUDE_ANCESTORS for p in path)):
                    record('search_box', c)
            if panel is not None and kind == 'ButtonControl':
                label = (c.Name or '').strip()
                if label in ('发送', 'Send'):
                    record('send_button', c)
                elif diagnostic:
                    for prefix, key in (('发送表情', 'emoji'), ('发送文件', 'file'),
                                        ('发语音', 'voice'), ('发送收藏', 'favorite')):
                        if label.startswith(prefix):
                            record(key, c)
        except Exception:
            if len(path) == depth:
                path.append('')
            stats['truncated'] = True

    anchors = {key: rows[0][0] for key, rows in hits.items() if len(rows) == 1}
    if win.ClassName in HISTORY_WINDOW_CLASSES:
        anchors.pop('chat_input', None)
    if ('chat_input' not in anchors or 'send_button' not in anchors
            or hits['chat_input'][0][2] is not hits['send_button'][0][2]):
        anchors.pop('send_button', None)
    stats.update(modern=modern, merged=merged, legacy=legacy,
                 ambiguous=any(len(hits.get(k, ())) > 1 for k in
                               ('chat_input', 'chat_title', 'send_button')),
                 depths={k: hits[k][0][1] for k in anchors})
    return anchors, stats


DEFAULT_EXE = r"C:\Program Files\Tencent\Weixin\Weixin.exe"

# 搜索结果分区标题（aid 为空且名字命中此集合的才算分区头，其余空 aid 视为建议项）
SECTION_HEADERS = {
    "最常使用", "最近使用", "联系人", "群聊", "公众号", "服务号", "订阅号",
    "聊天记录", "收藏", "功能", "小程序", "最近使用过的小程序", "视频号",
    "企业微信联系人", "朋友圈", "搜索网络结果", "企业微信",
}

# ---------------------------------------------------------------------------
# 异常
# ---------------------------------------------------------------------------

class UIATimeout(Exception):
    """UIA 操作超时。"""


class UIANotAvailable(Exception):
    """UIA 树不可用（热激活失败 / 微信未运行等），调用方应降级到 OCR。"""


# ---------------------------------------------------------------------------
# 引擎
# ---------------------------------------------------------------------------

class WeChatUIA:
    """基于 UIAutomation 的微信 4.x 驱动引擎（混合驱动首选路径）。

    用法（一般通过 WeChatGUI 自动切换，也可独立使用）：:

        from wechatauto.uia_driver import WeChatUIA
        uia = WeChatUIA()
        uia.ensure_window()
        uia.open_chat('文件传输助手')
        uia.send_text('你好')

    多开时可传 hwnd=目标主窗口句柄；查找和恢复只限该窗口及原进程，
    目标失效时返回失败。省略 hwnd 保留自动发现行为。
    """

    def __init__(self, timeout: float = 15.0, search_timeout: float = 2.0,
                 hwnd: Optional[int] = None):
        self.timeout = timeout
        self.hwnd = hwnd
        self._bound_pid = self._pid_from_hwnd(hwnd) if hwnd is not None else None
        self._win = None
        # 线程安全：WeChatBot 等宿主可能在后台线程实例化本驱动，COM 未初始化
        # 时 uiautomation 会报「尚未调用 CoInitialize / 无法加载
        # UIAutomationCore.dll」。CoInitializeEx 幂等，主线程重复调用无害。
        try:
            auto.InitializeUIAutomationInCurrentThread()
        except Exception:
            pass
        try:
            auto.SetGlobalSearchTimeout(search_timeout)
        except Exception:
            pass

    # ------------------------------------------------------------------ 基础
    @staticmethod
    def is_running() -> bool:
        """微信是否在运行（多判据；**不把“探测失败”当成“未运行”**）。

        判据：① tasklist（中文 Windows 输出为 GBK）；② 主窗口标题（微信/Weixin，
        登录窗也算）；③ psutil 进程枚举。任一命中即 True。
        只有**所有判据都出错失败**时才写一行 stderr 说明原因——避免把探测失败
        伪装成“微信没在运行”（那种假报错会误导上层去重启/唤起微信）。
        """
        errors, absent = [], []
        try:
            import subprocess
            out = subprocess.run(
                ["tasklist", "/fi", "imagename eq Weixin.exe", "/nh"],
                capture_output=True, text=True, encoding="gbk", errors="replace",
                timeout=10).stdout or ""
            if "Weixin.exe" in out:
                return True
            absent.append("tasklist")
        except Exception as exc:
            errors.append("tasklist: %r" % (exc,))
        try:
            if _HAS_WIN32:
                hits = []

                def _cb(hwnd, _):
                    try:
                        if win32gui.IsWindowVisible(hwnd) and _title_is_main(
                                win32gui.GetWindowText(hwnd)):
                            hits.append(hwnd)
                    except Exception:
                        pass
                    return True

                win32gui.EnumWindows(_cb, None)
                if hits:
                    return True
                absent.append("主窗口标题")
            else:
                errors.append("主窗口标题: 无 win32")
        except Exception as exc:
            errors.append("主窗口标题: %r" % (exc,))
        try:
            import psutil
            for proc in psutil.process_iter(["name"]):
                if (proc.info.get("name") or "").lower() == "weixin.exe":
                    return True
            absent.append("psutil")
        except Exception as exc:
            errors.append("psutil: %r" % (exc,))
        if errors and not absent:
            import sys as _sys
            _sys.stderr.write(
                "[wechatauto] WeChatUIA.is_running(): 所有判据均失败，无法确定微信状态"
                "（%s）；本次按 False 返回，但不要据此断定微信已退出\n"
                % "；".join(errors))
        return False

    def wake(self) -> None:
        """weixin:// 协议唤起/显示窗口（托盘态也能拉起）；失败则拉起 exe。"""
        try:
            os.startfile("weixin://")
            return
        except Exception:
            pass
        try:
            import subprocess
            subprocess.Popen([DEFAULT_EXE])
        except Exception:
            wxlog.warning("拉起微信失败")

    def _wake_accessibility(self) -> bool:
        """确保 mmui 树物化：设系统读屏标志 + 逐窗口热写并校验（含候选重试）。

        这里兜住异常：PE 扫描/热写任何一步出错都只该让「UIA 这条路这次不可用」，
        调用方会自己回落 OCR/坐标。以前不兜，扫描里一个异常会一路冒出
        ``ensure_window``，把 ``quick_send`` 整个打断（用户实测崩在 198MB DLL 的
        扫描循环里）。KeyboardInterrupt 属于 BaseException，不在此列，照常中断。
        """
        if not _acc.hot_activate_enabled():
            return False
        ok = False
        candidates = self._candidate_hwnds()
        if not candidates and getattr(self, 'hwnd', None) is not None:
            return False
        for hwnd in candidates:
            try:
                ok = self._hot_activate_accessibility(hwnd) or ok
            except Exception as e:
                wxlog.warning("热激活 UIA 异常，本轮跳过（改用 OCR/坐标定位）：%s", e)
        if not ok:
            # 字节那条路走不通（不认识的结构/扫描失败）才动系统标志：真机对照过，
            # 树只跟 gate 字节走，读屏标志是全系统级开关，别在常规路径上顺手开。
            self._set_screen_reader_flag(True)
        if ok:
            self._win = None
            time.sleep(0.2)
        return ok

    # ------------------------------------------------------------------ 热激活
    # gate 本体挪到了 wechatauto.accessibility（扫 RVA / 写进程内存 / 校验），
    # 这里只留同名转发：调用方和离线自检一个字都不用改，而且 _wake_accessibility
    # 依旧走 self.，所以「worker 被换掉时它要能看见」那条判据仍然成立。
    _set_screen_reader_flag = staticmethod(_acc.AccessibilityGate._set_screen_reader_flag)
    _pid_from_hwnd = staticmethod(_acc.AccessibilityGate._pid_from_hwnd)
    _process_modules = staticmethod(_acc.AccessibilityGate._process_modules)
    _weixin_dll_module = classmethod(
        lambda cls, pid: _acc.AccessibilityGate._weixin_dll_module(pid))
    _mmui_present = staticmethod(_acc.AccessibilityGate._mmui_present)
    # 离线自检直接拿这几个当被测函数（PE 扫描的等价性/容错），保留同名入口
    _pe_sections = staticmethod(_acc.AccessibilityGate._pe_sections)
    _section_for_rva = staticmethod(_acc.AccessibilityGate._section_for_rva)
    _offset_to_rva = staticmethod(_acc.AccessibilityGate._offset_to_rva)
    _rip_xrefs_to_rva = staticmethod(_acc.AccessibilityGate._rip_xrefs_to_rva)
    _rip_xrefs_to_rva_ref = staticmethod(_acc.AccessibilityGate._rip_xrefs_to_rva_ref)
    _scan_qaccessible_candidates = staticmethod(
        _acc.AccessibilityGate._scan_qaccessible_candidates)
    _scan_qaccessible_active_rva = staticmethod(
        _acc.AccessibilityGate._scan_qaccessible_active_rva)
    _qaccessible_candidate_rvas = staticmethod(
        _acc.AccessibilityGate._qaccessible_candidate_rvas)
    _qaccessible_active_rva = staticmethod(_acc.AccessibilityGate._qaccessible_active_rva)
    _read_process_byte = staticmethod(_acc.AccessibilityGate._read_process_byte)
    _write_process_byte = staticmethod(_acc.AccessibilityGate._write_process_byte)

    def _hot_activate_accessibility(self, hwnd: int, verify: bool = True,
                                    max_candidates: int = 4) -> bool:
        return _acc.AccessibilityGate._hot_activate_accessibility(
            hwnd, verify=verify, max_candidates=max_candidates)

    @staticmethod
    def gate_block_hint(diag: dict, bits: Optional[int] = None) -> str:
        return _acc.gate_block_hint(diag, bits)

    def _warn_gate_blocked(self, diag: dict) -> None:
        _acc.warn_gate_blocked(diag)

    # ------------------------------------------------------------------ 窗口定位
    def _wechat_hwnds(self, diag: Optional[dict] = None):
        """可见、标题像主窗的微信窗口，按面积从大到小。

        只保留加载了 Weixin.dll 的主进程窗口，过滤掉无 DLL 的辅助进程窗口
        （其热激活必然失败，只会产生噪音警告）。

        ``diag`` 传一个 dict 时会填入扫描计数（``win32`` / ``matched`` / ``kept`` /
        ``dropped_no_dll``），供「一个窗口都没留下」时给出能定位的警告——那正是
        32 位解释器读不到 64 位进程模块的特征，静默返回空会被用户当成「控件树被屏蔽」。
        """
        if diag is not None:
            diag.update({'win32': bool(_HAS_WIN32), 'matched': 0, 'kept': 0,
                         'dropped_no_dll': 0})
        if not _HAS_WIN32:
            return []
        res = []

        def cb(h, _):
            try:
                title = win32gui.GetWindowText(h)
                if win32gui.IsWindowVisible(h) and _title_is_main(title):
                    if diag is not None:
                        diag['matched'] += 1
                    pid = self._pid_from_hwnd(h)
                    if pid and self._weixin_dll_module(pid):
                        l, t, r, b = win32gui.GetWindowRect(h)
                        res.append(((r - l) * (b - t), h))
                        if diag is not None:
                            diag['kept'] += 1
                    elif diag is not None:
                        diag['dropped_no_dll'] += 1
            except Exception:
                pass
            return True
        try:
            win32gui.EnumWindows(cb, None)
        except Exception:
            pass
        res.sort(reverse=True)
        return [h for _, h in res]

    def _anchor(self, hwnd):
        try:
            return auto.ControlFromHandle(hwnd)
        except Exception:
            return None

    def _candidate_hwnds(self, diag=None):
        """显式绑定后不再全局择窗；关闭或句柄被另一进程复用时失败。"""
        hwnd = getattr(self, 'hwnd', None)
        if hwnd is None:
            return self._wechat_hwnds(diag) if diag is not None else self._wechat_hwnds()
        try:
            if (win32gui.IsWindow(hwnd) and self._bound_pid
                    and self._pid_from_hwnd(hwnd) == self._bound_pid):
                return [hwnd]
        except Exception as exc:
            wxlog.debug('绑定的微信窗口不可用：%s', exc)
        return []

    def _find_main(self):
        # 自动发现仍只选主窗；独立窗必须由调用方显式指定 HWND。
        classes = MAIN_CLASSES
        if getattr(self, 'hwnd', None) is not None:
            classes += CHAT_WINDOW_CLASSES + HISTORY_WINDOW_CLASSES
        for h in self._candidate_hwnds():
            c = self._anchor(h)
            try:
                if c is not None and (c.ClassName or "") in classes:
                    if getattr(self, 'hwnd', None) is not None and (
                            int(c.NativeWindowHandle) != h
                            or getattr(c, 'ProcessId', self._bound_pid) != self._bound_pid):
                        continue
                    return c
            except Exception:
                continue
        return None

    def window_kind(self) -> str:
        """返回绑定窗口类型：main / chat / history / unknown；不切换窗口。"""
        win = self._find_main()
        if win is not None:
            for kind, classes in (('main', MAIN_CLASSES), ('chat', CHAT_WINDOW_CLASSES),
                                  ('history', HISTORY_WINDOW_CLASSES)):
                if win.ClassName in classes:
                    return kind
        return 'unknown'

    def _login_window(self):
        for h in self._candidate_hwnds():
            c = self._anchor(h)
            if c is not None and (c.ClassName or "") in LOGIN_CLASSES:
                return c
        return None

    # ------------------------------------------------------------------ 前台/登录
    @staticmethod
    def _force_foreground(hwnd) -> bool:
        if not _HAS_WIN32 or not hwnd:
            return False
        try:
            if win32gui.IsIconic(hwnd):
                win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
        except Exception:
            pass
        if win32gui.GetForegroundWindow() == hwnd:
            return True
        cur = win32api.GetCurrentThreadId()
        fg = win32gui.GetForegroundWindow()
        fgt = win32process.GetWindowThreadProcessId(fg)[0] if fg else 0
        try:
            if fgt:
                win32process.AttachThreadInput(cur, fgt, True)
        except Exception:
            pass
        ok = False
        for _ in range(3):
            try:
                win32gui.ShowWindow(hwnd, win32con.SW_SHOW)
                win32gui.BringWindowToTop(hwnd)
                win32gui.SetForegroundWindow(hwnd)
                if win32gui.GetForegroundWindow() == hwnd:
                    ok = True
                    break
            except Exception:
                pass
            time.sleep(0.1)
        try:
            if fgt:
                win32process.AttachThreadInput(cur, fgt, False)
        except Exception:
            pass
        return ok

    def _activate(self, win) -> None:
        if not self._force_foreground(win.NativeWindowHandle):
            try:
                win.ShowWindow(9)
            except Exception:
                pass
            try:
                win.SetActive()
            except Exception:
                pass
        time.sleep(0.25)

    def _wait_main(self, timeout: float, allow_login: bool = True,
                   allow_accessibility_wake: bool = True):
        deadline = time.time() + max(timeout, 15)
        last_wake = 0.0
        last_pull = time.time()
        while time.time() < deadline:
            if allow_login:
                self._auto_login()
            w = self._find_main()
            if w is not None:
                self._win = w
                self._activate(w)
                return w
            if (allow_accessibility_wake and self._login_window() is None
                    and self._candidate_hwnds() and time.time() - last_wake > 5):
                # 周期性复写 gate：微信重启/重建窗口后该字节会归零，
                # 需补写以免子控件「昨天能扫今天扫不到」（内部含校验与候选重试）
                self._wake_accessibility()
                last_wake = time.time()
                continue
            if (getattr(self, 'hwnd', None) is None and self._login_window() is None
                    and time.time() - last_pull > 6):
                self.wake()
                last_pull = time.time()
            time.sleep(0.8)
        raise UIATimeout("等待微信主窗口超时（客户端未就绪）。")

    def is_materialized(self) -> bool:
        """当前是否已物化出 mmui 树（即能扫到子控件）。"""
        return self._find_main() is not None

    def describe_layout(self, *, max_nodes: int = 1500, timeout: float = 3.0) -> dict:
        """按锚点报告相对根窗口的深度；truncated 表示预算耗尽或树中途失效。"""
        rep = {"main_class": None, "title": None, "layout": "unknown",
               "anchors": {}, "depths": {}, "wechat_hwnds": self._candidate_hwnds()}
        w = self._find_main()
        if w is None:
            rep["layout"] = "not-materialized-or-not-running"
            return rep
        rep["main_class"] = w.ClassName
        try:
            rep["title"] = w.Name
        except Exception:
            pass
        anchors, stats = _layout(w, max_nodes=max_nodes, timeout=timeout, diagnostic=True)
        rep.update(stats)
        rep["layout"] = ("standalone-chat" if w.ClassName in CHAT_WINDOW_CLASSES
                         else "history" if w.ClassName in HISTORY_WINDOW_CLASSES
                         else "merged" if stats["merged"]
                         else "legacy" if stats["legacy"] else "chat")
        for key in ('main_window', 'search_box', 'session_list', 'chat_input',
                    'main_tabbar', 'sns_list', 'message_list', 'chat_title',
                    'send_button', 'emoji', 'file', 'voice', 'favorite'):
            el = anchors.get(key)
            rep["anchors"][key] = (f"{el.ClassName}|{el.AutomationId}" if el else None)
        return rep

    def ensure_materialized(self, timeout: float = 6.0, force: bool = False) -> bool:
        """确保 mmui 树物化：窗口在但子控件扫不到时热写 gate 并校验。

        与 ensure_window 的分工：本方法不拉起/置前窗口，只修复「窗口存在、
        但树退化成 Qt 空壳」的状态，供长驻进程按需自愈（微信重启/升级后
        gate byte 归零导致子控件整片消失的场景）。force=True 时即使当前
        已物化也重新走一遍热写校验。
        """
        if not force and self._find_main() is not None:
            return True
        if not _acc.hot_activate_enabled():
            return False
        scan = {}
        if not self._candidate_hwnds(scan):
            self._warn_gate_blocked(scan)
            return False
        deadline = time.time() + max(1.0, timeout)
        while True:
            self._wake_accessibility()
            if self._find_main() is not None:
                return True
            if time.time() >= deadline:
                return False
            time.sleep(0.5)

    def ensure_window(self, wake: bool = True, timeout: Optional[float] = None) -> bool:
        """确保可访问的绑定窗口存在并置前，返回是否成功。

        优先 ControlFromHandle 按句柄锚定拿 mmui 树；若树未物化（只剩 Qt
        外壳）则对当前 Weixin 进程热激活，不重启微信。任一环节失败返回
        False，由调用方降级到 OCR。
        """
        timeout = timeout or self.timeout
        w = self._find_main()
        if w is not None:
            self._win = w
            self._activate(w)
            return True
        self._win = None
        if not wake:
            return False
        # 关掉热激活后不会再有树物化，别白等 _wait_main 的十几秒，直接让调用方降级
        if not _acc.hot_activate_enabled():
            return False
        try:
            if self._login_window() is not None:
                self._auto_login()
            elif self._candidate_hwnds():
                # 窗口在但树可能是 Qt 空壳：热写 gate 并校验（候选自动重试）
                self.ensure_materialized(timeout=min(6.0, max(2.0, timeout / 2)))
            else:
                if getattr(self, 'hwnd', None) is not None:
                    return False
                # 走到这里说明连可用窗口都没扫到：以前是静默改走「读屏标志 + wake」，
                # 用户只看到「没树」，看不出是没登录还是位数不对。
                scan = {}
                self._wechat_hwnds(scan)
                self._warn_gate_blocked(scan)
                self._set_screen_reader_flag(True)
                self.wake()
            self._wait_main(timeout)
            return self._win is not None
        except UIATimeout:
            return False
        except Exception as e:
            wxlog.debug("ensure_window 失败：%s", e)
            return False

    def _auto_login(self) -> bool:
        lw = self._login_window()
        if lw is None:
            return False
        self._force_foreground(lw.NativeWindowHandle)
        time.sleep(0.3)
        for nm in LOGIN_BTN_NAMES:
            btn = lw.ButtonControl(Name=nm)
            if btn.Exists(0.2, 0.1):
                btn.Click()
                time.sleep(1.2)
                return True
        ob = lw.ButtonControl(ClassName=LOGIN_OUTLINE_CLASS)
        if ob.Exists(0.2, 0.1) and (ob.Name or "").strip():
            ob.Click()
            time.sleep(1.2)
            return True
        return False

    # ------------------------------------------------------------------ 剪贴板
    @staticmethod
    def _clip_get() -> str:
        try:
            import pyperclip
            return pyperclip.paste()
        except Exception:
            pass
        try:
            return auto.GetClipboardText()
        except Exception:
            return ""

    @staticmethod
    def _clip_set(text: str) -> None:
        try:
            import pyperclip
            pyperclip.copy(text)
            return
        except Exception:
            pass
        try:
            auto.SetClipboardText(text)
        except Exception:
            pass

    @staticmethod
    def _set_cursor(x: int, y: int) -> None:
        """把光标走到目标点（轨迹与步数见 :mod:`wechatauto.rhythm`）。"""
        try:
            import ctypes
            rhythm.move_to(ctypes.windll.user32, int(x), int(y))
        except Exception:
            pass

    @staticmethod
    def _mouse_wheel(delta: int) -> None:
        try:
            import ctypes
            ctypes.windll.user32.mouse_event(0x0800, 0, 0, int(delta), 0)
        except Exception:
            pass

    @staticmethod
    def _left_click() -> None:
        try:
            import ctypes
            ctypes.windll.user32.mouse_event(0x0002, 0, 0, 0, 0)  # down
            rhythm.nap(0.05)
            ctypes.windll.user32.mouse_event(0x0004, 0, 0, 0, 0)  # up
        except Exception:
            pass

    def _double_click(self) -> None:
        """按当前节奏对 100 ms 基准间隔取一次倍率，包含首次按住的时间。"""
        interval = 0.1 * rhythm.spread(*rhythm.profile().nap)
        second_down = time.perf_counter() + interval
        self._left_click()
        remaining = second_down - time.perf_counter()
        if remaining > 0:
            time.sleep(remaining)
        self._left_click()

    @staticmethod
    def _right_click() -> None:
        try:
            import ctypes
            ctypes.windll.user32.mouse_event(0x0008, 0, 0, 0, 0)  # down
            rhythm.nap(0.05)
            ctypes.windll.user32.mouse_event(0x0010, 0, 0, 0, 0)  # up
        except Exception:
            pass

    # ---------------------------------------------------------- 渲染层穿透
    # 微信 4.x 的界面全画在 MMUIRenderSubWindowHW 上，该窗口带
    # WS_EX_LAYERED|WS_EX_TRANSPARENT：mouse_event 的命中测试会跳过它，
    # 点击落到后面的主窗口，界面上就是「点了没反应」。uiautomation 的
    # Control.Click() 内部也是 mouse_event，所以同样打不中（实测：搜索下拉
    # 结果点完界面纹丝不动）。guia 侧的 wx_click/wx_wheel 一直在处理这件事，
    # UIA 驱动这边补齐——先临时摘掉鼠标所在那条窗口链的 WS_EX_TRANSPARENT。
    GWL_EXSTYLE = -20
    WS_EX_TRANSPARENT = 0x00000020

    @staticmethod
    def _win_chain(x: int, y: int) -> List[int]:
        """(x,y) 这一点从最上层窗口开始、逐级向上的句柄列表。"""
        try:
            u = ctypes.windll.user32
            cur = u.WindowFromPoint(wintypes.POINT(int(x), int(y)))
        except Exception:
            return []
        out = []
        for _ in range(6):
            if not cur:
                break
            out.append(int(cur))
            cur = u.GetParent(cur)
        return out

    def _clear_transparent(self, x: int, y: int) -> List[Tuple[int, int]]:
        """摘掉该点窗口链上的 WS_EX_TRANSPARENT，返回待还原的 (句柄, 原样式)。"""
        u = ctypes.windll.user32
        saved = []
        for h in self._win_chain(x, y):
            try:
                ex = ctypes.c_long(u.GetWindowLongW(h, self.GWL_EXSTYLE)).value & 0xFFFFFFFF
            except Exception:
                continue
            if ex & self.WS_EX_TRANSPARENT:
                try:
                    u.SetWindowLongW(h, self.GWL_EXSTYLE,
                                     ex & ~self.WS_EX_TRANSPARENT)
                    saved.append((h, ex))
                except Exception:
                    pass
        if saved:
            time.sleep(0.05)
        return saved

    def _restore_transparent(self, saved: List[Tuple[int, int]]) -> None:
        u = ctypes.windll.user32
        for h, ex in saved:
            try:
                u.SetWindowLongW(h, self.GWL_EXSTYLE, ex)
            except Exception:
                pass
        if saved:
            time.sleep(0.05)

    def _click_at(self, x: int, y: int, right: bool = False, *, double: bool = False) -> None:
        self._set_cursor(x, y)
        rhythm.nap(0.12)
        saved = self._clear_transparent(x, y)
        try:
            if right:
                self._right_click()
            elif double:
                self._double_click()
            else:
                self._left_click()
        finally:
            self._restore_transparent(saved)
        rhythm.nap(0.2)

    def _click_ctrl(self, ctrl, right: bool = False) -> bool:
        """点一下控件矩形**内部的随机点**（走 _click_at，不吃 WS_EX_TRANSPARENT 的亏）。

        故意不点正中：每次都命中同一个像素是脚本最明显的特征，而人手落在
        控件内任意处。``rhythm.point`` 保证四边内缩后再取点。
        """
        try:
            r = ctrl.BoundingRectangle
        except Exception:
            return False
        if not r or r.width() <= 0 or r.height() <= 0:
            return False
        x, y = rhythm.point((r.left, r.top, r.right, r.bottom))
        self._click_at(x, y, right=right)
        return True

    def _raw_click_ctrl(self, ctrl) -> bool:
        """不做「摘 WS_EX_TRANSPARENT」那一步的兜底点击，但**仍走拟人落点与轨迹**。

        2026-10-23 实测（主窗最大化、停在朋友圈页）：``_click_ctrl`` 那条
        「临时摘掉 WS_EX_TRANSPARENT」的流程在这个布局下会把点击吃掉，连点
        4 次导航栏都不切页；裸 ``mouse_event`` 一次就切回去了。这里只省掉
        摘透明层，落点仍用 :func:`rhythm.point`（控件内随机点）、光标仍用
        :func:`rhythm.move_to` 走过去、等待仍用 :func:`rhythm.nap`。
        只在常规路径全部失败后调用，不改变日常点击策略。
        """
        try:
            r = ctrl.BoundingRectangle
        except Exception:
            return False
        if not r or r.width() <= 0 or r.height() <= 0:
            return False
        x, y = rhythm.point((r.left, r.top, r.right, r.bottom))
        try:
            self._force_foreground(self._win.NativeWindowHandle)
            u = ctypes.windll.user32
            rhythm.move_to(u, int(x), int(y))
            rhythm.nap(0.12)
            u.mouse_event(0x0002, 0, 0, 0, 0)
            rhythm.nap(0.06)
            u.mouse_event(0x0004, 0, 0, 0, 0)
            rhythm.nap(0.2)
            return True
        except Exception:
            return False

    def _wheel_at(self, x: int, y: int, delta: int) -> None:
        self._set_cursor(x, y)
        rhythm.nap(0.1)
        saved = self._clear_transparent(x, y)
        try:
            self._mouse_wheel(delta)
        finally:
            self._restore_transparent(saved)

    # ------------------------------------------------------------------ 控件定位
    @staticmethod
    def _search_button(win):
        """微信搜索入口**收起**时的可点击控件。

        4.1.15 起是 Name=「搜索」的 ButtonControl；4.2.2.13 实测收起态改为
        ``mmui::XHBoxView``（GroupControl，Name=「搜索」），点击它之后才会
        物化出 Name=「搜索」的 EditControl（见 ``_search_box_present``）。
        """
        return _find_by(
            win,
            lambda c: (c.Name or "").strip() == SEARCH_EDIT_NAME
            and ("Button" in c.ControlTypeName
                 or (c.ClassName or "") == "mmui::XHBoxView"),
            max_depth=40,
        )

    def _search_box_present(self, win):
        """只认左侧的会话搜索框，避免把搜索词写进聊天区。"""
        anchors, stats = _layout(win, diagnostic=True)
        return None if stats['truncated'] else anchors.get('search_box')

    @staticmethod
    def _in_chat_scope(ctrl) -> bool:
        """控件是否在右侧聊天区（聊天记录/群成员面板）里。"""
        cur = ctrl
        for _ in range(10):
            try:
                cur = cur.GetParentControl()
            except Exception:
                return False
            if cur is None:
                return False
            try:
                if (cur.ClassName or "") in SEARCH_EDIT_EXCLUDE_ANCESTORS:
                    return True
            except Exception:
                continue
        return False

    def _search_box(self, win, expand: bool = False):
        """定位搜索输入框。

        ``expand=True`` 允许**点一下收起的搜索按钮**把它展开（4.1.15+ 静止状态下
        树里没有输入框）。实测 ``Invoke()`` 是空操作、必须真点，所以这动作有副作用，
        只有真要搜索时才传；``search_box_rect`` 那种只读锚点不传。
        """
        box = self._search_box_present(win)
        if box is not None or not expand:
            return box
        btn = self._search_button(win)
        if btn is None or not self._click_ctrl(btn):
            return None
        for _ in range(4):
            time.sleep(0.3)
            box = self._search_box_present(win)
            if box is not None:
                return box
        return None

    def _chat_input(self, win=None):
        win = win or self._win
        if win is None or win.ClassName in HISTORY_WINDOW_CLASSES:
            return None
        anchors, stats = _layout(win)
        return None if stats['truncated'] else anchors.get('chat_input')

    def _session_row(self, who: str):
        """只在当前会话列表里匹配完整会话名或原生标识，不匹配摘要。"""
        if not who or not self._win or self._win.ClassName not in MAIN_CLASSES:
            return None
        deadline = time.monotonic() + 2
        sessions = _find_by(self._win, lambda c: c.ControlTypeName == 'ListControl'
                            and _leaf_id(c) in SESSION_LIST_AIDS and not c.IsOffscreen,
                            deadline=deadline)
        rows, stats = [], {}
        for c, depth in _walk_controls(sessions, 2, deadline=deadline, stats=stats):
            if not depth or c.ClassName != 'mmui::ChatSessionCell' or c.IsOffscreen:
                continue
            if ((c.Name or '').split('\n', 1)[0].strip() == who
                    or (c.AutomationId or '').endswith('.session_item_' + who)
                    or c.AutomationId == 'session_item_' + who):
                rows.append(c)
        return rows[0] if len(rows) == 1 and not stats.get('truncated') else None

    def current_chat(self) -> Optional[str]:
        if self._win is not None and self._win.ClassName in CHAT_WINDOW_CLASSES:
            # 独立窗的输入控件 Name 只是「输入」，会话名称来自根窗口。
            return self._win.Name or None
        e = self._chat_input()
        return (_clean_chat_name(e.Name) if e else None)

    def search_box_rect(self) -> Optional[Tuple[int, int, int, int]]:
        """搜索框的物理矩形 (left, top, right, bottom)，拿不到返回 None。

        给 guia 的 OCR 兜底路径当点击锚点：那边的 ``SEARCH_BOX_RATIO`` 是按
        窗高比例算的，窗口一改尺寸就飘（实测飘到聊天输入框里，搜索词被粘进
        了别人的会话）。控件树里有精确矩形，没必要猜。
        """
        if self._win is None and not self.ensure_window():
            return None
        target = self._search_box(self._win) or self._search_button(self._win)
        if target is None:
            return None
        try:
            r = target.BoundingRectangle
            return (r.left, r.top, r.right, r.bottom)
        except Exception:
            return None

    def _search_popup_hwnds(self, hwnd: int, pid: int) -> List[int]:
        """只接受绑定窗口所属、且仍由同一微信进程拥有的顶层弹窗。"""
        if not _HAS_WIN32:
            return []
        targets = []

        def collect(candidate, _):
            if candidate == hwnd or not win32gui.IsWindowVisible(candidate):
                return True
            if self._pid_from_hwnd(candidate) != pid:
                return True
            owner = win32gui.GetWindow(candidate, win32con.GW_OWNER)
            seen = set()
            while owner and owner not in seen:
                if owner == hwnd:
                    targets.append(candidate)
                    break
                seen.add(owner)
                owner = win32gui.GetWindow(owner, win32con.GW_OWNER)
            return True

        win32gui.EnumWindows(collect, None)
        return targets

    def _find_search_list(self, timeout: float = 3.0):
        # 全桌面、近乎无限深度的 Exists 无法兑现超时，也会进入另一账号的异常树。
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            root = self._find_main()
            if root is None:
                return None
            hwnd = int(root.NativeWindowHandle)
            pid = self._pid_from_hwnd(hwnd)
            if not pid or (self._bound_pid is not None and pid != self._bound_pid):
                return None
            roots = [root]
            for popup in self._search_popup_hwnds(hwnd, pid):
                if self._pid_from_hwnd(popup) != pid:
                    continue
                try:
                    control = auto.ControlFromHandle(popup)
                    if control is not None and int(control.NativeWindowHandle) == popup:
                        roots.append(control)
                except Exception as exc:
                    wxlog.debug('搜索弹窗已失效：%s', exc)
            for candidate in roots:
                hit = _find_by(candidate, lambda c: (c.ControlTypeName == 'ListControl'
                               and _aid_hit(getattr(c, 'AutomationId', ''), SEARCH_LIST_AIDS)),
                               max_depth=25, deadline=deadline)
                if hit is not None:
                    return hit
            remaining = deadline - time.monotonic()
            if remaining > 0:
                time.sleep(min(0.2, remaining))
        return None

    def _collect_results(self, keyword: str, settle: float = 1.5) -> List[dict]:
        """采集去重后的候选 [{name, section, aid, cell}]。"""
        lst = self._find_search_list()
        if lst is None:
            return []
        deadline = time.time() + settle
        raw = []
        while time.time() < deadline:
            section = None
            raw = []
            stats = {}
            for c, depth in _walk_controls(lst, 1, deadline=time.monotonic()+settle,
                                           stats=stats):
                if not depth:
                    continue
                name = c.Name or ""
                aid = c.AutomationId or ""
                head = name.strip()
                if not aid:
                    if head in SECTION_HEADERS:
                        section = head
                        continue
                    # 4.2.2.13 的文件传输助手也可能只有“功能”分区和行类名。
                    if not (section == '功能' and head == keyword.strip() == '文件传输助手'
                            and c.ClassName == 'mmui::XTableCell'):
                        continue
                elif not re.search(r'(?:^|\.)search_item_', aid):
                    continue
                if section in ('聊天记录', '搜索网络结果', '朋友圈', '收藏', '小程序',
                               '最近使用过的小程序', '视频号'):
                    continue
                raw.append({
                    "cell": c,
                    "name": name.split("\n", 1)[0].strip(),
                    "section": section,
                    "aid": aid,
                })
            if stats['truncated']:
                return []
            if raw:
                break
            time.sleep(0.2)

        kw = keyword.strip()
        matched = [r for r in raw if r["name"] == kw]

        # 最常使用/最近使用中重复出现的同一 aid 去重
        non_freq = {r["aid"] for r in matched
                    if r["section"] not in ("最常使用", "最近使用")}
        pruned = [r for r in matched
                  if not (r["section"] in ("最常使用", "最近使用")
                          and r["aid"] in non_freq)]
        for i, r in enumerate(pruned):
            r["index"] = i
        return pruned

    # ------------------------------------------------------------------ 高层动作
    @staticmethod
    def _resolve_search_keyword(keyword: str) -> List[str]:
        """把账号/username 解析成微信搜索框能命中的关键词列表。

        微信搜索框不认 wxid（系统账号），只认昵称/备注/微信号(alias)。
        优先返回直接命中词（原样），再尝试 DB 映射：username 精确 → 昵称/备注/微信号。
        """
        candidates = [keyword]
        if keyword == 'filehelper':
            return ['文件传输助手', 'File Transfer']
        if keyword in ('文件传输助手', 'File Transfer'):
            return candidates
        try:
            from wechatauto.db import WeChatDB
            db = WeChatDB()
            # search_contact 按子串查找，不能把任意命中者的备注作为下一个发送目标。
            exact = [h for h in db.search_contact(keyword) if h.get('username') == keyword]
            if len(exact) == 1:
                for k in (exact[0].get("remark"), exact[0].get("nick_name")):
                    if k and k not in candidates:
                        candidates.append(k)
        except Exception:
            pass
        return candidates

    @staticmethod
    def _chat_page_ready(win) -> bool:
        """聊天页那一片「看得见」没有：会话列表或搜索框任一在树里就算看得见。

        只认这两样，不认消息列表——窄窗口里开着会话时消息列表本来就在。
        实测（主窗 848×1274、开着会话）：``session_list`` 与搜索框**整片不在树里**，
        而导航栏 4 颗 tab 的 ``IsSelected``/``SelectionItemPattern`` 一个都读不出来，
        所以判「有没有回到会话列表」只能靠这两样，不能靠 tab 的选中态。
        """
        if win is None:
            return False
        anchors, _ = _layout(win, diagnostic=True)
        return any(key in anchors for key in ('session_list', 'search_box'))

    def back_to_chat_tab(self, settle: float = 1.0, max_clicks: int = 2,
                         require_list: bool = False) -> bool:
        """点导航栏第一个 tab（「微信」栏），把主窗带回聊天页。

        朋友圈相关接口（``WeChat.SwitchToMoments``）会把主窗留在朋友圈页，那里
        会话列表和消息列表都不渲染，之后一切按搜索框/消息列表走的操作静默失败
        （实测只剩一句 ``message_list is None``）。

        这里**不按控件判页**（切到通讯录/收藏/发现以后，会话列表、消息列表、搜索框
        照样报 ``offscreen=False``、rect 一个像素都不变，树读不出当前是哪一页），
        但**要按「聊天页那一片有没有渲染出来」再决定点不点第二下**：窄窗口（实测
        848px 宽）里开着会话时，点第一下「微信」只把主窗带回聊天页，**当前会话还开着**，
        ``session_list`` 和搜索框仍然不在树里——用户实测要再点一次才退出会话。
        只点一下的旧写法会让下一步的搜索框查找直接失败，看起来就是「会话打不开」。
        所以改成：点一下 → 等 ``settle`` → 看聊天页那一片出来没有 → 没出来且还有额度
        就再点一次。已经出来就**不再多点**（那一下会把用户正在看的会话切掉）。
        ``require_list=True`` 时判据更严：只认 ``session_list``（调用方真的要会话列表，
        而不只是搜索框）。tab 名匹配不上（改版/语言包）就按导航栏第一个 item 兜底，
        顺序固定微信在最前。找不到 MainTabBar 返回 False，不抛。
        """
        if self._win is None and not self.ensure_window():
            return False
        if self._win.ClassName in CHAT_WINDOW_CLASSES + HISTORY_WINDOW_CLASSES:
            return (not require_list and self._chat_input() is not None)
        bar = _find_by(self._win, lambda c: (c.ClassName or "") == MAIN_TAB_BAR_CLS,
                       max_depth=20)
        if bar is None:
            wxlog.debug("未找到 %s，跳不回聊天页", MAIN_TAB_BAR_CLS)
            return False
        item = _find_by(bar, lambda c: (c.ClassName or "") == TAB_ITEM_CLS
                        and (c.Name or "").strip() == CHAT_TAB_NAME, max_depth=6)
        if item is None:
            item = _find_by(bar, lambda c: (c.ClassName or "") == TAB_ITEM_CLS,
                            max_depth=6)
        if item is None:
            wxlog.debug("%s 下没有 %s，跳不回聊天页", MAIN_TAB_BAR_CLS, TAB_ITEM_CLS)
            return False

        def _ready():
            if not require_list:
                return self._chat_page_ready(self._win)
            w = self._find_main() or self._win
            return _find_by(w, lambda c: _aid_hit(getattr(c, "AutomationId", ""),
                                                  SESSION_LIST_AIDS),
                            max_depth=30) is not None

        if _ready():
            # 会话列表/搜索框本来就在：一点都不用点。旧写法无条件先点一下，那一下
            # 在窄窗口里正好把用户开着的会话切走。
            wxlog.debug("聊天页那一片已经渲染，不点导航栏")
            return True
        # 走 _click_ctrl 而不是 Control.Click()：后者是裸 mouse_event，会被
        # 渲染层的 WS_EX_TRANSPARENT 挡掉（见 _click_at 上方注释）。
        for n in range(1, max(1, int(max_clicks)) + 1):
            wxlog.debug("点导航栏「%s」栏第 %d 次，确保主窗回到聊天页/退出当前会话",
                        CHAT_TAB_NAME, n)
            if not self._click_ctrl(item):
                return False
            rhythm.nap(settle)
            if _ready():
                if n > 1:
                    wxlog.info("点第 %d 次「%s」栏才退出会话（会话列表已渲染）",
                               n, CHAT_TAB_NAME)
                return True
        # 点满还不算退出：窄窗口开着会话时搜索框不在树里，这一步不补点的话
        # open_chat 的搜索框查找会直接失败，报出来的就是「会话打不开」。
        # 新布局（最大化 + 竖排导航）下常规点击会被渲染层吃掉，且切页后的
        # 会话列表是懒渲染：点一次后要按 2.5s 轮询判据，仍不行再点一次
        # （人手遇到没反应的 tab 也会再点一下）。
        for attempt in (1, 2):
            if not self._raw_click_ctrl(item):
                break
            deadline = time.time() + 2.5
            while time.time() < deadline:
                rhythm.nap(0.35)
                if _ready():
                    wxlog.info("常规点击切不回聊天页，按拟人落点直接点击 %d 次后成功",
                               attempt)
                    return True
        wxlog.warning("点了 %d 次导航栏「%s」，会话列表和搜索框还是不在树里——"
                      "主窗大概率还开着会话（窄窗口点一次退不出去），"
                      "后面按搜索框/会话列表走的动作会失败",
                      max(1, int(max_clicks)), CHAT_TAB_NAME)
        return False

    def open_chat(self, keyword: str, index: Optional[int] = None,
                  section: Optional[str] = None, retries: int = 2) -> bool:
        """搜索并打开联系人/群聊；独立窗只接受当前会话。返回是否成功。

        传入 username/wxid 时自动映射为昵称/备注/微信号再搜索（微信搜索框
        不认 wxid）。搜索框残留会影响命中，每次打开前先清空重试。
        """
        self._selection_blocked = False
        self._selected_name = None
        if WxParam.BACKGROUND_SEND:
            from ._uia_send import background_ready
            return index is None and section is None and background_ready(self, keyword)
        if not keyword or not keyword.strip() or not self.ensure_window():
            return False
        win = self._win
        if win.ClassName in HISTORY_WINDOW_CLASSES:
            return False
        if win.ClassName in CHAT_WINDOW_CLASSES:
            # 独立窗固定属于一个会话。原生 ID 来自该根节点，不跨账号查库映射。
            aid = win.AutomationId or ''
            username = aid[len('ChatSingleWindow'):] if aid.startswith('ChatSingleWindow') else ''
            matched = bool(keyword and keyword in (self.current_chat(), username))
            if not matched:
                wxlog.warning('独立聊天窗口不支持切换到其他会话')
            return matched
        if index is None and section is None and self.current_chat() == keyword:
            return True
        # 搜索框只在聊天页渲染：主窗停在朋友圈页、或窄窗口里还开着会话时，搜索框
        # 根本不在树里。这里先把界面带回聊天页（必要时点两次退出会话）。
        if not self.back_to_chat_tab():
            wxlog.warning("没能带回聊天页（窄窗口里会话可能还开着），"
                          "下面这步找不到搜索框就会失败")
        win = self._win
        box = self._search_box(win, expand=True)
        if box is None:
            return False

        keywords = self._resolve_search_keyword(keyword)
        results = []
        used_kw = keyword
        for kw in keywords:
            got = False
            for attempt in range(max(1, retries)):
                # 搜索框优先 SetValue：点击一旦没抢到焦点，Ctrl+V 就会把词打进
                # 当时聚焦的别的控件里（实测落进过聊天输入框）。
                if not self._set_text(box, kw):
                    self._selection_blocked = True
                    return False
                rhythm.nap(0.8)
                got = self._collect_results(kw)
                if got:
                    break
                rhythm.nap(0.4)
            if got:
                results = got
                used_kw = kw
                break

        if not results:
            self._selection_blocked = True
            return False

        if section:
            results = [r for r in results if r["section"] == section]
        if index is not None:
            results = [r for r in results if r["index"] == index]
        if len(results) != 1:
            self._selection_blocked = True
            return False

        chosen = results[0]
        if ((chosen['cell'].Name or '').split('\n', 1)[0].strip() != used_kw
                or (chosen['cell'].AutomationId or '') != chosen['aid']
                or chosen['cell'].IsOffscreen):
            self._selection_blocked = True
            return False
        if not self._click_ctrl(chosen["cell"]):
            self._selection_blocked = True
            return False
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            if self.current_chat() == used_kw:
                self._selected_name = used_kw
                return True
            time.sleep(0.1)
        self._selection_blocked = True
        return False

    def _mention_cells(self) -> List[object]:
        """返回当前 @ 成员弹层里的成员行控件；弹层不在返回 []。

        4.2.1.11 实测弹层 ``mmui::XPopover(MentionPopover)`` 挂在主窗子树里，
        成员行是 ``mmui::XTableView(chat_mention_list)`` 下的 XTableCell；
        同时兼容弹层作为绑定窗口所属独立顶层窗的版本。
        """
        root = self._find_main() or self._win
        if root is None:
            return []
        roots = [root]
        try:
            hwnd = int(root.NativeWindowHandle)
            pid = self._bound_pid or self._pid_from_hwnd(hwnd)
            if hwnd and pid:
                for popup in self._search_popup_hwnds(hwnd, pid):
                    if popup == hwnd:
                        continue
                    try:
                        ctl = auto.ControlFromHandle(popup)
                        if ctl is not None and int(ctl.NativeWindowHandle) == popup:
                            roots.append(ctl)
                    except Exception:
                        continue
        except Exception:
            pass

        for r in roots:
            try:
                table = _find_by(
                    r,
                    lambda c: _aid_hit(getattr(c, "AutomationId", ""),
                                       MENTION_TABLE_AIDS),
                    max_depth=30, deadline=time.monotonic() + 0.8)
            except Exception:
                table = None
            if table is None:
                continue
            cells = []

            def walk(c, depth=0):
                if depth > 6:
                    return
                try:
                    children = c.GetChildren()
                except Exception:
                    return
                for ch in children:
                    try:
                        if (ch.ClassName or "") == MENTION_CELL_CLASS:
                            cells.append(ch)
                            continue
                    except Exception:
                        continue
                    walk(ch, depth + 1)

            try:
                walk(table)
            except Exception:
                pass
            if cells:
                return cells
        return []

    def click_mention(self, member: str, timeout: float = 1.2) -> bool:
        """在 @ 成员弹层里点击指定成员的控件行。

        只在绑定窗口的 UIA 树里找弹层（不跨进程/不全局搜索）；按名字
        精确优先、其次前缀/包含。未找到或点击失败返回 False，由调用方
        决定是否再用 OCR 回落。点击落点取成员行偏右（名字区，避开左侧
        头像——实测点头像不会选中成员）。
        """
        want = (member or "").strip()
        if not want:
            return False
        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            cells = self._mention_cells()
            if cells or time.monotonic() >= deadline:
                break
            time.sleep(0.1)
        if not cells:
            return False
        named = []
        for cell in cells:
            try:
                name = (cell.Name or "").strip()
            except Exception:
                name = ""
            if name:
                named.append((name, cell))
        chosen = None
        for name, cell in named:
            if name == want:
                chosen = cell
                break
        if chosen is None:
            for name, cell in named:
                if name.startswith(want) or want in name:
                    chosen = cell
                    break
        if chosen is None:
            return False
        try:
            r = chosen.BoundingRectangle
            if not r or r.width() <= 0 or r.height() <= 0:
                return False
            x = int(r.left + r.width() * 0.35)
            y = int((r.top + r.bottom) // 2)
        except Exception:
            return False
        self._click_at(x, y)
        return True

    def send_text(self, text: str, who: Optional[str] = None,
                    strict_readback: Optional[bool] = None) -> bool:
        """在已打开会话的输入框发送文本。返回是否成功。

        回车之前先回读输入框内容比对（阈值 ``WxParam.SEND_CONTENT_RATIO``）：
        Ctrl+V 有可能整个落空（焦点没落到输入框上），这时按键照样打下去，
        发出去的会是空消息或上一轮残留的内容。判不达标就不回车。

        ``strict_readback=True``（或 ``WxParam.SEND_STRICT_READBACK``）走严格
        回读：短暂轮询等输入框 Value 就绪，要求可读且归一化后完全一致（允许
        空白/换行与行内表情渲染差异）；读不到、缺失或只粘了一部分都不回车，
        也不清空归属不明的草稿。默认模式沿用相似度阈值，并额外拒绝读回长度
        短于待发文本的截断粘贴；读不回值时保持旧行为放行。
        """
        self._send_attempted = False
        self._send_error = ''
        if not WxParam.BACKGROUND_SEND and not self.ensure_window():
            return False
        from ._uia_send import send
        sent = send(self, who, text=text, background=WxParam.BACKGROUND_SEND)
        if sent is not None:
            return sent
        if who and self.current_chat() != who:
            if not self.open_chat(who) or self.current_chat() != (self._selected_name or who):
                return False
        e = self._chat_input()
        if e is None:
            return False
        strict = self._strict_readback_enabled(strict_readback)
        self._paste_into(e, text, clear=True)
        rhythm.gate('send')
        rhythm.nap(0.2)
        if strict:
            timeout = max(0.0, float(
                getattr(WxParam, "SEND_READBACK_TIMEOUT", 1.0) or 0.0))
            deadline = time.monotonic() + timeout
            while True:
                ok, got, score = self._paste_landed(e, text, strict=True)
                check = self._paste_check_from(text, ok, got, score, strict=True)
                if check.ok or time.monotonic() >= deadline:
                    break
                time.sleep(0.1)
        else:
            ok, got, score = self._paste_landed(e, text)
            check = self._paste_check_from(text, ok, got, score, strict=False)
        if not check.ok:
            # 只记录结构化原因、长度和相似度；输入框里可能是用户隐私草稿，
            # 不能把读回的正文写进告警（关掉文件日志后控制台仍会输出告警）。
            wxlog.warning(
                "输入框回读校验未通过（原因=%s，严格=%s，期望长度=%d，读回长度=%d，"
                "相似度=%.2f，阈值=%.2f），不回车",
                check.reason, strict, check.want_len, check.got_len,
                check.score, float(getattr(WxParam, "SEND_CONTENT_RATIO", 0.6) or 0))
            if not strict:
                # 旧路径保持原有收尾：清掉没落对的输入，便于上层重试。
                # 严格模式不清空：内容可能属于用户草稿或只粘了一半，归属无法确认。
                try:
                    e.SendKeys("{Ctrl}a{Delete}", waitTime=0.05)
                except Exception:
                    pass
            return False
        try:
            # SendKeys 抛异常也可能已经投递回车，调用方不能据 False 重新发送。
            self._send_attempted = True
            e.SendKeys("{Enter}", waitTime=0.05)
        except Exception:
            return False
        return True

    def send_text_to(self, text: str, who: str) -> bool:
        """打开会话并发送文本（组合动作）。"""
        return bool(who and who.strip() and self.send_text(text, who))

    def voice_call(self, who: Optional[str] = None, video: bool = False) -> bool:
        """通话入口支持点分路径；弹出的语音/视频菜单必须属于原窗口。"""
        if WxParam.BACKGROUND_SEND or not self.ensure_window():
            return False
        if who and self.current_chat() != who and not self.open_chat(who):
            return False
        win, chat = self._win, self.current_chat()
        if not win or not chat or win.ClassName in HISTORY_WINDOW_CLASSES:
            return False
        hwnd, pid = int(win.NativeWindowHandle), win.ProcessId
        name = '视频通话' if video else '语音通话'

        def bound():
            return (self._pid_from_hwnd(hwnd) == pid and self._bound_pid in (None, pid)
                    and self._win.NativeWindowHandle == hwnd and self.current_chat() == chat)

        try:
            if self._uia_find_menu_item(name) is not None:
                return False
            rhythm.gate('call')
            for _ in range(4):
                stats = {}
                buttons = [c for c, _ in _walk_controls(
                    win, deadline=time.monotonic()+1, stats=stats,
                    prune=lambda c: c.ControlTypeName == 'ListControl')
                    if c.ControlTypeName == 'ButtonControl' and _leaf_id(c) == 'voip_button'
                    and c.ProcessId == pid and not c.IsOffscreen and c.IsEnabled]
                if stats['truncated'] or len(buttons) > 1:
                    return False
                if buttons:
                    break
                time.sleep(.25)
            if not buttons or not bound() or win32gui.GetForegroundWindow() != hwnd:
                return False
            if not self._click_ctrl(buttons[0]):
                return False
            for _ in range(4):
                rhythm.nap(.4)
                item = self._uia_find_menu_item(name)
                if item is not None:
                    fg = win32gui.GetForegroundWindow()
                    if fg != hwnd and (self._pid_from_hwnd(fg) != pid
                                       or win32gui.GetWindow(fg, win32con.GW_OWNER) != hwnd):
                        return False
                    return item.ProcessId == pid and bound() and self._uia_click_menu_item(item)
        except Exception:
            return False
        return False

    def _find_friend_avatar(self, dpi: int) -> Optional[Tuple[int, int]]:
        """返回对方消息的可见头像位置；按消息行内内容的左右分布区分收发。"""
        lst = self._message_list()
        if lst is None:
            return None
        try:
            from PIL import ImageGrab as IG
            import numpy as np
        except Exception:
            return None
        # 可视区（消息列表内部矩形），过滤掉滚出可视区的行
        lr = lst.BoundingRectangle
        # 优先文字行，其次其他内容行（动画表情/图片/引用等）
        rows = list(lst.GetChildren())
        for ch in sorted(rows, key=lambda c: c.ClassName != "mmui::ChatTextItemView"):
            try:
                cn = ch.ClassName or ""
                if not cn.startswith("mmui::Chat"):
                    continue
                if cn in ("mmui::ChatItemView", "mmui::ChatSystemInfoItemView"):
                    continue
                r = ch.BoundingRectangle
                # 头像靠近行顶，长消息的行高不会改变其位置。旧的横向
                # 偏移 62–80px 在微信 4.2.0 上会点进正文。
                ax, ay = r.left + round(38 * dpi / 96), r.top + round(24 * dpi / 96)
                left, top = max(r.left, lr.left), max(r.top, lr.top)
                right, bottom = min(r.right, lr.right), min(r.bottom, lr.bottom)
                if not (left <= ax < right and top <= ay < bottom):
                    continue
                img = IG.grab(bbox=(left, top, right, bottom), all_screens=True)
                arr = np.array(img.convert("RGB"))
                bg = (arr.max(axis=2) > 235) & ((arr.max(axis=2) - arr.min(axis=2)) < 22)
                colc = (~bg).sum(axis=0)
                total = int(colc.sum())
                if total < 20:
                    continue
                weighted = sum(x * colc[x] for x in range(len(colc))) / total
                if left + weighted < (r.left + r.right) / 2:
                    return (ax, ay)
            except Exception:
                continue
        return None

    def poke(self, who: Optional[str] = None) -> bool:
        """右键对方头像，只点击本窗口实际弹出的「拍一拍」菜单项。"""
        if WxParam.BACKGROUND_SEND or not self.ensure_window():
            return False
        if who and self.current_chat() != who and not self.open_chat(who):
            return False
        if not self.current_chat() or self._win is None:
            return False
        hwnd = self._win.NativeWindowHandle
        try:
            dpi = ctypes.windll.user32.GetDpiForWindow(wintypes.HWND(hwnd)) or 96
        except Exception:
            dpi = 96
        pos = self._find_friend_avatar(dpi)
        if pos is None or self._poke_menu_item() is not None:
            return False
        rhythm.gate('poke')
        try:
            if (not win32gui.IsWindowEnabled(hwnd) or win32gui.GetForegroundWindow() != hwnd
                    or win32gui.GetAncestor(win32gui.WindowFromPoint(pos), win32con.GA_ROOT) != hwnd):
                return False
        except Exception:
            return False
        self._click_at(*pos, right=True)
        rhythm.nap(0.5)
        item = self._poke_menu_item()
        return bool(item is not None and self._uia_click_menu_item(item))

    def _poke_menu_item(self):
        return self._uia_find_menu_item('拍一拍')

    @staticmethod
    def _row_content_point(r) -> Tuple[int, int]:
        """消息行内「气泡内容重心」点：self 靠右、friend 靠左。

        4.2.0 的消息行（ChatTextItemView 等）铺满整窗宽而气泡只占一侧，
        行中心 x 落在空白处，右键弹不出菜单——右键必须落在气泡像素上。
        用背景色列投影找内容重心 x；失败退回行中心。
        """
        try:
            from PIL import ImageGrab as IG
            img = IG.grab(bbox=(r.left, r.top, r.right, r.bottom))
            import numpy as np
            arr = np.array(img.convert("RGB"))
            bg = (arr.max(axis=2) > 235) & ((arr.max(axis=2) - arr.min(axis=2)) < 22)
            colc = (~bg).sum(axis=0)
            total = int(colc.sum())
            if total >= 20:
                cx = sum(x * colc[x] for x in range(len(colc))) / total
                cx = int(r.left + cx)
            else:
                cx = (r.left + r.right) // 2
        except Exception:
            cx = (r.left + r.right) // 2
        cy = int(rhythm.spread(r.top + r.height() * 0.35,
                               r.top + r.height() * 0.65))
        return cx, cy

    def _message_row(self, target=''):
        """目标原文只能命中一个可见消息行，省略时取可视区最底部非系统消息。"""
        needle = target.replace(' ', '')
        if target and not needle.strip():
            return None
        stats, rows = {}, []
        for c, depth in _walk_controls(self._message_list(), 1, stats=stats,
                                       deadline=time.monotonic()+1.5):
            if not depth:
                continue
            try:
                cls = c.ClassName
                if (not cls.startswith('mmui::Chat') or c.IsOffscreen or cls in
                        ('mmui::ChatItemView', 'mmui::ChatSystemInfoItemView')):
                    continue
                r = c.BoundingRectangle
                if r.bottom <= r.top or r.right <= r.left:
                    continue
                if not needle or needle in (c.Name or '').replace(' ', ''):
                    rows.append((r.bottom, c))
            except Exception:
                return None
        if stats['truncated'] or not rows or (needle and len(rows) != 1):
            return None
        return max(rows, key=lambda pair: pair[0])[1]

    def _latest_message_point(self) -> Optional[Tuple[int, int]]:
        """行中心可能在气泡之外，沿用消息内容重心定位。"""
        row = self._message_row()
        return self._row_content_point(row.BoundingRectangle) if row is not None else None

    def _right_click_latest_row(self, who: Optional[str] = None) -> Optional[Tuple[int, int]]:
        """打开会话并右键最新一条消息行，返回气泡内右键坐标 (x, y)；失败返回 None。"""
        if WxParam.BACKGROUND_SEND or not self.ensure_window():
            return None
        if who and not self.current_chat() == who:
            if not self.open_chat(who):
                return None
        pos = self._latest_message_point()
        if pos is None:
            return None
        cx, cy = pos
        self._set_cursor(cx, cy)
        rhythm.nap(0.2)
        hwnd = self._win.NativeWindowHandle
        if (win32gui.GetForegroundWindow() != hwnd
                or win32gui.GetAncestor(win32gui.WindowFromPoint(pos), win32con.GA_ROOT) != hwnd):
            return None
        self._right_click()
        rhythm.nap(1.0)
        return (cx, cy)

    def _owned_menus(self):
        """Qt 5.15 可把菜单暴露为单独的顶层窗，必须同时核对所有者和进程。"""
        hwnd = int(self._win.NativeWindowHandle)
        pid = self._pid_from_hwnd(hwnd)
        if not pid or getattr(self, '_bound_pid', None) not in (None, pid):
            return []
        menus = []
        for popup in self._search_popup_hwnds(hwnd, pid):
            try:
                if self._pid_from_hwnd(popup) != pid:
                    continue
                menu = self._anchor(popup)
                if (menu is not None and menu.ClassName == 'mmui::XMenu'
                        and menu.ProcessId == pid and int(menu.NativeWindowHandle) == popup):
                    menus.append(menu)
            except Exception:
                continue
        return menus

    @staticmethod
    def _menu_item(root, label, max_depth=32):
        stats, matches = {}, []
        for c, _ in _walk_controls(root, max_depth, deadline=time.monotonic()+1,
                                   stats=stats):
            try:
                if (c.ClassName == 'mmui::XMenuView'
                        or (c.ControlTypeName == 'MenuItemControl' and _leaf_id(c) == 'XMenuItem')):
                    if ((c.Name or '').strip().rstrip('…').removesuffix('...') == label
                            and not c.IsOffscreen and getattr(c, 'IsEnabled', True)):
                        matches.append(c)
            except Exception:
                return None
        return matches[0] if len(matches) == 1 and not stats['truncated'] else None

    def _uia_find_menu_item(self, name_sub: str, max_depth: int = 32):
        """只接受所属菜单中唯一可见的精确项，不按正文或菜单子串点击。"""
        if self._win is None:
            return None
        menus = self._owned_menus()
        if len(menus) > 1:
            return None
        return self._menu_item(menus[0] if menus else self._win, name_sub, max_depth)

    def _uia_click_menu_item(self, ctrl) -> bool:
        """通过 UIA Invoke/LegacyIAccessible 或鼠标点击菜单项控件。"""
        for method in ("Invoke", "Select", "Expand"):
            try:
                getattr(ctrl, method)()
                time.sleep(0.3)
                return True
            except Exception:
                continue
        try:
            r = ctrl.BoundingRectangle
            cx, cy = rhythm.point((r.left, r.top, r.right, r.bottom))
            self._set_cursor(cx, cy)
            rhythm.nap(0.2)
            self._left_click()
            rhythm.nap(0.3)
            return True
        except Exception:
            return False

    def recall_last_message(self, who: Optional[str] = None) -> bool:
        """只选择本次右键生成的唯一撤回项，不在整个桌面查找同名文字。"""
        if WxParam.BACKGROUND_SEND or not self.ensure_window():
            return False
        if who and self.current_chat() != who and not self.open_chat(who):
            return False
        chat = self.current_chat()
        if not chat or self._win is None or self._uia_find_menu_item('撤回') is not None:
            return False
        hwnd, pid = self._win.NativeWindowHandle, self._win.ProcessId
        if self._bound_pid not in (None, pid) or self._pid_from_hwnd(hwnd) != pid:
            return False
        rhythm.gate('recall')
        if self._right_click_latest_row(chat) is None:
            return False
        item = self._uia_find_menu_item('撤回')
        if (item is None or item.ProcessId != pid or self._win.NativeWindowHandle != hwnd
                or self.current_chat() != chat or self._pid_from_hwnd(hwnd) != pid):
            return False
        fg = win32gui.GetForegroundWindow()
        if fg != hwnd and (not fg or self._pid_from_hwnd(fg) != pid
                           or win32gui.GetWindow(fg, win32con.GW_OWNER) != hwnd):
            return False
        return self._uia_click_menu_item(item)

    # ------------------------------------------------------------------ 剪贴板粘贴
    def _set_text(self, ctrl, text: str) -> bool:
        """用 UIA ValuePattern 直接写文本：不动鼠标、不发按键，返回是否写成。

        只给搜索框这类填完就等待结果的控件用。聊天面板要独立校验会话和草稿。
        """
        try:
            vp = ctrl.GetValuePattern()
            if vp is None or vp.IsReadOnly:
                return False
            vp.SetValue(text or "")
        except Exception:
            return False
        time.sleep(0.1)
        return True

    def _paste_into(self, ctrl, text: str, clear: bool = True) -> None:
        """点击控件拿焦点，再走剪贴板 Ctrl+V（发送类输入框用这条）。"""
        self._click_ctrl(ctrl)
        rhythm.nap(0.1)
        if clear:
            try:
                ctrl.SendKeys("{Ctrl}a{Delete}", waitTime=0.05)
            except Exception:
                pass
        self._clip_set(text)
        try:
            ctrl.SendKeys("{Ctrl}v", waitTime=0.05)
        except Exception as e:
            # 落不进去时由 send_text 的回读校验拦下回车，这里不静默当作成功。
            wxlog.debug("Ctrl+V 投递异常：%s", e)

    @staticmethod
    def _read_edit_value(ctrl) -> Optional[str]:
        """读输入框当前内容；控件不暴露值时返回 None（表示"读不到"，不是"空"）。

        本依赖版本的 ``Control`` 没有 ``GetValue()``，只能走 pattern：
        ``ValuePattern`` 优先，``LegacyIAccessiblePattern`` 兜底。
        """
        try:
            vp = ctrl.GetValuePattern()
            if vp is not None:
                return vp.Value
        except Exception:
            pass
        try:
            ap = ctrl.GetLegacyIAccessiblePattern()
            if ap is not None:
                return ap.Value
        except Exception:
            pass
        return None

    @staticmethod
    def _compare_norm(text: str) -> str:
        """比对用归一化：折叠空白，并把表情码折算成输入框里的占位符。

        实测（微信 4.1.15.13 / ``mmui::ChatInputField``）：传入的 ``[微笑]`` 在
        输入框里是 1 个 U+FFFC 对象替换符，整串表情码不在了。两侧都折算才能对上，
        否则「好的[微笑]」只有 0.444，会被阈值误拦。大小写、全半角、标点的
        差异不作废——那些是真差异。
        """
        return _STICKER_CODE.sub("￼", "".join((text or "").split()))

    @staticmethod
    def _strict_readback_enabled(strict: Optional[bool]) -> bool:
        if strict is None:
            return bool(getattr(WxParam, "SEND_STRICT_READBACK", False))
        return bool(strict)

    @classmethod
    def _paste_check(cls, ctrl, text: str,
                     strict: Optional[bool] = None) -> PasteCheck:
        """回读并判定输入框是否真的落进了待发内容（结构化结果）。

        普通模式沿用 ``SEND_CONTENT_RATIO`` 相似度阈值；读不回值时放行 ——
        没有探测能力不等于内容错了，不能因控件改版把发送全锁死。
        严格模式要求控件可读且归一化后**完全一致**（空白/换行、
        ``[表情]``→U+FFFC 的差异已由 :meth:`_compare_norm` 归一化），
        读不到、空、少字或内容不同都判失败。
        """
        strict = cls._strict_readback_enabled(strict)
        need = float(getattr(WxParam, "SEND_CONTENT_RATIO", 0.6) or 0)
        want = cls._compare_norm(text)
        want_len = len(want)
        if not strict and need <= 0:
            return PasteCheck(True, "disabled", want_len, 0, 1.0, "")
        got = cls._read_edit_value(ctrl)
        if got is None:
            if strict:
                return PasteCheck(False, "unreadable", want_len, -1, 0.0, None)
            wxlog.debug("输入框不暴露内容，跳过发送前回读校验")
            return PasteCheck(True, "unreadable_skipped", want_len, -1, 1.0, None)
        have = cls._compare_norm(got)
        got_len = len(have)
        if not want:
            if not strict:
                return PasteCheck(True, "empty_want", want_len, got_len, 1.0, got)
            # 严格模式不允许「待发为空但输入框有任意草稿」也放行。
            if not have:
                return PasteCheck(True, "ok", want_len, got_len, 1.0, got)
            return PasteCheck(False, "mismatch", want_len, got_len, 0.0, got)
        score = difflib.SequenceMatcher(None, want, have, autojunk=False).ratio()
        if strict:
            if have == want:
                return PasteCheck(True, "ok", want_len, got_len, score, got)
            if not have:
                reason = "empty"
            elif got_len < want_len:
                reason = "incomplete"
            else:
                reason = "mismatch"
            return PasteCheck(False, reason, want_len, got_len, score, got)
        # 相似度过关还不够：输入内容明显短于待发文本就是粘丢了一截
        # （如 10 位数字只剩前 5 位，ratio 0.667 >= 0.6），同样不能回车。
        ok = score >= need and got_len >= want_len
        if ok:
            reason = "ok"
        elif not have:
            reason = "empty"
        elif got_len < want_len:
            reason = "incomplete"
        else:
            reason = "mismatch"
        return PasteCheck(ok, reason, want_len, got_len, score, got)

    @classmethod
    def _paste_check_from(cls, text: str, ok: bool, got: Optional[str], score: float,
                          strict: bool = False) -> PasteCheck:
        """把 ``_paste_landed`` 的返回值整理成结构化诊断。

        单独保留这个入口，是为了让外部/测试替换 ``_paste_landed`` 时
        ``send_text`` 仍走替换后的结果，同时告警还能带上原因与长度。
        """
        want = cls._compare_norm(text)
        want_len = len(want)
        if got is None:
            return PasteCheck(bool(ok), "ok" if ok else "unreadable",
                              want_len, -1, float(score), None)
        have = cls._compare_norm(got)
        got_len = len(have)
        if ok:
            reason = "ok"
        elif not have:
            reason = "empty"
        elif got_len < want_len:
            reason = "incomplete"
        else:
            reason = "mismatch"
        return PasteCheck(bool(ok), reason, want_len, got_len, float(score), got)

    @classmethod
    def _paste_landed(cls, ctrl, text: str,
                      strict: Optional[bool] = None) -> Tuple[bool, Optional[str], float]:
        """回读输入框并与待发内容比对。返回 (是否达标, 读回值, 相似度)。

        严格模式见 :meth:`_paste_check`；读不回值时返回 None。普通模式
        读不回值时判达标并返回空串（保持旧调用方兼容）。
        """
        check = cls._paste_check(ctrl, text, strict=strict)
        if check.got is not None:
            got = check.got
        elif cls._strict_readback_enabled(strict):
            got = None
        else:
            got = ""
        return check.ok, got, check.score

    # ------------------------------------------------------------------ 消息列表定位
    def _message_list(self, win=None):
        """记录窗和会话页分开匹配，列表类名变化时以末段 ID 为准。"""
        win = win or self._win
        if win is None:
            return None
        wanted = ('chat_log_message_list' if win.ClassName in HISTORY_WINDOW_CLASSES
                  else 'chat_message_list')
        fallback = []
        for c, _ in _walk_controls(win, deadline=time.monotonic()+2):
            if c.ClassName == 'mmui::RecyclerListView' or c.ControlTypeName == 'ListControl':
                if _leaf_id(c) == wanted:
                    return c
                if c.ClassName == 'mmui::RecyclerListView' and not c.AutomationId:
                    fallback.append(c)
        return fallback[0] if len(fallback) == 1 else None

    def scroll_message_list_to_bottom(self, max_rounds: int = 20) -> bool:
        """把消息列表滚回最底部（最新消息），返回列表是否发生过回滚。

        find_in_message_list 会把列表停在中途，调用方（表情截图等）截完图
        必须把视口还回去，否则机器人后面发的消息用户根本看不见。判停依据
        是「最后一行控件的底边不再下沉」：到底后微信会回弹/停在原地，底边
        连续两轮不变即认为到底。
        """
        lst = self._message_list()
        if lst is None:
            return False
        try:
            r = lst.BoundingRectangle
            cx = (r.left + r.right) // 2
            cy = (r.top + r.bottom) // 2
        except Exception:
            return False
        self._set_cursor(cx, cy)
        moved = False
        last_bottom = None
        stable = 0
        for _ in range(max_rounds):
            bottom = None
            try:
                kids = lst.GetChildren()
                if kids:
                    bottom = kids[-1].BoundingRectangle.bottom
            except Exception:
                bottom = None
            if bottom is not None and last_bottom is not None:
                if bottom > last_bottom + 1:
                    moved = True
                    stable = 0
                else:
                    stable += 1
                    if stable >= 2:
                        break
            if bottom is not None:
                last_bottom = bottom
            self._mouse_wheel(-360)
            rhythm.nap(0.25)
        return moved

    def find_in_message_list(self, predicate, match_last: bool = False,
                             max_scrolls: int = 40) -> Optional[Tuple]:
        """在消息列表中按谓词查找消息控件，返回 (className, name, rect)。

        RecyclerListView 是虚拟化列表，只实例化可视区约 12 条；历史消息需
        滚动。ScrollPattern 不可用（返回空），改用鼠标滚轮驱动列表滚动。
        match_last=True 时滚到底后从底部向上找，用于取最新表情/消息。
        """
        lst = self._message_list()
        if lst is None:
            return None

        def scroll(direction: str, times: int = 1) -> None:
            # direction: 'up'=滚向最新(底部), 'down'=滚向历史(更早)
            # 实测（微信4.1.12.26）：open_chat 后消息列表定位在底部(最新)，
            # 滚轮 +120 滚向历史(更早)，-120 滚向最新。
            try:
                r = lst.BoundingRectangle
                cx = (r.left + r.right) // 2
                cy = (r.top + r.bottom) // 2
                self._set_cursor(cx, cy)
                delta = -120 if direction == 'up' else 120
                for _ in range(times):
                    self._mouse_wheel(delta)
                    time.sleep(0.2)
            except Exception:
                pass

        def visible():
            out = []
            for ch in lst.GetChildren():
                try:
                    cn = ch.ClassName or ""
                    nm = ch.Name or ""
                    if cn == "mmui::ChatItemView":  # 时间分隔行跳过
                        continue
                    if predicate(cn, nm):
                        out.append((cn, nm, ch))
                except Exception:
                    continue
            return out

        # 列表定位在底部(最新)。match_last 直接取当前可视区最匹配的一条
        # （最新消息已实例化），没有才向上(滚向历史)翻找。
        if match_last:
            got = visible()
            if got:
                ch = got[-1][2]
                try:
                    r = ch.BoundingRectangle
                    return (got[-1][0], got[-1][1], r)
                except Exception:
                    pass
            for _ in range(max_scrolls):
                got = visible()
                if got:
                    ch = got[-1][2]
                    try:
                        r = ch.BoundingRectangle
                        return (got[-1][0], got[-1][1], r)
                    except Exception:
                        pass
                scroll('down', 2)  # 滚向历史找更早匹配
            return None

        # 非 match_last：从底部(最新)向历史逐屏扫描
        seen = set()
        for _ in range(max_scrolls):
            for cn, nm, ch in visible():
                try:
                    r = ch.BoundingRectangle
                    key = (r.left, r.top, r.right, r.bottom)
                except Exception:
                    continue
                if key in seen:
                    continue
                seen.add(key)
                if predicate(cn, nm):
                    return (cn, nm, r)
            scroll('down', 2)
        return None

    # ------------------------------------------------------------------ 调试
    def dump(self, max_depth: int = 32, max_nodes: int = 1500, *,
             timeout: float = 5.0, redact: bool = False):
        """打印当前窗口子树。根深度为 0，redact=True 时省略名称和 ID。"""
        win = self._find_main()
        if win is None:
            print("UIA 树不可用")
            return
        for c, depth in _walk_controls(win, max_depth, max_nodes=max_nodes+1,
                                       deadline=time.monotonic()+timeout):
            if depth:
                try:
                    extra = '' if redact else f" name={(c.Name or '')[:30]!r} aid={c.AutomationId!r}"
                    print("  " * (depth-1) + f"{c.ControlTypeName} class={c.ClassName!r}{extra}")
                except Exception:
                    continue
