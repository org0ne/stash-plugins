// Logic tests for trigger-tag-gate.js with Stash globals mocked: node tests/gate.test.js
const fs = require("fs"), vm = require("vm"), assert = require("assert");
const src = fs.readFileSync(require("path").join(__dirname, "..", "trigger-tag-gate.js"), "utf8");
function run({ fields, tags, plugins, jobs = [], enabled = { "jasna-batch": true, whisperjavFleet: true }, type = "Scene.Update.Post" }) {
  const calls = [], logs = [];
  const ctx = {
    input: { Args: { hookContext: { id: 42, type, inputFields: fields } } },
    log: { Info: m => logs.push(m), Warn: m => logs.push("W " + m), Debug: m => logs.push("D " + m) },
    gql: { Do: (q, v) => {
      calls.push(q.trim().split(/[\s({]/)[0] || q.slice(0, 20));
      if (q.includes("findScene")) return { findScene: { tags: tags.map(n => ({ name: n })) }, configuration: { plugins } };
      if (q.includes("jobQueue")) return { jobQueue: jobs, plugins: Object.entries(enabled).map(([id, e]) => ({ id, enabled: e })) };
      if (q.includes("runPluginTask")) { calls.push(["RUN", v.p, v.t, v.d, JSON.stringify(v.a)]); return {}; }
    } },
  };
  const out = vm.runInNewContext(src, ctx);
  return { calls, logs, out, runs: calls.filter(c => Array.isArray(c)) };
}
const plugins = { "jasna-batch": { presets: "LTX = --a b # c; LTX hq = --x" }, whisperjavFleet: { trigger_tag: "" } };
// 1 edit without tags: no queries at all
let r = run({ fields: ["ids", "rating100"], tags: [], plugins });
assert.equal(r.calls.length, 0); assert.equal(r.out.Output, "ok");
// 2 tag edit, no trigger: exactly one query, no runs
r = run({ fields: ["ids", "tag_ids"], tags: ["Watermark: pirate"], plugins });
assert.equal(r.calls.length, 1); assert.equal(r.runs.length, 0);
// 3 jasna trigger (case-insensitive, preset with space)
r = run({ fields: ["ids", "tag_ids"], tags: ["jasna-batch queue: ltx hq"], plugins });
assert.deepEqual(r.runs, [["RUN", "jasna-batch", "Queue tagged scenes", "Jasna-Batch: queue tagged scenes (trigger tag)", "{}"]]);
// 4 legacy jasna name
r = run({ fields: null, tags: ["Jasna: LTX"], plugins });
assert.equal(r.runs.length, 1);
// 5 fleet default trigger -> per-scene task with scene_id
r = run({ fields: ["tag_ids"], tags: ["WhisperJAV: Queue"], plugins });
assert.deepEqual(r.runs, [["RUN", "whisperjavFleet", "Queue Scene", "WhisperJAV Fleet: queue scene 42", '{"scene_id":"42"}']]);
// 6 fleet custom trigger
r = run({ fields: ["tag_ids"], tags: ["Subs please"], plugins: { ...plugins, whisperjavFleet: { trigger_tag: "Subs please" } } });
assert.equal(r.runs.length, 1);
// 7 dedupe: a READY job with the same description already waits
r = run({ fields: ["tag_ids"], tags: ["Jasna-Batch Queue: LTX"], plugins, jobs: [{ description: "Jasna-Batch: queue tagged scenes (trigger tag)", status: "READY" }] });
assert.equal(r.runs.length, 0);
// 8 RUNNING job does not block a new one (it may have read the list already)
r = run({ fields: ["tag_ids"], tags: ["Jasna-Batch Queue: LTX"], plugins, jobs: [{ description: "Jasna-Batch: queue tagged scenes (trigger tag)", status: "RUNNING" }] });
assert.equal(r.runs.length, 1);
// 9 disabled plugin: warn, no run
r = run({ fields: ["tag_ids"], tags: ["Jasna-Batch Queue: LTX"], plugins, enabled: { "jasna-batch": false, whisperjavFleet: true } });
assert.equal(r.runs.length, 0); assert.ok(r.logs.some(l => l.startsWith("W ")));
// 10 both triggers at once
r = run({ fields: ["tag_ids"], tags: ["Jasna-Batch Queue: LTX", "WhisperJAV: Queue"], plugins });
assert.equal(r.runs.length, 2);
// 11 non-update hook types ignored
r = run({ fields: ["tag_ids"], tags: ["Jasna-Batch Queue: LTX"], plugins, type: "Scene.Create.Post" });
assert.equal(r.calls.length, 0);
// 12 jasna-batch with no presets configured: no jasna trigger
r = run({ fields: ["tag_ids"], tags: ["Jasna-Batch Queue: LTX"], plugins: { whisperjavFleet: {} } });
assert.equal(r.runs.length, 0);
console.log("all 12 gate cases pass");
