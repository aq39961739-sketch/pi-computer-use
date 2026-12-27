"""Windows physical input monitor. Never consumes input or forwards key data."""

import ctypes as ct
from ctypes import wintypes as wt
import logging
import threading

_MOUSE, _KEYBOARD = 14, 13
_PROC = getattr(ct, 'WINFUNCTYPE', ct.CFUNCTYPE)(ct.c_ssize_t, ct.c_int, ct.c_size_t, ct.c_ssize_t)
_CTRL = {0x11, 0xA2, 0xA3}
_ALT = {0x12, 0xA4, 0xA5}


class _Keyboard(ct.Structure):
    _fields_ = [('vk', wt.DWORD), ('scan', wt.DWORD), ('flags', wt.DWORD),
                ('time', wt.DWORD), ('extra', ct.c_size_t)]


class _Mouse(ct.Structure):
    _fields_ = [('point', wt.POINT), ('data', wt.DWORD), ('flags', wt.DWORD),
                ('time', wt.DWORD), ('extra', ct.c_size_t)]


def _action(modifiers, kind, msg, event):
    if kind == _MOUSE:
        return None if event.flags & 0x03 else 'pause'  # injected / lower IL
    if event.flags & 0x12:  # LLKHF_INJECTED | LLKHF_LOWER_IL_INJECTED
        return None
    if msg in (0x101, 0x105):  # WM_KEYUP / WM_SYSKEYUP
        modifiers.discard(event.vk)
        return None
    if msg not in (0x100, 0x104):
        return None
    if event.vk in _CTRL or event.vk in _ALT:
        modifiers.add(event.vk)
    if event.vk == 0x1B:  # Esc is always terminal, even during an idle countdown.
        return 'stop'
    return 'pause'


def _api():
    u = ct.WinDLL('user32', use_last_error=True)
    k = ct.WinDLL('kernel32', use_last_error=True)
    k.GetModuleHandleW.argtypes = [wt.LPCWSTR]
    k.GetModuleHandleW.restype = wt.HMODULE
    u.SetWindowsHookExW.argtypes = [ct.c_int, _PROC, wt.HMODULE, wt.DWORD]
    u.SetWindowsHookExW.restype = wt.HANDLE
    u.UnhookWindowsHookEx.argtypes = [wt.HANDLE]
    u.CallNextHookEx.argtypes = [wt.HANDLE, ct.c_int, ct.c_size_t, ct.c_ssize_t]
    u.CallNextHookEx.restype = ct.c_ssize_t
    u.PeekMessageW.argtypes = [ct.POINTER(wt.MSG), wt.HWND, wt.UINT, wt.UINT, wt.UINT]
    u.MsgWaitForMultipleObjectsEx.argtypes = [wt.DWORD, ct.POINTER(wt.HANDLE), wt.DWORD,
                                             wt.DWORD, wt.DWORD]
    u.MsgWaitForMultipleObjectsEx.restype = wt.DWORD
    return u, k.GetModuleHandleW(None)


class Monitor:
    """start waits for both hooks; stop waits for cleanup. Keep callbacks short."""

    def __init__(self, callback):
        self._callback = callback
        self._lock = threading.Lock()
        self._thread = None
        self._closing = threading.Event()
        self._ready = threading.Event()

    def start(self):
        with self._lock:
            if self._thread and self._thread.is_alive():
                if self._closing.is_set():
                    raise RuntimeError('Monitor is stopping')
                return
            self._ready.clear()
            self._closing.clear()
            self._error = None
            self._thread = threading.Thread(target=self._run, name='input-hooks', daemon=True)
            self._thread.start()
            self._ready.wait()
            if self._error:
                self._thread.join()
                raise self._error

    def stop(self):
        with self._lock:
            thread = self._thread
            if not thread:
                return
            self._closing.set()
        if thread is not threading.current_thread():
            thread.join()

    def _run(self):
        hooks, procs, modifiers = [], [], set()
        pending = None

        def make_proc(kind, structure):
            @_PROC
            def proc(code, msg, addr):
                nonlocal pending
                if code == 0 and not self._closing.is_set():
                    event = structure.from_address(addr)
                    action = _action(modifiers, kind, msg, event)
                    if action and pending != 'stop':
                        pending = action
                return api.CallNextHookEx(None, code, msg, addr)
            return proc

        try:
            api, module = _api()
            msg = wt.MSG()
            api.PeekMessageW(ct.byref(msg), None, 0, 0, 0)  # create thread queue
            for kind, structure in ((_KEYBOARD, _Keyboard), (_MOUSE, _Mouse)):
                procs.append(make_proc(kind, structure))  # pin until unhooked
                handle = api.SetWindowsHookExW(kind, procs[-1], module, 0)
                if not handle:
                    raise ct.WinError(ct.get_last_error())
                hooks.append(handle)
            self._ready.set()
            while not self._closing.is_set():
                # Bound shutdown latency even with no input or a failed wakeup post.
                if api.MsgWaitForMultipleObjectsEx(0, None, 40, 0x04FF, 4) == 0xFFFFFFFF:
                    raise ct.WinError(ct.get_last_error())
                if api.PeekMessageW(ct.byref(msg), None, 0, 0, 1) and msg.message == 0x12:
                    break
                # Dispatch outside the native hook, coalescing bursts of movement.
                if pending and not self._closing.is_set():
                    action, pending = pending, None
                    try:
                        self._callback(action)
                    except Exception:
                        logging.exception('Input monitor callback failed')
        except Exception as exc:
            if self._ready.is_set():
                logging.exception('Input monitor exited')
            else:
                self._error = exc
        finally:
            for handle in reversed(hooks):
                if not api.UnhookWindowsHookEx(handle):
                    logging.error('Cannot remove input hook: %s', ct.get_last_error())
            self._ready.set()
