"""Insert longitudinally spaced closed rings on an exact indexed strip."""

from collections import Counter, defaultdict
from dataclasses import dataclass
from fractions import Fraction
from math import fsum

from aminate_bend_mesh import _edge, quad_is_distorted
from maya_retopology_chart_lattice import polar_triangle_quads
from maya_retopology_global_flow import _face_area, _face_edges, audit_global_rows


@dataclass(frozen=True)
class IndexedRingRefinement:
    points: tuple
    polygons: tuple
    owners: tuple
    corner_weights: tuple
    vertex_origins: tuple
    rings: tuple
    severe_area: float
    row_quality: dict


_CORNERS = ((1, 0, 0), (0, 1, 0), (0, 0, 1))


def _lerp(a, b, t):
    return tuple((1 - t) * x + t * y for x, y in zip(a, b, strict=True))


def _triangle_layout(triangles, rings):
    memberships = defaultdict(list)
    for level, ring in enumerate(rings):
        for edge in _face_edges(ring):
            memberships[edge].append(level)
    if not rings or any(len(levels) != 1 for levels in memberships.values()):
        raise ValueError("Source cross sections need distinct indexed edges.")
    vertex_level = {vertex: level for level, ring in enumerate(rings) for vertex in ring}
    if len(vertex_level) != sum(map(len, rings)):
        raise ValueError("Source cross sections cannot share vertices.")
    layout = []
    for triangle in triangles:
        sides = [(i, levels[0]) for i, edge in enumerate(_face_edges(triangle))
                 if (levels := memberships.get(edge))]
        if not sides and all(vertex_level.get(v) in (None, 0, len(rings) - 1) for v in triangle):
            layout.append((0, None, None))
            continue
        if len(sides) != 1:
            raise ValueError("Each source triangle needs exactly one indexed cross-section edge.")
        side, level = sides[0]
        tip = vertex_level.get(triangle[(side + 2) % 3])
        if tip is not None and abs(level - tip) != 1:
            raise ValueError("A source triangle crosses more than one strip segment.")
        if tip is None and level not in (0, len(rings) - 1):
            raise ValueError("A tip can only terminate an end ring.")
        layout.append((side, level, tip))
    return tuple(layout)


def _build(points, triangles, layout, levels):
    output, faces, owners, weights, paths = list(points), [], [], [], defaultdict(list)
    origins = [((vertex, 1),) for vertex in range(len(points))]
    indices = {row: vertex for vertex, row in enumerate(origins)}

    def add(owner, row):
        origin = tuple(sorted((v, w) for v, w in zip(triangles[owner], row, strict=True) if w))
        if origin not in indices:
            indices[origin] = len(output)
            origins.append(origin)
            anchor = points[origin[0][0]]
            output.append(tuple(x + fsum(float(w) * (points[v][axis] - x) for v, w in origin)
                                for axis, x in enumerate(anchor)))
        return indices[origin]

    def face(owner, rows):
        faces.append(tuple(add(owner, row) for row in rows))
        owners.append(owner)
        weights.append(rows)

    def cap(owner, corners):
        a, b, c = corners
        parent = tuple(add(owner, row) for row in corners)
        middle = add(owner, _lerp(a, b, Fraction(1, 2)))

        def interpolate(row):
            rational = tuple(Fraction(value) for value in row)
            return tuple(sum(w * p[axis] for w, p in zip(rational, corners, strict=True)) for axis in range(3))

        def inset(row):
            return add(owner, interpolate(row))

        for vertices, bary in polar_triangle_quads(parent, _edge(*parent[:2]), middle, inset):
            faces.append(vertices)
            owners.append(owner)
            weights.append(tuple(interpolate(row) for row in bary))

    for owner, (side, base, tip) in enumerate(layout):
        a, b, c = (_CORNERS[(side + i) % 3] for i in range(3))
        if tip is None:
            ab, bc, ca = (_lerp(x, y, Fraction(1, 2)) for x, y in ((a, b), (b, c), (c, a)))
            center = (Fraction(1, 3),) * 3
            for x, y, z in ((a, ab, ca), (b, bc, ab), (c, ca, bc)):
                face(owner, (x, y, center, z))
            continue
        boundaries = levels[min(tip, base)]
        if base > tip:
            boundaries = tuple(1 - t for t in boundaries[::-1])
        rows = []
        for t in (0, *boundaries):
            left, right = _lerp(a, c, t), _lerp(b, c, t)
            rows.append((left, _lerp(left, right, Fraction(1, 2)), right))
            if t:
                world_level = t if base < tip else 1 - t
                path = tuple(add(owner, knot) for knot in rows[-1])
                paths[min(tip, base), world_level].append(path)
        for lower, upper in zip(rows, rows[1:]):
            for i in range(2):
                face(owner, (lower[i], lower[i + 1], upper[i + 1], upper[i]))
        cap(owner, (rows[-1][0], rows[-1][-1], c))
    return output, faces, owners, weights, origins, paths


def _closed_rings(paths, faces):
    incident = defaultdict(list)
    for face in faces:
        for i, vertex in enumerate(face):
            incident[vertex].append((face[i - 1], face[(i + 1) % 4]))
    loops = []
    for path in paths.values():
        neighbors = defaultdict(set)
        for row in path:
            for a, b in zip(row, row[1:]):
                neighbors[a].add(b)
                neighbors[b].add(a)
        if any(len(adjacent) != 2 or len(incident[v]) != 4
               or any(set(wedge) == adjacent for wedge in incident[v]) for v, adjacent in neighbors.items()):
            continue
        first = min(neighbors)
        route = [first, min(neighbors[first])]
        while len(route) <= len(neighbors):
            target, = neighbors[route[-1]] - {route[-2]}
            if target == first:
                if len(route) == len(neighbors):
                    loops.append(tuple(route))
                break
            route.append(target)
    return tuple(loops)


def _strip_inputs(points, source_triangles, section_rings):
    points = tuple(tuple(p) for p in points)
    triangles = tuple(tuple(t) for t in source_triangles)
    rings = tuple(tuple(r) for r in section_rings)
    if (not triangles or len(rings) < 2 or any(len(ring) < 3 for ring in rings)
            or any(len(t) != 3 or len(set(t)) != 3 for t in triangles)
            or any(vertex < 0 or vertex >= len(points) for row in (*triangles, *rings) for vertex in row)):
        raise ValueError("Expected indexed native triangles and at least two simple source rings.")
    directions = defaultdict(list)
    incidences = defaultdict(list)
    for owner, (a, b, c) in enumerate(triangles):
        for x, y in ((a, b), (b, c), (c, a)):
            directions[_edge(x, y)].append((x, y))
            incidences[_edge(x, y)].append(owner)
    if any(len(rows) > 2 or (len(rows) == 2 and rows[0] != rows[1][::-1])
           for rows in directions.values()):
        raise ValueError("Source strip needs consistently oriented manifold edges.")
    for ring in rings:
        if any(edge not in directions for edge in _face_edges(ring)):
            raise ValueError("Source rings must follow original indexed edges.")
    layout = _triangle_layout(triangles, rings)
    reachable, queue = {0}, [0]
    for owner in queue:
        for edge in _face_edges(triangles[owner]):
            for neighbor in incidences[edge]:
                if neighbor not in reachable:
                    reachable.add(neighbor)
                    queue.append(neighbor)
    if len(reachable) != len(triangles):
        raise ValueError("Refine one connected indexed strip at a time.")
    coverage = Counter((base, tip, _face_edges(triangle)[side]) for triangle, (side, base, tip)
                       in zip(triangles, layout, strict=True) if tip is not None)
    for level, ring in enumerate(rings):
        for adjacent in (level - 1, level + 1):
            if 0 <= adjacent < len(rings) and any(coverage[level, adjacent, edge] != 1 for edge in _face_edges(ring)):
                raise ValueError("Each cross-section edge needs one native owner in each adjacent strip segment.")
    return points, triangles, rings, layout


def _interval_area(triangle, lower, upper):
    """Severe physical area for the actual two-quad row, or its terminal cap."""
    a, b, c = triangle
    left, right = _lerp(a, c, lower), _lerp(b, c, lower)
    middle = _lerp(left, right, .5)
    if upper == 1:
        cap_points = [left, right, c, middle]

        def inset(weights):
            cap_points.append(tuple(fsum(w * p[axis] for w, p in zip(weights, (left, right, c), strict=True))
                                    for axis in range(3)))
            return len(cap_points) - 1

        faces = tuple(face for face, _ in polar_triangle_quads((0, 1, 2), (0, 1), 3, inset))
        points = cap_points
    else:
        other_left, other_right = _lerp(a, c, upper), _lerp(b, c, upper)
        points = (left, middle, right, other_left, _lerp(other_left, other_right, .5), other_right)
        faces = ((0, 1, 4, 3), (1, 2, 5, 4))
    return fsum(_face_area(points, face) for face in faces if quad_is_distorted([points[v] for v in face]))


def optimize_indexed_ring_levels(points, source_triangles, section_rings, *, intervals, resolution=16):
    """Choose a bounded, ordered set of native strip cuts by measured severe area.

    A search station is shared by both sides of each original diagonal. Every
    scored interval uses the same face construction as the final exact plan.
    """
    if not 2 <= intervals <= 8 or not 2 * intervals <= resolution <= 24:
        raise ValueError("Use two to eight intervals and up to 24 search subdivisions.")
    points, triangles, rings, layout = _strip_inputs(points, source_triangles, section_rings)
    segments = defaultdict(list)
    for triangle, (side, base, tip) in zip(triangles, layout, strict=True):
        if tip is not None:
            rotated = tuple(points[triangle[(side + i) % 3]] for i in range(3))
            segments[min(base, tip)].append((rotated, base < tip))
    levels = []
    for segment in range(len(rings) - 1):
        if not segments[segment]:
            raise ValueError("A strip segment needs source faces on both cross sections.")
        transitions = {}
        for a in range(resolution - 1):
            for b in range(a + 2, resolution + 1):
                low, high = a / resolution, b / resolution
                transitions[a, b] = fsum(_interval_area(triangle, low, high) if forward
                                         else _interval_area(triangle, 1 - high, 1 - low)
                                         for triangle, forward in segments[segment])
        paths = {0: (0., 0., ())}
        for stage in range(1, intervals + 1):
            destinations = range(2 * stage, resolution - 2 * (intervals - stage) + 1)
            paths = {b: min((area + transitions[a, b], spacing + abs(b - a - resolution / intervals), (*path, b))
                            for a, (area, spacing, path) in paths.items() if b - a >= 2)
                     for b in destinations}
        levels.append(tuple(Fraction(i, resolution) for i in paths[resolution][2][:-1]))
    return tuple(levels)


def build_indexed_ring_refinement(points, source_triangles, section_rings, levels):
    """Refine one indexed strip with ordered fractional cuts between every pair of rings.

    Each output face is contained in one original native triangle under either
    output diagonal. Indices and exact rational owner weights preserve shared
    edges without merging coincident but unrelated sheets. Callers still verify
    the returned provenance against actual geometry, UVs and native winding.
    """
    points, triangles, rings, layout = _strip_inputs(points, source_triangles, section_rings)
    levels = tuple(tuple(map(Fraction, row)) for row in levels)
    if (len(levels) != len(rings) - 1
            or any(not row or any(a >= b for a, b in zip((0, *row), (*row, 1))) for row in levels)):
        raise ValueError("Each strip segment needs ordered interior cut fractions.")
    output, faces, owners, weights, origins, paths = _build(points, triangles, layout, levels)
    area = fsum(_face_area(output, face) for face in faces if quad_is_distorted([output[v] for v in face]))
    return IndexedRingRefinement(tuple(output), tuple(faces), tuple(owners), tuple(weights), tuple(origins),
                                 _closed_rings(paths, faces), area, audit_global_rows(output, faces))
