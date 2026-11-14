import json
from pathlib import Path
import stat
import tempfile
import time
import unittest
from unittest.mock import patch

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

    def test_replaced_token_is_not_recorded_as_expired(self):
        self.history.observe([self.account], now=1995)
        self.account.update(access_token_expires_at=4000, last_refresh=1999)
        self.history.observe([self.account], now=2005)
        self.assertNotIn('access_token_expired', [event['event'] for event in self.history.events()])

    def test_callback_committing_at_expiry_records_actual_outcome(self):
        class CommittingProxy(FakeProxy):
            def manage(self, path, method='GET', body=None):
                if path.startswith('/oauth/session?'):
                    return {'cancelled': False}
                return super().manage(path, method, body)

        proxy = CommittingProxy()
        broker = Reauth(proxy, lambda _: {'name': 'existing.json', 'provider': 'codex'},
                        lambda: None, record=self.history.record)
        session = broker.start(self.account['id'], 'owner')
        callback = 'http://localhost:1455/auth/callback?state=test-oauth-state&code=one-time-code'
        broker.callback(session['id'], 'owner', callback)
        with patch('reauth.time.time', return_value=session['expires_at'] + 1):
            self.assertEqual(broker.status(session['id'], 'owner')['status'], 'wait')
            self.assertEqual(broker.start(self.account['id'], 'owner')['id'], session['id'])
            proxy.result = 'ok'
            self.assertEqual(broker.status(session['id'], 'owner')['status'], 'ok')
        self.assertEqual([event['event'] for event in self.history.events()],
                         ['completed', 'callback_received', 'started'])

    def test_add_to_previously_observed_account_counts_as_reauth(self):
        self.history.observe([self.account], now=1000)
        self.history.record('known', 'started', None, 'codex', 'Work', 'add', 'web')
        self.history.record('known', 'completed', self.account['id'], 'codex', 'Work', 'add', 'web')
        events = self.history.events(self.account['id'])
        self.assertEqual([(event['event'], event['action']) for event in events[:2]],
                         [('completed', 'reauth'), ('started', 'reauth')])
        self.assertEqual(self.history.summary()[0][self.account['id']]['reauth_count_30d'], 1)

        new_account = {**self.account, 'id': 'b' * 24}
        self.history.record('new', 'started', None, 'codex', 'Work', 'add', 'web')
        self.history.observe([new_account], now=1000)
        self.history.record('new', 'completed', new_account['id'], 'codex', 'Work', 'add', 'web')
        self.assertEqual(self.history.events(new_account['id'])[0]['action'], 'add')
        self.assertEqual(self.history.summary()[0][new_account['id']]['reauth_count_30d'], 0)

    def test_sign_out_records_provider_cause_and_timing(self):
        identifier = self.account['id']
        self.history.observe([self.account], now=1000)
        self.history.record('first', 'started', identifier, 'codex', 'Work', 'reauth', 'web')
        self.history.record('first', 'completed', identifier, 'codex', 'Work', 'reauth', 'web')
        signed_in = self.history.events(identifier)[0]['occurred_at']
        body = ('token refresh failed with status 401: { "error": { "message": "Your session has ended. '
                'Please log in again.", "type": "invalid_request_error", "param": null, '
                '"code": "refresh_token_invalidated" } }')
        # The proxy can raise the flag a pass before it reports why.
        self.account.update(requires_sign_in=True, sign_in_required_at=signed_in + 600, last_good_request_at=signed_in + 598)
        self.history.observe([self.account], now=signed_in + 610)
        required = next(event for event in self.history.events(identifier) if event['event'] == 'sign_in_required')
        self.assertIsNone(required['detail'])
        self.account['refresh_error'] = {'code': 'refresh_token_invalidated', 'http_status': 401, 'message': body}
        self.history.observe([self.account], now=signed_in + 620)
        self.history.observe([self.account], now=signed_in + 630)
        required = [event for event in self.history.events(identifier) if event['event'] == 'sign_in_required']
        self.assertEqual(len(required), 1)
        self.assertEqual(required[0]['detail'], {
            'code': 'refresh_token_invalidated', 'http_status': 401,
            'message': 'Your session has ended. Please log in again.',
            'last_good_request_at': signed_in + 598, 'last_refresh_at': 900,
            'signed_in_at': signed_in, 'previous_sign_out_at': None})

        self.account.update(requires_sign_in=False, refresh_error=None, last_refresh=signed_in + 700)
        self.history.observe([self.account], now=signed_in + 700)
        self.account.update(requires_sign_in=True, sign_in_required_at=signed_in + 900,
                            refresh_error={'code': 'unauthorized', 'http_status': 401, 'message': 'not json'})
        self.history.observe([self.account], now=signed_in + 910)
        latest = next(event for event in self.history.events(identifier) if event['event'] == 'sign_in_required')
        self.assertEqual(latest['detail']['previous_sign_out_at'], signed_in + 600)
        self.assertEqual(latest['detail']['message'], 'not json')
        self.assertEqual(latest['detail']['last_refresh_at'], signed_in + 700)
        alerts = self.history.alerts(0)
        self.assertEqual(alerts[0]['detail']['code'], 'unauthorized')

    def test_detail_column_is_added_to_an_existing_database(self):
        import sqlite3
        db = sqlite3.connect(self.history.path)
        db.execute('ALTER TABLE events DROP COLUMN detail')
        db.commit()
        db.close()
        reopened = AuthHistory(self.root)
        self.account.update(requires_sign_in=True, sign_in_required_at=1500,
                            refresh_error={'code': 'unauthorized', 'message': 'x'})
        reopened.observe([self.account], now=1600)
        self.assertEqual(reopened.events()[0]['detail']['code'], 'unauthorized')

    def test_failed_observation_rolls_back(self):
        with self.assertRaises(KeyError):
            self.history.observe([self.account, {'provider': 'codex'}], now=1000)
        self.assertEqual(self.history.events(), [])


if __name__ == '__main__':
    unittest.main()
