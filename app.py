"""小槿桌面控制服务 —— 本地 HTTP + JSON，供远程 AI 智能体经 SSH 隧道调用。

安全边界：
  * 只监听 127.0.0.1；
  * 每个请求必须带 X-Token（或 Authorization: Bearer），与 config.json 比对；
  * 校验失败统一 401，不回显 token 内容。

坐标约定：
  * /screenshot 返回的图片可能被等比缩小到 max_width 宽；
  * 输入类接口（/click /move /scroll /focus 的坐标）一律使用**截图缩放坐标系**；
  * 服务端按最近一次全屏截图的 (ox, oy, scale) 换算成物理像素；
  * 调用方也可以在请求体里显式给 ox/oy/scale，覆盖缓存。
"""
import hmac
import os
import sys
import threading
import time
from typing import Optional

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel

import config
import gcu_bridge
import screenshot
import winapi

CFG = config.load()
DPI_MODE = winapi.set_dpi_aware()

app = FastAPI(title="xiaojin-desktop-tool", docs_url=None, redoc_url=None,
              openapi_url=None)

# ---------------------------------------------------------------- 坐标缓存

_coord_lock = threading.Lock()
_last_coord = {"ox": 0, "oy": 0, "scale": 1.0, "at": 0.0,
               "source": "none", "image": {"w": 0, "h": 0}}


def _remember_coord(meta, source):
    """把一次截图（全屏或区域）的坐标基准记下来，供后续输入接口换算。"""
    global _last_coord
    phys = meta["physical"]
    with _coord_lock:
        _last_coord = {"ox": phys["x"], "oy": phys["y"],
                       "scale": meta["scale"], "at": time.time(),
                       "source": source, "image": dict(meta["image"])}


def _ensure_coord():
    """首次使用且还没有任何截图基准时，用一次全屏 region_meta 初始化。

    不再默认 scale=1.0：2560 宽的屏缩到 1280 时 scale 是 0.5，
    按 1.0 换算会把点击位置整体放大一倍。
    """
    with _coord_lock:
        if _last_coord["source"] != "none":
            return
    _remember_coord(
        screenshot.region_meta(max_width=CFG["max_width"]), "full")


_COORD_KEYS = ("ox", "oy", "scale")


def _coord(body):
    """取 (ox, oy, scale)。

    规则：ox/oy/scale 要么三者齐传（显式指定基准），要么都不传（用最近截图缓存）。
    只传一部分会静默错位，直接报错。
    """
    if body is not None:
        given = [k for k in _COORD_KEYS if body.get(k) is not None]
        if given:
            if len(given) != 3:
                missing = [k for k in _COORD_KEYS if k not in given]
                raise ValueError(
                    "ox/oy/scale 必须三者齐传，缺少 %s" % ", ".join(missing))
            sc = float(body["scale"])
            if sc <= 0:
                raise ValueError("scale 必须为正数，收到 %r" % body["scale"])
            return int(body["ox"]), int(body["oy"]), sc

    _ensure_coord()
    with _coord_lock:
        c = dict(_last_coord)
    return c["ox"], c["oy"], c["scale"]


_ensure_coord()


def _phys(body, x, y):
    ox, oy, scale = _coord(body)
    return int(round(ox + float(x) / scale)), int(round(oy + float(y) / scale))


# ---------------------------------------------------------------- 鉴权

def _token_of(request: Request):
    t = request.headers.get("x-token")
    if t:
        return t
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return ""


@app.middleware("http")
async def auth_middleware(request: Request, call_next):
    provided = _token_of(request)
    if not provided or not hmac.compare_digest(provided, CFG["token"]):
        return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401)
    client = request.client.host if request.client else ""
    if client not in ("127.0.0.1", "::1", "localhost"):
        return JSONResponse({"ok": False, "error": "loopback only"}, status_code=403)
    return await call_next(request)


def _err(msg, code=400):
    return JSONResponse({"ok": False, "error": str(msg)}, status_code=code)


def _ok(payload=None):
    data = {"ok": True}
    if payload:
        data.update(payload)
    return data


# ---------------------------------------------------------------- 请求模型

class ClickBody(BaseModel):
    x: float
    y: float
    button: str = "left"
    double: bool = False
    ox: Optional[float] = None
    oy: Optional[float] = None
    scale: Optional[float] = None


class MoveBody(BaseModel):
    x: float
    y: float
    ox: Optional[float] = None
    oy: Optional[float] = None
    scale: Optional[float] = None


class ScrollBody(BaseModel):
    x: float
    y: float
    delta: int
    ox: Optional[float] = None
    oy: Optional[float] = None
    scale: Optional[float] = None


class TypeBody(BaseModel):
    # 长度上限由服务端配置 CFG["max_text_length"] 在接口里校验，
    # 这里不写死，否则改 config.json 调不大上限。
    text: str
    method: str = "unicode"   # unicode | clipboard
    engine: str = "native"    # native=winapi 模拟输入 | gcu=GCU type_text（中文可进 Orca/Marvis）
    dry_run: bool = False     # 只做校验和诊断，不真的注入按键


class KeyBody(BaseModel):
    keys: str


class FocusBody(BaseModel):
    title: Optional[str] = None
    hwnd: Optional[int] = None
    exact: bool = False


# ---------------------------------------------------------------- 接口

@app.get("/health")
def health():
    vx, vy, vw, vh = winapi.virtual_screen()
    return _ok({"service": "xiaojin-desktop-tool", "dpi": DPI_MODE,
                "screen": {"x": vx, "y": vy, "w": vw, "h": vh},
                "python": sys.executable,
                "venv": sys.prefix,
                "pid": os.getpid(),
                "elevated": winapi.is_elevated(),
                # 能力标记：客户端据此判断 /type 是否支持 dry_run。
                # 老版本没有这个字段，客户端看到缺失就绝不能发会真打字的请求。
                "dry_run_supported": True,
                # GCU 桥能力标记：/gcu/* 接口与 /type engine=gcu 可用
                "gcu_bridge": True,
                "time": time.time()})


@app.get("/privilege")
def privilege():
    """自检：本服务能否向某个窗口注入输入。

    Windows UIPI 会拦掉低完整性级别进程向高完整性级别窗口发送的
    SendInput。接口返回 200 ok 但目标窗口毫无反应，通常就是这个原因。
    """
    target = None
    try:
        hwnd = winapi.get_foreground_window()
        if hwnd:
            target = winapi.probe_window_access(hwnd)
    except Exception as e:
        target = {"error": str(e)}
    me = {
        "pid": os.getpid(),
        "elevated": winapi.is_elevated(),
        "integrity": winapi.process_integrity(os.getpid()),
    }
    can = None
    if target and target.get("can_open_token") is not None:
        # 两条判据都成立才算能注入：token 打得开，且 UIPI 没拦
        can = bool(target["can_open_token"]) or bool(me["elevated"])
        if target.get("uipi_blocked"):
            can = False
    return _ok({
        "self": me,
        "foreground": target,
        "can_inject_to_foreground": can,
        "hint": ("若 can_inject_to_foreground=false，说明目标窗口以更高权限运行，"
                 "本服务需要以管理员身份运行才能控制它：运行 start-elevated.bat"),
    })


@app.get("/screenshot")
def shot(x: int = None, y: int = None, w: int = None, h: int = None,
         quality: int = None):
    try:
        q = CFG["jpeg_quality"] if quality is None else max(10, min(95, quality))
        t0 = time.perf_counter()
        s = screenshot.grab(x, y, w, h, CFG["max_width"], q)
        # 全屏和区域截图都更新坐标缓存：调用方拿到哪张图，就按哪张图的基准换算
        is_full = x is None and y is None and w is None and h is None
        _remember_coord(s.meta(), "full" if is_full else "region")
        cost = (time.perf_counter() - t0) * 1000
    except ValueError as e:
        return _err(e)
    except Exception as e:
        return _err("截图失败: %s" % e, 500)

    headers = {
        "X-Scale": str(s.scale),
        "X-Origin-X": str(s.phys_x),
        "X-Origin-Y": str(s.phys_y),
        "X-Image-W": str(s.image_w),
        "X-Image-H": str(s.image_h),
        "X-Physical-W": str(s.phys_w),
        "X-Physical-H": str(s.phys_h),
        "X-Coord-Source": "full" if is_full else "region",
        "X-Cost-Ms": "%.1f" % cost,
        "Cache-Control": "no-store",
    }
    return Response(content=s.jpeg, media_type="image/jpeg", headers=headers)


@app.get("/screenshot/meta")
def shot_meta(x: int = None, y: int = None, w: int = None, h: int = None):
    """只返回坐标换算信息，不抓图、不编码（省带宽和省时间）。"""
    try:
        m = screenshot.region_meta(x, y, w, h, CFG["max_width"])
    except ValueError as e:
        return _err(e)
    return _ok(m)


@app.get("/coord")
def coord_state():
    """查看当前输入接口使用的坐标基准（排查点击偏移用）。"""
    _ensure_coord()
    with _coord_lock:
        c = dict(_last_coord)
    return _ok({"ox": c["ox"], "oy": c["oy"], "scale": c["scale"],
                "source": c["source"], "image": c["image"]})


@app.post("/click")
def click(body: ClickBody):
    # 注入前探测：点击会改变前台窗口，之后探测会漏报
    blocked = _uipi_note()
    try:
        px, py = _phys(body.model_dump(), body.x, body.y)
        r = winapi.click(px, py, body.button, body.double)
    except ValueError as e:
        return _err(e)
    except OSError as e:
        return _err(e, 500)
    payload = {"physical": r, "input": {"x": body.x, "y": body.y}}
    if blocked:
        payload.update(blocked)
    return _ok(payload)


@app.post("/move")
def move(body: MoveBody):
    # 不报 UIPI：光标移动是全局的，不受完整性级别限制，加了反而误导。
    try:
        px, py = _phys(body.model_dump(), body.x, body.y)
        r = winapi.move(px, py)
    except ValueError as e:
        return _err(e)
    return _ok({"physical": r, "input": {"x": body.x, "y": body.y}})


@app.post("/scroll")
def scroll(body: ScrollBody):
    if not -50 <= body.delta <= 50:
        return _err("delta 超出范围 [-50, 50]")
    blocked = _uipi_note()
    try:
        px, py = _phys(body.model_dump(), body.x, body.y)
        r = winapi.scroll(px, py, body.delta)
    except ValueError as e:
        return _err(e)
    payload = {"physical": r, "input": {"x": body.x, "y": body.y}}
    if blocked:
        payload.update(blocked)
    return _ok(payload)


@app.post("/type")
def type_text(body: TypeBody, request: Request):
    if not body.text:
        return _err("text 为空")
    if len(body.text) > CFG["max_text_length"]:
        return _err("text 超过 %d 字符" % CFG["max_text_length"])

    warn = _encoding_warning(body.text, request)

    method = (body.method or "unicode").lower()
    if method not in ("unicode", "clipboard"):
        return _err("method 只能是 unicode 或 clipboard")

    engine = (body.engine or "native").lower()
    if engine not in ("native", "gcu"):
        return _err("engine 只能是 native 或 gcu")

    if engine == "gcu":
        # GCU 引擎：对当前前台窗口用 GCU type_text 输入。
        # GCU type_text 上限 2048（比服务层 10000 更严），先预校验并返回 400。
        if len(body.text) > gcu_bridge.MAX_TYPE_TEXT:
            return _err("text 超过 GCU 输入上限 %d 字符" % gcu_bridge.MAX_TYPE_TEXT, 400)
        if body.dry_run:
            payload = {"engine": "gcu", "dry_run": True,
                       "method": method,
                       "would_type": len(body.text),
                       "codepoints": [ord(c) for c in body.text[:64]],
                       "hex": " ".join("%04X" % ord(c) for c in body.text[:64])}
            if len(body.text) > 64:
                payload["codepoints_truncated"] = True
            if warn:
                payload["encoding_warning"] = warn
            blocked = _uipi_note()
            if blocked:
                payload.update(blocked)
            return _ok(payload)
        # UIPI 诊断与其他输入分支保持一致
        blocked = _uipi_note()
        try:
            r = gcu_bridge.CLIENT.type_into(body.text, foreground=True)
        except gcu_bridge.GcuError as e:
            return _err("GCU 输入失败: %s" % _safe_error(e),
                        getattr(e, "http_status", 502))
        except Exception as e:
            return _err("GCU 输入失败: %s" % _safe_error(e), 502)
        payload = {"engine": "gcu", "result": r}
        if warn:
            payload["encoding_warning"] = warn
        if blocked:
            payload.update(blocked)
        return _ok(payload)

    # 注入前探测：打字不会换前台，但放在前面语义更清楚，也避免
    # 粘贴过程中前台被别的程序抢走时探测到错误的窗口。
    blocked = _uipi_note()

    if body.dry_run:
        # 只校验、只诊断，不碰键盘。测试和客户端预检都用这个。
        # codepoints 是关键证据：length 无法区分 "你好" 和 "??"（都是 2），
        # 码点可以。"你好" -> [20320, 22909]；"??" -> [63, 63]。
        payload = {"method": method, "dry_run": True,
                   "would_type": len(body.text),
                   "codepoints": [ord(c) for c in body.text[:64]],
                   "hex": " ".join("%04X" % ord(c) for c in body.text[:64])}
        if len(body.text) > 64:
            # 明确告知只回了前 64 个字符，避免调用方误以为整段都核对过了
            payload["codepoints_truncated"] = True
        if warn:
            payload["encoding_warning"] = warn
        if blocked:
            payload.update(blocked)
        return _ok(payload)

    try:
        if method == "clipboard":
            import clipboard_input
            r = clipboard_input.paste(body.text)
        else:
            r = winapi.type_unicode(body.text)
    except OSError as e:
        return _err(e, 500)

    payload = {"method": method, "result": r}
    if warn:
        payload["encoding_warning"] = warn
    # UIPI 预警：目标窗口权限更高时 SendInput 会被系统静默丢弃，
    # 接口照样返回 ok，调用方会以为打进去了，实际毫无反应。
    if blocked:
        payload.update(blocked)
    return _ok(payload)


def _uipi_note():
    """检查**当前前台**窗口是否被 UIPI 拦着，返回要附加到响应里的诊断字段。

    必须在注入**之前**调用：注入可能改变前台窗口（尤其 /click），
    之后探测就会看到另一个窗口，导致漏报。调用方看到
    blocked_by_uipi=true 就知道这次输入系统收下了但目标窗口收不到，
    需要把本服务以管理员身份重启（start-elevated.bat）。
    """
    try:
        hwnd = winapi.get_foreground_window()
        if not hwnd:
            return None
        t = winapi.probe_window_access(hwnd)
    except Exception:
        return None
    if not t.get("uipi_blocked") and t.get("can_open_token") is not False:
        return None
    return {
        "blocked_by_uipi": True,
        "blocked_target": {
            "hwnd": t.get("hwnd"),
            "process": t.get("process"),
            "pid": t.get("pid"),
            "reason": t.get("error") or "UIPI 拦截：目标完整性级别高于本服务",
            "fix": "以管理员身份重启服务：start-elevated.bat",
        },
    }


def _encoding_warning(text, request):
    """检测客户端编码错误，返回提示字符串（无问题返回 None）。

    JSON 规范要求 UTF-8。用 GBK 发中文时服务端会直接 400；
    但客户端若先把中文替换成 '?' 再发 UTF-8，服务端收到的就是问号，
    只能靠这条提示把问题指回客户端。

    注意 "??" 本身是合法文本，服务端无法断言它是被替换坏的中文。
    所以除了报警，调用方更应该用 dry_run 返回的 codepoints 自己核对：
    "你好" 的 codepoints 是 [20320, 22909]，而 "??" 是 [63, 63]。
    """
    hints = []
    if "�" in text:
        hints.append("收到 U+FFFD 替换字符，客户端编码与 UTF-8 不一致")
    # 只有「含 '?' 且同时含非 ASCII」才可疑：纯 ASCII 里带 '?'（如 "what?"）是正常英文，
    # 不能误报。全 '?' 另给一条无法定性的提示，交由调用方核对 codepoints。
    if "?" in text and any(ord(c) > 127 for c in text):
        hints.append("文本中同时有 '?' 和非 ASCII 字符，中文可能已在客户端被替换成 '?'")
    elif text and all(c == "?" for c in text):
        hints.append("文本全是 '?'：无法判断是原文还是被替换坏的中文，"
                     "请核对 codepoints")
    if not hints:
        return None
    msg = "；".join(hints)
    ctype = request.headers.get("content-type", "")
    if "charset" in ctype.lower() and "utf-8" not in ctype.lower():
        msg += "；Content-Type 声明的字符集不是 UTF-8（%s）" % ctype
    msg += "。请用 UTF-8 编码 JSON，或直接发送 \\uXXXX 转义（json.dumps 默认行为）"
    return msg


@app.post("/key")
def key(body: KeyBody):
    # 注入前探测：组合键可能改变前台窗口
    blocked = _uipi_note()
    try:
        r = winapi.press_keys(body.keys)
    except ValueError as e:
        return _err(e)
    except OSError as e:
        return _err(e, 500)
    payload = dict(r) if isinstance(r, dict) else {"result": r}
    if blocked:
        payload.update(blocked)
    return _ok(payload)


@app.get("/windows")
def windows():
    try:
        wins = winapi.list_windows()
    except Exception as e:
        return _err(e, 500)
    return _ok({"count": len(wins), "windows": wins})


@app.post("/focus")
def focus(body: FocusBody):
    wins = winapi.list_windows()

    if body.hwnd:
        # 按 hwnd 精确定位，最可靠
        target = next((w for w in wins if w["hwnd"] == body.hwnd), None)
        if target is None:
            return _err("hwnd 不是当前可见窗口: %s" % body.hwnd, 404)
        hits = [target]
    else:
        if not body.title or not body.title.strip():
            return _err("title 与 hwnd 至少给一个")
        want = body.title.strip()
        hits = [w for w in wins
                if (w["title"] == want if body.exact
                    else want.lower() in w["title"].lower())]
        if not hits:
            return _err("未找到匹配窗口: %s" % want, 404)

    target = hits[0]
    ok = winapi.focus_window(target["hwnd"])
    return _ok({"focused": ok, "window": target, "matched": len(hits)})


@app.get("/elements")
def elements(window: str = None, hwnd: int = None,
             depth: int = None, max_nodes: int = None):
    try:
        import uia
        return _ok(uia.dump(window=window, hwnd=hwnd,
                            depth=min(depth or CFG["max_depth"], 20),
                            max_nodes=min(max_nodes or CFG["max_nodes"], 2000)))
    except LookupError as e:
        return _err(e, 404)
    except Exception as e:
        return _err("UIA 读取失败: %s" % e, 500)


# ---------------------------------------------------------------- GCU 桥接口
# 把 Gemini-computeruse 的后台操作 / UIA 元素级操作并入本服务。
# 每个接口内部走「租约 -> 操作 -> 收尾」，调用方不用管租约。

class GcuWriteBody(BaseModel):
    text: str
    process: Optional[str] = None      # 进程名子串，如 notepad / Orca
    title: Optional[str] = None        # 窗口标题子串（与 process 二选一）
    control_name: Optional[str] = None  # 指定编辑控件名子串，不给则取面积最大的


class GcuTypeBody(BaseModel):
    text: str
    process: Optional[str] = None
    title: Optional[str] = None
    foreground: bool = False           # True=对当前前台窗口输入（忽略 process/title）


class GcuInspectBody(BaseModel):
    process: Optional[str] = None
    title: Optional[str] = None
    max_nodes: int = 200


class GcuInvokeBody(BaseModel):
    name: str                          # 控件名（精确优先，其次子串）
    process: Optional[str] = None
    title: Optional[str] = None


def _safe_error(e):
    """把异常文本里的本机路径脱敏；绝不让 C:\\Users\\... 出现在响应里。"""
    import re
    s = str(e)
    # Windows 盘符绝对路径（反斜杠与正斜杠两种写法）及 UNC 统一替换为占位符
    s = re.sub(r"[A-Za-z]:[\\/][^\s\"']+", "<path>", s)
    s = re.sub(r"\\\\[^\s\"']+", "<path>", s)
    return s


def _gcu_guard(fn):
    try:
        return _ok(fn())
    except gcu_bridge.GcuError as e:
        return _err("GCU: %s" % _safe_error(e), getattr(e, "http_status", 502))
    except Exception as e:
        return _err("GCU 桥异常: %s" % _safe_error(e), 502)


@app.get("/gcu/health")
def gcu_health():
    result = gcu_bridge.CLIENT.health()
    if not result.get("reachable"):
        # 不可达用 502 表达，避免 200 ok + reachable=false 的语义混乱
        return _err("GCU: %s" % _safe_error(result.get("error") or "服务不可达"), 502)
    return _ok(result)


@app.post("/gcu/background_write")
def gcu_background_write(body: GcuWriteBody):
    """后台把文本写进目标窗口的编辑控件：不抢前台、不动鼠标。

    适合原生 UIA 应用（记事本等）；Electron 应用控件树浅，可能找不到编辑控件。
    """
    if not body.text:
        return _err("text 为空")
    if len(body.text) > gcu_bridge.MAX_BACKGROUND_TEXT:
        return _err("text 超过 GCU 后台写入上限 %d 字符" % gcu_bridge.MAX_BACKGROUND_TEXT, 400)
    if not body.process and not body.title:
        return _err("process 与 title 至少给一个")
    return _gcu_guard(lambda: gcu_bridge.CLIENT.background_write(
        body.text, process=body.process, title=body.title,
        control_name=body.control_name))


@app.post("/gcu/type")
def gcu_type(body: GcuTypeBody):
    """用 GCU type_text 输入（前台操作，中文可进 Orca/Marvis）。"""
    if not body.text:
        return _err("text 为空")
    if len(body.text) > gcu_bridge.MAX_TYPE_TEXT:
        return _err("text 超过 GCU 输入上限 %d 字符" % gcu_bridge.MAX_TYPE_TEXT, 400)
    if not body.foreground and not body.process and not body.title:
        return _err("process/title 至少给一个，或 foreground=true")
    return _gcu_guard(lambda: gcu_bridge.CLIENT.type_into(
        body.text, process=body.process, title=body.title,
        foreground=body.foreground))


@app.post("/gcu/inspect")
def gcu_inspect(body: GcuInspectBody):
    """后台读取目标窗口的 UIA 元素树（名字/类型/坐标/runtime_id）。"""
    if not body.process and not body.title:
        return _err("process 与 title 至少给一个")
    return _gcu_guard(lambda: gcu_bridge.CLIENT.inspect(
        process=body.process, title=body.title,
        max_nodes=max(10, min(body.max_nodes, CFG["max_nodes"]))))


@app.post("/gcu/invoke")
def gcu_invoke(body: GcuInvokeBody):
    """后台调用目标窗口里指定名字的控件（如按钮）。"""
    if not body.name.strip():
        return _err("name 为空")
    if not body.process and not body.title:
        return _err("process 与 title 至少给一个")
    return _gcu_guard(lambda: gcu_bridge.CLIENT.invoke(
        body.name, process=body.process, title=body.title))


# ---------------------------------------------------------------- 入口

def _ensure_std_streams():
    """pythonw.exe 没有控制台，sys.stdout/stderr 是 None。

    uvicorn 的日志 formatter 会调用 sys.stdout.isatty()，None 直接
    AttributeError 崩溃（表现为 pythonw 启动即退出、端口无人监听）。
    这里把缺失的流接到 os.devnull，保证任何启动方式都能跑起来。
    """
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")


def main():
    _ensure_std_streams()
    import uvicorn
    print("[xiaojin-desktop-tool] 监听 http://%s:%d  (DPI: %s)"
          % (CFG["host"], CFG["port"], DPI_MODE))
    print("[xiaojin-desktop-tool] token 文件: %s" % config.CONFIG_PATH)
    uvicorn.run(app, host=CFG["host"], port=CFG["port"], log_level="warning",
                access_log=False, workers=1, loop="asyncio", http="h11")


if __name__ == "__main__":
    main()
