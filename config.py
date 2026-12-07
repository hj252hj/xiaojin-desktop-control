"""配置加载与校验。

token 存在同目录 config.json，首次运行自动生成随机 token。
只允许监听回环地址，配置写错直接拒绝启动。
"""
import json
import os
import secrets
import sys

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")

ALLOWED_HOSTS = {"127.0.0.1", "localhost", "::1"}

DEFAULTS = {
    "host": "127.0.0.1",
    "port": 8765,
    "token": "",
    "max_width": 1280,          # 截图输出最大宽度
    "jpeg_quality": 80,         # JPEG 质量
    "max_text_length": 10000,   # /type 文本上限
    "max_nodes": 400,           # /elements 节点上限
    "max_depth": 8,             # /elements 遍历深度上限
    "gcu_host": "127.0.0.1",    # GCU（Gemini-computeruse）服务地址
    "gcu_port": 8001,           # GCU 服务端口
    "gcu_state_dir": "",        # GCU 的 .state 目录（放 token.dpapi）；留空则自动在 ~/gemini-cu 下查找
}


def _write(cfg):
    tmp = CONFIG_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    os.replace(tmp, CONFIG_PATH)


def load():
    """读取配置；缺 token 时生成并落盘。"""
    cfg = dict(DEFAULTS)
    if os.path.exists(CONFIG_PATH):
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            cfg.update(json.load(f))

    changed = False
    if not cfg.get("token"):
        cfg["token"] = secrets.token_urlsafe(32)
        changed = True
    if changed or not os.path.exists(CONFIG_PATH):
        _write(cfg)

    host = str(cfg.get("host", "127.0.0.1")).strip()
    if host not in ALLOWED_HOSTS:
        sys.stderr.write(
            "拒绝启动：host 只能是 %s，当前配置为 %r。\n"
            "远程访问请走 SSH 隧道，不要把服务暴露到公网。\n"
            % ("/".join(sorted(ALLOWED_HOSTS)), host)
        )
        raise SystemExit(2)
    cfg["host"] = host

    # 全部数值项都要强转：用户手改 config.json 时常把数字写成字符串
    # （"10000"），不转的话 /type 里 len(text) > cfg[...] 会 TypeError 500。
    for key, lo, hi in (("port", 1, 65535),
                        ("max_width", 100, 10000),
                        ("jpeg_quality", 10, 95),
                        ("max_text_length", 1, 1_000_000),
                        ("max_nodes", 1, 10000),
                        ("max_depth", 1, 50),
                        ("gcu_port", 1, 65535)):
        try:
            val = int(cfg[key])
        except (KeyError, TypeError, ValueError):
            val = DEFAULTS[key]
        cfg[key] = max(lo, min(hi, val))
    return cfg
