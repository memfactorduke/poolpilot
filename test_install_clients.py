import importlib.util
import os
from pathlib import Path
import tempfile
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
    def configure(self, raw, chatgpt_login=None, expect_login=True):
        updated = install_clients.codex_config(raw, KEY, CATALOG, chatgpt_login=chatgpt_login)
        parsed = tomllib.loads(updated)
        self.assertEqual(parsed['model_provider'], 'poolpilot')
        provider = parsed['model_providers']['poolpilot']
        self.assertIs(provider['requires_openai_auth'], expect_login)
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

    def test_skipping_chatgpt_login_uses_the_gateway_key_alone(self):
        self.configure('', chatgpt_login=False, expect_login=False)

    def test_reinstall_keeps_the_installed_chatgpt_login_choice(self):
        skipped = self.configure('model = "x"\n', chatgpt_login=False, expect_login=False)
        self.assertEqual(self.configure(skipped, expect_login=False), skipped)
        self.configure(skipped, chatgpt_login=True, expect_login=True)

    def test_tables_codex_appended_inside_the_block_survive_a_reinstall(self):
        first = self.configure('model = "x"\n')
        appended = first + '\n[hooks.state]\n\n[hooks.state."/h.json:pre_tool_use:0:0"]\ntrusted_hash = "sha256:abc"\n'
        again = self.configure(appended, chatgpt_login=False, expect_login=False)
        state = tomllib.loads(again)['hooks']['state']
        self.assertEqual(state['/h.json:pre_tool_use:0:0'], {'trusted_hash': 'sha256:abc'})
        self.assertEqual(again.count('[hooks.state]'), 1)
        self.assertEqual(self.configure(again, expect_login=False), again)

    def test_installed_choice_reads_none_without_a_provider(self):
        self.assertIsNone(install_clients.installed_chatgpt_login(''))
        self.assertIsNone(install_clients.installed_chatgpt_login('model = "x"\n'))

    def test_local_catalog_override_is_still_rejected(self):
        with self.assertRaises(ValueError):
            install_clients.codex_config('model_catalog_json = "/tmp/x.json"\n', KEY, CATALOG)

    def test_profile_text_pins_discovery(self):
        profile = install_clients.pin_catalog_discovery(
            'model_provider = "poolpilot"\n' + install_clients.provider(KEY, CATALOG))
        self.assertIs(discovery(profile), True)
        self.assertIn('poolpilot', tomllib.loads(profile)['model_providers'])

    def test_profile_provider_is_left_alone_and_default_is_set(self):
        updated = self.configure('model = "x"\n\n[profiles.work]\nmodel_provider = "openai"\n')
        self.assertEqual(tomllib.loads(updated)['profiles']['work']['model_provider'], 'openai')

    def test_multiline_string_text_is_not_edited(self):
        raw = 'instructions = """\nmodel_provider = keep me\n"""\nmodel_provider = "openai"\n'
        updated = self.configure(raw)
        self.assertEqual(tomllib.loads(updated)['instructions'], 'model_provider = keep me\n')


class FileWriteTest(unittest.TestCase):
    def test_symlinked_config_is_written_through_and_backup_is_exact(self):
        with tempfile.TemporaryDirectory() as root:
            target = Path(root) / 'dotfiles' / 'config.toml'
            target.parent.mkdir()
            target.write_bytes(b'model = "x"\r\n')
            link = Path(root) / 'config.toml'
            link.symlink_to(target)
            install_clients.backup(link)
            install_clients.atomic_private(link, 'model = "y"\n')
            self.assertTrue(link.is_symlink())
            self.assertEqual(target.read_text(), 'model = "y"\n')
            backups = list(Path(root).glob('config.toml.before-poolpilot-*'))
            self.assertEqual([path.read_bytes() for path in backups], [b'model = "x"\r\n'])
            self.assertEqual(os.stat(backups[0]).st_mode & 0o777, 0o600)


if __name__ == '__main__':
    unittest.main()
