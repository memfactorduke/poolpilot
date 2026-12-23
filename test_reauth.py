from pathlib import Path
import socket, sys, threading, time, unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit
from urllib.request import urlopen

from reauth import Reauth, ReauthError, Session
sys.path.insert(0, str(Path(__file__).parent / 'menu'))
import signin


class FakeProxy:
    def __init__(self):
        self.calls, self.result, self.cancels = [], 'wait', True

    def manage(self, path, method='GET', body=None):
        self.calls.append(path)
        if path.startswith('/oauth/auth-url?'):
            return {'state': 'test-oauth-state', 'target_auth_id': 'existing.json',
                    'url': 'https://auth.openai.com/oauth/authorize?state=test-oauth-state&redirect_uri=http%3A%2F%2Flocalhost%3A1455%2Fauth%2Fcallback'}
        if path.startswith('/oauth/session?'):
            return {'cancelled': self.cancels}
        ok = self.result == 'ok'
        return {'status': self.result, 'saved': ok, 'adopted': ok, 'auth_id': 'existing.json'} if path.startswith('/oauth/status?') else {}


class ReauthTest(unittest.TestCase):
    def setUp(self):
        self.proxy = FakeProxy()
        self.broker = Reauth(self.proxy, lambda _: {'name': 'existing.json', 'provider': 'codex'}, lambda: None)
        self.session = self.broker.start('a' * 24, 'owner')
        self.callback = 'http://localhost:1455/auth/callback?state=test-oauth-state&code=one-time-code'

    def test_target_owner_and_callback_integrity(self):
        query = parse_qs(urlsplit(self.proxy.calls[0]).query)
        self.assertEqual((query['name'], query['is_webui'], self.broker.start('a' * 24, 'owner')['id']),
                         (['existing.json'], ['false'], self.session['id']))
        bad = [self.callback.replace(a, b) for a, b in (('localhost', 'example.com'), ('test-oauth-state', 'wrong'), ('1455', '1456'))]
        for owner, url in [('owner', u) for u in bad + [self.callback + '&state=dup']] + [('other-user', self.callback)]:
            self.assertRaises(ReauthError, self.broker.callback, self.session['id'], owner, url)
        self.assertNotIn('/oauth/callback', self.proxy.calls)

    def test_reauth_url_is_pinned_and_add_url_asks_for_account(self):
        broker = Reauth(self.proxy, lambda _: {'name': 'existing.json', 'provider': 'codex', 'email': 'work@example.com',
                                                'id_token': {'chatgpt_account_id': 'ws-123'}}, lambda: None)
        pinned = parse_qs(urlsplit(broker.start('c' * 24, 'owner')['url']).query)
        self.assertEqual((pinned['login_hint'], pinned['current_workspace_id'], pinned['state'], 'prompt' in pinned),
                         (['work@example.com'], ['ws-123'], ['test-oauth-state'], False))
        added = parse_qs(urlsplit(broker.create('codex', 'Fresh', 'owner')['url']).query)
        self.assertEqual((added['prompt'], 'login_hint' in added), (['login'], False))

    def test_add_sessions_do_not_mix_labels_or_reuse_nearly_expired_links(self):
        work = self.broker.create('codex', 'Work', 'owner')
        personal = self.broker.create('codex', 'Personal', 'owner')
        other_owner = self.broker.create('codex', 'Work', 'other-owner')
        self.assertEqual((personal['label'], len({work['id'], personal['id'], other_owner['id']})), ('Personal', 3))
        with patch('reauth.time.time', return_value=work['expires_at'] - 30):
            self.assertNotEqual(self.broker.create('codex', 'Work', 'owner')['id'], work['id'])
            self.assertEqual(self.broker.status(work['id'], 'owner')['status'], 'cancelled')

    def test_expired_commit_that_keeps_failing_ends_and_does_not_block_others(self):
        self.broker.adopt = Mock(side_effect=ReauthError(502, 'not active'))
        session = self.broker.create('codex', 'Work', 'owner')
        self.broker.callback(session['id'], 'owner', self.callback)
        self.proxy.result, self.proxy.cancels = 'ok', False
        with patch('reauth.time.time', return_value=session['expires_at'] + 30):
            self.assertRaises(ReauthError, self.broker.status, session['id'], 'owner')
            self.assertEqual(self.broker.start('c' * 24, 'other-owner')['status'], 'wait')
        with patch('reauth.time.time', return_value=session['expires_at'] + 61):
            result = self.broker.status(session['id'], 'owner')
        self.assertEqual((result['status'], result['reason']), ('error', 'not_saved'))

    def test_session_uses_slots_caps_finished_only_and_rejects_over_active_ceiling(self):
        sample = Session('owner', 'acct', 'n.json', 'a', 'codex', 'st', 'https://auth.openai.com/x', 100.0)
        self.assertFalse(hasattr(sample, '__dict__'))
        self.assertTrue(hasattr(Session, '__slots__'))
        proxy = FakeProxy()
        capped = Reauth(proxy, lambda _: {'name': 'existing.json', 'provider': 'codex'}, lambda: None,
                        max_sessions=2, max_active_sessions=4)
        active_ids = [capped.create('codex', f'Active {i}', 'owner')['id'] for i in range(4)]
        # All 4 active 'wait' sessions survive beyond max_sessions=2 with ZERO proxy cancels.
        self.assertEqual(len(capped.sessions), 4)
        self.assertTrue(all(sid in capped.sessions for sid in active_ids))
        self.assertEqual(sum(1 for c in proxy.calls if c.startswith('/oauth/session?')), 0)
        # Hitting max_active_sessions rejects the NEW request with HTTP 429 without sabotaging active logins.
        with self.assertRaises(ReauthError) as raised:
            capped.create('codex', 'Active 4', 'owner')
        self.assertEqual(raised.exception.status, 429)
        self.assertEqual(sum(1 for c in proxy.calls if c.startswith('/oauth/session?')), 0)
        self.assertTrue(all(capped.sessions[sid].status == 'wait' for sid in active_ids))
        # Finished sessions ARE capped to max_sessions=2 (keeping the most recent finished sessions).
        for sid in active_ids[:3]:
            capped.cancel(sid, 'owner')
        finished = [sid for sid, s in capped.sessions.items() if s.status != 'wait']
        self.assertEqual(len(finished), 2)
        self.assertIn(active_ids[3], capped.sessions)
        self.assertEqual(capped.sessions[active_ids[3]].status, 'wait')

    def test_native_callback_reaches_original_host(self):
        for mode, expected, session_id in (
            ('add', 'api/accounts/add', None),
            ('attached', 'api/reauth/s/attach', 's'),
            ('committing', 'api/accounts/acct/reauth', None),
        ):
            with self.subTest(mode=mode):
                with socket.socket() as sock:
                    sock.bind(('127.0.0.1', 0))
                    port = sock.getsockname()[1]
                done, callbacks, failures, results, progress, calls, failed, clock = threading.Event(), [], [], [], [], [], [], [0.0]
                now = lambda: time.time() + clock[0]
                session = {'id': 's', 'url': 'https://auth.openai.com/oauth/authorize?state=st',
                           'expires_at': now() + (0.4 if mode == 'committing' else 10), 'provider': 'codex',
                           'action': 'add' if mode == 'add' else 'reauth', 'label': 'Test'}
                class FastServer(signin.CallbackServer):
                    def handle_request(self):
                        if callbacks and self.timeout > 0:
                            self.timeout, clock[0] = 0.001, clock[0] + 0.5
                        return super().handle_request()
                def request(path, body=None):
                    calls.append(path)
                    if path == expected:
                        return session
                    if path.endswith('/callback'):
                        callbacks.append(body['redirect_url'])
                        return {'status': 'wait'}
                    if callbacks and not failed:
                        failed.append(True)
                        raise OSError('blip')
                    return {'status': 'ok' if callbacks and (mode != 'committing' or now() >= session['expires_at']) else 'wait'}
                def send():
                    base = f'http://localhost:{port}/auth/callback?'
                    try:
                        for q in ('state=wrong&code=x', 'state=st', 'state=st&code=x&error=no'):
                            with self.assertRaises(HTTPError) as err:
                                urlopen(base + q, timeout=3)
                            err.exception.close()
                        with urlopen(base + 'state=st&code=x', timeout=3) as resp:
                            self.assertIn(b'Sign-in received', resp.read())
                    except Exception as error:
                        failures.append(error)
                        done.set()
                account = {'provider': 'codex', 'label': 'Test', **({} if mode == 'add' else {'id': 'acct'})}
                with patch('signin.CALLBACKS', {'codex': (port, '/auth/callback')}), patch('signin.CallbackServer', FastServer), \
                        patch('signin.time', SimpleNamespace(time=now, monotonic=lambda: time.monotonic() + clock[0])):
                    native = signin.NativeSignIn(request, lambda _: threading.Thread(target=send, daemon=True).start(),
                                                 lambda msg: (results.append(msg), done.set()), progress.append)
                    native.start(account, session_id)
                    self.assertTrue(done.wait(8))
                self.assertEqual((failures, len(callbacks), native.active, len(progress), calls[0], calls.count(expected)),
                                 ([], 1, None, 2, expected, 1))
                self.assertIn('added on the proxy host' if mode == 'add' else 'reauthenticated on the proxy host', results[0])
