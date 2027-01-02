/* v6.1.0 (P0-S3): `esc` used to replace only `& < >`, and it was interpolated
   straight into inline `onclick` attributes — so a peer id containing `'` closed
   the attribute and executed attacker JS, stealing the admin token from
   localStorage. It now escapes every character that can terminate an HTML text
   node, an attribute value (single- or double-quoted), or a JS template
   literal. The dashboard no longer emits inline handlers at all (see the
   delegated action binder below), so this is defence in depth, not the fix. */
const ESC_MAP = {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;','`':'&#96;'};
const esc = v => String(v==null?'':v).replace(/[&<>"'`]/g, c => ESC_MAP[c]);

/* -- delegated actions ------------------------------------------------------
   The page is served with `Content-Security-Policy: script-src 'self'`, which
   forbids inline event handlers outright. Every control therefore carries
   `data-act="fnName"` plus an optional `data-args='[...]'` JSON array and
   `data-act-on="click|change|input|mouseover|keydown:Enter"`; one set of
   document-level listeners resolves and calls them. Arguments become inert data
   instead of parsed JS, which removes the attribute-injection class of XSS.
   `actData(name, ...args)` builds the attribute pair for generated markup. */
const ACT_ADAPTER = {
  reload: () => location.reload(),
  hideQuickOut: () => { const w = document.getElementById('quick-out-wrap'); if (w) w.style.display = 'none'; },
  copyQuickOut: () => copyText((document.getElementById('quick-out') || {}).textContent || ''),
  copyTunnelUrl: () => copyText((document.getElementById('ops-tunnel-url') || {}).textContent || ''),
  applyActiveAtmo: () => applyAtmospherePreset(ACTIVE_ATMO_PRESET, true),
  // The chat pane is available from the grouped Agent Chat tab.
  reloadChatPane: () => reloadChatPane(),
};
function copyPrompt(idx){
  const body = (window.__PROMPTS || [])[Number(idx)] || '';
  setArenaFocus(idx);
  const box = document.getElementById('arena-prompt-box');
  if(box) box.value = body;
  return copyText(body);
}

function showUiStageMeta(text){
  const meta = document.getElementById('ui-stage-meta');
  if (meta) meta.textContent = text;
}

const ACT_EVENTS = ['click', 'change', 'input', 'mouseover', 'keydown'];

function resolveAction(name){
  const direct = typeof name === 'string' ? (window[name] || ACT_ADAPTER[name]) : null;
  return typeof direct === 'function' ? direct : null;
}

function actSpec(el){
  const fn = el.getAttribute('data-act');
  if (!fn) return null;
  const spec = String(el.getAttribute('data-act-on') || 'click');
  const colon = spec.indexOf(':');
  return {
    fn,
    ev: (colon < 0 ? spec : spec.slice(0, colon)).trim(),
    keys: colon < 0 ? null : spec.slice(colon + 1).split(',').map(k => k.trim()),
  };
}

function actArgs(el){
  const raw = el.getAttribute('data-args');
  let args = [];
  if (raw) {
    try {
      const parsed = JSON.parse(raw);
      args = Array.isArray(parsed) ? parsed.slice() : [parsed];
    } catch(_){
      console.warn('dashboard: unparseable data-args', raw.slice(0, 120));
    }
  }
  if (el.hasAttribute('data-act-el')) args.push(el);   // the old `this` argument
  return args;
}

function runAction(el){
  const fn = resolveAction(el.getAttribute('data-act'));
  if (!fn) return false;
  try {
    const out = fn.apply(null, actArgs(el));
    if (out && typeof out.catch === 'function') out.catch(err => console.error('dashboard action failed', err));
  } catch(err){
    console.error('dashboard action failed', err);
  }
  return true;
}

/* Emit `data-act` / `data-args` for generated markup. Arguments are JSON, so a
   hostile value can never become code. */
function actData(name, ...args){
  let out = `data-act="${esc(name)}"`;
  if (args.length) out += ` data-args='${esc(JSON.stringify(args))}'`;
  return out;
}

/* Same, but bound to a non-click event (`mouseover`, `change`, `input`,
   `keydown:Enter`). */
function actDataOn(name, ev, ...args){
  return `${actData(name, ...args)} data-act-on="${esc(ev)}"`;
}

let ACT_BOUND = false;
function bindDelegatedActions(){
  if (ACT_BOUND) return;
  ACT_BOUND = true;
  ACT_EVENTS.forEach(type => {
    document.addEventListener(type, ev => {
      const el = ev.target && ev.target.closest ? ev.target.closest('[data-act]') : null;
      if (!el) return;
      const spec = actSpec(el);
      if (!spec || spec.ev !== type) return;
      if (type === 'keydown' && (spec.keys || ['Enter']).indexOf(ev.key) < 0) return;
      if (el.hasAttribute('disabled')) return;
      if (type === 'click' && el.tagName === 'A') return;   // real links keep working
      ev.preventDefault();
      runAction(el);
    }, type === 'input');
  });
  // Replacement for the old per-image error attribute: thumbnails that 404
  // simply vanish instead of showing the browser's broken-image glyph.
  document.addEventListener('error', ev => {
    const t = ev.target;
    if (t && t.tagName === 'IMG' && t.hasAttribute('data-hide-on-error')) t.style.display = 'none';
  }, true);
}
/* -- P5-U3: keyboard shortcuts ----------------------------------------------
   `/` focuses a search field, `r` re-reads the bridge, `g` then `o` opens the Ops
   tab. Three rules keep these from being worse than nothing:

   - They never fire while the operator is typing. A shortcut that eats the `/` in
     a path or the `r` in a Luau snippet is a defect, not a feature.
   - They never fire with a modifier held, so Ctrl+R stays the browser's reload and
     Cmd+/ stays the browser's own.
   - `/` is honest when there is nothing to focus on the active tab: it offers to
   jump to the section with a search field rather than focusing an invisible one. */
const CHORD_TARGETS = { o: 'ops', w: 'workflow' };
let KEY_CHORD = null;
let KEY_CHORD_TIMER = null;

function isTypingTarget(el){
  if(!el) return false;
  const tag = String(el.tagName || '').toUpperCase();
  return tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || el.isContentEditable === true;
}

function activeTabName(){
  const pane = document.querySelector('.tab-pane.active');
  return pane ? String(pane.id || '').replace(/^tab-/, '') : '';
}

function tabButtonFor(name){
  // Found by parsing each button's data-args rather than by an attribute-substring
  // selector, so reformatting the markup cannot silently break the shortcut.
  const buttons = Array.prototype.slice.call(document.querySelectorAll('.tab-btn[data-act="showTab"]'));
  for (const btn of buttons) {
    try {
      const args = JSON.parse(btn.getAttribute('data-args') || '[]');
      if (Array.isArray(args) && args[0] === name) return btn;
    } catch(_){}
  }
  return null;
}

function openTab(name){
  const btn = tabButtonFor(name);
  if(!btn) return toast('No tab named "' + name + '".');
  showTab(name, btn);
  try { btn.scrollIntoView({block: 'nearest', inline: 'nearest'}); } catch(_){}
  return true;
}

function onTablistKeydown(ev){
  const current = ev.target && ev.target.closest ? ev.target.closest('.tab-btn[role="tab"]') : null;
  if(!current || !['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(ev.key)) return;
  const tabs = Array.from(document.querySelectorAll('.tab-btn[role="tab"]'));
  const index = tabs.indexOf(current);
  if(index < 0 || !tabs.length) return;
  let nextIndex = index;
  if(ev.key === 'Home') nextIndex = 0;
  else if(ev.key === 'End') nextIndex = tabs.length - 1;
  else nextIndex = (index + (ev.key === 'ArrowRight' ? 1 : -1) + tabs.length) % tabs.length;
  const next = tabs[nextIndex];
  ev.preventDefault();
  next.focus();
  runAction(next);
}

function dashboardSearchFields(){
  return Array.prototype.filter.call(document.querySelectorAll('input[type="text"], input[type="search"], input:not([type])'),
    el => /search|filter|-q$|query/i.test(String(el.id || '') + ' ' + String(el.placeholder || '')));
}

function focusDashboardSearch(){
  const visible = dashboardSearchFields().filter(el => !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length));
  if(visible.length){
    visible[0].focus();
    try { visible[0].select(); } catch(_){}
    return true;
  }
  const any = dashboardSearchFields();
  if(any.length){
    // Jump to the section that owns the first available search control rather
    // than focusing an invisible field on another tab.
    toast('No search field on this tab. Opening the first search section.');
    const host = any[0].closest('.tab-pane');
    if(host && openTab(String(host.id || '').replace(/^tab-/, ''))){
      any[0].focus();
      return true;
    }
  }
  return toast('This dashboard has no search field to focus.');
}

function refreshDashboard(){
  toast('Refreshing…');
  tick(); refreshOps(); refreshPolicy(); refreshFleet(); refreshBus();
  if(window.WorkflowCanvas && typeof window.WorkflowCanvas.refresh === 'function'){
    try { window.WorkflowCanvas.refresh(); } catch(_){}
  }
  if(window.Facility && window.Facility.state && window.Facility.state.active && typeof window.Facility.refresh === 'function'){
    try { window.Facility.refresh(true); } catch(_){}
  }
  return true;
}

function onDashboardKeydown(ev){
  if((ev.ctrlKey || ev.metaKey) && String(ev.key || '').toLowerCase() === 'k'){
    ev.preventDefault();
    if(PALETTE_OPEN) closePalette(); else openPalette();
    return;
  }
  if(ev.defaultPrevented || isTypingTarget(ev.target)) return;
  if(ev.ctrlKey || ev.metaKey || ev.altKey) return;
  const key = ev.key;
  if(KEY_CHORD){
    const target = CHORD_TARGETS[String(key).toLowerCase()];
    KEY_CHORD = null;
    clearTimeout(KEY_CHORD_TIMER);
    if(target){ ev.preventDefault(); openTab(target); return; }
    // Fall through: an unrecognised second key may itself be a shortcut.
  }
  if(key === '/'){ ev.preventDefault(); focusDashboardSearch(); return; }
  if(String(key).toLowerCase() === 'r'){ ev.preventDefault(); refreshDashboard(); return; }
  if(String(key).toLowerCase() === 'g'){
    ev.preventDefault();
    KEY_CHORD = 'g';
    KEY_CHORD_TIMER = setTimeout(() => { KEY_CHORD = null; }, 1200);
    toast('Press g, then o for Operations or w for the Workflow canvas');
  }
}


/* -- v8.0.0: command palette + view preferences -----------------------------
   Ctrl/Cmd+K opens a fuzzy command palette (sections + common ops). Density
   and accent are view preferences persisted in localStorage; they only
   restyle, never change what the bridge does. Palette rows are built with
   textContent so tool/tab names can never become markup. */
let PALETTE_OPEN = false;
let PALETTE_ITEMS = [];
let PALETTE_INDEX = 0;

function paletteActions(){
  const items = [];
  Array.prototype.slice.call(document.querySelectorAll('[role="tab"]')).forEach(btn => {
    const controls = btn.getAttribute('aria-controls') || '';
    const target = controls.replace(/^tab-/, '');
    const title = String(btn.textContent || '').trim();
    if(target && title) items.push({title: 'Go to ' + title, hint: 'section',
      run: () => openTab(target)});
  });
  items.push({title: 'Refresh dashboard', hint: 'ops', run: () => refreshDashboard()});
  items.push({title: 'Refresh operations panel', hint: 'ops', run: () => refreshOps()});
  items.push({title: 'Refresh policy panel', hint: 'policy', run: () => refreshPolicy()});
  items.push({title: 'Refresh fleet strip', hint: 'fleet', run: () => refreshFleet()});
  items.push({title: 'Refresh metrics', hint: 'metrics', run: () => refreshMetrics()});
  items.push({title: 'Focus dashboard search', hint: 'find', run: () => focusDashboardSearch()});
  items.push({title: 'Toggle compact density', hint: 'view', run: () => toggleDensity()});
  items.push({title: 'Cycle accent theme', hint: 'view', run: () => cycleAccent()});
  const cfg = document.getElementById('cfg-json');
  if(cfg) items.push({title: 'Copy .mcp.json config', hint: 'setup',
    run: () => copyText(cfg.textContent)});
  return items;
}

function paletteScore(item, query){
  const hay = (item.title + ' ' + (item.hint || '')).toLowerCase();
  const q = String(query || '').trim().toLowerCase();
  if(!q) return 1;
  if(hay.indexOf(q) === 0) return 4;
  if(hay.indexOf(q) >= 0) return 3;
  let i = 0;
  for(let j = 0; j < hay.length && i < q.length; j++){ if(hay[j] === q[i]) i++; }
  return i === q.length ? 1 : 0;
}

function filterPalette(items, query){
  return items
    .map((item, idx) => ({item, idx, score: paletteScore(item, query)}))
    .filter(row => row.score > 0)
    .sort((a, b) => (b.score - a.score) || (a.idx - b.idx))
    .map(row => row.item);
}

function paletteEls(){
  return {
    box: document.getElementById('palette'),
    input: document.getElementById('palette-input'),
    list: document.getElementById('palette-list'),
  };
}

function renderPalette(){
  const els = paletteEls();
  if(!els.list) return;
  while(els.list.firstChild) els.list.removeChild(els.list.firstChild);
  PALETTE_ITEMS.slice(0, 12).forEach((item, i) => {
    const li = document.createElement('li');
    li.setAttribute('role', 'option');
    if(i === PALETTE_INDEX) li.className = 'active';
    const label = document.createElement('span');
    label.textContent = item.title;
    const hint = document.createElement('span');
    hint.className = 'hint';
    hint.textContent = item.hint || '';
    li.appendChild(label);
    li.appendChild(hint);
    li.addEventListener('click', () => { closePalette(); item.run(); });
    els.list.appendChild(li);
  });
}

function openPalette(){
  const els = paletteEls();
  if(!els.box || !els.input) return;
  PALETTE_OPEN = true;
  PALETTE_ITEMS = filterPalette(paletteActions(), '');
  PALETTE_INDEX = 0;
  els.box.hidden = false;
  els.input.value = '';
  renderPalette();
  els.input.focus();
}

function closePalette(){
  const els = paletteEls();
  PALETTE_OPEN = false;
  if(els.box) els.box.hidden = true;
}

function onPaletteKeydown(ev){
  if(ev.key === 'Escape'){ ev.preventDefault(); closePalette(); return; }
  if(ev.key === 'ArrowDown' || ev.key === 'ArrowUp'){
    ev.preventDefault();
    const max = Math.min(PALETTE_ITEMS.length, 12) - 1;
    if(max < 0) return;
    PALETTE_INDEX = ev.key === 'ArrowDown'
      ? Math.min(max, PALETTE_INDEX + 1) : Math.max(0, PALETTE_INDEX - 1);
    renderPalette();
    return;
  }
  if(ev.key === 'Enter'){
    ev.preventDefault();
    const item = PALETTE_ITEMS[PALETTE_INDEX];
    closePalette();
    if(item) item.run();
  }
}

function initPalette(){
  const els = paletteEls();
  if(!els.input || els.input.dataset.paletteBound) return;
  els.input.dataset.paletteBound = '1';
  els.input.addEventListener('keydown', onPaletteKeydown);
  els.input.addEventListener('input', () => {
    PALETTE_ITEMS = filterPalette(paletteActions(), els.input.value);
    PALETTE_INDEX = 0;
    renderPalette();
  });
}

const VIEW_ACCENTS = ['blue', 'teal', 'amber'];

function applyViewPrefs(){
  try {
    const density = localStorage.getItem('arena_density');
    if(density === 'compact') document.body.dataset.density = 'compact';
    const accent = localStorage.getItem('arena_accent');
    if(VIEW_ACCENTS.indexOf(accent) >= 0 && accent !== 'blue') document.body.dataset.accent = accent;
  } catch(_){}
}

function toggleDensity(){
  const compact = document.body.dataset.density !== 'compact';
  if(compact) document.body.dataset.density = 'compact';
  else delete document.body.dataset.density;
  try { localStorage.setItem('arena_density', compact ? 'compact' : 'comfortable'); } catch(_){}
  toast(compact ? 'Compact density on' : 'Comfortable density on');
  return compact;
}

function setAccent(name){
  if(VIEW_ACCENTS.indexOf(name) < 0) return false;
  if(name === 'blue') delete document.body.dataset.accent;
  else document.body.dataset.accent = name;
  try { localStorage.setItem('arena_accent', name); } catch(_){}
  toast('Accent: ' + name);
  return true;
}

function cycleAccent(){
  const current = document.body.dataset.accent || 'blue';
  const next = VIEW_ACCENTS[(VIEW_ACCENTS.indexOf(current) + 1) % VIEW_ACCENTS.length];
  return setAccent(next);
}

let KEYS_BOUND = false;
function bindKeyboardShortcuts(){
  if(KEYS_BOUND) return;
  KEYS_BOUND = true;
  document.addEventListener('keydown', onDashboardKeydown);
  const nav = document.getElementById('primary-nav');
  if(nav) nav.addEventListener('keydown', onTablistKeydown);
}

let BOOT = { local:false, token:'', bridgeDir:'roblox-bridge', mcpServerPath:'roblox-bridge/mcp_server.py', tools:[] };
let LAST_STATE = {};

function toast(msg){
  const t = document.getElementById('toast');
  t.textContent = msg || 'Copied to clipboard';
  t.classList.add('show');
  clearTimeout(window.__toastTimer);
  window.__toastTimer = setTimeout(() => t.classList.remove('show'), 1800);
}

async function copyText(txt){
  const text = String(txt == null ? '' : txt);
  if(!text.trim()){
    toast('Nothing to copy here yet. The prompt is still building.');
    return false;
  }
  // `navigator.clipboard` is unavailable in a non-secure context and is refused
  // in some embedded frames, so the fallback is not optional: without it the
  // button appeared to do nothing at all.
  let ok = false;
  try {
    if(navigator.clipboard && navigator.clipboard.writeText){
      await navigator.clipboard.writeText(text);
      ok = true;
    }
  } catch(_){ ok = false; }
  if(!ok){
    try {
      const ta = document.createElement('textarea');
      ta.value = text;
      ta.setAttribute('readonly', '');
      ta.style.position = 'fixed';
      ta.style.top = '-1000px';
      ta.style.opacity = '0';
      document.body.appendChild(ta);
      ta.select();
      ta.setSelectionRange(0, text.length);
      ok = document.execCommand('copy');
      document.body.removeChild(ta);
    } catch(_){ ok = false; }
  }
  if(ok){
    toast('Copied to clipboard: ' + text.length.toLocaleString() + ' characters.');
  } else {
    toast('Copy was blocked by the browser. The prompt is in the Copy to Arena box. Select it and press Ctrl+C.');
  }
  return ok;
}

/* Which prompt the sticky "Copy to Arena" button will hand over. Everything the
   operator copies becomes the current one, so the button follows the card they
   are reading instead of being pinned to prompt 1. */
let ARENA_FOCUS = 0;
let LAST_PROMPTS = [];

function setArenaFocus(idx, title){
  ARENA_FOCUS = Number(idx) || 0;
  const label = document.getElementById('arena-current');
  if(label) label.textContent = LAST_PROMPTS.length
    ? `Prompt ${ARENA_FOCUS + 1} of ${LAST_PROMPTS.length}${title ? ' · ' + title : ''}`
    : 'No prompt loaded yet';
}

/* The explicit "hand this to Arena" affordance: copy the prompt, keep the exact
   text in a readonly box on the page, and let the operator open Arena from a
   plain link. The box is the point — a clipboard call can be refused by the
   browser, and then the operator needs something they can select by hand. */
function copyPromptToArena(idx){
  const list = (window.__PROMPTS && window.__PROMPTS.length)
    ? window.__PROMPTS
    : (typeof renderPrompts === 'function' ? (renderPrompts(), window.__PROMPTS || []) : LAST_PROMPTS);
  const want = (idx === undefined || idx === null) ? ARENA_FOCUS : Number(idx);
  const body = list[want] || list[0] || '';
  if(!body){
    toast('The prompt is still building. Try again in a second.');
    return;
  }
  setArenaFocus(want);
  window.__ARENA_PROMPT = body;
  const box = document.getElementById('arena-prompt-box');
  if(box) box.value = body;
  copyText(body);
}

function copyById(id){ copyText(document.getElementById(id).textContent); }

function toggleToken(){
  const inp = document.getElementById('tok-input');
  inp.type = inp.type === 'password' ? 'text' : 'password';
}

const PAGE_VERSION = "__BRIDGE_VERSION__";
let TOKEN = '';
function readStoredToken(){ try { return localStorage.getItem('arena_bridge_token') || ''; } catch(_) { return ''; } }
function getToken(){ return TOKEN || (document.getElementById('tok-input').value || '').trim(); }
function setToken(t){
  TOKEN = (t || '').trim();
  const box = document.getElementById('tok-input');
  if(box) box.value = TOKEN;
}
function storeToken(t){ try { localStorage.setItem('arena_bridge_token', t); } catch(_) {} }
function authHeaders(){
  const h = {'Content-Type':'application/json'};
  const t = getToken();
  if(t) h['Authorization'] = 'Bearer ' + t;
  return h;
}
function showAuthBanner(title, message){
  const b = document.getElementById('auth-banner');
  if(!b) return;
  if(title) document.getElementById('auth-title').textContent = title;
  if(message) document.getElementById('auth-msg').textContent = message;
  b.classList.add('show');
  const st = document.getElementById('status');
  st.textContent = 'token required';
  st.className = 'pill ro';
}
function hideAuthBanner(){
  const b = document.getElementById('auth-banner');
  if(b) b.classList.remove('show');
}
function saveToken(){
  const box = document.getElementById('auth-token');
  const value = (box && box.value || '').trim();
  if(!value) return toast('Paste the bridge token first.');
  storeToken(value); setToken(value); box.value = '';
  hideAuthBanner();
  toast('Token saved for this browser. Reloading data…');
  tick(); refreshOps(); refreshPolicy(); refreshFleet(); refreshBus(); loadKitGallery(); refresh3DViewport(); run3DSceneAudit(false, false);
}
function applyHeaderToken(){
  const box = document.getElementById('tok-input');
  const value = (box && box.value || '').trim();
  if(!value) return;
  storeToken(value); setToken(value);
  hideAuthBanner();
  toast('Header token applied. Reloading data…');
  tick(); refreshOps(); refreshPolicy(); refreshFleet(); refreshBus(); loadKitGallery(); refresh3DViewport(); run3DSceneAudit(false, false);
}
function showStaleBanner(runningVersion){
  const b = document.getElementById('stale-banner');
  if(!b) return;
  document.getElementById('stale-msg').textContent =
    `This tab is v${PAGE_VERSION}; the bridge is running v${runningVersion}. Reload for the current console.`;
  b.classList.add('show');
}
async function apiFetch(path, opts){
  let res;
  try {
    res = await fetch(path, Object.assign({cache:'no-store', headers:authHeaders()}, opts || {}));
  } catch(err){
    const st = document.getElementById('status');
    st.textContent = 'bridge unreachable'; st.className = 'pill off';
    throw err;
  }
  if(res.status === 401 || res.status === 403){
    showAuthBanner('This dashboard needs the bridge token',
      `The bridge rejected the request (HTTP ${res.status}). Paste bridge.token. Opening the console from a tunnel or LAN address cannot auto-load it.`);
    throw new Error('unauthorized');
  }
  return res;
}

async function runSelfTest(){
  const title = document.getElementById('quick-out-title');
  const wrap = document.getElementById('quick-out-wrap');
  const pre = document.getElementById('quick-out');
  const cancelBtn = document.getElementById('quick-out-cancel');
  wrap.style.display = 'block';
  title.textContent = 'v__BRIDGE_VERSION__ Self-Test: starting…';
  pre.textContent = '';
  if(cancelBtn) cancelBtn.style.display = 'none';
  const startedAt = Date.now();
  // F2 (2026-12-27): async task instead of one held request. POST starts the
  // single-flight run (202 + taskId); poll GET /api/tasks/<id> until terminal.
  // The legacy held GET /api/self-test still works for scripts.
  const startResponse = await apiFetch('/api/self-test/start', {method: 'POST'});
  const started = await startResponse.json();
  if(!startResponse.ok) throw new Error(started.error || ('HTTP ' + startResponse.status));
  const taskId = started.taskId;
  if(cancelBtn){
    cancelBtn.style.display = '';
    cancelBtn.onclick = function(){
      cancelBtn.style.display = 'none';
      apiFetch('/api/tasks/' + taskId + '/cancel', {method: 'POST'}).catch(function(){});
      toast('Self-test cancellation requested…');
    };
  }
  toast('Running isolated bridge suite and Studio scratch test…');
  let view = null;
  for(;;){
    const response = await apiFetch('/api/tasks/' + taskId);
    view = await response.json();
    if(!response.ok) throw new Error(view.error || ('HTTP ' + response.status));
    const elapsed = Math.round((Date.now() - startedAt) / 1000);
    if(view.status === 'working'){
      title.textContent = 'v__BRIDGE_VERSION__ Self-Test: running… (' + elapsed + 's)';
      pre.textContent = (view.statusMessage || 'Running…') + ' (' + elapsed + 's elapsed)';
      await new Promise(function(resolve){ setTimeout(resolve, 1500); });
      continue;
    }
    break;
  }
  if(cancelBtn) cancelBtn.style.display = 'none';
  const result = view && view.result;
  if(!result){
    title.textContent = 'v__BRIDGE_VERSION__ Self-Test: ' + (view.status === 'cancelled' ? 'CANCELLED' : 'FAILED to run');
    pre.textContent = (view && view.error) || ('no result (status ' + (view && view.status) + ')');
    toast('Self-test did not complete.');
    return;
  }
  title.textContent = 'v__BRIDGE_VERSION__ Self-Test: ' + (result.cancelled ? 'CANCELLED' : (result.ok ? 'PASS' : 'FAIL'));
  pre.textContent = result.humanTable + '\n\n' + JSON.stringify({suite:result.suite,studioSmoke:result.studioSmoke,toolCount:(result.toolMatrix||[]).length}, null, 2);
  wrap.style.display = 'block';
  toast(result.ok ? 'Self-test passed.' : 'Self-test reported failures or skipped Studio checks.');
}

function openChat(){
  // Kept for links and muscle memory: the chat now lives in the grouped Control Center.
  showTab('chat');
}

// The chat pane gets the dashboard's credential over a same-origin handshake, not
// in the URL: a token in a query string ends up in history, logs and referrers,
// and this repo forbids that everywhere else.
const CHAT_HANDSHAKE = '__arenaBridgeChat';

function chatFrameUrl(){
  // `?embed=1` tells chat.js it is a pane of this dashboard, so it reuses the
  // dashboard's own session instead of re-running a fresh login. No credential in
  // this URL — the pane asks for one when it is ready.
  return '/chat?embed=1';
}

function loadChatPane(){
  const frame = document.getElementById('chat-frame');
  if(!frame) return;
  // Load on first open, then leave it alone: reloading on every tab switch would
  // restart the chat's polling and drop the selected channel.
  const current = frame.getAttribute('src') || '';
  if(!current || current === 'about:blank'){
    frame.setAttribute('src', chatFrameUrl());
  }
}

function answerChatHandshake(ev){
  // Same origin only, and only the exact question. The reply is delivered
  // directly to the pane's window, so it never touches a URL.
  if(!ev || ev.origin !== location.origin || !ev.source) return;
  const data = ev.data;
  if(!data || data.type !== CHAT_HANDSHAKE || data.want !== 'token') return;
  ev.source.postMessage({ type: CHAT_HANDSHAKE, token: getToken() || '' }, location.origin);
}

window.addEventListener('message', answerChatHandshake);

function openChatWindow(){
  // Deliberate, explicit pop-out — not the default path.
  window.open('/chat', '_blank', 'noopener');
}

function reloadChatPane(){
  const frame = document.getElementById('chat-frame');
  if(frame) frame.setAttribute('src', chatFrameUrl());
}

function showTab(name, btn){
  const pane = document.getElementById('tab-' + name);
  if(!pane) return toast('No tab named "' + name + '".');
  const tabButton = btn || tabButtonFor(name);
  document.querySelectorAll('.tab-pane').forEach(el => {
    el.classList.remove('active');
    el.setAttribute('aria-hidden', 'true');
  });
  document.querySelectorAll('.tab-btn').forEach(el => {
    el.classList.remove('active');
    el.setAttribute('aria-selected', 'false');
    el.setAttribute('tabindex', '-1');
  });
  pane.classList.add('active');
  pane.setAttribute('aria-hidden', 'false');
  if(tabButton){
    tabButton.classList.add('active');
    tabButton.setAttribute('aria-selected', 'true');
    tabButton.setAttribute('tabindex', '0');
  }
  if(name === 'plugin') loadPluginDashboard();
  if(name === 'chat') loadChatPane();
  if(name === 'virtual') refreshVirtualStages();
  if(name === 'designer' && window.UIDesigner && typeof window.UIDesigner.activate === 'function'){
    try { window.UIDesigner.activate(); } catch(_){}
  }
  if(name === 'developer' && typeof window.developerTimeStatus === 'function'){
    try { window.developerTimeStatus(); } catch(_){}
  }
  // The workflow canvas owns its own polling; tell it when it is on screen so a
  // hidden tab stops hitting /api/workflow every few seconds.
  if(window.WorkflowCanvas && typeof window.WorkflowCanvas.activate === 'function'){
    try { window.WorkflowCanvas.activate(name === 'workflow'); } catch(_){}
  }
  if(window.Facility && typeof window.Facility.activate === 'function'){
    try { window.Facility.activate(name === 'facility'); } catch(_){}
  }
}

const PENDING_TOOL_CONFIRMATIONS = {};

function confirmationRetryParams(toolName, argsObj){
  const pending = PENDING_TOOL_CONFIRMATIONS[toolName];
  if(!pending) return {};
  if(JSON.stringify(pending.arguments) !== JSON.stringify(argsObj || {})) {
    delete PENDING_TOOL_CONFIRMATIONS[toolName];
    return {};
  }
  return { requestState: pending.requestState };
}

function rememberToolConfirmation(toolName, argsObj, result){
  if(result && result.resultType === 'input_required' && result.requestState) {
    PENDING_TOOL_CONFIRMATIONS[toolName] = {
      arguments: JSON.parse(JSON.stringify(argsObj || {})),
      requestState: result.requestState,
      requestId: (result.structuredContent || {}).requestId || null,
    };
  } else {
    delete PENDING_TOOL_CONFIRMATIONS[toolName];
  }
}

async function callMcp(toolName, argsObj, extraParams){
  const hdrs = Object.assign({}, authHeaders(), {
    'MCP-Protocol-Version': '2026-07-28',
    'Mcp-Method': 'tools/call',
    'Mcp-Name': String(toolName || '')
  });
  const r = await fetch('/mcp', {
    method: 'POST',
    headers: hdrs,
    body: JSON.stringify({
      jsonrpc: '2.0',
      id: 'web-' + Date.now(),
      method: 'tools/call',
      params: Object.assign({ name: toolName, arguments: argsObj || {} }, extraParams || {})
    })
  });
  const data = await r.json();
  if(!r.ok) throw new Error((data.error && data.error.message) || data.error || ('HTTP ' + r.status));
  return data.result;
}

async function quickTool(toolName, argsObj){
  const wrap = document.getElementById('quick-out-wrap');
  const pre = document.getElementById('quick-out');
  document.getElementById('quick-out-title').textContent = 'MCP Tool: ' + toolName + ' (running...)';
  wrap.style.display = 'block';
  pre.textContent = 'Waiting for Studio peer response...';
  try {
    const res = await callMcp(toolName, argsObj);
    document.getElementById('quick-out-title').textContent = 'MCP Tool: ' + toolName + (res.isError ? ' [ERROR]' : ' [OK]');
    pre.textContent = JSON.stringify(res.structuredContent || res, null, 2);
    tick();
  } catch (err) {
    document.getElementById('quick-out-title').textContent = 'MCP Tool: ' + toolName + ' [FAILED]';
    pre.textContent = String(err);
  }
}

async function clearQueue(){
  await fetch('/api/queue/clear', { method:'POST', headers:authHeaders(), body:'{}' });
  toast('Queue cleared');
  tick();
}

async function inspectJob(jobId){
  const r = await fetch('/api/jobs/' + encodeURIComponent(jobId), { headers: authHeaders() });
  const j = await r.json();
  const wrap = document.getElementById('quick-out-wrap');
  document.getElementById('quick-out-title').textContent = 'Job #' + jobId + ' (' + (j.type || '') + ')';
  document.getElementById('quick-out').textContent = JSON.stringify(j, null, 2);
  wrap.style.display = 'block';
}

async function runLiveLuau(){
  const dm = document.getElementById('luau-dm').value;
  const code = document.getElementById('luau-code').value;
  const out = document.getElementById('luau-out');
  out.textContent = 'Executing in ' + dm + ' DataModel...';
  try {
    const res = await callMcp('execute_luau', { code, dm });
    out.textContent = JSON.stringify(res.structuredContent || res, null, 2);
    tick();
  } catch (e) { out.textContent = String(e); }
}

const SAMPLE_ARGS = {
  survey_place: { includeSource: false },
  search_tools: { query: 'localization', readOnlyOnly: true, limit: 20 },
  inspect_instance: { path: 'Workspace', depth: 2, descendantSummary: true },
  search_game_tree: { query: 'Spawn', root: 'game', limit: 30 },
  get_properties: { paths: ['Workspace'] },
  compare_instances: { pathA: 'Workspace.PartA', pathB: 'Workspace.PartB' },
  script_read: { path: 'ServerScriptService.Main', startLine: 1, endLine: 80, withLineNumbers: true },
  script_search: { query: 'Config' },
  script_grep: { pattern: 'RemoteEvent', root: 'game' },
  get_console_output: { limit: 50, level: 'all' },
  luau_check: { code: 'local x = Vector3.new(1, 2, 3)\nreturn tostring(x)\n' },
  drift_and_sync: { mode: 'check', localDir: './src', studioRoot: 'ServerScriptService.App' },
  manage_snapshots: { action: 'list' },
  generate_dungeon_layout: { seed: 2026, roomCount: 10, theme: 'horror_mansion', buildInStudio: false },
  build_gameplay_mechanic: { mechanic: 'horror-director', installInStudio: false },
  configure_atmosphere_fx: { preset: 'BloodMoon', intensity: 1.0, applyToStudio: false },
  synthesize_sound_effect: { preset: 'horror_heartbeat', saveToRepo: false },
  manage_plugin_and_playtest: { action: 'status' },
  audit_network_security: { includeStudio: true },
  audit_localization: { entries: [{ key: 'reward', source: 'Earn {amount} coins', translations: { fr: 'Gagnez {amount} pièces' } }], locales: ['fr'] },
  audit_luau_module_graph: { localDir: 'roblox-bridge', maxFiles: 100 },
  audit_luau_api_compatibility: { localDir: 'roblox-bridge', maxFiles: 100 },
  audit_datastore_safety: { localDir: 'roblox-bridge', maxFiles: 100 },
  audit_wav_quality: { localDir: 'roblox-kit/assets/audio', maxFiles: 100 },
  audit_png_assets: { localDir: 'roblox-kit/assets/images', maxFiles: 100 },
  compare_runtime_samples: {
    baseline: { schema: 'arena-runtime-samples/1', capture: {
      scenarioId: 'sample-match', target: 'client', environment: 'local-device', deviceProfile: 'test-device',
      runtimeVersion: '0.700.0', playerCount: 1, graphicsQuality: 'level-4', networkProfile: 'wired',
      profiler: 'MicroProfiler', profilerVersion: '0.700.0', sampleIntervalSeconds: 1,
      warmupSeconds: 10, durationSeconds: 30, placeRevision: 'before',
    }, metrics: { clientFrameMs: { unit: 'ms', direction: 'lower_is_better', samples: [16, 17, 16.5, 17.2, 16.8] } } },
    candidate: { schema: 'arena-runtime-samples/1', capture: {
      scenarioId: 'sample-match', target: 'client', environment: 'local-device', deviceProfile: 'test-device',
      runtimeVersion: '0.700.0', playerCount: 1, graphicsQuality: 'level-4', networkProfile: 'wired',
      profiler: 'MicroProfiler', profilerVersion: '0.700.0', sampleIntervalSeconds: 1,
      warmupSeconds: 10, durationSeconds: 30, placeRevision: 'after',
    }, metrics: { clientFrameMs: { unit: 'ms', direction: 'lower_is_better', samples: [15.5, 16, 16.2, 16.1, 16.4] } } },
    regressionThresholdPercent: 10,
  },
  build_cutscene_sequence: { preset: 'boss_awakening', letterbox: true, buildInStudio: false },
  build_rig_animation: { preset: 'idle_breathe', name: 'WorkbenchClip', previewTime: 0, installInStudio: false },
  virtual_studio: { action: 'list' },
  generate_ui_theme_pack: { theme: 'HorrorBloodMoon', installInStudio: false },
  import_ui_from_web: { preset: 'rpg_hud', guiName: 'WebImportedGui', deSlop: true, installInStudio: false },
  export_ui_to_web: { path: 'StarterGui', deSlop: true },
  build_vfx_emitter: { preset: 'portal_swirl', burstCount: 32, continuous: false, buildInStudio: false },
  de_slop_audit: { texts: ['Furthermore — delve into this seamless quest!'], includeStudio: true, autoFix: false },
  spawn_kit_mesh: { query: 'crystal', scale: 1.2, spawnInStudio: false },
  kitbash_mesh_prop: { preset: 'runic_obelisk', scale: 1.2, interactive: true, spawnInStudio: false },
  build_combat_hitbox: { preset: 'melee_combo', baseDamage: 28, maxReach: 14.0, installInStudio: false },
  configure_camera_rig: { preset: 'over_shoulder_action', fov: 72, installInStudio: false },
  generate_sfx_soundbank: { pack: 'combat_pack', installInStudio: false },
  operator_chat: { action: 'history', limit: 25 }
};

const QUALITY_OUTPUT_STATUS = {
  'qa-code-result': 'qa-code-status',
  'qa-asset-result': 'qa-asset-status',
  'qa-loc-result': 'qa-loc-status',
  'qa-runtime-result': 'qa-runtime-status',
};
const QUALITY_BUSY = Object.create(null);

function qualityStatusFor(payload, isError){
  if(isError) return 'Tool returned an error; inspect the bounded response below.';
  const coverage = payload && payload.coverage;
  if(coverage && coverage.complete === false){
    return 'Partial coverage' + (coverage.truncatedReason ? ' · ' + coverage.truncatedReason : '') + '. Review the coverage fields before interpreting findings.';
  }
  const hasFindings = payload && (
    payload.ok === false ||
    (Array.isArray(payload.issues) && payload.issues.length > 0) ||
    (Array.isArray(payload.findings) && payload.findings.length > 0)
  );
  if(hasFindings) return 'Review findings below. A static audit is not runtime verification.';
  return 'Completed. Check the response coverage and limitations before relying on it.';
}

function qualityStatusState(statusText, isError){
  const normalized = String(statusText || '').toLowerCase();
  if(isError || normalized.includes('could not') || normalized.includes('error')) return 'error';
  if(normalized.includes('running') || normalized.includes('checking') || normalized.includes('comparing')) return 'running';
  if(normalized.includes('partial') || normalized.includes('review findings') ||
      normalized.includes('not performed') || normalized.includes('resolve the listed')) return 'review';
  return 'complete';
}

function showQualityResult(outputId, statusText, value, isError){
  const output = document.getElementById(outputId);
  const status = document.getElementById(QUALITY_OUTPUT_STATUS[outputId] || '');
  const state = qualityStatusState(statusText, isError);
  if(output) {
    output.textContent = typeof value === 'string' ? value : JSON.stringify(value, null, 2);
    output.dataset.state = state;
  }
  if(status){
    status.textContent = statusText;
    status.dataset.state = state;
  }
}

function buildFolderQualityArgs(toolName){
  const allowed = new Set([
    'audit_luau_module_graph', 'audit_luau_api_compatibility', 'audit_datastore_safety',
    'audit_png_assets', 'audit_wav_quality',
  ]);
  if(!allowed.has(toolName)) throw new Error('That tool is not a folder-based Quality Bench audit.');
  const localDir = (document.getElementById('qa-local-dir').value || '').trim();
  if(!localDir) throw new Error('Choose a local project folder first.');
  const rawMax = Number(document.getElementById('qa-max-files').value || 100);
  if(!Number.isInteger(rawMax) || rawMax < 1 || rawMax > 500) throw new Error('File cap must be an integer from 1 to 500.');
  const args = { localDir, maxFiles: rawMax, cursor: 0, limit: 100, timeBudgetSeconds: 20 };
  if(toolName === 'audit_png_assets') Object.assign(args, { maxDimension: 4096, maxPixels: 8388608 });
  if(toolName === 'audit_wav_quality') Object.assign(args, {
    silenceThresholdDbFS: -50, maxEdgeSilenceMs: 250, maxDcOffset: 0.05,
  });
  return args;
}

async function runFolderQualityAudit(toolName, outputId){
  if(!Object.prototype.hasOwnProperty.call(QUALITY_OUTPUT_STATUS, outputId) ||
      !['qa-code-result', 'qa-asset-result'].includes(outputId)) return;
  if(QUALITY_BUSY[outputId]) return;
  QUALITY_BUSY[outputId] = true;
  showQualityResult(outputId, 'Running bounded, read-only ' + toolName + '…', 'Waiting for the local audit…', false);
  try {
    const args = buildFolderQualityArgs(toolName);
    const res = await callMcp(toolName, args);
    const payload = mcpStructured(res);
    showQualityResult(outputId, qualityStatusFor(payload, !!(res && res.isError)), payload, !!(res && res.isError));
  } catch(err){
    showQualityResult(outputId, 'Could not run this audit.', String(err), true);
  } finally {
    QUALITY_BUSY[outputId] = false;
  }
}

function onChangeLocalizationInput(){
  const mode = document.getElementById('qa-loc-mode').value;
  for(const [key, id] of [
    ['csvText', 'qa-loc-csv-input'], ['csvPath', 'qa-loc-path-input'], ['entries', 'qa-loc-entries-input'],
  ]){
    const panel = document.getElementById(id);
    if(panel) panel.hidden = key !== mode;
  }
}

function buildLocalizationAuditArgs(){
  const mode = document.getElementById('qa-loc-mode').value;
  const locales = Array.from(new Set((document.getElementById('qa-locales').value || '')
    .split(',').map(value => value.trim()).filter(Boolean)));
  if(!locales.length || locales.length > 20) throw new Error('Enter between 1 and 20 exact locale keys, separated by commas.');
  const args = { locales, cursor: 0, limit: 100 };
  if(mode === 'csvText'){
    const csvText = document.getElementById('qa-localization-csv').value || '';
    if(!csvText.trim()) throw new Error('Paste a CSV export first.');
    const bytes = typeof TextEncoder === 'function' ? new TextEncoder().encode(csvText).length : csvText.length;
    if(bytes > 2097152) throw new Error('CSV text exceeds the 2 MiB input limit.');
    args.csvText = csvText;
  } else if(mode === 'csvPath'){
    const csvPath = (document.getElementById('qa-localization-path').value || '').trim();
    if(!csvPath || !/\.csv$/i.test(csvPath)) throw new Error('Enter a local .csv path under an approved import root.');
    args.csvPath = csvPath;
  } else if(mode === 'entries'){
    const parsed = JSON.parse(document.getElementById('qa-localization-entries').value || '{}');
    const entries = Array.isArray(parsed) ? parsed : parsed && parsed.entries;
    if(!Array.isArray(entries) || !entries.length || entries.length > 200){
      throw new Error('Supply an entries array containing 1 to 200 entries.');
    }
    args.entries = entries;
  } else {
    throw new Error('Choose CSV text, CSV path or entries JSON.');
  }
  return args;
}

async function runLocalizationAudit(){
  if(QUALITY_BUSY['qa-loc-result']) return;
  QUALITY_BUSY['qa-loc-result'] = true;
  showQualityResult('qa-loc-result', 'Checking the supplied localization data…', 'Running offline audit…', false);
  try {
    const res = await callMcp('audit_localization', buildLocalizationAuditArgs());
    const payload = mcpStructured(res);
    showQualityResult('qa-loc-result', qualityStatusFor(payload, !!(res && res.isError)), payload, !!(res && res.isError));
  } catch(err){
    showQualityResult('qa-loc-result', 'Could not run the localization audit.', String(err), true);
  } finally {
    QUALITY_BUSY['qa-loc-result'] = false;
  }
}

function buildRuntimeSampleArgs(){
  const baseline = JSON.parse(document.getElementById('qa-runtime-baseline').value || '{}');
  const candidate = JSON.parse(document.getElementById('qa-runtime-candidate').value || '{}');
  if(!baseline || Array.isArray(baseline) || typeof baseline !== 'object' ||
      !candidate || Array.isArray(candidate) || typeof candidate !== 'object'){
    throw new Error('Baseline and candidate must each be a JSON object.');
  }
  const regressionThresholdPercent = Number(document.getElementById('qa-runtime-threshold').value);
  if(!Number.isFinite(regressionThresholdPercent) || regressionThresholdPercent < 0 || regressionThresholdPercent > 100){
    throw new Error('Review threshold must be between 0 and 100 percent.');
  }
  return { baseline, candidate, regressionThresholdPercent };
}

async function runRuntimeSampleComparison(){
  if(QUALITY_BUSY['qa-runtime-result']) return;
  QUALITY_BUSY['qa-runtime-result'] = true;
  showQualityResult('qa-runtime-result', 'Comparing caller-supplied distributions…', 'Checking sample records…', false);
  try {
    const res = await callMcp('compare_runtime_samples', buildRuntimeSampleArgs());
    const payload = mcpStructured(res);
    const status = res && res.isError ? qualityStatusFor(payload, true)
      : (payload.comparable === false
        ? 'Comparison not performed. Resolve the listed input/context mismatches before reviewing distributions.'
        : 'Descriptive comparison complete. Matching labels and threshold signals are not proof of equivalent captures or causality.');
    showQualityResult('qa-runtime-result', status, payload, !!(res && res.isError));
  } catch(err){
    showQualityResult('qa-runtime-result', 'Could not compare runtime samples.', String(err), true);
  } finally {
    QUALITY_BUSY['qa-runtime-result'] = false;
  }
}

function filterTools(){
  const select = document.getElementById('tool-select');
  const query = String(document.getElementById('tool-filter').value || '').trim().toLowerCase();
  const catalog = Array.isArray(BOOT.tools) ? BOOT.tools : [];
  const matches = catalog.filter(tool => [
    tool.name, tool.title, tool.description,
    Array.isArray(tool.properties) ? tool.properties.join(' ') : '',
  ].join(' ').toLowerCase().includes(query));
  const previous = select.value;
  select.replaceChildren();
  const count = document.getElementById('tool-filter-count');
  if(count) count.textContent = matches.length
    ? matches.length + ' of ' + catalog.length + ' tools'
    : (catalog.length ? 'No matches (0 of ' + catalog.length + ' tools)' : 'Tool catalog unavailable');
  if(!matches.length){
    const empty = document.createElement('option');
    empty.value = '';
    empty.textContent = catalog.length ? 'No matching tools' : 'No tools loaded';
    empty.disabled = true;
    select.appendChild(empty);
    select.value = '';
    document.getElementById('tool-desc').textContent = catalog.length
      ? 'No tool matches this search. Clear the filter to browse the catalog.'
      : 'The tool catalog is not available. Refresh after the bridge finishes loading.';
    document.getElementById('tool-args').value = '{}';
    return;
  }
  matches.forEach(tool => {
    const option = document.createElement('option');
    option.value = tool.name;
    option.textContent = tool.name + (tool.readOnly ? ' (read-only)' : '');
    select.appendChild(option);
  });
  select.value = matches.some(tool => tool.name === previous) ? previous : matches[0].name;
  onSelectTool();
}

function onSelectTool(){
  const sel = document.getElementById('tool-select').value;
  const meta = BOOT.tools.find(t => t.name === sel);
  if(meta){
    document.getElementById('tool-desc').textContent =
      (meta.readOnly ? '[Read-Only] ' : '[Mutating] ') + meta.description +
      (meta.properties.length ? ' | Fields: ' + meta.properties.join(', ') : '');
  }
  document.getElementById('tool-args').value = JSON.stringify(SAMPLE_ARGS[sel] || {}, null, 2);
}

async function callSelectedTool(){
  const sel = document.getElementById('tool-select').value;
  const out = document.getElementById('tool-out');
  out.textContent = 'Calling ' + sel + '...';
  try {
    const parsed = JSON.parse(document.getElementById('tool-args').value || '{}');
    const retry = confirmationRetryParams(sel, parsed);
    const res = await callMcp(sel, parsed, retry);
    rememberToolConfirmation(sel, parsed, res);
    const payload = res && res.resultType === 'input_required'
      ? { ...mcpStructured(res), resultType: res.resultType,
          nextStep: 'Approve this request in the Ops Console confirmation queue, then retry the exact same tool arguments.' }
      : (res.structuredContent || res);
    out.textContent = JSON.stringify(payload, null, 2);
    tick();
  } catch (e) { out.textContent = String(e); }
}

let VIRTUAL_STAGES = [];
let ACTIVE_VIRTUAL_HASH = '';
let ACTIVE_VIRTUAL_DIFF = null;
let ACTIVE_VIRTUAL_RENDER_STAGE = '';
let ACTIVE_VIRTUAL_RENDER_HASH = '';
let ACTIVE_VIRTUAL_EDITOR_STAGE = '';
let ACTIVE_VIRTUAL_EDITOR_HASH = '';
let ACTIVE_ANIMATION_MODULE = '';

function mcpStructured(res){
  return (res && res.structuredContent) || res || {};
}

function virtualReport(targetId, res){
  const target = document.getElementById(targetId);
  if(!target) return;
  const payload = mcpStructured(res);
  target.textContent = JSON.stringify(payload, null, 2);
}

function refreshVirtualBaselineOptions(targetStageId){
  const select = document.getElementById('vs-base-stage');
  if(!select) return;
  const previous = select.value;
  const candidates = VIRTUAL_STAGES.filter(stage => stage.stageId !== targetStageId);
  select.replaceChildren();
  const empty = document.createElement('option');
  empty.value = '';
  empty.textContent = candidates.length ? 'Select a baseline draft' : 'Create another draft to compare';
  select.appendChild(empty);
  candidates.forEach(stage => {
    const option = document.createElement('option');
    option.value = stage.stageId;
    option.textContent = `${stage.name} · r${stage.revision}`;
    select.appendChild(option);
  });
  select.value = candidates.some(stage => stage.stageId === previous)
    ? previous : (candidates[0] && candidates[0].stageId) || '';
}

async function refreshVirtualStages(keepId, preserveReport){
  ACTIVE_VIRTUAL_DIFF = null;
  const out = document.getElementById('vs-report');
  const select = document.getElementById('vs-stage');
  if(!select) return;
  try {
    const res = await callMcp('virtual_studio', { action: 'list' });
    const data = mcpStructured(res);
    if(res && res.isError) throw new Error(JSON.stringify(data));
    VIRTUAL_STAGES = Array.isArray(data.stages) ? data.stages : [];
    const wanted = keepId || select.value;
    const nextId = VIRTUAL_STAGES.some(stage => stage.stageId === wanted) ? wanted : (VIRTUAL_STAGES[0] && VIRTUAL_STAGES[0].stageId) || '';
    select.replaceChildren();
    const empty = document.createElement('option');
    empty.value = '';
    empty.textContent = VIRTUAL_STAGES.length ? 'Select a local draft' : 'No local drafts yet';
    select.appendChild(empty);
    VIRTUAL_STAGES.forEach(stage => {
      const option = document.createElement('option');
      option.value = stage.stageId;
      option.textContent = `${stage.name} · r${stage.revision} · ${stage.simulationStatus || 'not_run'}`;
      select.appendChild(option);
    });
    select.value = nextId;
    refreshVirtualBaselineOptions(nextId);
    const selectedStage = VIRTUAL_STAGES.find(stage => stage.stageId === nextId);
    ACTIVE_VIRTUAL_HASH = selectedStage ? selectedStage.contentHash : '';
    if(ACTIVE_VIRTUAL_EDITOR_STAGE && !VIRTUAL_STAGES.some(stage => stage.stageId === ACTIVE_VIRTUAL_EDITOR_STAGE)) {
      ACTIVE_VIRTUAL_EDITOR_STAGE = '';
      ACTIVE_VIRTUAL_EDITOR_HASH = '';
    }
    const preview = document.getElementById('vs-preview');
    if(preview && ACTIVE_VIRTUAL_RENDER_STAGE &&
        (ACTIVE_VIRTUAL_RENDER_STAGE !== nextId || !selectedStage || ACTIVE_VIRTUAL_RENDER_HASH !== selectedStage.contentHash)) {
      preview.removeAttribute('src');
      preview.style.display = 'none';
      ACTIVE_VIRTUAL_RENDER_STAGE = '';
      ACTIVE_VIRTUAL_RENDER_HASH = '';
    }
    if(!preserveReport) onSelectVirtualStage();
    if(out && !VIRTUAL_STAGES.length) out.textContent = 'No local drafts yet. Paste a hierarchy and create one.';
  } catch (err) {
    if(out) out.textContent = 'Could not list local drafts: ' + String(err);
  }
}

function onSelectVirtualStage(){
  const select = document.getElementById('vs-stage');
  const stageId = select && select.value || '';
  const stage = VIRTUAL_STAGES.find(item => item.stageId === stageId);
  refreshVirtualBaselineOptions(stageId);
  ACTIVE_VIRTUAL_HASH = stage ? stage.contentHash : '';
  const report = document.getElementById('vs-report');
  const img = document.getElementById('vs-preview');
  if(img && (!stage || ACTIVE_VIRTUAL_RENDER_STAGE !== stageId || ACTIVE_VIRTUAL_RENDER_HASH !== stage.contentHash)) {
    img.removeAttribute('src');
    img.style.display = 'none';
    ACTIVE_VIRTUAL_RENDER_STAGE = '';
    ACTIVE_VIRTUAL_RENDER_HASH = '';
  }
  if(report && stage) report.textContent = JSON.stringify(stage, null, 2);
}

async function diffVirtualStages(){
  const stageId = document.getElementById('vs-stage').value;
  const baseStageId = document.getElementById('vs-base-stage').value;
  ACTIVE_VIRTUAL_DIFF = null;
  if(!stageId || !baseStageId) return toast('Select both a target draft and a different baseline draft.');
  if(stageId === baseStageId) return toast('Choose a different baseline draft.');
  const report = document.getElementById('vs-report');
  report.textContent = 'Comparing the two local draft hashes and hierarchies…';
  try {
    const res = await callMcp('virtual_studio', {
      action: 'diff', baseStageId, stageId, limit: 100,
    });
    virtualReport('vs-report', res);
    if(res && res.isError) return;
    const data = mcpStructured(res);
    const hashPattern = /^[a-f0-9]{64}$/;
    if(!data.base || !data.target || data.base.stageId !== baseStageId || data.target.stageId !== stageId ||
        !hashPattern.test(data.base.contentHash || '') || !hashPattern.test(data.target.contentHash || '') ||
        !data.summary || !['totalChanges', 'added', 'removed', 'modified'].every(key =>
          Number.isInteger(data.summary[key]) && data.summary[key] >= 0)) {
      throw new Error('The diff response did not contain valid reviewed draft identities, hashes, and counts.');
    }
    ACTIVE_VIRTUAL_DIFF = {
      stageId, baseStageId, targetHash: data.target.contentHash,
      baseHash: data.base.contentHash, summary: data.summary,
    };
    tick();
  } catch(err) { ACTIVE_VIRTUAL_DIFF = null; report.textContent = String(err); }
}

async function cloneVirtualStage(){
  const stageId = document.getElementById('vs-stage').value;
  const name = (document.getElementById('vs-clone-name').value || '').trim();
  if(!stageId) return toast('Select a draft to fork first.');
  if(!name) return toast('Enter a name for the fork first.');
  const report = document.getElementById('vs-report');
  report.textContent = 'Forking the selected draft without copying stale receipts…';
  try {
    const res = await callMcp('virtual_studio', { action: 'clone', stageId, name });
    virtualReport('vs-report', res);
    if(res && res.isError) return;
    const data = mcpStructured(res);
    document.getElementById('vs-clone-name').value = '';
    await refreshVirtualStages(data.stageId, true);
    tick();
  } catch(err) { report.textContent = String(err); }
}

async function restoreVirtualStage(){
  const stageId = document.getElementById('vs-stage').value;
  const baseStageId = document.getElementById('vs-base-stage').value;
  const target = VIRTUAL_STAGES.find(item => item.stageId === stageId);
  const baseline = VIRTUAL_STAGES.find(item => item.stageId === baseStageId);
  const reviewed = ACTIVE_VIRTUAL_DIFF;
  if(!stageId || !baseStageId || !target || !baseline) return toast('Select a target and a different baseline draft.');
  if(stageId === baseStageId) return toast('Choose a different baseline draft.');
  if(!reviewed || reviewed.stageId !== stageId || reviewed.baseStageId !== baseStageId) {
    return toast('Compare these exact drafts first, review the diff report, then restore.');
  }
  if(!/^[a-f0-9]{64}$/.test(reviewed.targetHash) || !/^[a-f0-9]{64}$/.test(reviewed.baseHash)) {
    ACTIVE_VIRTUAL_DIFF = null;
    return toast('The reviewed diff hashes are invalid. Compare the drafts again.');
  }
  const counts = reviewed.summary;
  if(counts.totalChanges === 0) return toast('The target already matches the baseline; nothing to restore.');
  if(!window.confirm(`Replace “${target.name}” with baseline “${baseline.name}”? The reviewed diff reported ${counts.totalChanges} changes (${counts.added} added, ${counts.removed} removed, ${counts.modified} modified). Prior preflight/export receipts for the changed draft will be cleared.`)) return;
  const report = document.getElementById('vs-report');
  report.textContent = 'Rechecking both reviewed content hashes before restoring the baseline…';
  try {
    const res = await callMcp('virtual_studio', {
      action: 'restore', stageId, baseStageId,
      expectedHash: reviewed.targetHash, expectedBaseHash: reviewed.baseHash,
      confirmRestore: true,
    });
    virtualReport('vs-report', res);
    ACTIVE_VIRTUAL_DIFF = null;
    if(res && res.isError) return;
    ACTIVE_VIRTUAL_EDITOR_STAGE = '';
    ACTIVE_VIRTUAL_EDITOR_HASH = '';
    ACTIVE_VIRTUAL_RENDER_STAGE = '';
    ACTIVE_VIRTUAL_RENDER_HASH = '';
    const preview = document.getElementById('vs-preview');
    if(preview) { preview.removeAttribute('src'); preview.style.display = 'none'; }
    await refreshVirtualStages(stageId, true);
    tick();
  } catch(err) { ACTIVE_VIRTUAL_DIFF = null; report.textContent = String(err); }
}

async function manifestVirtualStage(){
  const stageId = document.getElementById('vs-stage').value;
  if(!stageId) return toast('Select a draft first.');
  const report = document.getElementById('vs-report');
  report.textContent = 'Building a source-free, local evidence manifest…';
  try {
    const res = await callMcp('virtual_studio', { action: 'manifest', stageId });
    virtualReport('vs-report', res);
  } catch(err) { report.textContent = String(err); }
}

async function inventoryVirtualInstances(){
  const stageId = document.getElementById('vs-stage').value;
  if(!stageId) return toast('Select a draft first.');
  const report = document.getElementById('vs-report');
  report.textContent = 'Building a value-free, paginated instance inventory…';
  try {
    const res = await callMcp('virtual_studio', { action: 'instance_inventory', stageId, cursor: 0, limit: 100 });
    virtualReport('vs-report', res);
  } catch(err) { report.textContent = String(err); }
}

async function auditVirtualDependencies(){
  const stageId = document.getElementById('vs-stage').value;
  if(!stageId) return toast('Select a draft first.');
  const report = document.getElementById('vs-report');
  report.textContent = 'Resolving bounded staged ModuleScript require paths without returning source…';
  try {
    const res = await callMcp('virtual_studio', {
      action: 'dependency_audit', stageId, cursor: 0, limit: 100, scriptLimit: 50, timeBudgetSeconds: 20,
    });
    virtualReport('vs-report', res);
  } catch(err) { report.textContent = String(err); }
}

async function inventoryVirtualScripts(){
  const stageId = document.getElementById('vs-stage').value;
  if(!stageId) return toast('Select a draft first.');
  const report = document.getElementById('vs-report');
  report.textContent = 'Building a bounded script inventory with source hashes only…';
  try {
    const res = await callMcp('virtual_studio', { action: 'script_inventory', stageId, cursor: 0, limit: 100 });
    virtualReport('vs-report', res);
  } catch(err) { report.textContent = String(err); }
}

async function auditVirtualAssets(){
  const stageId = document.getElementById('vs-stage').value;
  if(!stageId) return toast('Select a draft first.');
  const report = document.getElementById('vs-report');
  report.textContent = 'Checking staged asset references against the local kit manifest…';
  try {
    const res = await callMcp('virtual_studio', { action: 'audit_assets', stageId, limit: 50 });
    virtualReport('vs-report', res);
  } catch(err) { report.textContent = String(err); }
}

async function auditVirtualSecurity(){
  const stageId = document.getElementById('vs-stage').value;
  if(!stageId) return toast('Select a draft first.');
  const report = document.getElementById('vs-report');
  report.textContent = 'Running bounded, source-redacted static security checks…';
  try {
    const res = await callMcp('virtual_studio', {
      action: 'security_audit', stageId, cursor: 0, limit: 100, scriptLimit: 50, timeBudgetSeconds: 20,
    });
    virtualReport('vs-report', res);
  } catch(err) { report.textContent = String(err); }
}

async function verifyExportVirtualStage(){
  const stageId = document.getElementById('vs-stage').value;
  if(!stageId) return toast('Select a draft first.');
  const report = document.getElementById('vs-report');
  report.textContent = 'Reading back the recorded RBXLX and checking its size and SHA-256…';
  try {
    const res = await callMcp('virtual_studio', { action: 'verify_export', stageId });
    virtualReport('vs-report', res);
  } catch(err) { report.textContent = String(err); }
}

async function saveManifestVirtualStage(){
  const stageId = document.getElementById('vs-stage').value;
  if(!stageId) return toast('Select a draft first.');
  const report = document.getElementById('vs-report');
  report.textContent = 'Saving the source-free manifest in the private Virtual Studio workspace…';
  try {
    const res = await callMcp('virtual_studio', { action: 'save_manifest', stageId });
    virtualReport('vs-report', res);
    if(res && res.isError) return;
    const data = mcpStructured(res);
    if(/^[a-f0-9]{64}$/.test(data.manifestSha256 || '')) {
      document.getElementById('vs-manifest-hash').value = data.manifestSha256;
    }
  } catch(err) { report.textContent = String(err); }
}

async function verifyManifestVirtualStage(){
  const stageId = document.getElementById('vs-stage').value;
  const manifestSha256 = (document.getElementById('vs-manifest-hash').value || '').trim();
  if(!stageId) return toast('Select a draft first.');
  if(!/^[a-f0-9]{64}$/.test(manifestSha256)) return toast('Paste the lowercase SHA-256 returned by Save manifest.');
  const report = document.getElementById('vs-report');
  report.textContent = 'Checking the saved manifest digest, stage identity, and current content hash…';
  try {
    const res = await callMcp('virtual_studio', { action: 'verify_manifest', stageId, manifestSha256 });
    virtualReport('vs-report', res);
  } catch(err) { report.textContent = String(err); }
}

function parseVirtualDraftPayload(){
  const parsed = JSON.parse((document.getElementById('vs-tree').value || '').trim() || '{}');
  if(parsed && typeof parsed === 'object' && !Array.isArray(parsed) &&
      (Object.prototype.hasOwnProperty.call(parsed, 'tree') || Object.prototype.hasOwnProperty.call(parsed, 'services'))){
    return { tree: parsed.tree, services: parsed.services };
  }
  return { tree: parsed };
}

async function createVirtualStage(){
  const name = (document.getElementById('vs-name').value || '').trim();
  if(!name) return toast('Enter a draft name first.');
  const report = document.getElementById('vs-report');
  report.textContent = 'Creating local draft…';
  try {
    const draft = parseVirtualDraftPayload();
    const res = await callMcp('virtual_studio', { action: 'create', name, ...draft });
    const data = mcpStructured(res);
    virtualReport('vs-report', res);
    if(res && res.isError) return;
    ACTIVE_VIRTUAL_HASH = data.contentHash || '';
    ACTIVE_VIRTUAL_EDITOR_STAGE = data.stageId || '';
    ACTIVE_VIRTUAL_EDITOR_HASH = data.contentHash || '';
    const preview = document.getElementById('vs-preview');
    if(preview) { preview.removeAttribute('src'); preview.style.display = 'none'; }
    ACTIVE_VIRTUAL_RENDER_STAGE = '';
    ACTIVE_VIRTUAL_RENDER_HASH = '';
    await refreshVirtualStages(data.stageId, true);
    tick();
  } catch(err) { report.textContent = String(err); }
}

async function updateVirtualStage(){
  const stageId = (document.getElementById('vs-stage').value || '').trim();
  const report = document.getElementById('vs-report');
  if(!stageId) return toast('Select a draft to update first.');
  let draft;
  try { draft = parseVirtualDraftPayload(); }
  catch(err) { report.textContent = 'Draft JSON: ' + String(err); return; }
  const selectedStage = VIRTUAL_STAGES.find(item => item.stageId === stageId);
  const editorMatchesCurrent = ACTIVE_VIRTUAL_EDITOR_STAGE === stageId && selectedStage &&
    ACTIVE_VIRTUAL_EDITOR_HASH === selectedStage.contentHash;
  if(!editorMatchesCurrent) {
    const scope = draft.services ? 'the complete service map' : 'the Workspace hierarchy';
    if(!window.confirm(`The editor was not loaded from the current revision of this selected draft. Replace ${scope} with the current editor contents?`)) return;
  }
  report.textContent = 'Updating draft revision and clearing stale receipts…';
  try {
    const res = await callMcp('virtual_studio', { action: 'update', stageId, ...draft });
    virtualReport('vs-report', res);
    if(res && res.isError) return;
    const updated = mcpStructured(res);
    ACTIVE_VIRTUAL_HASH = updated.contentHash || '';
    ACTIVE_VIRTUAL_EDITOR_STAGE = stageId;
    ACTIVE_VIRTUAL_EDITOR_HASH = updated.contentHash || '';
    await refreshVirtualStages(stageId, true);
    const img = document.getElementById('vs-preview');
    if(img) { img.removeAttribute('src'); img.style.display = 'none'; }
    ACTIVE_VIRTUAL_RENDER_STAGE = '';
    ACTIVE_VIRTUAL_RENDER_HASH = '';
    tick();
  } catch(err) { report.textContent = String(err); }
}

async function inspectVirtualStage(){
  const stageId = document.getElementById('vs-stage').value;
  if(!stageId) return toast('Select a draft first.');
  try {
    const res = await callMcp('virtual_studio', {
      action: 'inspect', stageId, service: 'Workspace', includeSource: true,
    });
    const data = mcpStructured(res);
    if(res && res.isError) {
      virtualReport('vs-report', res);
      return;
    }
    const workspace = data.services && data.services.Workspace;
    if(workspace) {
      document.getElementById('vs-tree').value = JSON.stringify({
        name: 'Workspace', className: 'Workspace',
        properties: workspace.properties || {}, children: workspace.children || [],
      }, null, 2);
      document.getElementById('vs-name').value = data.name || document.getElementById('vs-name').value;
      ACTIVE_VIRTUAL_EDITOR_STAGE = stageId;
      ACTIVE_VIRTUAL_EDITOR_HASH = data.contentHash || '';
    }
    ACTIVE_VIRTUAL_HASH = data.contentHash || ACTIVE_VIRTUAL_HASH;
    virtualReport('vs-report', { ...data, services: {
      loadedIntoEditor: Boolean(workspace), serviceNames: workspace ? ['Workspace'] : [],
    }});
  } catch(err) { document.getElementById('vs-report').textContent = String(err); }
}

async function simulateVirtualStage(){
  const stageId = document.getElementById('vs-stage').value;
  if(!stageId) return toast('Select a draft first.');
  const report = document.getElementById('vs-report');
  report.textContent = 'Running offline static preflight…';
  try {
    const res = await callMcp('virtual_studio', { action: 'simulate', stageId });
    virtualReport('vs-report', res);
    if(!res.isError) {
      ACTIVE_VIRTUAL_HASH = mcpStructured(res).contentHash || ACTIVE_VIRTUAL_HASH;
      await refreshVirtualStages(stageId, true);
    }
    tick();
  } catch(err) { report.textContent = String(err); }
}

async function renderVirtualStage(){
  const stageId = document.getElementById('vs-stage').value;
  if(!stageId) return toast('Select a draft first.');
  const report = document.getElementById('vs-report');
  report.textContent = 'Rendering an offline draft preview…';
  try {
    const res = await callMcp('virtual_studio', {
      action: 'render', stageId,
      preset: document.getElementById('vs-preset').value,
      quality: document.getElementById('vs-quality').value,
      width: 680, height: 360, includeHud: true,
    });
    const image = (res && res.content || []).find(item => item.type === 'image' && item.data);
    if(image) {
      const img = document.getElementById('vs-preview');
      img.src = `data:${image.mimeType || 'image/png'};base64,${image.data}`;
      img.style.display = 'block';
      ACTIVE_VIRTUAL_RENDER_STAGE = stageId;
      ACTIVE_VIRTUAL_RENDER_HASH = mcpStructured(res).contentHash || '';
    }
    virtualReport('vs-report', res);
    if(!res.isError) ACTIVE_VIRTUAL_HASH = mcpStructured(res).contentHash || ACTIVE_VIRTUAL_HASH;
  } catch(err) { report.textContent = String(err); }
}

async function exportVirtualStage(){
  const stageId = document.getElementById('vs-stage').value;
  if(!stageId) return toast('Select a draft first.');
  try {
    const res = await callMcp('virtual_studio', { action: 'export', stageId });
    virtualReport('vs-report', res);
    if(!res.isError) await refreshVirtualStages(stageId, true);
  } catch(err) { document.getElementById('vs-report').textContent = String(err); }
}

async function deleteVirtualStage(){
  const stageId = document.getElementById('vs-stage').value;
  if(!stageId) return toast('Select a draft first.');
  const stage = VIRTUAL_STAGES.find(item => item.stageId === stageId);
  if(!window.confirm(`Delete local draft “${stage ? stage.name : stageId}”? This cannot be undone.`)) return;
  try {
    const res = await callMcp('virtual_studio', { action: 'delete', stageId });
    virtualReport('vs-report', res);
    if(!res.isError) {
      if(ACTIVE_VIRTUAL_EDITOR_STAGE === stageId) {
        ACTIVE_VIRTUAL_EDITOR_STAGE = '';
        ACTIVE_VIRTUAL_EDITOR_HASH = '';
      }
      await refreshVirtualStages('');
    }
  } catch(err) { document.getElementById('vs-report').textContent = String(err); }
}

async function publishVirtualStage(){
  const stageId = document.getElementById('vs-stage').value;
  const out = document.getElementById('vs-publish-report');
  const approved = document.getElementById('vs-confirm-upload').checked;
  if(!stageId) return toast('Select a draft first.');
  if(!approved) { out.textContent = 'Check the explicit upload authorization box before calling Open Cloud.'; return; }
  const stage = VIRTUAL_STAGES.find(item => item.stageId === stageId);
  if(!stage || stage.simulationStatus !== 'passed') {
    out.textContent = 'Run a fresh passing static preflight for this exact draft before uploading.';
    return;
  }
  const universeId = Number(document.getElementById('vs-universe').value);
  const placeId = Number(document.getElementById('vs-place').value);
  if(!Number.isSafeInteger(universeId) || universeId <= 0 || !Number.isSafeInteger(placeId) || placeId <= 0) {
    out.textContent = 'Enter positive integer Universe ID and Place ID values.';
    return;
  }
  const versionType = document.getElementById('vs-version-type').value;
  if(versionType === 'Published' && !window.confirm('This uploads a Published place version and may affect the live experience. Continue?')) return;
  out.textContent = 'Rechecking the stage hash and preflight before Open Cloud upload…';
  try {
    const args = {
      stageId, expectedHash: stage.contentHash || ACTIVE_VIRTUAL_HASH,
      universeId, placeId, versionType, confirmPublish: true,
    };
    const retry = confirmationRetryParams('publish_staged_place', args);
    const res = await callMcp('publish_staged_place', args, retry);
    rememberToolConfirmation('publish_staged_place', args, res);
    if(res.resultType === 'input_required') {
      const info = mcpStructured(res);
      out.textContent = JSON.stringify({ ...info,
        nextStep: 'Approve this request in the Ops Console confirmation queue, then click Upload reviewed stage again to retry this exact hash-pinned call.'
      }, null, 2);
    } else {
      virtualReport('vs-publish-report', res);
    }
    if(!res.isError) await refreshVirtualStages(stageId, true);
  } catch(err) { out.textContent = String(err); }
}

function onChangeAnimationPreset(){
  const isCustom = document.getElementById('anim-preset').value === 'custom';
  const tracks = document.getElementById('anim-tracks');
  tracks.style.display = isCustom ? 'block' : 'none';
}

async function buildAnimationClip(){
  const preset = document.getElementById('anim-preset').value;
  const args = {
    preset,
    name: (document.getElementById('anim-name').value || '').trim(),
    previewTime: Number(document.getElementById('anim-time').value || 0),
    installInStudio: document.getElementById('anim-install').checked,
  };
  if(preset === 'custom') {
    try { args.tracks = JSON.parse(document.getElementById('anim-tracks').value || '[]'); }
    catch(err) { document.getElementById('anim-summary').textContent = 'Custom tracks JSON: ' + String(err); return; }
  }
  const summary = document.getElementById('anim-summary');
  summary.textContent = 'Building and sampling clip…';
  try {
    const retry = confirmationRetryParams('build_rig_animation', args);
    const res = await callMcp('build_rig_animation', args, retry);
    rememberToolConfirmation('build_rig_animation', args, res);
    const data = mcpStructured(res);
    document.getElementById('anim-module').value = data.moduleSource || '';
    ACTIVE_ANIMATION_MODULE = data.moduleSource || '';
    document.getElementById('anim-pose').textContent = JSON.stringify(data.sampledPose || data, null, 2);
    if(res.resultType === 'input_required') {
      summary.textContent = `Human approval required for the Studio write (request ${data.requestId || 'pending'}). Approve it in Ops, then click Build / sample clip again to retry the same request.`;
    } else {
      summary.textContent = res.isError
        ? 'Tool response: ' + JSON.stringify(data)
        : `${data.name || 'Clip'} · ${data.keyframeCount || 0} keyframes · ${data.duration || 0}s · syntax: ${(data.syntaxCheck || {}).status || 'not reported'}${data.studioPath ? ' · installed at ' + data.studioPath : ''}`;
    }
    tick();
  } catch(err) { summary.textContent = String(err); }
}

function copyAnimationModule(){
  return copyText(ACTIVE_ANIMATION_MODULE || document.getElementById('anim-module').value || '');
}

/* -- P5-U2: one MCP config per transport -------------------------------------
   There used to be a single "Streamable HTTP (Local or Tunnel)" snippet built from
   `tunnel-url input || window.location.origin`, so with no tunnel running it handed
   out a *localhost* URL under a heading that said tunnel. Pasted into a remote
   agent's client that fails with a connection error which says nothing about the
   tunnel being down. Each transport now builds only the URL it means, and the
   tunnel one refuses to guess. */
let LAST_TUNNEL = { state: 'unknown', publicUrl: '' };

function mcpEndpoint(base){
  return String(base || '').replace(/\/+$/, '') + '/mcp';
}

function stdioMcpConfig(){
  const mcpPath = (BOOT.mcpServerPath || 'roblox-bridge/mcp_server.py').replace(/\\/g, '/');
  return { mcpServers: { 'roblox-studio': {
    command: 'python',
    args: [mcpPath, '--auto-install-plugin'],
    env: { BRIDGE_URL: window.location.origin }
  } } };
}

function localHttpMcpConfig(){
  return { mcpServers: { 'roblox-studio-http': {
    type: 'http',
    url: mcpEndpoint(window.location.origin),
    headers: { Authorization: 'Bearer ' + (getToken() || '<YOUR_BRIDGE_TOKEN>') }
  } } };
}

function tunnelHttpMcpConfig(url){
  return { mcpServers: { 'roblox-studio-tunnel': {
    type: 'http',
    url: mcpEndpoint(url),
    headers: { Authorization: 'Bearer ' + (getToken() || '<YOUR_BRIDGE_TOKEN>') }
  } } };
}

/* The tunnel card reflects the *live* tunnel from /api/ops, falling back to a URL
   the operator typed into Handoff. With neither, it says so instead of
   emitting a config that cannot work. */
function renderTunnelConfig(){
  const pre = document.getElementById('cfg-http-tunnel');
  const statePill = document.getElementById('cfg-tunnel-state');
  if(!pre) return;
  const typed = (document.getElementById('tunnel-url') || {}).value;
  const url = LAST_TUNNEL.publicUrl || String(typed || '').trim();
  const online = LAST_TUNNEL.state === 'online';
  if(statePill){
    statePill.textContent = url ? (online ? 'tunnel online' : 'url set · ' + LAST_TUNNEL.state)
                                : 'tunnel ' + LAST_TUNNEL.state;
    statePill.className = 'pill ' + (url && online ? 'on' : (url ? 'ro' : 'off'));
  }
  pre.textContent = url
    ? JSON.stringify(tunnelHttpMcpConfig(url), null, 2)
    : 'No public tunnel URL is known.\n\nStart the tunnel in Operations (or paste its URL\ninto Handoff), then copy this.\n\nThis card deliberately does not fall back to '
      + window.location.origin + ': a config labelled "tunnel" that points at localhost\nfails on the remote client with an error that never mentions the tunnel.';
}

function renderConfigsAndCommands(){
  const mcpPath = (BOOT.mcpServerPath || 'roblox-bridge/mcp_server.py').replace(/\\/g, '/');
  const tok = getToken() || '<YOUR_BRIDGE_TOKEN>';

  document.getElementById('cfg-cli').textContent =
`# Claude Code
claude mcp add roblox-studio -- python "${mcpPath}" --auto-install-plugin

# OpenAI Codex CLI
codex mcp add roblox-studio -- python "${mcpPath}" --auto-install-plugin`;

  document.getElementById('cfg-http-local').textContent = JSON.stringify(localHttpMcpConfig(), null, 2);
  renderTunnelConfig();

  document.getElementById('cfg-json').textContent = JSON.stringify({
    mcpServers: {
      "roblox-studio": {
        command: "python",
        args: [mcpPath, "--auto-install-plugin"],
        env: { BRIDGE_URL: window.location.origin }
      }
    }
  }, null, 2);

  document.getElementById('cfg-ro').textContent = JSON.stringify({
    mcpServers: {
      "roblox-studio-inspector": {
        command: "python",
        args: [mcpPath, "--read-only"],
        env: { BRIDGE_URL: window.location.origin }
      }
    }
  }, null, 2);

  const cmds = [
    [".\\ab.ps1 health", "Check bridge health, connected peers & MCP status"],
    [".\\ab.ps1 ping", "Round-trip ping to active Roblox Studio peer"],
    [".\\ab.ps1 state", "Full Studio state (PlaceId, memory, FPS, undo state)"],
    [".\\ab.ps1 survey", "Map entire open place to survey.json"],
    [".\\ab.ps1 tree Workspace --depth 3", "Inspect DataModel hierarchy to depth 3"],
    [".\\ab.ps1 search Spawn --root Workspace", "Search instances by name/class/tag/attribute"],
    [".\\ab.ps1 grep RemoteEvent --root ReplicatedStorage", "Search code across all scripts in Studio"],
    [".\\ab.ps1 read ServerScriptService.Main --start 1 --end 90 --numbers", "Read script slice with line numbers"],
    [".\\ab.ps1 edit ServerScriptService.Main --old \"DEBUG = false\" --new \"DEBUG = true\" --replace", "Surgical edit + bust ModuleScript cache"],
    [".\\ab.ps1 check ./src", "Offline Luau bytecode + undefined-global check"],
    [".\\ab.ps1 drift ./src ServerScriptService.App", "Compare local folder vs Studio via exact 32-bit FNV-1a"],
    [".\\ab.ps1 sync ./src ServerScriptService.App", "Validate + snapshot + atomic single-undo sync to Studio"],
    [".\\ab.ps1 import-image ./icon.png --target StarterGui --apply-mode screen_gui", "Import PNG/JPG into repo + Studio directly"],
    [".\\ab.ps1 gen-image icon_coin --size 128 --target StarterGui --apply-mode screen_gui", "Generate crisp procedural icon/texture PNG"],
    [".\\ab.ps1 viewport --preset perspective --out viewport.png", "Render shaded 3D Workspace + HUD PNG frame"],
    [".\\ab.ps1 audit-3d --fix-unanchored --snap-floating", "Audit & auto-fix unanchored/floating 3D geometry & spawns"],
    [".\\ab.ps1 export-place --out StarterPlace.rbxlx", "Export full live Studio place (or offline starter place) to .rbxlx"],
    [".\\ab.ps1 icons \"shield\" --pack lucide_fill", "Search 4,811 cloud icons across Stud, Lucide Outline & Lucide Filled"],
    [".\\ab.ps1 system liveops/codes", "Install any of 14 drop-in LiveOps / Monetization / Data systems"],
    [".\\ab.ps1 import-audio click_001.wav --target SoundService", "Import any of 45 CC0 WAVs or custom audio straight into Studio"],
    [".\\ab.ps1 audit-ui --path StarterGui", "Lint responsive UI bounds across Desktop, Tablet & Mobile"],
    [".\\ab.ps1 export-rbxmx StarterGui --out ./ui.rbxmx", "Export live Studio hierarchy to .rbxmx XML model file"],
    [".\\ab.ps1 template full_stud_ui_suite", "Install full HUD + Shop + Daily + Rebirth + Index + Economy"],
    [".\\ab.ps1 install-module all --parent ReplicatedStorage.Shared", "Install all 35 reusable Luau modules (StudUI, ModernUI, WidgetKit, etc.)"],
    [".\\ab.ps1 prefab ui_minimap_radar", "Browse and spawn any of the 36 prefabs, including Minimap Radar / Ability Hotbar / Quest NPC / Kenney Shop"],
    [".\\ab.ps1 scenario --mode play --server-code \"return {ok=true}\"", "Run automated Play Solo test & stop cleanly"]
  ];
  document.getElementById('cmd-list').innerHTML = cmds.map(([c, d]) => `
    <div class="cmd-row">
      <code>${esc(c)}</code>
      <span class="cmd-desc">${esc(d)}</span>
      <button class="sm" ${actData('copyText', c)}>Copy</button>
    </div>`).join('');
}

function renderPrompts(){
  const placeName = (LAST_STATE.studio && LAST_STATE.studio.place) ? LAST_STATE.studio.place : 'my open Roblox place';
  const placeId = (LAST_STATE.studio && LAST_STATE.studio.place_id) ? LAST_STATE.studio.place_id : 0;
  const dir = BOOT.bridgeDir || 'roblox-bridge';
  const tok = getToken() || '<PASTE_BRIDGE_TOKEN>';
  /* P5-U2: this is the *tunnel* handoff prompt, so it used to fall back to this
     page's origin — a remote agent told "Base URL: http://127.0.0.1:8077" gets a
     connection refused and no hint that the tunnel was never started. Prefer the
     live tunnel from /api/ops, then a URL the operator typed, then a placeholder
     that cannot be mistaken for something that works. */
  const typedUrl = String((document.getElementById('tunnel-url') || {}).value || '').trim();
  const pubUrl = (LAST_TUNNEL.publicUrl || typedUrl || '<NO_TUNNEL_URL: start it in Operations>')
    .replace(/\/+$/, '');

  const prompts = [
    {
      title: "1. Next-Agent Handoff: HANDS MODE (Local Terminal Relay, No Tunnel Needed)",
      sub: "Best when the next AI agent is in a cloud sandbox without tunnel access and you paste command outputs.",
      body:
`We are working on a Roblox Studio project (${placeName}${placeId ? ', PlaceId ' + placeId : ''}).
Roblox Studio MCP Bridge v__BRIDGE_VERSION__ is already running locally on my machine at ${window.location.origin} (directory: \`${dir}\`).

Use **HANDS MODE**: give me exact commands to run in PowerShell from \`${dir}\` using \`.\\ab.ps1 <subcommand>\` (or \`python arena_studio.py <subcommand>\`), and I will paste the output back.

Available high-signal commands:
- \`.\\ab.ps1 state\` / \`.\\ab.ps1 survey\` / \`.\\ab.ps1 tree Workspace --depth 3\`
- \`.\\ab.ps1 grep "<pattern>" --root game\` / \`.\\ab.ps1 read <Studio.Script.Path> --start 1 --end 120 --numbers\`
- \`.\\ab.ps1 check <local_folder_or_lua_file>\` (runs offline luau-compile + luau-analyze undefined-global check: ALWAYS run before pushing edits!)
- \`.\\ab.ps1 drift <local_dir> <Studio.Root>\` & \`.\\ab.ps1 sync <local_dir> <Studio.Root>\` (validates + snapshots + syncs in 1 Ctrl+Z step)
- \`.\\ab.ps1 edit <Studio.Script.Path> --old "..." --new "..." --replace\`
- \`.\\ab.ps1 scenario --mode play --server-code "..." --client-code "..."\`

Start by running a quick recon (\`.\\ab.ps1 state\` and \`.\\ab.ps1 survey\`) so you have ground truth of the open place before making changes.`
    },
    {
      title: "2. Next-Agent Handoff: Direct Tunnel / Streamable HTTP MCP + REST",
      sub: "Best when sharing a Cloudflare Quick Tunnel (`python setup.py --tunnel`) or local HTTP connection with an agent.",
      body:
`Connect directly to my live Roblox Studio Bridge & MCP Server:
- Base URL: ${pubUrl}
- Auth Header: \`Authorization: Bearer ${tok}\` (or \`X-Arena-Token: ${tok}\`)
- Native MCP Streamable HTTP Endpoint: \`POST ${pubUrl}/mcp\` (MCP tools, bundled skills, multimodal 3D viewport vision, 3D physics auditor, runtime mesh capability probe, .rbxlx place export, 14 LiveOps/Monetization systems, 520 3D models, 3,705 raster images + 50 LDR skies (300 cube faces), 45 CC0 WAVs, 4,811 cloud icons)
- Agent Onboarding & Live State Endpoint: \`GET ${pubUrl}/api/agent-guide\`
- Built-in Repo Kit: call \`browse_kit\` for bundled skills, 35 modules, 6 templates, 36 prefabs, 3,705 images, 50 LDR sky panoramas, 520 models, and 45 CC0 audio files. Use \`search_assets\` for paginated type/category/source/license/provenance filters; exact Git blob matches and pack-level attestations are distinguished. Send supported images/audio/models into Studio with \`import_image\`, \`import_audio\`, and \`import_rbxmx\`.

Rules of engagement:
1. Inspect live ground truth first (\`get_studio_state\`, \`survey_place\` with \`includeSource=false\`, and \`browse_kit\`).
2. **Import UI from Web & Dashboard**: You can import UI directly from the Web (HTML/CSS/Tailwind/SVG/JSON) and from the Control Center Dashboard using \`import_ui_from_web\` (or \`POST ${pubUrl}/api/ui/import-web\`).
3. **Prioritize 3D Meshes over Blocky Primitives**: Always prefer 3D meshes (\`spawn_kit_mesh\`, \`import_rbxmx\`, \`MeshPart\`, \`SpecialMesh\`, and the 520-model CC0 catalog) over basic blocky \`Part\` primitives.
4. **De-Slop & Visual Clarity**: Never use AI-slop artifacts such as em-dashes (\`—\`), robotic filler connectors (\`Furthermore\`, \`Moreover\`, \`Delve\`, \`Tapestry\`), or wall-of-text dumps. Pair HUD labels/buttons with iconography and run \`de_slop_audit\`.
5. **Direct Operator Live Chat**: Watch for \`operatorLiveChat\` injected into tool responses and reply immediately using \`operator_chat(action="reply", message="...")\`.
6. Validate Luau edits with \`luau_check\` before writing, and create a rollback point via \`manage_snapshots(action="create")\` before multi-script changes.
7. Pass \`replaceInstance=true\` when modifying \`ModuleScript\`s that may already be cached by \`require()\`.
8. Verify behaviour via \`run_playtest_scenario\` across \`server\` and \`client\` DataModels and check \`get_console_output\` for zero errors.
9. Run \`self_test\` before completion; Studio-only scratch checks are \`no_peer\` skips when no peer is connected, never passes.
10. Use \`mesh_capabilities\` to probe runtime APIs. A Studio version string is not proof of EditableMesh support; report the actual probe result and limitations.
11. Run \`python3 -B tools/verify_licences.py\` before asset changes are accepted. Do not present pack-level attestations as exact file matches, or LDR skies/placeholders as HDRIs/rendered mesh previews.`
    },
    {
      title: "3. Generic Prompt: Full Place Recon & Architecture Map (Read-Only Safe)",
      sub: "Drop into any existing or unfamiliar Roblox place to get a complete architecture breakdown first.",
      body:
`Survey my currently open Roblox Studio place without modifying anything yet:
1. Call \`get_studio_state\` and \`survey_place(includeSource=false)\`.
2. Inspect the hierarchy of \`Workspace\`, \`ReplicatedStorage\`, \`ServerScriptService\`, \`ServerStorage\`, \`StarterPlayer\`, and \`StarterGui\`.
3. Read key entry-point scripts and shared \`ModuleScript\`s with \`script_read\`, and map every \`RemoteEvent\` / \`RemoteFunction\` / \`CollectionService\` tag.
4. Give me a clear architecture map, entry points, data flow between Server and Client, and top improvement opportunities before we change anything.`
    },
    {
      title: "4. Generic Prompt: Build a Complete Feature + Playtest Verification Loop",
      sub: "End-to-end engineering workflow using 3D instance building, verified Luau scripts, and automated Play Solo checks.",
      body:
`I want to build the following feature in my open Roblox Studio place:
[DESCRIBE FEATURE HERE: e.g. an interactive shop / round system / obby checkpoint / ability tool]

Follow this exact loop:
1. Survey existing services/remotes/tags first so naming and structure match the place.
2. Create a safety snapshot with \`manage_snapshots(action="create")\`.
3. Build any needed 3D models/UI/remotes with \`build_tree\` (using clean hierarchy, anchored parts where appropriate, attributes/tags).
4. Check all Luau code with \`luau_check\`, then write/edit scripts using \`write_script\` or \`multi_edit\` (\`replaceInstance=true\` on ModuleScripts).
5. Run \`run_playtest_scenario(mode="play", serverCode=..., clientCode=...)\` and check \`get_console_output\` to verify everything works cleanly with zero warnings or errors.`
    },
    {
      title: "5. Generic Prompt: Diagnose & Fix a Runtime Bug",
      sub: "Uses console cursors, cross-script grep, fresh module isolation, and surgical edits.",
      body:
`Help me track down and fix a bug in my Roblox Studio place:
Symptom: [DESCRIBE WHAT HAPPENS OR PASTE ERROR MESSAGE]

Workflow:
1. Check recent logs with \`get_console_output\` and search relevant code across the whole place with \`script_grep\` and \`script_search\`.
2. Inspect any referenced instances/properties/attributes/tags in the tree with \`inspect_instance\` and \`get_properties\`.
3. Isolate module logic with \`require_fresh\` or reproduce in live Play mode with \`run_playtest_scenario\`.
4. Explain the exact root cause, apply a minimal surgical fix with \`multi_edit\` (after \`luau_check\`), and re-run the playtest scenario to prove the fix.`
    },
    {
      title: "6. Generic Prompt: Audit Place Security, Performance & Code Quality",
      sub: "Finds unvalidated Remotes, embedded free-model scripts, unanchored physics leaks, and undefined globals.",
      body:
`Run a full technical audit of my open Roblox place (read-only first: do not modify anything until I approve):
1. Security: find every \`RemoteEvent\` / \`RemoteFunction\` and audit all \`OnServerEvent\` / \`OnServerInvoke\` handlers for missing server-side type, range, cooldown, and ownership validation; scan \`Workspace\` for unexpected embedded \`Script\`s.
2. Static quality: run \`luau_check\` on scripts to flag syntax issues, undefined globals, or unused variables.
3. Physics & scene health: check total instance/part counts, unanchored parts without constraints, duplicate scripts via \`compare_instances\`, and live memory/FPS from \`get_studio_state\`.
4. Present a prioritized report grouped into Critical, Medium, and Polish fixes.`
    }
  ];

  const grid = document.getElementById('prompt-grid');
  window.__PROMPTS = prompts.map(p => p.body);
  LAST_PROMPTS = window.__PROMPTS;
  setArenaFocus(ARENA_FOCUS, prompts[ARENA_FOCUS] ? prompts[ARENA_FOCUS].title : '');
  grid.innerHTML = prompts.map((p, idx) => `
    <div class="prompt-card">
      <div class="prompt-head">
        <div><h3>${esc(p.title)}</h3><div class="sub">${esc(p.sub)}</div></div>
        <button class="primary sm" ${actData('copyPrompt', idx)}>Copy Prompt</button>
      </div>
      <pre>${esc(p.body)}</pre>
    </div>`).join('');
  renderConfigsAndCommands();
}

function renderTips(){
  const tips = [
    ["Edit vs Server vs Client DataModels",
     "During Play Solo (F5) or Run (F8), BOTH the Edit DataModel and Play Server DataModel stay alive simultaneously. Always target `dm='edit'` for permanent edits to the place, `dm='server'` to inspect/test live server state, and `dm='client'` to inspect local UI, camera, or player state via the silent RemoteFunction relay."],
    ["Busting Cached ModuleScripts (`require()`)",
     "Luau caches `require(moduleScript)` per DataModel lifetime. Editing `.Source` alone won't reload already-required tables. Pass `replaceInstance: true` on `write_script` / `multi_edit` (or `--replace` in CLI), or test edits in a clean sandbox clone with `require_fresh`."],
    ["Always Pre-Flight Luau with `luau_check`",
     "In non-strict Luau, deleting a helper function leaves callers compiling cleanly while crashing at runtime with `attempt to call a nil value`. `luau_check` runs both `luau-compile` and `luau-analyze` to catch undefined globals before code ever reaches Studio."],
    ["Open Script Editor Tabs & >200 KB Scripts",
     "The bridge uses `ScriptEditorService:GetEditorSource` and `UpdateSourceAsync` with CRLF -> LF normalization instead of raw `.Source` assignment, safely supporting scripts over 200 KB and keeping open Studio tabs synchronized without cursor corruption."],
    ["Single-Step Undo (`Ctrl+Z`) + Multi-Script Snapshots",
     "Every mutating tool wraps inside a `ChangeHistoryService` recording so one `Ctrl+Z` in Studio undoes an entire build or batch sync. Before sweeping refactors, call `manage_snapshots(action='create')` for instant 1-command rollback."],
    ["Toolbox Asset Review Boundary",
     "`insert_asset` strips embedded `Script` / `LocalScript` / `ModuleScript` containers by default (`stripScripts: true`). This removes Lua scripts only; it does not verify the creator, provenance, licence/permission, dependencies or non-script content. Stage an identified external asset in `ServerStorage`, inspect it and confirm rights before reuse: an asset ID is not a safety or rights check."],
    ["Zero-Drift Local Folder <-> Studio Workflow",
     "`drift_and_sync` computes identical 53-bit-safe 32-bit FNV-1a hashes in Python and Luau. Always run `mode='check'` first to inspect modified/local-only/studio-only scripts before running `mode='push'` or `mode='pull'`."],
    ["Keyboard Shortcuts (P5-U3)",
     "`/` focuses a visible search field, or opens the section with the first search field if this tab has none, `r` re-reads the bridge (jobs, ops, posture, fleet, bus), `g` then `o` opens Operations, and `g` then `w` opens the Workflow canvas. Arrow keys, Home and End move through grouped tabs when the tab strip is focused. None of these shortcuts fire while you are typing in a field or with Ctrl/Cmd/Alt held, so Ctrl+R remains the browser's reload."],
    ["Workflow Canvas: push and pull agent work",
     "One board of every agent and task: agents on the left, tasks in queued / active / blocked / needs-review / done lanes, with the assignment and dependency edges drawn between them. It is not a read-only picture: **push** work onto an agent (Push work, or a card's Assign / Directive controls), **pull** a finished result off the board into the tray, then Approve it or Request changes. Drag cards to place them (the layout is remembered per browser, and Auto layout puts them back). `GET`/`POST /api/workflow` and the `workflow_board` MCP tool hit the same board, so an agent and the operator see identical state."],
    ["Security Posture Panel (Operations)",
     "The first card in Operations is `GET /api/policy`: the same `policy_report()` behind `mcp://bridge/policy` and `bridge_ops {\"action\":\"policy\"}`, so the three cannot disagree. The red banner fires only on `auth.mode == \"open\"` or `confirmGate.mode == \"off\"`; everything else is a colour-coded risk row with its fix. `riskLevel` is the worst *actionable* finding, so `ok` never hides a review or info row. If the report cannot be read the panel says UNAVAILABLE instead of keeping stale numbers, because green cards that no longer describe the bridge are worse than none."],
    ["MCP Config Per Transport (MCP Setup)",
     "Three configs, each with the URL it actually means: `stdio` (python + `mcp_server.py`, for Claude Code / Cursor / Claude Desktop), Streamable HTTP for *this machine* (the origin this page was served from), and Streamable HTTP for the *public tunnel* (the live URL from `/api/ops`). The tunnel card refuses to fall back to localhost: a config labelled tunnel that points at 127.0.0.1 fails remotely with an error that never mentions the tunnel."],
    ["Why the Bridge Runs on Your Machine (Not Inside Cloud Preview URLs)",
     "Cloud sandbox preview hosts require browser session headers that Roblox Studio `HttpService` cannot attach. Running `server.py` locally on `:8077` works out-of-the-box for all local MCP clients, and adding `--tunnel` exposes `/mcp` + `/api/*` cleanly when a remote cloud agent needs direct access."]
  ];
  document.getElementById('tips-grid').innerHTML = tips.map(([t, b]) => `
    <div class="card"><h3>${esc(t)}</h3><p style="margin:6px 0 0;color:#b6c0cb">${esc(b)}</p></div>`).join('');
}

async function uploadBrowserImage(){
  const fileInput = document.getElementById('img-file');
  const out = document.getElementById('img-import-out');
  if(!fileInput.files || !fileInput.files[0]){
    out.textContent = 'Select a .png, .jpg, or .bmp file first.';
    return;
  }
  const f = fileInput.files[0];
  out.textContent = 'Encoding & importing ' + f.name + '...';
  const dataUrl = await new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(reader.result);
    reader.onerror = reject;
    reader.readAsDataURL(f);
  });
  try {
    const res = await callMcp('import_image', {
      base64Data: dataUrl,
      name: document.getElementById('img-name').value.trim() || f.name.replace(/\.[^.]+$/, ''),
      targetPath: document.getElementById('img-target').value.trim() || undefined,
      applyMode: document.getElementById('img-mode').value,
      useEditableImage: true,
      syncAssetsModule: true
    });
    out.textContent = JSON.stringify(res.structuredContent || res, null, 2);
    loadKitGallery();
    tick();
  } catch (e) { out.textContent = String(e); }
}

let ALL_KIT_IMAGES = [];
let ALL_KIT_MODELS = [];
let ALL_KIT_AUDIO = [];
let ACTIVE_PACK = 'all';
let ACTIVE_ASSET_TYPE = 'any';
let ASSET_PAGE = 0;
const ASSET_PAGE_SIZE = 72;
let ACTIVE_CLOUD_CAT = '';
let ACTIVE_ATMO_PRESET = 'BloodMoon';

async function installAllModules(){
  const out = document.getElementById('kit-action-out');
  out.textContent = 'Installing all 25 Luau modules -> ReplicatedStorage.Shared...';
  try {
    const res = await callMcp('install_kit_module', { module: 'all', parent: 'ReplicatedStorage.Shared' });
    out.textContent = JSON.stringify(res.structuredContent || res, null, 2);
    tick();
  } catch (e) { out.textContent = String(e); }
}

async function installSingleModule(mname){
  const out = document.getElementById('kit-action-out');
  out.textContent = 'Installing Luau module ' + mname + ' -> ReplicatedStorage.Shared...';
  try {
    const res = await callMcp('install_kit_module', { module: mname, parent: 'ReplicatedStorage.Shared' });
    out.textContent = JSON.stringify(res.structuredContent || res, null, 2);
    toast('Installed module ' + mname);
    tick();
  } catch (e) { out.textContent = String(e); }
}

async function inspectSingleModule(mname){
  const out = document.getElementById('kit-action-out');
  out.textContent = 'Loading module ' + mname + '.lua...';
  try {
    const r = await apiFetch('/api/kit/catalog?category=modules&item=' + encodeURIComponent(mname));
    const d = await r.json();
    out.textContent = d.content || JSON.stringify(d, null, 2);
  } catch (e) { out.textContent = String(e); }
}

async function runMechanicBuilder(installInStudio){
  const mech = (document.getElementById('mechanic-select') && document.getElementById('mechanic-select').value) || 'horror-director';
  const meta = document.getElementById('mechanic-meta');
  const out = document.getElementById('kit-action-out');
  try {
    if(installInStudio){
      out.textContent = 'Installing gameplay mechanic ' + mech + ' into Studio...';
      const res = await callMcp('build_gameplay_mechanic', { mechanic: mech, installInStudio: true });
      const d = res.structuredContent || res;
      out.textContent = JSON.stringify(d, null, 2);
      toast('Installed gameplay mechanic: ' + mech);
      tick();
      return;
    }
    const r = await apiFetch('/api/kit/catalog?format=full');
    const cat = await r.json();
    const b = (cat.mechanicBundles || []).find(x => x.name === mech);
    if(b && meta){
      meta.innerHTML = `<strong>${esc(b.name)}</strong>: ${esc(b.description)} &bull; System: <code>${esc(b.system||'none')}</code> &bull; Prefab: <code>${esc(b.prefab||'none')}</code> &bull; Modules: <code>${esc((b.modules||[]).join(', '))}</code>`;
    }
  } catch (e) {
    if(meta) meta.textContent = String(e);
  }
}

async function applyAtmospherePreset(presetName, sendToStudio){
  ACTIVE_ATMO_PRESET = presetName || 'BloodMoon';
  document.querySelectorAll('#atmo-preset-btns button').forEach(b => {
    b.classList.toggle('primary', b.textContent.trim() === ACTIVE_ATMO_PRESET);
  });
  const meta = document.getElementById('atmo-meta');
  if(meta) meta.textContent = `Preset: ${ACTIVE_ATMO_PRESET} (Atmosphere + ColorCorrectionEffect + BloomEffect)`;
  if(sendToStudio){
    const out = document.getElementById('kit-action-out');
    out.textContent = 'Applying atmosphere preset ' + ACTIVE_ATMO_PRESET + ' to Studio Lighting...';
    try {
      const res = await callMcp('configure_atmosphere_fx', { preset: ACTIVE_ATMO_PRESET, intensity: 1.0, applyToStudio: true });
      out.textContent = JSON.stringify(res.structuredContent || res, null, 2);
      toast('Applied ' + ACTIVE_ATMO_PRESET + ' to Lighting');
      tick();
    } catch (e) { out.textContent = String(e); }
  }
}

function drawDungeonCanvas(rooms, corridors){
  const cv = document.getElementById('dungeon-canvas');
  if(!cv || !cv.getContext) return;
  const ctx = cv.getContext('2d');
  ctx.clearRect(0, 0, cv.width, cv.height);
  if(!rooms || !rooms.length) return;
  let minX = Infinity, maxX = -Infinity, minZ = Infinity, maxZ = -Infinity;
  rooms.forEach(r => {
    const [cx, , cz] = r.center;
    const [w, , d] = r.size;
    minX = Math.min(minX, cx - w); maxX = Math.max(maxX, cx + w);
    minZ = Math.min(minZ, cz - d); maxZ = Math.max(maxZ, cz + d);
  });
  const spanX = Math.max(40, maxX - minX);
  const spanZ = Math.max(40, maxZ - minZ);
  const pad = 22;
  const scale = Math.min((cv.width - pad * 2) / spanX, (cv.height - pad * 2) / spanZ);
  const toScreen = (x, z) => [
    pad + (x - minX) * scale,
    pad + (z - minZ) * scale
  ];
  const roleColors = {
    spawn: '#3fb97c', normal: '#5e6e82', treasure: '#d29922',
    puzzle: '#6aa6ff', saferoom: '#8dc6af', boss: '#eb4b4b'
  };
  (corridors || []).forEach(c => {
    const ra = rooms[c.from - 1];
    const rb = rooms[c.to - 1];
    if(!ra || !rb) return;
    const [x1, y1] = toScreen(ra.center[0], ra.center[2]);
    const [x2, y2] = toScreen(rb.center[0], rb.center[2]);
    ctx.save();
    ctx.strokeStyle = c.isLoop ? 'rgba(255,200,87,0.75)' : 'rgba(92,200,255,0.65)';
    ctx.lineWidth = c.isLoop ? 1.8 : 2.6;
    if(c.isLoop) ctx.setLineDash([4, 4]);
    ctx.beginPath(); ctx.moveTo(x1, y1); ctx.lineTo(x2, y2); ctx.stroke();
    ctx.restore();
  });
  rooms.forEach(r => {
    const [sx, sy] = toScreen(r.center[0], r.center[2]);
    const rw = Math.max(14, r.size[0] * scale);
    const rd = Math.max(14, r.size[2] * scale);
    ctx.fillStyle = 'rgba(15, 22, 34, 0.92)';
    ctx.strokeStyle = roleColors[r.role] || '#5e6e82';
    ctx.lineWidth = 2;
    ctx.fillRect(sx - rw / 2, sy - rd / 2, rw, rd);
    ctx.strokeRect(sx - rw / 2, sy - rd / 2, rw, rd);
    ctx.fillStyle = roleColors[r.role] || '#e2e8f0';
    ctx.font = 'bold 10px ui-monospace, monospace';
    ctx.textAlign = 'center';
    ctx.fillText(String(r.id) + ':' + r.role.slice(0, 4), sx, sy + 3);
  });
}

async function previewDungeonLayout(buildInStudio){
  const seed = parseInt((document.getElementById('dungeon-seed') && document.getElementById('dungeon-seed').value) || '2026', 10) || 2026;
  const roomCount = Math.max(3, Math.min(28, parseInt((document.getElementById('dungeon-rooms') && document.getElementById('dungeon-rooms').value) || '10', 10) || 10));
  const theme = (document.getElementById('dungeon-theme') && document.getElementById('dungeon-theme').value) || 'horror_mansion';
  try {
    const res = await callMcp('generate_dungeon_layout', { seed, roomCount, theme, buildInStudio: Boolean(buildInStudio) });
    const d = res.structuredContent || res;
    drawDungeonCanvas(d.rooms || [], d.corridors || []);
    const meta = document.getElementById('dungeon-meta');
    if(meta){
      meta.innerHTML = `Seed <code>${d.seed}</code> · <strong>${d.roomCount}</strong> rooms · <strong>${d.corridorCount}</strong> corridors (MST + escape loops) · Reachable: <strong>${d.allRoomsReachable ? '100%' : 'partial'}</strong>`;
    }
    if(buildInStudio){
      document.getElementById('kit-action-out').textContent = JSON.stringify(d, null, 2);
      toast('Generated 3D dungeon in Studio!');
      tick();
    }
  } catch (e) {
    // Deterministic client-side fallback preview if offline/unauthenticated
    const rooms = [];
    const corridors = [];
    for(let i = 0; i < roomCount; i++){
      const angle = (i / roomCount) * Math.PI * 2;
      const rad = 45 + (i % 2) * 24;
      const roles = ['spawn', 'normal', 'treasure', 'puzzle', 'saferoom', 'boss'];
      const role = i === 0 ? 'spawn' : (i === roomCount - 1 ? 'boss' : roles[(i % 4) + 1]);
      rooms.push({ id: i + 1, role, center: [Math.cos(angle) * rad, 0, Math.sin(angle) * rad], size: [24, 14, 24] });
      if(i > 0) corridors.push({ from: i, to: i + 1, isLoop: false });
    }
    if(roomCount > 3) corridors.push({ from: 1, to: roomCount, isLoop: true });
    drawDungeonCanvas(rooms, corridors);
  }
}

function playSynthAudio(preset){
  const player = document.getElementById('sfx-player');
  player.src = '/api/kit/synth-audio/' + encodeURIComponent(preset) + '.wav';
  player.currentTime = 0;
  player.play().catch(_ => {});
}

async function sendSynthAudioToStudio(preset){
  const out = document.getElementById('kit-action-out');
  out.textContent = 'Synthesizing procedural WAV ' + preset + ' -> SoundService...';
  try {
    const res = await callMcp('synthesize_sound_effect', { preset, targetPath: 'SoundService', saveToRepo: false });
    out.textContent = JSON.stringify(res.structuredContent || res, null, 2);
    toast('Synthesized & installed ' + preset);
    tick();
  } catch (e) { out.textContent = String(e); }
}

async function sendProceduralPresetToStudio(preset){
  toast('Generating procedural shader ' + preset + ' -> StarterGui...');
  await quickTool('generate_procedural_image', {
    preset,
    name: preset,
    saveToRepo: false,
    targetPath: 'StarterGui',
    applyMode: 'screen_gui'
  });
}

async function importRbxmxModelToStudio(relModel){
  const out = document.getElementById('kit-action-out');
  out.textContent = 'Importing 3D .rbxmx model ' + relModel + ' -> Workspace...';
  try {
    const res = await callMcp('import_rbxmx', { repoModel: relModel, parent: 'Workspace' });
    out.textContent = JSON.stringify(res.structuredContent || res, null, 2);
    toast('Imported ' + relModel + ' into Workspace!');
    tick();
  } catch (e) { out.textContent = String(e); }
}

async function installTemplateUI(tname){
  const out = document.getElementById('kit-action-out');
  out.textContent = 'Installing template ' + tname + ' (modules + ScreenGuis in StarterGui + runtime controllers)...';
  try {
    const res = await callMcp('install_template', { template: tname });
    out.textContent = JSON.stringify(res.structuredContent || res, null, 2);
    toast('Installed ' + tname + ' into Studio!');
    tick();
  } catch (e) { out.textContent = String(e); }
}

async function spawnKitPrefab(name){
  const out = document.getElementById('kit-action-out');
  out.textContent = 'Spawning prefab ' + name + '...';
  try {
    const res = await callMcp('spawn_prefab', { prefab: name });
    out.textContent = JSON.stringify(res.structuredContent || res, null, 2);
    toast('Spawned ' + name);
    tick();
  } catch (e) { out.textContent = String(e); }
}

async function importRepoAssetToStudio(relPath){
  toast('Sending ' + relPath + ' to Studio...');
  await quickTool('import_image', {
    repoAsset: relPath,
    targetPath: 'StarterGui',
    applyMode: 'screen_gui',
    useEditableImage: true
  });
}

async function spawnCloudIconPreview(uri, label){
  toast('Spawning cloud icon ' + label + ' in StarterGui...');
  await quickTool('build_tree', {
    parent: 'StarterGui',
    tree: [{
      name: 'CloudIconPreview',
      className: 'ScreenGui',
      replaceExisting: true,
      properties: { ResetOnSpawn: false },
      children: [{
        name: label.replace(/[^A-Za-z0-9_]/g, '_') || 'Icon',
        className: 'ImageLabel',
        properties: {
          AnchorPoint: { __t: 'Vector2', v: [0.5, 0.5] },
          Position: { __t: 'UDim2', v: [0.5, 0, 0.5, 0] },
          Size: { __t: 'UDim2', v: [0, 128, 0, 128] },
          BackgroundTransparency: 0.25,
          Image: uri
        }
      }]
    }]
  });
}

function setRegistryAssetType(atype){
  ACTIVE_ASSET_TYPE = atype || 'any';
  ASSET_PAGE = 0;
  ['any', 'image', 'sky', 'model', 'audio'].forEach(k => {
    const b = document.getElementById('atype-' + k);
    if(b) b.classList.toggle('primary', k === ACTIVE_ASSET_TYPE);
  });
  renderFilteredAssets();
}

function stepAssetPage(delta){
  ASSET_PAGE = Math.max(0, ASSET_PAGE + delta);
  renderFilteredAssets();
}

function selectPack(pack){
  ACTIVE_PACK = pack;
  ASSET_PAGE = 0;
  document.querySelectorAll('#asset-pack-pills button').forEach(b => {
    b.classList.toggle('primary', b.dataset.pack === pack);
  });
  renderFilteredAssets();
}

function renderFilteredAssets(){
  const q = (document.getElementById('asset-search').value || '').trim().toLowerCase();
  const combined = [];

  if(ACTIVE_ASSET_TYPE === 'any' || ACTIVE_ASSET_TYPE === 'image' || ACTIVE_ASSET_TYPE === 'sky'){
    ALL_KIT_IMAGES.forEach(im => {
      const isSky = im.pack === 'arena_skies' || im.thumbnailKind === 'equirectangular-panorama';
      if(ACTIVE_ASSET_TYPE === 'sky' && !isSky) return;
      if(ACTIVE_ASSET_TYPE === 'image' && isSky) return;
      if(ACTIVE_PACK !== 'all' && im.pack !== ACTIVE_PACK) return;
      if(q && !(im.relPath.toLowerCase().includes(q) || im.name.toLowerCase().includes(q) || String(im.category||'').toLowerCase().includes(q))) return;
      combined.push({ kind: isSky ? 'sky' : 'image', data: im });
    });
  }
  if(ACTIVE_ASSET_TYPE === 'any' || ACTIVE_ASSET_TYPE === 'model'){
    ALL_KIT_MODELS.forEach(m => {
      const packName = 'model_' + (m.pack || 'featured');
      if(ACTIVE_PACK !== 'all' && ACTIVE_PACK !== packName && ACTIVE_PACK !== m.pack) return;
      if(q && !(m.fileName.toLowerCase().includes(q) || m.name.toLowerCase().includes(q))) return;
      combined.push({ kind: 'model', data: m });
    });
  }
  if(ACTIVE_ASSET_TYPE === 'any' || ACTIVE_ASSET_TYPE === 'audio'){
    ALL_KIT_AUDIO.forEach(a => {
      if(ACTIVE_PACK !== 'all' && ACTIVE_PACK !== 'audio_cc0') return;
      if(q && !(a.fileName.toLowerCase().includes(q) || a.name.toLowerCase().includes(q))) return;
      combined.push({ kind: 'audio', data: a });
    });
  }

  const maxPage = Math.max(0, Math.ceil(combined.length / ASSET_PAGE_SIZE) - 1);
  if(ASSET_PAGE > maxPage) ASSET_PAGE = maxPage;
  const start = ASSET_PAGE * ASSET_PAGE_SIZE;
  const pageItems = combined.slice(start, start + ASSET_PAGE_SIZE);

  const pageMeta = document.getElementById('asset-page-meta');
  if(pageMeta){
    pageMeta.textContent = combined.length
      ? `Showing ${start + 1}–${Math.min(combined.length, start + pageItems.length)} of ${combined.length.toLocaleString()} matching licensed assets (Page ${ASSET_PAGE + 1} of ${maxPage + 1})`
      : 'No assets match the current filter.';
  }
  const prevBtn = document.getElementById('asset-prev-btn');
  const nextBtn = document.getElementById('asset-next-btn');
  if(prevBtn) prevBtn.disabled = ASSET_PAGE <= 0;
  if(nextBtn) nextBtn.disabled = ASSET_PAGE >= maxPage;

  document.getElementById('asset-gallery').innerHTML = pageItems.map(entry => {
    if(entry.kind === 'model'){
      const m = entry.data;
      const thumbUrl = m.thumbnailPath ? `/api/kit/thumbnail/${esc(m.thumbnailPath)}` : '';
      return `
        <div class="card" style="padding:10px;display:flex;flex-direction:column;align-items:center;gap:6px;text-align:center">
          <div style="width:76px;height:76px;display:flex;align-items:center;justify-content:center;background:#0d131d;border:1px solid var(--border);border-radius:8px;padding:4px;overflow:hidden">
            ${thumbUrl ? `<img src="${thumbUrl}" alt="${esc(m.name)}" loading="lazy" style="max-width:66px;max-height:66px;object-fit:contain" data-hide-on-error>` : `<span class="sub">3D .rbxmx</span>`}
          </div>
          <div style="font-size:10px;color:var(--accent)">3D Model &bull; ${esc(m.pack||'featured')}</div>
          <div style="font-size:9px;color:var(--muted)">CC0-1.0 &bull; ${(m.bytes/1024).toFixed(1)} KB</div>
          <code style="font-size:11px;word-break:break-all">${esc(m.name)}</code>
          <div style="display:flex;gap:4px">
            <button class="sm" ${actData("copyText", m.fileName)}>Path</button>
            <button class="sm primary" ${actData("importRbxmxModelToStudio", m.fileName)}>Spawn</button>
          </div>
        </div>`;
    }
    if(entry.kind === 'audio'){
      const a = entry.data;
      const thumbUrl = a.thumbnailPath ? `/api/kit/thumbnail/${esc(a.thumbnailPath)}` : '';
      return `
        <div class="card" style="padding:10px;display:flex;flex-direction:column;align-items:center;gap:6px;text-align:center">
          <div style="width:110px;height:52px;display:flex;align-items:center;justify-content:center;background:#0d131d;border:1px solid var(--border);border-radius:8px;padding:4px;overflow:hidden">
            ${thumbUrl ? `<img src="${thumbUrl}" alt="${esc(a.name)}" loading="lazy" style="width:100%;height:100%;object-fit:contain">` : `<span class="sub">WAV</span>`}
          </div>
          <div style="font-size:10px;color:var(--green)">CC0 Audio &bull; ${(a.bytes/1024).toFixed(1)} KB</div>
          <code style="font-size:11px;word-break:break-all">${esc(a.name)}</code>
          <div style="display:flex;gap:4px">
            <button class="sm" ${actData("playBrowserAudio", a.fileName)}>&#9654;</button>
            <button class="sm" ${actData("copyText", a.localUri)}>URI</button>
            <button class="sm primary" ${actData("sendAudioToStudio", a.fileName)}>Send</button>
          </div>
        </div>`;
    }
    const im = entry.data;
    return `
      <div class="card" style="padding:10px;display:flex;flex-direction:column;align-items:center;gap:6px;text-align:center">
        <div style="width:76px;height:76px;display:flex;align-items:center;justify-content:center;background:repeating-conic-gradient(#161d29 0% 25%, #0d121a 0% 50%) 50% / 14px 14px;border-radius:8px;padding:6px">
          <img src="/api/kit/image/${esc(im.relPath)}" alt="${esc(im.name)}" loading="lazy" style="max-width:62px;max-height:62px;image-rendering:auto">
        </div>
        <div style="font-size:10px;color:var(--muted)">${esc(im.pack)} &middot; ${esc(im.category||im.pack)}</div>
        <div style="font-size:9px;color:var(--muted);max-width:100%;overflow-wrap:anywhere">${esc(im.license||'CC0-1.0')} &middot; ${esc(im.provenance||'verified')}</div>
        <code style="font-size:11px;word-break:break-all">${esc(im.name)}</code>
        <div style="display:flex;gap:4px">
          <button class="sm" ${actData("copyText", im.localUri)}>URI</button>
          <button class="sm primary" ${actData("importRepoAssetToStudio", im.relPath)}>Send</button>
        </div>
      </div>`;
  }).join('');
}

let ACTIVE_ICON_PACK = 'all';
let ACTIVE_PREVIEW_VP = 'desktop';
let LAST_UI_AUDIT = null;

function playBrowserAudio(fname){
  const player = document.getElementById('sfx-player');
  player.src = '/api/kit/audio/' + encodeURIComponent(fname);
  player.currentTime = 0;
  player.play().catch(_ => {});
}

async function sendAudioToStudio(fname){
  const out = document.getElementById('kit-action-out');
  out.textContent = 'Installing CC0 audio ' + fname + ' -> SoundService...';
  try {
    const res = await callMcp('import_audio', { repoAudio: fname, targetPath: 'SoundService' });
    out.textContent = JSON.stringify(res.structuredContent || res, null, 2);
    toast('Installed Sound ' + fname + ' in SoundService');
    tick();
  } catch (e) { out.textContent = String(e); }
}

async function installDropinSystemUI(sysName){
  const out = document.getElementById('kit-action-out');
  out.textContent = 'Installing drop-in system ' + sysName + ' -> ReplicatedStorage.Shared + ServerScriptService + StarterPlayerScripts...';
  try {
    const res = await callMcp('install_dropin_system', { system: sysName });
    out.textContent = JSON.stringify(res.structuredContent || res, null, 2);
    toast('Installed system ' + sysName);
    tick();
  } catch (e) { out.textContent = String(e); }
}

async function exportLiveRbxmx(){
  const p = (document.getElementById('export-rbxmx-path').value || 'StarterGui').trim();
  const out = document.getElementById('kit-action-out');
  out.textContent = 'Exporting ' + p + ' -> .rbxmx XML model file...';
  try {
    const res = await callMcp('export_rbxmx', { path: p });
    out.textContent = JSON.stringify(res.structuredContent || res, null, 2);
    toast('Exported ' + p + ' to .rbxmx');
  } catch (e) { out.textContent = String(e); }
}

function switchPreviewViewport(vp){
  ACTIVE_PREVIEW_VP = vp;
  ['desktop', 'tablet', 'mobile'].forEach(k => {
    const b = document.getElementById('vp-btn-' + k);
    if(b) b.classList.toggle('primary', k === vp);
  });
  renderUiPreviewStage();
}

async function runUiPreviewAndAudit(){
  const raw = document.getElementById('ui-audit-src').value || 'prefab:ui_kenney_shop_window';
  const args = raw.startsWith('prefab:')
    ? { prefab: raw.slice('prefab:'.length) }
    : { path: raw.slice('studio:'.length) };
  try {
    const res = await callMcp('audit_ui_layout', args);
    LAST_UI_AUDIT = res.structuredContent || null;
    renderUiPreviewStage();
  } catch (e) {
    document.getElementById('ui-issues-list').innerHTML = `<div class="sub">${esc(String(e))}</div>`;
  }
}

function renderUiPreviewStage(){
  if(!LAST_UI_AUDIT || !LAST_UI_AUDIT.viewports) return;
  const rep = LAST_UI_AUDIT.viewports[ACTIVE_PREVIEW_VP] || LAST_UI_AUDIT.viewports.desktop;
  if(!rep) return;
  const maxStageW = 540;
  const scale = Math.min(1, maxStageW / rep.width);
  const stage = document.getElementById('ui-preview-stage');
  stage.style.width = Math.round(rep.width * scale) + 'px';
  stage.style.height = Math.round(rep.height * scale) + 'px';

  stage.innerHTML = (rep.elements || []).map(el => {
    const [x, y, w, h] = el.rect;
    let imgHtml = '';
    if(el.image && el.image.startsWith('rbxasset://arena_assets/')){
      const rel = el.image.slice('rbxasset://arena_assets/'.length);
      imgHtml = `<img src="/api/kit/image/${esc(rel)}" style="width:100%;height:100%;object-fit:fill;display:block;pointer-events:none">`;
    }
    const txtHtml = el.text != null && el.text !== ''
      ? `<span style="position:relative;z-index:2;color:${esc(el.textColor||'#fff')};font-size:${Math.max(8, Math.round((el.textSize||14)*scale))}px;font-weight:700;padding:0 4px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis">${esc(el.text)}</span>`
      : '';
    return `<div ${actDataOn('showUiStageMeta', 'mouseover', `${el.path} (${el.className}) \u2014 [${x}, ${y}, ${w}x${h}px]`)}
      style="position:absolute;left:${(x*scale).toFixed(1)}px;top:${(y*scale).toFixed(1)}px;width:${Math.max(2, w*scale).toFixed(1)}px;height:${Math.max(2, h*scale).toFixed(1)}px;background:${esc(el.bg||'transparent')};border:${esc(el.border||'1px solid rgba(88,166,255,0.22)')};border-radius:${Math.round((el.radius||0)*scale)}px;display:flex;align-items:center;justify-content:center;overflow:hidden;box-sizing:border-box">
      ${imgHtml ? `<div style="position:absolute;inset:0">${imgHtml}</div>` : ''}${txtHtml}
    </div>`;
  }).join('');

  const allIssues = Object.values(LAST_UI_AUDIT.viewports).flatMap(v => v.issues || []);
  document.getElementById('ui-issues-title').textContent =
    `Layout Lint Report: ${allIssues.length === 0 ? '0 Issues Across All 3 Devices!' : allIssues.length + ' Advisory / Overflow Notes'}`;
  document.getElementById('ui-issues-list').innerHTML = allIssues.length === 0
    ? '<div class="pill on" style="display:inline-block">Clean responsive bounds across Desktop, Tablet &amp; Mobile</div>'
    : allIssues.map(iss => `
      <div class="card" style="padding:8px 10px">
        <div style="display:flex;gap:6px;align-items:center">
          <span class="pill ${iss.severity==='error'?'off':'ro'}" style="font-size:10px;padding:1px 7px">${esc(iss.viewport)} &bull; ${esc(iss.code)}</span>
          <code style="font-size:11px">${esc(iss.path)}</code>
        </div>
        <div class="sub" style="margin-top:4px">${esc(iss.message)}</div>
      </div>`).join('');
}

let ACTIVE_3D_PRESET = 'perspective';
let ACTIVE_3D_HUD = false;
let ACTIVE_3D_LABELS = true;
let ACTIVE_3D_GRID = true;
let ACTIVE_3D_YAW = 0;
let ACTIVE_3D_PITCH = 0;
let ACTIVE_3D_ZOOM = 1.0;

function renderAuditReportUI(d, labelPrefix){
  if(!d) return;
  const prefix = labelPrefix ? (labelPrefix + ' • ') : '';
  document.getElementById('scene-audit-summary').textContent =
    `${prefix}Audited ${d.totalPartsAudited||0} parts. Errors: ${d.errorCount||0}, Warnings: ${d.warningCount||0}` +
    (d.autoFixedUnanchored ? ` (Auto-anchored ${d.autoFixedUnanchored}!)` : '') +
    (d.autoSnappedFloating ? ` (Snapped ${d.autoSnappedFloating}!)` : '');
  const issues = d.issues || [];
  document.getElementById('scene-audit-list').innerHTML = issues.length === 0
    ? '<div class="pill on" style="display:inline-block">All 3D geometry grounded, anchored &amp; spawn-clear!</div>'
    : issues.map(iss => `
      <div class="cmd-row" style="flex-direction:column;align-items:flex-start;gap:3px">
        <div><span class="pill ${iss.severity==='error'?'off':'ro'}" style="font-size:10px;padding:1px 7px">${esc(iss.code)}</span> <code style="font-size:11px">${esc(iss.path)}</code></div>
        <div class="sub">${esc(iss.message)}</div>
      </div>`).join('');
}

async function refresh3DViewport(preset){
  if(preset) ACTIVE_3D_PRESET = preset;
  ['perspective', 'iso_ne', 'iso_nw', 'top_blueprint', 'front'].forEach(k => {
    const b = document.getElementById('cam-' + k);
    if(b) b.classList.toggle('primary', k === ACTIVE_3D_PRESET);
  });
  const srcSel = document.getElementById('vp3d-source');
  const source = (srcSel && srcSel.value) || 'studio:Workspace';
  const quality = (document.getElementById('vp3d-quality') && document.getElementById('vp3d-quality').value) || 'balanced';
  const seed = parseInt((document.getElementById('dungeon-seed') && document.getElementById('dungeon-seed').value) || '2026', 10) || 2026;
  const theme = (document.getElementById('dungeon-theme') && document.getElementById('dungeon-theme').value) || 'horror_mansion';

  // 1. If targeting live Studio and a Studio peer is online, try MCP capture_viewport first
  if(source.startswith ? source.startswith('studio:') : source.indexOf('studio:') === 0){
    const studioPath = source.slice('studio:'.length) || 'Workspace';
    try {
      const res = await callMcp('capture_viewport', {
        path: studioPath,
        preset: ACTIVE_3D_PRESET,
        includeHud: ACTIVE_3D_HUD,
        showLabels: ACTIVE_3D_LABELS,
        overlays: { grid: ACTIVE_3D_GRID, labels: ACTIVE_3D_LABELS },
        yaw: ACTIVE_3D_YAW,
        pitch: ACTIVE_3D_PITCH,
        zoom: ACTIVE_3D_ZOOM,
        quality,
        width: 680,
        height: 360
      });
      const imgItem = (res && res.content || []).find(c => c.type === 'image');
      const sc = (res && res.structuredContent) || {};
      if(!res.isError && imgItem && imgItem.data){
        document.getElementById('live-viewport-img').src = 'data:image/png;base64,' + imgItem.data;
        document.getElementById('live-viewport-meta').textContent =
          `Live Studio (${studioPath}) • ${sc.quality || quality} quality • Camera: ${sc.cameraPreset} [${(sc.cameraPosition||[]).join(', ')}] • Visible parts: ${sc.partsVisible ?? sc.partsRendered ?? 0}/${sc.partsTotal ?? sc.partsRendered ?? 0} • Frustum-culled: ${sc.partsCulledByView || 0} • Budget-pruned: ${sc.partsPrunedForQuality || 0} • Faces: ${sc.facesRasterized||0} • Render: ${sc.renderMs ?? '·'} ms • HUD widgets: ${sc.hudElementsComposited||0}`;
        return;
      }
    } catch(_){}
  }

  // 2. Render via /api/kit/viewport-preview (live Studio or deterministic 3D showcase/prefab/dungeon fallback)
  try {
    const qs = new URLSearchParams({
      source,
      preset: ACTIVE_3D_PRESET,
      includeHud: ACTIVE_3D_HUD ? '1' : '0',
      showLabels: ACTIVE_3D_LABELS ? '1' : '0',
      showGrid: ACTIVE_3D_GRID ? '1' : '0',
      quality,
      yaw: String(ACTIVE_3D_YAW),
      pitch: String(ACTIVE_3D_PITCH),
      zoom: String(ACTIVE_3D_ZOOM),
      seed: String(seed),
      theme,
      width: '680',
      height: '360'
    });
    const r = await apiFetch('/api/kit/viewport-preview?' + qs.toString());
    const d = await r.json();
    if(d && d.imageBase64){
      document.getElementById('live-viewport-img').src = 'data:image/png;base64,' + d.imageBase64;
      const sc = d.meta || {};
      document.getElementById('live-viewport-meta').textContent =
        `${d.sourceLabel || source} • ${sc.quality || quality} quality • Camera: ${sc.cameraPreset} [${(sc.cameraPosition||[]).join(', ')}] • Visible parts: ${sc.partsVisible ?? sc.partsRendered ?? 0}/${sc.partsTotal ?? sc.partsRendered ?? 0} • Frustum-culled: ${sc.partsCulledByView || 0} • Budget-pruned: ${sc.partsPrunedForQuality || 0} • Faces: ${sc.facesRasterized||0} • Render: ${sc.renderMs ?? '·'} ms • HUD widgets: ${sc.hudElementsComposited||0}`;
      if(d.audit){
        renderAuditReportUI(d.audit, d.isFallback ? 'Offline Showcase' : '');
      }
    }
  } catch(e){
    document.getElementById('live-viewport-meta').textContent = String(e);
  }
}

function onChange3DSource(){
  ACTIVE_3D_YAW = 0;
  ACTIVE_3D_PITCH = 0;
  ACTIVE_3D_ZOOM = 1.0;
  refresh3DViewport();
}

function orbit3DCamera(dYaw, dPitch, zoomMult){
  ACTIVE_3D_YAW = (ACTIVE_3D_YAW + (dYaw || 0)) % 360;
  ACTIVE_3D_PITCH = Math.max(-65, Math.min(65, ACTIVE_3D_PITCH + (dPitch || 0)));
  if(zoomMult && zoomMult !== 1){
    ACTIVE_3D_ZOOM = Math.max(0.3, Math.min(3.0, +(ACTIVE_3D_ZOOM * zoomMult).toFixed(2)));
  }
  refresh3DViewport();
}

function reset3DCamera(){
  ACTIVE_3D_YAW = 0;
  ACTIVE_3D_PITCH = 0;
  ACTIVE_3D_ZOOM = 1.0;
  refresh3DViewport('perspective');
}

function toggle3DHud(){
  ACTIVE_3D_HUD = !ACTIVE_3D_HUD;
  const b = document.getElementById('btn-hud-toggle');
  if(b){
    b.textContent = 'HUD: ' + (ACTIVE_3D_HUD ? 'ON' : 'OFF');
    b.classList.toggle('primary', ACTIVE_3D_HUD);
  }
  refresh3DViewport();
}

function toggle3DLabels(){
  ACTIVE_3D_LABELS = !ACTIVE_3D_LABELS;
  const b = document.getElementById('btn-labels-toggle');
  if(b){
    b.textContent = 'Labels: ' + (ACTIVE_3D_LABELS ? 'ON' : 'OFF');
    b.classList.toggle('primary', ACTIVE_3D_LABELS);
  }
  refresh3DViewport();
}

function toggle3DGrid(){
  ACTIVE_3D_GRID = !ACTIVE_3D_GRID;
  const b = document.getElementById('btn-grid-toggle');
  if(b){
    b.textContent = 'Grid: ' + (ACTIVE_3D_GRID ? 'ON' : 'OFF');
    b.classList.toggle('primary', ACTIVE_3D_GRID);
  }
  refresh3DViewport();
}

async function run3DSceneAudit(fixUnanchored, snapFloating){
  const srcSel = document.getElementById('vp3d-source');
  const source = (srcSel && srcSel.value) || 'studio:Workspace';
  try {
    if(source.indexOf('studio:') === 0){
      const studioPath = source.slice('studio:'.length) || 'Workspace';
      const res = await callMcp('audit_3d_scene', {
        path: studioPath,
        autoFixUnanchored: Boolean(fixUnanchored),
        snapFloating: Boolean(snapFloating)
      });
      if(!res.isError && res.structuredContent){
        renderAuditReportUI(res.structuredContent, `Live Studio (${studioPath})`);
        if(fixUnanchored || snapFloating) refresh3DViewport();
        return;
      }
    }
    const r = await apiFetch('/api/kit/viewport-preview?source=' + encodeURIComponent(source));
    const d = await r.json();
    if(d && d.audit){
      renderAuditReportUI(d.audit, d.sourceLabel || source);
    }
  } catch(e){
    document.getElementById('scene-audit-summary').textContent = String(e);
  }
}

function setIconPack(pk){
  ACTIVE_ICON_PACK = pk;
  ['all', 'stud', 'lucide', 'lucide_fill'].forEach(k => {
    const b = document.getElementById('pk-' + k);
    if(b) b.classList.toggle('primary', k === pk);
  });
  ACTIVE_CLOUD_CAT = '';
  searchCloudIconsUI('');
}

async function searchCloudIconsUI(catOverride){
  if(catOverride !== undefined) ACTIVE_CLOUD_CAT = catOverride;
  const q = (document.getElementById('cloud-icon-q').value || '').trim();
  try {
    const qs = new URLSearchParams({ query: q, pack: ACTIVE_ICON_PACK, limit: '36' });
    if(ACTIVE_CLOUD_CAT) qs.set('category', ACTIVE_CLOUD_CAT);
    const r = await apiFetch('/api/kit/cloud-icons?' + qs.toString());
    const d = await r.json();
    const cats = d.categories || {};
    document.getElementById('cloud-icon-cats').innerHTML =
      `<button class="sm ${ACTIVE_CLOUD_CAT===''?'primary':''}" ${actData("searchCloudIconsUI", "")}>All (${d.totalCatalogIcons||4811})</button>` +
      Object.entries(cats).map(([c, n]) =>
        `<button class="sm ${ACTIVE_CLOUD_CAT===c?'primary':''}" ${actData("searchCloudIconsUI", c)}>${esc(c)} (${n})</button>`
      ).join('');
    document.getElementById('cloud-icon-results').innerHTML = (d.icons || []).map(ic => `
      <div class="cmd-row" style="align-items:center;justify-content:space-between">
        <div style="min-width:0">
          <strong style="font-size:12px">${esc(ic.name)}</strong> <span class="sub">[${esc(ic.pack)}]</span>
          <div class="sub" style="font-size:11px;overflow:hidden;text-overflow:ellipsis">${esc(ic.path)} &bull; <code>${esc(ic.uri)}</code></div>
        </div>
        <div style="display:flex;gap:4px;flex-shrink:0">
          <button class="sm" ${actData("copyText", ic.uri)}>Copy</button>
          <button class="sm primary" ${actData("spawnCloudIconPreview", ic.uri, ic.name)}>Spawn</button>
        </div>
      </div>`).join('');
  } catch(_){}
}

async function loadKitGallery(){
  try {
    let data = {};
    try {
      const r = await apiFetch('/api/kit/catalog?category=all&format=full');
      if(r.ok) data = await r.json();
    } catch(_){}
    if(!data.images){
      const res = await callMcp('browse_kit', { category: 'all', format: 'full' });
      data = res.structuredContent || {};
    }

    const templates = data.templates || [];
    document.getElementById('template-list').innerHTML = templates.map(t => `
      <div class="cmd-row">
        <div><strong>${esc(t.title)}</strong> <code style="font-size:11px">${esc(t.name)}</code><div class="sub">${esc(t.description)}</div></div>
        <div class="spacer"></div>
        <button class="sm primary" ${actData("installTemplateUI", t.name)}>Install</button>
      </div>`).join('');

    const systems = data.systems || [];
    document.getElementById('dropin-system-list').innerHTML = systems.map(s => `
      <div class="cmd-row">
        <div><strong>${esc(s.system)}</strong> <span class="sub">(${s.scriptCount} scripts)</span><div class="sub">${esc(s.summary)}</div></div>
        <div class="spacer"></div>
        <button class="sm primary" ${actData("installDropinSystemUI", s.system)}>Install</button>
      </div>`).join('');

    const synthSpecs = data.audioSynthSpecs || [];
    const synthBox = document.getElementById('synth-audio-list');
    if(synthBox){
      synthBox.innerHTML = synthSpecs.map(s => `
        <div class="cmd-row" style="justify-content:space-between;padding:6px 8px;border-color:rgba(92,200,255,.3)">
          <div style="min-width:0">
            <code style="font-size:11px;color:var(--accent)">[Synth] ${esc(s.name)}</code>
            <div class="sub" style="font-size:10px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis">${esc(s.description||'')}</div>
          </div>
          <div style="display:flex;gap:4px;flex-shrink:0">
            <button class="sm" ${actData("playSynthAudio", s.name)}>&#9654;</button>
            <button class="sm primary" ${actData("sendSynthAudioToStudio", s.name)}>Send</button>
          </div>
        </div>`).join('');
    }

    const audios = data.audio || [];
    ALL_KIT_AUDIO = audios;
    document.getElementById('audio-list').innerHTML = audios.map(a => `
      <div class="cmd-row" style="justify-content:space-between;padding:6px 8px">
        <code style="font-size:11px">${esc(a.name)}</code>
        <div style="display:flex;gap:4px">
          <button class="sm" ${actData("playBrowserAudio", a.fileName)}>&#9654;</button>
          <button class="sm primary" ${actData("sendAudioToStudio", a.fileName)}>Send</button>
        </div>
      </div>`).join('');

    const presets = data.proceduralPresets || [];
    const presetBox = document.getElementById('procedural-preset-list');
    if(presetBox){
      presetBox.innerHTML = presets.map(p => `
        <div class="card" style="padding:8px;display:flex;flex-direction:column;align-items:center;gap:5px;text-align:center">
          <img src="/api/kit/procedural/${esc(p)}.png" alt="${esc(p)}" loading="lazy" style="width:48px;height:48px;border-radius:6px;background:#0d121a">
          <code style="font-size:10px;word-break:break-all">${esc(p)}</code>
          <button class="sm primary" ${actData("sendProceduralPresetToStudio", p)}>Send</button>
        </div>`).join('');
    }

    const modules = data.modules || [];
    const modBox = document.getElementById('module-list');
    if(modBox){
      modBox.innerHTML = modules.map(m => `
        <div class="cmd-row" style="justify-content:space-between;padding:6px 8px">
          <div><strong style="font-size:12px">${esc(m.name)}</strong> <span class="sub">${(m.bytes/1024).toFixed(1)}K</span></div>
          <div style="display:flex;gap:4px">
            <button class="sm" ${actData("inspectSingleModule", m.name)}>Code</button>
            <button class="sm primary" ${actData("installSingleModule", m.name)}>Install</button>
          </div>
        </div>`).join('');
    }

    const prefabs = data.prefabs || [];
    document.getElementById('prefab-list').innerHTML = prefabs.map(p => `
      <div class="cmd-row">
        <div><strong>${esc(p.name)}</strong> <span class="pill" style="font-size:10px;padding:1px 6px">${esc(p.category)}</span><div class="sub">${esc(p.description)}</div></div>
        <div class="spacer"></div>
        <button class="sm primary" ${actData("spawnKitPrefab", p.name)}>Spawn</button>
      </div>`).join('');

    ALL_KIT_IMAGES = data.images || [];
    ALL_KIT_MODELS = data.models || [];
    const totalLicensed = ALL_KIT_IMAGES.length + ALL_KIT_MODELS.length + ALL_KIT_AUDIO.length;
    const setKpi = (id, v) => { const el = document.getElementById(id); if(el) el.textContent = v.toLocaleString(); };
    setKpi('kit-cnt-assets', totalLicensed || 4320);
    setKpi('kit-cnt-icons', data.cloudIconsCount || 4811);
    setKpi('kit-cnt-modules', modules.length || 35);
    setKpi('kit-cnt-systems', systems.length || 27);
    setKpi('kit-cnt-prefabs', prefabs.length || 36);
    setKpi('kit-cnt-models', ALL_KIT_MODELS.length || 520);

    const catCounts = data.imageCategories || {};
    document.getElementById('asset-pack-pills').innerHTML =
      `<button class="sm ${ACTIVE_PACK==='all'?'primary':''}" data-pack="all" ${actData("selectPack", "all")}>All Sources (${totalLicensed})</button>` +
      Object.entries(catCounts).sort().map(([pack, cnt]) =>
        `<button class="sm ${ACTIVE_PACK===pack?'primary':''}" data-pack="${esc(pack)}" ${actData("selectPack", pack)}>${esc(pack)} (${cnt})</button>`
      ).join('') +
      `<button class="sm ${ACTIVE_PACK==='audio_cc0'?'primary':''}" data-pack="audio_cc0" ${actData("selectPack", "audio_cc0")}>audio_cc0 (${ALL_KIT_AUDIO.length})</button>`;

    renderFilteredAssets();
    searchCloudIconsUI('');
    runMechanicBuilder(false);
    previewDungeonLayout(false);
    runUiPreviewAndAudit();
    refresh3DViewport('perspective');
    run3DSceneAudit(false, false);
  } catch(_){}
}

function bindViewportInteractiveControls(){
  const stage = document.getElementById('live-viewport-stage');
  if(!stage || stage.__boundOrbit) return;
  stage.__boundOrbit = true;
  let dragging = false, startX = 0, startY = 0, baseYaw = 0, basePitch = 0;
  stage.addEventListener('pointerdown', e => {
    dragging = true;
    startX = e.clientX;
    startY = e.clientY;
    baseYaw = ACTIVE_3D_YAW;
    basePitch = ACTIVE_3D_PITCH;
    stage.style.cursor = 'grabbing';
    try { stage.setPointerCapture(e.pointerId); } catch(_){}
  });
  stage.addEventListener('pointermove', e => {
    if(!dragging) return;
    const dx = e.clientX - startX;
    const dy = e.clientY - startY;
    ACTIVE_3D_YAW = Math.round(baseYaw - dx * 0.55) % 360;
    ACTIVE_3D_PITCH = Math.max(-65, Math.min(65, Math.round(basePitch + dy * 0.45)));
  });
  const finishDrag = e => {
    if(!dragging) return;
    dragging = false;
    stage.style.cursor = 'grab';
    if(Math.abs(e.clientX - startX) > 3 || Math.abs(e.clientY - startY) > 3){
      refresh3DViewport();
    }
  };
  stage.addEventListener('pointerup', finishDrag);
  stage.addEventListener('pointercancel', finishDrag);
  stage.addEventListener('wheel', e => {
    e.preventDefault();
    const mult = e.deltaY > 0 ? 1.12 : 0.88;
    orbit3DCamera(0, 0, mult);
  }, { passive: false });
}

async function initBoot(){
  // Token precedence: ?token= / #token= in the URL (a one-time paste convenience
  // — it is stripped from the address bar with history.replaceState immediately
  // and never re-sent), then this browser's saved token, then whatever
  // /api/local-boot is willing to disclose (nothing, unless you are admin).
  try {
    const url = new URL(location.href);
    const fromQuery = url.searchParams.get('token') || (url.hash.indexOf('#token=') === 0 ? url.hash.slice(7) : '');
    if(fromQuery){
      setToken(fromQuery); storeToken(getToken());
      url.searchParams.delete('token');
      history.replaceState({}, '', url.pathname + (url.search || ''));
    }
  } catch(_){}
  if(!getToken()) setToken(readStoredToken());
  // No credential yet? Ask for a one-shot bootstrap ticket. The server only mints
  // one for a loopback navigation of this console, and only redeems it once, so
  // this cannot become "the local page has the owner token": an anonymous caller
  // never sees it, and a tunnel/LAN page is refused outright.
  if(!getToken()){
    try {
      const r = await fetch('/api/local-bootstrap', {
        method: 'POST', cache: 'no-store',
        headers: { 'Content-Type': 'application/json' },
        body: '{}',
      });
      if(r.ok){
        const boot = await r.json();
        if(boot.ticket){
          const rr = await fetch('/api/local-bootstrap', {
            method: 'POST', cache: 'no-store',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ ticket: boot.ticket }),
          });
          if(rr.ok){
            const got = await rr.json();
            if(got.token){ setToken(got.token); storeToken(got.token); }
          }
        }
      }
    } catch(_){}
  }
  try {
    // v6.1.0 (P0-S2): the boot endpoint no longer hands the owner token to an
    // unauthenticated caller, so send whatever this browser already has. An
    // admin credential still self-fills; anything less gets the banner.
    const r = await fetch('/api/local-boot', { cache:'no-store', headers: authHeaders() });
    BOOT = await r.json();
    if(BOOT.token && !getToken()){
      setToken(BOOT.token);
      storeToken(BOOT.token);
    }
    if(BOOT.authDisabled){ hideAuthBanner(); }
    else if(BOOT.tokenRequired && !getToken()){
      // The banner renders through textContent, so this stays plain text: no
      // markup can be injected here, and none is needed.
      showAuthBanner(BOOT.local ? 'This bridge is protected by a token'
                                : 'Opened from a tunnel or LAN address',
        'The bridge no longer hands out its owner token over HTTP. Paste the contents of '
        + 'roblox-bridge/bridge.token (printed by setup.py, or `python setup.py --token`) '
        + '\u2014 it is remembered in this browser afterwards.');
    } else if(BOOT.tokenWithheld && getToken() && BOOT.role !== 'admin'){
      showAuthBanner('Signed in with a limited token',
        'This credential is ' + (BOOT.role || 'read') + '-scoped, so admin surfaces stay locked. '
        + 'Paste the owner token from bridge.token for full access.');
    }
    filterTools();
  } catch(_){}
  bindViewportInteractiveControls();
  bindKeyboardShortcuts();
  applyViewPrefs();
  initPalette();
  refreshPolicy();
  renderTips();
  renderPrompts();
  refresh3DViewport('perspective');
  run3DSceneAudit(false, false);
  loadKitGallery();
  loadPluginDashboard();
}

async function loadPluginDashboard(){
  try {
    const r = await apiFetch('/api/plugin-status');
    const d = await r.json();
    const setEl = (id, v) => { const el = document.getElementById(id); if(el) el.textContent = v; };
    setEl('plg-bundled-ver', 'v' + (d.bundledPluginVersion || PAGE_VERSION));
    setEl('plg-peer-cnt', (d.onlinePeerCount || 0) + ' online');
    setEl('plg-compat-state', d.outdatedPeerCount > 0 ? (d.outdatedPeerCount + ' outdated') : 'All up-to-date');
    const ptActive = d.playtestState && d.playtestState.playtestActive;
    setEl('plg-playtest-state', ptActive ? 'RUNNING (' + (d.playtestState.serverPeersOnline || 0) + ' srv)' : 'Idle / Clean');
    const tel = d.livePluginTelemetry || {};
    setEl('plg-dockwidget', tel.dashboardAvailable ? 'DockWidget Ready' : (d.onlinePeerCount ? 'Toolbar Active' : 'Connect Studio'));
    setEl('plg-jobs-run', String(tel.jobsProcessed != null ? tel.jobsProcessed : 0));

    const ptb = document.getElementById('plg-peer-table');
    if(ptb){
      const peers = d.peers || [];
      if(!peers.length){
        ptb.innerHTML = '<tr><td colspan="5" class="empty">No Studio peers currently online. Open Roblox Studio with <code>ArenaBridge.lua</code> installed.</td></tr>';
      } else {
        ptb.innerHTML = peers.map(p => `<tr>
          <td><code>${esc(p.peerId)}</code></td>
          <td><code>${esc(p.dm)}</code></td>
          <td>${esc(p.place || '')}</td>
          <td><code>v${esc(p.pluginVersion || '?')}</code></td>
          <td class="${p.upToDate ? 's-done' : 's-error'}">${p.upToDate ? '&#10003; Current' : '&#9888; Update to v' + esc(d.bundledPluginVersion || PAGE_VERSION)}</td>
        </tr>`).join('');
      }
    }
    const tbox = document.getElementById('plg-telemetry-box');
    if(tbox){
      if(d.livePluginTelemetry){
        tbox.innerHTML = `Live In-Studio Telemetry: <strong>${d.livePluginTelemetry.jobsProcessed || 0}</strong> jobs processed (${d.livePluginTelemetry.jobsFailed || 0} errors) &bull; Last job: <code>${esc(d.livePluginTelemetry.lastJobType || 'none')}</code> (${d.livePluginTelemetry.lastJobMs || 0}ms) &bull; DockWidget UI: <strong>${d.livePluginTelemetry.dashboardAvailable ? 'Available' : 'N/A'}</strong>`;
      } else if(d.outdatedPeerCount > 0){
        tbox.innerHTML = `<span style="color:var(--warn)">Connected Studio is running an older plugin version. Click <strong>Download ArenaBridge.lua v${PAGE_VERSION}</strong> or <strong>Install to Local Studio</strong> and reload plugins in Roblox Studio.</span>`;
      } else {
        tbox.textContent = 'Connect a Roblox Studio Edit session to view live in-Studio plugin telemetry.';
      }
    }
  } catch(_){}
}

async function downloadPluginFile(){
  // v6.1.0 (P0-S2): this used to `window.open('/api/plugin/download?token=…')`,
  // which put a credential in a URL (history, proxy logs, Referer) *and* handed
  // back the owner token baked into the plugin. The route is admin-only now and
  // bakes a short-TTL write token, so we fetch it with headers and hand the body
  // to the browser as a blob.
  const out = document.getElementById('plg-action-out');
  try {
    toast(`Requesting pre-configured ArenaBridge.lua v${PAGE_VERSION}…`);
    const r = await apiFetch('/api/plugin/download');
    if(!r.ok){
      let detail = '';
      try { detail = (await r.json()).error || ''; } catch(_){}
      const msg = r.status === 403
        ? `Admin token required to mint a plugin credential (HTTP 403). ${detail}`.trim()
        : `Plugin download failed: HTTP ${r.status} ${detail}`.trim();
      if(out) out.textContent = msg;
      toast(msg);
      return;
    }
    const text = await r.text();
    const blob = new Blob([text], { type: 'text/x-lua;charset=utf-8' });
    const href = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = href;
    a.download = 'ArenaBridge.lua';
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(href), 4000);
    if(out) out.textContent = 'ArenaBridge.lua downloaded. It carries a dedicated write token '
      + '(not your owner credential) that expires in 24h. Revoke it any time from the Ops console.';
    toast('ArenaBridge.lua downloaded');
  } catch(err){
    const msg = `Plugin download failed: ${err.message}`;
    if(out) out.textContent = msg;
    toast(msg);
  }
}

async function installLocalPluginUI(){
  const out = document.getElementById('plg-action-out');
  if(out) out.textContent = `Installing ArenaBridge.lua v${PAGE_VERSION} into local Studio Plugins folder…`;
  try {
    const r = await apiFetch('/api/plugin-status', {
      method: 'POST',
      body: JSON.stringify({ action: 'install_local' })
    });
    const d = await r.json();
    if(out) out.textContent = JSON.stringify(d, null, 2);
    toast(d.installedToOsPlugins ? `Installed ArenaBridge.lua v${PAGE_VERSION} to local Studio Plugins!` : 'Local Studio Plugins folder not found on this host. Use the Download button instead.');
    loadPluginDashboard();
  } catch(e){
    if(out) out.textContent = String(e);
  }
}

async function forceStopPlaytestUI(){
  toast('Force-stopping active playtest & evicting ghost runtime peers…');
  const out = document.getElementById('plg-action-out');
  if(out) out.textContent = 'Dispatching dual edit + server force_stop + runner cleanup + ghost peer eviction…';
  try {
    const r = await apiFetch('/api/playtest/force-stop', {
      method: 'POST',
      body: JSON.stringify({ reason: 'dashboard_force_stop' })
    });
    const d = await r.json();
    if(out) out.textContent = JSON.stringify(d, null, 2);
    const wrap = document.getElementById('quick-out-wrap');
    const pre = document.getElementById('quick-out');
    if(wrap && pre){
      document.getElementById('quick-out-title').textContent = 'Playtest Force-Stop & Cleanup [OK]';
      pre.textContent = JSON.stringify(d, null, 2);
      wrap.style.display = 'block';
    }
    toast(`Playtest stopped cleanly (${d.evictedPlaytestPeers || 0} runtime peers evicted).`);
    tick();
    refreshFleet();
    loadPluginDashboard();
  } catch(e){
    if(out) out.textContent = String(e);
    toast('Force-stop error: ' + e.message);
  }
}

async function evictGhostPeersUI(){
  const out = document.getElementById('plg-action-out');
  try {
    const r = await apiFetch('/api/playtest/force-stop', {
      method: 'POST',
      body: JSON.stringify({ action: 'evict_only', reason: 'manual_ghost_peer_evict' })
    });
    const d = await r.json();
    if(out) out.textContent = JSON.stringify(d, null, 2);
    toast(`Evicted ${d.evictedPeers || 0} runtime peer(s).`);
    tick();
    refreshFleet();
    loadPluginDashboard();
  } catch(e){
    if(out) out.textContent = String(e);
  }
}

async function runFeatureToolPreview(toolName, argsObj){
  const out = document.getElementById('feature-tool-out');
  if(out) out.textContent = `Running ${toolName}…`;
  try {
    const res = await callMcp(toolName, argsObj);
    if(out) out.textContent = JSON.stringify(res.structuredContent || res, null, 2);
    toast(`Completed ${toolName}`);
    tick();
  } catch(e){
    if(out) out.textContent = String(e);
  }
}

async function tick(){
  try {
    const r = await apiFetch('/api/state');
    if(!r.ok) throw new Error('HTTP ' + r.status);
    const s = await r.json();
    if(s && s.version && PAGE_VERSION && s.version !== PAGE_VERSION){
      showStaleBanner(s.version);
    }
    const prevPlace = LAST_STATE.studio && LAST_STATE.studio.place;
    const wasConnected = Boolean(LAST_STATE.studio_connected);
    LAST_STATE = s;
    if((!wasConnected && s.studio_connected) || (s.studio && s.studio.place && s.studio.place !== prevPlace)){
      refresh3DViewport();
      run3DSceneAudit(false, false);
    }

    const peers = s.peers || [];
    const st = document.getElementById('status');
    if (s.studio_connected) {
      st.textContent = 'Studio connected';
      st.title = '';
    } else if (peers.length) {
      const lastAge = Math.min(...peers.map(p => Number(p.ageSeconds) || 0));
      st.textContent = 'Waiting for Studio · last seen ' + (lastAge < 60 ? Math.round(lastAge) + 's ago' : Math.round(lastAge / 60) + 'm ago');
      st.title = 'A Studio peer polled recently but is stale: Studio may be closed, or polling is failing (check the plugin Output; HTTP 401 means a token mismatch: re-run setup.py).';
    } else {
      st.textContent = 'Waiting for Studio';
      const authRejections = (s.pluginAuth && s.pluginAuth.rejections) || 0;
      const fpMismatch = s.pluginAuth && s.pluginAuth.fingerprintMatches === false;
      const fpNote = fpMismatch
        ? ' Plugin fingerprint ' + s.pluginAuth.lastPresentedFingerprint + ' does not match this bridge (' + s.pluginAuth.expectedFingerprint + '): the plugin was installed by another folder\'s setup.py. Run setup.py --fix in this folder.'
        : '';
      st.title = authRejections > 0
        ? 'The bridge is rejecting plugin polls (HTTP ' + (s.pluginAuth.lastStatus || '?') + ', ' + authRejections + ' rejected): the plugin token does not match this bridge.' + fpNote + ' Re-run setup.py from this folder to reinstall the plugin, then restart Studio.'
        : 'No Studio peer has polled yet: install ArenaBridge.lua via setup.py, open Studio with a place, and connect the plugin (matching token and port).';
    }
    st.className = 'pill ' + (s.studio_connected ? 'on' : 'off');
    document.getElementById('ro-badge').style.display = s.read_only ? 'inline-block' : 'none';

    const pl = document.getElementById('place');
    if(s.studio && s.studio.place){
      pl.style.display = 'inline-block';
      pl.textContent = s.studio.place + ' (PlaceId ' + (s.studio.place_id || 0) + ')';
      if(s.studio.place !== prevPlace) renderPrompts();
    } else {
      pl.style.display = 'none';
    }

    const onlinePeers = peers.filter(p => p.online);
    document.getElementById('c-peers').textContent = onlinePeers.length + ' online';
    document.getElementById('c-tools').textContent = s.mcp_tools ?? '·';
    document.getElementById('c-queued').textContent = s.queued || 0;
    document.getElementById('c-snaps').textContent = s.snapshots || 0;
    const rows = s.recent || [];
    document.getElementById('c-done').textContent = rows.filter(j => j.status === 'done').length;
    document.getElementById('c-fail').textContent = rows.filter(j => j.status === 'error').length;

    const ptb = document.getElementById('peer-rows');
    if(!peers.length){
      ptb.innerHTML = '<tr><td colspan="6" class="empty">Waiting for Roblox Studio plugin to poll <code>/api/poll</code>&hellip;</td></tr>';
    } else {
      ptb.innerHTML = peers.map(p => {
        const pv = String(p.pluginVersion || '?');
        const isCurrent = pv === PAGE_VERSION;
        const pvBadge = isCurrent
          ? `<span class="s-done">v${esc(pv)} &#10003;</span>`
          : `<span class="s-error" title="Update ArenaBridge.lua to v${PAGE_VERSION} from Plugin &amp; Playtest">v${esc(pv)} &#9888;</span>`;
        return `<tr>
          <td><code>${esc(p.peerId)}</code></td>
          <td><code>${esc(p.dm)}</code></td>
          <td>${esc(p.place || '')}</td>
          <td>${pvBadge}</td>
          <td>${p.hasClient ? 'ready (' + p.playerCount + 'p)' : '&mdash;'}</td>
          <td class="${p.online ? 's-done' : 's-queued'}">${p.online ? 'online' : 'stale'}</td>
        </tr>`;
      }).join('');
    }

    const tb = document.getElementById('rows');
    if(!rows.length){
      tb.innerHTML = '<tr><td colspan="7" class="empty">No jobs executed yet.</td></tr>';
      return;
    }
    tb.innerHTML = rows.map(j => {
      const out = j.error ? j.error : (j.result == null ? '' : (typeof j.result === 'string' ? j.result : JSON.stringify(j.result)));
      const lat = j.duration_ms != null ? j.duration_ms + 'ms' : '&mdash;';
      return `<tr class="clickable" ${actData("inspectJob", j.id)}>
        <td><code>${esc(j.id)}</code></td>
        <td>${esc(j.type)}</td>
        <td><code>${esc(j.dm || 'auto')}</code></td>
        <td>${lat}</td>
        <td>${esc(j.note || '')}</td>
        <td class="s-${esc(j.status)}">${esc(j.status)}</td>
        <td>${esc(out).slice(0, 190)}</td>
      </tr>`;
    }).join('');
  } catch(_){}
}

// ---------------------------- v5 Ops Console ----------------------------
let EV_SOURCE = null, EV_RETRY = null, EV_DELAY = 1000, EV_WANT = false;
let QUEUE_PAUSED = false;
async function opsJson(path, opts){
  const r = await apiFetch(path, opts);
  const data = await r.json().catch(() => ({}));
  if(!r.ok) throw new Error(data.error || ('HTTP ' + r.status));
  return data;
}
const REDUCED_MOTION = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
function animateValue(el, to){
  if(!el) return;
  const target = Number(to);
  if(!isFinite(target)){ el.textContent = to; return; }
  if(REDUCED_MOTION || document.hidden){ el.textContent = target; return; }
  const from = Number(String(el.textContent).replace(/[^0-9.-]/g, '')) || 0;
  if(from === target){ el.textContent = target; return; }
  const t0 = performance.now(), dur = 420;
  const step = (t) => {
    const p = Math.min(1, (t - t0) / dur);
    const eased = 1 - Math.pow(1 - p, 3);
    el.textContent = Math.round(from + (target - from) * eased);
    if(p < 1) requestAnimationFrame(step);
  };
  requestAnimationFrame(step);
}
let FLEET = {studios: [], count: 0, online: 0, pinned: null, routing: 'auto'};
function studioCard(s, detailed){
  const dot = s.online ? 'dot-live' : 'dot-live dot-dead';
  const cls = 'studio-card' + (s.pinned ? ' pinned' : '') + (s.defaultTarget ? ' active-target' : '');
  const age = s.online ? (s.ageSeconds < 2 ? 'live' : Math.round(s.ageSeconds) + 's ago') : 'offline';
  const pin = s.pinned
    ? `<button class="pin" ${actData("unpinStudio")} title="Unpin">pinned</button>`
    : `<button class="pin" ${actData('pinStudio', s.peerId)} title="Make this the default Studio">pin</button>`;
  return `<div class="${cls}">
    <span class="${dot}"></span>
    <div>
      <div class="place" title="${esc(s.place)} · ${esc(s.peerId)}">${esc(s.label || s.place)}</div>
      <div class="meta"><span class="badge-dm">${esc(s.dm)}</span>
        <span>${esc(age)}</span>
        ${s.queuedJobs ? `<span>· ${s.queuedJobs} queued</span>` : ''}
        ${detailed && s.placeId ? `<span>· id ${esc(String(s.placeId))}</span>` : ''}
        ${s.defaultTarget ? '<span>· default</span>' : ''}
      </div>
    </div>
    ${pin}
  </div>`;
}
function renderFleet(d){
  FLEET = d || FLEET;
  const studios = FLEET.studios || [];
  const chips = document.getElementById('fleet-chips');
  const detail = document.getElementById('fleet-detail');
  const badge = document.getElementById('fleet-badge');
  const dot = document.getElementById('fleet-dot');
  if(chips){
    chips.innerHTML = studios.length
      ? studios.map(s => studioCard(s, false)).join('')
      : '<span class="sub">No Studio peers yet. Open Roblox Studio with the ArenaBridge plugin.</span>';
  }
  if(detail){
    detail.innerHTML = studios.length
      ? studios.map(s => studioCard(s, true)).join('')
      : '<span class="sub">No Studio windows connected yet.</span>';
  }
  if(badge){
    badge.style.display = studios.length ? 'inline-flex' : 'none';
    badge.textContent = `${FLEET.online || 0}/${studios.length} studios`;
  }
  if(dot) dot.classList.toggle('dot-dead', !(FLEET.online > 0));
  const note = document.getElementById('fleet-note');
  if(note){
    note.textContent = !studios.length ? '' :
      (FLEET.pinned
        ? `Pinned: ${FLEET.pinOnline ? 'routing untargeted jobs to the pinned Studio' : 'pinned Studio is offline, falling back to auto edit-first routing'}`
        : 'Routing: auto (edit DataModels first). Pin a Studio to make it the default target.');
  }
}
async function refreshFleet(){
  try { renderFleet(await opsJson('/api/studios')); } catch(_){}
}
async function pinStudio(peerId){
  try {
    const res = await opsJson('/api/studios', {method:'POST', body:JSON.stringify({action:'set_active', peerId})});
    toast(`Pinned ${res.place || peerId} as the default Studio.`);
    refreshFleet(); refreshOps();
  } catch(err){ toast(err.message); }
}
async function unpinStudio(){
  try {
    await opsJson('/api/studios', {method:'POST', body:JSON.stringify({action:'clear_active'})});
    toast('Pin cleared. Back to auto routing.');
    refreshFleet(); refreshOps();
  } catch(err){ toast(err.message); }
}
async function broadcastPing(){
  const box = document.getElementById('fleet-broadcast');
  if(box){ box.style.display = 'block'; box.textContent = 'Broadcasting to every online Studio…'; }
  try {
    const res = await opsJson('/api/studios', {method:'POST', body:JSON.stringify({action:'broadcast', type:'ping', timeout:12})});
    const rows = (res.results || []).map(r =>
      `${r.ok ? '✓' : '✗'} ${r.label || r.peerId} · ${r.status}${r.durationMs != null ? ' · ' + Math.round(r.durationMs) + 'ms' : ''}${r.error ? ' · ' + r.error : ''}`);
    if(box) box.textContent = `${res.succeeded}/${res.peers} studios responded in ${res.elapsedMs}ms\n` + (rows.join('\n') || res.error || 'no peers');
    toast(res.peers ? `${res.succeeded}/${res.peers} studios answered the broadcast.` : (res.error || 'No Studio peers.'));
    refreshFleet();
  } catch(err){
    if(box) box.textContent = err.message;
    toast(err.message);
  }
}
/* -- P5-U1: security posture panel ------------------------------------------
   `/api/policy` is the same `BridgeState.policy_report()` that backs
   `mcp://bridge/policy` and `bridge_ops {"action":"policy"}`, so this panel cannot
   drift from the resource an agent reads. Two deliberate choices:

   - The banner is *narrower* than the risk list. It fires on the two
     configurations that make a bridge usable by strangers — auth open, gate off —
     because P0-S5's whole point was that an exposed bridge was only visible in a
     startup log line. Everything else is in the risk rows, colour-coded, so a
     banner that fires for medium findings would train operators to ignore it.
   - An unreadable report renders as an explicit "not measured" state rather than
     leaving the previous numbers on screen. `refreshOps()` swallows its errors
     because a stale queue depth is harmless; a stale *posture* is not, since green
     cards that no longer describe the bridge are worse than none. */
let POLICY_REPORT = null;
const POLICY_PILL_CLASS = {ok: 'on', info: 'info-pill', review: 'ro', medium: 'ro',
                           high: 'off', critical: 'off'};

function policySet(id, text){
  const el = document.getElementById(id);
  if(el) el.textContent = text;
}

function policySeverityClass(severity){
  const key = String(severity == null ? 'info' : severity).toLowerCase();
  return 'sev-' + (['critical', 'high', 'medium', 'review', 'info'].indexOf(key) >= 0 ? key : 'info');
}

function policyTimestamp(value){
  if(value == null || value === '') return 'unknown time';
  // `generatedAt` is an epoch float from `_now()`; accept an ISO string too so a
  // future change of representation degrades to "unknown" instead of "NaN".
  const ms = typeof value === 'number' ? (value < 1e12 ? value * 1000 : value) : Date.parse(value);
  if(!isFinite(ms)) return 'unknown time';
  try { return new Date(ms).toLocaleTimeString(); } catch(_){ return 'unknown time'; }
}

function policyUnavailable(reason){
  POLICY_REPORT = null;
  const banner = document.getElementById('policy-banner');
  if(banner) banner.classList.remove('show');
  const pill = document.getElementById('policy-risk-pill');
  if(pill){ pill.textContent = 'not measured'; pill.className = 'pill ro'; }
  ['policy-auth-mode', 'policy-gate-mode', 'policy-bind', 'policy-tunnel',
   'policy-cors', 'policy-tokens'].forEach(id => policySet(id, 'unknown'));
  const box = document.getElementById('policy-risks');
  if(box){
    // Rendered through textContent: the reason can contain a server-supplied
    // error string, and this is the one place a failure message must not become
    // markup.
    box.textContent = '';
    const line = document.createElement('div');
    line.className = 'sub';
    line.textContent = 'Posture UNAVAILABLE: nothing below is a measurement: '
      + (reason || 'the bridge did not answer /api/policy')
      + '. Do not read the unknown cards as a clean report; re-read once the bridge answers.';
    box.appendChild(line);
  }
  policySet('policy-meta', 'No report to summarise.');
}

function renderPolicy(report){
  if(!report || typeof report !== 'object' || !report.risks){
    policyUnavailable('the response was not a posture report');
    return;
  }
  POLICY_REPORT = report;
  const auth = report.auth || {};
  const gate = report.confirmGate || {};
  const net = report.network || {};
  const bind = net.bind || {};
  const cors = net.cors || {};
  const tunnel = report.tunnel || {};
  const tokens = auth.tokens || {};
  const surface = report.surface || {};
  const risks = Array.isArray(report.risks) ? report.risks : [];

  const level = String(report.riskLevel == null ? 'unknown' : report.riskLevel).toLowerCase();
  const pill = document.getElementById('policy-risk-pill');
  if(pill){
    pill.textContent = level + (report.exposed ? ' · exposed' : ' · not exposed');
    pill.className = 'pill ' + (POLICY_PILL_CLASS[level] || 'info-pill');
  }

  const openAuth = auth.mode === 'open';
  const gateOff = gate.mode === 'off';
  const banner = document.getElementById('policy-banner');
  if(banner) banner.classList.toggle('show', !!(openAuth || gateOff));
  if(openAuth || gateOff){
    const reasons = [];
    if(openAuth) reasons.push('auth mode is open: no credential is configured, so anyone who can reach this port can drive Studio');
    if(gateOff) reasons.push('the confirm gate is off: ' + (gate.gatedToolCount || 0)
      + ' gated tool(s) and ' + ((gate.gatedJobKinds || []).length) + ' job kind(s) run with no human approving');
    policySet('policy-banner-title', openAuth
      ? 'This bridge is reachable without a credential'
      : 'Destructive tools run without confirmation');
    policySet('policy-banner-msg', reasons.join('; ') + '.');
  }

  policySet('policy-auth-mode', auth.mode === 'open' ? 'OPEN'
    : (auth.readOnly ? 'scoped · read-only' : 'scoped'));
  policySet('policy-gate-mode', String(gate.mode == null ? 'unknown' : gate.mode)
    + ' · ' + (gate.gatedToolCount || 0) + ' tools');
  policySet('policy-bind', (bind.host == null ? 'unknown' : bind.host) + ':'
    + (bind.port == null ? '?' : bind.port) + (bind.public ? ' · PUBLIC' : ' · loopback'));
  policySet('policy-tunnel', String(tunnel.state == null ? 'unknown' : tunnel.state)
    + (tunnel.publicUrl ? ' · ' + tunnel.publicUrl : ''));
  policySet('policy-cors', cors.wildcard ? 'wildcard *'
    : ((cors.allowlist || []).length + ' allowed origin(s)'));
  policySet('policy-tokens', (tokens.count == null ? '?' : tokens.count) + ' total · '
    + (tokens.active == null ? '?' : tokens.active) + ' active · '
    + (tokens.revoked == null ? 0 : tokens.revoked) + ' revoked · '
    + (tokens.expired == null ? 0 : tokens.expired) + ' expired');

  const box = document.getElementById('policy-risks');
  if(box){
    box.innerHTML = risks.length
      ? risks.map(r => {
          const severity = String(r && r.severity == null ? 'info' : r.severity).toLowerCase();
          const fix = r && r.fix
            ? `<div class="risk-fix">fix: ${esc(r.fix)}</div>` : '';
          return `<div class="risk-row ${esc(policySeverityClass(severity))}">
            <span class="risk-sev">${esc(severity.toUpperCase())}</span>
            <code class="risk-id">${esc(r && r.id)}</code>
            <span class="risk-msg">${esc(r && r.message)}</span>${fix}
          </div>`;
        }).join('')
      : `<div class="sub">No risks reported by <code>policy_report()</code>. That is a
         measurement of this bridge right now: not a guarantee about the network it sits on,
         and not a substitute for the checks in OPS §10.</div>`;
  }

  const ungated = gate.destructiveNotGated || [];
  policySet('policy-meta', 'generated ' + policyTimestamp(report.generatedAt)
    + ' · bridge v' + (report.version || '?')
    + ' · ' + (surface.mcpTools == null ? '?' : surface.mcpTools) + ' tools / '
    + (surface.mcpResources == null ? '?' : surface.mcpResources) + ' resources / '
    + (surface.mcpPrompts == null ? '?' : surface.mcpPrompts) + ' prompts'
    + ' · ' + risks.length + ' risk row(s), ' + (report.actionableRisks == null ? '?' : report.actionableRisks) + ' actionable'
    + ' · ' + (gate.destructiveToolCount == null ? '?' : gate.destructiveToolCount) + ' destructive tool(s), '
    + (ungated.length ? ungated.length + ' NOT gated' : 'none ungated')
    + ' · body cap ' + (net.maxBodyBytes == null ? '?' : net.maxBodyBytes) + ' bytes'
    + ' · web ' + (report.web && report.web.mode ? report.web.mode : 'unknown'));
}

async function refreshPolicy(){
  try {
    renderPolicy(await opsJson('/api/policy'));
  } catch(err){
    // `apiFetch` has already shown the auth banner for a 401/403, so this only
    // has to make the panel honest — no second toast, no stale numbers.
    policyUnavailable(err && err.message ? err.message : String(err));
  }
}

async function copyPolicyJson(){
  if(!POLICY_REPORT) return toast('No posture report to copy: refresh first.');
  await copyText(JSON.stringify(POLICY_REPORT, null, 2));
}

function tunnelRetryLabel(tunnel){
  const status = tunnel && typeof tunnel === 'object' ? tunnel : {};
  if(status.lastErrorCode !== 'rate_limited' || status.retryInSeconds == null) return '';
  const seconds = Number(status.retryInSeconds);
  return Number.isFinite(seconds) ? ' · next attempt in ~' + Math.max(0, Math.round(seconds)) + 's' : '';
}

async function refreshOps(){
  try {
    const ops = await opsJson('/api/ops');
    const t = ops.tunnel || {};
    LAST_TUNNEL = { state: t.state || 'unknown', publicUrl: String(t.publicUrl || '').trim() };
    renderTunnelConfig();
    document.getElementById('ops-tunnel-state').textContent = t.state || 'unknown';
    document.getElementById('ops-tunnel-url').textContent = t.publicUrl || '·';
    const pill = document.getElementById('ops-tunnel-pill');
    pill.textContent = t.state || 'unknown';
    pill.className = 'pill ' + (t.state === 'online' ? 'on' : (t.state === 'degraded' ? 'ro' : 'off'));
    document.getElementById('ops-agents').textContent = (ops.bus && ops.bus.agentsOnline) || 0;
    document.getElementById('ops-tasks').textContent = (ops.openTasks || []).length;
    animateValue(document.getElementById('ops-queue'), (ops.health && ops.health.queued) || 0);
    if(ops.fleet) renderFleet(ops.fleet);
    document.getElementById('ops-audit-count').textContent = (ops.audit || []).length;
    const health = t.health || {};
    const lat = health.latency || {};
    document.getElementById('ops-tunnel-meta').textContent =
      `flavor=${t.flavor || '·'} · restarts=${t.restarts || 0} · health=${health.ok === null || health.ok === undefined ? 'n/a' : (health.ok ? 'ok' : 'failing')}` +
      (health.latencyMs != null ? ` · ${health.latencyMs}ms` : '') +
      (lat.p50Ms != null ? ` · p50 ${lat.p50Ms}ms / p95 ${lat.p95Ms}ms (n=${lat.samples})` : '') +
      (health.versionMatch === false ? ' · bridge version mismatch behind tunnel' : '') +
      (t.urlVerificationPending ? ' · URL withheld while /api/health verifies the exact bridge version' : '') +
      tunnelRetryLabel(t) +
      (t.lastError ? ' · ' + t.lastError : '') +
      // A state name is not advice. `/api/tunnel` pairs a reason with a remedy,
      // so a tunnel that cannot publish says what to do about it right here.
      (t.remedy && !t.publicUrl ? ' · Fix: ' + t.remedy : '') +
      // Transport limits are a property of the endpoint, not a fault: a Quick
      // Tunnel answers /api/health and still cannot carry SSE. Say so here.
      ((t.warnings || []).length ? ' · Note: ' + t.warnings[0] : '') +
      (t.doctor && t.doctor.worstDetail ? ' · Tunnel doctor: ' + t.doctor.worstDetail : '');
    document.getElementById('ops-tunnel-lan').textContent = (t.lanUrls || []).length ? 'LAN: ' + t.lanUrls.join('  ·  ') : '';
    const kpiTunnel = document.getElementById('c-tunnel-kpi');
    if(kpiTunnel){
      const doc = t.doctor || {};
      kpiTunnel.textContent = (t.state || 'unknown')
        + (doc.publicReady ? ' · ready' : (doc.failing ? ' · ' + doc.failing + ' failing' : (doc.warnings ? ' · ' + doc.warnings + ' warning(s)' : '')));
    }
    const costEl = document.getElementById('cfg-tool-cost');
    if(costEl && ops.mcpTools){
      const m = ops.mcpTools;
      costEl.textContent = 'Advertised tools: ' + m.tools + ' of ' + m.totalTools
        + '\ntools/list size: ' + m.chars + ' chars (approx ' + m.approxTokens + ' tokens)'
        + (m.deferTools ? '\nDeferred loading: on. Call search_tools to reveal specialized tools.' : '')
        + (m.toolsets && m.toolsets.length ? '\nToolsets: ' + m.toolsets.join(', ') : '')
        + '\nTip: --defer-tools and --toolsets keep the advertised list small.';
    }
    const histEl = document.getElementById('ops-tunnel-history');
    if(histEl){
      const hist = (t.urlHistory || []).slice(-3).reverse();
      histEl.textContent = hist.length > 1
        ? 'Recent URLs: ' + hist.map(h => String(h.url || '').replace(/^https?:\/\//, '') + ' (×' + (h.count || 1) + ')').join('  ·  ')
        : '';
    }
    document.getElementById('ops-tunnel-log').textContent = (t.logTail || []).join('\n') || 'No tunnel output yet.';
    if((ops.audit || []).length){
      document.getElementById('ops-audit').textContent = ops.audit.slice(0,8).map(e => `${e.seq} ${e.action} · ${e.actor} · ${e.outcome}`).join('\n');
    }
    renderBus(ops.openTasks || [], null);
    // Queue pause switch + sweeper status.
    const queue = ops.queue || {};
    QUEUE_PAUSED = !!queue.paused;
    const qBtn = document.getElementById('queue-toggle');
    if(qBtn) qBtn.textContent = QUEUE_PAUSED ? 'Resume queue' : 'Pause queue';
    const qState = document.getElementById('queue-state');
    if(qState) qState.textContent = QUEUE_PAUSED
      ? `Queue paused${queue.reason ? ': ' + queue.reason : ''} · ${queue.depth == null ? '?' : queue.depth} held`
      : `Queue live · ${queue.depth == null ? 0 : queue.depth} queued`;
    const sweeper = ops.sweeper || {};
    const sState = document.getElementById('sweeper-state');
    if(sState) sState.textContent = sweeper.intervalSeconds
      ? `Sweeper every ${Math.round(sweeper.intervalSeconds)}s (silent > ${Math.round(sweeper.offlineSeconds || 0)}s) · reaped ${sweeper.tasksReaped || 0}`
      : 'Sweeper disabled';
    const latency = ops.jobLatency || {};
    const row = document.getElementById('ops-latency');
    if(row){
      const top = Object.entries(latency).slice(0, 4)
        .map(([tool, d]) => `${tool} p50 ${d.p50}ms / p95 ${d.p95}ms (n=${d.count})`);
      row.textContent = top.length ? 'Latency: ' + top.join(' · ') : '';
    }
  } catch(_){}
}
async function tunnelAction(action){
  try {
    const body = {action};
    if(action === 'start' || action === 'restart'){
      const sel = document.getElementById('ops-tunnel-protocol');
      const protocol = sel ? String(sel.value || '').toLowerCase() : '';
      if(protocol === 'http2' || protocol === 'quic') body.protocol = protocol;
    }
    const r = await fetch('/api/tunnel', {method:'POST', headers:authHeaders(), body:JSON.stringify(body)});
    const data = await r.json();
    if(!r.ok) throw new Error(data.error || ('HTTP ' + r.status));
    toast('Tunnel ' + action + ' → ' + (data.state || 'ok'));
    refreshOps();
  } catch(err){ toast('Tunnel ' + action + ' failed: ' + err.message); }
}
async function busRegister(){
  const name = document.getElementById('bus-name').value.trim();
  const role = document.getElementById('bus-role').value.trim() || 'agent';
  if(!name) return toast('Enter an agent name.');
  try {
    const reg = await opsJson('/api/bus', {method:'POST', body:JSON.stringify({action:'register', name, role})});
    localStorage.setItem('arena_agent_id', reg.id);
    localStorage.setItem('arena_agent_name', reg.name);
    document.getElementById('bus-out').textContent = `Registered ${reg.name} as ${reg.id} (${reg.role})`;
    refreshBus();
  } catch(err){ toast(err.message); }
}
function currentAgent(){ return localStorage.getItem('arena_agent_id') || 'web-operator'; }
async function busPost(){
  const to = document.getElementById('bus-to').value.trim() || null;
  const subject = document.getElementById('bus-subject').value.trim();
  const body = document.getElementById('bus-body').value.trim();
  if(!subject && !body) return toast('Write a subject or body first.');
  try {
    const msg = await opsJson('/api/bus', {method:'POST', body:JSON.stringify({
      action:'post', agentId: currentAgent(), to, subject, body: body || subject, kind:'note', priority:'normal'
    })});
    document.getElementById('bus-out').textContent = 'Posted ' + msg.id;
    document.getElementById('bus-body').value = '';
    refreshBus();
  } catch(err){ toast(err.message); }
}
async function busExport(){
  try {
    const r = await opsJson('/api/bus', {method:'POST', body:JSON.stringify({action:'export', agentId:currentAgent()})});
    const note = document.getElementById('bus-out');
    note.textContent = r.markdown;
    copyText(r.markdown);
    toast('Handoff brief copied to clipboard.');
  } catch(err){ toast(err.message); }
}
function renderBus(tasks, agents){
  const taskBox = document.getElementById('bus-tasks');
  if(!tasks.length){
    taskBox.innerHTML = '<div class="sub">No open tasks. Create one from any agent with <code>agent_bus {action:"task_create"}</code>.</div>';
  } else {
    taskBox.innerHTML = tasks.map(t => {
      const lease = t.leaseRemainingSeconds != null ? Math.max(0, Math.round(t.leaseRemainingSeconds)) + 's lease' : 'unclaimed';
      return `<div class="cmd-row" style="align-items:flex-start">
        <div style="flex:1">
          <div><strong>${esc(t.title)}</strong> <span class="sub">· ${esc(t.priority)} · ${esc(t.status)} · ${lease}</span></div>
          <div class="sub">${esc(t.assignee || 'unassigned')} ${t.blockedBy && t.blockedBy.length ? '· blocked by ' + esc(t.blockedBy.join(', ')) : ''}</div>
        </div>
        <button class="sm" ${actData("claimTask", t.id)}>Claim</button>
        <button class="sm" ${actData("completeTask", t.id)}>Done</button>
      </div>`;
    }).join('');
  }
  if(agents){
    const box = document.getElementById('bus-agents');
    box.innerHTML = agents.length ? agents.map(a =>
      `<div style="display:flex;justify-content:space-between;gap:8px;padding:3px 0">
         <span><strong>${esc(a.name)}</strong> <span class="sub">${esc(a.role)}</span></span>
         <span class="sub">${esc(a.status)} · ${a.openTasks} tasks · ${a.inboxUnread} unread</span>
       </div>`).join('') : 'No agents registered yet.';
  }
}
async function refreshBus(){
  try {
    const agents = await opsJson('/api/bus?action=agents');
    const tasks = await opsJson('/api/bus?action=tasks&includeDone=0');
    renderBus(tasks.tasks || [], agents.agents || []);
    document.getElementById('ops-agents').textContent = agents.onlineCount || 0;
    document.getElementById('ops-tasks').textContent = (tasks.tasks || []).length;
  } catch(_){}
}
async function createTask(){
  const title = document.getElementById('task-title').value.trim();
  if(!title) return toast('Enter a task title first.');
  try {
    await opsJson('/api/bus', {method:'POST', body:JSON.stringify({
      action:'task_create', title, priority:document.getElementById('task-priority').value,
      agentId: currentAgent()
    })});
    document.getElementById('task-title').value = '';
    toast('Task added to the board.');
    refreshBus();
  } catch(err){ toast(err.message); }
}
async function toggleQueue(){
  const wantPause = !QUEUE_PAUSED;
  try {
    const res = await opsJson(wantPause ? '/api/queue/pause' : '/api/queue/resume', {
      method:'POST',
      body: JSON.stringify(wantPause ? {reason: 'paused from the Ops Console'} : {})
    });
    QUEUE_PAUSED = !!res.paused;
    toast(wantPause ? `Queue paused (${res.queued} job(s) held).` : 'Queue resumed: Studio will pick work up.');
    refreshOps();
  } catch(err){ toast(err.message); }
}
async function sweepAgents(){
  try {
    const res = await opsJson('/api/bus', {method:'POST', body:JSON.stringify({
      action:'sweep', offlineSeconds:900, agentId: currentAgent()
    })});
    toast(res.tasksReaped
      ? `Released ${res.tasksReaped} task(s) from ${(res.agents || []).join(', ') || 'offline agents'}.`
      : 'No stale agents: nothing to release.');
    refreshBus();
  } catch(err){ toast(err.message); }
}
async function claimTask(id){
  try {
    await opsJson('/api/bus', {method:'POST', body:JSON.stringify({action:'task_claim', taskId:id, agentId:currentAgent()})});
    toast('Task claimed.');
    refreshBus();
  } catch(err){ toast(err.message); }
}
async function completeTask(id){
  try {
    await opsJson('/api/bus', {method:'POST', body:JSON.stringify({action:'task_complete', taskId:id, agentId:currentAgent(), result:'Completed from the Ops Console'})});
    toast('Task completed.');
    refreshBus();
  } catch(err){ toast(err.message); }
}
async function refreshMetrics(){
  try {
    const m = await opsJson('/api/metrics');
    const counters = (m.counters || []).map(c => `${c.name} = ${c.value}${Object.keys(c.labels||{}).length ? ' ' + JSON.stringify(c.labels) : ''}`);
    const hists = (m.histograms || []).map(h => `${h.name} p50=${h.p50} p95=${h.p95} n=${h.count}`);
    document.getElementById('ops-metrics').textContent = 'uptime ' + m.uptimeSeconds + 's\n' + counters.concat(hists).join('\n');
  } catch(err){ document.getElementById('ops-metrics').textContent = err.message; }
}
async function verifyAudit(){
  try {
    const v = await opsJson('/api/audit?verify=1');
    document.getElementById('ops-audit-note').textContent = v.ok
      ? `Chain intact: ${v.checked} entries, head ${String(v.head).slice(0,12)}…`
      : `CHAIN BROKEN at #${v.brokenAt}: ${v.reason}`;
    const a = await opsJson('/api/audit?limit=8');
    document.getElementById('ops-audit').textContent = (a.entries || []).map(e => `${e.seq} ${e.action} · ${e.actor} · ${e.outcome}`).join('\n');
  } catch(err){ document.getElementById('ops-audit-note').textContent = err.message; }
}
function evFeedLine(text){
  const feed = document.getElementById('ev-feed');
  feed.textContent += text + '\n';
  feed.scrollTop = feed.scrollHeight;
}
function connectEvents(){
  const btn = document.getElementById('ev-btn');
  clearTimeout(EV_RETRY);
  if(EV_SOURCE){ try { EV_SOURCE.close(); } catch(_){} EV_SOURCE = null; }
  if(!EV_WANT){ btn.textContent = 'Connect'; return; }
  // EventSource cannot send an Authorization header, so we redeem a one-shot
  // ticket instead of putting the token in the URL (v6.1.0, P0-S2).
  apiFetch('/api/sse-ticket').then(r => r.json()).then(boot => {
    openEventSource(boot && boot.ticket ? boot.ticket : '');
  }).catch(() => openEventSource(''));
}
function openEventSource(ticket){
  const btn = document.getElementById('ev-btn');
  if(EV_SOURCE){ try { EV_SOURCE.close(); } catch(_){} EV_SOURCE = null; }
  if(!EV_WANT){ btn.textContent = 'Connect'; return; }
  const src = new EventSource('/api/events' + (ticket ? '?ticket=' + encodeURIComponent(ticket) : ''));
  EV_SOURCE = src;
  btn.textContent = 'Disconnect';
  src.onopen = () => {
    EV_DELAY = 1000;
    btn.textContent = 'Disconnect';
    evFeedLine('[stream live]');
  };
  src.onmessage = ev => {
    try {
      const e = JSON.parse(ev.data);
      evFeedLine(`${new Date((e.ts||0)*1000).toLocaleTimeString()}  ${e.kind}  ${JSON.stringify(e.data)}`);
    } catch(_){}
  };
  src.onerror = () => {
    try { src.close(); } catch(_){}
    if(EV_SOURCE === src) EV_SOURCE = null;
    if(!EV_WANT){ btn.textContent = 'Connect'; return; }
    const wait = Math.max(1, Math.min(EV_DELAY, 30000));
    btn.textContent = `Reconnecting (${Math.round(wait/1000)}s)`;
    evFeedLine(`[stream error: retrying in ${Math.round(wait/1000)}s]`);
    EV_DELAY = Math.min(EV_DELAY * 2, 30000);
    EV_RETRY = setTimeout(connectEvents, wait);
  };
}
function toggleEventStream(){
  const btn = document.getElementById('ev-btn');
  if(EV_WANT){
    EV_WANT = false;
    clearTimeout(EV_RETRY);
    if(EV_SOURCE){ try { EV_SOURCE.close(); } catch(_){} EV_SOURCE = null; }
    btn.textContent = 'Connect';
    evFeedLine('[disconnected]');
    return;
  }
  EV_WANT = true;
  EV_DELAY = 1000;
  connectEvents();
}
/* P5-U2: `transport` is `stdio`, `local` or `tunnel`. Callers that pass nothing get
   `tunnel`, which is what the single old button did. */
async function copyMcpConfig(transport){
  const kind = String(transport == null ? 'tunnel' : transport).toLowerCase();
  try {
    if(kind === 'stdio'){
      await copyText(JSON.stringify(stdioMcpConfig(), null, 2));
      return toast('Copied the stdio config (Claude Code / Cursor / Claude Desktop).');
    }
    if(kind === 'local'){
      await copyText(JSON.stringify(localHttpMcpConfig(), null, 2));
      return toast('Copied the Streamable HTTP config for ' + window.location.origin + '.');
    }
    if(kind === 'tunnel'){
      // Read the live tunnel rather than trusting this page's origin: see
      // renderTunnelConfig() for why the fallback was wrong.
      const ops = await opsJson('/api/ops');
      const url = String(((ops.tunnel || {}).publicUrl) || '').trim();
      if(!url) throw new Error('Tunnel is not online: start it in Operations, then copy. '
        + 'Refusing to hand out a localhost URL labelled "tunnel".');
      await copyText(JSON.stringify(tunnelHttpMcpConfig(url), null, 2));
      return toast('Copied the tunnel config for ' + url + '.');
    }
    throw new Error('Unknown transport "' + kind + '": expected stdio, local or tunnel.');
  } catch(err){ toast(err.message || 'Cannot build MCP config'); }
}

async function refreshDirectChat(){
  const box = document.getElementById('direct-chat-feed');
  if(!box) return;
  try {
    const r = await fetch('/api/chat?limit=40', { headers: authHeaders(), cache: 'no-store' });
    if(!r.ok) return;
    const d = await r.json();
    const msgs = d.messages || [];
    const badge = document.getElementById('live-chat-badge');
    if(badge){
      badge.textContent = d.unreadOperatorCount > 0
        ? `${d.unreadOperatorCount} Queued for Next Tool Call`
        : `Direct Live (${msgs.length})`;
    }
    if(!msgs.length){
      const emptyMsg = document.createElement('div');
      emptyMsg.className = 'sub';
      emptyMsg.textContent = 'No direct chat messages yet. Send a message below to inject it directly into the agent\u2019s active tool loop.';
      box.appendChild(emptyMsg);
      return;
    }
    while(box.firstChild) box.removeChild(box.firstChild);
    msgs.forEach(m => {
      const isOp = m.role === 'operator';
      const status = isOp
        ? (m.repliedByAgent ? '✓ Replied by Agent' : (m.deliveredToAgent ? '✓ Delivered (' + (m.deliveredVia || 'tool') + ')' : '⏳ Queued for next tool call'))
        : '✓ Agent Reply';
      const wrap = document.createElement('div');
      wrap.style.cssText = 'padding:6px 8px;margin-bottom:6px;border-radius:6px;background:' +
        (isOp ? 'rgba(56,189,248,0.10)' : 'rgba(52,211,153,0.10)') +
        ';border-left:3px solid ' + (isOp ? '#38bdf8' : '#34d399');
      const head = document.createElement('div');
      head.style.cssText = 'display:flex;justify-content:space-between;font-size:11px';
      const strong = document.createElement('strong');
      strong.textContent = m.sender || (isOp ? 'Operator' : 'Agent');
      if(m.pinned){
        const pin = document.createElement('span');
        pin.className = 'pill ro';
        pin.style.cssText = 'font-size:10px;padding:1px 5px';
        pin.textContent = 'PINNED';
        strong.appendChild(document.createTextNode(' '));
        strong.appendChild(pin);
      }
      const statusEl = document.createElement('span');
      statusEl.className = 'sub';
      statusEl.textContent = status;
      head.appendChild(strong);
      head.appendChild(statusEl);
      const body = document.createElement('div');
      body.style.cssText = 'margin-top:3px;color:#e2e8f0';
      body.textContent = m.text || '';
      wrap.appendChild(head);
      wrap.appendChild(body);
      box.appendChild(wrap);
    });
    box.scrollTop = box.scrollHeight;
  } catch(_){}
}

async function sendOperatorLiveChat(){
  const inp = document.getElementById('direct-chat-input');
  const pin = document.getElementById('direct-chat-pin');
  const text = (inp && inp.value || '').trim();
  if(!text) return toast('Type a message for the agent first.');
  try {
    const r = await fetch('/api/chat', {
      method: 'POST',
      headers: authHeaders(),
      body: JSON.stringify({
        action: 'send',
        role: 'operator',
        sender: 'Operator',
        text,
        priority: 'high',
        pinned: Boolean(pin && pin.checked)
      })
    });
    const d = await r.json();
    if(!r.ok) throw new Error(d.error || ('HTTP ' + r.status));
    inp.value = '';
    if(pin) pin.checked = false;
    toast('Direct message queued: will inject into the agent’s next tool call!');
    refreshDirectChat();
  } catch(err){ toast(err.message); }
}

async function quickOperatorDirective(text){
  const inp = document.getElementById('direct-chat-input');
  const pin = document.getElementById('direct-chat-pin');
  if(inp) inp.value = text;
  if(pin) pin.checked = true;
  await sendOperatorLiveChat();
}

async function exportStudioUiToWeb(){
  const out = document.getElementById('web-ui-out');
  const htmlBox = document.getElementById('web-ui-html');
  if(out) out.textContent = 'Exporting StarterGui to Web HTML/Tailwind...';
  try {
    const r = await fetch('/api/ui/export-web', {
      method: 'POST',
      headers: authHeaders(),
      body: JSON.stringify({ path: 'StarterGui', deSlop: true })
    });
    const d = await r.json();
    if(!r.ok) throw new Error(d.error || ('HTTP ' + r.status));
    if(htmlBox && d.html) htmlBox.value = d.html;
    if(out) out.textContent = JSON.stringify(d, null, 2);
    toast('Exported StarterGui into Web HTML/Tailwind!');
  } catch(err){
    if(out) out.textContent = err.message;
    toast(err.message);
  }
}

async function importWebUiFromDashboard(installInStudio){
  const preset = (document.getElementById('web-ui-preset') && document.getElementById('web-ui-preset').value) || 'rpg_hud';
  const guiName = (document.getElementById('web-ui-name') && document.getElementById('web-ui-name').value) || 'WebImportedGui';
  const html = (document.getElementById('web-ui-html') && document.getElementById('web-ui-html').value) || '';
  const out = document.getElementById('web-ui-out');
  if(out) out.textContent = installInStudio ? 'Converting & building in StarterGui...' : 'Converting Web UI to Roblox ScreenGui...';
  try {
    const r = await fetch('/api/ui/import-web', {
      method: 'POST',
      headers: authHeaders(),
      body: JSON.stringify({ preset, guiName, html, deSlop: true, installInStudio: Boolean(installInStudio) })
    });
    const d = await r.json();
    if(!r.ok) throw new Error(d.error || ('HTTP ' + r.status));
    if(out) out.textContent = JSON.stringify(d, null, 2);
    toast(installInStudio ? 'Imported Web UI into StarterGui!' : 'Converted Web UI to Roblox ScreenGui tree');
  } catch(err){
    if(out) out.textContent = err.message;
    toast(err.message);
  }
}

bindDelegatedActions();
initBoot().then(() => { tick(); refreshOps(); refreshBus(); refreshFleet(); refreshDirectChat();
  setInterval(tick, 1500);
  setInterval(refreshFleet, 3000);
  setInterval(refreshDirectChat, 2500);
  setInterval(() => {
    const active = document.getElementById('tab-ops').classList.contains('active');
    // P5-U1: the posture panel refreshes with the Operations section, so it cannot
    // sit there describing a bridge configuration that changed ten minutes ago.
    if(active){ refreshOps(); refreshPolicy(); refreshBus(); }
  }, 4000);
});
