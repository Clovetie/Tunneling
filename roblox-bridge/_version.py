"""Single source of truth for the bridge version stamp (Python modules).

`server.VERSION`, `mcp_core.MCP_SERVER_VERSION`, `tunnel_manager.TUNNEL_VERSION`,
and the auth/bus/confirm/telemetry stamps all import from here, so a release
bump edits one Python file. The Studio plugin (`ArenaBridge.lua`) ships
standalone into Studio and keeps its own literal stamp, as do the docs; the
agreement test (`test_every_self_stamped_module_agrees_on_the_version`)
guards those surfaces against drift.
"""

VERSION = "8.5.0"
