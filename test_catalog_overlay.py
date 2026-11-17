import importlib.util
import unittest
from pathlib import Path

spec = importlib.util.spec_from_file_location('catalog_overlay', Path(__file__).parent / 'proxy' / 'catalog_overlay.py')
overlay = importlib.util.module_from_spec(spec)
spec.loader.exec_module(overlay)


def entry(identifier, created):
    return {'id': identifier, 'display_name': identifier, 'created': created, 'context_length': 1,
            'thinking': {'levels': ['low', 'max']}}


class CatalogOverlayTest(unittest.TestCase):
    def setUp(self):
        paid = [entry('gpt-6-astra', 1), entry('gpt-6.1-sol', 3), entry('gpt-6-sol', 2), entry('gpt-6-luna', 1)]
        self.upstream = {'codex-free': [entry('gpt-6-luna', 1)], 'claude': [entry('claude-x', 1)],
                         **{section: [dict(item) for item in paid] for section in overlay.PAID_SECTIONS}}
        self.live = {'models': [
            {'slug': 'gpt-6.2-sol', 'visibility': 'list', 'description': 'New Sol.', 'context_window': 500000,
             'service_tiers': [{'id': 'priority'}, {'id': 'ultrafast'}]},
            {'slug': 'gpt-6.2-astra', 'visibility': 'list', 'description': 'New Astra.', 'context_window': 272000},
            {'slug': 'gpt-reserve', 'visibility': 'hide', 'description': 'Hidden.', 'context_window': 1},
            {'slug': 'gpt-6.1-sol', 'visibility': 'list', 'description': 'Previous Sol.', 'context_window': 500000},
        ]}

    def test_adds_missing_listed_models_to_paid_sections_from_their_family(self):
        merged, added = overlay.merge_models(self.upstream, self.live, now=99)
        self.assertEqual(added, [(section, slug) for section in overlay.PAID_SECTIONS
                                 for slug in ['gpt-6.2-sol', 'gpt-6.2-astra']])
        pro = merged['codex-pro']
        self.assertEqual([item['id'] for item in pro][:3], ['gpt-6.2-sol', 'gpt-6.2-astra', 'gpt-6-astra'])
        sol = pro[0]
        # Cloned from the newest Sol (6.1), not the older 6.0 one, with the live catalog's facts.
        self.assertEqual(sol, {'id': 'gpt-6.2-sol', 'display_name': 'GPT 6.2 Sol', 'created': 99,
                               'context_length': 500000, 'thinking': {'levels': ['low', 'max']},
                               'description': 'New Sol.'})
        self.assertEqual(overlay.display_name('gpt-6-astra'), 'GPT 6.0 Astra')
        self.assertEqual(merged['codex-free'], self.upstream['codex-free'])
        self.assertEqual(merged['claude'], self.upstream['claude'])
        self.assertEqual(self.upstream['codex-pro'][0]['id'], 'gpt-6-astra')

    def test_client_catalog_prefers_live_entries_and_drops_account_ultrafast(self):
        upstream = {'models': [{'slug': 'gpt-6.1-sol', 'description': 'Old text.'}, {'slug': 'gpt-5.5'}]}
        merged = overlay.merge_client_models(upstream, self.live)
        self.assertEqual([model['slug'] for model in merged['models']],
                         ['gpt-6.2-sol', 'gpt-6.2-astra', 'gpt-reserve', 'gpt-6.1-sol', 'gpt-5.5'])
        self.assertEqual(merged['models'][0]['service_tiers'], [{'id': 'priority'}])
        self.assertEqual(merged['models'][3]['description'], 'Previous Sol.')
        self.assertEqual(len(self.live['models'][0]['service_tiers']), 2)


if __name__ == '__main__':
    unittest.main()
