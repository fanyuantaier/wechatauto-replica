"""WxParam.ENABLE_HOT_ACTIVATE 总闸的离线回归；不连接真实微信、不写任何进程内存。"""
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wechatauto import accessibility
from wechatauto.accessibility import AccessibilityGate, hot_activate_enabled
from wechatauto.param import WxParam
from wechatauto.uia_driver import WeChatUIA


def _cold_uia():
    """未物化的 UIA 壳：任何热激活/窗口枚举调用都会直接暴露出来。"""
    uia = object.__new__(WeChatUIA)
    uia.hwnd = None
    uia._win = None
    uia._find_main = lambda: None
    uia._candidate_hwnds = lambda *a, **k: (_ for _ in ()).throw(
        AssertionError("关掉热激活后不该再去枚举窗口准备热写"))
    return uia


class HotActivateSwitchTests(unittest.TestCase):
    def test_default_on(self):
        self.assertTrue(WxParam.ENABLE_HOT_ACTIVATE)
        self.assertTrue(hot_activate_enabled())

    def test_off_never_touches_process_memory_or_screen_reader(self):
        with patch.object(WxParam, "ENABLE_HOT_ACTIVATE", False), \
                patch.object(AccessibilityGate, "_pid_from_hwnd",
                             side_effect=AssertionError("不该打开微信进程")), \
                patch.object(accessibility, "_spi_screen_reader",
                             side_effect=AssertionError("不该改系统读屏标志")):
            self.assertFalse(hot_activate_enabled())
            self.assertFalse(AccessibilityGate._hot_activate_accessibility(1234))
            self.assertFalse(AccessibilityGate._set_screen_reader_flag(True))
            self.assertFalse(accessibility.wake([1234]))

    def test_off_short_circuits_uia_paths(self):
        uia = _cold_uia()
        with patch.object(WxParam, "ENABLE_HOT_ACTIVATE", False):
            self.assertFalse(uia._wake_accessibility())
            started = time.monotonic()
            self.assertFalse(uia.ensure_materialized(timeout=5.0))
            self.assertFalse(uia.ensure_window(wake=True, timeout=5.0))
            self.assertLess(time.monotonic() - started, 1.0)

    def test_already_materialized_tree_still_works_when_off(self):
        uia = _cold_uia()
        sentinel = object()
        uia._find_main = lambda: sentinel
        uia._activate = lambda win: setattr(uia, "activated", win)
        with patch.object(WxParam, "ENABLE_HOT_ACTIVATE", False):
            self.assertTrue(uia.ensure_materialized(force=False))
            self.assertFalse(uia.ensure_materialized(force=True))
            self.assertTrue(uia.ensure_window(wake=True, timeout=5.0))
            self.assertIs(uia._win, sentinel)

    def test_on_delegates_to_screen_reader_impl(self):
        with patch.object(WxParam, "ENABLE_HOT_ACTIVATE", True), \
                patch.object(accessibility, "_spi_screen_reader",
                             return_value=True) as spi:
            self.assertTrue(AccessibilityGate._set_screen_reader_flag(True))
            spi.assert_called_once_with(True)


if __name__ == "__main__":
    unittest.main()
