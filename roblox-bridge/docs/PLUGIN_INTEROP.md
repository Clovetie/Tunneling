# Studio plugin interoperability

`manage_plugin_handoff` lets ArenaBridge hand a bounded set of Instances to another Studio plugin through shared, public DataModel surfaces. It does not call or control the other plugin.

## Supported actions

- `capabilities` reports the handoff protocol and its limits. It explicitly reports installed-plugin discovery and external-plugin activation as unsupported.
- `publish` applies the `ArenaBridge_Handoff` CollectionService tag and these Attributes to each target Instance:
  - `ArenaBridge_HandoffId` — groups Instances in one handoff.
  - `ArenaBridge_HandoffLabel` — a short human-readable label.
  - `ArenaBridge_HandoffData` — a JSON-encoded metadata object.
- `inspect` lists tagged Instances, optionally filtered by handoff ID.
- `clear` removes only the handoff tag and the three namespaced Attributes from Instances matched by handoff ID or explicit paths.

When `publish` omits `paths`, ArenaBridge uses the current Studio selection. It then selects the published Instances, so plugins that consume `Selection:Get()` can receive the same handoff without parsing tags. A plugin that wants the richer contract can query `CollectionService:GetTagged("ArenaBridge_Handoff")` and read the three Attributes. A handoff ID represents a group; the same label and JSON metadata are attached to each Instance in that group. Each Instance can hold only one ArenaBridge handoff at a time, so publishing it again replaces the prior ArenaBridge handoff fields on that Instance.

Example consumer code for another Studio plugin:

```lua
local CollectionService = game:GetService("CollectionService")
local handoffTag = "ArenaBridge_Handoff"

for _, instance in ipairs(CollectionService:GetTagged(handoffTag)) do
    local handoffId = instance:GetAttribute("ArenaBridge_HandoffId")
    local label = instance:GetAttribute("ArenaBridge_HandoffLabel")
    local metadataJson = instance:GetAttribute("ArenaBridge_HandoffData")
    -- Validate the fields and decide whether this plugin supports the handoff.
end
```

## Safety, persistence, and limits

- `publish` is a Studio place mutation. Tags and Attributes are saved with the place; if an Instance is replicated, its metadata may also be visible at runtime. Never publish credentials, secrets, or private user data.
- `publish` accepts up to 200 unique Instances and a JSON metadata object capped at 16 KiB encoded. `inspect` is bounded by a result limit (1–200); its `total` and `truncated` fields disclose when more tagged Instances exist. There is no cursor pagination; call again with a higher limit when needed.
- `clear` needs a handoff ID or explicit Instance paths. It does not delete the target Instances or alter unrelated Attributes/tags.
- The bridge does not enumerate installed plugins, launch another plugin, invoke private plugin APIs, inspect plugin source, or promise that a particular plugin understands this protocol. Another plugin must voluntarily consume Studio Selection or this documented tag/Attribute contract.
- Roblox's `PluginManager` is deprecated and is not used as a plugin-discovery or invocation mechanism. Use a plugin's documented integration surfaces; if it has none, this handoff remains a user-mediated selection/metadata bridge.
- This mock-backed regression tests the MCP, job-policy, and data-contract behavior. It does not prove how a separately installed plugin treats the protocol in a live Studio session.
