# Arena relay branch

Coordination state for `roblox-bridge/gh_relay.py` — **not** a project branch.
Everything lives under this directory so the branch can share a repository with
a project checkout.

| Path | Meaning |
|---|---|
| `jobs/<id>.json` | A submitted job, unclaimed |
| `claims/<id>.json` | A live claim with a lease; expires on its own |
| `results/<id>.json` | The finished job record |
| `workers/<id>.json` | Worker heartbeat |

Mutual exclusion is `git push`: one claimer wins the race, the other re-syncs.
Never commit credentials here. Delete old results with `gh_relay.py gc`.
