# Animation tooling and open-source reference review

`build_animation_clip` is a separate, bounded authoring tool. It generates Luau on
the bridge host by default. It does not install an animation plugin, execute a
third-party plugin, or upload an Animation asset.

## Native authoring contract

The tool supports these `clipType` values:

- `keyframe_sequence`: generates `KeyframeSequence`, `Keyframe`, and hierarchical
  `Pose` instances. Pose names and parent links must match the target rig.
- `curve_animation`: generates hierarchical `CurveAnimation`, `Vector3Curve`,
  `FloatCurve`, and either `EulerRotationCurve` or `RotationCurve` channels.
- `property_tracks`: generates a ModuleScript runtime adapter for typed property
  channels. It is explicitly **not** a Roblox Animation asset.
- `combined`: generates separate native and property ModuleScripts. A combined
  result never hides the property adapter inside a native Animation clip.

Rig input is JSON-safe. `position` is in studs and `rotation` is an X/Y/Z Euler
triple in degrees. A key can instead provide `cframe` as the 12 components
returned by `CFrame:GetComponents()`: x, y, z, then R00 through R22. The generated
native code uses the corresponding 12-number `CFrame.new` constructor. For
`curve_animation`, `rotationEncoding='cframe'` creates `RotationCurve` keys;
their positional components are ignored and translation belongs in `Position`.
The default `rotationEncoding='euler'` creates `EulerRotationCurve` channels.

Curve key times are seconds. `Constant`, `Linear`, and `Cubic` map to
`Enum.KeyInterpolationMode`. Right tangents are accepted only for Cubic segments.
Euler channels use three per-axis tangents; `RotationCurveKey` uses one scalar
tangent. For KeyframeSequence Pose easing, deprecated `Cubic` input is
canonicalized to `CubicV2` with a warning; CurveAnimation continues to use the
`KeyInterpolationMode.Cubic` enum. The offline sampler is a deterministic
authoring preview, not a Roblox engine simulation.

### Euler units and playback verification

The generator converts degree-based Euler input and tangents with `math.rad`.
Roblox's CFrame angle constructors use radians, but the official
`EulerRotationCurve`/`FloatCurveKey` documentation does not explicitly state the
units of inserted Euler keys. Consequently, an offline Luau compile is **not**
evidence that those angle units are correct. Verify a non-zero rotation in a
live Studio preview before using the clip in a game. CFrame matrix input avoids
that particular inserted-Euler ambiguity, although `RotationCurve` uses its own
rotation interpolation rules.

`AnimationClipProvider:RegisterAnimationClip` creates a temporary ID for localized
Studio testing. Such IDs cannot be used outside Studio. Roblox requires an
uploaded Animation asset for normal game playback; this tool does not perform
that upload.

Native `previewInStudio` always registers the temporary clip and creates an
`Animation` instance. Without `previewAnimator`, it is registration-only and does
not start an `AnimationTrack`. Set `previewAnimator` to a dot path naming an
Animator, a Humanoid/AnimationController, or their containing rig to load and play
an `AnimationTrack` on that explicit target. The returned `previewMode` is
`registration_only` or `animation_track`; immediate `IsPlaying`/`Length` values
are reported as Studio results, not as visual or playtest verification.

Official API references consulted:

- https://create.roblox.com/docs/reference/engine/classes/KeyframeSequence.md
- https://create.roblox.com/docs/reference/engine/classes/Pose.md
- https://create.roblox.com/docs/reference/engine/classes/PoseBase.md
- https://create.roblox.com/docs/reference/engine/classes/CurveAnimation.md
- https://create.roblox.com/docs/reference/engine/classes/EulerRotationCurve.md
- https://create.roblox.com/docs/reference/engine/classes/RotationCurve.md
- https://create.roblox.com/docs/reference/engine/datatypes/CFrame.md
- https://create.roblox.com/docs/reference/engine/datatypes/FloatCurveKey.md
- https://create.roblox.com/docs/reference/engine/datatypes/RotationCurveKey.md
- https://create.roblox.com/docs/reference/engine/classes/AnimationClipProvider.md

## Reviewed open-source references

The review used source snapshots only. No third-party plugin was installed, no
privileged MCP passthrough was merged, and no plugin source was copied into the
bridge. The adapters normalize data and leave the generated Luau independently
reviewable. Animora, Eclipse, and extracted UIAnimator input is JSON only;
MyAnimator remains reference-only.

| Reference | Review result | Integration boundary |
|---|---|---|
| [Animora](https://github.com/Dofly2003/Animora-) | MIT. `Core/Serialize.luau` and `Core/Model.luau` define version 1 JSON with `version`, `tracks`, and `{t, cf, e, d}` keys. Camera and FOV tracks use `@Camera` and `@CameraFOV`; FOV is stored in CFrame.X. The saved format has no rig parent tree. | `source='animora'` accepts that JSON. Camera/FOV tracks become explicitly labeled runtime property adapters. Callers must supply `parents` for reliable native hierarchy. Unsupported easing is approximated with a warning. |
| [UIAnimatorV2](https://github.com/ok-liam/UIAnimatorV2) | MIT, but the reviewed snapshot is incomplete. Its typed number/vector/color/UDim2/boolean curve concepts were reviewed in `data/Serializer.lua` and the player. Strings/enums are not supported by that player, and its `SetLength` implementation sets `speed` rather than the clip length. | `source='ui_animator'` accepts an explicitly extracted, JSON-safe typed representation. It does not execute or import the ModuleScript player/serializer. |
| [Eclipse Animator MCP bridge](https://github.com/PraagyaLamsal/Eclipse-Animator-MCP) | The bridge snapshot is MIT, but its live integration is tied to exact Eclipse v1.0979 source anchors and a separately licensed AI bundle. It also exposes broad privileged Studio passthrough. Its data-only `get_animation`/`save_animation` JSON uses `keyframes[].poses`, with `pos` in studs and `rot` in degree-based XYZ angles. | `source='eclipse_mcp'`/`source='eclipse'` accepts that extracted JSON and converts poses to native tracks. Rig hierarchy must be supplied explicitly. No live Eclipse integration or privileged command bridge is executed or merged. |
| [MyAnimator](https://github.com/realllityyt/myanimator) | MIT. The reviewed snapshot contains native KeyframeSequence/CFrame conversion, quaternion math, blending, rig, and solver modules. The README refers to `Animator.lua`, but that file is absent from the fetched tree. It does not define a safe JSON export contract. | `source='myanimator'` is reference-only and rejected rather than guessed at. Native KeyframeSequence output can be consumed by a separately reviewed runtime if desired; no MyAnimator code is installed here. |

The reference snapshots were kept outside the repository under
`/tmp/arena-plugin-research/` during review; they are not runtime dependencies.

## Studio and destructive-action controls

`installInStudio` and `previewInStudio` require a connected **edit** peer and use
the existing job/confirmation policy. Installation writes the generated
ModuleScript(s) to `ReplicatedStorage`; combined clips use separate native and
property modules. Preview registers native temporary clip IDs, optionally plays
an explicitly targeted AnimationTrack, or samples the property adapter in Studio.
These operations are not a Roblox engine/playtest validation and do not upload an
Animation asset.

The bridge's offline checks can establish Luau syntax and filter known Roblox
globals. They cannot establish Roblox property availability, rig compatibility,
angle-unit behavior, asset upload success, or playback correctness. A live Studio
peer was not available during the initial implementation, so those checks remain
explicitly outstanding.
