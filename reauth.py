"""Account-scoped OAuth sessions held on the proxy host."""
from dataclasses import dataclass
import secrets
from threading import Lock
import time
from urllib.parse import parse_qs, urlencode, urlsplit


class ReauthError(Exception):
    def __init__(self, status, message):
        self.status = status
        super().__init__(message)


CALLBACKS = {'codex': (1455, '/auth/callback'), 'claude': (54545, '/callback')}
PROVIDER_HOSTS = {'codex': {'auth.openai.com'}, 'claude': {'claude.ai', 'platform.claude.com', 'console.anthropic.com'}}


@dataclass
class Session:
    owner: str
    account: str
    name: str
    auth_id: str
    provider: str
    state: str
    url: str
    expires_at: float
    status: str = 'wait'
    callback_received: bool = False


def callback_url(value, provider, state):
    if not isinstance(value, str) or len(value) > 12000:
        raise ReauthError(400, 'Invalid callback URL.')
    try:
        parsed = urlsplit(value)
        port, path = CALLBACKS[provider]
        valid = (parsed.scheme == 'http' and parsed.hostname in {'localhost', '127.0.0.1'}
                 and parsed.port == port and parsed.path == path and not parsed.fragment
                 and parsed.username is None and parsed.password is None)
    except ValueError:
        valid = False
    if not valid:
        raise ReauthError(400, 'This callback does not match the sign-in session.')
    query = parse_qs(parsed.query, keep_blank_values=True)
    if query.get('state') != [state] or any(len(values) != 1 for values in query.values()):
        raise ReauthError(400, 'This callback does not match the sign-in session.')
    if bool(query.get('code', [''])[0]) == bool(query.get('error', [''])[0]):
        raise ReauthError(400, 'The callback must contain a code or a provider error.')
    return value


class Reauth:
    def __init__(self, proxy, resolve, changed):
        self.proxy = proxy
        self.resolve = resolve
        self.changed = changed
        self.sessions = {}
        self.lock = Lock()

    def _session(self, identifier, owner):
        session = self.sessions.get(identifier)
        if session is None or session.owner != owner:
            raise ReauthError(404, 'Sign-in session not found.')
        if time.time() >= session.expires_at and session.status == 'wait':
            self._cancel(session)
            session.status = 'expired'
        return session

    def _cancel(self, session):
        try:
            return self.proxy.manage('/oauth/session?' + urlencode({'state': session.state}), 'DELETE')
        except OSError:
            return None

    def _view(self, identifier, session):
        return {'id': identifier, 'status': session.status, 'provider': session.provider,
                'expires_at': session.expires_at, 'account_id': session.account}

    def start(self, account, owner):
        with self.lock:
            now = time.time()
            for identifier, session in list(self.sessions.items()):
                if now >= session.expires_at:
                    if session.status == 'wait':
                        self._cancel(session)
                    del self.sessions[identifier]
                elif session.account == account and session.status == 'wait':
                    if session.owner == owner:
                        return {**self._view(identifier, session), 'url': session.url}
                    raise ReauthError(409, 'This account already has a sign-in in progress.')
            target = self.resolve(account)
            provider = target.get('provider') or target.get('type')
            if provider not in CALLBACKS:
                raise ReauthError(400, 'Browser reauthentication is not supported for this account.')
            result = self.proxy.manage('/oauth/auth-url?' + urlencode({
                'provider': provider, 'name': target['name'], 'is_webui': 'false',
            }))
            state, url = result.get('state'), result.get('url')
            try:
                parsed = urlsplit(url)
                query = parse_qs(parsed.query)
                valid = (result.get('target_auth_id') == target.get('id', target['name'])
                         and isinstance(state, str) and 8 <= len(state) <= 512
                         and parsed.scheme == 'https' and parsed.hostname in PROVIDER_HOSTS[provider]
                         and parsed.username is None and parsed.password is None
                         and query.get('state') == [state])
                redirect = query.get('redirect_uri', [''])[0]
                callback_url(redirect + ('&' if '?' in redirect else '?') + urlencode({'state': state, 'code': 'validation'}), provider, state)
            except (ValueError, TypeError, ReauthError):
                valid = False
            if not valid:
                if isinstance(state, str):
                    self.proxy.manage('/oauth/session?' + urlencode({'state': state}), 'DELETE')
                raise ReauthError(502, 'The proxy returned an invalid targeted sign-in session.')
            identifier = secrets.token_urlsafe(32)
            session = Session(owner, account, target['name'], target.get('id', target['name']), provider, state, url, now + 290)
            self.sessions[identifier] = session
            return {**self._view(identifier, session), 'url': url}

    def status(self, identifier, owner):
        with self.lock:
            session = self._session(identifier, owner)
            if session.status == 'wait':
                result = self.proxy.manage('/oauth/status?' + urlencode({'state': session.state}))
                state = result.get('status')
                if state == 'ok':
                    target = self.resolve(session.account)
                    if (result.get('saved') is not True or result.get('adopted') is not True
                            or result.get('auth_id') != session.auth_id
                            or target['name'] != session.name or target.get('requires_sign_in')):
                        session.status = 'error'
                    else:
                        session.status = 'ok'
                        self.changed()
                elif state == 'error':
                    session.status = 'error'
            return self._view(identifier, session)

    def callback(self, identifier, owner, redirect):
        with self.lock:
            session = self._session(identifier, owner)
            if session.status != 'wait' or session.callback_received:
                return self._view(identifier, session)
            redirect = callback_url(redirect, session.provider, session.state)
            self.proxy.manage('/oauth/callback', 'POST', {'provider': session.provider, 'redirect_url': redirect})
            session.callback_received = True
            return self._view(identifier, session)

    def cancel(self, identifier, owner):
        with self.lock:
            session = self._session(identifier, owner)
            if session.status == 'wait':
                result = self._cancel(session)
                if result is not None and result.get('cancelled') is True:
                    session.status = 'cancelled'
            return self._view(identifier, session)
