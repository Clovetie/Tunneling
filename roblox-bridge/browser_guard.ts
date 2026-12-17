// Playwright's --init-page hook runs in the trusted Node-side browser worker.
// It installs independent request-method and form/event guards before page code.
export default async ({ page }: { page: any }) => {
  const context = page.context();
  const marker = "__arenaRobloxBridgeReadOnlyRoutesInstalled";
  if ((context as any)[marker]) return;

  const youtubeReadRequest = (url: URL) => {
    const host = url.hostname.toLowerCase().replace(/\.$/, "");
    const allowedHosts = new Set([
      "youtube.com",
      "www.youtube.com",
      "m.youtube.com",
      "youtubei.googleapis.com",
    ]);
    const allowedPaths = new Set([
      "/youtubei/v1/player",
      "/youtubei/v1/next",
      "/youtubei/v1/browse",
    ]);
    return url.protocol === "https:" && allowedHosts.has(host) && allowedPaths.has(url.pathname);
  };

  const obviouslyPrivateHost = (hostValue: string) => {
    const host = hostValue.toLowerCase().replace(/\.$/, "").replace(/^\[|\]$/g, "");
    if (
      host === "localhost" ||
      host.endsWith(".localhost") ||
      host.endsWith(".local") ||
      host === "metadata.google.internal" ||
      host === "metadata" ||
      host === "instance-data"
    ) return true;
    if (host.includes(":")) {
      const ipv6 = host.split("%", 1)[0];
      const firstHextet = Number.parseInt((ipv6.split(":")[0] || "0").padStart(4, "0"), 16);
      if (ipv6 === "::" || ipv6 === "::1" || firstHextet >= 0xfc00 && firstHextet <= 0xfdff ||
          firstHextet >= 0xfe80 && firstHextet <= 0xfebf || firstHextet >= 0xff00 && firstHextet <= 0xffff ||
          ipv6.startsWith("64:ff9b:") || ipv6.startsWith("2002:") || ipv6.startsWith("2001:db8:") ||
          ipv6.startsWith("2001:0:")) return true;
      const mappedV4 = ipv6.match(/(?:^|:)ffff:(?:(\d+\.\d+\.\d+\.\d+)|([0-9a-f]{1,4}):([0-9a-f]{1,4}))$/i);
      if (!mappedV4) return false;
      if (mappedV4[1]) return obviouslyPrivateHost(mappedV4[1]);
      const high = Number.parseInt(mappedV4[2], 16);
      const low = Number.parseInt(mappedV4[3], 16);
      return obviouslyPrivateHost(`${high >>> 8}.${high & 255}.${low >>> 8}.${low & 255}`);
    }
    const octets = host.split(".").map((part) => Number(part));
    if (octets.length === 4 && octets.every((part) => Number.isInteger(part) && part >= 0 && part <= 255)) {
      const [a, b, c] = octets;
      return a === 0 || a === 10 || a === 127 || a >= 224 ||
        (a === 169 && b === 254) ||
        (a === 172 && b >= 16 && b <= 31) ||
        (a === 192 && (b === 168 || (b === 0 && c === 0) || (b === 0 && c === 2))) ||
        (a === 198 && (b === 18 || b === 19 || (b === 51 && c === 100)) ) ||
        (a === 203 && b === 0 && c === 113) ||
        (a === 100 && b >= 64 && b <= 127);
    }
    return false;
  };

  await context.route("**/*", async (route: any) => {
    let url: URL;
    try {
      url = new URL(route.request().url());
    } catch {
      await route.abort("blockedbyclient");
      return;
    }
    if ((url.protocol !== "http:" && url.protocol !== "https:") || url.username || url.password) {
      await route.abort("blockedbyclient");
      return;
    }
    if (obviouslyPrivateHost(url.hostname)) {
      await route.abort("blockedbyclient");
      return;
    }

    const method = route.request().method().toUpperCase();
    if (method === "GET" || method === "HEAD") {
      await route.continue();
      return;
    }
    // The only non-read HTTP operation is YouTube's public playback/navigation
    // API. It is required for player startup and does not post account changes.
    if ((method === "POST" || method === "OPTIONS") && youtubeReadRequest(url)) {
      await route.continue();
      return;
    }
    await route.abort("blockedbyclient");
  });

  // Do not let page JavaScript turn the browser into a form-filling or account
  // action client. The public wrappers expose no generic click/fill tools; this
  // also blocks automatic form submissions initiated by hostile page scripts.
  await context.addInitScript(() => {
    const block = (event: Event) => {
      event.preventDefault();
      event.stopImmediatePropagation();
    };
    document.addEventListener("submit", block, true);

    const formPrototype = (globalThis as any).HTMLFormElement?.prototype;
    if (formPrototype) {
      const denySubmit = () => {
        throw new DOMException("Form submission is disabled in this read-only browser", "SecurityError");
      };
      for (const method of ["submit", "requestSubmit"]) {
        try {
          Object.defineProperty(formPrototype, method, {
            value: denySubmit,
            configurable: false,
            writable: false,
          });
        } catch {
          // The submit event listener and network-method guard remain in force.
        }
      }
    }

    try {
      Object.defineProperty(globalThis, "open", {
        value: () => null,
        configurable: false,
        writable: false,
      });
    } catch {
      // Popup blocking is also enforced by the browser context defaults.
    }

    const navigatorPrototype = (globalThis as any).Navigator?.prototype;
    if (navigatorPrototype && typeof navigatorPrototype.sendBeacon === "function") {
      try {
        Object.defineProperty(navigatorPrototype, "sendBeacon", {
          value: () => false,
          configurable: false,
          writable: false,
        });
      } catch {
        // Any beacon that escapes this hook is still rejected by the route policy.
      }
    }

    // WebRTC/WebTransport can create direct UDP paths that do not use the HTTP
    // proxy. Disable the page-facing peer-connection API; Chromium's launch
    // args also disable QUIC and non-proxied WebRTC UDP.
    function denyDirectNetworking() {
      throw new DOMException("Direct peer networking is disabled in this browser", "SecurityError");
    }
    for (const name of ["RTCPeerConnection", "webkitRTCPeerConnection", "WebTransport"]) {
      try {
        Object.defineProperty(globalThis, name, {
          value: denyDirectNetworking,
          configurable: false,
          writable: false,
        });
      } catch {
        // Chromium launch policy remains in force if the API cannot be replaced.
      }
    }
    const mediaDevices = (globalThis as any).navigator?.mediaDevices;
    if (mediaDevices && typeof mediaDevices.getUserMedia === "function") {
      try {
        Object.defineProperty(mediaDevices, "getUserMedia", {
          value: () => Promise.reject(new DOMException("Media capture is disabled", "SecurityError")),
          configurable: false,
          writable: false,
        });
      } catch {
        // No permission is granted to the isolated browser context.
      }
    }

    const isDisclosureControl = (target: EventTarget | null) => {
      const element = target instanceof Element ? target : (target as Node | null)?.parentElement;
      if (!element) return false;
      const summary = element.closest("summary");
      if (summary && summary.closest("details")) return true;
      const control = element.closest("[aria-controls][aria-expanded]");
      if (!control) return false;
      const tag = control.tagName.toLowerCase();
      const type = (control.getAttribute("type") || "button").toLowerCase();
      return (tag === "button" && type === "button") || control.getAttribute("role") === "button";
    };
    document.addEventListener("click", (event) => {
      if (isDisclosureControl(event.target)) {
        const target = event.target instanceof Element ? event.target : null;
        const control = target?.closest("[aria-controls][aria-expanded]");
        if (control && control.tagName.toLowerCase() !== "button") event.preventDefault();
        return;
      }
      block(event);
    }, true);
  });

  // Browser sockets have no use in the read/screenshot workflow and can avoid
  // HTTP method filtering. Playwright supports this hook in the pinned runtime.
  if (typeof (context as any).routeWebSocket === "function") {
    await (context as any).routeWebSocket("**/*", (webSocket: any) => webSocket.close());
  }

  (context as any)[marker] = true;
};
