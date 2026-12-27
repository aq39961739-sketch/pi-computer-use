"""Process-local screenshot and UIA handles for gui.py's serial request loop."""
import base64
import ctypes
from ctypes import wintypes as wt
from dataclasses import dataclass
from io import BytesIO
import math
import time
from uuid import uuid4

from PIL import ImageChops


def _require(ok, message):
    if not ok:
        raise RuntimeError(message)


def _rect(value):
    if isinstance(value, dict):
        value = [value.get(k) for k in ('x', 'y', 'width', 'height')]
    _require(isinstance(value, (list, tuple)) and len(value) == 4 and
             all(type(v) is int for v in value) and min(value[2:]) > 0, 'invalid region')
    return tuple(value)


def _inside(rect, x, y):
    l, t, w, h = rect
    return l <= x < l + w and t <= y < t + h


class _Windows:
    def __init__(self, gui):
        self.gui = gui

    def layout(self):
        monitors = []
        callback = ctypes.WINFUNCTYPE(wt.BOOL, wt.HANDLE, wt.HDC, ctypes.POINTER(wt.RECT), wt.LPARAM)

        @callback
        def collect(handle, dc, rect, data):
            r = rect.contents
            dx, dy = wt.UINT(), wt.UINT()
            try:
                ctypes.windll.shcore.GetDpiForMonitor(wt.HANDLE(handle), 0, ctypes.byref(dx), ctypes.byref(dy))
            except (AttributeError, OSError):
                pass  # Older Windows: bounds are still physical pixels in a DPI-aware host.
            monitors.append((r.left, r.top, r.right-r.left, r.bottom-r.top, dx.value, dy.value))
            return True

        _require(self.gui.user32.EnumDisplayMonitors(None, None, collect, 0) and monitors,
                 'monitor enumeration failed')
        return tuple(sorted(monitors))

    def hit(self, x, y):
        user = self.gui.user32
        user.WindowFromPoint.restype = wt.HWND
        user.GetAncestor.restype = wt.HWND
        hwnd = user.WindowFromPoint(wt.POINT(x, y))
        return user.GetAncestor(wt.HWND(hwnd), 2) if hwnd else None  # GA_ROOT, not owner

    def root(self, hwnd):
        try:
            import uiautomation as auto
        except ImportError as exc:
            raise RuntimeError('elements requires uiautomation') from exc
        return auto.ControlFromHandle(hwnd)


@dataclass(frozen=True)
class _Scene:
    layout: tuple
    windows: tuple
    hwnd: object
    expires: float


@dataclass
class _Frame:
    raw: object
    origin: tuple
    size: tuple
    scene: _Scene

    def point(self, x, y):
        coords = []
        for pos, offset, src, disp in zip((x, y), self.origin, self.raw.size, self.size):
            _require(type(pos) in (int, float) and 0 <= pos < disp, 'point outside frame')
            coords.append(offset + math.floor(pos * src / disp))
        return tuple(coords)


def _changed(before, after, fraction):
    _require(before.size == after.size, 'capture size changed')
    if before.mode != 'RGB':
        before = before.convert('RGB')
    if after.mode != 'RGB':
        after = after.convert('RGB')
    diff = ImageChops.difference(before, after)
    box = diff.getbbox()
    if not box:
        return False
    r, g, b = diff.crop(box).split()
    hist = ImageChops.lighter(r, ImageChops.lighter(g, b)).histogram()
    return sum(hist[24:]) >= max(1, fraction * before.width * before.height)


def _identity(ctrl):
    r = ctrl.BoundingRectangle
    rect = (r.left, r.top, r.right-r.left, r.bottom-r.top)
    name = '' if ctrl.IsPassword else (ctrl.Name or '')
    return ctrl.ControlTypeName, name, ctrl.AutomationId, rect


class Vision:
    def __init__(self, gui, *, desktop=None, clock=time.monotonic, ttl=30):
        self.gui = gui
        self.desktop = desktop or _Windows(gui)
        self.clock, self.ttl = clock, ttl
        self.frames = {}
        self.refs = {}

    def _windows(self):
        return tuple((w['hwnd'], w['pid'], tuple(w['rect'])) for w in self.gui.enum_windows()
                     if w['visible'] and not w['minimized'])

    def _scene(self, win):
        windows = self._windows()
        hwnd = win['hwnd'] if win else None
        if win:
            _require(any(h == hwnd and r == tuple(win['rect']) and (not win.get('pid') or p == win['pid'])
                         for h, p, r in windows), 'window unavailable or moved')
        return _Scene(self.desktop.layout(), windows, hwnd, self.clock() + self.ttl)

    def _check(self, scene, points):
        _require(self.clock() < scene.expires, 'expired handle; capture again')
        _require(scene.layout == self.desktop.layout(), 'monitor layout or DPI changed')
        current = self._windows()
        for x, y in points:
            _require(any(_inside(m[:4], x, y) for m in scene.layout), 'point outside monitors')
            if scene.hwnd is not None:
                old = next((w for w in scene.windows if w[0] == scene.hwnd), None)
            else:
                old = next((w for w in scene.windows if _inside(w[2], x, y)), None)
            _require(old and _inside(old[2], x, y) and old in current, 'window moved or unavailable')
            _require(self.desktop.hit(x, y) == old[0], 'target occluded or window changed')

    def register(self, raw, origin, win, size):
        """Take ownership of an unannotated, unscaled PIL image."""
        return self._store(_Frame(raw, tuple(origin), tuple(size), self._scene(win)))

    def _store(self, frame):
        key = 'f_' + uuid4().hex
        self.frames[key] = frame
        # Bound both handle count and pixel storage (keep at least the latest frame).
        pixels = 0
        for k in reversed(list(self.frames)):
            item = self.frames[k]
            count = item.raw.width * item.raw.height
            if k != key and (pixels + count > 32000000 or item.scene.expires <= self.clock()):
                del self.frames[k]
            else:
                pixels += count
        while len(self.frames) > 12:
            del self.frames[next(iter(self.frames))]
        return {'frame_id': key, 'scale_x': frame.raw.width/frame.size[0],
                'scale_y': frame.raw.height/frame.size[1],
                'expires_in_ms': max(0, int((frame.scene.expires-self.clock())*1000))}

    def _frame(self, key):
        f = self.frames.get(key)
        _require(f and self.clock() < f.scene.expires, 'unknown or expired frame_id; capture again')
        return f

    def zoom(self, a):
        f = self._frame(a.get('frame_id'))
        x, y, w, h = _rect(a.get('region'))
        factor = a.get('factor', 2)
        _require(type(factor) in (int, float) and 1 <= factor <= 8, 'invalid zoom factor')
        ox, oy = f.point(x, y)
        _require(x+w <= f.size[0] and y+h <= f.size[1], 'zoom outside frame')
        box = (ox-f.origin[0], oy-f.origin[1], math.ceil((x+w)*f.raw.width/f.size[0]),
               math.ceil((y+h)*f.raw.height/f.size[1]))
        size = (round(w*factor), round(h*factor))
        _require(max(size) <= 8192 and size[0]*size[1] <= 16000000, 'zoom too large')
        raw = f.raw.crop(box)
        self.gui.check()
        png = BytesIO()
        raw.resize(size, 1).save(png, 'PNG')
        data = base64.b64encode(png.getbuffer()).decode('ascii')
        meta = self._store(_Frame(raw, (ox, oy), size, f.scene))
        return {'ok': True, 'data': data, 'mimeType': 'image/png',
                'origin': [ox, oy], 'image_width': size[0],
                'image_height': size[1], 'area_width': raw.width, 'area_height': raw.height,
                'scale': meta['scale_x'], **meta}

    def _grab(self, region):
        return self.gui.grab_region({'region': region, 'focus': False})[0]

    @staticmethod
    def title_click(payload):
        return bool(payload.get('frame_id') and isinstance(payload.get('text'),str)
                    and payload['text'].strip() and payload.get('button','left') == 'left'
                    and payload.get('clicks',1) == 1 and not payload.get('modifiers'))

    def _title_region(self, frame, point):
        _require(frame.scene.hwnd is not None and frame.scene.hwnd == self.gui.session.guard,
                 'use a window-bound screenshot of the foreground page')
        x,y = point[0]-frame.origin[0],point[1]-frame.origin[1]
        return (max(0,x-480),max(0,y-64),min(frame.raw.width,x+480),min(frame.raw.height,y+64))

    def title_at(self, payload):
        frame = self._frame(payload['frame_id'])
        point = frame.point(payload.get('x'),payload.get('y'))
        self._check(frame.scene,[point])
        box = self._title_region(frame,point)
        origin = (box[0]+frame.origin[0],box[1]+frame.origin[1])
        def normalize(text):
            return ''.join(ch for ch in text.casefold() if ch.isalnum())
        needle = normalize(payload['text'])
        _require(len(needle)>=4,'use at least four visible letters or digits')
        hits = [line['text'] for line in self.gui.title_lines(frame.raw.crop(box),origin)
                if _inside((line['x'],line['y'],line['w'],line['h']),*point)
                and needle in normalize(line['text'])]
        _require(len(hits)==1,'title not verified at point; observe the window again')
        return hits[0]

    def _map(self, kind, payload):
        title = kind == 'click' and self.title_click(payload)
        _require(kind in ('click', 'move', 'scroll', 'drag'), 'frame_id requires a coordinate action')
        frame = self._frame(payload.pop('frame_id'))
        points = []
        for prefix in (('from_', 'to_') if kind == 'drag' else ('',)):
            kx, ky = prefix+'x', prefix+'y'
            point = frame.point(payload.get(kx), payload.get(ky))
            payload[kx], payload[ky] = point
            points.append(point)
        if title:
            # Ignore a rotating banner outside the title, not changes to the title.
            box = self._title_region(frame, points[0])
            old = frame.raw.crop(box)
            live = self._grab((frame.origin[0]+box[0],frame.origin[1]+box[1],*old.size))
            x,y = points[0][0]-frame.origin[0]-box[0],points[0][1]-frame.origin[1]-box[1]
            center = (max(0,x-48), max(0,y-20), min(old.width,x+49), min(old.height,y+21))
            _require(not _changed(old.crop(center),live.crop(center),.015),'title changed; observe again')
            line = (max(0,x-180),max(0,y-17),min(old.width,x+181),min(old.height,y+18))
            _require(not _changed(old.crop(line),live.crop(line),.03),'title row changed; observe again')
            self._check(frame.scene,points)
            return
        live = self._grab((*frame.origin, *frame.raw.size))
        _require(not _changed(frame.raw, live, .08), 'frame changed; capture again')
        for x, y in points:
            x, y = x-frame.origin[0], y-frame.origin[1]
            box = (max(0, x-24), max(0, y-24), min(live.width, x+25), min(live.height, y+25))
            _require(not _changed(frame.raw.crop(box), live.crop(box), .025), 'target changed; capture again')
        self._check(frame.scene, points)

    def elements(self, a):
        target = a.get('window')
        win = self.gui.resolve_window(target) if target else next(
            (w for w in self.gui.enum_windows() if w['focused']), None)
        _require(win, 'window not found')
        scene = self._scene(win)
        limit = min(500, max(1, int(a.get('limit', 150))))
        depth = min(20, max(0, int(a.get('max_depth', 8))))
        self.gui.progress('Reading UI Automation tree')
        self.gui.check()
        stack = [(self.desktop.root(scene.hwnd), None, 0)]
        nodes = []
        visited = skipped = 0
        while stack and visited < limit:
            self.gui.check()
            ctrl, parent, level = stack.pop()
            visited += 1
            try:
                identity = _identity(ctrl)
                role, name, aid, rect = identity
                enabled = bool(ctrl.IsEnabled and not ctrl.IsOffscreen and min(rect[2:]) > 0)
                ref = 'e_' + uuid4().hex
                nodes.append({'ref': ref, 'parent': parent, 'depth': level, 'role': role,
                              'name': name[:256], 'automation_id': aid, 'rect': list(rect), 'enabled': enabled})
                self.refs[ref] = (scene, ctrl, identity)
                if level < depth:
                    stack.extend((child, ref, level+1) for child in reversed(ctrl.GetChildren()))
            except Exception:
                skipped += 1  # A provider may lose a child while enumerating.
        _require(nodes, 'UIA tree unavailable')
        while len(self.refs) > 1000:
            del self.refs[next(iter(self.refs))]
        return {'ok': True, 'hwnd': scene.hwnd, 'elements': nodes, 'truncated': bool(stack), 'skipped': skipped}

    def _control(self, a):
        entry = self.refs.get(a.get('ref'))
        _require(entry, 'unknown ref; refresh elements')
        scene, ctrl, identity = entry
        _require(self.clock() < scene.expires, 'expired ref; refresh elements')
        _require(_identity(ctrl) == identity and ctrl.IsEnabled and not ctrl.IsOffscreen,
                 'element changed or unavailable')
        x, y, w, h = _rect(identity[3])
        pt = (x+w//2, y+h//2)
        self._check(scene, [pt])
        return ctrl, pt

    def click_ref(self, a):
        _, (x, y) = self._control(a)
        button, clicks = a.get('button', 'left'), int(a.get('clicks', 1))
        self.gui.check()
        cursor = self.gui._click_at(x, y, button, clicks, float(a.get('interval_ms', 90)),
                                    a.get('modifiers'))
        self.gui.sleep(max(0, float(a.get('delay_ms', 30)) / 1000))
        return {'clicked': {'x': x, 'y': y, 'button': button, 'clicks': clicks},
                'cursor': list(cursor)}

    def fill_ref(self, a):
        _require(isinstance(a.get('text'), str), 'fill_ref requires text')
        ctrl, _ = self._control(a)
        pattern = ctrl.GetValuePattern()
        _require(pattern and not pattern.IsReadOnly, 'element not writable via ValuePattern')
        self.gui.check()
        _require(pattern.SetValue(a['text']) is not False, 'UIA SetValue failed')
        return {'filled': a['ref']}

    def run(self, kind, payload, dispatch):
        self.gui.check()
        p = dict(payload)
        expect = p.pop('expect', None)
        verify = self._prepare(expect) if expect is not None else None
        if 'frame_id' in p:
            self._map(kind, p)
        if 'ref' in p:
            _require(kind in ('click_ref', 'fill_ref'), 'use click_ref or fill_ref')
        self.gui.check()
        result = dispatch(p) or {}
        if verify:
            verify()
            return {**result, 'verified': True}
        return result

    def _prepare(self, e):
        keys = {'text', 'not_text', 'window', 'changed'}
        _require(isinstance(e, dict) and keys.intersection(e) and
                 not set(e)-keys-{'region', 'timeout_ms'}, 'invalid expect')
        for k in keys.intersection(e):
            _require(type(e[k]) is bool if k == 'changed' else isinstance(e[k], str) and e[k].strip(),
                     'invalid expect.' + k)
        timeout = e.get('timeout_ms', 2000)
        _require(type(timeout) is int and 0 <= timeout <= 30000, 'invalid expect.timeout_ms')
        region = _rect(e['region']) if 'region' in e else None
        if region:
            x, y, w, h = region
            layout = self.desktop.layout()
            _require(x >= min(m[0] for m in layout) and y >= min(m[1] for m in layout) and
                     x+w <= max(m[0]+m[2] for m in layout) and y+h <= max(m[1]+m[3] for m in layout),
                     'expect.region outside virtual screen')
        before = self._grab(region) if 'changed' in e else None

        def matches():
            if 'window' in e:
                title = e['window'].casefold()
                if not any(w['visible'] and not w['minimized'] and title in w['title'].casefold()
                           for w in self.gui.enum_windows()):
                    return False
            if not {'text', 'not_text', 'changed'}.intersection(e):
                return True
            img = self._grab(region)
            if before is not None and _changed(before, img, .001) != e['changed']:
                return False
            if 'text' in e or 'not_text' in e:
                text = '\n'.join(line['text'] for line in self.gui.ocr_lines(img)).replace(' ', '').casefold()
                for key in ('text', 'not_text'):
                    if key in e and (e[key].replace(' ', '').casefold() in text) != (key == 'text'):
                        return False
            return True

        def verify():
            self.gui.progress('Verifying action result')
            deadline = self.clock() + timeout/1000
            while True:
                self.gui.check()
                if matches():
                    return
                remaining = deadline-self.clock()
                _require(remaining > 0, 'expect timed out after action; do not replay automatically')
                self.gui.sleep(min(.15, remaining))
        return verify
