import json
from pathlib import Path
import stat
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from dashboard import Dashboard, account_id


class DashboardAdoptionTest(unittest.TestCase):
    def test_labels_persist_and_reload_without_overwriting_existing_metadata(self):
        files = [{'name': n, 'id': n, 'provider': p} for n, p in (('known.json', 'codex'), ('first.json', 'claude'), ('second.json', 'claude'))]
        original = {'label': 'Reserve', 'plan': 'pro', 'weight': 20}
        with TemporaryDirectory() as directory:
            root = Path(directory)
            key = root / 'k'
            key.write_text('k\n')
            config = {'proxy': {'client_key_file': key, 'management_key_file': key}, 'accounts': {'known.json': original},
                      'clickhouse': {'url': 'http://127.0.0.1:18123', 'user': 'test', 'password_file': key}, 'state_dir': root / 'state', 'logs_dir': root / 'logs'}
            app = Dashboard(config)
            with patch.object(app.proxy, 'manage', return_value={'files': files}):
                for file, label in ((files[1], 'Shared'), (files[2], 'Shared'), (files[1], 'Different'), (files[0], 'Different')):
                    self.assertEqual(app.adopt_account(file['id'], file['provider'], label), account_id(file))
            expected = {'known.json': original, 'first.json': {'label': 'Shared'}, 'second.json': {'label': 'Shared'}}
            self.assertEqual((json.loads(app.labels_file.read_text()), stat.S_IMODE(app.labels_file.stat().st_mode), Dashboard(config).labels), (expected, 0o600, expected))
