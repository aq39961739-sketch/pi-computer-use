import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
import overlay
from control import controller as ctl
from session import Session


class Continuity(unittest.TestCase):
    def test_tool_gaps_and_pause(self):
        gui = Mock()
        gui.overlay_show.return_value = True
        s = Session(gui)
        with patch.object(ctl,'active','fixture'), patch.object(ctl,'end_turn',s.end_turn), patch.object(ctl,'emit'), patch.object(ctl,'state','running'):
            try:
                s.present('第一步')
                s.cleanup()
                s.present('第二步')
                s.cleanup()
                gui.overlay_hide.assert_not_called()
                ctl.control('end_turn')
                gui.overlay_hide.assert_called_once()
                s.present('新任务')
                ctl.control('pause')
                s.cleanup()
                self.assertEqual(gui.overlay_hide.call_count,2)
            finally:
                ctl.cancel.clear()
                ctl.answer.clear()

    def test_static_frame_and_pill_reuse(self):
        def window(w,h):
            return Mock(w=w,h=h)
        with patch.object(overlay,'LayeredImageWindow',side_effect=window), patch.object(overlay.Overlay,'_stdin_loop'), patch.object(overlay.user32,'GetSystemMetrics',side_effect=[400,240]):
            o=overlay.Overlay()
            o.start(5000,{'intent':'点击','cursor':False})
            pill=o.pill_win
            o.fade_dir=0
            o.alpha=1
            o.tick()
            o.start(5000,{'intent':'接下来是一个完全不同长度的说明','target':[30,30,32,32],'cursor':False})
            o.tick()
            o.tick()
            self.assertIs(o.pill_win,pill)
            pill.destroy.assert_not_called()
            self.assertEqual(o.frame_win.commit.call_count,1)
            self.assertEqual(o.frame_win.set_image.call_count,1)
            o._hide_all()
            o.target_win.hide.assert_called_once()
