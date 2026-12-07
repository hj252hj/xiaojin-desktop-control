"""屏幕截图：mss 抓屏 → Pillow 缩放 → JPEG。

统一约定：
  - 服务端内部一律使用物理像素；
  - 返回给客户端的坐标都是"截图缩放坐标系"（即返回图片的像素坐标）；
  - 客户端提交的坐标也按该坐标系解释，服务端换算回物理像素。
"""
import io
import threading

import mss
from PIL import Image

import winapi

_local = threading.local()


def _sct():
    """mss 实例不是线程安全的，每线程一个。"""
    inst = getattr(_local, "sct", None)
    if inst is None:
        factory = getattr(mss, "MSS", None) or mss.mss
        inst = factory()
        _local.sct = inst
    return inst


class Shot:
    __slots__ = ("jpeg", "scale", "image_w", "image_h",
                 "phys_x", "phys_y", "phys_w", "phys_h")

    def __init__(self, jpeg, scale, image_w, image_h, phys_x, phys_y, phys_w, phys_h):
        self.jpeg = jpeg
        self.scale = scale
        self.image_w = image_w
        self.image_h = image_h
        self.phys_x = phys_x
        self.phys_y = phys_y
        self.phys_w = phys_w
        self.phys_h = phys_h

    def meta(self):
        return {
            "scale": self.scale,
            "image": {"w": self.image_w, "h": self.image_h},
            "physical": {"x": self.phys_x, "y": self.phys_y,
                         "w": self.phys_w, "h": self.phys_h},
            "coord_system": "screenshot-scaled",
        }


def _resolve_region(x, y, w, h):
    """把请求参数夹到虚拟屏幕内，返回 (rx, ry, rw, rh)。"""
    vx, vy, vw, vh = winapi.virtual_screen()
    if w is None and h is None and x is None and y is None:
        return vx, vy, vw, vh
    rx = vx if x is None else int(x)
    ry = vy if y is None else int(y)
    rw = vw if w is None else int(w)
    rh = vh if h is None else int(h)
    if rw <= 0 or rh <= 0:
        raise ValueError("裁剪区域的 w/h 必须为正数")
    rx = max(rx, vx)
    ry = max(ry, vy)
    rw = min(rw, vx + vw - rx)
    rh = min(rh, vy + vh - ry)
    if rw <= 0 or rh <= 0:
        raise ValueError("裁剪区域不在屏幕范围内")
    return rx, ry, rw, rh


def _scale_of(rw, max_width):
    return (max_width / float(rw)) if rw > max_width else 1.0


def region_meta(x=None, y=None, w=None, h=None, max_width=1280):
    """只算坐标换算信息，不抓图。"""
    rx, ry, rw, rh = _resolve_region(x, y, w, h)
    scale = _scale_of(rw, max_width)
    iw = max_width if rw > max_width else rw
    ih = max(1, int(round(rh * scale)))
    return {
        "scale": round(scale, 6),
        "image": {"w": iw, "h": ih},
        "physical": {"x": rx, "y": ry, "w": rw, "h": rh},
        "coord_system": "screenshot-scaled",
    }


def _resize(img, scale, max_width, rh):
    """按 scale 缩放。整数倍走 reduce（快 10 倍），否则用 BOX 重采样。"""
    if scale >= 1.0:
        return img
    inv = 1.0 / scale
    n = int(round(inv))
    if n >= 2 and abs(inv - n) < 1e-6:
        out = img.reduce(n)
    else:
        new_h = max(1, int(round(rh * scale)))
        out = img.resize((max_width, new_h), Image.BOX)
    return out


def grab(x=None, y=None, w=None, h=None, max_width=1280, quality=80):
    """抓取区域并缩放。坐标为物理像素；省略则为整个虚拟屏幕。"""
    rx, ry, rw, rh = _resolve_region(x, y, w, h)

    raw = _sct().grab({"left": rx, "top": ry, "width": rw, "height": rh})
    img = Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")

    scale = _scale_of(rw, max_width)
    if scale < 1.0:
        img = _resize(img, scale, max_width, rh)

    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=quality, optimize=False,
             subsampling=2)
    return Shot(buf.getvalue(), round(scale, 6), img.width, img.height,
                rx, ry, rw, rh)
