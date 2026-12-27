"""Run with python -B -m unittest discover -s tests -p test_browser.py."""
import base64
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import re
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from browser import Browser


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        self.send_response(200)
        if self.path == '/file':
            self.send_header('Content-Disposition', 'attachment; filename="result.txt"')
            self.end_headers()
            self.wfile.write(b'local test')
            return
        self.send_header('Content-Type', 'text/html; charset=utf-8')
        self.end_headers()
        if self.path == '/frame':
            self.wfile.write(b'<button onclick="this.innerText=123">Inside</button>')
            return
        self.wfile.write(b'''<title>Local</title><body style="height:2400px">
        <button style="position:absolute;left:10px;top:10px" onclick="this.innerText=456">Hit</button>
        <div style="margin-top:70px">token=SecretValue</div>
        <input aria-label="Search"><input type=password value="PrivateValue">
        <button>Delete</button><button>Authorize</button>
        <input type=file hidden><a href="/file" download>Get</a>
        <iframe src="/frame"></iframe>''')


class Stop(BaseException):
    pass


class BrowserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.url = f'http://127.0.0.1:{cls.server.server_port}/?token=DontEcho'

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.b = Browser()
        self.b._profile = self.root / 'profile'
        self.b._channel = os.getenv('PI_TEST_CHROME_CHANNEL') or self.b._channel  # always headless, disposable profile
        self.addCleanup(self.b.close)
        self.labels = []
        self.progress = []

    def act(self, action, ok=True, check=lambda: None, confirm=None, **args):
        r = self.b.run(dict(action=action, **args), check, confirm or self.labels.append, self.progress.append)
        self.assertEqual(r['ok'], ok, r['text'])
        self.assertIsInstance(r['text'], str)
        return r

    def snap(self):
        self.act('open', url=self.url)
        self.act('wait', text='Inside')
        self.text = self.act('snapshot')['text']
        for secret in ['PrivateValue', 'SecretValue', 'DontEcho']:
            self.assertNotIn(secret, self.text)

    def ref(self, label):
        m = re.search(r'\[(e\d+)\].*' + label, self.text)
        self.assertTrue(m, self.text)
        return m[1]

    def test_controls(self):
        self.snap()
        self.act('fill', ref=self.ref('Search'), text='a')
        self.act('press', key='End')
        self.act('type', text='b')
        self.assertEqual(self.b._page.locator('input').first.input_value(), 'ab')
        self.act('hover', ref=self.ref('Inside'))
        self.act('click', ref=self.ref('Inside'))
        self.act('wait', text='123')
        self.act('click', x=20, y=18)
        self.act('wait', text='456')
        self.act('wait', text='absent', state='hidden')
        self.act('wait', text='absent', timeout=100, ok=False)
        self.act('scroll', dy=100)
        shot = self.act('screenshot')['screenshot']
        self.assertTrue(base64.b64decode(shot['data']).startswith(b'\xff\xd8'))
        self.assertIn('1280x800', shot['note'])
        self.assertIn('screenshot', self.progress[-1])

    def test_lock_redaction_and_interrupt(self):
        self.snap()
        other = Browser()
        other._profile = self.b._profile
        other._channel = None
        self.addCleanup(other.close)
        result = other.run({'action': 'open'}, lambda: None, self.labels.append, self.progress.append)
        self.assertFalse(result['ok'])
        self.assertIn('占用', result['text'])
        self.b._page.locator('input').first.fill('SecretValue')
        self.assertNotIn('SecretValue', self.act('snapshot')['text'])
        count = 0
        def interrupt():
            nonlocal count
            count += 1
            if count == 3:
                raise Stop()
        with self.assertRaises(Stop):
            self.act('screenshot', check=interrupt)
        self.assertEqual(count, 3)
        self.act('wait', ms=20)
        self.act('wait', state='load')
        self.act('click', ref='e9999', ok=False)

    def test_tabs_and_persistence(self):
        self.snap()
        self.b._page.evaluate("localStorage.setItem('persist','yes')")
        second = self.act('new_tab', url=self.url)['text']
        tab = re.search(r'\* (t\d+)', second)[1]
        self.act('select_tab', tab='t1')
        self.act('click', ref=self.ref('Inside'), ok=False)
        self.act('navigate', url=self.url+'2')
        for action in ['back','forward','reload','tabs']:
            self.act(action)
        self.act('close_tab', tab=tab)
        self.act('switch_mode', headless=True)
        self.act('close')
        self.act('open', url=self.url)
        self.assertEqual(self.b._page.evaluate("localStorage.getItem('persist')"), 'yes')

    def test_files_and_safety(self):
        def deny(*_):
            raise Stop()
        for url in ['file:///test', 'chrome://settings', 'javascript:alert(1)', 'https://a:b@localhost/']:
            self.act('open', url=url, ok=False)
        self.snap()
        self.act('fill', ref=self.ref('password'), text='test', ok=False)
        self.act('click', ref=self.ref('Authorize'), ok=False)
        self.act('click', ref=self.ref('file'), ok=False)
        self.act('click', ref=self.ref('Get'), ok=False)
        self.act('press', key='Control+L', ok=False)
        self.act('click', x=-1, y=0, ok=False)
        with self.assertRaises(Stop):
            self.act('screenshot', check=deny)
        with self.assertRaises(Stop):
            self.act('click', ref=self.ref('Delete'), confirm=deny)
        source = self.root / 'in.txt'
        source.write_text('local')
        target = self.root / 'out.txt'
        for action, label, path in [('upload','file',source),('download','Get',target)]:
            with self.assertRaises(Stop):
                self.act(action, ref=self.ref(label), path=str(path), confirm=deny)
            self.assertFalse(target.exists())
            self.act(action, ref=self.ref(label), path=str(path))
        self.assertEqual(len(self.labels), 2)
        self.assertEqual(target.read_bytes(), b'local test')
        self.act('download', ref=self.ref('Get'), path=str(target), ok=False)
        self.assertEqual(self.b._page.locator('[type=file]').evaluate('e=>e.files.length'), 1)


if __name__ == '__main__':
    unittest.main()
