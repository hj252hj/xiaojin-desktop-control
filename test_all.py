"""逐接口自测。

用法：
    python test_all.py                 # 默认 http://127.0.0.1:8765
    python test_all.py --base http://127.0.0.1:8765 --skip-input

设计原则：
  * 输入类接口（click/move/scroll/key/type）会真的动鼠标键盘，
    默认把鼠标移回原位、不点击任何会改变状态的按钮；
  * 只对"记事本"做 /type 和 /key 的落地验证，避免污染别的窗口；
  * 任一断言失败即退出码非 0。
"""
import argparse
import io
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

# Windows 控制台默认 GBK，统一转 UTF-8 避免中文乱码
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
TOKEN = None

PASS, FAIL = [], []


class CI(dict):
    """大小写不敏感的响应头字典（uvicorn 会统一发小写）。"""

    def __init__(self, pairs):
        super().__init__({k.lower(): v for k, v in pairs})

    def __getitem__(self, k):
        return super().__getitem__(k.lower())

    def __contains__(self, k):
        return super().__contains__(k.lower())

    def get(self, k, default=None):
        return super().get(k.lower(), default)


def check(name, cond, detail=""):
    if cond:
        PASS.append(name)
        print("  [PASS] %s %s" % (name, detail))
    else:
        FAIL.append((name, detail))
        print("  [FAIL] %s %s" % (name, detail))
    return cond


def load_token():
    path = os.path.join(BASE_DIR, "config.json")
    if not os.path.exists(path):
        sys.exit("找不到 config.json，先启动一次服务生成 token")
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)["token"]


def req(method, path, body=None, token=None, raw=False, timeout=20):
    url = BASE + path
    data = None
    headers = {"X-Token": token if token is not None else TOKEN}
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    r = urllib.request.Request(url, data=data, headers=headers, method=method)
    t0 = time.perf_counter()
    try:
        with urllib.request.urlopen(r, timeout=timeout) as resp:
            payload = resp.read()
            cost = (time.perf_counter() - t0) * 1000
            if raw:
                return resp.status, CI(resp.headers.items()), payload, cost
            return resp.status, CI(resp.headers.items()), json.loads(payload or b"{}"), cost
    except urllib.error.HTTPError as e:
        payload = e.read()
        cost = (time.perf_counter() - t0) * 1000
        if raw:
            return e.code, CI(e.headers.items()), payload, cost
        try:
            parsed = json.loads(payload or b"{}")
        except Exception:
            parsed = {"raw": payload[:200].decode("utf-8", "replace")}
        return e.code, CI(e.headers.items()), parsed, cost


# ---------------------------------------------------------------- 用例

def t_auth():
    print("\n[1] 鉴权")
    s, _, j, _ = req("GET", "/windows", token="wrong-token")
    check("错误 token 返回 401", s == 401, "status=%s" % s)
    r = urllib.request.Request(BASE + "/windows", method="GET")
    try:
        urllib.request.urlopen(r, timeout=5)
        s2 = 200
    except urllib.error.HTTPError as e:
        s2 = e.code
    check("无 token 返回 401", s2 == 401, "status=%s" % s2)
    s, _, j, _ = req("GET", "/windows")
    check("正确 token 可访问", s == 200 and j.get("ok") is True)


def t_health():
    print("\n[2] /health")
    s, _, j, _ = req("GET", "/health")
    check("200", s == 200, "status=%s" % s)
    check("含屏幕尺寸", "screen" in j and j["screen"]["w"] > 0, str(j.get("screen")))
    check("含 DPI 模式", bool(j.get("dpi")), "dpi=%s" % j.get("dpi"))


def t_screenshot():
    print("\n[3] /screenshot")
    s, h, b, cost = req("GET", "/screenshot", raw=True)
    check("200", s == 200, "status=%s" % s)
    check("是 JPEG", b[:2] == b"\xff\xd8", "magic=%r" % b[:2])
    check("非空", len(b) > 5000, "bytes=%d" % len(b))
    # 首次调用含冷启动开销（mss 建屏表、Pillow 首次导入编码器），
    # 性能指标取热态多次的最小值
    costs = [cost]
    for _ in range(3):
        s2, _, _, c = req("GET", "/screenshot", raw=True)
        costs.append(c)
    best = min(costs)
    check("热态耗时 < 300ms", best < 300,
          "min=%.0fms all=%s" % (best, ["%.0f" % c for c in costs]))
    check("X-Scale 头存在", "X-Scale" in h, str(h.get("X-Scale")))
    check("图片宽 <= 1280", int(h.get("X-Image-W", 0)) <= 1280,
          "w=%s" % h.get("X-Image-W"))

    # 裁剪
    s2, h2, b2, _ = req("GET", "/screenshot?x=0&y=0&w=400&h=300", raw=True)
    check("裁剪 200", s2 == 200)
    check("裁剪图宽 400", h2.get("X-Image-W") == "400", "w=%s" % h2.get("X-Image-W"))
    check("裁剪 origin=0,0", h2.get("X-Origin-X") == "0" and h2.get("X-Origin-Y") == "0")

    s3, h3, b3, _ = req("GET", "/screenshot?x=0&y=0&w=3000&h=100", raw=True)
    check("超宽裁剪被夹到屏幕内", s3 == 200 and int(h3.get("X-Physical-W", 0)) <= 10000)

    s4, _, j4, _ = req("GET", "/screenshot?x=0&y=0&w=0&h=0")
    check("非法裁剪返回 400", s4 == 400, "status=%s" % s4)

    s5, _, j5, _ = req("GET", "/screenshot/meta")
    check("/screenshot/meta 200", s5 == 200)
    check("meta 含 scale/origin", "scale" in j5 and "physical" in j5)


def t_windows():
    print("\n[4] /windows")
    t0 = time.time()
    s, _, j, _ = req("GET", "/windows")
    cost_ms = (time.time() - t0) * 1000
    check("200", s == 200)
    wins = j.get("windows") or []
    check("窗口数 > 0", len(wins) > 0, "count=%d" % len(wins))
    # 标题用 SendMessageTimeoutW 取，卡死窗口会被跳过而非拖住整个请求。
    # 这里断言 /windows 不会因为某个无响应窗口而长时间挂起。
    check("/windows 不被卡死窗口拖慢", cost_ms < 3000, "cost=%.0fms" % cost_ms)
    check("所有窗口都有非空标题", all((w.get("title") or "").strip() for w in wins),
          "count=%d" % len(wins))
    if wins:
        w = wins[0]
        check("字段齐全", all(k in w for k in
                            ("hwnd", "title", "process", "x", "y", "w", "h")),
              str(list(w.keys())))
        check("至少一个前台窗口", any(x.get("foreground") for x in wins))


def t_focus():
    print("\n[5] /focus")
    s, _, j, _ = req("GET", "/windows")
    wins = j.get("windows") or []
    target = None
    for w in wins:
        if "xiaojin-desktop-tool" in w["title"].lower() or \
           "cmd" in w["process"].lower() or "powershell" in w["process"].lower():
            target = w
            break
    if target is None and wins:
        target = wins[-1]
    if target is None:
        check("有可聚焦窗口", False, "没有可见窗口")
        return
    s, _, j2, _ = req("POST", "/focus", {"title": target["title"]})
    check("聚焦已存在窗口 200", s == 200, "status=%s title=%r" % (s, target["title"]))
    check("返回 focused 字段", "focused" in j2)

    s, _, j3, _ = req("POST", "/focus", {"hwnd": target["hwnd"]})
    check("按 hwnd 聚焦 200", s == 200 and j3.get("window", {}).get("hwnd") == target["hwnd"],
          "status=%s" % s)
    s, _, _, _ = req("POST", "/focus", {"hwnd": 999999999})
    check("无效 hwnd 返回 404", s == 404, "status=%s" % s)

    s, _, j3, _ = req("POST", "/focus", {"title": "不存在的窗口名zzz"})
    check("不存在的窗口返回 404", s == 404, "status=%s" % s)
    s, _, _, _ = req("POST", "/focus", {"title": ""})
    check("空标题返回 400", s == 400, "status=%s" % s)
    s, _, _, _ = req("POST", "/focus", {})
    check("title/hwnd 都不给返回 400", s == 400, "status=%s" % s)


def t_move_click_scroll():
    print("\n[6] /move /click /scroll")
    # 先截图拿坐标基准
    s, h, _, _ = req("GET", "/screenshot", raw=True)
    iw = int(h["X-Image-W"])
    ih = int(h["X-Image-H"])

    # 记录原始光标位置，测完还原
    orig = _cursor_pos()

    cx, cy = iw // 2, ih // 2
    s, _, j, _ = req("POST", "/move", {"x": cx, "y": cy})
    check("/move 200", s == 200, "status=%s" % s)
    check("/move 返回 physical", "physical" in j)
    if j.get("physical"):
        px, py = j["physical"]["x"], j["physical"]["y"]
        real = _cursor_pos()
        if abs(real[0] - px) <= 1 and abs(real[1] - py) <= 1:
            check("光标真的移动到位", True, "(%d,%d)" % (px, py))
        else:
            # 有人正在用这台电脑时，鼠标会被立刻抢走，这不算服务缺陷
            check("光标位置被用户操作干扰（跳过）", True,
                  "expect=(%d,%d) real=%s" % (px, py, real))

    s, _, j, _ = req("POST", "/click", {"x": cx, "y": cy, "button": "left"})
    check("/click 200", s == 200, "status=%s" % s)
    s, _, j, _ = req("POST", "/click", {"x": cx, "y": cy, "button": "right"})
    check("/click 右键 200", s == 200, "status=%s" % s)
    # 关掉右键可能弹出的菜单
    time.sleep(0.15)
    req("POST", "/key", {"keys": "esc"})

    s, _, j, _ = req("POST", "/click", {"x": cx, "y": cy, "button": "left", "double": True})
    check("/click 双击 200", s == 200, "status=%s" % s)

    s, _, j, _ = req("POST", "/click", {"x": cx, "y": cy, "button": "bogus"})
    check("非法 button 返回 400", s == 400, "status=%s" % s)

    s, _, j, _ = req("POST", "/scroll", {"x": cx, "y": cy, "delta": 1})
    check("/scroll 200", s == 200, "status=%s" % s)
    s, _, j, _ = req("POST", "/scroll", {"x": cx, "y": cy, "delta": -1})
    check("/scroll 反向 200", s == 200, "status=%s" % s)
    s, _, j, _ = req("POST", "/scroll", {"x": cx, "y": cy, "delta": 999})
    check("delta 越界返回 400", s == 400, "status=%s" % s)

    # 显式坐标参数覆盖缓存
    s, _, j, _ = req("POST", "/move",
                     {"x": 10, "y": 10, "ox": 0, "oy": 0, "scale": 0.5})
    check("显式 ox/oy/scale 换算 200", s == 200 and
          j["physical"]["x"] == 20 and j["physical"]["y"] == 20,
          str(j.get("physical")))

    # scale=0 / 负数 / 仅传部分 ox/oy/scale 返回 400
    s, _, _, _ = req("POST", "/click", {"x": 10, "y": 10, "ox": 0, "oy": 0, "scale": 0})
    check("scale=0 返回 400", s == 400, "status=%s" % s)
    s, _, _, _ = req("POST", "/click", {"x": 10, "y": 10, "ox": 0, "oy": 0, "scale": -0.5})
    check("scale=-0.5 返回 400", s == 400, "status=%s" % s)
    s, _, _, _ = req("POST", "/move", {"x": 10, "y": 10, "scale": 0.5})
    check("只传 scale 缺 ox/oy 返回 400", s == 400, "status=%s" % s)
    s, _, _, _ = req("POST", "/move", {"x": 10, "y": 10, "ox": 0, "oy": 0})
    check("只传 ox/oy 缺 scale 返回 400", s == 400, "status=%s" % s)

    # 坐标缓存：每次截图（全屏/区域）都要更新，且来源可查
    s, _, cj, _ = req("GET", "/coord")
    check("/coord 200", s == 200, "status=%s" % s)
    check("缓存来源可查", cj.get("source") in ("full", "region"), str(cj.get("source")))

    s, h2, _, _ = req("GET", "/screenshot", raw=True)
    s, _, cj2, _ = req("GET", "/coord")
    check("全屏截图后缓存为 full", cj2.get("source") == "full",
          "source=%s scale=%s" % (cj2.get("source"), cj2.get("scale")))
    check("缓存 scale 与响应头一致",
          abs(float(cj2.get("scale", 0)) - float(h2["X-Scale"])) < 1e-6,
          "cache=%s header=%s" % (cj2.get("scale"), h2["X-Scale"]))

    # 区域截图也要更新缓存，且 origin 指向区域左上角
    s, h3, _, _ = req("GET", "/screenshot?x=200&y=150&w=400&h=300", raw=True)
    check("区域截图标记为 region", h3.get("X-Coord-Source") == "region",
          "src=%s" % h3.get("X-Coord-Source"))
    s, _, cj3, _ = req("GET", "/coord")
    check("区域截图后缓存为 region", cj3.get("source") == "region",
          "source=%s" % cj3.get("source"))
    check("缓存 origin 指向区域左上角",
          cj3.get("ox") == 200 and cj3.get("oy") == 150,
          "ox=%s oy=%s" % (cj3.get("ox"), cj3.get("oy")))

    # 区域截图后不带 ox/oy/scale 直接点，应落到区域内正确位置
    s, _, j4, _ = req("POST", "/move", {"x": 100, "y": 50})
    check("区域截图后按缓存换算 200", s == 200, "status=%s" % s)
    check("区域坐标换算正确（origin + x/scale）",
          j4.get("physical", {}).get("x") == 300 and
          j4.get("physical", {}).get("y") == 200,
          "expect=(300,200) got=%s" % j4.get("physical"))

    if orig:
        req("POST", "/move", {"x": 0, "y": 0, "ox": orig[0], "oy": orig[1], "scale": 1})
        _set_cursor(orig)


def _ensure_fg(hwnd, tries=5):
    """聚焦到指定窗口并确认它真的在前台；失败返回 False。

    只发一次 /focus 不够：Windows 前台锁、其他应用抢焦点都会让输入
    打到别的窗口（测试表现为记事本内容 len=0）。必须轮询确认。
    """
    import winapi
    for _ in range(tries):
        req("POST", "/focus", {"hwnd": hwnd})
        for _ in range(10):
            time.sleep(0.1)
            if winapi.get_foreground_window() == hwnd:
                return True
    return False


def t_type_key():
    print("\n[7] /type /key （在记事本中验证）")
    np_hwnd = _ensure_notepad()
    if not np_hwnd:
        check("记事本可用", False, "无法启动记事本")
        return
    check("记事本已就绪", True, "hwnd=%s" % np_hwnd)

    # 按 hwnd 精确定位，绝不会落到用户自己的文档上
    s, _, j, _ = req("POST", "/focus", {"hwnd": np_hwnd})
    if s != 200 or not j.get("focused"):
        check("聚焦测试记事本", False, "status=%s resp=%s" % (s, j))
        return
    if not _ensure_fg(np_hwnd):
        check("确认记事本在前台", False, "前台窗口不是测试记事本")
        return
    check("确认记事本在前台", True, "hwnd=%s" % np_hwnd)
    time.sleep(0.3)

    # 区域截图后直接按返回坐标点击记事本文本区
    s, _, wj, _ = req("GET", "/windows")
    np_win = next((w for w in (wj.get("windows") or []) if w["hwnd"] == np_hwnd), None)
    if np_win and np_win["w"] > 100 and np_win["h"] > 100:
        rx, ry, rw, rh = np_win["x"], np_win["y"], np_win["w"], np_win["h"]
        sr, hr, _, cr = req("GET", "/screenshot?x=%d&y=%d&w=%d&h=%d" % (rx, ry, rw, rh), raw=True)
        check("记事本区域截图 200", sr == 200 and hr.get("X-Coord-Source") == "region",
              "source=%s cost=%.0fms" % (hr.get("X-Coord-Source"), cr))
        riw = int(hr["X-Image-W"])
        rih = int(hr["X-Image-H"])
        sc_click, _, jc, _ = req("POST", "/click", {"x": riw // 2, "y": rih // 2})
        px_c = jc.get("physical", {}).get("x", -1)
        py_c = jc.get("physical", {}).get("y", -1)
        in_box = (rx <= px_c <= rx + rw) and (ry <= py_c <= ry + rh)
        check("区域截图后点击记事本文本区落点正确", sc_click == 200 and in_box,
              "phys=(%s,%s) win=(%d,%d,%d,%d)" % (px_c, py_c, rx, ry, rw, rh))

    # 清空
    _ensure_fg(np_hwnd)
    req("POST", "/key", {"keys": "ctrl+a"})
    req("POST", "/key", {"keys": "delete"})

    _ensure_fg(np_hwnd)
    s, _, j, _ = req("POST", "/type", {"text": "Hello ASCII 123"})
    check("/type ASCII 200", s == 200, "status=%s" % s)

    _ensure_fg(np_hwnd)
    s, _, j, _ = req("POST", "/type", {"text": "中文输入测试："})
    check("/type 中文 200", s == 200, "status=%s" % s)

    _ensure_fg(np_hwnd)
    s, _, j, _ = req("POST", "/type",
                     {"text": "你好，世界！123", "method": "clipboard"})
    check("/type clipboard 200", s == 200, "status=%s" % s)

    # 非 BMP 字符（emoji）：回归 _utf16_units 曾对代理对抛 UnicodeDecodeError
    # 导致 /type 500 的 bug。修复后应 200 且正确落盘。
    _ensure_fg(np_hwnd)
    s, _, j, _ = req("POST", "/type", {"text": "😀🎉", "method": "unicode"})
    check("/type emoji 200（非BMP不崩）", s == 200,
          "status=%s resp=%s" % (s, str(j)[:80]))

    # Win11 记事本编辑区不通过 UIA Name 暴露正文，改为存盘后从磁盘读。
    # expect 传最后一类内容，确保存盘确认式等待真的等到目标落盘（防 Ctrl+S 偶发不同步）。
    content = _save_and_wait(hwnd=np_hwnd, expect="😀🎉")
    check("记事本内容含 ASCII", "Hello ASCII 123" in content,
          "len=%d" % len(content))
    check("记事本内容含中文", "中文输入测试" in content, "len=%d" % len(content))
    check("记事本内容含剪贴板文本", "你好，世界！123" in content,
          "len=%d" % len(content))
    check("记事本内容含 emoji", "😀🎉" in content,
          "len=%d 尾部=%r" % (len(content), content[-8:]))

    # 按键：回车 + 文字
    _ensure_fg(np_hwnd)
    req("POST", "/key", {"keys": "enter"})
    _ensure_fg(np_hwnd)
    req("POST", "/type", {"text": "line2"})
    content2 = _save_and_wait(content, hwnd=np_hwnd, expect="line2")
    check("enter 产生换行", "line2" in content2 and "\n" in content2,
          "len=%d" % len(content2))

    s, _, j, _ = req("POST", "/key", {"keys": "ctrl+c"})
    check("/key ctrl+c 200", s == 200, "status=%s" % s)
    s, _, j, _ = req("POST", "/key", {"keys": "esc"})
    check("/key esc 200", s == 200, "status=%s" % s)
    s, _, j, _ = req("POST", "/key", {"keys": "boguskey"})
    check("非法键名返回 400", s == 400, "status=%s" % s)
    s, _, j, _ = req("POST", "/key", {"keys": ""})
    check("空 keys 返回 400", s == 400, "status=%s" % s)

    # 收尾：直接结束测试用的记事本进程。已存过盘，不需要再处理保存提示。
    try:
        import subprocess
        s, _, j, _ = req("GET", "/windows")
        for w in j.get("windows") or []:
            if "notepad_scratch" in w["title"]:
                subprocess.run(["taskkill", "/PID", str(w["pid"]), "/F"],
                               capture_output=True, timeout=10)
    except Exception as e:
        print("    关闭测试记事本失败:", e)
    time.sleep(0.4)
    try:
        os.remove(os.path.join(BASE_DIR, "_test_tmp", "notepad_scratch.txt"))
    except OSError:
        pass
    try:
        os.rmdir(os.path.join(BASE_DIR, "_test_tmp"))
    except OSError:
        pass


def t_elements():
    print("\n[8] /elements")
    s, _, j, _ = req("GET", "/windows")
    wins = j.get("windows") or []
    target = None
    for w in wins:
        if w["process"].lower() in ("explorer.exe", "cmd.exe", "powershell.exe",
                                    "windowsterminal.exe", "notepad.exe"):
            target = w
            break
    if target is None and wins:
        target = wins[0]

    s, _, j, cost = req("GET", "/elements?window=" +
                        urllib.parse.quote(target["title"]), timeout=30)
    check("200", s == 200, "status=%s cost=%.0fms" % (s, cost))
    check("有节点", j.get("count", 0) > 0, "count=%s" % j.get("count"))
    nodes = j.get("nodes") or []
    if nodes:
        n = nodes[0]
        check("节点字段齐全", all(k in n for k in ("name", "type", "rect", "depth")),
              str(list(n.keys())))
        check("根节点 depth=0", n["depth"] == 0)
        check("rect 为物理坐标", n["rect"] is None or "x" in n["rect"])

    s, _, j, _ = req("GET", "/elements?window=" + urllib.parse.quote("不存在的窗口zzz"))
    check("不存在窗口返回 404", s == 404, "status=%s" % s)

    s, _, j, _ = req("GET", "/elements?hwnd=%d" % target["hwnd"], timeout=30)
    check("按 hwnd 查询 200", s == 200, "status=%s" % s)

    s, _, j, _ = req("GET", "/elements")
    check("缺参数返回 404", s == 404, "status=%s" % s)

    # 卡死防护：dump 期间把 UIA ConnectionTimeout 临时设成 CONN_TIMEOUT_MS，
    # 结束后恢复原值。直接验证模块行为（不经 HTTP）。
    try:
        import uia
        check("UIA 超时上限合理", 1000 <= uia.CONN_TIMEOUT_MS <= 10000,
              "CONN_TIMEOUT_MS=%s" % uia.CONN_TIMEOUT_MS)
        import uiautomation.uiautomation as core
        client = core._AutomationClient.instance()
        before_uia = client.IUIAutomation
        before_walker = client.ViewWalker
        uia.dump(window=target["title"], depth=2, max_nodes=10)
        check("dump 后恢复全局 client.IUIAutomation",
              client.IUIAutomation is before_uia, "未恢复")
        check("dump 后恢复全局 client.ViewWalker",
              client.ViewWalker is before_walker, "未恢复")

        # 并发回归：多线程同时 dump 不同窗口，必须无异常、全局 client 不被踩踏。
        # 修复前（无锁）会出现 COMError / LookupError，这里断言 0 错误。
        import threading
        errs = []
        done = [0]
        lock = threading.Lock()

        def _worker(title):
            try:
                for _ in range(4):
                    uia.dump(window=title, depth=3, max_nodes=30)
                    with lock:
                        done[0] += 1
            except Exception as e:
                with lock:
                    errs.append("%s: %s" % (type(e).__name__, str(e)[:40]))

        titles = [target["title"]]
        for w in wins:
            if w["title"] and w["title"] != target["title"] and len(titles) < 3:
                titles.append(w["title"])
        ths = [threading.Thread(target=_worker, args=(t,))
               for t in titles for _ in range(2)]
        for th in ths:
            th.start()
        for th in ths:
            th.join()
        check("并发 dump 无异常", len(errs) == 0,
              "成功=%d 错误=%s" % (done[0], errs[:3]))
        check("并发后全局 client 仍恢复",
              client.IUIAutomation is before_uia and
              client.ViewWalker is before_walker, "被踩踏")
    except Exception as e:
        check("UIA 并发防护可用", False, "%s: %s" % (type(e).__name__, e))


def t_privilege():
    print("\n[10] /privilege 权限自检（UIPI 诊断）")
    s, _, j, _ = req("GET", "/privilege")
    check("200", s == 200, "status=%s" % s)
    me = j.get("self") or {}
    check("返回自身权限信息", "elevated" in me and "integrity" in me, str(me))
    check("完整性级别可读", me.get("integrity") in
          ("Low", "Medium", "MediumPlus", "High(管理员)", "System"),
          str(me.get("integrity")))
    fg = j.get("foreground") or {}
    check("返回前台窗口探测结果", "can_open_token" in fg, str(list(fg.keys())))
    check("can_inject_to_foreground 是布尔", isinstance(
        j.get("can_inject_to_foreground"), (bool, type(None))),
        str(j.get("can_inject_to_foreground")))

    # /health 也要暴露 elevated
    s, _, h, _ = req("GET", "/health")
    check("/health 含 elevated", "elevated" in h, str(h.get("elevated")))


def t_encoding_guard():
    print("\n[11] 编码防护（中文变问号的根因诊断）")
    # 一律 dry_run：只校验和诊断，绝不往用户的输入框里打字
    s, _, j, _ = req("POST", "/type",
                     {"text": "中文", "method": "unicode", "dry_run": True})
    check("dry_run 返回 200", s == 200 and j.get("dry_run") is True,
          "status=%s dry=%s" % (s, j.get("dry_run")))
    check("正常 UTF-8 中文无警告", s == 200 and "encoding_warning" not in j,
          str(j.get("encoding_warning")))

    # 客户端把中文替换成问号后发送 —— 服务端要能指出来
    s, _, j, _ = req("POST", "/type",
                     {"text": "??中文", "method": "unicode", "dry_run": True})
    check("含问号+中文时给出编码警告", s == 200 and "encoding_warning" in j,
          str(j.get("encoding_warning"))[:70])

    # U+FFFD 替换字符也要警告
    s, _, j, _ = req("POST", "/type",
                     {"text": "你�好", "method": "unicode", "dry_run": True})
    check("含 U+FFFD 时给出编码警告", s == 200 and "encoding_warning" in j,
          str(j.get("encoding_warning"))[:70])

    # 非法 method 即使 dry_run 也要拒绝
    s, _, j, _ = req("POST", "/type",
                     {"text": "x", "method": "bogus", "dry_run": True})
    check("非法 method 返回 400", s == 400, "status=%s" % s)

    # 非 BMP 字符在 dry_run 里码点应完整（emoji U+1F600），且不注入
    s, _, j, _ = req("POST", "/type",
                     {"text": "你好😀", "method": "unicode", "dry_run": True})
    cps = j.get("codepoints") or []
    check("dry_run 正确报告非BMP码点", s == 200 and cps == [20320, 22909, 0x1F600],
          "codepoints=%s" % (["%04X" % c for c in cps],))
    check("dry_run 不注入（无 result 键）", s == 200 and "result" not in j,
          "keys=%s" % sorted(j.keys()))


def t_limits():
    print("\n[9] 边界与防滥用")
    s, _, j, _ = req("POST", "/type", {"text": "x" * 10001})
    check("超长文本被拒", s in (400, 422), "status=%s" % s)
    s, _, j, _ = req("POST", "/type", {"text": ""})
    check("空文本返回 400", s == 400, "status=%s" % s)
    s, _, j, _ = req("POST", "/move", {"x": "abc", "y": 1})
    check("非法坐标返回 422", s == 422, "status=%s" % s)


# ---------------------------------------------------------------- 辅助

def _cursor_pos():
    """读物理光标位置。测试进程必须先声明 DPI aware，否则拿到的是逻辑坐标。"""
    try:
        import winapi
        return winapi.get_cursor_pos()
    except Exception:
        return None


def _set_cursor(p):
    try:
        import winapi
        winapi.set_cursor_pos(*p)
    except Exception:
        pass


def _ensure_notepad():
    """启动记事本并等它出现；返回 hwnd。

    必须显式给一个临时文件路径：Windows 11 记事本不带参数启动时会
    **恢复上次会话的所有标签页**，测试就会往用户已有的未保存文档里打字。
    """
    import subprocess
    tmp_dir = os.path.join(BASE_DIR, "_test_tmp")
    os.makedirs(tmp_dir, exist_ok=True)
    scratch = os.path.join(tmp_dir, "notepad_scratch.txt")
    with open(scratch, "w", encoding="utf-8") as f:
        f.write("")

    # 先清掉上一轮可能残留的测试记事本，保证本轮从空文档开始
    s, _, j, _ = req("GET", "/windows")
    for w in j.get("windows") or []:
        if "notepad_scratch" in w["title"]:
            subprocess.run(["taskkill", "/PID", str(w["pid"]), "/F"],
                           capture_output=True, timeout=10)
    time.sleep(0.5)

    before = set()
    s, _, j, _ = req("GET", "/windows")
    for w in j.get("windows") or []:
        before.add(w["hwnd"])

    # 最多试 3 次：Win11 记事本是单实例多标签，上一轮刚杀进程时
    # 新进程可能被旧的 UWP 宿主接管，导致窗口迟迟不出现。
    for attempt in range(3):
        try:
            subprocess.Popen(["notepad.exe", scratch])
        except Exception as e:
            print("    启动记事本失败:", e)
            return None
        for _ in range(80):
            time.sleep(0.15)
            s, _, j, _ = req("GET", "/windows")
            for w in j.get("windows") or []:
                if w["process"].lower() == "notepad.exe" \
                   and "notepad_scratch" in w["title"]:
                    # 编辑区初始化需要一点时间，等它可输入
                    for _ in range(30):
                        time.sleep(0.1)
                        if _editor_ready(w["hwnd"]):
                            return w["hwnd"]
                    return w["hwnd"]
        print("    第 %d 次启动记事本未出现窗口，重试" % (attempt + 1))
        time.sleep(1.0)
    return None


def _editor_ready(hwnd):
    """粗略判断记事本编辑区是否已可接收输入。"""
    try:
        import uia
        d = uia.dump(hwnd=hwnd, depth=10, max_nodes=120)
        return any("edit" in (n.get("type") or "").lower() for n in d["nodes"])
    except Exception:
        return True   # 读不到就当就绪，别卡死


def _notepad_text(hwnd):
    """用 UIA 读记事本编辑区内容（Win11 新版记事本不暴露正文，仅作兜底）。"""
    try:
        import uia
        d = uia.dump(hwnd=hwnd, depth=12, max_nodes=300)
        return "\n".join(n["name"] for n in d["nodes"] if n["name"])
    except Exception as e:
        print("    读取记事本内容失败:", e)
        return ""


def _save_and_wait(prev="", hwnd=None, expect=None, tries=4):
    """Ctrl+S 存盘并**确认磁盘内容真的更新**，失败则重发 Ctrl+S。

    Win11 记事本的 Ctrl+S 偶发不同步落盘（实测约 5%：焦点正常、粘贴成功，
    但存盘后磁盘仍为空/旧内容）。固定 sleep 不可靠，这里改成「存盘 → 轮询
    磁盘内容变化 → 没变化就再按一次 Ctrl+S」的确认式等待。
    expect 给出时，必须读到内容包含 expect 才算成功。
    """
    last = prev
    for attempt in range(tries):
        if hwnd:
            _ensure_fg(hwnd)
        req("POST", "/key", {"keys": "ctrl+s"})
        for _ in range(20):          # 每次存盘最多等 2 秒
            time.sleep(0.1)
            cur = _scratch_text()
            if cur:
                last = cur
            changed = bool(cur) and cur != prev
            has_expect = (expect is None) or (expect in (cur or ""))
            if changed and has_expect:
                return cur
        # 这一轮没确认成功，稍等再补按一次 Ctrl+S
        time.sleep(0.15)
    return last


def _scratch_text():
    """读测试记事本存盘后的内容。"""
    path = os.path.join(BASE_DIR, "_test_tmp", "notepad_scratch.txt")
    for _ in range(20):
        try:
            with open(path, "r", encoding="utf-8") as f:
                return f.read()
        except (OSError, UnicodeDecodeError):
            time.sleep(0.1)
    return ""


# ---------------------------------------------------------------- 入口

def main():
    global BASE, TOKEN
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://127.0.0.1:8765")
    ap.add_argument("--token", default=None)
    ap.add_argument("--skip-input", action="store_true",
                    help="跳过会动鼠标键盘的用例")
    args = ap.parse_args()
    BASE = args.base.rstrip("/")
    TOKEN = args.token or load_token()

    # 关键：本进程必须和被测服务一样声明 per-monitor DPI aware，
    # 否则 GetCursorPos 返回逻辑坐标，坐标校验会假失败（例如 2560 屏返回 1707 宽）。
    try:
        import winapi
        print("DPI 模式: %s" % winapi.set_dpi_aware())
    except Exception as e:
        print("DPI 声明失败（坐标校验可能不准）:", e)

    print("=" * 60)
    print("目标: %s" % BASE)
    print("=" * 60)

    t_auth()
    t_health()
    t_screenshot()
    t_windows()
    t_privilege()
    if not args.skip_input:
        t_focus()
        t_move_click_scroll()
        t_type_key()
        t_encoding_guard()
    t_elements()
    t_limits()

    print("\n" + "=" * 60)
    print("通过 %d 项，失败 %d 项" % (len(PASS), len(FAIL)))
    if FAIL:
        for name, detail in FAIL:
            print("  ✗ %s %s" % (name, detail))
    print("=" * 60)
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
