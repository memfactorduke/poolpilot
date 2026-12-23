"""Shared model visibility backed by the proxy's persisted OAuth configuration."""
import fnmatch
from functools import lru_cache
import os
import re
from threading import Lock
import time

from reauth import ReauthError

DEFAULT_EXCLUSIONS = {
    'codex': ['gpt-6-sol', 'gpt-5.6-*'],
    'claude': ['claude-fable-*'],
}
POLICY_CACHE_TTL = 5.0


@lru_cache(maxsize=256)
def _compile_rule(rule):
    """Compile one normalized exclusion rule once without per-call regex overhead."""
    if '*' not in rule:
        return ('exact', rule)
    if rule.endswith('*') and '*' not in rule[:-1]:
        return ('prefix', rule[:-1])
    if '?' not in rule and '[' not in rule:
        return ('fnmatch', rule)
    return ('regex', re.compile(re.escape(rule).replace(r'\*', '.*')))


def excluded(identifier, rules):
    if not rules:
        return False
    lowered = identifier.lower()
    for raw in rules:
        rule = raw.strip().lower()
        if not rule:
            continue
        kind, matcher = _compile_rule(rule)
        if kind == 'exact':
            if lowered == matcher:
                return True
        elif kind == 'prefix':
            if lowered.startswith(matcher):
                return True
        elif kind == 'fnmatch':
            if fnmatch.fnmatchcase(lowered, matcher):
                return True
        elif matcher.fullmatch(lowered):
            return True
    return False


class ModelPolicy:
    def __init__(self, proxy, state, config_path=None, cache_ttl=POLICY_CACHE_TTL):
        self.proxy = proxy
        self.marker = state / 'model-controls-initialized'
        self.lock = Lock()
        self.config_path = config_path
        self.cache_ttl = cache_ttl
        self._cache_lock = Lock()
        self._cached = None  # (stat_key_or_none, expires_at, rules, revision)

    def _config_stat(self):
        path = self.config_path or getattr(self.proxy, 'config_file', None)
        if not path:
            return None
        try:
            st = os.stat(path)
            return (st.st_ino, st.st_mtime_ns, st.st_size)
        except OSError:
            return None

    def invalidate(self):
        with self._cache_lock:
            self._cached = None

    def peek(self):
        """Return cached (rules, revision) if still within TTL and config stat is unchanged, else None."""
        stat_key = self._config_stat()
        now = time.monotonic()
        with self._cache_lock:
            cached = self._cached
            if cached is not None:
                cached_stat, expires_at, rules, revision = cached
                if cached_stat == stat_key and now < expires_at:
                    return rules, revision
        return None

    def read(self, bypass_cache=False):
        stat_key = self._config_stat()
        if not bypass_cache:
            now = time.monotonic()
            with self._cache_lock:
                cached = self._cached
                if cached is not None:
                    cached_stat, expires_at, rules, revision = cached
                    if cached_stat == stat_key and now < expires_at:
                        return rules, revision
        config, revision = self.proxy.configuration()
        raw_rules = (config.get('oauth') or {}).get('excluded-models') or {}
        rules = {provider: tuple(items) for provider, items in raw_rules.items() if isinstance(items, (list, tuple))}
        with self._cache_lock:
            self._cached = (stat_key, time.monotonic() + self.cache_ttl, rules, revision)
        return rules, revision

    def initialize(self):
        with self.lock:
            if self.marker.exists():
                return
            rules, revision = self.read(bypass_cache=True)
            merged = {provider: sorted(set(list(rules.get(provider, ())) + defaults))
                      for provider, defaults in DEFAULT_EXCLUSIONS.items()}
            self.proxy.configure_exclusions(merged, revision)
            self.invalidate()
            self.marker.write_text('1\n')

    def update(self, provider, identifier, enabled, revision, inventory):
        if not isinstance(provider, str) or provider not in DEFAULT_EXCLUSIONS or not isinstance(enabled, bool):
            raise ReauthError(400, 'Invalid model setting.')
        known = {model.get('slug') or model.get('id') for model in inventory}
        if not isinstance(identifier, str) or identifier not in known:
            raise ReauthError(404, 'Model not found. Refresh the catalog.')
        with self.lock:
            rules, current = self.read(bypass_cache=True)
            if not isinstance(revision, str) or revision != current:
                raise ReauthError(409, 'Models changed on another device. Refresh and try again.')
            previous = rules.get(provider, ())
            # Expand matching wildcard rules so enabling one model keeps its peers disabled.
            updated = ([rule for rule in previous if not excluded(identifier, [rule])]
                       if enabled else list(previous))
            for rule in previous:
                if enabled and '*' in rule and excluded(identifier, [rule]):
                    updated.extend(model for model in known if model != identifier and excluded(model, [rule]))
            if not enabled:
                updated.append(identifier)
            self.proxy.configure_exclusions({provider: sorted(set(updated))}, current)
            self.invalidate()
            # The new revision lets the web UI toggle the next model without reloading the whole status first.
            _, revision = self.read(bypass_cache=True)
            return {'provider': provider, 'id': identifier, 'enabled': enabled, 'revision': revision}
