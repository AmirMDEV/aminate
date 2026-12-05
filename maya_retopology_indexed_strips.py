"""Recover exact all-quad ring strips on one indexed, open-ended triangle sheet."""

from collections import defaultdict, deque
from dataclasses import dataclass
from math import dist, fsum, isfinite

from aminate_bend_mesh import _edge, quad_is_distorted
from maya_retopology_exact_band import _verify_feature_loops
from maya_retopology_exact_guide_sheet import _sheet_incidence
from maya_retopology_global_flow import _boundary_cycles, _face_area


@dataclass(frozen=True)
class IndexedQuadStripPlan:
    points: tuple
    polygons: tuple
    native_triangles_by_quad: tuple
    native_source_triangles_by_quad: tuple
    native_source_corners_by_quad: tuple
    face_uv_sets: tuple
    face_materials: tuple
    hard_edges: tuple
    edge_creases: tuple
    section_rings: tuple
    centerline: tuple
    closed_loops: tuple
    removed_diagonals: tuple
    strip_quad_count: int
    distorted_quad_count: int


@dataclass(frozen=True)
class _Pair:
    polygon: tuple
    native: tuple
    owners: tuple
    diagonal: tuple
    cost: tuple


def _oriented(face):
    start = face.index(min(face))
    return face[start:] + face[:start]


def _edge_keys(edges, incidence):
    result = set()
    for edge in edges:
        a, b = edge
        key = _edge(a, b)
        if key not in incidence:
            raise ValueError("An indexed strip constraint names an unknown source edge.")
        result.add(key)
    return result


def _sections(triangles, edges):
    opening = _boundary_cycles(triangles)
    if len(opening) != 1:
        raise ValueError("Indexed ring strips require one unbranched opening.")
    root = opening[0]
    width = len(root)
    graph = defaultdict(set)
    for a, b in edges:
        graph[a].add(b)
        graph[b].add(a)
    depth = dict.fromkeys(root, 0)
    layers = [list(root)]
    queue = deque(root)
    while queue:
        vertex = queue.popleft()
        for neighbour in graph[vertex]:
            if neighbour in depth:
                continue
            level = depth[vertex] + 1
            depth[neighbour] = level
            if level == len(layers):
                layers.append([])
            layers[level].append(neighbour)
            queue.append(neighbour)
    rings = []
    for level, layer in enumerate(layers):
        if len(layer) != width:
            break
        neighbours = {vertex: sorted(v for v in graph[vertex] if depth[v] == level) for vertex in layer}
        if any(len(row) != 2 for row in neighbours.values()):
            break
        first = min(layer)
        ring = [first, neighbours[first][0]]
        while ring[-1] != first and len(ring) <= width:
            before, vertex = ring[-2:]
            ring.append(next(v for v in neighbours[vertex] if v != before))
        if len(ring) != width + 1 or ring[-1] != first or len(set(ring[:-1])) != width:
            break
        rings.append(tuple(ring[:-1]))
    if len(rings) < 3:
        raise ValueError("Source topology has fewer than three complete, equal-width indexed sections.")
    return tuple(rings), depth


def _corner_row(polygon, owners, triangles, source_rows):
    values = {}
    for owner in owners:
        row = source_rows[owner]
        if not row:
            return ()
        for vertex, value in zip(triangles[owner], row, strict=True):
            values[vertex] = value
    return tuple(values[vertex] for vertex in polygon)


def _chart_agrees(diagonal, owners, triangles, rows):
    a, b = owners
    if not rows[a] or not rows[b]:
        return rows[a] == rows[b]
    return all(rows[a][triangles[a].index(v)] == rows[b][triangles[b].index(v)] for v in diagonal)


def _pair(points, triangles, diagonal, owners, depth, strip_level):
    a, b = owners
    first, second = triangles[a], triangles[b]
    continuation = {}
    for face in (first, second):
        for start, end in zip(face, face[1:] + face[:1], strict=True):
            if _edge(start, end) != diagonal:
                continuation[start] = end
    if len(continuation) != 4:
        return None
    start = min(diagonal)
    polygon = [start]
    for _ in range(3):
        polygon.append(continuation[polygon[-1]])
    if set(polygon[::2]) != set(diagonal):
        return None
    polygon = tuple(polygon)
    native = (polygon[:3], (polygon[0], polygon[2], polygon[3]))
    oriented = {_oriented(face): original for face, original in ((first, a), (second, b))}
    if any(_oriented(face) not in oriented for face in native):
        return None
    if strip_level is not None:
        if any(sum(depth[v] == level for v in polygon) != 2 for level in (strip_level, strip_level + 1)):
            return None
        rail_edges = [(u, v) for u, v in continuation.items() if depth[u] != depth[v]]
        if len(rail_edges) != 2:
            return None
        length = fsum(dist(points[u], points[v]) for u, v in rail_edges)
    else:
        length = fsum(dist(points[u], points[v]) for u, v in continuation.items())
    bad = quad_is_distorted(tuple(points[v] for v in polygon))
    return _Pair(polygon, native, tuple(oriented[_oriented(face)] for face in native), diagonal, (bad, length))


def _group_pairs(indices, options, checkpoint):
    """Find a bounded exact cover, preferring lower distortion and shorter rails."""
    pending = [(frozenset(indices), (), 0, 0.)]
    best = None
    for effort in range(8192):
        if not pending:
            return None if best is None else best[1]
        if checkpoint and effort and effort % 256 == 0:
            checkpoint("Matching native triangle owners along the section…")
        remaining, chosen, distorted, distance = pending.pop()
        if best and (distorted, distance) >= best[0]:
            continue
        if not remaining:
            best = ((distorted, distance), chosen)
            continue
        candidates = None
        for owner in sorted(remaining):
            active = tuple(pair for pair in options[owner] if all(i in remaining for i in pair.owners))
            if candidates is None or len(active) < len(candidates):
                candidates = active
            if not active:
                break
        for pair in reversed(candidates):
            bad, length = pair.cost
            pending.append((remaining.difference(pair.owners), chosen + (pair,), distorted + bad, distance + length))
    return None if best is None else best[1]


def plan_indexed_quad_strips(points, triangles, *, face_materials=(), uv_corner_sets=(),
                            hard_edges=(), edge_creases=(), excluded_diagonals=(), checkpoint=None):
    """Pair native triangles across ring strips without changing indexed positions.

    Materials and each UV set follow input triangle order. A UV face row contains
    three original corner IDs or is empty. Edge constraints name indexed vertex
    pairs. Additional exclusions support a retry after native readback rejects a
    split. The preferred split has diagonal (quad[0], quad[2]). Check evaluated
    native triangles independently before accepting a result.
    """
    points, triangles = tuple(map(tuple, points)), tuple(map(tuple, triangles))
    if any(len(point) != 3 or not all(isfinite(v) for v in point) for point in points):
        raise ValueError("Indexed ring strip points must be finite 3D positions.")
    edges = _sheet_incidence(triangles, len(points))
    if any(not 0. < area < float("inf") for area in (_face_area(points, face) for face in triangles)):
        raise ValueError("An indexed ring strip needs positive native triangle area.")
    materials = tuple(face_materials)
    uv_sets = tuple(tuple(map(tuple, uv_set)) for uv_set in uv_corner_sets)
    if (materials and len(materials) != len(triangles)) or any(
            len(rows) != len(triangles) or any(len(row) not in (0, 3)
                                             or any(type(v) is not int or v < 0 for v in row) for row in rows)
            for rows in uv_sets):
        raise ValueError("Material and UV rows must be indexed by native source triangle.")
    hard = _edge_keys(hard_edges, edges)
    crease_rows = edge_creases.items() if hasattr(edge_creases, "items") else edge_creases
    creases = {}
    for edge, value in crease_rows:
        if not isfinite(value) or value < 0.:
            raise ValueError("An indexed source edge crease must be finite and nonnegative.")
        key, = _edge_keys((edge,), edges)
        if key in creases and value != creases[key]:
            raise ValueError("An indexed source edge names conflicting crease values.")
        creases[key] = value
    protected = hard | set(creases) | _edge_keys(excluded_diagonals, edges)
    rings, depth = _sections(triangles, edges)
    cap = len(rings) - 1
    groups = [[] for _ in rings]
    levels = []
    for owner, face in enumerate(triangles):
        lower, upper = min(depth[v] for v in face), max(depth[v] for v in face)
        if lower < cap and upper != lower + 1:
            raise ValueError("A native face crosses or lies within an interior section.")
        level = min(lower, cap)
        levels.append(level)
        groups[level].append(owner)
    if any(len(group) != 2 * len(rings[0]) for group in groups[:cap]):
        raise ValueError("A native strip does not have two triangles per section cell.")
    cap_faces = groups[cap]
    if not cap_faces or len(cap_faces) > 64 or len(cap_faces) % 2:
        raise ValueError("The terminal cap has no bounded exact quad cover.")
    cap_boundary = _boundary_cycles(tuple(triangles[i] for i in cap_faces))
    if len(cap_boundary) != 1 or set(cap_boundary[0]) != set(rings[-1]):
        raise ValueError("The triangle cap does not close exactly on the terminal section.")
    options = defaultdict(list)
    for diagonal, owners in edges.items():
        if len(owners) != 2 or diagonal in protected:
            continue
        a, b = owners
        if (levels[a] != levels[b] or materials and materials[a] != materials[b]
                or any(not _chart_agrees(diagonal, owners, triangles, rows) for rows in uv_sets)):
            continue
        level = levels[a]
        pair = _pair(points, triangles, diagonal, owners, depth, None if level == cap else level)
        if pair is not None:
            for owner in owners:
                options[owner].append(pair)
    for pairs in options.values():
        pairs.sort(key=lambda pair: (pair.cost, pair.diagonal))
    selected = []
    for level, group in enumerate(groups):
        if checkpoint:
            checkpoint("Recovering an indexed ring strip…" if level != cap else "Closing the indexed strip tip…")
        pairs = _group_pairs(group, options, checkpoint)
        if pairs is None:
            raise ValueError("No exact all-quad section preserves the indexed source constraints.")
        selected.extend(pairs)
    polygons = tuple(pair.polygon for pair in selected)
    loops = []
    for ring in rings[1:]:
        try:
            _verify_feature_loops(polygons, (ring,), checkpoint)
        except ValueError:
            continue
        loops.append(ring)
    if not loops:
        raise ValueError("The paired surface has no complete opposite-edge section loop.")
    _verify_feature_loops(polygons, loops, checkpoint)
    return IndexedQuadStripPlan(
        points, polygons,
        tuple(pair.native for pair in selected),
        tuple(pair.owners for pair in selected),
        tuple(tuple(tuple(triangles[owner].index(v) for v in native)
                    for native, owner in zip(pair.native, pair.owners, strict=True)) for pair in selected),
        tuple(tuple(_corner_row(pair.polygon, pair.owners, triangles, rows) for pair in selected)
              for rows in uv_sets),
        tuple(materials[pair.owners[0]] for pair in selected) if materials else (),
        tuple(sorted(hard)), tuple(sorted(creases.items())), rings,
        tuple(tuple(fsum(points[v][axis] for v in ring) / len(ring) for axis in range(3)) for ring in rings),
        tuple(loops), tuple(pair.diagonal for pair in selected), sum(map(len, groups[:cap])) // 2,
        sum(pair.cost[0] for pair in selected),
    )


def mismatched_native_quad_ids(plan, native_triangles_by_quad):
    """Locate changed native diagonals or winding by indexed face after evaluation."""
    observed = tuple(tuple(tuple(face) for face in group) for group in native_triangles_by_quad)
    if len(observed) != len(plan.polygons):
        raise ValueError("Native readback is missing indexed output faces.")
    return tuple(i for i, (planned, actual) in enumerate(zip(plan.native_triangles_by_quad, observed, strict=True))
                 if len(actual) != 2 or any(len(face) != 3 or len(set(face)) != 3 for face in actual)
                 or sorted(map(_oriented, planned)) != sorted(map(_oriented, actual)))
