"""Headless tests: no Tk root, window APIs, screenshot or input simulation."""
import base64
import io
import json
import queue
import sys
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import panel


def picture(fmt='PNG', size=(8, 4)):
    stream = io.BytesIO()
    Image.new('RGB', size, '#123456').save(stream, fmt)
    return base64.b64encode(stream.getvalue()).decode('ascii')


class ProtocolTests(unittest.TestCase):
    def test_lines(self):
        inbox = queue.Queue()
        stream = io.BytesIO(('oops\n[]\n{"state":[]}\n{"state":"unknown"}\n'
                             '{"state":"running","intent":"整理文件","step":3}\n').encode())
        panel.read_pipe(stream, inbox)
        self.assertEqual(inbox.get_nowait(), {'state': 'running', 'intent': '整理文件'})
        self.assertEqual(inbox.get_nowait(), {'state': 'exit'})
        self.assertTrue(inbox.empty())

    def test_long_line_and_exit(self):
        inbox = queue.Queue()
        with patch.object(panel, 'MAX_LINE', 30):
            panel.read_pipe(io.BytesIO(b'x'*160 + b'\n{"state":"exit"}\n{"state":"idle"}'), inbox)
        self.assertEqual(inbox.get_nowait(), {'state': 'exit'})
        self.assertTrue(inbox.empty())

    def test_private_ingress(self):
        private = threading.Event()
        private.set()
        inbox = queue.Queue()
        line = json.dumps({'state': 'running', 'image': picture()}).encode()
        panel.read_pipe(io.BytesIO(line), inbox, private)
        event = inbox.get_nowait()
        self.assertNotIn('image', event)
        model = panel.Model(state='paused')
        model.apply(event)
        self.assertEqual(model.state, 'paused')

    def test_decode(self):
        for fmt in ('JPEG', 'PNG'):
            self.assertEqual(panel.thumbnail(picture(fmt, (1600, 800))).size, (800, 400))
        for data in ('bad!', 'eA==', picture('GIF'), 'data:image/png;base64,' + picture()):
            self.assertIsNone(panel.thumbnail(data))

    def test_progress(self):
        self.assertEqual(panel.progress('第 2 / 5 步'), .4)
        self.assertEqual(panel.progress('7/6'), 1)
        self.assertIsNone(panel.progress('3/0'))
        self.assertIsNone(panel.progress('读取'))


class ModelTests(unittest.TestCase):
    def setUp(self):
        self.model = panel.Model()
        self.event = dict(state='running', intent='检查文件', image=picture(), step='1/3')
        self.model.apply(self.event)

    def test_takeover(self):
        m = self.model
        self.assertEqual(m.control('takeover'), {'control': 'pause'})
        with patch.object(panel, 'thumbnail', side_effect=AssertionError):
            m.apply(dict(self.event, state='paused'))
            m.apply(self.event)
            m.apply(dict(self.event, state='confirming'))
            self.assertEqual(m.title, '手动接管')
            m.seek(-1)
            self.assertIsNone(m.current)
            self.assertEqual(len(m.frames), 1)
            self.assertEqual(m.control('resume'), {'control': 'resume'})
            self.assertIsNone(m.current)
        m.apply(self.event)
        self.assertEqual(len(m.frames), 2)
        self.assertFalse(m.takeover)

    def test_external_pause_and_controls(self):
        m = self.model
        m.apply({'state': 'paused'})
        self.assertIsNone(m.current)
        m.apply({'state': 'confirming', 'message': '请确认'})
        self.assertEqual(m.message, '请确认')
        self.assertEqual(m.intent, '检查文件')
        self.assertEqual(m.control('pause'), {'control': 'pause'})
        self.assertEqual(m.control('stop'), {'control': 'stop'})
        m.apply(self.event)
        self.assertIsNone(m.current)
        m.apply({'state': 'stopped'})
        self.assertIsNone(m.control('resume'))
        self.assertEqual(m.control('close'), {'control': 'close'})

    def test_replay_and_bounds(self):
        m = self.model
        first = m.current
        m.apply(self.event)
        m.seek(-1)
        m.apply(self.event)
        self.assertIs(m.current, first)
        for i in range(100):
            m.apply(dict(self.event, step=str(i)))
        self.assertEqual(len(m.frames), panel.LIMIT)
        self.assertEqual(len(m.history), 80)
        self.assertIs(m.current, m.frames[0])
        for _ in range(panel.LIMIT):
            m.seek(1)
        self.assertIsNone(m.selected)
        self.assertIs(m.current, m.frames[-1])

    def test_clear_preserves_privacy(self):
        m = self.model
        m.control('takeover')
        m.apply({'state': 'clear'})
        self.assertFalse(m.frames or m.history or m.intent or m.step or m.message)
        m.apply(self.event)
        self.assertTrue(m.locked)
        self.assertIsNone(m.current)
        self.assertIsNone(m.control('clear'))


if __name__ == '__main__':
    unittest.main()
