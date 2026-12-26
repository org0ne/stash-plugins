// av1-compress-ui.js -- puts a link to av1-worker's queue page
// (<Worker URL>/queue) under the "Worker URL" setting on Settings > Plugins
// (Stash's plugin settings cannot hold a link, so the browser adds it), and,
// while scenes are tagged "AV1: needs review", an "AV1 review N" notice in the
// navbar that opens the queue page, where Keep AV1 / Keep original decide them.
(function () {
  "use strict";
  const PLUGIN_ID = "av1-compress";
  const SETTING_HEADING = "Worker URL";
  const LINK_CLASS = "av1-compress-queue-link";
  const DEFAULT_URL = "http://192.168.11.92:8795";
  const REVIEW_TAG = "AV1: needs review";
  const NOTICE_ID = "av1-compress-review";
  const REVIEW_POLL_MS = 5 * 60 * 1000;
  let url = "";
  let reviewCount = 0;

  async function gql(query, variables) {
    const resp = await fetch("/graphql", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      credentials: "include",
      body: JSON.stringify({ query, variables: variables || {} }),
    });
    return (await resp.json()).data || {};
  }

  // Scenes waiting for a decision, counted in Stash (same origin, no call to the worker).
  async function loadReviews() {
    try {
      const tags = (await gql("query($n:String!){findTags(tag_filter:{name:{value:$n,modifier:EQUALS}}){tags{id}}}",
                              { n: REVIEW_TAG })).findTags;
      const id = tags && tags.tags.length ? tags.tags[0].id : null;
      reviewCount = id ? (await gql("query($t:[ID!]){findScenes(scene_filter:{tags:{value:$t,modifier:INCLUDES}}," +
                                     "filter:{per_page:0}){count}}", { t: [id] })).findScenes.count : 0;
    } catch (err) {
      reviewCount = 0;
    }
    placeNotice();
  }

  function placeNotice() {
    let el = document.getElementById(NOTICE_ID);
    if (!reviewCount || !url) {
      if (el) el.remove();
      return;
    }
    const host = document.querySelector("nav .navbar-buttons");
    if (!el) {
      el = document.createElement("a");
      el.id = NOTICE_ID;
      el.target = "_blank";
      el.rel = "noopener";
      el.title = "AV1 encodes that narrowly missed the verify VMAF: open the queue page to keep the AV1 file or the original";
      el.style.cssText = "display:inline-flex;align-items:center;gap:6px;margin:0 8px;padding:3px 10px;" +
        "border-radius:999px;background:#ffb86c;color:#1e1f29;font-weight:600;font-size:13px;" +
        "text-decoration:none;white-space:nowrap;";
    }
    if (host && el.parentNode !== host) {
      el.style.position = "";
      host.insertBefore(el, host.firstChild);
    } else if (!host && !el.parentNode) {
      el.style.position = "fixed";        // no navbar (narrow layout): bottom-right corner
      el.style.right = "12px";
      el.style.bottom = "12px";
      el.style.zIndex = "1050";
      document.body.appendChild(el);
    }
    el.href = "https://av1.noisekitchen.net/queue";
    el.textContent = "AV1 review " + reviewCount;
  }

  async function loadUrl() {
    try {
      const resp = await fetch("/graphql", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        credentials: "include",
        body: JSON.stringify({ query: "{ configuration { plugins } }" }),
      });
      const json = await resp.json();
      const mine = (json.data && json.data.configuration.plugins || {})[PLUGIN_ID] || {};
      url = String(mine.workerUrl || "").trim().replace(/\/+$/, "") || DEFAULT_URL;
    } catch (err) {
      url = DEFAULT_URL;
    }
  }

  function placeLink() {
    if (!url || !window.location.pathname.startsWith("/settings")) return;
    for (const h3 of document.querySelectorAll(".plugin-settings .setting h3")) {
      if ((h3.textContent || "").trim() !== SETTING_HEADING) continue;
      const setting = h3.closest(".setting");
      // "Worker URL" could be another plugin's setting too: only ours mentions av1-worker
      const sub = setting && setting.querySelector(".sub-heading");
      if (!sub || !/av1-worker/.test(sub.textContent) || sub.querySelector("." + LINK_CLASS)) continue;
      const line = document.createElement("div");
      line.className = LINK_CLASS;
      line.style.marginTop = "6px";
      const a = document.createElement("a");
      a.href = url + "/queue";
      a.target = "_blank";
      a.rel = "noopener";
      a.textContent = "Open the AV1 queue";
      line.appendChild(a);
      line.appendChild(document.createTextNode("  (" + url + "/queue)"));
      sub.appendChild(line);
    }
  }

  const observer = new MutationObserver(() => {
    placeLink();
    if (reviewCount && !document.getElementById(NOTICE_ID)) placeNotice();   // the navbar re-rendered
  });
  loadUrl().then(() => {
    placeLink();
    loadReviews();
    setInterval(() => { if (!document.hidden) loadReviews(); }, REVIEW_POLL_MS);
    document.addEventListener("visibilitychange", () => { if (!document.hidden) loadReviews(); });
    observer.observe(document.body, { childList: true, subtree: true });
  });
})();
