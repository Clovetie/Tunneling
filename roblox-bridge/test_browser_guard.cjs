"use strict";

const assert = require("node:assert/strict");
const { pathToFileURL } = require("node:url");

async function main() {
  const compiledPath = process.argv[2];
  assert.ok(compiledPath, "pass the compiled browser_guard.mjs path as the first argument");
  const { default: installGuard } = await import(pathToFileURL(compiledPath).href);
  const handlers = { route: null, initScript: null, websocket: null };
  const context = {
    async route(pattern, callback) {
      assert.equal(pattern, "**/*");
      assert.equal(handlers.route, null, "route guard should be installed once");
      handlers.route = callback;
    },
    async addInitScript(callback) {
      handlers.initScript = callback;
    },
    async routeWebSocket(pattern, callback) {
      assert.equal(pattern, "**/*");
      handlers.websocket = callback;
    },
  };

  await installGuard({ page: { context: () => context } });
  assert.equal(typeof handlers.route, "function");
  assert.equal(typeof handlers.initScript, "function");
  assert.equal(typeof handlers.websocket, "function");
  await installGuard({ page: { context: () => context } });
  assert.equal(context.__arenaRobloxBridgeReadOnlyRoutesInstalled, true);

  async function checkRoute(url, method, expected) {
    let outcome = null;
    const route = {
      request: () => ({ url: () => url, method: () => method }),
      continue: async () => { outcome = "continue"; },
      abort: async (reason) => { outcome = `abort:${reason}`; },
    };
    await handlers.route(route);
    assert.equal(outcome, expected, `${method} ${url}`);
  }

  await checkRoute("https://example.org/article", "GET", "continue");
  await checkRoute("http://example.org/article", "HEAD", "continue");
  await checkRoute("https://example.org/account/change", "POST", "abort:blockedbyclient");
  await checkRoute("https://www.youtube.com/youtubei/v1/player", "POST", "continue");
  await checkRoute("https://youtubei.googleapis.com/youtubei/v1/next", "OPTIONS", "continue");
  await checkRoute("http://www.youtube.com/youtubei/v1/player", "POST", "abort:blockedbyclient");
  await checkRoute("https://www.youtube.com/youtubei/v1/account", "POST", "abort:blockedbyclient");
  await checkRoute("https://user:pass@example.org/", "GET", "abort:blockedbyclient");
  await checkRoute("http://127.0.0.1/", "GET", "abort:blockedbyclient");
  await checkRoute("http://[::1]/", "GET", "abort:blockedbyclient");
  await checkRoute("http://[fd00::1]/", "GET", "abort:blockedbyclient");
  await checkRoute("http://[::ffff:127.0.0.1]/", "GET", "abort:blockedbyclient");
  await checkRoute("http://[ff02::1]/", "GET", "abort:blockedbyclient");
  await checkRoute("http://[64:ff9b::7f00:1]/", "GET", "abort:blockedbyclient");
  await checkRoute("file:///etc/passwd", "GET", "abort:blockedbyclient");

  let websocketClosed = false;
  handlers.websocket({ close: () => { websocketClosed = true; } });
  assert.equal(websocketClosed, true, "WebSocket requests must be closed");

  // This file runs in a fresh Node process, so browser-global replacements can
  // remain in place until process exit (the init hook intentionally makes them
  // non-configurable, just as it does in the isolated browser context).
  const listeners = new Map();
  class FakeElement {
    constructor(tag, attributes = {}, parent = null) {
      this.tagName = tag.toUpperCase();
      this.attributes = attributes;
      this.parentElement = parent;
    }
    getAttribute(name) { return this.attributes[name] ?? null; }
    closest(selector) {
      for (let node = this; node; node = node.parentElement) {
        if (selector === "summary" && node.tagName === "SUMMARY") return node;
        if (selector === "details" && node.tagName === "DETAILS") return node;
        if (selector === "[aria-controls][aria-expanded]" &&
            node.attributes["aria-controls"] !== undefined &&
            node.attributes["aria-expanded"] !== undefined) return node;
      }
      return null;
    }
  }
  class FakeForm {}
  FakeForm.prototype.submit = () => { throw new Error("native submit was not blocked"); };
  FakeForm.prototype.requestSubmit = () => { throw new Error("native requestSubmit was not blocked"); };
  class FakeNavigator {}
  FakeNavigator.prototype.sendBeacon = () => true;
  Object.defineProperty(globalThis, "document", {
    configurable: true,
    value: { addEventListener: (name, callback) => listeners.set(name, callback) },
  });
  Object.defineProperty(globalThis, "Element", { configurable: true, value: FakeElement });
  Object.defineProperty(globalThis, "HTMLFormElement", { configurable: true, value: FakeForm });
  Object.defineProperty(globalThis, "Navigator", { configurable: true, value: FakeNavigator });
  Object.defineProperty(globalThis, "navigator", {
    configurable: true,
    value: { mediaDevices: { getUserMedia: async () => ({ track: true }) } },
  });
  handlers.initScript();
  assert.throws(() => new FakeForm().submit(), { name: "SecurityError" });
  assert.throws(() => new FakeForm().requestSubmit(), { name: "SecurityError" });
  assert.equal(globalThis.open(), null);
  assert.equal(FakeNavigator.prototype.sendBeacon.call({}), false);
  assert.throws(() => new globalThis.RTCPeerConnection(), { name: "SecurityError" });
  assert.throws(() => new globalThis.webkitRTCPeerConnection(), { name: "SecurityError" });
  assert.throws(() => new globalThis.WebTransport(), { name: "SecurityError" });
  await assert.rejects(globalThis.navigator.mediaDevices.getUserMedia(), { name: "SecurityError" });
  const event = {
    prevented: false,
    stopped: false,
    preventDefault() { this.prevented = true; },
    stopImmediatePropagation() { this.stopped = true; },
  };
  listeners.get("submit")(event);
  assert.equal(event.prevented, true);
  assert.equal(event.stopped, true);

  function clickEvent(target) {
    const click = {
      target,
      prevented: false,
      stopped: false,
      preventDefault() { this.prevented = true; },
      stopImmediatePropagation() { this.stopped = true; },
    };
    listeners.get("click")(click);
    return click;
  }
  const blockedLink = clickEvent(new FakeElement("a"));
  assert.equal(blockedLink.prevented, true);
  assert.equal(blockedLink.stopped, true);
  const details = new FakeElement("details");
  const summaryClick = clickEvent(new FakeElement("summary", {}, details));
  assert.equal(summaryClick.prevented, false);
  const ariaButtonClick = clickEvent(new FakeElement("button", {
    "aria-controls": "panel", "aria-expanded": "false", type: "button",
  }));
  assert.equal(ariaButtonClick.prevented, false);

  console.log("browser guard route, private-address, disclosure, read-only, and socket checks passed");
}

main().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
