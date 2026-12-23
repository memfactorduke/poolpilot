import json, stat, tempfile, time, unittest
from pathlib import Path

from auth_history import AuthHistory, ROUTINE_RETENTION_SECONDS
from reauth import Reauth
from test_reauth import FakeProxy


class AuthHistoryTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.history = AuthHistory(Path(directory.name))

    def test_shared_native_session_records_completion_once_without_secrets(self):
        aid, proxy = 'a' * 24, FakeProxy()
        broker = Reauth(proxy, lambda _: {'name': 'existing.json', 'provider': 'codex', 'label': 'Work'},
                        lambda: None, record=self.history.record)
        session = broker.start(aid, 'owner')
        sid = session['id']
        self.assertEqual((broker.attach(sid, 'owner')['url'], broker.status(sid, 'owner')['native_attached']),
                         (session['url'], True))
        broker.callback(sid, 'owner', 'http://localhost:1455/auth/callback?state=test-oauth-state&code=one-time-code')
        proxy.result = 'ok'
        broker.status(sid, 'owner')
        broker.status(sid, 'owner')
        events = self.history.events()
        self.assertEqual([e['event'] for e in events], ['completed', 'callback_received', 'native_opened', 'started'])
        serialized = json.dumps(events)
        self.assertFalse(any(s in serialized for s in ('one-time-code', 'test-oauth-state', 'https://auth.openai.com', sid, 'existing.json')))
        self.assertEqual((stat.S_IMODE(self.history.path.stat().st_mode),
                          AuthHistory(self.history.path.parent).summary()[0][aid]['reauth_count_30d']), (0o600, 1))

    def test_sign_out_records_provider_cause_and_timing(self):
        aid = 'a' * 24
        account = {'id': aid, 'provider': 'codex', 'label': 'Work', 'requires_sign_in': False, 'last_refresh': 900}
        def obs(now, **kw):
            account.update(kw)
            self.history.observe([account], now=now)
        obs(1000)
        self.history.record('first', 'completed', aid, 'codex', 'Work', 'reauth', 'web')
        signed_in = self.history.events(aid)[0]['occurred_at']
        sign_outs = lambda: [e for e in self.history.events(aid) if e['event'] == 'sign_in_required']
        obs(signed_in + 610, requires_sign_in=True, sign_in_required_at=signed_in + 600, last_good_request_at=signed_in + 598)
        self.assertIsNone(sign_outs()[0]['detail'])
        obs(signed_in + 620, refresh_error={'code': 'refresh_token_invalidated', 'http_status': 401,
                                            'message': '401: {"error":{"message":"Session ended.","code":"refresh_token_invalidated"}}'})
        required = sign_outs()
        self.assertEqual((len(required), required[0]['detail']), (1, {
            'code': 'refresh_token_invalidated', 'http_status': 401, 'message': 'Session ended.',
            'last_good_request_at': signed_in + 598, 'last_refresh_at': 900,
            'signed_in_at': signed_in, 'previous_sign_out_at': None}))
        obs(signed_in + 700, requires_sign_in=False, refresh_error=None, last_refresh=signed_in + 700)
        obs(signed_in + 910, requires_sign_in=True, sign_in_required_at=signed_in + 900,
            refresh_error={'code': 'unauthorized', 'http_status': 401, 'message': 'not json'})
        detail = sign_outs()[0]['detail']
        self.assertEqual((detail['previous_sign_out_at'], detail['message'], detail['last_refresh_at'],
                          self.history.alerts(0)[0]['detail']['code']),
                         (signed_in + 600, 'not json', signed_in + 700, 'unauthorized'))

    def test_partial_indexes_version_tracking_and_lossless_retention(self):
        aid = 'b' * 24
        obs_only = 'c' * 24
        with self.history.connect() as db:
            indexes = {row['name'] for row in db.execute('PRAGMA index_list(events)')}
            self.assertTrue({'events_attempt', 'events_observed_at', 'events_lifecycle', 'events_alerts'}.issubset(indexes))
            self.assertEqual(db.execute('PRAGMA cache_size').fetchone()[0], -256)
            self.assertEqual(db.execute('PRAGMA journal_size_limit').fetchone()[0], 4194304)
            plan_summary = ' '.join(row['detail'] for row in db.execute(
                """EXPLAIN QUERY PLAN SELECT account_id, sum(event = 'completed' AND action = 'reauth' AND observed_at >= ?)
                   FROM events WHERE account_id IS NOT NULL AND event IN ('completed', 'sign_in_required')
                   GROUP BY account_id""", (0.0,)))
            plan_alerts = ' '.join(row['detail'] for row in db.execute(
                """EXPLAIN QUERY PLAN SELECT id FROM events
                   WHERE observed_at > ? AND event IN ('sign_in_required', 'sign_in_restored', 'failed')
                   ORDER BY +id DESC LIMIT 100""", (0.0,)))
            self.assertIn('events_lifecycle', plan_summary)
            self.assertIn('events_alerts', plan_alerts)

        v0 = self.history._version
        self.assertIsInstance(v0, int)
        # Reads do not bump _version.
        self.history.summary()
        self.history.alerts(0)
        self.history.events()
        self.assertEqual(self.history._version, v0)

        self.history.record('att1', 'completed', aid, 'codex', 'Work', 'reauth', 'web')
        v1 = self.history._version
        self.assertGreater(v1, v0)
        first, _ = self.history.summary()
        self.assertEqual(first[aid]['reauth_count_30d'], 1)
        # Cached hit serves from RAM without re-reading SQLite, and a write invalidates it immediately.
        self.assertIsNotNone(self.history._summary_cache)
        second, _ = self.history.summary()
        self.assertEqual(second[aid]['reauth_count_30d'], 1)
        self.history.record('att2', 'completed', aid, 'codex', 'Work', 'reauth', 'web')
        self.assertGreater(self.history._version, v1)
        self.assertIsNone(self.history._summary_cache)
        third, _ = self.history.summary()
        self.assertEqual(third[aid]['reauth_count_30d'], 2)

        # Routine events older than 90 days are NEVER deleted automatically on startup or observe().
        now = time.time()
        old = now - ROUTINE_RETENTION_SECONDS - 3600
        with self.history.connect() as db:
            db.execute(
                '''INSERT INTO events (event_key, occurred_at, observed_at, account_id, provider, label, event, action, source)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?), (?, ?, ?, ?, ?, ?, ?, ?, ?)''',
                ('old-refresh', old, old, aid, 'codex', 'Work', 'token_refreshed', 'observation', 'proxy',
                 'old-signout', old, old, aid, 'codex', 'Work', 'sign_in_required', 'observation', 'proxy'),
            )
        self.history.observe([{'id': obs_only, 'provider': 'codex', 'label': 'ObsOnly', 'requires_sign_in': False,
                               'last_refresh': now}], now=now)
        reopened = AuthHistory(self.history.path.parent)
        self.addCleanup(reopened.close)
        remaining_events = {e['event'] for e in reopened.events(aid)}
        self.assertIn('token_refreshed', remaining_events)
        self.assertIn('sign_in_required', remaining_events)
        # Observed-only accounts still have zeroed lifecycle summary fields.
        obs_summary, _ = reopened.summary()
        self.assertEqual((obs_summary[obs_only]['reauth_count_30d'], obs_summary[obs_only]['last_sign_in_at'],
                          obs_summary[obs_only]['sign_in_required_count_30d']), (0, None, 0))
