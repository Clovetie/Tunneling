# Connecting VS Code to Roblox Studio (and what "connect the agent" really means)

There are **two different connections** hiding in the sentence "connect VS Code
to Studio so the agent has full access", and this page sets up both as far as
each one can honestly go:

```
                        YOUR PC
 ┌────────────────────────────────────────────────────────────────┐
 │ VS Code ──stdio──▶ mcp_server.py ──HTTP──▶ server.py :8077     │
 │  (Copilot Agent /                                        ▲      │
 │   Claude Code / Cline / …)                               │ poll │
 │                                             ArenaBridge.lua    │
 │                                             (Studio plugin)    │
 └────────────────────────────────────────────────────────────────┘
        ▲ full access, same machine            │
        │                                      ▼
        │                              Roblox Studio (your place)
   Part 1 below
```

- **Part 1 — VS Code → Studio.** The AI that runs *inside your VS Code*
  (GitHub Copilot Agent mode, the Claude Code extension, Cline, Continue, …)
  gets all **131 MCP tools** against your real Studio. This is the setup
  people usually mean, and it is fully local: no tunnel, no cloud hop.
- **Part 2 — the Arena cloud agent (the chat you're reading this in).** That
  agent runs in a sandbox with GitHub-only egress. It cannot reach
  `127.0.0.1` on your PC or a `*.trycloudflare.com` tunnel from there
  (`CONNECT.md` §5). Part 2 lists the three honest ways it can still work
  with your real Studio — and what it can always do (edit this repo, open PRs;
  you pull/update locally and your VS Code agent picks the changes up).

---

## Part 1 — VS Code → Studio, step by step

Prerequisites: Python 3.10+, Roblox Studio, and a current VS Code.

### 1. Install the plugin and generate the editor configs

Double-click **`Start Arena Bridge.cmd`** in the repo root and choose
**1. Start local bridge**, or run it by hand:

```powershell
cd <path-to>\Tunneling\roblox-bridge
python setup.py --write-mcp
```

That one command:

- mints/recovers your secret in `bridge.token` (mode `0600`, gitignored),
- installs `ArenaBridge.lua` v8.1.0 into Studio's Plugins folder with the
  token baked in,
- writes **both** MCP config dialects into the repo root:
  - `.mcp.json` — portable `mcpServers` format (current VS Code / Copilot
    harness prefers this; Claude Code and Cursor read it too),
  - `.vscode/mcp.json` — VS Code's native `servers` format (older VS Code
    reads only this one),

  Both generated files are gitignored: the HTTP variant embeds your Bearer
  token, so they are local-only by design.
- starts `server.py` on `http://127.0.0.1:8077` (dashboard, REST, HTTP MCP).

The generated `.vscode/mcp.json` looks like this (your paths/python differ):

```json
{
  "servers": {
    "roblox-studio": {
      "type": "stdio",
      "command": "C:\\Users\\you\\AppData\\Local\\Programs\\Python\\Python312\\python.exe",
      "args": [
        "C:\\path\\to\\Tunneling\\roblox-bridge\\mcp_server.py",
        "--auto-install-plugin",
        "--port", "8077"
      ],
      "env": { "BRIDGE_URL": "http://127.0.0.1:8077" }
    }
  }
}
```

`--auto-install-plugin` means the editor launch re-syncs the Studio plugin
itself and either attaches to the already-running bridge or starts an
embedded one — so after this setup you rarely need a separate terminal.

### 2. Open Studio (once)

- **Restart Studio once** after the first plugin install (the plugin reads
  its token at startup; this is the single most common "401" cause).
- Open your place. Enable **Allow HTTP Requests** in the place's security
  settings if Studio prompts for it.
- The plugin auto-connects when the DataModel loads — no toolbar click
  needed. Confirm in the Output window that `[Arena]` polling isn't erroring.

### 3. Verify the bridge → Studio leg

From `roblox-bridge` in a terminal:

```powershell
python arena_studio.py doctor     # expect: connected
.\ab.ps1 ping                     # expect: pluginVersion "8.1.0"
```

`connected` means a real Studio peer answered — not just that the bridge is
up. If you get `no_peer`, Studio is closed, the place isn't open, or the
plugin didn't load (restart Studio).

### 4. Open the repo in VS Code and start the server

- Open the **Tunneling** folder in VS Code (File → Open Folder). If VS Code
  asks about Workspace Trust, trust the folder — MCP servers don't start in
  Restricted Mode.
- Open Copilot Chat, select **Agent** mode, click the tools (hammer) icon,
  and confirm **`roblox-studio`** is listed and started. Current VS Code
  reads the root `.mcp.json`; older VS Code reads `.vscode/mcp.json`. Either
  way you should see the server. (Equivalently: Command Palette → **MCP: List
  Servers** → `roblox-studio` → Start.)
- Claude Code / Cline users: the same `.mcp.json` is picked up automatically;
  Cline reads it via its MCP settings — point it at the repo's `.mcp.json`
  server entry if it doesn't auto-discover.

### 5. First tool call

In Agent mode, ask:

> Use the `roblox-studio` tools: call `get_studio_state`, then `survey_place`
> and tell me what's in this place.

You should get your real place name, DataModels (`edit`/`server`/`client`),
and hierarchy back. From there the agent can read/write scripts
(`write_script`, `multi_edit`, `drift_and_sync`), run Luau
(`execute_luau`), playtest (`start_stop_play`, `run_playtest_scenario`,
`record_playtest_frames`), capture the viewport, and use the bus, workflow
board, kit, web tools, etc. — the full 131-tool surface. Every mutating job
is one Studio undo recording (Ctrl+Z undoes a whole job).

**Safer variants** (edit the generated entry's `args`, or hand-edit both
files):

| Variant | Change | Effect |
|---|---|---|
| Read-only Inspector | add `"--read-only"` | agent can inspect/audit, never mutate Studio |
| Confirmation gate | add `"--require-confirm", "write"` | every write tool waits for your approval in chat |
| Preset | add `"--preset", "safe"` | Inspector + gate on everything |
| Leaner context | add `"--defer-tools"` or `"--toolsets", "core,build,qa"` | advertises a smaller tool list; hidden tools stay callable by name |

### Troubleshooting

| Symptom | Fix |
|---|---|
| `HTTP 401` in Studio Output | Token mismatch. Re-run `python setup.py --install-only` **from the folder whose `bridge.token` matches the running server**, then restart Studio. Never run `setup.py` in a fresh copy without copying `bridge.token` in first (`CONNECT.md` §7). |
| `doctor` → `no_peer` | Bridge up, Studio not connected: open the place, check the plugin loaded, restart Studio once after install. |
| Server not listed in VS Code | Trust the workspace; check you opened the repo root (configs live there); Command Palette → **MCP: List Servers**; look in **Output → MCP** for the launch error. |
| Server fails to start, "python not found" | `command` must be a real path: run `where python` (Windows) / `which python3` and put the full path in both config files. |
| Tools listed but calls fail with `no_peer` | Server started (and may have started its own embedded bridge on 8077), but no Studio plugin is polling it. Open Studio, or check you're not running two bridges with different tokens. |
| Port 8077 busy warnings | Normal attach behaviour: `mcp_server.py` attaches to the running bridge instead of binding again. Only one bridge per token should serve a given Studio. |

---

## Part 2 — "Connect *you* (the Arena cloud agent) to VS Code"

Short version: **there is no direct wire from this cloud sandbox into your
local VS Code**, and no config file on your PC can create one. The sandbox
this agent runs in has a fixed egress allowlist (github.com, pypi.org,
npmjs) — it physically cannot dial your `127.0.0.1:8077` or a Cloudflare
tunnel URL. (`CONNECT.md` §5 has the measured facts; please don't re-derive
them.) What *does* work, in order of how much of your real Studio I can touch:

### Tier A — the agent inside your VS Code (full access) ✅

This is Part 1. Copilot Agent mode / Claude Code / Cline running on your PC
holds the stdio connection and gets **all 131 tools against your real
Studio**, on every turn, with the bridge's own confirmation gate if you want
a human in the loop. If your goal is "an AI in my editor that can drive my
Studio", you are done at Part 1 §5.

### Tier B — me, via the repo (always works) ✅

I can edit this repository, run its full test suite, and push branches/PRs
(that is exactly how v8.0.0/v8.1.0 landed on PR #28). The loop is:

1. I land changes on the PR branch here.
2. On your PC you pull / use **`Update Arena Bridge.cmd`** (verified update,
   preserves your token and local MCP configs), restart the bridge.
3. Your VS Code agent (Tier A) now works with the new code — and you can
   paste its output back to me for the next iteration.

This gives me full *code* access and indirect Studio access through your
editor agent, with zero secrets leaving your machine.

### Tier C — me driving your real Studio directly (three bridges, each with a catch) ⚠️

| Path | How | Catch |
|---|---|---|
| Supervised tunnel | `python setup.py --tunnel` → `https://<words>.trycloudflare.com/mcp` + Bearer token | Only reachable from an environment whose egress allows it. This sandbox blocks it (TLS fails at ClientHello) — a differently-provisioned agent environment with permissive egress could use it. Kill the tunnel when idle: the token is an open door while it's up. |
| GitHub relay | `python3 roblox-bridge/gh_relay.py` — jobs are files on a relay branch; a worker on your PC runs `work` | Works from *this* sandbox (git push/pull is allowed). Latency is seconds, no streaming, payloads are plaintext on the relay branch — keep credentials out. See `docs/SANDBOX.md`. |
| HANDS MODE | I write a job/command; you run `.\ab.ps1 …` in PowerShell and paste the output back | Zero network trust assumptions; slowest round trip. The `CONNECT.md` §4 protocol. |

### Tier D — no Studio at all: the virtual sandbox ✅

`python3 roblox-bridge/sandbox_up.py up` runs the full bridge + MCP surface
with mock Studio peers on loopback. I use it in this sandbox to verify
everything except real-Studio behaviour. Useful for proving agent loops
end-to-end without your PC in the middle.

---

## Safety notes that apply to every tier

- `bridge.token` is an **admin** credential. For agents you don't fully
  trust, mint scoped tokens instead:
  `python arena_studio.py tokens create --label vscode --role write`
  (`read` = inspect only). The HTTP config variants embed whatever token
  you pass, which is why both generated config files are gitignored.
- Keep the bridge bound to loopback (`127.0.0.1`) unless you deliberately
  run a tunnel; if you tunnel, stop it when you're done.
- The bridge's confirmation gate (`--require-confirm write|all`) and
  read-only Inspector mode work identically over stdio and HTTP — the gate
  decision lives in `enqueue_job()`, the single chokepoint both transports
  feed.
- Never commit or paste `bridge.token`, a generated plugin file, or a
  config containing a real Bearer token.

## See also

- `CONNECT.md` — the operator's manual (actors, HANDS MODE, tunnel lifecycle,
  token traps).
- `roblox-bridge/README.md` §2 — MCP client connections (Claude Code, Codex,
  Cursor, HTTP).
- `roblox-bridge/docs/LAUNCHER.md` — the double-click launcher menu.
- `roblox-bridge/docs/SANDBOX.md` — virtual Studio and the GitHub relay.
- `roblox-bridge/docs/OPS.md` — tokens, tunnel supervisor, metrics, audit.
