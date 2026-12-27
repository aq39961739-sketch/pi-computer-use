"""One disposable, read-only WinRT process; never queue desktop actions here."""
import atexit
import base64
import io
import json
from pathlib import Path
import subprocess
import sys
import threading
import time

from control import Halt


class OCRService:
    def __init__(self, idle=15):
        self.idle = idle
        self.lock = threading.Lock()
        self.proc = self.timer = None

    def _discard(self):
        proc, self.proc = self.proc, None
        if proc is not None:
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=1)
            proc.stdin.close()
            proc.stdout.close()

    def close(self):
        with self.lock:
            if self.timer:
                self.timer.cancel()
                self.timer = None
            self._discard()

    def _expire(self):
        with self.lock:
            if self.timer is threading.current_thread():
                self.timer = None
                self._discard()

    @staticmethod
    def _exchange(proc, payload, done, reply):
        try:
            proc.stdin.write(payload)
            proc.stdin.flush()
            reply.append(json.loads(proc.stdout.readline()))
        except (OSError, ValueError):
            pass
        finally:
            done.set()

    def read(self, img, origin, timeout, check):
        if not self.lock.acquire(blocking=False):
            raise Halt('OCR 正忙，未派发动作')
        try:
            if self.timer:
                self.timer.cancel()
                self.timer = None
            check()
            deadline = time.monotonic() + timeout
            if self.proc is None or self.proc.poll() is not None:
                self._discard()
                self.proc = subprocess.Popen(
                    [sys.executable, '-X', 'utf8', str(Path(__file__).with_name('ocr_worker.py')), '--serve'],
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                    creationflags=subprocess.CREATE_NO_WINDOW)
            buf = io.BytesIO()
            img.save(buf, 'PNG', compress_level=1)
            payload = json.dumps({'png': base64.b64encode(buf.getbuffer()).decode('ascii'),
                                  'origin': list(origin)}).encode('ascii') + b'\n'
            done, reply = threading.Event(), []
            threading.Thread(target=self._exchange, args=(self.proc, payload, done, reply), daemon=True).start()
            while True:
                check()
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise Halt('OCR 超时，未派发动作')
                if done.wait(min(.04, remaining)):
                    break
            check()
            if not reply or not isinstance(reply[0], dict) or reply[0].get('ok') is not True or not isinstance(reply[0].get('lines'), list):
                raise Halt('OCR 失败，未派发动作')
            self.timer = threading.Timer(self.idle, self._expire)
            self.timer.daemon = True
            self.timer.start()
            return reply[0]['lines']
        except BaseException:
            self._discard()
            raise
        finally:
            self.lock.release()


service = OCRService()
atexit.register(service.close)
