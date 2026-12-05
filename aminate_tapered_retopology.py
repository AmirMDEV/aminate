"""Rebuild elongated, tapered shells with closed rows and a preserved UV seam."""

from bisect import bisect_right
from collections import Counter, defaultdict
from itertools import accumulate
from math import hypot

import maya.api.OpenMaya as om

from aminate_bend_mesh import audit_quad_flow


def _edge(a, b):
    return (a, b) if a < b else (b, a)


def _ordered_rim(triangles, edges):
    boundary = {edge for edge, faces in edges.items() if len(faces) == 1}
    if len(boundary) != 4:
        return ()
    following = {}
    for a, b in (edge for triangle in triangles for edge in zip(triangle, triangle[1:] + triangle[:1])):
        if _edge(a, b) in boundary:
            following[a] = b
    if len(following) != 4 or following.keys() != set(following.values()):
        return ()
    first = min(following)
    rim = [first]
    for _ in range(3):
        rim.append(following[rim[-1]])
    return rim if len(set(rim)) == 4 and following[rim[-1]] == first else ()


def _axes(points, vertices):
    cloud = [points[i] for i in sorted(vertices)]
    origin = sum(cloud, om.MVector()) / len(cloud)
    centered = [point - origin for point in cloud]
    matrix = [om.MVector(*(sum(p[i] * p[j] for p in centered) for j in range(3))) for i in range(3)]

    def principal(rows, normal):
        direction = max(rows, key=lambda row: row.length()).normal()
        for _ in range(20):
            direction = om.MVector(*(row * direction for row in rows))
            direction = (direction - normal * (direction * normal)).normal()
        return direction

    axis = principal(matrix, om.MVector())
    transverse = [row - axis * (axis * row) for row in matrix]
    width = principal(transverse, axis)
    depth = axis ^ width
    sizes = tuple(max(positions) - min(positions)
                  for direction in (axis, width, depth)
                  for positions in ([p * direction for p in centered],))
    return origin, (axis, width, depth), sizes


def _sample_segment(positions, points, face, first, second, weight):
    weights = [0.0, 0.0, 0.0]
    weights[first], weights[second] = 1.0 - weight, weight
    return points[positions[first]] * (1.0 - weight) + points[positions[second]] * weight, (face, weights)


def _section(triangles, points, levels, height, start):
    segments = {}
    for face, triangle in enumerate(triangles):
        up = down = None
        for i, a in enumerate(triangle):
            j = (i + 1) % 3
            b = triangle[j]
            if (levels[a] < height) == (levels[b] < height):
                continue
            weight = (height - levels[a]) / (levels[b] - levels[a])
            item = (_edge(a, b), *_sample_segment(triangle, points, face, i, j, weight))
            if levels[b] > levels[a]:
                up = item
            else:
                down = item
        if up is not None and down is not None:
            if down[0] in segments:
                return ()
            segments[down[0]] = down, up
    order, edge = [], start
    while edge in segments:
        segment = segments.pop(edge)
        order.append(segment)
        edge = segment[1][0]
    return order if edge == start and not segments and len(order) >= 3 else ()


def _row(section, fractions, measure):
    distances = [measure(b[1] - a[1]) for a, b in section]
    if min(distances) <= 1e-14:
        return None
    cumulative = list(accumulate(distances, initial=0.0))
    positions, samples = [section[0][0][1]], [section[0][0][2]]
    for fraction in fractions[1:]:
        offset = fraction * cumulative[-1]
        index = bisect_right(cumulative, offset) - 1
        blend = (offset - cumulative[index]) / distances[index]
        a, b = section[index]
        positions.append(a[1] + (b[1] - a[1]) * blend)
        samples.append((a[2][0], [start + blend * (end - start)
                                  for start, end in zip(a[2][1], b[2][1])]))
    samples.append(section[-1][1][2])
    return positions, samples


def build_tapered_layout(source_points, triangles, uv_corners, *, ratio, spacing, rails, feature_rows):
    """Return quad positions and triangle-corner samples, or None for an unsuitable shell."""
    edges = defaultdict(list)
    for face, triangle in enumerate(triangles):
        for i, a in enumerate(triangle):
            j = (i + 1) % 3
            b = triangle[j]
            uvs = (uv_corners[face][i], uv_corners[face][j])
            edges[_edge(a, b)].append((face, uvs if a < b else uvs[::-1]))
    rim = _ordered_rim(triangles, edges)
    if not rim or any(len(linked) > 2 for linked in edges.values()):
        return None
    seams = [edge for edge, linked in edges.items() if len(linked) == 2 and linked[0][1] != linked[1][1]]
    degrees = Counter(vertex for edge in seams for vertex in edge)
    ends = {vertex for vertex, degree in degrees.items() if degree == 1}
    roots = ends.intersection(rim)
    if len(ends) != 2 or len(roots) != 1 or max(degrees.values()) > 2:
        return None
    root = next(iter(roots))
    tip = next(iter(ends - roots))
    start = rim.index(root)
    rim = rim[start:] + rim[:start]

    vertices = {vertex for triangle in triangles for vertex in triangle}
    points = {vertex: om.MVector(*source_points[vertex][:3]) for vertex in vertices}
    origin, (axis, width, depth), (length, span, thickness) = _axes(points, vertices)
    if min(length, span, thickness) <= 1e-12 or length < 3 * span or thickness > .47 * span:
        return None
    values = {v: (points[v] - origin) * axis for v in vertices}
    bottom, top = sum(values[v] for v in rim) / len(rim), values[tip]
    if top < bottom:
        bottom, top = -bottom, -top
        values = {v: -value for v, value in values.items()}
    if top - bottom <= 1e-12:
        return None
    levels = {v: min(1.0, max(0.0, (value - bottom) / (top - bottom))) for v, value in values.items()}
    levels.update(dict.fromkeys(rim, 0.0))
    levels[tip] = 1.0

    def measure(vector):
        return hypot((vector * width) / span, (vector * depth) * ratio / thickness, (vector * axis) / length)

    rim_edges = list(zip(rim, rim[1:] + rim[:1]))
    widths = [(points[b] - points[a]).length() for a, b in rim_edges]
    long_edge_parity = int(sum(widths[1::2]) > sum(widths[::2]))
    counts = [1 + (i % 2 == long_edge_parity) for i in range(4)] if rails == 6 else [rails // 4] * 4
    position_rows, sample_rows = [[]], [[]]
    distances = []
    root_uvs = []
    for (a, b), count in zip(rim_edges, counts):
        face, _ = edges[_edge(a, b)][0]
        triangle = triangles[face]
        first, second = triangle.index(a), triangle.index(b)
        root_uvs.append((uv_corners[face][first], uv_corners[face][second]))
        for step in range(count):
            point, sample = _sample_segment(triangle, points, face, first, second, step / count)
            position_rows[0].append(point)
            sample_rows[0].append(sample)
            distances.append(measure(points[b] - points[a]) / count)
    if any(a[1] != b[0] for a, b in zip(root_uvs, root_uvs[1:])):
        return None
    sample_rows[0].append(_sample_segment(triangle, points, face, first, second, 1.0)[1])
    if min(distances) <= 1e-14:
        return None
    total = sum(distances)
    fractions = [offset / total for offset in list(accumulate(distances, initial=0.0))[:-1]]
    steps = max(6, min(75, round((top - bottom) / (span * .54)) * spacing))
    planes = [(row - .089) / (steps + .7) for row in range(1, steps + 1)]
    if feature_rows:
        occupied = [0.0, *planes, 1.0]
        separation = .42 / (steps + .7)
        for level in sorted(set(levels.values())):
            level -= 1e-6
            if all(abs(level - other) > separation for other in occupied):
                occupied.append(level)
                planes.append(level)
    for height in sorted(planes):
        crossings = [edge for edge in seams if (levels[edge[0]] < height) != (levels[edge[1]] < height)]
        if len(crossings) != 1:
            return None
        section = _section(triangles, points, levels, height, crossings[0])
        result = _row(section, fractions, measure) if section else None
        if result is None:
            return None
        positions, samples = result
        position_rows.append(positions)
        sample_rows.append(samples)

    tip_faces = [(i, triangle.index(tip)) for i, triangle in enumerate(triangles) if tip in triangle]
    if len({uv_corners[i][corner] for i, corner in tip_faces}) != 1:
        return None
    tip_face, tip_corner = tip_faces[0]
    tip_sample = (tip_face, [float(i == tip_corner) for i in range(3)])
    positions = [tuple(point) for row in position_rows for point in row]
    tip_index = len(positions)
    positions.append(tuple(points[tip]))
    quads, samples = [], []
    for row, (a, b) in enumerate(zip(sample_rows, sample_rows[1:])):
        start = row * rails
        for i in range(rails):
            j = (i + 1) % rails
            quads.append((start + i, start + j, start + rails + j, start + rails + i))
            samples.append((a[i], a[i + 1], b[i + 1], b[i]))
    start = (len(position_rows) - 1) * rails
    last = sample_rows[-1]
    for i in range(0, rails, 2):
        quads.append((start + i, start + i + 1, start + (i + 2) % rails, tip_index))
        samples.append((last[i], last[i + 1], last[i + 2], tip_sample))
    return positions, quads, samples


def _uv_sample(uv_positions, corners, sample):
    face, weights = sample
    return tuple(sum(weight * uv_positions[index][axis]
                     for index, weight in zip(corners[face], weights)) for axis in range(2))


def _uv_area(a, b, c):
    return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])


def _layout_error(layout, probes, corners, uv_positions, mirrored, source_vertices, tolerance):
    points, quads, samples = layout
    data = om.MFnMeshData().create()
    mesh = om.MFnMesh()
    obj = mesh.create([om.MPoint(p) for p in points], [4] * len(quads),
                      [vertex for face in quads for vertex in face], parent=data)
    texels = [{vertex: _uv_sample(uv_positions, corners, sample)
               for vertex, sample in zip(face, row)} for face, row in zip(quads, samples)]
    counts, vertices = mesh.getTriangles()
    triangle_vertices = iter(vertices)
    for count, face in zip(counts, texels):
        for _ in range(count):
            a, b, c = [face[next(triangle_vertices)] for _ in range(3)]
            if _uv_area(a, b, c) * (-1 if mirrored else 1) <= 1e-10:
                return None

    surface = om.MMeshIntersector()
    surface.create(obj)
    if any(point.distanceTo(om.MPoint(surface.getClosestPoint(point).point)) > tolerance
           for point in source_vertices):
        return None
    uv_errors, distances = [], []
    for point, uv in probes:
        hit = surface.getClosestPoint(point)
        a, b = hit.barycentricCoords
        vertices = mesh.getPolygonTriangleVertices(hit.face, hit.triangle)
        delta = [sum(weight * texels[hit.face][v][axis]
                     for v, weight in zip(vertices, (a, b, 1 - a - b))) - uv[axis] for axis in range(2)]
        uv_errors.append(hypot(*delta))
        distances.append(point.distanceTo(om.MPoint(hit.point)))
    distances.sort()
    uv_errors.sort()
    index = int((len(probes) - 1) * .95)
    return distances[index], distances[-1], uv_errors[index]


def tapered_layout_options(source_points, triangles, corners, uv_positions, *, surface_tolerance):
    """Find seam-aware candidates and score their fit to the original surface."""
    baseline = build_tapered_layout(source_points, triangles, corners, ratio=.65,
                                    spacing=2, rails=4, feature_rows=False)
    if baseline is None:
        return ()
    signs = [_uv_area(*(uv_positions[index] for index in face)) for face in corners]
    mirrored = sum(area < -1e-10 for area in signs) > len(signs) * .5
    local_vertices = sorted({vertex for face in triangles for vertex in face})
    remap = {old: new for new, old in enumerate(local_vertices)}
    local_points = [source_points[v] for v in local_vertices]
    local_faces = [tuple(remap[v] for v in face) for face in triangles]
    vertices = [om.MPoint(point) for point in local_points]
    blends = ((1/3, 1/3, 1/3), (.6, .2, .2), (.2, .6, .2), (.2, .2, .6),
              (.8, .1, .1), (.1, .8, .1), (.1, .1, .8))
    probes = [
        (om.MPoint(*(sum(w * source_points[v][axis] for w, v in zip(weights, face)) for axis in range(3))),
         _uv_sample(uv_positions, corners, (index, weights)))
        for index, face in enumerate(triangles) for weights in blends
    ]
    variants = ((.65, 2, 4, False), (.65, 2, 4, True), (.65, 3, 4, False),
                (.65, 2, 8, False), (.65, 2, 8, True), (.65, 3, 8, True),
                (.65, 2, 6, False), (.65, 2, 6, True), (.65, 3, 6, False),
                (.35, 2, 6, False), (1., 2, 6, False))
    def evaluate(layout, rails):
        points, faces, _ = layout
        quality = audit_quad_flow(local_points, local_faces, points, faces)
        if quality["inherited_faces"] or quality["distorted_patch"] > 3:
            return None
        error = _layout_error(layout, probes, corners, uv_positions, mirrored,
                              vertices, surface_tolerance)
        if error is not None:
            return len(faces), error, rails, layout
        return None

    measured = []
    alternate_ratios = ((.35, 2, 4, False), (1., 2, 4, False))
    for candidates in (variants, alternate_ratios):
        for variant in candidates:
            ratio, spacing, rails, features = variant
            layout = baseline if variant == variants[0] else build_tapered_layout(
                source_points, triangles, corners, ratio=ratio, spacing=spacing,
                rails=rails, feature_rows=features)
            if layout is not None:
                option = evaluate(layout, rails)
                if option is not None:
                    measured.append(option)
        if measured:
            break
    if not measured:
        return ()
    reference = [max(value, 1e-10) for value in measured[0][1]]
    candidates = []
    for count, error, rails, layout in measured:
        score = sum(weight * value / baseline for weight, value, baseline
                    in zip((.275, .275, .45), error, reference))
        candidates.append((count, score, rails, layout))
    return candidates


def select_tapered_layouts(options, budget):
    """Choose one valid option per shell, minimizing combined error within the budget."""
    plans = {0: (0., [])}
    for choices in options:
        combined = {}
        for quads, (score, plan) in plans.items():
            for count, error, rails, layout in choices:
                used = quads + count
                value = score + error
                if used <= budget and (used not in combined or value < combined[used][0]):
                    combined[used] = value, [*plan, (rails, layout)]
        if not combined:
            return ()
        plans = {}
        best = float("inf")
        for used in sorted(combined):
            score, plan = combined[used]
            if score < best:
                plans[used] = score, plan
                best = score
    return next(reversed(plans.values()))[1]
