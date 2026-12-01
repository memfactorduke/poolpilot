from pathlib import Path
import json
import tempfile
import unittest

from reauth import ReauthError
from resets import (CLAUDE_STATUS_URL, CONSUME_URL, CREDITS_URL, BankedResets, available_credits, claude_grants,
                    fable_grants, fable_refills, fable_summary)


class FakeProxy:
    def __init__(self, credits, consume):
        self.credits = credits
        self.consume = consume  # list of results: (status, body) or an exception
        self.calls = []
        self.cooldown_resets = []

    def codex_call(self, auth_index, account_id, method, url, body=None):
        self.calls.append((method, url, body))
        if url == CREDITS_URL:
            return 200, {'credits': self.credits}
        result = self.consume.pop(0)
        if isinstance(result, Exception):
            raise result
        if result[0] == 200 and result[1].get('code') in (None, 'reset'):
            self.credits = [credit for credit in self.credits if credit['id'] != body['credit_id']]
        return result

    def manage(self, path, method='GET', body=None, timeout=None):
        assert path == '/routing/cooldown/reset', path
        self.cooldown_resets.append(body['auth_index'])
        return {'status': 'ok'}


def credit(identifier, expires, status='available', **fields):
    return {'id': identifier, 'status': status, 'title': 'Usage reset', 'expires_at': expires, **fields}


class ResetTest(unittest.TestCase):
    def setUp(self):
        self.state = Path(tempfile.mkdtemp())

    def test_only_redeemable_credits_soonest_first(self):
        credits = available_credits({'credits': [
            credit('late', '2026-12-01T00:00:00Z'), credit('used', '2026-11-01T00:00:00Z', 'redeemed'),
            credit('soon', '2026-11-10T00:00:00+00:00'), credit('plan', '2026-11-02T00:00:00Z', is_supported_by_plan=False),
            credit('never', None), {'status': 'available'}]})
        self.assertEqual([item['id'] for item in credits], ['soon', 'late', 'never'])

    def test_redeem_spends_soonest_credit_and_clears_cooldown(self):
        proxy = FakeProxy([credit('late', '2026-12-01T00:00:00Z'), credit('soon', '2026-11-10T00:00:00Z')],
                          [(200, {'code': 'reset'})])
        resets = BankedResets(proxy, self.state)
        result = resets.redeem('acct', 'Work', 'idx', 'chatgpt-id')
        consume = [call for call in proxy.calls if call[1] == CONSUME_URL]
        self.assertEqual(consume[0][2]['credit_id'], 'soon')
        self.assertEqual(proxy.cooldown_resets, ['idx'])
        self.assertEqual((result['reset'], result['available']), (True, 1))
        self.assertEqual(resets.summary_for('acct'), {'available': 1, 'next_expiry': '2026-12-01T00:00:00Z'})
        logged = json.loads((self.state / 'resets.jsonl').read_text())
        self.assertEqual((logged['account'], logged['outcome']), ('Work', 'reset'))
        self.assertNotIn('soon', json.dumps(result))

    def test_retry_reuses_the_redeem_request_id(self):
        proxy = FakeProxy([credit('one', '2026-11-10T00:00:00Z')], [TimeoutError(), (200, {'code': 'reset'})])
        BankedResets(proxy, self.state).redeem('acct', 'Work', 'idx', None)
        bodies = [call[2] for call in proxy.calls if call[1] == CONSUME_URL]
        self.assertEqual(len(bodies), 2)
        self.assertEqual(bodies[0]['redeem_request_id'], bodies[1]['redeem_request_id'])

    def test_nothing_to_reset_keeps_the_credit(self):
        proxy = FakeProxy([credit('one', '2026-11-10T00:00:00Z')], [(200, {'code': 'nothing_to_reset'})])
        resets = BankedResets(proxy, self.state)
        with self.assertRaises(ReauthError) as raised:
            resets.redeem('acct', 'Work', 'idx', None)
        self.assertEqual(raised.exception.status, 409)
        self.assertIn("doesn't need a reset", str(raised.exception))
        self.assertEqual(proxy.cooldown_resets, [])
        self.assertEqual(resets.summary_for('acct')['available'], 1)

    def test_no_credits_never_calls_consume(self):
        proxy = FakeProxy([], [])
        with self.assertRaises(ReauthError) as raised:
            BankedResets(proxy, self.state).redeem('acct', 'Work', 'idx', None)
        self.assertEqual(raised.exception.status, 409)
        self.assertFalse([call for call in proxy.calls if call[1] == CONSUME_URL])

    def test_failed_poll_keeps_count_and_retries_soon(self):
        proxy = FakeProxy([credit('one', '2026-11-10T00:00:00Z')], [])
        resets = BankedResets(proxy, self.state)
        resets.poll('acct', 'idx', None, 1000.0)
        proxy.codex_call = lambda *args, **kwargs: (503, {})
        resets.poll('acct', 'idx', None, 2000.0)
        self.assertEqual(resets.summary_for('acct')['available'], 1)
        self.assertFalse(resets.due('acct', 2000.0 + 119))
        self.assertTrue(resets.due('acct', 2000.0 + 120))


def grant(identifier, ends, left=1, clears=('five_hour', 'seven_day', 'seven_day_overage_included'), **fields):
    return {'id': identifier, 'label': identifier, 'resets_total': left, 'resets_left': left, 'ends_at': ends,
            'clears': list(clears), 'paused': False, 'usable_now': True, 'gives_back_weekly': False, **fields}


class FakeClaude(FakeProxy):
    """api.anthropic.com as Claude Code sees it: grants in the usage read, claims per organization."""

    def __init__(self, grants, claims, next_grant=None):
        super().__init__([], claims)
        self.grants, self.next_grant = grants, next_grant

    def claude_profile(self, auth_index):
        return {'uuid': 'org-1', 'organization_type': 'claude_team'}

    def claude_call(self, auth_index, method, url, body=None):
        self.calls.append((method, url, body))
        if url == CLAUDE_STATUS_URL:
            return 200, {'five_hour': {}, 'cedar_ember': {'eligible': True, 'grants': self.grants,
                                                          'next_grant_id': self.next_grant}}
        assert url == 'https://api.anthropic.com/api/organizations/org-1/reset_rate_limits', url
        result = self.consume.pop(0)
        if isinstance(result, Exception):
            raise result
        if result[1].get('result') == 'reset':
            for item in self.grants:
                if item['id'] == body['grant_id']:
                    item['resets_left'] -= 1
        return result


class ClaudeResetTest(unittest.TestCase):
    def setUp(self):
        self.state = Path(tempfile.mkdtemp())

    def test_only_full_resets_count_and_anthropics_pick_goes_first(self):
        grants = claude_grants({'cedar_ember': {'eligible': True, 'next_grant_id': 'later', 'grants': [
            grant('soon', '2026-12-01T00:00:00Z'), grant('later', '2027-01-01T00:00:00Z', left=2),
            grant('fable', '2026-11-20T00:00:00Z', clears=('five_hour', 'seven_day_overage_included'),
                  gives_back_weekly=True),
            grant('session', '2026-11-20T00:00:00Z', clears=('five_hour',)),
            grant('weekly', '2027-02-01T00:00:00Z', clears=('seven_day', 'seven_day_overage_included')),
            grant('paused', '2026-11-20T00:00:00Z', paused=True), grant('spent', '2026-11-20T00:00:00Z', left=0),
            grant('Bad ID!', '2026-11-20T00:00:00Z')]}})
        self.assertEqual([item['id'] for item in grants], ['later', 'later', 'soon', 'weekly'])
        self.assertEqual(claude_grants({'cedar_ember': {'eligible': False, 'grants': [grant('a', None)]}}), [])
        self.assertEqual(claude_grants({'cedar_ember': None}), [])

    def test_poll_counts_full_resets_with_soonest_expiry(self):
        proxy = FakeClaude([grant('later', '2027-01-01T00:00:00Z'), grant('soon', '2026-12-10T22:00:00Z')], [],
                           next_grant='later')
        resets = BankedResets(proxy, self.state)
        resets.poll('acct', 'idx', None, 1000.0, 'claude')
        self.assertEqual(resets.summary_for('acct'), {'available': 2, 'next_expiry': '2026-12-10T22:00:00Z'})

    def test_redeem_claims_the_next_grant_for_the_organization(self):
        proxy = FakeClaude([grant('full-reset-2611', '2026-12-10T22:00:00Z'),
                            grant('fable', '2027-03-09T00:00:00Z', gives_back_weekly=True)],
                           [(200, {'result': 'reset', 'resets_left': 0})], next_grant='full-reset-2611')
        resets = BankedResets(proxy, self.state)
        result = resets.redeem('acct', 'Data', 'idx', None, 'claude')
        claim = [call for call in proxy.calls if call[0] == 'POST']
        self.assertEqual(claim[0][2]['program'], 'cedar_ember')
        self.assertEqual(claim[0][2]['grant_id'], 'full-reset-2611')
        self.assertEqual(proxy.cooldown_resets, ['idx'])
        self.assertEqual((result['reset'], result['available']), (True, 0))
        self.assertEqual(json.loads((self.state / 'resets.jsonl').read_text())['outcome'], 'reset')

    def test_weekly_reset_says_only_the_week_came_back(self):
        proxy = FakeClaude([grant('wk', '2026-12-10T22:00:00Z', clears=('seven_day',))], [(200, {'result': 'reset'})])
        result = BankedResets(proxy, self.state).redeem('acct', 'Main', 'idx', None, 'claude')
        self.assertEqual(result['message'], "Main's weekly limit is back to full.")

    def test_retry_reuses_the_claim_request_id(self):
        proxy = FakeClaude([grant('one', '2026-12-10T22:00:00Z')], [TimeoutError(), (200, {'result': 'reset'})])
        BankedResets(proxy, self.state).redeem('acct', 'Data', 'idx', None, 'claude')
        bodies = [call[2] for call in proxy.calls if call[0] == 'POST']
        self.assertEqual(len(bodies), 2)
        self.assertEqual(bodies[0]['request_id'], bodies[1]['request_id'])

    def test_refusals_keep_the_grant(self):
        for answer, status, text in (({'result': 'not_limited'}, 409, "doesn't need a reset"),
                                     ({'result': 'cooldown'}, 409, 'allows the next one later'),
                                     ({'result': 'ineligible', 'reason': 'surface'}, 502, 'ineligible: surface')):
            proxy = FakeClaude([grant('one', '2026-12-10T22:00:00Z')], [(200, answer)])
            resets = BankedResets(proxy, self.state)
            with self.assertRaises(ReauthError) as raised:
                resets.redeem('acct', 'Data', 'idx', None, 'claude')
            self.assertEqual(raised.exception.status, status)
            self.assertIn(text, str(raised.exception))
            self.assertEqual(proxy.cooldown_resets, [])
            self.assertEqual(resets.summary_for('acct')['available'], 1)


# Fable grants as Anthropic returned them on 2026-11-21. Team seats (ai, FourBoxes, data) clear the 5-hour window
# too; Main (Max 20x) clears only the Fable cap. percent_used's seven_day_overage_included is the Fable cap.
def fable_grant(identifier, used, clears=('five_hour', 'seven_day_overage_included'), left=1, **fields):
    return {'id': identifier, 'label': 'New model launch: one Fable reset', 'resets_total': 1, 'resets_left': left,
            'starts_at': '2026-11-09T18:00:00+00:00', 'ends_at': '2027-03-09T07:59:00+00:00', 'clears': list(clears),
            'paused': False, 'usable_now': True, 'use_requires_limit': False, 'percent_used': used, 'blocking': [],
            'arm': None, 'type': 'full', 'unavailable_reason': None, 'gives_back_weekly': True, **fields}


def spent_full(used):
    return {**grant('full-reset-2611', '2026-12-10T22:00:00+00:00', left=0), 'usable_now': False, 'percent_used': used}


TEAM_AT_WEEK = {'five_hour': 0, 'seven_day': 100, 'seven_day_overage_included': 96}   # ai
TEAM_AT_SESSION = {'five_hour': 100, 'seven_day': 65, 'seven_day_overage_included': 91}   # data
MAIN = {'seven_day': 34, 'seven_day_overage_included': 0}
MAIN_CLEARS = ('seven_day_overage_included',)


class FableResetTest(unittest.TestCase):
    def setUp(self):
        self.state = Path(tempfile.mkdtemp())

    def team(self, used):
        return [spent_full(used), fable_grant('launch-2610-fable', used), fable_grant('launch-2610-fable-6mo', used)]

    def test_fable_resets_are_counted_apart_from_the_regular_kind(self):
        status = {'cedar_ember': {'eligible': True, 'next_grant_id': 'launch-2610-fable', 'grants': self.team(TEAM_AT_WEEK)}}
        self.assertEqual(claude_grants(status), [])
        fable = fable_grants(status)
        self.assertEqual([item['id'] for item in fable], ['launch-2610-fable', 'launch-2610-fable-6mo'])
        self.assertEqual(fable_summary(fable), {'available': 2, 'next_expiry': '2027-03-09T07:59:00+00:00',
                                                'clears_session': True})
        main = fable_grants({'cedar_ember': {'eligible': True, 'grants': [
            fable_grant('launch-2610-fable', MAIN, MAIN_CLEARS, left=0),
            fable_grant('launch-2610-fable-12mo', MAIN, MAIN_CLEARS), fable_grant('launch-2610-fable-6mo', MAIN, MAIN_CLEARS)]}})
        self.assertEqual(fable_summary(main)['available'], 2)
        self.assertFalse(fable_summary(main)['clears_session'])
        self.assertEqual(fable_grants({'cedar_ember': {'eligible': False, 'ineligible_reason': 'no_grant'}}), [])

    def test_refills_follow_anthropics_live_figures(self):
        self.assertEqual(fable_refills(fable_grants({'cedar_ember': {'eligible': True, 'grants': [fable_grant('f', TEAM_AT_WEEK)]}})[0]), ['fable'])
        self.assertEqual(fable_refills(fable_grants({'cedar_ember': {'eligible': True, 'grants': [fable_grant('f', TEAM_AT_SESSION)]}})[0]), ['fable', 'session'])
        self.assertEqual(fable_refills(fable_grants({'cedar_ember': {'eligible': True, 'grants': [fable_grant('f', MAIN, MAIN_CLEARS)]}})[0]), [])
        self.assertEqual(fable_refills({'clears': ['five_hour'], 'percent_used': {}}), ['fable', 'session'])  # unknown counts as used

    def test_a_regular_reset_never_spends_a_fable_one(self):
        proxy = FakeClaude(self.team(TEAM_AT_WEEK), [], next_grant='launch-2610-fable')
        resets = BankedResets(proxy, self.state)
        with self.assertRaises(ReauthError) as raised:
            resets.redeem('acct', 'ai', 'idx', None, 'claude')
        self.assertEqual(raised.exception.status, 409)
        self.assertIn('no banked resets', str(raised.exception))
        self.assertFalse([call for call in proxy.calls if call[0] == 'POST'])

    def test_fable_reset_claims_anthropics_pick_and_says_what_came_back(self):
        proxy = FakeClaude(self.team(TEAM_AT_SESSION), [(200, {'result': 'reset', 'resets_left': 0})],
                           next_grant='launch-2610-fable')
        resets = BankedResets(proxy, self.state)
        result = resets.redeem('acct', 'data', 'idx', None, 'claude', fable=True)
        claim = [call[2] for call in proxy.calls if call[0] == 'POST']
        self.assertEqual([body['grant_id'] for body in claim], ['launch-2610-fable'])
        self.assertEqual(claim[0]['program'], 'cedar_ember')
        self.assertEqual((result['kind'], result['available']), ('fable', 1))
        self.assertIn('Fable limit is back to full and its 5-hour window is reset', result['message'])
        self.assertEqual(resets.fable_for('acct')['available'], 1)
        self.assertIsNone(resets.summary_for('acct'))  # the regular count is left alone
        self.assertEqual(proxy.cooldown_resets, ['idx'])
        logged = json.loads((self.state / 'resets.jsonl').read_text())
        self.assertEqual((logged['kind'], logged['outcome']), ('fable', 'reset'))

    def test_fable_reset_at_the_weekly_wall_only_mentions_fable(self):
        proxy = FakeClaude(self.team(TEAM_AT_WEEK), [(200, {'result': 'reset'})], next_grant='launch-2610-fable')
        result = BankedResets(proxy, self.state).redeem('acct', 'ai', 'idx', None, 'claude', fable=True)
        self.assertEqual(result['message'], "ai's Fable limit is back to full, and what Fable used this week is back "
                                            "in its weekly limit.")

    def test_a_fable_reset_with_nothing_to_give_back_is_kept(self):
        proxy = FakeClaude([fable_grant('launch-2610-fable-12mo', MAIN, MAIN_CLEARS)], [])
        resets = BankedResets(proxy, self.state)
        with self.assertRaises(ReauthError) as raised:
            resets.redeem('acct', 'Main', 'idx', None, 'claude', fable=True)
        self.assertEqual(raised.exception.status, 409)
        self.assertIn("hasn't used any Fable this week", str(raised.exception))
        self.assertFalse([call for call in proxy.calls if call[0] == 'POST'])
        self.assertEqual(resets.fable_for('acct')['available'], 1)

    def test_a_fable_reset_claude_wont_take_is_kept(self):
        proxy = FakeClaude([fable_grant('f', TEAM_AT_WEEK, usable_now=False)], [])
        with self.assertRaises(ReauthError) as raised:
            BankedResets(proxy, self.state).redeem('acct', 'ai', 'idx', None, 'claude', fable=True)
        self.assertIn("won't take", str(raised.exception))
        self.assertFalse([call for call in proxy.calls if call[0] == 'POST'])

    def test_only_claude_has_fable_resets(self):
        proxy = FakeProxy([credit('one', '2026-11-10T00:00:00Z')], [])
        with self.assertRaises(ReauthError) as raised:
            BankedResets(proxy, self.state).redeem('acct', 'Work', 'idx', None, 'codex', fable=True)
        self.assertEqual(raised.exception.status, 400)
        self.assertFalse(proxy.calls)


class UsageFailureTest(unittest.TestCase):
    def test_reason_names_status_error_type_and_retry_after(self):
        from dashboard import usage_failure
        self.assertEqual(usage_failure({"status_code": 429, "body": '{"type":"error","error":{"type":"rate_limit_error","message":"x"}}',
                                        "header": {"Retry-After": ["0"]}}), "HTTP 429 (rate_limit_error) retry-after 0")
        self.assertEqual(usage_failure({"status_code": 401, "body": "not json"}), "HTTP 401")


if __name__ == '__main__':
    unittest.main()
