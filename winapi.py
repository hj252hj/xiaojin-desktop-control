"""Win32 薄封装：DPI、SendInput、光标、窗口枚举、前台切换。

全部用 ctypes 直接调 user32/kernel32，避免第三方封装开销。
"""
import ctypes
import os
import time
from ctypes import wintypes

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

ULONG_PTR = ctypes.c_size_t
LONG = wintypes.LONG
DWORD = wintypes.DWORD
WORD = wintypes.WORD
BOOL = wintypes.BOOL
HWND = wintypes.HWND

# ---------------------------------------------------------------- DPI

def set_dpi_aware():
    """进程声明 per-monitor DPI aware，保证坐标与物理像素一一对应。"""
    try:
        user32.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
        user32.SetProcessDpiAwarenessContext.restype = BOOL
        # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 == -4
        if user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4 & 0xFFFFFFFFFFFFFFFF)):
            return "per-monitor-v2"
    except Exception:
        pass
    try:
        shcore = ctypes.WinDLL("shcore")
        shcore.SetProcessDpiAwareness(2)  # PROCESS_PER_MONITOR_DPI_AWARE
        return "per-monitor"
    except Exception:
        pass
    try:
        user32.SetProcessDPIAware()
        return "system"
    except Exception:
        return "none"


# ---------------------------------------------------------------- 光标

user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
user32.GetCursorPos.restype = BOOL
user32.SetCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]
user32.SetCursorPos.restype = BOOL


def get_cursor_pos():
    pt = wintypes.POINT()
    user32.GetCursorPos(ctypes.byref(pt))
    return pt.x, pt.y


def set_cursor_pos(x, y):
    return bool(user32.SetCursorPos(int(x), int(y)))


# ---------------------------------------------------------------- SendInput

class MOUSEINPUT(ctypes.Structure):
    _fields_ = (("dx", LONG), ("dy", LONG), ("mouseData", DWORD),
                ("dwFlags", DWORD), ("time", DWORD), ("dwExtraInfo", ULONG_PTR))


class KEYBDINPUT(ctypes.Structure):
    _fields_ = (("wVk", WORD), ("wScan", WORD), ("dwFlags", DWORD),
                ("time", DWORD), ("dwExtraInfo", ULONG_PTR))


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = (("uMsg", DWORD), ("wParamL", WORD), ("wParamH", WORD))


class _INPUTUNION(ctypes.Union):
    _fields_ = (("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT))


class INPUT(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = (("type", DWORD), ("u", _INPUTUNION))


INPUT_MOUSE = 0
INPUT_KEYBOARD = 1

MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_MIDDLEDOWN = 0x0020
MOUSEEVENTF_MIDDLEUP = 0x0040
MOUSEEVENTF_WHEEL = 0x0800
MOUSEEVENTF_HWHEEL = 0x01000

KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004

user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
user32.SendInput.restype = wintypes.UINT


def _send(inputs):
    n = len(inputs)
    arr = (INPUT * n)(*inputs)
    sent = user32.SendInput(n, arr, ctypes.sizeof(INPUT))
    if sent != n:
        raise OSError("SendInput 失败，err=%d" % ctypes.get_last_error())
    return sent


def _mouse(flags, data=0):
    inp = INPUT()
    inp.type = INPUT_MOUSE
    inp.mi = MOUSEINPUT(0, 0, data & 0xFFFFFFFF, flags, 0, 0)
    return inp


def _key(vk, up=False, unicode_char=None, extended=False):
    inp = INPUT()
    inp.type = INPUT_KEYBOARD
    flags = 0
    if up:
        flags |= KEYEVENTF_KEYUP
    if extended:
        flags |= KEYEVENTF_EXTENDEDKEY
    if unicode_char is not None:
        inp.ki = KEYBDINPUT(0, ord(unicode_char), flags | KEYEVENTF_UNICODE, 0, 0)
    else:
        inp.ki = KEYBDINPUT(vk, 0, flags, 0, 0)
    return inp


BUTTON_FLAGS = {
    "left": (MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP),
    "right": (MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP),
    "middle": (MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP),
}


def click(x, y, button="left", double=False):
    if button not in BUTTON_FLAGS:
        raise ValueError("button 只能是 left/right/middle")
    down, up = BUTTON_FLAGS[button]
    set_cursor_pos(x, y)
    seq = [_mouse(down), _mouse(up)]
    if double:
        seq += [_mouse(down), _mouse(up)]
    _send(seq)
    return {"x": int(x), "y": int(y), "button": button, "double": bool(double)}


def move(x, y):
    set_cursor_pos(x, y)
    return {"x": int(x), "y": int(y)}


def scroll(x, y, delta):
    """delta 单位是滚轮格（正数向上/远离用户）。"""
    set_cursor_pos(x, y)
    _send([_mouse(MOUSEEVENTF_WHEEL, int(delta) * 120)])
    return {"x": int(x), "y": int(y), "delta": int(delta)}


# ---------------------------------------------------------------- 键盘

VK = {
    "ctrl": 0x11, "control": 0x11, "shift": 0x10, "alt": 0x12, "menu": 0x12,
    "win": 0x5B, "windows": 0x5B, "cmd": 0x5B, "super": 0x5B,
    "enter": 0x0D, "return": 0x0D, "esc": 0x1B, "escape": 0x1B,
    "tab": 0x09, "space": 0x20, "backspace": 0x08, "bksp": 0x08,
    "delete": 0x2E, "del": 0x2E, "insert": 0x2D, "ins": 0x2D,
    "home": 0x24, "end": 0x23, "pageup": 0x21, "pgup": 0x21,
    "pagedown": 0x22, "pgdn": 0x22,
    "up": 0x26, "down": 0x28, "left": 0x25, "right": 0x27,
    "capslock": 0x14, "printscreen": 0x2C, "pause": 0x13,
    "apps": 0x5D, "numlock": 0x90, "scrolllock": 0x91,
    "num0": 0x60, "num1": 0x61, "num2": 0x62, "num3": 0x63, "num4": 0x64,
    "num5": 0x65, "num6": 0x66, "num7": 0x67, "num8": 0x68, "num9": 0x69,
    "numadd": 0x6B, "numsub": 0x6D, "nummul": 0x6A, "numdiv": 0x6F, "numdot": 0x6E,
}
for _i in range(1, 25):
    VK["f%d" % _i] = 0x6F + _i

# 需要 KEYEVENTF_EXTENDEDKEY 的虚拟键。
# 这些键在主键盘上不存在/位置不同，SendInput 不置扩展位时系统会把它们
# 解释成数字小键盘上的同名键，导致 Shift+方向键等组合不产生选区。
EXTENDED_VKS = {
    0x25, 0x26, 0x27, 0x28,        # LEFT / UP / RIGHT / DOWN
    0x24, 0x23, 0x21, 0x22,        # HOME / END / PAGEUP / PAGEDOWN
    0x2D, 0x2E,                    # INSERT / DELETE
    0x5B, 0x5C, 0x5D,              # LWIN / RWIN / APPS
    0x2C,                          # PRINTSCREEN
}

user32.VkKeyScanW.argtypes = [wintypes.WCHAR]
user32.VkKeyScanW.restype = ctypes.c_short


def _resolve_key(name):
    """返回 (vk, need_shift)。支持键名与单个 ASCII 字符。"""
    k = name.strip().lower()
    if k in VK:
        return VK[k], False
    if len(k) == 1:
        r = user32.VkKeyScanW(k)
        if r == -1:
            raise ValueError("无法识别的键：%r" % name)
        vk = r & 0xFF
        shift = bool((r >> 8) & 0x01)
        return vk, shift
    raise ValueError("无法识别的键：%r" % name)


def _key_ex(vk, up=False):
    """按虚拟键是否需要扩展标志构造 INPUT（见 EXTENDED_VKS）。"""
    return _key(vk, up=up, extended=(vk in EXTENDED_VKS))


def press_keys(spec):
    """执行组合键，如 'ctrl+c'、'alt+tab'、'enter'。

    修饰键按下 → 主键按下抬起 → 修饰键逆序抬起。
    """
    parts = [p for p in spec.replace(" ", "").split("+") if p]
    if not parts:
        raise ValueError("keys 为空")

    keys = [_resolve_key(p) for p in parts]

    # 单键（含需要 shift 的字符）
    if len(keys) == 1:
        vk, need_shift = keys[0]
        seq = []
        if need_shift:
            seq.append(_key_ex(0x10))
        seq.append(_key_ex(vk))
        seq.append(_key_ex(vk, up=True))
        if need_shift:
            seq.append(_key_ex(0x10, up=True))
        _send(seq)
        return {"keys": spec}

    # 组合键：前面都是修饰键，最后一个是主键
    main_vk, main_shift = keys[-1]
    downs = [_key_ex(vk) for vk, _ in keys[:-1]]
    # 主键本身需要 Shift 时（如 ctrl+A）补发，除非调用方已经显式给了 shift
    explicit_shift = any(vk == 0x10 for vk, _ in keys[:-1])
    if main_shift and not explicit_shift:
        downs.append(_key_ex(0x10))
    downs.append(_key_ex(main_vk))

    ups = [_key_ex(main_vk, up=True)]
    if main_shift and not explicit_shift:
        ups.append(_key_ex(0x10, up=True))
    ups += [_key_ex(vk, up=True) for vk, _ in reversed(keys[:-1])]
    _send(downs + ups)
    return {"keys": spec}


def type_unicode(text, batch=200):
    """SendInput Unicode 逐字符输入，可输入中文。

    长文本会展开成大量 INPUT（中文每字 2 个事件，非 BMP 每字 4 个）。
    单次 SendInput 塞几千上万个事件时，目标消息队列可能吃不下导致
    部分失败（返回 < n）。这里分批发送，每批 batch 个事件，稳且可控。
    """
    inputs = []
    for ch in text:
        # 代理对交给 _utf16_units 拆成 UTF-16 码元
        for unit in _utf16_units(ch):
            inputs.append(_key(0, unicode_char=unit))
            inputs.append(_key(0, up=True, unicode_char=unit))
    for i in range(0, len(inputs), batch):
        _send(inputs[i:i + batch])
    return {"length": len(text)}


def _utf16_units(ch):
    """把单个字符拆成 UTF-16 码元（每个是 1 个 BMP 字符）。

    非 BMP 字符（emoji、部分生僻字，如 U+1F600）编码后是 4 字节，
    即一对代理项。KEYEVENTF_UNICODE 要求逐 16 位码元发送，所以必须
    拆成两个 16 位值分别发，而不能把半个代理对 decode 成字符
    （那样会抛 UnicodeDecodeError，导致 /type 500）。
    """
    encoded = ch.encode("utf-16-le")
    units = []
    for i in range(0, len(encoded), 2):
        lo = encoded[i]
        hi = encoded[i + 1]
        units.append(chr(lo | (hi << 8)))
    return units


# ---------------------------------------------------------------- 窗口

SM_XVIRTUALSCREEN = 76
SM_YVIRTUALSCREEN = 77
SM_CXVIRTUALSCREEN = 78
SM_CYVIRTUALSCREEN = 79


def virtual_screen():
    """返回虚拟屏幕（多显示器合并）的物理像素区域。"""
    return (
        user32.GetSystemMetrics(SM_XVIRTUALSCREEN),
        user32.GetSystemMetrics(SM_YVIRTUALSCREEN),
        user32.GetSystemMetrics(SM_CXVIRTUALSCREEN),
        user32.GetSystemMetrics(SM_CYVIRTUALSCREEN),
    )


WNDENUMPROC = ctypes.WINFUNCTYPE(BOOL, HWND, wintypes.LPARAM)
user32.EnumWindows.argtypes = [WNDENUMPROC, wintypes.LPARAM]
user32.EnumWindows.restype = BOOL

user32.IsWindowVisible.argtypes = [HWND]
user32.IsWindowVisible.restype = BOOL
user32.GetWindowTextLengthW.argtypes = [HWND]
user32.GetWindowTextLengthW.restype = ctypes.c_int
user32.GetWindowTextW.argtypes = [HWND, wintypes.LPWSTR, ctypes.c_int]
user32.GetWindowTextW.restype = ctypes.c_int
user32.GetWindowRect.argtypes = [HWND, ctypes.POINTER(wintypes.RECT)]
user32.GetWindowRect.restype = BOOL
user32.GetWindowThreadProcessId.argtypes = [HWND, ctypes.POINTER(DWORD)]
user32.GetWindowThreadProcessId.restype = DWORD
user32.IsIconic.argtypes = [HWND]
user32.IsIconic.restype = BOOL
user32.GetForegroundWindow.restype = HWND
user32.ShowWindow.argtypes = [HWND, ctypes.c_int]
user32.SetForegroundWindow.argtypes = [HWND]
user32.SetForegroundWindow.restype = BOOL
user32.BringWindowToTop.argtypes = [HWND]
user32.AttachThreadInput.argtypes = [DWORD, DWORD, BOOL]
user32.GetWindowLongW.argtypes = [HWND, ctypes.c_int]
user32.GetWindowLongW.restype = LONG

GWL_EXSTYLE = -20
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_NOACTIVATE = 0x08000000

WM_GETTEXT = 0x000D
SMTO_ABORTIFHUNG = 0x0002
user32.SendMessageTimeoutW.argtypes = [
    HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM,
    wintypes.UINT, wintypes.UINT, ctypes.POINTER(ctypes.c_size_t)]
user32.SendMessageTimeoutW.restype = wintypes.LPARAM


def _window_title(hwnd, timeout_ms=200):
    """带超时地取窗口标题，避免卡死窗口拖垮 /windows。

    GetWindowTextW 内部向目标窗口发 WM_GETTEXT 并**无限等待**回复。
    只要有一个窗口卡死（无响应），整个 /windows 就会挂住，单 worker
    的服务随之不可用。这里改用 SendMessageTimeoutW + SMTO_ABORTIFHUNG：
    目标无响应时按超时放弃，返回 None（由调用方跳过该窗口）。
    """
    n = user32.GetWindowTextLengthW(hwnd)
    if n <= 0:
        return ""
    buf = ctypes.create_unicode_buffer(n + 1)
    got = ctypes.c_size_t(0)
    ok = user32.SendMessageTimeoutW(
        hwnd, WM_GETTEXT, n + 1, ctypes.addressof(buf),
        SMTO_ABORTIFHUNG, timeout_ms, ctypes.byref(got))
    if not ok:
        return None
    return buf.value

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
kernel32.OpenProcess.argtypes = [DWORD, BOOL, DWORD]
kernel32.OpenProcess.restype = wintypes.HANDLE
kernel32.QueryFullProcessImageNameW.argtypes = [
    wintypes.HANDLE, DWORD, wintypes.LPWSTR, ctypes.POINTER(DWORD)]
kernel32.QueryFullProcessImageNameW.restype = BOOL
kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
kernel32.CloseHandle.restype = BOOL

_dwmapi = None


def _dwm_cloaked(hwnd):
    """UWP 幽灵窗口检测；不可用时返回 False。"""
    global _dwmapi
    if _dwmapi is None:
        try:
            _dwmapi = ctypes.WinDLL("dwmapi")
            _dwmapi.DwmGetWindowAttribute.argtypes = [
                HWND, DWORD, ctypes.c_void_p, DWORD]
        except Exception:
            _dwmapi = False
    if not _dwmapi:
        return False
    value = DWORD(0)
    DWMWA_CLOAKED = 14
    hr = _dwmapi.DwmGetWindowAttribute(
        hwnd, DWMWA_CLOAKED, ctypes.byref(value), ctypes.sizeof(value))
    return hr == 0 and value.value != 0


def _process_name(pid):
    h = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not h:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(1024)
        size = DWORD(1024)
        if kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
            return buf.value.rsplit("\\", 1)[-1]
        return ""
    finally:
        kernel32.CloseHandle(h)


def list_windows():
    """按 Z 序返回可见顶层窗口。"""
    out = []
    fg = user32.GetForegroundWindow()

    def _cb(hwnd, _):
        if not user32.IsWindowVisible(hwnd):
            return True
        # 带超时取标题：卡死窗口返回 None，直接跳过，不拖垮整个请求
        title = _window_title(hwnd)
        if not title or not title.strip():
            return True
        ex = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
        if ex & WS_EX_TOOLWINDOW:
            return True
        if _dwm_cloaked(hwnd):
            return True
        pid = DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        rect = wintypes.RECT()
        user32.GetWindowRect(hwnd, ctypes.byref(rect))
        out.append({
            "hwnd": int(hwnd),
            "title": title,
            "pid": int(pid.value),
            "process": _process_name(pid.value),
            "x": rect.left,
            "y": rect.top,
            "w": rect.right - rect.left,
            "h": rect.bottom - rect.top,
            "minimized": bool(user32.IsIconic(hwnd)),
            "foreground": int(hwnd) == int(fg),
        })
        return True

    user32.EnumWindows(WNDENUMPROC(_cb), 0)
    return out


user32.GetWindowThreadProcessId.argtypes = [HWND, ctypes.POINTER(DWORD)]
user32.GetWindowThreadProcessId.restype = DWORD
user32.GetForegroundWindow.restype = HWND
user32.SetForegroundWindow.argtypes = [HWND]
user32.SetForegroundWindow.restype = BOOL
user32.BringWindowToTop.argtypes = [HWND]
user32.BringWindowToTop.restype = BOOL
user32.AttachThreadInput.argtypes = [DWORD, DWORD, BOOL]
user32.AttachThreadInput.restype = BOOL
user32.ShowWindow.argtypes = [HWND, ctypes.c_int]
user32.ShowWindow.restype = BOOL
user32.IsIconic.argtypes = [HWND]
user32.IsIconic.restype = BOOL
user32.SwitchToThisWindow.argtypes = [HWND, BOOL]
user32.SwitchToThisWindow.restype = None
user32.SetWindowPos.argtypes = [HWND, HWND, ctypes.c_int, ctypes.c_int,
                                ctypes.c_int, ctypes.c_int, ctypes.c_uint]
user32.SetWindowPos.restype = BOOL

SW_RESTORE = 9
SW_SHOW = 5
HWND_TOP = 0
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOZORDER = 0x0004
SWP_NOACTIVATE = 0x0010
SWP_SHOWWINDOW = 0x0040


def _foreground():
    return int(user32.GetForegroundWindow() or 0)


def _press_alt():
    """模拟一次 Alt 按下/抬起。

    Windows 的前台锁只在"系统认为用户刚刚有输入活动"时才放行
    SetForegroundWindow。发一个 Alt 是最轻量的合法解锁方式。
    """
    try:
        _send([_key(0x12), _key(0x12, up=True)])
    except Exception:
        pass


def _attach_pair(target_hwnd):
    """把当前线程的输入队列同时挂到前台窗口和目标窗口线程上。

    只挂前台线程不够：目标窗口线程也要共享，SetForegroundWindow 才认。
    返回需要在 finally 里还原的 (cur_tid, tid) 列表。
    """
    cur_tid = int(kernel32.GetCurrentThreadId())
    tids = []
    for h in (target_hwnd, _foreground()):
        if not h:
            continue
        buf = DWORD()
        tid = int(user32.GetWindowThreadProcessId(h, ctypes.byref(buf)))
        if tid and tid != cur_tid and tid not in tids:
            if user32.AttachThreadInput(cur_tid, tid, True):
                tids.append(tid)
    return cur_tid, tids


def _force_foreground(hwnd, timeout=1.5):
    """把窗口切到前台并还原为可见状态。

    成功判据是「窗口非最小化 且 GetForegroundWindow == hwnd」——只看前台
    句柄不够：Windows 允许最小化窗口成为前台，接口会误报成功（缺陷 2）。
    普通进程调 SetForegroundWindow 会被前台锁静默拒绝（返回 True 但不生效），
    所以这里组合多种手段并**轮询确认**，不信任任何单个 API 的返回值。
    """
    hwnd = int(hwnd)
    if not hwnd:
        return False

    def ready():
        # 前台句柄正确还不够，必须同时非最小化
        return (not user32.IsIconic(hwnd)) and (_foreground() == hwnd)

    def restore_if_minimized():
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, SW_RESTORE)
            # 等还原动画/状态生效，最多约 0.3s
            for _ in range(6):
                if not user32.IsIconic(hwnd):
                    break
                time.sleep(0.05)

    if ready():
        return True

    restore_if_minimized()

    deadline = time.time() + timeout
    attempt = 0
    while time.time() < deadline:
        attempt += 1

        # 每轮都确保非最小化：SetForegroundWindow 可能把已还原窗口压回最小化
        restore_if_minimized()

        # 手段 1：解除前台锁后 SetForegroundWindow
        _press_alt()
        cur_tid, tids = _attach_pair(hwnd)
        try:
            user32.BringWindowToTop(hwnd)
            user32.SetForegroundWindow(hwnd)
        finally:
            for tid in tids:
                user32.AttachThreadInput(cur_tid, tid, False)

        if ready():
            return True

        # 手段 2：置顶 + SwitchToThisWindow
        user32.SetWindowPos(hwnd, HWND_TOP, 0, 0, 0, 0,
                            SWP_NOMOVE | SWP_NOSIZE | SWP_SHOWWINDOW)
        user32.SwitchToThisWindow(hwnd, True)
        if ready():
            return True

        # 手段 3：最小化再还原，强制窗口管理器重新分配前台
        if attempt % 3 == 0:
            user32.ShowWindow(hwnd, 6)   # SW_MINIMIZE
            time.sleep(0.05)
            user32.ShowWindow(hwnd, SW_RESTORE)
            time.sleep(0.05)
            if ready():
                return True

        # 兜底：若前台对了但仍最小化，显式还原后再确认
        if _foreground() == hwnd and user32.IsIconic(hwnd):
            restore_if_minimized()
            if ready():
                return True

        time.sleep(0.03)

    return ready()


def focus_window(hwnd):
    return _force_foreground(hwnd)


# ---------------------------------------------------------------- 权限 / UIPI

advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)

advapi32.OpenProcessToken.argtypes = [wintypes.HANDLE, DWORD,
                                      ctypes.POINTER(wintypes.HANDLE)]
advapi32.OpenProcessToken.restype = BOOL
advapi32.GetTokenInformation.argtypes = [
    wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, DWORD,
    ctypes.POINTER(DWORD)]
advapi32.GetTokenInformation.restype = BOOL
advapi32.GetTokenInformation.restype = BOOL

TOKEN_QUERY = 0x0008
TOKEN_ELEVATION = 20
TOKEN_INTEGRITY_LEVEL = 25
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

_INTEGRITY_NAMES = {
    0x0000: "Untrusted", 0x1000: "Low", 0x2000: "Medium",
    0x2100: "MediumPlus", 0x3000: "High(管理员)", 0x4000: "System",
    0x5000: "Protected",
}


class SID_AND_ATTRIBUTES(ctypes.Structure):
    _fields_ = (("Sid", ctypes.c_void_p), ("Attributes", DWORD))


class TOKEN_MANDATORY_LABEL(ctypes.Structure):
    _fields_ = (("Label", SID_AND_ATTRIBUTES),)


def _open_token(pid, access=TOKEN_QUERY):
    h = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not h:
        return None, ctypes.get_last_error()
    tok = wintypes.HANDLE()
    if not advapi32.OpenProcessToken(h, access, ctypes.byref(tok)):
        err = ctypes.get_last_error()
        kernel32.CloseHandle(h)
        return None, err
    kernel32.CloseHandle(h)
    return tok, 0


def process_integrity(pid):
    """返回进程完整性级别字符串，读不到返回 None。

    读不到（拒绝访问 err=5）本身就说明对方权限更高——UIPI 会拦输入注入。
    """
    tok, err = _open_token(pid)
    if not tok:
        return None
    try:
        need = DWORD()
        advapi32.GetTokenInformation(tok, TOKEN_INTEGRITY_LEVEL, None, 0,
                                     ctypes.byref(need))
        if not need.value:
            return None
        buf = ctypes.create_string_buffer(need.value)
        if not advapi32.GetTokenInformation(tok, TOKEN_INTEGRITY_LEVEL, buf,
                                            need.value, ctypes.byref(need)):
            return None
        tml = ctypes.cast(buf, ctypes.POINTER(TOKEN_MANDATORY_LABEL)).contents
        # SID 布局: Revision(1) SubAuthorityCount(1) IdentifierAuthority(6)
        #          SubAuthority[DWORD * n]
        # 完整性级别就在最后一个 SubAuthority 里，例如 0x2000 = Medium
        sid = tml.Label.Sid
        count = ctypes.cast(ctypes.c_void_p(sid + 1),
                            ctypes.POINTER(ctypes.c_ubyte))[0]
        if count < 1:
            return None
        subs = ctypes.cast(ctypes.c_void_p(sid + 8),
                           ctypes.POINTER(DWORD))
        level = subs[count - 1]
        return _INTEGRITY_NAMES.get(level, "0x%04X" % level)
    finally:
        kernel32.CloseHandle(tok)


def is_elevated():
    """当前进程是否以管理员（提权）身份运行。"""
    tok, _ = _open_token(os.getpid())
    if not tok:
        return False
    try:
        val = DWORD()
        ret = DWORD()
        if not advapi32.GetTokenInformation(tok, TOKEN_ELEVATION,
                                            ctypes.byref(val),
                                            ctypes.sizeof(val),
                                            ctypes.byref(ret)):
            return False
        return bool(val.value)
    finally:
        kernel32.CloseHandle(tok)


def get_foreground_window():
    return _foreground()


def uipi_blocked(hwnd):
    """用无副作用的方式判定 UIPI 是否会拦截本进程发往该窗口的消息。

    SetWindowPos 带 SWP_NOSIZE|SWP_NOMOVE|SWP_NOZORDER|SWP_NOACTIVATE 时
    不会改变窗口任何状态，但仍要经过 UIPI 权限检查：
      * 目标完整性级别 <= 本进程：返回非 0，GetLastError()==0
      * 目标完整性级别 >  本进程：返回 0，GetLastError()==5 (ACCESS_DENIED)

    这比 SetWindowText / ShowWindow 安全（不改标题、不改显示状态），
    是最可靠的 UIPI 探针。返回 True 表示被拦截。
    """
    hwnd = int(hwnd)
    if not hwnd:
        return None
    flags = (SWP_NOSIZE | SWP_NOMOVE | SWP_NOZORDER | SWP_NOACTIVATE)
    ctypes.set_last_error(0)
    ret = user32.SetWindowPos(wintypes.HWND(hwnd), wintypes.HWND(0),
                              0, 0, 0, 0, flags)
    err = ctypes.get_last_error()
    if ret:
        return False
    return err == 5


def probe_window_access(hwnd):
    """检查本进程能否向该窗口注入输入。

    两条独立判据（任一成立即判定被 UIPI 拦截）：
      1. 能否打开目标进程的 token —— 打不开（err=5）说明对方权限更高；
      2. 无副作用的 SetWindowPos 探针 —— 直接验证 UIPI 消息过滤是否生效。

    SendInput 被 UIPI 丢弃时系统不报错，接口照样返回 200，所以必须
    用这两个探针把"打了但没反应"的真实原因查出来。
    """
    pid_buf = DWORD()
    user32.GetWindowThreadProcessId(int(hwnd), ctypes.byref(pid_buf))
    pid = int(pid_buf.value)
    info = {"hwnd": int(hwnd), "pid": pid, "process": "", "integrity": None,
            "can_open_token": None, "uipi_blocked": None, "error": None}
    if not pid:
        info["error"] = "无法取得窗口进程"
        return info
    info["process"] = _process_name(pid)
    info["uipi_blocked"] = uipi_blocked(hwnd)
    tok, err = _open_token(pid)
    if tok:
        kernel32.CloseHandle(tok)
        info["can_open_token"] = True
        info["integrity"] = process_integrity(pid)
    else:
        info["can_open_token"] = False
        if err == 5:
            info["error"] = ("拒绝访问（err=5）：目标以更高权限运行，"
                             "UIPI 会拦截本进程的模拟输入")
        else:
            info["error"] = "OpenProcessToken 失败 err=%d" % err
    return info
