// jasna-batch-presets.js -- the preset builder: a dialog on Settings > Plugins
// that edits the "Presets" setting with a form instead of a command line.
//
// The form is drawn from Jasna's own options: the plugin's "options" mode
// (runPluginOperation) asks the first bridge that answers for GET /options,
// which parses `jasna --help`, so a new Jasna's options appear without a
// plugin release. The plugin's own wrapper flags (--pre-upscale,
// --auto-lut; a bare --upscale is the old spelling of --pre-upscale) get switches of their own; anything the form does not show is
// kept as typed in "Other flags". Saving writes the same
// "name = flags # comment; ..." text the setting always held, after the
// plugin's "check_presets" mode has read it the way every task does.
(function () {
  "use strict";
  const PLUGIN_ID = "jasna-batch";
  const SETTING_HEADING = "Presets";
  const BUTTON_CLASS = "jbp-open";
  const NAME_RE = /^[A-Za-z0-9][A-Za-z0-9 ._+-]{0,39}$/;
  const OPEN_GROUPS = ["Restoration", "Encoding"];
  // "Skin-tuned AV1": the NVENC settings picked in the 2026-11-29 test
  // (stash-jasna-notes/"av1-nvenc-encoding for skin texture.md"). Jasna's own NVENC defaults
  // already carry temporal AQ, lookahead and B-frame references, and AV1 comes
  // out 10-bit; the switch adds the slowest preset and a full-resolution second
  // pass. Jasna takes no bitrate target, so CQ 38 stands in for the 2.5 Mbps
  // pick (2.6 Mbps on the 1080p test file). No AQ setting: Jasna passes
  // lookahead_level 1, and with it NVENC ignores spatial AQ entirely (2026-12-19),
  // so aq-strength did nothing; a blind A/B against real AQ (lookahead_level=0)
  // showed no visible preference. tune=uhq (0.31.0): NVENC's ultra-high-quality
  // tuning, 4-10% fewer bits at CQ 38 and 6/6 "can't tell" in a blind A/B on
  // Jasna output (2026-12-20); about 10% slower to encode, which restoration hides.
  const SKIN_AV1 = { codec: "av1", cq: "38", settings: [["preset", "p7"], ["multipass", "fullres"], ["tune", "uhq"]] };
  // The switch reads as on when these match, so a preset written before
  // tune=uhq still shows it on (and is flagged to be refreshed).
  const SKIN_AV1_CORE = ["preset", "multipass"];
  // What the switch wrote before 0.30.0; toggling it clears these leftovers.
  const SKIN_AV1_LEGACY = [["aq-strength", "5"]];

  // ----- GraphQL -----
  async function gql(query, variables) {
    const resp = await fetch("/graphql", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      credentials: "include",
      body: JSON.stringify({ query, variables: variables || {} }),
    });
    const json = await resp.json();
    if (json.errors && json.errors.length) throw new Error(json.errors.map((e) => e.message).join("; "));
    return json.data;
  }

  async function pluginSettings() {
    const data = await gql("{ configuration { plugins } }");
    const all = (data.configuration && data.configuration.plugins) || {};
    return Object.assign({}, all[PLUGIN_ID] || {});
  }

  async function operation(args) {
    const data = await gql("mutation($args: Map) { runPluginOperation(plugin_id: \"" + PLUGIN_ID + "\", args: $args) }", { args });
    return data.runPluginOperation;
  }

  // ----- the Presets text <-> presets -----
  // Same reading as jasna_batch_core.parse_presets: entries split on ";",
  // "name = flags", an unquoted "#" starts the comment.
  function shellSplit(text) {
    const out = [];
    let cur = null, i = 0, quote = "";
    for (; i < text.length; i++) {
      const c = text[i];
      if (quote) {
        if (c === quote) quote = "";
        else if (c === "\\" && quote === "\"" && i + 1 < text.length) cur += text[++i];
        else cur += c;
        continue;
      }
      if (/\s/.test(c)) { if (cur !== null) { out.push(cur); cur = null; } continue; }
      if (c === "#" && cur === null) break;
      if (cur === null) cur = "";
      if (c === "'" || c === "\"") quote = c;
      else if (c === "\\" && i + 1 < text.length) cur += text[++i];
      else cur += c;
    }
    if (cur !== null) out.push(cur);
    return out;
  }

  function shellQuote(s) {
    s = String(s);
    if (s !== "" && /^[\w@%+=:,./-]+$/.test(s)) return s;
    return "'" + s.replace(/'/g, "'\"'\"'") + "'";
  }

  function slug(name) {
    return name.trim().replace(/[^A-Za-z0-9._+-]+/g, "-").replace(/^-+|-+$/g, "") || "jasna";
  }

  function looksLikeValue(tok) {
    return tok !== undefined && (!tok.startsWith("-") || /^-\d/.test(tok));
  }

  // Index of the form's options by every spelling a preset may use.
  function optionIndex(groups) {
    const byFlag = {};
    for (const g of groups) for (const o of g.options) {
      byFlag[o.flag] = { opt: o };
      for (const a of o.aliases || []) byFlag[a] = { opt: o };
      if (o.kind === "bool") byFlag["--no-" + o.flag.slice(2)] = { opt: o, negated: true };
    }
    return byFlag;
  }

  function parseEntry(raw, index) {
    const eq = raw.indexOf("=");
    const name = raw.slice(0, eq).trim();
    const rest = raw.slice(eq + 1);
    const hash = rest.indexOf("#");
    const comment = hash >= 0 ? rest.slice(hash + 1).trim() : "";
    const tokens = shellSplit(rest);
    const p = { name, comment, values: {}, upscale: false, autoLut: false, extra: "" };
    const extra = [];
    for (let i = 0; i < tokens.length; i++) {
      let tok = tokens[i], inline;
      if (tok.startsWith("-") && tok.includes("=")) { inline = tok.slice(tok.indexOf("=") + 1); tok = tok.slice(0, tok.indexOf("=")); }
      if (tok === "--auto-lut" || tok === "-auto-lut") { p.autoLut = true; continue; }
      if ((tok === "--pre-upscale" || tok === "-pre-upscale") && inline === undefined) { p.upscale = true; continue; }
      // Before 0.18.0 the wrapper's switch was a bare --upscale; with a value it is Jasna's own.
      if ((tok === "--upscale" || tok === "-upscale") && inline === undefined && !looksLikeValue(tokens[i + 1])) { p.upscale = true; continue; }
      const hit = index[tok];
      if (hit && hit.opt.kind === "bool" && inline === undefined) { p.values[hit.opt.flag] = !hit.negated; continue; }
      if (hit && hit.opt.kind === "flag" && inline === undefined) { p.values[hit.opt.flag] = true; continue; }
      if (hit && (hit.opt.kind === "choice" || hit.opt.kind === "value")) {
        if (inline !== undefined) { p.values[hit.opt.flag] = inline; continue; }
        if (looksLikeValue(tokens[i + 1])) { p.values[hit.opt.flag] = tokens[++i]; continue; }
      }
      // Not a form field: keep it, and the values after it, as typed.
      extra.push(shellQuote(tokens[i]));
      while (looksLikeValue(tokens[i + 1])) extra.push(shellQuote(tokens[++i]));
    }
    p.extra = extra.join(" ");
    return p;
  }

  function parsePresets(text, index, groups) {
    const out = [];
    for (const raw of String(text || "").split(";")) {
      if (!raw.trim()) continue;
      const p = raw.includes("=") ? parseEntry(raw, index)
        : { name: raw.trim(), comment: "", values: {}, upscale: false, autoLut: false, extra: "" };
      p.loaded = presetEntry(p, groups || []);
      p.raw = raw.trim();
      out.push(p);
    }
    return out;
  }

  function presetFlags(p, groups) {
    const parts = [];
    for (const g of groups) for (const o of g.options) {
      const v = p.values[o.flag];
      if (v === undefined || v === "") continue;
      if (o.kind === "bool") parts.push(v ? o.flag : "--no-" + o.flag.slice(2));
      else if (o.kind === "flag") { if (v) parts.push(o.flag); }
      else parts.push(o.flag, shellQuote(v));
    }
    if (p.extra.trim()) parts.push(p.extra.trim());
    if (p.upscale) parts.push("--pre-upscale");
    if (p.autoLut) parts.push("--auto-lut");
    return parts.join(" ");
  }

  // --encoder-settings as Jasna reads it: a JSON object, or key=value pairs
  // split on ",". Returns [[key, value], ...], or null for JSON it cannot read.
  function parseEncoderSettings(text) {
    const s = String(text || "").trim();
    if (!s) return [];
    if (s.startsWith("{")) {
      try {
        const o = JSON.parse(s);
        if (o && typeof o === "object" && !Array.isArray(o)) return Object.entries(o).map(([k, v]) => [k, String(v)]);
      } catch (e) { /* not JSON after all */ }
      return null;
    }
    return s.split(",").map((x) => x.trim()).filter(Boolean)
      .map((x) => { const i = x.indexOf("="); return i < 0 ? [x, ""] : [x.slice(0, i).trim(), x.slice(i + 1).trim()]; });
  }

  function formatEncoderSettings(pairs) {
    return pairs.map(([k, v]) => k + "=" + v).join(",");
  }

  // NVENC-only keys in --encoder-settings (skin-tuned AV1 writes them); the
  // CPU encoders (SVT-AV1, x264, x265) refuse them. As "key=value" strings.
  function nvencOnlySettings(p) {
    const pairs = parseEncoderSettings(p.values["--encoder-settings"]) || [];
    return pairs.filter(([k, v]) => k === "multipass" || (k === "preset" && /^p[1-7]$/i.test(v))
      || (k === "tune" && /^(hq|uhq|ll|ull|lossless)$/i.test(v))).map(([k, v]) => k + "=" + v);
  }

  // The form never offers a combination Jasna would refuse: while skin-tuned
  // AV1 is on the codec stays av1 (switch it off to change it), and the CPU
  // encoder cannot be picked next to NVENC-only settings. Runs on every
  // change, so typing into --encoder-settings updates both at once.
  function applyLocks(p) {
    const box = ui && ui.formBox;
    if (!box || !p) return;
    const codec = box.querySelector("#jbp-codec");
    if (codec) {
      const locked = skinAv1On(p);
      codec.disabled = locked;
      codec.title = locked ? "Set by skin-tuned AV1: switch it off to pick another codec" : "";
    }
    const skin = box.querySelector("#jbp-skin-av1");
    if (skin) skin.checked = skinAv1On(p);
    const cpu = box.querySelector("#jbp-video-encoder option[value=cpu]");
    if (cpu) {
      const nv = nvencOnlySettings(p);
      cpu.disabled = nv.length > 0 && p.values["--video-encoder"] !== "cpu";
      cpu.textContent = cpu.disabled ? "cpu (not with " + nv.join(", ") + ")" : "cpu";
    }
  }

  function skinAv1Available(index) {
    return ["--codec", "--cq", "--encoder-settings"].every((f) => index[f]);
  }

  function skinAv1On(p) {
    if (p.values["--codec"] !== SKIN_AV1.codec) return false;
    const pairs = parseEncoderSettings(p.values["--encoder-settings"]);
    if (!pairs) return false;
    const m = new Map(pairs);
    return SKIN_AV1.settings.filter(([k]) => SKIN_AV1_CORE.includes(k)).every(([k, v]) => m.get(k) === v);
  }

  // On, but without settings the switch added later (tune=uhq since 0.31.0).
  function skinAv1Stale(p) {
    if (!skinAv1On(p)) return [];
    const m = new Map(parseEncoderSettings(p.values["--encoder-settings"]) || []);
    return SKIN_AV1.settings.filter(([k]) => !SKIN_AV1_CORE.includes(k) && !m.has(k)).map(([k, v]) => k + "=" + v);
  }

  // Turns the switch's flags on or off; the preset's other encoder settings stay.
  // False when the encoder settings are JSON it cannot read (nothing changed).
  function setSkinAv1(p, on) {
    const pairs = parseEncoderSettings(p.values["--encoder-settings"]);
    if (pairs === null) return false;
    const ours = new Set(SKIN_AV1.settings.map(([k]) => k));
    const legacy = new Map(SKIN_AV1_LEGACY);
    const kept = pairs.filter(([k, v]) => !ours.has(k) && legacy.get(k) !== v);
    if (on) {
      p.values["--codec"] = SKIN_AV1.codec;
      p.values["--cq"] = SKIN_AV1.cq;
      // The CPU encoder (SVT-AV1) refuses preset=p7 and multipass.
      if (p.values["--video-encoder"] === "cpu") delete p.values["--video-encoder"];
      p.values["--encoder-settings"] = formatEncoderSettings(kept.concat(SKIN_AV1.settings));
    } else {
      if (p.values["--codec"] === SKIN_AV1.codec) delete p.values["--codec"];
      // A CQ for AV1 means something else for the codec that follows.
      delete p.values["--cq"];
      if (kept.length) p.values["--encoder-settings"] = formatEncoderSettings(kept);
      else delete p.values["--encoder-settings"];
    }
    return true;
  }

  function presetEntry(p, groups) {
    const made = p.name.trim() + " = " + presetFlags(p, groups) + (p.comment.trim() ? " # " + p.comment.trim() : "");
    // A preset left as it was goes back exactly as typed: a queued job is
    // stale for "Refresh queued jobs" when its flags differ even in order.
    return p.raw !== undefined && made === p.loaded ? p.raw : made;
  }

  // Problems the form can see at once; the plugin's check_presets has the
  // last word on Save.
  function problemsOf(presets, groups, known, denied) {
    const out = [];
    const names = {}, slugs = {};
    presets.forEach((p) => {
      const label = p.name.trim() || "(unnamed)";
      const where = (msg) => out.push({ preset: p, text: label + ": " + msg });
      const name = p.name.trim();
      if (!NAME_RE.test(name)) where("a name is 1-40 characters of letters, digits, space, . _ + -, starting with a letter or digit");
      if (names[name.toLowerCase()]) where("two presets have this name");
      names[name.toLowerCase()] = true;
      const s = slug(name).toLowerCase();
      if (slugs[s] && slugs[s] !== name) where("names its output files like \"" + slugs[s] + "\" (both _" + slug(name) + "_jasna.mp4)");
      slugs[s] = slugs[s] || name;
      const flags = presetFlags(p, groups);
      if (!flags) where("no flags: set at least one option (the bridge needs one; e.g. Codec)");
      if (/[;#]/.test(flags)) where("a value holds ; or #, which the Presets setting cannot keep");
      if (/;/.test(p.comment)) where("the comment holds ;, which would end the preset there");
      const extraFlags = shellSplit(p.extra).filter((t) => /^--?[A-Za-z]/.test(t)).map((t) => t.split("=")[0]);
      for (const f of extraFlags) {
        if (denied.has(f)) where(f + " is not allowed in a preset (the bridge sets it)");
        else if (known.size && !known.has(f) && ![...known].some((k) => k.startsWith(f))) where(f + " is not an option of this Jasna");
      }
      if (p.autoLut && (extraFlags.includes("--lut") || p.values["--lut"])) where("has both --auto-lut and --lut; use one");
      // The form prevents both cases below; they catch preset text typed into the setting by hand.
      const nvencOnly = nvencOnlySettings(p);
      if (p.values["--video-encoder"] === "cpu" && nvencOnly.length) {
        where("--video-encoder cpu refuses " + nvencOnly.join(" and ") + " in --encoder-settings (NVENC settings, as skin-tuned AV1 writes them); use the GPU encoder or remove them");
      }
      const stale = skinAv1Stale(p);
      if (stale.length) {
        out.push({ preset: p, warn: true, text: label + ": skin-tuned AV1 from before jasna-batch 0.31.0, without "
          + stale.join(", ") + " (same look, 4-10% smaller files). Switch it off and on to add it" });
      }
      // The switch's CQ left behind after the codec changed: a warning, not
      // a refusal, since a high CQ may be meant.
      const codec = p.values["--codec"] || "hevc";
      const cqDefault = { h264: 25, hevc: 28 }[codec];
      if (codec !== SKIN_AV1.codec && cqDefault && String(p.values["--cq"]) === SKIN_AV1.cq) {
        out.push({ preset: p, warn: true, text: label + ": --cq " + SKIN_AV1.cq + " is skin-tuned AV1's value; with --codec " + codec
          + " it means much lower quality (NVIDIA's default is " + cqDefault + "). Lower --cq, or clear it" });
      }
    });
    return out;
  }

  // ----- DOM helpers -----
  function el(tag, attrs, ...kids) {
    const node = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs || {})) {
      if (v === undefined || v === null || v === false) continue;
      if (k === "class") node.className = v;
      else if (k.startsWith("on")) node.addEventListener(k.slice(2), v);
      else if (k === "text") node.textContent = v;
      else node.setAttribute(k, v === true ? "" : v);
    }
    for (const kid of kids.flat()) if (kid !== null && kid !== undefined && kid !== false) node.append(kid);
    return node;
  }

  // ----- the dialog -----
  let ui = null;   // state of the open dialog

  // Help text is clamped to two lines and preset subtitles to one; hovering
  // one that is cut off shows all of it in a tooltip, so rows never resize.
  const TIP_SELECTOR = ".jbp-help, .jbp-item-sub";

  function attachTips(root) {
    const tip = el("div", { class: "jbp-tip", role: "tooltip", hidden: true });
    root.append(tip);
    let shownFor = null;
    const hide = () => { tip.hidden = true; shownFor = null; };
    root.addEventListener("mouseover", (e) => {
      const t = e.target.closest && e.target.closest(TIP_SELECTOR);
      if (t === shownFor) return;
      hide();
      if (!t) return;
      t.removeAttribute("title");   // no native tooltip on top of this one
      if (t.scrollHeight <= t.clientHeight + 1 && t.scrollWidth <= t.clientWidth + 1) return;
      tip.textContent = t.textContent;
      tip.hidden = false;
      shownFor = t;
      const r = t.getBoundingClientRect();
      const w = tip.offsetWidth, h = tip.offsetHeight;
      const left = Math.max(8, Math.min(r.left, window.innerWidth - w - 8));
      // Below the text, or above it when there is no room underneath.
      const top = r.bottom + 6 + h <= window.innerHeight - 8 ? r.bottom + 6 : Math.max(8, r.top - 6 - h);
      tip.style.left = left + "px";
      tip.style.top = top + "px";
    });
    root.addEventListener("mouseleave", hide);
    root.addEventListener("scroll", hide, true);
    root.addEventListener("mousedown", hide, true);
  }

  function close(force) {
    if (!ui) return;
    if (!force && ui.dirty && !window.confirm("Close without saving your preset changes?")) return;
    const reload = ui.saved;
    ui.root.remove();
    document.body.classList.remove("jbp-noscroll");
    ui = null;
    // Stash keeps the settings it loaded; reload so the Presets field shows what was saved.
    if (reload) window.location.reload();
  }

  async function open() {
    if (ui) return;
    const root = el("div", { class: "jbp-backdrop", onmousedown: (e) => { if (e.target === root) close(false); } });
    const dialog = el("div", { class: "jbp-dialog", role: "dialog", "aria-modal": "true", "aria-label": "Edit presets",
      onkeydown: (e) => { if (e.key === "Escape") { e.stopPropagation(); close(false); } } });
    root.append(dialog);
    attachTips(root);
    dialog.append(el("div", { class: "jbp-loading" }, "Reading Jasna's options from the bridge… (the first time after a Jasna update takes up to a minute)"));
    document.body.append(root);
    document.body.classList.add("jbp-noscroll");
    ui = { root, dialog, dirty: false, saved: false };
    try {
      const [settings, options] = await Promise.all([pluginSettings(), operation({ mode: "options" })]);
      if (!ui) return;
      const groups = (options && options.groups) || [];
      ui.settings = settings;
      ui.options = options || {};
      ui.groups = groups;
      ui.index = optionIndex(groups);
      ui.known = new Set(ui.options.known || []);
      ui.denied = new Set(ui.options.denied || []);
      ui.original = String(settings.presets || "");
      ui.presets = parsePresets(ui.original, ui.index, groups);
      ui.sel = 0;
      ui.filter = "";
      if (!groups.length) ui.notice = "Could not read Jasna's options (" + ((ui.options.errors || []).join("; ") || "no answer") + "). Every flag is under Other flags.";
      build();
    } catch (err) {
      if (!ui) return;
      dialog.replaceChildren(el("div", { class: "jbp-loading" }, "Could not open the preset builder: " + err.message),
        el("div", { class: "jbp-footer" }, el("button", { class: "btn btn-secondary", type: "button", onclick: () => close(true) }, "Close")));
    }
  }

  function build() {
    const d = ui.dialog;
    d.replaceChildren();
    const ver = ui.options.version ? "Jasna " + ui.options.version : "Jasna";
    d.append(el("div", { class: "jbp-header" },
      el("h2", { text: "Edit presets" }),
      el("span", { class: "jbp-muted" }, ui.groups.length ? "Options from " + ver + " on " + ui.options.node : ""),
      el("button", { class: "jbp-x", type: "button", "aria-label": "Close", onclick: () => close(false) }, "×")));
    if (ui.notice) d.append(el("div", { class: "jbp-notice" }, ui.notice));
    ui.listBox = el("div", { class: "jbp-list" });
    ui.formBox = el("div", { class: "jbp-form" });
    d.append(el("div", { class: "jbp-body" }, ui.listBox, ui.formBox));
    ui.previewBox = el("pre", { class: "jbp-preview" });
    ui.problemBox = el("div", { class: "jbp-problems" });
    ui.saveBtn = el("button", { class: "btn btn-primary", type: "button", onclick: save }, "Save presets");
    ui.statusBox = el("span", { class: "jbp-muted" });
    d.append(el("div", { class: "jbp-footer" },
      el("div", { class: "jbp-muted" }, "Saved into the Presets setting as"),
      ui.previewBox, ui.problemBox,
      el("div", { class: "jbp-actions" }, ui.statusBox,
        el("button", { class: "btn btn-secondary", type: "button", onclick: () => close(false) }, "Cancel"), ui.saveBtn)));
    renderList();
    renderForm();
    refresh();
  }

  function changed() {
    ui.dirty = true;
    ui.statusBox.textContent = "";
    refresh();
  }

  function renderList() {
    const box = ui.listBox;
    box.replaceChildren(el("div", { class: "jbp-label" }, "Presets"));
    ui.presets.forEach((p, i) => {
      const flags = presetFlags(p, ui.groups);
      const btn = el("button", { type: "button", class: "jbp-item" + (i === ui.sel ? " jbp-sel" : ""),
        onclick: () => { ui.sel = i; renderList(); renderForm(); refresh(); } },
        el("span", { class: "jbp-item-name" }, p.name.trim() || "(unnamed)"),
        el("span", { class: "jbp-item-sub" }, p.comment.trim() || flags || "no flags yet"));
      btn.title = flags;
      box.append(btn);
    });
    const add = (copy) => {
      const base = copy ? JSON.parse(JSON.stringify(ui.presets[ui.sel])) : { comment: "", values: {}, upscale: false, autoLut: false, extra: "" };
      let n = 1, name;
      const taken = new Set(ui.presets.map((p) => p.name.trim().toLowerCase()));
      do { name = (copy ? base.name.trim() + " copy" : "New preset") + (n > 1 ? " " + n : ""); n++; } while (taken.has(name.toLowerCase()));
      base.name = name;
      delete base.raw;
      delete base.loaded;
      ui.presets.push(base);
      ui.sel = ui.presets.length - 1;
      renderList(); renderForm(); changed();
    };
    box.append(el("div", { class: "jbp-list-actions" },
      el("button", { type: "button", class: "btn btn-secondary btn-sm", onclick: () => add(false) }, "+ New"),
      ui.presets.length ? el("button", { type: "button", class: "btn btn-secondary btn-sm", onclick: () => add(true) }, "Duplicate") : null,
      ui.presets.length ? el("button", { type: "button", class: "btn btn-danger btn-sm", onclick: () => {
        const p = ui.presets[ui.sel];
        if (!window.confirm("Delete the preset \"" + p.name + "\"? Its trigger tag and the scenes' Restored tags stay; queued jobs keep running with the flags they have.")) return;
        ui.presets.splice(ui.sel, 1);
        ui.sel = Math.max(0, ui.sel - 1);
        renderList(); renderForm(); changed();
      } }, "Delete") : null));
    box.append(el("p", { class: "jbp-muted jbp-small" },
      "Renaming a preset gives it a new trigger tag (Check settings creates it). Its earlier outputs keep the old name in their file names."));
  }

  function field(o, p) {
    const v = p.values[o.flag];
    const set = (value) => {
      if (value === "" || value === undefined) delete p.values[o.flag];
      else p.values[o.flag] = value;
      row.classList.toggle("jbp-set", p.values[o.flag] !== undefined);
      changed();
    };
    let input;
    const id = "jbp-" + o.flag.slice(2);
    if (o.kind === "flag") {
      input = el("input", { type: "checkbox", id, onchange: (e) => set(e.target.checked ? true : "") });
      input.checked = !!v;
    } else if (o.kind === "bool") {
      const def = o.default === true ? "on" : o.default === false ? "off" : "Jasna decides";
      input = el("select", { class: "form-control", id, onchange: (e) => set(e.target.value === "" ? "" : e.target.value === "on") },
        el("option", { value: "" }, "default (" + def + ")"), el("option", { value: "on" }, "on"), el("option", { value: "off" }, "off"));
      input.value = v === undefined ? "" : v ? "on" : "off";
    } else if (o.kind === "choice") {
      input = el("select", { class: "form-control", id, onchange: (e) => set(e.target.value) },
        el("option", { value: "" }, o.default !== undefined ? "default (" + o.default + ")" : "not set"),
        o.choices.map((c) => el("option", { value: c }, c)));
      if (v !== undefined && !o.choices.includes(v)) input.append(el("option", { value: v }, v + " (not a choice of this Jasna)"));
      input.value = v === undefined ? "" : v;
    } else {
      input = el("input", { class: "form-control", id, type: "text", inputmode: o.number ? "decimal" : null,
        placeholder: o.default !== undefined ? "default " + o.default : "not set", oninput: (e) => set(e.target.value.trim()) });
      input.value = v === undefined ? "" : v;
    }
    const row = el("div", { class: "jbp-row" + (v !== undefined ? " jbp-set" : "") + (o.kind === "flag" ? " jbp-row-check" : "") },
      el("label", { for: id }, el("code", {}, o.flag)),
      input,
      el("div", { class: "jbp-help" }, o.help || ""));
    row.dataset.search = (o.flag + " " + (o.help || "")).toLowerCase();
    return row;
  }

  function renderForm() {
    const box = ui.formBox;
    const scroll = box.scrollTop;
    box.replaceChildren();
    const p = ui.presets[ui.sel];
    if (!p) {
      box.append(el("p", { class: "jbp-muted" }, "No presets. Add one with + New."));
      return;
    }
    const nameIn = el("input", { class: "form-control", id: "jbp-name", type: "text", oninput: (e) => { p.name = e.target.value; renderListLabels(); changed(); } });
    nameIn.value = p.name;
    const noteIn = el("input", { class: "form-control", id: "jbp-comment", type: "text", placeholder: "shown in the setting after #", oninput: (e) => { p.comment = e.target.value; changed(); } });
    noteIn.value = p.comment;
    const search = el("input", { class: "form-control", id: "jbp-find", type: "search", placeholder: "Find an option (name or help text)", "aria-label": "Find an option",
      oninput: (e) => { ui.filter = e.target.value.trim().toLowerCase(); applyFilter(); } });
    search.value = ui.filter;
    box.append(el("div", { class: "jbp-top" },
      el("div", {}, el("label", { for: "jbp-name" }, "Name"), nameIn),
      el("div", {}, el("label", { for: "jbp-comment" }, "Comment"), noteIn),
      el("div", {}, el("label", { for: "jbp-find" }, "Find"), search)));

    // The plugin's own flags: not Jasna's, so not in its help.
    const sw = (key, flag, title, help) => {
      const id = "jbp-own-" + key;
      const input = el("input", { type: "checkbox", id, onchange: (e) => { p[key] = e.target.checked; changed(); } });
      input.checked = !!p[key];
      const row = el("div", { class: "jbp-row jbp-row-check" + (p[key] ? " jbp-set" : "") },
        el("label", { for: id }, el("code", {}, flag), " ", title), input, el("div", { class: "jbp-help" }, help));
      row.dataset.search = (flag + " " + title + " " + help).toLowerCase();
      input.addEventListener("change", () => row.classList.toggle("jbp-set", input.checked));
      return row;
    };
    box.append(el("details", { class: "jbp-group", open: true, "data-always": "1" },
      el("summary", {}, "jasna-batch", el("span", { class: "jbp-muted" }, " · done by the bridge's batch.wrapper, not Jasna")),
      sw("upscale", "--pre-upscale", "upscale the source 2x first",
        "QTGMC + Compact 2x before Jasna, for sources up to 720p (480p comes out 960p). Not Jasna's own --upscale <method> (Upscale whole video), which runs after restoring. Older presets spell it as a bare --upscale."),
      sw("autoLut", "--auto-lut", "per-video colour and black LUT",
        "Measures each source and builds a LUT against yellow / warm casts and lifted (milky) blacks; a source that needs neither gets none. Not with --lut.")));

    // A shortcut over Jasna's own Encoding fields: it only writes Jasna flags.
    const skinRow = () => {
      const id = "jbp-skin-av1";
      const on = skinAv1On(p);
      const input = el("input", { type: "checkbox", id, onchange: (e) => {
        if (!setSkinAv1(p, e.target.checked)) {
          e.target.checked = !e.target.checked;
          window.alert("--encoder-settings holds JSON the form cannot read; write it as key=value pairs first.");
          return;
        }
        renderForm();
        changed();
      } });
      input.checked = on;
      const sets = "--codec " + SKIN_AV1.codec + " --cq " + SKIN_AV1.cq + " --encoder-settings " + formatEncoderSettings(SKIN_AV1.settings);
      const help = "Sets " + sets + " (the fields below). NVENC's slowest preset with a full-resolution second pass keeps skin texture, "
        + "and the ultra-high-quality tuning saves 4-10% of the bits with no visible difference; "
        + "CQ " + SKIN_AV1.cq + " gave about 2.6 Mbps on a 1080p test file. Jasna takes no bitrate target: lower --cq for more detail and bigger files. "
        + "Needs an RTX 40-series or newer card; on an older one Jasna switches to the CPU encoder, which refuses these settings. Off removes them again.";
      const row = el("div", { class: "jbp-row jbp-row-check" + (on ? " jbp-set" : "") },
        el("label", { for: id }, el("code", {}, "--codec av1"), " skin-tuned (NVENC)"), input,
        el("div", { class: "jbp-help", title: help }, help));
      row.dataset.search = ("skin-tuned av1 nvenc " + sets + " " + help).toLowerCase();
      return row;
    };

    for (const g of ui.groups) {
      const rows = g.options.map((o) => field(o, p));
      if (g.title === "Encoding" && skinAv1Available(ui.index)) rows.unshift(skinRow());
      const anySet = g.options.some((o) => p.values[o.flag] !== undefined);
      const det = el("details", { class: "jbp-group", open: anySet || OPEN_GROUPS.includes(g.title) },
        el("summary", {}, g.title, el("span", { class: "jbp-muted" }, " · " + g.options.length + " option" + (g.options.length === 1 ? "" : "s"))), rows);
      det.dataset.open = det.open ? "1" : "";
      box.append(det);
    }

    const extra = el("textarea", { class: "form-control", id: "jbp-extra", rows: "2", placeholder: "e.g. --encoder-settings rc-lookahead=32", oninput: (e) => { p.extra = e.target.value; changed(); } });
    extra.value = p.extra;
    box.append(el("div", { class: "jbp-extra" },
      el("label", { for: "jbp-extra" }, "Other flags, kept as typed"),
      extra,
      el("div", { class: "jbp-muted jbp-small" }, "Flags the form does not show go here (and arrive here when a preset uses them). Not allowed in a preset: " + [...ui.denied].join(", ") + ".")));
    applyFilter();
    box.scrollTop = scroll;
  }

  function applyFilter() {
    const f = ui.filter;
    for (const det of ui.formBox.querySelectorAll("details.jbp-group")) {
      let shown = 0;
      for (const row of det.querySelectorAll(".jbp-row")) {
        const hit = !f || row.dataset.search.includes(f);
        row.style.display = hit ? "" : "none";
        if (hit) shown++;
      }
      det.style.display = shown ? "" : "none";
      if (f) det.open = shown > 0;
      else if (!det.dataset.always) det.open = !!det.dataset.open || !!det.querySelector(".jbp-set");
    }
  }

  function renderListLabels() {
    const items = ui.listBox.querySelectorAll(".jbp-item");
    ui.presets.forEach((p, i) => {
      if (!items[i]) return;
      const flags = presetFlags(p, ui.groups);
      items[i].querySelector(".jbp-item-name").textContent = p.name.trim() || "(unnamed)";
      items[i].querySelector(".jbp-item-sub").textContent = p.comment.trim() || flags || "no flags yet";
      items[i].title = flags;
    });
  }

  function currentText() {
    return ui.presets.map((p) => presetEntry(p, ui.groups)).join("; ");
  }

  function refresh() {
    renderListLabels();
    applyLocks(ui.presets[ui.sel]);
    ui.previewBox.replaceChildren(...ui.presets.map((p, i) => el("div", { class: i === ui.sel ? "jbp-cur" : "" }, presetEntry(p, ui.groups) + (i < ui.presets.length - 1 ? ";" : ""))));
    const problems = problemsOf(ui.presets, ui.groups, ui.known, ui.denied);
    const p = ui.presets[ui.sel];
    // Warnings show, but only the other problems stop a save.
    const blocking = problems.filter((x) => !x.warn);
    const lines = problems.map((x) => el("div", { class: "jbp-bad" }, (x.warn ? "⚠ " : "! ") + x.text));
    if (p && !blocking.some((x) => x.preset === p)) {
      lines.unshift(el("div", { class: "jbp-ok" }, "✓ " + p.name.trim() + ": trigger tag \"Jasna-Batch Queue: " + p.name.trim() + "\", output {file}_" + slug(p.name) + "_jasna.mp4"));
    }
    ui.problemBox.replaceChildren(...lines);
    ui.saveBtn.disabled = blocking.length > 0 || !ui.presets.length;
  }

  async function save() {
    const text = currentText();
    ui.saveBtn.disabled = true;
    ui.statusBox.textContent = "Checking…";
    try {
      const check = await operation({ mode: "check_presets", presets: text });
      if (check && check.problems && check.problems.length) {
        ui.statusBox.textContent = "";
        ui.problemBox.replaceChildren(...check.problems.map((t) => el("div", { class: "jbp-bad" }, "! " + t)));
        ui.saveBtn.disabled = false;
        return;
      }
      // configurePlugin replaces the plugin's settings: send them all, fresh.
      const settings = await pluginSettings();
      settings.presets = text;
      await gql("mutation($input: Map!) { configurePlugin(plugin_id: \"" + PLUGIN_ID + "\", input: $input) }", { input: settings });
      ui.dirty = false;
      ui.saved = true;
      ui.original = text;
      ui.statusBox.replaceChildren(
        "Saved. Queued jobs keep the flags they were queued with: ",
        el("button", { type: "button", class: "btn btn-link btn-sm jbp-inline", onclick: refreshJobs }, "Refresh queued jobs"),
        " gives them the new ones.");
      ui.saveBtn.disabled = false;
    } catch (err) {
      ui.statusBox.textContent = "Not saved: " + err.message;
      ui.saveBtn.disabled = false;
    }
  }

  async function refreshJobs() {
    try {
      await gql("mutation { runPluginTask(plugin_id: \"" + PLUGIN_ID + "\", task_name: \"Refresh queued jobs\") }");
      ui.statusBox.textContent = "Saved. Refresh queued jobs is running (Settings > Logs shows what it changed).";
    } catch (err) {
      ui.statusBox.textContent = "Saved, but Refresh queued jobs did not start: " + err.message;
    }
  }

  // ----- the button under the Presets setting -----
  function placeButton() {
    if (!window.location.pathname.startsWith("/settings")) return;
    for (const h3 of document.querySelectorAll(".plugin-settings .setting h3")) {
      if ((h3.textContent || "").trim() !== SETTING_HEADING) continue;
      const setting = h3.closest(".setting");
      // Only our plugin's Presets: its card also holds the Queue page setting.
      const card = setting && setting.parentElement;
      if (!card || ![...card.querySelectorAll(".setting h3")].some((h) => (h.textContent || "").trim() === "Queue page")) continue;
      const sub = setting.querySelector(".sub-heading");
      if (!sub || sub.querySelector("." + BUTTON_CLASS)) continue;
      sub.append(el("div", { class: BUTTON_CLASS },
        el("button", { type: "button", class: "btn btn-primary btn-sm", onclick: (e) => { e.preventDefault(); e.stopPropagation(); open(); } }, "Edit presets…")));
    }
  }

  new MutationObserver(() => placeButton()).observe(document.body, { childList: true, subtree: true });
  placeButton();

  // For tests in a browser console.
  window.__jasnaBatchPresets = { shellSplit, parsePresets, presetEntry, optionIndex, problemsOf,
    parseEncoderSettings, skinAv1On, skinAv1Stale, setSkinAv1, SKIN_AV1 };
})();
