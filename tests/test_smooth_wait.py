"""Deterministic waits without desktop access, OCR workers or real sleeps."""
from contextlib import ExitStack
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import gui


class SmoothWait(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.now = 0.0
        stack.enter_context(patch.object(gui, 'time')).monotonic.side_effect = lambda: self.now
        self.sleep = stack.enter_context(patch.object(gui, 'sleep', side_effect=self.advance))
        self.check = stack.enter_context(patch.object(gui, 'check'))
        self.grab = stack.enter_context(patch.object(gui, 'grab_region', return_value=self.frame()))
        self.ocr = stack.enter_context(patch.object(gui, 'ocr_find', return_value=[]))
        self.stage = stack.enter_context(patch.object(gui.session, 'stage'))

    def advance(self, seconds):
        self.assertGreater(seconds, 0)
        self.now += seconds

    @staticmethod
    def frame(value=0):
        return Image.new('RGB', (32, 16), (value,) * 3), [10, 20], None

    def test_exact_crop_and_single_pixel_change(self):
        outside = self.frame()
        outside[0].putpixel((0, 0), (255, 0, 0))
        inside = self.frame()
        inside[0].putpixel((5, 5), (0, 0, 1))
        self.grab.side_effect = [self.frame(), outside, inside]
        self.ocr.side_effect = [[], ['hit']]
        result = gui.do_wait_for({'text': 'target', 'within': [15, 25, 4, 3]})
        self.assertEqual(result, {'wait_for': 'target', 'found': True, 'elapsed_ms': 300})
        self.assertEqual(self.ocr.call_count, 2)
        image, query, origin = self.ocr.call_args.args
        self.assertEqual((image.size, query, origin), ((4, 3), 'target', (15, 25)))
        self.stage.assert_not_called()

    def test_vanish_rechecks_returning_frame_and_new_wait(self):
        self.grab.side_effect = [self.frame(v) for v in (0, 0, 1, 0, 0)]
        self.ocr.side_effect = [['hit'], ['hit'], [], ['hit']]
        self.assertFalse(gui.do_wait_for({'text': 'x', 'vanish': True})['found'])
        self.assertTrue(gui.do_wait_for({'text': 'x'})['found'])
        self.assertEqual(self.ocr.call_count, 4)

    def test_slow_ocr_does_not_add_poll_delay(self):
        def recognize(*args):
            self.advance(.2)
            return []
        self.ocr.side_effect = recognize
        with self.assertRaises(TimeoutError):
            gui.do_wait_for({'text': 'x', 'timeout_ms': 230})
        self.assertEqual(self.grab.call_count, 2)
        self.assertAlmostEqual(self.now, .23)
        self.ocr.assert_called_once()

    def test_idle_resets_on_motion_and_confirms_at_stable_deadline(self):
        self.grab.side_effect = [self.frame(v) for v in (0, 255, 253, 253)]
        result = gui.do_wait_idle({'stable_ms': 175, 'interval_ms': 100, 'threshold': 2})
        self.assertEqual(result, {'waited_idle_ms': 275})
        self.assertEqual(self.grab.call_count, 4)

    def test_bounded_heartbeat_only_after_sampling(self):
        for wait in (gui.do_wait_for, gui.do_wait_idle):
            with self.subTest(wait=wait.__name__):
                self.now = 0
                beats = []
                self.stage.side_effect = lambda *args: beats.append((self.now, self.grab.call_count))
                with self.assertRaises(TimeoutError):
                    wait({'text': 'x', 'interval_ms': 125, 'timeout_ms': 3150, 'stable_ms': 5000})
                self.assertAlmostEqual(self.now, 3.15)
                self.assertEqual(beats, [(1, 9), (2, 17), (3, 25)])
                self.grab.reset_mock()
        self.ocr.assert_called_once()

    def test_long_poll_stays_responsive_without_repeating_ocr(self):
        with self.assertRaises(TimeoutError):
            gui.do_wait_for({'text': 'x', 'interval_ms': 30000, 'timeout_ms': 16500})
        self.assertAlmostEqual(self.now, 16.5)
        self.assertGreaterEqual(self.stage.call_count, 2)
        self.assertLessEqual(self.stage.call_count, self.grab.call_count)
        self.ocr.assert_called_once()

    def test_cancel_during_ocr_preempts_hit(self):
        def recognize(*args):
            self.check.side_effect = gui.Halt('cancelled')
            return ['hit']
        self.ocr.side_effect = recognize
        with self.assertRaises(gui.Halt):
            gui.do_wait_for({'text': 'x'})
        self.sleep.assert_not_called()

    def test_cancellation_during_capture_preempts_success(self):
        def capture(target):
            self.check.side_effect = gui.Halt('cancelled')
            return self.frame()
        self.grab.side_effect = capture
        for wait in (gui.do_wait_for, gui.do_wait_idle):
            self.check.side_effect = None
            with self.assertRaises(gui.Halt):
                wait({'text': 'x', 'vanish': True})
        self.sleep.assert_not_called()
        self.ocr.assert_not_called()
        self.stage.assert_not_called()
