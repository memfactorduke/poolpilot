import os
from pathlib import Path
import tempfile
from threading import Lock
import time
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

    def test_model_policy_caches_by_mtime_size_and_codex_catalog_cached_reuses_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / 'active.conf'
            cfg.write_text('v1')
            calls = {'config': 0, 'models': 0}

            class CountingProxy(ConfigProxy):
                def configuration(self):
                    calls['config'] += 1
                    return super().configuration()
                def get_models(self, provider, version):
                    calls['models'] += 1
                    return super().get_models(provider, version)

            proxy = CountingProxy()
            policy = ModelPolicy(proxy, Path(tmp), config_path=cfg, cache_ttl=60.0)
            policy.read()
            policy.read()
            self.assertEqual(calls['config'], 1)
            self.assertIsNotNone(policy.peek())
            # Atomic replace with identical size & mtime still invalidates via st_ino.
            st = cfg.stat()
            replacement = Path(tmp) / 'active.conf.tmp'
            replacement.write_text('v9')  # exact same 2-byte size as 'v1'
            os.utime(replacement, ns=(st.st_atime_ns, st.st_mtime_ns))
            replacement.replace(cfg)
            self.assertIsNone(policy.peek())
            policy.read()
            self.assertEqual(calls['config'], 2)
            # TTL expiration still invalidates even when stat_key is unchanged.
            short_policy = ModelPolicy(proxy, Path(tmp), config_path=cfg, cache_ttl=0.02)
            short_policy.read()
            before = calls['config']
            time.sleep(0.03)
            self.assertIsNone(short_policy.peek())
            short_policy.read()
            self.assertEqual(calls['config'], before + 1)

            app = Dashboard.__new__(Dashboard)
            app.__dict__.update(lock=Lock(), catalog_lock=Lock(), catalogs={}, catalog_file=Path(tmp) / 'cat.json',
                                proxy=proxy, policy=policy,
                                snapshot={'updated_at': 1, 'accounts': [{'provider': 'codex', 'enabled': True,
                                                                        'models': ['gpt-6.1-sol', 'gpt-6-sol']}]})
            first = app.codex_catalog_cached('0.177.4')
            second = app.codex_catalog_cached('0.177.4')
            self.assertIs(first, second)
            self.assertEqual(calls['models'], 1)
            self.assertIsInstance(app.catalogs['0.177.4'], bytes)

            # _publish_tier_policy clears _speed_policy_cache immediately.
            tier_path = Path(tmp) / 'tier.json'
            app.config = {'tier_policy_path': str(tier_path)}
            app.speed_lock = Lock()
            app.ultrafast_auth_ids = None
            app.ultrafast_model_map = None
            self.assertFalse(app.speed_policy()['configured'])
            app.publish_tier_policy(['u1.json'], {'u1.json': ['gpt-6.3-astra']})
            self.assertTrue(app.speed_policy()['configured'])
