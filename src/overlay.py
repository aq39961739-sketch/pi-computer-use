"""
Agent-activity overlay (v2): soft gradient frame + glowing cursor ring + pill.

Rendering: Pillow draws premultiplied BGRA frames; each frame is pushed to a
click-through layered window (tkinter host + UpdateLayeredWindow) so edges are
properly antialiased and alpha-blended. All windows are click-through, never
take focus, and are excluded from our own screenshots.

Windows:
  frame  - full screen: 2px cyan->violet gradient border with soft inner glow
  pill   - top center: dark glass pill, pulsing dot + label
  cursor - 96px sprite: amber ring with halo + center dot, follows the pointer

Protocol (JSON lines on stdin):
  {"cmd":"show","ms":4000,"cfg":{...}}
  {"cmd":"hide"}
  {"cmd":"quit"}

Preview (no screen needed): python overlay.py --preview [out.png]
"""

import ctypes
import ctypes.wintypes as wt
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
user32.GetParent.restype = ctypes.c_void_p
user32.GetParent.argtypes = [ctypes.c_void_p]


def to_premul_bgra(img: Image.Image) -> bytes:
    arr = np.asarray(img.convert("RGBA"), dtype=np.uint16)
    a = arr[:, :, 3:4]
    rgb = (arr[:, :, :3] * a) // 255
    out = np.dstack([rgb[:, :, 2], rgb[:, :, 1], rgb[:, :, 0], arr[:, :, 3]]).astype(np.uint8)
    return np.ascontiguousarray(out).tobytes()


class LayeredImageWindow:
    """tkinter toplevel used as a click-through layered canvas (UpdateLayeredWindow)."""

    def __init__(self, w, h):
        import tkinter as tk
        self.w, self.h = w, h
        self.root = tk.Tk()
        self.root.overrideredirect(True)
        self.root.attributes("-topmost", True)
        self.root.geometry(f"{w}x{h}+0+0")
        self.root.configure(bg="black")
        self.root.update_idletasks()
        self.hwnd = user32.GetParent(ctypes.c_void_p(self.root.winfo_id())) or self.root.winfo_id()
        ex = user32.GetWindowLongW(ctypes.c_void_p(self.hwnd), -20)
        user32.SetWindowLongW(ctypes.c_void_p(self.hwnd), -20,
                              ex | WS_EX_LAYERED | WS_EX_TRANSPARENT |
                              WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW)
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
        gdi32.SelectObject(self.hdc, self.hbmp)
        # Keep the window mapped (withdrawn windows reject UpdateLayeredWindow with
        # ERROR_INVALID_PARAMETER); move it off-screen until it is shown.
        self.root.update_idletasks()
        self.root.deiconify()
        self.root.update_idletasks()
        user32.SetWindowPos(ctypes.c_void_p(self.hwnd), -1, -32000, -32000, w, h, 0x0010 | 0x0040)
        self.shown = False
        self.pos = (-32000, -32000)

    def set_image(self, img: Image.Image) -> bool:
        if img.size != (self.w, self.h):
            return False
        data = to_premul_bgra(img)
        ctypes.memmove(self.bits, data, len(data))
        return True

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
        self.shown = True
        return bool(ok)

    def hide(self):
        if self.shown:
            user32.SetWindowPos(ctypes.c_void_p(self.hwnd), -1, -32000, -32000,
                                self.w, self.h, 0x0010 | 0x0040)
            self.shown = False

    def destroy(self):
        try:
            self.root.destroy()
        except Exception:
            pass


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
    key = (sw, sh, c1, c2)
    if key in _FRAME_CACHE:
        return _FRAME_CACHE[key]

    img = Image.new("RGBA", (sw, sh), (0, 0, 0, 0))
    if not cfg.get("border", True):
        _FRAME_CACHE[key] = img
        return img

    S = 2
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
        font = load_font(15 * S, bold=True)
        probe = ImageDraw.Draw(Image.new("RGBA", (8, 8)))
        bb = probe.textbbox((0, 0), label, font=font)
        tw, th = bb[2] - bb[0], bb[3] - bb[1]
        pad_l, dot_area, pad_r = 18 * S, 18 * S, 20 * S
        w = ((pad_l + dot_area + tw + pad_r) // 2) * 2
        h = (40 * S // 2) * 2
        self.dot_cx = pad_l + 4 * S
        self.dot_cy = h // 2
        self.w3, self.h3 = w, h
        self.out_w, self.out_h = w // S, h // S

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
        # label
        ImageDraw.Draw(base).text((pad_l + dot_area, self.dot_cy - th // 2 - bb[1]),
                                  label, font=font, fill=(234, 240, 252, 255))
        self.base3 = base
        self.base = base.resize((self.out_w, self.out_h), Image.LANCZOS)

    def render(self, phase):
        pulse = 0.5 + 0.5 * math.sin(phase * 2 * math.pi)
        img = self.base3.copy()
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
        return img.resize((self.out_w, self.out_h), Image.LANCZOS)


# ----------------------------------------------------------------------------
# Highlight system cursor (replaces the arrow while the overlay is visible)
# ----------------------------------------------------------------------------

OCR_NORMAL = 32512
SPI_SETCURSORS = 0x0057


class SystemCursor:
    """Swaps the system arrow for a crisply redrawn version with an accent outline.

    The arrow is drawn as vector polygons at 16x supersampling, so the result is
    smooth at the native 32px system cursor size (no upscaling, no blur).
    Restoring re-reads the user's cursor scheme.
    """

    # classic pointer shape in a 32-unit grid
    ARROW = [(2.5, 2.0), (2.5, 24.0), (8.2, 18.6), (12.2, 26.8),
             (16.2, 24.8), (12.4, 16.8), (19.5, 15.8)]
    HOTSPOT = (2, 2)

    def __init__(self, color, outline=1.7, size=None):
        self.color = tuple(color)
        self.outline = float(outline)
        self.size = int(size or user32.GetSystemMetrics(13) or 32)
        self.active = False
        self.cur_path = None

    def render(self):
        """Vector-render the cursor at native size with strong antialiasing."""
        from PIL import Image, ImageDraw
        size = max(16, min(self.size, 64))
        S = 16
        W = size * S
        k = W / 32.0
        pts = [(x * k, y * k) for x, y in self.ARROW]

        img = Image.new("RGBA", (W, W), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)
        d.polygon(pts, fill=(255, 255, 255, 255))
        w = max(1, int(round(self.outline * k)))
        for i in range(len(pts)):
            a, b = pts[i], pts[(i + 1) % len(pts)]
            d.line([a, b], fill=self.color + (255,), width=w)
            r = w / 2.0
            d.ellipse([a[0] - r, a[1] - r, a[0] + r, a[1] + r],
                      fill=self.color + (255,))
        return img.resize((size, size), Image.LANCZOS)

    @staticmethod
    def _write_cur(img, hotspot, path):
        import struct
        import numpy as np
        a = np.asarray(img.convert("RGBA")).astype(np.uint8)
        h, w = a.shape[:2]
        bgra = a[:, :, [2, 1, 0, 3]][::-1].copy()  # BGRA, bottom-up
        and_row = ((w + 31) // 32) * 4
        and_mask = b"\x00" * (and_row * h)
        data = struct.pack("<IiiHHIIiiII", 40, w, h * 2, 1, 32, 0,
                           len(bgra) + len(and_mask), 0, 0, 0, 0)
        data += bgra.tobytes() + and_mask
        header = struct.pack("<HHH", 0, 2, 1)
        entry = struct.pack("<BBBBHHII", w if w < 256 else 0, h if h < 256 else 0, 0, 0,
                            hotspot[0], hotspot[1], len(data), 6 + 16)
        with open(path, "wb") as fh:
            fh.write(header + entry + data)

    def install(self):
        if self.active:
            return True
        try:
            tmp_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cursor")
            os.makedirs(tmp_dir, exist_ok=True)
            self.cur_path = os.path.join(tmp_dir, "pi-cursor.cur")
            img = self.render()
            self._write_cur(img, self.HOTSPOT, self.cur_path)

            user32.LoadImageW.restype = ctypes.c_void_p
            user32.LoadImageW.argtypes = [ctypes.c_void_p, wt.LPCWSTR, wt.UINT,
                                          ctypes.c_int, ctypes.c_int, wt.UINT]
            handle = user32.LoadImageW(None, self.cur_path, 2, 0, 0, 0x0010)
            if not handle:
                return False
            copy = user32.CopyIcon(ctypes.c_void_p(handle))
            if not copy:
                return False
            ok = user32.SetSystemCursor(ctypes.c_void_p(copy), OCR_NORMAL)
            if ok:
                self.active = True
            return bool(ok)
        except Exception:
            return False

    def restore(self):
        if not self.active:
            return
        try:
            user32.SystemParametersInfoW(SPI_SETCURSORS, 0, None, 0)
        except Exception:
            pass
        self.active = False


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
        self.sys_cursor = None

        self.visible = False
        self.until = 0.0
        self.fade_dir = 0
        self.fade_t0 = 0.0
        self.alpha = 0.0
        self.cfg = {}
        self.sig = None
        self.cursor_xy = (0, 0)
        self.frame_shown = False
        self.inbox = queue.Queue()
        threading.Thread(target=self._stdin_loop, daemon=True).start()

    def _stdin_loop(self):
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                self.inbox.put(json.loads(line))
            except Exception:
                continue
        self.inbox.put({"cmd": "quit"})

    # ------------------------------ control ------------------------------

    def start(self, ms, cfg):
        self.cfg = dict(cfg or {})
        self.until = time.time() + max(0.2, float(ms) / 1000.0)
        c1 = parse_color(self.cfg.get("borderColor", "#22d3ee"))
        c2 = parse_color(self.cfg.get("borderColor2", "#a78bfa"))
        cc = parse_color(self.cfg.get("cursorColor", "#fbbf24"), fallback=(251, 191, 36))
        label = self.cfg.get("label")
        if label is None:
            label = "Pi 正在操作"
        sig = (c1, c2, cc, label, bool(self.cfg.get("border", True)),
               bool(self.cfg.get("cursor", True)))
        if sig != self.sig:
            self.sig = sig
            frame = render_frame(self.sw, self.sh, self.cfg)
            self.frame_win.set_image(frame)
            if label:
                self.pill_art = PillArt(label, c1, c2)
                if (self.pill_win is None or
                        (self.pill_win.w, self.pill_win.h) != (self.pill_art.out_w, self.pill_art.out_h)):
                    if self.pill_win is not None:
                        self.pill_win.destroy()
                    self.pill_win = LayeredImageWindow(self.pill_art.out_w, self.pill_art.out_h)
            else:
                self.pill_art = None
            want_cursor = sig[5]
            if want_cursor:
                if self.sys_cursor is None:
                    self.sys_cursor = SystemCursor(cc)
                if self.sys_cursor.color != cc:
                    self.sys_cursor.restore()
                    self.sys_cursor = SystemCursor(cc)
            else:
                if self.sys_cursor is not None:
                    self.sys_cursor.restore()
                self.sys_cursor = None

        self.visible = True
        if self.fade_dir != 1:
            self.fade_dir = 1
            self.fade_t0 = time.time()
            self.alpha = min(self.alpha, 0.001)

    def stop(self):
        if self.visible and self.fade_dir != -1:
            self.fade_dir = -1
            self.fade_t0 = time.time()

    def _hide_all(self):
        self.visible = False
        self.fade_dir = 0
        self.alpha = 0.0
        self.frame_win.hide()
        if self.pill_win is not None:
            self.pill_win.hide()
        if self.sys_cursor is not None:
            self.sys_cursor.restore()
        self.frame_shown = False

    # ------------------------------ frame loop ------------------------------

    def tick(self):
        now = time.time()
        try:
            while True:
                req = self.inbox.get_nowait()
                cmd = req.get("cmd")
                if cmd == "show":
                    self.start(float(req.get("ms", 4000)), req.get("cfg") or {})
                elif cmd == "hide":
                    self.stop()
                elif cmd == "quit":
                    return False
        except queue.Empty:
            pass
        if not self.visible:
            return True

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

        if self.cfg.get("border", True):
            self.frame_win.commit(alpha=a255, x=0, y=0)
        else:
            self.frame_win.hide()

        if self.pill_art is not None and self.pill_win is not None:
            pimg = self.pill_art.render(phase)
            self.pill_win.set_image(pimg)
            self.pill_win.commit(alpha=a255, x=(self.sw - pimg.width) // 2, y=16)

        if self.sys_cursor is not None and not self.sys_cursor.active:
            self.sys_cursor.install()
        return True

    _t0 = time.time()

    def run(self):
        frame_ns = 33_000_000  # ~30fps
        next_ns = time.perf_counter_ns()
        try:
            while True:
                if not self.tick():
                    break
                next_ns += frame_ns
                sleep = (next_ns - time.perf_counter_ns()) / 1e9
                if sleep > 0:
                    time.sleep(min(sleep, 0.05))
                else:
                    next_ns = time.perf_counter_ns()
        finally:
            if self.sys_cursor is not None:
                self.sys_cursor.restore()
            for w in (self.frame_win, self.pill_win):
                if w is not None:
                    w.destroy()


# ----------------------------------------------------------------------------
# Preview (design check without driving the desktop)
# ----------------------------------------------------------------------------

def _preview(out_path=None):
    from PIL import ImageGrab
    out_path = out_path or os.environ.get("PI_OVERLAY_PREVIEW",
                                          "C:/Windows/Temp/overlay-preview.png")
    sw, sh = user32.GetSystemMetrics(0), user32.GetSystemMetrics(1)
    cfg = {}
    try:
        st = os.path.join(os.path.dirname(os.path.abspath(__file__)), "settings.json")
        if os.path.exists(st):
            with open(st, encoding="utf-8") as fh:
                cfg = (json.load(fh).get("overlay") or {})
    except Exception:
        pass
    screen = ImageGrab.grab(all_screens=True).convert("RGBA")
    screen.alpha_composite(render_frame(sw, sh, cfg))
    c1 = parse_color(cfg.get("borderColor", "#22d3ee"))
    c2 = parse_color(cfg.get("borderColor2", "#a78bfa"))
    cc = parse_color(cfg.get("cursorColor", "#fbbf24"), fallback=(251, 191, 36))
    label = cfg.get("label", "Pi 正在操作")
    pill = PillArt(label, c1, c2).render(0.25)
    screen.alpha_composite(pill, ((sw - pill.width) // 2, 16))
    sc = SystemCursor(cc)
    cur = sc.render()
    px, py = sw // 2 + 160, sh // 2
    screen.alpha_composite(cur, (px - sc.HOTSPOT[0], py - sc.HOTSPOT[1]))
    screen.convert("RGB").save(out_path)
    print(out_path)


if __name__ == "__main__":
    if "--preview" in sys.argv:
        idx = sys.argv.index("--preview")
        _preview(sys.argv[idx + 1] if len(sys.argv) > idx + 1 else None)
    else:
        Overlay().run()
