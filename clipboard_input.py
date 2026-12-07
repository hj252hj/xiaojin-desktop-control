"""剪贴板粘贴输入：先写剪贴板，再发 Ctrl+V。

比逐字符 SendInput 更适合长文本；原剪贴板内容会被恢复（仅纯文本）。
"""
import ctypes
import time

import winapi

user32 = winapi.user32
kernel32 = winapi.kernel32

CF_UNICODETEXT = 13
GMEM_MOVEABLE = 0x0002
user32.OpenClipboard.argtypes = [ctypes.c_void_p]
user32.OpenClipboard.restype = winapi.BOOL
user32.EmptyClipboard.argtypes = []
user32.EmptyClipboard.restype = winapi.BOOL
user32.CloseClipboard.argtypes = []
user32.CloseClipboard.restype = winapi.BOOL
user32.SetClipboardData.argtypes = [ctypes.c_uint, ctypes.c_void_p]
user32.SetClipboardData.restype = ctypes.c_void_p
user32.GetClipboardData.argtypes = [ctypes.c_uint]
user32.GetClipboardData.restype = ctypes.c_void_p
kernel32.GlobalAlloc.argtypes = [ctypes.c_uint, ctypes.c_size_t]
kernel32.GlobalAlloc.restype = ctypes.c_void_p
kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
kernel32.GlobalLock.restype = ctypes.c_void_p
kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
kernel32.GlobalUnlock.restype = winapi.BOOL
kernel32.GlobalFree.argtypes = [ctypes.c_void_p]
kernel32.GlobalFree.restype = ctypes.c_void_p


def _open(retries=30, delay=0.02):
    """打开剪贴板，带较长重试。

    剪贴板是全局互斥资源：别的进程（记事本、浏览器等）随时可能持有它。
    之前 10 次 x 10ms（100ms）不够，实测偶发 OpenClipboard 失败导致
    写入/读取被跳过，最终 ctrl+v 粘到空/旧内容。放宽到 ~600ms。
    """
    for _ in range(retries):
        if user32.OpenClipboard(None):
            return True
        time.sleep(delay)
    return False


def _read_text():
    if not _open():
        return None
    try:
        h = user32.GetClipboardData(CF_UNICODETEXT)
        if not h:
            return None
        p = kernel32.GlobalLock(h)
        if not p:
            return None
        try:
            return ctypes.wstring_at(p)
        finally:
            kernel32.GlobalUnlock(h)
    finally:
        user32.CloseClipboard()


def _write_text(text):
    data = (text + "\0").encode("utf-16-le")
    h = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(data))
    if not h:
        raise OSError("GlobalAlloc 失败")
    p = kernel32.GlobalLock(h)
    if not p:
        kernel32.GlobalFree(h)
        raise OSError("GlobalLock 失败")
    try:
        ctypes.memmove(p, data, len(data))
    finally:
        kernel32.GlobalUnlock(h)

    if not _open():
        kernel32.GlobalFree(h)
        raise OSError("打开剪贴板失败")
    try:
        user32.EmptyClipboard()
        if not user32.SetClipboardData(CF_UNICODETEXT, h):
            kernel32.GlobalFree(h)
            raise OSError("SetClipboardData 失败")
        # 成功后所有权归系统，不要再 Free
    finally:
        user32.CloseClipboard()


def _write_text_verified(text, tries=8):
    """写入剪贴板并**读回确认**，失败重试整段写入。

    单次 _write_text 可能因剪贴板被别的进程占用而「看似成功、实际没写进去」
    （EmptyClipboard/SetClipboardData 与别的进程争用时）。这里写后必须读回
    等于目标文本才算成功，否则重试，避免后面 ctrl+v 粘到空/旧内容。
    """
    for i in range(tries):
        try:
            _write_text(text)
        except OSError:
            time.sleep(0.05)
            continue
        # 读回确认（_read_text 内部会重试 OpenClipboard）
        cur = _read_text()
        if cur == text:
            return True
        time.sleep(0.05)
    return False


def paste(text, restore=True, settle=0.25):
    """写剪贴板 → 确认已写入 → Ctrl+V → 等目标消费 → 还原原剪贴板。

    关键稳定性修复：ctrl+v 之前**必须**确认剪贴板已经是目标文本
    （_write_text_verified 读回校验 + 重试）。之前只写不等确认，剪贴板被
    别的进程抢占时会粘到空/旧内容，导致偶发丢字（len=0）。
    """
    backup = _read_text() if restore else None
    if not _write_text_verified(text):
        raise OSError("写入剪贴板失败：多次重试后仍无法写入目标文本")
    winapi.press_keys("ctrl+v")
    if restore and backup is not None:
        time.sleep(settle)
        try:
            _write_text(backup)
        except Exception:
            pass
    return {"length": len(text), "restored": bool(restore and backup is not None)}
