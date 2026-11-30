#!/usr/bin/env python3
"""meshgen.py — deterministic procedural mesh generation for the bridge.

Nothing here needs Roblox, a GPU or a network. `build()` turns a kind, a seed and
a detail level into triangle meshes in studs; the same inputs always produce the
same vertices, so a mesh can be quoted by hash and reproduced later.

Three sinks share that geometry:

  * `build_luau()` — a Luau chunk that turns the triangles into a real `MeshPart`
    in Studio via `AssetService:CreateEditableMesh()` + `CreateMeshPartAsync`
    (the bridge runs it through `execute_luau`, so it is one undo step). This is
    the only sink that needs a peer, and it degrades to an honest status when the
    Studio build lacks the API.
  * `obj_text()` / `mtl_text()` — Wavefront OBJ + MTL for the Roblox 3D Importer,
    for the case where an operator wants a saved, uploadable mesh asset.
  * `render_preview_png()` — a small flat-shaded software renderer, so an agent
    can *see* what it generated without a Studio peer at all.

Honesty rules this module is built to keep:

  * meshes are triangulated and closed (each kind is a solid), and the winding is
    normalised so the signed volume is positive — an inside-out mesh renders as a
    black hole and collision refuses it;
  * there are no UVs and no textures: a generated MeshPart has geometry, one
    material and one colour, nothing more, and `docs/MESH.md` says so;
  * a preview PNG is a render of the *generated triangles*, never a claim that
    Studio accepted them. That claim comes only from the job result.

Stdlib only (`math`, `random`, `json`, `hashlib`, `struct`, `zlib`), no deps.
"""

from __future__ import annotations

import hashlib
import json
import math
import random
import struct
import zlib

SCHEMA = "arena-mesh/1"
UNIT = "studs"

KINDS = (
    "rock", "crystal", "stalagmite", "tree", "bush", "mushroom",
    "crate", "barrel", "column", "arch", "fence_post", "coin",
)
DETAILS = ("low", "medium", "high")
MODES = ("auto", "studio", "file")
COLLISION_FIDELITIES = ("Default", "Hull", "Box", "PreciseConvexDecomposition")
RENDER_FIDELITIES = ("Automatic", "Performance", "Precise")

MAX_VERTICES = 20000
MAX_TRIANGLES = 40000

#: Subdivision and segment counts per detail level. `high` is capped well below
#: MAX_* on purpose: a prop that needs 20k vertices is not this tool's job.
_DETAIL = {
    "low": {"subdiv": 1, "segments": 6, "arc": 8},
    "medium": {"subdiv": 2, "segments": 10, "arc": 14},
    "high": {"subdiv": 3, "segments": 16, "arc": 24},
}

#: Palette per default material, kept in brick-like RGB. A recipe may still name
#: its own per-group colour; `color`/`material` overrides apply to single-group
#: kinds only, because a tree's trunk and canopy are not one material.
MATERIAL_COLORS = {
    "Grass": (76, 139, 63),
    "LeafyGrass": (63, 124, 55),
    "Wood": (101, 67, 33),
    "WoodPlanks": (139, 102, 66),
    "Slate": (99, 95, 98),
    "Granite": (106, 102, 94),
    "Marble": (224, 219, 214),
    "Basalt": (63, 62, 64),
    "Metal": (120, 125, 131),
    "Cobblestone": (110, 107, 102),
    "SmoothPlastic": (232, 226, 212),
    "Sandstone": (196, 170, 118),
    "Ice": (180, 214, 230),
    "Neon": (255, 224, 130),
}

Vec = "tuple[float, float, float]"


# --------------------------------------------------------------------------- #
# small vector maths
# --------------------------------------------------------------------------- #

def _sub(a, b):
    return (a[0] - b[0], a[1] - b[1], a[2] - b[2])


def _cross(a, b):
    return (a[1] * b[2] - a[2] * b[1],
            a[2] * b[0] - a[0] * b[2],
            a[0] * b[1] - a[1] * b[0])


def _dot(a, b):
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def _length(a):
    return math.sqrt(_dot(a, a))


def _normalize(a):
    n = _length(a)
    if n <= 1e-12:
        return (0.0, 0.0, 0.0)
    return (a[0] / n, a[1] / n, a[2] / n)


class Mesh:
    """Positions plus triangle indices. Shared vertices, per-face normals."""

    __slots__ = ("points", "faces")

    def __init__(self, points=None, faces=None):
        self.points = [(float(p[0]), float(p[1]), float(p[2])) for p in (points or [])]
        self.faces = [tuple(int(i) for i in f) for f in (faces or [])]

    # -- construction ------------------------------------------------------
    def vertex(self, point):
        self.points.append((float(point[0]), float(point[1]), float(point[2])))
        return len(self.points) - 1

    def tri(self, a, b, c):
        self.faces.append((int(a), int(b), int(c)))

    def quad(self, a, b, c, d):
        self.tri(a, b, c)
        self.tri(a, c, d)

    def merge(self, other):
        base = len(self.points)
        self.points.extend(other.points)
        self.faces.extend((a + base, b + base, c + base) for a, b, c in other.faces)
        return self

    def copy(self):
        return Mesh(list(self.points), list(self.faces))

    # -- transforms --------------------------------------------------------
    def moved(self, dx=0.0, dy=0.0, dz=0.0):
        self.points = [(x + dx, y + dy, z + dz) for x, y, z in self.points]
        return self

    def scaled(self, sx, sy=None, sz=None):
        sy = sx if sy is None else sy
        sz = sx if sz is None else sz
        self.points = [(x * sx, y * sy, z * sz) for x, y, z in self.points]
        return self

    def rotated_y(self, degrees):
        a = math.radians(degrees)
        ca, sa = math.cos(a), math.sin(a)
        self.points = [(x * ca + z * sa, y, -x * sa + z * ca) for x, y, z in self.points]
        return self

    def rotated_x(self, degrees):
        a = math.radians(degrees)
        ca, sa = math.cos(a), math.sin(a)
        self.points = [(x, y * ca - z * sa, y * sa + z * ca) for x, y, z in self.points]
        return self

    # -- analysis ----------------------------------------------------------
    def bounds(self):
        if not self.points:
            return ((0.0, 0.0, 0.0), (0.0, 0.0, 0.0))
        xs = [p[0] for p in self.points]
        ys = [p[1] for p in self.points]
        zs = [p[2] for p in self.points]
        return ((min(xs), min(ys), min(zs)), (max(xs), max(ys), max(zs)))

    def signed_volume(self):
        total = 0.0
        for a, b, c in self.faces:
            pa, pb, pc = self.points[a], self.points[b], self.points[c]
            total += _dot(pa, _cross(pb, pc))
        return total / 6.0

    def flipped(self):
        mesh = self.copy()
        mesh.faces = [(a, c, b) for a, b, c in mesh.faces]
        return mesh

    def face_normal(self, face):
        a, b, c = (self.points[i] for i in face)
        return _normalize(_cross(_sub(b, a), _sub(c, a)))

    def edge_counts(self):
        counts = {}
        for a, b, c in self.faces:
            for e in ((a, b), (b, c), (c, a)):
                key = (min(e), max(e))
                counts[key] = counts.get(key, 0) + 1
        return counts

    def is_closed(self):
        return all(v == 2 for v in self.edge_counts().values())

    def is_consistently_wound(self):
        """Each shared edge must be traversed once in each direction."""
        directed = {}
        for a, b, c in self.faces:
            for u, v in ((a, b), (b, c), (c, a)):
                directed[(u, v)] = directed.get((u, v), 0) + 1
        for (u, v), count in directed.items():
            if count != 1 or directed.get((v, u)) != 1:
                return False
        return True

    def validate(self):
        if not self.points or not self.faces:
            raise ValueError("empty mesh")
        for a, b, c in self.faces:
            for i in (a, b, c):
                if i < 0 or i >= len(self.points):
                    raise ValueError("face index out of range")
            if len({a, b, c}) != 3:
                raise ValueError("degenerate face (repeated index)")
            pa, pb, pc = self.points[a], self.points[b], self.points[c]
            if _length(_cross(_sub(pb, pa), _sub(pc, pa))) <= 1e-9:
                raise ValueError("zero-area face")
        for p in self.points:
            if not all(math.isfinite(v) for v in p):
                raise ValueError("non-finite vertex")
        return True


# --------------------------------------------------------------------------- #
# primitives
# --------------------------------------------------------------------------- #

def icosphere(subdiv=1):
    """Subdivided icosahedron on the unit sphere, outward wound."""
    t = (1.0 + math.sqrt(5.0)) / 2.0
    verts = [
        (-1, t, 0), (1, t, 0), (-1, -t, 0), (1, -t, 0),
        (0, -1, t), (0, 1, t), (0, -1, -t), (0, 1, -t),
        (t, 0, -1), (t, 0, 1), (-t, 0, -1), (-t, 0, 1),
    ]
    verts = [_normalize(v) for v in verts]
    faces = [
        (0, 11, 5), (0, 5, 1), (0, 1, 7), (0, 7, 10), (0, 10, 11),
        (1, 5, 9), (5, 11, 4), (11, 10, 2), (10, 7, 6), (7, 1, 8),
        (3, 9, 4), (3, 4, 2), (3, 2, 6), (3, 6, 8), (3, 8, 9),
        (4, 9, 5), (2, 4, 11), (6, 2, 10), (8, 6, 7), (9, 8, 1),
    ]
    cache = {}

    def midpoint(i, j):
        key = (i, j) if i < j else (j, i)
        cached = cache.get(key)
        if cached is not None:
            return cached
        p = _normalize(tuple((verts[i][k] + verts[j][k]) / 2.0 for k in range(3)))
        verts.append(p)
        cache[key] = len(verts) - 1
        return cache[key]

    for _ in range(max(0, int(subdiv))):
        cache.clear()
        new_faces = []
        for a, b, c in faces:
            ab, bc, ca = midpoint(a, b), midpoint(b, c), midpoint(c, a)
            new_faces.extend(((a, ab, ca), (b, bc, ab), (c, ca, bc), (ab, bc, ca)))
        faces = new_faces
    return Mesh(verts, faces)


def cylinder(segments=10, radius_bottom=0.5, radius_top=0.5, height=1.0,
             cap_bottom=True, cap_top=True):
    """Y-up cylinder/cone frustum. Radius 0 on one end gives a cone."""
    segments = max(3, int(segments))
    mesh = Mesh()
    bottom, top = [], []
    for i in range(segments):
        a = 2.0 * math.pi * i / segments
        bottom.append(mesh.vertex((math.cos(a) * radius_bottom, 0.0, math.sin(a) * radius_bottom)))
        top.append(mesh.vertex((math.cos(a) * radius_top, height, math.sin(a) * radius_top)))
    for i in range(segments):
        j = (i + 1) % segments
        mesh.quad(bottom[i], top[i], top[j], bottom[j])
    if radius_bottom > 1e-6 and cap_bottom:
        for i in range(1, segments - 1):
            mesh.tri(bottom[0], bottom[i], bottom[i + 1])
    if radius_top > 1e-6 and cap_top:
        for i in range(1, segments - 1):
            mesh.tri(top[0], top[i], top[i + 1])
    return mesh


def box(size=(1.0, 1.0, 1.0), origin=(0.0, 0.0, 0.0)):
    sx, sy, sz = (float(size[0]), float(size[1]), float(size[2]))
    ox, oy, oz = origin
    hx, hz = sx / 2.0, sz / 2.0
    mesh = Mesh()
    corners = [
        mesh.vertex((ox - hx, oy, oz - hz)),
        mesh.vertex((ox + hx, oy, oz - hz)),
        mesh.vertex((ox + hx, oy, oz + hz)),
        mesh.vertex((ox - hx, oy, oz + hz)),
        mesh.vertex((ox - hx, oy + sy, oz - hz)),
        mesh.vertex((ox + hx, oy + sy, oz - hz)),
        mesh.vertex((ox + hx, oy + sy, oz + hz)),
        mesh.vertex((ox - hx, oy + sy, oz + hz)),
    ]
    mesh.quad(corners[0], corners[3], corners[2], corners[1])  # bottom (-Y)
    mesh.quad(corners[4], corners[5], corners[6], corners[7])  # top (+Y)
    mesh.quad(corners[0], corners[1], corners[5], corners[4])  # -Z
    mesh.quad(corners[2], corners[3], corners[7], corners[6])  # +Z
    mesh.quad(corners[1], corners[2], corners[6], corners[5])  # +X
    mesh.quad(corners[3], corners[0], corners[4], corners[7])  # -X
    return mesh


def _ring(mesh, segments, radius, y, phase=0.0, jitter=None):
    ids = []
    for i in range(segments):
        a = 2.0 * math.pi * i / segments + phase
        r = radius if jitter is None else radius * jitter[i % len(jitter)]
        ids.append(mesh.vertex((math.cos(a) * r, y, math.sin(a) * r)))
    return ids


def _stitch(mesh, lower, upper, segments):
    for i in range(segments):
        j = (i + 1) % segments
        mesh.quad(lower[i], upper[i], upper[j], lower[j])


def _cap(mesh, ring, up):
    for i in range(1, len(ring) - 1):
        if up:
            mesh.tri(ring[0], ring[i], ring[i + 1])
        else:
            mesh.tri(ring[0], ring[i + 1], ring[i])


# --------------------------------------------------------------------------- #
# recipes — each returns a list of groups in normalised space
# --------------------------------------------------------------------------- #

def orient_consistently(mesh):
    """Make every closed component wound consistently and outward.

    Primitives are easier to write when the author does not have to reason about
    which way each cap faces; topology plus one BFS is enough. Each connected
    component is oriented on its own, then flipped if its signed volume is
    negative, so a prop assembled from several solids cannot end up half inside
    out just because one piece dominated the total volume.
    """
    faces = list(mesh.faces)
    edge_faces = {}
    for fi, (a, b, c) in enumerate(faces):
        for u, v in ((a, b), (b, c), (c, a)):
            key = (u, v) if u < v else (v, u)
            edge_faces.setdefault(key, []).append(fi)

    def neighbours(fi):
        a, b, c = faces[fi]
        for u, v in ((a, b), (b, c), (c, a)):
            key = (u, v) if u < v else (v, u)
            for gj in edge_faces[key]:
                if gj != fi:
                    yield gj

    seen = [False] * len(faces)
    components = []
    for start in range(len(faces)):
        if seen[start]:
            continue
        seen[start] = True
        stack, component = [start], [start]
        while stack:
            fi = stack.pop()
            a, b, c = faces[fi]
            for u, v in ((a, b), (b, c), (c, a)):
                key = (u, v) if u < v else (v, u)
                for gj in edge_faces[key]:
                    if seen[gj]:
                        continue
                    gx, gy, gz = faces[gj]
                    edges = {(gx, gy), (gy, gz), (gz, gx)}
                    if (v, u) not in edges and (u, v) in edges:
                        faces[gj] = (gx, gz, gy)
                    seen[gj] = True
                    stack.append(gj)
                    component.append(gj)
        components.append(component)

    result = Mesh(mesh.points, faces)
    for component in components:
        volume = 0.0
        for fi in component:
            a, b, c = faces[fi]
            pa, pb, pc = result.points[a], result.points[b], result.points[c]
            volume += _dot(pa, _cross(pb, pc))
        if volume < 0:
            for fi in component:
                a, b, c = faces[fi]
                faces[fi] = (a, c, b)
    result.faces = faces
    return result


def _group(name, material, mesh, color=None):
    mesh = orient_consistently(mesh)
    mesh.validate()
    if not mesh.is_closed():
        raise ValueError(f"recipe group {name!r} is not a closed mesh")
    if not mesh.is_consistently_wound():
        raise ValueError(f"recipe group {name!r} has inconsistent winding")
    if mesh.signed_volume() < 0:
        mesh = mesh.flipped()
    return {
        "name": name,
        "material": material,
        "color": list(color or MATERIAL_COLORS.get(material, (163, 162, 165))),
        "points": mesh.points,
        "faces": mesh.faces,
    }


def _rock(rng, detail):
    base = icosphere(detail["subdiv"])
    phase = rng.uniform(0.0, 6.283)
    points = []
    for (x, y, z) in base.points:
        nx, ny, nz = _normalize((x, y, z))
        bumps = (0.16 * math.sin(3.1 * nx + phase)
                 + 0.12 * math.sin(4.3 * ny + phase * 1.7)
                 + 0.10 * math.cos(3.7 * nz - phase))
        r = 1.0 + bumps + rng.uniform(-0.045, 0.045)
        points.append((nx * r, ny * r * 0.78, nz * r))
    return [("Rock", "Slate", Mesh(points, base.faces))]


def _crystal(rng, detail):
    cluster = Mesh()
    segments = detail["segments"]
    for _ in range(rng.randint(2, 4)):
        shard = Mesh()
        height = rng.uniform(0.9, 1.7)
        radius = rng.uniform(0.16, 0.28)
        apex_top = shard.vertex((0.0, height, 0.0))
        apex_bottom = shard.vertex((0.0, -0.2, 0.0))
        ring = _ring(shard, segments, radius, height * 0.38)
        for i in range(segments):
            j = (i + 1) % segments
            shard.tri(apex_top, ring[i], ring[j])
            shard.tri(apex_bottom, ring[j], ring[i])
        shard.rotated_y(rng.uniform(0.0, 360.0))
        shard.moved(rng.uniform(-0.45, 0.45), 0.0, rng.uniform(-0.45, 0.45))
        cluster.merge(shard)
    return [("Crystal", "Ice", cluster, (170, 214, 232))]


def _stalagmite(rng, detail):
    mesh = Mesh()
    segments = detail["segments"]
    levels = 4 + (1 if detail["subdiv"] > 1 else 0)
    height = rng.uniform(1.2, 2.0)
    radius = rng.uniform(0.34, 0.48)
    rings = []
    for level in range(levels + 1):
        t = level / levels
        y = height * t
        r = radius * (1.0 - t) ** 1.25 + 0.02
        jitter = [1.0 + rng.uniform(-0.18, 0.18) for _ in range(segments)]
        rings.append(_ring(mesh, segments, r, y, phase=rng.uniform(0, 0.4), jitter=jitter))
    for level in range(levels):
        _stitch(mesh, rings[level], rings[level + 1], segments)
    _cap(mesh, rings[0], up=False)
    _cap(mesh, rings[-1], up=True)
    return [("Stalagmite", "Basalt", mesh)]


def _tree(rng, detail):
    trunk = cylinder(detail["segments"], 0.16, 0.10, 1.45)
    trunk.rotated_y(rng.uniform(0, 360))
    canopy = Mesh()
    for radius, y, dx, dz in ((0.62, 1.45, 0.0, 0.0), (0.44, 1.85, 0.22, -0.14), (0.36, 2.05, -0.16, 0.18)):
        blob = icosphere(max(1, detail["subdiv"] - 1))
        blob.scaled(radius, radius * 0.88, radius)
        blob.moved(dx, y, dz)
        canopy.merge(blob)
    return [
        ("Trunk", "Wood", trunk),
        ("Canopy", "LeafyGrass", canopy),
    ]


def _bush(rng, detail):
    mesh = Mesh()
    for radius, dx, dz in ((0.5, 0.0, 0.0), (0.36, 0.34, 0.18), (0.32, -0.3, -0.2)):
        blob = icosphere(max(1, detail["subdiv"] - 1))
        blob.scaled(radius, radius * 0.78, radius)
        blob.moved(dx, radius * 0.7, dz)
        blob.rotated_y(rng.uniform(0, 360))
        mesh.merge(blob)
    return [("Bush", "LeafyGrass", mesh)]


def _mushroom(rng, detail):
    stem = cylinder(8, 0.14, 0.11, 0.7)
    cap = icosphere(max(1, detail["subdiv"] - 1))
    cap.scaled(0.62, 0.34, 0.62)
    cap.moved(0.0, 0.62, 0.0)
    return [
        ("Stem", "SmoothPlastic", stem, (232, 226, 212)),
        ("Cap", "Slate", cap, (188, 62, 58)),
    ]


def _crate(rng, detail):
    body = box((1.0, 1.0, 1.0))
    frame = Mesh()
    bar = 0.085
    inner = 0.5 - bar / 2.0
    # four vertical corner posts
    for x in (-inner, inner):
        for z in (-inner, inner):
            frame.merge(box((bar, 1.0, bar), origin=(x, 0.0, z)))
    # eight horizontal rails: top and bottom, along X and along Z
    for y in (0.0, 1.0 - bar):
        for z in (-inner, inner):
            frame.merge(box((1.0 + bar / 2, bar, bar), origin=(0.0, y, z)))
        for x in (-inner, inner):
            frame.merge(box((bar, bar, 1.0 + bar / 2), origin=(x, y, 0.0)))
    return [
        ("Body", "WoodPlanks", body),
        ("Frame", "Wood", frame),
    ]


def _barrel(rng, detail):
    body = cylinder(detail["segments"], 0.45, 0.45, 1.0)
    bands = Mesh()
    for y in (0.16, 0.78):
        ring = cylinder(detail["segments"], 0.485, 0.485, 0.07)
        ring.moved(0.0, y, 0.0)
        bands.merge(ring)
    return [
        ("Body", "WoodPlanks", body),
        ("Bands", "Metal", bands),
    ]


def _column(rng, detail):
    mesh = Mesh()
    base = box((1.0, 0.14, 1.0))
    shaft = cylinder(detail["segments"], 0.36, 0.33, 1.9)
    shaft.moved(0.0, 0.14, 0.0)
    capital = box((0.92, 0.16, 0.92))
    capital.moved(0.0, 2.04, 0.0)
    mesh.merge(base).merge(shaft).merge(capital)
    return [("Column", "Marble", mesh)]


def _arch(rng, detail):
    segments = detail["arc"]
    outer, inner = 1.3, 0.92
    depth = 0.48
    mesh = Mesh()
    outer_rings, inner_rings = [], []
    for i in range(segments + 1):
        t = math.pi * i / segments
        ox, oy = math.cos(t) * outer, math.sin(t) * outer
        ix, iy = math.cos(t) * inner, math.sin(t) * inner
        outer_rings.append((mesh.vertex((ox, oy, -depth / 2)), mesh.vertex((ox, oy, depth / 2))))
        inner_rings.append((mesh.vertex((ix, iy, -depth / 2)), mesh.vertex((ix, iy, depth / 2))))
    for i in range(segments):
        # outer and inner curved surfaces
        mesh.quad(outer_rings[i][0], outer_rings[i][1], outer_rings[i + 1][1], outer_rings[i + 1][0])
        mesh.quad(inner_rings[i][0], inner_rings[i + 1][0], inner_rings[i + 1][1], inner_rings[i][1])
        # flat sides
        mesh.quad(outer_rings[i][0], outer_rings[i + 1][0], inner_rings[i + 1][0], inner_rings[i][0])
        mesh.quad(outer_rings[i][1], inner_rings[i][1], inner_rings[i + 1][1], outer_rings[i + 1][1])
    # end caps
    for end in (0, segments):
        o0, o1 = outer_rings[end]
        i0, i1 = inner_rings[end]
        mesh.quad(o0, o1, i1, i0)
    return [("Arch", "Granite", mesh)]


def _fence_post(rng, detail):
    mesh = Mesh()
    post = box((0.16, 1.3, 0.16))
    mesh.merge(post)
    for y in (0.95, 0.48):
        rail = box((0.92, 0.12, 0.09))
        rail.moved(0.0, y, 0.0)
        mesh.merge(rail)
    return [("FencePost", "Wood", mesh)]


def _coin(rng, detail):
    mesh = cylinder(max(12, detail["segments"] * 2), 0.5, 0.5, 0.12)
    mesh.rotated_x(90.0)
    mesh.moved(0.0, 0.5, 0.0)
    return [("Coin", "Metal", mesh, (214, 178, 74))]


_BUILDERS = {
    "rock": _rock,
    "crystal": _crystal,
    "stalagmite": _stalagmite,
    "tree": _tree,
    "bush": _bush,
    "mushroom": _mushroom,
    "crate": _crate,
    "barrel": _barrel,
    "column": _column,
    "arch": _arch,
    "fence_post": _fence_post,
    "coin": _coin,
}

DEFAULT_MATERIAL = {
    "rock": "Slate",
    "crystal": "Ice",
    "stalagmite": "Basalt",
    "tree": "LeafyGrass",
    "bush": "LeafyGrass",
    "mushroom": "Slate",
    "crate": "WoodPlanks",
    "barrel": "WoodPlanks",
    "column": "Marble",
    "arch": "Granite",
    "fence_post": "Wood",
    "coin": "Metal",
}


def _rng_for(kind, seed):
    return random.Random((int(seed) & 0x7FFFFFFF) * 1000003 + zlib.crc32(kind.encode("utf-8")))


def _fit(groups, size):
    """Uniformly scale every group so the composite max dimension == `size`,
    then rest each on y=0 with a centred footprint."""
    low = [float("inf")] * 3
    high = [float("-inf")] * 3
    for group in groups:
        mesh = Mesh(group["points"], group["faces"])
        lo, hi = mesh.bounds()
        for k in range(3):
            low[k] = min(low[k], lo[k])
            high[k] = max(high[k], hi[k])
    dims = [max(1e-6, high[k] - low[k]) for k in range(3)]
    scale = float(size) / max(dims)
    cx = (low[0] + high[0]) / 2.0
    cz = (low[2] + high[2]) / 2.0
    for group in groups:
        group["points"] = [
            (round((x - cx) * scale, 4), round((y - low[1]) * scale, 4), round((z - cz) * scale, 4))
            for x, y, z in group["points"]
        ]
    return groups


def build(kind, seed=1, size=4.0, detail="medium", material=None, color=None):
    """Build one prop. Returns groups: name/material/color/points/faces/normals."""
    if kind not in _BUILDERS:
        raise ValueError(f"unknown mesh kind {kind!r}; choose one of: {', '.join(KINDS)}")
    if detail not in _DETAIL:
        raise ValueError(f"unknown detail {detail!r}; choose one of: {', '.join(DETAILS)}")
    size = float(size)
    if not (0.5 <= size <= 64.0):
        raise ValueError("size must be between 0.5 and 64 studs")
    rng = _rng_for(kind, seed)
    raw = _BUILDERS[kind](rng, _DETAIL[detail])
    groups = []
    for item in raw:
        name, mat, mesh = item[0], item[1], item[2]
        tint = item[3] if len(item) > 3 else None
        groups.append(_group(name, mat, mesh, tint))
    if material and len(groups) == 1:
        groups[0]["material"] = str(material)
        groups[0]["color"] = list(color or MATERIAL_COLORS.get(str(material), groups[0]["color"]))
    elif color and len(groups) == 1:
        groups[0]["color"] = [int(c) for c in color]
    _fit(groups, size)
    for group in groups:
        mesh = Mesh(group["points"], group["faces"])
        mesh.validate()
        group["normals"] = [mesh.face_normal(f) for f in group["faces"]]
    stats = group_stats(groups)
    if stats["vertices"] > MAX_VERTICES or stats["triangles"] > MAX_TRIANGLES:
        raise ValueError(f"mesh too dense ({stats['vertices']} vertices, {stats['triangles']} triangles); "
                         f"caps are {MAX_VERTICES}/{MAX_TRIANGLES} - use a lower detail")
    if stats["triangles"] == 0:
        raise ValueError("recipe produced no triangles")
    return groups


def group_stats(groups):
    verts = sum(len(g["points"]) for g in groups)
    tris = sum(len(g["faces"]) for g in groups)
    low = [float("inf")] * 3
    high = [float("-inf")] * 3
    for group in groups:
        for p in group["points"]:
            for k in range(3):
                low[k] = min(low[k], p[k])
                high[k] = max(high[k], p[k])
    extents = [round(high[k] - low[k], 3) for k in range(3)]
    return {
        "vertices": verts,
        "triangles": tris,
        "groups": len(groups),
        "extents": extents,
        "units": UNIT,
    }


def geometry_hash(groups):
    """Stable SHA-256 of the geometry: the same seed must hash the same."""
    canonical = json.dumps(
        [[g["name"], g["material"], [[round(v, 4) for v in p] for p in g["points"]], g["faces"]]
         for g in groups],
        separators=(",", ":"), sort_keys=True,
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


# --------------------------------------------------------------------------- #
# Wavefront OBJ / MTL (for the Roblox 3D Importer)
# --------------------------------------------------------------------------- #

def _mtl_name(group_name):
    return "".join(ch if ch.isalnum() or ch in "_-" else "_" for ch in group_name) or "Material"


def obj_text(groups, name="mesh"):
    lines = [f"# {SCHEMA} — {name} — units: {UNIT}"]
    lines.append("# Winding is outward; Y is up. Import with the Roblox 3D Importer.")
    face_base = 0
    normal_base = 0
    for group in groups:
        lines.append(f"o {name}_{_mtl_name(group['name'])}")
        lines.append(f"usemtl {_mtl_name(group['name'])}")
        for x, y, z in group["points"]:
            lines.append(f"v {x:.4f} {y:.4f} {z:.4f}")
        normals = group.get("normals") or [Mesh(group["points"], group["faces"]).face_normal(f)
                                           for f in group["faces"]]
        for nx, ny, nz in normals:
            lines.append(f"vn {nx:.4f} {ny:.4f} {nz:.4f}")
        for index, face in enumerate(group["faces"]):
            a, b, c = (i + 1 + face_base for i in face)
            n = index + 1 + normal_base
            lines.append(f"f {a}//{n} {b}//{n} {c}//{n}")
        face_base += len(group["points"])
        normal_base += len(group["faces"])
    return "\n".join(lines) + "\n"


def mtl_text(groups):
    lines = [f"# {SCHEMA} materials"]
    for group in groups:
        r, g, b = group["color"]
        lines.extend([
            f"newmtl {_mtl_name(group['name'])}",
            f"Kd {r / 255.0:.4f} {g / 255.0:.4f} {b / 255.0:.4f}",
            "Ka 0.0000 0.0000 0.0000",
            "Ks 0.0800 0.0800 0.0800",
            "Ns 8.0",
            "d 1.0",
            "illum 2",
            "",
        ])
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# preview renderer (flat-shaded, orthographic, z-buffered)
# --------------------------------------------------------------------------- #

def _png_bytes(width, height, rgb):
    raw = bytearray()
    stride = width * 3
    for y in range(height):
        raw.append(0)
        raw.extend(rgb[y * stride:(y + 1) * stride])

    def chunk(tag, payload):
        body = tag + payload
        return struct.pack(">I", len(payload)) + body + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr)
            + chunk(b"IDAT", zlib.compress(bytes(raw), 6)) + chunk(b"IEND", b""))


def _rotate(view, point):
    az, el = view
    ca, sa = math.cos(az), math.sin(az)
    x, y, z = point
    x1 = x * ca + z * sa
    z1 = -x * sa + z * ca
    ce, se = math.cos(el), math.sin(el)
    y2 = y * ce - z1 * se
    z2 = y * se + z1 * ce
    return (x1, y2, z2)


def render_preview_png(groups, width=512, height=384, azimuth=-38.0, elevation=20.0,
                       background=(20, 23, 30), supersample=2):
    """Render the generated triangles to PNG bytes.

    Flat-shaded, orthographic, z-buffered and supersampled. It renders the same
    vertices that go to Studio and to the OBJ, so the picture is evidence about
    the geometry, never about what Studio accepted.
    """
    width = max(160, min(int(width), 1280))
    height = max(120, min(int(height), 960))
    ss = max(1, min(int(supersample), 3))
    w, h = width * ss, height * ss
    view = (math.radians(azimuth), math.radians(elevation))

    tris = []
    for group in groups:
        mesh = Mesh(group["points"], group["faces"])
        color = tuple(int(c) for c in group["color"])
        for face in group["faces"]:
            pts = [_rotate(view, p) for p in (mesh.points[i] for i in face)]
            normal = _rotate(view, mesh.face_normal(face))
            tris.append((pts, color, normal))
    if not tris:
        raise ValueError("nothing to render")

    xs = [p[0] for pts, _, _ in tris for p in pts]
    ys = [p[1] for pts, _, _ in tris for p in pts]
    min_x, max_x = min(xs), max(xs)
    min_y, max_y = min(ys), max(ys)
    span_x = max(1e-6, max_x - min_x)
    span_y = max(1e-6, max_y - min_y)
    scale = min((w * 0.80) / span_x, (h * 0.80) / span_y)
    cx = (min_x + max_x) / 2.0
    cy = (min_y + max_y) / 2.0

    top = tuple(int(c) for c in background)
    bottom = tuple(min(255, int(c * 1.9 + 14)) for c in top)
    canvas = bytearray(w * h * 3)
    for y in range(h):
        t = y / max(1, h - 1)
        row = bytes(int(top[k] + (bottom[k] - top[k]) * t) for k in range(3))
        canvas[y * w * 3:(y + 1) * w * 3] = row * w

    # Camera looks down -Z, so a *larger* z is nearer. The key light sits behind the
    # viewer's shoulder (+Z), otherwise every front face renders as a dark cavity.
    depth = [float("-inf")] * (w * h)
    key = _normalize((-0.42, 0.62, 0.66))
    fill = _normalize((0.58, 0.12, 0.40))
    for pts, color, normal in tris:
        screen = [((w / 2.0 + (p[0] - cx) * scale),
                   (h / 2.0 - (p[1] - cy) * scale),
                   p[2]) for p in pts]
        area = ((screen[1][0] - screen[0][0]) * (screen[2][1] - screen[0][1])
                - (screen[1][1] - screen[0][1]) * (screen[2][0] - screen[0][0]))
        if abs(area) < 1e-9:
            continue
        light = max(0.0, _dot(normal, key)) * 0.74 + max(0.0, _dot(normal, fill)) * 0.22
        intensity = 0.28 + min(1.0, light)
        rgb = bytes(min(255, max(0, int(c * intensity))) for c in color)
        x0 = max(0, int(math.floor(min(p[0] for p in screen))))
        x1 = min(w - 1, int(math.ceil(max(p[0] for p in screen))))
        y0 = max(0, int(math.floor(min(p[1] for p in screen))))
        y1 = min(h - 1, int(math.ceil(max(p[1] for p in screen))))
        if x1 < x0 or y1 < y0:
            continue
        inv = 1.0 / area
        for py in range(y0, y1 + 1):
            sy = py + 0.5
            base = py * w
            for px in range(x0, x1 + 1):
                sx = px + 0.5
                w0 = ((screen[1][0] - sx) * (screen[2][1] - sy)
                      - (screen[1][1] - sy) * (screen[2][0] - sx)) * inv
                if w0 < -1e-6:
                    continue
                w1 = ((screen[2][0] - sx) * (screen[0][1] - sy)
                      - (screen[2][1] - sy) * (screen[0][0] - sx)) * inv
                if w1 < -1e-6:
                    continue
                w2 = 1.0 - w0 - w1
                if w2 < -1e-6:
                    continue
                z = w0 * screen[0][2] + w1 * screen[1][2] + w2 * screen[2][2]
                index = base + px
                if z > depth[index]:
                    depth[index] = z
                    canvas[index * 3:index * 3 + 3] = rgb

    out = bytearray(width * height * 3)
    count = ss * ss
    for y in range(height):
        for x in range(width):
            r = g = b = 0
            for oy in range(ss):
                row = (y * ss + oy) * w + x * ss
                for ox in range(ss):
                    idx = (row + ox) * 3
                    r += canvas[idx]
                    g += canvas[idx + 1]
                    b += canvas[idx + 2]
            pos = (y * width + x) * 3
            out[pos] = r // count
            out[pos + 1] = g // count
            out[pos + 2] = b // count
    return _png_bytes(width, height, out)


# --------------------------------------------------------------------------- #
# Studio sink: Luau that builds MeshParts from the triangles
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


def build_luau(groups, parent="Workspace.ArenaMeshes", model_name="Mesh", position=(0.0, 0.0, 0.0),
               rotation_y=0.0, anchored=True, can_collide=True, cast_shadow=True,
               collision_fidelity="Default", render_fidelity="Automatic", replace_existing=True):
    """Luau that builds one MeshPart per group under `<parent>.<model_name>`."""
    if collision_fidelity not in COLLISION_FIDELITIES:
        raise ValueError(f"collisionFidelity must be one of {COLLISION_FIDELITIES}")
    if render_fidelity not in RENDER_FIDELITIES:
        raise ValueError(f"renderFidelity must be one of {RENDER_FIDELITIES}")
    px, py, pz = (float(position[0]), float(position[1]), float(position[2]))
    chunks = []
    for group in groups:
        flat_points = [v for p in group["points"] for v in p]
        flat_faces = [i for f in group["faces"] for i in f]
        normals = group.get("normals") or [Mesh(group["points"], group["faces"]).face_normal(f)
                                           for f in group["faces"]]
        flat_normals = [v for n in normals for v in n]
        chunks.append(
            "{" + ",".join([
                "name=" + _lua_quote(group["name"]),
                "material=" + _lua_quote(group["material"]),
                "color={" + ",".join(str(int(c)) for c in group["color"]) + "}",
                "vertexCount=" + str(len(group["points"])),
                "faceCount=" + str(len(group["faces"])),
                "points=" + _lua_list(flat_points),
                "faces=" + _lua_list(flat_faces),
                "normals=" + _lua_list(flat_normals),
            ]) + "}"
        )
    chunks_text = ",\n".join(chunks)
    return f"""-- {SCHEMA} · generated by roblox-bridge/meshgen.py
-- Builds one MeshPart per group from raw triangles. One execute_luau call is one
-- ChangeHistoryService recording, so this whole prop is a single Ctrl+Z.
local AssetService = game:GetService("AssetService")
local parentPath = {_lua_quote(parent)}
local modelName = {_lua_quote(model_name)}
local anchored = {"true" if anchored else "false"}
local canCollide = {"true" if can_collide else "false"}
local castShadow = {"true" if cast_shadow else "false"}
local collisionFidelity = {_lua_quote(collision_fidelity)}
local renderFidelity = {_lua_quote(render_fidelity)}
local replaceExisting = {"true" if replace_existing else "false"}
local origin = CFrame.new({_fmt(px)}, {_fmt(py)}, {_fmt(pz)}) * CFrame.Angles(0, math.rad({_fmt(float(rotation_y))}), 0)
local groups = {{
{chunks_text}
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
}}
if not (api.editableMesh and api.createMeshPart and api.content) then
	return {{
		status = "editable_mesh_unavailable",
		api = api,
		detail = "This Studio build does not expose AssetService:CreateEditableMesh, CreateMeshPartAsync and Content.fromObject together. Geometry is still in the returned OBJ; import it with the 3D Importer.",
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
local model = Instance.new("Model")
model.Name = modelName
model.Parent = root

local parts, failures = {{}}, {{}}
for _, group in ipairs(groups) do
	local mesh = AssetService:CreateEditableMesh()
	if mesh == nil then
		table.insert(failures, {{name = group.name, error = "CreateEditableMesh returned nil (editable memory budget or permission)"}})
	else
		local okBuild, buildErr = pcall(function()
			local ids = {{}}
			for i = 0, group.vertexCount - 1 do
				ids[i] = mesh:AddVertex(Vector3.new(
					group.points[i * 3 + 1], group.points[i * 3 + 2], group.points[i * 3 + 3]))
			end
			for f = 0, group.faceCount - 1 do
				local a = ids[group.faces[f * 3]]
				local b = ids[group.faces[f * 3 + 1]]
				local c = ids[group.faces[f * 3 + 2]]
				local faceId = mesh:AddTriangle(a, b, c)
				-- Normals are an enhancement, not a requirement: a build without
				-- AddNormal still gets the geometry, just with computed normals.
				pcall(function()
					local normalId = mesh:AddNormal(Vector3.new(
						group.normals[f * 3 + 1], group.normals[f * 3 + 2], group.normals[f * 3 + 3]))
					mesh:SetFaceNormals(faceId, {{normalId, normalId, normalId}})
				end)
			end
		end)
		if not okBuild then
			pcall(function() mesh:Destroy() end)
			table.insert(failures, {{name = group.name, error = tostring(buildErr)}})
		else
			pcall(function() mesh:RemoveUnused() end)
			local okPart, partOrErr = pcall(function()
				return AssetService:CreateMeshPartAsync(Content.fromObject(mesh))
			end)
			if not okPart or partOrErr == nil then
				pcall(function() mesh:Destroy() end)
				table.insert(failures, {{name = group.name, error = tostring(partOrErr)}})
			else
				local part = partOrErr
				part.Name = group.name
				part.Anchored = anchored
				part.CanCollide = canCollide
				part.CastShadow = castShadow
				part.CFrame = origin
				pcall(function() part.Material = Enum.Material[group.material] end)
				pcall(function() part.Color = Color3.fromRGB(group.color[1], group.color[2], group.color[3]) end)
				pcall(function() part.CollisionFidelity = Enum.CollisionFidelity[collisionFidelity] end)
				pcall(function() part.RenderFidelity = Enum.RenderFidelity[renderFidelity] end)
				pcall(function() part.DoubleSided = true end)
				part.Parent = model
				table.insert(parts, {{
					name = part.Name,
					path = modelName,
					className = part.ClassName,
					size = {{part.Size.X, part.Size.Y, part.Size.Z}},
					vertices = group.vertexCount,
					triangles = group.faceCount,
					material = group.material,
				}})
			end
		end
	end
end

if #parts == 0 then
	model:Destroy()
	return {{
		status = "failed",
		api = api,
		failures = failures,
		parentPath = parentPath,
		elapsedMs = math.floor((os.clock() - started) * 1000),
	}}
end

return {{
	status = #failures == 0 and "created" or "partial",
	api = api,
	model = modelName,
	modelPath = model:GetFullName(),
	parts = parts,
	failures = failures,
	parentPath = parentPath,
	elapsedMs = math.floor((os.clock() - started) * 1000),
}}
"""
