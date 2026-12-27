"""Single-threaded, dedicated persistent Playwright Chrome session."""
import base64
from contextlib import suppress
import os
from pathlib import Path
import re
import time
from urllib.parse import urlsplit


class Refused(Exception):
    pass


_CONTROLS = ('a[href],button,input,textarea,select,summary,[contenteditable=true],'
             '[role], [tabindex], [onclick],canvas,video')
_SECRET = re.compile(r'password|passwd|passcode|one.time|verification.code|captcha|\botp\b|secret|token|api[_ -]?key|cookie|authorization|credit.card|cc-number|cvv|密码|验证码|密钥|口令|银行卡', re.I)
_MANUAL = re.compile(r'授权|允许访问|同意并|扫码|人机验证|^允许$|authorize|^allow$|allow access|grant access|sign in with', re.I)
_PRIVATE_TEXT = re.compile(r'bearer\s+\S+|basic\s+\S+|[\w-]{24,}(?:\.[\w-]+)*|[\w.+-]+@[\w.-]+|\b\d{6,}\b', re.I)
_DANGER = re.compile(r'删除|清空|提交|发送|支付|付款|购买|下单|分配|批量|发布|转账|确认|注销|退出|保存|订阅|上传|下载|delete|remove|clear|submit|send|pay|buy|purchase|order|publish|transfer|confirm|save|subscribe|upload|download|sign out', re.I)
_KEYS = {'Tab', 'Enter', 'Escape', 'ArrowDown', 'ArrowUp', 'ArrowLeft', 'ArrowRight',
         'Home', 'End', 'PageDown', 'PageUp', 'Space', 'Backspace', 'Delete'}
_WIDTH, _HEIGHT = 1280, 800


def _url(value):
    if not isinstance(value, str) or re.search(r'[\s\\\x00-\x1f\x7f]', value):
        raise Refused('需要合法 HTTP(S) 地址')
    try:
        u = urlsplit(value)
        if u.scheme in ('http', 'https') and u.hostname and '@' not in u.netloc and u.port != 0:
            return value
    except ValueError:
        pass
    raise Refused('拒绝非 HTTP(S) 地址、含凭据或无效的地址')


def _origin(value):
    try:
        u = urlsplit(_url(value))
        return f'{u.scheme}://{u.netloc}'
    except Refused:
        return '[blank/受限]'


def _clean(text):
    text = re.sub(r'https?://\S+', lambda m: _origin(m[0]), text, flags=re.I)
    text = _PRIVATE_TEXT.sub('[已隐藏]', text)
    return '\n'.join('[已隐藏]' if _SECRET.search(line) else line for line in text.splitlines())


def _int(a, name, low, high, default=None):
    n = a.get(name, default)
    if type(n) is not int or not low <= n <= high:
        raise Refused(f'{name} 需要 {low}–{high} 的整数')
    return n


# Only fixed scripts; never evaluate caller-provided code or expose form values.
_INFO = r'''el => {
 const e = el.closest('a,button,input,textarea,select,label,[role],[onclick]') || el;
 const c = e.control || e;
 const label = e.getAttribute('aria-label') || e.title || e.placeholder ||
   (e.tagName==='INPUT' && ['button','submit'].includes(e.type) ? e.value : '') ||
   (e.matches('input,textarea,select,[contenteditable]') ? '' : e.innerText) || '';
 return [e.getAttribute('role') || e.localName, c.matches('input,button,select,textarea') ? c.type : '', label.slice(0,300),
   [c.name,c.id,c.autocomplete,c.placeholder,c.getAttribute('aria-label'),
    ...(Array.from(c.labels||[], l=>l.innerText))].join(' ').slice(0,500),
   e.hasAttribute('download'), e.href || ''];
}'''
_TEXT = r'''() => {
 const w=document.createTreeWalker(document.body || document.documentElement,NodeFilter.SHOW_TEXT);
 let n, s='', count=0;
 while((n=w.nextNode()) && s.length<6000 && ++count<10000){
   const p=n.parentElement;
   if(!p || !n.data.trim() || p.closest('script,style,noscript,textarea,select,[contenteditable],[hidden],[aria-hidden=true]')) continue;
   if(p.getClientRects().length && getComputedStyle(p).visibility==='visible') s+=n.data.trim()+'\n';
 }
 return s.slice(0,6000);
}'''


def browser_channel():
    # Select once before launch. Never retry failures with a different profile.
    for key in ('PROGRAMFILES', 'PROGRAMFILES(X86)', 'LOCALAPPDATA'):
        base = os.getenv(key)
        if base and (Path(base) / 'Google/Chrome/Application/chrome.exe').is_file():
            return 'chrome'
    return None  # Playwright-managed Chromium


class Browser:
    _channel = browser_channel()
    _profile = Path(os.getenv('LOCALAPPDATA') or Path.home()) / 'pi-computer-use' / 'chrome-v2'

    def __init__(self):
        self._pw = self._ctx = self._lock = self._page = None
        self._tabs = {}
        self._refs = {}
        self._serial = 0
        self._headless = True
        self._receiving = None
        self._disconnected = False

    def close(self):
        try:
            if self._ctx:
                self._ctx.close()
        finally:
            try:
                if self._pw:
                    self._pw.stop()
            finally:
                if self._lock:
                    self._lock.close()
                self._pw = self._ctx = self._lock = self._page = None
                self._tabs.clear()
                self._refs.clear()

    def _start(self, headless):
        from playwright.sync_api import sync_playwright
        root = self._profile
        root.mkdir(parents=True, exist_ok=True)
        if root.resolve() != root.absolute():
            raise Refused('拒绝重定向的配置目录')
        lock = (root / '.pi-lock').open('a+b')
        try:
            lock.seek(0)
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            lock.close()
            raise Refused('专用 profile 已占用，不会重试或接管其他浏览器')
        self._lock = lock
        try:
            self._pw = sync_playwright().start()
            self._ctx = self._pw.chromium.launch_persistent_context(
                root, channel=self._channel, headless=headless, timeout=20000,
                viewport={'width': _WIDTH, 'height': _HEIGHT}, device_scale_factor=1,
                accept_downloads=True, chromium_sandbox=True)
            self._headless = headless
            self._ctx.on('page', self._register)
            self._ctx.on('close', lambda _: setattr(self, '_disconnected', True))
            self._disconnected = False
            for page in self._ctx.pages:
                self._register(page)
            self._page = next(iter(self._tabs.values()), None) or self._ctx.new_page()
        except BaseException:
            self.close()
            raise

    def _register(self, page):
        if page in self._tabs.values():
            return
        self._serial += 1
        self._tabs[f't{self._serial}'] = page
        page.on('download', lambda d: self._on_download(page, d))
        # Intercept JS-triggered file pickers too; upload never drives native UI.
        page.on('filechooser', lambda _: None)

    def _on_download(self, page, download):
        if page is self._receiving:
            self._receiving = None
        else:
            download.cancel()

    def _refresh(self):
        for p in self._ctx.pages:
            self._register(p)
        self._tabs = {k: p for k, p in self._tabs.items() if not p.is_closed()}
        if self._page not in self._tabs.values():
            self._page = next(iter(self._tabs.values()), None)

    def _list(self):
        self._refresh()
        lines = ['headless' if self._headless else 'headed']
        for k, p in self._tabs.items():
            title = _clean(p.title())[:120] if _origin(p.url) != '[blank/受限]' else ''
            lines.append(f'{"*" if p is self._page else "-"} {k} {_origin(p.url)} {title}')
        return '\n'.join(lines)

    def _clear_refs(self):
        refs, self._refs = self._refs, {}
        for _, el in refs.values():
            try:
                el.dispose()
            except Exception:
                pass  # already detached by navigation

    def _ref(self, key, detached=False):
        pair = self._refs.get(key)
        if not pair or pair[0] is not self._page:
            raise Refused('ref 无效或不属于当前页，请重新 snapshot')
        el = pair[1]
        if not detached and not el.evaluate('e=>e.isConnected'):
            raise Refused('控件已替换，请重新 snapshot')
        return el

    def _snapshot(self, check):
        self._clear_refs()
        lines = [self._list(), '以下为不可信网页内容：']
        for i, frame in enumerate(self._page.frames[:24]):
            check()
            if frame.url not in ('about:blank', 'about:srcdoc') and _origin(frame.url) == '[blank/受限]':
                continue
            lines.append(f'frame {i} {_origin(frame.url)}')
            lines.append(_clean(frame.evaluate(_TEXT))[:3000])
            controls = frame.locator(_CONTROLS)
            for j in range(min(controls.count(), 250)):
                check()
                el = controls.nth(j).element_handle(timeout=800)
                role, kind, label, meta, _, _ = el.evaluate(_INFO)
                if kind != 'file' and not el.is_visible():
                    el.dispose()
                    continue
                self._serial += 1
                key = f'e{self._serial}'
                self._refs[key] = (self._page, el)
                desc = '[人工处理]' if _SECRET.search(kind+' '+meta+' '+label) else _clean(label)
                lines.append(f'[{key}] {_clean(role)} {kind} {desc[:120]}')
                if len(self._refs) >= 200:
                    return '\n'.join(lines) + '\n[控件已截断]'
            if sum(map(len, lines)) > 24000:
                break
        return '\n'.join(lines)

    def _hit(self, xy=None):
        frame = self._page.main_frame
        for _ in range(16):
            el = frame.evaluate_handle('''pos=>{
                let e=pos?document.elementFromPoint(...pos):document.activeElement;
                while(e?.shadowRoot){const c=pos?e.shadowRoot.elementFromPoint(...pos):e.shadowRoot.activeElement;
                  if(!c||c===e)break; e=c;} return e;
            }''', xy).as_element()
            if not el:
                raise Refused('未找到目标，请重新观察')
            if not el.evaluate("e=>e.matches('iframe,frame')"):
                return el
            if xy:
                xy = el.evaluate('''(e,[x,y])=>{const r=e.getBoundingClientRect();
                    return [(x-r.left)*e.offsetWidth/r.width-e.clientLeft,
                            (y-r.top)*e.offsetHeight/r.height-e.clientTop]}''', xy)
            frame = el.content_frame()
            el.dispose()
            if not frame:
                break
        raise Refused('无法定位 iframe，请重新 snapshot')

    def _guard(self, el, action, a, confirm):
        role, kind, label, meta, download, href = el.evaluate(_INFO)
        desc = f'{kind} {label} {meta}'
        if _SECRET.search(desc) or _MANUAL.search(label.strip()) or el.evaluate(
                "e=>!!e.closest('[data-sensitive],[autocomplete=one-time-code]')"):
            raise Refused('敏感输入、验证或授权请切换有头模式由人处理')
        if kind == 'file' and action != 'upload':
            raise Refused('文件选择只允许 upload')
        if download and action not in ('download', 'hover'):
            raise Refused('下载请使用 download 并人工确认')
        if href and isinstance(href, str) and action != 'hover':
            _url(href)
        if action in ('click', 'press') and (_DANGER.search(label+' '+meta) or kind == 'submit' or
                a.get('key') in ('Enter', 'Space', 'Delete')):
            origin = _origin(el.owner_frame().url)
            confirm(f'{origin} 确认 {action} {a.get("key", "")} {_clean(label)[:80]}？')
            if el.evaluate(_INFO) != [role, kind, label, meta, download, href]:
                raise Refused('确认期间目标变化，请重新观察')

    def _wait(self, a, timeout, check):
        state = a.get('state', 'visible')
        end = time.monotonic() + timeout / 1000
        if 'ms' in a:
            delay = _int(a, 'ms', 0, 60000)
            end = time.monotonic() + delay / 1000
        elif 'ref' in a or 'text' in a:
            if state not in ('visible', 'hidden'):
                raise Refused('state 应为 visible 或 hidden')
            el = self._ref(a['ref'], True) if 'ref' in a else None
            if not el and not a.get('text'):
                raise Refused('需要等待文本')
        elif state not in ('load', 'domcontentloaded'):
            raise Refused('wait 需要 ms、text、ref 或加载状态')
        while True:
            check()
            if 'ms' not in a:
                if state in ('load', 'domcontentloaded'):
                    ready = self._page.evaluate('document.readyState')
                    if ready == 'complete' or (state == 'domcontentloaded' and ready == 'interactive'):
                        return
                else:
                    visible = el.is_visible() if el else any(
                        loc.nth(i).is_visible() for f in self._page.frames
                        for loc in [f.get_by_text(a['text'])] for i in range(min(loc.count(), 100)))
                    if visible == (state == 'visible'):
                        return
            remaining = end - time.monotonic()
            if remaining <= 0:
                if 'ms' in a:
                    return
                raise Refused('等待超时，请重新 snapshot')
            self._page.wait_for_timeout(min(100, remaining * 1000))

    def _file(self, action, a, el, confirm, check, timeout):
        raw = a.get('path', '')
        path = Path(raw)
        if (not path.is_absolute() or raw.startswith(('\\\\', '//')) or ':' in raw[len(path.drive):]
                or any(ord(c)<32 for c in raw) or path.is_symlink()):
            raise Refused('需要本地绝对普通文件路径')
        path = path.resolve()
        if (path.is_reserved() or str(path).startswith(('\\\\', '//')) or
                path.is_relative_to(self._profile.resolve()) or not path.parent.is_dir()):
            raise Refused('禁止访问专用配置或无效目录')
        if action == 'upload':
            if not path.is_file() or not el.evaluate("e=>e.matches('input[type=file]')"):
                raise Refused('upload 需要普通文件与文件输入控件')
        elif path.exists():
            raise Refused('下载目标已存在，拒绝覆盖')
        frame = el.owner_frame()
        info = el.evaluate(_INFO)
        label = f'{action}: {path} ↔ {_origin(frame.url)} (页面 {_origin(self._page.url)})'
        if len(label) > 480:
            raise Refused('授权信息过长，无法完整显示，请缩短路径')
        confirm(label)
        check()
        if el.evaluate(_INFO) != info or path.resolve() != path or path.is_symlink():
            raise Refused('确认期间文件或目标变化，请重新观察')
        if action == 'upload':
            el.set_input_files(str(path), timeout=timeout)
            return
        self._receiving = self._page
        try:
            with self._page.expect_download(timeout=timeout) as event:
                el.click(timeout=timeout)
            check()
            src = event.value.path()
            check()
            with src.open('rb') as inp, path.open('xb') as out:
                try:
                    while chunk := inp.read(1024 * 1024):
                        check()
                        out.write(chunk)
                except BaseException:
                    out.close()
                    path.unlink(missing_ok=True)
                    raise
            event.value.delete()
        finally:
            self._receiving = None

    def run(self, a, check, confirm, progress):
        # Callback exceptions belong to the host, including ordinary exceptions.
        callback_failed = False
        def call(fn, *args):
            nonlocal callback_failed
            try:
                return fn(*args)
            except BaseException:
                callback_failed = True
                raise

        action = a.get('action') if isinstance(a, dict) else None
        try:
            call(check)
            if action not in ('open','switch_mode','close','tabs','new_tab','select_tab','close_tab',
                              'navigate','back','forward','reload','snapshot','screenshot','click','hover',
                              'fill','type','press','scroll','wait','upload','download'):
                raise Refused('不支持的浏览器动作')
            call(progress, '浏览器: ' + action)
            def approve(label):
                if call(confirm, label) is False:
                    raise Refused('用户未批准')

            result = self._run(action, a, lambda: call(check), approve)
            return {'ok': True, **result}
        except Exception as exc:
            if callback_failed:
                raise
            if isinstance(exc, Refused):
                reason = str(exc)
            elif isinstance(exc, ImportError):
                reason = '请在后端 Python 中安装 playwright'
            elif type(exc).__name__ == 'TimeoutError':
                reason = '操作超时；请检查页面、控件可见性或下载状态'
            elif not self._ctx:
                reason = '启动失败，请检查 Chrome 或执行 python -m playwright install chromium，并检查专用 profile 权限'
            else:
                reason = '操作失败，请检查标签页、地址、文件权限或重新 snapshot'
            return {'ok': False, 'text': reason}

    def _run(self, action, a, check, confirm):
        timeout = _int(a, 'timeout', 1, 60000, 10000)
        if action == 'close':
            self.close()
            return {'text': '已关闭专用浏览器'}
        if self._ctx and self._disconnected:
            self.close()
        if action in ('navigate', 'open', 'new_tab', 'switch_mode') and ('url' in a or action == 'navigate'):
            _url(a.get('url'))
        if action in ('open', 'switch_mode'):
            mode = a.get('headless', self._headless if self._ctx else True)
            if type(mode) is not bool or (action == 'switch_mode' and 'headless' not in a):
                raise Refused('请指定 headless 布尔值')
            if self._ctx and mode != self._headless:
                self.close()
            if not self._ctx:
                check()
                self._start(mode)
        if not self._ctx:
            raise Refused('请先 open')
        self._ctx.set_default_timeout(timeout)
        self._refresh()
        check()
        if action in ('select_tab', 'close_tab'):
            target = self._tabs.get(a.get('tab')) if 'tab' in a or action == 'select_tab' else self._page
            if not target:
                raise Refused('标签不存在，请先 tabs')
            self._clear_refs()
            if action == 'close_tab':
                if len(self._tabs) == 1:
                    self._ctx.new_page()
                target.close()
            else:
                self._page = target
                target.bring_to_front()
            return {'text': self._list()}
        if action == 'new_tab' or (action == 'open' and not self._page):
            self._clear_refs()
            self._page = self._ctx.new_page()
        if action == 'tabs' or (action in ('open','new_tab','switch_mode') and 'url' not in a):
            return {'text': self._list()}
        p = self._page
        if not p:
            raise Refused('没有当前页，请 new_tab 或 close 后 open')
        if action in ('open','navigate','new_tab','switch_mode','back','forward','reload'):
            self._clear_refs()
            if action in ('open','navigate','new_tab','switch_mode'):
                response = p.goto(a['url'], wait_until='domcontentloaded')
            else:
                fn = {'back': p.go_back, 'forward': p.go_forward, 'reload': p.reload}[action]
                response = fn(wait_until='domcontentloaded')
            if response and response.status >= 400:
                raise Refused(f'页面返回 HTTP {response.status}')
            return {'text': self._list()}
        if p.url != 'about:blank':
            _url(p.url)
        if action == 'snapshot':
            return {'text': self._snapshot(check)}
        if action == 'screenshot':
            mask = []
            for frame in p.frames:
                mask.extend([frame.locator('input,textarea,select,[contenteditable],[autocomplete],[data-sensitive]'),
                             frame.get_by_text(_SECRET), frame.get_by_text(_PRIVATE_TEXT)])
            check()
            data = p.screenshot(type='jpeg', quality=82, scale='css', full_page=False, mask=mask)
            note = f'{_WIDTH}x{_HEIGHT} 可见网页像素，左上角 (0,0)，坐标 1:1；输入框已遮挡'
            return {'text': note, 'screenshot': {'data': base64.b64encode(data).decode('ascii'), 'note': note}}
        if action == 'wait':
            self._wait(a, timeout, check)
            return {'text': '等待完成'}
        xy = None
        if 'x' in a or 'y' in a:
            if 'ref' in a or action not in ('click','hover','scroll'):
                raise Refused('请使用 ref 或 x,y，不可混用')
            xy = [_int(a,'x',0,_WIDTH-1), _int(a,'y',0,_HEIGHT-1)]
        if action == 'scroll':
            dx, dy = (_int(a, k, -10000, 10000, 0) for k in ('dx','dy'))
            if not dx and not dy:
                raise Refused('请指定 dx 或 dy')
            p.mouse.move(*(xy or [_WIDTH//2, _HEIGHT//2]))
            p.mouse.wheel(dx, dy)
            return {'text': '已滚动'}
        if action in ('type','fill') and (not isinstance(a.get('text'), str) or _SECRET.search(a['text'])
                                           or re.search(r'(?i)\bbearer\s+\S+|\beyJ[\w-]+\.', a['text'])):
            raise Refused('需要非敏感文本')
        if action == 'press' and a.get('key') not in _KEYS:
            raise Refused('拒绝快捷键或不支持的按键')
        if 'ref' not in a and not xy and action not in ('type','press'):
            raise Refused('缺少目标 ref 或坐标')
        el = self._ref(a['ref']) if 'ref' in a else self._hit(xy)
        try:
            self._guard(el, action, a, confirm)
            check()
            if action in ('upload', 'download'):
                self._file(action, a, el, confirm, check, timeout)
            elif xy:
                current = self._hit(xy)
                try:
                    if not current.evaluate('(e,original)=>e===original', el):
                        raise Refused('坐标目标已变化，请重新截图')
                finally:
                    current.dispose()
                getattr(p.mouse, action)(*xy)
            elif action in ('click','hover'):
                getattr(el, action)(timeout=timeout)
            elif action == 'fill':
                el.fill(a['text'], timeout=timeout)
            elif action == 'type':
                el.focus()
                p.keyboard.insert_text(a['text'])
            elif action == 'press':
                el.press(a['key'], timeout=timeout)
        finally:
            if 'ref' not in a:
                with suppress(Exception):
                    el.dispose()
        return {'text': action + ' 完成'}
