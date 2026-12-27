import io
import json
import os
import queue
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from contextlib import redirect_stdout

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'src'))
from control import Controller, Halt
import gui
from PIL import Image


class Protocol(unittest.TestCase):
    def test_cancel_while_waiting(self):
        c = Controller()
        c.active = 'batch'
        done = threading.Event()
        def run():
            try:
                c.sleep(30)
            except Halt:
                done.set()
        with redirect_stdout(io.StringIO()):
            t = threading.Thread(target=run)
            t.start()
            c.control('cancel',{'id':'old'})
            self.assertFalse(c.cancel.is_set())
            c.control('cancel',{'id':'batch'})
            self.assertTrue(done.wait(.5))
            t.join()
            self.assertEqual(c.state,'paused')

    def test_confirmation_is_single_use_and_bound_to_request(self):
        c = Controller()
        c.active = 'one'
        events = queue.Queue()
        c.emit = lambda **kw:events.put(kw)
        def worker():
            c.confirm('first')
            try:
                c.confirm('second')
            except Halt:
                events.put('refused')
        t = threading.Thread(target=worker,daemon=True)
        t.start()
        first = events.get(timeout=1)
        c.control('answer',dict(id='old',token=first['token'],allow=True))
        self.assertFalse(c.answer.is_set())
        c.control('answer',dict(id='one',token=first['token'],allow=True))
        second = events.get(timeout=1)
        c.control('answer',dict(id='one',token=first['token'],allow=True))
        self.assertFalse(c.answer.is_set())
        c.control('answer',dict(id='one',token=second['token'],allow=False))
        self.assertEqual(events.get(timeout=1),'refused')
        t.join()

    def test_real_daemon_state_and_resume_gate(self):
        with subprocess.Popen([sys.executable,'-X','utf8',str(ROOT/'src/gui.py'),'--serve'],stdin=subprocess.PIPE,stdout=subprocess.PIPE,text=True,encoding='utf8') as p:
            def send(**msg):
                p.stdin.write(json.dumps(msg)+'\n');p.stdin.flush()
                return json.loads(p.stdout.readline())
            try:
                self.assertTrue(send(command='ping',id='one')['result']['pong'])
                self.assertEqual(send(control='pause')['state'],'paused')
                self.assertFalse(send(command='ping',id='two')['result']['ok'])
                self.assertEqual(send(control='resume')['state'],'idle')
                self.assertIn('重新观察',send(command='act',id='three')['result']['error'])
                self.assertEqual(send(control='stop')['state'],'stopped')
            finally:
                p.stdin.close(); p.wait(timeout=5)
                self.assertEqual(p.returncode,0)


class Desktop(unittest.TestCase):
    def setUp(self):
        for k in ['log_step','overlay_show','progress']:
            m=patch.object(gui,k);m.start();self.addCleanup(m.stop)
        gui.session.guard = None
        gui.session.preview = False
        gui.ctl.last = None

    def run_steps(self, steps, **kw):
        return gui.cmd_act(dict({'steps':steps,'screenshot':False},**kw))

    def test_nested_key_arrays_cannot_self_approve(self):
        steps=[dict(type='loop',items=['A','B'],steps=[dict(type='if',condition={},then=[dict(type='key',keys=['ctrl+w','alt+f4'],confirmed=True)])])]
        with patch.object(gui,'grab_region',return_value=(None,None,None)),patch.object(gui,'_eval_condition',return_value=True),patch.object(gui,'confirm',side_effect=Halt('denied')) as approval,patch.object(gui,'load_pyautogui') as pg:
            r=self.run_steps(steps,continue_on_error=True)
            self.assertFalse(r['ok']); approval.assert_called_once(); pg.return_value.press.assert_not_called()

    def test_multiple_destructive_steps_do_not_replay(self):
        with patch.object(gui,'confirm') as approval,patch.object(gui,'load_pyautogui') as pg:
            r=self.run_steps([dict(type='repeat',count=2,steps=[dict(type='key',keys=['ctrl+w','alt+f4'])])])
            self.assertTrue(r['ok'],r);self.assertEqual(approval.call_count,4);self.assertEqual(pg.return_value.press.call_count,4)

    def test_failure_attaches_frame_no_write_retry(self):
        send=Mock(side_effect=ValueError('unknown outcome'))
        with patch.dict(gui.ACTIONS,{'type':send}),patch.object(gui,'capture',return_value={'data':'jpeg'}):
            r=self.run_steps([dict(type='type',text='x')],screenshot=True,retries={'*':4})
            self.assertFalse(r['ok']);self.assertEqual(r['screenshot']['data'],'jpeg');send.assert_called_once()

    def test_verified_title_confirmation_boundary(self):
        p={'frame_id':'f_test','x':32,'y':16,'text':'Zword 0.2.5'}
        with patch.object(gui.session,'confirm') as ask, patch.object(gui.vision,'title_at',return_value='Zword0.2.5') as title:
            gui.session.begin_step('click',p,'1/1')
            ask.assert_not_called()
            title.return_value='删除 Zword0.2.5'
            gui.session.begin_step('click',p,'1/1')
            ask.assert_called_once()
            gui.session.begin_step('click',dict(p,text=''),'1/1')
            self.assertEqual(ask.call_count,2)

    def test_default_browser_visible_launch(self):
        with patch('os.startfile') as launch:
            gui.session.execute('launch',{'app':'browser','url':'https://www.bilibili.com/'})
            launch.assert_called_once_with('https://www.bilibili.com/')
            with self.assertRaises(Exception):
                gui.session.execute('launch',{'app':'browser','url':'file:///test'})
            launch.assert_called_once()
        gui.session.presenting=False

    def test_stale_foreground(self):
        gui.session.guard=-1
        try:
            with self.assertRaises(Halt):gui.check()
        finally:gui.session.guard=None

    def test_synthetic_image_roundtrip(self):
        img=Image.new('RGB',(400,200),'white')
        with patch.object(gui,'grab_region',return_value=(img,[0,0],None)):
            shot=gui.capture({'max_dim':200})
            self.assertEqual(shot['scale_x'],2);self.assertIsNone(shot['path'])
            z=gui.session.execute('zoom',dict(frame_id=shot['frame_id'],region=[10,10,50,30],factor=2))
            self.assertEqual(z['screenshot']['mimeType'],'image/png')

if __name__=='__main__': unittest.main()
