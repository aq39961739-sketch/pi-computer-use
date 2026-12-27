"""Exercise real Windows handles without showing any pixels or sending input."""
import ctypes
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import time
import unittest
from unittest.mock import Mock, patch

SRC = Path(__file__).resolve().parents[1] / 'src'

CHILD = '''
import overlay as o
commit = o.LayeredImageWindow.commit
def transparent(self, *a, **kw):
    return commit(self,0,-32000,-32000)
o.LayeredImageWindow.commit = transparent
app = o.Overlay()
print(app.frame_win.hwnd,flush=True)
app.run()
'''


class Rendering(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location('overlay', SRC / 'overlay.py')
        cls.o = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.o)

    def test_patch_matches_full_dib(self):
        o = self.o
        win = o.LayeredImageWindow(608, 54)
        self.addCleanup(win.destroy)
        colors = ((34, 211, 238), (167, 139, 250))
        o.PillArt._shell.cache_clear()
        for label in ('Test', 'W' * 50):
            art = o.PillArt(label, *colors)
            win.set_image(art.base)
            for phase in (.25, .75, .17):
                dot = art.render_dot(phase)
                self.assertEqual(dot.size, (28, 28))
                win.set_patch(dot, *art.dot_pos)
                actual = ctypes.string_at(win.bits, win.w * win.h * 4)
                self.assertEqual(actual, o.to_premul_bgra(art.render(phase)))
        self.assertEqual(o.PillArt._shell.cache_info().hits, 1)

    def test_idle_motion_and_status(self):
        o = self.o
        with patch.object(o, 'user32') as user, patch.object(o.Overlay, '_stdin_loop'), \
             patch.object(o, 'LayeredImageWindow', side_effect=lambda w,h: Mock(w=w,h=h)), \
             patch.object(o.time, 'time', return_value=100) as clock:
            user.GetSystemMetrics.side_effect = [800, 600]
            ui = o.Overlay()
            ui.start(5000, dict(border=False, intent='First'))
            clock.return_value += 1
            ui.tick()
            idle = ui._frame_ns()
            ui.tick()
            ui.cursor_win.commit.assert_called_once()
            ui.pill_win.set_image.assert_called_once()
            ui.cursor_xy.x += 15
            ui.tick()
            self.assertLess(ui._frame_ns(), idle)
            self.assertEqual(ui.cursor_win.commit.call_count, 2)
            clock.return_value += .3
            self.assertEqual(ui._frame_ns(), idle)
            ui._intent('Second')
            clock.return_value += .07
            ui.tick()
            self.assertIsNotNone(ui.pill_blend)
            clock.return_value += .1
            ui.tick()
            self.assertIsNone(ui.pill_previous)
            self.assertIs(ui.pill_win.set_image.call_args.args[0], ui.pill_art.base)
            ui.stop()
            clock.return_value += .1
            ui.tick()
            self.assertLess(ui.cursor_win.commit.call_args.args[0], 255)


class NativeOverlay(unittest.TestCase):
    def test_responsive_and_abort(self):
        user = ctypes.windll.user32
        with subprocess.Popen([sys.executable,'-B','-u','-c',CHILD],
                              cwd=Path(__file__).resolve().parents[1]/'src',
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as child:
            try:
                hwnd = ctypes.c_void_p(int(child.stdout.readline()))
                def send(cmd):
                    child.stdin.write(json.dumps({'cmd':cmd,'ms':30000,'cfg':{'intent':'Test'}})+'\n')
                    child.stdin.flush()
                send('show')
                deadline = time.monotonic()+6.5
                while time.monotonic()<deadline:
                    time.sleep(.25)
                    self.assertIsNone(child.poll())
                    self.assertTrue(user.SendMessageTimeoutW(hwnd,0,0,0,2,1500,None))
                self.assertTrue(user.IsWindowVisible(hwnd))
                self.assertFalse(user.IsHungAppWindow(hwnd))
                send('abort')
                self.assertEqual(child.wait(timeout=2),0)
                self.assertFalse(user.IsWindow(hwnd))
            finally:
                if child.poll() is None:
                    child.stdin.close()
                    child.wait(timeout=3)
