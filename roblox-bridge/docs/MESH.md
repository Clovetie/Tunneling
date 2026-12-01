# Mesh generation — `generate_mesh`

The bridge could already *find* meshes (`spawn_kit_mesh`, `kitbash_mesh_prop`,
`import_rbxmx`) and *probe* Studio's mesh APIs (`mesh_capabilities`). `generate_mesh`
adds the missing verb: **make** a mesh from nothing but a kind, a seed and a size.

There are no uploads, no asset IDs, no network and no external tools in the loop.
Geometry is computed on the bridge host by `roblox-bridge/meshgen.py` (stdlib only) and
then sent to one of two sinks:

| Sink | What it proves | Needs |
|---|---|---|
| **files** — OBJ + MTL + metadata + preview PNG | the geometry exists, is closed and is reproducible | nothing |
| **Studio** — `MeshPart`s built through `EditableMesh` | a mesh is in the place | a peer whose Studio build exposes `CreateEditableMesh` + `CreateMeshPartAsync` + `Content.fromObject` |

`mode: "auto"` (default) tries Studio when a writable peer is attached and writes files
either way; `mode: "file"` never touches Studio; `mode: "studio"` refuses to silently
downgrade.

---

## 1. Quick start

```bash
BRIDGE=http://127.0.0.1:8077
mcp() { curl -sS -X POST "$BRIDGE/mcp" -H "Authorization: Bearer $BRIDGE_TOKEN" \
    -H 'Content-Type: application/json' \
    -d "{\"jsonrpc\":\"2.0\",\"id\":1,\"method\":\"tools/call\",\"params\":$1}"; }

# Nothing but files and a preview PNG — no Studio peer required.
mcp '{"name":"generate_mesh","arguments":{"kind":"rock","seed":7,"size":6,"mode":"file"}}'

# Build it in the place: one undo step, path Workspace.ArenaMeshes.Rock_7
mcp '{"name":"generate_mesh","arguments":{"kind":"rock","seed":7,"size":6,
      "position":[0,0,0],"rotationY":30,"collisionFidelity":"Hull"}}'

# A tree is two groups (Wood trunk + LeafyGrass canopy) → two MeshParts, one model.
mcp '{"name":"generate_mesh","arguments":{"kind":"tree","seed":3,"size":14}}'
```

The result carries `stats` (vertices/triangles/groups/extents), `geometryHash`,
`files`, `studio` (what actually answered), `warnings`, `nextSteps`, and an inline
preview PNG.

## 2. Kinds

| Kind | Groups (materials) | Shape | Triangles at `low`/`medium`/`high` |
|---|---|---|---|
| `rock` | Rock (Slate) | deformed icosphere, squashed | 80 / 320 / 1,280 |
| `crystal` | Crystal (Ice) | 2–4 hexagonal bipyramid shards | 24 / 40 / 80 (shard count varies) |
| `stalagmite` | Stalagmite (Basalt) | jittered tapered stack | 56 / 80 / 120 |
| `tree` | Trunk (Wood), Canopy (LeafyGrass) | tapered trunk + 3 blobs | 260 / 1,020 / 2,600 |
| `bush` | Bush (LeafyGrass) | 3 flattened blobs | 240 / 240 / 960 |
| `mushroom` | Stem (SmoothPlastic), Cap (Slate) | stem + flattened cap | 108 / 108 / 432 |
| `crate` | Body (WoodPlanks), Frame (Wood) | box + 12 frame bars | 156 / 156 / 156 |
| `barrel` | Body (WoodPlanks), Bands (Metal) | prism + two metal rings | 60 / 100 / 160 |
| `column` | Column (Marble) | base + shaft + capital | 44 / 60 / 92 |
| `arch` | Arch (Granite) | semicircular extruded band | 68 / 116 / 192 |
| `fence_post` | FencePost (Wood) | post + two rails | 36 / 36 / 36 |
| `coin` | Coin (Metal) | upright cylinder | 44 / 44 / 44 |

Every recipe is a closed solid: `test_meshgen.py` asserts each group is manifold, is
consistently wound and has positive signed volume, because an inside-out mesh renders
black and collision rejects it. Caps and side faces are written without worrying about
orientation and then repaired by one BFS (`orient_consistently`) — the repair is tested
against a deliberately inverted component.

## 3. Parameters

| Argument | Default | Notes |
|---|---|---|
| `kind` | — | required; one of the twelve above |
| `seed` | `1` | same kind + seed + detail + size ⇒ same geometry, same `geometryHash` |
| `size` | `4` | longest dimension in studs (0.5–64); the prop rests on `y = 0`, centred on x/z |
| `detail` | `medium` | `low` / `medium` / `high` tessellation |
| `mode` | `auto` | `auto` / `studio` / `file` |
| `parent` | `Workspace.ArenaMeshes` | dot path; missing folders are created |
| `name` | `<Kind>_<seed>` | model name; sanitised to `A-Za-z0-9_ -` |
| `position`, `rotationY` | `[0,0,0]`, `0` | world placement of every part in the model |
| `material`, `color` | recipe defaults | single-group kinds only (a tree has two materials by design) |
| `collisionFidelity` | `Default` | `Default` / `Hull` / `Box` / `PreciseConvexDecomposition` |
| `renderFidelity` | `Automatic` | `Automatic` / `Performance` / `Precise` |
| `anchored`, `canCollide`, `castShadow` | `true` | per-part properties |
| `replaceExisting` | `true` | delete a previous model of the same name under `parent` first |
| `saveFiles`, `preview` | `true`, `true` | OBJ/MTL/metadata + inline PNG |
| `width`, `height` | `512`, `384` | preview size (160–1280 × 120–960) |

`geometryHash` is a SHA-256 over the rounded vertices, faces, names and materials.
Quoting it is how an agent says *which* mesh it built.

## 4. Studio sink — what it does and what it needs

The tool generates one `execute_luau` job whose source:

1. checks `AssetService:CreateEditableMesh`, `AssetService:CreateMeshPartAsync` and
   `Content.fromObject` and returns `{status:"editable_mesh_unavailable", api:{…}}` when any
   is missing — it does not guess from a Studio version string;
2. creates an `EditableMesh`, one vertex per generated point, one triangle per face, and a
   per-face normal via `AddNormal` + `SetFaceNormals` (wrapped in `pcall`, so a build
   without normals still gets the geometry);
3. converts it with `AssetService:CreateMeshPartAsync(Content.fromObject(mesh))`, sets
   name/material/colour/anchoring/collision/render fidelity (`DoubleSided` too, where the
   property exists), and parents it under `<parent>.<name>`;
4. returns a structured status: `created`, `partial`, `failed`, or
   `editable_mesh_unavailable`, plus per-part size/vertex/triangle counts and elapsed ms.

The whole call is a single mutating job, so Studio's job wrapper turns it into **one
`ChangeHistoryService` recording**: one Ctrl+Z removes the model.

Before the source leaves the host it goes through `luau_check`: syntax errors are fatal
(a ValueError, nothing is sent) and undefined globals are reported in `luau.undefinedGlobals`.
Tests compile the builder for all twelve kinds with the bundled `luau-compile`/`luau-analyze`.

### Reading `studio.status`

| Status | Meaning |
|---|---|
| `created` | every group became a MeshPart; `parts[]` has their names/sizes |
| `partial` | some parts exist; `failures[]` names the rest and why |
| `editable_mesh_unavailable` | the Studio build lacks the API; the OBJ is the fallback |
| `failed` | the API exists but every group failed; `failures[]` has the errors |
| `unverified_response` | `execute_luau` answered without a mesh status (an older plugin, or a mock/stub peer) — **not** proof |
| `confirmation_required` | the bridge's `--require-confirm` gate is waiting for an operator; approve in the dashboard and retry |
| `no_peer_or_error` | no peer or transport error; `mode.effective` falls back to `file` |
| `skipped` | file mode, so Studio was never asked |

Only the first two mean "there is a MeshPart in the place".

## 5. File sink

Under `$BRIDGE_STATE_DIR/meshes/` (default `roblox-bridge/bridge_state/meshes/`, git-ignored):

```
rock-s7-medium-162v-1a2b3c4d.obj    # Y-up, studs, outward winding, `o`/`usemtl` per group
rock-s7-medium-162v-1a2b3c4d.mtl    # Kd from each group's colour
rock-s7-medium-162v-1a2b3c4d.json   # seed, detail, size, stats, geometryHash, group table
rock-s7-medium-162v-1a2b3c4d.png    # flat-shaded preview
```

The OBJ has no UVs and no texture coordinates on purpose: the file is geometry and a
per-group colour, nothing that pretends to be a finished asset. To use it as a real mesh
asset: **File → 3D Importer** in Studio (OBJ, Y-up, studs), then move the imported
`MeshPart` under the parent you want. That step is a human action; the bridge never
uploads an asset.

## 6. The preview PNG

`render_preview_png` is a small flat-shaded, z-buffered, supersampled software renderer
(orthographic, 3/4 view). It renders the same vertices that go to Studio and to the OBJ,
so it is evidence about **the geometry**, never about what Studio accepted. It is
deterministic: same groups, same camera, same bytes.

Use it to decide whether a prop is worth building before spending a Studio job.

## 7. Verification matrix

| Claim | Status | How |
|---|---|---|
| every kind is a closed, consistently wound, positive-volume solid | **proven offline** | `test_meshgen.py` `is_closed` / `is_consistently_wound` / `signed_volume` |
| same arguments ⇒ same geometry | **proven offline** | `geometryHash` equality tests |
| OBJ vertices/faces agree with `stats` | **proven offline** | OBJ parser in the tests |
| preview is a well-formed deterministic PNG | **proven offline** | chunk/CRC and byte-equality tests |
| generated builder compiles, no undefined globals | **proven offline** | bundled `luau-compile` + `luau-analyze` |
| the tool reports files/unavailable/no-peer/unverified honestly | **proven offline** | stub peers in `test_meshgen.py` |
| a `MeshPart` appears in *your* place with the right size and material | **operator-verify** | build one with `mode:"studio"`, then `get_studio_state` / `export_geometry` on `Workspace.ArenaMeshes.<name>` |
| collision behaves the way the chosen `collisionFidelity` implies | **operator-verify** | playtest walk-into test, `run_playtest_scenario` |
| performance on the target device | **operator-verify** | `perf_audit`, `audit_3d_scene`, device playtest |
| 3D Importer accepts the OBJ and the scale is right | **operator-verify** | import once, compare `Size` to `stats.extents` |

No live Studio peer exists in this repository's CI, so nothing here claims a specific
Studio version renders these meshes. `mesh_capabilities` is the probe that answers it for
the peer you actually have.

## 8. Limits, stated plainly

- **No UVs, no textures, no normal maps.** One material and one `Color3` per part.
- **No boolean operations, no retopology, no smooth shading groups.** A group is flat
  shaded with per-face normals.
- **No rigging, skinning, animation, LODs or collision meshes** beyond Studio's
  `CollisionFidelity` modes.
- **No asset upload.** Meshes are runtime objects; persisting one as a cloud asset is an
  operator action (3D Importer / publishing), not a tool call.
- **Vertex budget**: 20,000 vertices / 40,000 triangles; the twelve recipes top out around
  2,600 triangles at `high`.
- **Inspector mode**: a read-only client can only use `mode:"file"`; the tool is visible but a
  Studio build is refused, exactly like any other write.
- **Naming is flat.** `parent` must be a dot path; names are sanitised rather than
  escaped, so a name full of punctuation collapses to underscores.
- **Mock peers lie politely.** A mock returns `value` without a mesh status, so the tool
  reports `unverified_response`. That is correct behaviour, not a bug to "fix".

## 9. Related

- `image_to_mesh` — when the source is a picture rather than a seed: silhouette
  reconstruction plus an optional skinned humanoid rig (`docs/IMAGE_TO_MESH.md`).
- `mesh_capabilities` — probe the peer before trusting `mode:"studio"`.
- `spawn_kit_mesh` / `spawn_prefab` / `import_rbxmx` — when a shipped mesh already exists.
- `scatter_props` — clone one generated model across a disk (generate first, scatter second).
- `audit_3d_scene`, `perf_audit`, `render_offline`, `capture_viewport` — verify the result.
- Skill: `.claude/skills/mesh-first-3d-building/SKILL.md`.
