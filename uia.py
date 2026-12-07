"""UIA 控件树导出。

注意：uiautomation 依赖 COM，必须在使用它的线程里初始化 COM。
FastAPI 的同步接口跑在线程池里，所以这里每次调用都做一次 COM 初始化/清理。

卡死防护：UIA 的 GetChildren 走 ViewWalker 纯 COM 调用，若目标应用无响应，
底层会按 IUIAutomation2::ConnectionTimeout 等待。uiautomation 用的是老
IUIAutomation 接口（默认 2 秒连接超时，但不可控），这里显式把该线程上的
UIA 客户端换成 IUIAutomation2 并在 dump 期间设一个更短的上限，finally 恢复，
避免一个卡死应用把单 worker 的 /elements 拖住。
"""
import ctypes
import threading

import uiautomation as auto

MAX_TITLE = 200

# 连接超时上限（毫秒）。UIA 要求 >= 1000（或 0 表示不限，我们不用 0）。
# 2 秒对正常窗口（实测 ~150ms 返回）足够，又能让卡死窗口快速失败。
CONN_TIMEOUT_MS = 2000
_CLSID_CUIAutomation8 = "{e22ad333-b25f-460c-83d0-0581107395c9}"

# uiautomation 的 _AutomationClient 是**进程级单例**且无内置锁。我们为了让
# ConnectionTimeout 生效，必须把 client 的 IUIAutomation/ViewWalker 临时换成
# 带超时的 IUIAutomation2；多个线程同时换会互相踩踏，且 COM 对象不能跨 STA
# 线程使用。因此用一把进程级互斥锁把整个「换 client → 遍历 → 恢复 → cleanup」
# 串行化。代价：/elements 并发退化为串行；单次 dump 只有百毫秒级，可接受。
_UIA_LOCK = threading.Lock()


def _make_uia2(client):
    """创建一个支持 IUIAutomation2（ConnectionTimeout）的 UIA 客户端。

    调用方负责其生命周期与 CoUninitialize 的先后顺序。失败抛异常，由
    dump() 捕获后退化为库默认客户端（功能可用，只是没有显式超时上限）。
    """
    import comtypes.client
    return comtypes.client.CreateObject(_CLSID_CUIAutomation8,
                                        interface=client.UIAutomationCore.IUIAutomation2)


def _com_guard():
    """返回 (setup, cleanup)，保证当前线程有 COM apartment。"""
    ole32 = ctypes.WinDLL("ole32")
    ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
    ole32.CoUninitialize.argtypes = []

    def setup():
        # RPC_E_CHANGED_MODE (0x80010106) 说明已初始化，忽略即可
        hr = ole32.CoInitializeEx(None, 0x2)  # COINIT_APARTMENTTHREADED
        return hr in (0, 1, -2147417850 & 0xFFFFFFFF)

    def cleanup():
        try:
            ole32.CoUninitialize()
        except Exception:
            pass

    return setup, cleanup


def _clean(s, limit=MAX_TITLE):
    if not s:
        return ""
    s = " ".join(str(s).split())
    return s[:limit]


def _node(ctrl, depth):
    try:
        r = ctrl.BoundingRectangle
        rect = {"x": int(r.left), "y": int(r.top),
                "w": int(r.right - r.left), "h": int(r.bottom - r.top)}
    except Exception:
        rect = None
    try:
        enabled = bool(ctrl.IsEnabled)
    except Exception:
        enabled = None
    try:
        offscreen = bool(ctrl.IsOffscreen)
    except Exception:
        offscreen = None
    return {
        "name": _clean(getattr(ctrl, "Name", "")),
        "type": _clean(getattr(ctrl, "ControlTypeName", ""), 60),
        "automation_id": _clean(getattr(ctrl, "AutomationId", ""), 80),
        "class": _clean(getattr(ctrl, "ClassName", ""), 80),
        "depth": depth,
        "rect": rect,
        "enabled": enabled,
        "offscreen": offscreen,
    }


def _pick_root(window, hwnd):
    if hwnd:
        c = auto.ControlFromHandle(int(hwnd))
        if c is None:
            raise LookupError("hwnd 无效: %s" % hwnd)
        return c
    if not window:
        raise LookupError("需要 window 或 hwnd 参数")

    want = window.strip().lower()
    # 优先精确标题，其次包含匹配；只在前台桌面根节点下找，避免全树扫描过慢
    root = auto.GetRootControl()
    exact, fuzzy = None, None
    for child in root.GetChildren():
        try:
            name = (child.Name or "").strip()
        except Exception:
            continue
        if not name:
            continue
        low = name.lower()
        if low == want:
            exact = child
            break
        if fuzzy is None and want in low:
            fuzzy = child
    target = exact or fuzzy
    if target is None:
        raise LookupError("未找到窗口: %s" % window)
    return target


def dump(window=None, hwnd=None, depth=8, max_nodes=400):
    """导出控件树。整个流程在进程级锁内串行化，避免并发踩踏全局 UIA client。"""
    depth = max(1, min(int(depth), 20))
    max_nodes = max(1, min(int(max_nodes), 2000))

    with _UIA_LOCK:
        setup, cleanup = _com_guard()
        if not setup():
            raise RuntimeError("COM 初始化失败")
        u8 = None
        client = None
        orig_uia = orig_walker = None
        orig_timeout = None
        try:
            # 在本线程的 COM apartment 里创建带超时的 UIA 客户端，
            # 并临时替换库的进程级 client（锁内独占，安全）。
            try:
                import uiautomation.uiautomation as core
                client = core._AutomationClient.instance()
                u8 = _make_uia2(client)
                orig_uia = client.IUIAutomation
                orig_walker = client.ViewWalker
                client.IUIAutomation = u8
                client.ViewWalker = u8.RawViewWalker
                orig_timeout = u8.ConnectionTimeout
                u8.ConnectionTimeout = CONN_TIMEOUT_MS
            except Exception:
                # 拿不到带超时的客户端就退化为库默认，不致命
                u8 = None

            root = _pick_root(window, hwnd)
            nodes = []
            truncated = False

            stack = [(root, 0)]
            while stack:
                ctrl, d = stack.pop()
                if len(nodes) >= max_nodes:
                    truncated = True
                    break
                nodes.append(_node(ctrl, d))
                if d + 1 >= depth:
                    continue
                try:
                    kids = ctrl.GetChildren()
                except Exception:
                    continue
                # 逆序入栈，保证输出顺序与视觉层级一致
                for k in reversed(kids or []):
                    stack.append((k, d + 1))

            return {
                "window": _clean(getattr(root, "Name", "")),
                "count": len(nodes),
                "truncated": truncated,
                "coord_system": "physical",
                "nodes": nodes,
            }
        finally:
            # 先把全局 client 换回原对象，再恢复超时、释放 COM apartment，
            # 顺序很重要：不能把线程本地 COM 对象留在全局 client 里。
            if client is not None:
                try:
                    if orig_uia is not None:
                        client.IUIAutomation = orig_uia
                    if orig_walker is not None:
                        client.ViewWalker = orig_walker
                except Exception:
                    pass
            if u8 is not None and orig_timeout is not None:
                try:
                    u8.ConnectionTimeout = orig_timeout
                except Exception:
                    pass
            cleanup()
