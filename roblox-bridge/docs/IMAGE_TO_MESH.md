# Image → mesh → skinned rig — `image_to_mesh`

`generate_mesh` starts from a *kind* and a *seed*. `image_to_mesh` starts from a
**picture**: it measures the silhouette and rebuilds it as a closed, skinnable Roblox
mesh. One call carries the whole chain:

```
image bytes ──► mask ──► trimmed, symmetrised grid ──► solid mesh ──► humanoid rig ──► MeshPart + Bones
              (alpha / background / luma)   (≤96×96 cells)   (limbs/loft/…)   (18 bones, ≤3 influences)
```

Everything is computed on the bridge host by `roblox-bridge/imagemesh.py` — stdlib only,
no uploads, no network, no GPU, no neural weights. **Texturing is deliberately out of
this stage** (one material + the image's average colour; the manifest records a palette
for a later UV pass).

This is *silhouette reconstruction*, not a neural image-to-3D model. It will give you a
recognisable, chunky likeness of an upright figure — not a Tripo/Meshy-quality asset.
Section 8 states the ceiling plainly.

---

## 1. Quick start

```bash
BRIDGE=http://127.0.0.1:8077
mcp() { curl -sS -X POST "$BRIDGE/mcp" -H "Authorization: Bearer $BRIDGE_TOKEN" \
    -H 'Content-Type: application/json' \
    -d "{\"jsonrpc\":\"2.0\",\"id\":1,\"method\":\"tools/call\",\"params\":$1}"; }

# Files only — mask PNG, OBJ/MTL, preview, manifest. No Studio peer needed.
mcp '{"name":"image_to_mesh","arguments":{"filePath":"/tmp/hero.png","mode":"file"}}'

# Build a skinned model in the place: one execute_luau job, one Ctrl+Z.
mcp '{"name":"image_to_mesh","arguments":{"filePath":"/tmp/hero.png",
      "shape":"auto","rig":"auto","height":6,"position":[0,0,0]}}'

# A prop silhouette (wide, short) stays static automatically.
mcp '{"name":"image_to_mesh","arguments":{"base64Data":"…","shape":"inflate","rig":"auto"}}'
```

The payload has `source` (pixel size, resolved mask mode, coverage, average colour,
palette), `mesh` (`shape`, `stats`, `geometryHash`), `rig` (classification + bones +
skinning stats), `files`, `mode`, `studio`, `luau`, `texturing`, `warnings`,
`nextSteps`, and an inline preview PNG.

## 2. Masking

| `mask` | Foreground is… | Good for |
|---|---|---|
| `auto` (default) | alpha when the image has any transparency, else background key | almost everything |
| `alpha` | pixels with `alpha ≥ threshold` | cut-out PNGs, sprites |
| `background` | pixels whose colour is farther than `tolerance` from the median corner colour | solid-colour product shots |
| `luma` | pixels with `luma ≥ threshold` | light subject on a dark ground |

Then: trim to the bounding box, downsample to an occupancy grid (a cell is foreground at
≥45 % coverage, longest side ≤ `maxCells`), and mirror-symmetrise (the wider half wins).
An empty mask, a full-frame mask, or a downsample that erases the subject is an error with
a suggested fix — not a silent blob.

## 3. Shapes

| `shape` | Geometry | Reads as |
|---|---|---|
| `auto` (default) | `limbs` for upright figures, `inflate` otherwise | the sensible default |
| `limbs` | Zhang–Suen medial axis → one swept tube per branch, radius from the chamfer distance, rotation-minimising frames | a chunky figure with separate arms/legs |
| `inflate` | both sides of the silhouette displaced by a chamfer falloff | a solid pillow/statue of the silhouette |
| `relief` | flat back, puffed front | a plaque/badge |
| `loft` | one elliptical ring per row, width-smoothed | vases, bottles, columns, bodies of revolution |
| `lathe` | circular revolve of the half-width profile | symmetrical vessels |
| `extrude` | flat prism of the silhouette | signage, flat props |

`depth` is a **depth-to-body-width ratio** (median row width, so a T-pose does not become
a slab as deep as the arms are wide). Every mesh is closed, consistently wound and
positive-volume; caps are written without ceremony and repaired by `orient_consistently`.

`limbs` falls back to `loft`/`inflate` when the medial axis is degenerate (a solid
rectangle thins to a stub that can point either way — a bar becomes a cylinder, not a
disc).

## 4. The rig

`classify` calls a silhouette **humanoid** when `height/width ≥ 1.6` and grid fill
`≥ 0.18`; everything else is **static**. `rig: "auto"` follows that, `rig: "humanoid"`
forces a skeleton, `rig: "static"` never builds one.

The humanoid skeleton is fixed and proportioned from the measured silhouette (18 bones):

```
Root → Hips → Spine → Chest → Neck → Head
                 ├→ LeftShoulder  → LeftElbow  → LeftWrist
                 ├→ RightShoulder → RightElbow → RightWrist
                 ├→ LeftHip  → LeftKnee  → LeftAnkle
                 └→ RightHip → RightKnee → RightAnkle
```

Weights are inverse distance to the bone *segment*, restricted to the nearest bone plus
its parent and children, at most three influences, normalised to 1.0. That is the
documented-illustrative approach from Roblox's skinning beta, not a production solver —
`test_imagemesh.py` asserts the adjacency and normalisation invariants, and the docs say
plainly that it is a starting rig.

Static builds emit no bone code at all: `skinStatus = "not_requested"`.

## 5. Studio sink

The builder is one `execute_luau` job, so the whole result is a single Ctrl+Z. It:

1. checks `CreateEditableMesh`, `CreateMeshPartAsync` and `Content.fromObject` and returns
   `editable_mesh_unavailable` rather than guessing from a version string;
2. adds every vertex, triangle and per-face normal;
3. adds bones with `AddBone{Name, ParentId, CFrame}` — the CFrame is the bind pose in
   **mesh-local space**, exactly as the engine docs specify — then `SetVertexBones`
   **before** `SetVertexBoneWeights` (the order the API requires);
4. converts with `Content.fromObject` → `CreateMeshPartAsync`, sets
   name/material/colour/anchoring/collision/render fidelity;
5. mirrors the skeleton as `Bone` instances under the MeshPart (`Position` relative to
   the parent bone) plus an `AnimationController`/`Animator`;
6. returns `created_skinned`, `created`, `editable_mesh_unavailable`, `failed`, with
   `skin` = `skinned` / `not_requested` / `bones_unavailable` / `skinning_failed: …`.

`studio.status` otherwise matches `generate_mesh`: `unverified_response`,
`confirmation_required`, `no_peer_or_error`, `skipped`. Only `created_skinned` and
`created` mean a MeshPart exists.

The source is syntax-checked (and scanned for undefined globals) before it leaves the
host; a syntax error is a `ValueError`, never a failed job.

## 6. File sink

Under `$BRIDGE_STATE_DIR/meshes/` (git-ignored):

```
image-limbs-994v-c8715afb.obj          # Y-up, studs, outward winding
image-limbs-994v-c8715afb.mtl
image-limbs-994v-c8715afb-mask.png     # what the reconstruction actually saw
image-limbs-994v-c8715afb-preview.png  # flat-shaded preview
image-limbs-994v-c8715afb.json         # manifest: analysis, mesh, rig, palette, texturing state
```

The mask PNG is the honest artifact to look at first: if the mask is wrong, the mesh is
wrong, and no amount of tessellation fixes it.

## 7. Parameters

| Argument | Default | Notes |
|---|---|---|
| image source | — | one of `filePath`, `base64Data`, `imageUrl`, `repoAsset`, `proceduralPreset` |
| `shape` | `auto` | `auto` / `limbs` / `inflate` / `relief` / `loft` / `lathe` / `extrude` |
| `rig` | `auto` | `auto` / `humanoid` / `static` |
| `mask` | `auto` | `auto` / `alpha` / `background` / `luma` |
| `threshold`, `tolerance` | `0.5`, `0.12` | mask cut-off / background-key radius |
| `height` | `6` | longest dimension in studs (1–64); the mesh rests on `y = 0` |
| `depth` | `0.6` | depth ÷ median body width (0.05–2.0) |
| `detail` | `medium` | `low` / `medium` / `high` segments |
| `maxCells` | `40` | silhouette grid resolution (8–96); higher keeps fingers and props sharper |
| `smooth` | `2` | Laplacian passes (0–3) |
| `mode` | `auto` | `auto` / `studio` / `file` |
| `parent`, `name`, `position`, `rotationY` | `Workspace.ArenaMeshes`, `ImageMesh_<stem>`, `[0,0,0]`, `0` | placement |
| `collisionFidelity`, `renderFidelity`, `anchored`, `canCollide`, `castShadow`, `replaceExisting` | as `generate_mesh` | build properties |
| `saveFiles`, `width`, `heightPixels` | `true`, `512`, `512` | artifacts + preview size (64–1280) |

`geometryHash` (mesh) and `pipeline_hash` (analysis + mesh + bones) make a result
quotable and reproducible.

## 8. Limits, stated plainly

- **Quality ceiling.** Silhouette reconstruction cannot invent the back of a head, a
  nose, or a sword's cross-section. Expect a blocky, front-derived likeness at
  `maxCells ≥ 60`, and a coarse one below that. Tripo-class output needs neural weights
  (SF3D / Hunyuan3D / Tripo itself) on a machine with egress and a GPU; this build
  deliberately does not pretend otherwise.
- **No texturing, no UVs.** One material and the average colour per part; the palette is
  recorded so a UV/texture stage has an input. Texturing was explicitly deferred.
- **The rig is a starting point.** Inverse-distance weights over adjacent bones will
  pinch at shoulders and hips on extreme poses; the skeleton is proportioned, not
  fitted to the medial axis.
- **One image, one view.** Symmetry is assumed (mirror-symmetrised). Occlusion, shadows
  and busy backgrounds all degrade the mask.
- **No mesh asset upload.** A Studio MeshPart is a runtime object; publishing one is an
  operator action (3D Importer / publishing), never a tool call.
- **Budgets.** 4 MP input, 24 MiB image, 96-cell grid, 20k vertices / 40k triangles.
- **Mock peers lie politely.** A stub that returns no mesh status is reported as
  `unverified_response`. That is correct.

## 9. Verification matrix

| Claim | Status | How |
|---|---|---|
| every shape is closed, consistently wound, positive volume | **proven offline** | `test_imagemesh.py` `is_closed` / `is_consistently_wound` / `signed_volume` |
| a figure classifies humanoid, a prop does not | **proven offline** | synthetic fixtures + classification assertions |
| weights are ≤3, sum to 1, and only touch the nearest bone and its neighbours | **proven offline** | adjacency test over every vertex |
| the same image gives the same mesh and the same pipeline hash | **proven offline** | hash equality, grid-sensitivity test |
| the generated Luau compiles with no undefined globals for both rigs | **proven offline** | bundled `luau-compile` + `luau-analyze` |
| `SetVertexBones` precedes `SetVertexBoneWeights` | **proven offline** | source order assertion |
| file mode writes every artifact it advertises | **proven offline** | stub-free test with a temp `BRIDGE_STATE_DIR` |
| a MeshPart and Bones appear in *your* place | **operator-verify** | run `mode:"studio"`, then `export_geometry` / `get_studio_state` |
| the skin deforms plausibly when animated | **operator-verify** | publish a test animation, or pose the bones in Studio |
| the mask is right for *your* image | **operator-verify** | open `<stem>-mask.png` from the file sink |

## 10. Related

- `generate_mesh` — procedural props when there is no picture.
- `import_image` / `generate_procedural_image` — produce or store an image first; the same
  source arguments are accepted here.
- `mesh_capabilities` — probe EditableMesh/bone support before trusting `mode:"studio"`.
- `export_geometry`, `render_offline`, `capture_viewport`, `audit_3d_scene` — check the
  result.
- `docs/MESH.md` — the prop generator this pipeline reuses (`Mesh`, `orient_consistently`,
  `obj_text`, `render_preview_png`).
