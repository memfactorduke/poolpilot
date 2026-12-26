"""Receive a local OAuth callback and deliver it to the original proxy host."""
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Event, Lock, Thread
import time
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

CALLBACKS = {'codex': (1455, '/auth/callback'), 'claude': (54545, '/callback')}
FAILURES = {
    'wrong_account': 'The provider signed in a different account or workspace. Sign out of the provider '
                     'in your browser or use a private window, then try again.',
    'provider_declined': 'The provider sign-in was declined or cancelled.',
    'not_saved': 'The proxy received the sign-in but could not save the account. Try again.',
    'proxy_rejected': 'The proxy rejected this sign-in. Try again.',
}


def finished_message(account, session):
    if session.get('duplicate'):
        return f"This account is already in the pool as {session.get('label') or 'another account'}. Its sign-in was refreshed."
    verb = 'reauthenticated' if account.get('id') else 'added'
    return f"{account['label']} {verb} on the proxy host."


class CallbackServer(HTTPServer):
    def get_request(self):
        connection, address = super().get_request()
        connection.settimeout(3)
        return connection, address


class NativeSignIn:
    def __init__(self, request, open_url, finished, progress=None):
        self.request = request
        self.open_url = open_url
        self.finished = finished
        self.progress = progress or (lambda message: None)
        self.lock = Lock()
        self.active = None
        self.active_session = None  # The hub session the running sign-in is serving, once known.

    def start(self, account, session_id=None):
        if account['provider'] not in CALLBACKS:
            self.finished('Browser reauthentication is unavailable for this provider.')
            return
        with self.lock:
            if self.active is not None:
                current = self.active_session
                if session_id and current is not None and current.get('id') == session_id:
                    # A repeated "Continue in PoolPilot" for the running sign-in reopens its page.
                    Thread(target=self.open_url, args=(current['url'],), daemon=True).start()
                    return
                if session_id:
                    # Tell the waiting web dialog so it can offer the browser path at once.
                    Thread(target=self._report, args=(session_id, 'helper_busy'), daemon=True).start()
                self.finished('A sign-in is already open. Finish or cancel it first.')
                return
            cancel = Event()
            self.active = (account.get('id') or account['provider'], cancel)
        Thread(target=self._run, args=(account, cancel, session_id), daemon=True).start()

    def _report(self, session_id, reason):
        try:
            self.request(f'api/reauth/{session_id}/detach', {'reason': reason})
        except (OSError, ValueError):
            pass

    def cancel(self):
        with self.lock:
            if self.active is not None:
                self.active[1].set()

    def _run(self, account, cancel, session_id):
        session = None
        server = None
        result = 'Sign-in cancelled.'
        completed = False
        callback_received = Event()
        request = self.request
        progress = self.progress
        port, path = CALLBACKS[account['provider']]

        class Callback(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_GET(self):
                parsed = urlsplit(self.path)
                query = parse_qs(parsed.query, keep_blank_values=True)
                expected = parse_qs(urlsplit(session['url']).query)['state']
                allowed = (self.client_address[0] == '127.0.0.1' and parsed.path == path
                           and self.headers.get('Host') in {f'localhost:{port}', f'127.0.0.1:{port}'}
                           and len(self.path) < 12000 and query.get('state') == expected
                           and all(len(value) == 1 for value in query.values())
                           and bool(query.get('code', [''])[0]) != bool(query.get('error', [''])[0]))
                if not allowed:
                    self.send_error(400, 'This callback does not match the current sign-in.')
                    return
                try:
                    request(f"api/reauth/{session['id']}/callback", {
                        'redirect_url': f'http://localhost:{port}' + self.path,
                    })
                    callback_received.set()
                    progress('Finishing sign-in on the proxy host…')
                    body = ("<!doctype html><html><meta name='viewport' content='width=device-width'>"
                            "<meta name='color-scheme' content='light dark'><title>PoolPilot sign-in</title>"
                            "<style>body{font:17px/1.5 system-ui;margin:15vh auto;padding:24px;max-width:440px}"
                            "h1{font-size:28px;letter-spacing:-.04em}p{opacity:.75}</style>"
                            "<h1>Sign-in received</h1><p>PoolPilot is verifying your account and will show the result. "
                            "You can close this tab.</p></html>").encode()
                    self.send_response(200)
                    self.send_header('Content-Type', 'text/html; charset=utf-8')
                    self.send_header('Content-Length', str(len(body)))
                    self.send_header('Cache-Control', 'no-store')
                    self.send_header('Referrer-Policy', 'no-referrer')
                    self.end_headers()
                    self.wfile.write(body)
                except OSError:
                    self.send_error(502, 'The proxy host could not receive the sign-in. Return to PoolPilot.')

        detached = False
        try:
            if session_id:
                session = request(f'api/reauth/{session_id}/attach', {})
                if session.get('provider') != account['provider'] or session.get('action') not in {'add', 'reauth'}:
                    raise ValueError('Sign-in provider mismatch')
                account = {**account, 'label': session['label']}
            else:
                session = (request(f"api/accounts/{account['id']}/reauth", {'source': 'menu'}) if account.get('id') else
                           request('api/accounts/add', {'provider': account['provider'], 'label': account['label'], 'source': 'menu'}))
                if session.get('reused'):
                    # The hub handed back a sign-in already open on the web; join it like
                    # "Continue in PoolPilot" so a busy port does not cancel the web dialog.
                    session_id, session = session['id'], None  # Never cancel it if joining fails.
                    session = request(f'api/reauth/{session_id}/attach', {})
            with self.lock:
                self.active_session = session
            try:
                server = CallbackServer(('127.0.0.1', port), Callback)
            except OSError:
                result = (f'Port {port} is in use, often by another sign-in such as `codex login`. '
                          'Finish or quit it, or use the browser option in PoolPilot on the web.')
                if session_id:
                    # The web dialog keeps its session and switches to the browser path.
                    self._report(session_id, 'port_busy')
                    detached = True
                return
            server.timeout = 0.5
            self.progress('Finish sign-in in your browser…')
            self.open_url(session['url'])
            # Count down locally from the hub's remaining time, independent of clock drift.
            deadline = time.monotonic() + float(session.get('expires_in', session['expires_at'] - time.time()))
            next_poll = 0
            failures = 0
            while not cancel.is_set() and time.monotonic() < deadline + (60 if callback_received.is_set() else 0):
                server.handle_request()
                if time.monotonic() < next_poll:
                    continue
                next_poll = time.monotonic() + 2
                try:
                    state = request(f"api/reauth/{session['id']}")
                    failures = 0
                except OSError as error:
                    if isinstance(error, HTTPError) and error.code in (403, 404, 410):
                        # Sign-ins live in the hub's memory, so one that was open when it restarted is gone.
                        result = 'This sign-in is no longer available. Try again to open a fresh one.'
                        return
                    # A network or hub hiccup must not discard a sign-in the user is finishing.
                    failures += 1
                    if failures == 3:
                        progress('Waiting for the proxy host to respond…')
                    continue
                status = state['status']
                if status == 'ok':
                    result = finished_message(account, state)
                    completed = True
                    return
                if status != 'wait':
                    result = {'expired': 'Sign-in expired. Try again.', 'cancelled': 'Sign-in cancelled.'}.get(
                        status, FAILURES.get(state.get('reason'), 'Sign-in could not finish. Try again.'))
                    return
            if not cancel.is_set():
                result = 'Sign-in expired. Try again.'
        except OSError as error:
            result = f'Sign-in could not reach the proxy host ({type(error).__name__}).'
        except (KeyError, ValueError):
            result = 'The proxy returned an invalid sign-in session.'
        finally:
            if server is not None:
                server.server_close()
            if session is not None and not completed and not detached:
                try:
                    request(f"api/reauth/{session['id']}/cancel", {})
                except OSError:
                    pass
            with self.lock:
                self.active = None
                self.active_session = None
            self.finished(result)
