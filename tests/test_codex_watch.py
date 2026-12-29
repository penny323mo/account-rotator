import json
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'daemon'))
from quota import QuotaError
import isolation  # noqa: F401  (no real Codex/agy helpers in tests)
from codex_watch import WatchIO
from service import Service
from test_service import row

TID = '01a0aa3c-1e93-79e1-89ea-c83e3001e106'


class FakeWatchIO:
    def __init__(self):
        self.state = {'last': 'task_started', 'message': None, 'path': '/x/rollout.jsonl'}
        self.alive, self.busy, self.released = True, True, []

    def rollout(self, thread):
        return self.state['path']

    def turn(self, path, start=0):
        if start >= self.state.get('size', 0) + 1 and self.state.get('stale'):
            return None, None  # nothing written since the resume started
        return self.state['last'], self.state['message']

    def size(self, path):
        return self.state.get('size', 0) + 1

    def cli_alive(self, thread):
        return self.alive

    def cli_busy(self, target):
        return self.busy

    def release(self, target):
        self.released.append(target)
        self.alive = False

    def last_output(self, thread):
        return self.state.get('latest'), None


class CodexWatchTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.io = FakeWatchIO()
        self.notes = []
        self.s = self.service()

    def service(self):
        profiles = Mock(list=Mock(return_value={'A': {}}), active=Mock(return_value='A'))
        client = Mock(fetch=Mock(side_effect=lambda label: row(label)))
        codex = Mock(quota=Mock(return_value={'profiles': {}, 'active': None}))
        return Service(self.temp.name, profiles, client, Mock(), Mock(return_value=[]), codex=codex,
                       notifier=self.notes.append, watch_io=self.io)

    def add(self):
        return self.s.call('codex.watch.add', {'thread': TID, 'cwd': '/Users/u/my-project', 'tmux': 'codex-continue:codex-01e106'})

    def watch(self):
        return self.s.status()['codex_watches'][-1]

    def test_add_records_running_watch(self):
        self.add()
        w = self.watch()
        self.assertEqual((w['thread'], w['project'], w['status']), (TID, 'my-project', 'running'))
        self.assertEqual(self.s.events[-1]['kind'], 'codex_continue_started')

    def test_a_conversation_it_may_not_read_does_not_stop_the_other_watches(self):
        """2026-12-29: a rollout moved to an external disk the background service may not read."""
        self.add()
        other = TID[:-1] + '7'
        self.s.call('codex.watch.add', {'thread': other, 'cwd': '/p/other', 'tmux': 'codex-continue:codex-other'})
        self.io.rollout = lambda thread: '/x/blocked.jsonl' if thread == TID else '/x/rollout.jsonl'
        real = self.io.turn

        def turn(path, start=0):
            if path == '/x/blocked.jsonl':
                raise PermissionError(1, 'Operation not permitted')
            return real(path, start)
        self.io.turn = turn
        self.io.state.update(last='task_complete', message='done')
        self.io.busy = False
        self.s.check_codex_watches()
        blocked, fine = self.s.status()['codex_watches'][-2:]
        self.assertEqual((blocked['status'], fine['status']), ('running', 'done'))
        self.io.alive = True
        self.s.check_codex_watches()
        self.assertEqual([e['kind'] for e in self.s.events].count('codex_unreadable'), 1)  # said once
        self.assertTrue(any('讀唔到' in n for n in self.notes))
        self.io.alive = False
        self.s.check_codex_watches()
        self.assertEqual(self.s.status()['codex_watches'][-2]['status'], 'interrupted')

    def test_sending_to_a_conversation_it_may_not_read_says_so(self):
        path = os.path.join(self.temp.name, 'blocked.jsonl')
        open(path, 'w').close()
        os.chmod(path, 0)
        self.io.recent_threads = lambda: []
        self.io.rollout = lambda thread: path
        with self.assertRaisesRegex(QuotaError, 'THREAD_UNREADABLE'):
            self.s.call('codex.continue.now', {'session': TID, 'text': 'next'})

    def test_rejects_bad_thread_id(self):
        with self.assertRaises(QuotaError):
            self.s.call('codex.watch.add', {'thread': '../../etc', 'cwd': '/x', 'tmux': 'a:b'})

    def test_previous_turn_is_not_taken_for_the_resumed_one(self):
        # 2026-10-04 21:31: the usage-limit turn had just ended (task_complete, no message); the resumed CLI
        # was still starting, and the watch sent Esc + Ctrl-C twice, killing it before "continue" ran.
        self.io.state.update(last='task_complete', message=None, stale=True)
        self.io.busy = False
        self.add()
        self.s.check_codex_watches()
        self.assertEqual(self.watch()['status'], 'running')
        self.assertEqual(self.io.released, [])
        self.io.state.update(stale=False, size=50, message='DONE')  # the resumed turn finished
        self.s.check_codex_watches()
        self.assertEqual((self.watch()['status'], self.watch()['summary']), ('done', 'DONE'))

    def test_a_running_continue_shows_its_latest_words_and_last_write(self):
        path = Path(self.temp.name) / 'rollout.jsonl'
        path.write_text('{}')
        self.io.state.update(path=str(path), latest='讀緊 RED-CLASSIFICATION.json\n\n已跑出 10 個 RED 案例')
        self.add()
        self.s.check_codex_watches()
        w = self.watch()
        self.assertEqual(w['latest'], '已跑出 10 個 RED 案例')
        self.assertTrue(w['active_at'])

    def test_stop_quits_the_cli_and_frees_the_thread(self):
        self.add()
        self.s.call('codex.continue.stop', {'thread': TID})
        self.assertEqual(self.io.released, ['codex-continue:codex-01e106'])  # Esc, then Ctrl-C twice
        self.assertEqual((self.watch()['status'], self.watch()['released']), ('stopped', True))
        self.assertEqual(self.s.events[-1]['kind'], 'codex_continue_stopped')
        self.s.check_codex_watches()  # not reported again as interrupted
        self.assertEqual(self.s.events[-1]['kind'], 'codex_continue_stopped')
        with self.assertRaises(QuotaError):
            self.s.call('codex.continue.stop', {'thread': TID})

    def test_still_working_stays_running(self):
        self.add()
        self.io.state['last'] = 'task_complete'  # main turn done but sub-agents still working
        self.s.check_codex_watches()
        self.assertEqual(self.watch()['status'], 'running')
        self.assertEqual(self.io.released, [])

    def test_done_releases_cli_notifies_and_records(self):
        self.add()
        self.io.state.update(last='task_complete', message='PARTIAL — `STOP = HOST_GUARD`\n\ndetails')
        self.io.busy = False
        self.s.check_codex_watches()
        w = self.watch()
        self.assertEqual(w['status'], 'done')
        self.assertEqual(w['summary'], 'PARTIAL — `STOP = HOST_GUARD`')
        self.assertTrue(w['released'])
        self.assertEqual(self.io.released, ['codex-continue:codex-01e106'])
        self.assertIn('my-project', self.notes[-1])
        self.assertEqual(self.s.events[-1]['kind'], 'codex_continue_done')

    def test_turn_that_ended_on_the_usage_limit_is_not_reported_done(self):
        # 2026-10-11 14:50: the continued turn hit the limit and the page said "接續完成"
        self.add()
        self.io.state.update(last='task_failed', message=None)
        self.io.busy = False
        self.s.check_codex_watches()
        self.assertEqual(self.watch()['status'], 'limited')
        self.assertEqual(self.s.events[-1]['kind'], 'codex_continue_limited')
        self.assertIn('額度上限', self.notes[-1])

    def test_turn_that_ended_without_an_answer_is_not_reported_done(self):
        self.add()
        self.io.state.update(last='task_complete', message=None)
        self.io.busy = False
        self.s.check_codex_watches()
        self.assertEqual(self.s.events[-1]['kind'], 'codex_continue_limited')

    def test_cli_gone_before_completion_is_interrupted(self):
        self.add()
        self.io.alive = False
        self.s.check_codex_watches()
        self.assertEqual(self.watch()['status'], 'interrupted')
        self.assertEqual(self.s.events[-1]['kind'], 'codex_continue_interrupted')
        self.assertTrue(self.notes)

    def test_finished_watch_is_not_reprocessed(self):
        self.add()
        self.io.alive = False
        self.s.check_codex_watches()
        count = len(self.notes)
        self.s.check_codex_watches()
        self.assertEqual(len(self.notes), count)

    def test_codex_events_are_kept_apart_from_gemini_noise(self):
        self.add()
        for _ in range(12):
            self.s.event('config_changed', enabled=False)
        kinds = [e['kind'] for e in self.s.status()['codex_events']]
        self.assertIn('codex_continue_started', kinds)
        self.assertNotIn('config_changed', kinds)

    def test_gemini_events_exclude_codex(self):
        self.s.event('switched', selected='GEMINI_B', source='manual')
        self.add()
        for _ in range(12):
            self.s.event('codex_auto_changed', enabled=True)
        kinds = [e['kind'] for e in self.s.status()['gemini_events']]
        self.assertIn('switched', kinds)
        self.assertFalse(any(k.startswith('codex_') for k in kinds))

    def test_watches_survive_restart(self):
        self.add()
        self.assertEqual(self.service().status()['codex_watches'][-1]['status'], 'running')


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


class TypeIntoCodexTests(unittest.TestCase):
    """2026-12-29 17:16:55: a prompt typed from the page stayed in Codex's input box, unsent."""
    def type(self, pane, text='continue'):
        with patch('codex_watch.subprocess.run', pane.run), patch('codex_watch.time.sleep', pane.sleep):
            WatchIO().type('codex-continue:w', text)

    def test_the_typed_prompt_is_sent(self):
        pane = FakeCodexPane()
        self.type(pane)
        self.assertEqual((pane.sent, pane.box), (['continue'], ''))

    def test_enter_is_pressed_again_when_the_text_is_still_there(self):
        pane = FakeCodexPane(enters_ignored=1)
        self.type(pane, 'line one\nline two')
        self.assertEqual(pane.sent, ['line one\nline two'])

    def test_text_that_stays_unsent_is_an_error(self):
        with self.assertRaises(RuntimeError):
            self.type(FakeCodexPane(enters_ignored=99))


if __name__ == '__main__':
    unittest.main()
