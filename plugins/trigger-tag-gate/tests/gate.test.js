// Logic tests for trigger-tag-gate.js with Stash globals mocked: node tests/gate.test.js
const fs = require("fs"), vm = require("vm"), assert = require("assert");
const src = fs.readFileSync(require("path").join(__dirname, "..", "trigger-tag-gate.js"), "utf8");
function run({ fields, tags = [], files = [], plugins, jobs = [], enabled = { "jasna-batch": true, whisperjavFleet: true, "av1-compress": true }, type = "Scene.Update.Post" }) {
  const calls = [], logs = [];
  const ctx = {
    input: { Args: { hookContext: { id: 42, type, inputFields: fields } } },
    log: { Info: m => logs.push(m), Warn: m => logs.push("W " + m), Debug: m => logs.push("D " + m) },
    gql: { Do: (q, v) => {
      calls.push(q.trim().split(/[\s({]/)[0] || q.slice(0, 20));
      if (q.includes("findScene")) return { findScene: { tags: tags.map(n => ({ name: n })), files: files.map(p => ({ path: p })) }, configuration: { plugins } };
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
// 11 scene create with av1-compress auto-queue off: one query, no run
r = run({ fields: ["tag_ids"], tags: ["Jasna-Batch Queue: LTX"], plugins, type: "Scene.Create.Post" });
assert.equal(r.calls.length, 1); assert.equal(r.runs.length, 0);
// 12 jasna-batch with no presets configured: no jasna trigger
r = run({ fields: ["tag_ids"], tags: ["Jasna-Batch Queue: LTX"], plugins: { whisperjavFleet: {} } });
assert.equal(r.runs.length, 0);
// 13 AV1 tags
r = run({ fields: ["tag_ids"], tags: ["AV1: queue"], plugins });
assert.deepEqual(r.runs, [["RUN", "av1-compress", "Queue tagged scenes", "AV1 Compress: queue tagged scenes (trigger tag)", "{}"]]);
r = run({ fields: ["tag_ids"], tags: ["av1: restore"], plugins });
assert.deepEqual(r.runs.map(x => x[2]), ["Restore tagged scenes"]);
r = run({ fields: ["tag_ids"], tags: ["AV1: compressed"], plugins });
assert.equal(r.runs.length, 0);
// 14 create, auto-queue on, roots set: only files under a root
const DL = "/storage/pool/.pr0n/Sorted/Jasna DL";
const av1 = Object.assign({}, plugins, { "av1-compress": { autoQueue: true, roots: DL + "/ , /x/y" } });
r = run({ files: [DL + "/ABC-123 x/ABC-123.mp4"], plugins: av1, type: "Scene.Create.Post" });
assert.deepEqual(r.runs, [["RUN", "av1-compress", "Queue new scene", "AV1 Compress: queue new scene 42", '{"scene_id":"42"}']]);
r = run({ files: ["/storage/pool/.pr0n/Sorted/Jasna DLX/a.mp4"], plugins: av1, type: "Scene.Create.Post" });
assert.equal(r.runs.length, 0);
// 15 create, auto-queue on, roots blank: the task decides
r = run({ files: ["/anywhere/a.mp4"], plugins: Object.assign({}, plugins, { "av1-compress": { autoQueue: true } }), type: "Scene.Create.Post" });
assert.equal(r.runs.length, 1);
// 16 create, plugin disabled: warn
r = run({ files: [DL + "/a.mp4"], plugins: av1, type: "Scene.Create.Post", enabled: { "av1-compress": false } });
assert.equal(r.runs.length, 0); assert.ok(r.logs.some(l => l.startsWith("W ")));
// 17 other hook types ignored
r = run({ tags: ["AV1: queue"], plugins, type: "Scene.Destroy.Post" });
assert.equal(r.calls.length, 0);
console.log("all 17 gate cases pass");
