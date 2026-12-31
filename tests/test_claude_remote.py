import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'daemon'))
import isolation  # noqa: F401  (no real Claude Code session is typed into)
from unittest.mock import patch
from claude_remote import Relinker
from isolation import REAL_REMOTE_IO as SystemIO

PROMPT = """✻ done
────────
❯
────────
  ⏵⏵ bypass permissions on"""


# Claude Code 2.1.357's own usage-limit menu, as read from the screen
LIMIT_MENU = ('─' * 60 + '\n  What do you want to do?\n\n  ❯ 1. Stop and wait for limit to reset\n    2. Switch to usage credits\n'
              '    3. Upgrade your plan\n\n  enter to confirm · esc to cancel')


# Claude Code's question when a session goes on under another login, as read from the screen (2.1.341 - 2.1.358)
OWNER_ROWS = ['Exit Claude Code', 'Change login', 'Copy to {to} and continue',
              "Continue, and don't ask again for {by} \u2192\n    {to}"]
OWNER = ('❯ hello\n' + '─' * 60 + '\n  This session belongs to another account\n\n  Started as    {by}\n  Logged in as  {to}\n\n'
         '{rows}\n\n  enter to confirm · esc to exit\n' + '─' * 50 + ' Clawbook ─')
CONFIRM = ('❯ hello\n' + '─' * 60 + '\n  Continue this session as {to}?\n\n  Continuing this conversation in a new account shares '
           "its history,\n  including the files that Claude read, with that account. You won't\n  be asked again about "
           "sessions started as\n  {by} while you're logged in as\n  {to}.\n\n{rows}\n\n  enter to confirm · esc to cancel\n"
           + '─' * 50 + ' Clawbook ─')


class Session:
    """A Claude Code prompt: /remote-control opens a menu while a link is held, connects otherwise."""
    def __init__(self, pid, link, connected=True):
        self.pid, self.link, self.connected = pid, link, connected
        self.menu, self.selected, self.history, self.n, self.buffer, self.title = False, 2, [], 0, '', None
        self.owner, self.row, self.exited, self.moved = 'c@x.com', 0, False, False  # the "another account" question
        self.renamed = 0  # times its link was given a name on claude.ai
        self.named = None  # Claude Code 2.1.347 or later: its own session name, which its links are listed under
        self.notice = False  # Claude Code's "We recommend compacting earlier" dialog over the input box

    def screen(self):
        if self.notice in ('owner', 'confirm'):
            rows = OWNER_ROWS if self.notice == 'owner' else ['Continue', 'Go Back']
            rows = '\n'.join(('  ❯ ' if i == self.row else '    ') + r for i, r in enumerate(rows))
            return (OWNER if self.notice == 'owner' else CONFIRM).replace('{rows}', rows) \
                .replace('{by}', self.owner).replace('{to}', 'b@x.com')
        if self.notice == 'limit':
            return LIMIT_MENU
        if self.notice:
            return (' We recommend compacting earlier\n   ❯ Autocompact at ‹ 400k › tokens\n     Keep auto (1m tokens)\n'
                    '   ↑/↓ choose · ←/→ change size · enter confirm · esc not now')
        if not self.menu:
            return PROMPT
        rows = ['Disconnect this session', 'Show QR code', 'Continue']
        return 'Remote Control\n' + '\n'.join(('  ❯ ' if i == self.selected else '    ') + r for i, r in enumerate(rows)) \
            + '\n  Enter to select · Esc to continue'

    def type(self, text):
        command, _, title = text.partition(' ')
        if self.named and command == '/rename':
            self.named = title
        elif command != '/remote-control':
            self.history.append(text)
        elif self.connected:
            self.menu, self.selected = True, 2
        else:
            self.n += 1
            self.connected, self.link, self.title = True, f'new-{self.pid}-{self.n}', title or self.named
            if self.named and title:  # 2.1.347: the text is a message to Claude, no longer the name
                self.history.append(title)
                self.title = 'Chat on this-mac'

    def key(self, key):
        if self.notice in ('owner', 'confirm'):
            last = 3 if self.notice == 'owner' else 1
            if key in ('up', 'down'):
                self.row = min(last, max(0, self.row + (1 if key == 'down' else -1)))
            elif self.notice == 'owner':
                if key == 'enter' and self.row == 3:
                    self.notice, self.row = 'confirm', 1
                else:
                    self.exited = True  # Esc, or Enter on any other row, ends or copies the session
            else:
                self.moved = key == 'enter' and self.row == 0
                self.notice, self.row = (False if self.moved else 'owner'), 0
            return
        if self.notice:
            self.notice = key != 'esc'
            if self.notice:
                self.buffer = ''  # the dialog takes the keys
            return
        if not self.menu and key == 'enter' and self.buffer:  # tmux: typed text runs on Enter
            text, self.buffer = self.buffer, ''
            return self.type(text)
        if self.menu and key == 'up':
            self.selected = max(0, self.selected - 1)
        elif self.menu and key == 'esc':
            self.menu = False
        elif self.menu and key == 'enter':
            self.menu = False
            if self.selected == 0:
                self.connected, self.link = False, None
        elif not self.menu and key == 'up':
            self.history.append('RECALLED LAST MESSAGE')  # what must never happen


class FakeIO:
    def __init__(self):
        self.sessions = {10: Session(10, 'old-10'), 20: Session(20, 'old-20')}
        self.meta = {10: {'name': 'Clawbook', 'cwd': '/w/clawbook', 'tmux': 'claude:@0.%0'},
                     20: {'name': 'Control room', 'cwd': '/w/room', 'tmux': 'claude:@1.%1'},
                     30: {'name': 'No remote', 'cwd': '/w/x'}}
        self.status = {10: 'idle', 20: 'idle', 30: 'idle'}
        self.panes = {'%0': 10, '%1': 20}
        self.clock = 0

    def records(self):
        out = []
        for pid, m in self.meta.items():
            s = self.sessions.get(pid)
            out.append({'pid': pid, 'sessionId': f'sess-{pid}', 'status': self.status[pid], 'version': '2.1.341',
                        'bridgeSessionId': s.link if s else None, **m})
        return out

    def alive(self, pid):
        return pid in self.meta

    def in_pane(self, pane, pid):
        return self.panes.get(pane) == pid

    def tmux(self, pane, *keys, literal=False):
        s = self.sessions[self.panes[pane]]
        for k in keys:
            if literal:
                s.buffer += k
            else:
                s.key({'Up': 'up', 'Down': 'down', 'Enter': 'enter', 'Escape': 'esc'}[k])

    def screen(self, pane):
        return self.sessions[self.panes[pane]].screen()

    def typed_screen(self, pane):
        return self.sessions[self.panes[pane]].screen()

    stale = ()
    limits = {}

    def last_message(self, session_id):
        return self.limits.get(session_id, ('u-1', False))

    foreign = ()      # pids whose conversation began under another account: Claude Code keeps its name to itself
    unnameable = ()   # pids whose link refuses a name

    def at(self, link):
        return next(s for s in self.sessions.values() if s.link == link)

    def title(self, link):
        s = self.at(link)
        return 'Chat on this-mac' if s.pid in self.foreign and not s.renamed else s.title

    def rename(self, link, name):
        s = self.at(link)
        if s.pid in self.unnameable:
            raise OSError('refused')
        s.title, s.renamed = name, s.renamed + 1

    def owned(self, link):
        return not any(link.startswith(f'new-{pid}-') for pid in self.stale)

    def sleep(self, seconds):
        self.clock += seconds

    def now(self):
        return self.clock

    never = ()    # pids that never notice
    lines = {}    # pid -> Remote Control lines of a session without a link
    pokes = 0

    def notices(self, session_id):
        pid = int(session_id.split('-')[1])
        if pid not in self.sessions or self.sessions[pid].link is None:
            return self.lines.get(pid, [])
        if pid in self.never:
            return []
        return [(self.clock, NOTICE)]

    def poke(self):
        self.pokes += 1

    def each(self, jobs):  # one after another: the fake clock is shared
        for job in jobs:
            job()


NET_NOTICE = ('Remote Control disconnected \u2014 Transport closed: a network edge refused the connection before it '
              "reached Anthropic's server (HTTP 403)")
NOTICE = 'Remote Control disconnected \u2014 signed-in claude.ai account or organization changed on this machine'


class LastOutputTests(unittest.TestCase):
    def test_whole_last_round_skipping_the_limit_error_and_tool_calls(self):
        import json, tempfile, claude_remote
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / 'proj').mkdir()
            rows = [
                {'type': 'assistant', 'timestamp': 't1', 'message': {'content': [{'type': 'text', 'text': '做完：3 個 test 過咗'}]}},
                {'type': 'assistant', 'timestamp': 't2', 'message': {'content': [{'type': 'tool_use', 'name': 'Bash'}]}},
                {'type': 'assistant', 'timestamp': 't3', 'isApiErrorMessage': True, 'error': 'rate_limit',
                 'message': {'content': [{'type': 'text', 'text': "You've hit your session limit"}]}}]
            rows = [{'type': 'user', 'message': {'content': 'fix it'}},
                    {'type': 'assistant', 'timestamp': 't0', 'message': {'content': [{'type': 'text', 'text': '上一輪'}]}},
                    {'type': 'user', 'message': {'content': [{'type': 'text', 'text': 'run the tests'}]}},
                    {'type': 'assistant', 'timestamp': 't0b', 'message': {'content': [{'type': 'text', 'text': '開始跑'}]}},
                    {'type': 'user', 'message': {'content': [{'type': 'tool_result', 'content': 'ok'}]}},
                    {'type': 'user', 'isMeta': True, 'message': {'content': 'caveat'}}] + rows
            (Path(d) / 'proj' / 'sid.jsonl').write_text(''.join(json.dumps(r) + '\n' for r in rows))
            old, claude_remote.PROJECTS = claude_remote.PROJECTS, d
            try:
                self.assertEqual(isolation.REAL_REMOTE_IO().last_output('sid'), ('開始跑\n\n做完：3 個 test 過咗', 't1'))
            finally:
                claude_remote.PROJECTS = old


class TypeLiteralTests(unittest.TestCase):
    def test_long_text_is_typed_in_pieces_tmux_accepts(self):
        from unittest import mock
        import claude_remote
        text = '繼' * 5000 + 'end'
        with mock.patch.object(claude_remote.subprocess, 'run') as run:
            claude_remote.type_literal('%1', text)
        pieces = [c.args[0][-1] for c in run.call_args_list]
        self.assertEqual(''.join(pieces), text)
        self.assertTrue(all(len(p.encode()) <= 8000 for p in pieces))  # tmux refuses ~16 KB
        self.assertTrue(all(c.args[0][1:5] == ['send-keys', '-t', '%1', '-l'] for c in run.call_args_list))


class NoticeOrderTests(unittest.TestCase):
    def test_lines_come_oldest_first_however_they_were_written(self):
        # 2026-12-31 15:42: a session relinked mid-turn wrote "disconnected" (07:42:30) after the new link's line
        # (07:42:34); it read as turned off by hand and the lost link was never registered again
        def line(at, text):
            return json.dumps({'type': 'system', 'timestamp': f'2026-12-31T07:42:{at}.000Z', 'content': text})
        shown = 'Remote Control doesn\u2019t show this conversation\u2019s earlier messages'
        off = '<local-command-stdout>Remote Control disconnected.</local-command-stdout>'
        with tempfile.TemporaryDirectory() as home, patch('claude_remote.PROJECTS', home):
            folder = Path(home) / 'p'
            folder.mkdir()
            (folder / 's1.jsonl').write_text(line(34, shown) + '\n' + line(30, off) + '\n')
            self.assertEqual([text for _, text in SystemIO().notices('s1')], [off, shown])


class LastErrorTests(unittest.TestCase):
    def read(self, rows):
        import json, tempfile, claude_remote
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / 'proj').mkdir()
            (Path(d) / 'proj' / 'sid.jsonl').write_text(''.join(json.dumps(r) + '\n' for r in rows))
            old, claude_remote.PROJECTS = claude_remote.PROJECTS, d
            try:
                return isolation.REAL_REMOTE_IO().last_error('sid')
            finally:
                claude_remote.PROJECTS = old

    def error(self, kind, text):
        return {'type': 'assistant', 'uuid': 'e1', 'timestamp': 't', 'isApiErrorMessage': True, 'error': kind,
                'message': {'content': [{'type': 'text', 'text': text}]}}

    def test_overloaded_is_an_error_stop(self):
        self.assertEqual(self.read([self.error('server_error', 'API Error: 529 Overloaded.')]),
                         {'uuid': 'e1', 'error': 'server_error', 'text': 'API Error: 529 Overloaded.', 'timestamp': 't'})

    def test_the_usage_limit_and_a_later_prompt_are_not(self):
        self.assertIsNone(self.read([self.error('rate_limit', "You've hit your session limit")]))
        self.assertIsNone(self.read([self.error('server_error', 'x'), {'type': 'user', 'message': {'content': 'retry'}}]))


class RelinkerTests(unittest.TestCase):
    def setUp(self):
        self.io = FakeIO()
        self.reports = []
        self.r = Relinker(self.io, pickup=45, limit=100, poll=10)

    def run_it(self):
        self.r.run(lambda rec, link, err: self.reports.append((rec['name'], link, err)))

    def test_old_link_is_disconnected_and_registered_again_under_its_name(self):
        self.run_it()
        self.assertEqual(sorted(self.reports), [('Clawbook', 'new-10-1', None), ('Control room', 'new-20-1', None)])
        for s in self.io.sessions.values():
            self.assertFalse(s.menu)          # nothing left open
            self.assertEqual(s.history, [])   # no message recalled or sent
        self.assertEqual([s.title for s in self.io.sessions.values()], ['Clawbook', 'Control room'])  # names kept

    def test_a_newer_run_stops_this_one_before_any_key(self):
        self.r.run(lambda rec, link, err: self.reports.append((rec['name'], link, err)), stop=lambda: True)
        self.assertEqual(self.reports, [])
        self.assertEqual([s.link for s in self.io.sessions.values()], ['old-10', 'old-20'])

    def test_a_first_remote_control_that_fails_is_tried_again(self):
        # typed while Claude Code was still dropping the old link ("/rc failed"): the next one connected at once
        s, orig, failed = self.io.sessions[20], self.io.sessions[20].type, []
        s.connected = False
        def type_once_failing(text):
            if (s.buffer + text).startswith('/remote-control') and not failed:
                failed.append(text)
                s.buffer = ''
                return
            return orig(text)
        s.type = type_once_failing
        self.run_it()
        self.assertIn(('Control room', 'new-20-1', None), self.reports)
        self.assertEqual(len(failed), 1)

    def test_session_without_a_held_link_just_connects(self):
        self.io.sessions[10].connected = False
        self.run_it()
        self.assertIn(('Clawbook', 'new-10-1', None), self.reports)
        self.assertEqual(self.io.sessions[10].title, 'Clawbook')  # named on the first /remote-control too

    def test_no_keys_when_the_menu_is_not_what_was_expected(self):
        orig = self.io.sessions[20].screen
        self.io.sessions[20].screen = lambda: orig().replace('Disconnect this session', 'Something else') \
            if self.io.sessions[20].selected == 0 else orig()
        self.run_it()
        self.assertIn(('Control room', None, 'MENU_UNEXPECTED'), self.reports)
        s = self.io.sessions[20]
        self.assertEqual((s.menu, s.link, s.history), (False, 'old-20', []))  # closed, untouched

    def test_waits_for_the_new_login_before_typing(self):
        def stop(seconds):
            if seconds == 45:
                raise RuntimeError('stop')
        self.io.sleep = stop
        with self.assertRaises(RuntimeError):
            self.run_it()
        self.assertEqual([s.link for s in self.io.sessions.values()], ['old-10', 'old-20'])

    def test_busy_tmux_session_is_relinked_without_waiting(self):
        self.io.status[10] = 'busy'  # /remote-control runs mid-turn
        self.run_it()
        self.assertIn(('Clawbook', 'new-10-1', None), self.reports)

    def test_session_outside_tmux_is_reported_not_guessed(self):
        del self.io.meta[20]['tmux']
        self.run_it()
        self.assertIn(('Control room', None, 'NO_TERMINAL'), self.reports)

    def test_session_recorded_with_another_sessions_pane_is_not_typed_into(self):
        # a terminal started from inside tmux passes TMUX on: this session runs elsewhere but names Clawbook's pane
        self.io.sessions[40] = Session(40, 'old-40')
        self.io.meta[40] = {'name': 'Elsewhere', 'cwd': '/w/e', 'tmux': 'claude:@0.%0'}
        self.io.status[40] = 'idle'
        self.r.run(lambda rec, link, err: self.reports.append((rec['name'], link, err)))
        self.assertIn(('Elsewhere', None, 'NO_TERMINAL'), self.reports)
        self.assertIn(('Clawbook', 'new-10-1', None), self.reports)
        self.assertEqual(self.io.sessions[10].title, 'Clawbook')

    def test_sessions_noted_before_the_switch_are_the_ones_handled(self):
        before = {20: dict(self.io.records()[1])}
        self.r.run(lambda rec, link, err: self.reports.append((rec['name'], link, err)), before)
        self.assertEqual([n for n, _, _ in self.reports], ['Control room'])

    def test_session_still_on_the_old_login_is_reported_not_counted(self):
        self.io.stale = (20,)  # it never noticed the switch: its new link belongs to the old account
        self.run_it()
        self.assertIn(('Control room', None, 'OLD_LOGIN'), self.reports)
        self.assertIn(('Clawbook', 'new-10-1', None), self.reports)

    def test_session_stopped_on_the_limit_is_found_and_continued_at_an_empty_prompt(self):
        self.io.limits = {'sess-10': ('err-1', True)}
        stopped = self.r.stopped_sessions()
        self.assertEqual({pid: uuid for pid, (_, uuid) in stopped.items()}, {10: 'err-1'})
        self.assertIsNone(self.r.resume(stopped[10][0]))
        self.assertEqual(self.io.sessions[10].history, ['continue'])

    def test_own_text_is_typed_instead_of_continue(self):
        self.io.limits = {'sess-10': ('err-1', True)}
        self.assertIsNone(self.r.resume(self.r.stopped_sessions()[10][0], '繼續'))
        self.assertEqual(self.io.sessions[10].history, ['繼續'])

    def test_busy_session_is_not_counted_as_stopped(self):
        self.io.limits = {'sess-10': ('err-1', True)}
        self.io.status[10] = 'busy'
        self.assertEqual(self.r.stopped_sessions(), {})

    def test_nothing_is_typed_over_a_draft_or_a_menu(self):
        self.io.sessions[20].menu = True
        record = next(r for r in self.io.records() if r['pid'] == 20)
        self.assertEqual(self.r.resume(record), 'PROMPT_NOT_READY')
        self.assertEqual(self.io.sessions[20].history, [])

    def test_the_credentials_file_is_touched_before_anything_is_typed(self):
        # 2026-10-15 21:50: sessions kept their in-memory token and registered under the old account for 6 minutes
        typed = []
        self.io.poke = lambda: typed.append(('poke', list(self.io.sessions[10].history), self.io.sessions[10].link))
        self.run_it()
        self.assertEqual(typed, [('poke', [], 'old-10')])

    def test_a_session_that_never_noticed_the_switch_is_relinked_at_once(self):
        self.io.never = (20,)  # no account-changed notice, still holding the old link
        self.r.run(lambda rec, link, err: self.reports.append((rec['name'], link, err, self.io.clock)))
        room = next(r for r in self.reports if r[0] == 'Control room')
        self.assertEqual(room[1:3], ('new-20-1', None))
        self.assertLess(room[3], 100)

    def test_a_link_an_earlier_switch_dropped_is_brought_back(self):
        self.io.sessions[10].link, self.io.sessions[10].connected = None, False  # noticed the last switch
        self.io.lines = {10: [(0, 'Remote Control connected'), (5, NOTICE)]}
        before = {20: dict(self.io.records()[1])}           # only Control room had a link at this switch
        self.r.run(lambda rec, link, err: self.reports.append((rec['name'], link, err)), before)
        self.assertIn(('Clawbook', 'new-10-1', None), self.reports)

    def test_a_link_the_network_dropped_is_brought_back(self):
        # 2026-11-12 08:07: a network edge answered 403 for 3 minutes and every session gave up its link
        self.io.sessions[10].link, self.io.sessions[10].connected = None, False
        self.io.lines = {10: [(5, NET_NOTICE)]}
        self.assertEqual(self.r.drops(), {10: (dict(self.io.records()[0]), 5)})
        self.r.run(lambda rec, link, err: self.reports.append((rec['name'], link, err)), {})
        self.assertIn(('Clawbook', 'new-10-1', None), self.reports)

    def branch(self, **meta):
        """Claude Code goes on in a branch of Clawbook's conversation, which has no link."""
        self.io.sessions[10].link, self.io.sessions[10].connected = None, False
        self.io.meta[10].update(sessionId='sess-branch-of-10', name='some prompt (Branch)',
                                formerNames=[{'name': 'Clawbook', 'sessionId': 'sess-10'}], **meta)

    def test_a_session_that_went_on_in_a_branch_gets_its_link_back_under_its_own_name(self):
        # 2026-12-24 10:18: relinked after the switch, then branched on the next message and was offline on the phone
        self.io.notices = lambda sid: []
        self.assertEqual(self.r.drops(), {})   # seen with its link
        self.branch()
        self.assertEqual({pid: at for pid, (_, at) in self.r.drops().items()}, {10: 'moved'})
        self.r.run(lambda rec, link, err: self.reports.append((rec['name'], link, err)), {})
        self.assertIn(('some prompt (Branch)', 'new-10-1', None), self.reports)
        self.assertEqual(self.io.sessions[10].title, 'Clawbook')
        self.assertEqual(self.r.drops(), {})

    def newer(self, pid, version='2.1.347'):
        self.io.meta[pid]['version'] = version
        self.io.sessions[pid].named = self.io.meta[pid]['name']

    def test_a_newer_claude_code_is_relinked_under_its_name_without_a_message(self):
        # 2026-12-25 17:18: "/remote-control <name>" sent the name to Claude as a message and the link was listed as "Chat on <host>"
        self.newer(10)
        self.newer(20, '2.2.0')
        self.io.sessions[10].connected = False  # one lost its link already, the other still holds the old one
        self.run_it()
        self.assertEqual(sorted(self.reports), [('Clawbook', 'new-10-1', None), ('Control room', 'new-20-1', None)])
        self.assertEqual([(s.title, s.history) for s in self.io.sessions.values()], [('Clawbook', []), ('Control room', [])])

    def test_a_link_claude_code_listed_under_another_name_gets_the_sessions_own(self):
        # 2026-12-25 17:50: a conversation begun under another account is listed as "Chat on <host>", /rename or not
        self.newer(10)
        self.newer(20)
        self.io.foreign = (10,)
        self.run_it()
        self.assertEqual(sorted(self.reports), [('Clawbook', 'new-10-1', None), ('Control room', 'new-20-1', None)])
        self.assertEqual([(self.io.title(s.link), s.renamed) for s in self.io.sessions.values()],
                         [('Clawbook', 1), ('Control room', 0)])  # a right name is not written again

    def test_a_name_that_could_not_be_given_is_reported_with_the_link(self):
        self.newer(10)
        self.io.foreign = self.io.unnameable = (10,)
        self.run_it()
        self.assertIn(('Clawbook', 'new-10-1', 'NAME_NOT_SET'), self.reports)

    def test_a_branch_in_a_newer_claude_code_is_renamed_back_before_it_is_relinked(self):
        self.io.notices = lambda sid: []
        self.r.drops()
        self.branch()
        self.newer(10)
        self.r.drops()
        self.r.run(lambda rec, link, err: self.reports.append((rec['name'], link, err)), {})
        self.assertIn(('some prompt (Branch)', 'new-10-1', None), self.reports)
        s = self.io.sessions[10]
        self.assertEqual((s.named, s.title, s.history), ('Clawbook', 'Clawbook', []))

    def test_the_version_that_reads_the_text_as_a_message(self):
        for version, expected in (('2.1.341', True), ('2.1.346', True), ('2.1.347', False), ('2.1.358', False),
                                  ('2.10.0', False), ('3.0.0', False), (None, False), ('?', False)):
            self.assertEqual(Relinker.takes_a_name({'version': version}), expected, version)

    def test_a_branch_of_a_branch_still_gets_the_name_it_had_before_both(self):
        former = [{'name': 'some prompt (Branch)'}, {'name': 'other prompt (Branch)'}, {'name': 'Clawbook'}, {'name': 'Older'}]
        self.assertEqual(Relinker.link_name({'name': 'x (Branch)', 'formerNames': former}), 'Clawbook')
        self.assertEqual(Relinker.link_name({'name': 'Mine', 'formerNames': former}), 'Mine')
        self.assertEqual(Relinker.link_name({'name': 'x (Branch)', 'formerNames': former[:2]}), 'x (Branch)')

    def test_a_conversation_open_in_a_second_terminal_keeps_its_link_there(self):
        self.io.notices = lambda sid: []
        self.r.drops()
        self.branch()
        self.io.meta[20]['sessionId'] = 'sess-branch-of-10'
        self.assertEqual(self.r.drops(), {})

    def test_a_new_conversation_after_a_link_was_turned_off_by_hand_stays_off(self):
        self.io.notices = lambda sid: []
        self.r.drops()
        self.io.sessions[10].link, self.io.sessions[10].connected = None, False
        self.assertEqual(self.r.drops(), {})   # turned off, same conversation
        self.branch()
        self.assertEqual(self.r.drops(), {})

    def test_a_link_another_device_took_over_stays_off(self):
        self.io.sessions[10].link, self.io.sessions[10].connected = None, False
        self.io.lines = {10: [(5, 'Remote Control disconnected \u2014 another connection took over this session '
                                  '(usually another device or Claude Code session) \u2014 this device is standing down')]}
        self.assertEqual(self.r.drops(), {})

    def test_a_link_disconnected_by_hand_stays_off(self):
        self.io.sessions[10].link, self.io.sessions[10].connected = None, False
        self.io.lines = {10: [(5, NOTICE), (9, '<local-command-stdout>Remote Control disconnected.</local-command-stdout>')]}
        self.run_it()
        self.assertNotIn('Clawbook', [n for n, _, _ in self.reports])

    def test_claude_codes_suggestion_dialog_is_put_away_first(self):
        # "We recommend compacting earlier ... esc not now" kept a session's link from coming back
        for pid in (10, 20):
            self.io.sessions[pid].notice = True
        self.run_it()
        self.assertEqual(sorted(self.reports), [('Clawbook', 'new-10-1', None), ('Control room', 'new-20-1', None)])
        for pid in (10, 20):
            self.assertEqual((self.io.sessions[pid].notice, self.io.sessions[pid].history), (False, []))

    def test_the_usage_limit_menu_is_closed_first(self):
        # 2026-12-24: a session that hit the limit just before the switch sat behind this menu without a link
        for pid in (10, 20):
            self.io.sessions[pid].notice = 'limit'
        self.run_it()
        self.assertEqual(sorted(self.reports), [('Clawbook', 'new-10-1', None), ('Control room', 'new-20-1', None)])
        for pid in (10, 20):
            self.assertEqual((self.io.sessions[pid].notice, self.io.sessions[pid].history), (False, []))

    def owner_question(self, *pids, owner='c@x.com'):
        self.r.accounts = lambda: {'a@x.com', 'b@x.com', 'c@x.com'}
        for pid in pids:
            self.io.sessions[pid].notice, self.io.sessions[pid].owner = 'owner', owner
            self.io.meta[pid].update(status='waiting', waitingFor='dialog open')

    def test_a_session_started_under_another_own_account_goes_on_before_it_is_relinked(self):
        # 2026-12-24: two sessions sat behind this question after a switch, without a link
        self.owner_question(10, 20)
        self.run_it()
        self.assertEqual(sorted(self.reports), [('Clawbook', 'new-10-1', None), ('Control room', 'new-20-1', None)])
        for pid in (10, 20):
            s = self.io.sessions[pid]
            self.assertEqual((s.moved, s.exited, s.notice, s.history), (True, False, False, []))

    def test_the_question_is_answered_whenever_it_comes_up(self):
        # a session was relinked and asked 35 s later, when its background command finished
        self.owner_question(10, 20)
        self.assertEqual([(r['name'], e) for r, e in self.r.answer_owner_questions()],
                         [('Clawbook', None), ('Control room', None)])
        self.assertTrue(all(s.moved and not s.exited for s in self.io.sessions.values()))
        self.assertEqual(self.r.answer_owner_questions(), [])

    def test_the_question_about_an_account_that_is_not_the_users_is_left_alone(self):
        self.owner_question(10, 20, owner='stranger@x.com')
        self.assertEqual([e for _, e in self.r.answer_owner_questions()], ['OTHER_ACCOUNT', 'OTHER_ACCOUNT'])
        self.run_it()
        self.assertEqual(sorted(e for _, _, e in self.reports), ['PROMPT_NOT_READY', 'PROMPT_NOT_READY'])
        for s in self.io.sessions.values():
            self.assertEqual((s.notice, s.row, s.moved, s.exited), ('owner', 0, False, False))

    def test_the_question_is_left_alone_when_the_row_cannot_be_reached(self):
        self.owner_question(10, 20)
        with patch.object(Session, 'key', lambda s, key: s.__setattr__('exited', s.exited or key in ('enter', 'esc'))):
            self.assertEqual([e for _, e in self.r.answer_owner_questions()], ['MENU_UNEXPECTED', 'MENU_UNEXPECTED'])
        self.assertFalse(any(s.exited for s in self.io.sessions.values()))

    def test_the_question_quoted_in_a_conversation_is_not_answered(self):
        self.owner_question(10)
        quoted = self.io.sessions[10].screen()
        self.io.sessions[10].notice = False
        self.assertIsNone(self.r.owner_question(quoted + '\n' + PROMPT))
        self.assertIsNotNone(self.r.owner_question(quoted))

    def test_a_link_lost_without_a_word_comes_back(self):
        # 2026-12-24: the question took the link away and Claude Code wrote no "disconnected" line
        self.io.notices = lambda sid: [(7, 'Remote Control doesn\u2019t show this conversation\u2019s earlier messages')]
        self.assertEqual(self.r.drops(), {})
        self.io.sessions[10].link, self.io.sessions[10].connected = None, False
        for _ in range(2):  # still known at the next poll
            self.assertEqual({pid: at for pid, (_, at) in self.r.drops().items()}, {10: 7})
        self.assertEqual(Relinker(self.io).drops(), {})  # never seen with a link here (e.g. resumed): left alone

    def test_a_draft_is_never_sent_along_with_remote_control(self):
        self.io.sessions[20].screen = lambda: PROMPT.replace('❯', '❯ 幫我寫條訊息畀 Control-room')
        self.run_it()
        self.assertIn(('Control room', None, 'PROMPT_NOT_READY'), self.reports)
        s = self.io.sessions[20]
        self.assertEqual((s.link, s.history, s.menu), ('old-20', [], False))

    def test_session_without_remote_control_is_left_alone(self):
        self.run_it()
        self.assertNotIn('No remote', [n for n, _, _ in self.reports])


if __name__ == '__main__':
    unittest.main()
