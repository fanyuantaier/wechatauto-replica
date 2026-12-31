"""前台粘贴附件或追加 @ 正文时临时借用剪贴板，保护用户新复制的内容。"""
import ctypes
import os
import struct
import time
from contextlib import contextmanager
from ctypes import wintypes

import win32api
import win32clipboard as cb
import win32con as wc
import win32gui as gui


class ClipboardError(Exception):
    """无法安全地临时借用剪贴板。"""


@contextmanager
def _open(hwnd, timeout=.5):
    end = time.monotonic() + timeout
    while True:
        try:
            cb.OpenClipboard(hwnd)
            break
        except cb.error:
            if time.monotonic() >= end:
                raise ClipboardError('剪贴板正忙')
            time.sleep(.01)
    try:
        yield
    finally:
        cb.CloseClipboard()


def _formats():
    result = []
    fmt = 0
    while True:
        fmt = cb.EnumClipboardFormats(fmt)
        if not fmt:
            break
        result.append(fmt)
    for fmt in result:
        # 位图句柄不能当作全局内存，Windows 可从 DIB 合成 CF_BITMAP。
        if fmt == wc.CF_BITMAP and (wc.CF_DIB in result or wc.CF_DIBV5 in result):
            continue
        if fmt >= 0xc000:
            if cb.GetClipboardFormatName(fmt) in ('DataObject', 'Ole Private Data', 'FileContents'):
                raise ClipboardError('剪贴板含活动对象，未替换')
        elif fmt not in (wc.CF_TEXT, wc.CF_UNICODETEXT, wc.CF_OEMTEXT, wc.CF_LOCALE,
                         wc.CF_DIB, wc.CF_DIBV5, wc.CF_HDROP):
            raise ClipboardError('剪贴板含无法还原的格式，未替换')
        yield fmt


def file_drop(path):
    path = os.path.abspath(os.fsdecode(path))
    data = struct.pack('<5I', 20, 0, 0, 0, 1) + (path + '\0\0').encode('utf-16-le')
    return _temporary(wc.CF_HDROP, data, (path,))


def text_drop(text):
    return _temporary(wc.CF_UNICODETEXT, text, text)


@contextmanager
def _temporary(content_format, data, expected):
    """仅在所有者与序列号均未改变时恢复；若用户复制了新内容则保留新内容。"""
    private = cb.RegisterClipboardFormat('ExcludeClipboardContentFromMonitorProcessing')
    kernel = ctypes.WinDLL('kernel32')
    kernel.GlobalSize.argtypes = kernel.GlobalFree.argtypes = (wintypes.HANDLE,)
    kernel.GlobalSize.restype = ctypes.c_size_t
    kernel.GlobalFree.restype = wintypes.HANDLE
    duplicate = ctypes.WinDLL('ole32').OleDuplicateData
    duplicate.argtypes = (wintypes.HANDLE, wintypes.WORD, wintypes.UINT)
    duplicate.restype = wintypes.HANDLE
    owner = gui.CreateWindow('STATIC', '', 0, 0, 0, 0, 0, wc.HWND_MESSAGE,
                             0, win32api.GetModuleHandle(None), None)
    backup = {}

    def restore():
        cb.EmptyClipboard()
        for _ in range(2):
            for fmt in list(backup):
                try:
                    cb.SetClipboardData(fmt, backup[fmt])
                    del backup[fmt]  # 成功后句柄归系统所有。
                except cb.error:
                    continue
        if backup:
            raise ClipboardError('部分剪贴板格式未能还原')

    def unchanged():
        return cb.GetClipboardOwner() == owner and cb.GetClipboardSequenceNumber() == sequence

    def verify():
        with _open(owner):
            if not unchanged():
                raise ClipboardError('粘贴前剪贴板已变化')
            current = cb.GetClipboardData(content_format)
            if (tuple(current) if content_format == wc.CF_HDROP else current) != expected:
                raise ClipboardError('粘贴前剪贴板已变化')

    try:
        with _open(owner):
            total = 0
            for fmt in _formats():
                src = cb.GetClipboardDataHandle(fmt)
                size = kernel.GlobalSize(src)
                total += size
                if not size or total > 64 * 1024 * 1024:
                    raise ClipboardError('剪贴板无法完整备份，未替换')
                handle = duplicate(src, fmt, 0)
                if not handle or handle == src:
                    raise ClipboardError('剪贴板备份失败，未替换')
                backup[fmt] = handle
            cb.EmptyClipboard()
            try:
                cb.SetClipboardData(private, struct.pack('<I', 1))
                cb.SetClipboardData(content_format, data)
                sequence = cb.GetClipboardSequenceNumber()
                if not sequence or not unchanged():
                    raise ClipboardError('无法确认临时剪贴板所有者')
            except BaseException:
                restore()
                raise
        try:
            yield verify
        finally:
            with _open(owner, timeout=2):
                if unchanged():
                    restore()
    finally:
        for value in backup.values():
            kernel.GlobalFree(value)
        gui.DestroyWindow(owner)
