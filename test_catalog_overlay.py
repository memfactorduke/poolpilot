import importlib.util
import unittest
from pathlib import Path

spec = importlib.util.spec_from_file_location('catalog_overlay', Path(__file__).parent / 'proxy' / 'catalog_overlay.py')
overlay = importlib.util.module_from_spec(spec)
spec.loader.exec_module(overlay)


class CatalogOverlayTest(unittest.TestCase):
    def test_claude_release_only_fills_missing_routes(self):
        entries = [{'id': 'claude-sonnet-5-5', 'thinking': {'zero_allowed': True}}]
        overlay.add_claude_56(entries)
        self.assertEqual([m['id'] for m in entries], ['claude-sonnet-5-5', 'claude-opus-5-6', 'claude-sonnet-5-6'])
        for model in entries[1:]:
            self.assertEqual(model['type'], 'claude')
            self.assertFalse(model['thinking']['zero_allowed'])
        # Upstream may ship one model first. Its definition must win on the next build.
        upstream = {'id': 'claude-opus-5-6', 'description': 'Official'}
        partial = [dict(upstream)]
        overlay.add_claude_56(partial)
        self.assertEqual(partial, [upstream, entries[2]])

    def test_adds_missing_listed_models_to_paid_sections_from_their_family(self):
        mk = lambda i, c: {'id': i, 'display_name': i, 'created': c, 'context_length': 1, 'thinking': {'levels': ['low', 'max']}}  # noqa: E731
        paid = [mk('gpt-6-astra', 1), mk('gpt-6.1-sol', 3), mk('gpt-6-sol', 2)]
        upstream = {'codex-free': [mk('gpt-6-luna', 1)], 'claude': [mk('claude-x', 1)],
                    **{s: [dict(x) for x in paid] for s in overlay.PAID_SECTIONS}}
        live = {'models': [
            {'slug': 'gpt-6.2-sol', 'visibility': 'list', 'description': 'New Sol.', 'context_window': 500000},
            {'slug': 'gpt-6.2-astra', 'visibility': 'list', 'description': 'New Astra.', 'context_window': 272000},
            {'slug': 'gpt-reserve', 'visibility': 'hide'},
            {'slug': 'gpt-6.1-sol', 'visibility': 'list'},
        ]}
        merged, added = overlay.merge_models(upstream, live, now=99)
        self.assertEqual(added, [(s, m) for s in overlay.PAID_SECTIONS for m in ['gpt-6.2-sol', 'gpt-6.2-astra']])
        pro = merged['codex-pro']
        self.assertEqual([x['id'] for x in pro][:3], ['gpt-6.2-sol', 'gpt-6.2-astra', 'gpt-6-astra'])
        self.assertEqual(pro[0], {'id': 'gpt-6.2-sol', 'display_name': 'GPT 6.2 Sol', 'created': 99,
                                  'context_length': 500000, 'thinking': {'levels': ['low', 'max']}, 'description': 'New Sol.'})
        self.assertEqual(overlay.display_name('gpt-6-astra'), 'GPT 6.0 Astra')
        self.assertEqual((merged['codex-free'], merged['claude'], upstream['codex-pro'][0]['id']),
                         (upstream['codex-free'], upstream['claude'], 'gpt-6-astra'))
