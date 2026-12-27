"""
Computer-use backend for Windows (ChatGPT-style).

Modes:
  python gui.py <command> '<json args>'   one-shot: run command, print one JSON line
  python gui.py --serve                   long-lived daemon: JSON lines on stdin -> JSON lines on stdout

Commands: info, screenshot, act, ocr, uia, window, clipboard, ping, shutdown
(plus click/move/drag/scroll/type/key/wait for scripting).

Features
  - coordinate grid burned into screenshots (grid=true)
  - Windows OCR: read text, locate text, click text
  - UIA control lookup for native dialogs (best effort, OCR fallback)
  - batch `act` returning one screenshot
  - wait_for (text appears) and wait_idle (screen settles)
  - danger words need explicit confirmation before clicking
"""

import ctypes
import ctypes.wintypes as wt
import json
import os
import re
import sys
import threading
import time

HOME = os.path.expanduser("~")
SHOT_DIR = os.path.join(HOME, ".pi", "agent", "computer-use", "shots")
SETTINGS_PATH = os.path.join(HOME, ".pi", "agent", "computer-use", "settings.json")

try:
    ctypes.windll.shcore.SetProcessDpiAwareness(2)
except Exception:
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32

try:
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stdin.reconfigure(encoding="utf-8")
except Exception:
    pass


def out(obj):
    json.dump(obj, sys.stdout, ensure_ascii=False)
    sys.stdout.write("\n")
    sys.stdout.flush()


DEFAULT_SETTINGS = {
    "confirmText": ["删除", "清空", "提交", "发送", "支付", "付款", "购买", "下单",
                    "分配", "批量", "结束", "暂停", "移除", "重置", "覆盖", "解绑"],
    "dangerKeys": ["alt+f4", "winleft+d", "winleft+l", "ctrl+w"],
    "overlay": {
        "enabled": True,
        "border": True,
        "borderColor": "#22d3ee",
        "borderColor2": "#a78bfa",
        "cursor": True,
        "cursorColor": "#22d3ee",
        "label": "Pi 正在操作",
        "durationMs": 4000,
    },
}


def load_settings():
    try:
        with open(SETTINGS_PATH, encoding="utf-8") as fh:
            data = json.load(fh)
        merged = dict(DEFAULT_SETTINGS)
        merged.update(data)
        return merged
    except Exception:
        return dict(DEFAULT_SETTINGS)


# ============================== overlay (visual indicator) ==============================
# A click-through, topmost, capture-excluded frame drawn around the primary screen
# while the agent is driving, plus a ring that follows the cursor.

_OVERLAY = None
_OVERLAY_LOCK = threading.Lock()


def _overlay_enabled():
    cfg = load_settings().get("overlay") or {}
    return bool(cfg.get("enabled", True))


def overlay_show(duration_ms=None, cfg_override=None):
    """Show the agent-active frame for duration_ms (auto-hides)."""
    if not _overlay_enabled():
        return False
    cfg = dict(load_settings().get("overlay") or {})
    if cfg_override:
        cfg.update(cfg_override)
    ms = int(duration_ms if duration_ms is not None else cfg.get("durationMs", 4000))
    try:
        with _OVERLAY_LOCK:
            proc = _ensure_overlay_proc(cfg)
            proc.stdin.write(json.dumps({"cmd": "show", "ms": ms, "cfg": cfg}) + "\n")
            proc.stdin.flush()
        return True
    except Exception:
        return False


def overlay_hide():
    try:
        with _OVERLAY_LOCK:
            proc = _OVERLAY
            if proc and proc.poll() is None:
                proc.stdin.write(json.dumps({"cmd": "hide"}) + "\n")
                proc.stdin.flush()
    except Exception:
        pass


def overlay_stop():
    global _OVERLAY
    proc = _OVERLAY
    _OVERLAY = None
    if not proc:
        return
    try:
        if proc.poll() is None:
            try:
                proc.stdin.write(json.dumps({"cmd": "quit"}) + "\n")
                proc.stdin.flush()
            except Exception:
                pass
            try:
                proc.stdin.close()
            except Exception:
                pass
            proc.wait(timeout=1.5)
    except Exception:
        pass
    try:
        if proc.poll() is None:
            proc.kill()
    except Exception:
        pass


def _ensure_overlay_proc(cfg):
    global _OVERLAY
    if _OVERLAY is not None and _OVERLAY.poll() is None:
        return _OVERLAY
    import subprocess
    overlay_py = os.path.join(os.path.dirname(os.path.abspath(__file__)), "overlay.py")
    _OVERLAY = subprocess.Popen(
        [sys.executable, overlay_py],
        stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        text=True, encoding="utf-8",
    )
    return _OVERLAY


# ============================== helpers ==============================

class RECT(ctypes.Structure):
    _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long),
                ("right", ctypes.c_long), ("bottom", ctypes.c_long)]


_PG = None


def load_pyautogui():
    global _PG
    if _PG is None:
        import pyautogui
        pyautogui.FAILSAFE = False
        pyautogui.PAUSE = 0.02
        _PG = pyautogui
    return _PG


def screen_metrics():
    return {
        "primary_width": user32.GetSystemMetrics(0),
        "primary_height": user32.GetSystemMetrics(1),
        "virtual_x": user32.GetSystemMetrics(76),
        "virtual_y": user32.GetSystemMetrics(77),
        "virtual_width": user32.GetSystemMetrics(78),
        "virtual_height": user32.GetSystemMetrics(79),
    }


def cursor_pos():
    pt = wt.POINT()
    user32.GetCursorPos(ctypes.byref(pt))
    return pt.x, pt.y


def dpi_scale():
    try:
        hdc = user32.GetDC(0)
        dpi = ctypes.windll.gdi32.GetDeviceCaps(hdc, 88)
        user32.ReleaseDC(0, hdc)
        return round(dpi / 96.0, 2)
    except Exception:
        return 1.0


def sleep_ms(value, default=0):
    try:
        ms = int(value if value is not None else default)
    except Exception:
        ms = default
    if ms > 0:
        time.sleep(min(ms, 30000) / 1000.0)


# ============================== clipboard ==============================

CF_UNICODETEXT = 13

kernel32.GlobalAlloc.restype = ctypes.c_void_p
kernel32.GlobalAlloc.argtypes = [ctypes.c_uint, ctypes.c_size_t]
kernel32.GlobalLock.restype = ctypes.c_void_p
kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
user32.GetClipboardData.restype = ctypes.c_void_p
user32.GetClipboardData.argtypes = [ctypes.c_uint]
user32.SetClipboardData.restype = ctypes.c_void_p
user32.SetClipboardData.argtypes = [ctypes.c_uint, ctypes.c_void_p]


def open_clipboard():
    for _ in range(25):
        if user32.OpenClipboard(0):
            return True
        time.sleep(0.03)
    return False


def get_clipboard_text():
    if not open_clipboard():
        return None
    try:
        h = user32.GetClipboardData(CF_UNICODETEXT)
        if not h:
            return ""
        p = kernel32.GlobalLock(h)
        try:
            return ctypes.wstring_at(p) if p else ""
        finally:
            kernel32.GlobalUnlock(h)
    finally:
        user32.CloseClipboard()


def set_clipboard_text(text):
    buf = ctypes.create_unicode_buffer(text)
    size = ctypes.sizeof(buf)
    h = kernel32.GlobalAlloc(0x0002, size)
    if not h:
        return False
    p = kernel32.GlobalLock(h)
    ctypes.memmove(p, buf, size)
    kernel32.GlobalUnlock(h)
    if not open_clipboard():
        return False
    try:
        user32.EmptyClipboard()
        user32.SetClipboardData(CF_UNICODETEXT, h)
    finally:
        user32.CloseClipboard()
    return True


# ============================== action log + coordinate anchors ==============================

_LOG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "actions.log")


def log_begin(request_id, source="act"):
    return {"id": request_id, "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
            "source": source, "steps": []}


def log_step(log, entry):
    log["steps"].append(entry)
    try:
        os.makedirs(os.path.dirname(_LOG_PATH), exist_ok=True)
        with open(_LOG_PATH, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception:
        pass


def _image_sig(img):
    """Cheap perceptual hash of the frame (64-bit dHash) used to detect scroll/layout shifts."""
    from PIL import Image
    small = img.convert("L").resize((9, 8))
    px = list(small.getdata())
    bits = 0
    for row in range(8):
        for col in range(8):
            left = px[row * 9 + col]
            right = px[row * 9 + col + 1]
            bits = (bits << 1) | (1 if left > right else 0)
    return bits


def _find_shift(img, res, region):
    """Find the vertical/horizontal scroll delta between the previous frame img
    and a fresh frame res, inside region (x, y, w, h). Returns (dx, dy) or None.
    Uses normalized cross-correlation over a coarse grid of test patches."""
    import numpy as np
    from PIL import Image
    x, y, w, h = [int(v) for v in region]
    if w < 20 or h < 20:
        return None
    a = np.asarray(img.convert("L"), dtype=np.float32)
    b = np.asarray(res.convert("L"), dtype=np.float32)
    # compare a central patch of the previous frame against the new frame
    pw, ph = max(8, w // 4), max(8, h // 4)
    px, py = x + (w - pw) // 2, y + (h - ph) // 2
    patch = a[py:py + ph, px:px + pw]
    if patch.size == 0:
        return None
    best = (1e9, 0, 0)
    for dy in range(-h // 2, h // 2 + 1, 8):
        for dx in range(-w // 4, w // 4 + 1, 8):
            ny, nx = py + dy, px + dx
            if ny < 0 or nx < 0 or ny + ph > b.shape[0] or nx + pw > b.shape[1]:
                continue
            cand = b[ny:ny + ph, nx:nx + pw]
            err = float(np.abs(cand - patch).mean())
            if err < best[0]:
                best = (err, dx, dy)
    if best[0] > 12:
        return None
    return best[1], best[2]


# ============================== windows ==============================

def enum_windows(include_hidden=False):
    found = []

    @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
    def cb(hwnd, _lparam):
        visible = bool(user32.IsWindowVisible(hwnd))
        if not include_hidden and not visible:
            return True
        length = user32.GetWindowTextLengthW(hwnd)
        if length == 0:
            return True
        try:
            state = ctypes.c_int(0)
            ctypes.windll.dwmapi.DwmGetWindowAttribute(
                ctypes.c_void_p(hwnd), ctypes.c_uint(14),
                ctypes.byref(state), ctypes.sizeof(state))
            if state.value:
                return True
        except Exception:
            pass
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(ctypes.c_void_p(hwnd), buf, length + 1)
        rect = RECT()
        user32.GetWindowRect(ctypes.c_void_p(hwnd), ctypes.byref(rect))
        pid = wt.DWORD()
        user32.GetWindowThreadProcessId(ctypes.c_void_p(hwnd), ctypes.byref(pid))
        found.append({
            "hwnd": int(hwnd),
            "title": buf.value,
            "pid": int(pid.value),
            "rect": [rect.left, rect.top, rect.right - rect.left, rect.bottom - rect.top],
            "minimized": bool(user32.IsIconic(ctypes.c_void_p(hwnd))),
            "focused": int(hwnd) == int(user32.GetForegroundWindow() or 0),
            "visible": visible,
        })
        return True

    user32.EnumWindows(cb, 0)
    return found


def window_rect(hwnd):
    rect = RECT()
    user32.GetWindowRect(ctypes.c_void_p(hwnd), ctypes.byref(rect))
    return [rect.left, rect.top, rect.right - rect.left, rect.bottom - rect.top]


def resolve_window(target):
    if target is None or str(target).strip() == "":
        return None
    text = str(target).strip()
    if text.isdigit():
        hwnd = int(text)
        return {"hwnd": hwnd, "title": "", "pid": 0, "rect": window_rect(hwnd),
                "minimized": False, "focused": False, "visible": True}
    needle = text.lower()
    wins = enum_windows(include_hidden=True)
    exact = [w for w in wins if w["title"].strip().lower() == needle]
    if exact:
        return exact[0]
    partial = [w for w in wins if needle in w["title"].lower()]
    if partial:
        partial.sort(key=lambda w: (not w["visible"], not w["focused"],
                                    -(w["rect"][2] * w["rect"][3])))
        return partial[0]
    return None


def focus_window(hwnd):
    h = ctypes.c_void_p(hwnd)
    user32.ShowWindow(h, 5)
    user32.ShowWindow(h, 9)
    if user32.IsIconic(h):
        user32.ShowWindow(h, 9)
    fg = user32.GetForegroundWindow()
    if int(fg or 0) == int(hwnd):
        return True
    cur_tid = kernel32.GetCurrentThreadId()
    fg_tid = user32.GetWindowThreadProcessId(fg, None)
    tgt_tid = user32.GetWindowThreadProcessId(h, None)
    attached = []
    try:
        for tid in {fg_tid, tgt_tid}:
            if tid and tid != cur_tid:
                if user32.AttachThreadInput(cur_tid, tid, True):
                    attached.append(tid)
        user32.BringWindowToTop(h)
        user32.SetForegroundWindow(h)
        user32.SetActiveWindow(h)
        user32.SetFocus(h)
    finally:
        for tid in attached:
            user32.AttachThreadInput(cur_tid, tid, False)
    time.sleep(0.08)
    return int(user32.GetForegroundWindow() or 0) == int(hwnd)


# ============================== OCR ==============================

_OCR_ENGINE = None


def ocr_engine():
    global _OCR_ENGINE
    if _OCR_ENGINE is None:
        from winsdk.windows.media.ocr import OcrEngine
        from winsdk.windows.globalization import Language
        eng = OcrEngine.try_create_from_language(Language("zh-Hans-CN"))
        if eng is None:
            eng = OcrEngine.try_create_from_language(Language("en-US"))
        if eng is None:
            raise RuntimeError("Windows OCR engine unavailable")
        _OCR_ENGINE = eng
    return _OCR_ENGINE


def _ocr_bitmap(img):
    import asyncio
    import numpy as np
    from winsdk.windows.graphics.imaging import SoftwareBitmap, BitmapPixelFormat
    from winsdk.windows.storage.streams import DataWriter

    arr = np.asarray(img.convert("RGBA"))
    bgra = np.ascontiguousarray(arr[:, :, [2, 1, 0, 3]]).tobytes()
    dw = DataWriter()
    dw.write_bytes(bgra)
    buf = dw.detach_buffer()
    sb = SoftwareBitmap.create_copy_from_buffer(buf, BitmapPixelFormat.BGRA8, img.width, img.height)
    loop = asyncio.new_event_loop()
    try:
        res = loop.run_until_complete(ocr_engine().recognize_async(sb))
    finally:
        loop.close()
    return res


def ocr_lines(img, origin=(0, 0), min_conf=None):
    """OCR a PIL image; return [{text,x,y,w,h}] in screen coordinates."""
    res = _ocr_bitmap(img)
    ox, oy = origin
    items = []
    for line in res.lines:
        words = list(line.words)
        if not words:
            continue
        rects = [w.bounding_rect for w in words]
        x0 = min(r.x for r in rects)
        y0 = min(r.y for r in rects)
        x1 = max(r.x + r.width for r in rects)
        y1 = max(r.y + r.height for r in rects)
        text = line.text.replace(" ", "")
        if not text:
            continue
        items.append({"text": text,
                      "x": int(round(x0 + ox)), "y": int(round(y0 + oy)),
                      "w": int(round(x1 - x0)), "h": int(round(y1 - y0))})
    return items


def ocr_find(img, query, origin=(0, 0)):
    """Find OCR boxes containing query. Exact matches first, then shortest text."""
    needle = query.lower()
    items = ocr_lines(img, origin)
    hits = [it for it in items if needle in it["text"].lower()]
    if not hits:
        return []
    hits.sort(key=lambda it: (0 if it["text"].lower() == needle else 1, len(it["text"])))
    return hits


# ============================== UIA ==============================

def uia_find(target, text, timeout=0.8):
    """Best-effort Windows UI Automation lookup. Returns screen rect or None."""
    try:
        import uiautomation as auto
    except Exception:
        return None
    deadline = time.time() + timeout
    needle = text.lower()

    def walk(ctrl, depth=0):
        if time.time() > deadline:
            return None
        try:
            name = ctrl.Name or ""
            if needle in name.lower():
                r = ctrl.BoundingRectangle
                if r.right > r.left and r.bottom > r.top:
                    return {"x": int(r.left), "y": int(r.top),
                            "w": int(r.right - r.left), "h": int(r.bottom - r.top),
                            "text": name, "source": "uia"}
            if depth < 6:
                for child in ctrl.GetChildren():
                    hit = walk(child, depth + 1)
                    if hit:
                        return hit
        except Exception:
            pass
        return None

    try:
        root = auto.GetRootControl()
        wins = root.GetChildren()
        target_low = (target or "").lower()
        cands = []
        for w in wins:
            try:
                nm = (w.Name or "").lower()
                if not target_low or target_low in nm:
                    cands.append(w)
            except Exception:
                continue
        for w in cands:
            hit = walk(w)
            if hit:
                return hit
    except Exception:
        pass
    return None


# ============================== screenshot ==============================

def draw_grid(img, step=100):
    from PIL import Image, ImageDraw
    overlay = img.convert("RGBA")
    layer = Image.new("RGBA", overlay.size, (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    w, h = overlay.size
    for x in range(0, w, step):
        d.line([(x, 0), (x, h)], fill=(255, 60, 60, 90), width=1)
        d.text((x + 2, 2), str(x), fill=(255, 255, 0, 255))
        d.text((x + 2, h - 14), str(x), fill=(255, 255, 0, 255))
    for y in range(0, h, step):
        d.line([(0, y), (w, y)], fill=(255, 60, 60, 90), width=1)
        d.text((2, y + 1), str(y), fill=(255, 255, 0, 255))
        d.text((w - 36, y + 1), str(y), fill=(255, 255, 0, 255))
    return Image.alpha_composite(overlay, layer).convert("RGB")


def grab_region(args):
    """Resolve window/region/fullscreen to (bbox, origin) and grab a PIL image."""
    from PIL import ImageGrab

    win = None
    if args.get("window"):
        win = resolve_window(args.get("window"))
        if win is None:
            raise RuntimeError(f"window not found: {args.get('window')}")
        if args.get("focus", True):
            focus_window(win["hwnd"])
            time.sleep(0.10)
            win["rect"] = window_rect(win["hwnd"])
            if not user32.IsWindowVisible(ctypes.c_void_p(win["hwnd"])):
                win = None

    region = args.get("region")
    if region is not None:
        if isinstance(region, dict):
            x, y = int(region.get("x", 0)), int(region.get("y", 0))
            w, h = int(region.get("width", 0)), int(region.get("height", 0))
        else:
            x, y, w, h = [int(v) for v in region]
        bbox = (x, y, x + w, y + h)
        origin = [x, y]
    elif win is not None:
        x, y, w, h = win["rect"]
        if w <= 0 or h <= 0:
            raise RuntimeError("window has no visible area; restore it first")
        bbox = (x, y, x + w, y + h)
        origin = [x, y]
    else:
        m = screen_metrics()
        bbox = (m["virtual_x"], m["virtual_y"],
                m["virtual_x"] + m["virtual_width"],
                m["virtual_y"] + m["virtual_height"])
        origin = [m["virtual_x"], m["virtual_y"]]

    img = ImageGrab.grab(bbox=bbox, all_screens=True)
    return img, origin, win


def capture(args):
    img, origin, win = grab_region(args)
    src_w, src_h = img.size
    text_lines = ocr_lines(img, origin) if args.get("ocr") else None

    if args.get("grid"):
        img = draw_grid(img, step=int(args.get("grid_step", 100)))

    max_dim = int(args.get("max_dim", 1600))
    scale = 1.0
    if max(src_w, src_h) > max_dim:
        scale = max_dim / float(max(src_w, src_h))
        new_w = max(1, int(round(src_w * scale)))
        new_h = max(1, int(round(src_h * scale)))
        img = img.resize((new_w, new_h), 1)
    if img.mode not in ("RGB", "L"):
        img = img.convert("RGB")

    os.makedirs(SHOT_DIR, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S") + f"-{int(time.time() * 1000) % 1000:03d}"
    path = args.get("save_path") or os.path.join(SHOT_DIR, f"shot-{stamp}.jpg")
    if path.lower().endswith(".png"):
        img.save(path, "PNG")
    else:
        img.save(path, "JPEG", quality=int(args.get("quality", 82)))

    disp_w, disp_h = img.size
    factor = src_w / float(disp_w)
    note = (f"Screenshot {disp_w}x{disp_h} px; region origin screen ({origin[0]},{origin[1]}), "
            f"area {src_w}x{src_h} px. screen = origin + image xy * {factor:.4f}.")
    if args.get("grid"):
        note += f" Red grid = {int(args.get('grid_step', 100))} px in image px."
    res = {
        "ok": True,
        "path": path,
        "image_width": disp_w,
        "image_height": disp_h,
        "area_width": src_w,
        "area_height": src_h,
        "origin": origin,
        "scale": round(factor, 4),
        "window": win["title"] if win else None,
        "note": note,
    }
    if text_lines is not None:
        res["ocr_lines"] = [f'{it["text"]} @({it["x"]},{it["y"]})' for it in text_lines]
    return res


# ============================== actions ==============================

KEY_ALIASES = {
    "ctrl": "ctrl", "control": "ctrl", "alt": "alt", "option": "alt",
    "shift": "shift", "win": "winleft", "windows": "winleft", "cmd": "winleft",
    "super": "winleft", "meta": "winleft", "command": "winleft",
    "enter": "enter", "return": "enter", "esc": "escape", "escape": "escape",
    "tab": "tab", "space": "space", "backspace": "backspace", "bksp": "backspace",
    "delete": "delete", "del": "delete", "insert": "insert", "ins": "insert",
    "home": "home", "end": "end", "pageup": "pageup", "pgup": "pageup",
    "pagedown": "pagedown", "pgdn": "pagedown",
    "up": "up", "down": "down", "left": "left", "right": "right",
    "capslock": "capslock", "numlock": "numlock", "scrolllock": "scrolllock",
    "printscreen": "printscreen", "prtsc": "printscreen", "pause": "pause",
    "menu": "apps", "apps": "apps",
}


def norm_key(name):
    k = str(name).strip()
    if not k:
        return None
    low = k.lower()
    if low in KEY_ALIASES:
        return KEY_ALIASES[low]
    if len(low) == 1:
        return low
    if low.startswith("f") and low[1:].isdigit():
        return low
    return low


def parse_combo(combo):
    if isinstance(combo, (list, tuple)):
        parts = [str(p) for p in combo]
    else:
        text = str(combo).replace("++", "+<plus>")
        parts = text.split("+")
    keys = []
    for p in parts:
        if p == "<plus>":
            keys.append("+")
            continue
        k = norm_key(p)
        if k:
            keys.append(k)
    return keys


def apply_modifiers(pg, modifiers):
    held = []
    for m in modifiers or []:
        k = norm_key(m)
        if k:
            pg.keyDown(k)
            held.append(k)
            time.sleep(0.02)
    return held


def release_modifiers(pg, held):
    for k in reversed(held):
        pg.keyUp(k)
        time.sleep(0.01)


def do_move(a):
    pg = load_pyautogui()
    x, y = a.get("x"), a.get("y")
    if x is None or y is None:
        raise RuntimeError("x and y are required")
    duration = float(a.get("duration_ms", 0)) / 1000.0
    if duration > 0:
        pg.moveTo(int(x), int(y), duration=duration)
    else:
        pg.moveTo(int(x), int(y))
    sleep_ms(a.get("delay_ms"), 0)
    return {"cursor": list(cursor_pos())}


def _click_at(x, y, button="left", clicks=1, interval_ms=90, modifiers=None):
    pg = load_pyautogui()
    pg.moveTo(int(x), int(y))
    time.sleep(0.02)
    held = apply_modifiers(pg, modifiers)
    try:
        for i in range(max(1, clicks)):
            pg.mouseDown(button=button)
            time.sleep(0.015)
            pg.mouseUp(button=button)
            if i < clicks - 1:
                time.sleep(interval_ms / 1000.0)
    finally:
        release_modifiers(pg, held)
    return cursor_pos()


def do_click(a):
    x, y = a.get("x"), a.get("y")
    if (x is None) != (y is None):
        raise RuntimeError("give both x and y, or neither")
    if x is None:
        x, y = cursor_pos()
    cx, cy = _click_at(x, y, a.get("button", "left"), int(a.get("clicks", 1)),
                       float(a.get("interval_ms", 90)), a.get("modifiers"))
    sleep_ms(a.get("delay_ms"), 30)
    return {"clicked": {"x": int(x), "y": int(y), "button": a.get("button", "left"),
                        "clicks": int(a.get("clicks", 1))},
            "cursor": [cx, cy]}


def do_drag(a):
    pg = load_pyautogui()
    for k in ("from_x", "from_y", "to_x", "to_y"):
        if a.get(k) is None:
            raise RuntimeError(f"{k} is required")
    button = a.get("button", "left")
    duration = float(a.get("duration_ms", 400)) / 1000.0
    held = apply_modifiers(pg, a.get("modifiers"))
    try:
        pg.moveTo(int(a["from_x"]), int(a["from_y"]))
        time.sleep(0.04)
        pg.mouseDown(button=button)
        time.sleep(0.04)
        pg.moveTo(int(a["to_x"]), int(a["to_y"]), duration=duration, tween=pg.easeInOutQuad)
        time.sleep(0.05)
        pg.mouseUp(button=button)
    finally:
        release_modifiers(pg, held)
    sleep_ms(a.get("delay_ms"), 50)
    return {"dragged": {"from": [int(a["from_x"]), int(a["from_y"])],
                        "to": [int(a["to_x"]), int(a["to_y"])], "button": button}}


def do_scroll(a):
    pg = load_pyautogui()
    x, y = a.get("x"), a.get("y")
    if x is not None and y is not None:
        pg.moveTo(int(x), int(y))
        time.sleep(0.02)
    amount = int(a.get("amount", a.get("clicks", 3)))
    direction = a.get("direction", "down")
    if direction not in ("up", "down", "left", "right"):
        raise RuntimeError("direction must be up, down, left or right")
    if direction == "up":
        pg.scroll(amount)
    elif direction == "down":
        pg.scroll(-amount)
    elif direction == "left":
        pg.hscroll(-amount)
    else:
        pg.hscroll(amount)
    sleep_ms(a.get("delay_ms"), 40)
    return {"scrolled": {"direction": direction, "amount": amount,
                         "at": [x, y] if x is not None else None}}


def do_type(a):
    pg = load_pyautogui()
    text = a.get("text")
    if text is None:
        raise RuntimeError("text is required")
    text = str(text)
    method = a.get("method", "auto")
    if method == "auto":
        method = "paste" if any(ord(ch) > 127 for ch in text) else "type"
    if method == "type":
        pg.write(text, interval=float(a.get("interval_ms", 6)) / 1000.0)
    else:
        prev = get_clipboard_text()
        if not set_clipboard_text(text):
            raise RuntimeError("could not set clipboard")
        time.sleep(0.04)
        pg.hotkey("ctrl", "v")
        time.sleep(float(a.get("delay_ms", 90)) / 1000.0)
        if a.get("restore_clipboard", True) and prev is not None:
            time.sleep(0.15)
            set_clipboard_text(prev)
    if a.get("press_enter"):
        time.sleep(0.03)
        pg.press("enter")
    sleep_ms(a.get("delay_ms"), 40)
    return {"typed": {"length": len(text), "method": method,
                      "press_enter": bool(a.get("press_enter")),
                      "preview": text[:60]}}


def do_key(a):
    pg = load_pyautogui()
    seq = a.get("keys")
    if seq is None:
        raise RuntimeError("keys is required")
    combos = [seq] if isinstance(seq, str) else list(seq)
    pressed = []
    for combo in combos:
        keys = parse_combo(combo)
        if not keys:
            continue
        if len(keys) == 1:
            pg.press(keys[0])
        else:
            for k in keys[:-1]:
                pg.keyDown(k)
                time.sleep(0.015)
            pg.press(keys[-1])
            for k in reversed(keys[:-1]):
                pg.keyUp(k)
                time.sleep(0.012)
        pressed.append("+".join(keys))
        time.sleep(float(a.get("interval_ms", 60)) / 1000.0)
    sleep_ms(a.get("delay_ms"), 40)
    return {"pressed": pressed}


def do_window(a):
    action = a.get("action", "list")
    if action == "list":
        wins = enum_windows()
        wins.sort(key=lambda w: (not w["focused"], -w["rect"][2] * w["rect"][3]))
        return {"count": len(wins),
                "windows": [{"hwnd": w["hwnd"], "title": w["title"], "pid": w["pid"],
                             "rect": w["rect"], "minimized": w["minimized"],
                             "focused": w["focused"]} for w in wins[:int(a.get("limit", 40))]]}

    win = resolve_window(a.get("target"))
    if win is None:
        raise RuntimeError(f"window not found: {a.get('target')}")
    hwnd = ctypes.c_void_p(win["hwnd"])

    if action == "focus":
        ok = focus_window(win["hwnd"])
        sleep_ms(a.get("delay_ms"), 80)
        return {"focused": ok, "window": win["title"] or f"hwnd {win['hwnd']}"}
    if action == "maximize":
        user32.ShowWindow(hwnd, 3)
        time.sleep(0.10)
        return {"window": win["title"], "state": "maximized", "rect": window_rect(win["hwnd"])}
    if action == "minimize":
        user32.ShowWindow(hwnd, 6)
        return {"window": win["title"], "state": "minimized"}
    if action == "restore":
        user32.ShowWindow(hwnd, 9)
        time.sleep(0.08)
        return {"window": win["title"], "state": "restored", "rect": window_rect(win["hwnd"])}
    if action == "close":
        if not a.get("confirm"):
            raise RuntimeError("closing a window needs confirm: true")
        user32.PostMessageW(hwnd, 0x0010, 0, 0)
        time.sleep(0.08)
        return {"window": win["title"], "state": "close requested"}
    if action == "move":
        rect = win["rect"]
        x = a.get("x", rect[0])
        y = a.get("y", rect[1])
        w = a.get("width", rect[2])
        h = a.get("height", rect[3])
        user32.MoveWindow(hwnd, int(x), int(y), int(w), int(h), True)
        time.sleep(0.08)
        return {"window": win["title"], "rect": window_rect(win["hwnd"])}
    raise RuntimeError(f"unknown window action: {action}")


def do_clipboard(a):
    action = a.get("action", "get")
    if action == "get":
        return {"text": get_clipboard_text() or ""}
    if action == "set":
        if a.get("text") is None:
            raise RuntimeError("text is required for set")
        ok = set_clipboard_text(str(a["text"]))
        return {"ok": ok, "length": len(str(a["text"]))}
    raise RuntimeError("action must be get or set")


def do_wait(a):
    ms = min(int(a.get("ms", 400)), 30000)
    time.sleep(ms / 1000.0)
    return {"waited_ms": ms}


class NeedsConfirmation(Exception):
    def __init__(self, label, index):
        self.label = label
        self.index = index


def do_click_text(a, index=0):
    """Locate text by UIA then OCR on the target window/region, click its center.

    Extra options:
      index    - which matching occurrence to click (0-based, default 0)
      within   - [x, y, w, h] search box in screen px (or {"x","y","width","height"})
      near     - [x, y] prefer the occurrence closest to this point
      row_of   - click the match whose row also contains another text? (unsupported; use within)
    """
    text = a.get("text")
    if not text:
        raise RuntimeError("text is required")
    settings = load_settings()
    source = a.get("source", "auto")
    target_win = a.get("window")
    img, origin, win = grab_region({"window": target_win, "region": a.get("region"),
                                   "focus": a.get("focus", True)})

    within = a.get("within")
    if within:
        x, y, w, h = [int(v) for v in within]
        # crop the OCR image so only matches inside the box are considered
        crop = img.crop((x - origin[0], y - origin[1], x - origin[0] + w, y - origin[1] + h))
        hits = ocr_find(crop, text, (x, y))
    else:
        hits = []

    box = None
    if source in ("auto", "uia") and not within:
        box = uia_find(target_win, text)
    if box is None and source in ("auto", "ocr"):
        if not within:
            hits = ocr_find(img, text, origin)
        near = a.get("near")
        if near:
            nxp, nyp = int(near[0]), int(near[1])
            hits.sort(key=lambda h: (h["x"] + h["w"] // 2 - nxp) ** 2 + (h["y"] + h["h"] // 2 - nyp) ** 2)
        want = int(a.get("index", 0))
        if 0 <= want < len(hits):
            h = hits[want]
            box = {"x": h["x"], "y": h["y"], "w": h["w"], "h": h["h"],
                   "text": h["text"], "source": "ocr"}

    if box is None:
        detail = f" ({len(hits)} matches)" if hits else ""
        raise RuntimeError(f'text not found: {text}{detail}')

    label = box["text"]
    if not a.get("confirmed"):
        for word in settings.get("confirmText", []):
            if word and word in label:
                raise NeedsConfirmation(label, index)

    cx = box["x"] + box["w"] // 2
    cy = box["y"] + box["h"] // 2
    cx += int(a.get("offset_x", 0))
    cy += int(a.get("offset_y", 0))
    app = _app_pos()
    rec = {"args": _app_rel_args(a, app), "box": [box["x"], box["y"], box["w"], box["h"]],
           "at": [cx, cy], "app": app, "window": target_win}
    _click_at(cx, cy, a.get("button", "left"), int(a.get("clicks", 1)),
              float(a.get("interval_ms", 90)), a.get("modifiers"))
    sleep_ms(a.get("delay_ms"), int(a.get("settle_ms", 120)))
    return {"clicked_text": label, "source": box["source"],
            "box": [box["x"], box["y"], box["w"], box["h"]], "at": [cx, cy],
            "matches": len(hits), "anchor": rec}


def _app_pos():
    """Position of the focused application window (for shift compensation)."""
    try:
        fg = user32.GetForegroundWindow()
        if fg:
            return list(window_rect(fg))
    except Exception:
        pass
    return None


def _app_rel_args(a, app):
    """Store click coordinates relative to the foreground window, for shift compensation."""
    out_args = {}
    if not app:
        return out_args
    for k in ("x", "y", "from_x", "from_y", "to_x", "to_y"):
        if a.get(k) is not None:
            out_args[k] = float(a[k]) - (app[0] if k.endswith("x") else app[1])
    return out_args


def _shifted_args(a, anchor):
    """Shift step coordinates by how far the focused window moved since the anchor."""
    app = _app_pos()
    if not app or not anchor or not anchor.get("app"):
        return None, None
    ox, oy = anchor["app"][0], anchor["app"][1]
    dx, dy = app[0] - ox, app[1] - oy
    if dx == 0 and dy == 0:
        return None, None
    out_args = dict(a)
    for k in ("x", "y", "from_x", "from_y", "to_x", "to_y"):
        if a.get(k) is not None:
            out_args[k] = float(a[k]) + (dx if k.endswith("x") else dy)
    return out_args, [dx, dy]


def _subst(value, item):
    """Replace {item} / {{item}} placeholders in strings recursively."""
    if isinstance(value, str):
        return value.replace("{{item}}", str(item)).replace("{item}", str(item))
    if isinstance(value, list):
        return [_subst(v, item) for v in value]
    if isinstance(value, dict):
        return {k: _subst(v, item) for k, v in value.items()}
    return value


# ============================== commands ==============================

def cmd_info(_a):
    m = screen_metrics()
    wins = enum_windows()
    fg = [w for w in wins if w["focused"]]
    return {"ok": True, "screen": m, "dpi_scale": dpi_scale(),
            "cursor": list(cursor_pos()), "foreground": fg[0] if fg else None,
            "windows": len(wins)}


def cmd_ocr(a):
    img, origin, _ = grab_region({"window": a.get("window"), "region": a.get("region"),
                                  "focus": False})
    lines = ocr_lines(img, origin)
    query = a.get("query")
    if query:
        q = query.lower()
        lines = [it for it in lines if q in it["text"].lower()]
    return {"ok": True, "count": len(lines),
            "lines": [{"text": it["text"], "x": it["x"], "y": it["y"],
                       "w": it["w"], "h": it["h"]} for it in lines]}


def cmd_uia(a):
    hit = uia_find(a.get("window"), a.get("text", ""), timeout=float(a.get("timeout", 1.5)))
    return {"ok": True, "found": hit}


def do_wait_for(a):
    """Wait until OCR text appears (or disappears when vanish=true)."""
    text = a.get("text")
    if not text:
        raise RuntimeError("text is required")
    timeout = float(a.get("timeout_ms", 3000)) / 1000.0
    interval = float(a.get("interval_ms", 150)) / 1000.0
    vanish = bool(a.get("vanish"))
    started = time.time()
    last = None
    while time.time() - started < timeout:
        img, origin, _ = grab_region({"window": a.get("window"), "focus": False,
                                      "region": a.get("region")})
        within = a.get("within")
        if within:
            x, y, w, h = [int(v) for v in within]
            crop = img.crop((x - origin[0], y - origin[1], x - origin[0] + w, y - origin[1] + h))
            hits = ocr_find(crop, text, (x, y))
        else:
            hits = ocr_find(img, text, origin)
        present = bool(hits)
        last = present
        if (not vanish and present) or (vanish and not present):
            return {"wait_for": text, "found": present,
                    "elapsed_ms": int((time.time() - started) * 1000)}
        time.sleep(interval)
    return {"wait_for": text, "found": bool(last), "timed_out": True,
            "elapsed_ms": int((time.time() - started) * 1000)}


def do_wait_idle(a):
    """Wait until the screen stops changing (page load / animation settle)."""
    import numpy as np
    stable_ms = int(a.get("stable_ms", 300))
    timeout = float(a.get("timeout_ms", 4000)) / 1000.0
    interval = float(a.get("interval_ms", 120)) / 1000.0
    threshold = float(a.get("threshold", 2.0))
    started = time.time()
    prev = None
    stable_since = None

    def sample():
        img, _, _ = grab_region({"window": a.get("window"), "focus": False,
                                 "region": a.get("region")})
        small = img.convert("L").resize((160, 90))
        return np.asarray(small, dtype=np.int16)

    while time.time() - started < timeout:
        cur = sample()
        if prev is None:
            prev = cur
            stable_since = time.time()
        else:
            diff = float(np.abs(cur - prev).mean())
            prev = cur
            if diff <= threshold:
                if stable_since is None:
                    stable_since = time.time()
                elif (time.time() - stable_since) * 1000 >= stable_ms:
                    return {"waited_idle_ms": int((time.time() - started) * 1000)}
            else:
                stable_since = time.time()
        time.sleep(interval)
    return {"waited_idle_ms": int((time.time() - started) * 1000), "timed_out": True}


ACTIONS = {
    "click": do_click,
    "click_text": do_click_text,
    "move": do_move,
    "drag": do_drag,
    "scroll": do_scroll,
    "type": do_type,
    "key": do_key,
    "window": do_window,
    "clipboard": do_clipboard,
    "wait": do_wait,
    "wait_for": do_wait_for,
    "wait_idle": do_wait_idle,
}


def _ocr_or_none(img, origin, within):
    if within:
        x, y, w, h = [int(v) for v in within]
        crop = img.crop((x - origin[0], y - origin[1], x - origin[0] + w, y - origin[1] + h))
        return ocr_lines(crop, (x, y))
    return ocr_lines(img, origin)


def _eval_condition(cond, img, origin):
    """Evaluate a simple screen condition: {if_text}, {if_not_text}."""
    if not isinstance(cond, dict):
        return False
    within = cond.get("within")
    lines = _ocr_or_none(img, origin, within)
    texts = "\n".join(it["text"] for it in lines).lower()
    if "if_text" in cond:
        return str(cond["if_text"]).lower() in texts
    if "if_not_text" in cond:
        return str(cond["if_not_text"]).lower() not in texts
    return False


def cmd_act(a):
    steps = a.get("steps") or []
    if not isinstance(steps, list):
        return {"ok": False, "error": "steps must be a list"}

    continue_on_error = bool(a.get("continue_on_error"))
    retries_cfg = a.get("retries") or {}
    shift_anchor = [None]
    request_id = str(a.get("request_id") or f"act-{int(time.time() * 1000)}")
    alog = log_begin(request_id, a.get("source", "act"))
    log_step(alog, {"kind": "begin", "steps": len(steps), "continue_on_error": continue_on_error,
                    "window": a.get("window"), "request": request_id})

    if a.get("overlay", True):
        try:
            overlay_show(int(a.get("overlay_ms") or 0) or None, a.get("overlay_cfg"))
        except Exception:
            pass

    def call_step(kind, payload, label):
        fn = ACTIONS.get(kind)
        if fn is None:
            raise RuntimeError(f"unknown type {kind!r}")
        attempts = max(1, int(retries_cfg.get(kind, retries_cfg.get("*", 1))))
        last_exc = None
        for attempt in range(attempts):
            try:
                args = payload
                if shift_anchor[0] is not None and kind in ("click", "move", "drag", "scroll"):
                    shifted, delta = _shifted_args(payload, shift_anchor[0])
                    if shifted is not None:
                        args = shifted
                        log_step(alog, {"kind": "shift", "step": label, "type": kind, "delta": delta})
                if kind == "click_text":
                    return fn(args, label)
                return fn(args) or {}
            except NeedsConfirmation:
                raise
            except Exception as exc:
                last_exc = exc
                if attempt < attempts - 1:
                    time.sleep(0.15)
        raise last_exc

    def run_steps(steps_list, prefix):
        sub_results = []
        sub_errors = []
        sub_ok = True
        i = 0
        while i < len(steps_list):
            step = steps_list[i]
            label = f"{prefix}{i}"
            if not isinstance(step, dict):
                sub_ok = False
                sub_errors.append(f"step {label}: not an object")
                sub_results.append({"step": label, "ok": False, "error": "not an object"})
                if not continue_on_error:
                    return {"ok": False, "steps": sub_results, "errors": sub_errors}
                i += 1
                continue

            kind = step.get("type")
            payload = {k: v for k, v in step.items() if k != "type"}

            if kind in ("if", "loop", "repeat"):
                try:
                    if kind == "if":
                        img, origin, _ = grab_region({"window": a.get("window"), "focus": False,
                                                      "region": a.get("region")})
                        taken_then = _eval_condition(step.get("condition") or {}, img, origin)
                        branch = (step.get("then") if taken_then else step.get("else")) or []
                        sub = run_steps(branch, f"{label}.")
                        sub_results.append({"step": label, "type": "if", "ok": sub["ok"],
                                            "taken": "then" if taken_then else "else",
                                            "steps": sub["steps"]})
                    elif kind == "loop":
                        items = step.get("items") or []
                        body = step.get("steps") or []
                        its = []
                        loop_ok = True
                        for n, item in enumerate(items):
                            expanded = [_subst(st, item) for st in body]
                            sub = run_steps(expanded, f"{label}[{n}].")
                            its.append({"item": item, "ok": sub["ok"], "steps": sub["steps"]})
                            if not sub["ok"]:
                                loop_ok = False
                                if sub.get("needs_confirmation"):
                                    return {"ok": False, "steps": sub_results + [{"step": label, "type": "loop", "ok": False, "iterations": its}],
                                            "errors": sub_errors, "needs_confirmation": sub["needs_confirmation"]}
                                sub_errors.extend(sub.get("errors", []))
                                if not continue_on_error:
                                    break
                        sub_results.append({"step": label, "type": "loop", "ok": loop_ok, "iterations": its})
                        sub_ok = sub_ok and loop_ok
                        i += 1
                        continue
                    else:  # repeat
                        count = int(step.get("count", 1))
                        body = step.get("steps") or []
                        until = step.get("until")
                        its = []
                        rep_ok = True
                        for n in range(max(0, count)):
                            expanded = [_subst(st, n + 1) for st in body]
                            sub = run_steps(expanded, f"{label}[{n}].")
                            its.append({"iteration": n + 1, "ok": sub["ok"], "steps": sub["steps"]})
                            if not sub["ok"]:
                                rep_ok = False
                                if sub.get("needs_confirmation"):
                                    return {"ok": False, "steps": sub_results + [{"step": label, "type": "repeat", "ok": False, "iterations": its}],
                                            "errors": sub_errors, "needs_confirmation": sub["needs_confirmation"]}
                                sub_errors.extend(sub.get("errors", []))
                                if not continue_on_error:
                                    break
                            if until:
                                img, origin, _ = grab_region({"window": a.get("window"), "focus": False,
                                                              "region": a.get("region")})
                                if _eval_condition(until, img, origin):
                                    break
                        sub_results.append({"step": label, "type": "repeat", "ok": rep_ok, "iterations": its})
                        sub_ok = sub_ok and rep_ok
                        i += 1
                        continue

                    if not sub_results[-1].get("ok"):
                        sub_ok = False
                        if sub.get("needs_confirmation"):
                            return {"ok": False, "steps": sub_results, "errors": sub_errors,
                                    "needs_confirmation": sub["needs_confirmation"]}
                        sub_errors.extend(sub.get("errors", []))
                        if not continue_on_error:
                            return {"ok": False, "steps": sub_results, "errors": sub_errors}
                    i += 1
                    continue
                except Exception as exc:
                    sub_ok = False
                    sub_errors.append(f"step {label} ({kind}): {exc}")
                    sub_results.append({"step": label, "type": kind, "ok": False, "error": str(exc)})
                    if not continue_on_error:
                        return {"ok": False, "steps": sub_results, "errors": sub_errors}
                    i += 1
                    continue

            if kind == "scroll_to":
                try:
                    text = payload.get("text")
                    if not text:
                        raise RuntimeError("scroll_to needs text")
                    direction = payload.get("direction", "down")
                    amount = int(payload.get("amount", 3))
                    max_scrolls = int(payload.get("max_scrolls", 12))
                    vanish = bool(payload.get("vanish"))
                    sx, sy = payload.get("x"), payload.get("y")
                    found = False
                    n = 0
                    for n in range(max_scrolls):
                        img, origin, _ = grab_region({"window": a.get("window"), "focus": False,
                                                      "region": a.get("region")})
                        hits = ocr_find(img, text, origin)
                        if (vanish and not hits) or (not vanish and hits):
                            found = True
                            break
                        do_scroll({"direction": direction, "amount": amount, "x": sx, "y": sy,
                                   "delay_ms": payload.get("delay_ms", 250)})
                        time.sleep(float(payload.get("settle_ms", 150)) / 1000.0)
                    res = {"scrolled_to": text, "found": found, "scrolls": n + 1}
                    if not found and not payload.get("optional"):
                        raise RuntimeError(f"scroll_to: {text} not found after {max_scrolls} scrolls")
                    sub_results.append({"step": label, "type": kind, "ok": True, **res})
                    i += 1
                    continue
                except Exception as exc:
                    sub_ok = False
                    sub_errors.append(f"step {label} (scroll_to): {exc}")
                    sub_results.append({"step": label, "type": kind, "ok": False, "error": str(exc)})
                    if not continue_on_error:
                        return {"ok": False, "steps": sub_results, "errors": sub_errors}
                    i += 1
                    continue

            try:
                res = call_step(kind, payload, label)
                sub_results.append({"step": label, "type": kind, "ok": True, **res})
                if isinstance(res, dict) and res.get("anchor"):
                    shift_anchor[0] = res["anchor"]
                log_step(alog, {"kind": "step", "step": label, "type": kind, "ok": True,
                                "result": {k: v for k, v in (res or {}).items() if k != "anchor"}})
            except NeedsConfirmation as nc:
                sub_results.append({"step": label, "type": kind, "ok": False,
                                    "needs_confirmation": nc.label})
                log_step(alog, {"kind": "need_confirm", "step": label, "type": kind, "label": nc.label})
                return {"ok": False, "steps": sub_results, "errors": sub_errors,
                        "needs_confirmation": {"index": nc.index, "label": nc.label}}
            except Exception as exc:
                sub_ok = False
                err = f"step {label} ({kind}): {exc}"
                sub_errors.append(err)
                sub_results.append({"step": label, "type": kind, "ok": False, "error": str(exc)})
                log_step(alog, {"kind": "step", "step": label, "type": kind, "ok": False, "error": str(exc)})
                if not continue_on_error:
                    return {"ok": False, "steps": sub_results, "errors": sub_errors}
            i += 1
        return {"ok": sub_ok, "steps": sub_results, "errors": sub_errors}

    outcome = run_steps(steps, "")
    results = outcome.get("steps", [])
    errors = outcome.get("errors", [])
    needs = outcome.get("needs_confirmation")
    ok = bool(outcome.get("ok"))

    payload = {"ok": ok, "steps": results}
    if errors:
        payload["error"] = errors[0]
        payload["errors"] = errors
    if needs:
        payload["needs_confirmation"] = needs
        payload["remaining"] = max(0, len(steps) - int(str(needs.get("index", "0")).split(".")[-1]))

    if a.get("screenshot", True) and (ok or continue_on_error):
        shot_args = {k: a[k] for k in ("max_dim", "quality", "window", "region",
                                       "save_path", "grid", "grid_step", "ocr") if k in a}
        shot_args.setdefault("focus", False)
        if a.get("settle_ms") is not None:
            time.sleep(float(a["settle_ms"]) / 1000.0)
        try:
            shot = capture(shot_args)
            shot.pop("ok", None)
            payload["screenshot"] = shot
        except Exception as exc:
            payload["screenshot_error"] = str(exc)

    log_step(alog, {"kind": "end", "request": request_id, "ok": ok,
                    "failed": sum(1 for r in results if r.get("ok") is False)})
    return payload


def cmd_screenshot(a):
    return capture(a)


def cmd_window(a):
    if a.get("action", "list") == "list":
        return do_window(a)
    return do_window(a)


def cmd_log(a):
    limit = int(a.get("limit", 50))
    lines = []
    try:
        with open(_LOG_PATH, encoding="utf-8") as fh:
            lines = fh.read().splitlines()[-limit:]
    except Exception:
        lines = []
    entries = []
    for line in lines:
        try:
            entries.append(json.loads(line))
        except Exception:
            pass
    return {"ok": True, "path": _LOG_PATH, "count": len(entries), "entries": entries}


def cmd_ping(_a):
    return {"ok": True, "pong": True, "pid": os.getpid()}


def cmd_shutdown(_a):
    try:
        overlay_stop()
    except Exception:
        pass
    out({"ok": True, "bye": True})
    sys.exit(0)


COMMANDS = {
    "info": cmd_info,
    "screenshot": cmd_screenshot,
    "act": cmd_act,
    "ocr": cmd_ocr,
    "uia": cmd_uia,
    "window": cmd_window,
    "clipboard": do_clipboard,
    "wait": do_wait,
    "log": cmd_log,
    "ping": cmd_ping,
    "shutdown": cmd_shutdown,
}


def handle(command, args):
    handler = COMMANDS.get(command)
    if handler is None:
        return {"ok": False, "error": f"unknown command: {command}"}
    try:
        res = handler(args or {})
        if not isinstance(res, dict):
            res = {"ok": True, "result": res}
        res.setdefault("ok", True)
        return res
    except SystemExit:
        raise
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


def serve():
    try:
        _serve_loop()
    finally:
        try:
            overlay_stop()
        except Exception:
            pass


def _serve_loop():
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except Exception as exc:
            out({"ok": False, "error": f"bad request: {exc}"})
            continue
        if req.get("command") in ("shutdown", "exit"):
            try:
                overlay_stop()
            except Exception:
                pass
            out({"ok": True, "bye": True})
            return
        out(handle(req.get("command"), req.get("args")))
        if req.get("command") == "act" and isinstance(req.get("args"), dict):
            pass


import atexit
atexit.register(lambda: (overlay_stop() if _OVERLAY is not None else None))


def main():
    if len(sys.argv) >= 2 and sys.argv[1] == "--serve":
        serve()
        return
    if len(sys.argv) < 2:
        out({"ok": False, "error": "usage: gui.py <command> [json] | gui.py --serve"})
        sys.exit(1)
    command = sys.argv[1]
    raw = sys.argv[2] if len(sys.argv) > 2 else "{}"
    try:
        args = json.loads(raw) if raw else {}
    except Exception as exc:
        out({"ok": False, "error": f"invalid json args: {exc}"})
        sys.exit(1)
    res = handle(command, args)
    out(res)
    if res.get("ok") is False:
        sys.exit(1)


if __name__ == "__main__":
    main()
