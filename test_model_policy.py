import copy
from pathlib import Path
import tempfile
import unittest

from dashboard import Dashboard
from model_policy import ModelPolicy, excluded
from reauth import ReauthError


class ConfigProxy:
    def __init__(self):
        self.config = {'oauth': {'excluded-models': {'codex': ['operator-model']}}}
        self.revision = 'revision-1'
        self.writes = 0

    def configuration(self):
        return copy.deepcopy(self.config), self.revision

    def configure_exclusions(self, rules, revision):
        if revision != self.revision:
            raise ReauthError(409, 'Configuration changed')
        self.config['oauth']['excluded-models'].update(copy.deepcopy(rules))
        self.writes += 1
        self.revision = 'revision-' + str(self.writes + 1)

    def get_models(self, provider, version):
        rules = self.config['oauth']['excluded-models'].get(provider, [])
        return [model for model in [{'slug': 'gpt-6.1-sol'}, {'slug': 'gpt-6-sol'}]
                if not excluded(model['slug'], rules)]


class ModelPolicyTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.proxy = ConfigProxy()
        self.policy = ModelPolicy(self.proxy, Path(self.temporary.name))
        self.inventory = [{'id': identifier} for identifier in ['gpt-6.1-sol', 'gpt-6-sol', 'gpt-6-luna']]

    def test_defaults_persist_and_only_initialize_once(self):
        self.policy.initialize()
        rules, _ = self.policy.read()
        self.assertIn('operator-model', rules['codex'])
        self.assertTrue(excluded('gpt-6-sol', rules['codex']))
        self.assertTrue(excluded('claude-fable-5', rules['claude']))
        self.assertFalse(excluded('gpt-6.1-sol', rules['codex']))
        self.assertFalse(excluded('gpt-6-luna', rules['codex']))
        self.policy.initialize()
        self.assertEqual(self.proxy.writes, 1)

    def test_toggle_concurrent_devices_and_restart(self):
        self.proxy.config['oauth']['excluded-models']['codex'].append('gpt-6-luna')
        self.policy.initialize()
        _, revision = self.policy.read()
        self.policy.update('codex', 'gpt-6-sol', True, revision, self.inventory)
        with self.assertRaises(ReauthError) as stale:
            self.policy.update('codex', 'gpt-6-luna', True, revision, self.inventory)
        self.assertEqual(stale.exception.status, 409)
        restarted = ModelPolicy(self.proxy, Path(self.temporary.name))
        restarted.initialize()
        rules, current = restarted.read()
        self.assertFalse(excluded('gpt-6-sol', rules['codex']))
        self.assertTrue(excluded('gpt-6-luna', rules['codex']))
        restarted.update('codex', 'gpt-6-sol', False, current, self.inventory)
        self.assertTrue(excluded('gpt-6-sol', restarted.read()[0]['codex']))

    def test_wildcard_peers_and_validation(self):
        self.proxy.config['oauth']['excluded-models']['codex'] = ['gpt-6-*']
        self.policy.update('codex', 'gpt-6-sol', True, self.proxy.revision, self.inventory)
        rules, revision = self.policy.read()
        self.assertFalse(excluded('gpt-6-sol', rules['codex']))
        self.assertTrue(excluded('gpt-6-luna', rules['codex']))
        for provider, identifier, enabled in [('codex', 'missing', True), ('other', 'gpt-6-sol', True),
                                               ('codex', 'gpt-6-sol', 'yes')]:
            with self.assertRaises(ReauthError):
                self.policy.update(provider, identifier, enabled, revision, self.inventory)

    def test_codex_catalog_observes_shared_setting(self):
        from threading import Lock
        app = Dashboard.__new__(Dashboard)
        app.lock = Lock()
        app.config = {}
        app.proxy = self.proxy
        app.policy = self.policy
        app.snapshot = {'updated_at': 1, 'accounts': [{'provider': 'codex', 'enabled': True, 'available': True,
                                     'ultrafast': False, 'models': ['gpt-6.1-sol', 'gpt-6-sol']}]}
        self.policy.initialize()
        self.assertEqual([model['slug'] for model in app.codex_catalog('0.166.0')['models']], ['gpt-6.1-sol'])
        self.policy.update('codex', 'gpt-6-sol', True, self.proxy.revision, self.inventory)
        self.assertEqual(len(app.codex_catalog('0.166.0')['models']), 2)
        for model in ['gpt-6-sol', 'gpt-6.1-sol']:
            self.policy.update('codex', model, False, self.proxy.revision, self.inventory)
        self.assertEqual(app.codex_catalog('0.166.0')['models'], [])

    def test_catalog_does_not_publish_empty_inventory_during_startup(self):
        from threading import Lock
        app = Dashboard.__new__(Dashboard)
        app.lock = Lock()
        app.config = {}
        app.proxy = self.proxy
        app.policy = self.policy
        app.snapshot = {"accounts": [], "updated_at": None}
        with self.assertRaises(OSError):
            app.codex_catalog('0.166.0')

    def test_temporarily_unavailable_seat_keeps_model_and_speed_options(self):
        from threading import Lock
        app = Dashboard.__new__(Dashboard)
        app.lock = Lock()
        app.config = {'ultrafast_models': ['gpt-6.1-sol']}
        app.proxy = self.proxy
        app.policy = self.policy
        app.snapshot = {'updated_at': 1, 'accounts': [
            {'provider': 'codex', 'enabled': True, 'available': False,
             'ultrafast': True, 'models': ['gpt-6.1-sol']},
            {'provider': 'codex', 'enabled': False, 'available': False,
             'ultrafast': False, 'models': ['gpt-6-sol']},
        ]}
        models = app.codex_catalog('0.166.0')['models']
        self.assertEqual([model['slug'] for model in models], ['gpt-6.1-sol'])
        self.assertIn('ultrafast', [tier['id'] for tier in models[0]['service_tiers']])

    def test_ultrafast_leaves_catalog_while_its_seat_needs_sign_in(self):
        from threading import Lock
        app = Dashboard.__new__(Dashboard)
        app.lock = Lock()
        app.config = {'ultrafast_models': ['gpt-6.1-sol']}
        app.proxy = self.proxy
        app.policy = self.policy
        app.snapshot = {'updated_at': 1, 'accounts': [
            {'provider': 'codex', 'enabled': True, 'available': False, 'requires_sign_in': True,
             'ultrafast': True, 'models': ['gpt-6.1-sol']},
            {'provider': 'codex', 'enabled': True, 'available': True,
             'ultrafast': False, 'models': ['gpt-6.1-sol']},
        ]}
        models = app.codex_catalog('0.166.0')['models']
        self.assertEqual([model['slug'] for model in models], ['gpt-6.1-sol'])
        self.assertNotIn('ultrafast', [tier['id'] for tier in models[0].get('service_tiers', [])])

    def test_catalog_capability_order_and_speed_metadata(self):
        from threading import Lock
        order = ['gpt-6-astra', 'gpt-6.1-sol', 'gpt-6.1-terra', 'gpt-6-luna']
        upstream = [{'slug': slug, 'priority': 99 - i,
                     'service_tiers': [{'id': 'priority'}], 'context_window': 12345}
                    for i, slug in enumerate(reversed(order))]
        app = Dashboard.__new__(Dashboard)
        app.lock = Lock()
        app.config = {'ultrafast_models': order[:2]}
        app.proxy = self.proxy
        app.proxy.get_models = lambda provider, version: upstream
        app.policy = self.policy
        app.snapshot = {'updated_at': 1, 'accounts': [{'provider': 'codex', 'enabled': True, 'available': True,
                                     'ultrafast': True, 'models': order}]}
        self.policy.initialize()
        models = app.codex_catalog('0.166.0')['models']
        self.assertEqual([m['slug'] for m in models], order)
        self.assertEqual([m['slug'] for m in sorted(models, key=lambda m: m['priority'])], order)
        self.assertEqual([t['id'] for t in models[0]['service_tiers']], ['priority', 'ultrafast'])
        self.assertTrue(all(m['context_window'] == 12345 for m in models))


if __name__ == '__main__':
    unittest.main()
