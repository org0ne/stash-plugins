// Color Cast — library picker on Settings › Plugins.
//
// Stash renders the "Libraries" setting as a free-text row (id
// plugin-color-cast-libraries). It is hidden and a row is inserted after it
// with one line per Stash library: a checkbox (saved into the setting at
// once, paths joined by newlines) and a Scan button that queues "Scan New
// Scenes" for that library alone. PikPak libraries are shown but cannot be
// ticked or scanned: every read there is billed.
(function () {
  'use strict';

  const PLUGIN_ID = 'color-cast';
  const KEY = 'libraries';
  const PIKPAK = ['/mnt/pikpak/'];

  async function gql(query, variables) {
    const res = await fetch('/graphql', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ query, variables }),
    });
    const json = await res.json();
    if (json.errors) throw new Error(json.errors.map(e => e.message).join('; '));
    return json.data;
  }

  const norm = p => String(p || '').trim().replace(/^\/+/, '/').replace(/\/+$/, '') + '/';
  const isPikPak = p => PIKPAK.some(r => norm(p).startsWith(r));

  function parse(raw) {
    const text = String(raw || '');
    const parts = /[\n;]/.test(text) ? text.split(/[\n;]/) : text.split(',');
    return parts.map(s => s.trim()).filter(Boolean).map(norm);
  }

  async function readSettings() {
    const data = await gql('{ configuration { plugins general { stashes { path } } } }');
    return {
      cfg: (data.configuration.plugins || {})[PLUGIN_ID] || {},
      libraries: (data.configuration.general.stashes || []).map(s => norm(s.path)),
    };
  }

  // configurePlugin replaces the plugin's whole settings map, so merge.
  async function writeSetting(value) {
    const { cfg } = await readSettings();
    await gql('mutation($id: ID!, $input: Map!) { configurePlugin(plugin_id: $id, input: $input) }',
      { id: PLUGIN_ID, input: Object.assign({}, cfg, { [KEY]: value }) });
  }

  async function scan(library) {
    await gql('mutation($p: ID!, $t: String, $d: String, $a: Map) { runPluginTask(plugin_id: $p, task_name: $t, description: $d, args_map: $a) }',
      { p: PLUGIN_ID, t: 'Scan New Scenes', d: 'Color cast: ' + library, a: { mode: 'new', library } });
  }

  function el(tag, cls, text) {
    const e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text != null) e.textContent = text;
    return e;
  }

  function buildRow() {
    const row = el('div', 'setting cc-libraries');
    const text = el('div');
    text.append(el('h3', null, 'Libraries'),
      el('div', 'sub-heading', 'Tick the libraries the tasks scan (none ticked = all). Scan measures one library now; already measured scenes are skipped. PikPak is never read.'));
    const list = el('div', 'cc-lib-list');
    const status = el('div', 'sub-heading');
    status.setAttribute('aria-live', 'polite');
    row.append(text, list);
    row.append(status);

    readSettings().then(({ cfg, libraries }) => {
      let ticked = parse(cfg[KEY]);
      for (const lib of libraries) {
        const pik = isPikPak(lib);
        const line = el('div', 'cc-lib' + (pik ? ' cc-lib--off' : ''));
        const label = el('label');
        const box = document.createElement('input');
        box.type = 'checkbox';
        box.checked = !pik && ticked.includes(lib);
        box.disabled = pik;
        label.append(box, el('span', null, ' ' + lib + (pik ? ' (PikPak: skipped)' : '')));
        const btn = el('button', 'btn btn-secondary btn-sm', 'Scan');
        btn.type = 'button';
        btn.disabled = pik;
        btn.addEventListener('click', () => {
          btn.disabled = true;
          scan(lib)
            .then(() => { status.textContent = 'Queued a scan of ' + lib + ' (see Settings › Tasks / the job queue).'; })
            .catch(e => { status.textContent = 'Could not queue the scan: ' + e.message; })
            .finally(() => { setTimeout(() => { btn.disabled = false; }, 2000); });
        });
        box.addEventListener('change', () => {
          ticked = box.checked ? ticked.concat([lib]) : ticked.filter(p => p !== lib);
          status.textContent = 'Saving…';
          writeSetting(ticked.join('\n'))
            .then(() => { status.textContent = 'Saved'; })
            .catch(e => { box.checked = !box.checked; status.textContent = 'Could not save: ' + e.message; });
        });
        line.append(label, btn);
        list.append(line);
      }
      const stray = ticked.filter(p => !libraries.includes(p));
      if (stray.length) {
        list.append(el('div', 'sub-heading', 'Also set, but not a Stash library: ' + stray.join(', ')));
      }
    }).catch(e => { status.textContent = 'Could not read the libraries: ' + e.message; });
    return row;
  }

  function enhance() {
    if (!location.pathname.startsWith('/settings')) return;
    const native = document.getElementById('plugin-' + PLUGIN_ID + '-' + KEY);
    if (!native || native.dataset.ccReplaced) return;
    native.dataset.ccReplaced = '1';
    native.style.display = 'none';
    native.after(buildRow());
  }

  new MutationObserver(enhance).observe(document.body, { childList: true, subtree: true });
  enhance();
})();
