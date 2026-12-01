#!/usr/bin/env python3
"""imagemesh.py — image → mesh → skinned rig, deterministically, offline.

This is the "generate something from a picture" half of the bridge: a single
image goes in, a closed textured-less mesh and a humanoid-style bone rig come
out. No GPU, no model weights, no network — the geometry is derived from the
silhouette, which is why the honest description is *stylised reconstruction*,
not neural photogrammetry. docs/IMAGE_TO_MESH.md states the ceiling.

The pipeline, each stage independently inspectable:

  analyse()      decode → mask (alpha / luma / background key) → trim → downsample
                 to an occupancy grid → silhouette metrics (coverage, aspect,
                 symmetry, row spans) → average colour
  build_shape()  loft (elliptical cross-sections), relief (puffed extrusion with
                 chamfer depth), lathe (revolve the half-width profile), extrude
                 (flat prism) — all closed, outward-wound solids in studs
  build_rig()    classify silhouette → humanoid bone tree (16 joints) or static →
                 inverse-distance skin weights restricted to adjacent bones
  build_luau()   EditableMesh + AddBone/SetVertexBones/SetVertexBoneWeights +
                 CreateMeshPartAsync + mirrored Bone instances + Animator

Texturing is deliberately absent in this build: the user deferred it. The module
still records the source's average colour and an 8-colour palette so a later UV
atlas stage has something to work from, and every part is created with one
material and one colour, which is exactly what an untiled MeshPart can show.
"""

from __future__ import annotations

import hashlib
import json
import math

import meshgen

SCHEMA = "arena-image-mesh/1"
UNIT = "studs"

SHAPES = ("auto", "limbs", "inflate", "loft", "relief", "lathe", "extrude")
RIGS = ("auto", "humanoid", "static")
MASKS = ("auto", "alpha", "luma", "background")
DETAILS = ("low", "medium", "high")
SINKS = ("auto", "studio", "file")

MAX_PIXELS = 4_000_000
MAX_CELLS = 96
MAX_IMAGE_BYTES = 24 * 1024 * 1024

_DETAIL = {
    "low": {"segments": 10, "smooth": 0},
    "medium": {"segments": 16, "smooth": 1},
    "high": {"segments": 24, "smooth": 2},
}

#: Bone lengths/offsets as fractions of the model height, measured from the feet.
#: They are deliberately conventional (a stylised humanoid) rather than learned;
#: `humanoid_skeleton()` clamps the lateral offsets to the actual silhouette so a
#: narrow figure does not grow arms outside its own body.
_BONES = (
    # name, parent, y fraction, x fraction (of half-width), tail y fraction
    ("Root", None, 0.02, 0.0, 0.50),
    ("Hips", "Root", 0.50, 0.0, 0.58),
    ("Spine", "Hips", 0.58, 0.0, 0.70),
    ("Chest", "Spine", 0.70, 0.0, 0.78),
    ("Neck", "Chest", 0.80, 0.0, 0.86),
    ("Head", "Neck", 0.86, 0.0, 1.00),
    ("LeftShoulder", "Chest", 0.78, -0.62, 0.66),
    ("LeftElbow", "LeftShoulder", 0.66, -0.80, 0.55),
    ("LeftWrist", "LeftElbow", 0.55, -0.88, 0.44),
    ("RightShoulder", "Chest", 0.78, 0.62, 0.66),
    ("RightElbow", "RightShoulder", 0.66, 0.80, 0.55),
    ("RightWrist", "RightElbow", 0.55, 0.88, 0.44),
    ("LeftHip", "Hips", 0.50, -0.34, 0.28),
    ("LeftKnee", "LeftHip", 0.28, -0.36, 0.07),
    ("LeftAnkle", "LeftKnee", 0.07, -0.36, 0.00),
    ("RightHip", "Hips", 0.50, 0.34, 0.28),
    ("RightKnee", "RightHip", 0.28, 0.36, 0.07),
    ("RightAnkle", "RightKnee", 0.07, 0.36, 0.00),
)

BONE_NAMES = tuple(b[0] for b in _BONES)


# --------------------------------------------------------------------------- #
# image → mask → metrics
# --------------------------------------------------------------------------- #

def _luma(r, g, b):
    return (0.2126 * r + 0.7152 * g + 0.0722 * b) / 255.0


def decode_image_bytes(data: bytes, filename_hint: str = "image.png"):
    """Decode PNG/BMP bytes to (width, height, rgba bytearray) via image_pipeline."""
    from image_pipeline import decode_any_to_rgba

    width, height, rgba = decode_any_to_rgba(data, filename_hint)
    if width * height > MAX_PIXELS:
        raise ValueError(
            f"image is {width}x{height} ({width * height} pixels); the cap is {MAX_PIXELS}. "
            "Downscale it first.")
    return width, height, rgba


def _pixel(rgba, width, x, y):
    i = (y * width + x) * 4
    return rgba[i], rgba[i + 1], rgba[i + 2], rgba[i + 3]


def _corner_background(rgba, width, height):
    """Median-ish colour of the four corners: the usual "key" for a product shot."""
    samples = [_pixel(rgba, width, x, y)[:3] for x in (0, width - 1) for y in (0, height - 1)]
    return tuple(sorted(s[k] for s in samples)[len(samples) // 2] for k in range(3))


def _has_alpha(rgba, width, height):
    step = max(1, (width * height) // 20000)
    for i in range(0, width * height, step):
        if rgba[i * 4 + 3] < 250:
            return True
    return False


def extract_mask(rgba, width, height, mode="auto", threshold=0.5, tolerance=0.12):
    """Return a bytearray of 0/1, length width*height, foreground = 1."""
    mode = (mode or "auto").strip().lower()
    if mode not in MASKS:
        raise ValueError(f"mask must be one of {MASKS}")
    if not (0.0 <= float(threshold) <= 1.0):
        raise ValueError("threshold must be within 0..1")
    tolerance = max(0.0, min(1.0, float(tolerance)))

    if mode == "auto":
        mode = "alpha" if _has_alpha(rgba, width, height) else "background"

    key = _corner_background(rgba, width, height) if mode == "background" else None
    mask = bytearray(width * height)
    count = 0
    for y in range(height):
        row = y * width
        for x in range(width):
            r, g, b, a = _pixel(rgba, width, x, y)
            if mode == "alpha":
                fg = (a / 255.0) >= float(threshold)
            elif mode == "luma":
                fg = _luma(r, g, b) >= float(threshold)
            else:  # background keying
                dist = math.sqrt(((r - key[0]) / 255.0) ** 2 + ((g - key[1]) / 255.0) ** 2
                                 + ((b - key[2]) / 255.0) ** 2)
                # A transparent pixel is background no matter what colour it carries.
                fg = dist > tolerance and a >= 16
            if fg:
                mask[row + x] = 1
                count += 1
    if count == 0:
        raise ValueError("the mask is empty - try another `mask` mode, a lower `threshold`, "
                         "or an image with an alpha channel")
    if count == width * height:
        raise ValueError("the mask selected the entire image - try `mask: 'alpha'` or a "
                         "different `threshold`")
    return mask


def _trim(mask, width, height):
    min_x, min_y, max_x, max_y = width, height, -1, -1
    for y in range(height):
        row = y * width
        for x in range(width):
            if mask[row + x]:
                if x < min_x:
                    min_x = x
                if x > max_x:
                    max_x = x
                if y < min_y:
                    min_y = y
                if y > max_y:
                    max_y = y
    if max_x < 0:
        raise ValueError("the mask is empty")
    return min_x, min_y, max_x + 1, max_y + 1


def _downsample(mask, width, height, box, max_cells):
    """Occupancy grid in cell units. A cell is foreground at >= 45% coverage."""
    cell_w = max(1, math.ceil((box[2] - box[0]) / max_cells))
    cell_h = max(1, math.ceil((box[3] - box[1]) / max_cells))
    cells = max(1, math.ceil((box[2] - box[0]) / cell_w))
    rows = max(1, math.ceil((box[3] - box[1]) / cell_h))
    grid = bytearray(cells * rows)
    for cy in range(rows):
        for cx in range(cells):
            hits = total = 0
            for y in range(box[1] + cy * cell_h, min(box[3], box[1] + (cy + 1) * cell_h)):
                row = y * width
                for x in range(box[0] + cx * cell_w, min(box[2], box[0] + (cx + 1) * cell_w)):
                    total += 1
                    if mask[row + x]:
                        hits += 1
            if total and hits / total >= 0.45:
                grid[cy * cells + cx] = 1
    if not any(grid):
        raise ValueError("downsampling erased the silhouette; lower `maxCells` detail or raise `threshold`")
    return grid, cells, rows


def _mirror(grid, cells, rows):
    """Union the silhouette with its mirror image: a cheap, honest symmetrisation."""
    out = bytearray(grid)
    for y in range(rows):
        row = y * cells
        for x in range(cells):
            if grid[row + x] or grid[row + (cells - 1 - x)]:
                out[row + x] = 1
    return out


def _row_spans(grid, cells, rows):
    spans = []
    for y in range(rows):
        row = y * cells
        xs = [x for x in range(cells) if grid[row + x]]
        spans.append((xs[0], xs[-1] + 1) if xs else (0, 0))
    return spans


def _row_centre_width(spans, cells):
    out = []
    for left, right in spans:
        out.append(((left + right) / 2.0, max(0.0, (right - left) / 2.0)))
    return out


def _symmetry_score(grid, cells, rows):
    hits = total = 0
    for y in range(rows):
        row = y * cells
        for x in range(cells // 2):
            a, b = grid[row + x], grid[row + (cells - 1 - x)]
            total += 1
            if a == b:
                hits += 1
    return round(hits / total, 3) if total else 1.0


def _dominant_colour(rgba, width, height, mask):
    """Average foreground colour plus a small palette (for a later texture stage)."""
    totals = [0, 0, 0]
    count = 0
    palette = {}
    for y in range(height):
        row = y * width
        for x in range(width):
            if not mask[row + x]:
                continue
            r, g, b, a = _pixel(rgba, width, x, y)
            if a < 16:
                continue
            totals[0] += r
            totals[1] += g
            totals[2] += b
            count += 1
            if (x + y) % 7 == 0:  # sparse palette sample, deterministic
                key = (r // 32, g // 32, b // 32)
                palette[key] = palette.get(key, 0) + 1
    average = [round(c / count) for c in totals] if count else [163, 162, 165]
    top = sorted(palette.items(), key=lambda kv: (-kv[1], kv[0]))[:8]
    colours = [[k[0] * 32 + 16, k[1] * 32 + 16, k[2] * 32 + 16] for k, _ in top]
    return average, colours


def analyse(rgba, width, height, *, mask="auto", threshold=0.5, tolerance=0.12,
            symmetry=True, trim=True, max_cells=40):
    """Mask + geometry metrics. Deterministic for the same pixels and options."""
    max_cells = int(max_cells)
    if not (8 <= max_cells <= MAX_CELLS):
        raise ValueError(f"maxCells must be between 8 and {MAX_CELLS}")
    requested_mask = (mask or "auto").strip().lower()
    resolved_mask = requested_mask
    if resolved_mask == "auto":
        resolved_mask = "alpha" if _has_alpha(rgba, width, height) else "background"
    full = extract_mask(rgba, width, height, mode=resolved_mask, threshold=threshold, tolerance=tolerance)
    box = _trim(full, width, height) if trim else (0, 0, width, height)
    box = (max(0, box[0]), max(0, box[1]), min(width, box[2]), min(height, box[3]))
    grid, cells, rows = _downsample(full, width, height, box, max_cells)
    if symmetry:
        grid = _mirror(grid, cells, rows)
    spans = _row_spans(grid, cells, rows)
    filled = sum(grid)
    mask_pixels = sum(full)
    average, palette = _dominant_colour(rgba, width, height, full)
    return {
        "source": {"width": width, "height": height},
        "mask": {
            "mode": resolved_mask, "requested": requested_mask,
            "threshold": float(threshold), "tolerance": float(tolerance),
            "box": list(box), "pixels": mask_pixels,
            "coverage": round(mask_pixels / (width * height), 4),
        },
        "grid": {"cells": cells, "rows": rows, "occupancy": filled,
                 "fill": round(filled / (cells * rows), 3)},
        "spans": spans,
        "rowCentreWidth": _row_centre_width(spans, cells),
        "aspect": round((box[3] - box[1]) / max(1, box[2] - box[0]), 3),
        "symmetry": _symmetry_score(grid, cells, rows),
        "colour": {"average": average, "palette": palette},
        "symmetrised": bool(symmetry),
        "_grid": bytes(grid),
        "_cells": cells,
        "_rows": rows,
    }


def public_analysis(analysis):
    """The JSON-safe view: the raw grid stays out of tool responses."""
    return {k: v for k, v in analysis.items() if not k.startswith("_")}


# --------------------------------------------------------------------------- #
# shape reconstruction
# --------------------------------------------------------------------------- #

def _scale_to_height(points, height):
    ys = [p[1] for p in points]
    xs = [p[0] for p in points]
    zs = [p[2] for p in points]
    span_y = max(1e-9, max(ys) - min(ys))
    scale = height / span_y
    cx = (min(xs) + max(xs)) / 2.0
    cz = (min(zs) + max(zs)) / 2.0
    base = min(ys)
    return [(round((x - cx) * scale, 4), round((y - base) * scale, 4), round((z - cz) * scale, 4))
            for x, y, z in points]


def _grid_points(analysis, height, depth, segments):
    """Shared cell-space → studs mapping: x width, y up, z depth."""
    cells, rows = analysis["_cells"], analysis["_rows"]
    cell = height / max(1, rows)
    # `depth` is a depth-to-body-width ratio. Using the *median* row width (not the
    # widest row) keeps a T-pose from producing a slab as deep as the arms are wide.
    widths = sorted((right - left) * cell for left, right in analysis["spans"] if right > left)
    reference = widths[len(widths) // 2] if widths else height * 0.25
    depth_studs = max(0.05, depth * reference)
    return cells, rows, cell, depth_studs


def _loft(analysis, height, depth, detail):
    cells, rows, cell, depth_studs = _grid_points(analysis, height, depth, detail["segments"])
    segments = detail["segments"]
    spans = analysis["spans"]
    widths = [max(0.02, (right - left) / 2.0 * cell) for left, right in spans]
    # A row-span profile is spiky at shoulders and hands. Smooth it, then clamp the
    # bulge to 1.35x the median so a T-pose does not become a totem.
    window = max(1, rows // 7)
    smoothed = []
    for i in range(rows):
        lo, hi = max(0, i - window), min(rows, i + window + 1)
        smoothed.append(sum(widths[lo:hi]) / (hi - lo))
    median = sorted(smoothed)[len(smoothed) // 2] or 0.06
    widths = [max(0.06, min(w, median * 1.35)) for w in smoothed]
    centres = [((left + right) / 2.0 - cells / 2.0) * cell for left, right in spans]
    mesh = meshgen.Mesh()
    rings = []
    for row in range(rows):
        half = max(0.06, widths[row])
        cz = max(0.06, 0.5 * depth_studs)
        ring = []
        for i in range(segments):
            a = 2.0 * math.pi * i / segments
            ring.append(mesh.vertex((centres[row] + math.cos(a) * half,
                                     (row + 0.5) * cell,
                                     math.sin(a) * cz)))
        rings.append(ring)
    for row in range(rows - 1):
        for i in range(segments):
            j = (i + 1) % segments
            mesh.quad(rings[row][i], rings[row][j], rings[row + 1][j], rings[row + 1][i])
    # end caps as fans to a centre point
    bottom = mesh.vertex((centres[0], 0.0, 0.0))
    top = mesh.vertex((centres[-1], rows * cell, 0.0))
    for i in range(segments):
        j = (i + 1) % segments
        mesh.tri(bottom, rings[0][j], rings[0][i])
        mesh.tri(top, rings[-1][i], rings[-1][j])
    return mesh, "Loft"


def _lathe(analysis, height, depth, detail):
    cells, rows, cell, depth_studs = _grid_points(analysis, height, depth, detail["segments"])
    segments = detail["segments"]
    spans = analysis["spans"]
    mesh = meshgen.Mesh()
    rings = []
    for row in range(rows):
        left, right = spans[row]
        half = max(0.06, (right - left) / 2.0 * cell)
        ring = []
        for i in range(segments):
            a = 2.0 * math.pi * i / segments
            ring.append(mesh.vertex((math.cos(a) * half, (row + 0.5) * cell, math.sin(a) * half)))
        rings.append(ring)
    for row in range(rows - 1):
        for i in range(segments):
            j = (i + 1) % segments
            mesh.quad(rings[row][i], rings[row][j], rings[row + 1][j], rings[row + 1][i])
    bottom = mesh.vertex((0.0, 0.0, 0.0))
    top = mesh.vertex((0.0, rows * cell, 0.0))
    for i in range(segments):
        j = (i + 1) % segments
        mesh.tri(bottom, rings[0][j], rings[0][i])
        mesh.tri(top, rings[-1][i], rings[-1][j])
    return mesh, "Lathe"


def _chamfer(cells, rows, grid):
    """Distance (in cells) from each foreground cell to the nearest background."""
    inf = float("inf")
    dist = [0.0 if not grid[i] else inf for i in range(cells * rows)]
    # forward pass
    for y in range(rows):
        for x in range(cells):
            i = y * cells + x
            if dist[i] == inf:
                best = inf
                if x > 0:
                    best = min(best, dist[i - 1] + 1.0)
                if y > 0:
                    best = min(best, dist[i - cells] + 1.0)
                if x > 0 and y > 0:
                    best = min(best, dist[i - cells - 1] + 1.4142)
                if x < cells - 1 and y > 0:
                    best = min(best, dist[i - cells + 1] + 1.4142)
                dist[i] = best
    # backward pass
    for y in range(rows - 1, -1, -1):
        for x in range(cells - 1, -1, -1):
            i = y * cells + x
            best = dist[i]
            if x < cells - 1:
                best = min(best, dist[i + 1] + 1.0)
            if y < rows - 1:
                best = min(best, dist[i + cells] + 1.0)
            if x < cells - 1 and y < rows - 1:
                best = min(best, dist[i + cells + 1] + 1.4142)
            if x > 0 and y < rows - 1:
                best = min(best, dist[i + cells - 1] + 1.4142)
            dist[i] = best
    return dist


def _plate(analysis, height, depth, detail, mode="relief"):
    """Relief (flat back), extrude (flat slab) or inflate (both sides puffed).

    `inflate` is the one that reads as a solid from any angle: front and back are
    both displaced by the chamfer distance, so the silhouette is preserved while
    the object gains a rounded, pillow-like body.
    """
    puff = mode in ("relief", "inflate")
    cells, rows, cell, depth_studs = _grid_points(analysis, height, depth, detail["segments"])
    grid = analysis["_grid"]
    dist = _chamfer(cells, rows, grid)
    peak = max(dist) or 1.0

    def relief_z(cx, cy):
        # average distance of the four cells touching this lattice corner
        total = 0.0
        hits = 0
        for dx, dy in ((-1, -1), (0, -1), (-1, 0), (0, 0)):
            x, y = cx + dx, cy + dy
            if 0 <= x < cells and 0 <= y < rows and grid[y * cells + x]:
                total += dist[y * cells + x]
                hits += 1
        if not puff or not hits:
            return 0.0
        t = total / hits / peak
        t = math.sqrt(max(0.0, min(1.0, t)))  # spherical-ish falloff, not a cone
        return depth_studs * (0.10 + 0.90 * t)

    def front_z(cx, cy):
        return depth_studs * 0.5 if not puff else relief_z(cx, cy)

    def back_z(cx, cy):
        return -depth_studs * 0.5 if not puff else (-relief_z(cx, cy) if mode == "inflate" else 0.0)

    mesh = meshgen.Mesh()
    front, back = {}, {}

    def v(layer, cx, cy):
        book = front if layer == "f" else back
        key = (cx, cy)
        if key in book:
            return book[key]
        z = front_z(cx, cy) if layer == "f" else back_z(cx, cy)
        book[key] = mesh.vertex((cx * cell, cy * cell, z))
        return book[key]

    for y in range(rows):
        for x in range(cells):
            if not grid[y * cells + x]:
                continue
            f = [v("f", x, y), v("f", x + 1, y), v("f", x + 1, y + 1), v("f", x, y + 1)]
            b = [v("b", x, y), v("b", x + 1, y), v("b", x + 1, y + 1), v("b", x, y + 1)]
            mesh.quad(f[0], f[1], f[2], f[3])
            mesh.quad(b[0], b[3], b[2], b[1])
            # walls on each cell edge that faces background or the grid border
            for (nx, ny), pair in (
                ((0, -1), (0, 1)), ((0, 1), (2, 3)), ((-1, 0), (0, 3)), ((1, 0), (1, 2)),
            ):
                ox, oy = x + nx, y + ny
                if 0 <= ox < cells and 0 <= oy < rows and grid[oy * cells + ox]:
                    continue
                a, b_ = pair
                mesh.quad(f[a], f[b_], b[b_], b[a])
    name = {"relief": "Relief", "extrude": "Extrude", "inflate": "Inflate"}[mode]
    return mesh, name


def _thin(grid, cells, rows, max_iterations=400):
    """Zhang-Suen thinning: the silhouette's medial axis, one cell wide.

    A silhouette plus a distance transform is enough to place limbs: the medial
    axis is where the figure is thickest, which is where a limb's centre line is.
    """
    img = [[1 if grid[y * cells + x] else 0 for x in range(cells)] for y in range(rows)]

    def neighbours(x, y):
        return [img[y - 1][x], img[y - 1][x + 1], img[y][x + 1], img[y + 1][x + 1],
                img[y + 1][x], img[y + 1][x - 1], img[y][x - 1], img[y - 1][x - 1]]

    for _ in range(max_iterations):
        changed = False
        for step in (0, 1):
            removals = []
            for y in range(1, rows - 1):
                for x in range(1, cells - 1):
                    if not img[y][x]:
                        continue
                    p2, p3, p4, p5, p6, p7, p8, p9 = neighbours(x, y)
                    count = p2 + p3 + p4 + p5 + p6 + p7 + p8 + p9
                    if not (2 <= count <= 6):
                        continue
                    transitions = sum(1 for a, b in ((p2, p3), (p3, p4), (p4, p5), (p5, p6),
                                                     (p6, p7), (p7, p8), (p8, p9), (p9, p2))
                                      if a == 0 and b == 1)
                    if transitions != 1:
                        continue
                    if step == 0:
                        if p2 * p4 * p6 or p4 * p6 * p8:
                            continue
                    else:
                        if p2 * p4 * p8 or p2 * p6 * p8:
                            continue
                    removals.append((x, y))
            for x, y in removals:
                img[y][x] = 0
            changed = changed or bool(removals)
        if not changed:
            break
    return [(x, y) for y in range(rows) for x in range(cells) if img[y][x]]


def _skeleton_paths(points):
    """Group medial-axis pixels into polylines between endpoints and junctions."""
    index = {p: i for i, p in enumerate(points)}
    neighbours = {p: [] for p in points}
    for x, y in points:
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                if dx == 0 and dy == 0:
                    continue
                q = (x + dx, y + dy)
                if q in index:
                    neighbours[(x, y)].append(q)
    nodes = [p for p in points if len(neighbours[p]) != 2]
    visited = set()
    paths = []
    for start in nodes:
        for nxt in neighbours[start]:
            key = (start, nxt)
            if key in visited:
                continue
            path = [start, nxt]
            visited.add(key)
            visited.add((nxt, start))
            current, previous = nxt, start
            while current not in nodes:
                step = [q for q in neighbours[current] if q != previous]
                if not step:
                    break
                previous, current = current, step[0]
                visited.add((previous, current))
                visited.add((current, previous))
                path.append(current)
            paths.append(path)
    if not paths and points:  # a loop with no endpoints/junctions
        paths.append(list(points))
    # keep only meaningful branches (a single pixel is noise)
    return [p for p in paths if len(p) >= 2]


def _cross(a, b):
    return (a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0])


def _normalize(v):
    length = math.sqrt(sum(c * c for c in v))
    if length <= 1e-9:
        return (0.0, 1.0, 0.0)
    return tuple(c / length for c in v)


def _tube(mesh, path, radii, segments, cell, rows, z_scale=1.0):
    """Sweep a ring along a polyline with a rotation-minimizing frame.

    A frame built from a fixed world-up flips 180 degrees when the tangent passes
    through vertical, which twists the ring and sprays triangles across the model.
    Parallel transport carries the previous ring's side vector forward by the
    smallest rotation instead, so bends stay clean.
    """
    if len(path) < 2 or len(radii) != len(path):
        return
    centres = [((x + 0.5) * cell - 0.0, (rows - y - 0.5) * cell, 0.0) for x, y in path]
    tangents = []
    for i in range(len(centres)):
        nxt = centres[min(i + 1, len(centres) - 1)]
        prv = centres[max(i - 1, 0)]
        tangents.append(_normalize((nxt[0] - prv[0], nxt[1] - prv[1], nxt[2] - prv[2])))
    # Push the end rings half a radius past the axis tip so a limb joint closes
    # against the torso tube instead of leaving a notch.
    head_radius = radii[0] * 0.6
    tail_radius = radii[-1] * 0.6
    centres[0] = tuple(centres[0][k] - tangents[0][k] * head_radius for k in range(3))
    centres[-1] = tuple(centres[-1][k] + tangents[-1][k] * tail_radius for k in range(3))

    up = (0.0, 1.0, 0.0) if abs(tangents[0][1]) < 0.9 else (1.0, 0.0, 0.0)
    side = _normalize(_cross(tangents[0], up))
    rings = []
    for i, centre in enumerate(centres):
        if i:
            previous, tangent = tangents[i - 1], tangents[i]
            axis = _cross(previous, tangent)
            sin_angle = math.sqrt(sum(c * c for c in axis))
            cos_angle = max(-1.0, min(1.0, sum(a * b for a, b in zip(previous, tangent, strict=False))))
            if sin_angle > 1e-6:
                axis = tuple(c / sin_angle for c in axis)
                # Rodrigues' rotation of `side` about `axis` by the bend angle.
                angle = math.atan2(sin_angle, cos_angle)
                cos_a, sin_a = math.cos(angle), math.sin(angle)
                dot = sum(a * b for a, b in zip(axis, side, strict=False))
                cross_v = _cross(axis, side)
                side = tuple(side[k] * cos_a + cross_v[k] * sin_a + axis[k] * dot * (1.0 - cos_a)
                             for k in range(3))
                side = _normalize(side)
        frame = _normalize(_cross(tangents[i], side))
        radius = max(0.02, radii[i])
        ring = []
        for k in range(segments):
            a = 2.0 * math.pi * k / segments
            ca, sa = math.cos(a) * radius, math.sin(a) * radius
            ring.append(mesh.vertex((
                centre[0] + side[0] * ca + frame[0] * sa,
                centre[1] + side[1] * ca + frame[1] * sa,
                (centre[2] + side[2] * ca + frame[2] * sa) * z_scale)))
        rings.append(ring)
    for i in range(len(rings) - 1):
        for k in range(segments):
            j = (k + 1) % segments
            mesh.quad(rings[i][k], rings[i][j], rings[i + 1][j], rings[i + 1][k])
    start_centre = mesh.vertex((centres[0][0], centres[0][1], centres[0][2] * z_scale))
    end_centre = mesh.vertex((centres[-1][0], centres[-1][1], centres[-1][2] * z_scale))
    for k in range(segments):
        j = (k + 1) % segments
        mesh.tri(start_centre, rings[0][j], rings[0][k])
        mesh.tri(end_centre, rings[-1][k], rings[-1][j])


def _limbs(analysis, height, depth, detail):
    """Medial-axis reconstruction: one tube per limb branch.

    This is the mode that keeps a figure readable — arms, legs, neck and head stay
    separate tubes instead of melting into the row-span loft.
    """
    cells, rows = analysis["_cells"], analysis["_rows"]
    grid = analysis["_grid"]
    # Thinning only erodes pixels with a background neighbour, and `analyse` trims
    # the mask to its bounding box - so an unpadded grid can never be thinned at all.
    # One empty ring of cells around the silhouette gives the eroder something to
    # bite on; the ring is zero, so geometry and radii are unaffected.
    padded_cells, padded_rows = cells + 2, rows + 2
    padded = bytearray(padded_cells * padded_rows)
    for y in range(rows):
        base = y * cells
        padded[(y + 1) * padded_cells + 1:(y + 1) * padded_cells + 1 + cells] = grid[base:base + cells]
    cell = height / max(1, padded_rows)
    skeleton = _thin(padded, padded_cells, padded_rows)
    # A solid rectangle thins to a stub (which way is arbitrary), so a skeleton much
    # shorter than the silhouette means the medial axis is degenerate: fall back.
    if len(skeleton) < 3 or len(skeleton) < 0.5 * max(cells, rows):
        return _inflate_fallback(analysis, height, depth, detail)
    dist = _chamfer(padded_cells, padded_rows, padded)
    paths = _skeleton_paths(skeleton)
    if not paths:
        return _inflate_fallback(analysis, height, depth, detail)
    mesh = meshgen.Mesh()
    segments = max(6, detail["segments"] // 2)
    for path in paths:
        # The chamfer distance *is* the local half-width, in cells. Scaling it by the
        # cell size makes each tube fill the silhouette instead of tracing its axis.
        radii = [max(0.06, dist[y * padded_cells + x] * cell * 0.95) for x, y in path]
        # Chamfer radii step by a whole cell at a time; a light 1-2-1 pass and a
        # 30% per-step clamp turn those steps into a tapered limb instead of a
        # stack of discs.
        smoothed = []
        for i in range(len(radii)):
            lo, hi = max(0, i - 1), min(len(radii), i + 2)
            smoothed.append(sum(radii[lo:hi]) / (hi - lo))
        for i in range(1, len(smoothed)):
            limit = smoothed[i - 1] * 1.3
            if smoothed[i] > limit:
                smoothed[i] = limit
        _tube(mesh, path, smoothed, segments, cell, padded_rows,
              z_scale=0.55 + 0.45 * min(1.0, max(0.0, depth)))
    return mesh, "Limbs"


def _inflate_fallback(analysis, height, depth, detail):
    """A tall silhouette without a usable skeleton is a body of revolution."""
    if analysis["aspect"] >= 1.5:
        return _loft(analysis, height, depth, detail)
    return _plate(analysis, height, depth, detail, mode="inflate")


def build_shape(analysis, shape="auto", *, height=6.0, depth=0.6, detail="medium", smooth=2):
    """Build the mesh. Returns (meshgen groups, mesh name)."""
    if shape not in SHAPES:
        raise ValueError(f"shape must be one of {SHAPES}")
    if shape == "auto":
        shape = "limbs" if classify(analysis)["kind"] == "humanoid" else "inflate"
    if detail not in DETAILS:
        raise ValueError(f"detail must be one of {DETAILS}")
    height = float(height)
    if not (1.0 <= height <= 64.0):
        raise ValueError("height must be between 1 and 64 studs")
    depth = float(depth)
    if not (0.05 <= depth <= 2.0):
        raise ValueError("depth must be between 0.05 and 2.0")
    settings = dict(_DETAIL[detail])
    settings["smooth"] = max(0, min(int(smooth), 6))

    if shape == "limbs":
        mesh, name = _limbs(analysis, height, depth, settings)
    elif shape == "loft":
        mesh, name = _loft(analysis, height, depth, settings)
    elif shape == "lathe":
        mesh, name = _lathe(analysis, height, depth, settings)
    else:
        mesh, name = _plate(analysis, height, depth, settings, mode=shape)

    mesh = meshgen.orient_consistently(mesh)
    if mesh.signed_volume() < 0:
        mesh = mesh.flipped()
    mesh.points = _scale_to_height(mesh.points, height)
    if settings["smooth"]:
        _smooth(mesh, settings["smooth"])
        mesh.points = _scale_to_height(mesh.points, height)
    mesh.validate()
    if not mesh.is_closed():
        raise ValueError("the reconstruction produced a non-closed mesh; try another `shape`")
    if not mesh.is_consistently_wound():
        mesh = meshgen.orient_consistently(mesh)
    normals = [mesh.face_normal(f) for f in mesh.faces]
    group = {
        "name": name,
        "material": "SmoothPlastic",
        "color": list(analysis["colour"]["average"]),
        "points": mesh.points,
        "faces": list(mesh.faces),
        "normals": normals,
    }
    if len(group["points"]) > meshgen.MAX_VERTICES or len(group["faces"]) > meshgen.MAX_TRIANGLES:
        raise ValueError(
            f"reconstruction is too dense ({len(group['points'])} vertices, "
            f"{len(group['faces'])} triangles); lower `maxCells` or `detail`")
    return [group], name


def _smooth(mesh, iterations, strength=0.5):
    """Laplacian smoothing that never collapses the solid."""
    neighbours = {}
    for a, b, c in mesh.faces:
        for u, v in ((a, b), (b, c), (c, a)):
            neighbours.setdefault(u, set()).add(v)
            neighbours.setdefault(v, set()).add(u)
    for _ in range(iterations):
        updated = []
        for index, point in enumerate(mesh.points):
            near = neighbours.get(index)
            if not near:
                updated.append(point)
                continue
            avg = [sum(mesh.points[n][k] for n in near) / len(near) for k in range(3)]
            updated.append(tuple(point[k] * (1 - strength) + avg[k] * strength for k in range(3)))
        mesh.points = updated
    return mesh


# --------------------------------------------------------------------------- #
# auto-rig: humanoid skeleton + skin weights
# --------------------------------------------------------------------------- #

def _width_at(analysis, y_fraction):
    """Half-width (in studs) of the silhouette at a height fraction of the model."""
    spans = analysis["spans"]
    rows = analysis["_rows"]
    cells = analysis["_cells"]
    row = max(0, min(rows - 1, int(round((1.0 - y_fraction) * (rows - 1)))))
    left, right = spans[row]
    height_units = 6.0  # bones are expressed against the model height, scaled later
    cell = height_units / max(1, rows)
    return max(0.05, (right - left) / 2.0 * cell), ((left + right) / 2.0 - cells / 2.0) * cell


def classify(analysis):
    """Cheap, explainable classification: tall silhouettes are treated as humanoids."""
    aspect = float(analysis["aspect"])
    fill = float(analysis["grid"]["fill"])
    if aspect >= 1.6 and fill >= 0.18:
        return {"kind": "humanoid", "confidence": round(min(1.0, (aspect - 1.2) / 1.4), 2),
                "reason": f"aspect {aspect} (height/width) >= 1.6 and fill {fill} >= 0.18"}
    return {"kind": "static", "confidence": round(1.0 - min(1.0, aspect / 1.6), 2),
            "reason": f"aspect {aspect} < 1.6: a wide silhouette is a prop, not a body"}


def build_rig(analysis, groups, *, rig="auto", height=6.0):
    """Return a skeleton + per-vertex skin weights (or a static report)."""
    if rig not in RIGS:
        raise ValueError(f"rig must be one of {RIGS}")
    classification = classify(analysis)
    if rig == "auto":
        rig = "humanoid" if classification["kind"] == "humanoid" else "static"
    if rig == "static":
        return {
            "rig": "static", "classification": classification,
            "bones": [], "weights": [], "skinned": False,
            "note": "No skeleton: the mesh is one rigid MeshPart. Choose rig='humanoid' to force a rig.",
        }, rig
    height = float(height)
    points = groups[0]["points"]
    xs = [p[0] for p in points]
    ys = [p[1] for p in points]
    half_width = max(0.05, (max(xs) - min(xs)) / 2.0)
    top = max(ys)
    bones = []
    index_of = {}
    for name, parent, y_frac, x_frac, tail_frac in _BONES:
        if name in ("Root", "Hips", "Spine", "Chest", "Neck", "Head"):
            x = 0.0
        else:
            measured, _centre = _width_at(analysis, y_frac)
            limit = max(0.08, min(measured * height / 6.0 * 0.95, half_width))
            x = max(-limit, min(limit, x_frac * half_width))
        head = [round(x, 4), round(y_frac * top, 4), 0.0]
        tail = [round(x, 4), round(tail_frac * top, 4), 0.0]
        bones.append({
            "name": name,
            "parent": index_of.get(parent) if parent else None,
            "parentName": parent,
            "head": head,
            "tail": tail,
        })
        index_of[name] = len(bones) - 1
    weights = skin_weights(points, bones)
    skinned = sum(1 for w in weights if w)
    return {
        "rig": "humanoid",
        "classification": classification,
        "bones": bones,
        "weights": weights,
        "skinned": skinned > 0,
        "stats": {
            "bones": len(bones),
            "vertices": len(points),
            "weightedVertices": skinned,
            "maxInfluences": max((len(w) for w in weights), default=0),
        },
        "note": "Bones are heuristic, from silhouette proportions. Weights are inverse-distance "
                "over each bone and its immediate neighbours; there is no learned rig.",
    }, rig


def _segment_distance(point, head, tail):
    hx, hy, hz = head
    tx, ty, tz = tail
    px, py, pz = point
    vx, vy, vz = tx - hx, ty - hy, tz - hz
    wx, wy, wz = px - hx, py - hy, pz - hz
    length2 = vx * vx + vy * vy + vz * vz
    t = 0.0 if length2 <= 1e-12 else max(0.0, min(1.0, (wx * vx + wy * vy + wz * vz) / length2))
    dx, dy, dz = wx - vx * t, wy - vy * t, wz - vz * t
    return math.sqrt(dx * dx + dy * dy + dz * dz)


def skin_weights(points, bones, max_influences=3):
    """Inverse-distance weights, restricted to each vertex's nearest bone neighbours."""
    parents = {b["name"]: (bones[b["parent"]]["name"] if b["parent"] is not None else None)
               for b in bones}
    children = {b["name"]: [] for b in bones}
    for b in bones:
        if b["parent"] is not None:
            children[bones[b["parent"]]["name"]].append(b["name"])
    names = [b["name"] for b in bones]
    order = {name: i for i, name in enumerate(names)}
    result = []
    for point in points:
        dist = [_segment_distance(point, b["head"], b["tail"]) for b in bones]
        nearest = min(range(len(dist)), key=lambda i: (dist[i], order[names[i]]))
        names_in = [names[nearest]]
        parent = parents.get(names[nearest])
        if parent:
            names_in.append(parent)
        names_in.extend(children.get(names[nearest], []))
        chosen = []
        for name in names_in:
            i = order[name]
            d = max(dist[i], 1e-4)
            chosen.append((i, 1.0 / (d * d)))
        chosen.sort(key=lambda pair: pair[1], reverse=True)
        chosen = chosen[:max_influences]
        total = sum(w for _, w in chosen)
        pair_list = [[i, round(w / total, 4)] for i, w in chosen]
        # round-trip normalisation: the largest weight absorbs the rounding error
        drift = round(1.0 - sum(w for _, w in pair_list), 4)
        pair_list[0][1] = round(pair_list[0][1] + drift, 4)
        result.append(pair_list)
    return result


def rig_summary(rig):
    if not rig.get("bones"):
        return {"rig": rig["rig"], "bones": 0, "skinned": False,
                "classification": rig["classification"]}
    return {
        "rig": rig["rig"],
        "classification": rig["classification"],
        "bones": len(rig["bones"]),
        "skinned": rig["skinned"],
        "stats": rig.get("stats"),
        "names": [b["name"] for b in rig["bones"]],
    }


# --------------------------------------------------------------------------- #
# Studio sink
# --------------------------------------------------------------------------- #

def _fmt(value):
    if isinstance(value, float):
        text = f"{value:.4f}".rstrip("0").rstrip(".")
        return "0" if text in ("", "-0") else text
    return str(int(value))


def _lua_list(values):
    return "{" + ",".join(_fmt(v) for v in values) + "}"


def _lua_quote(text):
    return json.dumps(str(text))


SKELETON_BLOCK = '''-- Skeleton: AddBone was added alongside skinning; a build without it still gets a mesh.
local boneIds = {{}}
local skinStatus = "not_requested"
if #boneSpecs > 0 then
	if type(mesh.AddBone) ~= "function" then
		skinStatus = "bones_unavailable"
	else
		api.bones = true
		local okBones, boneErr = pcall(function()
			for _, spec in ipairs(boneSpecs) do
				boneIds[spec.name] = mesh:AddBone({{
					Name = spec.name,
					ParentId = spec.parent and boneIds[boneSpecs[spec.parent + 1].name] or nil,
					CFrame = CFrame.new(spec.head),
				}})
			end
			for _, spec in ipairs(weightSpecs) do
				local mapped = {{}}
				for _, index in ipairs(spec.bones) do
					table.insert(mapped, boneIds[boneSpecs[index + 1].name])
				end
				mesh:SetVertexBones(ids[spec.vertex], mapped)
				mesh:SetVertexBoneWeights(ids[spec.vertex], spec.weights)
			end
		end)
		if okBones then
			skinStatus = "skinned"
		else
			skinStatus = "skinning_failed: " .. tostring(boneErr)
		end
	end
end'''


def build_luau(groups, rig=None, *, parent="Workspace.ArenaMeshes", model_name="ImageMesh",
               position=(0.0, 0.0, 0.0), rotation_y=0.0, anchored=True, can_collide=True,
               cast_shadow=True, collision_fidelity="Default", render_fidelity="Automatic",
               replace_existing=True, make_animator=True):
    """Luau that builds the mesh, its bones and its skin weights in one job."""
    if collision_fidelity not in meshgen.COLLISION_FIDELITIES:
        raise ValueError(f"collisionFidelity must be one of {meshgen.COLLISION_FIDELITIES}")
    if render_fidelity not in meshgen.RENDER_FIDELITIES:
        raise ValueError(f"renderFidelity must be one of {meshgen.RENDER_FIDELITIES}")
    group = groups[0]
    flat_points = [v for p in group["points"] for v in p]
    flat_faces = [i for f in group["faces"] for i in f]
    flat_normals = [v for n in group["normals"] for v in n]
    bones = (rig or {}).get("bones") or []
    weights = (rig or {}).get("weights") or []
    px, py, pz = (float(position[0]), float(position[1]), float(position[2]))

    bone_chunks = []
    for bone in bones:
        parent_id = "nil" if bone["parent"] is None else str(bone["parent"])
        head = bone["head"]
        bone_chunks.append(
            "{" + ",".join([
                "name=" + _lua_quote(bone["name"]),
                "parent=" + parent_id,
                "head=Vector3.new(%s, %s, %s)" % (_fmt(head[0]), _fmt(head[1]), _fmt(head[2])),
            ]) + "}"
        )
    bone_text = ",\n".join(bone_chunks) if bone_chunks else ""
    weight_chunks = []
    for index, pairs in enumerate(weights):
        if not pairs:
            continue
        ids = ",".join(str(int(p[0])) for p in pairs)
        vals = ",".join(_fmt(float(p[1])) for p in pairs)
        weight_chunks.append("{vertex=%d,bones={%s},weights={%s}}" % (index, ids, vals))
    weight_text = ",\n".join(weight_chunks) if weight_chunks else ""

    if bones:
        skin_block = SKELETON_BLOCK
    else:
        skin_block = 'local skinStatus = "not_requested"\n'

    return f"""-- {SCHEMA} · generated by roblox-bridge/imagemesh.py
-- One execute_luau job builds the mesh, its skeleton and its skin weights, so the
-- whole result is a single Ctrl+Z. Skinning is heuristic: bones come from the
-- silhouette, weights from inverse distance over adjacent bones.
local AssetService = game:GetService("AssetService")
local parentPath = {_lua_quote(parent)}
local modelName = {_lua_quote(model_name)}
local anchored = {"true" if anchored else "false"}
local canCollide = {"true" if can_collide else "false"}
local castShadow = {"true" if cast_shadow else "false"}
local collisionFidelity = {_lua_quote(collision_fidelity)}
local renderFidelity = {_lua_quote(render_fidelity)}
local replaceExisting = {"true" if replace_existing else "false"}
local makeAnimator = {"true" if make_animator else "false"}
local origin = CFrame.new({_fmt(px)}, {_fmt(py)}, {_fmt(pz)}) * CFrame.Angles(0, math.rad({_fmt(float(rotation_y))}), 0)
local points = {_lua_list(flat_points)}
local faces = {_lua_list(flat_faces)}
local normals = {_lua_list(flat_normals)}
local materialName = {_lua_quote(group["material"])}
local colour = Color3.fromRGB({int(group["color"][0])}, {int(group["color"][1])}, {int(group["color"][2])})
local boneSpecs = {{
{bone_text}
}}
local weightSpecs = {{
{weight_text}
}}

local function resolveParent(path)
	local node = game
	for part in string.gmatch(path, "[^%.]+") do
		if part == "Workspace" and node == game then
			node = workspace
		else
			local child = node:FindFirstChild(part)
			if not child then
				child = Instance.new("Folder")
				child.Name = part
				child.Parent = node
			end
			node = child
		end
	end
	return node
end

local started = os.clock()
local api = {{
	editableMesh = type(AssetService.CreateEditableMesh) == "function",
	createMeshPart = type(AssetService.CreateMeshPartAsync) == "function",
	content = type(Content) == "table" and type(Content.fromObject) == "function",
	bones = false,
}}
if not (api.editableMesh and api.createMeshPart and api.content) then
	return {{
		status = "editable_mesh_unavailable",
		api = api,
		detail = "This Studio build does not expose EditableMesh, CreateMeshPartAsync and Content.fromObject together. The OBJ is still written; import it with the 3D Importer.",
		elapsedMs = math.floor((os.clock() - started) * 1000),
	}}
end

local root = resolveParent(parentPath)
if replaceExisting then
	local existing = root:FindFirstChild(modelName)
	if existing then
		existing:Destroy()
	end
end

local mesh = AssetService:CreateEditableMesh()
if mesh == nil then
	return {{
		status = "failed",
		api = api,
		detail = "CreateEditableMesh returned nil (editable memory budget or permission)",
		elapsedMs = math.floor((os.clock() - started) * 1000),
	}}
end

local vertexCount = #points / 3
local ids = {{}}
for i = 0, vertexCount - 1 do
	ids[i] = mesh:AddVertex(Vector3.new(points[i * 3 + 1], points[i * 3 + 2], points[i * 3 + 3]))
end
local faceCount = #faces / 3
for f = 0, faceCount - 1 do
	local a = ids[faces[f * 3]]
	local b = ids[faces[f * 3 + 1]]
	local c = ids[faces[f * 3 + 2]]
	local faceId = mesh:AddTriangle(a, b, c)
	pcall(function()
		local n = mesh:AddNormal(Vector3.new(normals[f * 3 + 1], normals[f * 3 + 2], normals[f * 3 + 3]))
		mesh:SetFaceNormals(faceId, {{n, n, n}})
	end)
end

{skin_block}

local okPart, partOrErr = pcall(function()
	return AssetService:CreateMeshPartAsync(Content.fromObject(mesh))
end)
if not okPart or partOrErr == nil then
	pcall(function() mesh:Destroy() end)
	return {{
		status = "failed",
		api = api,
		detail = tostring(partOrErr),
		elapsedMs = math.floor((os.clock() - started) * 1000),
	}}
end

local part = partOrErr
part.Name = modelName .. "_Mesh"
part.Anchored = anchored
part.CanCollide = canCollide
part.CastShadow = castShadow
part.CFrame = origin
pcall(function() part.Material = Enum.Material[materialName] end)
pcall(function() part.Color = colour end)
pcall(function() part.CollisionFidelity = Enum.CollisionFidelity[collisionFidelity] end)
pcall(function() part.RenderFidelity = Enum.RenderFidelity[renderFidelity] end)

local model = Instance.new("Model")
model.Name = modelName
part.Parent = model

-- Mirror the skeleton as Bone instances so animations can target the names that
-- the skin weights refer to. Their local CFrames are relative to their parent.
local boneObjects = {{}}
for _, spec in ipairs(boneSpecs) do
	local bone = Instance.new("Bone")
	bone.Name = spec.name
	local parentBone = spec.parent and boneObjects[boneSpecs[spec.parent + 1].name] or nil
	local parentPos = parentBone and parentBone.Position or Vector3.zero
	bone.Position = spec.head - parentPos
	if parentBone then
		bone.Parent = parentBone
	else
		bone.Parent = part
	end
	boneObjects[spec.name] = bone
end

local animator = nil
if makeAnimator and #boneSpecs > 0 then
	local controller = Instance.new("AnimationController")
	controller.Name = "AnimationController"
	controller.Parent = model
	animator = Instance.new("Animator")
	animator.Parent = controller
end

model.Parent = root
return {{
	status = skinStatus == "skinned" and "created_skinned" or "created",
	api = api,
	skin = skinStatus,
	model = modelName,
	modelPath = model:GetFullName(),
	meshPart = part:GetFullName(),
	vertices = vertexCount,
	triangles = faceCount,
	bones = #boneSpecs,
	weightedVertices = #weightSpecs,
	animator = animator ~= nil,
	parentPath = parentPath,
	elapsedMs = math.floor((os.clock() - started) * 1000),
}}
"""


# --------------------------------------------------------------------------- #
# manifest helpers
# --------------------------------------------------------------------------- #

def mask_png(analysis, max_dim=256):
    """The analysed occupancy grid as a PNG — evidence of what the mesh was built from."""
    from image_pipeline import encode_png_rgba

    cells, rows = analysis["_cells"], analysis["_rows"]
    grid = analysis["_grid"]
    rgba = bytearray(cells * rows * 4)
    for y in range(rows):
        for x in range(cells):
            i = (y * cells + x) * 4
            if grid[y * cells + x]:
                rgba[i], rgba[i + 1], rgba[i + 2], rgba[i + 3] = 255, 255, 255, 255
            else:
                rgba[i], rgba[i + 1], rgba[i + 2], rgba[i + 3] = 0, 0, 0, 0
    scale = max(1, max_dim // max(cells, rows))
    if scale > 1:
        scaled = bytearray()
        for y in range(rows * scale):
            for x in range(cells * scale):
                src = ((y // scale) * cells + (x // scale)) * 4
                scaled.extend(rgba[src:src + 4])
        rgba, cells, rows = scaled, cells * scale, rows * scale
    return encode_png_rgba(cells, rows, bytes(rgba))


def manifest(analysis, groups, rig, mesh_name, extra=None):
    payload = {
        "schema": SCHEMA,
        "units": UNIT,
        "image": analysis["source"],
        "analysis": public_analysis(analysis),
        "mesh": {"name": mesh_name, "stats": meshgen.group_stats(groups),
                 "geometryHash": meshgen.geometry_hash(groups),
                 "material": groups[0]["material"], "color": groups[0]["color"]},
        "rig": {"rig": rig["rig"], "classification": rig["classification"],
                "bones": [{k: b[k] for k in ("name", "parent", "head", "tail")} for b in rig["bones"]],
                "stats": rig.get("stats")},
        "texturing": {"state": "deferred",
                      "reason": "This update builds the mesh and rig only; UVs/textures are a later stage.",
                      "palette": analysis["colour"]["palette"]},
        "generatedBy": "roblox-bridge/imagemesh.py",
    }
    payload.update(extra or {})
    return payload


def pipeline_hash(analysis, groups, rig):
    text = json.dumps({"analysis": public_analysis(analysis),
                       "geometry": meshgen.geometry_hash(groups),
                       "bones": rig.get("bones")}, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()
