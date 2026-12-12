from pathlib import Path
import tempfile
from threading import Lock
import unittest

from dashboard import Dashboard
from model_policy import ModelPolicy, excluded


class ConfigProxy:
    def __init__(self): self.rules, self.revision = {'codex': ['operator-model']}, 'r1'
    def configuration(self): return {'oauth': {'excluded-models': dict(self.rules)}}, self.revision
    def configure_exclusions(self, rules, _):
        self.rules.update(rules)
        self.revision += '1'
    def get_models(self, provider, _):
        return [m for m in [{'slug': 'gpt-6.1-sol'}, {'slug': 'gpt-6-sol'}] if not excluded(m['slug'], self.rules.get(provider, []))]


class ModelPolicyTest(unittest.TestCase):
    def test_codex_catalog_observes_shared_setting(self):
        with tempfile.TemporaryDirectory() as tmp:
            proxy, models = ConfigProxy(), ['gpt-6.1-sol', 'gpt-6-sol']
            policy, inv = ModelPolicy(proxy, Path(tmp)), [{'id': m} for m in models]
            app = Dashboard.__new__(Dashboard)
            app.__dict__.update(lock=Lock(), catalog_lock=Lock(), catalogs={}, catalog_file=Path(tmp) / 'codex-catalog.json',
                                proxy=proxy, policy=policy, snapshot={'updated_at': 1, 'accounts': [{'provider': 'codex', 'enabled': True, 'models': models}]})
            policy.initialize()
            self.assertEqual([m['slug'] for m in app.codex_catalog('0.166.0')['models']], ['gpt-6.1-sol'])
            policy.update('codex', 'gpt-6-sol', True, proxy.revision, inv)
            self.assertEqual(len(app.codex_catalog('0.166.0')['models']), 2)
            for model in ('gpt-6-sol', 'gpt-6.1-sol'): policy.update('codex', model, False, proxy.revision, inv)
            self.assertEqual(app.codex_catalog('0.166.0')['models'], [])
