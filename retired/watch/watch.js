// Watch: a Browse page in Stash for LTX releases from jav-scout's catalog
// (jav-scout 0.142+ /api/watch/...). Rows of posters; a card opens a panel
// with the release's metadata and LTX sources; Prepare fetches one to the NAS
// and Stash scans it as a scene tagged "Watch: trial"; Play opens that scene.
// Watch now (jav-scout 0.145) plays a torrent straight from PikPak, without
// subtitles; Prepare on it later moves it to the NAS. Since 0.3.0 (jav-scout
// 0.148) an Easynews post of whole videos plays at once too (source.now).
// Keep (0.4.0, jav-scout 0.149) files a trial in the library (Jasna DL); its
// scene and play history stay. On a Watch now trial it prepares it first.
//
// The page is a plugin route (/plugin/watch). The menu link is added as plain
// DOM next to Stash's own links: patching MainNavBar.MenuItems runs on every
// render and a shape mismatch there blanks the whole app (see hideLibrary).
(function () {
  "use strict";
  const PLUGIN_ID = "watch";
  const ROUTE = "/watch";             // not /plugin/watch: Stash serves /plugin/<id>/ itself (a 404 on reload)
  const TAG = "Watch: trial";
  const LAN_DEFAULT = "http://192.168.11.232:8790";
  const RUNNING = ["fetching", "copying", "scanning"];
  const POLL_MS = 5000;
  const POSTER_MIN = 90, POSTER_MAX = 340;   // the size slider's poster widths

  const api = window.PluginApi;
  if (!api || !api.React) {
    console.log("[Watch] PluginApi missing: nothing to do");
    return;
  }
  const React = api.React;
  const h = React.createElement;
  const { useState, useEffect, useCallback, useRef } = React;
  const Router = api.libraries && api.libraries.ReactRouterDOM;

  // --- settings and the jav-scout client

  let SETTINGS = {};
  let settingsRead = null;
  function readSettings() {
    if (!settingsRead) {
      settingsRead = fetch("/graphql", {
        method: "POST", credentials: "include", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ query: "{ configuration { plugins } }" }),
      }).then((r) => r.json()).then((j) => {
        const all = (j.data && j.data.configuration && j.data.configuration.plugins) || {};
        SETTINGS = all[PLUGIN_ID] || {};
      }).catch((e) => console.log("[Watch] reading settings failed: " + e.message));
    }
    return settingsRead;
  }

  function baseUrl() {
    const https = window.location.protocol === "https:";
    const v = ((https ? SETTINGS.httpsUrl : SETTINGS.lanUrl) || "").trim().replace(/\/+$/, "");
    if (v) return v;
    return https ? "" : LAN_DEFAULT;        // "" = same origin, /api/watch routed to jav-scout
  }

  // jav-scout away (no connection; a gateway's 502/503/504, or Cloudflare's 52x/530, while it restarts):
  // worth trying again by itself. Anything else (a wrong token, a refusal) is an answer, shown as it is.
  const GATEWAY = [502, 503, 504, 520, 521, 522, 523, 524, 530];
  function offline(err) { err.offline = true; return err; }
  const RETRY_MS = [2000, 4000, 8000, 15000, 30000, 60000];   // backing off; the last one repeats

  // Recovery for a view whose polling a failed request would end (it polls only when its data changes):
  // `fail(err)` takes a connection failure (true) and tries `retry` again after the next delay, at once
  // when the browser is back online, the tab is shown again or the window gets focus; `ok()` after any
  // answer ends it. `down` is null, or { attempt, ms, message } for the banner.
  function useRecovery(retry) {
    const [down, setDown] = useState(null);
    const fn = useRef(retry);
    fn.current = retry;
    const fail = useCallback((err) => {
      if (!err || !err.offline) return false;
      setDown((d) => {
        const attempt = d ? d.attempt + 1 : 0;
        return { attempt, ms: RETRY_MS[Math.min(attempt, RETRY_MS.length - 1)], message: err.message };
      });
      return true;
    }, []);
    const ok = useCallback(() => setDown(null), []);
    useEffect(() => {
      if (!down) return undefined;
      let fired = false;
      const go = () => { if (!fired) { fired = true; fn.current(); } };
      const t = setTimeout(go, down.ms);
      const now = () => { if (document.visibilityState !== "hidden") go(); };
      window.addEventListener("online", now);
      window.addEventListener("focus", now);
      document.addEventListener("visibilitychange", now);
      return () => {
        clearTimeout(t);
        window.removeEventListener("online", now);
        window.removeEventListener("focus", now);
        document.removeEventListener("visibilitychange", now);
      };
    }, [down]);
    return { down, fail, ok };
  }
  function DownBanner(props) {
    const d = props.down;
    if (!d) return null;
    return h("div", { className: "alert alert-warning wt-down", role: "status" },
      h("span", null, `Lost jav-scout (${d.message}). Trying again in ${Math.round(d.ms / 1000)} s` +
                      (d.attempt ? `, attempt ${d.attempt + 1}` : "") + "…"),
      h("button", { className: "btn btn-sm btn-secondary", onClick: props.onRetry }, "Retry now"));
  }

  async function scout(path, method) {
    await readSettings();
    const base = baseUrl();
    const headers = {};
    if ((SETTINGS.token || "").trim()) headers["X-Watch-Token"] = SETTINGS.token.trim();
    let r;
    try {
      r = await fetch(base + "/api/watch" + path, { method: method || "GET", headers,
                                                    credentials: base ? "omit" : "include" });
    } catch (e) {
      throw offline(new Error(`can't reach jav-scout at ${base || window.location.origin + "/api/watch"} (${e.message})`));
    }
    let body = null;
    try { body = await r.json(); } catch (e) { /* not JSON */ }
    if (!r.ok || body === null) {
      const why = body && (body.error || body.detail);
      if (!body && !base) throw new Error("jav-scout isn't routed at " + window.location.origin +
                                          "/api/watch (the tunnel needs that path; see the plugin's README)");
      const err = new Error(why || `jav-scout answered ${r.status}`);
      throw GATEWAY.includes(r.status) ? offline(err) : err;
    }
    return body;
  }

  async function gql(query, variables) {
    const r = await fetch("/graphql", { method: "POST", credentials: "include",
      headers: { "Content-Type": "application/json" }, body: JSON.stringify({ query, variables }) });
    const j = await r.json();
    if (j.errors) throw new Error(j.errors.map((e) => e.message).join("; "));
    return j.data;
  }

  // --- small helpers

  function size(n) {
    if (!n) return "";
    const g = n / 1073741824;
    return g >= 1 ? g.toFixed(g >= 10 ? 0 : 1) + " GB" : Math.round(n / 1048576) + " MB";
  }
  function res(s) { return s ? String(s).replace(/^(\d+)$/, "$1p") : ""; }
  const STATUS = { fetching: "Fetching", copying: "Copying", scanning: "Scanning", ready: "Ready",
                   fetched: "Waiting", failed: "Failed", keeping: "Keeping" };
  const KEEP_HINT = "Files it in your library (Jasna DL, through javinizer); the scene and its play history stay";
  function inLibrary(t) { return !!t && /^already in your library/.test(t.message || ""); }
  function statusWord(t) {
    if (!t) return "";
    if (t.status === "ready" && t.mode === "now") return t.where && /^streaming/.test(t.where) ? "Ready · streaming" : "Ready · " + (t.via || "PikPak");
    return STATUS[t.status] || t.status;
  }
  function dropWhat(t) {
    if (t && t.mode === "now" && t.via === "Easynews") return "Its Stash scene is deleted (nothing was downloaded).";
    return t && t.mode === "now" ? "Its PikPak download and its Stash scene are deleted."
                                 : "Its file on the NAS and its Stash scene are deleted.";
  }
  function cap(s) { return s ? s.charAt(0).toUpperCase() + s.slice(1) : ""; }
  // jav-scout 0.150 works out what Drop deletes and keeps (library scenes, a client still downloading);
  // an older jav-scout gets the old guess. False when the user says no or the trial can't be dropped now.
  async function confirmDrop(t, code, here) {
    let plan = null;
    try { plan = await scout(`/trials/${encodeURIComponent(code)}/drop`); } catch (e) { /* older jav-scout */ }
    if (!plan || !plan.deletes) return window.confirm(`Drop ${code}? ${dropWhat(t)}`);
    if (plan.blocked) { window.alert(plan.blocked); return false; }
    const mark = (x) => here && new RegExp("\\b" + here + "\\b").test(x) && /Stash scene/.test(x) ? x + " (this one)" : x;
    const lines = [`Drop ${code}?`];
    if (plan.deletes.length) lines.push("", "Deletes:", ...plan.deletes.map((x) => "• " + mark(x)));
    if (plan.keeps.length) lines.push("", "Keeps:", ...plan.keeps.map((x) => "• " + x));
    if (plan.notes.length) lines.push("", ...plan.notes.map(cap));
    return window.confirm(lines.join("\n"));
  }
  function playLink(scene, label, primary, onClick) {
    const cls = "btn " + (primary ? "btn-primary" : "btn-outline-primary");
    return Router && Router.Link
      ? h(Router.Link, { key: scene, className: cls, to: "/scenes/" + scene, onClick }, label)
      : h("a", { key: scene, className: cls, href: "/scenes/" + scene }, label);
  }
  function percent(t) {
    const m = t && t.message && t.message.match(/(\d+)%/);
    return m ? m[1] + "%" : "";
  }

  function go(path) {
    window.history.pushState({}, "", path);
    window.dispatchEvent(new PopStateEvent("popstate", { state: {} }));
  }

  // --- the poster card

  function Poster(props) {
    const it = props.item;
    const t = it.trial;
    const [broken, setBroken] = useState(false);
    const badge = t ? h("span", { className: "wt-badge wt-" + t.status },
                        statusWord(t) + (RUNNING.includes(t.status) && percent(t) ? " " + percent(t) : "")) : null;
    const facts = [it.ltx && res(it.ltx.resolution), it.ltx && size(it.ltx.size)].filter(Boolean).join(" · ");
    return h("button", { className: "wt-card", onClick: () => props.onOpen(it.code), title: it.title || it.code },
      h("div", { className: "wt-poster" },
        it.cover && !broken
          ? h("img", { src: it.cover, loading: "lazy", alt: "", onError: () => setBroken(true) })
          : h("div", { className: "wt-nocover" }, it.code),
        badge,
        it.owned ? h("span", { className: "wt-owned" }, "In Stash") : null,
        facts ? h("span", { className: "wt-facts" }, facts) : null),
      h("div", { className: "wt-code" }, it.code),
      h("div", { className: "wt-title" }, it.title || ""));
  }

  const ROW_PER = 48;
  // cards of several pages as one list: a card that moved between pages while they loaded shows once
  function unique(items) {
    const seen = new Set();
    return items.filter((i) => !seen.has(i.code) && seen.add(i.code));
  }
  function running(items) { return (items || []).some((i) => i.trial && RUNNING.includes(i.trial.status)); }

  // A row: its strip, or (See all) its grid in pages. An open grid stays as fresh as the strips: every
  // refresh of the page (`tick`: an action, Refresh, a timed refresh) reloads the pages it has, and while
  // one of its cards has a trial on its way it reloads by itself. Only the latest request's answer shows.
  function Row(props) {
    const row = props.row;
    const [items, setItems] = useState(null);       // null = the strip; a list = See all, in pages
    const [page, setPage] = useState(1);
    const [more, setMore] = useState(false);
    const [busy, setBusy] = useState(false);
    const seq = useRef(0);
    const open = useRef(null);                      // { page, items } of the open grid, for the reloads
    open.current = items ? { page, items } : null;

    async function fetchPage(p) { return scout(`/rows/${row.key}?per=${ROW_PER}&page=${p}`); }
    async function seeAll(p) {
      const mine = ++seq.current;
      setBusy(true);
      try {
        const d = await fetchPage(p);
        if (mine !== seq.current) return;           // Show less, or a reload, came after: stale
        setItems(unique((p === 1 ? [] : (open.current && open.current.items) || []).concat(d.items)));
        setMore(d.more);
        setPage(p);
      } catch (e) {
        if (mine === seq.current) props.onError(e);
      } finally {
        if (mine === seq.current) setBusy(false);
      }
    }
    // the open grid's pages 1..page again, quietly (no Loading…), replacing the list in one go
    async function reload() {
      const cur = open.current;
      if (!cur) return;
      const mine = ++seq.current;
      try {
        let list = [], more = false, p = 1;
        for (; p <= cur.page; p++) {
          const d = await fetchPage(p);
          if (mine !== seq.current) return;
          list = list.concat(d.items);
          more = d.more;
          if (!more) break;
        }
        if (mine !== seq.current || !open.current) return;
        setItems(unique(list));
        setMore(more);
        setPage(Math.min(cur.page, p));           // the row shrank: fewer pages now
      } catch (e) {
        if (mine === seq.current) props.onError(e);
      } finally {
        if (mine === seq.current) setBusy(false);
      }
    }
    function showLess() { seq.current++; setBusy(false); setItems(null); setPage(1); setMore(false); }

    useEffect(() => { if (props.tick) reload(); }, [props.tick]);
    useEffect(() => {                               // a trial on its way in the open grid: reload it
      if (!items || !running(items)) return undefined;
      const t = setTimeout(reload, POLL_MS);
      return () => clearTimeout(t);
    }, [items]);
    useEffect(() => () => { seq.current++; }, []);

    if (!row.items.length && !(items && items.length)) return null;
    const list = items || row.items;
    return h("section", { className: "wt-row" },
      h("div", { className: "wt-row-head" },
        h("h3", null, row.title, items ? h("span", { className: "wt-row-count" },
          ` ${items.length}${more ? "+" : ""}`) : null),
        row.more && !items ? h("button", { className: "btn btn-sm btn-link", disabled: busy, onClick: () => seeAll(1) },
                               busy ? "Loading…" : "See all") : null,
        items ? h("button", { className: "btn btn-sm btn-link", onClick: showLess }, "Show less") : null),
      h("div", { className: items || row.key === "search" ? "wt-grid" : "wt-strip" },
        list.map((it) => h(Poster, { key: it.code, item: it, onOpen: props.onOpen }))),
      items && more ? h("div", { className: "wt-more" },
        h("button", { className: "btn btn-secondary", disabled: busy, onClick: () => seeAll(page + 1) },
          busy ? "Loading…" : "More")) : null);
  }

  // --- subtitles (jav-scout 0.151): what the release's scenes have, and the WhisperJAV fleet's work on them

  const SUBS_POLL_MS = 30000;
  function mins(sec) { return sec >= 3600 ? Math.floor(sec / 3600) + " h " + Math.round((sec % 3600) / 60) + " min"
                                           : Math.max(1, Math.round(sec / 60)) + " min"; }
  function busyWork(w) { return !!w && ["pending", "claimed", "running"].includes(w.state); }
  // one WhisperJAV work item in words
  function workWords(w) {
    if (!w) return "";
    const job = w.job_name ? ` (job “${w.job_name}”)` : "";
    if (w.state === "running" || w.state === "claimed")
      return `running on ${w.agent || "an agent"}${w.elapsed ? ", " + mins(w.elapsed) : ""}` +
             (w.agent_paused ? ", agent paused" : "") + job;
    if (w.state === "pending")
      return "queued" + (w.ahead ? `, ${w.ahead} ahead` : ", next") + job +
             (w.job_state === "paused" ? ", job paused" : "");
    if (w.state === "failed") return "failed" + job + (w.error ? ": " + w.error : "");
    if (w.state === "done") return "done" + job;
    return w.state + job;
  }
  // a scene's subtitles as short words: "co, ja.pass1", from the files beside it or Stash's captions
  function subsWords(sc) {
    const langs = sc.listed ? sc.files.map((f) => f.lang) : sc.captions;
    return [...new Set(langs)].join(", ");
  }
  function subsSummary(r) {
    if (!r || !r.scenes) return "";
    const sc = r.scenes.find((x) => x.role === "trial") || r.scenes[0];
    if (!sc) return "";
    const has = subsWords(sc);
    const w = sc.whisperjav;
    return "subtitles: " + (has || "none") +
      (w ? " · WhisperJAV " + workWords(w) : sc.tagged ? " · WhisperJAV: tagged, not on the hub yet" : "");
  }

  function SubsBox(props) {
    const r = props.subs;
    if (!r || !r.scenes) return null;
    const lines = r.scenes.map((sc) => {
      const w = sc.whisperjav;
      const files = sc.listed ? sc.files : sc.captions.map((c) => ({ name: c, lang: c, by: "" }));
      const folder = sc.path.split("/").slice(-2, -1)[0] || "";
      return h("div", { key: sc.id, className: "wt-subs-scene" },
        h("div", { className: "wt-subs-head" },
          h("strong", null, sc.role === "trial" ? "Trial copy" : "Your copy"),
          h("span", { className: "wt-subs-where", title: sc.path }, " · scene " + sc.id + (folder ? " · " + folder : ""))),
        h("div", { className: "wt-subs-langs" },
          files.length
            ? files.map((f) => h("span", { key: f.name, title: f.name + (sc.captions.includes(f.lang) ? " (Stash shows it)" : ""),
                                           className: "wt-sub" + (f.by === "whisperjav" ? " wt-sub-wj" : "") }, f.lang))
            : h("span", { className: "text-muted" }, sc.listed || sc.role === "library" ? "No subtitles" :
                                                      "No subtitles (it streams; files come with Prepare)"),
          sc.carried ? h("span", { className: "wt-sub wt-sub-carry", title: "subtitle-sync re-timed a replaced copy's subtitles onto it" },
                         "carried") : null),
        w ? h("div", { className: "wt-subs-work wt-w-" + w.state }, "WhisperJAV: " + workWords(w),
              w.progress && busyWork(w) ? h("div", { className: "wt-subs-progress" }, w.progress) : null)
          : sc.tagged ? h("div", { className: "wt-subs-work" }, "WhisperJAV: tagged, waiting to be handed to the hub") : null);
    });
    const elsewhere = (r.elsewhere || []).map((w, k) =>
      h("div", { key: "e" + k, className: "wt-subs-work wt-w-" + w.state, title: w.path },
        "Another copy of this ID (" + w.path.split("/").pop() + "), WhisperJAV: " + workWords(w)));
    if (!lines.length && !elsewhere.length && !r.fleet) return null;
    return h("div", { className: "wt-subs" },
      h("h4", null, "Subtitles"),
      lines.length ? lines : h("div", { className: "text-muted" }, "No scene of it in Stash yet."),
      elsewhere,
      r.fleet ? h("div", { className: "text-muted wt-small" }, "WhisperJAV hub: " + r.fleet) : null);
  }

  // --- the photo viewer: the cover and screenshots full screen, as jav-scout's detail dialog has it.
  // Arrows, a click on the picture or a swipe step; Esc, a click beside it or a swipe down closes;
  // the wheel, a pinch or a double click/tap zooms, a drag pans the zoomed picture.

  function Viewer(props) {
    const shots = props.shots;
    const [i, setI] = useState(props.start || 0);
    const [z, setZ] = useState({ s: 1, x: 0, y: 0 });
    const img = useRef(null);
    const touch = useRef(null);
    const lastTap = useRef(0);
    const moved = useRef(false);
    const quietUntil = useRef(0);             // the click that trails a drag, swipe or pinch is no click
    const touchedAt = useRef(0);              // a tap's own click: the picture is for gestures on a touch screen
    const clickTimer = useRef(null);          // a click on the picture steps after a beat, unless it was a double click
    useEffect(() => () => clearTimeout(clickTimer.current), []);
    const n = shots.length;
    const step = (d) => { setI((k) => (k + d + n) % n); setZ({ s: 1, x: 0, y: 0 }); };

    useEffect(() => {                         // the neighbours load ahead
      for (const d of [1, -1]) if (n > 1) new Image().src = shots[(i + d + n) % n];
    }, [i]);
    useEffect(() => {
      // capture phase, ahead of the panel's own Esc: Esc closes only the viewer
      const onKey = (e) => {
        const k = { ArrowRight: 1, ArrowLeft: -1, " ": 1 }[e.key];
        if (k) { step(k); } else if (e.key === "Escape") { props.onClose(); } else return;
        e.preventDefault(); e.stopImmediatePropagation();
      };
      window.addEventListener("keydown", onKey, true);
      return () => window.removeEventListener("keydown", onKey, true);
    }, [n]);

    // zoom by `f` about the screen point (cx, cy); 1x drops the pan. A pinch passes `base`, the zoom
    // and the picture's box where it began, so each move is measured from there
    function zoomAt(f, cx, cy, base) {
      setZ((cur) => {
        const o = base ? base.z : cur;
        const s = Math.min(6, Math.max(1, o.s * f));
        if (s === 1) return { s: 1, x: 0, y: 0 };
        const r = base ? base.r : img.current.getBoundingClientRect();
        const ox = cx - (r.left + r.width / 2), oy = cy - (r.top + r.height / 2);   // from the picture's centre
        return { s, x: o.x - ox * (s / o.s - 1), y: o.y - oy * (s / o.s - 1) };
      });
    }
    function toggleZoom(cx, cy) { if (z.s > 1) setZ({ s: 1, x: 0, y: 0 }); else zoomAt(2.5, cx, cy); }

    function onWheel(e) { zoomAt(e.deltaY < 0 ? 1.15 : 1 / 1.15, e.clientX, e.clientY); }
    function onTouchStart(e) {
      if (e.touches.length === 1) moved.current = false;
      touchedAt.current = Date.now();
      const t = [...e.touches].map((p) => ({ x: p.clientX, y: p.clientY }));
      touch.current = { t, z: { ...z }, r: img.current.getBoundingClientRect(),
                        d: t.length === 2 ? Math.hypot(t[0].x - t[1].x, t[0].y - t[1].y) : 0 };
    }
    function onTouchMove(e) {
      const st = touch.current;
      if (!st) return;
      const t = [...e.touches].map((p) => ({ x: p.clientX, y: p.clientY }));
      if (t.length === 2 && st.d) {          // pinch about the fingers' midpoint
        moved.current = true;
        const d = Math.hypot(t[0].x - t[1].x, t[0].y - t[1].y);
        zoomAt(d / st.d, (t[0].x + t[1].x) / 2, (t[0].y + t[1].y) / 2, st);
        return;
      }
      const dx = t[0].x - st.t[0].x, dy = t[0].y - st.t[0].y;
      if (Math.abs(dx) > 8 || Math.abs(dy) > 8) moved.current = true;
      if (st.z.s > 1) setZ({ ...st.z, x: st.z.x + dx, y: st.z.y + dy });     // pan the zoomed picture
    }
    function onTouchEnd(e) {
      const st = touch.current;
      if (!st || e.touches.length) return;
      touch.current = null;
      touchedAt.current = Date.now();
      if (moved.current) quietUntil.current = Date.now() + 400;
      const p = e.changedTouches[0], dx = p.clientX - st.t[0].x, dy = p.clientY - st.t[0].y;
      if (st.z.s > 1 || st.t.length > 1) return;
      if (Math.abs(dx) > 50 && Math.abs(dx) > Math.abs(dy)) step(dx < 0 ? 1 : -1);
      else if (dy > 80 && Math.abs(dy) > Math.abs(dx)) props.onClose();
      else if (!moved.current) {
        const now = Date.now();
        if (now - lastTap.current < 300) { toggleZoom(p.clientX, p.clientY); lastTap.current = 0; }
        else lastTap.current = now;
      }
    }
    // a mouse drag pans the zoomed picture
    function onMouseDown(e) {
      if (z.s === 1 || e.button !== 0) return;
      e.preventDefault();
      const x0 = e.clientX, y0 = e.clientY, start = { ...z };
      moved.current = false;
      const move = (m) => { moved.current = true; setZ({ ...start, x: start.x + m.clientX - x0, y: start.y + m.clientY - y0 }); };
      const up = () => {
        if (moved.current) quietUntil.current = Date.now() + 400;
        window.removeEventListener("mousemove", move); window.removeEventListener("mouseup", up);
      };
      window.addEventListener("mousemove", move);
      window.addEventListener("mouseup", up);
    }
    function onClick(e) {
      if (Date.now() < quietUntil.current) return;
      if (e.target.closest(".wt-v-nav")) return;
      if (e.target === img.current) {
        if (Date.now() - touchedAt.current < 800) return;            // a tap: double tap zooms, swipes step
        clearTimeout(clickTimer.current);
        if (e.detail > 1 || z.s > 1 || n < 2) return;                 // a double click's second click; zoomed
        clickTimer.current = setTimeout(() => step(1), 250);
        return;
      }
      props.onClose();                        // beside the picture, or the close button
    }

    return h("div", { className: "wt-viewer" + (z.s > 1 ? " wt-zoomed" : "") + (n < 2 ? " wt-single" : ""),
                      role: "dialog", "aria-label": "Pictures", onClick, onWheel,
                      onTouchStart, onTouchMove, onTouchEnd },
      h("div", { className: "wt-v-stage" },
        h("img", { ref: img, src: shots[i], alt: "", draggable: false, onMouseDown,
                   onDoubleClick: (e) => { clearTimeout(clickTimer.current); toggleZoom(e.clientX, e.clientY); },
                   style: { transform: `translate(${z.x}px, ${z.y}px) scale(${z.s})` } })),
      h("button", { className: "wt-v-nav wt-v-prev", "aria-label": "Previous", onClick: () => step(-1) }, "‹"),
      h("button", { className: "wt-v-nav wt-v-next", "aria-label": "Next", onClick: () => step(1) }, "›"),
      h("button", { className: "wt-v-close", "aria-label": "Close" }, "×"),
      h("div", { className: "wt-v-count" }, `${i + 1} / ${n}`));
  }

  // --- the detail panel

  function Detail(props) {
    const code = props.code;
    const [d, setD] = useState(null);
    const [err, setErr] = useState("");
    const [pick, setPick] = useState(null);
    const [busy, setBusy] = useState("");

    const rec = useRecovery(() => load());
    const load = useCallback(async () => {
      try {
        const x = await scout("/titles/" + encodeURIComponent(code));
        setD(x);
        setErr("");
        rec.ok();
      } catch (e) { if (!rec.fail(e)) setErr(e.message); }
    }, [code]);

    useEffect(() => { load(); }, [load]);
    useEffect(() => {                                   // follow a running trial
      if (!d || !d.trial || !RUNNING.includes(d.trial.status)) return undefined;
      const t = setTimeout(load, POLL_MS);
      return () => clearTimeout(t);
    }, [d, load]);
    const [shot, setShot] = useState(null);      // the viewer's first picture, or null when it is shut
    // jav-scout 0.151's subtitle state: loaded with the panel, again when the trial moves on, and every
    // 30 s while WhisperJAV has it queued or running; an older jav-scout (no such route) shows nothing
    const [subs, setSubs] = useState(null);
    const subsSeq = useRef(0);
    const loadSubs = useCallback(async () => {
      const mine = ++subsSeq.current;
      try {
        const r = await scout("/titles/" + encodeURIComponent(code) + "/subs");
        if (mine === subsSeq.current) setSubs(r);
      } catch (e) { /* no subtitle state: the section stays away */ }
    }, [code]);
    const trialKey = d && d.trial ? d.trial.status + "|" + (d.trial.scenes || []).join(",") : "none";
    useEffect(() => { if (d) loadSubs(); }, [trialKey, !!d]);
    useEffect(() => {
      const waiting = subs && ((subs.scenes || []).some((sc) => busyWork(sc.whisperjav) || sc.tagged) ||
                               (subs.elsewhere || []).some(busyWork));
      if (!waiting) return undefined;
      const t = setTimeout(loadSubs, SUBS_POLL_MS);
      return () => clearTimeout(t);
    }, [subs, loadSubs]);
    useEffect(() => {
      const onKey = (e) => { if (e.key === "Escape") props.onClose(); };
      window.addEventListener("keydown", onKey);
      return () => window.removeEventListener("keydown", onKey);
    }, []);

    async function act(what, path, method) {
      setBusy(what);
      try {
        const r = await scout(path, method || "POST");
        if (r && r.note) window.alert(r.note);
        await load();
        props.onChanged();
      } catch (e) { setErr(e.message); }
      setBusy("");
    }

    async function drop() {
      setBusy("drop");
      const yes = await confirmDrop(d && d.trial, code);
      setBusy("");
      if (yes) act("drop", `/trials/${encodeURIComponent(code)}/drop`);
    }

    let body;
    if (!d) {
      body = h("div", { className: "wt-pad" }, rec.down ? h(DownBanner, { down: rec.down, onRetry: load })
                                                : err ? h("div", { className: "alert alert-danger" }, err) : "Loading…");
    } else {
      const t = d.trial;
      // a trial's own source is the one marked (it can't change); otherwise the pick or the best
      const chosen = t && t.link != null && d.sources.some((s) => s.id === t.link) ? t.link
                     : pick || (d.sources[0] && d.sources[0].id);
      const meta = [d.release_date, d.runtime ? d.runtime + " min" : ""].filter(Boolean).join(" · ");
      // jav-scout 0.152: a name browses Available LTX by it (with the page's Browse); plain text without it
      const by = (kind, name, cls) => props.onBrowse
        ? h("button", { key: kind + name, className: "wt-by " + (cls || ""), title: "Browse " + kind + ": " + name,
                        onClick: () => props.onBrowse({ [kind]: name }) }, name)
        : h("span", { key: kind + name, className: cls || "" }, name);
      const join = (els) => els.reduce((acc, el, i) => (i ? acc.concat([", ", el]) : [el]), []);
      const sources = d.sources.map((s) => h("label", { key: s.id, className: "wt-source" + (s.id === chosen ? " wt-on" : "") },
        h("input", { type: "radio", name: "wt-src", checked: s.id === chosen, disabled: !!t,
                     onChange: () => setPick(s.id) }),
        h("span", { className: "wt-src-main" },
          [res(s.resolution), size(s.size), s.seeders != null ? s.seeders + " seeders" : "", "via " + s.via]
            .filter(Boolean).join(" · "),
          s.stream_rip ? h("span", { className: "wt-warn" }, " streaming rip") : null,
          s.no_seeders ? h("span", { className: "wt-warn" }, " no seeders") : null),
        h("span", { className: "wt-src-label" }, s.label || s.source,
          t && s.id === t.link ? h("span", { className: "wt-owned-inline" }, "this trial") : null)));

      const enc = encodeURIComponent(code);
      const src = d.sources.find((s) => s.id === chosen);
      // a torrent through PikPak, or (jav-scout 0.148) an Easynews post of whole videos; older jav-scout: via
      const canNow = !!src && (src.now !== undefined ? !!src.now : src.via === "PikPak");
      let trialBox;
      if (!t) {
        trialBox = h("div", null,
          h("div", { className: "wt-actions" },
            d.sources.length
              ? [h("button", { key: "now", className: "btn btn-primary", disabled: !!busy || !canNow,
                               title: canNow ? "Plays from " + (src.now || "PikPak") + ", without subtitles"
                                             : "This source can't play at once (a torrent or an Easynews video can)",
                               onClick: () => act("now", `/titles/${enc}/now?link=${chosen}`) },
                   busy === "now" ? "Starting…" : "Watch now"),
                 h("button", { key: "prep", className: "btn btn-secondary", disabled: !!busy,
                               onClick: () => act("prepare", `/titles/${enc}/prepare?link=${chosen}`) },
                   busy === "prepare" ? "Starting…" : "Prepare")]
              : h("span", { className: "text-muted" }, "No LTX source to prepare from.")),
          d.sources.length ? h("div", { className: "wt-hint" },
            "Watch now plays it in a minute or two (from PikPak, or from Easynews), without subtitles. Prepare fetches it to the NAS " +
            "for subtitles. Both add it to Stash, tagged " + TAG + ".") : null);
      } else {
        const scenes = t.scenes || [];
        const scene = scenes[0];
        const nowReady = t.mode === "now" && t.status === "ready";
        trialBox = h("div", null,
          h("div", { className: "wt-trial wt-" + t.status },
            h("strong", null, statusWord(t)), t.message ? " · " + t.message : ""),
          t.where ? h("div", { className: "wt-hint" }, cap(t.where) +
            (scenes.length > 1 ? ` · ${scenes.length} parts, each its own scene` : "")) : null,
          h("div", { className: "wt-actions" },
            t.status === "ready" && scene
              ? (scenes.length > 1
                  ? scenes.map((sc, i) => playLink(sc, "Play part " + (i + 1), i === 0, props.onClose))
                  : playLink(scene, "Play", true, props.onClose))
              : null,
            t.status === "failed" || t.status === "fetched"
              ? h("button", { className: "btn btn-secondary", disabled: !!busy,
                              onClick: () => act("retry", `/trials/${encodeURIComponent(code)}/retry`) },
                  busy === "retry" ? "Retrying…" : "Retry") : null,
            nowReady
              ? h("button", { className: "btn btn-secondary", disabled: !!busy,
                              title: t.via === "Easynews"
                                ? "Downloads it to the NAS (for subtitles); it keeps playing meanwhile and the scene stays"
                                : "Copies it to the NAS (for subtitles) and deletes it from PikPak; the scene stays",
                              onClick: () => act("prepare", `/titles/${enc}/prepare`) },
                  busy === "prepare" ? "Starting…" : "Prepare") : null,
            t.status === "ready" && !inLibrary(t)
              ? h("button", { className: "btn btn-success", disabled: !!busy,
                              title: nowReady ? "Prepares it on the NAS first, then: " + KEEP_HINT.toLowerCase() : KEEP_HINT,
                              onClick: () => act("keep", `/trials/${encodeURIComponent(code)}/keep`) },
                  busy === "keep" ? "Keeping…" : "Keep") : null,
            h("button", { className: "btn btn-danger", disabled: !!busy || t.status === "keeping", onClick: drop },
              busy === "drop" ? "Dropping…" : "Drop")));
      }

      body = h("div", null,
        d.cover ? h("img", { className: "wt-hero", src: d.cover, alt: "", title: "Show the pictures",
                             onClick: () => setShot(0) }) : null,
        h("div", { className: "wt-pad" },
          h("div", { className: "wt-dcode" }, d.code, d.owned ? h("span", { className: "wt-owned-inline" }, "In Stash") : null),
          h("h2", { className: "wt-dtitle" }, d.title || d.code),
          meta || d.studio || d.series ? h("div", { className: "text-muted" }, meta,
            d.studio ? [meta ? " · " : "", by("studio", d.studio)] : null,
            d.series ? [" · series ", by("series", d.series)] : null) : null,
          d.cast && d.cast.length ? h("div", { className: "wt-cast" }, join(d.cast.map((c) => by("cast", c)))) : null,
          h(DownBanner, { down: rec.down, onRetry: load }),
          err ? h("div", { className: "alert alert-danger" }, err) : null,
          trialBox,
          h(SubsBox, { subs }),
          d.sources.length ? h("div", { className: "wt-sources" },
            h("h4", null, `LTX sources (${d.sources.length})`), sources) : null,
          d.genres && d.genres.length ? h("div", { className: "wt-genres" },
            d.genres.map((g) => by("genre", g, "wt-genre"))) : null,
          d.description ? h("p", { className: "wt-desc" }, d.description) : null,
          (d.screenshots || []).length ? h("div", { className: "wt-shots" },
            d.screenshots.map((u, k) => h("button", { key: u, className: "wt-shot", "aria-label": "Picture " + (k + 1),
                                                       onClick: () => setShot(k + (d.cover ? 1 : 0)) },
              h("img", { src: u, loading: "lazy", alt: "" })))) : null,
          d.meta !== "ok" ? h("p", { className: "text-muted wt-small" },
            "No javinizer metadata yet: a Lookup in jav-scout fills it in.") : null));
    }

    return h("div", { className: "wt-overlay", onClick: (e) => { if (e.target === e.currentTarget) props.onClose(); } },
      h("div", { className: "wt-panel", role: "dialog", "aria-label": code },
        h("button", { className: "wt-close", onClick: props.onClose, "aria-label": "Close" }, "×"),
        body),
      shot !== null && d ? h(Viewer, { shots: [d.cover, ...(d.screenshots || [])].filter(Boolean), start: shot,
                                        onClose: () => setShot(null) }) : null);
  }

  // --- the page

  // --- Browse (jav-scout 0.152): a row filtered and sorted, in pages. The search is a browse too
  // (Available LTX, yours shown). The state lives in the page's address (/watch?browse=available&cast=…),
  // so Back and Forward step through it and a view can be bookmarked.

  const ROW_NAMES = { available: "Available LTX", want: "Want LTX", ready: "Ready to watch", preparing: "Preparing" };
  const SORT_NAMES = { posted: "Newest post", released: "Release date", rating: "Rating", title: "Title",
                       size: "Size", height: "Resolution", runtime: "Runtime", code: "ID" };
  const ASC_FIRST = ["title", "code"];                       // sorts that read best A to Z
  const FACETS = [["cast", "Cast"], ["studio", "Studio"], ["genre", "Genre"], ["series", "Series"]];
  const HEIGHTS = [[0, "Any picture"], [720, "720p and up"], [1080, "1080p and up"], [2160, "4K"]];
  const OWNED_NAMES = { hide: "Not yours", all: "Yours too", only: "Only yours" };
  const BROWSE_KEYS = ["sort", "dir", "owned", "cast", "studio", "genre", "series", "min_height", "no_rips"];

  function defaultOwned(row) { return row === "available" ? "hide" : "all"; }
  function browseFromUrl() {
    const u = new URLSearchParams(window.location.search);
    if (!u.get("browse") || !ROW_NAMES[u.get("browse")]) return null;
    const b = { row: u.get("browse") };
    for (const k of BROWSE_KEYS) if (u.get(k)) b[k] = u.get(k);
    return b;
  }
  function browseToUrl(b, q) {
    const u = new URLSearchParams();
    if (b) {
      u.set("browse", b.row);
      for (const k of BROWSE_KEYS) if (b[k]) u.set(k, b[k]);
    }
    if (q && q.trim()) u.set("q", q.trim());
    const s = u.toString();
    return window.location.pathname + (s ? "?" + s : "");
  }
  // the row request for a browse and/or a search term: "<row>?<params>", or null for the plain rows
  function queryKey(b, q) {
    const term = (q || "").trim();
    if (!b && !term) return null;
    const row = b ? b.row : "available";
    const u = new URLSearchParams();
    u.set("owned", b ? (b.owned || defaultOwned(row)) : "all");
    if (term) u.set("q", term);
    if (b) for (const k of BROWSE_KEYS) if (k !== "owned" && b[k]) u.set(k, b[k]);
    return row + "?" + u.toString();
  }
  function facetKey(b, q) {               // the filter lists depend on everything but sorting
    const k = queryKey(b, q);
    if (!k) return null;
    const [row, qs] = k.split("?");
    const u = new URLSearchParams(qs);
    u.delete("sort"); u.delete("dir");
    return row + "?" + u.toString();
  }

  // one filter list: a text box with the row's names (and counts) to pick from; Enter or a pick applies it
  function FacetInput(props) {
    const [v, setV] = useState("");
    const id = "wt-f-" + props.name;
    const opts = props.options || [];
    function apply(val) {
      const t = (val || "").trim();
      if (!t) return;
      const hit = opts.find((o) => o.name.toLowerCase() === t.toLowerCase());
      props.onPick(hit ? hit.name : t);
      setV("");
    }
    return h("span", { className: "wt-facet" },
      h("input", { className: "form-control form-control-sm", list: id, value: v, placeholder: props.label + "…",
                   "aria-label": props.label,
                   onChange: (e) => {
                     setV(e.target.value);
                     // a pick from the list (not typing) applies at once
                     if (opts.some((o) => o.name === e.target.value) && (e.nativeEvent.inputType === undefined ||
                         e.nativeEvent.inputType === "insertReplacementText")) apply(e.target.value);
                   },
                   onKeyDown: (e) => { if (e.key === "Enter") apply(v); } }),
      h("datalist", { id }, opts.map((o) => h("option", { key: o.name, value: o.name, label: `${o.count}` }))));
  }

  function BrowseBar(props) {
    const b = props.browse;
    const set = (patch) => props.onChange({ ...b, ...patch });
    const chips = FACETS.filter(([k]) => b[k]).map(([k, label]) =>
      h("span", { key: k, className: "wt-chip" }, label + ": " + b[k],
        h("button", { className: "wt-chip-x", "aria-label": "Remove " + label, onClick: () => set({ [k]: "" }) }, "×")));
    const sort = b.sort || "posted";
    const dir = b.dir || (ASC_FIRST.includes(sort) ? "asc" : "desc");
    return h("div", { className: "wt-browse" },
      h("div", { className: "wt-browse-line" },
        h("select", { className: "form-control form-control-sm", value: b.row, "aria-label": "Row",
                      onChange: (e) => props.onChange({ ...b, row: e.target.value, owned: "" }) },
          Object.entries(ROW_NAMES).map(([k, n]) => h("option", { key: k, value: k }, n))),
        h("select", { className: "form-control form-control-sm", value: sort, "aria-label": "Sort by",
                      onChange: (e) => set({ sort: e.target.value === "posted" ? "" : e.target.value, dir: "" }) },
          Object.entries(SORT_NAMES).map(([k, n]) => h("option", { key: k, value: k }, n))),
        h("button", { className: "btn btn-sm btn-secondary wt-dir", title: dir === "asc" ? "Ascending" : "Descending",
                      "aria-label": dir === "asc" ? "Ascending, press for descending" : "Descending, press for ascending",
                      onClick: () => set({ dir: dir === "asc" ? "desc" : "asc" }) }, dir === "asc" ? "↑" : "↓"),
        h("select", { className: "form-control form-control-sm", value: String(b.min_height || 0), "aria-label": "Picture",
                      onChange: (e) => set({ min_height: e.target.value === "0" ? "" : e.target.value }) },
          HEIGHTS.map(([v, n]) => h("option", { key: v, value: String(v) }, n))),
        h("select", { className: "form-control form-control-sm", value: b.owned || defaultOwned(b.row), "aria-label": "In Stash",
                      onChange: (e) => set({ owned: e.target.value === defaultOwned(b.row) ? "" : e.target.value }) },
          Object.entries(OWNED_NAMES).map(([k, n]) => h("option", { key: k, value: k }, n))),
        h("label", { className: "wt-check" },
          h("input", { type: "checkbox", checked: !!b.no_rips, onChange: (e) => set({ no_rips: e.target.checked ? "1" : "" }) }),
          " No streaming rips"),
        h("span", { className: "wt-browse-end" },
          props.total != null ? h("span", { className: "text-muted wt-small" }, props.total + " found") : null,
          h("button", { className: "btn btn-sm btn-link", onClick: () => props.onChange({ row: b.row }) }, "Clear"),
          h("button", { className: "btn btn-sm btn-secondary", onClick: props.onClose }, "Close"))),
      h("div", { className: "wt-browse-line" },
        FACETS.map(([k, label]) => h(FacetInput, { key: k, name: k, label, options: (props.facets || {})[k],
                                                    onPick: (v) => set({ [k]: v }) })),
        chips));
  }

  function WatchPage() {
    const [rows, setRows] = useState(null);
    const [err, setErr] = useState("");
    const [open, setOpen] = useState(null);
    const [q, setQ] = useState(() => new URLSearchParams(window.location.search).get("q") || "");
    const [browse, setBrowse] = useState(browseFromUrl);
    const browseRef = useRef(browse);
    browseRef.current = browse;
    const [facets, setFacets] = useState(null);
    // the search or browse shown: { key, q, items, page, more, total } for the query shown, or null;
    // `searching` while a page loads
    const [found, setFound] = useState(null);
    const [searching, setSearching] = useState(false);
    // poster width, kept per browser (as jav-scout's thumbnail slider); a phone starts smaller
    const [poster, setPoster] = useState(() => {
      try { const v = +localStorage.getItem("watch-poster-size"); if (v) return v; } catch (e) { /* private mode */ }
      return window.matchMedia("(max-width: 576px)").matches ? 118 : 150;
    });
    function sizeTo(v) {
      const px = Math.min(POSTER_MAX, Math.max(POSTER_MIN, Math.round(v)));
      setPoster(px);
      try { localStorage.setItem("watch-poster-size", String(px)); } catch (e) { /* private mode */ }
    }
    useEffect(() => {                         // − and + keys, as in jav-scout, unless typing or a panel is open
      const onKey = (e) => {
        if (e.target.closest && e.target.closest("input, select, textarea") || e.ctrlKey || e.metaKey) return;
        if (document.querySelector(".wt-overlay")) return;
        const d = { "-": -1, "_": -1, "+": 1, "=": 1 }[e.key];
        if (d) sizeTo(posterRef.current + d * 20);
      };
      window.addEventListener("keydown", onKey);
      return () => window.removeEventListener("keydown", onKey);
    }, []);
    const posterRef = useRef(poster);
    posterRef.current = poster;
    const timer = useRef(null);
    const seq = useRef(0);                    // every search request's number: only the latest one's answer shows
    const foundRef = useRef(null);
    foundRef.current = found;
    const inFlight = useRef(false);           // a search page loading: a timed refresh waits for the next turn

    const rec = useRecovery(() => refreshRef.current());
    // an error from the rows, a grid or the search: a connection failure is retried (the whole page,
    // so the grids and the search catch up too), anything else is shown
    const onError = useCallback((e) => {
      if (!rec.fail(e)) setErr(e && e.message ? e.message : String(e));
    }, []);
    const load = useCallback(async () => {
      try {
        const d = await scout("/rows?limit=30");
        setRows(d.rows);
        setErr("");
        rec.ok();
      } catch (e) { onError(e); }
    }, []);

    const SEARCH_PER = 48;
    // `key` is queryKey()'s "<row>?<params>"
    function searchPage(key, page) {
      return scout(`/rows/${key}&per=${SEARCH_PER}&page=${page}`);
    }
    // pages 1..`upto` of `key` again, as one list (a refresh keeps what has been paged in);
    // a card that moved between pages meanwhile shows once
    async function fetchPages(key, upto) {
      let items = [], more = false, total = null;
      for (let p = 1; p <= upto; p++) {
        const d = await searchPage(key, p);
        if (p === 1) total = d.total;
        items = items.concat(d.items);
        more = d.more;
        if (!more) break;
      }
      const seen = new Set();
      return { items: items.filter((i) => !seen.has(i.code) && seen.add(i.code)), more, total };
    }
    async function runSearch(key, upto, append) {
      const mine = ++seq.current;
      inFlight.current = true;
      setSearching(true);
      try {
        const cur = foundRef.current;
        let next;
        if (append && cur && cur.key === key) {
          const d = await searchPage(key, upto);
          const have = new Set(cur.items.map((i) => i.code));
          next = { ...cur, page: upto, more: d.more, items: cur.items.concat(d.items.filter((i) => !have.has(i.code))) };
        } else {
          const d = await fetchPages(key, upto);
          next = { key, page: upto, more: d.more, items: d.items, total: d.total };
        }
        if (mine !== seq.current) return;     // typed on, or cleared, while this was on its way: stale
        setFound(next);
        setErr("");
      } catch (e) {
        if (mine === seq.current) onError(e);
      } finally {
        if (mine === seq.current) { setSearching(false); inFlight.current = false; }
      }
    }
    // show the query for `b` and `term`: at once (a filter picked), or after a pause (typing)
    function show(b, term, wait) {
      clearTimeout(timer.current);
      const key = queryKey(b, term);
      if (!key) { seq.current++; inFlight.current = false; setFound(null); setSearching(false); return; }
      const cur = foundRef.current;
      if (cur && cur.key !== key) setFound({ ...cur, stale: true });   // dimmed until the new answer
      if (wait) timer.current = setTimeout(() => runSearch(key, 1, false), 350);
      else runSearch(key, 1, false);
    }
    function search(v) {
      setQ(v);
      window.history.replaceState(window.history.state, "", browseToUrl(browseRef.current, v));
      show(browseRef.current, v, true);
    }
    // a new browse: a step in the page's history (Back returns to the last one)
    function browseTo(b) {
      const clean = b ? Object.fromEntries(Object.entries(b).filter(([, v]) => v)) : null;
      setBrowse(clean);
      window.history.pushState(window.history.state, "", browseToUrl(clean, q));
      show(clean, q, false);
    }
    useEffect(() => {                         // Back / Forward: the browse and search in the address
      const onPop = () => {
        if (window.location.pathname !== ROUTE) return;
        const b = browseFromUrl();
        const term = new URLSearchParams(window.location.search).get("q") || "";
        setBrowse(b); setQ(term);
        browseRef.current = b;
        show(b, term, false);
      };
      window.addEventListener("popstate", onPop);
      return () => window.removeEventListener("popstate", onPop);
    }, []);
    useEffect(() => { if (queryKey(browse, q)) show(browse, q, false); }, []);   // a bookmarked view
    // the filter lists for the browse shown (not for sorting); latest answer only
    const facetSeq = useRef(0);
    const fkey = browse ? facetKey(browse, q) : null;
    useEffect(() => {
      if (!fkey) { setFacets(null); return undefined; }
      const mine = ++facetSeq.current;
      const t = setTimeout(async () => {
        try {
          const [row, qs] = fkey.split("?");
          const f = await scout(`/facets/${row}?${qs}`);
          if (mine === facetSeq.current) setFacets(f);
        } catch (e) { /* an older jav-scout, or away: no lists */ }
      }, 250);
      return () => clearTimeout(t);
    }, [fkey]);
    // the rows and the search shown, both fresh (after an action, on Refresh, while a trial runs)
    const [tick, setTick] = useState(0);      // every refresh: open See all grids reload their pages too
    const refresh = useCallback(() => {
      load();
      setTick((k) => k + 1);
      const cur = foundRef.current;
      if (cur && !cur.stale && !inFlight.current) runSearch(cur.key, cur.page, false);
    }, [load]);
    const refreshRef = useRef(refresh);
    refreshRef.current = refresh;

    useEffect(() => { load(); }, [load]);
    useEffect(() => () => { clearTimeout(timer.current); seq.current++; }, []);
    useEffect(() => {                         // refresh while a trial is on its way, in the rows or the search
      if (!((rows || []).some((r) => running(r.items)) || (found && running(found.items)))) return undefined;
      const t = setTimeout(refresh, POLL_MS);
      return () => clearTimeout(t);
    }, [rows, found, refresh]);

    const term = q.trim();
    const count = found ? (found.total != null ? found.total : found.items.length + (found.more ? "+" : "")) : 0;
    const title = !found ? "" : browse
      ? ROW_NAMES[browse.row] + (term ? ` matching “${term}”` : "") +
        FACETS.filter(([k]) => browse[k]).map(([k]) => " · " + browse[k]).join("")
      : `Found for “${term}”`;
    const row = found ? { key: "search", title: title + (found.items.length ? ` (${count})` : ""),
                          items: found.items, more: false } : null;
    const shown = row ? [row] : (rows || []);
    return h("div", { className: "wt-page", style: { "--wt-poster": poster + "px" } },
      h("div", { className: "wt-top" },
        h("h1", null, "Watch"),
        h("input", { className: "form-control wt-search", type: "search", placeholder: "Search ID, title, cast…",
                     value: q, onChange: (e) => search(e.target.value) }),
        h("label", { className: "wt-zoom", title: "Poster size (− and + keys)" },
          h("span", { "aria-hidden": true }, "▫"),
          h("input", { type: "range", min: POSTER_MIN, max: POSTER_MAX, step: 10, value: poster,
                       "aria-label": "Poster size", onChange: (e) => sizeTo(+e.target.value) }),
          h("span", { "aria-hidden": true, className: "wt-zoom-big" }, "▢")),
        h("button", { className: "btn " + (browse ? "btn-primary" : "btn-secondary"), "aria-pressed": !!browse,
                      onClick: () => browseTo(browse ? null : { row: "available" }) }, "Browse"),
        h("button", { className: "btn btn-secondary", onClick: refresh }, "Refresh")),
      browse ? h(BrowseBar, { browse, facets, total: found && !found.stale ? found.total : null,
                              onChange: browseTo, onClose: () => browseTo(null) }) : null,
      h(DownBanner, { down: rec.down, onRetry: refresh }),
      err ? h("div", { className: "alert alert-danger" }, err) : null,
      !rows && !err && !rec.down ? h("div", { className: "wt-pad" }, "Loading…") : null,
      searching && (!found || found.stale) ? h("div", { className: "text-muted wt-pad" }, "Searching…") : null,
      found && !found.stale && !found.items.length ? h("div", { className: "text-muted wt-pad" },
        browse ? "Nothing in " + ROW_NAMES[browse.row] + " matches these filters."
               : "Nothing with an LTX copy matches. jav-scout knows only what its feeds and lookups found.") : null,
      h("div", { className: found && found.stale ? "wt-stale" : "" },
        shown.map((r) => h(Row, { key: r.key, row: r, tick: r.key === "search" ? 0 : tick,
                                  onOpen: setOpen, onError }))),
      found && !found.stale && found.more ? h("div", { className: "wt-more" },
        h("button", { className: "btn btn-secondary", disabled: searching,
                      onClick: () => runSearch(found.key, found.page + 1, true) },
          searching ? "Loading…" : "More")) : null,
      open ? h(Detail, { code: open, onClose: () => setOpen(null), onChanged: refresh,
                         onBrowse: (f) => { setOpen(null); browseTo({ row: "available", owned: "all", ...f }); } }) : null);
  }

  api.register.route(ROUTE, WatchPage);

  // --- the menu link: a copy of Stash's own Scenes link, pointed here

  function addNavLink() {
    if (document.querySelector("[data-watch-nav]")) return;
    const scenes = document.querySelector('nav .navbar-nav [data-rb-event-key="/scenes"]');
    if (!scenes) return;
    const link = scenes.cloneNode(true);
    link.setAttribute("data-rb-event-key", ROUTE);
    link.setAttribute("data-watch-nav", "1");
    link.classList.remove("active");
    const a = link.querySelector("a") || link;
    a.setAttribute("href", ROUTE);
    a.classList.remove("active");
    const svg = a.querySelector("svg");
    if (svg) {
      svg.setAttribute("viewBox", "0 0 512 512");
      svg.innerHTML = '<path fill="currentColor" d="M64 64C28.7 64 0 92.7 0 128v256c0 35.3 28.7 64 64 64h384c35.3 0 64-28.7 64-64V128c0-35.3-28.7-64-64-64H64zm136 112l144 80-144 80V176z"/>';
    }
    const label = a.querySelector("span") || a;
    label.textContent = "Watch";
    a.addEventListener("click", (e) => {
      if (e.metaKey || e.ctrlKey || e.shiftKey || e.button !== 0) return;
      e.preventDefault();
      go(ROUTE);
    });
    scenes.parentNode.insertBefore(link, scenes.nextSibling);
  }
  new MutationObserver(() => { try { addNavLink(); } catch (e) { /* keep Stash working */ } })
    .observe(document.body, { childList: true, subtree: true });

  // --- on a trial's scene page: a strip saying so, with Drop and a link back

  // one look per scene: {id, trial (or null), on (it is a trial's scene)}; the
  // player changes the page all the time, so the strip is put back from this
  let seen = null;

  async function lookUp(id) {
    let tags = [];
    try {
      const d = await gql("query($id: ID!) { findScene(id: $id) { tags { name } } }", { id });
      tags = d.findScene ? d.findScene.tags.map((t) => t.name) : [];
    } catch (e) { return { id, on: false, trial: null }; }
    if (!tags.includes(TAG)) return { id, on: false, trial: null };
    let trial = null, away = false, subs = null;
    try {
      const d = await scout("/trials");
      trial = d.trials.find((t) => (t.scenes || []).includes(id)) || null;
    } catch (e) { away = !!e.offline; /* the strip says what it can, and tries again (retryStrip) */ }
    if (trial) {
      try { subs = await scout("/titles/" + encodeURIComponent(trial.code) + "/subs"); } catch (e) { /* older jav-scout */ }
    }
    return { id, on: true, trial, away, subs };
  }

  function putStrip(info) {
    const host = document.querySelector(".scene-tabs, .scene-details, .detail-header");
    if (!host || document.querySelector(".wt-scene-strip")) return;
    const trial = info.trial;
    const strip = document.createElement("div");
    strip.className = "wt-scene-strip";
    strip.dataset.scene = info.id;
    const text = document.createElement("span");
    text.innerHTML = "<strong>Watch trial</strong>";
    const parts = trial && (trial.scenes || []).length > 1
      ? ` · part ${trial.scenes.indexOf(String(info.id)) + 1} of ${trial.scenes.length}` : "";
    const from = trial && trial.where ? " · " + trial.where
                 : trial && trial.mode === "now" ? " · playing from " + (trial.via || "PikPak") : "";
    if (info.away) text.appendChild(document.createTextNode(" · jav-scout unreachable, trying again…"));
    const subsLine = subsSummary(info.subs && { ...info.subs,
      scenes: (info.subs.scenes || []).filter((sc) => sc.id === String(info.id)) });
    text.appendChild(document.createTextNode((trial ? " · " + trial.code : "") + parts + from +
      (trial && trial.mode === "now" && (!trial.where || /^streaming/.test(trial.where)) ? ", no subtitles" : "") +
      (inLibrary(trial) ? " · this scene is in your library; Drop takes only the trial's copy off it"
                        : " · not in your library yet") + (subsLine ? " · " + subsLine : "")));
    strip.appendChild(text);
    const back = document.createElement("button");
    back.className = "btn btn-sm btn-secondary";
    back.textContent = "Back to Watch";
    back.onclick = () => go(ROUTE);
    strip.appendChild(back);
    if (trial && trial.status === "ready" && !inLibrary(trial)) {
      const keep = document.createElement("button");
      keep.className = "btn btn-sm btn-success";
      keep.textContent = "Keep";
      keep.title = KEEP_HINT;
      keep.onclick = async () => {
        keep.disabled = true;
        try {
          const r = await scout(`/trials/${encodeURIComponent(trial.code)}/keep`, "POST");
          keep.textContent = r.mode === "now" ? "Preparing, then keeping…" : "Keeping…";
          seen = null;
        } catch (e) { window.alert(e.message); keep.disabled = false; }
      };
      strip.appendChild(keep);
    }
    if (trial && trial.status !== "keeping") {
      const drop = document.createElement("button");
      drop.className = "btn btn-sm btn-danger";
      drop.textContent = "Drop";
      drop.onclick = async () => {
        drop.disabled = true;
        if (!(await confirmDrop(trial, trial.code, info.id))) { drop.disabled = false; return; }
        try {
          const r = await scout(`/trials/${encodeURIComponent(trial.code)}/drop`, "POST");
          if (r.note) window.alert(r.note);
          seen = null;
          go(ROUTE);
        } catch (e) { window.alert(e.message); drop.disabled = false; }
      };
      strip.appendChild(drop);
    }
    host.insertBefore(strip, host.firstChild);
  }

  let looking = null;
  async function sceneStrip() {
    const m = window.location.pathname.match(/^\/scenes\/(\d+)/);
    const old = document.querySelector(".wt-scene-strip");
    if (!m) { if (old) old.remove(); return; }
    const id = m[1];
    if (old && old.dataset.scene !== id) old.remove();
    if (!seen || seen.id !== id) {
      if (looking === id) return;
      looking = id;
      try { seen = await lookUp(id); } finally { looking = null; }
    }
    if (seen.on && seen.id === id && window.location.pathname.indexOf("/scenes/" + id) === 0) putStrip(seen);
    if (seen.id === id && seen.away) retryStrip(id);
    else if (seen.id === id) stripRetry.attempt = 0;
  }
  // a trial's scene looked up while jav-scout was away: look again, backing off, or at once when the
  // browser is back online or the tab is shown again; the strip is redrawn with its buttons
  const stripRetry = { timer: null, attempt: 0 };
  function retryStrip(id) {
    clearTimeout(stripRetry.timer);
    const ms = RETRY_MS[Math.min(stripRetry.attempt++, RETRY_MS.length - 1)];
    stripRetry.timer = setTimeout(() => stripAgain(id), ms);
  }
  function stripAgain(id) {
    clearTimeout(stripRetry.timer);
    if (!seen || seen.id !== id || !seen.away) return;
    seen = null;
    const old = document.querySelector(".wt-scene-strip");
    if (old) old.remove();
    sceneStrip().catch(() => {});
  }
  function stripNow() {
    if (seen && seen.away && document.visibilityState !== "hidden") stripAgain(seen.id);
  }
  window.addEventListener("online", stripNow);
  document.addEventListener("visibilitychange", stripNow);
  let stripTimer = null;
  function scheduleStrip() {
    clearTimeout(stripTimer);
    stripTimer = setTimeout(() => { sceneStrip().catch(() => {}); }, 300);
  }
  if (api.Event && api.Event.addEventListener) api.Event.addEventListener("stash:location", scheduleStrip);
  new MutationObserver(() => {
    const m = window.location.pathname.match(/^\/scenes\/(\d+)/);
    if (!m) return;
    // a new scene, or the strip of a trial's scene lost to a re-render: nothing is asked again
    if (!seen || seen.id !== m[1] || (seen.on && !document.querySelector(".wt-scene-strip"))) scheduleStrip();
  }).observe(document.body, { childList: true, subtree: true });

  readSettings();
})();
