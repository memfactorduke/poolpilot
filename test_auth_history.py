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


if __name__ == '__main__':
    unittest.main()
