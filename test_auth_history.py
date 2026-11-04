import json
from pathlib import Path
import stat
import tempfile
import time
import unittest

from auth_history import AuthHistory
from reauth import Reauth
from test_reauth import FakeProxy


class AuthHistoryTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.history = AuthHistory(self.root)
        self.account = {'id': 'a' * 24, 'provider': 'codex', 'label': 'Work',
                        'requires_sign_in': False, 'access_token_expires_at': 2000, 'last_refresh': 900}

    def test_observations_deduplicate_and_separate_expiry_from_reauth(self):
        self.history.observe([self.account], now=1000)
        self.history.observe([self.account], now=1100)
        events = self.history.events()
        self.assertEqual(len(events), 3)
        self.assertEqual({event['event'] for event in events}, {'observed', 'token_refreshed', 'token_expiry_updated'})
        self.history.observe([self.account], now=2001)
        self.history.observe([self.account], now=2002)
        self.assertEqual(sum(event['event'] == 'access_token_expired' for event in self.history.events()), 1)
        self.assertFalse(self.history.summary()[0][self.account['id']]['requires_sign_in'])
        self.account.update(requires_sign_in=True, sign_in_required_at=2005)
        self.history.observe([self.account], now=2010)
        self.history.observe([self.account], now=2020)
        summaries, _ = self.history.summary()
        self.assertEqual(summaries[self.account['id']]['sign_in_required_since'], 2005)
        self.assertEqual(summaries[self.account['id']]['reauth_count_30d'], 0)
        self.account.update(requires_sign_in=False, access_token_expires_at=4000, last_refresh=2030)
        self.history.observe([self.account], now=2040)
        self.assertIn('sign_in_restored', [event['event'] for event in self.history.events()])

    def test_shared_native_session_records_completion_once_without_secrets(self):
        proxy = FakeProxy()
        broker = Reauth(proxy, lambda _: {'name': 'existing.json', 'provider': 'codex', 'label': 'Work'},
                        lambda: None, record=self.history.record)
        session = broker.start(self.account['id'], 'owner')
        attached = broker.attach(session['id'], 'owner')
        self.assertEqual(attached['url'], session['url'])
        self.assertTrue(broker.status(session['id'], 'owner')['native_attached'])
        callback = 'http://localhost:1455/auth/callback?state=test-oauth-state&code=one-time-code'
        broker.callback(session['id'], 'owner', callback)
        proxy.result = 'ok'
        broker.status(session['id'], 'owner')
        broker.status(session['id'], 'owner')
        events = self.history.events()
        self.assertEqual([event['event'] for event in events], ['completed', 'callback_received', 'native_opened', 'started'])
        self.assertEqual(self.history.summary()[0][self.account['id']]['reauth_count_30d'], 1)
        serialized = json.dumps(events)
        for secret in ['one-time-code', 'test-oauth-state', 'https://auth.openai.com', session['id'], 'existing.json']:
            self.assertNotIn(secret, serialized)
        self.assertEqual(stat.S_IMODE(self.history.path.stat().st_mode), 0o600)
        self.assertEqual(AuthHistory(self.root).summary()[0][self.account['id']]['reauth_count_30d'], 1)

    def test_attachment_owner_and_terminal_state(self):
        from reauth import ReauthError
        broker = Reauth(FakeProxy(), lambda _: {'name': 'existing.json', 'provider': 'codex'},
                        lambda: None, record=self.history.record)
        session = broker.start(self.account['id'], 'owner')
        with self.assertRaises(ReauthError):
            broker.attach(session['id'], 'different-owner')
        broker.cancel(session['id'], 'owner')
        with self.assertRaises(ReauthError):
            broker.attach(session['id'], 'owner')
        self.assertEqual([event['event'] for event in self.history.events()], ['cancelled', 'started'])

    def test_interrupted_attempt_and_pagination(self):
        for attempt in ['first', 'second']:
            self.history.record(attempt, 'started', self.account['id'], 'codex', 'Work', 'reauth', 'menu')
        self.history.record('first', 'cancelled', self.account['id'], 'codex', 'Work', 'reauth', 'menu')
        restarted = AuthHistory(self.root)
        self.assertEqual(sum(event['event'] == 'interrupted' for event in restarted.events()), 1)
        AuthHistory(self.root)
        self.assertEqual(sum(event['event'] == 'interrupted' for event in restarted.events()), 1)
        latest = restarted.events()[0]['id']
        self.assertTrue(all(event['id'] < latest for event in restarted.events(before=latest)))
        self.assertEqual(restarted.events('b' * 24), [])

    def test_expiry_and_failed_signin_are_recorded_once(self):
        from unittest.mock import patch
        proxy = FakeProxy()
        broker = Reauth(proxy, lambda _: {'name': 'existing.json', 'provider': 'codex'},
                        lambda: None, record=self.history.record)
        session = broker.start(self.account['id'], 'owner')
        with patch('reauth.time.time', return_value=session['expires_at'] + 1):
            self.assertEqual(broker.status(session['id'], 'owner')['status'], 'expired')
            self.assertEqual(broker.status(session['id'], 'owner')['status'], 'expired')
        self.assertEqual(sum(event['event'] == 'expired' for event in self.history.events()), 1)
        another = broker.start(self.account['id'], 'owner')
        proxy.result = 'error'
        broker.status(another['id'], 'owner')
        broker.status(another['id'], 'owner')
        self.assertEqual(sum(event['event'] == 'failed' for event in self.history.events()), 1)

    def test_failed_observation_rolls_back(self):
        with self.assertRaises(KeyError):
            self.history.observe([self.account, {'provider': 'codex'}], now=1000)
        self.assertEqual(self.history.events(), [])


if __name__ == '__main__':
    unittest.main()
