"""
Agent-activity overlay (v2): soft gradient frame + glowing cursor ring + pill.

Rendering: Pillow draws premultiplied BGRA frames; each frame is pushed to a
click-through layered window (tkinter host + UpdateLayeredWindow) so edges are
properly antialiased and alpha-blended. All windows are click-through, never
take focus, and are excluded from our own screenshots.

Windows:
  frame  - full screen: 2px cyan->violet gradient border with soft inner glow
  pill   - top center: dark glass pill, pulsing dot + label
  cursor - 96px sprite: transparent ring with halo, follows the pointer

Protocol (JSON lines on stdin):
  {"cmd":"show","ms":4000,"cfg":{...}}
  {"cmd":"intent","text":"Opening settings"}
  {"cmd":"click","x":300,"y":200}
  {"cmd":"target","rect":[250,180,100,40]}
  {"cmd":"hide"}
  {"cmd":"quit"}

Preview (no screen needed): python overlay.py --preview [out.png]
"""

import ctypes
import ctypes.wintypes as wt
from functools import lru_cache
import json
import math
import os
import queue
import sys
import threading
import time

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont

try:
    sys.stdin.reconfigure(encoding="utf-8")
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

# ----------------------------------------------------------------------------
# Win32 plumbing
# ----------------------------------------------------------------------------

WS_EX_LAYERED = 0x00080000
WS_EX_TRANSPARENT = 0x00000020
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_NOACTIVATE = 0x08000000
ULW_ALPHA = 0x2
WDA_EXCLUDEFROMCAPTURE = 0x11
AC_SRC_OVER = 0
AC_SRC_ALPHA = 1

user32 = ctypes.windll.user32
gdi32 = ctypes.windll.gdi32
try:
    ctypes.windll.shcore.SetProcessDpiAwareness(2)
except Exception:
    pass


class BLENDFUNCTION(ctypes.Structure):
    _fields_ = [("BlendOp", ctypes.c_ubyte), ("BlendFlags", ctypes.c_ubyte),
                ("SourceConstantAlpha", ctypes.c_ubyte), ("AlphaFormat", ctypes.c_ubyte)]


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [("biSize", wt.DWORD), ("biWidth", wt.LONG), ("biHeight", wt.LONG),
                ("biPlanes", wt.WORD), ("biBitCount", wt.WORD), ("biCompression", wt.DWORD),
                ("biSizeImage", wt.DWORD), ("biXPelsPerMeter", wt.LONG),
                ("biYPelsPerMeter", wt.LONG), ("biClrUsed", wt.DWORD),
                ("biClrImportant", wt.DWORD)]


class BITMAPINFO(ctypes.Structure):
    _fields_ = [("bmiHeader", BITMAPINFOHEADER), ("bmiColors", wt.DWORD * 3)]


gdi32.CreateCompatibleDC.restype = ctypes.c_void_p
gdi32.CreateCompatibleDC.argtypes = [ctypes.c_void_p]
gdi32.CreateDIBSection.restype = ctypes.c_void_p
gdi32.CreateDIBSection.argtypes = [ctypes.c_void_p, ctypes.POINTER(BITMAPINFO), wt.UINT,
                                   ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p, wt.DWORD]
gdi32.SelectObject.restype = ctypes.c_void_p
gdi32.SelectObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
gdi32.DeleteObject.argtypes = [ctypes.c_void_p]
gdi32.DeleteDC.argtypes = [ctypes.c_void_p]
user32.UpdateLayeredWindow.argtypes = [
    ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(wt.POINT), ctypes.POINTER(wt.SIZE),
    ctypes.c_void_p, ctypes.POINTER(wt.POINT), wt.DWORD, ctypes.POINTER(BLENDFUNCTION), wt.DWORD,
]
user32.CreateWindowExW.restype = wt.HWND
user32.CreateWindowExW.argtypes = [wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD,
    ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.HWND, wt.HMENU, wt.HINSTANCE, wt.LPVOID]
user32.ShowWindow.argtypes = [wt.HWND, ctypes.c_int]
user32.DestroyWindow.argtypes = [wt.HWND]
user32.IsWindow.argtypes = [wt.HWND]


def pump_messages():
    msg = wt.MSG()
    for _ in range(128):
        if not user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1):
            break
        if msg.message in (0x10, 0x12):  # WM_CLOSE / WM_QUIT
            return False
        user32.TranslateMessage(ctypes.byref(msg))
        user32.DispatchMessageW(ctypes.byref(msg))
    return True


def to_premul_bgra(img: Image.Image) -> bytes:
    arr = np.asarray(img.convert("RGBA"), dtype=np.uint16)
    a = arr[:, :, 3:4]
    rgb = (arr[:, :, :3] * a) // 255
    out = np.dstack([rgb[:, :, 2], rgb[:, :, 1], rgb[:, :, 0], arr[:, :, 3]]).astype(np.uint8)
    return np.ascontiguousarray(out).tobytes()


class LayeredImageWindow:
    """Native, initially hidden. Never map an opaque fullscreen Tk window."""

    def __init__(self, w, h):
        self.w, self.h = w, h
        flags = WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW | 0x8
        self.hwnd = user32.CreateWindowExW(flags, 'STATIC', '', 0x80000000,
            -32000, -32000, w, h, None, None, None, None)
        if not self.hwnd:
            raise ctypes.WinError()
        if os.environ.get("PI_OVERLAY_CAPTURE") != "1":
            try:
                user32.SetWindowDisplayAffinity(ctypes.c_void_p(self.hwnd), WDA_EXCLUDEFROMCAPTURE)
            except Exception:
                pass
        self.hdc = gdi32.CreateCompatibleDC(None)
        bmi = BITMAPINFO()
        bmi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        bmi.bmiHeader.biWidth = w
        bmi.bmiHeader.biHeight = -h
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = 32
        self.bits = ctypes.c_void_p()
        self.hbmp = gdi32.CreateDIBSection(self.hdc, ctypes.byref(bmi), 0,
                                           ctypes.byref(self.bits), None, 0)
        self.old_bitmap = gdi32.SelectObject(self.hdc, self.hbmp)
        if not self.hdc or not self.hbmp or not self.bits.value:
            user32.DestroyWindow(self.hwnd)
            raise RuntimeError('Cannot allocate overlay surface')
        self.shown = False
        self.pos = (-32000, -32000)

    def set_image(self, img: Image.Image) -> bool:
        if img.size != (self.w, self.h):
            return False
        data = to_premul_bgra(img)
        ctypes.memmove(self.bits, data, len(data))
        return True

    def set_patch(self, img, x, y):
        w, h = img.size
        if not (0 <= x <= self.w - w and 0 <= y <= self.h - h):
            raise ValueError('Patch outside overlay surface')
        # Top-down 32-bit DIB: preserve row stride and never retain a view after destroy.
        buf = (ctypes.c_uint32 * (self.w * self.h)).from_address(self.bits.value)
        pixels = np.ctypeslib.as_array(buf).reshape(self.h, self.w)
        pixels[y:y+h, x:x+w] = np.frombuffer(to_premul_bgra(img), np.uint32).reshape(h, w)

    def commit(self, alpha=255, x=None, y=None):
        if x is not None:
            self.pos = (int(x), int(y))
        px, py = self.pos
        blend = BLENDFUNCTION(AC_SRC_OVER, 0, max(0, min(255, int(alpha))), AC_SRC_ALPHA)
        pos = wt.POINT(px, py)
        size = wt.SIZE(self.w, self.h)
        src = wt.POINT(0, 0)
        ok = user32.UpdateLayeredWindow(ctypes.c_void_p(self.hwnd), None,
                                        ctypes.byref(pos), ctypes.byref(size),
                                        self.hdc, ctypes.byref(src), 0,
                                        ctypes.byref(blend), ULW_ALPHA)
        if not ok:
            self.hide()
            return False
        if not self.shown:
            user32.ShowWindow(self.hwnd, 8)  # SW_SHOWNA: do not activate
            self.shown = True
        return True

    def hide(self):
        if self.shown:
            user32.ShowWindow(self.hwnd, 0)
            self.shown = False

    def destroy(self):
        gdi32.SelectObject(self.hdc, self.old_bitmap)
        gdi32.DeleteObject(self.hbmp)
        gdi32.DeleteDC(self.hdc)
        user32.DestroyWindow(self.hwnd)


# ----------------------------------------------------------------------------
# Art helpers
# ----------------------------------------------------------------------------

def parse_color(text, fallback=(34, 211, 238)):
    t = (text or "").strip()
    if t.startswith("#"):
        t = t[1:]
        if len(t) == 3:
            t = "".join(ch * 2 for ch in t)
        if len(t) >= 6:
            try:
                return int(t[0:2], 16), int(t[2:4], 16), int(t[4:6], 16)
            except Exception:
                pass
    return fallback


def gradient(w, h, c1, c2, diagonal=0.35):
    gw, gh = max(2, min(w, 128)), max(2, min(h, 72))
    xs = np.linspace(0.0, 1.0, gw, dtype=np.float32)[None, :]
    ys = np.linspace(0.0, 1.0, gh, dtype=np.float32)[:, None]
    t = np.clip(xs * (1 - diagonal) + ys * diagonal, 0.0, 1.0)[:, :, None]
    arr = (np.array(c1, dtype=np.float32)[None, None, :] * (1 - t)
           + np.array(c2, dtype=np.float32)[None, None, :] * t).astype(np.uint8)
    return Image.fromarray(arr, "RGB").resize((w, h), Image.BICUBIC)


def paste_alpha(base: Image.Image, rgb: Image.Image, mask: Image.Image, opacity=1.0):
    if opacity != 1.0:
        mask = mask.point(lambda v: int(v * opacity))
    layer = Image.new("RGBA", base.size, (0, 0, 0, 0))
    layer.paste(rgb.convert("RGB"), (0, 0))
    layer.putalpha(mask)
    base.alpha_composite(layer)


def radial_sprite(radius, color, power=2.0):
    """Soft radial glow (RGBA), size ~2*radius."""
    d = int(radius * 2 + 2)
    yy, xx = np.mgrid[0:d, 0:d].astype(np.float32)
    c = d / 2.0
    dist = np.sqrt((xx - c) ** 2 + (yy - c) ** 2) / max(1.0, float(radius))
    val = np.clip(1.0 - dist, 0.0, 1.0) ** power
    arr = np.zeros((d, d, 4), dtype=np.uint8)
    arr[:, :, 0], arr[:, :, 1], arr[:, :, 2] = color
    arr[:, :, 3] = (val * 255).astype(np.uint8)
    return Image.fromarray(arr, "RGBA")


@lru_cache(maxsize=4)
def load_font(size, bold=True):
    for path in (("C:/Windows/Fonts/msyhbd.ttc" if bold else "C:/Windows/Fonts/msyh.ttc"),
                 "C:/Windows/Fonts/msyh.ttc",
                 "C:/Windows/Fonts/segoeuib.ttf",
                 "C:/Windows/Fonts/segoeui.ttf"):
        try:
            if os.path.exists(path):
                return ImageFont.truetype(path, size)
        except Exception:
            continue
    return ImageFont.load_default()


# ----------------------------------------------------------------------------
# Frame art
# ----------------------------------------------------------------------------

_FRAME_CACHE = {}


def render_frame(sw, sh, cfg):
    c1 = parse_color(cfg.get("borderColor", "#22d3ee"))
    c2 = parse_color(cfg.get("borderColor2", "#a78bfa"))
    key = (sw, sh, c1, c2, bool(cfg.get('border', True)))
    if key in _FRAME_CACHE:
        return _FRAME_CACHE[key]

    img = Image.new("RGBA", (sw, sh), (0, 0, 0, 0))
    if not cfg.get("border", True):
        _FRAME_CACHE[key] = img
        return img

    # Avoid a 4x pixel supersampling pass on large displays.
    S = 1 if sw * sh >= 1920 * 1080 else 2
    W, H = sw * S, sh * S
    inset = 3 * S
    radius = 16 * S
    line_w = 3 * S

    mask = Image.new("L", (W, H), 0)
    ImageDraw.Draw(mask).rounded_rectangle([inset, inset, W - inset - 1, H - inset - 1],
                                           radius=radius, outline=255, width=line_w)
    glow = mask.filter(ImageFilter.GaussianBlur(radius=10 * S)).point(
        lambda v: min(255, int(v * 1.5)))
    grad = gradient(W, H, c1, c2).convert("RGB")
    hi = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    paste_alpha(hi, grad, glow, opacity=0.45)
    paste_alpha(hi, grad, mask, opacity=1.0)
    img.alpha_composite(hi.resize((sw, sh), Image.LANCZOS))

    _FRAME_CACHE[key] = img
    if len(_FRAME_CACHE) > 3:
        _FRAME_CACHE.pop(next(iter(_FRAME_CACHE)))
    return img


# ----------------------------------------------------------------------------
# Pill art
# ----------------------------------------------------------------------------

class PillArt:
    def __init__(self, label, c1, c2):
        self.c1, self.c2 = c1, c2
        S = 3
        self.S = S
        font = load_font(23 * S, bold=True)
        probe = ImageDraw.Draw(Image.new("RGBA", (8, 8)))
        # Constant dimensions let us update text without destroying the HWND.
        while len(label) > 1 and probe.textlength(label, font=font) > 540*S:
            label = label[:-2] + '…'
        bb = probe.textbbox((0, 0), label, font=font)
        tw, th = bb[2] - bb[0], bb[3] - bb[1]
        pad_l, dot_area, pad_r = 18 * S, 18 * S, 20 * S
        w = 608 * S
        pad_l = max(pad_l, (w - tw - dot_area) // 2)
        h = 54 * S
        self.dot_cx = pad_l + 4 * S
        self.dot_cy = h // 2
        self.out_w, self.out_h = w // S, h // S
        base = self._shell(w, h, S, c1, c2).copy()
        ImageDraw.Draw(base).text((pad_l + dot_area, self.dot_cy - th // 2 - bb[1]),
                                  label, font=font, fill=(234, 240, 252, 255))
        self.base = base.resize((self.out_w, self.out_h), Image.LANCZOS)
        # Align to output pixels. Include the halo, Lanczos spread and an extra
        # filter margin so cropped resampling matches a full-surface resize.
        x, y = self.dot_cx // S, self.dot_cy // S
        self.dot_pos = (x - 14, y - 14)
        self.dot_base = base.crop(((x-18)*S, (y-18)*S, (x+18)*S, (y+18)*S))
        self.dot_cx -= (x-18)*S
        self.dot_cy -= (y-18)*S

    @staticmethod
    @lru_cache(maxsize=2)
    def _shell(w, h, S, c1, c2):
        base = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        # drop shadow
        sh = Image.new("L", (w, h), 0)
        ImageDraw.Draw(sh).rounded_rectangle([4 * S, 5 * S, w - 4 * S - 1, h - 4 * S - 1],
                                             radius=h // 2, fill=150)
        sh = sh.filter(ImageFilter.GaussianBlur(radius=6 * S))
        shl = Image.new("RGBA", (w, h), (6, 8, 14, 0))
        shl.putalpha(sh)
        base.alpha_composite(shl)
        # glass body
        bm = Image.new("L", (w, h), 0)
        ImageDraw.Draw(bm).rounded_rectangle([0, 0, w - 1, h - 1], radius=h // 2, fill=255)
        body = Image.new("RGBA", (w, h), (18, 20, 28, 240))
        base.alpha_composite(Image.composite(body, Image.new("RGBA", (w, h), (0, 0, 0, 0)), bm))
        # gradient rim (inner, 1.5px)
        rim = Image.new("L", (w, h), 0)
        ImageDraw.Draw(rim).rounded_rectangle([1 * S, 1 * S, w - 1 * S - 1, h - 1 * S - 1],
                                              radius=h // 2 - S, outline=255, width=max(1, int(1.5 * S)))
        grad = gradient(w, h, c1, c2, diagonal=0.0).convert("RGB")
        rl = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        paste_alpha(rl, grad, rim, opacity=0.6)
        base.alpha_composite(rl)
        # subtle top highlight
        hl = Image.new("L", (w, h), 0)
        ImageDraw.Draw(hl).rounded_rectangle([4 * S, 2 * S, w - 4 * S - 1, h // 2 - 2 * S],
                                             radius=h // 2, fill=22)
        hl = hl.filter(ImageFilter.GaussianBlur(radius=2 * S))
        hll = Image.new("RGBA", (w, h), (255, 255, 255, 0))
        hll.putalpha(hl)
        base.alpha_composite(hll)
        return base

    def render(self, phase):
        img = self.base.copy()
        img.paste(self.render_dot(phase), self.dot_pos)
        return img

    def render_dot(self, phase):
        pulse = 0.5 + 0.5 * math.sin(phase * 2 * math.pi)
        img = self.dot_base.copy()
        S = self.S
        cx, cy = self.dot_cx, self.dot_cy
        halo = radial_sprite((7.5 + 2.5 * pulse) * S, self.c1, power=2.0)
        halo.putalpha(halo.split()[3].point(lambda v: int(v * (0.22 + 0.30 * pulse))))
        img.alpha_composite(halo, (int(cx - halo.width / 2), int(cy - halo.height / 2)))
        d = ImageDraw.Draw(img)
        r = 3.4 * S * (0.92 + 0.08 * pulse)
        d.ellipse([cx - r, cy - r, cx + r, cy + r], fill=tuple(self.c1) + (255,))
        d.ellipse([cx - r * 0.55, cy - r * 0.8, cx + r * 0.05, cy - r * 0.15],
                  fill=(255, 255, 255, 200))
        return img.resize((36, 36), Image.LANCZOS).crop((4, 4, 32, 32))


# ----------------------------------------------------------------------------
# Transparent sprites; the OS pointer remains untouched.
# ----------------------------------------------------------------------------

def ring(color, radius=19):
    img = Image.new('RGBA', (288, 288))
    draw = ImageDraw.Draw(img)
    for width, alpha in ((8, 32), (5, 75), (2, 245)):
        r = 3 * (radius + width / 2)
        draw.ellipse((144-r, 144-r, 144+r, 144+r), outline=color + (alpha,), width=width*3)
    return img.resize((96, 96), Image.LANCZOS)


def coordinates(value, count):
    if isinstance(value, (list, tuple)) and len(value) == count:
        if all(type(v) is int and abs(v) < 2**30 for v in value):
            return tuple(value)
    return None


# ----------------------------------------------------------------------------
# Controller
# ----------------------------------------------------------------------------

class Overlay:
    FADE_IN = 0.16
    FADE_OUT = 0.34

    def __init__(self):
        self.sw = user32.GetSystemMetrics(0)
        self.sh = user32.GetSystemMetrics(1)
        self.frame_win = LayeredImageWindow(self.sw, self.sh)
        self.pill_win = None
        self.pill_art = None
        self.pill_dirty = False
        self.pill_previous = self.pill_blend = None
        self.cursor_state = None
        self.active_until = 0.0
        self.cursor_win = LayeredImageWindow(96, 96)
        self.ripple_win = LayeredImageWindow(96, 96)
        self.ripple = None
        self.target = None
        self.frame_sig = None
        self.frame_alpha = None
        self.target_win = None
        self.ring_color = None

        self.visible = False
        self.until = 0.0
        self.fade_dir = 0
        self.fade_t0 = 0.0
        self.alpha = 0.0
        self.cfg = {}
        self.sig = None
        self.cursor_xy = wt.POINT()
        self.inbox = queue.Queue()
        threading.Thread(target=self._stdin_loop, daemon=True).start()

    def _stdin_loop(self):
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                request = json.loads(line)
                if request.get('cmd') == 'abort':
                    # Dedicated visual-only process. Do not wait for a blocked renderer.
                    os._exit(0)
                self.inbox.put(request)
            except Exception:
                continue
        os._exit(0)  # owner disconnected: never leave a topmost surface behind

    # ------------------------------ control ------------------------------

    def start(self, ms, cfg):
        self.cfg = dict(cfg or {})
        self.until = time.time() + max(0.2, float(ms) / 1000.0)
        self.cc = parse_color(self.cfg.get('cursorColor', '#fbbf24'), (251, 191, 36))
        self._target(self.cfg.get('target'))
        if self.cfg.get('click') is not None:
            self._click(self.cfg['click'])
        self._intent(self.cfg.get('intent'))
        if self.cfg.get('cursor', True):
            if self.cc != self.ring_color:
                self.cursor_win.set_image(ring(self.cc))
                self.ring_color = self.cc
                self.cursor_state = None
        else:
            self.cursor_win.hide()
            self.cursor_state = None
        if not self.visible or self.fade_dir == -1:
            self.fade_dir = 1
            self.fade_t0 = time.time() - self.alpha * self.FADE_IN
        self.visible = True

    def _target(self, rect):
        self.target = coordinates(rect, 4)
        if self.target and min(self.target[2:]) <= 0:
            self.target = None
        sig = (self.cfg.get('borderColor'), self.cfg.get('borderColor2'),
               self.cfg.get('border', True))
        if sig != self.frame_sig:
            self.frame_win.set_image(render_frame(self.sw, self.sh, self.cfg))
            self.frame_sig = sig
            self.frame_alpha = None
        # Target changes should never rebuild the full desktop bitmap.
        if self.target:
            x, y, w, h = self.target
            w, h = min(w,self.sw), min(h,self.sh)
            size = (w+6, h+6)
            if not self.target_win or (self.target_win.w,self.target_win.h) != size:
                if self.target_win:
                    self.target_win.destroy()
                self.target_win = LayeredImageWindow(*size)
            mark = Image.new('RGBA',size)
            ImageDraw.Draw(mark).rounded_rectangle((0,0,w+5,h+5),radius=6,outline=self.cc+(240,),width=3)
            self.target_win.set_image(mark)
            self.target_win.commit(255,x-3,y-3)
        elif self.target_win:
            self.target_win.hide()

    def _click(self, point):
        xy = coordinates(point, 2)
        if xy:
            self.ripple = (*xy, time.time())

    def _intent(self, text):
        label = text or self.cfg.get('label')
        if label is None:
            label = 'Pi 正在操作'
        label = ' '.join(str(label).split())[:96]
        c1 = parse_color(self.cfg.get('borderColor', '#22d3ee'))
        c2 = parse_color(self.cfg.get('borderColor2', '#a78bfa'))
        sig = (c1, c2, label)
        if sig != self.sig:
            self.sig = sig
            self.pill_dirty = True
            if label:
                if self.pill_art and self.pill_win.shown and self.fade_dir == 0 and self.alpha == 1:
                    if self.pill_previous is None:
                        self.pill_previous = self.pill_art.render((time.time() - self._t0) * 0.55)
                    elif self.pill_blend is not None:
                        self.pill_previous = self.pill_blend
                    self.blend_start = time.time()
                self.pill_art = PillArt(label, c1, c2)
                if (self.pill_win is None or
                        (self.pill_win.w, self.pill_win.h) != (self.pill_art.out_w, self.pill_art.out_h)):
                    if self.pill_win is not None:
                        self.pill_win.destroy()
                    self.pill_win = LayeredImageWindow(self.pill_art.out_w, self.pill_art.out_h)
            else:
                self.pill_art = None
                self.pill_previous = self.pill_blend = None
                if self.pill_win:
                    self.pill_win.hide()

    def stop(self):
        if self.visible and self.fade_dir != -1:
            self.fade_dir = -1
            self.fade_t0 = time.time()

    def _hide_all(self):
        self.visible = False
        self.fade_dir = 0
        self.alpha = 0.0
        self.frame_win.hide()
        self.frame_alpha = None
        if self.target_win:
            self.target_win.hide()
        if self.pill_win is not None:
            self.pill_win.hide()
        self.pill_previous = self.pill_blend = None
        self.cursor_win.hide()
        self.cursor_state = None
        self.ripple_win.hide()
        self.ripple = None

    # ------------------------------ frame loop ------------------------------

    def tick(self):
        try:
            while True:
                req = self.inbox.get_nowait()
                if not isinstance(req, dict):
                    continue
                cmd = req.get("cmd")
                if cmd == "show":
                    cfg = req.get('cfg') or {}
                    self.start(float(req.get('ms',4000)), cfg)
                    if req.get('ready') and self.pill_win and self.pill_art:
                        self.pill_previous = self.pill_blend = None
                        img = self.pill_art.render(0)
                        self.pill_win.set_image(img)
                        if self.pill_win.commit(255,(self.sw-img.width)//2,16):
                            self.alpha, self.fade_dir = 1.0, 0
                            print(req['ready'],flush=True)
                elif cmd == "hide":
                    self.stop()
                elif cmd == "quit":
                    return False
                elif self.visible:
                    if cmd == 'intent':
                        self._intent(req.get('text'))
                    elif cmd == 'target':
                        self._target(req.get('rect'))
                    elif cmd == 'click':
                        self._click((req.get('x'), req.get('y')))
        except queue.Empty:
            pass
        if not self.visible:
            return True

        now = time.time()
        if self.fade_dir != -1 and now > self.until:
            self.fade_dir = -1
            self.fade_t0 = now

        if self.fade_dir == 1:
            self.alpha = min(1.0, (now - self.fade_t0) / self.FADE_IN)
            if self.alpha >= 1.0:
                self.fade_dir = 0
        elif self.fade_dir == -1:
            self.alpha = max(0.0, 1.0 - (now - self.fade_t0) / self.FADE_OUT)
            if self.alpha <= 0.0:
                self._hide_all()
                return True

        a255 = int(round(255 * self.alpha))
        phase = ((now - self._t0) * 0.55) % 1.0

        if self.cfg.get('border',True):
            if self.frame_alpha != a255 and self.frame_win.commit(alpha=a255,x=0,y=0):
                self.frame_alpha = a255
        else:
            self.frame_win.hide()

        if self.pill_art is not None and self.pill_win is not None:
            art = self.pill_art
            if self.pill_previous is not None and (self.fade_dir or now - self.blend_start >= 0.14):
                self.pill_previous = self.pill_blend = None
            if self.pill_previous is not None:
                t = max(0, (now - self.blend_start) / 0.14)
                self.pill_blend = Image.blend(self.pill_previous, art.render(phase), t*t*(3-2*t))
                self.pill_win.set_image(self.pill_blend)
            else:
                if self.pill_dirty:
                    self.pill_win.set_image(art.base)
                    self.pill_dirty = False
                self.pill_win.set_patch(art.render_dot(phase), *art.dot_pos)
            self.pill_win.commit(alpha=a255, x=(self.sw - art.out_w) // 2, y=16)

        if self.cfg.get('cursor', True) and user32.GetCursorPos(ctypes.byref(self.cursor_xy)):
            state = (a255, self.cursor_xy.x - 48, self.cursor_xy.y - 48)
            if state != self.cursor_state:
                if self.cursor_state and state[1:] != self.cursor_state[1:]:
                    self.active_until = now + 0.2
                if self.cursor_win.commit(*state):
                    self.cursor_state = state
                else:
                    self.cursor_state = None
        if self.ripple:
            x, y, started = self.ripple
            t = max(0, (now - started) / 0.45)
            if t >= 1:
                self.ripple_win.hide()
                self.ripple = None
            else:
                self.ripple_win.set_image(ring(self.cc, 8 + 34 * (2*t - t*t)))
                self.ripple_win.commit(a255 * (1-t), x-48, y-48)
        return True

    _t0 = time.time()

    def _frame_ns(self):
        # Retain the original idle pulse/poll rate; track moving pointers at ~60 Hz.
        active = self.cursor_state and time.time() < self.active_until
        return 16_666_667 if active or self.pill_previous is not None else 33_000_000

    def run(self):
        next_ns = time.perf_counter_ns()
        try:
            while True:
                if not pump_messages() or not self.tick():
                    break
                next_ns += self._frame_ns()
                sleep = (next_ns - time.perf_counter_ns()) / 1e9
                if sleep > 0:
                    time.sleep(min(sleep, 0.05))
                else:
                    next_ns = time.perf_counter_ns()
        finally:
            for w in (self.frame_win, self.pill_win, self.cursor_win, self.ripple_win, self.target_win):
                if w is not None:
                    w.destroy()


# ----------------------------------------------------------------------------
# Preview (design check without driving the desktop)
# ----------------------------------------------------------------------------

def _preview(out_path=None):
    # Synthetic canvas: preview never captures desktop content.
    out_path = out_path or os.environ.get("PI_OVERLAY_PREVIEW",
                                          "C:/Windows/Temp/overlay-preview.png")
    sw, sh = 1280, 720
    cfg = {}
    try:
        st = os.path.join(os.path.dirname(os.path.abspath(__file__)), "settings.json")
        if os.path.exists(st):
            with open(st, encoding="utf-8") as fh:
                cfg = (json.load(fh).get("overlay") or {})
    except Exception:
        pass
    screen = Image.new('RGBA', (sw, sh), '#192233')
    screen.alpha_composite(render_frame(sw, sh, cfg))
    c1 = parse_color(cfg.get("borderColor", "#22d3ee"))
    c2 = parse_color(cfg.get("borderColor2", "#a78bfa"))
    cc = parse_color(cfg.get("cursorColor", "#fbbf24"), fallback=(251, 191, 36))
    label = cfg.get("label", "Pi 正在操作")
    pill = PillArt(label, c1, c2).render(0.25)
    screen.alpha_composite(pill, ((sw - pill.width) // 2, 16))
    screen.alpha_composite(ring(cc), (sw // 2 + 112, sh // 2 - 48))
    screen.convert("RGB").save(out_path)
    print(out_path)


if __name__ == "__main__":
    if "--preview" in sys.argv:
        idx = sys.argv.index("--preview")
        _preview(sys.argv[idx + 1] if len(sys.argv) > idx + 1 else None)
    else:
        Overlay().run()
