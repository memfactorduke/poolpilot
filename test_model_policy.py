import copy
from pathlib import Path
import tempfile
import unittest

import json
from threading import Lock

from dashboard import Dashboard, ultrafast_entitlement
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
        result = self.policy.update('codex', 'gpt-6-sol', True, revision, self.inventory)
        with self.assertRaises(ReauthError) as stale:
            self.policy.update('codex', 'gpt-6-luna', True, revision, self.inventory)
        self.assertEqual(stale.exception.status, 409)
        # The returned revision lets the same device switch the next model straight away.
        self.policy.update('codex', 'gpt-6-luna', True, result['revision'], self.inventory)
        self.policy.update('codex', 'gpt-6-luna', False, self.proxy.revision, self.inventory)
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

    def app(self, config, accounts, updated_at=1):
        app = Dashboard.__new__(Dashboard)
        app.lock = Lock()
        app.catalog_lock = Lock()
        app.catalogs = {}
        app.catalog_file = Path(self.temporary.name) / 'codex-catalog.json'
        app.config = config
        app.proxy = self.proxy
        app.policy = self.policy
        app.ultrafast_auth_ids = None
        app.ultrafast_model_map = None
        app.speed_lock = Lock()
        app.snapshot = {'updated_at': updated_at, 'accounts': accounts}
        return app

    def test_codex_catalog_observes_shared_setting(self):
        app = self.app({}, [{'provider': 'codex', 'enabled': True, 'available': True,
                                     'ultrafast': False, 'models': ['gpt-6.1-sol', 'gpt-6-sol']}])
        self.policy.initialize()
        self.assertEqual([model['slug'] for model in app.codex_catalog('0.166.0')['models']], ['gpt-6.1-sol'])
        self.policy.update('codex', 'gpt-6-sol', True, self.proxy.revision, self.inventory)
        self.assertEqual(len(app.codex_catalog('0.166.0')['models']), 2)
        for model in ['gpt-6-sol', 'gpt-6.1-sol']:
            self.policy.update('codex', model, False, self.proxy.revision, self.inventory)
        self.assertEqual(app.codex_catalog('0.166.0')['models'], [])

    def test_catalog_does_not_publish_empty_inventory_during_startup(self):
        app = self.app({}, [], updated_at=None)
        with self.assertRaises(OSError):
            app.codex_catalog('0.166.0')

    def test_temporarily_unavailable_seat_keeps_model_and_speed_options(self):
        app = self.app({'ultrafast_models': ['gpt-6.1-sol']}, [
            {'provider': 'codex', 'enabled': True, 'available': False,
             'ultrafast': True, 'ultrafast_models': ['gpt-6.1-sol'], 'models': ['gpt-6.1-sol']},
            {'provider': 'codex', 'enabled': False, 'available': False,
             'ultrafast': False, 'models': ['gpt-6-sol']},
        ])
        models = app.codex_catalog('0.166.0')['models']
        self.assertEqual([model['slug'] for model in models], ['gpt-6.1-sol'])
        self.assertIn('ultrafast', [tier['id'] for tier in models[0]['service_tiers']])

    def test_ultrafast_leaves_catalog_while_its_seat_needs_sign_in(self):
        app = self.app({'ultrafast_models': ['gpt-6.1-sol']}, [
            {'provider': 'codex', 'enabled': True, 'available': False, 'requires_sign_in': True,
             'ultrafast': True, 'ultrafast_models': ['gpt-6.1-sol'], 'models': ['gpt-6.1-sol']},
            {'provider': 'codex', 'enabled': True, 'available': True,
             'ultrafast': False, 'models': ['gpt-6.1-sol']},
        ])
        models = app.codex_catalog('0.166.0')['models']
        self.assertEqual([model['slug'] for model in models], ['gpt-6.1-sol'])
        self.assertNotIn('ultrafast', [tier['id'] for tier in models[0].get('service_tiers', [])])

    def test_catalog_capability_order_and_speed_metadata(self):
        order = ['gpt-6.3-astra', 'gpt-6.2-astra', 'gpt-6.2-sol', 'gpt-6-astra', 'gpt-6.1-sol', 'gpt-6.1-terra', 'gpt-6-luna']
        upstream = [{'slug': slug, 'priority': 99 - i,
                     'service_tiers': [{'id': 'priority'}], 'context_window': 12345}
                    for i, slug in enumerate(reversed(order))]
        self.proxy.get_models = lambda provider, version: upstream
        app = self.app({'ultrafast_models': order[1:3]}, [
            {'provider': 'codex', 'enabled': True, 'available': True, 'ultrafast': True,
             'ultrafast_models': order[1:3], 'models': order}])
        self.policy.initialize()
        models = app.codex_catalog('0.166.0')['models']
        self.assertEqual([m['slug'] for m in models], order)
        self.assertEqual([m['slug'] for m in sorted(models, key=lambda m: m['priority'])], order)
        self.assertEqual([t['id'] for t in models[0]['service_tiers']], ['priority'])
        self.assertEqual([t['id'] for t in models[1]['service_tiers']], ['priority', 'ultrafast'])
        self.assertEqual(models[1]['service_tiers'][1]['name'], 'Ultrafast')
        self.assertEqual([t['id'] for t in models[3]['service_tiers']], ['priority'])
        self.assertTrue(all(m['context_window'] == 12345 for m in models))

    def test_ultrafast_appears_only_with_an_enabled_entitled_account(self):
        upstream = [{'slug': 'gpt-6.1-sol', 'service_tiers': [{'id': 'priority'}, {'id': 'ultrafast'}]}]
        self.proxy.get_models = lambda provider, version: upstream
        accounts = [{'provider': 'codex', 'enabled': True, 'models': ['gpt-6.1-sol'], 'ultrafast_models': []},
                    {'provider': 'codex', 'enabled': False, 'models': ['gpt-6.1-sol'],
                     'ultrafast_models': ['gpt-6.1-sol']}]
        app = self.app({'ultrafast_models': ['gpt-6.1-sol']}, accounts)
        tiers = app.codex_catalog('0.166.0')['models'][0]['service_tiers']
        self.assertEqual([t['id'] for t in tiers], ['priority'])
        native = {'id': 'ultrafast', 'name': 'Ultrafast', 'description': 'Native copy'}
        accounts[1].update(enabled=True, ultrafast_tiers={'gpt-6.1-sol': native})
        tiers = app.codex_catalog('0.166.0')['models'][0]['service_tiers']
        self.assertEqual(tiers[-1], native)

    def test_last_good_catalog_survives_restart_and_proxy_outage(self):
        self.proxy.get_models = lambda provider, version: [{'slug': 'gpt-6.1-sol'}]
        app = self.app({}, [{'provider': 'codex', 'enabled': True, 'models': ['gpt-6.1-sol']}])
        good = app.codex_catalog('0.166.0')
        self.assertEqual(json.loads(app.catalog_file.read_text())['0.166.0'], good)

        def down(*_):
            raise OSError('proxy restarting')
        self.proxy.get_models = down
        self.assertEqual(app.codex_catalog('0.166.0'), good)
        restarted = self.app({}, [], updated_at=None)
        restarted.catalogs = json.loads(app.catalog_file.read_text())
        self.assertEqual(restarted.codex_catalog('0.166.0'), good)
        self.assertEqual(restarted.codex_catalog('0.167.0'), good)

    def test_empty_inventory_after_startup_keeps_last_good_catalog(self):
        self.proxy.get_models = lambda provider, version: [{'slug': 'gpt-6.1-sol'}]
        app = self.app({}, [{'provider': 'codex', 'enabled': True, 'models': ['gpt-6.1-sol']}])
        good = app.codex_catalog('0.166.0')
        self.proxy.get_models = lambda provider, version: []
        self.assertEqual(app.codex_catalog('0.166.0'), good)
        self.proxy.get_models = lambda provider, version: [{'slug': 'gpt-6.1-sol'}]
        app.snapshot = {'updated_at': 2, 'accounts': [{'provider': 'codex', 'enabled': True, 'models': []}]}
        self.assertEqual(app.codex_catalog('0.166.0'), good)
        self.assertEqual(json.loads(app.catalog_file.read_text())['0.166.0'], good)

    def test_ultrafast_entitlement_evidence(self):
        native = {'gpt-6.1-sol': [{'id': 'priority'}, {'id': 'ultrafast'}], 'gpt-6.1-terra': [{'id': 'priority'}]}
        models = ['gpt-6.1-sol', 'gpt-6-astra', 'gpt-6.1-terra']
        configured = ['gpt-6.1-sol', 'gpt-6-astra']
        self.assertEqual(ultrafast_entitlement({}, 'pro', native, models, configured), (['gpt-6.1-sol'], 'catalog'))
        self.assertEqual(ultrafast_entitlement({}, 'promax', {}, models, configured),
                         (['gpt-6-astra', 'gpt-6.1-sol'], 'plan'))
        self.assertEqual(ultrafast_entitlement({}, 'promax', {}, ['gpt-6.1-terra'], configured), ([], None))
        self.assertEqual(ultrafast_entitlement({}, 'pro', {}, models, configured), ([], None))
        self.assertEqual(ultrafast_entitlement({}, 'prolite', {}, models, configured), ([], None))
        self.assertEqual(ultrafast_entitlement({'ultrafast': False}, 'promax', native, models, configured), ([], 'operator'))
        self.assertEqual(ultrafast_entitlement({'ultrafast': True}, 'pro', {}, models, configured),
                         (['gpt-6-astra', 'gpt-6.1-sol'], 'operator'))

    def test_tier_policy_publishes_detected_credentials_and_keeps_fast_rules(self):
        path = Path(self.temporary.name) / 'tier-policy.json'
        path.write_text(json.dumps({'ultrafast_auth_id': 'manual', 'fast_auth_ids': ['a']}))
        app = self.app({'tier_policy_path': str(path)}, [])
        app.publish_tier_policy(['promax-1', 'promax-2'])
        self.assertEqual(json.loads(path.read_text()), {
            'fast_auth_ids': ['a'], 'ultrafast_auth_ids': ['promax-1', 'promax-2'], 'ultrafast_auth_id': 'promax-1'})
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        app.publish_tier_policy([])
        self.assertEqual(json.loads(path.read_text()), {'fast_auth_ids': ['a']})
        unconfigured = self.app({}, [])
        unconfigured.publish_tier_policy(['x'])
        self.assertIsNone(unconfigured.ultrafast_auth_ids)

    def test_tier_policy_names_the_models_each_credential_serves_at_ultrafast(self):
        path = Path(self.temporary.name) / 'tier-policy.json'
        app = self.app({'tier_policy_path': str(path)}, [])
        models = {'promax': ['gpt-6.1-sol', 'gpt-6.2-sol'], 'pro': ['gpt-6.2-sol']}
        app.publish_tier_policy(['promax', 'pro'], models)
        self.assertEqual(json.loads(path.read_text())['ultrafast_models'], models)
        # A model-map change alone republishes, so a seat that gains or loses a model is routed right.
        app.publish_tier_policy(['promax', 'pro'], {'promax': ['gpt-6.1-sol'], 'pro': ['gpt-6.2-sol']})
        self.assertEqual(json.loads(path.read_text())['ultrafast_models']['promax'], ['gpt-6.1-sol'])
        app.publish_tier_policy([])
        self.assertNotIn('ultrafast_models', json.loads(path.read_text()))

    def test_first_publish_clears_policy_left_by_an_earlier_run(self):
        path = Path(self.temporary.name) / 'tier-policy.json'
        path.write_text(json.dumps({'ultrafast_auth_ids': ['old'], 'ultrafast_auth_id': 'old', 'fast_auth_ids': ['a']}))
        self.app({'tier_policy_path': str(path)}, []).publish_tier_policy([])
        self.assertEqual(json.loads(path.read_text()), {'fast_auth_ids': ['a']})

if __name__ == '__main__':
    unittest.main()
