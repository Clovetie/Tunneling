#!/usr/bin/env node
/*
 * dashboard_harness.js — DOM-free test harness for the Control Center.
 *
 * The dashboard used to be ~3,000 lines of HTML/CSS/JS inside a Python raw
 * string, so nothing about its *behaviour* was testable: the only check the
 * suite could make was `node --check` on the extracted script. That is exactly
 * why the `esc()` attribute-injection hole (P0-S3) shipped. This harness loads
 * `static/dashboard.js` into a stub DOM, then asserts the security invariants:
 *
 *   1. `esc()` escapes every character that can terminate an HTML text node, an
 *      attribute value (either quote) or a JS template literal.
 *   2. `studioCard()` renders a hostile peer id / place name as inert text —
 *      no `onclick`, no unescaped `'`/`"`, no live script.
 *   3. `static/index.html` contains no inline event handler and no inline
 *      `<script>` (both are refused by the `script-src 'self'` CSP anyway).
 *   4. Every `data-act` in the markup resolves to a real function, and every
 *      `data-args` is valid JSON — a typo'd action is a dead button, which is
 *      the failure mode delegated handlers introduce.
 *
 * Usage: node tools/dashboard_harness.js [--json]
 * Exit:  0 when every check passes, 1 otherwise.
 */
'use strict';

const fs = require('fs');
const path = require('path');
const vm = require('vm');

const HERE = path.resolve(__dirname, '..');
const STATIC = path.join(HERE, 'static');
const wantJson = process.argv.includes('--json');

// ---------------------------------------------------------------------------
// Stub DOM — just enough for the module to evaluate and for pure render
// functions (esc, actData, studioCard, …) to run.
// ---------------------------------------------------------------------------
function makeElement(tag) {
  const attrs = {};
  const el = {
    tagName: String(tag || 'div').toUpperCase(),
    style: {},
    classList: {
      _s: new Set(),
      add(...c) { c.forEach(x => this._s.add(x)); },
      remove(...c) { c.forEach(x => this._s.delete(x)); },
      contains(c) { return this._s.has(c); },
      /* Real DOM: `toggle(token, force)` adds when force is truthy and removes
         when it is falsy, and only flips when force is omitted. The stub used to
         ignore the second argument, so any dashboard code that passes an explicit
         force — `renderPolicy`'s banner does — was being tested against a DOM that
         does not exist. A stub that mis-models the platform gives false confidence
         in both directions. */
      toggle(c, force) {
        if (force === undefined) { this._s.has(c) ? this._s.delete(c) : this._s.add(c); }
        else if (force) { this._s.add(c); }
        else { this._s.delete(c); }
        return this._s.has(c);
      },
    },
    children: [],
    dataset: {},
    innerHTML: '',
    value: '',
    checked: false,
    disabled: false,
    setAttribute(k, v) { attrs[k] = String(v); },
    getAttribute(k) { return Object.prototype.hasOwnProperty.call(attrs, k) ? attrs[k] : null; },
    hasAttribute(k) { return Object.prototype.hasOwnProperty.call(attrs, k); },
    removeAttribute(k) { delete attrs[k]; },
    appendChild(child) { this.children.push(child); return child; },
    removeChild(child) { this.children = this.children.filter(c => c !== child); return child; },
    /* Modern DOM helpers the v6.5 workflow canvas uses to rebuild a subtree in
       one shot. A stub that only knows appendChild would make replaceChildren
       look like a no-op and hide exactly the kind of stale-node bug it prevents. */
    replaceChildren(...kids) {
      this.children = kids.filter(k => k != null);
      return this.children[0] || null;
    },
    replaceChild(next, prev) {
      const i = this.children.indexOf(prev);
      if (i >= 0) this.children[i] = next;
      return prev;
    },
    contains(node) { return node === this || this.children.indexOf(node) !== -1; },
    querySelectorAll() { return []; },
    querySelector() { return null; },
    closest() { return null; },
    addEventListener() {},
    removeEventListener() {},
    getBoundingClientRect() { return { top: 0, left: 0, width: 0, height: 0 }; },
    focus() {},
    blur() {},
    click() {},
  };
  /* Real DOM `textContent` on a container reads as the concatenation of its
     descendants' text, and assigning it removes every child. The stub used to keep
     a flat string, so `box.textContent = ''; box.appendChild(line)` read back as
     '' — dashboard code that builds a message out of child nodes looked broken in
     the harness while working in a browser. Second instance of the stub
     under-modelling the platform (the first was `classList.toggle`), and the same
     reason to fix the stub rather than the code. */
  let ownText = '';
  Object.defineProperty(el, 'textContent', {
    enumerable: true,
    get() { return ownText + el.children.map(c => (c && c.textContent) || '').join(''); },
    set(v) { ownText = String(v == null ? '' : v); el.children = []; },
  });
  return el;
}

const listeners = {};
const windowListeners = {};
const document = {
  _els: new Map(),
  getElementById(id) {
    if (!this._els.has(id)) this._els.set(id, makeElement('div'));
    return this._els.get(id);
  },
  createElement: makeElement,
  createElementNS: (ns, tag) => makeElement(tag),
  createDocumentFragment: () => makeElement('#fragment'),
  readyState: 'complete',
  querySelectorAll: () => [],
  querySelector: () => null,
  addEventListener(type) { (listeners[type] = listeners[type] || []).push(true); },
  removeEventListener() {},
  body: makeElement('body'),
  documentElement: makeElement('html'),
  execCommand: () => true,
};

const sandbox = {
  document,
  console,
  setTimeout: () => 0,
  setInterval: () => 0,
  clearTimeout: () => {},
  clearInterval: () => {},
  // Browser-level listeners are recorded so lifecycle and cross-tab wiring can be exercised.
  addEventListener: (type, handler) => { (windowListeners[type] = windowListeners[type] || []).push(handler); },
  windowListeners,
  removeEventListener: () => {},
  // Nothing in the harness may touch the network; a stub that throws makes an
  // accidental fetch a loud failure instead of a hang.
  fetch: () => { throw new Error('dashboard_harness: fetch is not available'); },
  navigator: { clipboard: { writeText: async () => {} } },
  location: { href: 'http://127.0.0.1:8077/', origin: 'http://127.0.0.1:8077',
              pathname: '/', search: '', hash: '', reload() {} },
  localStorage: (() => { const m = new Map(); return {
    getItem: k => (m.has(k) ? m.get(k) : null), setItem: (k, v) => m.set(k, String(v)),
    removeItem: k => m.delete(k), clear: () => m.clear() }; })(),
  history: { replaceState() {} },
  URL,
  URLSearchParams,
  EventSource: function () { this.close = () => {}; },
  Image: function () { return makeElement('img'); },
  performance: { now: () => 0 },
  // `new Option(text, value)` is how the canvas fills its agent pickers.
  Option: function (text, value) { const o = makeElement('option'); o.textContent = text; o.value = value; return o; },
  CSS: { escape: (v) => String(v).replace(/["\\]/g, '\\$&') },
};
sandbox.window = sandbox;
sandbox.globalThis = sandbox;

// ---------------------------------------------------------------------------
// Load the dashboard module without its bootstrap.
// ---------------------------------------------------------------------------
function loadDashboard() {
  const file = path.join(STATIC, 'dashboard.js');
  let src = fs.readFileSync(file, 'utf8');
  // `initBoot()` needs fetch + a live page; cut the bootstrap and keep the
  // listener registration, which is what the delegation checks exercise.
  const cut = src.indexOf('initBoot().then(');
  const bootstrap = cut >= 0 ? src.slice(cut) : '';
  if (cut >= 0) src = src.slice(0, cut);
  vm.createContext(sandbox);
  vm.runInContext(src, sandbox, { filename: 'dashboard.js' });
  // Top-level `const`/`let` live in the realm's global *lexical* scope, not on
  // the sandbox object, so pull the ones the checks need out explicitly.
  const expose = vm.runInContext(`({
    esc: typeof esc === 'function' ? esc : null,
    ESC_MAP: typeof ESC_MAP === 'object' ? ESC_MAP : null,
    ACT_ADAPTER: typeof ACT_ADAPTER === 'object' ? ACT_ADAPTER : null,
    actData: typeof actData === 'function' ? actData : null,
    actDataOn: typeof actDataOn === 'function' ? actDataOn : null,
    runAction: typeof runAction === 'function' ? runAction : null,
    resolveAction: typeof resolveAction === 'function' ? resolveAction : null,
    renderPolicy: typeof renderPolicy === 'function' ? renderPolicy : null,
    policyUnavailable: typeof policyUnavailable === 'function' ? policyUnavailable : null,
    stdioMcpConfig: typeof stdioMcpConfig === 'function' ? stdioMcpConfig : null,
    localHttpMcpConfig: typeof localHttpMcpConfig === 'function' ? localHttpMcpConfig : null,
    tunnelHttpMcpConfig: typeof tunnelHttpMcpConfig === 'function' ? tunnelHttpMcpConfig : null,
    renderTunnelConfig: typeof renderTunnelConfig === 'function' ? renderTunnelConfig : null,
    tunnelRetryLabel: typeof tunnelRetryLabel === 'function' ? tunnelRetryLabel : null,
    isTypingTarget: typeof isTypingTarget === 'function' ? isTypingTarget : null,
    onDashboardKeydown: typeof onDashboardKeydown === 'function' ? onDashboardKeydown : null,
    onTablistKeydown: typeof onTablistKeydown === 'function' ? onTablistKeydown : null,
    buildFolderQualityArgs: typeof buildFolderQualityArgs === 'function' ? buildFolderQualityArgs : null,
    buildLocalizationAuditArgs: typeof buildLocalizationAuditArgs === 'function' ? buildLocalizationAuditArgs : null,
    buildRuntimeSampleArgs: typeof buildRuntimeSampleArgs === 'function' ? buildRuntimeSampleArgs : null,
    filterTools: typeof filterTools === 'function' ? filterTools : null,
    showQualityResult: typeof showQualityResult === 'function' ? showQualityResult : null,
    setDashboardTools: list => { BOOT.tools = list; },
    copyMcpConfig: typeof copyMcpConfig === 'function' ? copyMcpConfig : null,
    POLICY_PILL_CLASS: typeof POLICY_PILL_CLASS === 'object' ? POLICY_PILL_CLASS : null,
    CHORD_TARGETS: typeof CHORD_TARGETS === 'object' ? CHORD_TARGETS : null,
    filterPalette: typeof filterPalette === 'function' ? filterPalette : null,
    paletteActions: typeof paletteActions === 'function' ? paletteActions : null,
    paletteScore: typeof paletteScore === 'function' ? paletteScore : null,
    openPalette: typeof openPalette === 'function' ? openPalette : null,
    closePalette: typeof closePalette === 'function' ? closePalette : null,
    paletteOpen: () => (typeof PALETTE_OPEN === 'boolean' ? PALETTE_OPEN : null),
    toggleDensity: typeof toggleDensity === 'function' ? toggleDensity : null,
    setAccent: typeof setAccent === 'function' ? setAccent : null,
    cycleAccent: typeof cycleAccent === 'function' ? cycleAccent : null,
    lastTunnel: () => LAST_TUNNEL,
    policyReport: () => POLICY_REPORT,
  })`, sandbox, { filename: 'dashboard-expose.js' });
  Object.assign(sandbox, expose);
  return { sandbox, bootstrap, file };
}

/* Strip comments so a check never matches a sentence *about* the thing it forbids. */
function stripComments(src) {
  return src
    .replace(/\/\*[\s\S]*?\*\//g, '')
    .replace(/^\s*\/\/.*$/gm, '');
}

/* Find real HTML tags in generated markup and assert none carries an inline
   handler. Entity-encoded payloads are inert, so they are ignored by design —
   what matters is whether a *tag* the browser would parse has `on…=`. */
function inlineHandlersIn(html) {
  const bad = [];
  const tagRe = /<[a-zA-Z][^>]*>/g;
  let m;
  while ((m = tagRe.exec(html)) !== null) {
    const tag = m[0];
    // Attribute values are quoted and `esc()` encodes both quote characters, so
    // a value can never terminate its own attribute. Collapse the values away
    // and inspect only what a parser would treat as attribute *names* — that is
    // what decides whether `on…=` is a handler or just escaped text.
    const skeleton = tag.replace(/=\s*"[^"]*"/g, '=""').replace(/=\s*'[^']*'/g, "=''");
    if (/\son[a-z]+\s*=/i.test(skeleton)) bad.push(tag.slice(0, 140));
    if (/javascript:/i.test(skeleton)) bad.push(`javascript: URL in ${tag.slice(0, 140)}`);
  }
  return bad;
}

// ---------------------------------------------------------------------------
// Checks
// ---------------------------------------------------------------------------
const failures = [];
const checks = [];

function check(name, fn) {
  try {
    const detail = fn();
    checks.push({ name, status: 'pass', detail: detail === undefined ? '' : String(detail) });
  } catch (err) {
    checks.push({ name, status: 'fail', detail: String(err && err.message || err) });
    failures.push(`${name}: ${err && err.message || err}`);
  }
}

function assert(cond, msg) { if (!cond) throw new Error(msg || 'assertion failed'); }

const { sandbox: ctx, bootstrap } = loadDashboard();

/* The dashboard's own *classic* scripts, in document order, after the shell.
   (index.html also loads a module script for the viewport.) */
const pageHtml = fs.readFileSync(path.join(STATIC, 'index.html'), 'utf8');
const pageCss = [...pageHtml.matchAll(/<link[^>]*\bhref="([^"?]+\.css)[^"]*"/g)]
  .map(m => path.basename(m[1]));
const pageScripts = [...pageHtml.matchAll(/<script[^>]*\bsrc="([^"?]+\.js)[^"]*"[^>]*>/g)]
  .map(m => path.basename(m[1]));

// The workflow canvas is a second classic script on the same page, loaded after
// dashboard.js. Evaluate it in the same realm so its `window.WorkflowCanvas`
// export is reachable, exactly as the browser would see it.
(function loadWorkflowCanvas() {
  const file = path.join(STATIC, 'workflow_canvas.js');
  vm.runInContext(fs.readFileSync(file, 'utf8'), ctx, { filename: 'workflow_canvas.js' });
  if (!ctx.WorkflowCanvas) throw new Error('workflow_canvas.js did not export window.WorkflowCanvas');
}());

(function loadFacility() {
  const file = path.join(STATIC, 'facility.js');
  vm.runInContext(fs.readFileSync(file, 'utf8'), ctx, { filename: 'facility.js' });
  if (!ctx.Facility) throw new Error('facility.js did not export window.Facility');
}());

(function loadDesigner() {
  const file = path.join(STATIC, 'designer.js');
  vm.runInContext(fs.readFileSync(file, 'utf8'), ctx, { filename: 'designer.js' });
  if (!ctx.UIDesigner) throw new Error('designer.js did not export window.UIDesigner');
}());
/* The U1 risk-row check needs the same inline-handler scan the markup check uses,
   applied to generated markup instead of a file. */
function handlersIn(html) { return inlineHandlersIn(html); }
/* `LAST_TUNNEL` is a module-level `let`, so the checks drive it through these two
   accessors rather than reaching into the realm's lexical scope. */
vm.runInContext(`
  globalThis.LAST_TUNNEL_RESET_FOR_TEST = () => { LAST_TUNNEL = { state: 'unknown', publicUrl: '' };
    const box = document.getElementById('tunnel-url'); if (box) box.value = ''; };
  globalThis.LAST_TUNNEL_SET_FOR_TEST = (state, url) => { LAST_TUNNEL = { state, publicUrl: url }; };
  // LAST_PROMPTS is likewise module-level; seed it without duplicating
  // renderPrompts()'s six hand-written bodies in the harness.
  globalThis.__setPrompts = (list) => { window.__PROMPTS = list; LAST_PROMPTS = list; };
`, sandbox, { filename: 'dashboard-test-hooks.js' });
ctx.LAST_TUNNEL_RESET_FOR_TEST = sandbox.LAST_TUNNEL_RESET_FOR_TEST;
ctx.LAST_TUNNEL_SET_FOR_TEST = sandbox.LAST_TUNNEL_SET_FOR_TEST;
ctx.__setPrompts = sandbox.__setPrompts;
const esc = ctx.esc;
const actData = ctx.actData;
const studioCard = ctx.studioCard;
const indexHtml = fs.readFileSync(path.join(STATIC, 'index.html'), 'utf8');

check('esc escapes the full attribute-breaking set', () => {
  const table = [
    ['&', '&amp;'], ['<', '&lt;'], ['>', '&gt;'], ['"', '&quot;'],
    ["'", '&#39;'], ['`', '&#96;'],
  ];
  for (const [raw, want] of table) {
    assert(esc(raw) === want, `esc(${JSON.stringify(raw)}) === ${JSON.stringify(esc(raw))}, want ${want}`);
    assert(esc(`a${raw}b`) === `a${want}b`, `esc did not escape ${JSON.stringify(raw)} in context`);
  }
  assert(esc(null) === '' && esc(undefined) === '', 'esc(null|undefined) must be empty');
  assert(esc(0) === '0' && esc(false) === 'false', 'esc must not drop falsy scalars');
  assert(esc('plain text 123') === 'plain text 123', 'esc must not touch safe text');
  return `${table.length} characters + null/undefined/0/false/safe-text`;
});

check('esc neutralises the attribute-injection payload', () => {
  const payload = "x'); alert(1)//";
  const out = esc(payload);
  assert(!out.includes("'"), `escaped output still contains a raw single quote: ${out}`);
  assert(!out.includes('"'), `escaped output still contains a raw double quote: ${out}`);
  assert(out.includes('&#39;'), `the quote must be entity-encoded, got ${out}`);
  // Inside a single-quoted attribute the payload must not be able to close it.
  const attr = `<button data-x='${out}'>`;
  assert((attr.match(/'/g) || []).length === 2, `attribute delimiters were broken: ${attr}`);
  return out;
});

check('studioCard renders hostile peer/place data as inert markup', () => {
  const hostile = [
    "x'); alert(1)//",
    '"><img src=x onerror=alert(1)>',
    '`${alert(1)}`',
    "</div><script>alert(1)</script>",
  ];
  for (const evil of hostile) {
    const html = studioCard({ peerId: evil, place: evil, dm: 'edit', label: evil,
                              online: true, ageSeconds: 1, pinned: false }, true);
    const handlers = inlineHandlersIn(html);
    assert(handlers.length === 0,
           `studioCard emitted an inline handler for ${JSON.stringify(evil)}: ${handlers[0]}`);
    assert(!/<script/i.test(html), `studioCard emitted a script tag for ${JSON.stringify(evil)}`);
    // No raw angle bracket from the payload may survive: that is what would let
    // it open a tag of its own.
    const rawLt = (html.match(/</g) || []).length;
    const ownTags = (html.match(/<[a-zA-Z/]/g) || []).length;
    assert(rawLt === ownTags, `unescaped '<' survived for ${JSON.stringify(evil)}`);
    assert(!html.includes(evil), `studioCard echoed the raw payload ${JSON.stringify(evil)}`);
    // The payload must survive as text, escaped, not vanish.
    assert(html.includes('&#39;') || html.includes('&quot;') || html.includes('&lt;'),
           `studioCard did not entity-encode ${JSON.stringify(evil)}:\n${html}`);
  }
  // The pin control is delegated data, never an evaluated call expression.
  const pinHtml = studioCard({ peerId: 'edit-abc123', place: 'Demo', dm: 'edit',
                               online: true, ageSeconds: 1, pinned: false }, false);
  assert(pinHtml.includes('data-act="pinStudio"'), `pin button is not delegated:\n${pinHtml}`);
  // actData entity-encodes its JSON, so a peer id can never close the attribute.
  // Decode the way an HTML parser would and check the value round-trips.
  const attr = /data-args='([^']*)'/.exec(pinHtml);
  assert(attr, `pin button carries no data-args:\n${pinHtml}`);
  const decoded = attr[1].replace(/&quot;/g, '"').replace(/&#39;/g, "'")
                         .replace(/&#96;/g, '`').replace(/&lt;/g, '<')
                         .replace(/&gt;/g, '>').replace(/&amp;/g, '&');
  assert(JSON.stringify(JSON.parse(decoded)) === '["edit-abc123"]',
         `peer id did not round-trip through data-args: ${decoded}`);
  return `${hostile.length} payloads escaped; pin button uses data-act/data-args`;
});

check('actData emits JSON arguments that cannot become code', () => {
  const evil = "a',alert(1),'b";
  const out = actData('copyText', evil);
  assert(out.startsWith('data-act="copyText"'), out);
  const json = out.slice(out.indexOf("data-args='") + 11, out.lastIndexOf("'"));
  const parsed = JSON.parse(json.replace(/&quot;/g, '"').replace(/&#39;/g, "'").replace(/&amp;/g, '&'));
  assert(Array.isArray(parsed) && parsed[0] === evil, `round-trip lost the value: ${JSON.stringify(parsed)}`);
  assert(!/on\w+=/.test(out), `actData emitted a handler attribute: ${out}`);
  assert(actData('plain') === 'data-act="plain"', 'actData with no args must omit data-args');
  return 'round-trip preserved';
});

check('no stylesheet can cover the dashboard with a live full-page overlay', () => {
  /* v7.0.5: this is the bug the operator hit — "a html element (probably a
     backdrop) doesnt let me interact with the interface". A `position:fixed;
     inset:0` element that is *painted* swallows every pointer event, and a
     component rule that sets `display` beats the UA `[hidden]` rule, so the
     element was always painted no matter what the markup said. Fixed-position
     decoration is fine (pointer-events:none, or a background layer at z-index<0);
     a live full-page rectangle is never fine on the host document. */
  const overlays = [];
  for (const file of pageCss) {
    const css = fs.readFileSync(path.join(STATIC, file), 'utf8');
    for (const block of css.split('}')) {
      if (!/position:\s*fixed/.test(block)) continue;
      const covers = /(?:inset:\s*0|top:\s*0[^;]*;?\s*(?:left|right):\s*0)/.test(block);
      if (!covers) continue;
      if (/pointer-events:\s*none/.test(block)) continue;   // decoration
      if (/aspect-ratio/.test(block)) continue;             // portrait canvas, not a box
      overlays.push(`${file}: ${block.trim().slice(0, 110)}`);
    }
  }
  assert(overlays.length === 0, `live full-page overlay(s) found -> ${overlays.join(' | ')}`);
  return `${pageCss.length} stylesheet(s): no live inset:0 layer over the dashboard`;
});

check('the Arena handoff panel always has text to give the operator', () => {
  // The affordance is only useful if it survives a refused clipboard call, so
  // `copyPromptToArena` must ALSO place the prompt in a readonly box. Drive it
  // through the real DOM stub: no prompt loaded, prompt loaded, stale index.
  const box = ctx.document.getElementById('arena-prompt-box');
  assert(box, 'no #arena-prompt-box in the markup — nothing to select when copy is blocked');

  // 1. Before anything has rendered it must build the prompts (or say there is
  //    nothing yet) — never hand over the string "undefined" or a blank box.
  ctx.copyPromptToArena();
  assert(!/^(undefined|null)?$/.test(box.value),
         `handed over an empty/undefined prompt: ${JSON.stringify(box.value).slice(0, 120)}`);

  // 2. With prompts rendered, the box mirrors the selected prompt verbatim.
  ctx.__setPrompts(['PROMPT_A', 'PROMPT_B']);
  ctx.copyPromptToArena(1);
  assert(box.value === 'PROMPT_B', `box did not mirror prompt 1: ${box.value}`);
  assert(ctx.__ARENA_PROMPT === 'PROMPT_B', 'the panel did not expose the text it copied');

  // 3. No argument means "the one the operator is reading", not a hard-coded 0.
  ctx.copyPromptToArena(0);
  ctx.copyPromptToArena();
  assert(box.value === 'PROMPT_A', `the button ignored the focused prompt: ${box.value}`);

  // 4. An index past the end must fall back, never blank the panel.
  ctx.copyPromptToArena(99);
  assert(box.value === 'PROMPT_A', `an out-of-range index blanked the panel: ${box.value}`);

  // 5. The panel is reachable: the markup carries a labelled trigger and a
  //    plain link, and the trigger is not an <a> (anchor clicks skip data-act).
  const panel = indexHtml.slice(indexHtml.indexOf('data-act="copyPromptToArena"') - 900,
                               indexHtml.indexOf('arena-prompt-box'));
  assert(/<button[^>]*data-act="copyPromptToArena"/.test(indexHtml),
         'no button triggers the handoff (an <a data-act> would open the tab and never copy)');
  assert(/href="https:\/\/arena\.ai"/.test(panel), 'no plain link to Arena near the panel');
  assert(/id="arena-current"/.test(indexHtml), 'the panel does not say which prompt it holds');
  return 'empty/loaded/stale states mirrored verbatim; button + link present';
});

check('static/index.html has no inline handlers and no inline script', () => {
  const handlers = indexHtml.match(/\son(?:click|change|input|submit|load|error|focus|blur|key\w+|mouse\w+|drag\w+|touch\w+|wheel|scroll|contextmenu|dblclick)\s*=/gi) || [];
  assert(handlers.length === 0, `${handlers.length} inline handler attribute(s) remain: ${handlers.slice(0, 5).join(', ')}`);
  const scripts = indexHtml.match(/<script[^>]*>/gi) || [];
  for (const tag of scripts) {
    assert(/\bsrc\s*=/.test(tag), `<script> without src is refused by the CSP: ${tag}`);
    assert(!/\son\w+\s*=/i.test(tag), `<script> carries a handler attribute: ${tag}`);
  }
  const jsSrc = fs.readFileSync(path.join(STATIC, 'dashboard.js'), 'utf8');
  const jsHandlers = jsSrc.match(/\son(?:click|change|input|mouseenter|error)\s*=/g) || [];
  assert(jsHandlers.length === 0, `dashboard.js still generates ${jsHandlers.length} inline handler(s)`);
  return `${scripts.length} script tag(s), all src-referenced`;
});

check('every data-act resolves and every data-args parses', () => {
  const names = new Set();
  const re = /data-act="([^"]+)"(?:[^>]*?data-args='([^']*)')?/g;
  let m, count = 0;
  while ((m = re.exec(indexHtml)) !== null) {
    count += 1;
    names.add(m[1]);
    if (m[2]) {
      let parsed;
      try { parsed = JSON.parse(m[2]); } catch (err) {
        throw new Error(`data-args for ${m[1]} is not valid JSON: ${m[2].slice(0, 80)} (${err.message})`);
      }
      assert(Array.isArray(parsed), `data-args for ${m[1]} must be a JSON array: ${m[2].slice(0, 80)}`);
    }
  }
  assert(count > 100, `expected the full delegated surface, saw only ${count} data-act sites`);
  const adapters = ctx.ACT_ADAPTER || {};
  const missing = [...names].filter(n => typeof ctx[n] !== 'function' && typeof adapters[n] !== 'function');
  assert(missing.length === 0, `${missing.length} data-act name(s) resolve to nothing: ${missing.join(', ')}`);
  // The generated markup path must resolve too.
  const generated = [...bootstrap.matchAll(/actData\('([A-Za-z_$][\w$]*)'/g)].map(x => x[1])
    .concat([...fs.readFileSync(path.join(STATIC, 'dashboard.js'), 'utf8')
      .matchAll(/actData(?:On)?\('([A-Za-z_$][\w$]*)'/g)].map(x => x[1]));
  const missingGen = [...new Set(generated)].filter(n => typeof ctx[n] !== 'function' && typeof adapters[n] !== 'function');
  assert(missingGen.length === 0, `generated markup references undefined action(s): ${missingGen.join(', ')}`);
  return `${count} sites, ${names.size} distinct actions, ${new Set(generated).size} generated`;
});

check('delegated listeners are registered for every action event', () => {
  const registered = Object.keys(listeners);
  for (const type of ['click', 'change', 'input', 'mouseover', 'keydown', 'error']) {
    assert(registered.includes(type), `no document-level '${type}' listener was registered`);
  }
  // A keydown-bound control must declare its key, or Enter is assumed.
  const keyed = indexHtml.match(/data-act-on="keydown(?::[^"]*)?"/g) || [];
  for (const attr of keyed) {
    assert(/keydown(?::[\w,+ ]+)?"$/.test(attr), `malformed keydown binding: ${attr}`);
  }
  return `${registered.length} listener types, ${keyed.length} keydown binding(s)`;
});

/* ---------------------------------------------------------------------------
   P5-U1..U3: the posture panel, per-transport configs, and the shortcuts.

   The report literals below are hand-written, and a hand-written literal can drift
   from the function that produces it — so `TestV61DashboardU1U3` in
   test_bridge_mcp.py builds a real `BridgeState.policy_report()` and asserts its key
   set matches `POLICY_REPORT_KEYS` here. Renaming a field therefore fails a Python
   test that says which side to update, instead of silently testing a shape the
   bridge no longer emits.
   --------------------------------------------------------------------------- */
const POLICY_REPORT_KEYS = ['version', 'generatedAt', 'mcpTools', 'riskLevel', 'actionableRisks',
  'exposed', 'risks', 'auth', 'confirmGate', 'network', 'tunnel', 'web', 'surface'];

function policyFixture(over) {
  const base = {
    version: '6.1.0',
    generatedAt: 1795540000.5,
    riskLevel: 'ok',
    actionableRisks: 0,
    exposed: false,
    risks: [],
    auth: { mode: 'scoped', readOnly: false, credentialConfigured: true,
            tokens: { count: 2, active: 2, revoked: 0, expired: 0,
                      byRole: { admin: 1, read: 1 }, roles: ['admin', 'read'] } },
    confirmGate: { version: '6.1.0', mode: 'write', pendingCount: 0, ttlSeconds: 300,
                   allowanceSeconds: 120, counters: {}, enabled: true, gatedToolCount: 34,
                   gatedTools: [], gatedJobKinds: ['run_luau'], destructiveToolCount: 6,
                   destructiveTools: [], destructiveNotGated: [] },
    network: { bind: { host: '127.0.0.1', port: 8077, public: false, loopback: true },
               maxBodyBytes: 33554432,
               cors: { allowlist: [], wildcard: false, policy: 'same-origin',
                       reflectsAllowedRequestOrigin: false, wildcardWhenNoOriginHeader: true } },
    tunnel: { state: 'stopped', publicUrl: '', localUrl: '', flavor: '' },
    web: { mode: 'read', methods: ['GET', 'HEAD'], allowHosts: [], denyHosts: [],
           maxBytes: 2097152, timeoutSeconds: 20, maxRedirects: 5,
           searchProviders: [], searchFallback: 'duckduckgo',
           blockPrivateNetworks: true, warning: null },
    surface: { mcpTools: 107, mcpResources: 14, mcpResourceTemplates: 3, mcpPrompts: 16 },
    mcpTools: { tools: 130, totalTools: 130, chars: 200110, approxTokens: 50027,
                deferTools: false, toolsets: [] },
  };
  return Object.assign(base, over || {});
}
const el = id => ctx.document.getElementById(id);

check('Control Center groups the expanded workbenches with accessible tabs', () => {
  const html = fs.readFileSync(path.join(STATIC, 'index.html'), 'utf8');
  const css = fs.readFileSync(path.join(STATIC, 'dashboard.css'), 'utf8');
  assert(/id="primary-nav"[^>]*role="tablist"/.test(html), 'primary navigation has no tablist semantics');
  for (const group of ['Build', 'Operate', 'Coordinate', 'Guides']) {
    assert(new RegExp(`class="nav-group-label">${group}<\\/span>`).test(html), `missing navigation group ${group}`);
  }
  for (const name of ['monitor', 'kit', 'virtual', 'quality', 'ops', 'plugin', 'playground', 'commands', 'workflow', 'facility', 'chat', 'prompts', 'tips']) {
    assert(new RegExp(`id="nav-${name}"[^>]*role="tab"`).test(html), `missing accessible tab ${name}`);
    assert(new RegExp(`id="tab-${name}"[^>]*role="tabpanel"[^>]*aria-labelledby="nav-${name}"`).test(html), `missing labelled panel ${name}`);
  }
  assert(/\.nav-group/.test(css) && /@media\(max-width:760px\)/.test(css), 'grouped navigation has no responsive treatment');
  assert(/id="tab-quality"/.test(html) && /135 MCP tools/.test(html), 'Quality Bench or current tool count is missing');
  assert(!/118 Total MCP Tools|33 reusable Luau modules/.test(html), 'stale dashboard counts remain visible');
  return '13 named panels, grouped navigation, roving tab semantics and current tool inventory';
});

check('Quality Bench builds bounded local audit, localization and sample payloads', () => {
  const html = fs.readFileSync(path.join(STATIC, 'index.html'), 'utf8');
  const css = fs.readFileSync(path.join(STATIC, 'dashboard.css'), 'utf8');
  for (const tool of ['audit_luau_module_graph', 'audit_luau_api_compatibility', 'audit_datastore_safety', 'audit_png_assets', 'audit_wav_quality']) {
    assert(html.includes(`"${tool}"`), `${tool} is not surfaced in the Quality Bench`);
  }
  for (const action of ['runFolderQualityAudit', 'runLocalizationAudit', 'runRuntimeSampleComparison', 'onChangeLocalizationInput']) {
    assert(ctx.resolveAction(action), `Quality Bench action ${action} does not resolve`);
  }
  for (const id of ['qa-local-dir', 'qa-max-files', 'qa-locales', 'qa-localization-csv', 'qa-localization-path', 'qa-localization-entries', 'qa-runtime-baseline', 'qa-runtime-candidate']) {
    assert(new RegExp(`id="${id}"`).test(html), `Quality Bench input ${id} is missing`);
  }
  assert(/source-free findings/i.test(html) && /nothing is uploaded or synced/i.test(html), 'read-only/output limits are not explained');
  assert(/\.qa-grid/.test(css) && /\.qa-sample-grid/.test(css) && /@media\(max-width:1060px\)/.test(css), 'Quality Bench is not responsive');

  el('qa-local-dir').value = 'roblox-bridge';
  el('qa-max-files').value = '42';
  const png = ctx.buildFolderQualityArgs('audit_png_assets');
  assert(png.localDir === 'roblox-bridge' && png.maxFiles === 42 && png.maxDimension === 4096 && png.maxPixels === 8388608, 'PNG request does not preserve bounded settings');
  const wav = ctx.buildFolderQualityArgs('audit_wav_quality');
  assert(wav.maxFiles === 42 && wav.maxEdgeSilenceMs === 250 && wav.maxDcOffset === 0.05, 'WAV thresholds are missing');
  el('qa-max-files').value = '501';
  let bounded = false;
  try { ctx.buildFolderQualityArgs('audit_datastore_safety'); } catch (_) { bounded = true; }
  assert(bounded, 'folder audit accepted a file cap above 500');
  el('qa-max-files').value = '42';

  el('qa-loc-mode').value = 'csvText';
  el('qa-locales').value = 'fr, ja-JP,fr';
  el('qa-localization-csv').value = 'Source,Context,Key,fr\nHello,,hello,Bonjour';
  const csv = ctx.buildLocalizationAuditArgs();
  assert(csv.csvText.includes('Source,Context') && csv.locales.length === 2 && csv.locales[1] === 'ja-JP', 'CSV text/locales are not normalized');
  el('qa-loc-mode').value = 'csvPath';
  el('qa-localization-path').value = 'roblox-kit/localization.csv';
  assert(ctx.buildLocalizationAuditArgs().csvPath === 'roblox-kit/localization.csv', 'CSV file mode did not produce csvPath');
  el('qa-loc-mode').value = 'entries';
  el('qa-localization-entries').value = JSON.stringify({ entries: [{ key: 'reward', source: 'Earn {amount}', context: 'toast', translations: { fr: 'Gagnez {amount}' } }] });
  assert(ctx.buildLocalizationAuditArgs().entries[0].context === 'toast', 'entries mode dropped supplied Source+Context context');

  el('qa-runtime-baseline').value = JSON.stringify({ schema: 'arena-runtime-samples/1' });
  el('qa-runtime-candidate').value = JSON.stringify({ schema: 'arena-runtime-samples/1' });
  el('qa-runtime-threshold').value = '7.5';
  assert(ctx.buildRuntimeSampleArgs().regressionThresholdPercent === 7.5, 'runtime threshold was not parsed');
  return 'folder caps, PNG/WAV thresholds, CSV/path/entries modes, context preservation and sample threshold validated';
});

check('Quality Bench keeps progress, review and error states aligned', () => {
  ctx.showQualityResult('qa-loc-result', 'Checking the supplied localization data…', 'Running offline audit…', false);
  assert(el('qa-loc-status').dataset.state === 'running', 'status is not marked running');
  assert(el('qa-loc-result').dataset.state === 'running', 'result is not marked running with its status');
  ctx.showQualityResult('qa-runtime-result', 'Comparison not performed. Resolve the listed input/context mismatches.', { comparable: false }, false);
  assert(el('qa-runtime-status').dataset.state === 'review', 'non-comparable samples are not marked for review');
  assert(el('qa-runtime-result').dataset.state === 'review', 'runtime result styling state diverges from its status');
  ctx.showQualityResult('qa-code-result', 'Could not run this audit.', 'bounded failure', true);
  assert(el('qa-code-status').dataset.state === 'error' && el('qa-code-result').dataset.state === 'error', 'error state is not synchronized');
  const css = fs.readFileSync(path.join(STATIC, 'dashboard.css'), 'utf8');
  assert(/\.qa-result\[data-state="running"\]/.test(css) && /\.qa-result\[data-state="review"\]/.test(css) && /\.qa-result\[data-state="error"\]/.test(css),
    'Quality Bench result styles do not cover progress, review and error states');
  return 'running, non-comparable review and error states reach both status and result panels';
});

check('Tool Runner searches the current catalog by name, description and fields', () => {
  const html = fs.readFileSync(path.join(STATIC, 'index.html'), 'utf8');
  assert(/id="tool-filter"[^>]*data-act="filterTools"/.test(html), 'searchable tool filter is missing or unwired');
  assert(ctx.resolveAction('filterTools'), 'filterTools does not resolve through delegated actions');
  ctx.setDashboardTools([
    { name: 'audit_localization', title: 'Localization audit', description: 'offline CSV entries', readOnly: true, properties: ['csvText', 'csvPath'] },
    { name: 'build_rig_animation', title: 'Animation', description: 'Motor6D keyframes', readOnly: false, properties: ['preset'] },
  ]);
  el('tool-filter').value = 'csvpath';
  ctx.filterTools();
  assert(el('tool-select').value === 'audit_localization', 'field-name search did not select the matching tool');
  assert(el('tool-filter-count').textContent === '1 of 2 tools', 'filtered catalog count is inaccurate');
  assert(/offline CSV/.test(el('tool-desc').textContent), 'tool description did not refresh after filtering');
  el('tool-filter').value = 'no-such-tool';
  ctx.filterTools();
  assert(el('tool-select').value === '' && /No matches/.test(el('tool-filter-count').textContent), 'empty search results are not surfaced');
  return 'searches names/descriptions/fields, updates read-only schemas and reports empty results';
});

check('U1: the posture banner fires on open auth and on an off gate, and only on those', () => {
  const cases = [
    ['scoped + write gate', policyFixture(), false],
    ['open auth', policyFixture({ riskLevel: 'critical', exposed: true, actionableRisks: 1,
      auth: { mode: 'open', readOnly: false, credentialConfigured: false,
              tokens: { count: 0, active: 0, revoked: 0, expired: 0, byRole: {}, roles: [] } } }), true],
    ['gate off', policyFixture({ riskLevel: 'medium', actionableRisks: 1,
      confirmGate: { mode: 'off', enabled: false, gatedToolCount: 34, gatedJobKinds: ['run_luau'],
                     destructiveNotGated: [], destructiveToolCount: 6 } }), true],
    // A public bind with a credential and a gate on is a *risk row*, not a banner:
    // if the banner fired for every finding, operators would stop reading it.
    ['public bind, scoped, gated', policyFixture({ riskLevel: 'high', exposed: true, actionableRisks: 1,
      risks: [{ id: 'public_bind', severity: 'high', message: 'bound to 0.0.0.0', fix: 'bind loopback' }],
      network: { bind: { host: '0.0.0.0', port: 8077, public: true, loopback: false },
                 maxBodyBytes: 33554432, cors: { allowlist: [], wildcard: false, policy: 'same-origin' } } }), false],
  ];
  for (const [label, report, wantBanner] of cases) {
    ctx.renderPolicy(report);
    const shown = el('policy-banner').classList.contains('show');
    assert(shown === wantBanner, `${label}: banner shown=${shown}, expected ${wantBanner}`);
    const pill = el('policy-risk-pill');
    assert(pill.textContent.indexOf(report.riskLevel) === 0,
      `${label}: pill reads "${pill.textContent}", expected it to start with "${report.riskLevel}"`);
    const wantClass = 'pill ' + (ctx.POLICY_PILL_CLASS[report.riskLevel] || 'info-pill');
    assert(pill.className === wantClass, `${label}: pill class "${pill.className}" != "${wantClass}"`);
  }
  // The banner says what is wrong in words an operator can act on, not just "risk".
  ctx.renderPolicy(policyFixture({ riskLevel: 'critical', exposed: true,
    auth: { mode: 'open', tokens: { count: 0, active: 0, revoked: 0, expired: 0, byRole: {}, roles: [] } },
    confirmGate: { mode: 'off', gatedToolCount: 34, gatedJobKinds: ['run_luau'], destructiveNotGated: [] } }));
  const msg = el('policy-banner-msg').textContent;
  assert(/no credential is configured/.test(msg), `banner does not explain open auth: ${msg}`);
  assert(/no human approving/.test(msg), `banner does not explain the off gate: ${msg}`);
  assert(/34/.test(msg), `banner drops the gated tool count: ${msg}`);
  // Cards read the report rather than inventing values.
  assert(el('policy-auth-mode').textContent === 'OPEN', el('policy-auth-mode').textContent);
  assert(/0\.0\.0\.0|127\.0\.0\.1/.test(el('policy-bind').textContent), el('policy-bind').textContent);
  assert(/loopback|PUBLIC/.test(el('policy-bind').textContent), el('policy-bind').textContent);
  assert(/2 total/.test(el('policy-tokens').textContent) || /0 total/.test(el('policy-tokens').textContent),
    el('policy-tokens').textContent);
  return `${cases.length} posture combinations, banner + pill + 4 cards asserted`;
});

check('U1: risk rows escape server-supplied text, and no risks says what that means', () => {
  ctx.renderPolicy(policyFixture({ riskLevel: 'high', actionableRisks: 1, risks: [
    { id: 'cors_wildcard', severity: 'medium',
      message: `allowlist is * <img src=x onerror=alert(1)>`,
      fix: `bind loopback '); alert('xss` },
  ] }));
  const html = el('policy-risks').innerHTML;
  assert(html.indexOf('<img') < 0, `a risk message became markup: ${html.slice(0, 160)}`);
  assert(/onerror=/.test(html) === false || /&#39;|&quot;/.test(html),
    `quotes in a risk fix were not escaped: ${html.slice(0, 160)}`);
  assert(/sev-medium/.test(html), `severity class missing: ${html.slice(0, 120)}`);
  assert(/cors_wildcard/.test(html), 'risk id missing');
  assert(handlersIn(html).length === 0, `inline handler survived into a risk row: ${handlersIn(html).join(', ')}`);
  ctx.renderPolicy(policyFixture());
  const empty = el('policy-risks').innerHTML;
  assert(/No risks reported/.test(empty), `empty state changed: ${empty.slice(0, 120)}`);
  assert(/not a guarantee/.test(empty), 'the empty state must not read as a clean bill of health');
  return 'hostile message + fix inert, empty state states its own limit';
});

check('U1: an unreadable report clears the panel instead of leaving stale numbers', () => {
  ctx.renderPolicy(policyFixture({ riskLevel: 'critical', exposed: true,
    auth: { mode: 'open', tokens: { count: 0, active: 0, revoked: 0, expired: 0, byRole: {}, roles: [] } } }));
  assert(el('policy-banner').classList.contains('show'), 'precondition: banner was showing');
  ctx.policyUnavailable('HTTP 401');
  assert(!el('policy-banner').classList.contains('show'), 'banner stayed up after the report went away');
  assert(el('policy-risk-pill').textContent === 'not measured', el('policy-risk-pill').textContent);
  for (const id of ['policy-auth-mode', 'policy-gate-mode', 'policy-bind',
                    'policy-tunnel', 'policy-cors', 'policy-tokens']) {
    assert(el(id).textContent === 'unknown', `${id} kept a stale value: "${el(id).textContent}"`);
  }
  const note = el('policy-risks').textContent;
  assert(/UNAVAILABLE/.test(note) && /nothing below is a measurement/.test(note),
    `the unavailable state does not say nothing was measured: ${note.slice(0, 140)}`);
  assert(/HTTP 401/.test(note), 'the reason is dropped');
  assert(ctx.policyReport() === null, 'a failed read kept the previous report for copying');
  // A malformed payload must degrade the same way rather than half-render.
  ctx.renderPolicy({ nope: true });
  assert(el('policy-risk-pill').textContent === 'not measured', 'a malformed report half-rendered');
  return 'banner down, 6 cards unknown, reason shown, stale report dropped';
});

check('U2: each transport builds only the URL it means', () => {
  const stdio = ctx.stdioMcpConfig().mcpServers['roblox-studio'];
  assert(stdio.command === 'python' && Array.isArray(stdio.args), 'stdio config is not a command');
  assert(stdio.url === undefined, 'a stdio config must not carry a url');
  assert(stdio.args.some(a => /mcp_server\.py$/.test(a)), `stdio args lose the server path: ${stdio.args}`);

  const local = ctx.localHttpMcpConfig().mcpServers['roblox-studio-http'];
  assert(local.type === 'http' && local.url === 'http://127.0.0.1:8077/mcp', local.url);
  assert(/^Bearer /.test(local.headers.Authorization), 'local config has no bearer header');

  const tunnel = ctx.tunnelHttpMcpConfig('https://abc.trycloudflare.com/').mcpServers['roblox-studio-tunnel'];
  assert(tunnel.url === 'https://abc.trycloudflare.com/mcp', tunnel.url);
  assert(tunnel.url !== local.url, 'the tunnel config points at the local origin');
  return 'stdio (command+args), local (origin), tunnel (given url, trailing slash stripped)';
});

check('U2: the tunnel card refuses to fall back to this page origin', () => {
  // No live tunnel and nothing typed: the old code emitted `window.location.origin`
  // under a heading that said tunnel, which fails remotely with an error that never
  // mentions the tunnel.
  ctx.LAST_TUNNEL_RESET_FOR_TEST();
  ctx.renderTunnelConfig();
  const refused = el('cfg-http-tunnel').textContent;
  assert(refused.indexOf('mcpServers') < 0, `a config was emitted with no tunnel: ${refused.slice(0, 120)}`);
  assert(/No public tunnel URL is known/.test(refused), refused.slice(0, 140));
  assert(/deliberately does not fall back/.test(refused), 'the refusal does not explain itself');
  assert(el('cfg-tunnel-state').className.indexOf('off') > 0, el('cfg-tunnel-state').className);

  ctx.LAST_TUNNEL_SET_FOR_TEST('online', 'https://abc.trycloudflare.com');
  ctx.renderTunnelConfig();
  const cfg = JSON.parse(el('cfg-http-tunnel').textContent);
  assert(cfg.mcpServers['roblox-studio-tunnel'].url === 'https://abc.trycloudflare.com/mcp',
    cfg.mcpServers['roblox-studio-tunnel'].url);
  assert(el('cfg-tunnel-state').className.indexOf('on') > 0, el('cfg-tunnel-state').className);
  return 'refuses with no tunnel, emits the live URL when there is one';
});

check('Cloudflare 429 recovery exposes a live retry countdown', () => {
  assert(ctx.tunnelRetryLabel({ lastErrorCode: 'rate_limited', retryInSeconds: 28 })
    === ' · next attempt in ~28s', 'the rate-limit countdown is missing');
  assert(ctx.tunnelRetryLabel({ lastErrorCode: 'rate_limited', retryInSeconds: -4 })
    === ' · next attempt in ~0s', 'the countdown must clamp elapsed retries to zero');
  assert(ctx.tunnelRetryLabel({ state: 'starting', retryInSeconds: 28 }) === '',
    'an ordinary startup must not look rate-limited');
  assert(ctx.tunnelRetryLabel({ lastErrorCode: 'rate_limited', retryInSeconds: 'invalid' }) === '',
    'malformed retry data must not render NaN');
  return 'countdown rendered, clamped, and scoped to rate_limited';
});

check('U3: shortcuts never fire while typing or with a modifier held', () => {
  const typing = ctx.isTypingTarget;
  for (const tag of ['INPUT', 'TEXTAREA', 'SELECT']) {
    assert(typing({ tagName: tag }) === true, `${tag} must count as typing`);
  }
  assert(typing({ tagName: 'DIV', isContentEditable: true }) === true, 'contentEditable must count');
  assert(typing({ tagName: 'DIV' }) === false, 'a plain div is not a typing target');
  assert(typing(null) === false, 'a missing target is not a typing target');

  let prevented = 0;
  const ev = over => Object.assign({ key: 'r', ctrlKey: false, metaKey: false, altKey: false,
    defaultPrevented: false, target: { tagName: 'DIV' },
    preventDefault() { this.defaultPrevented = true; prevented += 1; } }, over || {});

  ctx.onDashboardKeydown(ev({ target: { tagName: 'INPUT' } }));
  ctx.onDashboardKeydown(ev({ ctrlKey: true }));
  ctx.onDashboardKeydown(ev({ metaKey: true, key: '/' }));
  ctx.onDashboardKeydown(ev({ altKey: true, key: 'g' }));
  ctx.onDashboardKeydown(ev({ defaultPrevented: true }));
  assert(prevented === 0, `${prevented} shortcut(s) fired while typing or with a modifier held`);

  // The positive path that needs no DOM: `/` with nothing to focus must say so
  // rather than throw or silently focus an unrelated field.
  ctx.onDashboardKeydown(ev({ key: '/' }));
  assert(prevented === 1, `slash did not preventDefault the browser's quick-find (prevented=${prevented})`);
  assert(/no search field/i.test(el('toast').textContent), el('toast').textContent);
  assert(ctx.CHORD_TARGETS.o === 'ops', 'g+o must open the Operations section');
  assert(ctx.CHORD_TARGETS.w === 'workflow', 'g+w must open the Workflow canvas');
  assert(Object.keys(ctx.CHORD_TARGETS).length === 2,
    'an unbound chord was added without documenting it in the Tips section');
  const tipsSrc = fs.readFileSync(path.join(STATIC, 'dashboard.js'), 'utf8');
  assert(/`g` then `w` opens the Workflow canvas/.test(tipsSrc),
    'the Tips section does not mention the g+w chord');
  return '5 guard cases inert, / prevents quick-find and toasts, g+o → Operations, g+w → Workflow';
});

check('v8 command palette filters, opens, and view prefs toggle safely', () => {
  const items = [
    { title: 'Refresh operations panel', hint: 'ops' },
    { title: 'Go to Overview', hint: 'section' },
    { title: 'Refresh metrics', hint: 'metrics' },
  ];
  assert(ctx.filterPalette(items, '').length === 3, 'empty query keeps every item');
  assert(ctx.filterPalette(items, 'ref')[0].title === 'Refresh operations panel', 'prefix match ranks first');
  assert(ctx.filterPalette(items, 'metrics')[0].title === 'Refresh metrics', 'substring match works');
  assert(ctx.filterPalette(items, 'rfrshm').length >= 1, 'subsequence match works');
  assert(ctx.filterPalette(items, 'zzzz').length === 0, 'non-match empties the list');
  const actions = ctx.paletteActions();
  assert(actions.some(a => a.title === 'Refresh operations panel'), 'palette offers ops refresh');
  // Section jumps are built from [role=tab] elements; the harness stub DOM
  // returns no querySelectorAll matches, so that source is exercised in the
  // browser only. The ops actions below are the stub-verifiable half.
  ctx.openPalette();
  assert(ctx.paletteOpen() === true, 'openPalette marks the palette open');
  assert(!el('palette').hidden, 'palette element is shown');
  assert(el('palette-list').children.length > 0, 'palette rows rendered');
  ctx.closePalette();
  assert(ctx.paletteOpen() === false && el('palette').hidden, 'closePalette hides it');
  ctx.toggleDensity();
  assert(ctx.document.body.dataset.density === 'compact', 'density toggles to compact');
  ctx.toggleDensity();
  assert(!ctx.document.body.dataset.density, 'density toggles back');
  assert(ctx.setAccent('teal') === true && ctx.document.body.dataset.accent === 'teal', 'teal accent applies');
  assert(ctx.setAccent('nope') === false, 'unknown accent refused');
  ctx.setAccent('blue');
  return 'fuzzy filter ranks prefix over substring over subsequence; palette and prefs verified';
});

check('the page keeps its token out of URLs', () => {
  const src = stripComments(fs.readFileSync(path.join(STATIC, 'dashboard.js'), 'utf8'));
  const leaks = src.match(/[?&]token=/g) || [];
  assert(leaks.length === 0, `dashboard.js still puts a token in a query string (${leaks.length} site(s))`);
  assert(!/window\.open\([^)]*\/api\//.test(src), 'a credentialed route must not be opened as a bare URL');
  assert(src.includes('/api/sse-ticket'), 'the SSE stream must redeem a ticket, not a token');
  assert(src.includes('?ticket='), 'EventSource must use the one-shot ticket');
  assert(!/new EventSource\([^)]*getToken\(\)/.test(src), 'EventSource is still given the raw token');
  return 'EventSource uses /api/sse-ticket + ?ticket=';
});

// ---------------------------------------------------------------------------
// v6.5 workflow canvas: the model is pure, so it is checked directly.
// ---------------------------------------------------------------------------
const wf = ctx.WorkflowCanvas;

function wfFixture() {
  return {
    schema: 'arena-workflow/1',
    laneOrder: ['queued', 'active', 'blocked', 'review', 'done'],
    counts: { agents: 2, agentsOnline: 2, agentsBusy: 1, queued: 1, active: 1, review: 1, done: 0, open: 2 },
    nodes: [
      { id: 'agent-a1', kind: 'agent', agentId: 'agent-a1', name: 'Builder', role: 'builder',
        status: 'online', online: true, busy: true, openTasks: 2, inboxUnread: 0, ageSeconds: 2 },
      { id: 'agent-a2', kind: 'agent', agentId: 'agent-a2', name: 'QA', role: 'qa',
        status: 'idle', online: true, busy: false, openTasks: 0, inboxUnread: 1, ageSeconds: 5 },
      { id: 'task-t1', kind: 'task', taskId: 'task-t1', title: 'Build the HUD', status: 'in_progress',
        lane: 'active', priority: 'high', assignee: 'agent-a1', assigneeId: 'agent-a1',
        assigneeName: 'Builder', createdBy: 'operator', ageSeconds: 120, tags: ['ui'],
        blockedBy: [], artifacts: [], needsReview: false, resultPreview: '' },
      { id: 'task-t2', kind: 'task', taskId: 'task-t2', title: 'Verify the HUD', status: 'todo',
        lane: 'queued', priority: 'normal', assignee: 'agent-a2', assigneeId: 'agent-a2',
        assigneeName: 'QA', createdBy: 'operator', ageSeconds: 90, tags: [],
        blockedBy: ['task-t1'], artifacts: [], needsReview: false, resultPreview: '' },
      { id: 'task-t3', kind: 'task', taskId: 'task-t3', title: 'Ship the HUD', status: 'done',
        lane: 'review', priority: 'low', assignee: 'agent-a1', assigneeId: 'agent-a1',
        assigneeName: 'Builder', createdBy: 'operator', ageSeconds: 30, tags: [],
        blockedBy: [], artifacts: ['StarterGui.HUD'], needsReview: true, resultPreview: 'built' },
    ],
    edges: [
      { id: 'assigned:task-t1', kind: 'assigned', from: 'agent-a1', to: 'task-t1' },
      { id: 'assigned:task-t2', kind: 'assigned', from: 'agent-a2', to: 'task-t2' },
      { id: 'depends:task-t2:task-t1', kind: 'depends_on', from: 'task-t1', to: 'task-t2' },
      { id: 'dangling', kind: 'assigned', from: 'agent-ghost', to: 'task-t1' },
    ],
  };
}

check('the workflow canvas exports a versioned, pure layout model', () => {
  assert(wf, 'window.WorkflowCanvas is missing');
  assert(wf.VERSION === '6.5.0', `canvas version is ${wf.VERSION}`);
  assert(typeof wf.layout === 'function' && typeof wf.esc === 'function', 'layout/esc must be exported');
  const a = wf.layout(wfFixture());
  const b = wf.layout(wfFixture());
  assert(JSON.stringify(a.cards.map(c => [c.id, c.x, c.y])) ===
         JSON.stringify(b.cards.map(c => [c.id, c.x, c.y])), 'layout is not deterministic');
  assert(a.cards.length === 5, `expected 5 cards, got ${a.cards.length}`);
  return `5 cards, ${a.edges.length} edges, ${a.width}×${a.height}`;
});

check('workflow layout separates agents from lanes and keeps edges honest', () => {
  const model = wf.layout(wfFixture());
  const agents = model.cards.filter(c => c.node.kind === 'agent');
  const tasks = model.cards.filter(c => c.node.kind === 'task');
  assert(agents.length === 2 && tasks.length === 3, 'fixture did not produce 2 agents + 3 tasks');
  const agentRight = Math.max(...agents.map(c => c.x + c.w));
  for (const t of tasks) {
    assert(t.x > agentRight, `task ${t.id} overlaps the agent column (${t.x} <= ${agentRight})`);
  }
  const laneX = {};
  tasks.forEach(t => { laneX[t.node.lane] = t.x; });
  const laneOrder = ['queued', 'active', 'review'];
  for (let i = 1; i < laneOrder.length; i += 1) {
    assert(laneX[laneOrder[i - 1]] < laneX[laneOrder[i]],
      `lane columns are out of order: ${laneOrder[i - 1]}=${laneX[laneOrder[i - 1]]}, ${laneOrder[i]}=${laneX[laneOrder[i]]}`);
  }
  assert(model.edges.length === 3, `a dangling edge survived layout: ${model.edges.map(e => e.id)}`);
  assert(model.laneHeads.length === 5, 'every lane needs a header, even when empty');
  return '3 real edges, dangling edge dropped, columns ordered queued < active < review';
});

check('workflow layout honours dragged positions and filters', () => {
  const manual = new Map([['task-t3', { x: 1234, y: 56 }]]);
  const model = wf.layout(wfFixture(), manual);
  const moved = model.cards.find(c => c.id === 'task-t3');
  assert(moved.x === 1234 && moved.y === 56, `manual position ignored: ${moved.x},${moved.y}`);
  wf.state.lane = 'review';
  const filtered = wf.layout(wfFixture());
  wf.state.lane = '';
  assert(filtered.cards.filter(c => c.node.kind === 'task').length === 1,
    'lane filter did not reduce the board to the review lane');
  assert(filtered.cards.filter(c => c.node.kind === 'agent').length === 2,
    'lane filter must never hide the agents');
  return 'drag override honoured, lane filter keeps agents';
});

check('workflow escaping and text handling are inert', () => {
  const evil = '<img src=x onerror="alert(1)">\'&';
  const out = wf.esc(evil);
  // The text "onerror=" surviving is fine — it is inert once `<` is encoded.
  // What matters is that no raw tag survives.
  assert(!/<img/i.test(out) && !/</.test(out), `esc left live markup: ${out}`);
  assert(out.indexOf('&lt;img') === 0, out);
  assert(wf.esc(null) === '' && wf.esc(0) === '0', 'esc must stringify null and numbers predictably');
  assert(wf.ageLabel(5) === '5s' && wf.ageLabel(120) === '2m' && wf.ageLabel(7200) === '2h', 'age labels drifted');
  const src = stripComments(fs.readFileSync(path.join(STATIC, 'workflow_canvas.js'), 'utf8'));
  assert(!/\.innerHTML\s*=/.test(src), 'the canvas assigns innerHTML; build nodes instead');
  assert(!/insertAdjacentHTML|document\.write|eval\(/.test(src), 'the canvas uses an HTML/eval sink');
  assert(!/[?&]token=/.test(src), 'the canvas put a token in a URL');
  assert(/textContent/.test(src), 'the canvas should render text through textContent');
  return 'esc, age labels, no HTML sinks, no token in URLs';
});

check('the workflow canvas is wired into the dashboard shell', () => {
  const html = fs.readFileSync(path.join(STATIC, 'index.html'), 'utf8');
  const css = fs.readFileSync(path.join(STATIC, 'dashboard.css'), 'utf8');
  assert(/data-args='\["workflow"\]'/.test(html), 'the nav has no Workflow Canvas tab');
  assert(/id="tab-workflow"/.test(html), 'the workflow pane is missing');
  assert(/id="wf-canvas"/.test(html) && /id="wf-cards"/.test(html), 'the canvas host is missing');
  const dash = html.indexOf('/static/dashboard.js');
  const wfScript = html.indexOf('/static/workflow_canvas.js');
  assert(dash >= 0 && wfScript > dash, 'workflow_canvas.js must load after dashboard.js');
  assert(/\.wf-canvas\{/.test(css) && /\.wf-card\{/.test(css), 'the canvas styles are missing');
  const js = fs.readFileSync(path.join(STATIC, 'dashboard.js'), 'utf8');
  assert(/WorkflowCanvas\.activate\(name === 'workflow'\)/.test(js),
    'showTab does not start/stop the canvas polling');
  assert(html.indexOf('id="tab-workflow"') > html.indexOf('id="tab-plugin"'),
    'the canvas tab should come after the plugin tab');
  return 'tab, pane, script order, styles and showTab hook all present';
});

check('Facility is separate, interactive, accessible, and backed by live AgentBus work', () => {
  const html = fs.readFileSync(path.join(STATIC, 'index.html'), 'utf8');
  const css = fs.readFileSync(path.join(STATIC, 'dashboard.css'), 'utf8');
  const src = stripComments(fs.readFileSync(path.join(STATIC, 'facility.js'), 'utf8'));
  assert(/data-args='\["facility"\]'/.test(html) && /id="tab-facility"/.test(html), 'Facility must be a separate tab/pane');
  assert(/Intent &amp; directives/.test(html) && /id="facility-directive"/.test(html), 'public intent/directive panel is absent');
  for (const dir of ['left','right','up','down']) assert(new RegExp('id="facility-pan-'+dir+'"').test(html) && new RegExp("facility-pan-'\\+dir").test(src), 'pan control missing or unwired: '+dir);
  assert(/facility-day-number/.test(html) && /facility-quota-target/.test(html) && /facility-end-day/.test(html) && /facility-start-day/.test(html), 'manager day/quota controls are missing');
  assert(/facility-loadout-agent/.test(html) && /facility-gear-save/.test(html) && /facility-gear-clear/.test(html), 'local deployment loadout editor is incomplete');
  assert(/facility-history-list/.test(html) && /facility-history-count/.test(html) && /id="facility-history-export"/.test(html)
    && /facility-day-history/.test(css), 'local day closeout ledger or CSV export is incomplete');
  assert(/bind\('facility-history-export', 'click', exportDayHistory\)/.test(src)
    && /window\.addEventListener\('storage', handleManagerStorage\)/.test(src)
    && /state\.manager = readManagerState\(\)/.test(src), 'manager CSV or lazy cross-tab synchronization is not wired');
  assert(/id="facility-alerts"[^>]*aria-live="polite"/.test(html) && /facility-new-risk/.test(html) && /facility-new-form/.test(html), 'polite containment alert or abnormality composer fields are missing');
  assert(/prefers-reduced-motion/.test(css) && /facility-paused/.test(css) && /facility-manager-console/.test(css), 'reduced-motion, pause, or manager styling missing');
  assert(/toAgent:\(state\.selected\.item\.agentId\|\|state\.selected\.item\.id\)/.test(src), 'directive target is not the registered agent id');
  assert(/renderManagerConsole\(\);/.test(src) && /renderContainmentAlerts\(\);/.test(src), 'manager or containment views are disconnected from the render flow');
  assert(/bind\('facility-end-day', 'click', endDay\)/.test(src) && /bind\('facility-start-day', 'click', startNextDay\)/.test(src), 'manager day transitions are not wired');
  assert(src.includes("$('facility-composer') || $('facility-push-form')")
    && src.includes("$('facility-compose-btn') || $('facility-push-toggle')"), 'Escape does not dismiss the active composer and reset its accessibility state');
  for (const action of ['facility_adopt', 'facility_breach', 'facility_suppression_order', 'facility_seal']) {
    assert(src.includes("action: '" + action + "'"), 'missing interactive workflow action ' + action);
  }
  assert(/decorative/i.test(src) && /simulated only/i.test(src), 'visual avatar movement must remain explicitly simulated');
  assert(!/\.innerHTML\s*=|insertAdjacentHTML|document\.write|eval\(/.test(src), 'Facility must not render untrusted text through HTML/eval sinks');
  assert(/aria-pressed/.test(src) && /textContent/.test(src), 'accessible pause state or safe text rendering missing');
  assert(/PUBLIC INTENT/.test(src) && /m\.meta\.kind==='public_intent'/.test(src), 'only explicitly authored public intent may receive that timeline label');
  assert(/toLocaleString\(\)/.test(src) && /dateTime/.test(src), 'timeline entries need human-readable and machine-readable timestamps');
  assert(/task\.resultPreview/.test(src), 'task details should show the actual board result preview');
  assert(/FACILITY_MOTIFS/.test(src) && /facility-art-glyph/.test(src) && /motif\.mark/.test(src)
    && /facility-art-glyph\.motif-ink-gull/.test(css) && /facility-art-glyph\.motif-porcelain-choir/.test(css)
    && /facility-art-glyph\.motif-root-watcher/.test(css), 'abstract CSS chamber motifs are incomplete');
  assert(!/\/static\/images\/anomaly-[^'"\s]+\.png/.test(src), 'Facility must not depend on unreviewed artwork files');
  return 'real task actions; manager day/quota/equipment loop; breach alarms; abstract local motifs; safe, accessible DOM';
});

check('workflow canvas surfaces truncation and requests bounded pages', () => {
  const src = stripComments(fs.readFileSync(path.join(STATIC, 'workflow_canvas.js'), 'utf8'));
  assert(/'limit=300', 'offset='/.test(src), 'canvas request omits offset pagination');
  assert(/query=' \+ encodeURIComponent/.test(src), 'server-side search is not sent');
  assert(/Showing ' \+ page\.returned \+ ' of ' \+ page\.filteredTotal/.test(src), 'partial graph is not surfaced');
  assert(/state\.offset = p\.nextOffset/.test(src), 'next-page control does not advance');
  assert(/state\.offset = Math\.max\(0, state\.offset - p\.limit\)/.test(src), 'previous-page control does not retreat');
  return 'offset/query are bounded; truncation is visible; previous/next page actions exist';
});

check('Virtual Draft Studio exposes safe compare/fork/restore/manifest actions', () => {
  assert(/id="vs-base-stage"/.test(pageHtml), 'no baseline draft selector in the Virtual Studio tab');
  for (const action of ['diffVirtualStages', 'cloneVirtualStage', 'restoreVirtualStage', 'manifestVirtualStage', 'verifyExportVirtualStage', 'inventoryVirtualInstances', 'inventoryVirtualScripts', 'auditVirtualDependencies', 'auditVirtualAssets', 'auditVirtualSecurity', 'saveManifestVirtualStage', 'verifyManifestVirtualStage']) {
    assert(new RegExp(`data-act="${action}"`).test(pageHtml), `${action} is not wired in the Virtual Studio tab`);
    assert(ctx.resolveAction(action), `the delegated action ${action} does not resolve`);
  }
  const script = fs.readFileSync(path.join(STATIC, 'dashboard.js'), 'utf8');
  assert(/action: 'diff', baseStageId, stageId/.test(script), 'dashboard does not submit the selected baseline and target');
  assert(/expectedHash: reviewed\.targetHash/.test(script) && /expectedBaseHash: reviewed\.baseHash/.test(script), 'restore does not pin both drafts to hashes from the selected diff');
  assert(/Compare these exact drafts first/.test(script), 'restore does not require a matching, reviewed draft diff');
  assert(/confirmRestore: true/.test(script) && /window\.confirm\(`Replace/.test(script), 'restore is not explicitly confirmed');
  assert(/action: 'manifest'/.test(script), 'the release manifest action is not requested');
  assert(/action: 'verify_export'/.test(script), 'artifact byte verification is not requested');
  assert(/action: 'instance_inventory'/.test(script), 'draft value-free instance inventory is not requested');
  assert(/action: 'script_inventory'/.test(script) && /action: 'audit_assets'/.test(script), 'draft script inventory/asset audit are not requested');
  assert(/action: 'dependency_audit'/.test(script), 'staged ModuleScript dependency audit is not requested');
  assert(/action: 'security_audit'/.test(script), 'staged script security review is not requested');
  assert(/action: 'save_manifest'/.test(script) && /action: 'verify_manifest'/.test(script), 'manifest persistence/verification are not requested');
  assert(/Raw script source is never included/.test(pageHtml), 'the UI does not disclose the source-redaction rule');
  return 'compare/fork/restore, value-free instance and source-free script inventories, dependency/asset/security audits, and release evidence are wired';
});

check('work package UI uses a server dry-run before explicit import', () => {
  const src = stripComments(fs.readFileSync(path.join(STATIC, 'workflow_canvas.js'), 'utf8'));
  assert(/action: 'package_export'/.test(src), 'task inspector has no work package export action');
  assert(/action: 'package_import',[\s\S]{0,80}dryRun: true/.test(src), 'package import lacks a server-side preview');
  assert(/dryRun: false/.test(src), 'explicit apply control is missing');
  assert(/128 \* 1024/.test(src), 'browser package size guard missing');
  assert(/Imported text is never executed/.test(src), 'UI does not warn about untrusted imported content');
  assert(!/\.innerHTML\s*=|insertAdjacentHTML|document\.write|eval\(/.test(src), 'package UI added unsafe rendering');
  return 'bounded JSON input, server dry-run, explicit apply, no instruction execution, safe DOM rendering';
});

check('the canvas starts paused and only polls while visible', () => {
  assert(wf.state.active === false, 'the canvas must not poll before its tab is opened');
  assert(wf.state.mounted === false, 'the canvas mounted itself before activation');
  wf.activate(false);
  assert(wf.state.mounted === false, 'activate(false) must not mount the canvas');
  return 'lazy mount; polling gated on state.active';
});

check('workflow canvas minimap and bounded layout export/import work safely', () => {
  const html = fs.readFileSync(path.join(STATIC, 'index.html'), 'utf8');
  assert(/id="wf-minimap"/.test(html) && /id="wf-minimap-toggle"/.test(html), 'minimap markup missing');
  assert(/id="wf-layout-export"/.test(html) && /id="wf-layout-import"/.test(html), 'layout import/export buttons missing');
  assert(/id="wf-push-subtasks"/.test(html), 'subtasks textarea missing from composer');
  assert(!/press <kbd>w<\/kbd> from anywhere/.test(html), 'stale single-key chord hint should say g then w');
  wf.state.positions.set('task-t1', { x: 412.6, y: 88.2 });
  const exported = wf.exportLayoutData();
  wf.state.positions.clear();
  assert(exported.schema === 'arena-wf-layout/1', 'wrong layout export schema');
  assert(exported.positions['task-t1'].x === 413 && exported.positions['task-t1'].y === 88, 'export did not round positions');
  const parsed = wf.parseLayoutImport(JSON.stringify(exported));
  assert(parsed.positions.get('task-t1').x === 413, 'round-trip import lost task-t1');
  let badSchema = false;
  try { wf.parseLayoutImport(JSON.stringify({ schema: 'bad/0', positions: {} })); } catch (_) { badSchema = true; }
  assert(badSchema, 'parseLayoutImport accepted bad schema');
  let badCoord = false;
  try { wf.parseLayoutImport(JSON.stringify({ schema: 'arena-wf-layout/1', positions: { 'task-x': { x: 1e9, y: 0 } } })); } catch (_) { badCoord = true; }
  assert(badCoord, 'parseLayoutImport accepted out-of-range coordinate');
  let tooBig = false;
  try { wf.parseLayoutImport('{"schema":"arena-wf-layout/1","positions":{},"pad":"' + 'a'.repeat(70000) + '"}'); } catch (_) { tooBig = true; }
  assert(tooBig, 'parseLayoutImport accepted payload > 64 KiB');
  const model = wf.layout(wfFixture());
  wf.renderMinimap(model);
  assert(el('wf-minimap').children.length >= 5, 'minimap did not render card rectangles');
  return 'arena-wf-layout/1 round-trip, bounds/schema rejections, 5+ minimap rects';
});

const fac = ctx.Facility;

check('Facility starts lazy and stops polling when deactivated via showTab', () => {
  assert(fac && fac.VERSION === '8.3.0', 'window.Facility version missing');
  assert(fac.state.active === false && fac.state.mounted === false, 'Facility polled or mounted before tab activation');
  fac.activate(false);
  assert(fac.state.mounted === false && fac.state.timer === null, 'activate(false) must leave Facility unmounted and stopped');
  const persisted = fac.normalizeManagerState({
    schema: 'arena-facility-manager/1', day: 7, phase: 'active', quota: 35,
    startedAt: Date.now() / 1000, endedAt: null, history: [], loadouts: {},
  }, Date.now() / 1000);
  ctx.localStorage.setItem('arena_facility_manager_v1', JSON.stringify(persisted));
  assert(fac.mount() && fac.state.manager.day === 7 && el('facility-day-number').textContent === '07',
    'lazy mount did not re-read and render the latest browser-local manager state');
  assert((ctx.windowListeners.storage || []).includes(fac.handleManagerStorage), 'cross-tab storage listener was not mounted');
  ctx.localStorage.removeItem('arena_facility_manager_v1');
  fac.state.manager = fac.normalizeManagerState(null, Date.now() / 1000);
  const dashSrc = fs.readFileSync(path.join(STATIC, 'dashboard.js'), 'utf8');
  assert(/Facility\.activate\(name === 'facility'\)/.test(dashSrc), 'showTab does not call Facility.activate');
  return 'lazy mount re-reads local state and attaches cross-tab sync; showTab wired to Facility.activate';
});

check('Facility manager closes and starts days without mutating active work or leases', () => {
  const now = Date.now() / 1000;
  const startedAt = now - 500;
  const manager = fac.normalizeManagerState({
    schema: 'arena-facility-manager/1', day: 4, phase: 'active', quota: 10,
    startedAt, endedAt: null, history: [], loadouts: {},
  }, now);
  const tasks = [
    { taskId: 'file-he', status: 'done', tags: ['facility-abnormality', 'facility-risk:HE'],
      review: { state: 'approved', at: startedAt + 100 } },
    { taskId: 'file-waw', status: 'done', tags: ['facility-abnormality', 'facility-risk:WAW'],
      review: { state: 'changes_requested', at: startedAt + 110 } },
    { taskId: 'old-file', status: 'done', tags: ['facility-abnormality', 'facility-risk:ALEPH'],
      review: { state: 'approved', at: startedAt - 5 } },
    { taskId: 'active-agent-work', status: 'in_progress', lane: 'active', assigneeId: 'agent-1',
      lease: { owner: 'agent-1', expiresAt: now + 600, seconds: 900 },
      subtasks: [{ id: 's-1', status: 'in_progress', assignee: 'agent-1', lease: { owner: 'agent-1' } }] },
  ];
  const before = JSON.stringify(tasks);
  assert(fac.quotaProgress(tasks, manager, now).earned === 14, 'quota must count only approved, in-window abnormalities at risk PE values');
  assert(fac.isFacilityAbnormality(tasks[0]) && !fac.isFacilityAbnormality(tasks[3]), 'abnormality tagging was not respected');
  assert(fac.taskNeedsSuppression({ status: 'blocked', tags: ['facility-abnormality', 'facility-breach'] }), 'explicit breach must raise an alarm');
  assert(!fac.taskNeedsSuppression({ status: 'blocked', tags: ['facility-abnormality'], blockedBy: ['task-upstream'] }), 'ordinary dependency blocks must not be mistaken for breaches');
  assert(!fac.taskNeedsSuppression({ status: 'blocked', tags: ['facility-abnormality'] }), 'an adopted blocked task must receive an explicit manager breach declaration before suppression');

  fac.state.manager = manager;
  fac.state.tasks = tasks;
  fac.state.agents = [{ agentId: 'agent-1', name: 'Lease Holder', online: true }];
  assert(fac.endDay() === true, 'manager should be able to close the day');
  assert(fac.state.manager.phase === 'intermission' && fac.state.manager.day === 4, 'end day did not enter the deployment window');
  assert(el('facility-history-list').textContent.includes('DAY 04')
    && el('facility-history-list').textContent.includes('14 / 10 PE earned')
    && el('facility-history-list').textContent.includes('QUOTA MET'), 'day closeout was not added to the visible ledger');
  assert(JSON.stringify(fac.state.tasks) === before, 'ending the day changed an AgentBus task or lease');
  assert(ctx.localStorage.getItem('arena_facility_manager_v1') !== null, 'manager state was not persisted locally');
  assert(fac.setQuotaTarget('57') && fac.state.manager.quota === 57, 'manager quota adjustment failed');
  assert(fac.state.manager.endedQuota === 10 && el('facility-quota-target-label').textContent === '10'
    && el('facility-quota-target').value === '57', 'intermission quota must target tomorrow without rewriting today’s closeout');
  const restored = fac.normalizeManagerState(JSON.parse(ctx.localStorage.getItem('arena_facility_manager_v1')), now);
  assert(restored.endedQuota === 10 && restored.quota === 57, 'intermission closeout and next-day quota did not survive reload normalization');
  fac.state.pagination = { truncated: true };
  fac.renderManagerConsole();
  assert(el('facility-quota-note').textContent.includes('may be incomplete'), 'truncated task pages must warn about quota coverage');
  fac.state.pagination = null;
  assert(fac.startNextDay() && fac.state.manager.day === 5 && fac.state.manager.phase === 'active', 'next day did not start');
  assert(fac.quotaProgress(tasks, fac.state.manager, Date.now() / 1000).earned === 0, 'previous-day PE leaked into the next day');
  assert(JSON.stringify(fac.state.tasks) === before, 'starting the next day changed an AgentBus task or lease');
  el('facility-loadout-agent').value = 'agent-1';
  el('facility-gear-weapon').value = 'Quietus baton';
  el('facility-gear-suit').value = 'Containment weave';
  assert(fac.saveLoadout() && fac.state.manager.loadouts['agent-1'].weapon === 'Quietus baton', 'browser-local equipment issue failed');
  assert(el('facility-rooms').textContent.includes('E.G.O. · Quietus baton / Containment weave'), 'issued loadout is not shown on the agent pod');
  assert(JSON.stringify(fac.state.tasks) === before, 'equipping an agent changed a task or lease');
  assert(fac.clearLoadout() && !fac.state.manager.loadouts['agent-1'], 'returning equipment to storage failed');

  fac.state.manager = fac.normalizeManagerState(null, Date.now() / 1000);
  fac.state.tasks = [];
  fac.state.agents = [];
  ctx.localStorage.removeItem('arena_facility_manager_v1');
  return 'approved risk PE; manual day transition; local persistence; task status, worker and leases unchanged';
});

check('Facility manager state syncs across tabs and exports its quota ledger as CSV', () => {
  const now = Date.now() / 1000;
  const closedAt = 1700000000;
  const remote = {
    schema: 'arena-facility-manager/1', day: 9, phase: 'intermission', quota: 57,
    endedQuota: 12, startedAt: closedAt - 1000, endedAt: closedAt + 100,
    history: [
      { day: 8, earned: 14, quota: 10, endedAt: closedAt },
      { day: 9, earned: 6, quota: 12, endedAt: closedAt + 100 },
    ],
    loadouts: { 'agent-sync': { weapon: 'Lantern carbine', suit: 'Porcelain shell' } },
  };
  fac.state.manager = fac.normalizeManagerState(null, now);
  fac.state.tasks = [];
  fac.state.agents = [{ agentId: 'agent-sync', name: 'Cross-tab Agent', online: true }];
  el('facility-loadout-agent').value = 'agent-sync';
  fac.render();
  assert(el('facility-history-export').disabled, 'CSV export should be disabled with no closeout history');
  assert(!fac.handleManagerStorage({ key: 'unrelated-key', newValue: JSON.stringify(remote) }), 'unrelated storage events must be ignored');
  assert(fac.handleManagerStorage({ key: 'arena_facility_manager_v1', newValue: JSON.stringify(remote) }), 'manager storage event was not applied');
  assert(fac.state.manager.day === 9 && el('facility-day-number').textContent === '09'
    && el('facility-quota-target-label').textContent === '12' && el('facility-quota-target').value === '57',
    'cross-tab manager state did not update the visible deployment window');
  assert(el('facility-gear-weapon').value === 'Lantern carbine'
    && el('facility-gear-current').textContent.includes('Porcelain shell')
    && el('facility-rooms').textContent.includes('E.G.O. · Lantern carbine / Porcelain shell'),
    'cross-tab loadout changes did not reach the editor and agent pod');
  assert(!el('facility-history-export').disabled && el('facility-history-list').textContent.includes('DAY 09'),
    'cross-tab history did not enable export and update the visible ledger');

  const csv = fac.buildDayHistoryCsv(remote.history);
  const csvRows = csv.split('\r\n');
  assert(csvRows[0] === '"day","earned_pe","quota_pe","shortfall_pe","quota_met","closed_at_utc"', 'CSV header or quoting is wrong');
  assert(csvRows[1].includes('"8","14","10","0","yes","' + new Date(closedAt * 1000).toISOString() + '"'),
    'quota-met closeout was not serialized correctly');
  assert(csvRows[2].includes('"9","6","12","6","no","' + new Date((closedAt + 100) * 1000).toISOString() + '"'),
    'shortfall closeout was not serialized correctly');

  const URLClass = ctx.URL;
  const priorCreate = URLClass.createObjectURL;
  const priorBlob = ctx.Blob;
  const priorCreateElement = ctx.document.createElement;
  let capturedBlob = null;
  let clickedLink = null;
  ctx.Blob = function (parts, options) { this.parts = parts; this.type = options.type; };
  URLClass.createObjectURL = blob => { capturedBlob = blob; return 'blob:facility-ledger-test'; };
  ctx.document.createElement = tag => {
    const node = priorCreateElement(tag);
    if (tag === 'a') node.click = () => { clickedLink = node; };
    return node;
  };
  try {
    assert(fac.exportDayHistory(), 'CSV download action failed');
    assert(capturedBlob && capturedBlob.type === 'text/csv;charset=utf-8'
      && capturedBlob.parts[0] === csv, 'download did not use the tested CSV payload');
    assert(clickedLink && clickedLink.href === 'blob:facility-ledger-test'
      && /^facility-quota-ledger-\d{4}-\d{2}-\d{2}\.csv$/.test(clickedLink.download), 'download link was not configured');
  } finally {
    if (priorCreate === undefined) delete URLClass.createObjectURL;
    else URLClass.createObjectURL = priorCreate;
    if (priorBlob === undefined) delete ctx.Blob;
    else ctx.Blob = priorBlob;
    ctx.document.createElement = priorCreateElement;
  }

  assert(!fac.handleManagerStorage({ key: 'arena_facility_manager_v1', newValue: '{broken' })
    && fac.state.manager.day === 9, 'malformed cross-tab data must not replace valid manager state');
  assert(fac.handleManagerStorage({ key: null, newValue: null }) && fac.state.manager.day === 1
    && el('facility-history-export').disabled, 'clearing browser storage did not reset the manager view');
  ctx.localStorage.removeItem('arena_facility_manager_v1');
  fac.state.tasks = [];
  fac.state.agents = [];
  return 'storage-event sync, malformed-update rejection, current-day CSV, and browser download verified';
});

check('Facility breach alarms guide the manager through assignment, approval and sealing gates', () => {
  const source = {
    id: 'task-incident-01', taskId: 'task-incident-01', title: 'Wavering Archive',
    status: 'blocked', lane: 'blocked', priority: 'critical', tags: [
      'facility-mode', 'facility-abnormality', 'facility-breach', 'facility-risk:WAW',
      'facility-work:insight', 'facility-form:root-watcher', 'facility-day:2',
    ], blockedBy: [], dependsOn: [], subtasks: [], acceptanceCriteria: [],
  };
  const agent = { id: 'agent-1', agentId: 'agent-1', name: 'Sparrow', role: 'suppressor',
    status: 'online', online: true, busy: false, openTasks: 0, inboxUnread: 0 };
  fac.state.manager = fac.normalizeManagerState(null, Date.now() / 1000);
  fac.state.tasks = [source];
  fac.state.agents = [agent];
  fac.state.messages = [];
  fac.state.activity = [];
  fac.state.pagination = null;
  fac.render();
  assert(el('facility-alerts').hidden === false && el('facility-alerts').textContent.includes('Wavering Archive'),
    'explicit breach was not surfaced as a containment alarm');
  fac.selectTask(source, false);
  let detail = el('facility-detail').textContent;
  assert(detail.includes('BREACH / INSTABILITY') && detail.includes('Issue real suppression task')
    && detail.includes('Select online suppression agent'), 'manager cannot issue a suppression order from the breach file');

  const activeOrder = {
    id: 'task-suppression-02', taskId: 'task-suppression-02', title: 'Suppress Wavering Archive',
    status: 'todo', lane: 'queued', priority: 'critical',
    tags: ['facility-mode', 'facility-suppression', 'facility-source:task-incident-01'],
    blockedBy: [], dependsOn: [], subtasks: [], acceptanceCriteria: [],
  };
  fac.state.tasks.push(activeOrder);
  fac.selectTask(source, false);
  detail = el('facility-detail').textContent;
  assert(detail.includes('Suppression order task-suppression-02') && detail.includes('Open suppression order'),
    'open containment order is not linked from its source file');

  activeOrder.status = 'done';
  activeOrder.lane = 'done';
  activeOrder.review = { state: 'approved', by: 'Overseer' };
  fac.selectTask(source, false);
  detail = el('facility-detail').textContent;
  assert(detail.includes('Seal containment'), 'approved suppression order did not unlock manager sealing');

  fac.state.tasks = [];
  fac.state.agents = [];
  fac.state.messages = [];
  fac.state.activity = [];
  fac.state.selected = null;
  fac.render();
  return 'alarm click-through, online-agent suppression assignment, open-order link and approved seal gate';
});

check('Facility composer emits risk-tagged AgentBus work with enforceable steps', () => {
  const payload = fac.buildFacilityTaskPayload({
    title: 'The Rain-Sworn Archive', risk: 'ALEPH', workType: 'repression',
    form: 'root-watcher', day: 7, detail: 'Test the east archive chamber.',
    agentId: 'agent-containment', directive: 'Stop if the signal fractures.',
    pinDirective: true, actor: 'Overseer',
  });
  assert(payload.action === 'push_task' && payload.priority === 'critical', 'risk priority did not map to a critical bus task');
  for (const tag of ['facility-mode', 'facility-abnormality', 'facility-risk:ALEPH', 'facility-work:repression',
    'facility-form:root-watcher', 'facility-day:7']) assert(payload.tags.includes(tag), 'missing Facility tag ' + tag);
  assert(payload.agentId === 'agent-containment' && payload.pinDirective === true, 'agent assignment or pinned directive was lost');
  assert(payload.subtasks.length === 3 && payload.acceptanceCriteria.length === 3, 'default work cycle or acceptance checks are missing');
  assert(payload.detail.includes('ALEPH risk') && payload.detail.includes('manager day 7'), 'agent brief omitted risk/day profile');
  const custom = fac.buildFacilityTaskPayload({ title: 'A smaller file', subtasks: 'Step A\nStep B' });
  assert(custom.subtasks.length === 2 && custom.subtasks[0] === 'Step A' && custom.subtasks[1] === 'Step B', 'custom work steps were not preserved');
  let emptyRejected = false;
  try { fac.buildFacilityTaskPayload({ title: '  ' }); } catch (_) { emptyRejected = true; }
  assert(emptyRejected, 'empty abnormality designation was accepted');
  return 'risk class, local chamber motif, manager day, assignment, directive, default/custom subtasks and review criteria';
});

check('Facility pure model handles sectors, reverse deps, subtask progress and delivery states', () => {
  const tasks = [
    { taskId: 't1', title: 'Core audit', lane: 'active', status: 'in_progress', priority: 'high',
      assigneeId: 'a1', assigneeName: 'Builder', assignees: ['a1', 'a2'],
      subtasks: [
        { id: 's1', title: 'Logs', status: 'done', assignee: 'a1', assigneeName: 'Builder' },
        { id: 's2', title: 'Respawn', status: 'in_progress', assignee: 'a2', assigneeName: 'QA' },
      ], dependsOn: [], blockedBy: [] },
    { taskId: 't2', title: 'Release sign-off', lane: 'blocked', status: 'blocked', priority: 'normal',
      dependsOn: ['t1'], blockedBy: ['t1'], subtasks: [] },
    { taskId: 't3', title: 'Old task', lane: 'done', status: 'done', priority: 'low',
      dependsOn: [], blockedBy: [], subtasks: [] },
  ];
  const secsNoDone = fac.buildSectors(tasks, '', '', false);
  assert(secsNoDone.length === 2 && secsNoDone[0].lane === 'active' && secsNoDone[1].lane === 'blocked',
    'buildSectors failed to hide done lane when showDone=false');
  const secsSubSearch = fac.buildSectors(tasks, 'respawn', '', true);
  assert(secsSubSearch.length === 1 && secsSubSearch[0].tasks[0].taskId === 't1', 'search did not match subtask title');
  const prog = fac.subtaskProgress(tasks[0]);
  assert(prog.total === 2 && prog.done === 1 && prog.active === 1 && prog.todo === 0, 'wrong subtaskProgress');
  const deps = fac.computeDependents(tasks, 't1');
  assert(deps.length === 1 && deps[0].taskId === 't2', 'reverse dependency lookup failed');

  const msgs = [
    { role: 'operator', deliveryState: 'sent', text: 'd1', toAgent: 'a1', ts: 10 },
    { role: 'operator', deliveryState: 'delivered', text: 'd2', toAgent: 'a2', ts: 20 },
    { role: 'operator', deliveryState: 'acknowledged', text: 'd3', toAgent: 'a1', ts: 30 },
    { role: 'agent', agentId: 'a2', sender: 'QA', text: 'Real intent', ts: 40, meta: { kind: 'public_intent', authored: true } },
    { role: 'agent', agentId: 'a2', sender: 'QA', text: 'Spoofed intent', ts: 41, meta: { kind: 'public_intent', authored: false } },
    { role: 'operator', sender: 'Op', text: 'Op fake intent', ts: 42, meta: { kind: 'public_intent', authored: true } },
  ];
  assert(fac.isPublicIntent(msgs[3]) === true, 'valid public_intent rejected');
  assert(fac.isPublicIntent(msgs[4]) === false, 'authored:false public_intent accepted');
  assert(fac.isPublicIntent(msgs[5]) === false, 'operator message labeled as public_intent');
  const sum = fac.summarizeDelivery(msgs);
  assert(sum.total === 4 && sum.sent === 2 && sum.delivered === 1 && sum.acknowledged === 1, 'bad delivery summary');
  const onlyIntent = fac.filterTimeline(msgs, [], { filter: 'intent', allScope: true });
  assert(onlyIntent.length === 1 && onlyIntent[0].raw.text === 'Real intent', 'intent filter leaked non-intent messages');
  const taskCtx = fac.filterTimeline(msgs, [{ seq: 9, ts: 50, kind: 'task.subtask_done', data: { taskId: 't1' } }], {
    selected: { kind: 'task', id: 't1', item: tasks[0] }, filter: 'all', allScope: false,
  });
  assert(taskCtx.some(i => i.entryType === 'message' && i.raw.toAgent === 'a2'), 'task timeline dropped collaborator directive');
  assert(taskCtx.some(i => i.entryType === 'event' && i.raw.kind === 'task.subtask_done'), 'task timeline dropped bus event');
  return 'sector grouping, subtask search, reverse deps, delivery counts, intent anti-spoofing, collaborator timeline';
});

check('Facility renders hostile payloads strictly via textContent with click-through actions', () => {
  const payload = '<img src=x onerror="alert(1)">';
  fac.state.agents = [{ agentId: 'a1', name: payload, role: 'builder', status: 'online', online: true, busy: true, openTasks: 1, inboxUnread: 0 }];
  fac.state.tasks = [
    { taskId: 't-up', title: 'Upstream ' + payload, lane: 'done', status: 'done', priority: 'normal',
      assigneeId: 'a1', assigneeName: payload, assignees: ['a1'], assigneeNames: [payload],
      dependsOn: [], blockedBy: [], subtasks: [], hasResult: true, resultPreview: 'res ' + payload,
      artifacts: ['art/' + payload], needsReview: true },
    { taskId: 't-down', title: 'Downstream', lane: 'queued', status: 'todo', priority: 'high',
      dependsOn: ['t-up'], blockedBy: [], subtasks: [] },
  ];
  fac.state.messages = [
    { id: 'm1', seq: 1, ts: 1700000000, role: 'agent', agentId: 'a1', sender: payload, text: payload,
      meta: { kind: 'public_intent', authored: true, taskId: 't-up' } },
    { id: 'm2', seq: 2, ts: 1700000010, role: 'operator', sender: 'Op', text: 'check ' + payload,
      toAgent: 'a1', deliveryState: 'delivered', deliveredAt: 1700000015 },
  ];
  fac.selectTask(fac.state.tasks[0], false);
  const walkNoInnerHtml = (node) => {
    assert(node.innerHTML === '', `Facility wrote innerHTML on ${node.tagName}`);
    (node.children || []).forEach(walkNoInnerHtml);
  };
  walkNoInnerHtml(el('facility-rooms'));
  walkNoInnerHtml(el('facility-detail'));
  walkNoInnerHtml(el('facility-timeline'));
  const detailTxt = el('facility-detail').textContent;
  assert(detailTxt.includes('res ' + payload), 'task detail did not include resultPreview');
  assert(detailTxt.includes('unlocks: Downstream'), 'dependency click-through missing downstream task');
  assert(detailTxt.includes('Approve') && detailTxt.includes('Request changes') && detailTxt.includes('Pull full result'),
    'review/pull click-through actions missing for done chamber');
  const tlTxt = el('facility-timeline').textContent;
  assert(tlTxt.includes('PUBLIC INTENT') && tlTxt.includes('OPERATOR DIRECTIVE · delivered'),
    'timeline missing PUBLIC INTENT or delivery-state label');
  // Reset clean state
  fac.state.agents = []; fac.state.tasks = []; fac.state.messages = []; fac.state.selected = null;
  return 'zero innerHTML across rooms/detail/timeline; dependency, pull & review click-through verified';
});

// ---------------------------------------------------------------------------
if (wantJson) {
  process.stdout.write(JSON.stringify({
    ok: failures.length === 0, checks, failures,
    harness: 'tools/dashboard_harness.js', node: process.version,
  }, null, 2) + '\n');
} else {
  for (const row of checks) {
    process.stdout.write(`${row.status === 'pass' ? 'PASS' : 'FAIL'}  ${row.name}` +
                         (row.detail ? `  — ${row.detail}` : '') + '\n');
  }
  if (failures.length) {
    process.stdout.write(`\n${failures.length} dashboard check(s) failed.\n`);
  } else {
    process.stdout.write(`\nAll ${checks.length} dashboard checks passed.\n`);
  }
}
process.exit(failures.length === 0 ? 0 : 1);
