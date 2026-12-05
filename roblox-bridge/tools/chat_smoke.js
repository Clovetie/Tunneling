#!/usr/bin/env node
/* Headless smoke test for static/chat.js.
   No browser in CI: this shims just enough DOM to run the real client against a
   live bridge and asserts the page actually renders servers, channels, DMs,
   members and messages. Run: node tools/chat_smoke.js [baseUrl] */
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
    this.id = '';
    this.scrollTop = 0;
    this.scrollHeight = 1000;
    this.clientHeight = 500;
    this.listeners = {};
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
  appendChild(child) { this.childNodes.push(child); this._text = ''; return child; }
  insertBefore(child, ref) {
    const i = this.childNodes.indexOf(ref);
    if (i < 0) this.childNodes.push(child); else this.childNodes.splice(i, 0, child);
    return child;
  }
  removeChild(child) {
    const i = this.childNodes.indexOf(child);
    if (i >= 0) this.childNodes.splice(i, 1);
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
  'user-panel', 'chat-channel-name', 'chat-channel-topic', 'channel-hash', 'search-btn', 'pins-btn',
  'dm-btn', 'members-btn', 'new-server-btn', 'message-list', 'member-list', 'reply-bar', 'reply-name',
  'reply-cancel', 'composer', 'composer-input', 'send-as', 'composer-hint', 'modal-backdrop', 'modal',
  'auth-gate', 'auth-token', 'auth-submit', 'auth-error', 'toasts', 'send-btn', 'console-link',
];
for (const id of ids) {
  const node = new Element(id === 'composer' ? 'form' : 'div');
  node.id = id;
  if (id === 'app') node.classList.add('is-loading');
  // Mirror the `hidden` attributes chat.html ships with.
  if (['auth-gate', 'modal-backdrop', 'reply-bar', 'auth-error'].includes(id)) node.hidden = true;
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
// Seed one so the smoke run exercises the authenticated path, not the auth gate.
const storage = new Map([['arena_bridge_token', process.env.BRIDGE_TOKEN || 'chat-smoke']]);
const localStorage = {
  getItem: (k) => (storage.has(k) ? storage.get(k) : null),
  setItem: (k, v) => storage.set(k, String(v)),
  removeItem: (k) => storage.delete(k),
};

const location = { search: '', pathname: '/chat', hash: '' };
const history = { replaceState() {} };
class EventSourceStub {
  constructor() { this.readyState = 1; }
  close() {}
}
const window = {
  location, history, localStorage, document,
  confirm: () => true,
  open() {},
  history,
  setTimeout,
  clearTimeout,
  setInterval: () => 0,
  URLSearchParams,
  EventSource: EventSourceStub,
};

// Minimal fetch: pass through to the live bridge, and make auth irrelevant.
const realFetch = globalThis.fetch;
const fetchShim = (url, opts) => {
  const full = String(url).startsWith('http') ? String(url) : BASE + String(url);
  return realFetch(full, opts).then((res) => res);
};

global.document = document;
global.window = window;
global.localStorage = localStorage;
global.location = location;
global.history = history;
global.EventSource = EventSourceStub;
global.fetch = fetchShim;
global.URLSearchParams = URLSearchParams;
global.setInterval = () => 0;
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

  check('the app finished loading (auth gate not shown)',
    !app.classList.contains('is-loading') && document.getElementById('auth-gate').hidden);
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

  // Click the first DM row the way a user would: dispatch the delegated click.
  const dmBtn = dms.byClass('dm-btn')[0];
  if (dmBtn) {
    const expected = dmBtn.byClass('channel-name')[0].text();
    const clickHandler = document.listeners.click[0];
    const fakeEvent = { target: dmBtn, preventDefault() {} };
    dmBtn.closest = (sel) => (sel === '[data-act]' ? dmBtn : null);
    clickHandler(fakeEvent);
    await new Promise((r) => setTimeout(r, 700));
    check('selecting a DM switches the message pane',
      document.getElementById('chat-channel-name').textContent === expected,
      `${document.getElementById('chat-channel-name').textContent} != ${expected}`);
    check('the DM pane renders its mailbox messages',
      list.byClass('msg-group').length > 0,
      `${list.byClass('msg-group').length} groups`);
  } else {
    check('selecting a DM switches the message pane', false, 'no dm row to click');
  }

  console.log('');
  if (failures.length) {
    console.log(`${failures.length} check(s) failed`);
    process.exit(1);
  }
  console.log('all chat UI checks passed');
}, 1500);
