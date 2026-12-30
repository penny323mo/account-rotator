import contextlib
import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'daemon'))
import isolation  # noqa: F401  (no real Codex/agy helpers in tests)
from codex_watch import WatchIO
import test_auto_continue

TID = '01a215f2-9787-7b83-8a0f-1992d4e0bd19'


def make_index(home, thread=TID, cwd='/work/racer', source='user'):
    state = sqlite3.connect(home / 'state_5.sqlite')
    state.execute('create table threads (id text, cwd text, model text, thread_source text, originator text)')
    state.execute('insert into threads values (?,?,?,?,?)', (thread, cwd, 'gpt-6.3-astra', source, 'Codex Desktop'))
    state.commit()
    state.close()
    db = sqlite3.connect(home / 'thread_history_1.sqlite')
    db.execute('create table thread_turns (thread_id text, turn_id text, rollout_ordinal integer, status text, '
               'error_json text, started_at integer, completed_at integer, final_agent_item_id text, '
               'rollout_byte_offset integer)')
    db.execute('create table thread_items (thread_id text, turn_id text, item_id text, rollout_ordinal integer, '
               'created_at_ms integer, item_json text, item_type text)')
    db.commit()
    return db


class UnreadableRolloutTests(unittest.TestCase):
    """A conversation file macOS does not let the service open (moved to an external disk): Codex's own index answers."""
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        day = self.home / 'sessions/2026/11/26'
        day.mkdir(parents=True)
        self.path = day / f'rollout-2026-11-26T11-42-29-{TID}.jsonl'
        self.path.write_text('x' * 100)
        os.chmod(self.path, 0)
        self.addCleanup(os.chmod, self.path, 0o600)
        self.io = WatchIO(self.home)
        self.db = make_index(self.home)
        self.addCleanup(self.db.close)

    def turn(self, n, status, error=None, completed=None, item=None):
        self.db.execute('insert into thread_turns values (?,?,?,?,?,?,?,?,?)',
                        (TID, f't{n}', n, status, error and json.dumps(error), 1000 + n, completed, item, n * 100))
        self.db.commit()

    def item(self, n, kind, text):
        self.db.execute('insert into thread_items values (?,?,?,?,?,?,?)',
                        (TID, 't1', f'i{n}', n, 1000, json.dumps({'type': kind, 'text': text}), kind))
        self.db.commit()

    def test_it_is_listed_with_its_project_and_when_it_stopped(self):
        self.turn(1, 'interrupted', completed=1234)
        [found] = self.io.recent_threads()
        self.assertEqual((found['thread'], found['cwd'], found['last'], found['at']),
                         (TID, '/work/racer', 'turn_aborted', 1234))
        self.assertEqual(self.io.thread_model(str(self.path)), 'gpt-6.3-astra')

    def test_every_way_a_turn_ends(self):
        path = str(self.path)
        self.turn(1, 'inProgress')
        self.assertEqual(self.io.turn(path), ('task_started', None))
        self.item(2, 'agentMessage', '做完')
        self.turn(2, 'completed', completed=5, item='i2')
        self.assertEqual(self.io.turn(path), ('task_complete', '做完'))
        self.turn(3, 'failed', {'message': "You’ve hit your usage limit."}, 6)
        self.assertEqual(self.io.turn(path)[0], 'task_failed')
        self.assertEqual([t['thread'] for t in self.io.stopped_threads()], [TID])
        self.assertEqual([t['thread'] for t in self.io.interrupted_threads()], [TID])
        self.turn(4, 'failed', {'message': 'Selected model is at capacity.'}, 7)
        self.assertEqual(self.io.turn(path)[0], 'task_error')
        self.assertEqual(self.io.turn_error(path), 'Selected model is at capacity.')

    def test_only_turns_after_the_resume_count(self):
        self.turn(1, 'interrupted', completed=5)
        self.assertEqual(self.io.turn(str(self.path), 150), (None, None))
        self.turn(2, 'inProgress')
        self.assertEqual(self.io.turn(str(self.path), 150)[0], 'task_started')

    def test_last_output_is_the_last_round(self):
        for n, (kind, text) in enumerate([('agentMessage', '舊'), ('userMessage', ''), ('agentMessage', '一'),
                                          ('commandExecution', ''), ('agentMessage', '二')]):
            self.item(n, kind, text)
        self.assertEqual(self.io.last_output(TID)[0], '一\n\n二')

    def close_codex(self):
        """Codex closed: its SQLite files are in WAL mode and the -wal / -shm beside them are gone."""
        self.db.close()
        for name in ('state_5.sqlite', 'thread_history_1.sqlite'):
            with contextlib.closing(sqlite3.connect(self.home / name)) as db:
                db.execute('pragma journal_mode=wal')
                db.execute('create table if not exists closing (x)')
                db.commit()
                db.execute('pragma wal_checkpoint(truncate)')
            for end in ('-wal', '-shm'):
                (self.home / (name + end)).unlink(missing_ok=True)

    def test_it_is_still_found_while_codex_is_closed(self):
        # 2026-12-30 19:01: the switch that followed the limit found nothing to continue
        self.turn(1, 'failed', {'message': "You’ve hit your usage limit."}, 6)
        self.close_codex()
        self.assertEqual([t['thread'] for t in self.io.interrupted_threads()], [TID])
        self.assertEqual([p.name for p in self.home.glob('*-wal')], [])  # Codex's folder is left as it was

    def test_a_thread_the_index_does_not_know_stays_unreadable(self):
        self.db.execute('delete from thread_turns')
        self.db.commit()
        os.unlink(self.home / 'state_5.sqlite')
        with self.assertRaises(PermissionError):
            self.io.turn(str(self.path))
        self.assertEqual(self.io.recent_threads(), [])


class StoppedAtTests(unittest.TestCase):
    def test_an_interrupted_turn_ended_when_it_was_interrupted_not_when_the_app_opened_it(self):
        with tempfile.TemporaryDirectory() as d:
            day = Path(d) / 'sessions/2026/11/26'
            day.mkdir(parents=True)
            (day / f'rollout-x-{TID}.jsonl').write_text('\n'.join(json.dumps(x) for x in (
                {'type': 'session_meta', 'payload': {'id': TID, 'cwd': '/w'}},
                {'timestamp': '1970-01-01T00:20:00Z', 'payload': {'type': 'turn_aborted'}},
                {'timestamp': '2026-12-30T10:00:00Z', 'payload': {'type': 'thread_settings_applied'}})) + '\n')
            self.assertEqual(WatchIO(d).recent_threads()[0]['at'], 1200)


class PickerDefaultTests(unittest.TestCase):
    """2026-12-30 18:36: the picker offered the project continued that morning, not the one working until the switch."""
    def setUp(self):
        test_auto_continue.AutoContinueTests.setUp(self)
        started = time.strftime('%Y-%m-%dT%H:%M:%S+00:00', time.gmtime())
        self.s.codex_watches = [{'thread': 'old', 'project': 'town', 'status': 'done', 'started_at': started}]

    def default(self, *threads):
        self.io.recent_threads.return_value = [
            {'thread': t, 'cwd': '/w/' + t, 'last': last, 'at': at, **more} for t, last, at, more in threads]
        return self.s.call('continue.sessions', {'provider': 'codex'})['default']

    def test_the_thread_that_worked_last_is_offered(self):
        self.assertEqual(self.default(('old', 'task_complete', 5.0, {}), ('race', 'turn_aborted', 9.0, {})), 'race')

    def test_the_last_continued_one_stays_while_nothing_worked_after_it(self):
        self.assertEqual(self.default(('old', 'task_complete', 9.0, {}), ('race', 'task_failed', 5.0, {})), 'old')

    def test_nor_do_scheduled_or_merely_opened_threads_take_its_place(self):
        self.assertEqual(self.default(('old', 'task_complete', 5.0, {}), ('opened', None, 9.0, {}),
                                      ('job', 'task_complete', 9.0, {'automation': True})), 'old')

    def test_one_being_continued_now_stays(self):
        self.s.codex_watches[0]['status'] = 'running'
        self.assertEqual(self.default(('old', 'task_started', 5.0, {}), ('race', 'turn_aborted', 9.0, {})), 'old')


if __name__ == '__main__':
    unittest.main()
