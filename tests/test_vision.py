"""No gui import, native calls, real input, screenshots or sleeps."""
import base64
from io import BytesIO
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from vision import Vision


def control(name, children=()):
    c = Mock(Name=name, AutomationId=name, IsPassword=False, ControlTypeName='EditControl',
             IsEnabled=True, IsOffscreen=False)
    c.BoundingRectangle = SimpleNamespace(left=-60, top=10, right=-20, bottom=30)
    c.GetChildren.return_value = children
    c.GetValuePattern.return_value.IsReadOnly = False
    return c


class Cancel(BaseException):
    pass


class VisionTests(unittest.TestCase):
    def setUp(self):
        self.t = 0
        self.gui = g = Mock()
        self.desktop = d = Mock()
        self.win = dict(hwnd=12, pid=13, rect=[-100, -20, 200, 100], focused=True,
                        visible=True, minimized=False, title='Editor')
        g.enum_windows.return_value = [self.win]
        g.resolve_window.return_value = self.win
        g.sleep.side_effect = self.advance
        g._click_at.return_value = (-40, 20)
        d.layout.return_value = ((-100, -20, 100, 100, 144, 144), (0, 0, 100, 100, 96, 96))
        d.hit.return_value = 12
        self.child = control('input')
        d.root.return_value = control('editor', [self.child])
        self.live = Image.new('RGB', (200, 100))
        g.grab_region.side_effect = self.grab
        self.v = Vision(g, desktop=d, clock=lambda: self.t)
        self.dispatch = Mock(return_value={})
        self.frame = self.v.register(self.live.copy(), [-100, -20], self.win, (80, 41))['frame_id']

    def advance(self, seconds):
        self.t += seconds

    def grab(self, args):
        self.assertFalse(args['focus'])
        x, y, w, h = args['region'] or self.win['rect']
        return self.live.crop((x+100, y+20, x+100+w, y+20+h)), [x, y], None

    def click(self, **overrides):
        p = dict(frame_id=self.frame, x=20, y=20)
        p.update(overrides)
        return self.v.run('click', p, self.dispatch)

    def test_mixed_dpi_drag_negative_origin_and_independent_axes(self):
        p = dict(frame_id=self.frame, from_x=10, from_y=20, to_x=79, to_y=40)
        self.v.run('drag', p, self.dispatch)
        self.dispatch.assert_called_once_with(dict(from_x=-75, from_y=28, to_x=97, to_y=77))
        self.assertEqual(p['from_x'], 10)
        self.assertEqual(self.desktop.hit.call_count, 2)

    def test_local_title_allows_rotating_banner_not_changed_target(self):
        v = self.v
        self.gui.session.guard = 12
        self.gui.title_lines.return_value = [dict(x=-80,y=20,w=100,h=25,text='Zword0.2.5：纯 Rust')]
        payload=dict(frame_id=self.frame,x=20,y=20,text='Zword 0.2.5')
        self.assertEqual(v.title_at(payload),'Zword0.2.5：纯 Rust')
        self.live.paste('white',(0,0,200,25))
        self.click(text='Zword 0.2.5')
        self.live.paste('white',(40,40,60,60))
        with self.assertRaisesRegex(RuntimeError,'changed'):
            self.click(text='Zword 0.2.5')
        self.dispatch.assert_called_once()
        with self.assertRaisesRegex(RuntimeError,'not verified'):
            v.title_at(dict(payload,text='other video'))
        with self.assertRaisesRegex(RuntimeError,'not verified'):
            v.title_at(dict(payload,x=70))

    def test_region_no_window(self):
        key = self.v.register(self.live.crop((20, 30, 60, 50)), [-80, 10], None, (20, 10))['frame_id']
        self.v.run('scroll', dict(frame_id=key, x=2, y=1), self.dispatch)
        self.dispatch.assert_called_once_with(dict(x=-76, y=12))

    def test_bad_coordinates_and_monitor_gap(self):
        for p in (dict(x=-1), dict(y=41), dict(x=80), dict(x=None), dict(x=60, y=0),
                  dict(x=float('nan')), dict(frame_id='other')):
            with self.subTest(p=p), self.assertRaises(RuntimeError):
                self.click(**p)
        self.dispatch.assert_not_called()

    def test_expiration_and_cache_limit(self):
        for _ in range(12):
            self.v.register(self.live.copy(), [-100, -20], self.win, (80, 41))
        with self.assertRaisesRegex(RuntimeError, 'expired'):
            self.click()
        self.advance(30)
        with self.assertRaisesRegex(RuntimeError, 'expired'):
            self.click(frame_id=next(iter(self.v.frames)))
        self.dispatch.assert_not_called()

    def test_moved_reused_minimized_or_occluded(self):
        for delta in (dict(pid=42), dict(rect=[0, 0, 200, 100]), dict(minimized=True), dict(visible=False)):
            self.gui.enum_windows.return_value = [{**self.win, **delta}]
            with self.assertRaisesRegex(RuntimeError, 'window'):
                self.click()
        self.gui.enum_windows.return_value = [self.win]
        self.desktop.hit.return_value = 333
        with self.assertRaisesRegex(RuntimeError, 'occluded'):
            self.click()
        self.desktop.layout.return_value = ()
        with self.assertRaisesRegex(RuntimeError, 'DPI'):
            self.click()
        self.dispatch.assert_not_called()

    def test_local_and_global_change(self):
        self.live.paste('red', (45, 43, 55, 53))
        with self.assertRaisesRegex(RuntimeError, 'target changed'):
            self.click()
        self.live.paste('white', (150, 0, 200, 100))
        with self.assertRaisesRegex(RuntimeError, 'frame changed'):
            self.click()
        self.dispatch.assert_not_called()

    def test_zoom_in_memory_mapping_and_inherited_expiry(self):
        self.advance(29)
        z = self.v.zoom(dict(frame_id=self.frame, region=[10, 10, 20, 20], factor=3))
        self.assertNotIn('path', z)
        self.assertEqual(z['mimeType'], 'image/png')
        with Image.open(BytesIO(base64.b64decode(z['data'], validate=True))) as img:
            self.assertEqual((img.format, img.size), ('PNG', (60, 60)))
        self.assertEqual(z['origin'], [-75, 4])
        self.gui.grab_region.assert_not_called()
        self.click(frame_id=z['frame_id'], x=30, y=30)
        self.dispatch.assert_called_once_with(dict(x=-50, y=29))
        self.advance(1)
        with self.assertRaisesRegex(RuntimeError, 'expired'):
            self.click(frame_id=z['frame_id'])

    def test_invalid_zoom(self):
        for region in ([0, 0, 0, 10], [79, 30, 2, 2], [-2, 0, 1, 1]):
            with self.assertRaises(RuntimeError):
                self.v.zoom(dict(frame_id=self.frame, region=region))

    def ref(self):
        root, child = self.v.elements({})['elements']
        self.assertEqual(child['parent'], root['ref'])
        return child['ref']

    def test_tree_click_and_fill(self):
        self.assertTrue(self.v.elements({'limit': 1})['truncated'])
        ref = self.ref()
        self.v.run('click_ref', {'ref': ref}, self.v.click_ref)
        self.gui._click_at.assert_called_once_with(-40, 20, 'left', 1, 90, None)
        result = self.v.fill_ref(dict(ref=ref, text='abc'))
        self.child.GetValuePattern.return_value.SetValue.assert_called_once_with('abc')
        self.assertNotIn('abc', str(result))

    def test_ref_stale_occluded_or_readonly(self):
        ref = self.ref()
        pattern = self.child.GetValuePattern.return_value
        pattern.IsReadOnly = True
        with self.assertRaisesRegex(RuntimeError, 'writable'):
            self.v.fill_ref(dict(ref=ref, text='abc'))
        pattern.SetValue.assert_not_called()
        self.desktop.hit.return_value = 55
        with self.assertRaisesRegex(RuntimeError, 'occluded'):
            self.v.click_ref(dict(ref=ref))
        self.child.Name = 'different'
        with self.assertRaisesRegex(RuntimeError, 'element changed'):
            self.v.click_ref(dict(ref=ref))
        self.advance(31)
        with self.assertRaisesRegex(RuntimeError, 'expired'):
            self.v.click_ref(dict(ref=ref))
        self.gui._click_at.assert_not_called()

    def test_expect_poll_and_change(self):
        self.gui.ocr_lines.side_effect = [[{'text': 'busy'}], [{'text': 'SAVE D'}]]
        self.dispatch.side_effect = lambda p: self.live.paste('white', (0, 0, 10, 10))
        result = self.click(expect={'window': 'Editor', 'text': 'Saved', 'not_text': 'busy',
                                    'changed': True, 'region': [-100, -20, 20, 20]})
        self.assertTrue(result['verified'])
        self.assertGreater(self.t, 0)
        self.dispatch.assert_called_once_with({'x': -50, 'y': 28})

    def test_invalid_expect_before_action_and_timeout_no_replay(self):
        with self.assertRaisesRegex(RuntimeError, 'invalid'):
            self.click(expect={'unknown': True})
        self.dispatch.assert_not_called()
        with self.assertRaisesRegex(RuntimeError, 'timed out'):
            self.click(expect={'changed': True, 'timeout_ms': 200})
        self.dispatch.assert_called_once()
        self.assertAlmostEqual(self.t, .2)

    def test_bad_expect_region_rejected_before_dispatch(self):
        with self.assertRaisesRegex(RuntimeError, 'outside virtual screen'):
            self.click(expect={'text': 'example', 'region': [0, 0, 99999999, 20]})
        self.dispatch.assert_not_called()
        self.gui.grab_region.assert_not_called()

    def test_cancel_during_verification_never_replays(self):
        self.gui.sleep.side_effect = Cancel
        with self.assertRaises(Cancel):
            self.click(expect={'window': 'Not yet visible'})
        self.dispatch.assert_called_once()

    def test_cancellation_propagates(self):
        self.gui.check.side_effect = Cancel
        with self.assertRaises(Cancel):
            self.click()
        with self.assertRaises(Cancel):
            self.v.elements({})
        self.dispatch.assert_not_called()


if __name__ == '__main__':
    unittest.main()
