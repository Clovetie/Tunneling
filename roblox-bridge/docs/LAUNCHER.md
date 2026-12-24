# Arena Bridge double-click launcher and updater

The v8.2.0 launcher provides a guided Windows workflow without requiring the operator to remember Python commands. It uses only the Python standard library and reuses the existing `setup.py`, `arena_studio.py`, tunnel supervisor, and token handling.

## Quick start

1. Keep the extracted repository or release archive together. You need Python 3.10 or newer.
2. Double-click **`Start Arena Bridge.cmd`** in the repository/release root.
3. Choose an action. The first run creates or recovers `bridge.token`, installs `ArenaBridge.lua`, and starts the selected bridge mode.
4. Open Roblox Studio and an authorized test place. Restart Studio once after installing or updating the plugin.

The launcher does not contain a token. Never send `bridge.token`, the generated plugin, or a terminal log containing them to another person.

## Menu

| Option | Action |
|---|---|
| Local bridge | Install the plugin and start the loopback bridge on port 8077 |
| Cloudflare quick tunnel | Start `cloudflared` with supervised URL verification, health probes, and rate-limit backoff |
| Named Cloudflare tunnel | Prompt for the token with hidden input and start a stable-hostname tunnel |
| ngrok tunnel | Start the supervised ngrok provider; an ngrok account and auth token are required by ngrok |
| Install/update plugin | Install only `ArenaBridge.lua`; no bridge process is started |
| Configure stdio MCP | Write `.mcp.json` + `.vscode/mcp.json` for VS Code, Claude, or Cursor in the current directory |
| Configure HTTP MCP | Prompt for an HTTPS origin and write its `/mcp` endpoint plus bearer configuration |
| Connection diagnostics | Run `arena_studio.py doctor` without submitting a Studio job |
| Tunnel status | Show provider, state, URL verification, health, and error information |
| Check/install updates | Check GitHub, show the available version, and install after confirmation |
| Automatic updates | Install or remove a six-hour Windows Task Scheduler job |

When an HTTP MCP configuration was requested for a supervised tunnel, `setup.py` refreshes that file with the verified public URL when the tunnel comes online. Named-tunnel tokens are supplied to the child process through `TUNNEL_TOKEN`, not a command-line argument.

## Non-interactive commands

Run these from the repository/release root:

```powershell
# Show launcher version
python roblox-bridge/arena_launcher.py --version

# Start the usual workflows
python roblox-bridge/arena_launcher.py --local
python roblox-bridge/arena_launcher.py --tunnel
python roblox-bridge/arena_launcher.py --ngrok
python roblox-bridge/arena_launcher.py --install-plugin
python roblox-bridge/arena_launcher.py --configure-mcp
python roblox-bridge/arena_launcher.py --doctor

# Update checks
python roblox-bridge/arena_launcher.py --check-updates --json
python roblox-bridge/arena_launcher.py --update
python roblox-bridge/arena_launcher.py --schedule-install
python roblox-bridge/arena_launcher.py --schedule-remove
```

`Update Arena Bridge.cmd` is a double-click shortcut for `--update`.

## Update safety

### Git checkouts

Git updates require:

- A clean working tree.
- The `main` branch.
- An `origin` remote that matches the configured GitHub repository.
- A fast-forward from the current commit to remote `main`.

The updater fetches `main`, creates a detached staged worktree at the remote commit, validates it, and only then fast-forwards the checkout. A dirty tree or non-main branch is refused rather than overwritten.

### Release ZIP installations

A non-Git installation normally follows the `branch` channel. The updater:

1. Reads the latest `main` commit and version through the GitHub API.
2. Downloads the archive pinned to that exact commit.
3. Downloads the commit's complete recursive Git tree.
4. Computes every file's Git blob SHA-1 and compares it with that tree, including the complete file set.
5. Extracts the verified archive into a staging directory.
6. Compiles the staged Python files and starts the staged bridge on a temporary loopback port.
7. Requires `/api/health` to return `ok: true` and a version matching the staged server.
8. Replaces managed files using atomic per-file writes and keeps a backup for rollback.

An opt-in `--channel release` instead follows the latest GitHub release. It requires a `.zip` asset, a matching `.zip.sha256` asset, and the archive's internal `MANIFEST.sha256`.

### Preserved files

Updates never intentionally replace or delete:

- `bridge.token` and environment files.
- `.mcp.json`, `.vscode/mcp.json`, and other local MCP settings.
- `bridge_state`, snapshots, generated plugin output, and release artifacts.
- The updater's own revision/channel metadata.

Unmanaged files are not deleted. Files formerly managed by the updater but absent from the new version are removed only after the new files have been installed successfully. A replacement failure restores changed files from the backup.

A successful update does not kill an already-running bridge. Restart it to load the new version; the staged smoke test runs independently on a free port.

## Automatic updates

`--schedule-install` creates the current-user Windows task **`ArenaRobloxBridgeAutoUpdate`**. It runs every six hours with:

```text
python <launcher> --update --schedule
```

The task preserves the same verification and rollback rules as interactive updates. Remove it with `--schedule-remove` or menu option 13. Automatic updates execute updated repository code, so enable them only when you trust the configured repository and its maintainers. For higher assurance, use the release channel with checksummed releases and review the release before scheduling updates.

## Cloudflare 429

A `quick tunnel provisioning failed with status 429` message is a Cloudflare provisioning throttle, not a Python or bridge configuration failure. Leave the bridge running. The supervisor displays and honors a 30–300 second escalating cooldown, including across manual restarts. Repeated restarts cannot bypass it. For a long-lived integration, use a named tunnel with a stable hostname or an externally managed tunnel.
