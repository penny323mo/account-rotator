import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'daemon'))
import isolation  # noqa: F401
import login_tabs
from service import Service


class ScriptTests(unittest.TestCase):
    def test_only_the_tools_own_sign_in_pages_are_matched(self):
        agy = login_tabs.script('Safari', ['agy'])
        self.assertIn('u contains "client_id=1071006060591"', agy)
        self.assertIn('u starts with "https://antigravity.google/oauth-callback"', agy)
        self.assertNotIn('9d1c250a', agy)
        both = login_tabs.script('Safari', ['agy', 'claude'])
        self.assertIn('u contains "9d1c250a-e61b-44d9-88ed-5944d1962f5e"', both)
        self.assertIn('if application "Safari" is running', both)  # a closed browser is never started

    def test_counts_what_each_browser_closed_and_never_raises(self):
        run = Mock(side_effect=[Mock(returncode=0, stdout='6\n'), OSError()])
        self.assertEqual(login_tabs.close(['agy'], run), 6)
        self.assertEqual(run.call_count, 2)
        run = Mock()
        self.assertEqual(login_tabs.close([], run), 0)
        run.assert_not_called()

    def test_a_browser_that_refused_or_did_not_answer_is_not_asked_again_soon(self):
        login_tabs.held.clear()
        self.addCleanup(login_tabs.held.clear)
        import subprocess
        run = Mock(side_effect=[Mock(returncode=1, stdout='', stderr='execution error: Not authorized to send Apple '
                                                                        'events to Safari. (-1743)'),
                                subprocess.TimeoutExpired('osascript', 30)])
        self.assertEqual(login_tabs.close(['agy'], run), 0)
        run = Mock()
        self.assertEqual(login_tabs.close(['agy'], run), 0)
        run.assert_not_called()  # Safari refused, Chrome's question is still open


class ServiceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        profiles = Mock(list=Mock(return_value={}), active=Mock(return_value=None))
        self.s = Service(self.temp.name, profiles, Mock(), Mock(), Mock(return_value=[]))

    def test_pages_are_closed_only_for_tools_whose_sign_in_works(self):
        # 2026-12-10: while the Keychain stalled, agy had no live account; afterwards its pages were leftovers
        close = Mock(return_value=8)
        self.s.active, self.s.claude_state['active'] = None, None
        self.assertEqual(self.s.close_login_tabs(close), 0)
        close.assert_not_called()
        self.s.active, self.s.claude_state['active'] = 'GEMINI_F', 'CLAUDE_B'
        self.assertEqual(self.s.close_login_tabs(close), 8)
        close.assert_called_once_with(['agy', 'claude'])
        self.assertEqual((self.s.events[-1]['kind'], self.s.events[-1]['count']), ('login_tabs_closed', 8))

    def test_not_while_that_tool_has_an_account_being_added(self):
        self.s.active, self.s.claude_state['active'] = 'GEMINI_F', 'CLAUDE_B'
        self.s.enrolling = {'provider': 'claude'}
        self.assertEqual(self.s.login_tabs_kinds(), ['agy'])
        self.s.enrolling, self.s.recovery_required = {'provider': 'gemini'}, True
        self.assertEqual(self.s.login_tabs_kinds(), ['claude'])

    def test_nothing_closed_means_no_event(self):
        self.s.active = 'GEMINI_F'
        self.s.close_login_tabs(Mock(return_value=0))
        self.assertNotIn('login_tabs_closed', [e['kind'] for e in self.s.events])


if __name__ == '__main__':
    unittest.main()
