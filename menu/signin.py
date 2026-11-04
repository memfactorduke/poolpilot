"""Receive a local OAuth callback and deliver it to the original proxy host."""
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Event, Lock, Thread
import time
from urllib.parse import parse_qs, urlsplit

CALLBACKS = {'codex': (1455, '/auth/callback'), 'claude': (54545, '/callback')}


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

    def start(self, account, session_id=None):
        if account['provider'] not in CALLBACKS:
            self.finished('Browser reauthentication is unavailable for this provider.')
            return
        with self.lock:
            if self.active is not None:
                self.finished('A sign-in is already open. Finish or cancel it first.')
                return
            cancel = Event()
            self.active = (account.get('id') or account['provider'], cancel)
        Thread(target=self._run, args=(account, cancel, session_id), daemon=True).start()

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

        try:
            server = CallbackServer(('127.0.0.1', port), Callback)
            server.timeout = 0.5
            if session_id:
                session = request(f'api/reauth/{session_id}/attach', {})
                if session.get('provider') != account['provider'] or session.get('action') not in {'add', 'reauth'}:
                    raise ValueError('Sign-in provider mismatch')
                account = {**account, 'label': session['label']}
            else:
                session = (request(f"api/accounts/{account['id']}/reauth", {'source': 'menu'}) if account.get('id') else
                           request('api/accounts/add', {'provider': account['provider'], 'label': account['label'], 'source': 'menu'}))
            self.progress('Finish sign-in in your browser…')
            self.open_url(session['url'])
            next_poll = 0
            while not cancel.is_set() and time.time() < session['expires_at'] + (60 if callback_received.is_set() else 0):
                server.handle_request()
                if time.monotonic() < next_poll:
                    continue
                next_poll = time.monotonic() + 2
                status = request(f"api/reauth/{session['id']}")['status']
                if status == 'ok':
                    verb = 'reauthenticated' if account.get('id') else 'added'
                    result = f"{account['label']} {verb} on the proxy host."
                    completed = True
                    return
                if status != 'wait':
                    result = {'expired': 'Sign-in expired. Try again.', 'cancelled': 'Sign-in cancelled.'}.get(
                        status, 'Sign-in failed. Use the original account and workspace, then try again.')
                    return
            if not cancel.is_set():
                result = 'Sign-in expired. Try again.'
        except OSError as error:
            result = ('The sign-in callback port is busy. Finish the other sign-in, then retry.'
                      if server is None else f'Sign-in could not finish ({type(error).__name__}).')
        except (KeyError, ValueError):
            result = 'The proxy returned an invalid sign-in session.'
        finally:
            if server is not None:
                server.server_close()
            if session is not None and not completed:
                try:
                    request(f"api/reauth/{session['id']}/cancel", {})
                except OSError:
                    pass
            with self.lock:
                self.active = None
            self.finished(result)
