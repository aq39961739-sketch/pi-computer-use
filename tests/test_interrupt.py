"""No desktop, real hooks, input, screenshots or Tk windows."""

import ctypes as ct
import importlib.util
from pathlib import Path
import sys
import threading
import unittest
from unittest.mock import Mock, call, patch

SRC = Path(__file__).resolve().parents[1] / 'src'


def load(name):
    spec = importlib.util.spec_from_file_location(name, SRC / (name + '.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


i = load('interrupt')


class InputTest(unittest.TestCase):
    def setUp(self):
        self.mods = set()

    def key(self, vk, msg=0x100, flags=0):
        return i._action(self.mods, i._KEYBOARD, msg, i._Keyboard(vk=vk, flags=flags))

    def test_physical_and_injected(self):
        for msg in (0x200, 0x201, 0x20A):
            for flags in (0, 1, 2, 3):
                result = i._action(self.mods, i._MOUSE, msg, i._Mouse(flags=flags))
                self.assertEqual(result, None if flags else 'pause')
        self.assertEqual(self.key(65), 'pause')
        self.assertEqual(self.key(27), 'stop')
        for flags in (2, 16, 18):
            self.assertIsNone(self.key(27, flags=flags))

    def test_chord_only_physical(self):
        self.key(0xA2, flags=16)
        self.key(0xA5, 0x104)
        self.assertEqual(self.key(27, 0x104), 'stop')
        self.key(0xA2)
        self.key(0xA5, 0x105, flags=16)
        self.assertEqual(self.key(27, 0x104), 'stop')
        self.assertIsNone(self.key(0xA5, 0x105))
        self.assertEqual(self.key(27), 'stop')

    def test_thread_chain_restart_and_cleanup(self):
        api = Mock()
        api.PeekMessageW.return_value = 0
        api.CallNextHookEx.return_value = 42
        api.SetWindowsHookExW.side_effect = [11, 12, 13, 14]
        ready = threading.Event()
        received = []

        def callback(action):
            received.append((action, threading.get_ident()))
            ready.set()

        def pump(*args):
            if not ready.is_set():
                proc = api.SetWindowsHookExW.call_args.args[1]
                event = i._Mouse()
                self.assertEqual(proc(-1, 0, 0), 42)
                self.assertEqual(proc(0, 0x200, ct.addressof(event)), 42)
            else:
                monitor._closing.wait(0.01)
            return 0

        api.MsgWaitForMultipleObjectsEx.side_effect = pump
        monitor = i.Monitor(callback)
        with patch.object(i, '_api', return_value=(api, 1)):
            for _ in range(2):
                ready.clear()
                try:
                    monitor.start()
                    monitor.start()
                    self.assertTrue(ready.wait(2))
                finally:
                    monitor.stop()
                    monitor.stop()
                self.assertFalse(monitor._thread.is_alive())
        self.assertEqual([a for a, _ in received], ['pause', 'pause'])
        self.assertTrue(all(t != threading.get_ident() for _, t in received))
        self.assertEqual(api.UnhookWindowsHookEx.call_args_list, [call(n) for n in (12, 11, 14, 13)])

    def test_partial_install(self):
        api = Mock()
        api.SetWindowsHookExW.side_effect = [11, 0]
        with patch.object(i, '_api', return_value=(api, 1)), \
             patch.object(ct, 'get_last_error', return_value=5, create=True), \
             patch.object(ct, 'WinError', return_value=OSError('failed'), create=True):
            with self.assertRaises(OSError):
                i.Monitor(Mock()).start()
        api.UnhookWindowsHookEx.assert_called_once_with(11)


class OverlayTest(unittest.TestCase):
    def test_protocol(self):
        with patch.object(ct, 'windll', Mock(), create=True), patch.object(sys, 'stdin', Mock()):
            o = load('overlay')
        o.user32.GetSystemMetrics.side_effect = [320, 240]
        with patch.object(o, 'LayeredImageWindow', side_effect=lambda w, h: Mock(w=w, h=h)), \
             patch.object(o.Overlay, '_stdin_loop'), patch.object(o.time, 'time', return_value=100) as clock:
            ui = o.Overlay()
            ui.inbox.put(dict(cmd='show', cfg=dict(border=False, intent='start', target=[20, 20, 60, 30], click=[40, 40])))
            self.assertTrue(ui.tick())
            self.assertEqual(ui.sig[-1], 'start')
            self.assertEqual(ui.target, (20, 20, 60, 30))
            self.assertEqual(ui.ripple[:2], (40, 40))
            self.assertEqual(ui.cursor_win.set_image.call_args.args[0].getpixel((48, 48))[3], 0)
            ui.inbox.put(dict(cmd='intent', text='next'))
            ui.inbox.put(dict(cmd='click', x=100, y=80))
            ui.inbox.put(dict(cmd='target', rect=None))
            ui.tick()
            self.assertEqual(ui.sig[-1], 'next')
            self.assertIsNone(ui.target)
            self.assertEqual(ui.ripple_win.commit.call_args.args[1:], (52, 32))
            clock.return_value += 1
            ui.tick()
            self.assertIsNone(ui.ripple)
            ui.inbox.put(dict(cmd='hide'))
            ui.tick()
            clock.return_value += 1
            ui.tick()
            self.assertFalse(ui.visible)
            ui.inbox.put(dict(cmd='quit'))
            self.assertFalse(ui.tick())


if __name__ == '__main__':
    unittest.main()
