import importlib.util
from pathlib import Path
import unittest

try:
    import tomllib
except ModuleNotFoundError:  # The client installer requires Python 3.11 or newer.
    raise unittest.SkipTest('tomllib is unavailable')

spec = importlib.util.spec_from_file_location('install_clients', Path(__file__).with_name('install-clients.py'))
install_clients = importlib.util.module_from_spec(spec)
spec.loader.exec_module(install_clients)

KEY = 'k' * 32
CATALOG = 'https://hub.example.ts.net:8319/codex/models'


def discovery(text):
    return tomllib.loads(text).get('features', {}).get('api_key_model_discovery')


class CodexConfigTest(unittest.TestCase):
    def configure(self, raw):
        updated = install_clients.codex_config(raw, KEY, CATALOG)
        parsed = tomllib.loads(updated)
        self.assertEqual(parsed['model_provider'], 'poolpilot')
        provider = parsed['model_providers']['poolpilot']
        self.assertTrue(provider['requires_openai_auth'])
        self.assertEqual(provider['experimental_bearer_token'], KEY)
        self.assertNotIn('auth', provider)
        self.assertIs(discovery(updated), True)
        return updated

    def test_empty_config_pins_catalog_discovery(self):
        self.configure('')

    def test_existing_features_table_is_extended_not_duplicated(self):
        raw = 'model = "gpt-6.1-sol"\n\n[features]\nmemories = true\n\n[desktop]\nsansFontSize = 14\n'
        updated = self.configure(raw)
        parsed = tomllib.loads(updated)
        self.assertTrue(parsed['features']['memories'])
        self.assertEqual(parsed['desktop'], {'sansFontSize': 14})
        self.assertEqual(updated.count('[features]'), 1)

    def test_explicit_disable_is_replaced(self):
        updated = self.configure('[features]\napi_key_model_discovery = false\n')
        self.assertEqual(updated.count('api_key_model_discovery'), 1)

    def test_root_dotted_features_are_supported(self):
        updated = self.configure('features.memories = true\n\n[desktop]\nx = 1\n')
        self.assertTrue(tomllib.loads(updated)['features']['memories'])

    def test_reinstall_is_idempotent(self):
        first = self.configure('[agents]\nmax_threads = 15\n')
        self.assertEqual(self.configure(first), first)

    def test_local_catalog_override_is_still_rejected(self):
        with self.assertRaises(ValueError):
            install_clients.codex_config('model_catalog_json = "/tmp/x.json"\n', KEY, CATALOG)

    def test_profile_text_pins_discovery(self):
        profile = install_clients.pin_catalog_discovery(
            'model_provider = "poolpilot"\n' + install_clients.provider(KEY, CATALOG))
        self.assertIs(discovery(profile), True)
        self.assertIn('poolpilot', tomllib.loads(profile)['model_providers'])


if __name__ == '__main__':
    unittest.main()
