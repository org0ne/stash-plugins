// Watermark Detector — scene-card badge.
//
// Draws a small badge on the thumbnail of every scene that carries one of
// this plugin's tags ("Watermark: pirate", "Watermark: ticker", logo names).
// It patches Stash's SceneCard.Image component, whose props already hold the
// scene's tags, so the badge costs no GraphQL request per card.
//
// Whether the badge shows, and in which corner, are attributes on <html>
// (data-wm-badge, data-wm-badge-pos) that the stylesheet keys off. Changing
// either setting therefore moves every badge already on screen, with no
// re-render. The last values seen are cached in localStorage so the first
// paint does not flash before the settings query answers.
(function () {
  'use strict';

  const api = window.PluginApi;
  if (!api || !api.patch) return;
  const { React } = api;

  const PLUGIN_ID = 'watermark-detector';
  const DEFAULT_PREFIX = 'Watermark: ';
  const KINDS = ['pirate', 'ticker', 'studio', 'stamp', 'subtitle', 'ignore'];
  // removal-method tags ("Watermark: remove with MiniMax") and their parent
  const METHOD_PREFIX = 'remove with ';
  const METHOD_PARENT = 'removal method';
  const POSITIONS = [
    ['bottom-left', 'Bottom left'],
    ['bottom-right', 'Bottom right'],
    ['top-left', 'Top left'],
    ['top-right', 'Top right'],
  ];
  const DEFAULT_POSITION = 'bottom-left';
  const CACHE_KEY = 'wm-detector.badge';
  const SHOW_KEY = 'showCardBadge';
  const POS_KEY = 'cardBadgePosition';

  const root = document.documentElement;
  let prefix = DEFAULT_PREFIX;

  function normPosition(v) {
    v = String(v || '').trim().toLowerCase().replace(/[\s_]+/g, '-');
    return POSITIONS.some(p => p[0] === v) ? v : DEFAULT_POSITION;
  }

  function apply(state) {
    prefix = state.prefix || DEFAULT_PREFIX;
    root.dataset.wmBadge = state.show ? 'on' : 'off';
    root.dataset.wmBadgePos = normPosition(state.position);
    try { localStorage.setItem(CACHE_KEY, JSON.stringify(state)); } catch (e) { /* private mode */ }
  }

  function fromSettings(cfg) {
    cfg = cfg || {};
    return {
      show: cfg[SHOW_KEY] === true,
      position: normPosition(cfg[POS_KEY]),
      prefix: (cfg.tagPrefix || '').length ? cfg.tagPrefix : DEFAULT_PREFIX,
    };
  }

  let state = null;
  try { state = JSON.parse(localStorage.getItem(CACHE_KEY) || 'null'); } catch (e) { state = null; }
  if (state) apply(state);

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

  async function readSettings() {
    const data = await gql('{ configuration { plugins } }');
    return (data && data.configuration.plugins[PLUGIN_ID]) || {};
  }

  // configurePlugin replaces the plugin's whole settings map, so merge.
  async function writeSetting(key, value) {
    const current = await readSettings();
    await gql(
      'mutation($id: ID!, $input: Map!) { configurePlugin(plugin_id: $id, input: $input) }',
      { id: PLUGIN_ID, input: Object.assign({}, current, { [key]: value }) },
    );
  }

  readSettings()
    .then(cfg => { state = fromSettings(cfg); apply(state); })
    .catch(e => console.warn('[Watermark Detector] could not read settings', e));

  /* ---------- the badge ---------- */

  const solid = (api.libraries && api.libraries.FontAwesomeSolid) || {};
  const ICON = solid.faDroplet || solid.faTint || null;
  const Icon = api.components && api.components.Icon;

  function badgeFor(scene) {
    const mine = [];
    for (const t of (scene && scene.tags) || []) {
      if (t.name && t.name.startsWith(prefix)) mine.push(t.name.slice(prefix.length));
    }
    if (!mine.length) return null;
    const kinds = KINDS.filter(k => mine.includes(k));
    const method = mine.find(n => n.startsWith(METHOD_PREFIX));
    const names = mine.filter(n => !KINDS.includes(n) && !n.startsWith(METHOD_PREFIX) && n !== METHOD_PARENT);
    if (!kinds.length && !names.length) return null;
    const lead = kinds[0] || 'other';
    const title = 'Watermark: ' + (names.length ? names.join(', ') : kinds.join(', '))
      + (names.length && kinds.length ? ' (' + kinds.join(', ') + ')' : '')
      + (method ? '\n' + method.charAt(0).toUpperCase() + method.slice(1) : '');
    return React.createElement(
      'span',
      { key: 'wm-card-badge', className: 'wm-card-badge wm-kind-' + lead, title },
      ICON && Icon ? React.createElement(Icon, { icon: ICON }) : null,
      React.createElement('span', { className: 'wm-card-badge__label' }, kinds.length ? kinds.join(' · ') : 'watermark'),
    );
  }

  api.patch.after('SceneCard.Image', function (props, _, rendered) {
    const badge = badgeFor(props && props.scene);
    if (!badge) return rendered;
    return React.createElement(React.Fragment, null, rendered, badge);
  });

  /* ---------- Settings › Plugins ---------- */
  // Stash renders each setting as a row with id plugin-<id>-<key>. The
  // position is a closed list, so its free-text row is hidden and a
  // <select> row is inserted next to it (inserted, never moving anything
  // React owns). The checkbox row is left alone; its change is mirrored
  // onto <html> so the badges respond at once.

  function buildPositionRow() {
    const row = document.createElement('div');
    row.className = 'setting wm-badge-setting';
    const text = document.createElement('div');
    const h3 = document.createElement('h3');
    h3.textContent = 'Thumbnail Badge Corner';
    const sub = document.createElement('div');
    sub.className = 'sub-heading';
    sub.textContent = 'Which corner of the scene thumbnail the watermark badge sits in. Saved at once.';
    text.append(h3, sub);

    const control = document.createElement('div');
    const select = document.createElement('select');
    select.className = 'form-control input-control';
    select.setAttribute('aria-label', 'Thumbnail badge corner');
    for (const [id, label] of POSITIONS) {
      const opt = document.createElement('option');
      opt.value = id;
      opt.textContent = label;
      select.appendChild(opt);
    }
    select.value = root.dataset.wmBadgePos || DEFAULT_POSITION;
    const status = document.createElement('div');
    status.className = 'sub-heading';
    status.setAttribute('aria-live', 'polite');
    select.addEventListener('change', () => {
      const previous = root.dataset.wmBadgePos || DEFAULT_POSITION;
      state = Object.assign({}, state || fromSettings({}), { position: select.value });
      apply(state);
      status.textContent = 'Saving…';
      writeSetting(POS_KEY, select.value)
        .then(() => { status.textContent = 'Saved'; setTimeout(() => { if (status.textContent === 'Saved') status.textContent = ''; }, 1500); })
        .catch(e => {
          console.error('[Watermark Detector] save failed', e);
          state = Object.assign({}, state, { position: previous });
          apply(state);
          select.value = previous;
          status.textContent = 'Could not save the corner — see the browser console.';
        });
    });
    control.append(select, status);
    row.append(text, control);
    return row;
  }

  function enhanceSettings() {
    if (!location.pathname.startsWith('/settings')) return;
    const native = document.getElementById('plugin-' + PLUGIN_ID + '-' + POS_KEY);
    if (!native || native.dataset.wmReplaced) return;
    native.dataset.wmReplaced = '1';
    native.style.display = 'none';
    native.after(buildPositionRow());
  }

  new MutationObserver(enhanceSettings).observe(document.body, { childList: true, subtree: true });
  enhanceSettings();

  document.addEventListener('change', e => {
    const t = e.target;
    if (!t || t.type !== 'checkbox' || !t.closest('#plugin-' + PLUGIN_ID + '-' + SHOW_KEY)) return;
    state = Object.assign({}, state || fromSettings({}), { show: t.checked });
    apply(state);
  }, true);
})();
