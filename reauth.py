"""Account-scoped OAuth sessions held on the proxy host."""
import secrets
from threading import Lock
import sys
import time
from urllib.parse import parse_qs, parse_qsl, urlencode, urlsplit, urlunsplit


class ReauthError(Exception):
    def __init__(self, status, message):
        self.status = status
        super().__init__(message)


CALLBACKS = {'codex': (1455, '/auth/callback'), 'claude': (54545, '/callback')}
PROVIDER_HOSTS = {'codex': {'auth.openai.com'}, 'claude': {'claude.ai', 'platform.claude.com', 'console.anthropic.com'}}
# A reused session needs enough time left for provider sign-in and two-factor prompts.
MIN_REUSE_SECONDS = 90
MAX_FINISHED_SESSIONS = 64
MAX_SESSIONS = MAX_FINISHED_SESSIONS
MAX_ACTIVE_SESSIONS = 1024
NATIVE_FAILURES = {'port_busy', 'helper_busy'}


def pin_authorize_url(url, provider, target):
    """Steer provider sign-in to the intended account, as native Codex login does.

    Reauthentication passes the account's email and workspace like Codex's workspace login.
    Adding an account asks the provider for a fresh sign-in, so a browser that is already
    signed in to a pool account cannot silently reuse it.
    """
    if provider != 'codex':
        return url
    parsed = urlsplit(url)
    query = parse_qsl(parsed.query, keep_blank_values=True)
    names = {name for name, _ in query}
    extra = []
    if target:
        claims = target.get('id_token') if isinstance(target.get('id_token'), dict) else {}
        email = target.get('email') or claims.get('email')
        workspace = claims.get('chatgpt_account_id')
        if isinstance(workspace, str) and 0 < len(workspace) <= 200:
            extra.append(('current_workspace_id', workspace))
        if isinstance(email, str) and '@' in email and len(email) <= 320:
            extra.append(('login_hint', email))
    else:
        extra.append(('prompt', 'login'))
    query += [(name, value) for name, value in extra if name not in names]
    return urlunsplit(parsed._replace(query=urlencode(query)))


class Session:
    __slots__ = (
        'owner', 'account', 'name', 'auth_id', 'provider', 'state', 'url', 'expires_at',
        'status', 'finished_at', 'reason', 'duplicate', 'native_error', 'known',
        'callback_received', 'label', 'source', 'native_attached', 'attempt',
    )

    def __init__(self, owner, account, name, auth_id, provider, state, url, expires_at,
                 status='wait', finished_at=0, reason='', duplicate=False, native_error='',
                 known=frozenset(), callback_received=False, label='', source='web',
                 native_attached=False, attempt=None):
        self.owner = owner
        self.account = account
        self.name = name
        self.auth_id = auth_id
        self.provider = provider
        self.state = state
        self.url = url
        self.expires_at = expires_at
        self.status = status
        self.finished_at = finished_at
        self.reason = reason
        self.duplicate = duplicate
        self.native_error = native_error
        self.known = known
        self.callback_received = callback_received
        self.label = label
        self.source = source
        self.native_attached = native_attached
        self.attempt = secrets.token_hex(16) if attempt is None else attempt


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
    def __init__(self, proxy, resolve, changed, adopt=None, record=None, known=None,
                 max_sessions=MAX_FINISHED_SESSIONS, max_active_sessions=MAX_ACTIVE_SESSIONS):
        self.proxy = proxy
        self.resolve = resolve
        self.changed = changed
        self.adopt = adopt
        self.record = record
        # Returns the opaque handles of accounts already in the pool for one provider.
        self.known = known or (lambda provider: frozenset())
        self.max_sessions = max(1, int(max_sessions))
        self.max_active_sessions = max(1, int(max_active_sessions))
        self.sessions = {}
        self.lock = Lock()

    def _prune_finished(self):
        """Cap retained finished sessions (status != 'wait') without ever evicting active sign-ins."""
        finished = [
            (max(session.finished_at, session.expires_at), ident)
            for ident, session in self.sessions.items()
            if session.status != 'wait'
        ]
        excess = len(finished) - self.max_sessions
        if excess <= 0:
            return
        finished.sort()
        for _, victim in finished[:excess]:
            self.sessions.pop(victim, None)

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
                # Relative time lets clients with a different clock keep the same deadline.
                'expires_in': max(0, round(session.expires_at - time.time(), 1)),
                'action': 'reauth' if session.name else 'add', 'label': session.label,
                'callback_received': session.callback_received, 'native_attached': session.native_attached,
                'native_error': session.native_error, 'reason': session.reason,
                'duplicate': session.duplicate}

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
                try:
                    self._expire(session, now)
                except (OSError, ValueError, KeyError, TypeError, ReauthError):
                    pass  # Another sign-in's proxy trouble must not block this one.
                if session.status != 'wait' and now > max(session.expires_at, session.finished_at) + 60:
                    del self.sessions[identifier]
                    continue
                if session.status != 'wait':
                    continue
                if account is not None and session.account == account:
                    if session.owner != owner:
                        raise ReauthError(409, 'This account already has a sign-in in progress.')
                elif not (account is None and session.account is None and session.owner == owner
                          and session.provider == provider and session.label == label
                          and not session.callback_received):
                    continue
                # Reuse a matching sign-in only when the user still has time to finish it.
                if session.expires_at - now >= MIN_REUSE_SECONDS or session.callback_received:
                    # Tell the caller it joined a sign-in that someone else may be driving.
                    return {**self._view(identifier, session), 'url': session.url, 'reused': True}
                result = self._cancel(session)
                if result is not None and result.get('cancelled') is True:
                    self._transition(session, 'cancelled')
                else:
                    raise ReauthError(409, 'This account already has a sign-in in progress.')
            self._prune_finished()
            active_count = sum(1 for session in self.sessions.values() if session.status == 'wait')
            if active_count >= self.max_active_sessions:
                raise ReauthError(429, 'Too many sign-in sessions are already in progress. Try again shortly.')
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
                              provider, state, pin_authorize_url(url, provider, target), now + 290,
                              label=label or target.get('label') or provider.title() + ' account', source=source,
                              known=frozenset() if target else frozenset(self.known(provider)))
            try:
                self._record(session, 'started')
            except OSError:
                self._cancel(session)
                raise
            self._prune_finished()
            self.sessions[identifier] = session
            return {**self._view(identifier, session), 'url': session.url}

    def _expire(self, session, now):
        if session.status != 'wait' or now < session.expires_at:
            return
        cancelled = self._cancel(session)
        if not session.callback_received or (cancelled and cancelled.get('cancelled') is True):
            self._transition(session, 'expired')
            return
        # The proxy refuses cancellation once the credential commit has begun.
        try:
            self._poll(session)
        except (OSError, ValueError, KeyError, TypeError, ReauthError):
            if now <= session.expires_at + 60:
                raise
        if session.status == 'wait' and now > session.expires_at + 60:
            # Give up after the grace period even if the proxy or adoption keeps failing.
            session.reason = session.reason or 'not_saved'
            self._transition(session, 'error')

    def _poll(self, session):
        result = self.proxy.manage('/oauth/status?' + urlencode({'state': session.state}))
        state = result.get('status')
        if state == 'ok':
            if result.get('saved') is not True or result.get('adopted') is not True:
                outcome, session.reason = 'error', 'not_saved'
            elif session.name:
                target = self.resolve(session.account)
                if result.get('auth_id') != session.auth_id or target['name'] != session.name:
                    outcome, session.reason = 'error', 'wrong_account'
                elif target.get('requires_sign_in'):
                    outcome, session.reason = 'error', 'not_saved'
                else:
                    outcome = 'ok'
            elif isinstance(result.get('auth_id'), str) and result['auth_id'] and self.adopt:
                # Adoption leaves an already-pooled account's name untouched.
                session.account = self.adopt(result['auth_id'], session.provider, session.label, session.known)
                session.duplicate = session.account in session.known
                if session.duplicate:
                    # The provider signed in an account that was already pooled; it was refreshed instead.
                    session.label = self.resolve(session.account).get('label', session.label)
                outcome = 'ok'
            else:
                outcome, session.reason = 'error', 'not_saved'
            self._transition(session, outcome)
            if session.status == 'ok':
                self.changed()
        elif state == 'error':
            session.reason = session.reason or 'proxy_rejected'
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
            if parse_qs(urlsplit(redirect).query).get('error'):
                session.reason = 'provider_declined'
            self.proxy.manage('/oauth/callback', 'POST', {'provider': session.provider, 'redirect_url': redirect})
            # Mark receipt before recording so a history failure cannot misreport the outcome.
            session.callback_received = True
            self._record(session, 'callback_received')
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
        session.status = status
        session.finished_at = time.time()
        try:
            self._record(session, {'ok': 'completed', 'error': 'failed'}.get(status, status))
        except OSError as error:
            # History is advisory; a write failure must not leave the session stuck waiting.
            print(f'Sign-in history unavailable: {type(error).__name__}', file=sys.stderr, flush=True)
        self._prune_finished()


    def attach(self, identifier, owner):
        with self.lock:
            session = self._session(identifier, owner)
            if session.status != 'wait' or time.time() >= session.expires_at:
                raise ReauthError(409, 'This sign-in is no longer accepting new connections.')
            session.source = 'native'
            session.native_error = ''
            self._record(session, 'native_opened')
            session.native_attached = True
            return {**self._view(identifier, session), 'url': session.url}

    def detach(self, identifier, owner, reason):
        """Let the native helper report that it cannot complete this sign-in."""
        if reason not in NATIVE_FAILURES:
            raise ReauthError(400, 'Invalid helper status.')
        with self.lock:
            session = self._session(identifier, owner)
            if session.status == 'wait' and not session.callback_received:
                session.native_attached = False
                session.native_error = reason
            return self._view(identifier, session)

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
