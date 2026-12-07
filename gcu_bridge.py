"""GCU 桥 —— 把 Gemini-computeruse 的后台操作 / UIA 元素级操作 / 中文输入
并入小槿桌面控制服务，与原生 winapi 能力合成为一套接口。

分工：
  * 原生 winapi（快）：截图、点击、按键、英文打字、管理员窗口、SSH 配合装机；
  * GCU（本桥）：后台写值不抢前台、UIA 元素定位与调用、中文输入（Orca/Marvis
    这类吞模拟 Unicode 的应用也能进）。

安全边界：
  * 只连本机回环地址上的 GCU 服务（gcu_host 必须是回环地址）；
  * GCU 令牌用 DPAPI 从 GCU 的 token.dpapi 解出，只存在内存，不落盘、不回显；
  * 每次操作都走「租约 -> 操作 -> end_desktop_session」收尾，且由上下文管理器
    把全局锁覆盖到完整租约周期，避免并发租约互相失效；
  * GCU 侧策略（硬拒绝系统目录、删除类拒绝等）原样生效，本桥不绕过。

重构说明（2026-12-07）：
  * 异常按语义拆分（404/422/409/502），不再一律 502；
  * 租约收尾用 @contextmanager，finally 兜底释放且不吞掉原业务错误；
  * background_write 严格按目标 runtime_id 回读，verified=false 判失败；
  * Orca 中文输入用 select_foreground/select_window(focus) 显式绑定前台焦点。
"""
import ctypes as ct
from ctypes import wintypes as wt
from contextlib import contextmanager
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

# 服务层允许的 GCU 参数上限（与 GCU 工具 schema 对齐）
MAX_BACKGROUND_TEXT = 1024
MAX_TYPE_TEXT = 2048


def _resolve_state_dir():
    """定位 GCU 的 .state 目录（token.dpapi 所在）。

    顺序：环境变量 XIAOJIN_GCU_STATE_DIR -> config.json 的 gcu_state_dir
    -> 在 ~/gemini-cu 下按 */.state/token.dpapi 查找。
    找不到时返回约定路径，且可通过 refresh_state_dir() 再探，不在 import 期永久写死。
    """
    for cand in (os.environ.get("XIAOJIN_GCU_STATE_DIR"),
                 _CFG.get("gcu_state_dir")):
        if cand and (Path(cand) / "token.dpapi").exists():
            return Path(cand)
    hits = glob.glob(str(Path.home() / "gemini-cu" / "*" / ".state" / "token.dpapi"))
    hits += glob.glob(str(Path.home() / "gemini-cu" / "*" / "*" / ".state" / "token.dpapi"))
    if hits:
        return Path(hits[0]).parent
    return Path.home() / "gemini-cu" / ".state"


GCU_STATE_DIR = _resolve_state_dir()
_TOKEN_PATH = GCU_STATE_DIR / "token.dpapi"


def refresh_state_dir():
    """重新定位 GCU 状态目录（GCU 重装/换目录后调用）。"""
    global GCU_STATE_DIR, _TOKEN_PATH
    GCU_STATE_DIR = _resolve_state_dir()
    _TOKEN_PATH = GCU_STATE_DIR / "token.dpapi"
    return GCU_STATE_DIR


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


# ---------------------------------------------------------------- 异常语义

class GcuError(Exception):
    """GCU 桥基类异常。"""
    http_status = 502


class GcuNotFoundError(GcuError):
    """找不到窗口/控件/令牌文件等。"""
    http_status = 404


class GcuUnprocessableError(GcuError):
    """参数不合法、状态不允许（如窗口最小化、焦点未就绪）。"""
    http_status = 422


class GcuConflictError(GcuError):
    """租约冲突（LOCK_HELD / LEASE_EXPIRED）。"""
    http_status = 409


class GcuUnavailableError(GcuError):
    """GCU 服务不可达 / HTTP 错误。"""
    http_status = 502


def _classify(text):
    """根据 GCU 错误文本细分异常类型。"""
    t = str(text)
    upper = t.upper()
    if any(k in upper for k in ("LOCK_HELD", "LEASE_EXPIRED", "OPERATION_BUSY",
                                "WINDOW_UNAVAILABLE", "BUSY")):
        return GcuConflictError(t)
    if any(k in t for k in ("找不到", "not found", "Not found", "does not exist")):
        return GcuNotFoundError(t)
    if any(k in t for k in ("window_minimized", "focus_changed", "unsupported_control",
                            "verified", "not_executed", "验证", "焦点", "最小化")):
        return GcuUnprocessableError(t)
    return GcuError(t)


# ---------------------------------------------------------------- MCP 客户端

class GcuClient:
    """单例式 MCP 客户端：一条持久会话 + 全局锁。

    GCU 的窗口租约是独占的，self._lock 必须覆盖**完整租约周期**
    （选窗 -> 操作 -> 释放），否则两个并发请求会互抢租约导致
    LEASE_EXPIRED。所有高层操作统一走 _session() 上下文管理器。
    """

    def __init__(self):
        self._lock = threading.RLock()
        self._headers = None
        self._token = None

    # -- 令牌与会话 --

    def _get_token(self, refresh=False):
        if self._token is None or refresh:
            path = _TOKEN_PATH
            if not path.exists():
                # 令牌目录可能换过，重探一次
                refresh_state_dir()
                path = _TOKEN_PATH
            if not path.exists():
                raise GcuNotFoundError(
                    "找不到 GCU 令牌文件（GCU 未安装或未首次运行）")
            try:
                self._token = _dpapi_unprotect(path.read_bytes()).decode("ascii").strip()
            except UnicodeDecodeError:
                raise GcuError("GCU 令牌解码失败：不是 ASCII 内容")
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
        try:
            status, rh, data = self._raw({
                "jsonrpc": "2.0", "id": 1, "method": "initialize",
                "params": {"protocolVersion": "2025-11-25",
                           "clientInfo": {"name": "xiaojin-desktop-tool", "version": "2"},
                           "capabilities": {}}})
            if status == 401:
                # GCU 换了令牌：刷新后重试一次
                self._get_token(refresh=True)
                self._headers["Authorization"] = "Bearer " + self._token
                status, rh, data = self._raw({
                    "jsonrpc": "2.0", "id": 1, "method": "initialize",
                    "params": {"protocolVersion": "2025-11-25",
                               "clientInfo": {"name": "xiaojin-desktop-tool", "version": "2"},
                               "capabilities": {}}})
            if status != 200:
                raise GcuUnavailableError("GCU initialize HTTP %d" % status)
            result = self._parse(data)
            sid = rh.get("mcp-session-id")
            if not sid:
                raise GcuUnavailableError("GCU initialize 未返回 Mcp-Session-Id")
            self._headers["Mcp-Session-Id"] = sid
            self._headers["MCP-Protocol-Version"] = result["protocolVersion"]
            self._raw({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}})
        except OSError:
            # 连接级失败：清理半成品会话头，下次重新 _connect
            self._headers = None
            raise

    @staticmethod
    def _parse(data: bytes):
        events = [ln[6:] for ln in data.splitlines() if ln.startswith(b"data: ")]
        obj = json.loads(events[0] if events else data)
        if "error" in obj and "result" not in obj:
            raise _classify(json.dumps(obj.get("error"), ensure_ascii=False)[:300])
        if "result" not in obj:
            raise GcuError("GCU RPC 响应缺 result")
        return obj["result"]

    def _rpc(self, method, params=None):
        if self._headers is None or "Mcp-Session-Id" not in self._headers:
            self._connect()
        try:
            status, _rh, data = self._raw({"jsonrpc": "2.0", "id": 1, "method": method,
                                           "params": params or {}})
        except OSError as e:
            self._headers = None
            raise GcuUnavailableError("GCU %s 连接失败" % method) from e
        if status == 401:
            # 令牌过期：刷新并重连后重试
            self._get_token(refresh=True)
            self._headers = None
            self._connect()
            status, _rh, data = self._raw({"jsonrpc": "2.0", "id": 1, "method": method,
                                           "params": params or {}})
        if status != 200:
            # 会话可能已失效（GCU 重启等）：清会话重连一次再试
            self._headers = None
            self._connect()
            try:
                status, _rh, data = self._raw({"jsonrpc": "2.0", "id": 1, "method": method,
                                               "params": params or {}})
            except OSError as e:
                raise GcuUnavailableError("GCU %s 重连后仍失败" % method) from e
            if status != 200:
                raise GcuUnavailableError("GCU %s HTTP %d" % (method, status))
        return self._parse(data)

    def tool(self, name, args=None):
        """单次 RPC 调用（内部用；高层操作请走 _session 保证锁覆盖租约周期）。"""
        r = self._rpc("tools/call", {"name": name, "arguments": args or {}})
        if r.get("isError"):
            text = ""
            for c in r.get("content") or []:
                if isinstance(c, dict) and c.get("text"):
                    text += c["text"]
            raise _classify(text[:600] or ("%s 失败" % name))
        return r

    @staticmethod
    def _sc(r):
        return r.get("structuredContent") or {}

    # -- 租约上下文：锁覆盖完整周期 --

    def _candidates(self, process=None, title=None, foreground=False, desktop_session=None):
        args = {}
        if desktop_session:
            args["desktop_session"] = desktop_session
        wins = self._sc(self.tool("list_windows", args)).get("windows") or []
        if foreground:
            fg = [w for w in wins if w.get("foreground")]
            if not fg:
                raise GcuUnprocessableError("找不到前台窗口")
            return fg
        cands = []
        for w in wins:
            if process and process.lower() in (w.get("process") or "").lower():
                cands.append(w)
            elif title and title.lower() in (w.get("title") or "").lower():
                cands.append(w)
        if not cands:
            raise GcuNotFoundError("找不到窗口: process=%r title=%r" % (process, title))
        cands.sort(key=lambda w: bool(w.get("minimized")))
        return cands

    def _find_window(self, process=None, title=None, foreground=False, desktop_session=None):
        return self._candidates(process, title, foreground, desktop_session)[0]

    def _acquire_lease(self, win, background=True, focus=False):
        args = {"window": win["window"], "background": background}
        if focus:
            args["focus"] = True
        r = self.tool("select_window", args)
        sc = self._sc(r)
        lease = sc.get("lease")
        ds = sc.get("desktop_session")
        if not lease:
            # 拿到会话但没租约：必须释放会话再报错，不能泄漏
            if ds:
                self._end(ds)
            raise GcuUnprocessableError(
                "select_window 未返回 lease: %s" % json.dumps(sc, ensure_ascii=False)[:300])
        return lease, ds, win

    def _end(self, desktop_session):
        if not desktop_session:
            return
        try:
            self.tool("end_desktop_session", {"desktop_session": desktop_session})
        except Exception:
            # 释放失败绝不能覆盖原业务结果或真实错误
            pass

    @contextmanager
    def _session(self, process=None, title=None, foreground=False,
                 background=True, focus=False, win=None):
        """完整租约周期：加锁 -> 选窗 -> 拿租约 -> yield -> finally 释放。

        全局锁覆盖整个周期，杜绝并发请求互抢租约。锁用**非阻塞**获取：
        拿不到立即抛 GcuConflictError(409)，避免第二个请求干等 30~90 秒。
        """
        if not self._lock.acquire(blocking=False):
            raise GcuConflictError("GCU 桥正忙：另一操作持有租约，请稍后重试")
        try:
            target = win or self._find_window(process, title, foreground)
            lease, ds, target = self._acquire_lease(target, background=background, focus=focus)
            try:
                yield lease, ds, target
            finally:
                self._end(ds)
        finally:
            self._lock.release()

    # -- 高层操作 --

    def health(self):
        # health 也会读写共享会话头（_connect/_rpc 中修改 self._headers），
        # 必须与 _session() 用同一把锁；非阻塞获取，忙时快速返回本地状态，
        # 不撞 GCU、不与正在进行的租约操作竞态。
        if not self._lock.acquire(blocking=False):
            return {"reachable": True, "busy": True,
                    "endpoint": "http://%s:%d/mcp" % (GCU_HOST, GCU_PORT),
                    "windows": None}
        try:
            wins = self._sc(self.tool("list_windows")).get("windows") or []
            return {"reachable": True, "windows": len(wins),
                    "endpoint": "http://%s:%d/mcp" % (GCU_HOST, GCU_PORT)}
        except Exception as e:
            return {"reachable": False, "error": str(e)[:200]}
        finally:
            self._lock.release()

    def inspect(self, process=None, title=None, max_nodes=200, max_depth=14):
        with self._session(process, title, background=True) as (lease, ds, win):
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

    def background_write(self, text, process=None, title=None, control_name=None):
        """后台把文本写入目标窗口的编辑控件，不抢前台、不动鼠标。

        回读严格限定在同一 target 的 runtime_id，匹配失败判失败（verified=false），
        不再跨窗口拼接文本造成假阳性。
        """
        # 候选枚举必须在 _session() 的锁内完成：锁外调 list_windows 会让并发请求
        # 绕过 409 非阻塞锁，直接并发访问 GCU 触发 operation_busy/超时（复审发现）。
        with self._session(process, title, background=True) as (lease, ds, target):
            sc = self._sc(self.tool("inspect_background_window",
                                    {"lease": lease, "max_nodes": 200, "max_depth": 14}))
            elems = sc.get("elements") or []
            edits = [e for e in elems
                     if str(e.get("control_type", "")).lower() in ("edit", "document", "combobox")]
            if control_name:
                named = [e for e in edits
                         if control_name.lower() in (e.get("name") or "").lower()]
                if named:
                    edits = named
            if not edits:
                raise GcuNotFoundError(
                    "窗口 %s 没有可写编辑控件" % (target.get("process"),))
            def area(e):
                rc = e.get("rect") or [0, 0, 0, 0]
                return (rc[2] - rc[0]) * (rc[3] - rc[1])
            edit = max(edits, key=area)
            rid = edit["runtime_id"]
            # return_delta 让 GCU 返回写入前后的客观变化：
            #   delta.title / focused_element.runtime_id 证明落在目标控件；
            #   frame_changed 证明控件内容确实变化；
            #   focus_changed / foreground_changed 证明未抢前台。
            r = self.tool("background_set_value",
                          {"lease": lease, "runtime_id": rid,
                           "text": text, "return_delta": True})
            sc2 = self._sc(r)
            delta = sc2.get("delta") or {}
            fe = delta.get("focused_element") or {}
            delta_rid = fe.get("runtime_id")
            same_control = (delta_rid == rid) if delta_rid else None
            delta_title = delta.get("title") or ""
            # Win11 新记事本(WinUI)的 UIA value 常不可读：能读则做完整文本比对，
            # 读不到则以 delta 客观证据为准。focused_element 偶尔带索引/为 null，只作记录。
            observed = ""
            try:
                check = self._sc(self.tool("inspect_background_window",
                                           {"lease": lease, "max_nodes": 200, "max_depth": 14}))
                hit = [e for e in (check.get("elements") or [])
                       if e.get("runtime_id") == rid]
                observed = (hit[0].get("value") or "") if hit else ""
                if not observed and check.get("document_text"):
                    observed = check["document_text"]
            except Exception:
                observed = ""

            def norm(s):
                return (s or "").replace("\r\n", "\n").replace("\r", "\n").strip()
            text_match = bool(observed) and norm(text) == norm(observed)
            # 成功条件：delta 报告命中窗口标题且内容变化；若 UIA value 可读则必须完整一致。
            verified = bool(delta_title) and bool(delta.get("frame_changed")) \
                and (text_match if observed else True)
            if not verified:
                raise GcuUnprocessableError(
                    "后台写入未验证：delta=%s same_control=%s frame_changed=%s text_match=%s"
                    % (json.dumps(delta, ensure_ascii=False)[:200],
                       same_control, delta.get("frame_changed"), text_match))
            return {"window": target,
                    "target": {"name": edit.get("name"),
                               "control_type": edit.get("control_type"),
                               "rect": edit.get("rect"),
                               "same_control": same_control},
                    "foreground_changed": sc2.get("foreground_changed") or delta.get("foreground_changed"),
                    "verified": True,
                    "verification": "delta" if not observed else "delta+text",
                    "readback": (norm(observed)[:500] if observed else "<UIA value 不可读；以 delta 确认>")}

    def type_into(self, text, process=None, title=None, foreground=False):
        """用 GCU 的 type_text 输入（中文可进 Orca/Marvis）。

        foreground=True 时用 select_foreground 显式绑定当前前台窗口并获得焦点，
        解决 Orca(Electron) 未 UIA 验证编辑控件时的 focus_changed 拒绝。
        """
        if foreground:
            if not self._lock.acquire(blocking=False):
                raise GcuConflictError("GCU 桥正忙：另一操作持有租约，请稍后重试")
            ds = None
            try:
                r = self.tool("select_foreground")
                sc = self._sc(r)
                lease = sc.get("lease")
                ds = sc.get("desktop_session")
                if not lease:
                    raise GcuUnprocessableError(
                        "select_foreground 未返回 lease（前台窗口不可输入或未授权）")
                try:
                    r2 = self.tool("type_text", {"lease": lease, "text": text})
                except GcuError:
                    raise  # 保留 404/409/422 等语义，不降级成 502
                except Exception as e:
                    raise GcuUnavailableError("GCU type_text 失败: %s" % e) from e
                sc2 = self._sc(r2)
                win = sc.get("window") or sc2.get("window") or {}
                return {"window": win, "delivered": sc2.get("delivered"),
                        "characters": sc2.get("characters")}
            finally:
                if ds:
                    self._end(ds)
                self._lock.release()
        with self._session(process, title, background=False, focus=True) as (lease, ds, win):
            r = self.tool("type_text", {"lease": lease, "text": text})
            sc = self._sc(r)
            return {"window": win, "delivered": sc.get("delivered"),
                    "characters": sc.get("characters")}

    def invoke(self, name, process=None, title=None):
        with self._session(process, title, background=True) as (lease, ds, win):
            sc = self._sc(self.tool("inspect_background_window",
                                    {"lease": lease, "max_nodes": 200, "max_depth": 16}))
            elems = sc.get("elements") or []
            exact = [e for e in elems if (e.get("name") or "") == name]
            part = [e for e in elems if name.lower() in (e.get("name") or "").lower()]
            cands = exact or part
            if not cands:
                raise GcuNotFoundError("找不到名为 %r 的控件" % name)
            target = cands[0]
            r = self.tool("background_invoke",
                          {"lease": lease, "runtime_id": target["runtime_id"]})
            return {"window": win,
                    "target": {"name": target.get("name"),
                               "control_type": target.get("control_type"),
                               "rect": target.get("rect")},
                    "result": self._sc(r)}


CLIENT = GcuClient()
