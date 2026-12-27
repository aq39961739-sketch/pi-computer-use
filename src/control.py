"""Single desktop owner. Reader stays responsive while the UI thread is busy."""
import json
import queue
import secrets
import sys
import threading
import time
import math


class Halt(BaseException):
    """Never swallowed by retries, optional steps or nested loops."""


class Controller:
    def __init__(self):
        self.lock = threading.RLock()
        self.changed = threading.Condition(self.lock)
        self.idle_until = None
        self.idle_seconds = 10
        self.escaped = False
        self.stop_reason = None
        self.jobs = queue.Queue()
        self.active = None
        self.state = 'idle'
        self.waiting = None
        self.approved = False
        self.answer = threading.Event()
        self.cancel = threading.Event()
        self.watch = False
        self.fresh = False
        self.closed = False
        self.end_turn = lambda: None
        self.last = None

    def emit(self, **msg):
        with self.lock:
            print(json.dumps(dict(id=self.active, **msg), ensure_ascii=True), flush=True)

    def human(self, action):
        with self.lock:
            if not self.watch or not self.active:
                return
            if action == 'stop':
                self.escaped = True
                self.control('stop')
            elif self.idle_until is not None:
                self.idle_until = time.monotonic() + self.idle_seconds
            elif not self.waiting and not self.cancel.is_set():
                # Unwind the input stack first, releasing held keys/buttons. Keep
                # the monitor alive but dispatch no further actions or captures.
                self.idle_until = time.monotonic() + self.idle_seconds
                self.stop_reason = 'physical_input'
                self.state = 'paused'
                self.cancel.set()
                self.emit(event='state',state='paused',temporary=True,message='检测到人工操作，暂停 10 秒；Esc 取消')
                self.end_turn()

    def finish_input(self):
        with self.changed:
            while self.idle_until is not None and not self.closed:
                remaining = self.idle_until - time.monotonic()
                if remaining <= 0:
                    self.idle_until = None
                    self.cancel.clear()
                    self.state = 'idle'
                    self.fresh = True
                    self.watch = False
                    return True
                self.emit(event='state',state='paused',temporary=True,
                          message=f'暂停中 · 静置 {math.ceil(remaining)} 秒后重新观察 · Esc 取消')
                self.changed.wait(min(remaining,1))
            self.watch = False
            return False

    def control(self, action, req=None):
        with self.lock:
            if action == 'end_turn':
                self.end_turn()
                if self.escaped and not self.active:
                    self.escaped = False
                    self.state = 'idle'
                    self.fresh = True
                    self.emit(event='state',state='idle',message='已取消本轮操作')
                return
            if action == 'answer':
                if req and self.waiting and req.get('id') == self.active and req.get('token') == self.waiting:
                    self.waiting = None
                    self.approved = req.get('allow') is True
                    self.answer.set()
                return
            if action == 'resume':
                if self.idle_until is not None:
                    self.idle_until = 0
                    self.changed.notify_all()
                elif not self.active:
                    self.state = 'idle'
                    self.fresh = True
                    self.emit(event='state', state='idle', message='已交还控制权，请重新观察')
                else:
                    self.emit(event='state', state=self.state, message='正在中断，请稍后再继续')
                return
            if action not in ('pause', 'stop', 'cancel'):
                return
            if action == 'cancel' and (not req or req.get('id') != self.active):
                return
            self.idle_until = None
            self.stop_reason = 'escape' if self.escaped else action
            self.changed.notify_all()
            self.cancel.set()
            self.answer.set()
            self.state = 'stopped' if action == 'stop' or self.state == 'stopped' else 'paused'
            self.emit(event='state', state=self.state, escaped=self.escaped,
                      message='Esc 已取消本轮操作，不会恢复' if self.escaped else '已停止派发新动作，当前操作结果待核实')
            self.end_turn()

    def check(self):
        if self.closed or self.cancel.is_set() or self.state in ('paused', 'stopped'):
            raise Halt('human_stop: 已中断；不重放任何步骤。用户交还控制后请重新观察。')

    def sleep(self, seconds):
        self.cancel.wait(max(0, min(30, seconds)))
        self.check()

    def confirm(self, label):
        with self.lock:
            self.check()
            if not self.active:
                raise Halt('此操作只可由交互式 Pi 授权')
            if len(str(label)) > 500:
                raise Halt('确认文字过长，为避免截断目标，拒绝此次动作')
            self.answer.clear()
            self.approved = False
            self.waiting = secrets.token_hex(16)
            self.emit(event='confirm', message=str(label)[:500], token=self.waiting)
        self.answer.wait(120)
        with self.lock:
            self.waiting = None
            self.check()
            if not self.approved:
                raise Halt('用户未批准此操作，已终止批次。不要自动重试。')
            self.approved = False

    def receive(self, req):
        if req.get('control'):
            self.control(req['control'], req)
            return
        with self.lock:
            if self.active or not req.get('id'):
                raise ValueError('one request at a time, id required')
            self.active = req['id']
            self.last = None
            self.stop_reason = None
            self.cancel.clear()
            self.jobs.put(req)

    def reader(self):
        try:
            for line in sys.stdin:
                req = json.loads(line)
                if req.get('command') in ('shutdown', 'exit'):
                    break
                self.receive(req)
        finally:
            with self.changed:
                self.closed = True
                self.cancel.set()
                self.answer.set()
                self.changed.notify_all()
            self.jobs.put(None)

    def run(self, handler, cleanup):
        threading.Thread(target=self.reader, daemon=True).start()
        while (req := self.jobs.get()) is not None:
            try:
                self.check()
                cmd, args = req['command'], req.get('args') or {}
                if self.fresh and (cmd in ('act','zoom','launch') or (cmd == 'browser' and args.get('action') not in ('snapshot', 'close'))):
                    raise Halt('先重新观察：computer_observe 或 browser observe')
                with self.lock:
                    self.check()
                    self.state = 'running'
                result = handler(cmd, args)
                self.check()
                if result.get('ok') and (cmd in ('observe', 'screenshot') or (cmd == 'browser' and args.get('action') == 'snapshot')):
                    self.fresh = False
            except Halt as e:
                result = {'ok': False, 'error': str(e), 'last_completed': self.last, 'interrupted': True}
            except Exception as e:
                result = {'ok': False, 'error': str(e)}
            finally:
                if self.finish_input():
                    result = {'ok':True,'reobserve':True,'batch_complete':False,'last_completed':self.last,
                              'text':'人工暂停结束。先用 computer_observe 核对当前目标和最后一步，再继续原任务未完成部分；不重复写入。目标不明确时询问用户。'}
                cleanup()
            with self.lock:
                if self.cancel.is_set():
                    result = {'ok': False, 'error': 'human_stop: 操作已中断，请核实最后一步', 'last_completed': self.last, 'escaped':self.escaped}
                if self.state == 'running':
                    self.state = 'idle'
                self.waiting = None
                self.emit(event='result', state=self.state, result=result)
                self.active = None


controller = Controller()
