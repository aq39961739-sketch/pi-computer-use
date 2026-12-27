"""Local OCR + real dispatcher with synthetic pixels, no desktop input."""
from pathlib import Path
import sys
import unittest
import threading
from unittest.mock import Mock, patch
from PIL import Image,ImageDraw,ImageFont
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
import gui
from control import Halt


class TestTitlePipeline(unittest.TestCase):
    def setUp(self):
        gui._title_slot = threading.Lock()

    def test_title_dispatch(self):
        im=Image.new('RGB',(2424,1472),'white')
        font=ImageFont.truetype('msyh.ttc',25)
        ImageDraw.Draw(im).text((124,936),'2026 最强本地小模型是谁？',font=font,fill='black')
        win=dict(hwnd=1,rect=(-12,44,2424,1472),pid=1,visible=True,minimized=False)
        def grab(args):
            x,y,w,h=args['region']
            return im.crop((x+12,y-44,x+12+w,y-44+h)),[x,y],None
        desktop=Mock()
        desktop.layout.return_value=((0,0,2400,1504),)
        desktop.hit.return_value=1
        with patch.object(gui,'user32') as user, patch.object(gui,'enum_windows',return_value=[win]), \
                patch.object(gui.vision,'desktop',desktop), patch.object(gui.session,'guard',1), \
                patch.object(gui,'grab_region',side_effect=grab), patch.object(gui,'overlay_show'), \
                patch.object(gui,'log_step'),patch.object(gui,'_click_at',return_value=(194,998)) as click, \
                patch.object(gui.session,'confirm',side_effect=AssertionError('unexpected approval')):
            user.GetForegroundWindow.return_value=1
            key=gui.vision.register(im,(-12,44),win,(1400,850))['frame_id']
            req=dict(steps=[dict(type='click',x=119,y=551,text='2026 最强',frame_id=key)],screenshot=False)
            result=gui.handle('act',req)
            self.assertTrue(result['ok'],result)
            click.assert_called_once()

    def test_hung_ocr_never_clicks(self):
        # A non-responsive helper process must be killed by the timeout and
        # must never dispatch a click.
        im=Image.new('RGB',(10,10))
        with patch.object(gui,'_click_at') as click:
            with patch.object(gui,'ocr_lines',side_effect=TimeoutError()), patch('subprocess.Popen.communicate',side_effect=TimeoutError()):
                with self.assertRaises((Halt,TimeoutError)):
                    gui.title_lines(im,(0,0),timeout=.06)
            click.assert_not_called()
