"""Deterministic physical-input simulations. No hooks or desktop use."""
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
from control import Controller, Halt


class Idle(unittest.TestCase):
    def setUp(self):
        self.c = Controller()
        self.c.emit = Mock()
        self.c.active = 'desktop'
        self.c.state = 'running'
        self.c.watch = True
        self.c.end_turn = Mock()

    def test_new_activity_restarts_ten_seconds(self):
        c = self.c
        with patch('control.time.monotonic',return_value=100) as now:
            c.human('pause')
            self.assertEqual(c.idle_until,110)
            with self.assertRaises(Halt): c.check()
            now.return_value=109
            c.human('pause')
            self.assertEqual(c.idle_until,119)
            now.return_value=119
            self.assertTrue(c.finish_input())
        self.assertTrue(c.fresh)
        self.assertFalse(c.watch)
        self.assertFalse(c.cancel.is_set())
        c.end_turn.assert_called_once()

    def test_escape_during_countdown(self):
        c = self.c
        c.human('pause')
        with patch.object(c.changed,'wait',side_effect=lambda _:c.human('stop')):
            self.assertFalse(c.finish_input())
        self.assertTrue(c.escaped)
        self.assertEqual(c.state,'stopped')
        self.assertIsNone(c.idle_until)
        self.assertTrue(c.cancel.is_set())
        c.active=None
        c.control('end_turn')
        self.assertEqual(c.state,'idle')
        self.assertTrue(c.fresh)

    def test_manual_takeover_and_abort_never_auto_resume(self):
        for command in ('pause','cancel','stop'):
            c=Controller();c.watch=True;c.active='a';c.emit=Mock()
            c.human('pause')
            c.control(command,{'id':'a'})
            c.human('pause')
            self.assertFalse(c.finish_input())
            self.assertTrue(c.cancel.is_set())

    def test_esc_during_confirmation(self):
        self.c.waiting='approval'
        self.c.human('pause')
        self.assertFalse(self.c.cancel.is_set())
        self.c.human('stop')
        self.assertTrue(self.c.answer.is_set())
        self.assertFalse(self.c.finish_input())

    def test_explicit_resume_does_not_replay(self):
        self.c.human('pause')
        self.c.control('resume')
        self.assertTrue(self.c.finish_input())
        self.assertTrue(self.c.fresh)
