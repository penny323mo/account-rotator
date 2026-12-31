"""After a Claude account switch, bring Remote Control back in the Claude Code sessions that had it.

A Remote Control link belongs to the account that was live when it was registered, so a switch takes every phone link
offline (the sessions themselves keep working). Each running Claude Code writes ~/.claude/sessions/<pid>.json with
its status (idle / busy), its Remote Control link (bridgeSessionId) and, inside tmux, its pane. Once the new login has
been picked up (Claude Code re-reads the Keychain about every 30 s) and the session is idle, it is re-registered from
its tmux pane (sessions in other terminals cannot be typed into and are reported instead):

  /remote-control on a session that still believes it is connected only opens a menu showing the OLD link, so: /remote-control -> the menu must be on screen -> Up, Up ->
  "Disconnect this session" must be the selected line -> Enter -> /remote-control again (with its name before 2.1.347), which registers a
  new link under the live account (without the name the phone lists it as "<hostname>-local-<random words>"). Every key after the first is sent only once the screen shows what it expects (Up at an
  empty prompt would recall the last message); anything unexpected is closed with Escape and reported.

Each session keeps its token in memory and reads the Keychain again only once the modification time of
~/.claude/.credentials.json changed, or its token is about to expire (Claude Code 2.1.289, read from its code on
2026-10-15; until then it kept registering under the old account, and an earlier version of this module waited for
a notice that never came). claude-account use touches that file; the relinker touches it again before typing, and
/remote-control then registers with the new login.

A new bridgeSessionId only counts once the live login can see it (OLD_LOGIN otherwise). Sessions are never restarted:
a session still busy after the time limit, or whose terminal cannot be found, is reported for the user to handle."""
import glob
import json
import os
import re
import subprocess
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime

SESSIONS = os.path.expanduser('~/.claude/sessions')
API = 'https://api.anthropic.com/v1/code/sessions/'
NAMING_API = 'https://api.anthropic.com/v1/sessions/'  # the one that takes a new title (API answers 405)
TMUX = next((p for p in ('/opt/homebrew/bin/tmux', '/usr/local/bin/tmux', '/usr/bin/tmux') if os.path.exists(p)), 'tmux')
TMUX_PIECE = 2000  # characters; tmux refuses a command over ~16 KB ("command too long"), 2000 x 4-byte chars fits


def type_literal(target, text, tmux=TMUX):
    """Type text into a tmux pane as-is, in pieces so long text (5000+ Chinese characters) is not refused."""
    for i in range(0, len(text), TMUX_PIECE):
        subprocess.run([tmux, 'send-keys', '-t', target, '-l', text[i:i + TMUX_PIECE]], capture_output=True,
                       timeout=10, check=True)
PICKUP = 5           # seconds after touching the credentials file before re-registering
CHANGED = 'account or organization changed'
TAKEN_OVER = 'another connection took over'
CREDENTIALS = os.path.expanduser('~/.claude/.credentials.json')
LIMIT = 1800         # give up on sessions still busy after 30 minutes
ATTEMPTS = 3         # /remote-control tries per session: the first can land while Claude Code is still dropping the
                     # old link ("/rc failed", the second one at once worked)
POLL = 10
MENU = 'Disconnect this session'
SELECTED_DISCONNECT = re.compile(r'❯\s*Disconnect this session')
EMPTY_PROMPT = re.compile(r'^\s*❯[\s\u00a0]*$', re.M)  # the input line with nothing typed (a menu row has text)
# Claude Code's own suggestion dialogs over the input box ("We recommend compacting earlier ... esc not now": a session's
# link never came back behind it). Esc only means "not now".
NOTICE = re.compile(r'esc not now')
# Claude Code opens its usage-limit menu by itself when a session hits the limit; it covers the input line until someone
# answers (2026-12-24: open for over an hour, no link after a switch, PROMPT_NOT_READY). Esc only closes it
# (tried in 2.1.357). Both the title and its own first choice must be there: other menus are left alone.
LIMIT_MENU = re.compile(r'What do you want to do\?[^─]*(?:Stop and wait for limit to reset|Wait here, then continue)')
# After a switch Claude Code asks, the next time a session does something, whether it may go on under the new login
# (2026-12-24 21:12). Its first row and Esc END the session; "Copy to" goes on in a copy without the link. The row that
# keeps the same conversation leads to a second question that has to be confirmed. Both are read with the spaces taken
# out: a narrow terminal wraps them.
OWNER_TITLES = ('This session belongs to another account', 'Continue this session as ')
OWNER_ASK = re.compile(r'Startedas(\S+?)Loggedinas(\S+?)❯?ExitClaudeCode')
OWNER_CONFIRM = re.compile(r'Continuethissessionas(\S+?)\?\S*sessionsstartedas(\S+?)whileyou.reloggedinas\S+?\.❯?Continue❯?GoBack')
OWNER_KEEP = re.compile(r"^\s+❯ Continue, and don.t ask", re.M)
OWNER_YES = re.compile(r'^\s+❯ Continue\s*$', re.M)
REGISTERED = 'Remote Control doesn'  # "... doesn't show this conversation's earlier messages": written on registering
PROJECTS = os.path.expanduser('~/.claude/projects')
DIM = re.compile(r'\x1b\[2m.*?(?:\x1b\[(?:0|22)?m|$)', re.M)
ANSI = re.compile(r'\x1b\[[0-9;?]*[A-Za-z]')
KEYS = {'up': 'Up', 'down': 'Down', 'enter': 'Enter', 'esc': 'Escape'}


def prompt_typed(content):
    """A user entry that is a prompt someone typed, not a tool result handed back to the model."""
    if isinstance(content, str):
        return True
    return isinstance(content, list) and any(isinstance(c, dict) and c.get('type') == 'text' for c in content) \
        and not any(isinstance(c, dict) and c.get('type') == 'tool_result' for c in content)


class SystemIO:
    """The real side effects; tests replace this."""

    def records(self):
        out = []
        for path in glob.glob(os.path.join(SESSIONS, '*.json')):
            try:
                with open(path) as f:
                    out.append(json.load(f))
            except (OSError, ValueError):
                continue
        return out

    def alive(self, pid):
        try:
            os.kill(pid, 0)
            return True
        except (ProcessLookupError, PermissionError, TypeError):
            return False

    def tmux(self, pane, *keys, literal=False):
        if literal:
            for text in keys:
                type_literal(pane, text)
            return
        subprocess.run([TMUX, 'send-keys', '-t', pane] + list(keys), capture_output=True, timeout=10, check=True)

    def in_pane(self, pane, pid):
        """The process runs inside that tmux pane (its shell is one of the process's ancestors)."""
        shell = subprocess.run([TMUX, 'display-message', '-p', '-t', pane, '#{pane_pid}'], capture_output=True,
                               text=True, timeout=10).stdout.strip()
        if not shell.isdigit():
            return False
        seen = set()
        while pid and pid > 1 and pid not in seen:
            if pid == int(shell):
                return True
            seen.add(pid)
            out = subprocess.run(['ps', '-o', 'ppid=', '-p', str(pid)], capture_output=True, text=True,
                                 timeout=10).stdout.strip()
            pid = int(out) if out.isdigit() else 0
        return False

    def screen(self, pane):
        """The tmux pane's screen as text."""
        return subprocess.run([TMUX, 'capture-pane', '-p', '-t', pane], capture_output=True, text=True,
                              timeout=10, check=True).stdout

    def last_message(self, session_id):
        """(uuid, hit_limit) of the transcript's last user / assistant entry; hit_limit = Claude's own usage-limit
        error ("You've hit your session limit · resets ..."), which is how a stopped session looks on disk."""
        paths = glob.glob(os.path.join(PROJECTS, '*', f'{session_id}.jsonl'))
        if not paths:
            return None, False
        with open(paths[0], 'rb') as f:
            f.seek(max(0, os.path.getsize(paths[0]) - 512 * 1024))
            lines = f.read().splitlines()
        for line in reversed(lines):
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if d.get('type') in ('user', 'assistant'):
                return d.get('uuid'), bool(d.get('isApiErrorMessage')) and d.get('error') == 'rate_limit'
        return None, False

    def last_reply(self, session_id):
        """(uuid, hit_limit) of the transcript's last assistant entry: after "continue" was typed, a new one is the
        session's answer (or the usage limit again)."""
        paths = glob.glob(os.path.join(PROJECTS, '*', f'{session_id}.jsonl'))
        if not paths:
            return None, False
        with open(paths[0], 'rb') as f:
            f.seek(max(0, os.path.getsize(paths[0]) - 512 * 1024))
            lines = f.read().splitlines()
        for line in reversed(lines):
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if d.get('type') == 'assistant':
                return d.get('uuid'), bool(d.get('isApiErrorMessage')) and d.get('error') == 'rate_limit'
        return None, False

    def last_error(self, session_id):
        """{uuid, error, text, timestamp} when the transcript's last assistant entry is an API error other than the
        usage limit (model overloaded, login expired, ...): the session stopped and waits for someone; else None."""
        paths = glob.glob(os.path.join(PROJECTS, '*', f'{session_id}.jsonl'))
        if not paths:
            return None
        with open(paths[0], 'rb') as f:
            f.seek(max(0, os.path.getsize(paths[0]) - 512 * 1024))
            lines = f.read().splitlines()
        for line in reversed(lines):
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if d.get('type') == 'user' and not d.get('isMeta'):
                return None  # someone typed after it (or a tool ran): it moved on
            if d.get('type') != 'assistant':
                continue
            if not d.get('isApiErrorMessage') or d.get('error') == 'rate_limit':
                return None
            text = ' '.join(c.get('text') or '' for c in (d.get('message') or {}).get('content') or []
                            if isinstance(c, dict)).strip()
            return {'uuid': d.get('uuid'), 'error': d.get('error'), 'text': text, 'timestamp': d.get('timestamp')}
        return None

    def last_output(self, session_id, tail=4 * 1024 * 1024):
        """(text, timestamp) of the session's last round: every assistant text since the last prompt the user typed
        (tool results do not count), oldest first, without the usage-limit error. A round without any text gives the
        one before it. (None, None) when there is none."""
        paths = glob.glob(os.path.join(PROJECTS, '*', f'{session_id}.jsonl'))
        if not paths:
            return None, None
        with open(paths[0], 'rb') as f:
            f.seek(max(0, os.path.getsize(paths[0]) - tail))
            lines = f.read().splitlines()
        texts, at = [], None
        for line in reversed(lines):
            try:
                d = json.loads(line)
            except ValueError:
                continue
            content = (d.get('message') or {}).get('content')
            if d.get('type') == 'user' and texts and not d.get('isMeta') and prompt_typed(content):
                break
            if d.get('type') != 'assistant' or d.get('isApiErrorMessage') or not isinstance(content, list):
                continue
            text = '\n'.join(c.get('text') or '' for c in content if isinstance(c, dict) and c.get('type') == 'text').strip()
            if text:
                texts.append(text)
                at = at or d.get('timestamp')
        return ('\n\n'.join(reversed(texts)), at) if texts else (None, None)

    def stopped_at(self, session_id):
        """When the transcript was last written (the session that stopped last is the one the page offers)."""
        paths = glob.glob(os.path.join(PROJECTS, '*', f'{session_id}.jsonl'))
        return os.path.getmtime(paths[0]) if paths else 0

    def ask(self, url, **change):
        """claude.ai's answer about a Remote Control link, as the live login; `change` is written to it."""
        raw = subprocess.run(['security', 'find-generic-password', '-s', 'Claude Code-credentials', '-a',
                              os.environ.get('USER', ''), '-w'], capture_output=True, text=True, timeout=10).stdout
        token = json.loads(raw)['claudeAiOauth']['accessToken']
        req = urllib.request.Request(url, headers={
            'Authorization': 'Bearer ' + token, 'anthropic-version': '2023-06-01',
            'anthropic-beta': 'ccr-byoc-2025-07-29', 'Content-Type': 'application/json'},
            **({'data': json.dumps(change).encode(), 'method': 'PATCH'} if change else {}))
        with urllib.request.urlopen(req, timeout=20) as answer:
            return json.load(answer)

    def title(self, link):
        """The name claude.ai and the phone list this link under."""
        return self.ask(NAMING_API + link).get('title')

    def rename(self, link, name):
        self.ask(NAMING_API + link, title=name)

    def owned(self, link):
        """True when the live login can see this Remote Control link, False when it cannot, None when unknown."""
        try:
            self.ask(API + link)
            return True
        except urllib.error.HTTPError as e:
            return False if e.code == 404 else None
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
            return None

    def notices(self, session_id, tail=2 * 1024 * 1024):
        """[(time, text)] of the Remote Control lines Claude Code wrote into its transcript (its tail), oldest first."""
        paths = glob.glob(os.path.join(PROJECTS, '*', f'{session_id}.jsonl'))
        if not paths:
            return []
        with open(paths[0], 'rb') as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - tail))
            data = f.read().decode('utf-8', 'replace')
        out = []
        for line in data.splitlines():
            if 'Remote Control' not in line:
                continue
            try:
                d = json.loads(line)
                at = datetime.fromisoformat(d['timestamp'].replace('Z', '+00:00')).timestamp()
            except (ValueError, KeyError, TypeError, AttributeError):
                continue
            if d.get('type') == 'system' and isinstance(d.get('content'), str) and 'Remote Control' in d['content']:
                out.append((at, d['content']))
        return sorted(out, key=lambda line: line[0])  # a session relinked mid-turn writes them out of order

    def reachable(self):
        """Anthropic answers (any reply but 403: a network edge refusing is what dropped the links)."""
        try:
            urllib.request.urlopen(urllib.request.Request(API, method='HEAD'), timeout=10).close()
            return True
        except urllib.error.HTTPError as e:
            return e.code != 403
        except (OSError, ValueError):
            return False

    def poke(self):
        """Touch ~/.claude/.credentials.json (time only, never created): every Claude Code drops its in-memory token."""
        try:
            os.utime(CREDENTIALS)
        except FileNotFoundError:
            pass  # without the file Claude Code reads the Keychain on each check anyway

    def typed_screen(self, pane):
        """The tmux pane's screen without dim text: Claude's greyed-out prompt suggestion is not something typed."""
        out = subprocess.run([TMUX, 'capture-pane', '-p', '-e', '-t', pane], capture_output=True, text=True,
                             timeout=10, check=True).stdout
        return ANSI.sub('', DIM.sub('', out))

    def sleep(self, seconds):
        time.sleep(seconds)

    def each(self, jobs):
        """Run the jobs at the same time and wait for all of them."""
        threads = [threading.Thread(target=job, daemon=True) for job in jobs]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

    def now(self):
        return time.time()


class Relinker:
    def __init__(self, io=None, pickup=PICKUP, limit=LIMIT, poll=POLL):
        self.io = io or SystemIO()
        self.pickup, self.limit, self.poll = pickup, limit, poll
        self.accounts = lambda: ()  # the user's own Claude sign-ins (emails); the service fills this in
        self.answering = threading.Lock()  # a relink and a poll must not both press keys in the same question
        self.linked = {}  # pid -> the conversation it was last seen holding a link in (see drops)

    def remote_sessions(self):
        """Running Claude Code sessions that have a Remote Control link: {pid: record}."""
        return {r['pid']: r for r in self.io.records()
                if r.get('bridgeSessionId') and isinstance(r.get('pid'), int) and self.io.alive(r['pid'])}

    def dropped_sessions(self):
        """Sessions whose link Claude Code itself dropped and nobody brought back: {pid: record}."""
        return {pid: r for pid, (r, _) in self.drops().items()}

    @staticmethod
    def link_name(record):
        """The session's name; a branch Claude Code made itself keeps the name the user knows from the phone."""
        name = record.get('name')
        if not (name or '').endswith('(Branch)'):
            return name
        former = [f.get('name') for f in record.get('formerNames') or [] if isinstance(f, dict)]  # newest first
        return next((n for n in former if n and not n.endswith('(Branch)')), name)  # a branch can be branched again

    @staticmethod
    def takes_a_name(record):
        """Whether its /remote-control takes the session's name. From Claude Code 2.1.347 the text after it is sent to
        Claude as a message (2026-12-25: two sessions were messaged their own name and listed as "Chat on <host>");
        /remote-control alone registers under the session's own name there. An unknown version gets no text."""
        numbers = re.match(r'(\d+)\.(\d+)\.(\d+)', str(record.get('version') or ''))
        return bool(numbers) and tuple(map(int, numbers.groups())) < (2, 1, 347)

    def drops(self):
        """{pid: (record, when)} for sessions whose last Remote Control line is Claude Code dropping the link on its
        own: an account switch, or the network (2026-11-12 08:04-08:07 HKT a network edge answered 403 for 3 minutes
        and all five sessions gave up). A link the user disconnected (/remote-control, a local-command line) or one
        another device took over (409) is left alone.
        Also a session that moved to another conversation and lost its link on the way: after an account switch Claude
        Code can go on in a "(Branch)" of the conversation, which starts without one (2026-12-24 10:18, 2.5 min after
        the switch's relink had worked). Not when that conversation is open in a second terminal: the link is that
        one's."""
        out = {}
        records = [r for r in self.io.records() if isinstance(r.get('pid'), int) and self.io.alive(r['pid'])]
        self.linked = {pid: sid for pid, sid in self.linked.items() if any(r['pid'] == pid for r in records)}
        for r in records:
            if r.get('kind', 'interactive') != 'interactive' or not r.get('sessionId'):
                continue
            if r.get('bridgeSessionId'):
                self.linked[r['pid']] = r['sessionId']
                continue
            if self.linked.get(r['pid'], r['sessionId']) != r['sessionId']:
                if not any(o['pid'] != r['pid'] and o.get('sessionId') == r['sessionId'] for o in records):
                    out[r['pid']] = (r, 'moved')
                continue
            held = self.linked.pop(r['pid'], None)
            try:
                lines = self.io.notices(r['sessionId'])
            except OSError:
                continue
            if lines and lines[-1][1].startswith('Remote Control disconnected') and TAKEN_OVER not in lines[-1][1]:
                out[r['pid']] = (r, lines[-1][0])
            elif held and lines and lines[-1][1].startswith(REGISTERED):
                # it held a link here and nothing was written since: the "another account" question took it away
                # (2026-12-24). Turning it off by hand writes a line.
                self.linked[r['pid']] = held
                out[r['pid']] = (r, lines[-1][0])
        return out

    @staticmethod
    def owner_question(screen):
        """('ask' or 'confirm', the account it was started as, the account signed in now) when Claude Code's "another
        account" question is open at the bottom of the screen, else None. Text quoting it in a conversation has an
        input line below it."""
        screen = '\n'.join(screen.rstrip().splitlines()[-26:])
        start = max(screen.rfind(title) for title in OWNER_TITLES)
        if start < 0 or re.search(r'^❯', screen[start:], re.M):
            return None
        text = re.sub(r'\s+', '', screen[start:])
        ask, confirm = OWNER_ASK.search(text), OWNER_CONFIRM.search(text)
        if ask:
            return 'ask', ask[1].lower(), ask[2].lower()
        return ('confirm', confirm[2].lower(), confirm[1].lower()) if confirm else None

    def answer_owner(self, where):
        """Let a session go on under the new login ("Continue, and don't ask again"), only when both accounts are the
        user's own. None when no question is left, else an error code. Enter is pressed only on the row that is seen to be
        chosen, Esc never: it ends the session."""
        with self.answering:
            for _ in range(2):
                question = self.owner_question(self.bottom(where, 26))
                if not question:
                    return None
                own = {str(e).lower() for e in self.accounts() if e}
                if question[1] not in own or question[2] not in own:
                    return 'OTHER_ACCOUNT'
                key, chosen = ('down', OWNER_KEEP) if question[0] == 'ask' else ('up', OWNER_YES)
                for _ in range(4):
                    if chosen.search(self.bottom(where, 26)):
                        break
                    self.send(where, key)
                    self.io.sleep(1)
                screen = self.bottom(where, 26)
                if self.owner_question(screen) != question or not chosen.search(screen):
                    return 'MENU_UNEXPECTED'
                self.send(where, 'enter')
                self.io.sleep(4)
            return 'MENU_UNEXPECTED' if self.owner_question(self.bottom(where, 26)) else None

    def answer_owner_questions(self):
        """[(record, error or None)] for every session waiting behind that question. It comes up whenever a session next
        does something, often after the switch's relink is done."""
        out = []
        for r in self.io.records():
            if r.get('status') != 'waiting' or r.get('waitingFor') != 'dialog open' \
                    or not isinstance(r.get('pid'), int) or not self.io.alive(r['pid']):
                continue
            where = self.terminal(r)
            try:
                if where and self.owner_question(self.bottom(where, 26)):
                    out.append((r, self.answer_owner(where)))
            except (OSError, ValueError, subprocess.SubprocessError):
                continue  # looked at again at the next poll
        return out

    def prompt_empty(self, where):
        """Its input line holds nothing: a draft is never sent along with /remote-control."""
        if self.owner_question(self.bottom(where, 26)) and self.answer_owner(where):
            return False  # never Esc here: it ends the session
        screen = self.io.typed_screen(where)
        shown = '\n'.join(screen.rstrip().splitlines()[-14:])
        if NOTICE.search(shown) or LIMIT_MENU.search(shown):
            self.send(where, 'esc')
            self.io.sleep(1)
            screen = self.io.typed_screen(where)
        return bool(EMPTY_PROMPT.search('\n'.join(screen.rstrip().splitlines()[-14:])))

    def terminal(self, record):
        """The session's tmux pane, or None outside tmux. A terminal started from inside tmux passes TMUX on, so a
        session in another app can be recorded with a pane that holds a different session: it counts only when the
        process really runs there (2026-11-25 a session's /remote-control was typed into another session's pane)."""
        if not record.get('tmux'):
            return None
        pane = record['tmux'].split(':', 1)[-1].split('.', 1)[-1]  # 'claude:@0.%0' -> '%0'
        try:
            return pane if self.io.in_pane(pane, record.get('pid')) else None
        except (OSError, ValueError, subprocess.SubprocessError):
            return None

    def send(self, where, key=None, text=None):
        if text:
            self.io.tmux(where, text, literal=True)
        self.io.tmux(where, KEYS[key or 'enter'])

    def bottom(self, where, lines=14):
        return '\n'.join(self.io.screen(where).rstrip().splitlines()[-lines:])

    def reregister(self, where, record):
        """None when done, else an error code (the screen was not what the next key expects).
        Where /remote-control takes a name it goes on every one: a connected session ignores it and opens the menu, a
        disconnected one (Claude Code drops the link itself when it notices the account change) registers under it.
        A newer Claude Code registers under the session's own name, so a branch is given its old name back first."""
        name = ' '.join((self.link_name(record) or '').split())
        command = '/remote-control'
        if name and self.takes_a_name(record):
            command += f' {name}'
        elif name and name != record.get('name'):
            self.send(where, text=f'/rename {name}')
            self.io.sleep(2)
        self.send(where, text=command)
        self.io.sleep(3)
        if MENU in self.bottom(where):  # it still holds a link (the old account's): disconnect it first
            self.send(where, 'up')
            self.send(where, 'up')
            self.io.sleep(1)
            if not SELECTED_DISCONNECT.search(self.bottom(where)):
                self.send(where, 'esc')
                return 'MENU_UNEXPECTED'
            self.send(where, 'enter')
            self.io.sleep(3)
            if MENU in self.bottom(where):
                self.send(where, 'esc')
                return 'MENU_UNEXPECTED'
            self.send(where, text=command)
        self.io.sleep(8)
        if MENU in self.bottom(where):  # connected already (nothing to disconnect after all): just close the menu
            self.send(where, 'esc')
        return None

    def keep_name(self, link, name):
        """True once claude.ai lists the link under the session's name. A conversation begun under another account is
        listed as "Chat on <host>": Claude Code keeps its name to itself there, /rename included (2026-12-25)."""
        name = ' '.join((name or '').split())
        for _ in range(ATTEMPTS if name else 0):
            try:
                if self.io.title(link) == name:
                    return True
                self.io.rename(link, name)
            except (OSError, ValueError, KeyError, TypeError, AttributeError, subprocess.SubprocessError):
                pass
            self.io.sleep(3)
        try:
            return not name or self.io.title(link) == name
        except (OSError, ValueError, KeyError, TypeError, AttributeError, subprocess.SubprocessError):
            return False

    def stopped_sessions(self):
        """Idle running sessions whose last message is the usage-limit error: {pid: (record, error uuid)}."""
        out = {}
        for r in self.io.records():
            if r.get('status') != 'idle' or not r.get('sessionId') or not isinstance(r.get('pid'), int):
                continue
            try:
                uuid, hit = self.io.last_message(r['sessionId'])
            except (OSError, ValueError):
                continue
            if hit and self.io.alive(r['pid']):
                out[r['pid']] = (r, uuid)
        return out

    def last_reply(self, session_id):
        return self.io.last_reply(session_id)

    def last_error(self, session_id):
        return self.io.last_error(session_id)

    def sessions(self):
        """[(record, hit_limit, last written)] for every running session (the page's session picker)."""
        out = []
        for r in self.io.records():
            if r.get('sessionId') and isinstance(r.get('pid'), int) and self.io.alive(r['pid']):
                try:
                    out.append((r, self.io.last_message(r['sessionId'])[1], self.io.stopped_at(r['sessionId'])))
                except (OSError, ValueError):
                    continue
        return out

    def session(self, session_id):
        """(record, hit_limit) of the running session with this id, or None when it ended."""
        for r in self.io.records():
            if r.get('sessionId') == session_id and isinstance(r.get('pid'), int) and self.io.alive(r['pid']):
                return r, self.io.last_message(session_id)[1]
        return None

    def stopped_at(self, record):
        return self.io.stopped_at(record['sessionId'])

    def last_output(self, record):
        return self.io.last_output(record['sessionId'])

    def resume(self, record, text='continue'):
        """Type "continue" (or the user's own text) into a stopped session. None when typed, else an error code. Only at an empty prompt:
        a draft or a menu (e.g. Claude's own rate-limit options) on screen is left alone and reported."""
        where = self.terminal(record)
        if not where:
            return 'NO_TERMINAL'
        try:
            screen = self.io.typed_screen(where)
            if not EMPTY_PROMPT.search('\n'.join(screen.rstrip().splitlines()[-14:])):
                return 'PROMPT_NOT_READY'
            self.send(where, text=text)
        except (OSError, ValueError, subprocess.SubprocessError):
            return 'TYPE_FAILED'
        return None

    def run(self, report, before=None, stop=lambda: False):
        """Re-register every remote-controlled session; report(record, link_or_None, error_or_None) per session.
        `before`: the sessions noted just before the switch (otherwise they are looked up now); sessions an earlier
        switch left without a link are added. `stop`: true once a newer switch
        started its own run (2026-10-14 12:51-12:56 three runs overlapped, typing into the same sessions)."""
        pending = dict(before) if before is not None else self.remote_sessions()
        try:
            pending.update({pid: r for pid, r in self.dropped_sessions().items() if pid not in pending})
        except (OSError, ValueError):
            pass
        if not pending:
            return
        try:
            self.io.poke()
        except OSError:
            pass
        self.io.sleep(self.pickup)
        started = self.io.now()
        self.io.each([lambda pid=pid: self.relink_one(pid, report, stop, started) for pid in pending])

    def relink_one(self, pid, report, stop, started):
        """One session, alongside the others: tried every poll until it is re-registered or the time limit passes."""
        waiting, attempts = 'STILL_BUSY', 0
        while not stop():
            record = next((r for r in self.io.records() if r.get('pid') == pid), None)
            if record is None or not self.io.alive(pid):
                return  # the session ended
            where = self.terminal(record)
            if not where:
                return report(record, None, 'NO_TERMINAL')
            # a busy session is not waited for: /remote-control runs mid-turn (an "immediate" command)
            try:
                if not self.prompt_empty(where):
                    waiting = 'PROMPT_NOT_READY'
                else:
                    before = record.get('bridgeSessionId')
                    attempts += 1
                    waiting = self.reregister(where, record)
                    if not waiting:
                        after = next((r for r in self.io.records() if r.get('pid') == pid), {}).get('bridgeSessionId')
                        if not after or after == before:
                            waiting = 'NOT_RELINKED'
                        elif self.io.owned(after) is False:
                            waiting = 'OLD_LOGIN'  # registered under the previous account
                        else:
                            named = self.keep_name(after, self.link_name(record))
                            return report(record, after, None if named else 'NAME_NOT_SET')
                    if attempts >= ATTEMPTS:
                        return report(record, None, waiting)
            except (OSError, ValueError, subprocess.SubprocessError):
                # a send that failed is tried again at the next poll
                waiting = 'TYPE_FAILED'
            if self.io.now() - started > self.limit:
                return report(record, None, waiting)
            self.io.sleep(self.poll)
