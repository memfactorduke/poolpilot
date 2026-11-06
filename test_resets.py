from pathlib import Path
import json
import tempfile
import unittest

from reauth import ReauthError
from resets import CONSUME_URL, CREDITS_URL, BankedResets, available_credits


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


if __name__ == '__main__':
    unittest.main()
