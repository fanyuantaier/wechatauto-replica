# -*- coding: utf-8 -*-
"""wechatauto.guia —— 微信 4.x 自绘界面「坐标 + OCR」自动化发送模块

背景
----
微信 4.1.12+ 的聊天区域改用自绘渲染（``MMUIRenderSubWindow*``，不同版本
后缀不同，如 ``MMUIRenderSubWindowHW`` / ``MMUIRenderSubWindow``），
对 UIAutomation / MSAA 不再暴露任何无障碍节点，因此原 wechatauto 的 UIA
方案在 4.1.x 上失效。本项目已通过「本地数据库解密」（``wechatauto/db.py``）
解决读消息；本模块针对**发送消息**补充一条「坐标 + OCR」路线：

    * 通过 Win32 定位微信主窗口与其内的 QtQuick 渲染子窗口（多特征兜底：
      标题 / 类名前缀 / 进程名 weixin.exe / 可见 / 大尺寸联合评分，类名从
      「硬条件」降级为「软条件」，Qt 升级改名也不失效；找不到渲染子窗口
      时直接回退用主窗口矩形计算坐标）；
    * 布局动态校准：首次运行时实测侧栏边界 / 搜索框 / 发送按钮锚点，保存到
      ``~/.wechatauto/layout-<机器>.json``，之后自动加载，DPI/布局漂移时
      输入框探测连续失败会自动重校准；
    * 用 Windows OCR（WinRT ``Windows.Media.Ocr``）识别会话列表 /
      输入框 / 发送按钮在屏幕上的位置；
    * 用真实鼠标事件 + 剪贴板粘贴（Ctrl+V）输入文字（避免中文输入法拦截）；
    * 点击「发送」按钮完成发送。

坐标系说明
----------
微信最大化时渲染子窗口与屏幕重合（本机 3072x1920）。本模块一律以
**渲染子窗口坐标系**（相对坐标）描述布局，运行时通过渲染窗口的屏幕
矩形换算成屏幕绝对坐标，从而兼容窗口缩放/未最大化的情况。

使用前提：
    1. 微信 4.x 已登录并**解锁桌面**（锁屏状态下无法 GUI 操作）；
    2. ``pip install -e .`` 安装依赖（含 ``winsdk``）。

示例：
    from wechatauto.guia import WeChatGUI
    wx = WeChatGUI()
    wx.bring_to_front()
    wx.open_chat('文件传输助手')
    wx.send_msg('你好，这是自动化测试')
"""

from __future__ import annotations

import asyncio
import ctypes
import json
import os
import platform
import re
import tempfile
import threading
import time
from ctypes import wintypes
from pathlib import Path
from typing import Dict, List, Optional, Tuple, Union

from PIL import Image

from wechatauto import rhythm
from wechatauto.logger import wxlog
from wechatauto.param import WxResponse, WxParam

# ---------------------------------------------------------------------------
# DPI：模块加载时立即设为 PER_MONITOR_AWARE_V2，保证后续所有
# GetWindowRect / GetSystemMetrics / ImageGrab 截图 / SetCursorPos 点击
# 都处于同一坐标系（物理像素）。
# ---------------------------------------------------------------------------
try:
    ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
except Exception:
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        pass

# ---------------------------------------------------------------------------
# Win32 原生常量与结构
# ---------------------------------------------------------------------------

# keyboard / mouse 输入标志
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_WHEEL = 0x0800
MOUSEEVENTF_ABSOLUTE = 0x8000

# 虚拟键
VK_CONTROL = 0x11
VK_SHIFT = 0x10
VK_RETURN = 0x0D
_OCR_OFF_LOGGED = False          # 停用 OCR 的提示只播一次
_OCR_BACKEND_LOGGED = False      # winsdk/winrt 双缺的提示只播一次
VK_SPACE = 0x20
VK_ESCAPE = 0x1B
VK_DELETE = 0x2E
VK_A = 0x41
VK_C = 0x43
VK_V = 0x56


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", wintypes.DWORD),
        ("wParamL", wintypes.WORD),
        ("wParamH", wintypes.WORD),
    ]


class _INPUT_UNION(ctypes.Union):
    # SendInput 校验完整 INPUT 大小；仅保留键盘成员会使 64 位结构从 40B 缩成 32B。
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]


class INPUT(ctypes.Structure):
    _fields_ = [("type", wintypes.DWORD), ("u", _INPUT_UNION)]


class _MOUSE_UNION(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT)]


class MOUSE_INPUT(ctypes.Structure):
    _fields_ = [("type", wintypes.DWORD), ("u", _MOUSE_UNION)]


# 微信 4.x 窗口类名（不同版本/机型存在差异，统一用前缀匹配兼容所有变体）
# 主窗口：Qt51514QWindowIcon；渲染子窗口：MMUIRenderSubWindow /
# MMUIRenderSubWindowHW / 未来其他后缀。按前缀识别可覆盖全部已知/未知变体。
WX_MAIN_WIN_CLASS_PREFIX = "Qt51514QWindowIcon"
WX_MAIN_WIN_TITLE = "微信"
WX_RENDER_WIN_CLASS_PREFIX = "MMUIRenderSubWindow"

# 布局比例常量（相对渲染窗口尺寸，跨分辨率自适应）
# 侧栏宽度约占窗口 22%（微信 4.x 侧栏为固定逻辑宽度，最大化时≈0.22）；
# 其余布局元素按其与侧栏宽/窗口高的实测比例换算，保证不同 DPI/分辨率
# 与窗口尺寸下无需改动即可工作。
SIDEBAR_LEFT = 0
SIDEBAR_RATIO = 0.22                     # 侧栏宽度 / 窗口宽度
SIDEBAR_TOP = 0.05                       # 会话列表顶部起始（相对窗口高）
SEARCH_BOX_RATIO = (0.18, 0.041, 0.86, 0.079)  # (x0,y0,x1,y1)，x 相对侧栏宽、y 相对窗口高
SEND_BUTTON_RATIO = (0.78, 0.92, 0.995, 0.99)  # 「发送」按钮检索区（相对窗口）

# 「代码本身坏了」和「这次没测出来」不是一回事：前者必须上屏，后者可以静默回落。
# 少了这层区分时，一个缺 import 的 NameError 会被宽 except 伪装成 OCR 未命中。
CODE_DEFECT_ERRORS = (NameError, UnboundLocalError, AttributeError,
                      TypeError, ImportError)


def _log_swallowed(where: str, e: BaseException) -> None:
    """宽 ``except Exception`` 吞掉异常时按性质分级记录。

    控制台默认 INFO，所以 debug 等于只进日志文件：「DB 这次查不到」这类可恢复
    失败不该刷屏，代码缺陷则必须上屏——否则又能藏成一个版本。
    """
    if isinstance(e, CODE_DEFECT_ERRORS):
        wxlog.error(f'{where}：代码缺陷，不是这次没测出来 —— '
                    f'{type(e).__name__}: {e}')
    else:
        wxlog.debug(f'{where}：{type(e).__name__}: {e}')

# 竖屏（手机式窄窗口）布局：微信新版支持把窗口缩到手机比例，界面切换为
# 单列布局——会话列表占满窗口宽度，打开会话后聊天区同样占满窗口宽度。
# 两档位（wide / portrait）各自独立校准，分别存于布局文件。
PORTRAIT_MIN_HW = 1.2            # 高/宽 ≥ 此值 → 视为竖屏（手机式）布局
PORTRAIT_SIDEBAR_RATIO = 1.0     # 竖屏下「侧栏」= 整窗宽（单列）
MIN_WINDOW_PORTRAIT = 600        # 竖屏主窗口的最小高度（像素）
# 会话列表中「名字列」的左边界（相对侧栏宽）：小于此值视为头像/角标/图标。
# 实测：宽屏（3072 宽、侧栏 610）名字列起点 ≈0.39（带角标的行 ≈0.28）；
# 手机式竖屏（848×1824，“侧栏”= 整窗宽）≈0.278。
# 取 0.25 留余量，两档都过；头像/角标（≤0.15）仍被滤掉。
NAME_COL_MIN_RATIO = 0.25

# 多特征兜底：类名只是「软条件」之一，还需 进程名/可见/大尺寸/标题 等特征
# 联合判断，避免 Qt 升级改名（Qt51514 → Qt6xxx）后主窗口定位失效。
PROCESS_NAME = 'weixin.exe'              # 微信进程名（小写）
MIN_WINDOW_SIZE = 800                    # 主窗口最小边长（像素），小于此视为非主窗
MAIN_TITLE_KEYWORDS = ('微信', 'Weixin', 'WeChat')
# 水位和回读使用相同的窗口，避免同一 sort_seq 的旧行落在水位范围外。
_RECEIPT_ROWS = 16

# 布局校准配置目录：~/.wechatauto/layout-<机器标识>.json
LAYOUT_CONFIG_DIR = os.path.join(os.path.expanduser('~'), '.wechatauto')


def _layout_profile(w: int, h: int) -> str:
    """按窗口长宽比判定布局档位：``'portrait'``（手机式竖屏）或 ``'wide'``。"""
    if w > 0 and h > 0 and h / w >= PORTRAIT_MIN_HW:
        return 'portrait'
    return 'wide'


def _machine_id() -> str:
    """机器标识：主机名 + 屏幕分辨率，用于区分不同机器/DPI 的布局配置。"""
    try:
        node = platform.node() or 'unknown'
    except Exception:
        node = 'unknown'
    cx = ctypes.windll.user32.GetSystemMetrics(0)  # SM_CXSCREEN
    cy = ctypes.windll.user32.GetSystemMetrics(1)  # SM_CYSCREEN
    safe = re.sub(r'[^\w\-]', '_', node)
    return f'{safe}_{cx}x{cy}'


def _layout_path() -> str:
    """返回本机布局校准文件路径（不存在则创建目录）。"""
    if not os.path.isdir(LAYOUT_CONFIG_DIR):
        try:
            os.makedirs(LAYOUT_CONFIG_DIR, exist_ok=True)
        except Exception:
            pass
    return os.path.join(LAYOUT_CONFIG_DIR, f'layout-{_machine_id()}.json')


def _restore_keep_maximize(user32, hwnd: int):
    """取消最小化并显示窗口，同时保留其最大化状态。

    ``ShowWindow(hwnd, SW_RESTORE)`` 会把最大化窗口恢复为普通大小
    （窗口被缩小）。这里先用 ``GetWindowPlacement`` 记录其最大化状态：
    原为最大化则用 ``SW_SHOWMAXIMIZED`` 恢复，否则才走 ``SW_RESTORE``。
    """
    if not hwnd or not user32.IsWindow(hwnd):
        return

    class _POINT(ctypes.Structure):
        _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG)]

    class _WINDOWPLACEMENT(ctypes.Structure):
        _fields_ = [
            ("length", wintypes.UINT),
            ("flags", wintypes.UINT),
            ("showCmd", wintypes.UINT),
            ("ptMinPosition", _POINT),
            ("ptMaxPosition", _POINT),
            ("rcNormalPosition", wintypes.RECT),
        ]

    wp = _WINDOWPLACEMENT()
    wp.length = ctypes.sizeof(_WINDOWPLACEMENT)
    if user32.GetWindowPlacement(hwnd, ctypes.byref(wp)):
        if wp.showCmd == 3:  # SW_SHOWMAXIMIZED
            user32.ShowWindow(hwnd, 3)  # 保持/恢复最大化
            return
    user32.ShowWindow(hwnd, 9)  # SW_RESTORE


def window_owner_pid(x: int, y: int) -> Optional[int]:
    """屏幕坐标 (x, y) 处最上层窗口所属的进程 id；探测失败返回 None。"""
    try:
        u = ctypes.windll.user32
        hwnd = u.WindowFromPoint(wintypes.POINT(int(x), int(y)))
        if not hwnd:
            return None
        pid = wintypes.DWORD()
        u.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        return int(pid.value) or None
    except Exception:
        return None


# ---------------------------------------------------------------------------
# 底层输入封装
# ---------------------------------------------------------------------------

class WinInput:
    """基于 Win32 的真实鼠标/键盘输入（DPI 感知）。

    所有停顿/光标移动都过 :mod:`wechatauto.rhythm`：真人不会两次点同一个像素、
    也不会每 0.15s 动一次。档位用 ``rhythm.set_profile('natural'|'calm'|'fast')``
    或环境变量 ``WECHATAUTO_RHYTHM`` 调。
    """

    def __init__(self):
        user32 = ctypes.windll.user32
        # 进程已设为 DPI-aware（PER_MONITOR_AWARE_V2），
        # GetSystemMetrics 返回物理像素，与 UIA BoundingRectangle 一致。
        self._user32 = user32
        self.screen_w = user32.GetSystemMetrics(0)
        self.screen_h = user32.GetSystemMetrics(1)
        wxlog.debug(f'WinInput 初始化，屏幕尺寸：{self.screen_w}x{self.screen_h}')

    # -- 鼠标 ----------------------------------------------------------
    def real_click(self, x: int, y: int, right: bool = False):
        """SetCursorPos + mouse_event 的「真实」点击。

        进程在模块加载时已设为 DPI-aware（PER_MONITOR_AWARE_V2），
        UIA BoundingRectangle 返回物理像素坐标，SetCursorPos 也使用
        物理像素，两者在同一坐标系，无需额外缩放。
        """
        u = self._user32
        rhythm.move_to(u, int(x), int(y))
        rhythm.nap(0.15)
        down = MOUSEEVENTF_RIGHTDOWN if right else MOUSEEVENTF_LEFTDOWN
        up = MOUSEEVENTF_RIGHTUP if right else MOUSEEVENTF_LEFTUP
        u.mouse_event(down, 0, 0, 0, 0)
        u.mouse_event(up, 0, 0, 0, 0)
        rhythm.nap(0.3)

    def send_input_click(self, x: int, y: int, right: bool = False):
        """SendInput 绝对坐标点击（按真实屏幕尺寸缩放）。

        先 SetCursorPos 移动可见光标（方便观察/确保悬停状态），
        再用 SendInput 注入点击。右键走 SendInput：微信 4.x 渲染
        子窗口对 mouse_event 模拟的右键不响应（原图打开预览那次
        同因改用 SendInput），SendInput 可直接命中弹出右键菜单。
        """
        u = self._user32
        rhythm.move_to(u, int(x), int(y))
        rhythm.nap(0.15)
        n = int(x * 65535 // self.screen_w)
        m = int(y * 65535 // self.screen_h)
        down = MOUSEEVENTF_ABSOLUTE | (MOUSEEVENTF_RIGHTDOWN if right else MOUSEEVENTF_LEFTDOWN)
        up = MOUSEEVENTF_ABSOLUTE | (MOUSEEVENTF_RIGHTUP if right else MOUSEEVENTF_LEFTUP)
        for flags in (down, up):
            inp = MOUSE_INPUT()
            inp.type = 0
            inp.u.mi.dx = n
            inp.u.mi.dy = m
            inp.u.mi.dwFlags = flags
            u.SendInput(1, ctypes.byref(inp), ctypes.sizeof(MOUSE_INPUT))
            rhythm.nap(0.06)
        rhythm.nap(0.3)

    def wheel(self, delta: int = -300):
        """滚轮滚动（delta 为正向上，负向下）。"""
        u = self._user32
        u.mouse_event(MOUSEEVENTF_WHEEL, 0, 0, delta, 0)
        rhythm.nap(0.4)

    # -- 键盘 ----------------------------------------------------------
    def key(self, vk: int, ctrl: bool = False, shift: bool = False):
        """发送一次虚拟键（可带 Ctrl/Shift）。"""
        mods = [(VK_CONTROL, ctrl), (VK_SHIFT, shift)]
        for vk_mod, on in mods:
            if on:
                self._raw_key(vk_mod, down=True)
        self._raw_key(vk, down=True)
        self._raw_key(vk, down=False)
        for vk_mod, on in reversed(mods):
            if on:
                self._raw_key(vk_mod, down=False)

    def _raw_key(self, vk: int, down: bool):
        """发送一次虚拟键事件。

        优先使用 ``keybd_event``（老式 API）：在部分远程/虚拟化会话中
        ``SendInput`` 键盘事件会被系统丢弃（返回 0），而 ``keybd_event``
        与 ``mouse_event`` 走同一套老式输入管线，与鼠标点击一致可用。
        """
        flags = KEYEVENTF_KEYUP if not down else 0
        ctypes.windll.user32.keybd_event(vk & 0xFFFF, 0, flags, 0)
        rhythm.key_hold()

    def type_unicode(self, text: str):
        """以 SendInput Unicode 方式键入文本（绕开键盘布局/大小写问题）。"""
        u = self._user32
        for ch in text:
            # wScan 是一个 WORD，直接写 ord 会截断 emoji 和扩展汉字。
            units = memoryview(ch.encode('utf-16-le')).cast('H')
            for unit in units:
                key = INPUT()
                key.type = 1
                key.u.ki.wScan = unit
                key.u.ki.dwFlags = KEYEVENTF_UNICODE
                u.SendInput(1, ctypes.byref(key), ctypes.sizeof(INPUT))
                if len(units) == 1:
                    rhythm.key_hold()
                key.u.ki.dwFlags |= KEYEVENTF_KEYUP
                u.SendInput(1, ctypes.byref(key), ctypes.sizeof(INPUT))
            rhythm.type_gap()

    def type_pinyin(self, pinyin: str):
        """以虚拟键逐字母输入拼音（供中文输入法组合，如 ``ceshi`` → 测试）。"""
        for ch in pinyin.lower():
            if 'a' <= ch <= 'z':
                self.key(ord(ch) - 32)
            elif ch == ' ':
                self.key(VK_SPACE)
            rhythm.type_gap()


# ---------------------------------------------------------------------------
# OCR 封装（WinRT）
# ---------------------------------------------------------------------------

class ScreenOCR:
    """Windows 自带 OCR（WinRT Windows.Media.Ocr）封装。

    用法：``ScreenOCR.recognize(pil_image)`` 返回
    ``[(text, x, y, w, h), ...]``，坐标为图像内相对坐标。

    全局开关 ``WxParam.ENABLE_OCR``：关掉后本方法**一律返回空列表**，
    所有依赖 OCR 的功能（guia 的侧栏/搜索/发送按钮兜底、朋友圈元素识别、
    uia_driver 内部的 OCR 兜底）自动退化为「找不到」。这是总闸，放在引擎入口
    是因为调用点分散在三个模块，逐处加开关迟早会漏。

    WinRT 桥双后端（issue #63）：``winsdk`` 停更在 1.0.0b10（wheel 只到
    cp310，Python 3.11+ 装不上），官方后继 pywinrt 的分包 ``winrt-*`` 与它
    API 同构、仅模块前缀不同（winsdk.* → winrt.*）。两个都装了优先 winsdk，
    只装其一就用那个，都没有则 OCR 明确停用。
    """

    @staticmethod
    def _winrt_modules():
        """返回 (OcrEngine, BitmapDecoder, StorageFile)；双包都不可用时 None。"""
        try:
            from winsdk.windows.media.ocr import OcrEngine
            from winsdk.windows.graphics.imaging import BitmapDecoder
            from winsdk.windows.storage import StorageFile
            return OcrEngine, BitmapDecoder, StorageFile
        except ImportError:
            pass
        try:
            from winrt.windows.media.ocr import OcrEngine
            from winrt.windows.graphics.imaging import BitmapDecoder
            from winrt.windows.storage import StorageFile
            return OcrEngine, BitmapDecoder, StorageFile
        except ImportError:
            return None

    @staticmethod
    def available() -> bool:
        return bool(getattr(WxParam, "ENABLE_OCR", True))

    @staticmethod
    def recognize(image: Image.Image) -> List[Tuple[str, int, int, int, int]]:
        if not ScreenOCR.available():
            global _OCR_OFF_LOGGED
            if not _OCR_OFF_LOGGED:
                _OCR_OFF_LOGGED = True
                wxlog.info('WxParam.ENABLE_OCR=False：OCR 全部停用，相关功能改走 UIA，'
                           '没有 UIA 等价物的操作会明确失败（不盲点坐标）')
            return []
        mods = ScreenOCR._winrt_modules()
        if mods is None:
            global _OCR_BACKEND_LOGGED
            if not _OCR_BACKEND_LOGGED:
                _OCR_BACKEND_LOGGED = True
                wxlog.info('winsdk/winrt 都不可用：OCR 停用（Python 3.11+ 请安装 '
                           'winrt-runtime 与 winrt-Windows.Media.Ocr 等分包）')
            return []
        OcrEngine, BitmapDecoder, StorageFile = mods

        async def _run() -> List[Tuple[str, int, int, int, int]]:
            # 每次唯一临时文件：固定名在并发 OCR（发送校验 × 朋友圈观察）时会互相覆盖
            fd, tmp = tempfile.mkstemp(suffix='.png', prefix='wechatauto_ocr_')
            os.close(fd)
            try:
                image.save(tmp)
                f = await StorageFile.get_file_from_path_async(tmp)
                s = await f.open_async(0)
                try:
                    dec = await BitmapDecoder.create_async(s)
                    bmp = await dec.get_software_bitmap_async()
                    eng = OcrEngine.try_create_from_user_profile_languages()
                    if eng is None:
                        return []
                    res = await eng.recognize_async(bmp)
                    out = []
                    for line in res.lines:
                        text = line.text.replace(' ', '')
                        if not text:
                            continue
                        r = line.words[0].bounding_rect
                        out.append((text, int(r.x), int(r.y), int(r.width), int(r.height)))
                    return out
                finally:
                    s.close()
            finally:
                try:
                    os.remove(tmp)
                except OSError:
                    pass

        try:
            return asyncio.run(asyncio.wait_for(_run(), timeout=8))
        except asyncio.TimeoutError:
            wxlog.debug('OCR 识别超时（8s）')
            return []
        except Exception as e:
            wxlog.debug(f'OCR 识别失败：{e}')
            return []


# ---------------------------------------------------------------------------
# 微信主流程
# ---------------------------------------------------------------------------

class WeChatGUI:
    """基于坐标 + OCR 的微信 4.x 自动化实例。

    Attributes:
        main_hwnd: 微信主窗口句柄
        render_hwnd: QtQuick 渲染子窗口句柄
        render_rect: 渲染窗口屏幕矩形 (left, top, right, bottom)
    """

    def __init__(self, title: str = WX_MAIN_WIN_TITLE, hwnd: int = None,
                 calibrate: bool = False):
        self._input = WinInput()
        self._sidebar_ratio = SIDEBAR_RATIO
        self._portrait_sidebar_ratio = PORTRAIT_SIDEBAR_RATIO
        self._send_button_ratio = SEND_BUTTON_RATIO
        self.layout_profile = 'wide'      # 由 _update_layout() 按窗口比例刷新
        self._main_title = title          # 失联重挂时按同一标题重找
        self._fixed_window = hwnd is not None
        self.main_hwnd = hwnd or self._find_main_window(title)
        if not self.main_hwnd:
            raise RuntimeError('未找到唯一的微信主窗口，请确认微信已登录；多账号请显式传入 hwnd')
        self.render_hwnd = self._find_render_window(self.main_hwnd)
        if not self.render_hwnd:
            # 找不到渲染子窗口（Qt 改版等）→ 直接用主窗口矩形计算坐标
            wxlog.warning('未找到微信渲染子窗口，回退用主窗口矩形定位坐标')
            self.render_hwnd = self.main_hwnd
        self._update_render_rect()
        self.pid = self._get_pid(self.main_hwnd)
        self._current_chat = None  # 最近打开的会话名，用于连续发送时复用
        self._last_input_box = None  # 最近一次成功发送的输入框位置，连续发送复用
        self._uia = None  # UIA 引擎（惰性创建，仅当可用时启用）
        self._uia_window_kind = None  # 已确认类型随窗口绑定保留，树退化时仍能拒绝误操作
        self._uia_tried = False
        self._uia_check_ts = 0.0  # 上次 UIA 自愈检查时间（节流用）
        # 布局校准：显式 calibrate=True 强制重校准；否则加载本机已校准配置，
        # 没有配置则自动校准一次（OCR 可用时），实现「跑一次永久兼容」。
        if not calibrate:
            calibrate = not self._load_layout()
        if calibrate and not WxParam.BACKGROUND_SEND:
            self.calibrate_layout()
        wxlog.info(
            f'WeChatGUI 初始化成功：hwnd={self.main_hwnd}, '
            f'render={self.render_hwnd}, rect={self.render_rect}')

    # ------------------------------------------------------------------
    # 窗口定位
    # ------------------------------------------------------------------
    def _process_name(self, pid: int) -> str:
        """返回 pid 对应进程的可执行文件名（小写），失败返回空串。"""
        if not pid:
            return ''
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        h = ctypes.windll.kernel32.OpenProcess(
            PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not h:
            return ''
        try:
            buf = ctypes.create_unicode_buffer(1024)
            size = wintypes.DWORD(1024)
            ok = ctypes.windll.kernel32.QueryFullProcessImageNameW(
                h, 0, buf, ctypes.byref(size))
            if ok:
                return os.path.basename(buf.value).lower()
        except Exception:
            return ''
        finally:
            ctypes.windll.kernel32.CloseHandle(h)
        return ''

    def _looks_like_main_window(self, hwnd: int, title: str = WX_MAIN_WIN_TITLE) -> bool:
        """同时验证进程和完整标题。类名前缀随 Qt 版本变化，不能据其独立确定主窗。"""
        from .uia_driver import _title_is_main
        u = self._input._user32
        if not u.IsWindow(hwnd) or not u.IsWindowVisible(hwnd):
            return False
        buf = ctypes.create_unicode_buffer(256)
        u.GetWindowTextW(hwnd, buf, len(buf))
        name = buf.value.strip()
        if not (_title_is_main(name) if title in MAIN_TITLE_KEYWORDS else name and name == title):
            return False
        if self._process_name(self._get_pid(hwnd)) != PROCESS_NAME:
            return False
        if u.IsIconic(hwnd):
            return True
        rect = wintypes.RECT()
        u.GetWindowRect(hwnd, ctypes.byref(rect))
        w, h = rect.right - rect.left, rect.bottom - rect.top
        return (w > 0 and h > 0 and
                (max(w, h) >= MIN_WINDOW_SIZE or (w < h and h >= MIN_WINDOW_PORTRAIT)))

    def _find_main_window(self, title: str) -> int:
        """多个账号均可见时要求显式传 HWND，不能按面积或枚举顺序代选。"""
        matches = []

        @ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)
        def collect(hwnd, _):
            try:
                if self._looks_like_main_window(hwnd, title):
                    matches.append(hwnd)
            except Exception:
                pass
            return True

        self._input._user32.EnumWindows(collect, 0)
        return matches[0] if len(matches) == 1 else 0

    def _find_render_window(self, main_hwnd: int) -> int:
        u = self._input._user32
        found = []
        cb_ref = []

        def _cb(h, lp):
            cls = ctypes.create_unicode_buffer(256)
            u.GetClassNameW(h, cls, 256)
            if not cls.value.startswith(WX_RENDER_WIN_CLASS_PREFIX):
                return True
            rr = wintypes.RECT()
            u.GetWindowRect(h, ctypes.byref(rr))
            w = rr.right - rr.left
            ht = rr.bottom - rr.top
            if w > 0 and ht > 0:
                found.append((w * ht, h))
            return True

        CB = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)
        cb_ref.append(CB(_cb))
        u.EnumChildWindows(main_hwnd, cb_ref[0], 0)
        if not found:
            return 0
        found.sort(key=lambda t: t[0], reverse=True)
        return found[0][1]

    def _get_pid(self, hwnd: int) -> int:
        pid = wintypes.DWORD()
        ctypes.windll.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        return pid.value

    def _update_render_rect(self):
        rr = wintypes.RECT()
        ctypes.windll.user32.GetWindowRect(self.render_hwnd, ctypes.byref(rr))
        self.render_rect = (rr.left, rr.top, rr.right, rr.bottom)
        self.origin_x, self.origin_y = rr.left, rr.top
        self.render_w = rr.right - rr.left
        self.render_h = rr.bottom - rr.top
        self._update_layout()

    def _update_layout(self):
        """根据当前渲染窗口尺寸换算各布局区域（渲染相对坐标）。

        所有硬编码像素坐标替换为按比例计算，保证跨 DPI/分辨率/窗口
        尺寸一致：``sidebar_right``（右面板左边界）、``search_box``
        （左侧搜索框）、``send_button_region``（发送按钮检索区）。

        比例优先取布局校准结果（``_sidebar_ratio`` / ``_send_button_ratio``），
        未校准时回落到模块默认常量。
        """
        self.layout_profile = _layout_profile(self.render_w, self.render_h)
        send_ratio = getattr(self, '_send_button_ratio', SEND_BUTTON_RATIO)
        if self.layout_profile == 'portrait':
            # 手机式竖屏：单列——列表占满窗宽；打开会话后聊天区同样占满
            sb_ratio = getattr(self, '_portrait_sidebar_ratio',
                               PORTRAIT_SIDEBAR_RATIO)
            self.sidebar_right = max(120, int(self.render_w * sb_ratio))
            self.right_pane_left = 0
        else:
            sb_ratio = getattr(self, '_sidebar_ratio', SIDEBAR_RATIO)
            self.sidebar_right = max(120, int(self.render_w * sb_ratio))
            self.right_pane_left = self.sidebar_right
        sx0, sy0, sx1, sy1 = SEARCH_BOX_RATIO
        self.search_box = (
            int(self.sidebar_right * sx0), int(self.render_h * sy0),
            int(self.sidebar_right * sx1), int(self.render_h * sy1))
        bx0, by0, bx1, by1 = send_ratio
        self.send_button_region = (
            int(self.render_w * bx0), int(self.render_h * by0),
            int(self.render_w * bx1), int(self.render_h * by1))

    # ------------------------------------------------------------------
    # 布局动态校准（防 DPI/布局漂移）
    # ------------------------------------------------------------------
    def _detect_sidebar_ratio(self) -> Optional[float]:
        """OCR 锚点法实测侧栏宽度比例，失败返回 None。

        微信 4.x 侧栏背景与消息区同为白色，像素边界几乎不可见，唯一稳定
        的结构锚点是搜索框内的「搜索」占位文本（文本中心 ≈ 侧栏宽的 0.28，
        实测于本机 3072x1920）。结果钳制在 [0.14, 0.30]，超出正常范围视为
        误检（如 OCR 读到别处的「搜索」），返回 None 由调用方回退默认比例。
        """
        try:
            for _ in range(2):
                lines = self.ocr((0, 0, self.render_w, self.render_h))
                for text, x, y, w, h in lines:
                    t = (text or '').strip()
                    if '搜索' in t and x < self.render_w * 0.35 \
                            and y < self.render_h * 0.3:
                        cx = x + w // 2
                        ratio = (cx / 0.28) / self.render_w
                        if 0.14 <= ratio <= 0.30:
                            return ratio
                time.sleep(0.8)
            return None
        except Exception:
            return None

    def calibrate_layout(self, save: bool = True) -> bool:
        """检测布局锚点并实测布局比例，写入 ``~/.wechatauto/layout-<机器>.json``。

        锚点（实测驱动，所有结果都钳制在合理范围，防误检破坏可用布局）：
            * 侧栏宽度：OCR 找「搜索」占位文本，反推侧栏右边界；
            * 发送按钮：OCR 在右下角找「发送」文本，反推检索区比例
              （发送按钮仅输入框有内容时可见，找不到就保持默认）。
        校准采用「保守优先」策略：任一项检测失败即用模块默认比例，宁可
        不做调整也不产生错误的坐标。返回是否成功。
        """
        def _run_with_timeout(fn, timeout=5):
            result = [None]
            def _target():
                try:
                    result[0] = fn()
                except Exception as ex:
                    # 探针内部出错只说明这一项测不出来（回落默认比例是对的），
                    # 但必须留痕：这里静默 pass 过一次，缺 import 的 NameError
                    # 一路伪装成「OCR 未命中」，藏了整整一个版本。
                    wxlog.debug(f'校准探针 {getattr(fn, "__name__", fn)} 异常：'
                                f'{type(ex).__name__}: {ex}')
            t = threading.Thread(target=_target, daemon=True)
            t.start()
            t.join(timeout)
            return result[0]

        try:
            self._update_render_rect()
            self.bring_to_front()
            time.sleep(0.8)
            self._update_render_rect()
            profile = _layout_profile(self.render_w, self.render_h)
            entry: Dict[str, object] = {'profile': profile}
            # 1) 侧栏宽度
            #    wide：OCR「搜索」锚点（限制 5s 超时）反推侧栏右边界；
            #    portrait：手机式单列布局，列表即整窗宽，比例恒为 1.0
            #    （该锚点的 0.28 经验值只适用于宽屏侧栏，竖屏下不适用）
            if profile == 'portrait':
                entry['sidebar_ratio'] = PORTRAIT_SIDEBAR_RATIO
            else:
                sb = _run_with_timeout(self._detect_sidebar_ratio, timeout=5)
                entry['sidebar_ratio'] = float(sb) if sb else SIDEBAR_RATIO
            # 2) 发送按钮：OCR「发送」（仅右下角检索区）
            #    OCR 会偶发漏检（按钮只在输入框有内容时可见），重试一次；
            #    两次都没抓到就保持默认比例（实测默认区已能覆盖「发送」）
            send = None
            for _attempt in range(2):
                try:
                    lines = _run_with_timeout(
                        lambda: self.ocr((int(self.render_w * 0.5),
                                          int(self.render_h * 0.7),
                                          self.render_w, self.render_h)),
                        timeout=5)
                except Exception:
                    lines = None
                for text, x, y, w, h in (lines or []):
                    if (text or '').strip() == '发送':
                        send = (x, y, w, h)
                        break
                if send:
                    break
                time.sleep(0.6)
            if send:
                sx, sy, sw, sh = send
                # 检索区需略大于按钮本体，OCR 才能稳定命中；四周留边距
                pad_x, pad_y = 40, 20
                x0 = max(0, sx - pad_x)
                y0 = max(0, sy - pad_y)
                x1 = min(self.render_w, sx + sw + pad_x)
                y1 = min(self.render_h, sy + sh + pad_y)
                entry['send_button_ratio'] = [
                    x0 / self.render_w, y0 / self.render_h,
                    x1 / self.render_w, y1 / self.render_h]
            else:
                entry['send_button_ratio'] = list(SEND_BUTTON_RATIO)
            entry['render_w'] = self.render_w
            entry['render_h'] = self.render_h
            entry['date'] = time.strftime('%Y-%m-%d %H:%M:%S')
            layout = self._merge_layout_file(profile, entry)
            if save:
                try:
                    with open(_layout_path(), 'w', encoding='utf-8') as f:
                        json.dump(layout, f, ensure_ascii=False, indent=2)
                except Exception as e:
                    wxlog.debug(f'保存布局校准文件失败：{e}')
            self._apply_layout(entry)
            wxlog.info(
                f'布局校准完成（{profile}）：sidebar_ratio={entry["sidebar_ratio"]:.3f}, '
                f'send_button_ratio={entry["send_button_ratio"]}')
            return True
        except Exception as e:
            # 编程错误和「OCR 没认到锚点」不是一回事：前者说明这段代码本身坏了，
            # 落到默认比例只是碰巧没炸，必须上屏；后者是可恢复的，静默回落即可。
            if isinstance(e, CODE_DEFECT_ERRORS):
                wxlog.error(f'布局校准异常（代码缺陷，不是识别失败）：'
                            f'{type(e).__name__}: {e}')
            else:
                wxlog.warning(f'布局校准失败，回落默认比例：{type(e).__name__}: {e}')
            return False

    @staticmethod
    def _merge_layout_file(profile: str, entry: dict) -> dict:
        """把本次校准结果并入布局文件（保留另一档位的配置）。

        新格式：``{"version": 2, "machine": ..., "profiles": {"wide": {...},
        "portrait": {...}}}``；旧的扁平格式（只有 sidebar_ratio 等）视为
        ``wide`` 档位，迁移后不再丢失。
        """
        data: Dict[str, object] = {'version': 2, 'machine': _machine_id(),
                                   'profiles': {}}
        p = _layout_path()
        if os.path.isfile(p):
            try:
                with open(p, encoding='utf-8') as f:
                    old = json.load(f)
            except Exception:
                old = {}
            if isinstance(old, dict):
                if isinstance(old.get('profiles'), dict):
                    data['profiles'] = dict(old['profiles'])
                elif 'sidebar_ratio' in old:          # v1 扁平格式 → 宽屏档
                    data['profiles']['wide'] = old
        data['profiles'][profile] = entry
        return data

    def _apply_layout(self, d: dict) -> None:
        """应用某一档位的布局校准结果并重算各布局区域。"""
        prof = d.get('profile') or _layout_profile(self.render_w, self.render_h)
        if prof == 'portrait':
            self._portrait_sidebar_ratio = float(
                d.get('sidebar_ratio', PORTRAIT_SIDEBAR_RATIO))
        else:
            self._sidebar_ratio = float(d.get('sidebar_ratio', SIDEBAR_RATIO))
        sb = d.get('send_button_ratio')
        if isinstance(sb, (list, tuple)) and len(sb) == 4:
            try:
                self._send_button_ratio = tuple(float(v) for v in sb)
            except Exception:
                self._send_button_ratio = SEND_BUTTON_RATIO
        self._update_layout()

    def _load_layout(self) -> bool:
        """运行前自动加载本机已校准的**当前档位**布局配置，返回是否成功采用。

        新格式按 profiles 分档；旧扁平格式视为 wide 档。当前档位没有配置
        （例如第一次把窗口缩成手机比例）时返回 False → 触发该档位自动校准。
        窗口尺寸与校准当时差异过大（>15%，如窗口缩放/未最大化）时同样视为
        布局不匹配，拒绝采用。
        """
        p = _layout_path()
        if not os.path.isfile(p):
            return False
        try:
            with open(p, encoding='utf-8') as f:
                d = json.load(f)
        except Exception:
            return False
        profile = _layout_profile(self.render_w, self.render_h)
        entry = None
        if isinstance(d.get('profiles'), dict):
            entry = d['profiles'].get(profile)
        elif 'sidebar_ratio' in d:
            entry = d if profile == 'wide' else None
        if not isinstance(entry, dict):
            wxlog.info(f'布局校准缺少 {profile} 档位配置，触发该档位校准')
            return False
        if abs(float(entry.get('render_w', 0) or 0) - self.render_w) \
                / max(self.render_w, 1) > 0.15:
            wxlog.info(
                f'布局配置与当前窗口尺寸差异过大，忽略并重新校准'
                f'（{profile} 校准={entry.get("render_w")} vs 当前={self.render_w}）')
            return False
        self._apply_layout(entry)
        ratio = (self._portrait_sidebar_ratio if profile == 'portrait'
                 else self._sidebar_ratio)
        wxlog.info(f'已加载布局校准（{profile}）：sidebar_ratio={ratio:.3f}')
        return True

    def use_window(self, top_hwnd: int) -> bool:
        """把 GUI 操作目标切换到指定顶层微信窗口（主窗或独立聊天窗）。

        微信 4.x 通过搜索打开会话时会生成独立聊天窗口（标题如
        “昵称与X的聊天记录”）。切换后 render_rect/origin 等随新窗口更新，
        click/paste/OCR 等原语无需改动即可在新窗口内工作。找不到渲染
        子窗口时直接用该顶层窗口矩形计算坐标。
        """
        if not top_hwnd or not self._input._user32.IsWindow(top_hwnd):
            return False
        render = self._find_render_window(top_hwnd)
        if not render:
            render = top_hwnd  # 渲染窗口缺失时回退用窗口矩形
        pid = self._get_pid(top_hwnd)
        if top_hwnd != self.main_hwnd or pid != getattr(self, 'pid', None):
            # 连续发送会跳过 UIA 初始化；换窗时也必须清掉坐标与会话缓存。
            self._uia = None
            self._uia_tried = False
            self._uia_check_ts = 0.0
            self._uia_window_kind = None
            self._last_input_box = None
            self._current_chat = None
            self._pending_text = None
            self._cached_db = None
            self._cached_db_key = None
        self.main_hwnd = top_hwnd
        self.pid = pid
        self.render_hwnd = render
        self._update_render_rect()
        return True

    def _reacquire_main_window(self) -> bool:
        """微信中途退出/更新重启导致 main_hwnd 失效时，重新定位并重挂。

        use_window 是既有重绑原语（换窗清 UIA/输入框/会话缓存的纪律都在
        里面），这里只补"重新找到新主窗口"这一步——此前长驻进程在这类
        失联后永远 is_alive()==False，只能整对象重建。
        """
        if getattr(self, '_fixed_window', False):
            return False
        hwnd = self._find_main_window(getattr(self, '_main_title', WX_MAIN_WIN_TITLE))
        if not hwnd:
            wxlog.warning('主窗口失联且未能重新定位（微信未运行？）')
            return False
        if not self.use_window(hwnd):
            return False
        wxlog.info(f'微信主窗口已重挂（新 hwnd 0x{hwnd:x}）——大概率是微信中途重启或更新')
        return True

    def is_alive(self) -> bool:
        if not self._input._user32.IsWindow(self.main_hwnd):
            return False
        pid = getattr(self, 'pid', None)
        return not pid or self._get_pid(self.main_hwnd) == pid

    # ------------------------------------------------------------------
    # 前台与可用性
    # ------------------------------------------------------------------
    def bring_to_front(self, keep_topmost: bool = False) -> bool:
        """将微信窗口置为前台，返回是否成功。

        依次尝试：恢复窗口 → 置顶(HWND_TOPMOST) → SetForegroundWindow，
        并配合 AttachThreadInput 解除焦点抢占限制。

        参数 ``keep_topmost``：为 True 时保持置顶（适合在被其他窗口遮挡
        的环境下连续操作，操作完成后可调用 ``restore_zorder()`` 取消置顶）；
        为 False 时操作结束后立即取消置顶。
        """
        u = self._input._user32
        SWP_NOMOVE, SWP_NOSIZE, SWP_SHOWWINDOW = 0x2, 0x1, 0x40

        # 清除前台锁（SPI_SETFOREGROUNDLOCKTIMEOUT = 0x2001）。
        # 实测：数值必须放在 pvParam（c_void_p），放在 uiParam 会返回 FALSE 且值不变。
        # 先读回原值、函数正常返回时恢复——这是全机设置，一直留着 0 会削弱
        # 所有程序的前台保护（不只微信）。
        SPI_GETFOREGROUNDLOCKTIMEOUT = 0x2000
        SPI_SETFOREGROUNDLOCKTIMEOUT = 0x2001
        user32 = ctypes.windll.user32
        prev_lock = ctypes.c_uint32(0)
        got_lock = user32.SystemParametersInfoW(
            SPI_GETFOREGROUNDLOCKTIMEOUT, 0, ctypes.byref(prev_lock), 0)
        user32.SystemParametersInfoW(
            SPI_SETFOREGROUNDLOCKTIMEOUT, 0, ctypes.c_void_p(0), 0)

        for attempt in range(5):
            fg = u.GetForegroundWindow()
            if fg == self.main_hwnd:
                break
            tid_fg = u.GetWindowThreadProcessId(fg, None) if fg else 0
            tid_t = u.GetWindowThreadProcessId(self.main_hwnd, None)
            if tid_fg:
                u.AttachThreadInput(tid_fg, tid_t, True)
            _restore_keep_maximize(u, self.main_hwnd)
            # HWND_TOPMOST 必须用 c_void_p(-1)：裸传 -1 会被 ctypes 当 32 位整数
            # 送进 64 位 HWND 参数，SetWindowPos 直接返回 0（实测 last_error 1400），
            # 置顶从来没生效过。
            u.SetWindowPos(self.main_hwnd, ctypes.c_void_p(-1), 0, 0, 0, 0,
                           SWP_NOMOVE | SWP_NOSIZE | SWP_SHOWWINDOW)  # HWND_TOPMOST
            u.SetForegroundWindow(self.main_hwnd)
            u.SetActiveWindow(self.main_hwnd)
            u.BringWindowToTop(self.main_hwnd)
            if self.render_hwnd and u.GetFocus() != self.render_hwnd:
                u.SetFocus(self.render_hwnd)
            if tid_fg:
                u.AttachThreadInput(tid_fg, tid_t, False)
            time.sleep(0.6)
            if u.GetForegroundWindow() == self.main_hwnd:
                break
        # 循环里那次置顶只在「需要抢前台」的分支执行；微信本来就在前台时会
        # 直接 break，结果 keep_topmost=True 反而没置顶。这里按入参补一次。
        if keep_topmost:
            u.SetWindowPos(self.main_hwnd, ctypes.c_void_p(-1), 0, 0, 0, 0,
                           SWP_NOMOVE | SWP_NOSIZE)     # HWND_TOPMOST
        else:
            u.SetWindowPos(self.main_hwnd, ctypes.c_void_p(-2), 0, 0, 0, 0,
                           SWP_NOMOVE | SWP_NOSIZE)     # HWND_NOTOPMOST
        if got_lock:
            # 恢复原前台锁超时；中途抛异常就不恢复了，但原实现是根本不恢复
            user32.SystemParametersInfoW(
                SPI_SETFOREGROUNDLOCKTIMEOUT, 0, ctypes.c_void_p(prev_lock.value), 0)
        fg = u.GetForegroundWindow()
        return fg == self.main_hwnd or fg is None

    def restore_zorder(self):
        """取消置顶，恢复普通 Z 序（配合 ``bring_to_front(keep_topmost=True)`` 使用）。"""
        self._input._user32.SetWindowPos(self.main_hwnd, ctypes.c_void_p(-2),
                                         0, 0, 0, 0, 0x2 | 0x1)   # HWND_NOTOPMOST

    def point_belongs_to_wechat(self, x: int, y: int) -> bool:
        """该屏幕坐标的最上层窗口是否属于微信进程。

        滚轮和点击都是按**光标坐标**投递的：落点被别的窗口压住时，事件会送给那个
        窗口。2026-09-25 实测踩过——自检误跑时滚轮落进 Qoder 窗口，把用户的 IDE
        滚了起来。探测不到窗口时按旧行为放行，避免把功能锁死。
        """
        owner = window_owner_pid(x, y)
        if owner is None:
            return True
        if self.pid and owner == self.pid:
            return True
        wxlog.warning(f'落点窗口不属于微信（进程 {owner} != {self.pid}），'
                      f'已跳过这次投递：{x},{y}')
        return False

    def _minimize_blockers(self) -> int:
        """最小化所有与微信主窗口重叠的非微信顶层窗口，返回处理个数。

        微信被 Chrome/OpenCode 等窗口覆盖时，鼠标点击的命中测试按 Z 序
        会落到覆盖层上，必须先把遮挡窗口最小化才能操作微信。
        只处理「可见 + 与微信重叠 + 非微信进程 + 非系统装饰窗口」的窗口。
        """
        u = self._input._user32
        wx_pid = self._get_pid(self.main_hwnd)
        rect = wintypes.RECT()
        u.GetWindowRect(self.main_hwnd, ctypes.byref(rect))
        wx = (rect.left, rect.top, rect.right, rect.bottom)
        skip_classes = ("Progman", "WorkerW", "Shell_TrayWnd", "kugou_ui",
                        "MSCTFIME UI", "IME")
        targets = []

        def _cb(h, lp):
            if not u.IsWindowVisible(h) or u.IsIconic(h):
                return True
            cls_buf = ctypes.create_unicode_buffer(256)
            u.GetClassNameW(h, cls_buf, 256)
            cls = cls_buf.value
            if cls in skip_classes or cls.startswith("Windows.UI.Core"):
                return True
            if self._get_pid(h) == wx_pid:
                return True  # 微信自身窗口不动
            r2 = wintypes.RECT()
            u.GetWindowRect(h, ctypes.byref(r2))
            if not (r2.right > wx[0] and r2.left < wx[2]
                    and r2.bottom > wx[1] and r2.top < wx[3]):
                return True  # 与微信不重叠
            title_buf = ctypes.create_unicode_buffer(256)
            u.GetWindowTextW(h, title_buf, 256)
            if cls == "Chrome_WidgetWin_1" or title_buf.value.strip():
                targets.append(h)
            return True

        cb_ref = []
        CB = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)
        cb_ref.append(CB(_cb))
        u.EnumWindows(cb_ref[0], 0)
        for h in targets:
            u.ShowWindow(h, 6)  # SW_MINIMIZE
        if targets:
            # 记下本次真正按下去的窗口，供 restore_blockers() 还原；
            # 不去猜用户原本就最小化的那些。
            known = getattr(self, '_blocked_minimized', None)
            if known is None:
                known = self._blocked_minimized = []
            for h in targets:
                if h not in known:
                    known.append(h)
            wxlog.info(f'自动最小化遮挡窗口 {len(targets)} 个'
                       f'（累计待还原 {len(known)} 个）')
        return len(targets)

    def restore_blockers(self) -> int:
        """还原本对象最小化过的遮挡窗口，返回还原个数。

        只还原「自己按下去的」；已经是非最小化状态的跳过。用
        SW_SHOWNOACTIVATE，还原时不抢前台。
        """
        u = self._input._user32
        saved = getattr(self, '_blocked_minimized', [])
        done = []
        for h in saved:
            try:
                if u.IsWindow(h) and u.IsIconic(h):
                    u.ShowWindow(h, 4)  # SW_SHOWNOACTIVATE
                    done.append(h)
            except Exception:
                pass
        self._blocked_minimized = [h for h in saved if h not in done]
        if done:
            wxlog.info(f'已还原遮挡窗口 {len(done)} 个')
        return len(done)

    def ensure_visible(self, keep_topmost: bool = True) -> bool:
        """自动最小化遮挡窗口并把微信置于前台。

        发送类操作前调用，替代「手动最小化 Chrome 再置顶微信」的步骤。
        遮挡窗口最小化后微信仍保持置顶，便于连续多次发送。
        ``keep_topmost=False`` 时收尾取消置顶。被我们最小化的遮挡窗口不会
        在这里自动还原（中途还原会重新挡住微信，批量发送反而更慢），需要时
        调 :meth:`restore_blockers` 或用 :meth:`release_foreground` 一次做完。

        批量发送（三件套等）会逐条调用本方法，为避免每条都重复
        枚举窗口 / 置顶（上轮实测每次开销 20s+），15 秒内已成功
        前置过且窗口仍存活则直接复用，不再重复扫描。

        可见性仅以主窗口句柄存活判定（不依赖截图白屏采样），
        控件定位走 UIA，不依赖桌面截图。
        """
        if not self.is_alive():
            # 句柄已死：微信中途退出/更新重启。先尝试重挂，失败再走原路径
            # （对死句柄做最小化/置前只会徒劳返回 False）
            self._last_visible_ok = False
            self._reacquire_main_window()
        if (getattr(self, '_last_visible_ok', False)
                and getattr(self, '_last_visible_ts', 0) > time.time() - 15
                and self.is_alive()):
            return True
        self._minimize_blockers()
        time.sleep(0.8)
        self.bring_to_front(keep_topmost=keep_topmost)
        time.sleep(0.5)
        self._update_render_rect()
        ok = self.is_alive()
        self._last_visible_ok = ok
        self._last_visible_ts = time.time()
        return ok

    def release_foreground(self, with_blockers: bool = True) -> int:
        """收尾：取消微信置顶 + 还原被我们最小化的遮挡窗口。

        ``ensure_visible`` 默认把微信留在 TOPMOST（连续发送要它），所以这一步得
        由调用方在**整批操作结束后**显式做一次，否则微信会一直压在桌面上所有
        窗口之上。返回还原的遮挡窗口个数。
        """
        try:
            self.restore_zorder()
        except Exception as e:
            wxlog.debug('取消置顶失败：%s', e)
        return self.restore_blockers() if with_blockers else 0

    def wx_click(self, x: int, y: int, right: bool = False):
        """点击微信渲染窗口内的坐标。

        微信渲染子窗口（MMUIRenderSubWindow*）设置了
        ``WS_EX_LAYERED | WS_EX_TRANSPARENT``，导致 mouse_event
        的点击会穿透到主窗口而无法到达渲染层。此方法在点击前后
        临时去掉 ``WS_EX_TRANSPARENT``，使点击能被渲染窗口接收，
        随即恢复原样式以保证画面正常合成。
        """
        u = self._input._user32
        if not self.point_belongs_to_wechat(x, y):
            return
        GWL_EXSTYLE = -20
        WS_EX_TRANSPARENT = 0x00000020
        old_ex = u.GetWindowLongW(self.render_hwnd, GWL_EXSTYLE)
        if old_ex & WS_EX_TRANSPARENT:
            u.SetWindowLongW(self.render_hwnd, GWL_EXSTYLE,
                             old_ex & ~WS_EX_TRANSPARENT)
            time.sleep(0.05)
        try:
            self._input.real_click(x, y, right=right)
        finally:
            if old_ex & WS_EX_TRANSPARENT:
                u.SetWindowLongW(self.render_hwnd, GWL_EXSTYLE, old_ex)
                time.sleep(0.05)

    def wx_wheel(self, delta: int, x: Optional[int] = None, y: Optional[int] = None):
        """滚轮滚动渲染窗口内的内容。

        与 wx_click 同理：渲染子窗口带 WS_EX_TRANSPARENT，mouse_event 的
        滚轮事件会穿透到下层窗口，必须临时去掉该样式再滚动。

        滚轮没有目标窗口参数，按**光标当前位置**投递，所以这里默认校验光标
        当前落点；``x``/``y`` 用来校验调用方刚 SetCursorPos 到的目标点。
        """
        u = self._input._user32
        if x is None or y is None:
            pt = wintypes.POINT()
            if u.GetCursorPos(ctypes.byref(pt)):
                x, y = pt.x, pt.y
        if x is not None and y is not None and not self.point_belongs_to_wechat(x, y):
            return
        GWL_EXSTYLE = -20
        WS_EX_TRANSPARENT = 0x00000020
        old_ex = u.GetWindowLongW(self.render_hwnd, GWL_EXSTYLE)
        if old_ex & WS_EX_TRANSPARENT:
            u.SetWindowLongW(self.render_hwnd, GWL_EXSTYLE,
                             old_ex & ~WS_EX_TRANSPARENT)
            time.sleep(0.05)
        try:
            self._input.wheel(delta)
        finally:
            if old_ex & WS_EX_TRANSPARENT:
                u.SetWindowLongW(self.render_hwnd, GWL_EXSTYLE, old_ex)
                time.sleep(0.05)

    # ------------------------------------------------------------------
    # 截图与 OCR
    # ------------------------------------------------------------------
    def _grab_screen(self, box: Optional[Tuple[int, int, int, int]] = None) -> Image.Image:
        """截取屏幕区域（带重试）。box 为屏幕绝对坐标。"""
        from PIL import ImageGrab
        last = None
        for _ in range(6):
            try:
                return ImageGrab.grab(bbox=box) if box else ImageGrab.grab()
            except Exception as e:
                last = e
                time.sleep(0.5)
        raise RuntimeError(f'屏幕截图失败：{last}')

    def _rel_to_screen(self, rel: Tuple[int, int, int, int]) -> Tuple[int, int, int, int]:
        x0, y0, x1, y1 = rel
        return (self.origin_x + x0, self.origin_y + y0,
                self.origin_x + x1, self.origin_y + y1)

    def ocr(self, rel_box: Tuple[int, int, int, int]) -> List[Tuple[str, int, int, int, int]]:
        """对渲染窗口相对区域做 OCR，返回 (text, rel_x, rel_y, w, h)。"""
        if not ScreenOCR.available():
            return []            # 连截图都省了
        screen_box = self._rel_to_screen(rel_box)
        img = self._grab_screen(screen_box)
        res = ScreenOCR.recognize(img)
        out = []
        for text, x, y, w, h in res:
            out.append((text, rel_box[0] + x, rel_box[1] + y, w, h))
        return out

    def ocr_zoomed(self, rel_box: Tuple[int, int, int, int],
                   scale: int = 3) -> List[Tuple[str, int, int, int, int]]:
        """对渲染窗口相对区域放大 scale 倍后 OCR，返回渲染相对坐标。

        微信 4.x 的小字号标题（尤其含生僻字的标题）原尺寸 OCR 常
        漏识别或读出乱码，放大后识别率显著提升。坐标按 1/scale 还原。
        """
        if not ScreenOCR.available():
            return []
        screen_box = self._rel_to_screen(rel_box)
        img = self._grab_screen(screen_box)
        w, h = img.size
        img = img.resize((w * scale, h * scale), Image.LANCZOS)
        res = ScreenOCR.recognize(img)
        out = []
        for text, x, y, w, h in res:
            out.append((text, rel_box[0] + x // scale,
                        rel_box[1] + y // scale, w // scale, h // scale))
        return out

    # ------------------------------------------------------------------
    # 会话列表
    # ------------------------------------------------------------------
    def get_sessions(self, zoomed: bool = False) -> List[Dict[str, object]]:
        """OCR 识别会话列表（渲染相对坐标），返回 [{name, x, y, w, h}]。

        名字列约占侧栏宽的 25%~100%（宽屏实测 ≈0.39、手机式竖屏 ≈0.278，
        带角标的行更靠左 ≈0.28）；左侧 <25% 为头像/未读角标/图标，均按比例
        过滤，跨分辨率/档位一致（竖屏档下“侧栏”= 整窗宽，阈值同以此为基准）。

        zoomed=True 时对整块侧栏放大 3 倍后 OCR，用于原尺寸扫不到
        （生僻字/小字号）时兜底；速度较慢，仅按需启用。
        """
        rel = (SIDEBAR_LEFT, int(self.render_h * SIDEBAR_TOP),
               self.sidebar_right, self.render_h)
        lines = self.ocr_zoomed(rel, scale=3) if zoomed else self.ocr(rel)
        # 会话名字列的右边界：4.2.0 的 OCR 扫描框（sidebar_right，按 4.1 校准的
        # 0.20）盖到了聊天区左缘，聊天标题（"26级…" x=539）和时间戳（x≈385）
        # 会混进来。名字列实测 x≈204-263（wide），阈值 0.55 与 find_session 一致。
        name_col_right = int(self.sidebar_right * 0.55)
        rows = []
        for text, x, y, w, h in lines:
            t = (text or '').strip()
            if not t:
                continue
            if x < self.sidebar_right * NAME_COL_MIN_RATIO:   # 头像/图标/角标区
                continue
            if x > name_col_right:                            # 聊天区标题/时间戳
                continue
            if any(k in t for k in ('搜索', '聊天', '通讯录')):
                continue
            # 纯时间戳/数字碎片（"00：14"、"[999+条]"）不是会话名；
            # 4.2.0 侧栏右缘外的时间标记更容易混进 OCR 结果
            if re.fullmatch(r'[\d０-９\s:：.\-+()\[\]]+', t):
                continue
            rows.append({'name': t, 'x': x, 'y': y, 'w': w, 'h': h})
        return rows

    @staticmethod
    def _name_matches(ocr_name: str, target: str) -> bool:
        """OCR 会话名的韧性匹配，容忍首尾字符截断/粘连。

        微信 4.x 标题 OCR 常把首字截掉（'文件传输助手'→'件传输助'），
        因此不能只用精确相等或 startswith。匹配优先级：
            1. 完整相等
            2. 识别名是目标名的一段（截首/截尾/截中）
            3. 识别名更长时目标名是其子串（识别名带多余字符）
        """
        a = (ocr_name or '').strip()
        b = (target or '').strip()
        if not a or not b:
            return False
        if a == b:
            return True
        # 截断容忍：OCR 名是目标名的一段（识别名比目标短，属截首/截尾/截中）
        if a in b:
            return True
        # 识别名更长（含多余字符）：仅当识别名 >= 3 字时接受子串命中，
        # 避免目标名（如 2 字）是较长识别名前缀导致的误点
        if b in a and len(a) >= 3:
            return True
        return False

    def find_session(self, name: str, max_scroll: int = 3) -> Optional[Tuple[int, int]]:
        """在会话列表中查找指定会话，返回可点击的 (相对x, 相对y)。

        点击点取 OCR 文本框中心（而非硬编码列坐标），自动适配任何
        窗口宽度/DPI。渲染可能在窗口置前台后短暂未刷新，先重复纯 OCR
        再滚动；找不到时悬停列表滚动重试。

        滚动方向自适应：先向上翻找列表上半段的高亮会话（已打开的会话
        会被置顶），找不到再向下滚动其它区域。
        """
        u = self._input._user32

        # 4.2.0 起 OCR 扫描框（sidebar_right）可能盖到聊天区左缘，聊天标题
        # 与目标会话同名时会混进候选（实测「文件传输助手」标题 x=538 vs
        # 侧栏名字列 x≈204-263）。会话行只在名字列，按 x 上限剔除标题区。
        name_col_right = int(self.sidebar_right * 0.55)

        def _scan(zoomed: bool = False) -> Optional[Tuple[int, int]]:
            # 按 y 排序，OCR 返回顺序不可靠，保证点击视觉上正确的行
            for row in sorted(self.get_sessions(zoomed=zoomed), key=lambda r: r['y']):
                if row['x'] > name_col_right:
                    continue
                if self._name_matches(row['name'], name):
                    # 行内取随机点，不每次都点正中（rhythm.point 内缩 15%，off 档回正中）
                    return rhythm.point((row['x'], row['y'],
                                         row['x'] + row['w'], row['y'] + row['h']))
            return None

        def _scan_vote(zoomed: bool = False, rounds: int = 4,
                       min_votes: int = 2,
                       tol: int = 30) -> Optional[Tuple[int, int]]:
            """多轮 OCR 投票找会话行，抗单轮识别抖动。

            WinRT OCR 对生僻字/小字号存在抖动：同一行
            不同轮次可能误识成形近字。逐轮扫描并把命中行
            按 y 聚类，票数达到 min_votes 才返回，显著降低误配率。
            """
            hits = []  # (y, x, w, h)
            for _ in range(rounds):
                # 每轮只取 y 最靠前的一个命中，避免同轮多个误配行干扰
                for row in sorted(self.get_sessions(zoomed=zoomed),
                                  key=lambda r: r['y']):
                    if row['x'] > name_col_right:
                        continue
                    if self._name_matches(row['name'], name):
                        hits.append((row['y'], row['x'], row['w'], row['h']))
                        break
                time.sleep(0.15)
            if not hits:
                return None
            hits.sort()
            clusters = []  # [y均值, x均值, w均值, h均值, 票数]
            for y, x, w, h in hits:
                for c in clusters:
                    if abs(c[0] - y) <= tol:
                        c[4] += 1
                        n = c[4]
                        c[0] = (c[0] * (n - 1) + y) / n
                        c[1] = (c[1] * (n - 1) + x) / n
                        c[2] = max(c[2], w)
                        c[3] = max(c[3], h)
                        break
                else:
                    clusters.append([float(y), float(x), w, h, 1])
            best = max(clusters, key=lambda c: c[4])
            if best[4] < min_votes:
                return None
            # 投票聚出来的是那一行的均值矩形，落点照样在行内抖一下
            return rhythm.point((int(best[1]), int(best[0]),
                                 int(best[1] + best[2]), int(best[0] + best[3])))

        for _ in range(2):          # 先不带滚动重试 OCR，等渲染刷新
            hit = _scan()
            if hit:
                return hit
            time.sleep(0.4)
        # 原尺寸扫不到 → 放大 3 倍多轮投票（生僻字/小字号会话）
        hit = _scan_vote(zoomed=True)
        if hit:
            return hit
        for _ in range(max_scroll):
            hit = _scan()
            if hit:
                return hit
            # 未找到 → 悬停会话列表，先向上翻再向下翻各试探
            hx = self.origin_x + self.sidebar_right // 2
            hy = self.origin_y + int(self.render_h * 0.5)
            if not self.point_belongs_to_wechat(hx, hy):
                return None         # 会话列表被别的窗口压住，翻也翻不到微信上
            u.SetCursorPos(hx, hy)
            time.sleep(0.2)
            self.wx_wheel(-360, hx, hy)
            time.sleep(0.6)
            hit = _scan()
            if hit:
                return hit
            hit = _scan_vote(zoomed=True)
            if hit:
                return hit
            self.wx_wheel(360, hx, hy)
            time.sleep(0.6)
        return None

    def _row_is_active(self, rel_y: int) -> bool:
        """判断侧栏指定行是否为当前高亮（已打开）的会话。

        微信 4.x 活动会话行背景为绿色 (≈21,172,112)，普通行为浅灰
        (238,238,240)。取会话名右侧空白横向条带统计绿色像素即可判断。
        """
        try:
            y0 = max(0, rel_y - 6)
            x1 = max(self.right_pane_left - 40, 360)
            rel = (360, y0, x1, rel_y + 6)
            img = self._grab_screen(self._rel_to_screen(rel))
            px = img.load()
            w, h = img.size
            green = 0
            for yy in range(0, h, 2):
                for xx in range(0, w, 2):
                    r, g, b = px[xx, yy][:3]
                    if g > r + 25 and g > b + 25 and g > 100:
                        green += 1
            return green > 20
        except Exception as exc:
            wxlog.debug(f'绿色像素探测失败：{exc!r}')
            return False

    def _get_uia(self, refresh: bool = False):
        """惰性创建并复用 UIA 引擎；不可用时返回 None（由调用方降级 OCR）。

        混合驱动：UIA 树需热激活（写 Weixin.dll 的 Qt accessibility byte）。
        首次尝试失败会缓存，但之后按节流窗口自愈：微信重启/升级/重建窗口后
        gate byte 会归零、子控件整片消失（表现为“昨天能用今天不能”），检测到
        退化会重新热激活并校验，仍失败才降级 OCR——既不每条消息等超时，也
        不再需要人工传 refresh=True。

        Args:
            refresh: True 时跳过缓存**强制重新热激活**（写 accessibility gate
                byte）并重建引擎。
        """
        _UIA_REASSERT_INTERVAL = 30.0   # 秒：退化后的自愈检查节流窗口
        if self._uia is not None:
            try:
                root = self._uia._win
                bound = (getattr(self._uia, 'hwnd', None) == self.main_hwnd
                         and (root is None or int(root.NativeWindowHandle) == self.main_hwnd))
            except Exception:
                bound = False
            if not bound:
                self._uia = None
                self._uia_tried = False
                self._uia_check_ts = 0.0
        now = time.time()
        if (not refresh
                and now - getattr(self, '_uia_check_ts', 0.0) < _UIA_REASSERT_INTERVAL):
            return self._uia
        self._uia_check_ts = now

        if self._uia is not None and not refresh:
            try:
                if self._uia.is_materialized():
                    return self._uia
                wxlog.info('UIA 子控件不可见（gate byte 可能已归零），重新热激活…')
                if self._uia.ensure_materialized(timeout=4.0):
                    return self._uia
            except Exception as e:
                wxlog.debug('UIA 自愈失败：%s', e)
            wxlog.info('UIA 树仍不可用，降级 OCR 驱动')
            self._uia = None
            self._uia_tried = False

        if refresh or not self._uia_tried or self._uia is None:
            self._uia_tried = True
            try:
                from wechatauto.uia_driver import WeChatUIA
                eng = WeChatUIA(hwnd=self.main_hwnd)
                if eng.ensure_window():
                    self._uia = eng
                    self._window_kind(eng)
                    wxlog.info('已启用 UIA 驱动（混合路径：UIA 优先，OCR 兜底）')
                else:
                    self._uia = None
                    wxlog.info('UIA 树不可用，本次会话使用 OCR 驱动')
            except Exception as e:
                self._uia = None
                wxlog.debug('初始化 UIA 引擎失败：%s', e)
        return self._uia

    def _window_kind(self, uia) -> str:
        """仅复用同一 HWND 已确认的类型，UIA 暂时失效不放开独立窗的 OCR 回退。"""
        hwnd = getattr(self, 'main_hwnd', None)
        kind = uia.window_kind() if uia is not None else 'unknown'
        if kind in ('main', 'chat', 'history'):
            self._uia_window_kind = (hwnd, kind)
            return kind
        known = getattr(self, '_uia_window_kind', None)
        return known[1] if known and known[0] == hwnd else 'unknown'

    def _background_driver(self):
        from .uia_driver import WeChatUIA
        if not self.main_hwnd or not self.pid or self._get_pid(self.main_hwnd) != self.pid:
            return None
        uia = WeChatUIA(hwnd=self.main_hwnd)
        return uia if uia._bound_pid == self.pid else None

    def open_chat(self, name: str, exact: bool = False) -> bool:
        """打开指定会话的聊天窗口（优先 UIA，其次 OCR 侧栏/搜索）。

        只接受绑定的聊天面板，搜索打开的聊天记录窗口没有发送区。
        """
        if WxParam.BACKGROUND_SEND:
            from ._uia_send import background_ready
            uia = self._background_driver()
            return uia is not None and background_ready(uia, name)
        uia = self._get_uia()
        kind = self._window_kind(uia)
        if uia is not None:
            if uia.open_chat(name):
                self._current_chat = name
                return True
            if getattr(uia, '_selection_blocked', False) is True:
                return False
        if kind in ('chat', 'history'):
            return False
        if not self.ensure_visible():
            wxlog.warning('无法将微信窗口置于前台，尝试继续操作')
        # 优先：右侧面板当前已打开目标会话 → 直接成功
        # （微信 4.x 已打开的会话才渲染右侧，侧栏查找反而慢且易误配）
        self._update_render_rect()
        if self._chat_is_open(name) and self._pane_has_content():
            return True
        # 优先侧栏：多轮「查找 + 点击 + 确认」（侧栏点击最可靠）
        for _ in range(3):
            pos = self.find_session(name)
            if pos:
                self.use_window(self.main_hwnd)
                rx, ry = pos
                # 行已是当前高亮（会话已打开）：再点一次会关闭它，直接确认
                if self._row_is_active(ry):
                    if self._chat_is_open(name):
                        return True
                    # 高亮但面板空白：不点击（点击会关闭会话），交给搜索兜底
                    wxlog.debug(f'会话 {name} 行已高亮但面板空白，跳过点击')
                else:
                    self.wx_click(self.origin_x + rx, self.origin_y + ry)
                    if self._chat_open_confirmed(name):
                        return True
            wxlog.debug(f'侧栏未确认打开 {name}，重试')
            time.sleep(0.5)
        # 侧栏找不到 → 搜索框回退（搜索下拉易误开独立历史窗，仅作最后手段）
        return (self._search_chat(name)
                and self._input._user32.GetForegroundWindow() == self.main_hwnd
                and self._chat_open_confirmed(name))

    def _chat_open_confirmed(self, name: str) -> bool:
        """原会话在切换时仍有内容，只有目标名称可以确认切换。"""
        for _ in range(8):
            time.sleep(0.4)
            if self._chat_is_open(name):
                return True
        return False

    def _pane_has_content(self) -> bool:
        """右侧消息区是否渲染了内容（非全白空白页）。"""
        try:
            y0 = int(self.render_h * 0.18)
            y1 = int(self.render_h * 0.72)
            rel = (self.right_pane_left + 40, y0, self.render_w - 40, y1)
            img = self._grab_screen(self._rel_to_screen(rel))
            px = img.load()
            w, h = img.size
            non_white = sum(1 for y in range(0, h, 6) for x in range(0, w, 6)
                            if sum(px[x, y][:3]) / 3 <= 235)
            return non_white > 30
        except Exception as exc:
            wxlog.debug(f'非白像素探测失败：{exc!r}')
            return False

    def _chat_is_open(self, name: str) -> bool:
        """检测右侧面板是否打开了指定会话（UIA 优先，OCR 兜底）。

        UIA 那条读的是输入框控件的 Name（== 当前聊天对象），不依赖渲染，
        OCR 关掉后仍然有效；OCR 常把标题首字符截掉（“文件传输助手”→“件传
        输助”），所以留作兜底且用名称中段片段匹配。标题字号小、含生僻字时
        原尺寸 OCR 会漏识别，需放大后再读；标题行实际渲染在 y≈80-180
        （非顶部 15-100），OCR 区需向上/向下多留。
        """
        uia = self._get_uia()
        if uia is not None:
            try:
                cur = uia.current_chat()
            except Exception as exc:
                wxlog.debug(f'UIA 读当前会话失败：{exc!r}')
                cur = None
            if cur:
                return bool(name and re.fullmatch(re.escape(name) + r'(?:\s*[(（]\d+[)）])?', cur))
        if not ScreenOCR.available():
            return False
        try:
            # 标题文本贴右面板左边缘（可能略越过侧栏边界），OCR 区向左多留
            x0 = max(0, self.right_pane_left - 60)
            res = self.ocr_zoomed((x0, 0, self.render_w, 185), scale=3)
            title = ''.join(t.strip() for t, x, y, w, h in res)
            if len(name) >= 3:
                frags = (name[1:3], name[2:4], name[-2:], name[:2])
            else:
                frags = (name,)
            return any(f and f in title for f in frags)
        except Exception as exc:
            wxlog.debug(f'标题片段匹配失败：{exc!r}')
            return False

    def _typed_into_chat_input(self, expect: str) -> bool:
        """自检：兜底粘贴有没有落进聊天输入框（点击没抢到焦点时就会这样）。

        落进去等于在别人会话的发送区里挂了一颗雷——下一次回车就发出去了。
        发现就立刻用 UIA ValuePattern 清空（不发按键）并让调用方放弃。
        """
        uia = self._get_uia()
        if uia is None:
            return False
        try:
            e = uia._chat_input()
            vp = e.GetValuePattern() if e is not None else None
            if vp is None or (vp.Value or '').strip() != (expect or '').strip():
                return False
            vp.SetValue('')
            wxlog.warning(f'搜索词 {expect!r} 被粘进了聊天输入框，已清空并放弃搜索兜底')
            return True
        except Exception as ex:
            wxlog.debug(f'聊天输入框自检失败：{type(ex).__name__}: {ex}')
            return False

    def _search_chat(self, name: str) -> bool:
        """退路：搜索框 + 剪贴板粘贴搜索，点选名称匹配的第一条联系人。

        搜索下拉结果排布：联系人在最上方，下面是「搜索网络结果 / 搜一搜」
        等节标题。OCR 结果按 y 排序后，跳过节标题/提示行，点选视觉上
        第一条匹配名称的联系人行。

        群聊的成员预览行（如「00，包含：某好友」）也含目标名片段，若不
        排除会误点群聊而非联系人。群聊节标题「群聊」以下的行优先排除，
        含「包含」的成员预览行直接跳过。
        """
        frag = name[:2]
        uia = self._get_uia()
        anchor = uia.search_box_rect() if uia is not None else None
        for _ in range(3):
            if anchor:
                # 树里有精确矩形，别拿比例猜（猜偏就会粘进别的控件）
                cx, cy = rhythm.point(anchor)
            else:
                sb = self._rel_to_screen(self.search_box)
                cx, cy = rhythm.point(sb)
            self.wx_click(cx, cy)
            time.sleep(0.3)
            self._input.key(VK_A, ctrl=True)
            self._input.key(VK_DELETE)
            if self.set_clipboard(name) is False:
                return False
            self._input.key(VK_V, ctrl=True)
            time.sleep(0.8)
            if self._typed_into_chat_input(name):
                return False
            res = self.ocr_zoomed((SIDEBAR_LEFT, int(self.render_h * 0.08),
                                   self.sidebar_right, self.render_h), scale=2)
            rows = sorted(res, key=lambda r: (r[2], r[1]))
            group_section = False
            for t, x, y, w, h in rows:
                tt = (t.strip() or '')
                if not tt:
                    continue
                if tt == '群聊':
                    group_section = True
                    continue
                if tt.startswith('聊天记录') or tt.startswith('查看全部'):
                    break
                if group_section:
                    continue
                # 跳过“搜索/网络/搜一搜”等节标题与提示行
                if (tt.startswith('搜索') or tt.startswith('搜一搜')
                        or '网络' in tt or '暂无' in tt):
                    continue
                # 群聊成员预览行，跳过以免误点群聊
                if '包含' in tt or tt.endswith('群') or tt.endswith('群聊'):
                    continue
                if frag in tt:
                    px, py = rhythm.point((self.origin_x + x, self.origin_y + y,
                                           self.origin_x + x + w,
                                           self.origin_y + y + h))
                    self.wx_click(px, py)
                    time.sleep(0.8)
                    return True
        return False

    # ------------------------------------------------------------------
    # 输入框
    # ------------------------------------------------------------------
    def _uia_input_box(self) -> Optional[Tuple[int, int, int, int]]:
        """读取当前窗口的聊天编辑框，转换为渲染相对坐标。"""
        try:
            from wechatauto.uia_driver import CHAT_INPUT_AIDS, _aid_hit
            uia = self._get_uia()
            if uia is None or uia._win is None:
                return None
            # 多开时 UIA 可能找到另一主窗，不能借用它的坐标。
            if int(uia._win.NativeWindowHandle) != self.main_hwnd:
                return None
            edit = uia._chat_input()
            if (edit is None or edit.IsOffscreen
                    or not _aid_hit(edit.AutomationId or '', CHAT_INPUT_AIDS)):
                return None
            rect = edit.BoundingRectangle
            box = (rect.left - self.origin_x, rect.top - self.origin_y,
                   rect.right - self.origin_x, rect.bottom - self.origin_y)
            x0, y0, x1, y1 = box
            if 0 <= x0 < x1 <= self.render_w and 0 <= y0 < y1 <= self.render_h:
                return box
        except Exception as exc:
            wxlog.debug('读取聊天输入控件位置失败：%s', exc)
        return None

    def get_input_box(self) -> Optional[Tuple[int, int, int, int]]:
        """自适应输入框检测，返回渲染相对矩形 (x0,y0,x1,y1)。

        优先读取当前窗口的真实 UIA 聊天编辑框；不可用时再做像素探测。
        输入框是右侧面板底部一块**全宽浅色区**，与上方消息区以一条
        约 2px 的浅灰边框线 ((224,224,224)) 分隔。先取若干探针行（自下而上
        在输入框下半部找一行，要求该行在 right_pane_left..render_w 范围内
        白度 >=0.8），再从探针行向上/向下扫描中心竖线确定输入框上下边界。
        探测失败返回 None（不再回退到默认布局，避免在错误坐标上误点）。
        """
        self._update_render_rect()
        uia = self._get_uia()
        if self._window_kind(uia) in ('chat', 'history'):
            # 独立记录窗没有发送框；独立聊天窗也不能借用主窗比例猜坐标。
            return self._uia_input_box()
        for _ in range(6):
            box = self._uia_input_box() or self._probe_input_box()
            if box:
                return box
            time.sleep(0.5)
            self._update_render_rect()
        wxlog.debug('未检测到输入框')
        # 布局异常自动重校准：本机校准配置可能已不匹配（DPI/布局漂移），
        # 重新检测锚点并校准一次后再次探测（每会话只自动触发一次）。
        if not getattr(self, '_auto_recalibrated', False):
            self._auto_recalibrated = True
            wxlog.info('输入框探测连续失败，自动重新校准布局…')
            self.calibrate_layout()
            for _ in range(3):
                box = self._uia_input_box() or self._probe_input_box()
                if box:
                    return box
                time.sleep(0.5)
                self._update_render_rect()
        wxlog.debug('未检测到输入框')
        return None

    def _probe_input_box(self) -> Optional[Tuple[int, int, int, int]]:
        """探针法定位输入框，失败返回 None。

        输入框是右侧面板底部一块全宽浅色区，顶边是一条约 2px 的浅灰
        （224,224,224）分界线，与上方消息区（白底）分隔。消息区在渲染
        未稳定时可能整体发白，需校验分界线是「细线」而非消息区里的
        粗灰元素，否则会把消息区误判为输入框。
        """
        cx = (self.right_pane_left + self.render_w) // 2
        sx = self.origin_x + cx
        for probe_off in (150, 120, 200, 250, 350, 100, 450):
            probe_y = self.render_h - probe_off
            if probe_y <= int(self.render_h * 0.50):
                continue
            sy = self.origin_y + probe_y
            row_img = self._grab_screen(
                (self.origin_x + self.right_pane_left, sy,
                 self.origin_x + self.render_w, sy + 1))
            pxx = row_img.load()
            w = row_img.size[0]
            white = sum(1 for x in range(0, w, 2) if sum(pxx[x, 0]) / 3 > 240)
            if white / max(1, (w + 1) // 2) < 0.8:
                continue  # 该行不在输入框内（如工具条/空白）
            scan_top = self.origin_y + int(self.render_h * 0.50)
            col = self._grab_screen((sx, scan_top, sx + 1, sy + 1))
            pc = col.load()
            dy_probe = sy - scan_top
            y0 = dy_probe
            while y0 > 0 and sum(pc[0, y0]) / 3 > 240:
                y0 -= 1
            y0 += 1
            y1 = dy_probe
            while y1 < col.size[1] - 1 and sum(pc[0, y1]) / 3 > 240:
                y1 += 1
            # 输入框顶边上方必须是 1-4px 的细灰分界线；若是消息区里的
            # 粗灰元素（如系统消息/时间分隔），说明渲染未稳定，判为失败。
            g = y0 - 1
            while g >= 0 and sum(pc[0, g]) / 3 <= 240:
                g -= 1
            divider_h = (y0 - 1) - g
            y0_abs = scan_top + y0 - self.origin_y
            y1_abs = scan_top + y1 - self.origin_y
            if (1 <= divider_h <= 4
                    and y1_abs - y0_abs >= 150
                    and y0_abs >= int(self.render_h * 0.45)
                    and y1_abs >= int(self.render_h * 0.85)):
                return (self.right_pane_left, y0_abs, self.render_w, y1_abs)
        return None

    def focus_input(self, box: Optional[Tuple[int, int, int, int]] = None) -> bool:
        """点击输入框文本区使其获得焦点。返回是否检测到输入框。

        box 可传入已探测好的输入框，避免重复探测在会话切换时偶发失败。
        点击点取输入框顶部文本行附近（而非中心），避免点到下方
        表情/工具栏而无法聚焦。
        """
        if WxParam.BACKGROUND_SEND:
            return False
        if box is None:
            box = self.get_input_box()
        if not box:
            return False
        x0, y0, x1, y1 = box
        band = max(8, min(48, (y1 - y0) // 4))     # 文本行贴近输入框上沿
        cx, cy = rhythm.point((x0, y0, x1, y0 + band))
        self.wx_click(self.origin_x + cx, self.origin_y + cy)
        time.sleep(0.6)
        return True

    # ------------------------------------------------------------------
    # 文字输入
    # ------------------------------------------------------------------
    def set_clipboard(self, text: str) -> bool:
        """写入系统剪贴板（pyperclip，兼容中文）。返回是否写入成功。

        ``OpenClipboard`` 会被别的进程占着而抛 ``PyperclipWindowsException``
        （2026-10-07 实测撞到过一次，异常一路冒出 ``send_msg`` 变成 traceback）。
        这里兜住并让调用方按「这次输入失败」处理，重试或明确失败。
        """
        try:
            import pyperclip
            pyperclip.copy(text)
        except Exception as exc:
            wxlog.warning(f'剪贴板写入失败：{type(exc).__name__}: {exc}')
            return False
        time.sleep(0.2)
        return True

    def input_text(self, text: str,
                   box: Optional[Tuple[int, int, int, int]] = None,
                   fast: bool = False,
                   clear: bool = True) -> bool:
        """向当前聚焦的输入框输入文字。

        优先走「剪贴板 + Ctrl+V」并多次重试确认（输入框探测 / 焦点 /
        粘贴都可能偶发失败，整体循环重试）；均失败后回退到「拼音 +
        回车提交」的输入法组合。

        fast=True 时复用传入 box 走单次快速路径（分段连续发送用），
        失败即返回 False 由 send_msg 回退到完整流程。

        clear=False 时保留输入框已有内容、只把 text 追加进去（群 @ 选完
        成员后输入框里已有 @ 标记/芯片，再 Ctrl+A 全选删除会把标记清掉）。
        """
        # 分步调用无法跨调用持续核对目标和草稿，后台只允许整次 send_msg。
        if WxParam.BACKGROUND_SEND:
            return False
        # 记下待发文本，交给随后的 click_send 在回车前回读比对
        self._pending_text = text
        if fast and box:
            if self.focus_input(box):
                if self.set_clipboard(text) is False:   # 只认显式 False，兼容返回 None 的旧覆盖
                    return False
                if clear:
                    self._input.key(VK_A, ctrl=True)
                    self._input.key(VK_DELETE)
                self._input.key(VK_V, ctrl=True)
                time.sleep(0.35)
                if self._input_box_has_text(box):
                    return True
            return False
        box = None
        for attempt in range(1, 7):
            box = self.get_input_box()
            if not box:
                wxlog.debug(f'未探测到输入框（attempt={attempt}），重试')
                time.sleep(0.5)
                continue
            if not self.focus_input(box):
                time.sleep(0.3)
                continue
            if self.set_clipboard(text) is False:
                wxlog.debug(f'剪贴板写入失败（attempt={attempt}），重试')
                time.sleep(0.4)
                continue
            if clear:
                self._input.key(VK_A, ctrl=True)   # 清空既有内容
                self._input.key(VK_DELETE)
            self._input.key(VK_V, ctrl=True)
            time.sleep(0.8)
            if self._input_box_has_text():
                self._last_input_box = box
                wxlog.debug(f'输入文字（剪贴板粘贴）成功，attempt={attempt}')
                return True
            wxlog.debug(f'剪贴板粘贴未确认（attempt={attempt}），重试')
            time.sleep(0.3)
        # 尝试 2：中文输入法拼音（逐字）
        wxlog.debug('剪贴板粘贴多次未生效，尝试拼音组合输入')
        self.focus_input(box)
        if clear:
            self._input.key(VK_A, ctrl=True)
            self._input.key(VK_DELETE)
        self._input.type_pinyin(self._to_pinyin(text))
        self._input.key(VK_RETURN)   # 提交候选
        time.sleep(0.8)
        return self._input_box_has_text()

    def _input_text_keep_mention(self, text: str) -> bool:
        """在已有「@昵称」标记的输入框里**追加**正文，不清空既有内容。

        选中群成员后输入框里已经有 @ 标记，走普通 input_text 会被开头的
        Ctrl+A 全选删除一起清掉，@ 就丢了（issue #90）。
        """
        self._pending_text = text
        for attempt in range(1, 4):
            box = self.get_input_box()
            if not box:
                time.sleep(0.4)
                continue
            if not self.focus_input(box):
                time.sleep(0.3)
                continue
            if self.set_clipboard(text) is False:
                time.sleep(0.4)
                continue
            # 光标移到末尾再粘贴，不动既有内容
            self._input.key(VK_END)
            self._input.key(VK_V, ctrl=True)
            time.sleep(0.6)
            if self._input_box_has_text(box):
                self._last_input_box = box
                return True
            time.sleep(0.3)
        return False

    @staticmethod
    def _to_pinyin(text: str) -> str:
        """极简中文 → 拼音映射（仅内置少量常用词，供回退路径使用）。

        正式方案建议接入 ``pypinyin``（pip install pypinyin）。
        """
        table = {
            '测试': 'ceshi', '你好': 'nihao', '你好世界': 'nihaoshijie',
            '你好，世界': 'nihaoshijie', '消息': 'xiaoxi', '发送': 'fasong',
            '自动化': 'zidonghua', '成功': 'chenggong', '文件': 'wenjian',
            '文件传输助手': 'wenjianchuanshuzhushou',
        }
        if text in table:
            return table[text]
        try:
            import pypinyin
            return ''.join(pypinyin.lazy_pinyin(text))
        except ImportError:
            return ''.join(ch for ch in text if '\u4e00' <= ch <= '\u9fff') or text

    def _input_box_has_text(self, box=None) -> bool:
        """检测输入框文本区是否有深色像素（文字/光标），确认输入生效。

        box 可传入已探测好的输入框，避免连续发送时重复探测。

        阈值收紧到 sum<450：空输入框的浅灰占位符约为 (200,200,200) 即
        600，避免把占位符误判为未发送的文字导致消息重复发送。
        """
        if box is None:
            box = self.get_input_box()
        if not box:
            return False
        x0, y0, x1, y1 = box
        # UIA 返回的是编辑控件本身；不能越过它把工具栏图标算成残留文字。
        rel = (x0 + 20, y0 + 10, x1 - 20, min(y1, y0 + 200))
        if rel[0] >= rel[2] or rel[1] >= rel[3]:
            return False
        img = self._grab_screen(self._rel_to_screen(rel))
        px = img.load()
        dark = sum(1 for y in range(0, img.size[1], 2) for x in range(0, img.size[0], 2)
                   if sum(px[x, y]) < 450)
        return dark > 20

    # ------------------------------------------------------------------
    # 发送
    # ------------------------------------------------------------------
    def _read_input_value(self) -> Optional[str]:
        """用 UIA 读当前输入框的值；UIA 不可用、控件缺失或不暴露值时返回 None。"""
        uia = self._get_uia()
        if uia is None:
            return None
        try:
            ctrl = uia._chat_input()
            if ctrl is None:
                return None
            return uia._read_edit_value(ctrl)
        except Exception as e:
            wxlog.debug(f'读取输入框内容失败：{type(e).__name__}')
            return None

    @staticmethod
    def _strict_readback_requested(strict_readback: Optional[bool]) -> bool:
        if strict_readback is None:
            return bool(getattr(WxParam, 'SEND_STRICT_READBACK', False))
        return bool(strict_readback)

    def _pending_text_ok(self, text: Optional[str],
                         strict_readback: Optional[bool] = None) -> bool:
        """回车前用 UIA 回读输入框，确认里面就是我们要发的那段文字。

        OCR 路径原先只判断「框里有没有深色像素」，那拦不住两种事故：粘贴整个
        落空（焦点没落到输入框，回车等于空发）和框里残留上一轮的内容。这里复用
        UIA 驱动的相似度判据（``WxParam.SEND_CONTENT_RATIO``）。

        普通模式任何探测不到的情形都**放行**（旧行为）；严格模式要求输入框
        可读且归一化后完全一致，读不到/控件缺失/探测异常都不回车。
        """
        strict = self._strict_readback_requested(strict_readback)
        if text is None:
            return True
        if not text and not strict:
            return True
        uia = self._get_uia()
        if uia is None:
            if strict:
                wxlog.warning(
                    '回车前严格回读无法执行（原因=uia_unavailable，期望长度=%d），不发送',
                    len(text))
                return False
            return True
        try:
            ctrl = uia._chat_input()
            if ctrl is None:
                if strict:
                    wxlog.warning(
                        '回车前严格回读无法执行（原因=input_unavailable，期望长度=%d），不发送',
                        len(text))
                    return False
                return True
            check = None
            if callable(getattr(type(uia), '_paste_check', None)):
                check = uia._paste_check(ctrl, text, strict=strict)
            if check is not None:
                ok = check.ok
                reason = check.reason
                want_len = check.want_len
                got_len = check.got_len
                score = check.score
            else:
                if strict:
                    ok, got, score = uia._paste_landed(ctrl, text, strict=True)
                else:
                    ok, got, score = uia._paste_landed(ctrl, text)
                reason = 'ok' if ok else ('unreadable' if got is None else
                                          ('empty' if not got else 'mismatch'))
                want_len = len(text or '')
                got_len = -1 if got is None else len(got)
        except Exception as e:
            wxlog.debug(f'回车前回读失败（严格={strict}）：{type(e).__name__}')
            if strict:
                wxlog.warning(
                    '回车前严格回读失败（原因=probe_error，期望长度=%d），不发送',
                    len(text))
                return False
            return True
        # 只在内容确实不符时告警，不回显输入框正文（issue #90）
        if not ok:
            # 结构化诊断，不输出读回的正文（可能是输入框里的隐私草稿）。
            wxlog.warning(
                '回车前内容校验未通过（原因=%s，严格=%s，期望长度=%d，读回长度=%d，'
                '相似度=%.2f），不发送',
                reason, strict, want_len, got_len, score)
            return False
        return True

    def click_send(self, fast: bool = False,
                   strict_readback: Optional[bool] = None) -> bool:
        """只提交一次发送，再等待输入框清空。

        False 既可能是发送前检查失败，也可能是回车已投递但未确认清空。
        _send_attempted 区分两者，后者不得由调用方重新输入或提交。
        """
        if WxParam.BACKGROUND_SEND:
            return False
        self._send_attempted = False
        pending = getattr(self, '_pending_text', None)
        self._pending_text = None
        if not self._pending_text_ok(pending, strict_readback=strict_readback):
            return False
        box = getattr(self, '_last_input_box', None)
        if not self._input_box_has_text(box):
            wxlog.debug('发送前输入框无文字，跳过空发')
            return False
        rhythm.gate('send')
        self._send_attempted = True
        self._input.key(VK_RETURN)
        # 清空可能延迟；只轮询，不因像素误判再次按回车或点发送。
        for attempt in range(1 if fast else 3):
            rhythm.nap(0.5 if fast or attempt else 1.0)
            if not self._input_box_has_text(box):
                return True
        return False

    def _send_by_panel(self, who, verify, *, text=None, path=None, uia=None,
                       members=(), quote=None):
        """显式后台模式不经过会置前窗口的 _get_uia/ensure_visible。"""
        from .uia_driver import WeChatUIA
        from ._uia_send import send

        background = WxParam.BACKGROUND_SEND
        if background:
            uia = self._background_driver()
            if uia is None:
                return WxResponse.failure('绑定的微信进程已变化')
        elif not isinstance(uia, WeChatUIA) or getattr(uia, '_win', None) is None:
            return None

        mark = None

        def before_send(target):
            nonlocal mark
            mark = self._send_watermark(who or target)

        sent = send(uia, who, text=text, path=path, members=members, quote=quote, background=background,
                    before_send=before_send if verify else None)
        if sent is None:
            return None
        self._send_attempted = uia._send_attempted
        data = {'path': path} if path else {'content': text}
        if members:
            data['member'] = members[0] if len(members) == 1 else members
        if not sent:
            return WxResponse.failure(uia._send_error, data=data)
        if verify:
            landed = False
            if mark is not None:
                if path:
                    landed = self._verify_attachment_sent(path, who, mark)
                elif members or quote is not None:
                    landed = self._wait_landed(text or '@' + members[0], who, mark, mode='contains')
                else:
                    landed = self._wait_landed(text, who, mark)
            if not landed:
                return WxResponse.failure('消息已提交，但数据库未确认，不再自动重试', data=data)
        return WxResponse.success('消息已发送并确认' if verify else '消息已提交，输入框已清空',
                                  data=data)

    def send_msg(self, text: str, who: Optional[str] = None,
                 verify: bool = False,
                 strict_readback: Optional[bool] = None) -> WxResponse:
        """发送一条文本消息。

        Args:
            text: 消息内容
            who: 目标会话名称（默认发送到当前打开的会话）
            verify: 是否用数据库读取器回读确认发送成功
            strict_readback: 可选严格回读；False/True 覆盖
                ``WxParam.SEND_STRICT_READBACK``，None 用该全局设置

        Returns:
            WxResponse

        打开会话和输入阶段允许在 75s 内重试；提交发送后只等待确认，
        结果不确定时明确失败，不重新投递同一条消息。
        """
        uia = None if WxParam.BACKGROUND_SEND else self._get_uia()
        response = self._send_by_panel(who, verify, text=text, uia=uia)
        if response is not None:
            return response
        strict = self._strict_readback_requested(strict_readback)
        send_kw = ({} if strict_readback is None
                   else {'strict_readback': strict_readback})
        uia = self._get_uia()
        kind = self._window_kind(uia)
        if kind == 'history':
            return WxResponse.failure('聊天记录窗口不支持发送消息，请绑定聊天窗口')
        if kind == 'chat':
            if uia is None:
                return WxResponse.failure('独立聊天窗口 UIA 暂不可用，未尝试坐标回退')
            if who and not uia.open_chat(who):
                return WxResponse.failure('目标与绑定的独立聊天窗口不一致')
        # 快速路径：连续发送同一会话（如分段回复）时，复用已探测的输入框，
        # 发送前失败才回退完整流程；投递回车后无法确认时禁止重新发送。
        if (kind != 'chat' and not verify and who
                and who == getattr(self, '_current_chat', None)
                and getattr(self, '_last_input_box', None) is not None
                and self.input_text(text, box=self._last_input_box, fast=True)):
            if self.click_send(fast=True, **send_kw):
                return WxResponse.success(f'消息已发送：{text}', data={'content': text})
            if self._send_attempted:
                return WxResponse.failure('已尝试发送但结果未确认，为避免重复发送不再自动重试',
                                          data={'content': text})
            if strict:
                return WxResponse.failure(
                    '严格回读未通过，未发送（已停止重试，避免清除未确认的草稿）',
                    data={'content': text, 'attempted': False})
        # 水位必须在提交发送之前拍：一旦发出去，DB 顶部就已经包含新行了。
        mark = self._send_watermark(who) if verify else None
        # UIA 路径：热激活后可直接输入+回车发送，无 OCR 抖动，最快。
        if uia is not None:
            already = (not who) or uia.current_chat() == who
            if already or uia.open_chat(who):
                if strict_readback is None:
                    sent = uia.send_text(text)
                else:
                    sent = uia.send_text(text, strict_readback=strict_readback)
                if not sent and isinstance(getattr(uia, '_send_error', None), str) and uia._send_error:
                    return WxResponse.failure(uia._send_error, data={'content': text})
                if strict and not sent and not getattr(uia, '_send_attempted', False):
                    # 严格回读失败后不再 back_to_chat_tab 重试或降级 OCR：
                    # 两条路都会先 Ctrl+A+Delete，把严格模式刚保留的草稿清掉。
                    return WxResponse.failure(
                        '严格回读未通过，未发送（已停止重试，避免清除未确认的草稿）',
                        data={'content': text, 'attempted': False})
                if (kind != 'chat' and not sent
                        and not getattr(uia, '_send_attempted', False) and already):
                    # current_chat 读的是常驻控件：主窗切到朋友圈页以后，它照样
                    # 返回同一个会话名，于是 open_chat（内含 back_to_chat_tab）被
                    # 整个跳过，send_text 在没有输入框的页面上直接失败——表现就是
                    # 后面的「多次重试未完成」，看不出界面其实停在朋友圈。这里补点
                    # 一次「微信」栏再发；只在第一次失败时做一次，不循环。
                    if strict_readback is None:
                        retried = uia.back_to_chat_tab() and uia.send_text(text)
                    else:
                        retried = (uia.back_to_chat_tab()
                                   and uia.send_text(text, strict_readback=strict_readback))
                    if retried:
                        sent = True
                if not sent and getattr(uia, '_send_attempted', False):
                    return WxResponse.failure('已尝试发送但结果未确认，为避免重复发送不再自动重试',
                                              data={'content': text})
                if sent:
                    if not verify:
                        return WxResponse.success(f'消息已发送：{text}', data={'content': text})
                    if mark is not None and self._wait_landed(text, who, mark):
                        return WxResponse.success(f'消息已发送并确认：{text}', data={'content': text})
                    return WxResponse.failure(
                        '消息已操作发送，但数据库未确认（等了 %gs）'
                        % WxParam.DB_VERIFY_TIMEOUT, data={'content': text})
            if getattr(uia, '_selection_blocked', False) is True:
                return WxResponse.failure('目标会话不明确，未尝试坐标回退')
        if kind == 'chat':
            return WxResponse.failure('独立聊天窗口 UIA 发送失败，未尝试坐标回退',
                                      data={'content': text})
        if not self.ensure_visible():
            return WxResponse.failure('微信窗口不可见（可能锁屏/会话断开）')
        self._last_input_box = None
        deadline = time.time() + 75
        # 记录最后一次卡在哪一步：以前三种失败都收敛成同一句「多次重试未完成」，
        # 使用者只能看到「输入框检测失败」，猜不到界面其实停在朋友圈/通讯录。
        stuck = '超过 75s 总时限'
        for attempt in range(3):
            if who:
                if time.time() > deadline:
                    break
                # 会话复用：目标仍是当前已打开会话时跳过 open_chat（每次
                # open_chat 都重扫侧栏/点击，是逐条发送的主要耗时点）
                if not (who == getattr(self, '_current_chat', None)
                        and self._chat_is_open(who)):
                    if not self.open_chat(who):
                        stuck = '会话没打开（侧栏/搜索都没命中，或界面不在聊天页）'
                        wxlog.debug(f'open_chat 未确认（attempt={attempt}），重试')
                        continue
                    self._current_chat = who
                    time.sleep(0.8)   # 等右侧面板/输入框渲染稳定，避免探测误判
            if time.time() > deadline:
                break
            if not self.input_text(text):
                stuck = '输入框没定位到（主窗可能不在聊天页）'
                wxlog.debug(f'输入文字失败（attempt={attempt}），重试')
                continue
            if not self.click_send(**send_kw):
                if self._send_attempted:
                    return WxResponse.failure('已尝试发送但结果未确认，为避免重复发送不再自动重试',
                                              data={'content': text})
                if strict:
                    return WxResponse.failure(
                        '严格回读未通过，未发送（已停止重试，避免清除未确认的草稿）',
                        data={'content': text, 'attempted': False})
                stuck = '发送点击没生效（输入框没清空）'
                wxlog.debug(f'点击发送未确认清空输入框（attempt={attempt}），重试')
                continue
            if not verify:
                return WxResponse.success(f'消息已发送：{text}', data={'content': text})
            if mark is not None and self._wait_landed(text, who, mark):
                return WxResponse.success(f'消息已发送并确认：{text}', data={'content': text})
            return WxResponse.failure(
                '消息已操作发送，但数据库未确认（等了 %gs）'
                % WxParam.DB_VERIFY_TIMEOUT, data={'content': text})
        return WxResponse.failure('发送失败：多次重试未完成（最后一次卡在：%s%s）'
                                  % (stuck,
                                     '' if uia is not None
                                     else '；UIA 没起来，全程走的 OCR'))

    def _get_db(self):
        """回读库跟随窗口进程持有的账号，不能用目录新旧时间猜归属。"""
        import psutil
        from wechatauto.db import WeChatDB, auto_detect_db_dir

        pid = self._get_pid(self.main_hwnd)
        if not pid or pid != self.pid:
            self._cached_db = None
            self._cached_db_key = None
            raise RuntimeError('微信窗口进程已失效或变化，请重新绑定窗口')
        db_dir = auto_detect_db_dir()
        if not db_dir:
            raise RuntimeError('未找到微信数据库目录，无法确认窗口账号')
        root = Path(db_dir).resolve()
        accounts = set()
        try:
            opened = psutil.Process(pid).open_files()
        except (psutil.Error, OSError) as exc:
            # 枚举失败后归属不再可信；清掉旧库，待下次重新确认账号。
            self._cached_db = None
            self._cached_db_key = None
            raise RuntimeError('无法唯一确认微信窗口的数据库账号，不使用自动选择的其他账号') from exc
        # 每次校验重新确认归属：同一进程退出重登后，不能复用旧账号缓存。
        for item in opened:
            try:
                parts = Path(item.path).resolve().relative_to(root).parts
            except ValueError:
                continue
            if (len(parts) >= 3 and parts[1].lower() == 'db_storage'
                    and (root/parts[0]/'db_storage').is_dir()):
                accounts.add(parts[0])
        if len(accounts) != 1:
            raise RuntimeError('无法唯一确认微信窗口的数据库账号，不使用自动选择的其他账号')
        account = accounts.pop()
        key = (self.main_hwnd, pid, str(root), account)
        if getattr(self, '_cached_db_key', None) != key:
            self._cached_db = None
            self._cached_db_key = None
            db = WeChatDB(db_dir=str(root), account=account)
            if db.account != account:
                raise RuntimeError('数据库读取器切换了账号，与微信窗口归属不一致')
            self._cached_db = db
            self._cached_db_key = key
        return self._cached_db

    def _verify_usernames(self, who: Optional[str]) -> List[str]:
        """把 ``who`` 解析成候选 username 列表（消息表按 username 键）。

        通讯录搜索是模糊查询。只接受原生账号或唯一完整名称，不拿相似会话当回执。
        """
        try:
            db = self._get_db()
            if not who:
                return [db.get_self_info()['username']]
            if who in ('filehelper', '文件传输助手', 'File Transfer'):
                return ['filehelper']
            hits = [h for h in db.search_contact(who) if h.get('username')]
            if not hits or any(h['username'] == who for h in hits):
                return [who]
            exact = {h['username'] for h in hits
                     if who in (h.get('remark'), h.get('nick_name'), h.get('alias'))}
            if len(hits) == 1 and not {'remark', 'nick_name', 'alias'}.intersection(hits[0]):
                return [hits[0]['username']]
            return list(exact) if len(exact) == 1 else []
        except Exception as e:
            _log_swallowed('发送校验解析会话', e)
            return []

    def _send_watermark(self, who: Optional[str]) -> Optional[dict]:
        """发送**前**拍一个落库水位，交给 :meth:`_verify_sent` 当门槛。

        没有水位时「最近几条里有一条含目标文本」会被旧消息满足：同一段话昨天
        发过、今天这次其实没发出去，校验照样返回成功。取顶部若干行的
        ``(sort_seq, local_id)`` 身份集合 + 最大 sort_seq：真实 sort_seq 大量
        并列（同会话实测最多 8 行同值），只比 ``>`` 会把刚发出去那条判成旧消息，
        所以并列时再按身份排除。空会话有零水位，读取失败或同名无法定位时
        返回 None，调用方不能把没有水位的历史消息当成本次回执。
        """
        try:
            db = self._get_db()
            for uname in self._verify_usernames(who):
                rows = db.get_messages(uname, limit=_RECEIPT_ROWS)
                if rows is not None:
                    return {
                        'username': uname,
                        'seq': max((int(r.get('sort_seq') or 0) for r in rows), default=0),
                        'ids': {(int(r.get('sort_seq') or 0),
                                 int(r.get('local_id') or 0)) for r in rows},
                    }
        except Exception as e:
            _log_swallowed('发送水位读取', e)
        return None

    def _wait_landed(self, text: str, who: Optional[str],
                     after: Optional[dict] = None, mode: str = 'exact') -> bool:
        """回读确认落库；一次没读到就按 ``WxParam.DB_VERIFY_INTERVAL`` 轮询到上限。

        微信写库是异步的，「读到第一下没有」不等于「没发出去」。间隔和上限都是
        可调项（默认 1 秒一次、最多 8 秒，就是原来写死的那两个数）；把上限设成
        0 就退化成「只读一次」。每读一次都要走一遍解密+查询，所以间隔不是越小越好。
        """
        gap = max(0.01, float(WxParam.DB_VERIFY_INTERVAL))
        until = time.time() + max(0.0, float(WxParam.DB_VERIFY_TIMEOUT))
        while True:
            if self._verify_sent(text, who, mode=mode, after=after):
                return True
            left = until - time.time()
            if left <= 0:
                return False
            time.sleep(min(gap, left))

    def _verify_sent(self, text: str, who: Optional[str], mode: str = 'exact',
                     after: Optional[dict] = None) -> bool:
        """回读数据库确认这条消息真的发出去了。

        Args:
            text: 期望的正文
            who: 目标会话（空=当前会话按「自己」解析，与旧行为一致）
            mode: ``exact`` 正文逐字相等（普通文本）；``contains`` 包含匹配
                （引用/回复/@ 的正文会被微信包进 XML 或加前缀，只能包含匹配）
            after: 发送前 :meth:`_send_watermark` 拍的水位，只认比它新的行

        普通文本为什么不能是子串匹配：输入框里留着草稿时，粘贴会接在草稿后面，
        实际发出去的是「校准wechatauto 部署自检 OK」这类拼接正文——库里查得到、
        内容却是错的，子串匹配照样返回成功。逐字相等才拦得住。
        """
        if not text:
            return False
        try:
            db = self._get_db()
            marked = (after or {}).get('username')
            own = db.get_self_info()['username']
            names = [marked] if marked else self._verify_usernames(who)
            for uname in names:
                for m in db.get_messages(uname, limit=_RECEIPT_ROWS):
                    seq = int(m.get('sort_seq') or 0)
                    if after:
                        if seq < after['seq']:
                            continue   # 比水位旧的一定不是这次发的
                        if (seq, int(m.get('local_id') or 0)) in after['ids']:
                            continue
                    # 本地序号只在对应分片内有意义，跨分片必须比较解析后的账号。
                    sender = m.get('sender_username') or db.sender_username(
                        m.get('shard', ''), m.get('sender_id'))
                    if not own or sender != own:
                        continue
                    content = m.get('content') or ''
                    if content == text if mode == 'exact' else text in content:
                        return True
        except Exception as e:
            _log_swallowed('发送回读校验', e)
        return False

    # ------------------------------------------------------------------
    # 文件 / 图片发送（剪贴板 CF_HDROP + Ctrl+V）
    # ------------------------------------------------------------------
    @staticmethod
    def copy_files_to_clipboard(paths: List[str]) -> bool:
        """把本地文件以 CF_HDROP 格式写入剪贴板，供微信粘贴为附件/图片。

        相比走「+ 菜单 → 文件对话框」，该路线不依赖自绘界面图标定位，
        兼容性最好：在聊天输入框 Ctrl+V 后，微信会把文件/图片插入草稿。
        """
        paths = [os.path.abspath(p) for p in paths]
        if not paths:
            return False
        class DROPFILES(ctypes.Structure):
            _fields_ = [
                ("pFiles", ctypes.c_uint),
                ("pt_x", ctypes.c_long),
                ("pt_y", ctypes.c_long),
                ("fNC", ctypes.c_int),
                ("fWide", ctypes.c_int),
            ]
        u32 = ctypes.windll.user32
        k32 = ctypes.windll.kernel32
        u32.OpenClipboard.argtypes = [ctypes.c_void_p]
        u32.SetClipboardData.argtypes = [ctypes.c_uint, ctypes.c_void_p]
        k32.GlobalAlloc.restype = ctypes.c_void_p
        k32.GlobalAlloc.argtypes = [ctypes.c_uint, ctypes.c_size_t]
        k32.GlobalLock.restype = ctypes.c_void_p
        k32.GlobalLock.argtypes = [ctypes.c_void_p]
        k32.GlobalUnlock.argtypes = [ctypes.c_void_p]
        CF_HDROP = 15
        try:
            if not u32.OpenClipboard(None):
                return False
            u32.EmptyClipboard()
            df = DROPFILES()
            df.pFiles = ctypes.sizeof(DROPFILES)
            df.fWide = 1
            raw = (ctypes.string_at(ctypes.byref(df), ctypes.sizeof(DROPFILES))
                   + ("\0".join(paths) + "\0").encode("utf-16-le") + b"\0\0")
            h = k32.GlobalAlloc(0x0042, len(raw))
            if not h:
                u32.CloseClipboard()
                return False
            dst = k32.GlobalLock(h)
            ctypes.memmove(dst, raw, len(raw))
            k32.GlobalUnlock(h)
            u32.SetClipboardData(CF_HDROP, h)
            u32.CloseClipboard()
            return True
        except Exception as e:
            wxlog.debug(f'写入 CF_HDROP 剪贴板失败：{e}')
            return False

    def _paste_attachment_and_send(self, path: str,
                                   box: Optional[Tuple[int, int, int, int]] = None) -> bool:
        """聚焦输入框 → 粘贴文件 → 检测草稿就绪 → 回车发送。

        4.2.0 起真键盘 Ctrl+V 不再进入输入框（SetFocus 后硬件键盘焦点
        不落在控件上），粘贴改走 UIA SendKeys（控件级投递，不吃前台）；
        草稿判据用输入框 Value 读回 U+FFFC（对象替换符），替代旧的
        彩色像素扫描——4.2.0 里那条扫描带会盖住聊天区彩色气泡恒报 True。
        UIA 不可用时退回旧的真键盘路径（4.1.x 仍然有效）。

        box 可传入已探测好的输入框（连续发送附件时复用，避免重复探测）。
        """
        if WxParam.BACKGROUND_SEND:
            return False
        if not os.path.isfile(path):
            wxlog.debug(f'文件不存在：{path}')
            return False
        edit = self._uia_edit_control()
        if edit is not None:
            return self._paste_attachment_and_send_uia(edit, path)
        is_image = path.lower().endswith(('.png', '.jpg', '.jpeg', '.gif', '.bmp', '.webp'))
        if box is None:
            box = self.get_input_box()
        wxlog.debug(f'粘贴前输入框探测：{box}')
        for attempt in range(3):
            if not self.focus_input(box):
                return False
            if not self.copy_files_to_clipboard([path]):
                return False
            time.sleep(0.3)
            self._input.key(VK_A, ctrl=True)
            self._input.key(VK_DELETE)
            self._input.key(VK_V, ctrl=True)
            if is_image:
                draft_ok = self._input_box_has_color_draft(box, wait=6.0)
                wxlog.debug(f'粘贴尝试 {attempt + 1} 草稿检测：{draft_ok}')
                if draft_ok:
                    break
            else:
                time.sleep(2.0)
                break
        else:
            wxlog.debug('多次粘贴仍未检测到图片草稿，仍尝试回车')
        rhythm.gate('send-file')
        self._input.key(VK_RETURN)
        rhythm.nap(1.5)
        return True

    def _uia_edit_control(self):
        """拿当前会话输入框的 UIA 控件；多开窗口不匹配或树不可用时 None。"""
        try:
            uia = self._get_uia()
            if uia is None or uia._win is None:
                return None
            if int(uia._win.NativeWindowHandle) != self.main_hwnd:
                return None
            return uia._chat_input()
        except Exception as exc:
            wxlog.debug('读取输入框控件失败：%s', exc)
            return None

    def _paste_attachment_and_send_uia(self, edit, path: str) -> bool:
        """旧版界面的前台 UIA 附件路径。"""
        if WxParam.BACKGROUND_SEND:
            return False
        if not self.copy_files_to_clipboard([path]):
            return False
        time.sleep(0.3)
        try:
            edit.SetFocus()
            edit.SendKeys('{Ctrl}a{Delete}', waitTime=0.1)
            for attempt in range(3):
                edit.SendKeys('{Ctrl}v', waitTime=0.1)
                draft_ok = self._uia_has_draft(edit, wait=4.0)
                wxlog.debug(f'UIA 粘贴尝试 {attempt + 1} 草稿检测：{draft_ok}')
                if draft_ok:
                    break
            else:
                wxlog.warning('UIA 粘贴 3 次仍未检测到附件草稿，不回车')
                return False
        except Exception as exc:
            wxlog.debug('UIA 粘贴投递失败：%s', exc)
            return False
        rhythm.gate('send-file')
        edit.SendKeys('{Enter}', waitTime=0.1)
        rhythm.nap(1.5)
        return True

    def _uia_has_draft(self, edit, wait: float = 4.0) -> bool:
        """轮询输入框 Value 是否出现附件草稿标记 U+FFFC（对象替换符）。

        微信把粘贴的图片/文件作为内嵌对象塞进编辑框，文本层表现为一个
        U+FFFC；空框读回 ''。控件不暴露 Value 时返回 True（不误拦）。
        """
        deadline = time.time() + wait
        last = None
        while time.time() < deadline:
            try:
                val = edit.GetValuePattern().Value
                last = val
                if val and '\ufffc' in val:
                    return True
            except Exception:
                return True
            time.sleep(0.3)
        wxlog.debug(f'草稿检测失败：value={last!r}')
        return False

    def _input_box_has_color_draft(self, box: Optional[Tuple[int, int, int, int]] = None,
                                   wait: float = 8.0) -> bool:
        """轮询输入框区域是否存在彩色像素（图片缩略图草稿已渲染）。

        图片粘贴后输入框会向上扩展容纳缩略图，因此扫描区域向上多
        覆盖一段（y0-150），避免草稿出现在探测基线之上而漏检。
        """
        if box is None:
            box = self.get_input_box()
        if not box:
            return False
        x0, y0, x1, y1 = box
        scan_y0 = max(100, y0 - 150)
        scan_y1 = min(self.render_h - 15, y1 + 80)
        rel = (x0 + 10, scan_y0, x1 - 10, scan_y1)
        screen_rect = self._rel_to_screen(rel)
        deadline = time.time() + wait
        last_colored = 0
        while time.time() < deadline:
            try:
                img = self._grab_screen(screen_rect)
                px = img.load()
                colored = 0
                for yy in range(0, img.size[1], 4):
                    for xx in range(0, img.size[0], 4):
                        r, g, b = px[xx, yy][:3]
                        if abs(r - g) > 20 or abs(g - b) > 20 or abs(r - b) > 20:
                            colored += 1
                last_colored = colored
                if colored > 30:
                    return True
            except Exception:
                pass
            time.sleep(0.3)
        wxlog.debug(f'草稿检测失败：box={box} rel={rel} colored={last_colored}')
        return False

    def _open_chat_and_settle(self, who: str) -> bool:
        """打开会话并等待切换动画完成，返回输入框是否可探测。

        会话消息区若正显示大图，输入框探测会失败（返回 None）。
        重复点击会话会改变消息区滚动状态，重试直到探测成功。
        """
        for _ in range(5):
            if not self.open_chat(who):
                return False
            time.sleep(1.2)
            if self.get_input_box():
                return True
            wxlog.debug(f'打开会话后未检测到输入框，重试 open_chat({who})')
        return False

    def send_file(self, path: str, who: Optional[str] = None,
                  verify: bool = False) -> WxResponse:
        """发送本地文件（剪贴板粘贴路线）。"""
        return self._send_attachment(path, who, verify, '文件')

    def _send_attachment(self, path, who, verify, label):
        if WxParam.BACKGROUND_SEND:
            return WxResponse.failure('后台模式仅发送文字，未粘贴附件。请在前台模式发送图片或文件')
        if not path or not os.path.isfile(path):
            return WxResponse.failure(f'{label}不存在')
        uia = self._get_uia()
        response = self._send_by_panel(who, verify, path=path, uia=uia)
        if response is not None:
            return response
        if self._window_kind(uia) in ('chat', 'history'):
            return WxResponse.failure('未确认独立聊天窗口的附件输入区，未尝试坐标回退')
        if not self.ensure_visible():
            return WxResponse.failure('微信窗口不可见（可能锁屏/会话断开）')
        # 会话复用：目标仍是当前已打开会话且输入框可探测时跳过 open_chat
        # （open_chat 重扫侧栏/点击是附件发送的主要耗时点）
        if who and not (who == getattr(self, '_current_chat', None)
                        and self.get_input_box()):
            if not self._open_chat_and_settle(who):
                return WxResponse.failure(f'无法打开会话：{who}')
            self._current_chat = who
        box = self.get_input_box()
        before_seq = self._send_watermark(who) if verify else None
        if not self._paste_attachment_and_send(path, box):
            return WxResponse.failure(f'{label}发送失败：{path}')
        if verify:
            ok = self._verify_attachment_sent(path, who, before_seq)
            return (WxResponse.success(f'{label}已发送并确认：{path}', data={'path': path})
                    if ok else WxResponse.failure(f'{label}已操作发送，但数据库未确认', data={'path': path}))
        return WxResponse.success(f'{label}已发送：{path}', data={'path': path})

    def send_image(self, path: str, who: Optional[str] = None,
                   verify: bool = False) -> WxResponse:
        """发送本地图片（剪贴板粘贴路线，微信自动作为图片消息插入）。"""
        return self._send_attachment(path, who, verify, '图片')

    def _verify_attachment_sent(self, path: str, who: Optional[str],
                                before_seq=0) -> bool:
        try:
            db = self._get_db()
            own = db.get_self_info()['username']
            mark = before_seq if isinstance(before_seq, dict) else None
            if not own or before_seq is None:
                return False
            if mark:
                who = mark['username']
            else:
                who = self._verify_usernames(who)[0]
            path = os.fsdecode(path)
            fname = os.path.basename(path)
            fname_bytes = fname.encode('utf-8')
            # 微信会自动重名文件为 名称(n).ext，匹配文件名主干
            stem = os.path.splitext(fname)[0]
            stem_bytes = stem.encode('utf-8')
            is_image = path.lower().endswith(('.png', '.jpg', '.jpeg', '.gif', '.bmp', '.webp'))
            expected = {'图片'} if is_image else {'文件/链接/卡片'}
            if path.lower().endswith('.gif'):
                expected.add('动画表情')
            # 微信发送后 DB 异步落库，文件消息落库更慢，轮询放宽到 10s
            deadline = time.time() + (6.0 if is_image else 10.0)
            while time.time() < deadline:
                # 4.2.2.13 的同一批消息可能共用 sort_seq，再按本地行号排除旧记录。
                rows = (db.get_messages(who, limit=_RECEIPT_ROWS) if mark else
                        db.get_new_messages(who, since_seq=before_seq, limit=_RECEIPT_ROWS))
                for m in rows:
                    seq = int(m.get('sort_seq') or 0)
                    if mark and (seq < mark['seq']
                                 or (seq, int(m.get('local_id') or 0)) in mark['ids']):
                        continue
                    sender = m.get('sender_username') or db.sender_username(
                        m.get('shard', ''), m.get('sender_id'))
                    if sender != own or m.get('type') not in expected:
                        continue
                    # 文件消息再做文件名匹配，图片消息仅凭类型+时序
                    if is_image:
                        return True
                    if fname in (m.get('content') or ''):
                        return True
                    row = db.get_message_row(who, m.get('local_id'))
                    if row and row.get('packed_info') and isinstance(row['packed_info'], bytes):
                        if fname_bytes in row['packed_info']:
                            return True
                        # 兼容重命名：主干匹配 + packed_info 内同一文件（主干名出现即可）
                        if stem_bytes in row['packed_info']:
                            return True
                time.sleep(0.5)
        except Exception as e:
            wxlog.debug(f'附件校验失败：{e}')
        return False

    # ------------------------------------------------------------------
    # 回复 / 引用
    # ------------------------------------------------------------------
    def _last_message_y(self) -> Optional[int]:
        """估算最近一条消息的位置（输入框上沿往上一点）。"""
        box = self.get_input_box()
        if not box:
            return None
        return max(100, box[1] - 80)

    def reply_msg(self, text: str, who: Optional[str] = None,
                  target_text: Optional[str] = None, verify: bool = False) -> WxResponse:
        """回复指定/最近一条消息，复用微信的「引用」发送流程。

        target_text 按可见原文唯一定位；找不到或有多个候选时不发送。
        省略时沿用最近消息定位，不提供按消息 ID 精确引用。
        """
        return self.quote_msg(text, who=who, target_text=target_text, verify=verify)

    def _locate_last_message_pt(self, y: int) -> Optional[Tuple[int, int]]:
        """OCR 实测最近一条消息的文本中心（横坐标实测而不是估算中心）。

        参照 previous 修复（原图下载/打开原图）：控件实际位置不能按
        消息区几何中心估算，必须用识别到的文本真实位置，否则自己消息
        气泡偏右时点击坐标会横向偏移。
        """
        band = (self.right_pane_left, max(80, y - 40),
                self.render_w, min(self.render_h, y + 40))
        items = self.ocr(band)
        best = None
        best_d = 1 << 30
        for t, x, yy, w, h in items:
            tt = (t or '').strip()
            if not tt:
                continue
            cy = yy + h // 2
            d = abs(cy - y)
            if d < best_d:
                best_d = d
                best = (x + w // 2, cy)
        return best

    def quote_msg(self, text: str, who: Optional[str] = None,
                  target_text: Optional[str] = None, verify: bool = False) -> WxResponse:
        """引用指定/最近一条消息（右键 → 菜单「引用」→ 输入 → 发送）。

        target_text 与 OCR 使用相同的空格处理；匹配多条时失败，避免引用错人。
        省略 target_text 时引用最近一条。
        """
        if WxParam.BACKGROUND_SEND:
            return WxResponse.failure('后台模式不打开引用菜单，请在前台模式发送')
        if (not isinstance(text, str) or not text.strip() or
                (target_text is not None and (not isinstance(target_text, str) or not target_text.strip()))):
            return WxResponse.failure('引用正文和指定的原文不能是空白')
        response = self._send_by_panel(who, verify, text=text, quote=target_text or '',
                                       uia=self._get_uia())
        if response is not None:
            return response
        # 引用消息落库的正文里还包着被引用那条，只能包含匹配；水位见 _send_watermark。
        mark = self._send_watermark(who) if verify else None
        if not self.ensure_visible():
            return WxResponse.failure('微信窗口不可见（可能锁屏/会话断开）')
        if who:
            if not self.open_chat(who):
                return WxResponse.failure(f'无法打开会话：{who}')
            time.sleep(0.8)
        box = self.get_input_box()
        if box is None:
            return WxResponse.failure('未检测到聊天输入框，无法确定消息扫描范围')
        msg_bottom = box[1]
        if target_text:
            items = self.ocr((self.right_pane_left, 100, self.render_w, msg_bottom))
            # ScreenOCR 会去掉 ASCII 空格，调用参数必须采用相同规则。
            target = target_text.replace(' ', '')
            if not target.strip():
                return WxResponse.failure('要引用的消息文字不能为空白')
            matches = [(x + w // 2, yy + h // 2) for t, x, yy, w, h in items
                       if target in t.replace(' ', '')]
            if not matches:
                return WxResponse.failure(f'未找到要引用的消息：{target_text}')
            if len(matches) != 1:
                return WxResponse.failure('多条可见文字匹配引用目标，无法唯一定位要引用的消息')
            pt = matches[0]
        else:
            # UIA 优先：最新消息行取真实控件矩形 + 像素重心（表情/贴纸/图片
            # 同样有行控件与像素）；OCR 方案在最后一条是表情时带内只剩上一行
            # 昵称，右键点空到气泡左上角（issue #49）。
            uia = self._get_uia()
            pos = None
            if (uia is not None and uia._win is not None
                    and int(uia._win.NativeWindowHandle) == self.main_hwnd):
                pos = uia._latest_message_point()
            if pos is not None:
                pt = (pos[0] - self.origin_x, pos[1] - self.origin_y)
            else:
                y = self._last_message_y()
                if y is None:
                    return WxResponse.failure('未检测到消息区域')
                hit = self._locate_last_message_pt(y)
                if hit is None:
                    return WxResponse.failure('未定位到最近一条消息')
                pt = hit
        # 右键点击目标消息，弹出操作菜单
        # 用 SendInput（而非 mouse_event）：微信渲染窗口对 mouse_event 的
        # 右键不响应，SendInput 可直接命中弹出菜单（原图那次的同类修复）。
        self._input.send_input_click(self.origin_x + pt[0], self.origin_y + pt[1], right=True)
        time.sleep(0.7)
        # OCR 可能把「引用」和相邻菜单行的坐标合并，优先复用真实菜单控件。
        uia = self._get_uia()
        item = None
        if uia is not None and uia._win is not None:
            if int(uia._win.NativeWindowHandle) == self.main_hwnd:
                item = uia._uia_find_menu_item('引用')
        if item is not None:
            if not uia._uia_click_menu_item(item):
                return WxResponse.failure('点击「引用」菜单项失败')
        else:
            menu = self.ocr((self.right_pane_left, max(80, pt[1] - 200), self.render_w, self.render_h))
            # 只接受菜单文字本身，正文中含「引用」不能当作菜单项。
            matches = [(x, yy, x + w, yy + h) for t, x, yy, w, h in menu if t.strip() == '引用']
            if len(matches) != 1:
                return WxResponse.failure('未唯一定位到「引用」菜单项')
            click_pt = rhythm.point(matches[0])
            self.wx_click(self.origin_x + click_pt[0], self.origin_y + click_pt[1])
        time.sleep(0.8)
        if not self.input_text(text):
            return WxResponse.failure('输入引用内容失败')
        if not self.click_send():
            if getattr(self, '_send_attempted', False):
                return WxResponse.failure(
                    '引用已尝试发送但结果未确认，为避免重复发送不再自动重试',
                    data={'content': text, 'attempted': True})
            return WxResponse.failure(
                '引用内容未通过发送前检查，未发送',
                data={'content': text, 'attempted': False})
        if verify:
            ok = mark is not None and self._wait_landed(text, who, mark, mode='contains')
            return (WxResponse.success(f'引用已发送并确认：{text}', data={'content': text})
                    if ok else WxResponse.failure('引用已操作发送，但数据库未确认', data={'content': text}))
        return WxResponse.success(f'引用已发送：{text}', data={'content': text})

    # ------------------------------------------------------------------
    # 艾特成员（群聊）
    # ------------------------------------------------------------------
    def at_member(self, member: Union[str, List[str]], text: str, who: Optional[str] = None,
                  verify: bool = False,
                  strict_readback: Optional[bool] = None) -> WxResponse:
        """在群聊中 @ 成员后追加发送 text。

        流程：输入框键入 '@' → 优先用 UIA 成员弹层（chat_mention_list）或
        OCR 定位成员并点击 → 输入正文（只追加，不再全选清空）→ 发送。
        打开目标会话失败立即停止；选中成员后核对 @ 标记确实插入，正文输入后
        再核对「@标记 + 正文」完整保留。提交结果按 click_send 的真实返回值
        区分「未提交」与「已尝试未确认」。支持多成员（走群聊输入面板）。
        """
        if WxParam.BACKGROUND_SEND:
            return WxResponse.failure('后台模式不打开群成员菜单，请在前台模式发送')
        names = member if isinstance(member, (list, tuple)) else [member]
        if not names or any(not isinstance(n, str) or not n.strip() for n in names):
            return WxResponse.failure('群成员名不能为空')
        names = list(dict.fromkeys(n.strip().removeprefix('@').strip() for n in names))
        if not all(names):
            return WxResponse.failure('群成员名不能为空')
        response = self._send_by_panel(who, verify, text=text, members=names,
                                       uia=self._get_uia())
        if response is not None:
            return response
        if len(names) != 1:
            return WxResponse.failure('多人 @ 需要可用的群聊输入面板')
        member = names[0]
        # @ 消息落库正文带有「@昵称」包装，只能包含匹配；水位见 _send_watermark。
        mark = self._send_watermark(who) if verify else None
        if not self.ensure_visible():
            return WxResponse.failure('微信窗口不可见（可能锁屏/会话断开）')
        if who:
            if not self.open_chat(who):
                return WxResponse.failure(f'无法打开会话：{who}')
            time.sleep(0.8)
        if not self.focus_input():
            return WxResponse.failure('输入框不可用')
        # 选完成员后正文只能追加（再全选会删掉 @ 标记），所以必须能确认
        # 输入框当前状态：读不到就无法验证 @/正文，有草稿则不清除、不混发。
        draft_before = self._read_input_value()
        if draft_before is None:
            wxlog.warning('at_member 无法回读输入框（原因=unreadable），未发送')
            return WxResponse.failure(
                '无法回读输入框，未能确认草稿与 @ 标记，未发送',
                data={'member': member, 'attempted': False})
        if draft_before:
            wxlog.warning(
                'at_member 输入框有未发送草稿（长度=%d），未发送', len(draft_before))
            return WxResponse.failure(
                '输入框有未发送草稿，为防混入或误清已中止',
                data={'member': member, 'attempted': False})
        self._input.type_unicode('@')
        time.sleep(0.9)
        from wechatauto.uia_driver import WeChatUIA
        uia = self._get_uia()
        pre_click_value = self._read_input_value()
        clicked = False
        if callable(getattr(type(uia), 'click_mention', None)):
            clicked = bool(uia.click_mention(member))
        if not clicked:
            box = self.get_input_box()
            popup = (self.right_pane_left,
                     max(80, (box[1] if box else int(self.render_h * 0.49)) - 500),
                     self.render_w, (box[1] if box else int(self.render_h * 0.77)))
            items = self.ocr(popup)
            target = None
            for t, x, yy, w, h in items:
                if member in t or t.startswith(member):
                    target = rhythm.point((x, yy, x + w, yy + h))
                    break
            if not target:
                return WxResponse.failure(f'未在成员列表中找到：{member}')
            self.wx_click(self.origin_x + target[0], self.origin_y + target[1])
        time.sleep(0.6)
        mention_prefix = self._read_input_value()
        if mention_prefix is None:
            wxlog.warning(
                'at_member 无法回读 @ 成员标记（原因=unreadable），未发送')
            return WxResponse.failure(
                '无法回读输入框，未能确认 @ 标记，未发送',
                data={'member': member, 'attempted': False})
        norm_after = WeChatUIA._compare_norm(mention_prefix)
        if (not norm_after or norm_after == '@'
                or (pre_click_value is not None
                    and norm_after == WeChatUIA._compare_norm(pre_click_value))):
            wxlog.warning(
                'at_member 选择成员后输入框仍是 @ 或未变化（原因=mention_not_inserted），未发送')
            return WxResponse.failure(
                '选择成员后输入框没有出现 @ 标记，未发送',
                data={'member': member, 'attempted': False})
        if text:
            if not self.input_text(text, clear=False):
                return WxResponse.failure('输入消息正文失败',
                                          data={'member': member, 'attempted': False})
            if mention_prefix is not None:
                current = self._read_input_value()
                want = WeChatUIA._compare_norm(mention_prefix + text)
                have = (WeChatUIA._compare_norm(current)
                        if current is not None else None)
                if have != want:
                    reason = ('unreadable' if have is None else
                              ('incomplete' if len(have) < len(want) else 'mismatch'))
                    wxlog.warning(
                        'at_member 输入正文后回读校验未通过（原因=%s，期望长度=%d，'
                        '读回长度=%d），不发送',
                        reason, len(want), -1 if have is None else len(have))
                    return WxResponse.failure(
                        '未能确认 @ 成员标记与正文完整保留，未发送',
                        data={'member': member, 'attempted': False})
                # 输入框里现在是「@标记 + 正文」，交给 click_send 按完整内容复核
                self._pending_text = mention_prefix + text
        else:
            self._pending_text = None
        send_kw = ({} if strict_readback is None
                   else {'strict_readback': strict_readback})
        if not self.click_send(**send_kw):
            if getattr(self, '_send_attempted', False):
                return WxResponse.failure(
                    '已尝试发送但结果未确认，为避免重复发送不再自动重试',
                    data={'member': member, 'content': text, 'attempted': True})
            return WxResponse.failure(
                '@成员消息未通过发送前检查，未发送',
                data={'member': member, 'content': text, 'attempted': False})
        if verify:
            ok = mark is not None and self._wait_landed(text, who, mark, mode='contains')
            return (WxResponse.success(f'@成员消息已发送并确认', data={'member': member, 'content': text})
                    if ok else WxResponse.failure('@消息已操作发送，但数据库未确认',
                                                  data={'member': member, 'attempted': True}))
        return WxResponse.success(f'@成员消息已发送', data={'member': member, 'content': text})


# ---------------------------------------------------------------------------
# 便捷入口
# ---------------------------------------------------------------------------

def quick_send(text: str, who: str = None, verify: bool = False) -> WxResponse:
    """一行式发送消息。

    >>> from wechatauto.guia import quick_send
    >>> quick_send('你好', '文件传输助手')
    """
    wx = WeChatGUI()
    return wx.send_msg(text, who, verify)


def quick_send_file(path: str, who: str = None, verify: bool = False) -> WxResponse:
    """一行式发送文件。"""
    wx = WeChatGUI()
    return wx.send_file(path, who, verify)


def quick_send_image(path: str, who: str = None, verify: bool = False) -> WxResponse:
    """一行式发送图片。"""
    wx = WeChatGUI()
    return wx.send_image(path, who, verify)


def quick_reply(text: str, who: str = None, verify: bool = False) -> WxResponse:
    """一行式回复最近一条消息。"""
    wx = WeChatGUI()
    return wx.reply_msg(text, who, verify=verify)


def quick_quote(text: str, who: str = None, target_text: str = None,
                verify: bool = False) -> WxResponse:
    """一行式引用消息并发送。

    >>> from wechatauto.guia import quick_quote
    >>> quick_quote('收到', '文件传输助手', target_text='要引用的原文')
    """
    wx = WeChatGUI()
    return wx.quote_msg(text, who, target_text=target_text, verify=verify)
