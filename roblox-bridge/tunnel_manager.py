#!/usr/bin/env python3
"""
tunnel_manager.py — Supervised public tunnel for the Arena Roblox Studio bridge.

`python setup.py --tunnel` starts a managed tunnel service:

  * auto-detects `cloudflared` or `ngrok` on PATH (with install hints if absent),
  * supervises the child process with exponential backoff and automatic restart,
  * supports `--protocol auto|http2|quic` with automatic QUIC -> HTTP/2 fallback
    when UDP 7844 is blocked by corporate/container/Windows firewalls,
  * scrapes quick-tunnel URLs from stdout AND recognizes named-tunnel edge
    registrations (`cloudflared tunnel run --token ...`),
  * asks the child's own metrics server (`--metrics 127.0.0.1:<port>`) for
    structured truth where the provider supports it: `/quicktunnel` returns the
    assigned quick-tunnel hostname and `/ready` returns `readyConnections` plus a
    connector id, so edge state no longer depends on a log line matching a regex,
  * keeps each scraped hostname as an internal candidate until its public
    `/api/health` returns HTTP 200, `{"ok": true}`, and this exact bridge version;
    only verified URLs become `publicUrl`, MCP endpoints, or persisted history,
  * retries candidate verification and then probes verified URLs every
    `health_interval` seconds (`BRIDGE_TUNNEL_HEALTH_INTERVAL`), keeps a rolling
    p50/p95/max latency window, and restarts after repeated failures, while
    leaving an explicitly configured external `--public-url` unmanaged,
  * scrubs the named-tunnel token from supervisor logs before they land in
    the in-memory `logTail` shown by the dashboard,
  * never leaks dead quick-tunnel URLs from prior sessions as active `publicUrl`,
  * reports LAN URLs so phones/tablets on the same Wi-Fi can reach the dashboard,
  * names the documented transport limits of the tunnel it is running (a
    Cloudflare Quick Tunnel has no Server-Sent Events, a 200 in-flight request
    cap and no uptime guarantee), so an endpoint that "works" is not handed out
    as if it supported MCP streaming,
  * exposes everything as JSON for `GET /api/tunnel` and the Control Center.

Zero dependencies; works on Windows, macOS and Linux.
"""

import json
import math
import os
import random
import re
import shutil
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from pathlib import Path

from _version import VERSION as TUNNEL_VERSION  # noqa: F401 (single source; see _version.py)
DEFAULT_STATE_DIR = Path(__file__).resolve().parent / "bridge_state"

CLOUDFLARE_URL_RE = re.compile(r"https://[a-z0-9][a-z0-9-]*\.trycloudflare\.com", re.I)
NGROK_URL_RE = re.compile(r"https://[a-z0-9][a-z0-9-.]*\.ngrok(?:-free)?\.(?:app|io|dev)", re.I)
ANY_URL_RE = re.compile(r"https://[a-z0-9][a-z0-9.-]+\.[a-z]{2,}(?::\d+)?", re.I)
CF_CONN_REGISTERED_RE = re.compile(
    r"(?:Registered tunnel connection|Connection [0-9a-f-]+ registered)", re.I
)
CF_LOCATION_RE = re.compile(r"\blocation=([a-z0-9]+)\b", re.I)
CF_PROTOCOL_RE = re.compile(r"\bprotocol=(quic|http2)\b", re.I)
CF_QUIC_ERROR_RE = re.compile(
    r"(?:failed to dial to edge with quic|quic:\s*timeout|unable to establish connection with cloudflare edge)",
    re.I,
)
CF_RATE_LIMIT_RE = re.compile(
    r"(?:provisioning failed with status\s+429\b|\b429\s+Too Many Requests\b|"
    r"\b(?:rate[ -]?limited|too many requests)\b)",
    re.I,
)
HOSTNAME_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+(?::\d+)?$", re.I)

VALID_PROTOCOLS = ("auto", "http2", "quic")

INSTALL_HINTS = {
    "cloudflared": [
        "Windows:  winget install --id Cloudflare.cloudflared",
        "macOS:    brew install cloudflared",
        "Linux:    https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/downloads/",
    ],
    "ngrok": [
        "Windows:  winget install --id ngrok.ngrok",
        "macOS:    brew install ngrok/ngrok/ngrok",
        "Any:      https://ngrok.com/download (then `ngrok config add-authtoken <token>`)",
    ],
}


def _now() -> float:
    return time.time()


def normalize_public_hostname(value: str):
    """Turn a bare hostname or URL into a normalized `https://host` origin, or None."""
    raw = (value or "").strip().rstrip("/")
    if not raw:
        return None
    if raw.lower().startswith(("http://", "https://")):
        match = ANY_URL_RE.match(raw) or re.match(r"^http://[a-z0-9][a-z0-9.-]+(?::\d+)?$", raw, re.I)
        return raw if match else None
    if HOSTNAME_RE.match(raw):
        return f"https://{raw}"
    return None


def local_ip_addresses() -> list:
    """Best-effort LAN IPv4 addresses (no packet is actually sent)."""
    found = []
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.connect(("10.255.255.255", 1))
            found.append(sock.getsockname()[0])
        finally:
            sock.close()
    except OSError:
        pass
    try:
        host = socket.gethostname()
        for info in socket.getaddrinfo(host, None, socket.AF_INET):
            ip = info[4][0]
            if ip not in found and not ip.startswith("127."):
                found.append(ip)
    except OSError:
        pass
    return [ip for ip in found if not ip.startswith("127.")]


def find_tunnel_binary(preferred: str = None) -> tuple:
    """Return (flavor, path) for the first tunnel binary found, else (None, None)."""
    candidates = []
    if preferred and preferred not in ("auto", ""):
        candidates.append(preferred)
    candidates += ["cloudflared", "ngrok"]
    for name in candidates:
        found = shutil.which(name)
        if found:
            return ("cloudflared" if "cloudflared" in Path(found).name.lower() else "ngrok"), found
    return None, None


TOKEN_CHARS = set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/=_-.")


def validate_named_token(token: str):
    """Check a Cloudflare named-tunnel token before it reaches a subprocess.

    Returns (ok, reason). The token is a base64 blob; the checks are deliberately
    about shape (empty / whitespace / junk characters / pasted URL) rather than
    about decoding Cloudflare's payload, so a valid token is never rejected.
    """
    raw = token if isinstance(token, str) else ""
    if not raw.strip():
        return False, "the token is empty"
    if raw != raw.strip():
        return False, "the token has leading or trailing whitespace (check for a stray quote or newline)"
    if any(ch.isspace() for ch in raw):
        return False, "the token contains whitespace; copy only the tunnel token value"
    if "://" in raw or raw.lower().startswith(("http", "https")):
        return False, "this looks like a URL, not a tunnel token; copy the token from the Cloudflare dashboard"
    if len(raw) < 20:
        return False, f"the token is only {len(raw)} characters, which is too short for a Cloudflare tunnel token"
    bad = sorted({ch for ch in raw if ch not in TOKEN_CHARS})
    if bad:
        return False, "the token contains unexpected characters: " + " ".join(repr(ch) for ch in bad[:5])
    return True, "ok"


PROBE_ON_CONNECT_ENV = "BRIDGE_TUNNEL_PROBE_ON_CONNECT"
HEALTH_INTERVAL_ENV = "BRIDGE_TUNNEL_HEALTH_INTERVAL"
CANDIDATE_PROBE_INTERVAL = 5.0
VERIFIED_URL_SCHEMA = "public-health-v1"
LATENCY_WINDOW = 50
URL_HISTORY_LIMIT = 10
RATE_LIMIT_INITIAL_BACKOFF = 30.0
RATE_LIMIT_MAX_BACKOFF = 300.0
STARTUP_TIMEOUT_ENV = "BRIDGE_TUNNEL_STARTUP_TIMEOUT"
STARTUP_URL_TIMEOUT_ENV = "BRIDGE_TUNNEL_STARTUP_URL_TIMEOUT"
DEFAULT_STARTUP_TIMEOUT = 90.0
DEFAULT_STARTUP_URL_TIMEOUT = 180.0
RATE_LIMIT_MESSAGE = (
    "Cloudflare rate-limited quick-tunnel provisioning (HTTP 429). "
    "The supervisor will retry automatically with escalating cooldowns; "
    "avoid repeated restarts. For a stable endpoint, configure a named tunnel."
)

# -- child metrics channel -------------------------------------------------
# cloudflared starts a Prometheus/metrics HTTP server on `--metrics <ip:port>`
# (default: the first free port in 20241-20245). Two routes on it are the
# structured version of what `_read_output` has to infer from log text:
#   GET /ready       200 {"status":200,"readyConnections":4,"connectorId":"..."}
#                    503 {"status":503,"readyConnections":0,...} while unconnected
#   GET /quicktunnel {"hostname":"quiet-marble-otter.trycloudflare.com"} ("" until assigned)
# An explicit port is pinned per child so two bridges on one machine cannot read
# each other's connector. Parsing stays optional: any failure falls back to the
# stdout scraping that shipped before this channel existed.
METRICS_ENV = "BRIDGE_TUNNEL_METRICS"
METRICS_PORT_RANGE = (20241, 20242, 20243, 20244, 20245)
METRICS_POLL_INTERVAL = 2.0
METRICS_TIMEOUT = 2.0
GRACE_PERIOD_ENV = "BRIDGE_TUNNEL_GRACE_PERIOD"
DEFAULT_GRACE_PERIOD = "5s"
EDGE_IP_VERSION_ENV = "BRIDGE_TUNNEL_EDGE_IP_VERSION"
GRACE_PERIOD_RE = re.compile(r"^[0-9]{1,3}(?:ms|s|m)$")

# Documented provider limits, quoted from Cloudflare's Quick Tunnels page
# (https://developers.cloudflare.com/cloudflare-one/networks/connectors/
# cloudflare-tunnel/do-more-with-tunnels/trycloudflare/). These are capabilities
# of the endpoint an operator is about to hand to an agent, not opinions about it.
QUICK_TUNNEL_DOC = (
    "https://developers.cloudflare.com/cloudflare-one/networks/connectors/"
    "cloudflare-tunnel/do-more-with-tunnels/trycloudflare/"
)
QUICK_TUNNEL_LIMITS = {
    "provider": "cloudflare-quick",
    "sse": False,
    "maxInFlightRequests": 200,
    "stableHostname": False,
    "uptimeGuarantee": False,
    "documented": QUICK_TUNNEL_DOC,
}
NAMED_TUNNEL_LIMITS = {
    "provider": "cloudflare-named",
    "sse": True,
    "maxInFlightRequests": None,
    "stableHostname": True,
    "uptimeGuarantee": None,
    "documented": QUICK_TUNNEL_DOC,
}
NGROK_LIMITS = {
    "provider": "ngrok",
    "sse": True,
    "maxInFlightRequests": None,
    "stableHostname": None,
    "uptimeGuarantee": None,
    "documented": "https://ngrok.com/docs/agent/api",
}
NONE_LIMITS = {
    "provider": "none",
    "sse": None,
    "maxInFlightRequests": None,
    "stableHostname": None,
    "uptimeGuarantee": None,
    "documented": None,
}
EXTERNAL_LIMITS = {
    "provider": "external",
    "sse": None,
    "maxInFlightRequests": None,
    "stableHostname": None,
    "uptimeGuarantee": None,
    "documented": None,
}

QUICK_TUNNEL_WARNING = (
    "Cloudflare Quick Tunnel limits: no Server-Sent Events, 200 in-flight requests, "
    "no uptime guarantee, and a new hostname on every restart. MCP SSE streams, "
    "/api/events, chat live updates and any long-lived stream will stall on this URL. "
    "Use a named tunnel (--tunnel-token plus --tunnel-name) for anything a remote "
    "agent depends on."
)


def _env_flag(name: str, default: bool = True) -> bool:
    raw = (os.environ.get(name) or "").strip().lower()
    if not raw:
        return default
    return raw not in ("0", "false", "no", "off")


def _env_grace_period(default: str = DEFAULT_GRACE_PERIOD) -> str:
    raw = (os.environ.get(GRACE_PERIOD_ENV) or "").strip()
    return raw if GRACE_PERIOD_RE.match(raw) else default


def _env_edge_ip_version():
    raw = (os.environ.get(EDGE_IP_VERSION_ENV) or "").strip().lower()
    return raw if raw in ("4", "6", "auto") else None


def _port_available(port: int) -> bool:
    """True when this machine can bind `port` on loopback right now."""
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        probe.bind(("127.0.0.1", int(port)))
        return True
    except OSError:
        return False
    finally:
        probe.close()


def _local_json(url: str, timeout: float = METRICS_TIMEOUT):
    """GET JSON from a loopback metrics route. Never raises, never logs a secret.

    `/ready` answers 503 while the connector is unconnected, and that body still
    carries `readyConnections: 0`, so an HTTP error is a valid answer here.
    """
    def parse(raw):
        try:
            value = json.loads(raw.decode("utf-8", "replace"))
        except (ValueError, AttributeError):
            return None
        return value if isinstance(value, dict) else None

    try:
        with urllib.request.urlopen(
            urllib.request.Request(url, headers={"Accept": "application/json"}),
            timeout=timeout,
        ) as response:
            return parse(response.read())
    except urllib.error.HTTPError as exc:
        try:
            return parse(exc.read())
        except OSError:
            return None
    except Exception:  # noqa: BLE001 - a metrics route is optional infrastructure
        return None


def _env_float(name: str, default: float, low: float, high: float) -> float:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    return min(high, max(low, value))


def _env_health_interval(default: float = 20.0) -> float:
    raw = (os.environ.get(HEALTH_INTERVAL_ENV) or "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    return min(600.0, max(2.0, value))


class TunnelManager:
    """Starts, watches, restarts and reports a public tunnel for the local bridge."""

    def __init__(
        self,
        port: int = 8077,
        binary: str = None,
        flavor: str = "auto",
        protocol: str = None,
        named_token: str = None,
        name: str = None,
        public_url: str = None,
        health_interval: float = None,
        health_failures_before_restart: int = 4,
        max_backoff: float = 30.0,
        state_dir=None,
        auto_start: bool = False,
        probe_on_connect: bool = True,
    ):
        self.port = int(port)
        self.local_url = f"http://127.0.0.1:{self.port}"
        self.requested_flavor = (flavor or "auto").lower()
        raw_proto = (protocol or os.environ.get("BRIDGE_TUNNEL_PROTOCOL") or "auto").strip().lower()
        self.requested_protocol = raw_proto if raw_proto in VALID_PROTOCOLS else "auto"
        self._fallback_protocol = None
        self.active_protocol = None
        self.binary_arg = binary
        self.named_token = named_token or os.environ.get("TUNNEL_TOKEN") or None
        self.name = name or os.environ.get("BRIDGE_TUNNEL_NAME") or None
        self.named_public_url = normalize_public_hostname(self.name) if self.named_token else None
        self.user_public_url = (public_url or os.environ.get("BRIDGE_PUBLIC_URL") or "").strip().rstrip("/") or None
        self.health_interval = float(health_interval) if health_interval is not None else _env_health_interval()
        self.startup_timeout = _env_float(STARTUP_TIMEOUT_ENV, DEFAULT_STARTUP_TIMEOUT, 0.1, 600.0)
        self.startup_url_timeout = _env_float(STARTUP_URL_TIMEOUT_ENV, DEFAULT_STARTUP_URL_TIMEOUT, 1.0, 900.0)
        self.health_failures_before_restart = int(health_failures_before_restart)
        self.max_backoff = float(max_backoff)
        self.probe_on_connect = (
            bool(probe_on_connect)
            and (os.environ.get(PROBE_ON_CONNECT_ENV, "1").strip().lower() not in ("0", "false", "no"))
        )
        self.state_path = (Path(state_dir) if state_dir else DEFAULT_STATE_DIR) / "tunnel.json"
        self._latency_samples = deque(maxlen=LATENCY_WINDOW)
        self.url_history = []
        self.lock = threading.RLock()
        self.stop_event = threading.Event()
        self._thread = None
        self._proc = None
        self.flavor = None
        self.binary = None
        # Structured child telemetry (`--metrics`). Pinned per child, so a stale
        # port from a superseded process can never be read as the current one.
        self.metrics_enabled = _env_flag(METRICS_ENV, True)
        self.metrics_port = None
        self.metrics = {
            "enabled": self.metrics_enabled,
            "endpoint": None,
            "ready": None,
            "readyConnections": None,
            "connectorId": None,
            "lastPoll": None,
            "polls": 0,
            "failures": 0,
            "source": "stdout",
        }
        self._last_metrics_poll = 0.0
        # cloudflared's default graceful-shutdown window is 30 s, which made every
        # restart wait out the supervisor's 5 s terminate window. 5 s drains normal
        # in-flight work and keeps a restart responsive; override if you need more.
        self.grace_period = _env_grace_period()
        # cloudflared >= 2026.5 resolves the edge over IPv6 first by default; an
        # IPv4-only egress network stalls there. Pin it when that is your network.
        self.edge_ip_version = _env_edge_ip_version()
        # `start()` is called both by `--tunnel` and by an explicit operator action.
        # Telling "nobody asked for a tunnel" apart from "asked, but it could not
        # start" is what makes a no-op explainable instead of silent.
        self.requested = False
        self.state = "stopped"
        self.public_url = self.user_public_url
        # Managed provider output is not a public endpoint yet. Candidates stay
        # private until their public health route returns this bridge's exact version.
        self.candidate_url = None
        self._candidate_proc = None
        self._active_proc = None
        self._candidate_generation = 0
        self._last_candidate_probe = 0.0
        self.last_known_url = None
        self.last_error = None
        self.last_error_code = None
        self._rate_limited = False
        self._next_retry_at = None
        self._cooldown_until = None
        self.started_at = None
        self.online_at = None
        self.restarts = 0
        self.url_changes = 0
        self.url_changed_at = None
        self.proc_pid = None
        self.edge_connections = 0
        self.edge_locations = set()
        self._saw_quic_failure = False
        self.health = {
            "lastProbe": None,
            "ok": None,
            "detail": None,
            "latencyMs": None,
            "failures": 0,
            "consecutiveFailures": 0,
            "bridgeVersion": None,
            "probes": 0,
            "lastOkAt": None,
            "versionMatch": None,
            "latency": self._latency_stats(),
        }
        self.log_tail = deque(maxlen=80)
        self.last_output_at = None
        self._last_health = 0.0
        self._load_last_url()
        if auto_start:
            self.requested = True
            self.start()

    # -- persistence of last known URL ---------------------------------------

    def _load_last_url(self):
        try:
            raw = json.loads(self.state_path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                return
            # Older releases persisted a scraped hostname as soon as it appeared
            # in process output. Do not re-expose that unverifiable legacy state.
            if (
                raw.get("urlVerification") != VERIFIED_URL_SCHEMA
                or raw.get("verifiedBridgeVersion") != TUNNEL_VERSION
            ):
                return
            saved = (raw.get("lastKnownUrl") or raw.get("publicUrl") or "").strip().rstrip("/")
            if saved and ANY_URL_RE.fullmatch(saved):
                self.last_known_url = saved
            history = raw.get("urlHistory")
            if isinstance(history, list):
                cleaned = []
                for entry in history:
                    if not isinstance(entry, dict):
                        continue
                    url = str(entry.get("url") or "").strip().rstrip("/")
                    if not url or not ANY_URL_RE.fullmatch(url):
                        continue
                    first_seen = entry.get("firstSeen")
                    last_seen = entry.get("lastSeen")
                    try:
                        first_seen = float(first_seen) if first_seen is not None else None
                        last_seen = float(last_seen) if last_seen is not None else None
                        count = max(1, int(entry.get("count") or 1))
                    except (TypeError, ValueError):
                        continue
                    cleaned.append({"url": url, "firstSeen": first_seen, "lastSeen": last_seen, "count": count})
                self.url_history = cleaned[-URL_HISTORY_LIMIT:]
        except (OSError, ValueError):
            pass

    def _persist_url(self):
        if not self.public_url:
            return
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            self.state_path.write_text(
                json.dumps({
                    "lastKnownUrl": self.public_url,
                    "saved": _now(),
                    "version": TUNNEL_VERSION,
                    "urlVerification": VERIFIED_URL_SCHEMA,
                    "verifiedBridgeVersion": TUNNEL_VERSION,
                    "urlHistory": self.url_history,
                }),
                encoding="utf-8",
            )
        except OSError:
            pass

    # -- command construction ------------------------------------------------

    def _effective_protocol(self) -> str:
        if self.requested_protocol in ("http2", "quic"):
            return self.requested_protocol
        if self._fallback_protocol:
            return self._fallback_protocol
        return "auto"

    def _claim_metrics_port(self):
        """Reserve the loopback port this child will serve `/ready` and `/quicktunnel` on.

        Preference order: the documented cloudflared range, then an ephemeral
        port. The socket is closed immediately, so this is a best-effort probe
        rather than a lock; a collision only costs the metrics channel (the
        supervisor keeps working from stdout, and a candidate URL still has to
        pass public health verification).
        """
        if not self.metrics_enabled or self.flavor != "cloudflared":
            return None
        for port in METRICS_PORT_RANGE:
            if _port_available(port):
                return port
        probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            probe.bind(("127.0.0.1", 0))
            return probe.getsockname()[1]
        except OSError:
            return None
        finally:
            probe.close()

    def _child_args(self) -> list:
        """Flags that stay the same for quick and named cloudflared connectors."""
        args = []
        if self.metrics_enabled and self.flavor == "cloudflared":
            if self.metrics_port is None:
                self.metrics_port = self._claim_metrics_port()
            if self.metrics_port:
                args += ["--metrics", f"127.0.0.1:{self.metrics_port}"]
        if self.flavor == "cloudflared" and self.grace_period:
            args += ["--grace-period", self.grace_period]
        if self.flavor == "cloudflared" and self.edge_ip_version:
            args += ["--edge-ip-version", self.edge_ip_version]
        return args

    def _command(self) -> list:
        if not self.binary:
            raise RuntimeError("No tunnel binary available")
        if self.flavor == "cloudflared":
            proto = self._effective_protocol()
            proto_args = ["--protocol", proto] if proto in ("http2", "quic") else []
            extra = self._child_args()
            if self.named_token:
                # Named tunnel: the ingress/hostname config lives in Cloudflare;
                # `--url` is only valid for quick tunnels.
                ok, reason = validate_named_token(self.named_token)
                if not ok:
                    raise RuntimeError(f"Invalid Cloudflare tunnel token: {reason}")
                return [
                    self.binary, "tunnel", "--no-autoupdate", *proto_args, *extra,
                    "run", "--token", self.named_token,
                ]
            return [
                self.binary, "tunnel", "--url", self.local_url,
                "--no-autoupdate", *proto_args, *extra,
            ]
        if self.flavor == "ngrok":
            return [self.binary, "http", str(self.port), "--log", "stdout", "--log-format", "logfmt"]
        raise RuntimeError(f"Unsupported tunnel flavor: {self.flavor}")

    def _detect(self):
        """Resolve (flavor, binary) so the two always name the same provider.

        An explicit `--tunnel-flavor` used to keep its label while `binary` fell
        back to whatever else was installed: `--tunnel-flavor ngrok` on a machine
        with only cloudflared produced the *flavor* ngrok and the *binary*
        cloudflared.exe, so the supervisor ran `cloudflared.exe http 8077 --log
        stdout`, the child died, and the console blamed ngrok for a command it
        never ran. A requested flavor now means that binary or nothing.
        """
        requested = self.requested_flavor if self.requested_flavor in ("cloudflared", "ngrok") else None
        if self.binary_arg:
            # An explicit path wins over PATH: it is what will actually execute.
            # Its flavor comes from the file name when that name names a provider
            # (so `--tunnel-flavor ngrok --tunnel-binary ...\cloudflared.exe` cannot
            # run cloudflared with ngrok's arguments); a renamed wrapper keeps the
            # flavour that was asked for, which is how tests and pinned builds work.
            flavor, path = find_tunnel_binary(self.binary_arg)
            name = Path(str(self.binary_arg)).name.lower()
            if requested and not ("cloudflared" in name or "ngrok" in name):
                flavor = requested
        elif requested:
            path = shutil.which(requested)
            flavor = requested if path else None
        else:
            flavor, path = find_tunnel_binary(None)
        with self.lock:
            self.flavor = flavor
            self.binary = path
        return bool(path)

    def _missing_binary_reason(self) -> str:
        """Say which provider is missing, and what else this machine already has."""
        requested = self.requested_flavor if self.requested_flavor in ("cloudflared", "ngrok") else None
        if not requested:
            return (
                "No tunnel binary found on PATH. Install cloudflared or ngrok, "
                "or pass BRIDGE_PUBLIC_URL for a tunnel you run yourself."
            )
        # Keep the label so the install hints and capability report describe the
        # provider that was actually asked for.
        with self.lock:
            self.flavor = requested
        other_flavor, other_path = find_tunnel_binary(None)
        if other_flavor and other_flavor != requested and other_path:
            return (
                f"Tunnel provider '{requested}' is not on PATH, so no public URL can appear. "
                f"{other_flavor} is installed at {other_path}: drop --tunnel-flavor {requested} "
                f"to use it, or install {requested} and open a NEW terminal (a winget install "
                "only updates PATH for new windows)."
            )
        return (
            f"Tunnel provider '{requested}' is not on PATH. Install it and open a NEW terminal "
            "(a winget install only updates PATH for new windows), or pass BRIDGE_PUBLIC_URL "
            "for a tunnel you run yourself."
        )

    def available(self) -> bool:
        return self.binary is not None or shutil.which(self.binary_arg or "") is not None

    # -- lifecycle -----------------------------------------------------------

    def start(self, protocol: str = None) -> dict:
        self.requested = True
        with self.lock:
            if protocol and protocol.lower() in VALID_PROTOCOLS:
                self.requested_protocol = protocol.lower()
                if self.requested_protocol != "auto":
                    self._fallback_protocol = None
            if self.user_public_url:
                self.state = "online"
                self.public_url = self.user_public_url
                self.online_at = self.online_at or _now()
                self.last_error = None
                self.last_error_code = None
                self._rate_limited = False
                self._next_retry_at = None
                self._cooldown_until = None
                return self.status()
            if self._thread and self._thread.is_alive():
                return self.status()
            if self.named_token and (self.requested_flavor in ("auto", "cloudflared")):
                ok, reason = validate_named_token(self.named_token)
                if not ok:
                    self.state = "error"
                    self.last_error = (
                        f"Invalid Cloudflare tunnel token: {reason}. "
                        "Run `cloudflared tunnel token <name>` (or copy it from Zero Trust > Networks > Tunnels) "
                        "and pass the value with --tunnel-token; the bridge will not start a named tunnel without it."
                    )
                    self._append_log_unlocked("[supervisor] " + self.last_error)
                    return self.status()
            if not self._detect():
                self.state = "unavailable"
                self.last_error = self._missing_binary_reason()
                self._append_log_unlocked("[supervisor] " + self.last_error)
                return self.status()
            self.stop_event.clear()
            now = _now()
            cooldown_until = self._cooldown_until if self._cooldown_until and self._cooldown_until > now else None
            if not cooldown_until:
                self._cooldown_until = None
            self.last_error = RATE_LIMIT_MESSAGE if cooldown_until else None
            self.last_error_code = "rate_limited" if cooldown_until else None
            self._rate_limited = False
            self._next_retry_at = cooldown_until
            self.edge_connections = 0
            self.edge_locations.clear()
            self._saw_quic_failure = False
            self.state = "reconnecting" if cooldown_until else "starting"
            self.started_at = self.started_at or now
            self._thread = threading.Thread(target=self._supervise, name="tunnel-supervisor", daemon=True)
            self._thread.start()
            return self.status()

    def stop(self) -> dict:
        self.stop_event.set()
        with self.lock:
            proc = self._proc
        if proc and proc.poll() is None:
            try:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
            except OSError:
                pass
        thread = self._thread
        if thread and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=6)
        with self.lock:
            self._thread = None
            self._proc = None
            self.proc_pid = None
            self.edge_connections = 0
            self.active_protocol = None
            self.metrics_port = None
            self.metrics.update({
                "endpoint": None, "ready": None, "readyConnections": None,
                "connectorId": None, "source": "stdout",
            })
            self._next_retry_at = None
            if self._cooldown_until and self._cooldown_until <= _now():
                self._cooldown_until = None
            self.state = "stopped"
            if not self.user_public_url:
                if self.public_url:
                    self.last_known_url = self.public_url
                self.public_url = None
                self.candidate_url = None
                self._candidate_proc = None
                self._active_proc = None
                self._candidate_generation += 1
                self.online_at = None
        return self.status()

    def restart(self, protocol: str = None) -> dict:
        self.stop()
        with self.lock:
            self.restarts += 1
        time.sleep(0.4)
        return self.start(protocol=protocol)

    # -- supervision ---------------------------------------------------------

    def _supervise(self):
        backoff = 1.0
        with self.lock:
            cooldown_until = self._cooldown_until
        if cooldown_until and cooldown_until > _now():
            with self.lock:
                self.state = "reconnecting"
                self._next_retry_at = cooldown_until
                self.last_error_code = "rate_limited"
                self.last_error = RATE_LIMIT_MESSAGE
                self._append_log_unlocked(
                    f"[supervisor] honoring Cloudflare 429 cooldown; next attempt in about "
                    f"{max(1, round(cooldown_until - _now()))} s"
                )
            if self.stop_event.wait(max(0.0, cooldown_until - _now())):
                with self.lock:
                    self.state = "stopped"
                return
            with self.lock:
                self._cooldown_until = None
                self._next_retry_at = None
                self.last_error = None
                self.last_error_code = None
        elif cooldown_until:
            with self.lock:
                self._cooldown_until = None
        while not self.stop_event.is_set():
            # A new child means a new metrics port and a new connector: anything
            # remembered about the previous one would be a wrong answer.
            with self.lock:
                self.metrics_port = None
                self._last_metrics_poll = 0.0
                self.metrics.update({
                    "endpoint": None, "ready": None, "readyConnections": None,
                    "connectorId": None, "source": "stdout",
                })
            try:
                cmd = self._command()
            except RuntimeError as exc:
                with self.lock:
                    self.state = "error"
                    self.last_error = str(exc)
                return
            with self.lock:
                self.state = "starting"
                self.edge_connections = 0
                self._saw_quic_failure = False
                eff_proto = self._effective_protocol()
                self.active_protocol = eff_proto if eff_proto != "auto" else None
                preview = [a for i, a in enumerate(cmd) if i == 0 or cmd[i - 1] != "--token"]
                self._append_log_unlocked(f"$ {' '.join(preview[:6])}{' …' if len(preview) > 6 else ''}")
            try:
                proc = subprocess.Popen(
                    cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    bufsize=1,
                    start_new_session=(os.name != "nt"),
                )
            except (OSError, ValueError) as exc:
                with self.lock:
                    self.state = "error"
                    self.last_error = f"Failed to launch {self.flavor}: {exc}"
                    self._append_log_unlocked(self.last_error)
                if self.stop_event.wait(self._jittered_backoff(backoff)):
                    break
                backoff = min(self.max_backoff, backoff * 2)
                continue
            proc_started = _now()
            with self.lock:
                self._proc = proc
                self.proc_pid = proc.pid
                self.last_output_at = proc_started
                self._rate_limited = False
                self.last_error = None
                self.last_error_code = None
                self._next_retry_at = None
                self._cooldown_until = None
            reader = threading.Thread(target=self._read_output, args=(proc,), daemon=True)
            reader.start()
            stalled = False
            while not self.stop_event.is_set() and proc.poll() is None:
                if self.stop_event.wait(timeout=1.0):
                    break
                self._poll_child_metrics(proc)
                self._maybe_probe()
                now = _now()
                with self.lock:
                    waiting = self.state in ("starting", "reconnecting")
                    no_endpoint = not self.public_url and not self.candidate_url
                    last_output = self.last_output_at or proc_started
                if waiting and no_endpoint:
                    # cloudflared can sit silently on "Requesting new quick
                    # Tunnel..." when the edge/provisioning request never
                    # answers. Waiting forever is worse than one clean retry:
                    # kill the stalled child, fall back from QUIC to HTTP/2 when
                    # the operator asked for auto, and let the normal supervisor
                    # backoff reconnect.
                    if now - last_output >= self.startup_timeout:
                        stalled = True
                        break
                    if now - proc_started >= self.startup_url_timeout:
                        stalled = True
                        break
            if stalled:
                with self.lock:
                    self.last_error_code = "startup_stalled"
                    self.last_error = (
                        "Cloudflare quick-tunnel provisioning did not produce a "
                        "usable URL in time. The supervisor is restarting it; "
                        "for a stable endpoint, use a named tunnel."
                    )
                    self._append_log_unlocked(
                        "[supervisor] tunnel startup stalled; restarting the child"
                    )
                    if (
                        self.flavor == "cloudflared"
                        and self.requested_protocol == "auto"
                        and self._fallback_protocol is None
                    ):
                        self._fallback_protocol = "http2"
                        self._append_log_unlocked(
                            "[supervisor] startup stalled; falling back to --protocol http2"
                        )
                try:
                    proc.terminate()
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait(timeout=5)
                except OSError:
                    pass
            # Let the current child's final output reach logTail before clearing
            # its identity. Exited output is diagnostic only: `_set_candidate`
            # still rejects it and therefore cannot publish a dead URL.
            reader.join(timeout=2)
            if self.stop_event.is_set():
                break
            code = proc.poll()
            with self.lock:
                rate_limited = self._rate_limited
                if rate_limited:
                    retry_delay, backoff = self._rate_limit_backoff(backoff)
                else:
                    retry_delay = self._jittered_backoff(backoff)
                    backoff = min(self.max_backoff, backoff * 2)
                self._next_retry_at = _now() + retry_delay
                if rate_limited:
                    self._cooldown_until = self._next_retry_at
                self._proc = None
                self.proc_pid = None
                self.edge_connections = 0
                self.metrics_port = None
                self.metrics.update({"endpoint": None, "ready": None,
                                     "readyConnections": None, "source": "stdout"})
                if (
                    self.flavor == "cloudflared"
                    and self.requested_protocol == "auto"
                    and self._fallback_protocol is None
                    and self._saw_quic_failure
                    and self.state != "online"
                ):
                    self._fallback_protocol = "http2"
                    self._append_log_unlocked(
                        "[supervisor] QUIC UDP edge connection failed; falling back to --protocol http2"
                    )
                suffix = f"; retrying in about {round(retry_delay)} s" if rate_limited else ""
                self._append_log_unlocked(
                    f"[supervisor] {self.flavor} exited with code {code}; reconnecting{suffix}…"
                )
                self.state = "reconnecting"
                self.restarts += 1
                self.health["ok"] = False
                self.health["consecutiveFailures"] = 0
                if not self.user_public_url:
                    if self.public_url:
                        self.last_known_url = self.public_url
                    self.public_url = None
                    self.candidate_url = None
                    self._candidate_proc = None
                    self._active_proc = None
                    self._candidate_generation += 1
                    self.online_at = None
            if self.stop_event.wait(retry_delay):
                break
        with self.lock:
            if self.state not in ("stopped",):
                self.state = "stopped"

    def _read_output(self, proc):
        stream = proc.stdout
        if not stream:
            return
        for raw_line in iter(stream.readline, ""):
            line = (raw_line or "").rstrip()
            if not line:
                continue
            candidate_url = None
            with self.lock:
                # A reader for a superseded child must not mutate the replacement.
                # Output from the current child remains useful after exit (for
                # example, a final HTTP 429), but its URLs cannot become candidates.
                if self._proc is not proc or self.stop_event.is_set():
                    continue
                process_is_live = proc.poll() is None
                log_line = line if self.user_public_url else self._redact_unverified_urls_unlocked(line)
                self._append_log_unlocked(log_line)
                self.last_output_at = _now()
                if CF_RATE_LIMIT_RE.search(line):
                    self._rate_limited = True
                    self.last_error_code = "rate_limited"
                    self.last_error = RATE_LIMIT_MESSAGE
                loc_match = CF_LOCATION_RE.search(line)
                if loc_match:
                    self.edge_locations.add(loc_match.group(1).lower())
                proto_match = CF_PROTOCOL_RE.search(line)
                if proto_match:
                    self.active_protocol = proto_match.group(1).lower()
                if CF_QUIC_ERROR_RE.search(line):
                    self._saw_quic_failure = True
                if process_is_live and CF_CONN_REGISTERED_RE.search(line):
                    self.edge_connections += 1
                    if self.named_token and self.state in ("starting", "reconnecting"):
                        if self.named_public_url:
                            candidate_url = self.named_public_url
                        else:
                            self.state = "online"
                            self.online_at = self.online_at or _now()
                            self.last_error = None
                            self.last_error_code = None
                            self._next_retry_at = None
                            self._cooldown_until = None
                if self.flavor == "ngrok":
                    match = NGROK_URL_RE.search(line) or CLOUDFLARE_URL_RE.search(line)
                else:
                    match = CLOUDFLARE_URL_RE.search(line) or NGROK_URL_RE.search(line)
                if match and process_is_live:
                    candidate_url = match.group(0)
            if candidate_url:
                self._set_url(candidate_url, source_proc=proc)
        try:
            stream.close()
        except OSError:
            pass

    def _redact_unverified_urls_unlocked(self, line: str) -> str:
        """Keep raw provider hostnames out of `logTail` until they pass health."""
        unverified_hosts = []

        def redact(match):
            url = match.group(0).rstrip("/")
            if url == self.public_url:
                return url
            host = url.split("://", 1)[-1].split("/", 1)[0]
            if host:
                unverified_hosts.append(host)
            return "[unverified tunnel URL]"

        redacted = ANY_URL_RE.sub(redact, line)
        for host in unverified_hosts:
            bare_host = host.split(":", 1)[0]
            if bare_host:
                redacted = re.sub(re.escape(bare_host), "[unverified tunnel host]",
                                  redacted, flags=re.I)
        return redacted

    def _append_log_unlocked(self, line: str):
        tok = self.named_token
        if tok and tok in line:
            line = line.replace(tok, "[redacted-token]")
        self.log_tail.append(line[:400])

    def _latency_stats(self):
        samples = sorted(self._latency_samples)
        n = len(samples)
        if not n:
            return {"samples": 0, "minMs": None, "avgMs": None, "p50Ms": None, "p95Ms": None, "maxMs": None}
        def pct(frac: float) -> float:
            # Nearest-rank percentile, rounded to 0.1 ms.
            idx = min(n - 1, max(0, math.ceil(frac * n) - 1))
            return round(samples[idx], 1)
        return {
            "samples": n,
            "minMs": round(samples[0], 1),
            "avgMs": round(sum(samples) / n, 1),
            "p50Ms": pct(0.50),
            "p95Ms": pct(0.95),
            "maxMs": round(samples[-1], 1),
        }

    def _record_latency_unlocked(self, latency_ms: float):
        self._latency_samples.append(float(latency_ms))
        self.health["latency"] = self._latency_stats()

    def _jittered_backoff(self, backoff: float, max_backoff: float = None) -> float:
        # ±25% decorrelation so a fleet of bridges does not reconnect in lockstep.
        cap = self.max_backoff if max_backoff is None else max_backoff
        return min(cap, backoff * (0.75 + random.random() * 0.5))

    def _rate_limit_backoff(self, backoff: float) -> tuple:
        """Return this retry's delay and the next rate-limit backoff value."""
        retry_base = min(RATE_LIMIT_MAX_BACKOFF, max(RATE_LIMIT_INITIAL_BACKOFF, backoff))
        retry_delay = self._jittered_backoff(
            retry_base, max(self.max_backoff, RATE_LIMIT_MAX_BACKOFF)
        )
        return retry_delay, min(RATE_LIMIT_MAX_BACKOFF, retry_base * 2)

    def _set_url_unlocked(self, url: str) -> bool:
        """Promote a candidate after an exact, successful public health check."""
        url = url.rstrip("/")
        if self.candidate_url != url:
            return False
        previous = self.last_known_url
        self.public_url = url
        self.candidate_url = None
        self._active_proc = self._candidate_proc
        self._candidate_proc = None
        self._candidate_generation += 1
        self.last_known_url = url
        self.url_changed_at = _now()
        self._record_url_unlocked(url)
        self.state = "online"
        self.online_at = _now()
        self.last_error = None
        self.last_error_code = None
        self._rate_limited = False
        self._next_retry_at = None
        self._cooldown_until = None
        self.health["ok"] = True
        self.health["detail"] = f"HTTP 200 (v{TUNNEL_VERSION})"
        self.health["bridgeVersion"] = TUNNEL_VERSION
        self.health["versionMatch"] = True
        self.health["failures"] = 0
        self.health["consecutiveFailures"] = 0
        if previous and previous != url:
            self.url_changes += 1
        return True

    def _record_url_unlocked(self, url: str):
        now = _now()
        for entry in self.url_history:
            if entry["url"] == url:
                entry["lastSeen"] = now
                entry["count"] = int(entry.get("count") or 1) + 1
                return
        self.url_history.append({"url": url, "firstSeen": now, "lastSeen": now, "count": 1})
        if len(self.url_history) > URL_HISTORY_LIMIT:
            self.url_history = self.url_history[-URL_HISTORY_LIMIT:]

    def _set_candidate_unlocked(self, url: str, source_proc=None) -> bool:
        """Remember a scraped hostname privately; never expose or persist it here."""
        url = str(url or "").strip().rstrip("/")
        if self.user_public_url or not url or self.stop_event.is_set():
            return False
        if source_proc is not None and (self._proc is not source_proc or source_proc.poll() is not None):
            return False
        if self.public_url == url and self._active_proc is source_proc and self.state == "online":
            return False
        if self.candidate_url == url and self._candidate_proc is source_proc:
            return False
        if self.public_url:
            self.last_known_url = self.public_url
        self.public_url = None
        self._active_proc = None
        self.online_at = None
        self.candidate_url = url
        self._candidate_proc = source_proc
        self._candidate_generation += 1
        self._last_candidate_probe = 0.0
        self.state = "starting"
        self.last_error = (
            f"Tunnel URL detected; withholding it until public /api/health confirms bridge v{TUNNEL_VERSION}."
        )
        self.health["ok"] = None
        self.health["detail"] = "Awaiting public bridge version verification"
        self.health["bridgeVersion"] = None
        self.health["versionMatch"] = None
        self.health["failures"] = 0
        self.health["consecutiveFailures"] = 0
        return True

    def _set_url(self, url: str, source_proc=None):
        """Treat a discovered managed URL as a candidate and start verification."""
        with self.lock:
            updated = self._set_candidate_unlocked(url, source_proc=source_proc)
        if updated:
            # Readiness verification is mandatory even when the optional
            # probe-on-connect setting is disabled for post-verification checks.
            threading.Thread(target=self._probe_once, name="tunnel-readiness-probe", daemon=True).start()
        return updated

    def _poll_child_metrics(self, proc=None):
        """Read the child's own `/ready` and `/quicktunnel` routes, when it has them.

        This is the structured counterpart to `_read_output`: `readyConnections`
        replaces counting `Registered tunnel connection` lines, and `hostname`
        replaces scraping the printed URL. Both remain optional. A quick-tunnel
        hostname discovered here is still only a *candidate*, so it cannot skip
        the public `/api/health` verification that the stdout path also requires.
        """
        if self.flavor != "cloudflared" or not self.metrics_enabled:
            return None
        with self.lock:
            port = self.metrics_port
            if not port or self._proc is not proc or proc.poll() is not None:
                return None
            now = _now()
            if now - self._last_metrics_poll < METRICS_POLL_INTERVAL:
                return None
            self._last_metrics_poll = now
        ready = _local_json(f"http://127.0.0.1:{port}/ready")
        quick = None
        if not self.named_token:
            quick = _local_json(f"http://127.0.0.1:{port}/quicktunnel")
        if ready is None and quick is None:
            with self.lock:
                if self.metrics_port == port:
                    self.metrics["failures"] = int(self.metrics.get("failures") or 0) + 1
                    self.metrics["lastPoll"] = _now()
            return None
        hostname = None
        connections = None
        with self.lock:
            if self.metrics_port != port:
                return None
            self.metrics["polls"] = int(self.metrics.get("polls") or 0) + 1
            self.metrics["lastPoll"] = _now()
            self.metrics["failures"] = 0
            if ready is not None:
                raw_connections = ready.get("readyConnections")
                if isinstance(raw_connections, (int, float)) and not isinstance(raw_connections, bool):
                    connections = max(0, int(raw_connections))
                connector = ready.get("connectorId")
                if isinstance(connector, str) and connector:
                    self.metrics["connectorId"] = connector[:64]
                status_code = ready.get("status")
                self.metrics["ready"] = (
                    connections > 0 if connections is not None
                    else (status_code == 200 if isinstance(status_code, int) else None)
                )
                if connections is not None:
                    self.metrics["readyConnections"] = connections
                    self.metrics["source"] = "metrics"
                    # The log line was a proxy for "the edge accepted us"; this is
                    # the same fact from the process itself.
                    self.edge_connections = connections
                # A named connector never prints a hostname, so readiness is the
                # only thing that can move it from "starting" to "online".
                if (
                    self.named_token
                    and connections
                    and self.state in ("starting", "reconnecting")
                ):
                    self.state = "online"
                    self.online_at = self.online_at or _now()
                    self.last_error = None
                    self.last_error_code = None
                    self._next_retry_at = None
                    self._cooldown_until = None
            if isinstance(quick, dict):
                raw_host = quick.get("hostname")
                if isinstance(raw_host, str) and raw_host.strip():
                    hostname = raw_host.strip()
            if hostname:
                self.metrics["quickHostnameAssigned"] = True
        if hostname:
            url = normalize_public_hostname(hostname)
            if url:
                self._set_url(url, source_proc=proc)
        return None

    def _maybe_probe(self):
        now = _now()
        schedule_probe = False
        proc_to_terminate = None
        with self.lock:
            if self.user_public_url:
                # Keep the explicitly configured, externally managed URL path as-is.
                if now - self._last_health < self.health_interval:
                    return
                self._last_health = now
                schedule_probe = True
            elif self.candidate_url:
                if now - self._last_candidate_probe < CANDIDATE_PROBE_INTERVAL:
                    return
                self._last_candidate_probe = now
                schedule_probe = True
            elif self.public_url:
                if now - self._last_health < self.health_interval:
                    return
                self._last_health = now
                schedule_probe = True
            else:
                self._last_health = now
                if self.state == "online" and self.named_token:
                    return
                if (
                    self.flavor == "cloudflared"
                    and self.requested_protocol == "auto"
                    and self._fallback_protocol is None
                    and self._saw_quic_failure
                    and self.started_at
                    and now - self.started_at > 15
                    and self.state == "starting"
                ):
                    self._fallback_protocol = "http2"
                    self._append_log_unlocked(
                        "[supervisor] QUIC UDP stalled for >15s; restarting with --protocol http2"
                    )
                    proc_to_terminate = self._proc
                elif self.last_output_at and now - self.last_output_at > 45 and self.state == "starting":
                    self.last_error = "Tunnel process started but has not published a URL yet."
        if proc_to_terminate and proc_to_terminate.poll() is None:
            try:
                proc_to_terminate.terminate()
            except OSError:
                pass
        if schedule_probe:
            threading.Thread(target=self._probe_once, name="tunnel-health", daemon=True).start()

    def _probe_once(self) -> dict:
        self._last_health = _now()
        with self.lock:
            external = bool(self.user_public_url)
            is_candidate = bool(not external and self.candidate_url)
            target = self.candidate_url if is_candidate else self.public_url
            candidate_generation = self._candidate_generation
            source_proc = self._candidate_proc if is_candidate else self._active_proc
            if is_candidate:
                self._last_candidate_probe = _now()
            if not target:
                return {"ok": None, "detail": "no publicUrl to probe"}
            if not external and (
                self.stop_event.is_set()
                or (source_proc is not None and
                    (self._proc is not source_proc or source_proc.poll() is not None))
            ):
                return dict(self.health)
        url = f"{target}/api/health"
        started = time.monotonic()
        ok = False
        detail = None
        bridge_version = None
        try:
            req = urllib.request.Request(
                url,
                headers={
                    "User-Agent": f"arena-tunnel/{TUNNEL_VERSION}",
                    "Accept": "application/json",
                },
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                raw = resp.read().decode("utf-8", "replace")
                response_url = url
                if not external:
                    geturl = getattr(resp, "geturl", None)
                    if callable(geturl):
                        response_url = geturl() or url
                if resp.status == 200:
                    if not external and response_url.rstrip("/") != url.rstrip("/"):
                        ok = False
                        detail = "HTTP 200 (redirected health route rejected)"
                    else:
                        try:
                            payload = json.loads(raw)
                            bridge_ok = isinstance(payload, dict) and payload.get("ok") is True
                            bridge_version = payload.get("version") if isinstance(payload, dict) else None
                            if external:
                                # Compatibility: `--public-url` remains a report-only,
                                # externally managed endpoint with its existing health rules.
                                ok = bridge_ok
                                detail = f"HTTP 200 (v{bridge_version})" if ok and bridge_version else (
                                    "HTTP 200" if ok else "HTTP 200 (unexpected non-bridge payload)"
                                )
                            elif not bridge_ok:
                                ok = False
                                detail = "HTTP 200 (unexpected non-bridge payload)"
                            elif not isinstance(bridge_version, str):
                                ok = False
                                detail = "HTTP 200 (bridge version missing or invalid)"
                            elif bridge_version != TUNNEL_VERSION:
                                ok = False
                                detail = "HTTP 200 (bridge version mismatch)"
                            else:
                                ok = True
                                detail = f"HTTP 200 (v{bridge_version})"
                        except ValueError:
                            ok = False
                            detail = "HTTP 200 (invalid JSON from tunnel origin)"
                else:
                    ok = False
                    detail = f"HTTP {resp.status}"
        except urllib.error.HTTPError as exc:
            ok = False
            detail = f"HTTP {exc.code}"
        except Exception as exc:  # noqa: BLE001 - network errors are all non-fatal
            detail = str(exc)[:200]
            if not external:
                # Exception messages can include the requested URL or hostname.
                # Keep even diagnostics private while a managed endpoint is unverified.
                host = target.split("://", 1)[-1].split("/", 1)[0]
                detail = detail.replace(target, "[unverified tunnel URL]")
                if host:
                    bare_host = host.split(":", 1)[0]
                    detail = detail.replace(host, "[unverified tunnel host]")
                    if bare_host and bare_host != host:
                        detail = detail.replace(bare_host, "[unverified tunnel host]")
                detail = ANY_URL_RE.sub("[unverified tunnel URL]", detail)
        latency = round((time.monotonic() - started) * 1000, 1)
        restart = False
        activated = False
        with self.lock:
            if not external and (
                self.stop_event.is_set()
                or candidate_generation != self._candidate_generation
                or (is_candidate and self.candidate_url != target)
                or (not is_candidate and self.public_url != target)
                or (source_proc is not None and
                    (self._proc is not source_proc or source_proc.poll() is not None))
            ):
                # The process or URL changed while the request was in flight.
                # Its result cannot make a stale hostname live again.
                return dict(self.health)
            self.health["lastProbe"] = _now()
            self.health["latencyMs"] = latency
            self.health["ok"] = ok
            self.health["detail"] = detail
            self.health["bridgeVersion"] = (
                bridge_version if external else
                (TUNNEL_VERSION if bridge_version == TUNNEL_VERSION else None)
            )
            self.health["probes"] = int(self.health.get("probes") or 0) + 1
            self.health["versionMatch"] = (
                bridge_version == TUNNEL_VERSION if bridge_version else None
            ) if external else (bridge_version == TUNNEL_VERSION)
            self._record_latency_unlocked(latency)
            if ok:
                self.health["lastOkAt"] = _now()
                self.health["failures"] = 0
                self.health["consecutiveFailures"] = 0
                if is_candidate:
                    activated = self._set_url_unlocked(target)
                else:
                    if not external:
                        self.last_error = None
                    if self.state == "degraded":
                        self.state = "online"
            else:
                self.health["failures"] = int(self.health.get("failures") or 0) + 1
                self.health["consecutiveFailures"] = int(self.health.get("consecutiveFailures") or 0) + 1
                if is_candidate:
                    self.state = "starting"
                    self.last_error = (
                        "Tunnel URL withheld: public /api/health did not confirm bridge "
                        f"v{TUNNEL_VERSION} ({detail or 'unknown network error'})."
                    )
                elif not external and self.public_url == target:
                    # Withdraw a once-verified endpoint as soon as its current health
                    # check fails, then require it to pass readiness verification again.
                    self.last_known_url = target
                    self.public_url = None
                    self.candidate_url = target
                    self._candidate_proc = source_proc
                    self._active_proc = None
                    self._candidate_generation += 1
                    self._last_candidate_probe = 0.0
                    self.state = "starting"
                    self.online_at = None
                    self.last_error = (
                        "Previously verified tunnel URL withdrawn: public /api/health "
                        f"check failed ({detail or 'unknown network error'})."
                    )
                elif external and self.health["consecutiveFailures"] >= 2 and self.state == "online":
                    self.state = "degraded"
                if self.health["consecutiveFailures"] >= self.health_failures_before_restart and not external:
                    restart = True
            if restart:
                message = (
                    "[supervisor] tunnel candidate failed repeated public health probes; restarting without advertising it"
                    if is_candidate else
                    "[supervisor] public URL failed repeated health probes; restarting tunnel"
                )
                self._append_log_unlocked(message)
            snapshot = dict(self.health)
        if activated:
            self._persist_url()
        if restart:
            proc = self._proc
            if proc and proc.poll() is None:
                try:
                    proc.terminate()
                except OSError:
                    pass
            with self.lock:
                self.restarts += 1
        return snapshot

    # -- reporting -----------------------------------------------------------

    def _provider_flavor(self):
        """The flavor in force, or the one that was explicitly requested.

        `flavor` is only filled in by `_detect()`, so a report taken before the
        first start would otherwise describe a cloudflared-only bridge as an
        unknown external provider.
        """
        if self.flavor and self.flavor != "auto":
            return self.flavor
        requested = (self.requested_flavor or "auto").lower()
        return requested if requested in ("cloudflared", "ngrok") else None

    def quick_tunnel(self) -> bool:
        """True when this supervisor is running a Cloudflare Quick Tunnel."""
        return (
            self._provider_flavor() == "cloudflared"
            and not self.named_token
            and not self.user_public_url
        )

    def capabilities(self) -> dict:
        """What the endpoint being advertised can actually carry.

        Read this before handing a URL to an agent: an SSE-dependent feature
        (MCP stream responses, `/api/events`, chat live updates) cannot ride a
        Cloudflare Quick Tunnel, which buffers `text/event-stream`.
        """
        if self.user_public_url:
            return dict(EXTERNAL_LIMITS)
        if self._provider_flavor() == "ngrok":
            return dict(NGROK_LIMITS)
        if self.quick_tunnel():
            return dict(QUICK_TUNNEL_LIMITS)
        if self.named_token:
            limits = dict(NAMED_TUNNEL_LIMITS)
            limits["stableHostname"] = bool(self.name)
            return limits
        # Nothing is configured yet: claim nothing rather than borrow a provider's
        # limits that this bridge is not actually using.
        return dict(NONE_LIMITS)

    def warnings_unlocked(self) -> list:
        """Plain-language notes an operator should read beside the public URL."""
        out = []
        if self.quick_tunnel():
            out.append(QUICK_TUNNEL_WARNING)
        name = str(self.name or "").strip().lower()
        if name.endswith(("example.com", "example.org", "yourdomain.com")):
            out.append(
                "The configured tunnel hostname looks like the documentation placeholder. "
                "Cloudflare only serves a hostname that has a Public Hostname route on this "
                "tunnel, so the public health check will never pass until you pass the "
                "hostname you actually routed."
            )
        metrics = self.metrics if isinstance(self.metrics, dict) else {}
        if (
            self.flavor == "cloudflared"
            and self.metrics_enabled
            and self.metrics_port
            and metrics.get("polls") == 0
            and int(metrics.get("failures") or 0) >= 3
        ):
            out.append(
                "cloudflared's metrics server is not answering on "
                f"127.0.0.1:{self.metrics_port}, so edge state is being read from "
                "process output only. A firewall or a cloudflared build without "
                "--metrics does this; the tunnel itself is unaffected."
            )
        return out

    def start_block_reason(self) -> str:
        """Why would `start()` be a no-op right now? Empty string when it is fine.

        `start()` answers `stopped` for several very different situations (no
        binary, nothing requested), and a caller that only looks at `state` cannot
        tell "still booting" from "will never start". Naming the reason is what
        turns a silent no-op into an actionable message.
        """
        if self.user_public_url:
            return ""            # externally managed: already "online"
        if not self.requested:
            return "not_requested"
        if self._thread and self._thread.is_alive():
            return ""            # genuinely in progress
        if self.named_token and not validate_named_token(self.named_token)[0]:
            return "bad_named_token"
        if not self.binary and not self._detect():
            return "no_binary"
        return "not_started"

    def start_block_message(self, reason: str) -> str:
        if reason == "no_binary":
            return ("No tunnel binary found on PATH. Install cloudflared or ngrok, "
                    "or pass --public-url for a tunnel you run yourself.")
        if reason == "not_requested":
            return ("No tunnel was requested. Add `--tunnel` to publish the bridge, "
                    "or `--public-url https://<host>` to report one you run yourself.")
        if reason == "bad_named_token":
            ok, why = validate_named_token(self.named_token or "")
            return (f"Invalid Cloudflare tunnel token: {why}. Run `cloudflared tunnel "
                    "token <name>` and pass it with --tunnel-token.")
        return ("The tunnel supervisor never started. `--tunnel` starts it; check the "
                "bridge log for a crash between binding the port and starting it.")

    def status(self) -> dict:
        with self.lock:
            now = _now()
            state = self.state
            if self.user_public_url and state == "stopped":
                state = "online"
            active_url = self.public_url if state in ("online", "degraded") else None
            uptime = round(now - self.online_at, 1) if self.online_at and state in ("online", "degraded") else 0
            lan = [f"http://{ip}:{self.port}" for ip in local_ip_addresses()]
            metrics = dict(self.metrics)
            metrics["enabled"] = bool(self.metrics_enabled and self.flavor == "cloudflared")
            metrics["endpoint"] = (
                f"http://127.0.0.1:{self.metrics_port}" if self.metrics_port else None
            )
            named_hint = None
            if self.named_token and state == "online" and not active_url:
                named_hint = (
                    "Named Cloudflare tunnel is connected to the edge; pass --tunnel-name <hostname> "
                    "or BRIDGE_PUBLIC_URL=https://<hostname> so the bridge can advertise and probe its public URL."
                )
            return {
                "version": TUNNEL_VERSION,
                "state": state,
                "running": bool(self._thread and self._thread.is_alive()) or bool(self.user_public_url),
                "flavor": self.flavor,
                "protocol": self.active_protocol or self._effective_protocol(),
                "activeProtocol": self.active_protocol or self._effective_protocol(),
                "requestedProtocol": self.requested_protocol,
                "binary": self.binary,
                "binaryAvailable": bool(self.binary),
                "managed": not bool(self.user_public_url),
                "named": bool(self.named_token),
                "namedTokenValid": (validate_named_token(self.named_token)[0] if self.named_token else None),
                "namedUrlHint": named_hint,
                "name": self.name,
                "localUrl": self.local_url,
                "lanUrls": lan,
                "publicUrl": active_url,
                "urlVerificationPending": bool(not self.user_public_url and self.candidate_url),
                "lastKnownUrl": self.last_known_url,
                "urlHistory": [dict(entry) for entry in self.url_history],
                "mcpEndpoint": f"{active_url}/mcp" if active_url else None,
                "mcpUrl": f"{active_url}/mcp" if active_url else None,
                "wellKnownMcp": f"{active_url}/.well-known/mcp/server-card.json" if active_url else None,
                "oauthProtectedResource": (
                    f"{active_url}/.well-known/oauth-protected-resource/mcp" if active_url else None
                ),
                "healthEndpoint": f"{active_url}/api/health" if active_url else None,
                "edgeConnections": self.edge_connections,
                "edgeConnectionsSource": metrics.get("source") or "stdout",
                "edgeLocations": sorted(self.edge_locations),
                "metrics": metrics,
                "quickTunnel": self.quick_tunnel(),
                "limits": self.capabilities(),
                "warnings": self.warnings_unlocked(),
                "gracePeriod": self.grace_period,
                "edgeIpVersion": self.edge_ip_version,
                "onlineSeconds": uptime,
                "restarts": self.restarts,
                "urlChanges": self.url_changes,
                "urlChangedAt": self.url_changed_at,
                "pid": self.proc_pid,
                "lastError": self.last_error,
                "lastErrorCode": self.last_error_code,
                "nextRetryAt": self._next_retry_at,
                "retryInSeconds": (
                    max(0, round(self._next_retry_at - now))
                    if self._next_retry_at and state in ("starting", "reconnecting") else None
                ),
                "health": dict(self.health),
                "logTail": list(self.log_tail)[-25:],
                "installHints": INSTALL_HINTS.get(self.flavor or "cloudflared"),
                "serverTime": now,
            }

    def probe(self) -> dict:
        """Run an immediate public `/api/health` probe and return the health snapshot."""
        return self._probe_once()

    def handle(self, payload: dict) -> dict:
        payload = payload or {}
        action = (payload.get("action") or "status").lower()
        protocol = payload.get("protocol")
        if action == "status":
            return self.status()
        if action == "start":
            return self.start(protocol=protocol)
        if action == "stop":
            return self.stop()
        if action == "restart":
            return self.restart(protocol=protocol)
        if action == "probe":
            self._probe_once()
            return self.status()
        if action == "history":
            with self.lock:
                return {
                    "version": TUNNEL_VERSION,
                    "urlHistory": [dict(entry) for entry in self.url_history],
                    "lastKnownUrl": self.last_known_url,
                    "restarts": self.restarts,
                    "urlChanges": self.url_changes,
                    "health": dict(self.health),
                    "serverTime": _now(),
                }
        if action == "lan":
            return {"lanUrls": [f"http://{ip}:{self.port}" for ip in local_ip_addresses()], "port": self.port}
        raise ValueError("Unknown tunnel action. Use status, start, stop, restart, probe, history or lan.")
