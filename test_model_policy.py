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


if __name__ == '__main__':
    unittest.main()
