// Run the real Desktop bundle through the offline SDK renderer.
const assert = require('node:assert/strict');
const {test} = require('node:test');
const {renderWidget} = require('./widget_renderer.cjs');

function nodes(tree, predicate) {
  if (!tree || typeof tree !== 'object') return [];
  if (Array.isArray(tree)) return tree.flatMap((x) => nodes(x, predicate));
  return [...(predicate(tree) ? [tree] : []), ...nodes(tree.props?.children, predicate)];
}
function text(tree) {
  if (tree == null) return '';
  if (typeof tree !== 'object') return String(tree);
  if (Array.isArray(tree)) return tree.map(text).join(' ');
  return text(tree.props?.children);
}

const future = (hours) => new Date(Date.now() + hours * 3_600_000).toISOString();
const provider = {
  account_balances: [{currency: 'USD', total_balance: '12.34'}],
  windows: [
    {label: 'Money', used_percent: 99},
    {label: 'Free quota', used_percent: null},
    {label: 'Today', used_percent: 25.9, reset_at: future(6)},
    {label: 'This week', used_percent: 22.2, reset_at: future(7 * 24)},
    {label: 'This month', used_percent: 8.75, reset_at: future(28 * 24)},
  ],
};
const labels = ['Today', 'This week', 'This month'];
const data = {age_s: 0, providers: {nous: provider}};

for (const mode of ['clean', 'dense']) {
  test(`${mode} shows three labeled allowance bars and the separate USD balance`, () => {
    const tree = renderWidget({id: 'nous', component: 'row', mode, provider});
    assert.match(text(tree.props.children[0]), /\$12\.34 USD/);
    const bars = nodes(tree, (n) => n.props?.role === 'progressbar');
    assert.deepEqual(bars.map((n) => n.props['aria-label']), labels);
    assert.deepEqual(bars.map((n) => n.props['aria-valuenow']), [74, 78, 91]);
    assert.deepEqual(bars.map((n) => n.props.children.props.style.width), ['74%', '78%', '91%']);
    assert.equal(nodes(tree, (n) => 'data-window-reset' in n.props).length, 3);
    assert.doesNotMatch(text(tree), /Money|Free quota/);
  });
}

test('popover and tooltip list the allowances, not wallet/free percentages', () => {
  const card = renderWidget({component: 'card', data});
  const windows = nodes(card, (n) => 'data-card-window' in n.props);
  assert.deepEqual(windows.map((n) => n.props['data-card-window']), labels);
  assert.match(text(card), /\$12\.34 USD/);
  const chip = renderWidget({id: 'nous', component: 'chip', provider});
  assert.match(text(chip), /\$12\.34 USD/);
  const tip = text(nodes(chip, (n) => n.type === 'Tip')[0].props.label);
  for (const label of labels) assert.ok(tip.includes(label));
  assert.doesNotMatch(tip, /Money|Free quota/);
});

test('worst chip ranks by allowance, never by wallet percent', () => {
  const tree = renderWidget({component: 'worst', data});
  assert.match(text(tree), /\$12\.34 USD · 74%/);
});
