import json
from pathlib import Path
import stat
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from dashboard import Dashboard, account_id


class DashboardAdoptionTest(unittest.TestCase):
    def test_labels_persist_and_reload_without_overwriting_existing_metadata(self):
        known = {'name': 'known.json', 'id': 'known.json', 'provider': 'codex'}
        first = {'name': 'first.json', 'id': 'first.json', 'provider': 'claude'}
        second = {'name': 'second.json', 'id': 'second.json', 'provider': 'claude'}
        original = {'label': 'Reserve', 'plan': 'pro', 'weight': 20}

        with TemporaryDirectory() as directory:
            root = Path(directory)
            key = root / 'test-key'
            key.write_text('test-only\n')
            config = {
                'proxy': {'client_key_file': key, 'management_key_file': key},
                'clickhouse': {
                    'url': 'http://127.0.0.1:18123',
                    'user': 'test',
                    'password_file': key,
                },
                'accounts': {'known.json': original},
                'state_dir': root / 'state',
                'logs_dir': root / 'logs',
            }
            app = Dashboard(config)
            with patch.object(app.proxy, 'manage', return_value={'files': [known, first, second]}):
                self.assertEqual(app.adopt_account(first['id'], 'claude', 'Shared'), account_id(first))
                self.assertEqual(app.adopt_account(second['id'], 'claude', 'Shared'), account_id(second))
                self.assertEqual(app.adopt_account(first['id'], 'claude', 'Different'), account_id(first))
                self.assertEqual(app.adopt_account(known['id'], 'codex', 'Different'), account_id(known))

            expected = {
                'known.json': original,
                'first.json': {'label': 'Shared'},
                'second.json': {'label': 'Shared'},
            }
            self.assertEqual(json.loads(app.labels_file.read_text()), expected)
            self.assertEqual(stat.S_IMODE(app.labels_file.stat().st_mode), 0o600)
            self.assertEqual(Dashboard(config).labels, expected)
