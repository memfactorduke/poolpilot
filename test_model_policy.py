from pathlib import Path
import tempfile
from threading import Lock
import unittest

from dashboard import Dashboard, codex_picker_model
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

    def test_persistent_picker_uses_request_version_even_on_cache_fallback(self):
        model = {'slug': 'gpt-6.3-astra', 'default_reasoning_level': 'low',
                 'supported_reasoning_levels': [{'effort': 'low'}, {'effort': 'ultra'}],
                 'model_messages': {'persistent_instructions': 'Keep working',
                                    'persistent_turn_budget': {'budget_seconds': 86400}}}
        with tempfile.TemporaryDirectory() as tmp:
            proxy = ConfigProxy()
            proxy.get_models = lambda provider, version: [model]
            app = Dashboard.__new__(Dashboard)
            app.__dict__.update(lock=Lock(), catalog_lock=Lock(), catalogs={}, catalog_file=Path(tmp) / 'catalog.json',
                                proxy=proxy, policy=ModelPolicy(proxy, Path(tmp)),
                                snapshot={'updated_at': 1, 'accounts': [{'provider': 'codex', 'enabled': True,
                                                                        'models': [model['slug']]}]})
            app.policy.initialize()
            modern = app.codex_catalog('0.177.0')['models'][0]
            self.assertEqual([x['effort'] for x in modern['supported_reasoning_levels']], ['low', 'ultra', 'persistent'])
            self.assertEqual(modern['default_reasoning_level'], 'low')
            self.assertEqual(len(model['supported_reasoning_levels']), 2)
            app.snapshot['updated_at'] = None
            legacy = app.codex_catalog('0.176.9')['models'][0]
            self.assertEqual(legacy['supported_reasoning_levels'], model['supported_reasoning_levels'])
            self.assertEqual(app.codex_catalog('0.177.4')['models'][0], modern)

    def test_persistent_needs_matching_model_and_complete_metadata(self):
        messages = {'persistent_instructions': 'Continue', 'persistent_turn_budget': {'budget_seconds': 10}}
        model = {'slug': 'gpt-6.3-astra', 'supported_reasoning_levels': [{'effort': 'low'}], 'model_messages': messages}
        for changed in [{'slug': 'gpt-6.2-astra'}, {'model_messages': None}, {'supported_reasoning_levels': []},
                        {'supported_reasoning_levels': [None]},
                        {'model_messages': {**messages, 'persistent_instructions': ' '}},
                        {'model_messages': {**messages, 'persistent_turn_budget': None}},
                        {'model_messages': {**messages, 'persistent_turn_budget': {'budget_seconds': 0}}},
                        {'model_messages': {**messages, 'persistent_turn_budget': {'budget_seconds': '10'}}},
                        {'supported_reasoning_levels': [{'effort': 'low'}, {'effort': 'persistent', 'description': 'Native'}]}]:
            original = {**model, **changed}
            with self.subTest(changed=changed):
                self.assertEqual(codex_picker_model(original, '0.177.4'), original)
