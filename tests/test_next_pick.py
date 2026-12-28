import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'daemon'))
import isolation  # noqa: F401  (no real Codex/agy/Claude helpers in tests)
from service import Service
from quota import QuotaError
from test_priority import grow, H


def codex(five, weekly, weekly_reset=100 * H):
    return {'status': 'OK', '5h': {'remaining_percent': five, 'reset_at': time.time() + 3 * H},
            'weekly': {'remaining_percent': weekly, 'reset_at': time.time() + weekly_reset}}


class PickCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        profiles = Mock()
        profiles.list.return_value = {k: {} for k in 'ABCD'}
        profiles.active.return_value = 'A'
        self.broker = Mock()
        self.broker.switch.side_effect = lambda label, **kw: {'selected': label}
        self.s = Service(self.temp.name, profiles, Mock(), self.broker, Mock(return_value=[]),
                         codex=Mock(quota=Mock(return_value={'profiles': {}, 'active': None})),
                         watch_io=Mock(codex_working=Mock(return_value=[])))
        self.s.config['participants'] = list('ABCD')
        self.s.set_enabled(True)
        self.s.active = 'A'
        # the rotator's own order picks C (earliest weekly reset)
        self.s.rows = {'A': grow('A', 1, 40), 'B': grow('B', 100, 80, weekly_reset=150 * H),
                       'C': grow('C', 100, 60, weekly_reset=60 * H), 'D': grow('D', 100, 0)}

    def pick(self, provider, label):
        return self.s.call('next.pick', {'provider': provider, 'label': label})


class NextPickTests(PickCase):
    """The next account picked by hand; the rotator's own order applies otherwise."""
    def test_the_picked_account_is_switched_to_and_the_pick_is_then_cleared(self):
        self.assertEqual(self.s.recommend(time.time()), 'C')
        status = self.pick('gemini', 'B')
        self.assertEqual((status['recommended'], status['next_pick']['gemini']), ('B', 'B'))
        self.s.tick()
        self.broker.switch.assert_called_once_with('B', close_all=True)
        self.s.clear_used_picks()
        self.assertIsNone(self.s.next_pick['gemini'])

    def test_a_picked_account_that_cannot_take_over_is_skipped_but_kept(self):
        self.pick('gemini', 'D')  # weekly used up
        self.s.tick()
        self.broker.switch.assert_called_once_with('C', close_all=True)
        self.assertEqual(self.s.next_pick['gemini'], 'D')

    def test_the_pick_survives_a_restart_and_can_be_handed_back(self):
        self.pick('gemini', 'B')
        self.assertEqual(json.loads((Path(self.temp.name) / 'next_pick.json').read_text())['gemini'], 'B')
        again = Service(self.temp.name, self.s.profiles, Mock(), self.broker, Mock(return_value=[]),
                        codex=Mock(quota=Mock(return_value={'profiles': {}, 'active': None})),
                        watch_io=Mock(codex_working=Mock(return_value=[])))
        self.assertEqual(again.next_pick['gemini'], 'B')
        self.pick('gemini', None)
        self.assertIsNone(self.s.next_pick['gemini'])
        self.assertEqual([e['kind'] for e in self.s.events][-2:], ['next_picked', 'next_pick_cleared'])

    def test_the_live_account_or_an_unknown_one_cannot_be_picked(self):
        for label in ('A', 'Z'):
            with self.assertRaises(QuotaError):
                self.pick('gemini', label)
        with self.assertRaises(QuotaError):
            self.pick('nope', 'B')

    def test_codex_and_claude_suggestions_follow_the_pick(self):
        rows = {'CODEX_A': codex(10, 50), 'CODEX_B': codex(100, 90, 150 * H), 'CODEX_C': codex(100, 60, 60 * H)}
        self.s.codex_state.update(active='CODEX_A', profiles=rows)
        now = time.time()
        self.assertEqual(self.s.recommend_other(self.s.codex_state, now), 'CODEX_C')
        self.pick('codex', 'CODEX_B')
        self.assertEqual(self.s.recommend_other(self.s.codex_state, now), 'CODEX_B')
        self.s.claude_state.update(active='CLAUDE_A', profiles={
            'CLAUDE_A': codex(10, 50), 'CLAUDE_B': codex(100, 90, 150 * H), 'CLAUDE_C': codex(100, 60, 60 * H)})
        self.pick('claude', 'CLAUDE_B')
        self.assertEqual(self.s.recommend_other(self.s.claude_state, now), 'CLAUDE_B')
        self.s.codex_state['active'] = 'CODEX_B'
        self.s.clear_used_picks()
        self.assertEqual(self.s.next_pick, {'gemini': None, 'codex': None, 'claude': 'CLAUDE_B'})


class RotationOffTests(PickCase):
    """An account taken out of the rotation: never the next one, still there for a switch by hand."""
    def off(self, provider, label, enabled=False):
        return self.s.call('rotation.set', {'provider': provider, 'label': label, 'enabled': enabled})

    def others(self):
        self.s.codex_state.update(active='CODEX_A', profiles={
            'CODEX_A': codex(10, 50), 'CODEX_B': codex(100, 90, 150 * H), 'CODEX_C': codex(100, 60, 60 * H)})
        self.s.claude_state.update(active='CLAUDE_A', profiles={
            'CLAUDE_A': codex(10, 50), 'CLAUDE_B': codex(100, 90, 150 * H), 'CLAUDE_C': codex(100, 60, 60 * H)})

    def test_a_gemini_account_off_is_not_switched_to_until_it_is_back(self):
        status = self.off('gemini', 'C')
        self.assertEqual((status['recommended'], status['rotation_off']['gemini']), ('B', ['C']))
        self.assertEqual(status['config']['participants'], ['A', 'B', 'D'])  # the same list as in the settings
        self.s.tick()
        self.broker.switch.assert_called_once_with('B', close_all=True)
        status = self.off('gemini', 'C', True)
        self.assertEqual((status['recommended'], status['rotation_off']['gemini']), ('C', []))

    def test_codex_and_claude_accounts_off_are_not_suggested(self):
        self.others()
        self.assertEqual(self.off('codex', 'CODEX_C')['codex']['recommended'], 'CODEX_B')
        status = self.off('claude', 'CLAUDE_C')
        self.assertEqual(status['claude']['recommended'], 'CLAUDE_B')
        self.assertEqual(status['rotation_off'], {'gemini': [], 'codex': ['CODEX_C'], 'claude': ['CLAUDE_C']})
        self.assertEqual(self.off('codex', 'CODEX_C', True)['codex']['recommended'], 'CODEX_C')

    def test_codex_auto_switch_skips_an_account_that_is_off(self):
        self.others()
        self.s.codex_state['profiles']['CODEX_A'] = codex(0, 50)
        self.s.codex_state['auto'] = True
        self.s.codex_switch_continuing = Mock()
        self.off('codex', 'CODEX_C')
        self.s.codex_auto(time.time())
        self.s.codex_switch_continuing.assert_called_once_with('CODEX_B', 'automatic')

    def test_off_survives_a_restart(self):
        self.others()
        self.off('codex', 'CODEX_C')
        again = Service(self.temp.name, self.s.profiles, Mock(), self.broker, Mock(return_value=[]),
                        codex=Mock(quota=Mock(return_value={'profiles': {}, 'active': None})),
                        watch_io=Mock(codex_working=Mock(return_value=[])))
        self.assertEqual(again.rotation_off['codex'], ['CODEX_C'])

    def test_off_ends_a_pick_and_cannot_be_picked(self):
        self.others()
        for provider, label in (('gemini', 'B'), ('codex', 'CODEX_B')):
            self.pick(provider, label)
            self.assertIsNone(self.off(provider, label)['next_pick'][provider])
            with self.assertRaises(QuotaError):
                self.pick(provider, label)

    def test_off_can_still_be_scheduled(self):
        self.off('gemini', 'B')
        self.s.call('schedule.add', {'provider': 'gemini', 'label': 'B', 'at': time.time() + 600})
        self.assertEqual(self.s.schedules[0]['label'], 'B')

    def test_one_account_always_stays_in_the_rotation(self):
        self.others()
        for provider, labels in (('gemini', 'ABCD'), ('codex', ['CODEX_A', 'CODEX_B', 'CODEX_C'])):
            for label in labels[:-1]:
                self.off(provider, label)
            with self.assertRaisesRegex(QuotaError, 'SELECT_AT_LEAST_ONE_KNOWN_PROFILE'):
                self.off(provider, labels[-1])

    def test_bad_requests_are_refused(self):
        for params in ({'provider': 'nope', 'label': 'B', 'enabled': False}, {'provider': 'gemini', 'label': 'Z', 'enabled': False},
                       {'provider': 'gemini', 'label': 'B', 'enabled': 0}, {'provider': ['x'], 'label': 'B', 'enabled': False}):
            with self.assertRaises(QuotaError):
                self.s.call('rotation.set', params)

    def test_a_live_account_that_is_off_is_still_left_when_it_runs_out(self):
        self.off('gemini', 'A')
        self.s.tick()
        self.broker.switch.assert_called_once_with('C', close_all=True)

    def test_off_is_not_warmed_up(self):
        self.others()
        self.s.warmup.update(gemini=True, codex=True, claude=True)
        self.off('codex', 'CODEX_C')
        self.off('claude', 'CLAUDE_C')
        self.off('gemini', 'C')
        warmed = {label for _, label, _, _ in self.s.warm_candidates(time.time())}
        self.assertFalse(warmed & {'C', 'CODEX_C', 'CLAUDE_C'})
        self.assertLessEqual({'B', 'CODEX_B', 'CLAUDE_B'}, warmed)

    def test_off_follows_a_rename_and_ends_with_a_removal(self):
        self.others()
        self.s.adder = Mock()
        self.off('codex', 'CODEX_C')
        self.s.call('accounts.rename', {'provider': 'codex', 'label': 'CODEX_C', 'new': 'CODEX_D'})
        self.assertEqual(self.s.rotation_off['codex'], ['CODEX_D'])
        self.s.call('accounts.remove', {'provider': 'codex', 'label': 'CODEX_D'})
        self.assertEqual(self.s.rotation_off['codex'], [])


if __name__ == '__main__':
    unittest.main()
