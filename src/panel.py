"""Standalone Pi control panel. The only image source is the JSONL pipe."""
import base64
import ctypes
import io
import json
import queue
import re
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass, field

from PIL import Image

STATES = {'idle': '待命', 'running': '执行中', 'paused': '已暂停',
          'confirming': '等待确认', 'stopped': '已停止'}
LIMIT = 24
MAX_LINE = 12 * 1024 * 1024


def parse(line):
    try:
        data = json.loads(line)
        if isinstance(data, dict) and isinstance(data.get('state'), str):
            if data['state'] in (*STATES, 'clear', 'exit'):
                return {k: data[k] for k in ('state', 'intent', 'message', 'step', 'image')
                        if isinstance(data.get(k), str)}
    except (ValueError, RecursionError):
        pass
    return None


def read_pipe(stream, inbox, private=None):
    while True:
        line = stream.readline(MAX_LINE + 1)
        if not line:
            inbox.put({'state': 'exit'})
            return
        if len(line) > MAX_LINE:
            while line and not line.endswith(b'\n'):
                line = stream.readline(MAX_LINE + 1)
            continue
        event = parse(line)
        if event:
            if private is not None and private.is_set():
                event.pop('image', None)
                if event['state'] in ('idle', 'stopped'):
                    private.clear()
                else:
                    event['_private'] = True
            inbox.put(event)
            if event['state'] == 'exit':
                return
        del line, event


def thumbnail(encoded):
    try:
        raw = base64.b64decode(encoded, validate=True)
        with Image.open(io.BytesIO(raw), formats=('JPEG', 'PNG')) as image:
            if image.width * image.height > 20_000_000:
                return None
            image.thumbnail((800, 450), Image.Resampling.LANCZOS)
            return image.convert('RGB')
    except (ValueError, OSError, SyntaxError, Image.DecompressionBombError):
        return None


def progress(step):
    match = re.search(r'(\d{1,6})\s*/\s*(\d{1,6})', step)
    if match:
        done, total = map(int, match.groups())
        if total:
            return min(done / total, 1)
    return None


@dataclass(eq=False)
class Frame:
    image: Image.Image
    stamp: str
    step: str


@dataclass
class Model:
    state: str = 'idle'
    intent: str = ''
    step: str = ''
    message: str = ''
    takeover: bool = False
    locked: bool = False
    stopping: bool = False
    frames: deque = field(default_factory=lambda: deque(maxlen=LIMIT))
    history: deque = field(default_factory=lambda: deque(maxlen=80))
    selected: Frame | None = None

    @property
    def title(self):
        if self.stopping:
            return '正在停止'
        return '手动接管' if self.takeover else STATES[self.state]

    @property
    def current(self):
        if self.state == 'paused' or self.stopping or not self.frames:
            return None
        return self.selected or self.frames[-1]

    def seek(self, delta):
        if not self.current:
            return
        index = self.frames.index(self.current) + delta
        self.selected = None if index >= len(self.frames) else self.frames[max(0, index)]

    def record(self, text):
        self.history.appendleft((time.strftime('%H:%M:%S'), text))

    def clear(self):
        self.frames.clear()
        self.history.clear()
        self.selected = None
        self.intent = self.message = self.step = ''

    def control(self, action):
        if action == 'clear':
            self.clear()
            return
        if action == 'close':
            return {'control': 'close'}
        if self.stopping or self.state in ('idle', 'stopped'):
            return
        if action in ('pause', 'takeover'):
            self.locked = True
            self.takeover = action == 'takeover'
            self.state = 'paused'
            self.selected = None
            action = 'pause'
        elif action == 'resume' and self.state == 'paused':
            self.locked = False
            self.record('已请求继续')
            return {'control': 'resume'}  # stay private until running arrives
        elif action == 'stop':
            self.stopping = True
            self.selected = None
        else:
            return
        self.record(self.title)
        return {'control': action}

    def apply(self, event):
        state = event['state']
        if state == 'clear':
            self.clear()
            return
        if state in ('idle', 'stopped'):
            self.locked = self.stopping = False
        elif self.stopping or ((self.locked or event.get('_private')) and state != 'paused'):
            return
        old = self.state
        if state != 'paused':
            self.takeover = False
        if state == 'paused':
            self.selected = None
        if old in ('idle', 'stopped') and state in ('running', 'confirming'):
            self.intent = self.step = ''
        self.state = state
        if old != state:
            self.message = ''
        for name in ('intent', 'step', 'message'):
            if name in event:
                setattr(self, name, ' '.join(event[name][:512].split()))
        if old != state or any(event.get(k) for k in ('message', 'step', 'intent')):
            text = self.message if event.get('message') else self.step or self.intent
            item = self.title + (' · ' + text if text else '')
            if not self.history or self.history[0][1] != item:
                self.record(item)
        if state in ('running', 'confirming') and event.get('image'):
            image = thumbnail(event['image'])
            if image is not None:
                self.frames.append(Frame(image, time.strftime('%H:%M:%S'), self.step))
                if self.selected and self.selected not in self.frames:
                    self.selected = self.frames[0]
            else:
                self.record('无法读取画面')


def dpi_setup():
    if sys.platform == 'win32':
        try:
            if ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):
                return
        except AttributeError:
            pass
        ctypes.windll.shcore.SetProcessDpiAwareness(2)


def protect(root):
    if sys.platform != 'win32':
        return False
    user = ctypes.windll.user32
    user.GetAncestor.restype = ctypes.c_void_p
    hwnd = ctypes.c_void_p(user.GetAncestor(ctypes.c_void_p(root.winfo_id()), 2))
    style = user.GetWindowLongW(hwnd, -20)
    user.SetWindowLongW(hwnd, -20, style | 0x08000000 | 0x80)  # NOACTIVATE | TOOLWINDOW
    return bool(user.SetWindowDisplayAffinity(hwnd, 0x11))


BG, CARD, LINE = '#10141d', '#191f2c', '#2b3446'
WHITE, MUTED, MINT, GOLD, RED = '#edf3ff', '#9caec7', '#59e2bf', '#ffc574', '#ff8794'
W, H = 380, 615


class Panel:
    def __init__(self, root, inbox):
        import tkinter as tk
        import tkinter.font as font
        self.root, self.inbox, self.model = root, inbox, Model()
        self.private = threading.Event()
        root.withdraw()
        root.title('Pi · 操作控制台')
        root.overrideredirect(True)
        root.attributes('-topmost', True)
        root.configure(bg=BG)
        self.scale = min(root.winfo_fpixels('1i') / 96,
                         (root.winfo_screenheight() - 80) / H,
                         (root.winfo_screenwidth() - 32) / W)
        w, h = self.p(W), self.p(H)
        root.geometry(f'{w}x{h}+{root.winfo_screenwidth()-w-16}+{(root.winfo_screenheight()-h)//2}')
        self.canvas = tk.Canvas(root, bg=BG, highlightthickness=0, bd=0)
        self.canvas.pack(fill='both', expand=True)
        self.fonts = {size: font.Font(family='Microsoft YaHei UI', size=-self.p(size),
                                      weight='bold' if size >= 14 else 'normal')
                      for size in (11, 12, 13, 14, 16)}
        self.hover = self.drag = self.photo = self.cached = None
        self.offset = 0
        self.boxes = {}
        self.canvas.bind('<Motion>', self.motion)
        self.canvas.bind('<Button-1>', self.click)
        self.canvas.bind('<B1-Motion>', self.move)
        self.canvas.bind('<MouseWheel>', self.wheel)
        root.protocol('WM_DELETE_WINDOW', lambda: self.command('close'))
        root.update_idletasks()
        self.protected = protect(root)
        self.draw()
        root.deiconify()
        self.protected = protect(root)
        self.draw()
        self.tick()

    def p(self, n):
        return round(n * self.scale)

    def rect(self, x, y, w, h, color, r=8):
        points = (x+r,y, x+w-r,y, x+w,y, x+w,y+r, x+w,y+h-r, x+w,y+h,
                  x+w-r,y+h, x+r,y+h, x,y+h, x,y+h-r, x,y+r, x,y)
        self.canvas.create_polygon(*map(self.p, points), smooth=True, fill=color)

    def text(self, x, y, value, color=WHITE, size=12, width=0, anchor='w'):
        font = self.fonts[size]
        if width and font.measure(value) > self.p(width):
            lo, hi = 0, len(value)
            while lo < hi:
                mid = (lo + hi + 1) // 2
                if font.measure(value[:mid] + '…') <= self.p(width):
                    lo = mid
                else:
                    hi = mid - 1
            value = value[:lo] + '…'
        self.canvas.create_text(self.p(x), self.p(y), text=value, fill=color, font=font, anchor=anchor)

    def button(self, key, label, x, y, w, color=MUTED, bg=BG, enabled=True, h=26):
        if enabled:
            self.boxes[key] = (x, y, x+w, y+h)
        self.rect(x, y, w, h, '#354359' if enabled and self.hover == key else bg)
        self.text(x+w/2, y+h/2, label, color if enabled else '#58657a', 13, anchor='center')

    def draw(self):
        from PIL import ImageTk
        m = self.model
        c = self.canvas
        c.delete('all')
        self.boxes.clear()
        active = m.state in ('running', 'confirming', 'paused') and not m.stopping
        paused = m.state == 'paused'
        color = RED if m.stopping or m.state == 'stopped' else GOLD if paused or m.state == 'confirming' else MINT if active else MUTED
        self.rect(0, 0, W, H, LINE, 0)
        self.rect(1, 1, W-2, H-2, BG, 0)
        self.text(17, 25, 'Pi', MINT, 16)
        self.text(45, 25, '操作控制台', WHITE, 14)
        self.text(319, 25, '●  ' + m.title, color, 13, anchor='e')
        self.button('close', '×', 336, 12, 30)
        self.rect(15, 49, 350, 90, CARD, 12)
        self.text(28, 67, '当前意图', MUTED, 11)
        self.text(352, 67, m.step, color, 12, 225, 'e')
        self.text(28, 90, m.intent or '等待任务', WHITE, 14, 324)
        self.text(28, 113, m.message or ('请在主窗口确认' if m.state == 'confirming' else m.title), MUTED, 12, 324)
        self.rect(28, 129, 324, 3, LINE, 1)
        ratio = progress(m.step)
        if ratio is not None and ratio > 0:
            self.rect(28, 129, max(3, ratio*324), 3, color, 1)
        elif ratio is None and m.state == 'running':
            self.rect(28, 129, 60, 3, color, 1)
            self.pulse = c.find_all()[-1]
        self.text(17, 160, '画面回放' if m.selected else '画面预览', WHITE, 13)
        self.text(363, 160, '已请求排除截屏' if self.protected else '未启用截屏排除', MUTED if self.protected else GOLD, 11, anchor='e')
        self.rect(15, 178, 350, 194, '#080b11', 10)
        frame = m.current
        if frame is not self.cached:
            self.cached, self.photo = frame, None
            if frame:
                image = frame.image.copy()
                image.thumbnail((self.p(346), self.p(190)))
                self.photo = ImageTk.PhotoImage(image)
        if self.photo:
            c.create_image(self.p(190), self.p(275), image=self.photo)
        else:
            self.text(190, 275, '隐私保护 · 画面已隐藏' if paused or m.stopping else '等待画面传入', MUTED, 13, anchor='center')
        index = m.frames.index(frame) if frame else -1
        self.button('prev', '‹', 15, 379, 30, enabled=index > 0)
        self.button('next', '›', 47, 379, 30, enabled=bool(m.selected))
        if frame:
            self.text(85, 392, f'{index+1}/{len(m.frames)}   {frame.stamp}   {frame.step}', MUTED, 11, 215)
        self.button('live', '最新' if m.selected or not active else '实时', 310, 379, 55, MINT, CARD, bool(frame))
        self.button('resume' if paused else 'pause', '继续' if paused else '暂停', 15, 416, 111, MINT, '#173b36', active, 38)
        self.button('takeover', '接管', 134, 416, 111, WHITE, CARD, active and not m.takeover, 38)
        self.button('stop', '停止', 253, 416, 112, RED, '#39232e', active, 38)
        self.text(17, 481, '操作时间线', WHITE, 13)
        self.button('clear', '清除记录', 289, 468, 76)
        self.offset = min(self.offset, max(0, len(m.history)-4))
        if not m.history:
            self.text(17, 514, '暂无记录', MUTED)
        for i, (stamp, line) in enumerate(list(m.history)[self.offset:self.offset+4]):
            y = 511 + 26*i
            self.text(17, y, stamp, MUTED, 11)
            self.rect(80, y-2, 5, 5, color if not i+self.offset else LINE, 2)
            self.text(96, y, line, WHITE if not i+self.offset else MUTED, 12, 265)

    def hit(self, event):
        for key, (x, y, right, bottom) in self.boxes.items():
            if self.p(x) <= event.x <= self.p(right) and self.p(y) <= event.y <= self.p(bottom):
                return key

    def motion(self, event):
        key = self.hit(event)
        if self.hover != key:
            self.hover = key
            self.canvas.configure(cursor='hand2' if key else '')
            self.draw()

    def click(self, event):
        self.drag = None
        action = self.hit(event)
        if action:
            self.command(action)
        elif event.y < self.p(48):
            self.drag = event.x, event.y

    def move(self, event):
        if self.drag:
            x, y = event.x_root-self.drag[0], event.y_root-self.drag[1]
            self.root.geometry(f'+{x}+{y}')

    def wheel(self, event):
        if event.y >= self.p(465):
            self.offset = max(0, self.offset + (-1 if event.delta > 0 else 1))
            self.draw()

    def command(self, action):
        if action in ('prev', 'next'):
            self.model.seek(-1 if action == 'prev' else 1)
        elif action == 'live':
            self.model.selected = None
        else:
            packet = self.model.control(action)
            if self.model.locked or self.model.stopping:
                self.private.set()
            else:
                self.private.clear()
            self.draw()
            if packet:
                try:
                    print(json.dumps(packet), flush=True)
                except OSError:
                    action = 'close'
            if action == 'close':
                self.root.destroy()
            return
        self.draw()

    def tick(self):
        dirty = False
        for _ in range(12):
            try:
                event = self.inbox.get_nowait()
            except queue.Empty:
                break
            if event['state'] == 'exit':
                self.root.destroy()
                return
            self.model.apply(event)
            if not self.model.locked and not self.model.stopping:
                self.private.clear()
            dirty = True
            if event.get('image') and self.model.current:
                break
        if dirty:
            self.draw()
        if self.model.state == 'running' and progress(self.model.step) is None:
            # Move only the progress bar. Keep the preview and controls mapped.
            left = self.canvas.bbox(self.pulse)[0]
            self.canvas.move(self.pulse, self.p(28 + abs(time.monotonic()*90 % 528 - 264)) - left, 0)
        self.root.after(40, self.tick)


def main():
    import tkinter as tk
    dpi_setup()
    inbox = queue.Queue(maxsize=4)
    # Separate reader avoids holding sys.stdin's buffered lock during shutdown.
    stream = open(sys.stdin.fileno(), 'rb', closefd=False)
    root = tk.Tk()
    panel = Panel(root, inbox)
    threading.Thread(target=read_pipe, args=(stream, inbox, panel.private), daemon=True).start()
    root.mainloop()


if __name__ == '__main__':
    main()
