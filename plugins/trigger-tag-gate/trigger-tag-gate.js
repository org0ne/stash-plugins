// trigger-tag-gate: one in-process Scene.Update.Post hook that starts the
// jasna-batch and whisperjavFleet tasks only when a scene carries one of
// their trigger tags.
//
// Why: Stash runs every plugin's Scene.Update.Post hook once per scene of
// every bulk edit, one after another. Those two plugins are Python, so each
// call costs a Python start-up (0.12-0.15 s) even when, as almost always,
// there is nothing to do. This hook runs inside Stash (goja): a no-op is a
// field check, or at most one in-process GraphQL query.
//
// Targets mirror the plugins' own trigger rules:
//   jasna-batch      "Jasna-Batch Queue: <preset>" (and the pre-0.5.0
//                    "Jasna: <preset>") for each preset in its settings
//                    -> task "Queue tagged scenes" (all tagged scenes)
//   whisperjavFleet  its "Trigger tag name" setting, default
//                    "WhisperJAV: Queue" -> task "Queue Scene" for this scene
//
// Over-matching is harmless: the task re-checks and does nothing.

var TARGETS = [
  {
    plugin: "jasna-batch",
    task: "Queue tagged scenes",
    triggers: function (s) {
      var out = [];
      var presets = String((s && s.presets) || "").split(";");
      for (var i = 0; i < presets.length; i++) {
        var entry = presets[i];
        var eq = entry.indexOf("=");
        if (eq < 0) continue;
        var name = entry.substring(0, eq).trim();
        if (!name) continue;
        out.push("Jasna-Batch Queue: " + name, "Jasna: " + name);
      }
      return out;
    },
    // one sweep covers every tagged scene, so one waiting job is enough
    description: function () { return "Jasna-Batch: queue tagged scenes (trigger tag)"; },
    args: function () { return {}; }
  },
  {
    plugin: "whisperjavFleet",
    task: "Queue Scene",
    triggers: function (s) {
      var t = String((s && s.trigger_tag) || "").trim();
      return [t || "WhisperJAV: Queue"];
    },
    description: function (sceneId) { return "WhisperJAV Fleet: queue scene " + sceneId; },
    args: function (sceneId) { return { scene_id: String(sceneId) }; }
  }
];

function lower(list) {
  var m = {};
  for (var i = 0; i < list.length; i++) m[String(list[i]).trim().toLowerCase()] = true;
  return m;
}

function main() {
  var ctx = input.Args.hookContext;
  if (!ctx || !ctx.id || String(ctx.type || "").indexOf("Scene.Update") !== 0) return;

  // An edit that did not touch tags cannot have added a trigger. A missing
  // field list (older callers) falls through to the full check.
  var fields = ctx.inputFields;
  if (fields && fields.length && fields.indexOf("tag_ids") < 0) return;

  var data = gql.Do(
    "query($id: ID!) { findScene(id: $id) { tags { name } } configuration { plugins } }",
    { id: String(ctx.id) });
  var scene = data.findScene;
  if (!scene || !scene.tags || !scene.tags.length) return;
  var plugins = data.configuration.plugins || {};

  var have = lower(scene.tags.map(function (t) { return t.name; }));
  var hits = [];
  for (var i = 0; i < TARGETS.length; i++) {
    var trig = TARGETS[i].triggers(plugins[TARGETS[i].plugin] || {});
    for (var j = 0; j < trig.length; j++) {
      if (have[trig[j].toLowerCase()]) { hits.push(TARGETS[i]); break; }
    }
  }
  if (!hits.length) return;

  // Only now pay for the job queue and plugin list.
  var state = gql.Do("{ jobQueue { description status } plugins { id enabled } }", {});
  var enabled = {};
  (state.plugins || []).forEach(function (p) { enabled[p.id] = p.enabled; });
  var waiting = {};
  (state.jobQueue || []).forEach(function (j) {
    if (j.status === "READY") waiting[j.description] = true;
  });

  hits.forEach(function (t) {
    if (!enabled[t.plugin]) {
      log.Warn("scene " + ctx.id + " has a " + t.plugin + " trigger tag, but that plugin is not enabled");
      return;
    }
    var desc = t.description(ctx.id);
    if (waiting[desc]) {
      log.Debug("scene " + ctx.id + ": '" + desc + "' already waiting");
      return;
    }
    gql.Do(
      "mutation($p: ID!, $t: String, $d: String, $a: Map) { runPluginTask(plugin_id: $p, task_name: $t, description: $d, args_map: $a) }",
      { p: t.plugin, t: t.task, d: desc, a: t.args(ctx.id) });
    log.Info("scene " + ctx.id + ": trigger tag found, queued " + t.plugin + " '" + t.task + "'");
  });
}

main();
({ Output: "ok" });
