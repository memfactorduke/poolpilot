import contextlib, importlib.util, io, os, sys, tempfile, unittest
from pathlib import Path
from unittest.mock import patch

try:
    import tomllib
except ModuleNotFoundError:  # The client installer requires Python 3.11 or newer.
    raise unittest.SkipTest('tomllib is unavailable')

spec = importlib.util.spec_from_file_location('install_clients', Path(__file__).with_name('install-clients.py'))
install_clients = importlib.util.module_from_spec(spec)
spec.loader.exec_module(install_clients)


class InstallClientsTest(unittest.TestCase):
    KEY = 'k' * 32

    def configure(self, raw, chatgpt_login=None, expect_login=True):
        updated = install_clients.codex_config(raw, self.KEY, 'https://hub.example.ts.net:8319/codex/models', chatgpt_login=chatgpt_login)
        parsed = tomllib.loads(updated)
        p = parsed['model_providers']['poolpilot']
        self.assertEqual((parsed['model_provider'], p['requires_openai_auth'], p['experimental_bearer_token'],
                          'auth' in p, parsed.get('features', {}).get('api_key_model_discovery')),
                         ('poolpilot', expect_login, self.KEY, False, True))
        return updated

    def test_settings_added_after_the_block_stay_in_the_provider(self):
        first = self.configure('[tui]\nscreen_reader_detection_done = true\n')
        again = self.configure(first + '# Retry comment.\nstream_max_retries = 12\n')
        parsed = tomllib.loads(again)
        self.assertEqual((parsed['tui'], parsed['model_providers']['poolpilot']['stream_max_retries'],
                          '# Retry comment.' in again, self.configure(again),
                          self.configure(again, chatgpt_login=False, expect_login=False).count('stream_max_retries')),
                         ({'screen_reader_detection_done': True}, 12, True, again, 1))

    def test_a_table_added_inside_the_block_is_kept_or_the_install_refused(self):
        first, line = self.configure(''), 'http_headers = { "X-Machine" = "studio" }  # mine\n'
        again = self.configure(first.replace('wire_api =', line + 'wire_api ='))
        self.assertIn(line, again)
        self.assertEqual(self.configure(again), again)
        with self.assertRaisesRegex(ValueError, "Can't carry http_headers"):
            self.configure(first.replace('wire_api =', 'http_headers.a = "1"\nhttp_headers.b = "2"\nwire_api ='))

    def test_skip_is_refused_where_the_codex_desktop_app_is_installed(self):
        with tempfile.TemporaryDirectory() as home:
            (key := Path(home) / 'key').write_text(self.KEY)
            with patch.object(sys, 'argv', ['install-clients.py', str(key), '--defaults', '--chatgpt-login', 'skip']), \
                    patch.dict(os.environ, {'HOME': home}), \
                    patch.object(install_clients, 'codex_desktop_installed', return_value=True), \
                    contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                install_clients.main()

    def test_symlinked_config_is_written_through_and_backup_is_exact(self):
        with tempfile.TemporaryDirectory() as root:
            target, link = Path(root) / 'd' / 'config.toml', Path(root) / 'config.toml'
            target.parent.mkdir()
            target.write_bytes(b'model = "x"\r\n')
            link.symlink_to(target)
            install_clients.backup(link)
            install_clients.atomic_private(link, 'model = "y"\n')
            backups = list(Path(root).glob('config.toml.before-poolpilot-*'))
            self.assertEqual((link.is_symlink(), target.read_text(), [p.read_bytes() for p in backups],
                              os.stat(backups[0]).st_mode & 0o777),
                             (True, 'model = "y"\n', [b'model = "x"\r\n'], 0o600))

    def test_backup_preserves_original_and_latest_two(self):
        with tempfile.TemporaryDirectory() as root:
            config = Path(root) / 'config.toml'
            for index in range(5):
                config.write_text(f'version = {index}\n')
                install_clients.backup(config)
            backups = sorted(Path(root).glob('config.toml.before-poolpilot-*'))
            self.assertEqual([p.read_text() for p in backups], ['version = 0\n', 'version = 3\n', 'version = 4\n'])
