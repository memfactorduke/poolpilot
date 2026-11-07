"""Shared model visibility backed by the proxy's persisted OAuth configuration."""
import re
from threading import Lock

from reauth import ReauthError

DEFAULT_EXCLUSIONS = {
    'codex': ['gpt-6-sol', 'gpt-5.6-*'],
    'claude': ['claude-fable-*'],
}


def excluded(identifier, rules):
    return any(re.fullmatch(re.escape(rule.strip().lower()).replace(r'\*', '.*'), identifier.lower())
               for rule in rules if rule.strip())


class ModelPolicy:
    def __init__(self, proxy, state):
        self.proxy = proxy
        self.marker = state / 'model-controls-initialized'
        self.lock = Lock()

    def read(self):
        config, revision = self.proxy.configuration()
        rules = (config.get('oauth') or {}).get('excluded-models') or {}
        return rules, revision

    def initialize(self):
        with self.lock:
            if self.marker.exists():
                return
            rules, revision = self.read()
            merged = {provider: sorted(set(rules.get(provider, []) + defaults))
                      for provider, defaults in DEFAULT_EXCLUSIONS.items()}
            self.proxy.configure_exclusions(merged, revision)
            self.marker.write_text('1\n')

    def update(self, provider, identifier, enabled, revision, inventory):
        if not isinstance(provider, str) or provider not in DEFAULT_EXCLUSIONS or not isinstance(enabled, bool):
            raise ReauthError(400, 'Invalid model setting.')
        known = {model.get('slug') or model.get('id') for model in inventory}
        if not isinstance(identifier, str) or identifier not in known:
            raise ReauthError(404, 'Model not found. Refresh the catalog.')
        with self.lock:
            rules, current = self.read()
            if not isinstance(revision, str) or revision != current:
                raise ReauthError(409, 'Models changed on another device. Refresh and try again.')
            previous = rules.get(provider, [])
            # Expand matching wildcard rules so enabling one model keeps its peers disabled.
            updated = ([rule for rule in previous if not excluded(identifier, [rule])]
                       if enabled else list(previous))
            for rule in previous:
                if enabled and '*' in rule and excluded(identifier, [rule]):
                    updated.extend(model for model in known if model != identifier and excluded(model, [rule]))
            if not enabled:
                updated.append(identifier)
            self.proxy.configure_exclusions({provider: sorted(set(updated))}, current)
            # The new revision lets the web UI toggle the next model without reloading the whole status first.
            _, revision = self.read()
            return {'provider': provider, 'id': identifier, 'enabled': enabled, 'revision': revision}
