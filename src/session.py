"""Connect the single-threaded desktop/Playwright APIs to the cancellable service."""
import base64
import io
import time
from control import controller as ctl, Halt


def encode(img, quality=82):
    buf = io.BytesIO()
    img.convert('RGB').save(buf, 'JPEG', quality=max(10,min(95,int(quality))))
    return base64.b64encode(buf.getvalue()).decode('ascii')


class Session:
    def __init__(self, gui):
        self.g = gui
        self.monitor = self.browser = None
        self.guard = None
        self.presenting = False
        self.action_log = None
        self.last_stage = None
        self.last_preview = 0
        self.preview = False
        self.intent = ''
        self.count = 0

    def present(self, message):
        # Keep the same visual surface through model/tool round trips. No input
        # hooks or background captures are needed during these gaps.
        if ctl.active and not ctl.cancel.is_set():
            self.presenting = self.g.overlay_show(cfg_override={'intent':message})

    def end_turn(self):
        if self.presenting:
            self.g.overlay_hide()
            self.presenting = False

    def check(self):
        ctl.check()
        if self.guard and self.g.user32.GetForegroundWindow() != self.guard:
            raise Halt('前台窗口已变化，停止派发。请重新观察，不要重复上一步。')

    def sensitive(self, label):
        words = list(self.g.load_settings().get('confirmText', [])) + self.g.DEFAULT_SETTINGS['confirmText'] + [
            'delete','send','submit','pay','purchase','remove','confirm','checkout','publish','transfer',
            '确定','确认','转账','发布','保存','授权','允许','同意','清除','注销','执行','安装','签署']
        return any(word and word.casefold() in label.casefold() for word in words)

    def confirm(self, label):
        self.check()
        hwnd = self.g.user32.GetForegroundWindow()
        target = next((w for w in self.g.enum_windows() if w['hwnd'] == hwnd), None)
        if not target:
            raise Halt('无法识别目标窗口')
        # The Pi prompt may take focus. Never send input to the prompt itself.
        self.stage('confirm','等待你在 Pi 中确认，尚未点击')
        ctl.confirm(f'{label}\n目标：{target["title"][:100]} · HWND {hwnd}')
        ctl.check()
        current = next((w for w in self.g.enum_windows() if w['hwnd'] == hwnd), None)
        if not current or any(current[k] != target[k] for k in ('pid','rect','title')):
            raise Halt('授权期间目标窗口改变，请重新观察')
        if self.g.user32.GetForegroundWindow() != hwnd and not self.g.focus_window(hwnd):
            raise Halt('授权后无法恢复目标焦点')
        self.check()

    def stage(self, code, message):
        self.last_stage = code
        if self.action_log is not None:
            self.g.log_step(self.action_log,{'kind':'stage','stage':code,
                            'elapsed_ms':round((time.monotonic()-self.started)*1000)})
        if ctl.active:
            ctl.check()
            ctl.emit(event='progress',stage=code,message=message)

    def progress(self, message, step=None):
        ctl.check()
        if not ctl.active:
            return
        ctl.emit(event='progress', message=message, step=step)
        if ctl.watch:
            self.present(self.intent or message)

    def preview_frame(self, label):
        if not self.preview or time.monotonic() - self.last_preview < .35:
            return
        ctl.check()
        try:
            img = self.g.grab_region({'focus':False, 'window':self.window})[0]
            img.thumbnail((640,400))
            image = encode(img,60)
            ctl.check()
            ctl.emit(event='progress',message='步骤完成',step=label,image=image)
            self.last_preview = time.monotonic()
        except Exception:
            pass  # preview failure must not turn a completed input into a retry

    def begin_step(self, kind, payload, label):
        self.check()
        self.count += 1
        if self.count > 500:
            raise Halt('超过批次上限 500 步')
        names = {'click':'点击目标','click_text':'定位文字','click_ref':'点击控件','fill_ref':'填写控件','type':'输入文字','key':'按键','move':'移动指针','scroll':'滚动','drag':'拖动','wait':'等待','wait_idle':'等待画面稳定','wait_for':'等待文字','window':'操作窗口','scroll_to':'定位列表项'}
        self.last_stage = None
        self.progress('检查点击位置' if kind == 'click' else names.get(kind,kind),label)
        if kind == 'click':
            if self.g.vision.title_click(payload):
                # Validate the actual text in cached pixels; _map checks live pixels
                # again after any prompt, before dispatch. Never trust intent alone.
                self.stage('title_ocr','正在核对标题文字，尚未点击')
                name = self.g.vision.title_at(payload)
                if self.sensitive(name) or self.sensitive(payload['text']):
                    self.confirm('点击：'+name)
            else:
                self.confirm(f'坐标点击 ({payload.get("x")}, {payload.get("y")}) · {payload.get("frame_id","屏幕")}，请核实目标')
            self.stage('verify_frame','核对窗口和局部画面')
        elif kind in ('click_ref','fill_ref'):
            entry = self.g.vision.refs.get(payload.get('ref'))
            if not entry:
                raise Halt('引用失效，请重新观察')
            _, ctrl, (role, name, _, _) = entry
            if ctrl.IsPassword:
                raise Halt('密码框需要用户接管')
            if not name or self.sensitive(name) or kind == 'fill_ref':
                self.confirm(f'{names[kind]}：{role} · {name[:120] or payload.get("ref")}')
        elif kind in ('drag','clipboard'):
            self.confirm(f'{kind}: {payload.get("action", "")}')
        elif kind == 'type' and self.sensitive(payload.get('text')):
            self.confirm('输入包含敏感词，可能提交、发送或修改重要内容')
        elif kind == 'type' and any(c in str(payload.get('text')) for c in '\r\n'):
            self.confirm('输入包含换行，可能提交或发送')
        elif kind == 'window' and payload.get('action') == 'close':
            self.confirm('关闭窗口 '+str(payload.get('target')))

    def execute(self, command, a):
        ctl.check()
        if ctl.fresh:
            self.g.vision.frames.clear()
            self.g.vision.refs.clear()
            if self.browser:
                self.browser._clear_refs()
        a = dict(a)
        self.intent = str(a.get('intent',''))[:80]
        self.preview = bool(a.get('preview'))
        self.window = a.get('window')
        self.count = 0
        if command == 'launch':
            import os
            import subprocess
            from pathlib import Path
            if a.get('app') == 'browser':
                from browser import _url
                url = _url(a.get('url'))
                if not url.lower().startswith('https://') or '"' in url:
                    raise ValueError('默认浏览器只支持有效的 HTTPS 网址')
                self.progress('正在打开默认浏览器')
                self.presenting = self.g.overlay_show(cfg_override={'intent':'正在打开默认浏览器'},wait_visible=True)
                ctl.check()
                os.startfile(url)
                return {'ok':True,'text':'已交给 Windows 默认浏览器。核对窗口和页面后操作。'}
            if a.get('app') != 'notepad':
                raise ValueError('Unsupported application')
            self.progress('正在打开记事本')
            self.presenting = self.g.overlay_show(cfg_override={'intent':'正在打开记事本'},wait_visible=True)
            ctl.check()
            exe = Path(os.environ['SystemRoot']) / 'System32' / 'notepad.exe'
            subprocess.Popen([str(exe)])
            return {'ok':True,'text':'已请求打开记事本。请用 computer_window 定位窗口，再观察是否为空。'}
        if command in ('observe','screenshot','ocr','zoom','act'):
            self.present(self.intent or ('正在操作' if command == 'act' else '正在查看画面'))
        elif command == 'browser':
            self.end_turn()
            if not self.browser:
                from browser import Browser
                self.browser = Browser()
            r = self.browser.run(a,ctl.check,ctl.confirm,self.progress)
            if r.get('ok') and a.get('action') in ('open','switch_mode') and a.get('headless') is False:
                ctl.control('pause')
            elif self.preview and r.get('ok') and a.get('action') not in ('close','screenshot','switch_mode'):
                ctl.check()
                shot = self.browser.run({'action':'screenshot'},ctl.check,ctl.confirm,lambda _:None)
                if shot.get('screenshot'):
                    ctl.emit(event='progress',message='浏览器预览',image=shot['screenshot']['data'])
            return r
        if command == 'act':
            self.action_log = None
            self.last_stage = 'request'
            ctl.emit(event='progress',stage='request',message='准备桌面操作')
            from interrupt import Monitor
            if not self.monitor:
                monitor = Monitor(ctl.human)
                monitor.start()
                self.monitor = monitor
            ctl.watch = True
            ctl.emit(event='progress',stage='input_monitor',message='已启用接管监听')
            if self.window:
                w = self.g.resolve_window(self.window)
                if not w or not self.g.focus_window(w['hwnd']):
                    raise Halt('无法聚焦指定窗口')
                self.window = a['window'] = str(w['hwnd'])
            self.guard = self.g.user32.GetForegroundWindow()
            if not self.guard:
                raise Halt('没有前台窗口')
            ctl.emit(event='progress',stage='guard',message='已确认操作窗口')
        if command in ('screenshot','observe'):
            a.setdefault('focus',False)
            r = {'ok':True}
            if command == 'observe':
                try:
                    r.update(self.g.vision.elements(a))
                except Exception as exc:
                    r['uia_error'] = str(exc)
            ctl.check()
            r['screenshot'] = self.g.capture(a)
            return r
        if command == 'zoom':
            return {'ok':True,'screenshot':self.g.vision.zoom(a)}
        if command not in ('act','info','ocr','window','log','ping'):
            # only desktop commands reach here
            raise ValueError('unknown command')
        if command == 'window':
            a['action'] = 'list'
        return self.g.handle(command,a)

    def cleanup(self):
        self.action_log = None
        self.guard = None
        if self.monitor:
            self.monitor.stop()
            self.monitor = None
        if ctl.cancel.is_set() or ctl.closed:
            self.end_turn()
        elif self.presenting:
            self.present('正在查看结果…')

    def close(self):
        if self.monitor:
            self.monitor.stop()
        if self.browser:
            self.browser.close()
        self.g.overlay_stop()
