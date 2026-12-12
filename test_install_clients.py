import contextlib
import importlib.util
import io
import os
import sys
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


    def test_settings_added_after_the_block_stay_in_the_provider(self):
        # Keys written after END still belong to [model_providers.poolpilot]. A reinstall used to move
        # them above the new block, into whatever table came before it.
        first = self.configure('[tui]\nscreen_reader_detection_done = true\n')
        tuned = first + '# Retry through upstream overloads.\nstream_max_retries = 12\nrequest_max_retries = 8\n'
        again = self.configure(tuned)
        parsed = tomllib.loads(again)
        self.assertEqual(parsed['tui'], {'screen_reader_detection_done': True})
        provider = parsed['model_providers']['poolpilot']
        self.assertEqual((provider['stream_max_retries'], provider['request_max_retries']), (12, 8))
        self.assertIn('# Retry through upstream overloads.', again)
        self.assertEqual(self.configure(again), again)
        self.assertEqual(self.configure(again, chatgpt_login=False, expect_login=False).count('stream_max_retries'), 1)


class DesktopGuardTest(unittest.TestCase):
    def run_installer(self, *flags, desktop=True):
        with tempfile.TemporaryDirectory() as home:
            key = Path(home) / 'key'
            key.write_text(KEY)
            argv, environ, detect = sys.argv, dict(os.environ), install_clients.codex_desktop_installed
            sys.argv = ['install-clients.py', str(key), '--defaults', *flags]
            os.environ['HOME'] = home
            install_clients.codex_desktop_installed = lambda: desktop
            try:
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as err:
                    install_clients.main()
                return tomllib.loads((Path(home) / '.codex' / 'config.toml').read_text()), err.getvalue()
            finally:
                sys.argv, install_clients.codex_desktop_installed = argv, detect
                os.environ.clear()
                os.environ.update(environ)

    def test_skip_is_refused_where_the_codex_desktop_app_is_installed(self):
        # Without the ChatGPT sign-in, Codex desktop sends every request at Standard.
        with self.assertRaises(SystemExit):
            self.run_installer('--chatgpt-login', 'skip')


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
