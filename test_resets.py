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


    def test_retry_reuses_the_redeem_request_id(self):
        proxy = FakeProxy([credit('one', '2026-11-10T00:00:00Z')], [TimeoutError(), (200, {'code': 'reset'})])
        BankedResets(proxy, self.state).redeem('acct', 'Work', 'idx', None)
        bodies = [call[2] for call in proxy.calls if call[1] == CONSUME_URL]
        self.assertEqual(len(bodies), 2)
        self.assertEqual(bodies[0]['redeem_request_id'], bodies[1]['redeem_request_id'])


    def test_no_credits_never_calls_consume(self):
        proxy = FakeProxy([], [])
        with self.assertRaises(ReauthError) as raised:
            BankedResets(proxy, self.state).redeem('acct', 'Work', 'idx', None)
        self.assertEqual(raised.exception.status, 409)
        self.assertFalse([call for call in proxy.calls if call[1] == CONSUME_URL])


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


if __name__ == '__main__':
    unittest.main()
