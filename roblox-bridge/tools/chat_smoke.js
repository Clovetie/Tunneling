#!/usr/bin/env node
/* Headless smoke test for static/chat.js.
   No browser in CI: this shims just enough DOM to run the real client against a
   live bridge and asserts the page actually renders servers, channels, DMs,
   members and messages. Run: node tools/chat_smoke.js [baseUrl]

   Environment:
     BRIDGE_TOKEN       seed this browser's saved token
     CHAT_SMOKE_HEADERS JSON headers to add to every request — use it to imitate a
                        preview proxy: {"Host":"8077-x.e2b.app",
                        "Origin":"https://8077-x.e2b.app","Sec-Fetch-Site":"same-origin"}
     CHAT_SMOKE_FAIL_FIRST_REFRESH=1 inject a first-snapshot 503 to test recovery
     CHAT_SMOKE_FAIL_FIRST_SEND=1 inject a first message-post 503 to test restoration
     CHAT_SMOKE_FAIL_SSE_TICKET=1 inject a ticket-issuance 503 to test SSE fallback
     CHAT_SMOKE_DEBUG   log every request/response
*/
'use strict';

const path = require('path');
const fs = require('fs');

const BASE = process.argv[2] || 'http://127.0.0.1:8077';

class ClassList {
  constructor(node) { this.node = node; this.set = new Set(); }
  add(...names) { names.forEach((n) => this.set.add(n)); this.sync(); }
  remove(...names) { names.forEach((n) => this.set.delete(n)); this.sync(); }
  contains(name) { return this.set.has(name); }
  toggle(name, force) {
    const on = force === undefined ? !this.set.has(name) : !!force;
    if (on) this.set.add(name); else this.set.delete(name);
    this.sync();
  }
  sync() { this.node._className = [...this.set].join(' '); }
}

class TextNode {
  constructor(text) { this.nodeType = 3; this.textContent = String(text); }
}

class Element {
  constructor(tag) {
    this.tagName = String(tag).toUpperCase();
    this.childNodes = [];
    this.attributes = {};
    this.style = {};
    this.dataset = {};
    this.classList = new ClassList(this);
    this._className = '';
    this._text = '';
    this.value = '';
    this.hidden = false;
    this.title = '';
    this._id = '';
    this.scrollTop = 0;
    this.scrollHeight = 1000;
    this.clientHeight = 500;
    this.listeners = {};
  }
  get id() { return this._id; }
  set id(v) {
    this._id = String(v || '');
    if (this._id) registry.set(this._id, this);
  }
  get className() { return this._className; }
  set className(v) {
    this._className = String(v);
    this.classList.set = new Set(String(v).split(/\s+/).filter(Boolean));
    if (this.classList.set.has('is-loading')) this.classList.set.delete('is-loading');
    this._className = [...this.classList.set].join(' ');
  }
  get textContent() {
    if (this.childNodes.length) return this.childNodes.map((c) => c.textContent).join('');
    return this._text;
  }
  set textContent(v) { this.childNodes = []; this._text = String(v); }
  get firstChild() { return this.childNodes[0] || null; }
  get children() { return this.childNodes.filter((c) => c instanceof Element); }
  appendChild(child) { this.childNodes.push(child); child.parentNode = this; this._text = ''; return child; }
  insertBefore(child, ref) {
    const i = this.childNodes.indexOf(ref);
    if (i < 0) this.childNodes.push(child); else this.childNodes.splice(i, 0, child);
    child.parentNode = this;
    return child;
  }
  removeChild(child) {
    const i = this.childNodes.indexOf(child);
    if (i >= 0) this.childNodes.splice(i, 1);
    child.parentNode = null;
    if (child.id && registry.get(child.id) === child) registry.delete(child.id);
    return child;
  }
  remove() { if (this.parentNode) this.parentNode.removeChild(this); }
  setAttribute(k, v) { this.attributes[k] = String(v); if (k === 'id') this.id = String(v); }
  getAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attributes, k) ? this.attributes[k] : null; }
  addEventListener(kind, fn) { (this.listeners[kind] = this.listeners[kind] || []).push(fn); }
  focus() {}
  closest(sel) {
    const want = sel.replace(/^\[|\]$/g, '');
    let node = this;
    while (node) {
      if (node.attributes && Object.prototype.hasOwnProperty.call(node.attributes, want)) return node;
      node = node.parentNode;
    }
    return null;
  }
  /** every descendant (and self) matching a tag or class, for assertions */
  all(predicate) {
    const out = [];
    const walk = (node) => {
      if (node instanceof Element) {
        if (predicate(node)) out.push(node);
        node.childNodes.forEach(walk);
      }
    };
    walk(this);
    return out;
  }
  byClass(name) { return this.all((n) => n.classList.contains(name)); }
  text() { return this.textContent.replace(/\s+/g, ' ').trim(); }
}

const registry = new Map();
const ids = [
  'app', 'server-rail', 'server-head', 'channel-groups', 'dm-groups', 'join-leave-btn', 'new-channel-btn',
  'user-panel', 'chat-channel-name', 'chat-channel-topic', 'channel-hash', 'connection-status', 'search-btn', 'pins-btn',
  'dm-btn', 'members-btn', 'new-server-btn', 'message-list', 'member-list', 'reply-bar', 'reply-name',
  'reply-cancel', 'composer', 'composer-input', 'send-as', 'composer-hint', 'modal-backdrop', 'modal',
  'toasts', 'send-btn',
  'console-link', 'dm-btn', 'channel-hash',
];
for (const id of ids) {
  const node = new Element(id === 'composer' ? 'form' : 'div');
  node.id = id;
  if (id === 'app') node.classList.add('is-loading');
  // Mirror the `hidden` attributes chat.html ships with.
  if (['modal-backdrop', 'reply-bar', 'connection-status'].includes(id)) node.hidden = true;
  registry.set(id, node);
}

const document = {
  readyState: 'complete',
  title: 'Agent Chat',
  listeners: {},
  getElementById(id) { return registry.get(id) || null; },
  createElement(tag) { const node = new Element(tag); node.ownerDocument = document; return node; },
  createTextNode(text) { return new TextNode(text); },
  addEventListener(kind, fn) { (this.listeners[kind] = this.listeners[kind] || []).push(fn); },
  querySelector() { return null; },
};

// The real page reads its token from localStorage (or redeems /api/local-boot).
// Seed one when supplied; the throwaway smoke bridge itself runs with --no-auth.
const storage = new Map();
if (process.env.BRIDGE_TOKEN) storage.set('arena_bridge_token', process.env.BRIDGE_TOKEN);
const localStorage = {
  getItem: (k) => (storage.has(k) ? storage.get(k) : null),
  setItem: (k, v) => storage.set(k, String(v)),
  removeItem: (k) => storage.delete(k),
};

const location = { search: '', pathname: '/chat', hash: '' };
const history = { replaceState() {} };
const eventSourceUrls = [];
const issuedSseTickets = new Set();
class EventSourceStub {
  constructor(url) { this.url = String(url); eventSourceUrls.push(this.url); this.readyState = 1; }
  close() {}
}
function isTicketEventUrl(rawUrl) {
  try {
    const url = new URL(rawUrl, BASE);
    const ticket = url.searchParams.get('ticket');
    return url.pathname === '/api/events' && !!ticket && issuedSseTickets.has(ticket) && !url.searchParams.has('token');
  } catch (_) {
    return false;
  }
}
const intervalCallbacks = [];
const timeoutDelays = [];
const eventRetryCallbacks = [];
const realSetTimeout = global.setTimeout;
function intervalShim(callback, milliseconds) {
  intervalCallbacks.push({ callback, milliseconds });
  return intervalCallbacks.length;
}
function timeoutShim(callback, milliseconds, ...args) {
  if (Number(milliseconds) >= 15000) {
    timeoutDelays.push(Number(milliseconds));
    // Exercise the scheduled retry without keeping the smoke process alive for
    // 15 seconds. The harness can invoke this callback once it checks the guard.
    if (process.env.CHAT_SMOKE_FAIL_SSE_TICKET === '1') {
      eventRetryCallbacks.push(callback);
      return eventRetryCallbacks.length;
    }
  }
  return realSetTimeout(callback, milliseconds, ...args);
}
const window = {
  location, history, localStorage, document,
  confirm: () => true,
  open() {},
  history,
  setTimeout: timeoutShim,
  clearTimeout,
  setInterval: intervalShim,
  URLSearchParams,
  EventSource: EventSourceStub,
};

// Minimal fetch over node:http. `fetch()` cannot send a custom Host header (it
// is a forbidden header in the Fetch spec), so a preview-proxy scenario — where
// the browser sends the proxy's Host with the page's https Origin — cannot be
// exercised with the built-in client. Extra headers come from CHAT_SMOKE_HEADERS
// as JSON so the same harness can cover both shapes.
const http = require('http');
const EXTRA_HEADERS = JSON.parse(process.env.CHAT_SMOKE_HEADERS || '{}');
let failedInitialRefresh = false;
let failedInitialSend = false;
let failedInitialSseTicket = false;
let failNextSelectionSnapshot = false;
let delayNextSnapshot = false;
let delayNextDmPost = false;
const deferredSnapshots = [];
const deferredDmPosts = [];
const fetchShim = (url, opts) => new Promise((resolve, reject) => {
  const full = String(url).startsWith('http') ? String(url) : BASE + String(url);
  const target = new URL(full);
  const options = Object.assign({}, opts || {});
  const headers = Object.assign({}, EXTRA_HEADERS, options.headers || {});
  const body = options.body;
  if (body) headers['Content-Length'] = Buffer.byteLength(String(body));
  if (process.env.CHAT_SMOKE_FAIL_FIRST_REFRESH === '1' && !failedInitialRefresh
      && target.pathname === '/api/chat-servers' && (options.method || 'GET') === 'GET') {
    failedInitialRefresh = true;
    resolve({ ok: false, status: 503, headers: { get: () => null },
              text: () => Promise.resolve('{"error":"temporary smoke outage"}'),
              json: () => Promise.resolve({ error: 'temporary smoke outage' }) });
    return;
  }
  if (process.env.CHAT_SMOKE_FAIL_FIRST_SEND === '1' && !failedInitialSend
      && target.pathname === '/api/chat-servers' && options.method === 'POST' && body) {
    let payload;
    try { payload = JSON.parse(String(body)); } catch (_) {}
    if (payload && payload.action === 'channel_post' && payload.text === 'Smoke post: channel send works.') {
      failedInitialSend = true;
      resolve({ ok: false, status: 503, headers: { get: () => null },
                text: () => Promise.resolve('{"error":"temporary send outage"}'),
                json: () => Promise.resolve({ error: 'temporary send outage' }) });
      return;
    }
  }
  if (delayNextDmPost && target.pathname === '/api/chat-servers' && options.method === 'POST' && body) {
    let payload;
    try { payload = JSON.parse(String(body)); } catch (_) {}
    if (payload && payload.action === 'dm_post' && payload.text === 'Smoke post: delayed DM navigation race.') {
      delayNextDmPost = false;
      deferredDmPosts.push(() => fetchShim(url, opts).then(resolve, reject));
      return;
    }
  }
  if (process.env.CHAT_SMOKE_FAIL_SSE_TICKET === '1' && !failedInitialSseTicket
      && target.pathname === '/api/sse-ticket' && (options.method || 'GET') === 'GET') {
    failedInitialSseTicket = true;
    resolve({ ok: false, status: 503, headers: { get: () => null },
              text: () => Promise.resolve('{"error":"temporary SSE ticket outage"}'),
              json: () => Promise.resolve({ error: 'temporary SSE ticket outage' }) });
    return;
  }
  if (failNextSelectionSnapshot && target.pathname === '/api/chat-servers' &&
      (options.method || 'GET') === 'GET' &&
      (target.searchParams.has('channelId') || target.searchParams.has('dmId'))) {
    failNextSelectionSnapshot = false;
    resolve({ ok: false, status: 503, headers: { get: () => null },
              text: () => Promise.resolve('{"error":"temporary navigation outage"}'),
              json: () => Promise.resolve({ error: 'temporary navigation outage' }) });
    return;
  }
  if (delayNextSnapshot && target.pathname === '/api/chat-servers' &&
      (options.method || 'GET') === 'GET' && target.searchParams.has('channelId')) {
    delayNextSnapshot = false;
    deferredSnapshots.push(() => fetchShim(url, opts).then(resolve, reject));
    return;
  }
  if (process.env.CHAT_SMOKE_DEBUG) console.log('REQ', options.method || 'GET', target.pathname, JSON.stringify(headers));
  delete headers['Content-Type'];
  if (body) headers['Content-Type'] = 'application/json';
  const req = http.request({
    hostname: target.hostname,
    port: target.port || 80,
    path: target.pathname + target.search,
    method: options.method || 'GET',
    headers,
  }, (res) => {
    const chunks = [];
    res.on('data', (c) => chunks.push(c));
    res.on('end', () => {
      const text = Buffer.concat(chunks).toString('utf8');
      if (target.pathname === '/api/sse-ticket' && res.statusCode >= 200 && res.statusCode < 300) {
        try {
          const ticket = JSON.parse(text).ticket;
          if (typeof ticket === 'string' && ticket) issuedSseTickets.add(ticket);
        } catch (_) {}
      }
      if (process.env.CHAT_SMOKE_DEBUG) console.log('RES', res.statusCode, target.pathname, text.slice(0, 120));
      resolve({
        ok: res.statusCode >= 200 && res.statusCode < 300,
        status: res.statusCode,
        headers: { get: (k) => res.headers[String(k).toLowerCase()] },
        text: () => Promise.resolve(text),
        json: () => Promise.resolve(JSON.parse(text)),
      });
    });
  });
  req.on('error', reject);
  if (body) req.write(body);
  req.end();
});

global.document = document;
global.window = window;
global.localStorage = localStorage;
global.location = location;
global.history = history;
global.EventSource = EventSourceStub;
global.fetch = fetchShim;
global.URLSearchParams = URLSearchParams;
global.setInterval = intervalShim;
global.setTimeout = timeoutShim;
global.confirm = () => true;

const src = fs.readFileSync(path.join(__dirname, '..', 'static', 'chat.js'), 'utf8');
// chat.js is an IIFE; evaluate it in this context.
const vm = require('vm');
vm.runInThisContext(src, { filename: 'chat.js' });

const failures = [];
function check(label, ok, detail) {
  if (!ok) failures.push(label + (detail ? ' — ' + detail : ''));
  console.log(`${ok ? 'PASS' : 'FAIL'}  ${label}${detail && !ok ? '  — ' + detail : ''}`);
}

// The client bootstraps asynchronously; give the fetches a moment.
setTimeout(async () => {
  const app = document.getElementById('app');
  const rail = document.getElementById('server-rail');
  const groups = document.getElementById('channel-groups');
  const dms = document.getElementById('dm-groups');
  const list = document.getElementById('message-list');
  const members = document.getElementById('member-list');
  const sendAs = document.getElementById('send-as');

  // v7.0.4: the client has no token gate at all. It must load and render, and a
  // bridge that refuses its requests must produce a toast — never a dead overlay.
  // The element is gone from chat.html, so this must be null.
  check('the app ships no token gate at all', document.getElementById('auth-gate') === null);
  check('the app finished loading',
    !app.classList.contains('is-loading'));

  // In the failure-mode run, the first snapshot deliberately returns 503. The
  // shell must still render and the registered poll must recover without reload.
  const connectionStatus = document.getElementById('connection-status');
  if (process.env.CHAT_SMOKE_FAIL_FIRST_REFRESH === '1') {
    check('initial refresh failure leaves a visible recoverable chat shell',
      !app.classList.contains('is-loading') && !connectionStatus.hidden);
    check('polling retry is scheduled after an initial failure', intervalCallbacks.length > 0);
    if (intervalCallbacks.length) {
      intervalCallbacks[0].callback();
      await new Promise((r) => setTimeout(r, 700));
    }
    check('chat recovers automatically after the bridge returns',
      connectionStatus.hidden && rail.byClass('rail-btn').length >= 2);
  } else {
    check('connection banner stays hidden while the bridge is healthy', connectionStatus.hidden);
  }
  if (process.env.CHAT_SMOKE_FAIL_SSE_TICKET === '1') {
    check('SSE ticket failure never opens an unauthenticated event stream', eventSourceUrls.length === 0,
      eventSourceUrls.join(', '));
    check('SSE ticket failure schedules a bounded reconnect', timeoutDelays.includes(15000),
      timeoutDelays.join(', '));
    check('snapshot polling stays active without SSE', intervalCallbacks.length > 0);
    if (eventRetryCallbacks.length) {
      eventRetryCallbacks[0]();
      await new Promise((r) => setTimeout(r, 400));
    }
    check('SSE reconnect recovers after ticket issuance returns',
      eventSourceUrls.length > 0 && eventSourceUrls.every(isTicketEventUrl), eventSourceUrls.join(', '));
  }

  check('the server rail renders one button per server',
    rail.byClass('rail-btn').length >= 2, rail.text().slice(0, 120));
  check('channels render with their kind classes',
    groups.byClass('channel-btn').length >= 4,
    `${groups.byClass('channel-btn').length} channel buttons`);
  check('channel buttons carry a kind-* class',
    groups.byClass('channel-btn').every((b) => b.className.includes('kind-')));
  check('messages render as grouped nodes',
    list.byClass('msg-group').length > 0, `${list.byClass('msg-group').length} groups`);
  check('the member list shows the roster',
    members.byClass('member-row').length > 0, `${members.byClass('member-row').length} members`);
  check('the send-as selector is populated',
    sendAs.childNodes.length >= 2, `${sendAs.childNodes.length} options`);
  check('direct messages render as their own group',
    dms.byClass('dm-btn').length > 0, `${dms.byClass('dm-btn').length} dm rows`);
  check('no agent-supplied HTML is injected (text nodes only)',
    !/innerHTML/.test(src), 'chat.js must not use innerHTML');
  check('every message text node escaped its angle brackets',
    list.all(() => true).every((n) => !(n instanceof TextNode) || !n.textContent.includes('<script')));

  function clickAction(node) {
    const handler = document.listeners.click[0];
    if (!node || !handler) return;
    node.closest = (sel) => (sel === '[data-act]' ? node : null);
    handler({ target: node, preventDefault() {} });
  }
  function setComposer(value) {
    const input = document.getElementById('composer-input');
    input.value = value;
    const handler = (input.listeners.input || [])[0];
    if (handler) handler();
  }
  async function sendComposer() {
    const form = document.getElementById('composer');
    const submit = (form.listeners.submit || [])[0];
    if (submit) submit({ preventDefault() {} });
    await new Promise((r) => setTimeout(r, 500));
  }
  async function apiJson(url) {
    return (await fetchShim(url, { method: 'GET' })).json();
  }
  function channelButton(name) {
    return groups.byClass('channel-btn').find((button) =>
      button.getAttribute('data-act') === 'select-channel' &&
      button.byClass('channel-name')[0] && button.byClass('channel-name')[0].text() === name);
  }

  // Drafts stay with the channel they were written for, not whichever channel
  // happens to be active when the operator presses Enter.
  const general = channelButton('general');
  const agentChat = channelButton('agent-chat');
  if (general && agentChat) {
    const generalId = general.getAttribute('data-id');

    // A delayed response for the old channel must not overwrite a newer choice.
    delayNextSnapshot = true;
    clickAction(general);
    check('the harness deferred the first channel snapshot', deferredSnapshots.length === 1);
    clickAction(agentChat);
    await new Promise((r) => setTimeout(r, 350));
    check('the newest channel snapshot applies while the older request is pending',
      document.getElementById('chat-channel-name').textContent === 'agent-chat');
    if (deferredSnapshots.length) {
      await deferredSnapshots.shift()();
      await new Promise((r) => setTimeout(r, 350));
    }
    check('a late snapshot cannot switch the active channel back',
      document.getElementById('chat-channel-name').textContent === 'agent-chat');

    failNextSelectionSnapshot = true;
    clickAction(general);
    await new Promise((r) => setTimeout(r, 250));
    check('a failed channel switch shows the selected conversation, not stale messages',
      document.getElementById('chat-channel-name').textContent === 'general' &&
      list.text().includes('Welcome to #general') && !document.getElementById('connection-status').hidden);

    clickAction(general);
    await new Promise((r) => setTimeout(r, 350));
    setComposer('unsent general-channel draft');
    clickAction(channelButton('agent-chat'));
    await new Promise((r) => setTimeout(r, 350));
    check('switching channels does not carry a draft into the wrong room',
      document.getElementById('composer-input').value === '');
    clickAction(channelButton('general'));
    await new Promise((r) => setTimeout(r, 350));
    check('switching back restores the channel draft',
      document.getElementById('composer-input').value === 'unsent general-channel draft');
    setComposer('');
    const replyButton = list.all((node) => node.getAttribute('data-act') === 'reply')[0];
    const replyTo = replyButton && replyButton.getAttribute('data-id');
    if (replyButton) clickAction(replyButton);
    check('a channel reply can be selected before sending', !!replyTo && !document.getElementById('reply-bar').hidden);
    setComposer('Smoke post: channel send works.');
    await sendComposer();
    if (process.env.CHAT_SMOKE_FAIL_FIRST_SEND === '1') {
      check('failed send restores its draft and reply target',
        failedInitialSend && document.getElementById('composer-input').value === 'Smoke post: channel send works.' &&
        (!replyTo || !document.getElementById('reply-bar').hidden));
      await sendComposer();
    }
    const channelSnap = await apiJson(`/api/chat-servers?channelId=${encodeURIComponent(generalId)}&limit=200`);
    const sentMessage = channelSnap.messages.find((m) => m.text === 'Smoke post: channel send works.' && m.role === 'operator');
    check('the composer posts a channel message through the chat write route', !!sentMessage);
    if (replyTo) check('the posted channel message retains its selected reply target', sentMessage && sentMessage.replyTo === replyTo);
  } else {
    check('channel controls allow draft isolation and sending', false, 'general/agent-chat channel button missing');
  }

  // The canonical `board` mailbox is the public Broadcasts thread. It used to be
  // readable but not writable, and the duplicate `all` menu entry selected an id
  // that no snapshot ever returned.
  let broadcastBtn = dms.byClass('dm-btn').find((button) => button.getAttribute('data-id') === 'board');
  if (broadcastBtn) {
    clickAction(broadcastBtn);
    await new Promise((r) => setTimeout(r, 450));
    check('selecting the canonical Broadcasts thread switches the pane',
      document.getElementById('chat-channel-name').textContent === 'Broadcasts');
    check('the Broadcasts pane renders mailbox messages', list.byClass('msg-group').length > 0);
    setComposer('Smoke post: Broadcasts composer works.');
    await sendComposer();
    const dmSnap = await apiJson('/api/chat-servers?dmId=board&limit=200');
    check('the composer can post back into the canonical Broadcasts thread',
      dmSnap.messages.some((m) => m.body === 'Smoke post: Broadcasts composer works.'));

    // Open the New DM picker and make sure the shared thread is offered once.
    const newDm = document.getElementById('dm-btn');
    if ((newDm.listeners.click || []).length) newDm.listeners.click[0]();
    const dmSelect = document.getElementById('md-agent');
    const broadcastOptions = dmSelect ? dmSelect.childNodes.filter((o) => o.value === 'board') : [];
    check('New DM picker exposes one canonical Broadcasts target', broadcastOptions.length === 1);
    const close = document.getElementById('modal').all((n) => n.getAttribute('data-act') === 'close-modal')[0];
    const dmTextInput = document.getElementById('md-text');
    const submitDmButton = document.getElementById('modal').all((n) => n.getAttribute('data-act') === 'submit-dm')[0];
    if (dmSelect && dmTextInput && submitDmButton) {
      dmSelect.value = 'board';
      dmTextInput.value = 'Smoke post: delayed DM navigation race.';
      delayNextDmPost = true;
      clickAction(submitDmButton);
      check('the harness deferred the New DM post', deferredDmPosts.length === 1);
      if (close) clickAction(close);
      clickAction(general);
      await new Promise((r) => setTimeout(r, 350));
      const searchButton = document.getElementById('search-btn');
      if ((searchButton.listeners.click || []).length) searchButton.listeners.click[0]();
      const replacementModal = document.getElementById('modal').firstChild;
      if (deferredDmPosts.length) {
        await deferredDmPosts.shift()();
        await new Promise((r) => setTimeout(r, 450));
      }
      check('a late New DM completion preserves newer navigation and its dialog',
        document.getElementById('chat-channel-name').textContent === 'general' &&
        !document.getElementById('modal-backdrop').hidden &&
        document.getElementById('modal').firstChild === replacementModal);
      const boardAfterLatePost = await apiJson('/api/chat-servers?dmId=board&limit=200');
      check('the delayed New DM post still reaches its requested Broadcasts thread',
        boardAfterLatePost.messages.some((m) => m.body === 'Smoke post: delayed DM navigation race.'));
      const closeSearch = document.getElementById('modal').all((n) => n.getAttribute('data-act') === 'close-modal')[0];
      if (closeSearch) clickAction(closeSearch);
    } else {
      check('a late New DM completion preserves newer navigation and its dialog', false,
        'DM form controls were not rendered');
      if (close) clickAction(close);
    }

    // Regression: clicking a channel search hit while a DM is active must leave
    // the DM and open the hit's actual channel.
    const searchButton = document.getElementById('search-btn');
    if ((searchButton.listeners.click || []).length) searchButton.listeners.click[0]();
    const searchInput = document.getElementById('search-input');
    if (searchInput) searchInput.value = 'shrine';
    const submitSearch = document.getElementById('modal').all((n) => n.getAttribute('data-act') === 'submit-search')[0];
    if (submitSearch) clickAction(submitSearch);
    await new Promise((r) => setTimeout(r, 450));
    const result = document.getElementById('search-results')
      .all((n) => n.getAttribute('data-act') === 'goto-message')[0];
    if (result) clickAction(result);
    await new Promise((r) => setTimeout(r, 450));
    check('a search result navigates out of the DM into its channel',
      document.getElementById('chat-channel-name').textContent === 'general');
  } else {
    check('selecting the canonical Broadcasts thread switches the pane', false, 'no board row');
    check('the composer can post back into the canonical Broadcasts thread', false, 'no board row');
  }

  const dmOverview = await apiJson('/api/chat-servers?limit=200');
  const freshAgent = (dmOverview.agents || []).find((agent) =>
    !(dmOverview.dms || []).some((dm) => dm.id === agent.id));
  if (freshAgent) {
    const newDmButton = new Element('button');
    newDmButton.setAttribute('data-act', 'select-dm');
    newDmButton.setAttribute('data-id', freshAgent.id);
    failNextSelectionSnapshot = true;
    clickAction(newDmButton);
    await new Promise((r) => setTimeout(r, 250));
    check('an unloaded DM selection shows a loading state instead of stale channel content',
      document.getElementById('chat-channel-name').textContent === 'Direct messages' &&
      !document.getElementById('connection-status').hidden);
    setComposer('Smoke post: unloaded DM routing works.');
    await sendComposer();
    const dmSnapshot = await apiJson(`/api/chat-servers?dmId=${encodeURIComponent(freshAgent.id)}&limit=200`);
    check('the composer keeps the DM write route before its sidebar row loads',
      !!dmSnapshot.activeDm && dmSnapshot.messages.some((m) => m.body === 'Smoke post: unloaded DM routing works.'));
  } else {
    check('an unloaded DM selection shows a loading state instead of stale channel content', false,
      'no registered agent without an existing DM thread');
    check('the composer keeps the DM write route before its sidebar row loads', false,
      'no registered agent without an existing DM thread');
  }

  check('every event stream uses a ticket returned by the bridge, never a tokenless URL',
    eventSourceUrls.length > 0 && eventSourceUrls.every(isTicketEventUrl), eventSourceUrls.join(', '));

  /* The pane is embedded in the dashboard. Two invariants keep it a guest there:
     (a) a `hidden` element must never be painted (`.modal-backdrop` is a
     position:fixed; inset:0 click-eater, and a component `display` rule beats the
     UA `[hidden]` rule — that combination made the whole app unclickable), and
     (b) nothing fixed inside the pane may escape its box onto the host page. */
  {
    const css = fs.readFileSync(path.join(__dirname, '..', 'static', 'chat.css'), 'utf8');
    check('stylesheet guards the hidden attribute with an unconditional !important rule',
      /\[hidden\]\s*\{[^}]*display\s*:\s*none\s*!important/.test(css),
      'chat.css has no `[hidden] { display:none !important }`');
    check('no other rule outranks the hidden guard',
      css.split('\n').every((ln) => !(/!important/.test(ln) && /display/.test(ln) && !/\[hidden\]/.test(ln))),
      'a component rule uses !important display and would repaint a hidden element');
    check('the embedded pane contains its own overlays',
      /body\.is-embedded\s+\.modal-backdrop/.test(css) && /body\.is-embedded\s+\.toasts/.test(css),
      'fixed overlays would be positioned against the host document, not the pane');
  }

  console.log('');
  if (failures.length) {
    console.log(`${failures.length} check(s) failed`);
    process.exit(1);
  }
  console.log('all chat UI checks passed');
}, 1500);
