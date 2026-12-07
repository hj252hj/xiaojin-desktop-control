"""GCU 桥 —— 把 Gemini-computeruse 的后台操作 / UIA 元素级操作 / 中文输入
并入小槿桌面控制服务，与原生 winapi 能力合成为一套接口。

分工：
  * 原生 winapi（快）：截图、点击、按键、英文打字、管理员窗口、SSH 配合装机；
  * GCU（本桥）：后台写值不抢前台、UIA 元素定位与调用、中文输入（Orca/Marvis
    这类吞模拟 Unicode 的应用也能进）。

安全边界：
  * 只连本机 127.0.0.1:8001 的 GCU 服务；
  * GCU 令牌用 DPAPI 从 GCU 的 token.dpapi 解出，只存在内存，不落盘、不回显；
  * 每次操作都走「租约 -> 操作 -> end_desktop_session」收尾，避免窗口锁残留；
  * GCU 侧策略（硬拒绝系统目录、删除类拒绝等）原样生效，本桥不绕过。
"""
import ctypes as ct
from ctypes import wintypes as wt
import glob
import json
import os
import threading
import time
from http.client import HTTPConnection
from pathlib import Path

import config as _config

_CFG = _config.load()
GCU_HOST = str(_CFG.get("gcu_host") or "127.0.0.1")
GCU_PORT = int(_CFG.get("gcu_port") or 8001)


def _resolve_state_dir():
    """定位 GCU 的 .state 目录（token.dpapi 所在）。

    顺序：环境变量 XIAOJIN_GCU_STATE_DIR -> config.json 的 gcu_state_dir
    -> 在 ~/gemini-cu 下按 */.state/token.dpapi 查找。
    """
    for cand in (os.environ.get("XIAOJIN_GCU_STATE_DIR"),
                 _CFG.get("gcu_state_dir")):
        if cand and (Path(cand) / "token.dpapi").exists():
            return Path(cand)
    hits = glob.glob(str(Path.home() / "gemini-cu" / "*" / ".state" / "token.dpapi"))
    hits += glob.glob(str(Path.home() / "gemini-cu" / "*" / "*" / ".state" / "token.dpapi"))
    if hits:
        return Path(hits[0]).parent
    # 找不到也返回一个约定路径，调用时报错信息会指出缺什么
    return Path.home() / "gemini-cu" / ".state"


GCU_STATE_DIR = _resolve_state_dir()
_TOKEN_PATH = GCU_STATE_DIR / "token.dpapi"


# ---------------------------------------------------------------- DPAPI

class _Blob(ct.Structure):
    _fields_ = [("size", wt.DWORD), ("data", ct.POINTER(ct.c_ubyte))]


_crypt32 = ct.WinDLL("crypt32", use_last_error=True)
_kernel32 = ct.WinDLL("kernel32", use_last_error=True)
_crypt32.CryptUnprotectData.argtypes = [
    ct.POINTER(_Blob), ct.c_void_p, ct.POINTER(_Blob), ct.c_void_p,
    ct.c_void_p, wt.DWORD, ct.POINTER(_Blob)]
_crypt32.CryptUnprotectData.restype = wt.BOOL
_kernel32.LocalFree.argtypes = [ct.c_void_p]
_kernel32.LocalFree.restype = ct.c_void_p


def _dpapi_unprotect(value: bytes) -> bytes:
    buf = (ct.c_ubyte * len(value)).from_buffer_copy(value)
    src = _Blob(len(value), buf)
    out = _Blob()
    if not _crypt32.CryptUnprotectData(ct.byref(src), None, None, None, None, 1, ct.byref(out)):
        raise OSError(ct.get_last_error(), "DPAPI 解密失败")
    try:
        return ct.string_at(out.data, out.size)
    finally:
        _kernel32.LocalFree(out.data)


class GcuError(Exception):
    pass


# ---------------------------------------------------------------- MCP 客户端

class GcuClient:
    """单例式 MCP 客户端：一条持久会话 + 全局锁串行化调用。

    GCU 的窗口租约是独占的，串行化可以避免本桥内部自相抢锁。
    """

    def __init__(self):
        self._lock = threading.RLock()
        self._headers = None
        self._token = None

    # -- 令牌与会话 --

    def _get_token(self, refresh=False):
        if self._token is None or refresh:
            if not _TOKEN_PATH.exists():
                raise GcuError("找不到 GCU 令牌文件 %s（GCU 未安装或未首次运行）" % _TOKEN_PATH)
            self._token = _dpapi_unprotect(_TOKEN_PATH.read_bytes()).decode("ascii")
        return self._token

    def _raw(self, body, timeout=90):
        conn = HTTPConnection(GCU_HOST, GCU_PORT, timeout=timeout)
        try:
            payload = json.dumps(body).encode("utf-8") if body is not None else None
            conn.request("POST", "/mcp", payload, self._headers)
            resp = conn.getresponse()
            data = resp.read()
            return resp.status, {k.lower(): v for k, v in resp.getheaders()}, data
        finally:
            conn.close()

    def _connect(self):
        self._headers = {
            "Authorization": "Bearer " + self._get_token(),
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        status, rh, data = self._raw({
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2025-11-25",
                       "clientInfo": {"name": "xiaojin-desktop-tool", "version": "1"},
                       "capabilities": {}}})
        if status != 200:
            raise GcuError("GCU initialize HTTP %d" % status)
        result = self._parse(data)
        self._headers["Mcp-Session-Id"] = rh["mcp-session-id"]
        self._headers["MCP-Protocol-Version"] = result["protocolVersion"]
        self._raw({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}})

    @staticmethod
    def _parse(data: bytes):
        events = [ln[6:] for ln in data.splitlines() if ln.startswith(b"data: ")]
        obj = json.loads(events[0] if events else data)
        if "result" not in obj:
            raise GcuError("GCU RPC 错误: %s" % json.dumps(obj.get("error"), ensure_ascii=False)[:300])
        return obj["result"]

    def _rpc(self, method, params=None):
        if self._headers is None or "Mcp-Session-Id" not in self._headers:
            self._connect()
        status, _rh, data = self._raw({"jsonrpc": "2.0", "id": 1, "method": method,
                                       "params": params or {}})
        if status == 401:
            self._get_token(refresh=True)
            self._headers = None
            self._connect()
            status, _rh, data = self._raw({"jsonrpc": "2.0", "id": 1, "method": method,
                                           "params": params or {}})
        if status != 200:
            # 会话可能已失效（GCU 重启等）：重连一次再试
            self._headers = None
            self._connect()
            status, _rh, data = self._raw({"jsonrpc": "2.0", "id": 1, "method": method,
                                           "params": params or {}})
            if status != 200:
                raise GcuError("GCU %s HTTP %d" % (method, status))
        return self._parse(data)

    def tool(self, name, args=None):
        with self._lock:
            r = self._rpc("tools/call", {"name": name, "arguments": args or {}})
        if r.get("isError"):
            text = ""
            for c in r.get("content") or []:
                if isinstance(c, dict) and c.get("text"):
                    text += c["text"]
            raise GcuError(text[:600] or ("%s 失败" % name))
        return r

    @staticmethod
    def _sc(r):
        return r.get("structuredContent") or {}

    # -- 窗口与租约 --

    def _candidates(self, process=None, title=None, foreground=False):
        wins = self._sc(self.tool("list_windows")).get("windows") or []
        if foreground:
            fg = [w for w in wins if w.get("foreground")]
            if not fg:
                raise GcuError("找不到前台窗口")
            return fg
        cands = []
        for w in wins:
            if process and process.lower() in (w.get("process") or "").lower():
                cands.append(w)
            elif title and title.lower() in (w.get("title") or "").lower():
                cands.append(w)
        if not cands:
            raise GcuError("找不到窗口: process=%r title=%r" % (process, title))
        # 非最小化优先；同进程多窗口时逐个尝试（见 background_write）
        cands.sort(key=lambda w: bool(w.get("minimized")))
        return cands

    def _find_window(self, process=None, title=None, foreground=False):
        return self._candidates(process, title, foreground)[0]

    def _lease(self, process=None, title=None, foreground=False, background=True):
        win = self._find_window(process, title, foreground)
        return self._lease_window(win, background)

    def _lease_window(self, win, background=True):
        args = {"window": win["window"], "background": background}
        try:
            r = self.tool("select_window", args)
        except GcuError as e:
            if "LOCK_HELD" not in str(e):
                raise
            # 有残留租约：等锁释放后重试一次
            try:
                self.tool("hub_lock", {"action": "acquire", "wait_timeout_s": 15})
            except GcuError:
                pass
            time.sleep(1)
            r = self.tool("select_window", args)
        sc = self._sc(r)
        lease = sc.get("lease")
        if not lease:
            raise GcuError("select_window 未返回 lease: %s" % json.dumps(sc, ensure_ascii=False)[:300])
        return lease, sc.get("desktop_session"), win

    def _end(self, desktop_session):
        if not desktop_session:
            return
        try:
            self.tool("end_desktop_session", {"desktop_session": desktop_session})
        except GcuError:
            pass

    @staticmethod
    def _native_readback(process=None, title=None):
        """用本服务原生 UIA 扫描匹配窗口的文本，作为 GCU 回读的兜底。"""
        try:
            import uia
            import winapi
            texts = []
            for w in winapi.list_windows():
                if process and process.lower() not in (w.get("process") or "").lower():
                    continue
                if title and title.lower() not in (w.get("title") or "").lower():
                    continue
                try:
                    d = uia.dump(hwnd=w["hwnd"], depth=10, max_nodes=400)
                except Exception:
                    continue
                def walk(node):
                    if isinstance(node, dict):
                        for k in ("value", "text", "name"):
                            v = node.get(k)
                            if isinstance(v, str) and v:
                                texts.append(v)
                        for v in node.values():
                            walk(v)
                    elif isinstance(node, list):
                        for v in node:
                            walk(v)
                walk(d)
            return "\n".join(texts)
        except Exception:
            return ""

    # -- 高层操作 --

    def health(self):
        try:
            wins = self._sc(self.tool("list_windows")).get("windows") or []
            return {"reachable": True, "windows": len(wins),
                    "endpoint": "http://%s:%d/mcp" % (GCU_HOST, GCU_PORT),
                    "state_dir": str(GCU_STATE_DIR)}
        except Exception as e:
            return {"reachable": False, "error": str(e)[:300],
                    "state_dir": str(GCU_STATE_DIR)}

    def inspect(self, process=None, title=None, max_nodes=200, max_depth=14):
        lease, ds, win = self._lease(process, title, background=True)
        try:
            r = self.tool("inspect_background_window",
                          {"lease": lease, "max_nodes": max_nodes, "max_depth": max_depth})
            sc = self._sc(r)
            elems = []
            for e in sc.get("elements") or []:
                elems.append({
                    "name": e.get("name"), "control_type": e.get("control_type"),
                    "automation_id": e.get("automation_id"), "rect": e.get("rect"),
                    "enabled": e.get("enabled"), "offscreen": e.get("offscreen"),
                    "runtime_id": e.get("runtime_id"), "depth": e.get("depth"),
                    "value": (e.get("value") or "")[:200] if e.get("value") else None,
                })
            return {"window": win, "elements": elems, "count": len(elems),
                    "truncated": sc.get("truncated"),
                    "document_text": (sc.get("document_text") or "")[:2000]}
        finally:
            self._end(ds)

    def background_write(self, text, process=None, title=None, control_name=None):
        """后台把文本写入目标窗口的编辑控件，不抢前台、不动鼠标。

        同进程多窗口时逐个候选尝试，直到找到带编辑控件的窗口。
        """
        last_err = None
        for win in self._candidates(process, title):
            lease, ds, win = self._lease_window(win, background=True)
            try:
                sc = self._sc(self.tool("inspect_background_window",
                                        {"lease": lease, "max_nodes": 200, "max_depth": 14}))
                elems = sc.get("elements") or []
                edits = [e for e in elems
                         if str(e.get("control_type", "")).lower() in ("edit", "document", "combobox")]
                if control_name:
                    named = [e for e in edits if control_name.lower() in (e.get("name") or "").lower()]
                    if named:
                        edits = named
                if not edits:
                    last_err = GcuError("窗口 %s 没有可写编辑控件" % (win.get("process"),))
                    continue
                def area(e):
                    rc = e.get("rect") or [0, 0, 0, 0]
                    return (rc[2] - rc[0]) * (rc[3] - rc[1])
                target = max(edits, key=area)
                r = self.tool("background_set_value",
                              {"lease": lease, "runtime_id": target["runtime_id"], "text": text})
                sc2 = self._sc(r)
                # 回读验证：GCU inspect 的 document_text/value 有时为空，
                # 依次用 GCU observe 文本、原生 UIA 扫描兜底。
                def norm(s):
                    return (s or "").replace("\r\n", "\n").replace("\r", "\n")
                hay = ""
                sc3 = self._sc(self.tool("inspect_background_window",
                                         {"lease": lease, "max_nodes": 200, "max_depth": 14}))
                hay += norm(sc3.get("document_text"))
                hit = [e for e in (sc3.get("elements") or [])
                       if e.get("runtime_id") == target["runtime_id"]]
                if hit:
                    hay += "\n" + norm(hit[0].get("value"))
                if norm(text)[:32] not in hay:
                    try:
                        obs = self.tool("observe_window",
                                        {"lease": lease, "include_text": True,
                                         "include_ocr": True,
                                         "include_screenshot": False})
                        for c in obs.get("content") or []:
                            if isinstance(c, dict) and c.get("text"):
                                hay += "\n" + norm(c["text"])
                        hay += "\n" + norm(json.dumps(self._sc(obs), ensure_ascii=False))
                    except GcuError:
                        pass
                if norm(text)[:32] not in hay:
                    hay += "\n" + norm(self._native_readback(process, title))
                def squash(s):
                    return "".join(ch for ch in s if ch.isalnum())
                verified = (norm(text) in hay or norm(text)[:32] in hay
                            or squash(norm(text)[:32]) in squash(hay))
                return {"window": win,
                        "target": {"name": target.get("name"),
                                   "control_type": target.get("control_type"),
                                   "rect": target.get("rect")},
                        "foreground_changed": sc2.get("foreground_changed"),
                        "verified": verified,
                        "readback": hay.strip()[:500]}
            finally:
                self._end(ds)
        raise last_err or GcuError("目标窗口没有可写编辑控件（UIA 树里找不到 Edit/Document）")

    def type_into(self, text, process=None, title=None, foreground=False):
        """用 GCU 的 type_text 输入（中文可进 Orca/Marvis）。前台操作。"""
        lease, ds, win = self._lease(process, title, foreground=foreground, background=False)
        try:
            r = self.tool("type_text", {"lease": lease, "text": text})
            sc = self._sc(r)
            return {"window": win, "delivered": sc.get("delivered"),
                    "characters": sc.get("characters")}
        finally:
            self._end(ds)

    def invoke(self, name, process=None, title=None):
        """后台调用目标窗口里指定名字的控件（如按钮）。"""
        lease, ds, win = self._lease(process, title, background=True)
        try:
            sc = self._sc(self.tool("inspect_background_window",
                                    {"lease": lease, "max_nodes": 200, "max_depth": 16}))
            elems = sc.get("elements") or []
            exact = [e for e in elems if (e.get("name") or "") == name]
            part = [e for e in elems if name.lower() in (e.get("name") or "").lower()]
            cands = exact or part
            if not cands:
                raise GcuError("找不到名为 %r 的控件" % name)
            target = cands[0]
            r = self.tool("background_invoke",
                          {"lease": lease, "runtime_id": target["runtime_id"]})
            return {"window": win,
                    "target": {"name": target.get("name"),
                               "control_type": target.get("control_type"),
                               "rect": target.get("rect")},
                    "result": self._sc(r)}
        finally:
            self._end(ds)


CLIENT = GcuClient()
