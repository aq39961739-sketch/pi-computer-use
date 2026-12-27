"""Isolated WinRT OCR helper. Runs in a fresh process with clean COM state.

One JSON response per image. In --serve mode reuse only the engine and imports;
the parent enforces per-call deadlines and reaps the process after idle.
"""
import base64
import ctypes
import io
import json
import sys


def recognize(raw):
    global eng
    try:
        req = json.loads(raw)
        from PIL import Image
        img = Image.open(io.BytesIO(base64.b64decode(req["png"])))
        origin = tuple(req.get("origin") or (0, 0))
        from winsdk.windows.media.ocr import OcrEngine
        from winsdk.windows.globalization import Language
        from winsdk.windows.graphics.imaging import SoftwareBitmap, BitmapPixelFormat
        from winsdk.windows.storage.streams import DataWriter
        import asyncio
        import numpy as np
        if eng is None:
            eng = (OcrEngine.try_create_from_language(Language("zh-Hans-CN")) or
                   OcrEngine.try_create_from_language(Language("en-US")))
        if eng is None:
            raise RuntimeError("Windows OCR engine unavailable")
        arr = np.asarray(img.convert("RGBA"))
        bgra = np.ascontiguousarray(arr[:, :, [2, 1, 0, 3]]).tobytes()
        dw = DataWriter()
        dw.write_bytes(bgra)
        buf = dw.detach_buffer()
        sb = SoftwareBitmap.create_copy_from_buffer(buf, BitmapPixelFormat.BGRA8, img.width, img.height)
        loop = asyncio.new_event_loop()
        try:
            res = loop.run_until_complete(eng.recognize_async(sb))
        finally:
            loop.close()
        lines = []
        ox, oy = origin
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
            if text:
                lines.append({"text": text, "x": int(round(x0 + ox)), "y": int(round(y0 + oy)),
                              "w": int(round(x1 - x0)), "h": int(round(y1 - y0))})
        sys.stdout.write(json.dumps({"ok": True, "lines": lines}, ensure_ascii=True) + "\n")
    except Exception as exc:
        sys.stdout.write(json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=True) + "\n")
    sys.stdout.flush()


if __name__ == "__main__":
    ctypes.windll.ole32.CoInitializeEx(None, 0x2)
    eng = None
    while True:
        raw = sys.stdin.buffer.readline()
        if not raw:
            break
        recognize(raw)
        del raw
        if '--serve' not in sys.argv:
            break
