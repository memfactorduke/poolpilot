import threading
import tempfile
import time
import unittest
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import urlopen
from urllib.error import HTTPError
from unittest.mock import patch
import sys
from pathlib import Path

from reauth import Reauth, ReauthError, callback_url
sys.path.insert(0, str(Path(__file__).parent / 'menu'))
from signin import NativeSignIn


class FakeProxy:
    def __init__(self):
        self.calls = []
        self.result = 'wait'

    def manage(self, path, method='GET', body=None):
        self.calls.append((path, method, body))
        if path.startswith('/oauth/auth-url?'):
            self.state = 'test-oauth-state'
            return {'state': self.state, 'target_auth_id': 'existing.json',
                    'url': 'https://auth.openai.com/oauth/authorize?' + urlencode({
                        'state': self.state, 'redirect_uri': 'http://localhost:1455/auth/callback'})}
        if path.startswith('/oauth/status?'):
            return {'status': self.result, 'saved': self.result == 'ok',
                    'adopted': self.result == 'ok', 'auth_id': 'existing.json'}
        if path.startswith('/oauth/session?'):
            return {'cancelled': True}
        return {}


class ReauthTest(unittest.TestCase):
    def setUp(self):
        self.proxy = FakeProxy()
        self.changed = []
        self.broker = Reauth(self.proxy, lambda _: {'name': 'existing.json', 'provider': 'codex'},
                             lambda: self.changed.append(True))
        self.session = self.broker.start('a' * 24, 'owner')
        self.callback = 'http://localhost:1455/auth/callback?state=test-oauth-state&code=one-time-code'

    def test_target_owner_and_callback_integrity(self):
        query = parse_qs(urlsplit(self.proxy.calls[0][0]).query)
        self.assertEqual(query['name'], ['existing.json'])
        self.assertEqual(query['is_webui'], ['false'])
        self.assertEqual(self.broker.start('a' * 24, 'owner')['id'], self.session['id'])
        for url in [self.callback.replace('localhost', 'example.com'),
                    self.callback.replace('test-oauth-state', 'wrong-state'),
                    self.callback + '&state=duplicate',
                    self.callback.replace('1455', '1456')]:
            with self.assertRaises(ReauthError):
                self.broker.callback(self.session['id'], 'owner', url)
        with self.assertRaises(ReauthError):
            self.broker.callback(self.session['id'], 'other-user', self.callback)
        self.assertFalse(any(path == '/oauth/callback' for path, _, _ in self.proxy.calls))

    def test_callback_retry_and_adoption(self):
        self.broker.callback(self.session['id'], 'owner', self.callback)
        self.broker.callback(self.session['id'], 'owner', self.callback)
        self.assertEqual(sum(path == '/oauth/callback' for path, _, _ in self.proxy.calls), 1)
        self.assertEqual(self.broker.status(self.session['id'], 'owner')['status'], 'wait')
        self.proxy.result = 'ok'
        self.assertEqual(self.broker.status(self.session['id'], 'owner')['status'], 'ok')
        self.assertEqual(len(self.changed), 1)

    def test_cancel_and_expiry(self):
        self.assertEqual(self.broker.cancel(self.session['id'], 'owner')['status'], 'cancelled')
        other = self.broker.start('b' * 24, 'owner')
        with patch('reauth.time.time', return_value=other['expires_at'] + 1):
            self.assertEqual(self.broker.status(other['id'], 'owner')['status'], 'expired')

    def test_add_account_omits_target_and_requires_adoption(self):
        adopted = []
        self.broker.adopt = lambda auth_id, provider, label, known: adopted.append((auth_id, provider, label)) or 'b' * 24
        session = self.broker.create('codex', 'New account', 'owner')
        path = next(path for path, _, _ in reversed(self.proxy.calls) if path.startswith('/oauth/auth-url?'))
        self.assertNotIn('name', parse_qs(urlsplit(path).query))
        self.assertEqual(session['action'], 'add')
        self.assertEqual(self.broker.create('codex', 'New account', 'owner')['id'], session['id'])
        with self.assertRaises(ReauthError):
            self.broker.status(session['id'], 'another-owner')
        self.proxy.result = 'ok'
        result = self.broker.status(session['id'], 'owner')
        self.assertEqual(result['status'], 'ok')
        self.assertEqual(result['account_id'], 'b' * 24)
        self.assertEqual(adopted, [('existing.json', 'codex', 'New account')])
        self.broker.status(session['id'], 'owner')
        self.assertEqual(len(adopted), 1)
        for provider, label in [('other', 'New'), ('codex', ''), ('codex', 'x' * 81), ('claude', 'bad\nlabel')]:
            with self.assertRaises(ReauthError):
                self.broker.create(provider, label, 'owner')

    def test_reauth_url_is_pinned_and_add_url_asks_for_account(self):
        broker = Reauth(self.proxy, lambda _: {'name': 'existing.json', 'id': 'existing.json', 'provider': 'codex',
                                                'email': 'work@example.com',
                                                'id_token': {'chatgpt_account_id': 'ws-123'}}, lambda: None)
        query = parse_qs(urlsplit(broker.start('c' * 24, 'owner')['url']).query)
        self.assertEqual(query['login_hint'], ['work@example.com'])
        self.assertEqual(query['current_workspace_id'], ['ws-123'])
        self.assertEqual(query['state'], ['test-oauth-state'])
        self.assertNotIn('prompt', query)
        added = parse_qs(urlsplit(broker.create('codex', 'Fresh', 'owner')['url']).query)
        self.assertEqual(added['prompt'], ['login'])
        self.assertNotIn('login_hint', added)

    def test_add_that_signs_in_a_pooled_account_reports_duplicate(self):
        adopted = []
        self.broker.known = lambda provider: frozenset({'b' * 24})
        self.broker.adopt = lambda auth_id, provider, label, known: adopted.append(known) or 'b' * 24
        self.broker.resolve = lambda _: {'name': 'existing.json', 'provider': 'codex', 'label': 'Work'}
        session = self.broker.create('codex', 'Personal', 'owner')
        self.proxy.result = 'ok'
        result = self.broker.status(session['id'], 'owner')
        self.assertEqual((result['status'], result['duplicate'], result['label']), ('ok', True, 'Work'))
        self.assertEqual(adopted, [frozenset({'b' * 24})])

    def test_reauth_with_other_account_reports_reason(self):
        self.proxy.manage_status = self.proxy.manage
        self.proxy.manage = lambda path, method='GET', body=None: (
            {'status': 'ok', 'saved': True, 'adopted': True, 'auth_id': 'other.json'}
            if path.startswith('/oauth/status?') else self.proxy.manage_status(path, method, body))
        result = self.broker.status(self.session['id'], 'owner')
        self.assertEqual((result['status'], result['reason']), ('error', 'wrong_account'))

    def test_add_sessions_do_not_mix_labels_or_reuse_nearly_expired_links(self):
        work = self.broker.create('codex', 'Work', 'owner')
        personal = self.broker.create('codex', 'Personal', 'owner')
        self.assertNotEqual(work['id'], personal['id'])
        self.assertEqual(personal['label'], 'Personal')
        other_owner = self.broker.create('codex', 'Work', 'other-owner')
        self.assertNotEqual(other_owner['id'], work['id'])
        with patch('reauth.time.time', return_value=work['expires_at'] - 30):
            fresh = self.broker.create('codex', 'Work', 'owner')
            self.assertNotEqual(fresh['id'], work['id'])
            self.assertEqual(self.broker.status(work['id'], 'owner')['status'], 'cancelled')

    def test_helper_can_report_busy_port_without_cancelling(self):
        self.broker.attach(self.session['id'], 'owner')
        view = self.broker.detach(self.session['id'], 'owner', 'port_busy')
        self.assertEqual((view['status'], view['native_attached'], view['native_error']), ('wait', False, 'port_busy'))
        with self.assertRaises(ReauthError):
            self.broker.detach(self.session['id'], 'owner', 'anything')
        self.assertFalse(any(path.startswith('/oauth/session?') for path, _, _ in self.proxy.calls))

    def test_native_port_busy_reports_to_web_and_keeps_session(self):
        import socket
        busy = socket.socket()
        busy.bind(('127.0.0.1', 0))
        busy.listen()
        self.addCleanup(busy.close)
        calls, results, done = [], [], threading.Event()
        session = {'id': 'shared', 'url': 'https://auth.openai.com/oauth/authorize?state=s', 'expires_in': 200,
                   'expires_at': time.time() + 200, 'provider': 'codex', 'action': 'add', 'label': 'Work'}
        def request(path, body=None):
            calls.append((path, body))
            return session
        with patch('signin.CALLBACKS', {'codex': (busy.getsockname()[1], '/auth/callback')}):
            native = NativeSignIn(request, lambda _: self.fail('browser opened'), lambda m: (results.append(m), done.set()))
            native.start({'provider': 'codex', 'label': 'Work'}, 'shared')
            self.assertTrue(done.wait(5))
        self.assertIn('in use', results[0])
        self.assertEqual([path for path, _ in calls], ['api/reauth/shared/attach', 'api/reauth/shared/detach'])
        self.assertEqual(calls[1][1], {'reason': 'port_busy'})

    def test_expired_commit_that_keeps_failing_ends_and_does_not_block_others(self):
        def broken_adopt(*_):
            raise ReauthError(502, 'The new credential is not active on the proxy host.')
        self.broker.adopt = broken_adopt
        session = self.broker.create('codex', 'Work', 'owner')
        self.broker.callback(session['id'], 'owner', self.callback)
        self.proxy.result = 'ok'
        cancel = self.proxy.manage
        self.proxy.manage = lambda path, method='GET', body=None: (
            {'cancelled': False} if path.startswith('/oauth/session?') else cancel(path, method, body))
        with patch('reauth.time.time', return_value=session['expires_at'] + 30):
            with self.assertRaises(ReauthError):
                self.broker.status(session['id'], 'owner')
            self.assertEqual(self.broker.start('c' * 24, 'other-owner')['status'], 'wait')
        with patch('reauth.time.time', return_value=session['expires_at'] + 61):
            result = self.broker.status(session['id'], 'owner')
        self.assertEqual((result['status'], result['reason']), ('error', 'not_saved'))

    def test_history_failure_does_not_leave_session_waiting(self):
        def record(*args):
            if args[1] == 'cancelled':
                raise OSError('disk full')
        self.broker.record = record
        session = self.broker.start('d' * 24, 'owner')
        self.assertEqual(self.broker.cancel(session['id'], 'owner')['status'], 'cancelled')

    def test_reused_session_is_marked(self):
        self.assertNotIn('reused', self.session)
        self.assertTrue(self.broker.start('a' * 24, 'owner')['reused'])

    def test_repeated_continue_reopens_the_running_sign_in(self):
        import socket
        with socket.socket() as probe:
            probe.bind(('127.0.0.1', 0))
            port = probe.getsockname()[1]
        session = {'id': 'shared', 'url': 'https://auth.openai.com/oauth/authorize?state=s', 'expires_in': 200,
                   'expires_at': time.time() + 200, 'provider': 'codex', 'action': 'reauth', 'label': 'Work'}
        calls, opened, results = [], [], []
        both_opened = threading.Event()
        def request(path, body=None):
            calls.append(path)
            return session if path.endswith('/attach') else {'status': 'wait'}
        def open_url(url):
            opened.append(url)
            if len(opened) == 2:
                both_opened.set()
        with patch('signin.CALLBACKS', {'codex': (port, '/auth/callback')}):
            native = NativeSignIn(request, open_url, results.append)
            native.start({'provider': 'codex', 'id': 'a' * 24, 'label': 'Work'}, 'shared')
            for _ in range(50):
                if opened:
                    break
                time.sleep(0.05)
            native.start({'provider': 'codex', 'id': 'a' * 24, 'label': 'Work'}, 'shared')
            self.assertTrue(both_opened.wait(5))
            native.cancel()
            for _ in range(50):
                if native.active is None:
                    break
                time.sleep(0.05)
        self.assertNotIn('api/reauth/shared/detach', calls)
        self.assertEqual(results, ['Sign-in cancelled.'])

    def test_menu_reauth_joining_a_web_sign_in_keeps_it_when_port_is_busy(self):
        import socket
        busy = socket.socket()
        busy.bind(('127.0.0.1', 0))
        busy.listen()
        self.addCleanup(busy.close)
        session = {'id': 'web-session', 'url': 'https://auth.openai.com/oauth/authorize?state=s', 'expires_in': 200,
                   'expires_at': time.time() + 200, 'provider': 'codex', 'action': 'reauth', 'label': 'Work'}
        calls, done = [], threading.Event()
        def request(path, body=None):
            calls.append(path)
            return {**session, 'reused': True} if path.endswith('/reauth') else session
        with patch('signin.CALLBACKS', {'codex': (busy.getsockname()[1], '/auth/callback')}):
            NativeSignIn(request, lambda _: None, lambda _: done.set()).start(
                {'provider': 'codex', 'id': 'a' * 24, 'label': 'Work'})
            self.assertTrue(done.wait(5))
        self.assertEqual(calls, ['api/accounts/' + 'a' * 24 + '/reauth', 'api/reauth/web-session/attach',
                                 'api/reauth/web-session/detach'])

    def test_native_callback_reaches_original_host(self):
        for mode in ['menu', 'add', 'attached', 'committing']:
            with self.subTest(mode=mode):
                self.native_callback(mode)

    def native_callback(self, mode):
        import socket
        with socket.socket() as socket_:
            socket_.bind(('127.0.0.1', 0))
            port = socket_.getsockname()[1]
        complete = threading.Event()
        callback_complete = threading.Event()
        callbacks = []
        failures = []
        results = []
        progress = []
        calls = []
        calls_failed = []
        session = {'id': 'session', 'url': 'https://auth.openai.com/oauth/authorize?state=native-state',
                   'expires_at': time.time() + (0.4 if mode == 'committing' else 10), 'provider': 'codex', 'action': 'add' if mode == 'add' else 'reauth',
                   'label': 'Test account'}
        def request(path, body=None):
            calls.append((path, body))
            if path.endswith('/reauth') or path == 'api/accounts/add' or path.endswith('/attach'):
                return session
            if path.endswith('/callback'):
                callbacks.append(body['redirect_url'])
                return {'status': 'wait'}
            if callbacks and not calls_failed:
                calls_failed.append(True)
                raise OSError('network blip')
            return {'status': 'ok' if callbacks and (mode != 'committing' or time.time() >= session['expires_at']) else 'wait'}
        def browser(_):
            def callback():
                try:
                    for query in ['state=wrong&code=x', 'state=native-state', 'state=native-state&code=x&error=no']:
                        with self.assertRaises(HTTPError) as rejected:
                            urlopen(f'http://localhost:{port}/auth/callback?' + query, timeout=3)
                        rejected.exception.close()
                    with urlopen(f'http://localhost:{port}/auth/callback?state=native-state&code=x', timeout=3) as response:
                        self.assertEqual(response.status, 200)
                        self.assertIn(b'Sign-in received', response.read())
                except Exception as error:
                    failures.append(error)
                finally:
                    callback_complete.set()
            threading.Thread(target=callback, daemon=True).start()
        def finish(message):
            results.append(message)
            complete.set()
        account = {'provider': 'codex', 'label': 'Test account'}
        if mode != 'add':
            account['id'] = 'a' * 24
        with patch('signin.CALLBACKS', {'codex': (port, '/auth/callback')}):
            native = NativeSignIn(request, browser, finish, progress.append)
            native.start(account, 'shared-session' if mode == 'attached' else None)
            self.assertTrue(callback_complete.wait(8))
            self.assertTrue(complete.wait(8))
        self.assertEqual(failures, [])
        self.assertEqual(len(callbacks), 1)
        self.assertIn('added on the proxy host' if mode == 'add' else 'reauthenticated on the proxy host', results[0])
        self.assertIsNone(native.active)
        self.assertEqual(len(progress), 2)
        expected = ('api/reauth/shared-session/attach' if mode == 'attached' else
                    'api/accounts/add' if mode == 'add' else 'api/accounts/' + 'a' * 24 + '/reauth')
        self.assertEqual(calls[0][0], expected)
        self.assertEqual(sum(path == expected for path, _ in calls), 1)


if __name__ == '__main__':
    unittest.main()
