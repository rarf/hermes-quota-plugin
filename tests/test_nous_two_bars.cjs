// No allowance means no bar. Zero, sub-cent, and negative USD are real amounts.
const assert = require('node:assert/strict');
const {test} = require('node:test');
const {renderWidget} = require('./widget_renderer.cjs');

function nodes(tree) {
  if (!tree || typeof tree !== 'object') return [];
  if (Array.isArray(tree)) return tree.flatMap(nodes);
  return [tree, ...nodes(tree.props?.children)];
}
function text(tree) {
  if (tree == null) return '';
  if (typeof tree !== 'object') return String(tree);
  if (Array.isArray(tree)) return tree.map(text).join(' ');
  return text(tree.props?.children);
}

const legacyWindows = [{label: 'Money', used_percent: 90}, {label: 'Free quota', used_percent: null}];
for (const [raw, shown] of [['0', '$0.00 USD'], ['0.000005', '$0.000005 USD'], ['-2.12', '-$2.12 USD']]) {
  test(`balance ${raw} is shown as ${shown} without an allowance`, () => {
    const provider = {account_balances: [{currency: 'USD', total_balance: raw}], windows: legacyWindows};
    for (const mode of ['clean', 'dense']) {
      const row = renderWidget({id: 'nous', component: 'row', mode, provider});
      assert.ok(text(row).includes(shown));
      assert.ok(!nodes(row).some((n) => 'data-window-bar' in n.props));
      assert.doesNotMatch(text(row), /Money|Free quota/);
    }
    const chip = renderWidget({component: 'worst', data: {age_s: 0, providers: {nous: provider}}});
    assert.ok(text(chip).includes(shown));
    assert.doesNotMatch(text(chip), /%/);
  });
}

test('missing or unavailable balances are not displayed as zero', () => {
  for (const provider of [
    {windows: legacyWindows},
    {unavailable_reason: 'fetch-error', account_balances: [{currency: 'USD', total_balance: '12.34'}]},
  ]) {
    const row = renderWidget({id: 'nous', component: 'row', provider});
    assert.ok(!nodes(row).some((n) => 'data-window-bar' in n.props));
    assert.doesNotMatch(text(row), /\$|Money|Free quota/);
  }
});
