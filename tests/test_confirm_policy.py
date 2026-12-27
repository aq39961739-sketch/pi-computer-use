"""Ordinary typing does not prompt; sensitive input and destructive keys still do."""
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import gui
from session import Session


class ConfirmPolicy(unittest.TestCase):
    def session(self):
        s = Session(gui)
        s.check = Mock()
        s.progress = Mock()
        s.confirm = Mock()
        return s

    def test_ordinary_typing_and_enter_without_prompt(self):
        for payload in ({'text': '今天天气怎么样', 'press_enter': True},
                        {'text': '点这里', 'press_enter': False}):
            s = self.session()
            s.begin_step('type', payload, '0')
            s.confirm.assert_not_called()

    def test_sensitive_type_still_prompts(self):
        s = self.session()
        s.begin_step('type', {'text': '删除这个文件', 'press_enter': True}, '0')
        s.confirm.assert_called_once()

    def test_newline_in_pasted_text_prompts(self):
        s = self.session()
        s.begin_step('type', {'text': '第一行\n第二行'}, '0')
        s.confirm.assert_called_once()

    def test_enter_does_not_prompt_but_destructive_keys_do(self):
        with patch.object(gui, 'check'), patch.object(gui, 'confirm') as confirm:
            gui.do_key({'keys': 'enter', 'delay_ms': 0})
            confirm.assert_not_called()
        with patch.object(gui, 'check'), patch.object(gui, 'confirm') as confirm:
            gui.do_key({'keys': ['ctrl+w'], 'delay_ms': 0})
            confirm.assert_called_once()


if __name__ == '__main__':
    unittest.main()
