import json, tempfile, unittest
from pathlib import Path

from reauth import ReauthError
from resets import (CLAUDE_STATUS_URL, CONSUME_URL, CREDITS_URL,
                    BankedResets, claude_grants, fable_grants, fable_summary, summary)


class FakeProxy:
    def __init__(self, items, responses=(), next_grant=None):
        self.items, self.responses, self.next_grant = items, list(responses), next_grant
        self.posts, self.cooldowns = [], []

    def _reply(self):
        result = self.responses.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    def codex_call(self, auth_index, account_id, method, url, body=None):
        if url == CREDITS_URL:
            return 200, {'credits': self.items}
        assert (method, url) == ('POST', CONSUME_URL), (method, url)
        self.posts.append(body)
        return self._reply()

    claude_profile = lambda self, _: {'uuid': 'org-1'}

    def claude_call(self, auth_index, method, url, body=None):
        if url == CLAUDE_STATUS_URL:
            return 200, {'cedar_ember': {'eligible': True, 'grants': self.items, 'next_grant_id': self.next_grant}}
        assert (method, url) == ('POST', 'https://api.anthropic.com/api/organizations/org-1/reset_rate_limits'), (method, url)
        self.posts.append(body)
        status, data = self._reply()
        if data.get('result') == 'reset':
            self.items = [i for i in self.items if i['id'] != body['grant_id']]
        return status, data

    def manage(self, path, method='GET', body=None):
        assert path == '/routing/cooldown/reset', path
        self.cooldowns.append(body['auth_index'])
        return {'status': 'ok'}


def grant(identifier, left=1, fable=False, used=None):
    return {'id': identifier, 'resets_left': left, 'ends_at': '2027-03-09T07:59:00+00:00',
            'clears': ['five_hour', 'seven_day_overage_included'] if fable else ['five_hour', 'seven_day'],
            'paused': False, 'usable_now': left > 0, 'gives_back_weekly': fable, 'percent_used': used}


class ResetTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.state = Path(directory.name)

    def team(self):
        used = {'five_hour': 100, 'seven_day_overage_included': 91}
        return [grant('full-reset-2611', 0), grant('launch-2610-fable', 1, True, used),
                grant('launch-2610-fable-6mo', 1, True, used)]

    def test_retry_reuses_the_redeem_request_id(self):
        proxy = FakeProxy([{'id': 'one', 'status': 'available', 'expires_at': '2026-11-10T00:00:00Z'}],
                          [TimeoutError(), (200, {'code': 'reset'})])
        BankedResets(proxy, self.state).redeem('acct', 'Work', 'idx', None)
        self.assertEqual((len(proxy.posts), proxy.posts[0]['redeem_request_id']), (2, proxy.posts[1]['redeem_request_id']))

    def test_a_reset_whose_answer_was_lost_counts_as_used(self):
        """The retry carries the same request ID, so ChatGPT says it was already redeemed: by the first try."""
        one = {'id': 'one', 'status': 'available', 'expires_at': '2026-11-10T00:00:00Z'}
        proxy = FakeProxy([one], [TimeoutError(), (200, {'code': 'already_redeemed'})])
        self.assertTrue(BankedResets(proxy, self.state).redeem('acct', 'Work', 'idx', None)['reset'])
        self.assertEqual(proxy.cooldowns, ['idx'])
        proxy = FakeProxy([one], [(200, {'code': 'already_redeemed'})])      # a first try told so: someone else used it
        self.assertRaises(ReauthError, BankedResets(proxy, self.state).redeem, 'acct', 'Work', 'idx', None)

    def test_a_second_click_on_the_same_reset_spends_nothing(self):
        items = [{'id': i, 'status': 'available', 'expires_at': f'2026-11-{d}T00:00:00Z'} for i, d in (('one', 10), ('two', 20))]
        proxy, shown = FakeProxy(items, [(200, {'code': 'reset'})]), summary(items)
        resets = BankedResets(proxy, self.state)
        resets.redeem('acct', 'Work', 'idx', None, shown=shown)
        proxy.items = items[1:]
        with self.assertRaises(ReauthError) as raised:
            resets.redeem('acct', 'Work', 'idx', None, shown=shown)
        self.assertEqual((raised.exception.status, len(proxy.posts)), (409, 1))

    def test_no_credits_never_calls_consume(self):
        proxy = FakeProxy([])
        with self.assertRaises(ReauthError) as raised:
            BankedResets(proxy, self.state).redeem('acct', 'Work', 'idx', None)
        self.assertEqual((raised.exception.status, proxy.posts), (409, []))

    def test_retry_reuses_the_claim_request_id(self):
        proxy = FakeProxy([grant('one')], [TimeoutError(), (200, {'result': 'reset'})])
        BankedResets(proxy, self.state).redeem('acct', 'Data', 'idx', None, 'claude')
        self.assertEqual((len(proxy.posts), proxy.posts[0]['request_id']), (2, proxy.posts[1]['request_id']))

    def test_refusals_keep_the_grant(self):
        for answer, status, text in (({'result': 'not_limited'}, 409, "doesn't need a reset"),
                                     ({'result': 'cooldown'}, 409, 'allows the next one later'),
                                     ({'result': 'ineligible', 'reason': 'surface'}, 502, 'ineligible: surface')):
            proxy = FakeProxy([grant('one')], [(200, answer)])
            resets = BankedResets(proxy, self.state)
            with self.assertRaises(ReauthError) as raised:
                resets.redeem('acct', 'Data', 'idx', None, 'claude')
            self.assertEqual((raised.exception.status, proxy.cooldowns, resets.summary_for('acct')['available']),
                             (status, [], 1))
            self.assertIn(text, str(raised.exception))

    def test_a_regular_reset_never_spends_a_fable_one(self):
        proxy = FakeProxy(self.team(), next_grant='launch-2610-fable')
        with self.assertRaises(ReauthError) as raised:
            BankedResets(proxy, self.state).redeem('acct', 'ai', 'idx', None, 'claude')
        self.assertEqual((raised.exception.status, proxy.posts), (409, []))
        self.assertIn('no banked resets', str(raised.exception))

    def test_fable_reset_claims_anthropics_pick_and_says_what_came_back(self):
        proxy = FakeProxy(self.team(), [(200, {'result': 'reset'})], next_grant='launch-2610-fable')
        resets = BankedResets(proxy, self.state)
        result = resets.redeem('acct', 'data', 'idx', None, 'claude', fable=True)
        logged = json.loads((self.state / 'resets.jsonl').read_text())
        self.assertEqual(([(b['grant_id'], b['program']) for b in proxy.posts], result['kind'], result['available'],
                          resets.fable_for('acct')['available'], resets.summary_for('acct'), proxy.cooldowns,
                          logged['kind'], logged['outcome']),
                         ([('launch-2610-fable', 'cedar_ember')], 'fable', 1, 1, None, ['idx'], 'fable', 'reset'))
        self.assertIn('Fable limit is back to full and its 5-hour window is reset', result['message'])

    def test_a_fable_reset_that_would_be_wasted_is_kept(self):
        unused = {'seven_day': 34, 'seven_day_overage_included': 0}
        for item, text in (({**grant('f', 1, True, unused), 'clears': ['seven_day_overage_included']}, "hasn't used any Fable this week"),
                           ({**grant('f', 1, True, {'seven_day_overage_included': 96}), 'usable_now': False}, "won't take")):
            proxy = FakeProxy([item])
            resets = BankedResets(proxy, self.state)
            with self.assertRaises(ReauthError) as raised:
                resets.redeem('acct', 'Main', 'idx', None, 'claude', fable=True)
            self.assertEqual((raised.exception.status, proxy.posts, resets.fable_for('acct')['available']), (409, [], 1))
            self.assertIn(text, str(raised.exception))

    def test_lossless_huge_grant_counts_and_sqlite_spill_cache(self):
        huge = {'cedar_ember': {'eligible': True, 'grants': [
            {**grant('huge-std', 10**9, False), 'ends_at': '2028-03-09T07:59:00+00:00'},
            {**grant('earlier-std', 2, False), 'ends_at': '2027-01-01T00:00:00+00:00'},
            grant('bool-std', True, False),
            {**grant('huge-fable', 50_000, True, {'seven_day_overage_included': 50}),
             'clears': ['seven_day_overage_included'], 'ends_at': '2028-03-09T07:59:00+00:00'},
            {**grant('session-fable', 3, True, {'seven_day_overage_included': 50}),
             'clears': ['five_hour', 'seven_day_overage_included'], 'ends_at': '2027-02-01T00:00:00+00:00'},
            grant('bool-fable', True, True, {'seven_day_overage_included': 50}),
        ]}}
        std = claude_grants(huge)
        fab = fable_grants(huge)
        self.assertEqual((len(std), summary(std)), (10**9 + 2, {'available': 10**9 + 2, 'next_expiry': '2027-01-01T00:00:00+00:00'}))
        self.assertEqual(len(std[1:]), 10**9 + 1)
        self.assertEqual(fable_summary(fab), {'available': 50_003, 'next_expiry': '2027-02-01T00:00:00+00:00', 'clears_session': True})

        resets = BankedResets(FakeProxy([]), self.state, hot_limit=4)
        self.addCleanup(resets.close)
        for i in range(10):
            resets.remember(f'acct-{i}', {'available': i + 1, 'next_expiry': None}, now=100.0)
            resets.remember_fable(f'acct-{i}', {'available': i, 'next_expiry': None, 'clears_session': i % 2 == 0})
        self.assertEqual(len(resets.cache), 4)
        self.assertEqual(resets._db.execute('PRAGMA cache_size').fetchone()[0], -128)
        # All 10 accounts (including those spilled to SQLite) remain 100% accessible.
        for i in range(10):
            self.assertEqual(resets.summary_for(f'acct-{i}')['available'], i + 1)
            self.assertFalse(resets.due(f'acct-{i}', 200.0))
            self.assertEqual(resets.fable_for(f'acct-{i}')['available'], i)
        # Empty active_ids never wipes cached entries.
        self.assertEqual(resets.prune([]), 0)
        self.assertEqual(resets.summary_for('acct-0')['available'], 1)
        # Pruning with real active_ids drops stale entries from both RAM and SQLite spill.
        self.assertEqual(resets.prune(['acct-0', 'acct-9']), 16)
        self.assertIsNotNone(resets.summary_for('acct-0'))
        self.assertIsNotNone(resets.summary_for('acct-9'))
        self.assertIsNone(resets.summary_for('acct-5'))
        self.assertIsNone(resets.fable_for('acct-5'))
