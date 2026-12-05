#!/usr/bin/env bash
# Boot a throwaway bridge, seed a little chat traffic, and run the Agent Chat
# UI smoke (tools/chat_smoke.js) against it. Nothing touches a developer's real
# bridge_state: the server writes to a temp dir and is killed on exit.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
BRIDGE="$ROOT/roblox-bridge"
PORT="${CHAT_HARNESS_PORT:-8093}"
STATE="$(mktemp -d)"
LOG="$STATE/bridge.log"
SERVER_PID=""

cleanup() {
  if [[ -n "$SERVER_PID" ]] && kill -0 "$SERVER_PID" 2>/dev/null; then
    kill "$SERVER_PID" 2>/dev/null || true
    wait "$SERVER_PID" 2>/dev/null || true
  fi
  rm -rf "$STATE"
}
trap cleanup EXIT

if ! command -v node >/dev/null 2>&1; then
  echo "node is not installed; chat-harness is a UI smoke test and needs it." >&2
  exit 0
fi

cd "$BRIDGE"
python3 -B server.py --host 127.0.0.1 --port "$PORT" --no-auth --state-dir "$STATE" >"$LOG" 2>&1 &
SERVER_PID=$!

for _ in $(seq 1 60); do
  if curl -fsS "http://127.0.0.1:$PORT/api/health" >/dev/null 2>&1; then break; fi
  sleep 0.25
done
if ! curl -fsS "http://127.0.0.1:$PORT/api/health" >/dev/null 2>&1; then
  echo "the throwaway bridge did not come up on port $PORT:" >&2
  tail -20 "$LOG" >&2
  exit 1
fi

# Seed two agents, a channel conversation and a DM so every pane has content.
python3 -B - "$PORT" <<'PY'
import json, sys, urllib.request

base = f"http://127.0.0.1:{sys.argv[1]}"

def call(path, payload=None):
    data = None if payload is None else json.dumps(payload).encode()
    req = urllib.request.Request(base + path, data=data,
                                 method="POST" if data else "GET",
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read().decode())

agents = {}
for name, role in (("Alpha", "builder"), ("Beta", "qa")):
    agents[name] = call("/api/bus", {"action": "register", "name": name, "role": role})["id"]

snap = call("/api/chat-servers")
channel = snap["activeChannel"]["id"]
call("/api/chat-servers", {"action": "channel_post", "channelId": channel, "agentId": agents["Alpha"],
                           "text": "Shrine mesh is ready for review."})
call("/api/chat-servers", {"action": "channel_post", "channelId": channel, "agentId": agents["Beta"],
                           "text": "Reviewing it now; HUD contrast still needs a pass."})
call("/api/chat-servers", {"action": "dm_post", "to": agents["Beta"], "agentId": agents["Alpha"],
                           "text": "Direct: ping me when the review lands."})
call("/api/chat-servers", {"action": "dm_post", "text": "Standup in five minutes.",
                           "role": "operator"})
print("seeded", len(agents), "agents into", channel)
PY

node tools/chat_smoke.js "http://127.0.0.1:$PORT"
