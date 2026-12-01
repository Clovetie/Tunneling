#!/usr/bin/env python3
"""webtools.py — web access for agents, executed on the bridge host.

`web_fetch`, `web_search` and `web_download` run here, in the bridge process, so
the network that matters is the operator's, not the MCP client's. That is the
point: an Arena workspace with a five-host egress allowlist can still read the
web through the bridge, and a sandboxed client never gets a socket of its own.

What is deliberately conservative:

  * **SSRF is refused, not logged.** Every URL — including every redirect hop —
    goes through `mcp_core.safe_url`'s policy: http(s) only, no loopback, no
    private ranges, no link-local, no cloud metadata. urllib follows redirects
    internally, so a custom redirect handler re-checks each hop instead of
    trusting the first one.
  * **Reads by default.** `BRIDGE_WEB=read` (the default) permits GET and HEAD.
    POST/PUT/PATCH/DELETE and `web_download` need `BRIDGE_WEB=write`.
  * **Bounded.** Body cap (default 2 MiB, hard 8 MiB), timeout cap (60 s),
    redirect cap, and a result cap on the text handed back to the model.
  * **Optional host allowlist.** `BRIDGE_WEB_ALLOW_HOSTS=docs.roblox.com,github.com`
    restricts egress further; deny beats allow.

Callers get a dict, not an exception, for ordinary network outcomes (404, DNS
failure, timeout) because an agent can act on `{"ok": false, "status": 404}`.
Policy refusals *do* raise `WebPolicyError`, so a refusal is never mistaken for
a flaky site.
"""

from __future__ import annotations

import hashlib
import html as _html
import ipaddress
import json
import os
import re
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

#: `off` disables every web tool, `read` allows GET/HEAD + search, `write` adds
#: state-changing methods and `web_download`.
MODES = ("off", "read", "write")
READ_METHODS = ("GET", "HEAD")
WRITE_METHODS = ("POST", "PUT", "PATCH", "DELETE")

DEFAULT_MAX_BYTES = 2 * 1024 * 1024
HARD_MAX_BYTES = 8 * 1024 * 1024
DOWNLOAD_MAX_BYTES = 16 * 1024 * 1024
DEFAULT_TIMEOUT = 20.0
MAX_TIMEOUT = 60.0
DEFAULT_REDIRECTS = 5
#: How much extracted text is handed back to the model, regardless of body size.
MAX_TEXT_CHARS = 200_000
USER_AGENT = "ArenaRobloxMCP-web/1.0 (+https://github.com/Clovetie/Tunneling)"
PROVIDER_HOSTS = {
    "brave": "api.search.brave.com",
    "tavily": "api.tavily.com",
    "serpapi": "serpapi.com",
    "duckduckgo": "html.duckduckgo.com",
}
#: Headers an agent may set explicitly. Hop-by-hop and routing headers are not
#: in this list because they change *where* the request goes, not what it says.
ALLOWED_REQUEST_HEADERS = frozenset({
    "accept", "accept-language", "cache-control", "content-type", "if-none-match",
    "if-modified-since", "range", "user-agent",
})


class WebPolicyError(ValueError):
    """The operator's web policy refused this call. Never a network outcome."""


# --------------------------------------------------------------------------- #
# policy
# --------------------------------------------------------------------------- #

def _env_list(raw: str) -> list:
    return [item.strip().lower().rstrip(".") for item in (raw or "").split(",") if item.strip()]


def load_policy(env: dict | None = None) -> dict:
    """Resolve the effective web policy from the environment.

    Read on every call rather than cached, so `BRIDGE_WEB=off` set on the server
    process (or in an MCP client's `env` block) takes effect without a wiring
    change in three call sites.
    """
    env = os.environ if env is None else env
    raw_mode = (env.get("BRIDGE_WEB") or "read").strip().lower()
    warning = None
    if raw_mode not in MODES:
        warning = f"BRIDGE_WEB={raw_mode!r} is not one of {', '.join(MODES)}; failing closed to 'off'"
        mode = "off"
    else:
        mode = raw_mode
    methods = list(READ_METHODS) + (list(WRITE_METHODS) if mode == "write" else [])

    def _int(name, default, low, high):
        raw = env.get(name)
        if raw is None or not str(raw).strip():
            return default
        try:
            return max(low, min(high, int(float(str(raw).strip()))))
        except (TypeError, ValueError):
            return default

    def _float(name, default, low, high):
        raw = env.get(name)
        if raw is None or not str(raw).strip():
            return default
        try:
            return max(low, min(high, float(str(raw).strip())))
        except (TypeError, ValueError):
            return default

    return {
        "mode": mode,
        "enabled": mode != "off",
        "methods": methods,
        "allowHosts": _env_list(env.get("BRIDGE_WEB_ALLOW_HOSTS")),
        "denyHosts": _env_list(env.get("BRIDGE_WEB_DENY_HOSTS")),
        "maxBytes": _int("BRIDGE_WEB_MAX_BYTES", DEFAULT_MAX_BYTES, 1024, HARD_MAX_BYTES),
        "timeoutSeconds": _float("BRIDGE_WEB_TIMEOUT", DEFAULT_TIMEOUT, 1.0, MAX_TIMEOUT),
        "maxRedirects": _int("BRIDGE_WEB_MAX_REDIRECTS", DEFAULT_REDIRECTS, 0, 10),
        "userAgent": (env.get("BRIDGE_WEB_USER_AGENT") or USER_AGENT)[:200],
        "providers": {name: env[var] for name, var in (
            ("brave", "BRAVE_SEARCH_API_KEY"), ("tavily", "TAVILY_API_KEY"),
            ("serpapi", "SERPAPI_API_KEY")) if env.get(var)},
        "warning": warning,
        # Never settable from the environment: only a test constructs a policy
        # with this, so production code has no loopback escape hatch.
        "_allowLoopback": False,
    }


def policy_report(policy: dict | None = None) -> dict:
    """The non-secret view of the policy, for `/api/policy` and `bridge_ops`."""
    policy = policy or load_policy()
    return {
        "mode": policy["mode"],
        "methods": list(policy["methods"]),
        "allowHosts": list(policy["allowHosts"]),
        "denyHosts": list(policy["denyHosts"]),
        "maxBytes": policy["maxBytes"],
        "timeoutSeconds": policy["timeoutSeconds"],
        "maxRedirects": policy["maxRedirects"],
        "searchProviders": sorted(policy["providers"]),
        "searchFallback": "duckduckgo",
        "blockPrivateNetworks": True,
        "warning": policy.get("warning"),
    }


def host_allowed(host: str, policy: dict) -> bool:
    """Deny beats allow. An empty allowlist means "any public host"."""
    host = (host or "").lower().rstrip(".")

    def matches(entry: str) -> bool:
        return host == entry or host.endswith("." + entry)

    if any(matches(entry) for entry in policy["denyHosts"]):
        return False
    allows = policy["allowHosts"]
    return not allows or any(matches(entry) for entry in allows)


def _guard_url(url: str, policy: dict) -> str:
    """Scheme, host policy and SSRF checks for one URL. Raises WebPolicyError."""
    from mcp_core import UnsafeURLError, safe_url  # lazy: mcp_core imports this module

    try:
        target = safe_url(url, block_private=not policy.get("_allowLoopback", False))
    except UnsafeURLError as exc:
        raise WebPolicyError(str(exc)) from exc
    host = (urllib.parse.urlsplit(target).hostname or "").lower().rstrip(".")
    if not host_allowed(host, policy):
        raise WebPolicyError(f"host '{host}' is not permitted by BRIDGE_WEB_ALLOW_HOSTS/BRIDGE_WEB_DENY_HOSTS")
    if policy.get("_allowLoopback"):
        # Test hook: loopback is permitted, but link-local/metadata never is.
        for info in _resolve(host):
            ip = _ip(info)
            if ip and (ip.is_link_local or ip.is_reserved or ip.is_multicast or ip.is_unspecified):
                raise WebPolicyError(f"host '{host}' resolves to a refused address ({ip})")
    return target


def _resolve(host: str) -> list:
    try:
        return socket.getaddrinfo(host.strip("[]"), None)
    except (OSError, UnicodeError):
        return []


def _ip(info):
    try:
        return ipaddress.ip_address(str(info[4][0]).split("%", 1)[0])
    except (ValueError, IndexError, TypeError):
        return None


def _require_mode(policy: dict, method: str) -> None:
    if not policy["enabled"]:
        raise WebPolicyError("web access is disabled (BRIDGE_WEB=off)")
    if method not in policy["methods"]:
        raise WebPolicyError(
            f"method {method} needs BRIDGE_WEB=write (current mode: {policy['mode']})")


# --------------------------------------------------------------------------- #
# transport
# --------------------------------------------------------------------------- #

class _GuardedRedirects(urllib.request.HTTPRedirectHandler):
    """Re-validate every redirect hop, because urllib follows them silently."""

    def __init__(self, policy: dict):
        super().__init__()
        self.policy = policy
        self.max_redirections = policy["maxRedirects"]

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urllib.parse.urljoin(req.full_url, newurl)
        _guard_url(target, self.policy)
        return super().redirect_request(req, fp, code, msg, headers, target)


def _opener(policy: dict):
    return urllib.request.build_opener(_GuardedRedirects(policy))


def _request_headers(policy: dict, fmt: str, extra: dict | None) -> dict:
    accept = {
        "text": "text/html,application/xhtml+xml,text/plain;q=0.9,*/*;q=0.5",
        "markdown": "text/html,application/xhtml+xml,text/plain;q=0.9,*/*;q=0.5",
        "html": "text/html,application/xhtml+xml,*/*;q=0.5",
        "json": "application/json,text/plain;q=0.9,*/*;q=0.5",
    }.get(fmt, "*/*")
    headers = {"User-Agent": policy["userAgent"], "Accept": accept}
    for name, value in (extra or {}).items():
        key = str(name).strip().lower()
        if key not in ALLOWED_REQUEST_HEADERS:
            raise WebPolicyError(f"request header '{name}' is not allowed (allowed: "
                                 f"{', '.join(sorted(ALLOWED_REQUEST_HEADERS))})")
        headers[key.title()] = str(value)[:1000]
    return headers


def _decode(raw: bytes, charset: str | None) -> str:
    if not charset:
        match = re.search(rb"<meta[^>]+charset=[\"']?([A-Za-z0-9_\-]+)", raw[:4096], re.I)
        charset = match.group(1).decode("ascii", "ignore") if match else "utf-8"
    try:
        text = raw.decode(charset, "replace")
    except LookupError:
        text = raw.decode("utf-8", "replace")
    return text.lstrip("\ufeff")


# --------------------------------------------------------------------------- #
# HTML -> text / Markdown (small, deterministic, no dependencies)
# --------------------------------------------------------------------------- #

_DROP_BLOCKS = re.compile(r"<(script|style|noscript|template|svg)\b[^>]*>.*?</\1\s*>", re.I | re.S)
_COMMENT = re.compile(r"<!--.*?-->", re.S)
_BLOCK_TAGS = re.compile(
    r"</?(?:p|div|section|article|header|footer|main|aside|nav|table|thead|tbody|tr|ul|ol|dl|"
    r"blockquote|pre|figure|figcaption|form|fieldset|hr)\b[^>]*>", re.I)
_BR = re.compile(r"<br\s*/?>", re.I)
_HEADING = re.compile(r"<h([1-6])\b[^>]*>(.*?)</h\1\s*>", re.I | re.S)
_ANCHOR = re.compile(r"<a\b[^>]*href=[\"']([^\"']+)[\"'][^>]*>(.*?)</a\s*>", re.I | re.S)
_LIST_ITEM = re.compile(r"<li\b[^>]*>(.*?)</li\s*>", re.I | re.S)
_BOLD = re.compile(r"</?(?:strong|b)\b[^>]*>", re.I)
_CODE = re.compile(r"</?code\b[^>]*>", re.I)
_TAG = re.compile(r"<[^>]+>")
_INLINE_WS = re.compile(r"[ \t\r\f\v]+")
_BLANK_LINES = re.compile(r"\n{3,}")
_TITLE = re.compile(r"<title[^>]*>(.*?)</title\s*>", re.I | re.S)


def _inline_text(fragment: str) -> str:
    """Strip tags and normalise whitespace inside one run of inline HTML."""
    text = _TAG.sub("", fragment)
    text = _html.unescape(text)
    return _INLINE_WS.sub(" ", text).strip()


def html_to_text(markup: str, *, markdown: bool = False) -> str:
    """Turn an HTML document into readable text (or light Markdown).

    Not a renderer and not a full parser: it drops scripts/styles, keeps
    headings, links, list items and code, and collapses the rest. That is the
    shape a model actually reads, and it cannot be talked into executing
    anything because there is no execution step at all.
    """
    text = _COMMENT.sub(" ", markup or "")
    text = _DROP_BLOCKS.sub(" ", text)
    if markdown:
        text = _HEADING.sub(lambda m: f"\n\n{'#' * int(m.group(1))} {_inline_text(m.group(2))}\n\n", text)
        text = _LIST_ITEM.sub(lambda m: f"\n- {_inline_text(m.group(1))}", text)

        def _link(match):
            href = _html.unescape(match.group(1)).strip()
            label = _inline_text(match.group(2)) or href
            if not href or href.lower().startswith(("javascript:", "data:")):
                return label
            return f"[{label}]({href})"

        text = _ANCHOR.sub(_link, text)
        text = _BOLD.sub("**", text)
        text = _CODE.sub("`", text)
    text = _BR.sub("\n", text)
    text = _BLOCK_TAGS.sub("\n", text)
    text = _TAG.sub("", text)
    text = _html.unescape(text)
    lines = [_INLINE_WS.sub(" ", line).strip() for line in text.splitlines()]
    text = "\n".join(line for line in lines)
    return _BLANK_LINES.sub("\n\n", text).strip()


def page_title(markup: str) -> str | None:
    match = _TITLE.search(markup or "")
    return _inline_text(match.group(1))[:300] if match else None


# --------------------------------------------------------------------------- #
# web_fetch
# --------------------------------------------------------------------------- #

def fetch(url: str, policy: dict | None = None, *, fmt: str = "text", method: str = "GET",
          max_bytes: int | None = None, timeout: float | None = None,
          body: str | None = None, headers: dict | None = None) -> dict:
    """GET/HEAD a public URL and return it in a model-readable shape."""
    policy = policy or load_policy()
    method = (method or "GET").upper()
    fmt = (fmt or "text").lower()
    if fmt not in ("text", "markdown", "html", "json"):
        raise WebPolicyError(f"format '{fmt}' is not one of text, markdown, html, json")
    _require_mode(policy, method)
    target = _guard_url(url, policy)
    cap = min(int(max_bytes), policy["maxBytes"]) if max_bytes else policy["maxBytes"]
    wait = min(float(timeout), policy["timeoutSeconds"]) if timeout else policy["timeoutSeconds"]
    payload = body.encode("utf-8") if body is not None and method not in READ_METHODS else None
    if body is not None and method in READ_METHODS:
        raise WebPolicyError("a request body is only valid for POST/PUT/PATCH/DELETE")
    req = urllib.request.Request(target, data=payload, method=method,
                                 headers=_request_headers(policy, fmt, headers))
    started = time.monotonic()
    try:
        with _opener(policy).open(req, timeout=wait) as resp:
            raw = b"" if method == "HEAD" else resp.read(cap + 1)
            status = resp.status
            final = resp.geturl()
            content_type = resp.headers.get_content_type()
            charset = resp.headers.get_content_charset()
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read(4096).decode("utf-8", "replace")
        except (OSError, ValueError):
            pass
        return {"ok": False, "url": target, "status": exc.code,
                "error": f"HTTP {exc.code} {exc.reason}", "detail": detail[:2000],
                "elapsedMs": int((time.monotonic() - started) * 1000)}
    except urllib.error.URLError as exc:
        reason = getattr(exc, "reason", exc)
        return {"ok": False, "url": target, "status": None,
                "error": f"request failed: {reason}",
                "elapsedMs": int((time.monotonic() - started) * 1000)}
    except (TimeoutError, socket.timeout):
        return {"ok": False, "url": target, "status": None,
                "error": f"timed out after {wait:g}s",
                "elapsedMs": int((time.monotonic() - started) * 1000)}

    truncated = len(raw) > cap
    raw = raw[:cap]
    text = _decode(raw, charset)
    result = {
        "ok": True,
        "url": target,
        "finalUrl": final,
        "status": status,
        "contentType": content_type,
        "bytes": len(raw),
        "truncated": truncated,
        "sha256": hashlib.sha256(raw).hexdigest(),
        "elapsedMs": int((time.monotonic() - started) * 1000),
        "format": fmt,
    }
    if method == "HEAD":
        result["text"] = ""
        return result

    is_html = content_type in ("text/html", "application/xhtml+xml") or text.lstrip()[:15].lower().startswith("<!doctype html")
    if fmt == "json":
        try:
            result["json"] = json.loads(text)
            result["text"] = json.dumps(result["json"], indent=2)[:MAX_TEXT_CHARS]
        except ValueError:
            result["text"] = text[:MAX_TEXT_CHARS]
            result["jsonError"] = "body is not valid JSON"
    elif fmt == "html":
        result["text"] = text[:MAX_TEXT_CHARS]
        if is_html:
            result["title"] = page_title(text)
    else:
        if is_html:
            result["text"] = html_to_text(text, markdown=(fmt == "markdown"))[:MAX_TEXT_CHARS]
            result["title"] = page_title(text)
        else:
            result["text"] = text[:MAX_TEXT_CHARS]
    if len(result.get("text") or "") >= MAX_TEXT_CHARS:
        result["textTruncated"] = True
    return result


# --------------------------------------------------------------------------- #
# web_search
# --------------------------------------------------------------------------- #

def _ddg_results(markup: str, limit: int) -> list:
    """Parse DuckDuckGo's HTML endpoint. Pure, so tests can pin the shape."""
    rows, seen = [], set()
    for match in re.finditer(
            r'<a[^>]+class="[^"]*result__a[^"]*"[^>]+href="([^"]+)"[^>]*>(.*?)</a\s*>',
            markup or "", re.I | re.S):
        href = _html.unescape(match.group(1))
        title = html_to_text(match.group(2))
        if href.startswith("//duckduckgo.com/l/?") or "duckduckgo.com/l/?" in href:
            query = urllib.parse.parse_qs(urllib.parse.urlsplit("https:" + href if href.startswith("//") else href).query)
            href = (query.get("uddg") or [href])[0]
        if not href.startswith(("http://", "https://")) or href in seen:
            continue
        seen.add(href)
        rows.append({"title": title, "url": href, "snippet": ""})
        if len(rows) >= limit:
            break
    snippets = [html_to_text(m.group(1)) for m in re.finditer(
        r'<a[^>]+class="[^"]*result__snippet[^"]*"[^>]*>(.*?)</a\s*>', markup or "", re.I | re.S)]
    for row, snippet in zip(rows, snippets, strict=False):
        row["snippet"] = snippet[:400]
    return rows


def _provider_call(name: str, query: str, limit: int, policy: dict) -> dict:
    quoted = urllib.parse.quote_plus(query)
    host = PROVIDER_HOSTS[name]
    if not host_allowed(host, policy):
        raise WebPolicyError(f"search provider host '{host}' is blocked by the host policy")
    key = policy["providers"].get(name)
    headers = {"User-Agent": policy["userAgent"], "Accept": "application/json"}
    if name == "brave":
        if not key:
            raise WebPolicyError("BRAVE_SEARCH_API_KEY is not set")
        url = f"https://{host}/res/v1/web/search?q={quoted}&count={limit}"
        headers["X-Subscription-Token"] = key
        payload = None
    elif name == "serpapi":
        if not key:
            raise WebPolicyError("SERPAPI_API_KEY is not set")
        url = f"https://{host}/search.json?q={quoted}&num={limit}&api_key={key}"
        payload = None
    elif name == "tavily":
        if not key:
            raise WebPolicyError("TAVILY_API_KEY is not set")
        url = f"https://{host}/search"
        headers["Content-Type"] = "application/json"
        payload = json.dumps({"api_key": key, "query": query, "max_results": limit}).encode()
    else:
        url = f"https://{host}/html/?q={quoted}"
        payload = None
    req = urllib.request.Request(url, data=payload, method="POST" if payload else "GET", headers=headers)
    with _opener(policy).open(req, timeout=policy["timeoutSeconds"]) as resp:
        body = resp.read(policy["maxBytes"]).decode("utf-8", "replace")
    if name == "duckduckgo":
        return {"provider": name, "results": _ddg_results(body, limit)}
    try:
        data = json.loads(body)
    except ValueError as exc:
        raise WebPolicyError(f"{name} returned non-JSON: {exc}") from exc
    rows = []
    if name == "brave":
        for item in (data.get("web", {}) or {}).get("results", [])[:limit]:
            rows.append({"title": item.get("title", ""), "url": item.get("url", ""),
                         "snippet": _inline_text(item.get("description", ""))})
    elif name == "serpapi":
        for item in (data.get("organic_results") or [])[:limit]:
            rows.append({"title": item.get("title", ""), "url": item.get("link", ""),
                         "snippet": item.get("snippet", "")})
    else:  # tavily
        for item in (data.get("results") or [])[:limit]:
            rows.append({"title": item.get("title", ""), "url": item.get("url", ""),
                         "snippet": item.get("content", "")[:400]})
    return {"provider": name, "results": rows}


def search(query: str, policy: dict | None = None, *, limit: int = 5, provider: str = "auto") -> dict:
    """Search the web. Keyed providers first, DuckDuckGo's HTML endpoint as fallback."""
    policy = policy or load_policy()
    if not policy["enabled"]:
        raise WebPolicyError("web access is disabled (BRIDGE_WEB=off)")
    query = (query or "").strip()
    if not query:
        raise WebPolicyError("query is required")
    limit = max(1, min(int(limit or 5), 20))
    if provider not in ("auto", *PROVIDER_HOSTS):
        raise WebPolicyError(f"provider '{provider}' is not one of auto, {', '.join(PROVIDER_HOSTS)}")
    chain = [provider] if provider != "auto" else (
        [n for n in ("brave", "tavily", "serpapi") if policy["providers"].get(n)] + ["duckduckgo"])
    errors = []
    for name in chain:
        try:
            out = _provider_call(name, query, limit, policy)
            return {"ok": True, "query": query, "provider": out["provider"],
                    "results": out["results"], "errors": errors}
        except (WebPolicyError, urllib.error.URLError, OSError, TimeoutError) as exc:
            errors.append(f"{name}: {exc}")
    return {"ok": False, "query": query, "provider": None, "results": [],
            "error": "every search provider failed", "errors": errors}


# --------------------------------------------------------------------------- #
# web_download
# --------------------------------------------------------------------------- #

def _download_root() -> Path:
    state = os.environ.get("BRIDGE_STATE_DIR")
    base = Path(state).expanduser() if state else Path(__file__).resolve().parent / "bridge_state"
    return base / "web_downloads"


def download(url: str, policy: dict | None = None, *, filename: str | None = None,
             max_bytes: int | None = None, overwrite: bool = False,
             dest_dir: str | Path | None = None) -> dict:
    """Save a remote file under the bridge's state dir and return its hash."""
    policy = policy or load_policy()
    if policy["mode"] != "write":
        raise WebPolicyError("web_download needs BRIDGE_WEB=write")
    target = _guard_url(url, policy)
    cap = min(int(max_bytes), DOWNLOAD_MAX_BYTES) if max_bytes else DOWNLOAD_MAX_BYTES
    req = urllib.request.Request(target, method="GET",
                                 headers=_request_headers(policy, "text", None))
    with _opener(policy).open(req, timeout=policy["timeoutSeconds"]) as resp:
        raw = resp.read(cap + 1)
        content_type = resp.headers.get_content_type()
        final = resp.geturl()
    truncated = len(raw) > cap
    raw = raw[:cap]

    root = Path(dest_dir).expanduser() if dest_dir else _download_root()
    root.mkdir(parents=True, exist_ok=True)
    raw_name = filename or Path(urllib.parse.urlsplit(final).path).name or "download"
    stem = re.sub(r"[^A-Za-z0-9._-]", "_", Path(raw_name).name)[:120] or "download"
    if not Path(stem).suffix:
        stem += {"image/png": ".png", "image/jpeg": ".jpg", "image/gif": ".gif",
                 "image/webp": ".webp", "audio/wav": ".wav", "audio/mpeg": ".mp3",
                 "application/json": ".json", "text/html": ".html"}.get(content_type, ".bin")
    out = root / stem
    if out.exists() and not overwrite:
        for index in range(1, 1000):
            candidate = root / f"{Path(stem).stem}-{index}{Path(stem).suffix}"
            if not candidate.exists():
                out = candidate
                break
        else:
            raise WebPolicyError("too many files with that name; pass a different filename")
    tmp = out.with_suffix(out.suffix + ".part")
    tmp.write_bytes(raw)
    os.replace(tmp, out)
    return {"ok": True, "path": str(out), "bytes": len(raw), "truncated": truncated,
            "sha256": hashlib.sha256(raw).hexdigest(), "contentType": content_type,
            "url": target, "finalUrl": final}


# --------------------------------------------------------------------------- #
# tool entry point
# --------------------------------------------------------------------------- #

def handle(name: str, args: dict, policy: dict | None = None) -> dict:
    """Dispatch one of the three web tools. `execute_tool` calls this."""
    policy = policy or load_policy()
    if name == "web_fetch":
        return fetch(args.get("url"), policy,
                     fmt=args.get("format") or "text",
                     method=args.get("method") or "GET",
                     max_bytes=args.get("maxBytes"),
                     timeout=args.get("timeoutSeconds"),
                     body=args.get("body"),
                     headers=args.get("headers"))
    if name == "web_search":
        return search(args.get("query"), policy, limit=args.get("limit") or 5,
                      provider=(args.get("provider") or "auto").lower())
    if name == "web_download":
        return download(args.get("url"), policy, filename=args.get("filename"),
                        max_bytes=args.get("maxBytes"),
                        overwrite=bool(args.get("overwrite")))
    raise WebPolicyError(f"'{name}' is not a web tool")
