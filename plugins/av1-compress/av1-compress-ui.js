// av1-compress-ui.js -- puts a link to av1-worker's queue page
// (<Worker URL>/queue) under the "Worker URL" setting on Settings > Plugins.
// Stash's plugin settings cannot hold a link, so the browser adds it.
(function () {
  "use strict";
  const PLUGIN_ID = "av1-compress";
  const SETTING_HEADING = "Worker URL";
  const LINK_CLASS = "av1-compress-queue-link";
  const DEFAULT_URL = "http://192.168.11.92:8795";
  let url = "";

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

  const observer = new MutationObserver(() => placeLink());
  loadUrl().then(() => {
    placeLink();
    observer.observe(document.body, { childList: true, subtree: true });
  });
})();
