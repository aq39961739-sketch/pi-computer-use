"""
Computer-use backend for Windows (ChatGPT-style).

Modes:
  python gui.py <command> '<json args>'   one-shot: run command, print one JSON line
  python gui.py --serve                   long-lived daemon: JSON lines on stdin -> JSON lines on stdout

CLI: info, screenshot, ocr, window, log, ping. Interactive-only: act, browser, observe, zoom.
Control requests are handled on a separate reader thread.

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
import io
import json
import os
import re
import sys
import threading
import time
from control import controller as ctl, Halt
from session import Session, encode
from vision import Vision

session = Session(sys.modules[__name__])
vision = Vision(sys.modules[__name__])
check, confirm, progress, sleep = session.check, session.confirm, session.progress, ctl.sleep

HOME = os.path.expanduser("~")
SHOT_DIR = os.path.join(HOME, ".pi", "agent", "computer-use", "shots")
SETTINGS_PATH = os.getenv('PI_COMPUTER_USE_SETTINGS') or os.path.join(HOME, '.pi','agent','computer-use','settings.json')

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


def overlay_show(duration_ms=None, cfg_override=None, wait_visible=False):
    """Show the agent-active frame for duration_ms (auto-hides)."""
    if not _overlay_enabled():
        return False
    cfg = dict(load_settings().get("overlay") or {})
    if cfg_override:
        cfg.update(cfg_override)
    # agent_end hides the overlay; this is a fallback for hosts missing that event.
    ms = int(duration_ms if duration_ms is not None else cfg.get('turnTimeoutMs', 150000))
    try:
        with _OVERLAY_LOCK:
            if ctl.cancel.is_set() or ctl.closed:
                return False
            proc = _ensure_overlay_proc(cfg)
            token = str(time.monotonic_ns()) if wait_visible else None
            proc.stdin.write(json.dumps({'cmd':'show','ms':ms,'cfg':cfg,'ready':token})+'\n')
            proc.stdin.flush()
        if token:
            deadline = time.monotonic()+2
            while time.monotonic()<deadline and proc.poll() is None:
                ctl.check()
                if getattr(proc,'visible_token',None)==token:
                    return True
                ctl.sleep(.02)
            return False
        return True
    except Exception:
        return False


def overlay_hide():
    global _OVERLAY
    try:
        with _OVERLAY_LOCK:
            proc = _OVERLAY
            if proc and proc.poll() is None:
                abort = ctl.cancel.is_set() or ctl.closed
                if abort:
                    _OVERLAY = None
                proc.stdin.write(json.dumps({'cmd':'abort' if abort else 'hide'})+'\n')
                proc.stdin.flush()
                if abort:
                    proc.stdin.close()
                    threading.Thread(target=proc.wait,daemon=True).start()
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
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        text=True, encoding="utf-8",
    )
    proc = _OVERLAY
    def read_ready():
        with proc.stdout:
            for line in proc.stdout:
                proc.visible_token = line.strip()
    threading.Thread(target=read_ready,daemon=True).start()
    return proc


# ============================== helpers ==============================

class RECT(ctypes.Structure):
    _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long),
                ("right", ctypes.c_long), ("bottom", ctypes.c_long)]


_PG = None


def load_pyautogui():
    global _PG
    if _PG is None:
        import pyautogui
        pyautogui.FAILSAFE = True
        pyautogui.PAUSE = 0.005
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
        sleep(min(ms, 30000) / 1000.0)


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
    try:
        p = kernel32.GlobalLock(h)
        if not p:
            return False
        ctypes.memmove(p,buf,size)
        kernel32.GlobalUnlock(h)
        if not open_clipboard():
            return False
        try:
            if not user32.EmptyClipboard() or not user32.SetClipboardData(CF_UNICODETEXT,h):
                return False
            h = None  # Windows owns this block now
            return True
        finally:
            user32.CloseClipboard()
    finally:
        if h:
            kernel32.GlobalFree(ctypes.c_void_p(h))


# ============================== action log + coordinate anchors ==============================

_LOG_PATH = os.path.join(os.path.dirname(SHOT_DIR), 'actions-v2.log')


def log_begin(request_id, source="act"):
    return {"id": request_id, "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
            "source": source, "steps": []}


def log_step(log, entry):
    log["steps"].append(entry)
    try:
        os.makedirs(os.path.dirname(_LOG_PATH), exist_ok=True)
        with open(_LOG_PATH, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({'id':log['id'],'ts':time.strftime('%Y-%m-%d %H:%M:%S'),**entry},ensure_ascii=False)+'\n')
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
        return next((w for w in enum_windows() if w['hwnd'] == hwnd), None)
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


def _ocr_worker(img, origin, timeout=6.0):
    from ocr_service import service
    return service.read(img, origin, timeout, check)


def title_lines(img, origin, timeout=3.0):
    return _ocr_worker(img, origin, timeout)


def ocr_lines(img, origin=(0, 0), min_conf=None):
    """OCR a PIL image via the isolated worker; return [{text,x,y,w,h}]."""
    return _ocr_worker(img, origin, timeout=6.0)


def ocr_find(img, query, origin=(0, 0)):
    """Find OCR boxes containing query. Exact matches first, then shortest text."""
    needle = query.lower().replace(' ','')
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
            if depth and needle in name.lower() and ctrl.IsEnabled and not ctrl.IsOffscreen and not ctrl.IsPassword:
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
        win = resolve_window(target) if target else None
        hwnd = win['hwnd'] if win else user32.GetForegroundWindow()
        if hwnd:
            return walk(auto.ControlFromHandle(hwnd))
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

    ctl.check()
    if not 0 < bbox[2]-bbox[0] <= 32768 or not 0 < bbox[3]-bbox[1] <= 32768 or (bbox[2]-bbox[0])*(bbox[3]-bbox[1]) > 64000000:
        raise ValueError('invalid capture dimensions')
    img = ImageGrab.grab(bbox=bbox, all_screens=True)
    return img, origin, win


def capture(args):
    img, origin, win = grab_region(args)
    src_w, src_h = img.size
    text_lines = ocr_lines(img, origin) if args.get("ocr") else None

    raw = img.copy()
    max_dim = max(128,min(4096,int(args.get('max_dim', 1400))))
    scale = 1.0
    if max(src_w, src_h) > max_dim:
        scale = max_dim / float(max(src_w, src_h))
        new_w = max(1, int(round(src_w * scale)))
        new_h = max(1, int(round(src_h * scale)))
        img = img.resize((new_w, new_h), 1)
    if img.mode not in ("RGB", "L"):
        img = img.convert("RGB")

    if args.get('grid'):
        img = draw_grid(img, step=max(20,int(args.get('grid_step',100))))
    ctl.check()
    path = None
    if args.get('save'):
        os.makedirs(SHOT_DIR,exist_ok=True)
        path = os.path.join(SHOT_DIR, f'shot-{time.time_ns()}.jpg')
        img.save(path, 'JPEG', quality=85)

    disp_w, disp_h = img.size
    factor = src_w / float(disp_w)
    note = (f"Screenshot {disp_w}x{disp_h} px; region origin screen ({origin[0]},{origin[1]}), "
            f"area {src_w}x{src_h} px. Use frame_id and image pixels without scaling.")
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
    res.update(vision.register(raw,origin,win,img.size))
    res['data'] = encode(img,args.get('quality',82))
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
    try:
        for m in modifiers or []:
            k = norm_key(m)
            if k not in ('ctrl','shift','alt','winleft','winright'):
                raise ValueError('not a modifier')
            check()
            pg.keyDown(k)
            held.append(k)
        return held
    except BaseException:
        release_modifiers(pg, held)
        raise


def release_modifiers(pg, held):
    for k in reversed(held):
        pg.platformModule._keyUp(k)  # cleanup must work even at a fail-safe corner


def glide(pg,x,y,duration):
    sx,sy = cursor_pos()
    # Track elapsed time so Windows timer jitter does not compound across frames.
    started = time.monotonic()
    while True:
        check()
        elapsed = time.monotonic() - started
        t = min(1., elapsed / duration) if duration > 0 else 1.
        t = t*t*(3-2*t)
        pg.moveTo(round(sx+(x-sx)*t),round(sy+(y-sy)*t),_pause=False)
        if t >= 1:
            return
        sleep(min(1/90, duration-elapsed))


def release_button(pg,button):
    x,y = cursor_pos()
    pg.platformModule._mouseUp(x,y,button)


def do_move(a):
    pg = load_pyautogui()
    x, y = a.get("x"), a.get("y")
    if x is None or y is None:
        raise RuntimeError("x and y are required")
    duration = float(a.get("duration_ms", 0)) / 1000.0
    glide(pg,int(x),int(y),duration)
    sleep_ms(a.get("delay_ms"), 0)
    return {"cursor": list(cursor_pos())}


def _click_at(x, y, button="left", clicks=1, interval_ms=90, modifiers=None):
    session.stage('prepare_mouse','正在准备鼠标')
    pg = load_pyautogui()
    check()
    if ctl.active:
        overlay_show(cfg_override={'target':[int(x)-16,int(y)-16,32,32],'intent':session.intent or '点击目标'})
    session.stage('move','正在移动鼠标')
    sx, sy = cursor_pos()
    distance = ((x-sx)**2 + (y-sy)**2)**.5
    # Visible eased motion: never teleport, but keep large jumps responsive.
    duration = max(.22, min(.45, .14 + distance * .00022)) if distance > 3 else 0
    glide(pg, int(x), int(y), duration)
    sleep(.025)
    held = apply_modifiers(pg, modifiers)
    try:
        for i in range(max(1,min(3,clicks))):
            check()
            if session.guard and vision.desktop.hit(int(x),int(y)) != session.guard:
                raise Halt('目标不属于前台窗口，请先聚焦该窗口')
            if tuple(cursor_pos()) != (int(x),int(y)):
                raise Halt('光标已移动，未点击')
            session.stage('dispatch','正在发送点击')
            check()
            pg.mouseDown(button=button)
            try:
                sleep(.015)
            finally:
                release_button(pg,button)
            session.stage('released','已发送点击，等待页面响应')
            if ctl.active:
                overlay_show(cfg_override={'click':[int(x),int(y)],'intent':session.intent or '点击'})
            if i < clicks - 1:
                sleep(interval_ms / 1000.0)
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
        glide(pg,int(a['from_x']),int(a['from_y']),0)
        check()
        pg.mouseDown(button=button)
        try:
            glide(pg,int(a['to_x']),int(a['to_y']),duration)
        finally:
            release_button(pg,button)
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
    check()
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
        for char in text:
            check()
            pg.write(char,_pause=False)
            sleep(float(a.get('interval_ms',6))/1000)
    else:
        prev = get_clipboard_text()
        check()
        if prev is None or not set_clipboard_text(text):
            raise RuntimeError("could not set clipboard")
        try:
            check()
            pg.hotkey('ctrl','v')
            sleep(.12)
        finally:
            if get_clipboard_text() == text:
                set_clipboard_text(prev or '')
    if a.get('press_enter'):
        sleep(.03)
        check()
        pg.press("enter")
    sleep_ms(a.get("delay_ms"), 40)
    return {"typed": {"length": len(text), "method": method,
                      'press_enter': bool(a.get('press_enter'))}}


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
        check()
        dangerous = load_settings().get('dangerKeys',[]) + ['delete','shift+delete','ctrl+enter','alt+f4','ctrl+w']
        if any(set(parse_combo(k)) <= set(keys) for k in dangerous):
            confirm('按键：' + '+'.join(keys))
        held = apply_modifiers(pg,keys[:-1])
        try:
            check()
            pg.press(keys[-1])
        finally:
            release_modifiers(pg,held)
        pressed.append('+'.join(keys))
        sleep(float(a.get('interval_ms',60))/1000)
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
        check()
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
    sleep(ms / 1000.0)
    return {"waited_ms": ms}


def do_click_text(a):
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
    source = a.get('source','auto')
    target_win = a.get('window') or (str(session.guard) if session.guard else None)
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
    if source in ('auto','uia') and not within and not a.get('index') and not a.get('near'):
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
    if session.sensitive(label) or a.get('offset_x') or a.get('offset_y'):
        confirm('点击：'+label)
        current = grab_region({'region':[box['x'],box['y'],box['w'],box['h']]})[0]
        bx,by = box['x']-origin[0],box['y']-origin[1]
        if current.tobytes() != img.crop((bx,by,bx+box['w'],by+box['h'])).tobytes():
            raise Halt('确认期间目标已发生变化，请重新观察')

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
    from importlib.util import find_spec
    from browser import browser_channel
    missing = [k for k in ('numpy','PIL','winsdk','uiautomation','pyautogui','playwright','tkinter') if not find_spec(k)]
    m = screen_metrics()
    wins = enum_windows()
    fg = [w for w in wins if w["focused"]]
    return {'ok':not missing,'version':'2.0.14','python':sys.version.split()[0],'missing':missing,
            'browser':browser_channel() or 'playwright-chromium','screen':m,'dpi_scale':dpi_scale(),
            'cursor':list(cursor_pos()), 'foreground_hwnd':fg[0]['hwnd'] if fg else None,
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
    interval = max(.001, min(2.0, float(a.get("interval_ms", 150)) / 1000.0))
    vanish = bool(a.get("vanish"))
    target = {"window": a.get("window"), "focus": False, "region": a.get("region")}
    within = a.get("within")
    if within:
        x, y, w, h = map(int, within)
    started = last_report = time.monotonic()
    deadline = started + timeout
    previous = None
    samples = 0
    while (tick := time.monotonic()) < deadline:
        check()
        img, origin, _ = grab_region(target)
        check()
        if within:
            left, top = x - origin[0], y - origin[1]
            img = img.crop((left, top, left + w, top + h))
            origin = (x, y)
        # Only the immediately preceding, unsuccessful search is reusable.
        frame = (tuple(origin), img.mode, img.size, img.tobytes())
        if frame != previous:
            if time.monotonic() >= deadline:
                break
            present = bool(ocr_find(img, text, origin))
            check()
            if present != vanish:
                return {"wait_for": text, "found": present,
                        "elapsed_ms": round((time.monotonic() - started) * 1000)}
            previous = frame
        del frame, img
        samples += 1
        now = time.monotonic()
        if last_report + 1 <= now < deadline:
            session.stage('wait_for', f'等待文字条件，已检查 {samples} 帧')
            last_report = now
        remaining = min(deadline, tick + interval) - time.monotonic()
        if remaining > 0:
            sleep(remaining)
    raise TimeoutError('wait_for 条件未满足')


def do_wait_idle(a):
    """Wait until the screen stops changing (page load / animation settle)."""
    import numpy as np
    stable = max(0, float(a.get("stable_ms", 300))) / 1000.0
    timeout = float(a.get("timeout_ms", 4000)) / 1000.0
    interval = max(.001, min(2.0, float(a.get("interval_ms", 120)) / 1000.0))
    threshold = float(a.get("threshold", 2.0))
    target = {"window": a.get("window"), "focus": False, "region": a.get("region")}
    started = last_report = time.monotonic()
    deadline = started + timeout
    prev = None
    samples = 0
    while (tick := time.monotonic()) < deadline:
        check()
        img, _, _ = grab_region(target)
        cur = np.asarray(img.convert("L").resize((160, 90)), dtype=np.int16)
        check()
        now = time.monotonic()
        if prev is None or np.abs(cur - prev).mean() > threshold:
            stable_at = now + stable
        elif now >= stable_at:
            return {"waited_idle_ms": round((now - started) * 1000)}
        prev = cur
        samples += 1
        if last_report + 1 <= now < deadline:
            session.stage('wait_idle', f'等待画面稳定，已检查 {samples} 帧')
            last_report = now
        # Confirm stability with a fresh frame exactly when the window expires.
        wake = min(deadline, tick + interval)
        if stable_at > now:
            wake = min(wake, stable_at)
        remaining = wake - time.monotonic()
        if remaining > 0:
            sleep(remaining)
    raise TimeoutError('画面尚未稳定')


ACTIONS = {
    'click_ref': vision.click_ref,
    'fill_ref': vision.fill_ref,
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
    session.count = 0
    request_id = str(a.get("request_id") or f"act-{int(time.time() * 1000)}")
    alog = log_begin(request_id, a.get("source", "act"))
    session.action_log = alog
    session.started = time.monotonic()
    log_step(alog, {"kind": "begin", "steps": len(steps), "continue_on_error": continue_on_error,
                    'request': request_id})

    def call_step(kind, payload, label):
        fn = ACTIONS.get(kind)
        if fn is None:
            raise RuntimeError(f"unknown type {kind!r}")
        attempts = 1
        if kind in ('wait_for','wait_idle'):
            attempts = min(3,max(1,int(retries_cfg.get(kind,retries_cfg.get('*',1)))))
        for attempt in range(attempts):
            check()
            try:
                session.stage('action','正在执行 '+kind)
                result = fn(payload) or {}
                session.stage('action_done','动作已返回，等待回执')
                if kind == 'window' and payload.get('action') != 'list':
                    if result.get('focused') is False:
                        raise Halt('窗口未获得焦点')
                    session.guard = user32.GetForegroundWindow()
                return result
            except TimeoutError:
                if attempt+1 == attempts:
                    raise
                sleep(.15)

    def run_steps(steps_list, prefix):
        sub_results = []
        sub_errors = []
        sub_ok = True
        i = 0
        while i < len(steps_list):
            check()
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
            payload = {k:v for k,v in step.items() if k not in ('type','confirm','confirmed')}
            try:
                session.begin_step(kind,payload,f'{prefix}{i+1}/{len(steps_list)}')
            except Exception as exc:
                log_step(alog,{'kind':'preflight_error','step':label,'type':kind,'exception':type(exc).__name__})
                raise Halt(f'执行前校验失败，未派发 {kind}：{exc}') from exc
            if kind in ('click_text','wait_for','wait_idle'):
                if a.get('window'):
                    payload['window'] = a['window']
                payload['focus'] = False
            if kind in ('loop','repeat') and (len(step.get('items') or []) > 500 or int(step.get('count',1)) > 500):
                raise Halt('循环上限为 500')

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
                    for n in range(min(max_scrolls,100)):
                        check()
                        img, origin, _ = grab_region({"window": a.get("window"), "focus": False,
                                                      "region": a.get("region")})
                        hits = ocr_find(img, text, origin)
                        if (vanish and not hits) or (not vanish and hits):
                            found = True
                            break
                        do_scroll({"direction": direction, "amount": amount, "x": sx, "y": sy,
                                   "delay_ms": payload.get("delay_ms", 250)})
                        sleep(float(payload.get('settle_ms',150))/1000)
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
                res = vision.run(kind,payload,lambda p: call_step(kind,p,label))
                res.pop('anchor',None)
                sub_results.append({'step':label,'type':kind,'ok':True,**res})
                ctl.last = label
                # The final screenshot is already streamed by the host.
                if (prefix or i+1 < len(steps_list) or not a.get('screenshot',True)) and kind not in ('wait','wait_idle','wait_for'):
                    session.preview_frame(f'{prefix}{i+1}/{len(steps_list)}')
                log_step(alog, {'kind':'step','step':label,'type':kind,'ok':True})
            except Exception as exc:
                sub_ok = False
                err = f"step {label} ({kind}): {exc}"
                sub_errors.append(err)
                sub_results.append({"step": label, "type": kind, "ok": False, "error": str(exc)})
                log_step(alog, {'kind':'step','step':label,'type':kind,'ok':False})
                if payload.get('expect') or payload.get('frame_id') or payload.get('ref'):
                    raise Halt(err+'；请重新观察，禁止重试写入')
                if not continue_on_error:
                    return {"ok": False, "steps": sub_results, "errors": sub_errors}
            i += 1
        return {"ok": sub_ok, "steps": sub_results, "errors": sub_errors}

    try:
        outcome = run_steps(steps, '')
    except Halt as exc:
        log_step(alog,{'kind':'interrupted' if ctl.cancel.is_set() else 'halt','stage':session.last_stage,'state':ctl.state,'reason':ctl.stop_reason})
        ctl.check()
        outcome = {'ok':False,'steps':[],'errors':[str(exc)]}
    results = outcome.get("steps", [])
    errors = outcome.get("errors", [])
    ok = bool(outcome.get("ok"))

    payload = {'ok':ok,'steps':results,'last_completed':ctl.last}
    if errors:
        payload["error"] = errors[0]
        payload["errors"] = errors
    if a.get('screenshot',True):
        shot_args = {k: a[k] for k in ("max_dim", "quality", "window", "region",
                                       "save_path", "grid", "grid_step", "ocr") if k in a}
        shot_args.setdefault("focus", False)
        if a.get("settle_ms") is not None:
            sleep(float(a['settle_ms'])/1000)
        try:
            shot = capture(shot_args)
            shot.pop("ok", None)
            payload["screenshot"] = shot
        except Exception as exc:
            payload['screenshot_error'] = str(exc)
            if not ok and a.get('window') and not ctl.cancel.is_set():
                payload['screenshot_error'] += '; target unavailable, full-screen fallback disabled for privacy'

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
            from collections import deque
            lines = list(deque(fh,maxlen=max(1,min(limit,500))))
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
    ctl.end_turn = session.end_turn
    try:
        ctl.run(session.execute,session.cleanup)
    finally:
        session.close()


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
    if command not in ('ping','info','screenshot','window','log','ocr'):
        res = {'ok':False,'error':'Actions require the Pi session service'}
    else:
        res = session.execute(command,args)
    out(res)
    if res.get("ok") is False:
        sys.exit(1)


if __name__ == "__main__":
    main()


