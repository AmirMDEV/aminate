"""Recover quads while retaining the exact Maya-native triangulated surface."""

from collections import Counter, defaultdict, deque
from dataclasses import dataclass
from fractions import Fraction
from math import dist, hypot, isfinite, sqrt
from operator import index as vertex_index
from struct import pack, unpack
from time import monotonic

from aminate_bend_mesh import _cross, _dot, _subtract, quad_is_distorted


def _oriented(triangle):
    return min(tuple(triangle[i:] + triangle[:i]) for i in range(3))


def _mesh_triangles(mesh):
    _, indices = mesh.getTriangles()
    return Counter(_oriented(list(indices[i:i + 3])) for i in range(0, len(indices), 3))


def _face_materials(mesh):
    from maya_retopology_materials import face_materials
    return face_materials(mesh)


def _edge_attributes(mesh):
    edges = [tuple(sorted(mesh.getEdgeVertices(i))) for i in range(mesh.numEdges)]
    smoothing = {edge: mesh.isEdgeSmooth(i) for i, edge in enumerate(edges)}
    try:
        ids, values = mesh.getCreaseEdges()
    except RuntimeError:
        return smoothing, {}
    return smoothing, {edges[i]: value for i, value in zip(ids, values) if value > 0}


def _compatible_corners(faces, materials, layouts, edge, first, second):
    if materials[first] != materials[second]:
        return False
    return all(
        bool(uv[first]) == bool(uv[second]) and
        (not uv[first] or all(uv[first][faces[first].index(v)] == uv[second][faces[second].index(v)]
                              for v in edge))
        for uv in layouts
    )


def _pair_boundary(points, edge, triangles):
    boundary = [(a, b) for face in triangles for a, b in zip(face, face[1:] + face[:1])
                if tuple(sorted((a, b))) != edge]
    following = dict(boundary)
    if len(following) != 4:
        return None
    quad = [boundary[0][0]]
    for _ in range(3):
        quad.append(following.get(quad[-1], -1))
    if len(set(quad)) != 4 or -1 in quad or following.get(quad[-1]) != quad[0]:
        return None
    if quad_is_distorted([points[v] for v in quad]):
        return None
    return quad


def _matching(graph, faces, checkpoint):
    """Linear-storage greedy pass, then bounded search only on small components."""
    remaining = set(faces)
    chosen = []
    edges = sorted((score, first, other, quad) for first in faces
                   for other, quad, score in graph[first] if first < other)
    for _, first, other, quad in edges:
        if first in remaining and other in remaining:
            chosen.append((first, other, quad))
            remaining.difference_update((first, other))
    if not remaining:
        return chosen
    # Retry complete connected components, rather than trusting partial greedy
    # choices. Large ambiguous components fail closed instead of exponential work.
    unseen = set(faces)
    chosen = []
    while unseen:
        component = {unseen.pop()}
        pending = list(component)
        for face in pending:
            for other, _, _ in graph[face]:
                if other in unseen:
                    unseen.remove(other)
                    component.add(other)
                    pending.append(other)
        if len(component) % 2 or len(component) > 64:
            return None
        stack = [(frozenset(component), ())]
        visits = 0
        while stack and visits < 2000:
            remaining, pairs = stack.pop()
            visits += 1
            if visits % 100 == 0 and checkpoint:
                checkpoint("Recovering compatible quad pairs…")
            if not remaining:
                chosen.extend(pairs)
                break
            options = {f: [entry for entry in graph[f] if entry[0] in remaining] for f in remaining}
            face = min(remaining, key=lambda f: (len(options[f]), f))
            for other, quad, _ in sorted(options[face], key=lambda item: item[2], reverse=True):
                stack.append((remaining - {face, other}, pairs + ((face, other, quad),)))
        else:
            return None
    return chosen


def _native_pair_orders(points, candidates):
    """Batch Maya diagonal queries into one disposable mesh-data allocation."""
    import maya.api.OpenMaya as om

    if not candidates:
        return
    data = om.MFnMeshData().create()
    mesh = om.MFnMesh()
    corners = [om.MPoint(points[v]) for _, _, quad, _ in candidates
               for rotation in range(4) for v in quad[rotation:] + quad[:rotation]]
    mesh.create(corners, [4] * (len(corners) // 4), list(range(len(corners))), parent=data)
    counts, indices = mesh.getTriangles()
    start = 0
    for candidate, (first, second, quad, faces) in enumerate(candidates):
        accepted = None
        for rotation in range(4):
            face = candidate * 4 + rotation
            count = counts[face] * 3
            actual = Counter(_oriented([v - face * 4 for v in indices[i:i + 3]])
                             for i in range(start, start + count, 3))
            start += count
            ordered = quad[rotation:] + quad[:rotation]
            local = {vertex: i for i, vertex in enumerate(ordered)}
            expected = Counter(_oriented([local[v] for v in f]) for f in faces)
            if accepted is None and actual == expected:
                accepted = ordered
        if accepted is not None:
            yield first, second, accepted


def _single_four_edge_ring(edges):
    degree = Counter(v for edge in edges for v in edge)
    return len(edges) == len(degree) == 4 and all(n == 2 for n in degree.values())


def _capped_quad_rows(polygons, incident, neighbours):
    """Recognize a four-rail tube ending in a four-quad, two-pole cap."""
    rim = {edge for edge, uses in incident.items() if len(uses) == 1}
    base = {v for edge in rim for v in edge}
    if not _single_four_edge_ring(rim) or any(len(neighbours[v]) != 3 for v in base):
        return None
    tips = {v for v, links in neighbours.items() if v not in base and len(links) == 2}
    if len(tips) != 2 or any(len(neighbours[v]) != 4 for v in neighbours.keys() - base - tips):
        return None
    first, second = tips
    shared = neighbours[first] & neighbours[second]
    if len(shared) != 1:
        return None
    hub, = shared

    faces_left = set(range(len(polygons)))
    strips = 0
    while faces_left:
        uses_on_rim = [[(face, i) for face, i in incident[edge] if face in faces_left] for edge in rim]
        if any(len(uses) != 1 for uses in uses_on_rim):
            return None
        strip = {uses[0][0] for uses in uses_on_rim}
        if len(strip) != 4:
            return None
        rim_vertices = {v for edge in rim for v in edge}
        strip_vertices = {v for face in strip for v in polygons[face]}
        if strip == faces_left:
            cap = tips | {hub}
            if strips >= 3 and not (cap & rim_vertices) and strip_vertices == rim_vertices | cap:
                return strips
            return None
        next_rim = set()
        for [(face, i)] in uses_on_rim:
            polygon = polygons[face]
            next_rim.add(tuple(sorted((polygon[(i + 2) % 4], polygon[(i + 3) % 4]))))
        next_vertices = {v for edge in next_rim for v in edge}
        if (not _single_four_edge_ring(next_rim) or rim_vertices & next_vertices
                or strip_vertices != rim_vertices | next_vertices):
            return None
        faces_left.difference_update(strip)
        strips += 1
        rim = next_rim
    return None


def _row_evidence(points, polygons):
    """Require coherent opposite-edge rows in a regular sheet or capped tube."""
    incident, neighbours = defaultdict(list), defaultdict(set)
    regular = True
    for face, quad in enumerate(polygons):
        vectors = [tuple(b - a for a, b in zip(points[v], points[quad[(i + 1) % 4]]))
                   for i, v in enumerate(quad)]
        lengths = [hypot(*vector) for vector in vectors]
        if min(lengths) <= 1e-12:
            return None
        if (max(lengths) > 3 * min(lengths)
                or any(abs(sum(a * b for a, b in zip(vectors[i - 1], edge))) >
                       .6 * lengths[i - 1] * lengths[i] for i, edge in enumerate(vectors))):
            regular = False
        for i, vertex in enumerate(quad):
            other = quad[(i + 1) % 4]
            neighbours[vertex].add(other)
            neighbours[other].add(vertex)
            incident[tuple(sorted((vertex, other)))].append((face, i))
    boundary = {v for edge, uses in incident.items() if len(uses) == 1 for v in edge}
    if any(len(uses) > 2 for uses in incident.values()):
        return None
    capped_strips = None
    if not regular or any(len(links) not in ((2, 3) if vertex in boundary else (4,))
                          for vertex, links in neighbours.items()):
        capped_strips = _capped_quad_rows(polygons, incident, neighbours)
        if capped_strips is None or any(quad_is_distorted([points[v] for v in quad]) for quad in polygons):
            return None
    # At each quad cross an edge and continue through its opposite edge. These
    # are native edge-loop rows, not proximity or world-axis guesses.
    links = defaultdict(set)
    for uses in incident.values():
        if len(uses) == 2:
            (first, a), (second, b) = uses
            left, right = (first, a % 2), (second, b % 2)
            links[left].add(right)
            links[right].add(left)
    visited, covered, longest = set(), set(), 0
    for node in links:
        if node in visited:
            continue
        row = [node]
        visited.add(node)
        for item in row:
            for other in links[item] - visited:
                visited.add(other)
                row.append(other)
        if len(row) >= 2:
            covered.update(face for face, _ in row)
            longest = max(longest, len(row))
    if len(covered) != len(polygons):
        return None
    return dict(recovery_row_faces=len(covered), recovery_longest_row=longest,
                recovery_regular_interior_vertices=sum(v not in boundary and len(links) == 4
                                                       for v, links in neighbours.items()),
                recovery_boundary_vertices=len(boundary),
                recovery_capped_strips=capped_strips or 0)


def recover_quad_copy(source, name, *, checkpoint=None):
    """Return (MFnMesh, audit) for an exact quad recovery, otherwise None.

    Source is never edited. The output retains absolute positions and original corner
    UV provenance in every set. Maya must retain every native oriented source
    triangle, so the piecewise-linear surface and UV interpolation stay exact.
    Unchanged all-quad sources are deliberately ineligible.
    """
    import maya.api.OpenMaya as om

    # Lazy import: the guided builder may call this fallback itself.
    import maya_guided_quadrangulation as guided

    if not isinstance(source, om.MFnMesh):
        source = guided._mesh(source)
    faces = [tuple(source.getPolygonVertices(i)) for i in range(source.numPolygons)]
    triangles = {i for i, face in enumerate(faces) if len(face) == 3}
    if not triangles or len(triangles) % 2 or any(len(f) not in (3, 4) for f in faces):
        return None
    points = [tuple(p)[:3] for p in source.getPoints(om.MSpace.kWorld)]
    object_points = [tuple(p)[:3] for p in source.getPoints(om.MSpace.kObject)]
    if any(quad_is_distorted([points[v] for v in face]) for face in faces if len(face) == 4):
        return None
    incidents = defaultdict(list)
    for face, vertices in enumerate(faces):
        for a, b in zip(vertices, vertices[1:] + vertices[:1]):
            incidents[tuple(sorted((a, b)))].append(face)
    if any(len(items) > 2 for items in incidents.values()):
        return None
    materials = _face_materials(source)
    layouts = [list(guided._uv_face_ids(source, uv)) for uv in source.getUVSetNames()]
    if any(len(ids) not in (0, len(face)) for layout in layouts for ids, face in zip(layout, faces)):
        return None
    smoothing, creases = _edge_attributes(source)
    protected = {edge for edge, smooth in smoothing.items() if not smooth} | creases.keys()
    graph = defaultdict(list)
    candidates = []
    for index, (edge, items) in enumerate(incidents.items()):
        if checkpoint and index % 256 == 0:
            checkpoint("Checking native triangle pairs…")
        if len(items) != 2 or edge in protected or not set(items) <= triangles:
            continue
        first, second = items
        if not _compatible_corners(faces, materials, layouts, edge, first, second):
            continue
        pair = faces[first], faces[second]
        quad = _pair_boundary(points, edge, pair)
        if quad is not None:
            candidates.append((first, second, quad, pair))
    for first, second, ordered in _native_pair_orders(object_points, candidates):
        lengths = [dist(points[a], points[b]) for a, b in zip(ordered, ordered[1:] + ordered[:1])]
        score = max(lengths) / min(lengths)
        graph[first].append((second, tuple(ordered), score))
        graph[second].append((first, tuple(ordered), score))
    pairs = _matching(graph, triangles, checkpoint)
    if pairs is None:
        return None
    polygons = [face for face in faces if len(face) == 4]
    origins = [[(i, v) for v in face] for i, face in enumerate(faces) if len(face) == 4]
    for first, second, quad in pairs:
        polygons.append(quad)
        origins.append([(first if v in faces[first] else second, v) for v in quad])
    row_evidence = _row_evidence(points, polygons)
    if row_evidence is None:
        return None
    evidence = dict(recovered_triangle_pairs=len(pairs), retained_quads=len(faces) - len(triangles),
                    **row_evidence)
    return _verified_copy(source, name, object_points, faces, polygons, origins, layouts,
                          smoothing, creases, materials, evidence, checkpoint=checkpoint)


def recover_open_guide_pairs(source, name, guide_pairs, checkpoint):
    """Rejoin compatible coplanar triangles before subdividing an open guide."""
    from maya.api import OpenMaya as om
    import maya_guided_quadrangulation as guided

    if any(source.isNormalLocked(i) for i in range(source.numNormals)):
        return None
    faces = [tuple(source.getPolygonVertices(i)) for i in range(source.numPolygons)]
    if {len(face) for face in faces} != {3}:
        return None
    points = [tuple(p)[:3] for p in source.getPoints(om.MSpace.kObject)]
    smoothing, creases = _edge_attributes(source)
    protected = guide_pairs | creases.keys() | {edge for edge, smooth in smoothing.items() if not smooth}
    layouts = [list(guided._uv_face_ids(source, uv)) for uv in source.getUVSetNames()]
    materials = _face_materials(source)
    incidents = defaultdict(list)
    for i, face in enumerate(faces):
        for a, b in zip(face, face[1:] + face[:1]):
            incidents[_edge(a, b)].append(i)
    normals = [source.getPolygonNormal(i, om.MSpace.kObject).normal() for i in range(len(faces))]
    candidates = []
    guide_vertices = {vertex for edge in guide_pairs for vertex in edge}
    for edge, adjacent in incidents.items():
        if len(adjacent) != 2 or edge in protected:
            continue
        first, second = adjacent
        if normals[first] * normals[second] < 1 - 1e-8:
            continue
        if not _compatible_corners(faces, materials, layouts, edge, first, second):
            continue
        pair = faces[first], faces[second]
        quad = _pair_boundary(points, edge, pair)
        if quad is None:
            continue
        boundary = {_edge(a, b) for a, b in zip(quad, quad[1:] + quad[:1])}
        lengths = [dist(points[a], points[b]) for a, b in boundary]
        priority = (-len(boundary & guide_pairs), -len(set(quad) & guide_vertices),
                    max(lengths) / min(lengths))
        candidates.append((priority, first, second, tuple(quad), pair))

    polygons, origins, native, used = [], [], [], set()
    for _, first, second, quad, pair in sorted(candidates):
        if first in used or second in used:
            continue
        used.update((first, second))
        polygons.append(quad)
        native.append(pair)
        origins.append([(first if v in faces[first] else second, v) for v in quad])
    if not used:
        return None
    for i, face in enumerate(faces):
        if i not in used:
            polygons.append(face)
            native.append((face,))
            origins.append([(i, v) for v in face])
    return _verified_copy(source, name, points, faces, polygons, origins, layouts, smoothing, creases,
                          materials, {"recovered_triangle_pairs": len(used) // 2}, checkpoint=checkpoint,
                          subdivision_native=native)


def _mixed_pairs(points, faces, native_faces, materials, layouts, protected, native_orders, checkpoint=None):
    """Find disjoint paths that pair orphan triangles through adjacent authored quads.

    Each step removes one source edge and replaces it with the next quad's
    existing implicit diagonal. The source's native triangles never change.
    """
    triangles, origins, mates, unpaired = [], [], {}, set()
    edges = defaultdict(list)
    for face, native in enumerate(native_faces):
        if checkpoint and face % 256 == 0:
            checkpoint("Tracing the native diagonals of mixed patches…")
        if len(native) != len(faces[face]) - 2:
            return None
        index = len(triangles)
        if len(native) == 1:
            unpaired.add(index)
        else:
            mates[index], mates[index + 1] = index + 1, index
        for tri in native:
            for a, b in zip(tri, tri[1:] + tri[:1]):
                edges[tuple(sorted((a, b)))].append(len(triangles))
            triangles.append(tri)
            origins.append(face)
    if any(len(uses) > 2 for uses in edges.values()):
        return None

    cache = {}

    def compatible_neighbours(current):
        if current in cache:
            return cache[current]
        first = origins[current]
        tri = triangles[current]
        candidates = []
        for a, b in zip(tri, tri[1:] + tri[:1]):
            edge = tuple(sorted((a, b)))
            uses = edges[edge]
            if len(uses) != 2 or edge in protected:
                continue
            other = uses[0] if uses[1] == current else uses[1]
            second = origins[other]
            if first == second or not _compatible_corners(faces, materials, layouts, edge, first, second):
                continue
            pair = tri, triangles[other]
            quad = _pair_boundary(points, edge, pair)
            if quad is not None:
                candidates.append((current, other, quad, pair))
        cache[current] = [(other, tuple(quad)) for _, other, quad in native_orders(candidates)]
        return cache[current]

    def route(start):
        frontier = deque([(start, ())])
        visited = {start}
        steps = 0
        while frontier and steps < 2048:
            current, path = frontier.popleft()
            if checkpoint and steps % 64 == 0:
                checkpoint("Finding compatible quad paths between isolated triangles…")
            steps += 1
            crossed = {origins[other] for _, other, _ in path}
            for other, quad in compatible_neighbours(current):
                pair = (current, other, quad)
                if other in unpaired:
                    # The separate row strategy handles direct triangle pairs.
                    if path and other != start:
                        return path + (pair,)
                    continue
                onward = mates.get(other)
                if onward is not None and onward not in visited and origins[other] not in crossed:
                    visited.add(onward)
                    frontier.append((onward, path + (pair,)))
        return None

    recovered = []
    while unpaired:
        start = min(unpaired)
        path = route(start)
        if path is None:
            return None
        unpaired.difference_update((start, path[-1][1]))
        for first, second, quad in path:
            mates.pop(first, None)
            mates.pop(second, None)
            recovered.append((origins[first], origins[second], quad, triangles[first]))
    return recovered


def recover_mixed_quad_copy(source, name, *, checkpoint=None):
    """Recover disjoint mixed patches while retaining the authored quad layout elsewhere."""
    import maya.api.OpenMaya as om
    import maya_guided_quadrangulation as guided

    if not isinstance(source, om.MFnMesh):
        source = guided._mesh(source)
    counts, indices = source.getVertices()
    vertices = iter(indices)
    faces = [tuple(next(vertices) for _ in range(count)) for count in counts]
    triangle_count = sum(count == 3 for count in counts)
    if not triangle_count or triangle_count % 2 or set(counts) != {3, 4}:
        return None
    points = [tuple(p)[:3] for p in source.getPoints(om.MSpace.kWorld)]
    object_points = [tuple(p)[:3] for p in source.getPoints(om.MSpace.kObject)]
    if any(len(set(face)) != len(face) for face in faces):
        return None
    tri_counts, tri_indices = source.getTriangles()
    native = iter(tri_indices)
    native_faces = [tuple((next(native), next(native), next(native)) for _ in range(count))
                    for count in tri_counts]
    materials = _face_materials(source)
    layouts = [list(guided._uv_face_ids(source, uv)) for uv in source.getUVSetNames()]
    if any(len(layout) != len(faces) or
           any(len(ids) not in (0, len(face)) for ids, face in zip(layout, faces)) for layout in layouts):
        return None
    smoothing, creases = _edge_attributes(source)
    protected = {edge for edge, smooth in smoothing.items() if not smooth} | creases.keys()
    recovered = _mixed_pairs(points, faces, native_faces, materials, layouts, protected,
                             lambda candidates: _native_pair_orders(object_points, candidates), checkpoint)
    if recovered is None:
        return None
    changed = {face for first, second, _, _ in recovered for face in (first, second)}
    polygons = [face for i, face in enumerate(faces) if i not in changed]
    origins = [[(i, v) for v in face] for i, face in enumerate(faces) if i not in changed]
    retained = len(polygons)
    for first, second, quad, first_tri in recovered:
        polygons.append(quad)
        origins.append([(first if v in first_tri else second, v) for v in quad])
    evidence = dict(mixed_recovery_replaced_quads=len(changed) - triangle_count,
                    mixed_recovery_retained_quads=retained, mixed_recovery_triangles=triangle_count)
    return _verified_copy(source, name, object_points, faces, polygons, origins, layouts,
                          smoothing, creases, materials, evidence, touched_start=retained, checkpoint=checkpoint)


@dataclass
class _LocalQuadPatch:
    polygons: list
    corner_sources: list
    native_sources: list
    vertex_sources: dict
    split_edges: dict
    changed_faces: set
    cross_quads: dict


def _edge(a, b):
    return (a, b) if a < b else (b, a)


def _polygon_edges(face):
    return zip(face, face[1:] + face[:1])


def _sample_position(points, weights):
    return tuple(sum(points[vertex][axis] * weight for vertex, weight in weights) for axis in range(3))


def _strip_options(points, triangle, edge):
    """Cut two wedge triangles out of one native triangle and quad the remainder."""
    a, b = next((a, b) for a, b in _polygon_edges(triangle) if _edge(a, b) == edge)
    c = next(v for v in triangle if v not in edge)
    midpoint = _sample_position(points, ((a, .5), (b, .5)))
    options = []
    # Dyadic weights minimize coordinate roundoff before Maya reads the copy.
    for across, inside in ((14, 8), (13, 11), (10, 15), (13, 16), (8, 19), (16, 6),
                           (17, 10), (9, 12), (19, 5), (11, 5), (8, 7), (13, 4)):
        offset, height = across / 64, inside / 64
        far = 1 - offset - height
        weights = (((a, far), (b, offset), (c, height)),
                   ((a, offset), (b, far), (c, height)))
        p, q = (_sample_position(points, row) for row in weights)
        for hub_height in (.375, .46875, .59375, .6875):
            hub_offset = (1 - hub_height) * .5
            hub_weights = ((a, hub_offset), (b, hub_offset), (c, hub_height))
            hub = _sample_position(points, hub_weights)
            inner = ((p, midpoint, q, hub), (q, points[b], points[c], hub),
                     (points[c], points[a], p, hub))
            if all(not quad_is_distorted(face) for face in inner):
                options.append((a, b, c, p, q, (*weights, hub_weights)))
                break
    return options


def _strip_pair(points, first, second, edge):
    """Find quality quads whose cross-edge diagonals lie on the shared source edge."""
    left = _strip_options(points, first, edge)
    if not left:
        return ()
    right = _strip_options(points, second, edge)
    midpoint = _sample_position(points, tuple((v, .5) for v in edge))
    candidates = []
    for a, b, c, p, q, weights in left:
        for x, y, d, s, t, other_weights in right:
            if (x, y) != (b, a):
                continue
            quads = ((points[a], t, midpoint, p), (midpoint, s, points[b], q))
            if any(quad_is_distorted(face) for face in quads):
                continue
            # Prefer a configuration for which both original half-edges are
            # the shorter diagonals, then check Maya's actual diagonal choice.
            score = min(dist(face[1], face[3]) / dist(face[0], face[2]) for face in quads)
            candidates.append((score, (a, b, c, weights), (x, y, d, other_weights)))
    return tuple((left, right) for _, left, right in sorted(candidates, reverse=True)[:6])


def _local_quad_patch(points, faces, native_faces, materials, layouts, protected,
                      *, excluded_pairs=(), deadline=None, checkpoint=None):
    """Find disjoint triangle-to-triangle strips through authored native diagonals."""
    if len(native_faces) != len(faces):
        return None
    incident, mates, triangles = defaultdict(list), {}, {}
    remaining = set()
    for face, native in enumerate(native_faces):
        if checkpoint and face % 512 == 0:
            checkpoint("Indexing native triangles for conforming quad strips…")
        if len(native) != len(faces[face]) - 2 or any(len(set(tri)) != 3 for tri in native):
            return None
        if len(native) == 1:
            remaining.add((face, 0))
        else:
            mates[face, 0], mates[face, 1] = (face, 1), (face, 0)
        for index, triangle in enumerate(native):
            key = face, index
            triangles[key] = triangle
            for a, b in _polygon_edges(triangle):
                incident[_edge(a, b)].append(key)
    if not remaining or len(remaining) % 2 or len(remaining) > 32 or any(len(v) > 2 for v in incident.values()):
        return None
    used = set()
    strip = []
    options = {}

    def route(start):
        pending = deque([(start, ())])
        seen = {start}
        attempts = 0
        while pending and attempts < 3072:
            current, path = pending.popleft()
            attempts += 1
            if attempts % 32 == 1:
                if deadline is not None and monotonic() >= deadline:
                    return ()
                if checkpoint:
                    checkpoint("Routing conforming quad strips…")
            visited_faces = {first[0] for first, _, _, _ in path} | {current[0]}
            for a, b in _polygon_edges(triangles[current]):
                edge = _edge(a, b)
                others = [key for key in incident[edge] if key[0] != current[0]]
                if edge in protected or edge in excluded_pairs or len(others) != 1:
                    continue
                other, = others
                if other[0] in visited_faces or other[0] in used or not _compatible_corners(
                        faces, materials, layouts, edge, current[0], other[0]):
                    continue
                next_key = mates.get(other)
                if next_key in seen or (next_key is None and other not in remaining):
                    continue
                if (current, other) not in options:
                    options[current, other] = _strip_pair(points, triangles[current], triangles[other], edge)
                candidates = options[current, other]
                if not candidates:
                    continue
                step = current, other, edge, candidates
                if other in remaining:
                    return path + (step,)
                if len(path) < 80:
                    seen.add(next_key)
                    pending.append((next_key, path + (step,)))
        return ()

    while remaining:
        start = min(remaining)
        path = route(start)
        if not path:
            return None
        remaining.difference_update((start, path[-1][1]))
        used.update(key[0] for left, right, _, _ in path for key in (left, right))
        strip.extend(path)
    return strip


def _build_local_patch(faces, natives, source_vertex_count, strip, variants):
    changed = {key[0] for first, second, _, _ in strip for key in (first, second)}
    patch = _LocalQuadPatch([], [], [], {}, {}, changed, {})

    def add_vertex(weights):
        vertex = source_vertex_count + len(patch.vertex_sources)
        patch.vertex_sources[vertex] = weights
        return vertex

    def add_quad(quad, sources, corner_keys):
        patch.polygons.append(quad)
        patch.native_sources.append(sources)
        patch.corner_sources.append(corner_keys)

    for face, vertices in enumerate(faces):
        if face not in changed:
            add_quad(vertices, tuple((face, index) for index in range(len(natives[face]))), (face,) * 4)
    for first, second, edge, candidates in strip:
        middle = add_vertex(tuple((v, .5) for v in edge))
        patch.split_edges[edge] = middle
        left, right = candidates[variants.get(edge, 0)]
        tips = []
        for key, (a, b, c, weights) in ((first, left), (second, right)):
            p, q, hub = map(add_vertex, weights)
            tips.append((p, q))
            for quad in ((p, middle, q, hub), (q, b, c, hub), (c, a, p, hub)):
                add_quad(quad, (key,), (key[0],) * 4)
        a, b, _, _ = left
        (p, q), (s, t) = tips
        for quad, diagonals in (((a, t, middle, p), ((a, middle, p), (a, t, middle))),
                                ((middle, s, b, q), ((middle, b, q), (middle, s, b)))):
            patch.cross_quads[len(patch.polygons)] = edge, diagonals
            add_quad(quad, (first, second), (first[0], second[0], first[0], first[0]))
    return patch


def _patch_coverage(native_faces, patch, actual):
    """Prove candidate triangles tile each native triangle in barycentric space."""
    if len(actual) != len(patch.polygons):
        return False
    coverage = defaultdict(list)
    for index, (triangles, sources) in enumerate(zip(actual, patch.native_sources)):
        if len(triangles) != 2:
            return False
        if index in patch.cross_quads:
            _, expected = patch.cross_quads[index]
            if Counter(map(_oriented, triangles)) != Counter(map(_oriented, expected)):
                return False
        elif len(sources) == 2:
            expected = [native_faces[face][part] for face, part in sources]
            if Counter(map(_oriented, triangles)) != Counter(map(_oriented, expected)):
                return False
        for triangle in triangles:
            rows = [dict(patch.vertex_sources.get(v, ((v, 1.),))) for v in triangle]
            matches = [key for key in sources if all(row.keys() <= set(native_faces[key[0]][key[1]])
                                                     for row in rows)]
            if len(matches) != 1:
                return False
            key = matches[0]
            face, part = key
            original = native_faces[face][part]
            if index not in patch.cross_quads and len(sources) == 2:
                continue
            coords = [(row.get(original[1], 0.), row.get(original[2], 0.)) for row in rows]
            signed_area = ((coords[1][0] - coords[0][0]) * (coords[2][1] - coords[0][1])
                           - (coords[1][1] - coords[0][1]) * (coords[2][0] - coords[0][0]))
            if (signed_area <= 0. or any(abs(sum(row.values()) - 1.) > 1e-12
                                        or min(row.values()) <= 0 for row in rows)):
                return False
            coverage[key].append((triangle, signed_area))
    for face in patch.changed_faces:
        for part, original in enumerate(native_faces[face]):
            triangles = coverage[face, part]
            if abs(sum(area for _, area in triangles) - 1.) > 1e-12:
                return False
            edges = Counter(directed for triangle, _ in triangles for directed in _polygon_edges(triangle))
            expected = Counter()
            for a, b in _polygon_edges(original):
                split = patch.split_edges.get(_edge(a, b))
                expected.update(((a, b),) if split is None else ((a, split), (split, b)))
            if edges - Counter({(b, a): count for (a, b), count in edges.items()}) != expected:
                return False
    return True


def _native_faces(mesh):
    counts, indices = mesh.getTriangles()
    vertices = iter(indices)
    return [tuple((next(vertices), next(vertices), next(vertices)) for _ in range(count))
            for count in counts]


def _orient_cross_quads(points, patch):
    candidates = [(face, face, list(patch.polygons[face]), triangles)
                  for face, (_, triangles) in patch.cross_quads.items()]
    oriented = {face: tuple(quad) for face, _, quad in _native_pair_orders(points, candidates)}
    rejected = {edge for face, (edge, _) in patch.cross_quads.items() if face not in oriented}
    for face, quad in oriented.items():
        original = patch.polygons[face]
        patch.corner_sources[face] = tuple(patch.corner_sources[face][original.index(v)] for v in quad)
        patch.polygons[face] = quad
    return rejected


def _candidate_corners(faces, patch):
    weights = []
    for quad, origins in zip(patch.polygons, patch.corner_sources):
        corners = []
        for vertex, origin in zip(quad, origins):
            row = dict(patch.vertex_sources.get(vertex, ((vertex, 1.),)))
            corners.append((origin, tuple(row.get(v, 0.) for v in faces[origin])))
        weights.append((origins[0], corners))
    return weights


def _float32(value):
    return unpack("=f", pack("=f", value))[0]


def _affine_gradients(points, uvs, triangle):
    a, b, c = triangle
    p, q = _subtract(points[b], points[a]), _subtract(points[c], points[a])
    aa, ab, bb = _dot(p, p), _dot(p, q), _dot(q, q)
    cross = _cross(p, q)
    determinant = _dot(cross, cross)
    if not isfinite(determinant) or determinant <= 0.:
        return None
    left, right = (_subtract(uvs[vertex], uvs[a]) for vertex in (b, c))
    gradients = []
    for u, v in zip(left, right):
        x = (u * bb - v * ab) / determinant
        y = (v * aa - u * ab) / determinant
        gradients.append(tuple(x * s + y * t for s, t in zip(p, q)))
    area = left[0] * right[1] - left[1] * right[0]
    return gradients, area / sqrt(determinant)


def _patch_uv_readback(source, result, patch, weights, layouts, result_native, expected_points,
                       actual_points, checkpoint):
    """Verify per-corner affine paint, UV identity and continuous gradient error."""
    import maya_guided_quadrangulation as guided

    if set(source.getUVSetNames()) != set(result.getUVSetNames()):
        return None
    audit = {}
    for name, source_ids in zip(source.getUVSetNames(), layouts):
        out_ids = list(guided._uv_face_ids(result, name))
        if len(out_ids) != len(weights):
            return None
        u, v = source.getUVs(name)
        result_u, result_v = result.getUVs(name)
        keys, ids = {}, {}
        max_error = [0., 0.]
        max_gradient_error = [0., 0.]
        max_relative_gradient_error = [0., 0.]
        max_density_error = 0.
        native_count = 0
        for index, ((_, corners), actual_ids) in enumerate(zip(weights, out_ids)):
            if checkpoint and index % 512 == 0:
                checkpoint("Checking affine paint on conforming quad strips…")
            mapped = [bool(source_ids[face]) for face, _ in corners]
            if not any(mapped):
                if actual_ids:
                    return None
                continue
            if not all(mapped) or len(actual_ids) != len(corners):
                return None
            native_count += len(result_native[index])
            expected_uv, actual_uv = {}, {}
            for vid, out_id, (face, row) in zip(patch.polygons[index], actual_ids, corners):
                key = guided._uv_corner_key(source_ids[face], row)
                if (keys.setdefault(key, out_id) != out_id or ids.setdefault(out_id, key) != key):
                    return None
                expected = expected_uv[vid] = tuple(sum(axis[source_id] * amount for source_id, amount in key)
                                                    for axis in (u, v))
                actual = actual_uv[vid] = result_u[out_id], result_v[out_id]
                if any(not isfinite(value) or _float32(value) != observed for value, observed in zip(expected, actual)):
                    return None
                error = _subtract(actual, expected)
                max_error = [max(previous, abs(value)) for previous, value in zip(max_error, error)]
            if any(vid in patch.vertex_sources for vid in expected_uv):
                for triangle in result_native[index]:
                    expected = _affine_gradients(expected_points, expected_uv, triangle)
                    actual = _affine_gradients(actual_points, actual_uv, triangle)
                    if expected is None or actual is None or expected[1] * actual[1] <= 0.:
                        return None
                    ratio = abs(actual[1] / expected[1])
                    if not isfinite(ratio) or ratio <= 0.:
                        return None
                    max_density_error = max(max_density_error, sqrt(max(ratio, 1. / ratio)) - 1.)
                    for axis, (want, measured) in enumerate(zip(expected[0], actual[0])):
                        error = dist(want, measured)
                        reference = hypot(*want)
                        max_gradient_error[axis] = max(max_gradient_error[axis], error)
                        if reference:
                            max_relative_gradient_error[axis] = max(max_relative_gradient_error[axis], error / reference)
                        elif error:
                            return None
        audit[name] = dict(native_triangles=native_count, max_uv_error=max_error,
                           max_uv_gradient_error=max_gradient_error,
                           max_relative_uv_gradient_error=max_relative_gradient_error,
                           max_relative_texel_density_error=max_density_error)
    return audit


def _exact_patch_points(source_points, candidate_points, provenance):
    """Binary-coordinate arithmetic alone cannot certify contact at a closed seam."""
    for vertex, weights in provenance.items():
        for axis, actual in enumerate(candidate_points[vertex]):
            expected = sum(Fraction(source_points[old][axis]) * Fraction(weight) for old, weight in weights)
            if Fraction(actual) != expected:
                return False
    return True


def _clear_patch_contact(points, native_faces, edited_faces, checkpoint):
    triangles, edited = [], []
    for face, native in enumerate(native_faces):
        if face in edited_faces:
            edited.extend(range(len(triangles), len(triangles) + len(native)))
        triangles.extend(native)
    return native_self_contact(points, triangles, edited_triangles=edited, checkpoint=checkpoint)["status"] == "clear"


def recover_local_quad_copy(source, name, *, checkpoint=None):
    """Create verified all-quad strips with no movement at surviving source vertices."""
    import maya.api.OpenMaya as om
    import maya.cmds as cmds
    import maya_guided_quadrangulation as guided

    if not isinstance(source, om.MFnMesh):
        source = guided._mesh(source)
    counts, indices = source.getVertices()
    if set(counts) != {3, 4}:
        return None
    vertices = iter(indices)
    faces = [tuple(next(vertices) for _ in range(count)) for count in counts]
    if any(len(set(face)) != len(face) for face in faces):
        return None
    natives = _native_faces(source)
    materials = _face_materials(source)
    layouts = [list(guided._uv_face_ids(source, uv)) for uv in source.getUVSetNames()]
    if any(len(layout) != len(faces) or any(len(ids) not in (0, len(face)) for ids, face in zip(layout, faces))
           for layout in layouts):
        return None
    smoothing, creases = _edge_attributes(source)
    protected = {edge for edge, smooth in smoothing.items() if not smooth} | creases.keys()
    points = [tuple(p)[:3] for p in source.getPoints(om.MSpace.kWorld)]
    object_points = [tuple(p)[:3] for p in source.getPoints(om.MSpace.kObject)]
    if any(not all(map(isfinite, point)) for point in points + object_points):
        return None
    excluded = set()
    deadline = monotonic() + 8.
    for _ in range(8):
        strip = _local_quad_patch(points, faces, natives, materials, layouts, protected,
                                  excluded_pairs=excluded, deadline=deadline, checkpoint=checkpoint)
        if strip is None:
            return None
        variants = {}
        for _ in range(6):
            if monotonic() >= deadline:
                return None
            patch = _build_local_patch(faces, natives, len(points), strip, variants)
            candidate_points = object_points + [_sample_position(object_points, row)
                                                for row in patch.vertex_sources.values()]
            rejected = _orient_cross_quads(candidate_points, patch)
            if not rejected:
                return _verified_local_copy(source, name, faces, natives, patch, candidate_points,
                                            materials, layouts, smoothing, creases, checkpoint)
            for _, _, edge, options in strip:
                if edge in rejected:
                    variants[edge] = variants.get(edge, 0) + 1
                    if variants[edge] >= len(options):
                        excluded.add(edge)
            if rejected & excluded:
                break
    return None


def _verified_local_copy(source, name, faces, natives, patch, candidate_points, materials,
                         layouts, smoothing, creases, checkpoint):
    import maya.api.OpenMaya as om
    import maya.cmds as cmds
    import maya_guided_quadrangulation as guided

    weights = _candidate_corners(faces, patch)
    output = None
    try:
        if checkpoint:
            checkpoint("Verifying the conforming quad copy…")
        output = guided._make_weighted_copy(source, name, candidate_points, patch.polygons, weights, corner_sources=True)
        cmds.xform(output, worldSpace=True, matrix=list(source.getPath().inclusiveMatrix()))
        result = guided._mesh(output)
        crease_ids, crease_values = [], []
        for index in range(result.numEdges):
            edge = tuple(sorted(result.getEdgeVertices(index)))
            result.setEdgeSmoothing(index, smoothing.get(edge, True))
            if edge in creases:
                crease_ids.append(index)
                crease_values.append(creases[edge])
        result.cleanupEdgeSmoothing()
        if crease_ids:
            result.setCreaseEdges(crease_ids, crease_values)
        try:
            vertex_ids, vertex_values = source.getCreaseVertices()
        except RuntimeError:
            vertex_ids, vertex_values = (), ()
        if len(vertex_ids):
            result.setCreaseVertices(vertex_ids, vertex_values)
        actual = _native_faces(result)
        if (result.numPolygons != len(patch.polygons)
                or any(tuple(result.getPolygonVertices(i)) != quad for i, quad in enumerate(patch.polygons))
                or not _patch_coverage(natives, patch, actual)
                or any(guided._mesh_issues(result.fullPathName()).values())
                or _face_materials(result) != [materials[face] for face, _ in weights]):
            return None
        output_smoothing, output_creases = _edge_attributes(result)
        if (output_creases != creases or any(output_smoothing.get(edge) != smooth for edge, smooth in smoothing.items()
                                            if edge not in patch.split_edges)):
            return None
        source_points = [tuple(p)[:3] for p in source.getPoints(om.MSpace.kWorld)]
        result_points = [tuple(p)[:3] for p in result.getPoints(om.MSpace.kWorld)]
        if len(result_points) != len(candidate_points):
            return None
        rows = patch.vertex_sources
        expected = source_points + [_sample_position(source_points, row) for row in rows.values()]
        if any(not all(map(isfinite, point)) for point in result_points):
            return None
        max_error = max(dist(a, b) for a, b in zip(result_points, expected))
        scale = hypot(*(max(axis) - min(axis) for axis in zip(*source_points)))
        if max_error > max(scale * 1e-12, 1e-12):
            return None
        source_object = [tuple(p)[:3] for p in source.getPoints(om.MSpace.kObject)]
        result_object = [tuple(p)[:3] for p in result.getPoints(om.MSpace.kObject)]
        if source_object != result_object[:len(source_object)]:
            return None
        retained = len(faces) - len(patch.changed_faces)
        exact_geometry = _exact_patch_points(source_object, result_object, rows)
        if not exact_geometry and not (
                _clear_patch_contact(source_object, natives, patch.changed_faces, checkpoint)
                and _clear_patch_contact(result_object, actual, range(retained, len(actual)), checkpoint)):
            return None
        uv = _patch_uv_readback(source, result, patch, weights, layouts, actual, expected, result_points, checkpoint)
        if uv is None:
            return None
        audit_checkpoint = (lambda: checkpoint("Checking conforming quad strip quality…")) if checkpoint else None
        problems = {}
        quality = guided._audit_quad_flow(source, result, problems=problems, checkpoint=audit_checkpoint)
        if any(face >= retained for face in (problems["distorted"] | problems["inherited"])):
            return None
        quality.update(recovery_local_native_cover=True, recovery_vertex_sources=rows,
                       recovery_source_vertex_count=len(source_points), recovery_local_uv=uv,
                       recovery_local_cross_quads=len(patch.cross_quads), recovery_local_retained_faces=retained,
                       recovery_local_source_faces=len(patch.changed_faces), recovery_local_vertex_error=max_error,
                       recovery_local_contact="exact_native_surface" if exact_geometry else "regional_roundoff_clear",
                       recovery_local_native_count=sum(map(len, actual)))
        output = None
        return result, quality
    except guided._RebuildRejected:
        return None
    finally:
        if output and cmds.objExists(output):
            cmds.delete(output)


def _verified_copy(source, name, object_points, faces, polygons, origins, layouts,
                   smoothing, creases, materials, evidence, *, touched_start=None, checkpoint=None,
                   verify_patch=None, certified_pair_faces=None, subdivision_native=None):
    """Keep the candidate only if Maya retained the same oriented triangles and attributes."""
    import maya.api.OpenMaya as om
    import maya.cmds as cmds
    import maya_guided_quadrangulation as guided

    weights = [(corners[0][0], [(face, tuple(float(corner == v) for corner in faces[face]))
                               for face, v in corners]) for corners in origins]
    output = None
    try:
        if checkpoint:
            checkpoint("Verifying recovered quad surface and UVs…")
        if subdivision_native is None:
            output = guided._make_weighted_copy(source, name, object_points, polygons, weights, corner_sources=True)
        else:
            from maya_retopology_fixed_diagonals import make_fixed_diagonal_copy
            output = make_fixed_diagonal_copy(source, name, object_points, polygons, weights, subdivision_native,
                                              checkpoint=checkpoint)
            if output is None:
                return None
            # Fixed diagonals can rotate the corner order. Read back in that order.
            result = guided._mesh(output)
            polygons = [tuple(result.getPolygonVertices(i)) for i in range(result.numPolygons)]
            source_faces = [{v: f for f, v in corners} for corners in origins]
            origins = [[(by_vertex[v], v) for v in polygon]
                       for polygon, by_vertex in zip(polygons, source_faces, strict=True)]
        cmds.xform(output, worldSpace=True, matrix=list(source.getPath().inclusiveMatrix()))
        result = guided._mesh(output)
        crease_ids, crease_values = [], []
        for edge in range(result.numEdges):
            vertices = tuple(sorted(result.getEdgeVertices(edge)))
            # A promoted source diagonal had no explicit hard edge.
            result.setEdgeSmoothing(edge, smoothing.get(vertices, True))
            if vertices in creases:
                crease_ids.append(edge)
                crease_values.append(creases[vertices])
        result.cleanupEdgeSmoothing()
        if crease_ids:
            result.setCreaseEdges(crease_ids, crease_values)
        try:
            vertex_ids, vertex_values = source.getCreaseVertices()
        except RuntimeError:
            vertex_ids, vertex_values = (), ()
        if len(vertex_ids):
            result.setCreaseVertices(vertex_ids, vertex_values)
        if verify_patch is None and _mesh_triangles(result) != _mesh_triangles(source):
            return None
        if touched_start is not None and any(guided._mesh_issues(result.fullPathName()).values()):
            return None
        # Check the actual DAG output too, after Maya duplicate/UV assignment.
        result_faces = [tuple(result.getPolygonVertices(i)) for i in range(result.numPolygons)]
        source_points = source.getPoints(om.MSpace.kWorld)
        result_points = result.getPoints(om.MSpace.kWorld)
        if result_faces != polygons or len(result_points) != len(source_points):
            return None
        deviation = max(a.distanceTo(b) for a, b in zip(result_points, source_points))
        scale = hypot(*(max(axis) - min(axis) for axis in zip(*(tuple(p)[:3] for p in source_points))))
        if deviation > max(scale * 1e-12, 1e-12):
            return None
        if _face_materials(result) != [materials[corners[0][0]] for corners in origins]:
            return None
        if set(result.getUVSetNames()) != set(source.getUVSetNames()):
            return None
        for uv_name, source_uvs in zip(source.getUVSetNames(), layouts):
            u, v = source.getUVs(uv_name)
            out_u, out_v = result.getUVs(uv_name)
            aliases, reverse_aliases = {}, {}
            result_uvs = list(guided._uv_face_ids(result, uv_name))
            if len(result_uvs) != len(origins):
                return None
            for ids, corners in zip(result_uvs, origins):
                expected = [(u[source_uvs[f][faces[f].index(vertex)]],
                             v[source_uvs[f][faces[f].index(vertex)]])
                            for f, vertex in corners if source_uvs[f]]
                if [(out_u[i], out_v[i]) for i in ids] != expected:
                    return None
                for output_id, (face, vertex) in zip(ids, corners):
                    source_id = source_uvs[face][faces[face].index(vertex)]
                    if (aliases.setdefault(source_id, output_id) != output_id or
                            reverse_aliases.setdefault(output_id, source_id) != source_id):
                        return None
        if subdivision_native is not None:
            output = None
            return result, evidence
        audit_checkpoint = (lambda: checkpoint("Checking recovered quad quality…")) if checkpoint else None
        problems = {} if touched_start is not None else None
        quality = guided._audit_quad_flow(source, result, problems=problems, checkpoint=audit_checkpoint)
        # The legacy row strategy treats recovered source pairs as deliberate.
        # Mixed recovery must pass the standard flow gate and add no distorted faces.
        if touched_start is not None:
            flow_quality = quality
            if verify_patch is not None and certified_pair_faces:
                source_native, result_native = _native_faces(source), _native_faces(result)
                for face, (first, second) in certified_pair_faces.items():
                    pair = source_native[first] + source_native[second]
                    if (len(faces[first]) != 3 or len(faces[second]) != 3
                            or {v for tri in pair for v in tri} != set(result_faces[face])
                            or {_oriented(t) for t in pair} == {_oriented(t) for t in result_native[face]}):
                        return None
                intentional = problems["inherited"] & certified_pair_faces.keys()
                if intentional and problems["inherited"] == intentional:
                    flow_quality = dict(quality, inherited_faces=0, inherited_patch=0)
                    evidence["recovery_certified_pair_faces"] = len(intentional)
            guided._check_rebuilt_flow(result, flow_quality)
            if any(face >= touched_start for face in problems['distorted']):
                return None
        elif quality['distorted_faces']:
            return None
        if verify_patch is not None:
            verified = verify_patch(result)
            if verified is None:
                return None
            evidence.update(verified)
        quality.update(recovery_max_vertex_error=deviation, **evidence)
        output = None
        return result, quality
    except guided._RebuildRejected:
        return None
    finally:
        if output and cmds.objExists(output):
            cmds.delete(output)


def _sign(value):
    return (value > 0) - (value < 0)


def _area_terms(a, b, c):
    return (a[0] - c[0]) * (b[1] - c[1]), (a[1] - c[1]) * (b[0] - c[0])


def _volume_terms(a, b, c, d):
    ax, ay, az = a[0] - d[0], a[1] - d[1], a[2] - d[2]
    bx, by, bz = b[0] - d[0], b[1] - d[1], b[2] - d[2]
    cx, cy, cz = c[0] - d[0], c[1] - d[1], c[2] - d[2]
    return ax * by * cz, ay * bz * cx, az * bx * cy, -ax * bz * cy, -ay * bx * cz, -az * by * cx


def _orient_area(a, b, c):
    first, second = _area_terms(a, b, c)
    det = first - second
    error = 8e-15 * (abs(first) + abs(second))
    if 0 < error < abs(det):
        return _sign(det)
    if a[0] == b[0] == c[0] or a[1] == b[1] == c[1]:
        return 0
    # Exact binary coordinates settle the near-zero cases without expanding
    # physical contact to a user-scale or scene-scale tolerance.
    first, second = _area_terms(*(tuple(map(Fraction, point)) for point in (a, b, c)))
    return _sign(first - second)


def _orient_volume(a, b, c, d):
    terms = _volume_terms(a, b, c, d)
    det = sum(terms)
    error = 8e-15 * sum(map(abs, terms))
    if 0 < error < abs(det):
        return _sign(det)
    if (a[0] == b[0] == c[0] == d[0] or a[1] == b[1] == c[1] == d[1]
            or a[2] == b[2] == c[2] == d[2]):
        return 0
    return _sign(sum(_volume_terms(*(tuple(map(Fraction, point)) for point in (a, b, c, d)))))


def _point_in_triangle_2d(point, tri):
    signs = [_orient_area(a, b, point) for a, b in zip(tri, tri[1:] + tri[:1])]
    return min(signs) >= 0 or max(signs) <= 0


def _segments_contact_2d(a, b, c, d):
    return (
        all(max(min(a[i], b[i]), min(c[i], d[i])) <= min(max(a[i], b[i]), max(c[i], d[i]))
            for i in (0, 1))
        and _orient_area(a, b, c) * _orient_area(a, b, d) <= 0
        and _orient_area(c, d, a) * _orient_area(c, d, b) <= 0
    )


def _triangle_projection(tri):
    for i, j in ((0, 1), (0, 2), (1, 2)):
        projected = tuple((point[i], point[j]) for point in tri)
        if _orient_area(*projected):
            return i, j, projected
    return None


def _edge_hits_triangle(a, b, a_side, b_side, tri):
    if a_side * b_side > 0:
        return False
    if a_side or b_side:
        signs = [_orient_volume(a, b, first, second) for first, second in zip(tri, tri[1:] + tri[:1])]
        return min(signs) >= 0 or max(signs) <= 0
    projection = _triangle_projection(tri)
    if projection is None:
        return None
    i, j, projected = projection
    a2, b2 = (a[i], a[j]), (b[i], b[j])
    return (_point_in_triangle_2d(a2, projected) or _point_in_triangle_2d(b2, projected)
            or any(_segments_contact_2d(a2, b2, first, second)
                   for first, second in zip(projected, projected[1:] + projected[:1])))


def _triangle_contact(first, second):
    """Closed triangle intersection, or None for a degenerate comparison."""
    first_sides = [_orient_volume(*second, vertex) for vertex in first]
    if min(first_sides) > 0 or max(first_sides) < 0:
        return False
    second_sides = [_orient_volume(*first, vertex) for vertex in second]
    if min(second_sides) > 0 or max(second_sides) < 0:
        return False
    if not any(first_sides) and not any(second_sides):
        projection = _triangle_projection(first)
        if projection is None or _triangle_projection(second) is None:
            return None
        i, j, first_2d = projection
        second_2d = tuple((point[i], point[j]) for point in second)
        if _point_in_triangle_2d(first_2d[0], second_2d) or _point_in_triangle_2d(second_2d[0], first_2d):
            return True
        return any(_segments_contact_2d(a, b, c, d)
                   for a, b in zip(first_2d, first_2d[1:] + first_2d[:1])
                   for c, d in zip(second_2d, second_2d[1:] + second_2d[:1]))
    if not any(first_sides) or not any(second_sides):
        return None
    for tri, sides, opposite in ((first, first_sides, second), (second, second_sides, first)):
        for i in range(3):
            j = (i + 1) % 3
            if _edge_hits_triangle(tri[i], tri[j], sides[i], sides[j], opposite):
                return True
    return False


class _ContactCheckIncomplete(Exception):
    pass


def _bounds_overlap(a, b):
    return (a[0] <= b[1] and b[0] <= a[1] and a[2] <= b[3] and b[2] <= a[3]
            and a[4] <= b[5] and b[4] <= a[5])


def _contacts_beyond_shared(first, second, shared, a, b):
    if len(shared) == 3:
        return True
    if len(shared) == 2:
        third = next((vertex for vertex in second if vertex not in shared), None)
        if third is None:
            return None
        if _orient_volume(*first, third):
            return False
        projection = _triangle_projection(first)
        if projection is None:
            return None
        i, j, _ = projection
        first_opposite = next(vertex for vertex in first if vertex not in shared)
        e, f, p, q = ((point[i], point[j]) for point in (*shared, first_opposite, third))
        first_side = _orient_area(e, f, p)
        second_side = _orient_area(e, f, q)
        return first_side == second_side if second_side else None

    # Any intersection extending beyond a shared vertex reaches the opposite
    # edge of at least one triangle. That edge excludes the shared point.
    for tri, other, bounds in ((first, second, b), (second, first, a)):
        opposite = [vertex for vertex in tri if vertex != shared[0]]
        if len(opposite) != 2:
            return None
        start, end = opposite
        if any(max(start[i], end[i]) < bounds[2 * i] or min(start[i], end[i]) > bounds[2 * i + 1]
               for i in range(3)):
            continue
        contact = _edge_hits_triangle(start, end, _orient_volume(*other, start),
                                      _orient_volume(*other, end), other)
        if contact is not False:
            return contact
    return False


def _touching_box_triangles(first, second, a, b, shared):
    # Where bounding boxes meet only on a plane, the extremal vertices
    # determine the complete support of each triangle on that plane.
    for index in (0, 2, 4):
        threshold = max(a[index], b[index])
        if threshold != min(a[index + 1], b[index + 1]):
            continue
        axis = index // 2
        left = [vertex for vertex in first if vertex[axis] == threshold]
        right = [vertex for vertex in second if vertex[axis] == threshold]
        if len(left) > 2 or len(right) > 2:
            continue
        if len(shared) == 2 or (shared and min(len(left), len(right)) == 1):
            return False
        if len(left) == len(right) == 1:
            return left[0] == right[0]
        i, j = (axis + 1) % 3, (axis + 2) % 3
        if shared:
            joint, = shared
            point = next((vertex for vertex in left if vertex != joint), None)
            other = next((vertex for vertex in right if vertex != joint), None)
            if point is None or other is None:
                return None
            p, q, r = ((vertex[i], vertex[j]) for vertex in (joint, point, other))
            return (_orient_area(p, q, r) == 0
                    and any(q[k] > p[k] and r[k] > p[k] or q[k] < p[k] and r[k] < p[k] for k in (0, 1)))
        p, q, r, s = ((point[i], point[j]) for point in (left[0], left[-1], right[0], right[-1]))
        return _segments_contact_2d(p, q, r, s)
    if shared:
        return _contacts_beyond_shared(first, second, shared, a, b)
    return _triangle_contact(first, second)


def native_self_contact(points, triangles, *, checkpoint=None, max_work=2_000_000, seconds=8.0,
                        edited_triangles=None, collect_all=False):
    """Check Maya-native triangles for contact beyond legitimate adjacency.

    An indexed edge or vertex may be shared. Extra overlap or exact contact
    across separate IDs still counts. Budget exhaustion and degenerate
    comparisons produce an incomplete result so callers can fail closed.
    With collect_all, pairs contains every proved contact if the scan finishes,
    or only the contacts encountered before an incomplete scan.
    """
    deadline = monotonic() + seconds
    work = checked = 0
    contacts = []

    def result(status, reason=None, pair=None):
        receipt = dict(status=status, pair=pair, checked_pairs=checked, reason=reason)
        if collect_all:
            receipt["pairs"] = tuple(sorted(contacts))
        return receipt

    def spend():
        nonlocal work
        work += 1
        if work > max_work:
            raise _ContactCheckIncomplete("Native contact check reached its work limit.")
        if work % 256 == 1:
            if checkpoint:
                checkpoint("Checking native triangles for self-contact…")
            if monotonic() >= deadline:
                raise _ContactCheckIncomplete("Native contact check reached its time limit.")

    try:
        coordinates, vertex_ids, index_sets, boxes = [], [], [], []
        for triangle in triangles:
            spend()
            try:
                triangle = tuple(map(vertex_index, triangle))
            except TypeError:
                return result("incomplete", "Invalid native triangle indices.")
            if len(triangle) != 3 or len(set(triangle)) != 3 or min(triangle) < 0 or max(triangle) >= len(points):
                return result("incomplete", "Invalid native triangle indices.")
            positions = tuple(tuple(float(value) for value in points[i][:3]) for i in triangle)
            if any(len(point) != 3 or not all(map(isfinite, point)) for point in positions):
                return result("incomplete", "Invalid native triangle positions.")
            boxes.append(tuple(bound(axis) for axis in zip(*positions) for bound in (min, max)))
            coordinates.append(positions)
            vertex_ids.append(tuple(triangle))
            index_sets.append(frozenset(triangle))
        edited = None if edited_triangles is None else frozenset(edited_triangles)
        if edited is not None and any(i < 0 or i >= len(boxes) for i in edited):
            return result("incomplete", "Invalid edited triangle index.")
        if len(boxes) < 2 or edited == frozenset():
            return result("clear")

        def build(indices):
            spend()
            bounds = tuple((min if i % 2 == 0 else max)(boxes[index][i] for index in indices)
                           for i in range(6))
            if len(indices) <= 8:
                return bounds, len(indices), indices, None
            axis = max((0, 2, 4), key=lambda i: bounds[i + 1] - bounds[i])
            indices.sort(key=lambda index: boxes[index][axis] * .5 + boxes[index][axis + 1] * .5)
            middle = len(indices) // 2
            return bounds, len(indices), build(indices[:middle]), build(indices[middle:])

        root = build(list(range(len(boxes))))
        # A patch must be clear against the entire mesh, including its untouched neighbours.
        # Starting at each edited leaf avoids touring unrelated contacts on a folded rig.
        pending = ([(root, root)] if edited is None else
                   [((boxes[i], 1, [i], None), root) for i in sorted(edited)])
        while pending:
            spend()
            a, b = pending.pop()
            if not _bounds_overlap(a[0], b[0]):
                continue
            if a[3] is None and b[3] is None:
                for i, first in enumerate(a[2]):
                    for second in b[2][i + 1:] if a is b else b[2]:
                        spend()
                        if edited is not None and (first == second or (second in edited and first > second)):
                            continue
                        if not _bounds_overlap(boxes[first], boxes[second]):
                            continue
                        checked += 1
                        common = index_sets[first] & index_sets[second]
                        shared = tuple(point for vertex, point in zip(vertex_ids[first], coordinates[first])
                                       if vertex in common)
                        contact = _touching_box_triangles(coordinates[first], coordinates[second],
                                                         boxes[first], boxes[second], shared)
                        pair = tuple(sorted((first, second)))
                        if contact is None:
                            return result("incomplete", "Degenerate native triangle comparison.", pair)
                        if contact:
                            if not collect_all:
                                return result("contact", "Native triangles intersect beyond their shared topology.", pair)
                            contacts.append(pair)
            elif a is b:
                pending.extend(((a[2], a[2]), (a[2], a[3]), (a[3], a[3])))
            elif b[3] is None or a[3] is not None and a[1] >= b[1]:
                pending.extend(((a[2], b), (a[3], b)))
            else:
                pending.extend(((a, b[2]), (a, b[3])))
    except _ContactCheckIncomplete as error:
        return result("incomplete", str(error))
    if monotonic() >= deadline:
        return result("incomplete", "Native contact check reached its time limit.")
    if contacts:
        return result("contact", "Native triangles intersect beyond their shared topology.", min(contacts))
    return result("clear")
