import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { test } from "node:test";
import { fileURLToPath } from "node:url";

const harness = fileURLToPath(new URL("./widget_monitor_renderer.cjs", import.meta.url));
function fetchViaWidget(output, code = 0) {
  const res = spawnSync(process.execPath, [harness], {
    encoding: "utf8",
    input: JSON.stringify({
      cliResult: { code, output },
      expr: `fetchMonitor(host.state.focusedSessionOwner.get(), ["quota", "monitor", "snapshot", "--json"])
        .catch((error) => ({ code: error.code, message: error.message }))`,
    }),
  });
  assert.equal(res.status, 0, res.stderr);
  return JSON.parse(res.stdout).value;
}

test("the monitor classifies the truncated gateway payload as a transport error", () => {
  const full = JSON.stringify({ monitor_version: 1, live: { title: "x".repeat(49_000) } });
  for (const [prefix, code] of [["", 0], ["diagnostic\n", 1]]) {
    const result = fetchViaWidget((prefix + full).slice(0, 48_000), code);
    assert.equal(result.code, "monitor-output-truncated");
    assert.match(result.message, /truncated/);
    assert.notEqual(result.unsupported, true);
  }
  assert.equal(fetchViaWidget("x".repeat(48_000)).code, "monitor-output-truncated");
});

test("short malformed JSON is distinct from an old gateway and valid noisy output", () => {
  const broken = fetchViaWidget('notice\n{"monitor_version":1,"live":');
  assert.equal(broken.code, "monitor-output-invalid");
  assert.notEqual(broken.unsupported, true);
  assert.equal(fetchViaWidget('notice\n{"live":', 1).code, "monitor-output-invalid");
  assert.notEqual(fetchViaWidget("hermes quota: error: unrecognized arguments: --bad-flag", 2).unsupported, true);
  assert.deepEqual(fetchViaWidget("hermes quota: error: invalid choice: 'monitor'", 2), { unsupported: true });
  assert.deepEqual(fetchViaWidget('{"monitor_version":1,"error_code":"monitor-enrollment-off","error":"off"}', 1),
    { monitor_version: 1, error_code: "monitor-enrollment-off", error: "off" });
  assert.deepEqual(fetchViaWidget('notice\n{"monitor_version":1,"live":{}}'), { monitor_version: 1, live: {} });
});
