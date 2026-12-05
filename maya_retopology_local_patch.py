"""Reconnect mixed faces along a local strip. Bound each native diagonal change."""

from collections import defaultdict, deque
from math import dist, hypot, isfinite

from maya_retopology_quad_recovery import (
    _compatible_corners, _edge_attributes, _face_materials, _native_faces, _native_pair_orders,
    _oriented, _pair_boundary, _verified_copy,
)


def _diagonal(triangles):
    return tuple(sorted(set(triangles[0]).intersection(triangles[1])))


def _splits(quad):
    a, b, c, d = quad
    return (((a, b, c), (a, c, d)), ((a, b, d), (b, c, d)))


def _subtract(a, b):
    return tuple(x - y for x, y in zip(a, b))


def _cross(a, b):
    return (a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0])


def _det(a, b):
    return a[0] * b[1] - a[1] * b[0]


def _at(a, b, t):
    return tuple(x + (y - x) * t for x, y in zip(a, b))


def _flip_error(points, layouts):
    """Maximum displacement on the overlay of both piecewise-affine quad maps.

    Both maps agree at every boundary vertex. On their common four-triangle
    subdivision, the maximum of the displacement norm is at the diagonal
    crossing. Require strictly convex projected geometry and nonfolded paint.
    """
    a, b, c, d = points
    ac, bd = _subtract(c, a), _subtract(d, b)
    normal = _cross(ac, bd)
    axis = max(range(3), key=lambda i: abs(normal[i]))
    axes = [i for i in range(3) if i != axis]
    def projected(v):
        return tuple(v[i] for i in axes)
    ac2, bd2, ab2 = projected(ac), projected(bd), projected(_subtract(b, a))
    area = _det(ac2, bd2)
    if not isfinite(area) or abs(area) <= hypot(*ac2) * hypot(*bd2) * 1e-10:
        return None
    t, u = _det(ab2, bd2) / area, _det(ab2, ac2) / area
    if not 1e-6 < t < 1 - 1e-6 or not 1e-6 < u < 1 - 1e-6:
        return None
    shape = dist(_at(a, c, t), _at(b, d, u))
    indices = ((0, 1, 2), (0, 2, 3), (0, 1, 3), (1, 2, 3))
    areas = [hypot(*_cross(_subtract(points[j], points[i]), _subtract(points[k], points[i])))
             for i, j, k in indices]
    if not all(isfinite(v) and v > 0 for v in areas):
        return None
    drift, density = {}, 0.
    for name, coords in layouts.items():
        if coords is None:
            continue
        areas_uv = [_det(_subtract(coords[j], coords[i]), _subtract(coords[k], coords[i]))
                    for i, j, k in indices]
        if not (all(v > 0 for v in areas_uv) or all(v < 0 for v in areas_uv)):
            return None
        ratios = [(abs(v) / world) ** .5 for v, world in zip(areas_uv, areas)]
        density = max(density, *(max(x / y, y / x) - 1 for x in ratios[:2] for y in ratios[2:]))
        drift[name] = dist(_at(coords[0], coords[2], t), _at(coords[1], coords[3], u))
    if not all(isfinite(v) for v in (shape, density, *drift.values())):
        return None
    return shape, density, drift


def _routes(faces, native, compatible, options, checkpoint):
    """Carry the unpaired half of each entered quad to the next source face."""
    edges = defaultdict(list)
    for face, polygon in enumerate(faces):
        for a, b in zip(polygon, polygon[1:] + polygon[:1]):
            edges[tuple(sorted((a, b)))].append(face)
    if any(len(uses) > 2 for uses in edges.values()):
        return None
    orphans = {f for f, p in enumerate(faces) if len(p) == 3}
    if not orphans or len(orphans) % 2:
        return None
    occupied, strips = set(), []
    work = 0
    while orphans:
        start = min(orphans)
        queue = deque([(start, native[start][0], ())])
        seen = set()
        found = None
        while queue and len(seen) < 1500 and found is None:
            current, tri, path = queue.popleft()
            work += 1
            if work > 14000:
                return None
            key = current, _oriented(tri)
            if key in seen:
                continue
            seen.add(key)
            if checkpoint and len(seen) % 128 == 1:
                checkpoint("Tracing local quad strips between mixed faces…")
            crossed = {start, *(step[1] for step in path)}
            for a, b in zip(tri, tri[1:] + tri[:1]):
                edge = tuple(sorted((a, b)))
                adjacent = edges.get(edge, ())
                if len(adjacent) != 2 or current not in adjacent:
                    continue
                other = adjacent[0] if adjacent[1] == current else adjacent[1]
                if other in occupied or other in crossed or not compatible(edge, current, other):
                    continue
                for next_tri, remainder, poly, can_flip in options(current, tri, other, edge):
                    step = (current, other, tri, next_tri, poly, can_flip)
                    if remainder is None:
                        found = path + (step,)
                        break
                    if len(path) < 14:
                        queue.append((other, remainder, path + (step,)))
                if found:
                    break
        if found is None:
            return None
        strips.append(found)
        orphans.difference_update((start, found[-1][1]))
        occupied.update(f for step in found for f in step[:2])
    return strips


def recover_strip_quad_copy(source, name, dimensions, checkpoint=None):
    """Pair isolated triangles through short quad strips with certified local surface changes."""
    import maya.api.OpenMaya as om
    import maya_guided_quadrangulation as guided
    from maya_retopology_patch_validation import certify_disk

    if not isinstance(source, om.MFnMesh):
        source = guided._mesh(source)
    counts, indices = source.getVertices()
    if 3 not in counts or sum(count == 3 for count in counts) % 2 or set(counts) - {3, 4}:
        return None
    vertices = iter(indices)
    faces = [tuple(next(vertices) for _ in range(count)) for count in counts]
    native = _native_faces(source)
    if (len(native) != len(faces)
            or any(len(set(face)) != len(face) or len(tris) != len(face) - 2 for face, tris in zip(faces, native))
            or dimensions is not None and dimensions.issues):
        return None
    points = [tuple(p)[:3] for p in source.getPoints(om.MSpace.kWorld)]
    object_points = [tuple(p)[:3] for p in source.getPoints(om.MSpace.kObject)]
    materials = _face_materials(source)
    uv_names = source.getUVSetNames()
    layouts = [list(guided._uv_face_ids(source, uv)) for uv in uv_names]
    if any(len(layout) != len(faces) or any(len(ids) not in (0, len(face)) for ids, face in zip(layout, faces))
           for layout in layouts):
        return None
    if uv_names and dimensions is None:
        return None
    texel_coords = []
    for uv in uv_names:
        width, height = dimensions.resolutions.get(uv, (2048., 2048.))
        if not all(isfinite(axis) and axis > 0 for axis in (width, height)):
            return None
        u, v = source.getUVs(uv)
        texel_coords.append(tuple((x * width, y * height) for x, y in zip(u, v)))
    smoothing, creases = _edge_attributes(source)
    protected = {edge for edge, smooth in smoothing.items() if not smooth} | creases.keys()

    def soft_edge(edge, first, second):
        return (edge not in protected
                and _compatible_corners(faces, materials, layouts, edge, first, second))

    def can_flip(poly, origins):
        polygon = [points[vertex] for vertex in poly]
        corner_uvs = {i: [coords[layout[face][faces[face].index(vertex)]]
                          for vertex, face in zip(poly, origins)]
                      for i, (layout, coords) in enumerate(zip(layouts, texel_coords)) if layout[origins[0]]}
        errors = _flip_error(polygon, corner_uvs)
        if errors is None:
            return False
        shape, density, drift = errors
        shortest = min(dist(a, b) for a, b in zip(polygon, polygon[1:] + polygon[:1]))
        return shape <= shortest * .005 and density <= .01 and max(drift.values(), default=0.) <= .25

    variants = {}
    blocked = set()

    def options(current, tri, other, edge):
        if other not in variants:
            default = native[other]
            choices = [default]
            if len(default) == 2 and can_flip(faces[other], [other] * 4):
                alternate = next((pair for pair in _splits(faces[other]) if _diagonal(pair) != _diagonal(default)), None)
                if alternate is not None:
                    choices.append(alternate)
            variants[other] = choices
        for pair in variants[other]:
            for index, incoming in enumerate(pair):
                if not set(edge) <= set(incoming) or (current, tri, other, incoming) in blocked:
                    continue
                polygon = _pair_boundary(points, edge, (tri, incoming))
                if polygon is not None:
                    origins = [current if vertex in tri else other for vertex in polygon]
                    yield incoming, pair[1 - index] if len(pair) == 2 else None, tuple(polygon), can_flip(polygon, origins)

    for _ in range(4):
        strips = _routes(faces, native, soft_edge, options, checkpoint)
        if strips is None:
            return None
        steps = [step for strip in strips for step in strip]
        direct_indices = {i for i, (first, second, *_) in enumerate(steps)
                          if len(faces[first]) == len(faces[second]) == 3}
        candidates = []
        for i, (_, _, tri, incoming, poly, allowed) in enumerate(steps):
            pair = tri, incoming
            if i in direct_indices:
                if not allowed:
                    continue
                # The exact route owns pure source-triangle re-pairing. This
                # route must produce a different Maya-native diagonal.
                pair = next(split for split in _splits(poly) if _diagonal(split) != _diagonal(pair))
            candidates.append((i, i, list(poly), pair))
        orders = {i: tuple(order) for i, _, order in _native_pair_orders(
            object_points, candidates)}
        failures = [step[:4] for i, step in enumerate(steps)
                    if i not in orders and (i in direct_indices or not step[-1])]
        if not failures:
            break
        blocked.update(failures)
    else:
        return None

    changed = {face for current, other, *_ in steps for face in (current, other)}
    polygons = [face for i, face in enumerate(faces) if i not in changed]
    origins = [[(i, v) for v in face] for i, face in enumerate(faces) if i not in changed]
    retained = len(polygons)
    for i, (current, other, tri, _, original, _) in enumerate(steps):
        polygon = orders.get(i, original)
        polygons.append(polygon)
        origins.append([(current if v in tri else other, v) for v in polygon])
    patches = []
    start = retained
    for strip in strips:
        source_faces = (strip[0][0], *(step[1] for step in strip))
        patches.append((source_faces, tuple(range(start, start + len(strip)))))
        start += len(strip)

    def verify(result):
        return certify_disk(source, result, patches, dimensions, checkpoint)

    evidence = dict(recovery_strip_patches=len(strips), recovery_strip_source_faces=len(changed),
                    recovery_strip_retained_quads=retained)
    direct_pairs = {retained + i: steps[i][:2] for i in direct_indices}
    return _verified_copy(source, name, object_points, faces, polygons, origins, layouts,
                          smoothing, creases, materials, evidence, touched_start=retained,
                          checkpoint=checkpoint, verify_patch=verify, certified_pair_faces=direct_pairs)
