"""Account-scoped OAuth sessions held on the proxy host."""
from dataclasses import dataclass, field
import secrets
from threading import Lock
import sys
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
    finished_at: float = 0

    callback_received: bool = False
    label: str = ''
    source: str = 'web'
    native_attached: bool = False
    attempt: str = field(default_factory=lambda: secrets.token_hex(16))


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
    def __init__(self, proxy, resolve, changed, adopt=None, record=None):
        self.proxy = proxy
        self.resolve = resolve
        self.changed = changed
        self.adopt = adopt
        self.record = record
        self.sessions = {}
        self.lock = Lock()

    def _session(self, identifier, owner):
        session = self.sessions.get(identifier)
        if session is None or session.owner != owner:
            raise ReauthError(404, 'Sign-in session not found.')
        self._expire(session, time.time())
        return session

    def _cancel(self, session):
        try:
            return self.proxy.manage('/oauth/session?' + urlencode({'state': session.state}), 'DELETE')
        except OSError:
            return None

    def _view(self, identifier, session):
        return {'id': identifier, 'status': session.status, 'provider': session.provider,
                'expires_at': session.expires_at, 'account_id': session.account,
                'action': 'reauth' if session.name else 'add', 'label': session.label,
                'callback_received': session.callback_received, 'native_attached': session.native_attached}

    def create(self, provider, label, owner, source='web'):
        if not isinstance(provider, str) or provider not in CALLBACKS or not isinstance(label, str) or not 1 <= len(label.strip()) <= 80:
            raise ReauthError(400, 'Choose Codex or Claude and an account name of 1–80 characters.')
        if any(ord(character) < 32 for character in label):
            raise ReauthError(400, 'Account names must use printable characters.')
        return self.start(None, owner, provider, label.strip(), source)

    def start(self, account, owner, provider=None, label='', source='web'):
        if not isinstance(source, str) or source not in {'web', 'menu'}:
            raise ReauthError(400, 'Invalid sign-in source.')
        with self.lock:
            now = time.time()
            for identifier, session in list(self.sessions.items()):
                self._expire(session, now)
                if session.status != 'wait' and now > max(session.expires_at, session.finished_at) + 60:
                    del self.sessions[identifier]
                elif (session.account == account and session.status == 'wait'
                      and (account is not None or session.provider == provider)):
                    if session.owner == owner:
                        return {**self._view(identifier, session), 'url': session.url}
                    raise ReauthError(409, 'This account already has a sign-in in progress.')
            target = self.resolve(account) if account is not None else {}
            provider = (target.get('provider') or target.get('type')) if target else provider
            if provider not in CALLBACKS:
                raise ReauthError(400, 'Browser reauthentication is not supported for this account.')
            parameters = {'provider': provider, 'is_webui': 'false'}
            if target:
                parameters['name'] = target['name']
            result = self.proxy.manage('/oauth/auth-url?' + urlencode(parameters))
            state, url = result.get('state'), result.get('url')
            try:
                parsed = urlsplit(url)
                query = parse_qs(parsed.query)
                valid = ((not target or result.get('target_auth_id') == target.get('id', target['name']))
                         and isinstance(state, str) and 8 <= len(state) <= 512
                         and parsed.scheme == 'https' and parsed.hostname in PROVIDER_HOSTS[provider]
                         and parsed.port in {None, 443} and not parsed.fragment
                         and parsed.username is None and parsed.password is None
                         and query.get('state') == [state])
                redirect = query.get('redirect_uri', [''])[0]
                callback_url(redirect + ('&' if '?' in redirect else '?') + urlencode({'state': state, 'code': 'validation'}), provider, state)
            except (ValueError, TypeError, ReauthError):
                valid = False
            if not valid:
                if isinstance(state, str):
                    self.proxy.manage('/oauth/session?' + urlencode({'state': state}), 'DELETE')
                raise ReauthError(502, 'The proxy returned an invalid sign-in session.')
            identifier = secrets.token_urlsafe(32)
            session = Session(owner, account, target.get('name', ''), target.get('id', target.get('name', '')),
                              provider, state, url, now + 290,
                              label=label or target.get('label') or provider.title() + ' account', source=source)
            try:
                self._record(session, 'started')
            except OSError:
                self._cancel(session)
                raise
            self.sessions[identifier] = session
            return {**self._view(identifier, session), 'url': url}

    def _expire(self, session, now):
        if session.status != 'wait' or now < session.expires_at:
            return
        cancelled = self._cancel(session)
        if not session.callback_received or (cancelled and cancelled.get('cancelled') is True):
            self._transition(session, 'expired')
            return
        # The proxy refuses cancellation once the credential commit has begun.
        self._poll(session)
        if session.status == 'wait' and now > session.expires_at + 60:
            self._transition(session, 'error')

    def _poll(self, session):
        result = self.proxy.manage('/oauth/status?' + urlencode({'state': session.state}))
        state = result.get('status')
        if state == 'ok':
            if result.get('saved') is not True or result.get('adopted') is not True:
                outcome = 'error'
            elif session.name:
                target = self.resolve(session.account)
                outcome = ('ok' if result.get('auth_id') == session.auth_id
                                  and target['name'] == session.name
                                  and not target.get('requires_sign_in') else 'error')
            elif isinstance(result.get('auth_id'), str) and result['auth_id'] and self.adopt:
                session.account = self.adopt(result['auth_id'], session.provider, session.label)
                outcome = 'ok'
            else:
                outcome = 'error'
            self._transition(session, outcome)
            if session.status == 'ok':
                self.changed()
        elif state == 'error':
            self._transition(session, 'error')

    def status(self, identifier, owner):
        with self.lock:
            session = self._session(identifier, owner)
            if session.status == 'wait' and time.time() < session.expires_at:
                self._poll(session)
            return self._view(identifier, session)

    def callback(self, identifier, owner, redirect):
        with self.lock:
            session = self._session(identifier, owner)
            if session.status != 'wait' or session.callback_received:
                return self._view(identifier, session)
            redirect = callback_url(redirect, session.provider, session.state)
            self.proxy.manage('/oauth/callback', 'POST', {'provider': session.provider, 'redirect_url': redirect})
            self._record(session, 'callback_received')
            session.callback_received = True
            return self._view(identifier, session)

    def cancel(self, identifier, owner):
        with self.lock:
            session = self._session(identifier, owner)
            if session.status == 'wait':
                result = self._cancel(session)
                if result is not None and result.get('cancelled') is True:
                    self._transition(session, 'cancelled')
            return self._view(identifier, session)

    def _record(self, session, event):
        if self.record:
            self.record(session.attempt, event, session.account, session.provider, session.label,
                        'reauth' if session.name else 'add', session.source, session.expires_at)

    def _transition(self, session, status):
        if session.status == status:
            return
        self._record(session, {'ok': 'completed', 'error': 'failed'}.get(status, status))
        session.status = status
        session.finished_at = time.time()


    def attach(self, identifier, owner):
        with self.lock:
            session = self._session(identifier, owner)
            if session.status != 'wait' or time.time() >= session.expires_at:
                raise ReauthError(409, 'This sign-in is no longer accepting new connections.')
            session.source = 'native'
            self._record(session, 'native_opened')
            session.native_attached = True
            return {**self._view(identifier, session), 'url': session.url}

    def watch(self):
        while True:
            with self.lock:
                for identifier, session in list(self.sessions.items()):
                    if session.status != 'wait' and max(session.expires_at, session.finished_at) + 60 < time.time():
                        del self.sessions[identifier]
                pending = [(identifier, session.owner) for identifier, session in self.sessions.items()
                           if session.status == 'wait']
            for identifier, owner in pending:
                try:
                    self.status(identifier, owner)
                except (OSError, ValueError, KeyError, ReauthError) as error:
                    print(f'Sign-in observation unavailable: {type(error).__name__}', file=sys.stderr, flush=True)
            time.sleep(2)
