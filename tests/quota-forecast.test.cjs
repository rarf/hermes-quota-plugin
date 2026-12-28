"use strict";

const assert = require("node:assert/strict");
const { test } = require("node:test");
const { renderWidget } = require("./widget_renderer.cjs");

const HOUR = 3600_000;
const now = Date.now();
const at = (hours) => new Date(now + hours * HOUR).toISOString();

function windowWith(forecast, reset = at(4), label = "Today") {
  return { label, reset_at: reset, used_percent: 66, forecast };
}
function render(windows, mode = "dense") {
  return renderWidget({ id: "copilot", component: "row", provider: { windows }, mode });
}
function markers(node) {
  if (!node || typeof node !== "object") return [];
  if (Array.isArray(node)) return node.flatMap(markers);
  return [...(node.props?.["data-forecast"] ? [node.props] : []), ...markers(node.props?.children)];
}

const observation = {
  observed_at: at(-1 / 12), rate_percent_per_hour: 2, span_hours: 2.5,
  pace_unit: "hour", safe_rate_per_hour: 8.33,
};

for (const [left, verdict, color, shown] of [
  [11, "fits", "green", 11], [10.01, "fits", "green", ">10"],
  [10, "tight", "yellow", 10], [1, "tight", "yellow", 1], [0.25, "tight", "yellow", "<1"],
  [0, "exceeds", "red", 0],
]) {
  test(`inline marker: ${left}% at reset is ${verdict}`, () => {
    const w = windowWith({
      ...observation, projected_remaining: left, verdict,
      rate_percent_per_hour: 8, local_rate_percent_per_hour: 999, confidence: "high",
      hours_to_zero: verdict === "exceeds" ? 0.75 : null,
    });
    for (const mode of ["dense", "clean"]) {
      const [m] = markers(render([w], mode));
      assert.equal(m.children, `→ ${shown}% (8.0%/h)`);
      assert.equal(m.style.color, `var(--ui-${color})`);
      assert.match(m.title, /Pace measured over: 2h 30m/);
      assert.match(m.title, /Safe pace to reset: 8\.33%\/h/);
      assert.match(m.title, /Last reading: .*\d{2}:\d{2}/);
      assert.equal(/full in ~(39|40)m/.test(m.title), verdict === "exceeds");
      assert.doesNotMatch(m.title, /confidence|high|999/);
    }
  });
}

test("weekly marker uses the same secant in per-day units, even near reset", () => {
  const [m] = markers(render([windowWith({
    ...observation, projected_remaining: 20, rate_percent_per_hour: 0.125,
    pace_unit: "day", verdict: "fits",
  }, at(1), "This week")]));
  assert.equal(m.children, "→ 20% (3.0%/d)");
});

test("a stale, far-future, resetless, expired or legacy forecast cannot render", () => {
  const f = { ...observation, projected_remaining: 20, verdict: "fits" };
  const tree = render([
    windowWith({ ...f, observed_at: at(-0.51) }), windowWith({ ...f, observed_at: at(1) }),
    windowWith(f, null), windowWith(f, at(-0.01)), windowWith(null),
    windowWith({ projected_percent: 80, local_rate_percent_per_hour: 1, verdict: "fits" }),
  ]);
  assert.deepEqual(markers(tree), []);
});

test("small future skew within tolerance still renders", () => {
  const f = { ...observation, observed_at: new Date(now + 30_000).toISOString(), projected_remaining: 20, verdict: "fits" };
  const [m] = markers(render([windowWith(f)]));
  assert.equal(m.children, "→ 20% (2.0%/h)");
});

test("gateway clock calibration keeps remote forecasts visible when desktop clock lags", () => {
  const fs = require("node:fs");
  const vm = require("node:vm");
  const path = require("node:path");
  const source = fs.readFileSync(path.join(__dirname, "../desktop/plugin.js"), "utf8")
    .replace(/^import[\s\S]*?from ["'][^"']+["'];/gm, "")
    .replace("export default {", "const plugin = {");
  const atom = (v) => ({ get: () => v, set: (x) => { v = x; } });
  const ctx = { atom, Date, Intl, Map, Number, Math, JSON, console, setTimeout, clearTimeout };
  vm.createContext(ctx);
  vm.runInContext(source, ctx);

  const clientNow = Date.parse("2026-12-28T23:40:00.000Z");
  const gatewayNow = clientNow + 5 * 60_000; // desktop lags gateway by 5 minutes
  const remote = { connectionId: "vps-1", profile: "default" };
  const local = { connectionId: "local", profile: "default" };

  ctx.noteActiveGateway(remote);
  ctx.noteGatewayClock(remote, {
    fetched_at: new Date(gatewayNow - 10_000).toISOString(),
    age_s: 10,
  }, clientNow);

  const w = {
    label: "Session",
    used_percent: 66,
    reset_at: new Date(gatewayNow + 4 * HOUR).toISOString(),
    forecast: {
      ...observation,
      observed_at: new Date(gatewayNow - 5_000).toISOString(),
      projected_remaining: 0,
      verdict: "exceeds",
      hours_to_zero: 0.5,
    },
  };
  // Raw client clock would reject a 5-minute-ahead observed_at, but gateway clock accepts it.
  assert.equal(ctx.windowForecast(w, clientNow), null);
  const gwNow = ctx.gatewayNowMs(clientNow);
  assert.equal(gwNow, gatewayNow);
  const f = ctx.windowForecast(w, gwNow);
  assert.ok(f);
  assert.equal(Math.round(ctx.forecastFill(f, gwNow)), 1795);

  // Switching to another gateway does not inherit the remote offset.
  ctx.noteActiveGateway(local);
  assert.equal(ctx.gatewayNowMs(clientNow), clientNow);
});

function sparkline(node) {
  if (!node || typeof node !== "object") return undefined;
  if (Array.isArray(node)) return node.map(sparkline).find(Boolean);
  return node.props?.["data-sparkline"] ? node : sparkline(node.props?.children);
}

function historyCard(id, window, history, account_id) {
  return renderWidget({ id, component: "row", provider: { account_id, windows: [window] },
    monitor: { history: { history } } });
}

test("The sparkline joins canonical and older counter labels in timestamp order", () => {
  const label = "Daily · 47 / 50 left";
  const tree = historyCard("copilot", windowWith(null, at(4), label), [
    { provider: "copilot", window: "Daily", points: [[300, 6]] },
    { provider: "copilot", window: "Daily · 49.0/50 LEFT", points: [[200, 2]] },
    { provider: "copilot", window: "Daily · 50 / 50 left", points: [[100, 0]] },
    { provider: "copilot", window: "Daily 1 · 35 / 50 left", points: [[150, 30]] },
    { provider: "copilot:second", window: "Daily", points: [[250, 10]] },
  ]);
  const chart = sparkline(tree);
  assert.ok(chart);
  const paths = chart.props.children.flat().filter((node) => node.type === "path");
  assert.equal(paths.length, 1);
  assert.equal(paths[0].props.d, "M0.00 53.00 L50.00 51.96 L100.00 49.88");
  assert.match(JSON.stringify(tree), /Daily · 47 \/ 50 left/);
});

test("Desktop history respects explicit window keys and ignores ambiguous accounts", () => {
  const w = { ...windowWith(null), key: "stable-window" };
  for (const [id, account, visible] of [
    ["copilot", undefined, true], ["copilot", "team", true], ["copilot:team#2", "team", false],
    ["copilot:__invalid-1", undefined, false], ["copilot", "team#2", false],
  ]) {
    const provider = id === "copilot" && account ? `${id}:${account}` : id;
    const tree = historyCard(id, w, [{ provider, window: "stable-window", points: [[100, 0], [200, 2]] }], account);
    assert.equal(Boolean(sparkline(tree)), visible, id);
  }
});
