import importlib.machinery
import importlib.util
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

HELPER = str(Path(__file__).resolve().parents[1] / 'helpers' / 'codex-account')
loader = importlib.machinery.SourceFileLoader('codex_account_helper', HELPER)
m = importlib.util.module_from_spec(importlib.util.spec_from_loader('codex_account_helper', loader))
loader.exec_module(m)


class ResumeStartupTests(unittest.TestCase):
    def test_resumed_cli_never_stops_on_the_update_screen(self):
        cmd = m.resume_command({'cwd': '/work/proj'}, 'tid', 'continue')
        self.assertIn('check_for_update_on_startup=false', cmd)
        self.assertEqual(cmd[-1], 'continue')

    def test_project_is_trusted_once_so_the_trust_question_never_takes_the_prompt(self):
        # Codex CLI 0.167 asks "Trust this folder?" in a project not yet trusted; the prompt was lost behind it
        home = tempfile.mkdtemp()
        with open(os.path.join(home, 'config.toml'), 'w') as f:
            f.write('model = "m"\n\n[projects."/work/other"]\ntrust_level = "trusted"\n')
        self.assertTrue(m.ensure_trusted('/work/proj', home))
        self.assertFalse(m.ensure_trusted('/work/proj', home))
        self.assertFalse(m.ensure_trusted('/work/other', home))
        with open(os.path.join(home, 'config.toml')) as f:
            text = f.read()
        self.assertTrue(text.startswith('model = "m"'))
        self.assertEqual(text.count('[projects."/work/proj"]\ntrust_level = "trusted"'), 1)


class FakeCodexPane:
    """A Codex CLI 0.180.0 input box: Enter in the same moment as the typed text is taken as part of a paste."""
    def __init__(self, rollout=None, enters_ignored=0):
        self.box, self.sent, self.settled, self.enters_ignored, self.rollout = '', [], True, enters_ignored, rollout

    def sleep(self, seconds):
        self.settled = self.settled or seconds >= 0.5

    def run(self, args, **kw):
        out = ''
        if args[1] == 'capture-pane':
            out = '› an earlier prompt\n\n• OK\n\n────\n› ' + (self.box or 'Ask Codex to do anything') + '\n────\n  model'
        elif args[-1] == 'Enter':
            if self.settled and self.enters_ignored <= 0 and self.box:
                self.sent.append(self.box)
                self.box = ''
                if self.rollout:
                    with open(self.rollout, 'a') as f:
                        f.write('{"type":"event_msg","payload":{"type":"task_started"}}\n')
            self.enters_ignored -= 1
        elif '-l' in args:
            self.box += args[-1]
            self.settled = False
        return types.SimpleNamespace(returncode=0, stdout=out, stderr='')


class PromptDeliveryTests(unittest.TestCase):
    """2026-12-29 17:16 and 17:18: the resumed CLI opened the thread but never sent the prompt it was started with."""
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.path = os.path.join(d.name, 'rollout.jsonl')
        Path(self.path).write_text('{"type":"event_msg","payload":{"type":"task_started"}}\n')  # an old turn
        self.offset = os.path.getsize(self.path)
        self.now = 0

    def deliver(self, pane, prompt='continue'):
        def sleep(seconds):
            self.now += seconds
            pane.sleep(seconds)
        with patch.object(m.subprocess, 'run', pane.run), patch.object(m.time, 'sleep', sleep), \
             patch.object(m.time, 'time', lambda: self.now):
            return m.ensure_prompt(self.path, self.offset, 'codex-continue:w', prompt)

    def test_a_prompt_the_cli_dropped_is_typed_once(self):
        pane = FakeCodexPane(self.path)
        self.assertTrue(self.deliver(pane))
        self.assertEqual(pane.sent, ['continue'])

    def test_a_prompt_that_went_through_is_not_sent_again(self):
        with open(self.path, 'a') as f:
            f.write('{"type":"event_msg","payload":{"type":"task_started"}}\n')
        pane = FakeCodexPane(self.path)
        self.assertTrue(self.deliver(pane))
        self.assertEqual((pane.sent, pane.box), ([], ''))

    def test_a_cli_that_never_takes_it_is_reported(self):
        pane = FakeCodexPane(self.path, enters_ignored=99)
        self.assertFalse(self.deliver(pane))


if __name__ == '__main__':
    unittest.main()
