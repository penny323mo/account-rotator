"""What Codex itself noted about a thread (its SQLite files in ~/.codex), for a conversation file the service may not open:
macOS refuses a background service the files on an external disk (2026-12-29). Read only."""
import json
import re
import sqlite3
import time
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

ENDED = {'completed': 'task_complete', 'interrupted': 'turn_aborted', 'inProgress': 'task_started'}


def thread_of(path):
    m = re.search(r'([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})\.jsonl$', str(path))
    return m.group(1) if m else None


class CodexIndex:
    def __init__(self, home):
        self.home = Path(home)

    def rows(self, name, sql, *args):
        """Rows of the newest <name>_<version>.sqlite; none when it is missing or not as expected."""
        files = [(int(m.group(1)), p) for p in self.home.glob(f'{name}_*.sqlite')
                 if (m := re.fullmatch(name + r'_(\d+)\.sqlite', p.name))]
        if not files:
            return []
        path = max(files)[1]
        for _ in range(5):
            # Codex deletes the -wal file when it closes, and SQLite then refuses a read-only open; everything is in the
            # main file by then (2026-12-30 19:01 the switch closed Codex and found no thread to continue).
            closed = '' if Path(f'{path}-wal').exists() else '&immutable=1'
            try:
                with closing(sqlite3.connect(f'file:{quote(str(path))}?mode=ro{closed}', uri=True, timeout=2)) as db:
                    return db.execute(sql, args).fetchall()
            except sqlite3.Error as e:
                if 'no such' in str(e):
                    break
                time.sleep(0.1)  # Codex was just opening or closing it
        return []

    def meta(self, thread):
        """Like the first line of the conversation file, plus the model; None when Codex does not know the thread."""
        rows = self.rows('state', 'select cwd, model, thread_source, originator from threads where id = ?', thread)
        if not rows:
            return None
        cwd, model, source, originator = rows[0]
        return {'id': thread, 'cwd': cwd, 'model': model, 'thread_source': source, 'originator': originator,
                'parent_thread_id': source == 'subagent' or None}

    def turn(self, thread, start=0):
        """(last turn event, final message, error, ended at) of the last turn begun at byte `start` or later."""
        rows = self.rows('thread_history', 'select status, error_json, completed_at, final_agent_item_id from thread_turns '
                         'where thread_id = ? and rollout_byte_offset >= ? order by rollout_ordinal desc limit 1',
                         thread, start)
        if not rows:
            return None, None, None, None
        status, error, at, item = rows[0]
        if status == 'failed':
            try:
                error = json.loads(error or '{}') or {}
            except ValueError:
                error = {}
            return 'failed', None, error, at
        message = None
        if status == 'completed' and item:
            found = self.rows('thread_history', 'select item_json from thread_items where thread_id = ? and item_id = ?',
                              thread, item)
            message = self.text(found[0][0]) if found else None
        return ENDED.get(status), message, None, at

    @staticmethod
    def text(item):
        try:
            return json.loads(item).get('text') or None
        except (ValueError, AttributeError):
            return None

    def last_output(self, thread):
        """([texts of the last round, newest first], timestamp)."""
        texts, at = [], None
        for kind, item, ms in self.rows(
                'thread_history', "select item_type, item_json, created_at_ms from thread_items where thread_id = ? "
                "and item_type in ('agentMessage', 'userMessage') order by rollout_ordinal desc limit 200", thread):
            if kind == 'userMessage':
                if texts:
                    break
                continue
            text = self.text(item)
            if text:
                texts.append(text)
                at = at or datetime.fromtimestamp(ms / 1000, timezone.utc).isoformat()
        return texts, at
