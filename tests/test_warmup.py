import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'daemon'))
import isolation  # noqa: F401  (no real Codex/agy helpers in tests)
from service import Service, WARM_DELAY
import quota
from quota import QuotaError, QuotaClient
from codex import CodexAccounts
import json
from unittest.mock import patch
from test_priority import grow, H


def codex(remaining, reset_in, active=False):
    return {'status': 'OK', 'active': active,
            '5h': {'used_percent': 100 - remaining, 'remaining_percent': remaining, 'reset_at': time.time() + reset_in},
            'weekly': {'used_percent': 10, 'remaining_percent': 90, 'reset_at': time.time() + 100 * H}}


class WarmupTests(unittest.TestCase):
    """An idle account whose 5 h window is back to 100 % but not counting down gets one tiny prompt."""
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        profiles = Mock()
        profiles.list.return_value = {k: {} for k in 'ABC'}
        profiles.active.return_value = 'A'
        self.broker, self.codex, self.busy, self.client = Mock(), Mock(), Mock(return_value=[]), Mock()
        self.codex.quota.return_value = {'profiles': {}, 'active': None}
        self.s = Service(self.temp.name, profiles, self.client, self.broker, self.busy, codex=self.codex,
                         watch_io=Mock(codex_working=Mock(return_value=[])))
        self.s.config['participants'] = list('ABC')
        self.s.active = 'A'
        self.s.rows = {'A': grow('A', 50, 50), 'B': grow('B', 100, 80, five_reset=5 * H),
                       'C': grow('C', 90, 80, five_reset=3 * H)}
        self.s.codex_state.update(active='CODEX_A', profiles={
            'CODEX_A': codex(90, 3 * H, active=True), 'CODEX_B': codex(100, 5 * H), 'CODEX_C': codex(40, 2 * H)})
        self.now = time.time()

    def run_at(self, later):
        self.s.warm_idle(self.now + later)

    def test_waits_a_minute_then_warms_idle_gemini_and_codex_accounts(self):
        self.run_at(0)
        self.client.warm.assert_not_called()
        self.run_at(WARM_DELAY + 1)
        self.run_at(WARM_DELAY + 2)
        self.client.warm.assert_called_once_with('B', [])
        self.codex.warm.assert_called_once_with('CODEX_B')
        kinds = [(e['kind'], e.get('selected')) for e in self.s.events]
        self.assertIn(('warmed', 'B'), kinds)
        self.assertIn(('codex_warmed', 'CODEX_B'), kinds)

    def test_a_plan_without_a_5h_window_is_warmed_by_its_weekly_one(self):
        # 2026-11-12: CODEX_C (ChatGPT Pro) reports weekly only; it sat at 100 % with its week not started, never warmed
        week = 7 * 24 * H
        self.s.codex_state['profiles']['CODEX_B'] = codex(40, 2 * H)
        self.s.codex_state['profiles']['CODEX_C'] = {'status': 'OK', 'active': False, '5h': None, 'weekly': {
            'used_percent': 0, 'remaining_percent': 100, 'reset_at': time.time() + week}}
        self.s.rows['B'] = grow('B', None, 100, weekly_reset=week)
        self.s.rows['B']['groups'][0]['windows']['5h'] = None
        self.run_at(0); self.run_at(WARM_DELAY + 1); self.run_at(WARM_DELAY + 2)
        self.codex.warm.assert_called_once_with('CODEX_C')
        self.client.warm.assert_called_once_with('B', [])

    def test_a_weekly_only_window_already_counting_is_left_alone(self):
        self.s.codex_state['profiles']['CODEX_B'] = codex(40, 2 * H)
        self.s.codex_state['profiles']['CODEX_C'] = {'status': 'OK', 'active': False, '5h': None, 'weekly': {
            'used_percent': 0, 'remaining_percent': 100, 'reset_at': time.time() + 3 * 24 * H}}
        self.run_at(0); self.run_at(WARM_DELAY + 1); self.run_at(WARM_DELAY + 2)
        self.codex.warm.assert_not_called()

    def test_counting_accounts_and_busy_live_accounts_are_left_alone(self):
        self.s.watch_io.codex_working.return_value = ['turn:1']
        self.run_at(0); self.run_at(WARM_DELAY + 1); self.run_at(WARM_DELAY + 2)
        warmed = [c.args[0] for c in self.client.warm.call_args_list + self.codex.warm.call_args_list]
        self.assertNotIn('A', warmed); self.assertNotIn('C', warmed)
        self.assertNotIn('CODEX_A', warmed); self.assertNotIn('CODEX_C', warmed)

    def test_idle_live_account_is_warmed_too(self):
        # Only one usable Codex account left and it is the live one: its idle clock must start as well.
        self.s.codex_state['profiles']['CODEX_B']['weekly']['remaining_percent'] = 0
        self.s.codex_state['profiles']['CODEX_A'] = codex(100, 5 * H, active=True)
        self.s.rows['A'] = grow('A', 100, 50, five_reset=5 * H)
        self.s.rows['B'] = grow('B', 80, 50)
        for later in (0, WARM_DELAY + 1, WARM_DELAY + 2):
            self.run_at(later)
        self.codex.warm.assert_called_once_with('CODEX_A')
        self.client.warm.assert_called_once_with('A', [])

    def test_no_gemini_warm_up_while_nobody_is_live(self):
        # 2026-11-14 22:04: a warm-up over an empty live item left agy signed out afterwards
        self.s.active = None
        self.run_at(0)
        self.run_at(WARM_DELAY + 1)
        self.client.warm.assert_not_called()
        self.codex.warm.assert_called_once_with('CODEX_B')

    def test_gemini_is_warmed_while_agy_is_open(self):
        # 2026-12-01: an agy left open since the day before made every warm-up answer BUSY; none was warmed for ~20 h
        self.busy.return_value = ['agy:46174']
        self.s.rows['B']['groups'][0]['models'] = ['Gemini 4 Hydrogen']
        self.run_at(0); self.run_at(WARM_DELAY + 1)
        self.client.warm.assert_called_once_with('B', ['Gemini 4 Hydrogen'])
        self.broker.warm.assert_not_called()
        self.assertIn(('warmed', 'B'), [(e['kind'], e.get('selected')) for e in self.s.events])

    def test_busy_helper_is_retried_next_poll_without_event(self):
        self.codex.warm.side_effect = [QuotaError('WARM_BUSY'), {'status': 'PASS'}]
        self.run_at(0); self.run_at(WARM_DELAY + 1); self.run_at(WARM_DELAY + 2)
        self.assertEqual(self.codex.warm.call_count, 2)
        self.assertNotIn('codex_warm_failed', [e['kind'] for e in self.s.events])

    def test_failure_is_recorded_and_not_retried_every_poll(self):
        self.client.warm.side_effect = QuotaError('WARM_FAILED')
        self.run_at(0); self.run_at(WARM_DELAY + 1); self.run_at(WARM_DELAY + 2); self.run_at(WARM_DELAY + 3)
        self.assertEqual(self.client.warm.call_count, 1)
        self.assertIn('warm_failed', [e['kind'] for e in self.s.events])

    def test_switch_off_per_provider(self):
        self.s.warmup_set({'provider': 'gemini', 'enabled': False})
        self.run_at(0); self.run_at(WARM_DELAY + 1)
        self.client.warm.assert_not_called()
        self.codex.warm.assert_called_once_with('CODEX_B')
        self.assertEqual(self.s.status()['warmup'], {'gemini': False, 'codex': True, 'claude': True})

    def test_setting_survives_restart(self):
        self.s.warmup_set({'provider': 'codex', 'enabled': False})
        again = Service(self.temp.name, Mock(list=Mock(return_value={}), active=Mock(return_value=None)), Mock(),
                        Mock(), Mock(return_value=[]), codex=self.codex, watch_io=Mock())
        self.assertEqual(again.status()['warmup'], {'gemini': True, 'codex': False, 'claude': True})

    def test_no_warm_up_during_switch_or_enrollment(self):
        self.s.switching = True
        self.s.codex_state['switching'] = True
        self.run_at(0); self.run_at(WARM_DELAY + 1)
        self.client.warm.assert_not_called()
        self.codex.warm.assert_not_called()

    def test_a_window_seen_reset_at_its_known_time_is_warmed_at_once(self):
        # CLAUDE_B 2026-11-10: reset 14:00, warmed 14:04:48 (slow Claude polls + a minute's wait for a second look)
        self.s.claude_state['profiles'] = {'CLAUDE_B': {'status': 'OK', '5h': {'remaining_percent': 70,
                                                                               'reset_at': self.now + 100},
                                                        'weekly': {'remaining_percent': 90}}}
        self.s.warmup_set({'provider': 'gemini', 'enabled': False})
        self.s.warmup_set({'provider': 'codex', 'enabled': False})
        self.run_at(0)
        self.assertEqual(self.s.warm_refill_in(self.now), (110, 'claude'))  # the poll loop looks right after it
        self.s.claude_state['profiles']['CLAUDE_B']['5h'] = {'remaining_percent': 100, 'reset_at': None}
        self.s.claude = Mock()
        self.run_at(110)
        self.s.claude.warm.assert_called_once_with('CLAUDE_B')
        self.assertEqual(self.s.warm_refill_in(self.now + 110), (None, None))

    def test_no_early_poll_for_a_provider_with_warm_up_off(self):
        self.s.warmup_set({'provider': 'gemini', 'enabled': False})
        self.run_at(0)
        self.assertEqual(self.s.warm_refill_in(self.now)[1], 'codex')
        self.s.warmup_set({'provider': 'codex', 'enabled': False})
        self.assertEqual(self.s.warm_refill_in(self.now), (None, None))


def proc(code=0, out=None, err=b''):
    return Mock(returncode=code, stdout=json.dumps(out).encode() if out is not None else b'', stderr=err)


class HelperWarmTests(unittest.TestCase):
    def codex(self, result):
        return CodexAccounts('/helper/codex-account', runner=Mock(return_value=result)).warm('CODEX_B')

    def test_pass(self):
        self.assertEqual(self.codex(proc(0, {'status': 'PASS'}))['status'], 'PASS')

    def test_busy(self):
        with self.assertRaises(QuotaError) as e:
            self.codex(proc(1, err=b'ERROR: BUSY agy is running (pids [1]); warm up later\n'))
        self.assertEqual(str(e.exception), 'WARM_BUSY')

    def test_account_unavailable(self):
        with self.assertRaises(QuotaError) as e:
            self.codex(proc(3, {'status': 'PROFILE_ACTIVATED_BUT_ACCOUNT_UNAVAILABLE'}))
        self.assertEqual(str(e.exception), 'WARM_ACCOUNT_UNAVAILABLE')



class GeminiDirectWarmTests(unittest.TestCase):
    """Gemini is warmed by one tiny generateContent in the account's own name, never through agy / the Keychain."""
    def warm(self, models, answers):
        client = QuotaClient(Mock(read=Mock(return_value=({'refresh_token': 'r'}, None, 'id'))))
        client.access_token = Mock(return_value='access')
        sent = []

        def request(url, data, access=None, timeout=15):
            sent.append((url.rsplit(':', 1)[1], data))
            answer = answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer
        with patch('quota.request', side_effect=request):
            return client.warm('GEMINI_A', models), sent

    def test_one_tiny_prompt_on_the_accounts_cheapest_listed_model(self):
        result, sent = self.warm(['Gemini 4 Hydrogen'], [{'cloudaicompanionProject': 'p1'}, {'response': {}}])
        self.assertEqual(result['status'], 'PASS')
        self.assertEqual([u for u, _ in sent], ['loadCodeAssist', 'generateContent'])
        self.assertEqual((sent[1][1]['model'], sent[1][1]['project']), ('gemini-4-hydrogen-low', 'p1'))
        result, sent = self.warm(['Gemini 3.8 Flash'], [{'cloudaicompanionProject': 'p1'}, {'response': {}}])
        self.assertEqual(sent[1][1]['model'], 'gemini-3.8-flash-low')

    def test_a_stale_access_token_is_refreshed_once(self):
        result, sent = self.warm([], [{'cloudaicompanionProject': 'p1'}, QuotaError('QUOTA_HTTP_401'),
                                      {'cloudaicompanionProject': 'p1'}, {'response': {}}])
        self.assertEqual(result['status'], 'PASS')
        self.assertEqual(len(sent), 4)

    def test_failures_are_warm_errors(self):
        with self.assertRaises(QuotaError) as e:
            self.warm([], [{'cloudaicompanionProject': 'p1'}, QuotaError('QUOTA_HTTP_429')])
        self.assertEqual(str(e.exception), 'WARM_HTTP_429')

    def test_only_googles_endpoints_are_reachable(self):
        with self.assertRaises(QuotaError):
            quota.request('https://example.com/x', {})


if __name__ == '__main__':
    unittest.main()
