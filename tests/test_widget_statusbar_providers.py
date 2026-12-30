"""`Show providers as`: status-bar chips by provider name (default) or icon.

Real `desktop/plugin.js` with SYNTHETIC payloads only.
"""
import re
import unittest

from test_widget_monitor import quota_payload, run
from widget_harness import ROOT, nodes, text, tooltip_text

DATA = {'fetched_at': '2026-01-02T03:04:05Z', 'age_s': 3, 'providers': {
    'anthropic': {'windows': [{'label': 'Session', 'used_percent': 90}]},
    'openrouter': {'windows': [{'label': 'Key', 'used_percent': 0}]},
    'deepseek': {'windows': [], 'account_balances': [{'currency': 'USD', 'total_balance': '7.17'}]},
    'copilot': {'windows': [], 'unavailable_reason': 'no-data'},
}}
NAMES = ('Anthropic', 'OpenRouter', 'DeepSeek', 'Copilot')


def bar(data=DATA, **storage):
    return run(component='status', data=data, storage=storage)['tree']


def chips(tree):
    return [n for n in nodes(tree) if n.get('type') == 'button' and 'qm-sb-chip' in n['props'].get('className', '')]


def icons(tree):
    return [n['props']['data-chip-icon'] for n in nodes(tree) if 'data-chip-icon' in n.get('props', {})]


def labels(tree):
    return [c['props']['aria-label'] for c in chips(tree)]


class StatusbarProvidersTest(unittest.TestCase):
    def test_names_are_the_default(self):
        tree = bar()
        self.assertEqual(icons(tree), [])
        self.assertEqual(tree, bar(statusbarProviders='names'))
        self.assertEqual(tree, bar(statusbarProviders='nonsense'))
        shown = [text(c) for c in chips(tree)]
        for name, chip in zip(NAMES, shown):
            self.assertIn(name, chip)

    def test_icons_replace_names_and_keep_every_chip(self):
        tree = bar(statusbarProviders='icons')
        self.assertEqual(icons(tree), ['anthropic', 'openrouter', 'deepseek', 'copilot'])
        shown = ' '.join(text(c) for c in chips(tree))
        for name in NAMES:
            self.assertNotIn(name, shown)
        for value in ('10%', '100%', '7.17'):
            self.assertIn(value, shown)

    def test_full_name_stays_in_aria_label_and_tip(self):
        named, iconic = bar(), bar(statusbarProviders='icons')
        self.assertEqual(labels(iconic), labels(named))
        self.assertEqual(tooltip_text(iconic), tooltip_text(named))
        for name in NAMES:
            self.assertIn(name, tooltip_text(iconic))
        self.assertTrue(labels(iconic)[0].startswith('Anthropic 10%'))
        for n in nodes(iconic):
            if 'data-chip-icon' in n.get('props', {}):
                self.assertIs(n['props']['aria-hidden'], True)

    def test_only_a_low_value_is_coloured(self):
        low, full = chips(bar(statusbarProviders='icons'))[:2]
        self.assertEqual(low['props']['children'][1]['props']['style'], {'color': 'var(--ui-red)'})
        self.assertEqual(full['props']['children'][1]['props']['style'], {})

    def test_grouped_accounts_keep_lights_account_and_count(self):
        tree = bar(quota_payload(), statusbarProviders='icons')
        self.assertEqual(icons(tree), ['anthropic'])
        chip, = chips(tree)
        self.assertEqual(text(chip).split()[:1], ['work'])
        self.assertIn('+1', text(chip))
        self.assertEqual(sum('rounded-full' in n['props'].get('className', '') for n in nodes(chip)), 2)
        self.assertEqual(labels(tree), labels(bar(quota_payload())))
        value, = [n for n in nodes(chip) if text(n) == '4%' and n['type'] == 'span']
        self.assertEqual(value['props']['style'], {'color': 'var(--ui-red)'})

    def test_stale_codex_value_stays_struck_through(self):
        data = {'fetched_at': '2026-01-02T03:04:05Z', 'age_s': 99999, 'providers': {
            'openai-codex': {'windows': [{'label': 'Session', 'used_percent': 95}, {'label': 'Weekly', 'used_percent': 10}]}}}
        chip, = chips(bar(data, statusbarProviders='icons'))
        self.assertEqual(chip['props']['children'][1]['props']['style'], {'textDecoration': 'line-through'})

    def test_tips_that_list_only_windows_gain_the_provider_name(self):
        codex = {**DATA, 'providers': {'openai-codex': {'windows': [
            {'label': 'Session', 'used_percent': 95}, {'label': 'Weekly', 'used_percent': 10}]}}}
        for mode in ('all', 'worst'):
            tip = tooltip_text(bar(codex, statusbarMode=mode, statusbarProviders='icons'))
            self.assertEqual(tip.count('OpenAI Codex'), 1)
            self.assertNotIn('OpenAI Codex', tooltip_text(bar(codex, statusbarMode=mode)))
        self.assertTrue(tooltip_text(bar(statusbarMode='worst', statusbarProviders='icons')).startswith('Anthropic\n'))

    def test_provider_without_a_mark_uses_its_monogram(self):
        data = {**DATA, 'providers': {'acme': {'windows': [{'label': 'Day', 'used_percent': 50}]}}}
        tree = bar(data, statusbarProviders='icons')
        mark, = [n for n in nodes(tree) if 'data-chip-icon' in n.get('props', {})]
        self.assertEqual(mark['type'], 'span')
        self.assertTrue(text(mark))

    def test_worst_mode_follows_the_setting(self):
        named = bar(statusbarMode='worst')
        iconic = bar(statusbarMode='worst', statusbarProviders='icons')
        self.assertEqual(icons(named), [])
        self.assertIn('Anthropic', text(chips(named)[0]))
        self.assertEqual(icons(iconic), ['anthropic'])
        self.assertEqual(text(chips(iconic)[0]).strip(), '10%')
        self.assertEqual(labels(iconic), labels(named))

    def test_setting_offers_both_and_persists(self):
        tree = run(component='settings', data=DATA)['tree']
        self.assertIn('Show providers as', text(tree))
        control, = [n for n in nodes(tree)
                    if [o.get('id') for o in n.get('props', {}).get('options') or []] == ['names', 'icons']]
        self.assertEqual(control['props']['value'], 'names')
        self.assertEqual([o['label'] for o in control['props']['options']], ['Names', 'Icons'])
        out = run(expr='(setStatusbarProviders("icons"), statusbarProvidersAtom.get())')
        self.assertEqual(out['value'], 'icons')
        self.assertEqual(out['storage']['statusbarProviders'], 'icons')

    def test_strings_exist_in_all_ten_locales(self):
        src = (ROOT / 'desktop' / 'plugin.js').read_text(encoding='utf-8')
        for key in ('Label', 'Names', 'Icons'):
            self.assertEqual(len(re.findall(rf'\tstatusbarProviders{key}: ".+",', src)), 10)


if __name__ == '__main__':
    unittest.main()
