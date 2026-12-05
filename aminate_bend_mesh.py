"""Refine a triangle mesh into quads with UV-preserving bend contours."""

from collections import Counter, defaultdict
from functools import lru_cache
from heapq import heappop, heappush
from math import dist, floor, log2
from itertools import combinations, permutations


_CORNERS = ((1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 1.0))


def _edge(a, b):
    return (a, b) if a < b else (b, a)


def repair_triangles(points, triangles, *, face_uv_corners=(), face_materials=None):
    """Separate nonmanifold face fans without moving the surface.

    Prefer matching UV edges, then matching materials on ambiguous edge fans.
    Each input UV set has one row of corner IDs per triangle, with an empty
    row for an unmapped triangle. Material labels may be None for unassigned
    triangles.

    Return source triangle indices and source corner weights for the refined
    triangles. Coincident repair vertices retain stable UV provenance.
    """
    points = list(points)
    face_uv_corners = tuple(face_uv_corners)
    if any(len(rows) != len(triangles) for rows in face_uv_corners):
        raise ValueError("UV corner rows must match the source triangles.")
    if face_materials is not None and len(face_materials) != len(triangles):
        raise ValueError("Material labels must match the source triangles.")
    incidents = defaultdict(list)
    normals = []
    for face, triangle in enumerate(triangles):
        a, b, c = [points[index] for index in triangle]
        u, v = (tuple(p - q for p, q in zip(pt, a)) for pt in (b, c))
        normal = (u[1] * v[2] - u[2] * v[1], u[2] * v[0] - u[0] * v[2],
                  u[0] * v[1] - u[1] * v[0])
        length = sum(value * value for value in normal) ** 0.5
        if not length:
            raise ValueError("Remove zero-area triangles from the source mesh.")
        normals.append(tuple(value / length for value in normal))
        for a, b in zip(triangle, triangle[1:] + triangle[:1]):
            incidents[_edge(a, b)].append((face, a < b))

    parents = list(range(3 * len(triangles)))

    def root(index):
        while parents[index] != index:
            parents[index] = parents[parents[index]]
            index = parents[index]
        return index

    welds = []
    neighbours = defaultdict(list)
    for edge, incident in incidents.items():
        ambiguous = len(incident) > 2
        candidates = []
        for (first, forward), (second, backward) in combinations(incident, 2):
            if ambiguous and forward == backward:
                continue
            uv_matches = 0
            material_match = False
            if ambiguous:
                for rows in face_uv_corners:
                    first_uvs, second_uvs = rows[first], rows[second]
                    if first_uvs and second_uvs and all(
                        first_uvs[triangles[first].index(vertex)] == second_uvs[triangles[second].index(vertex)]
                        for vertex in edge
                    ):
                        uv_matches += 1
                if face_materials is not None:
                    material_match = face_materials[first] is not None and face_materials[first] == face_materials[second]
            score = sum(a * b for a, b in zip(normals[first], normals[second]))
            candidates.append((uv_matches, material_match, score, first, second, forward == backward))
        assigned = set()
        for _, _, _, first, second, flip in sorted(candidates, reverse=True):
            if first in assigned or second in assigned:
                continue
            assigned.update((first, second))
            neighbours[first].append((second, flip))
            neighbours[second].append((first, flip))
            welds.append((edge, first, second))

    orientation = {}
    for first in range(len(triangles)):
        if first in orientation:
            continue
        orientation[first] = False
        pending, component = [first], []
        while pending:
            face = pending.pop()
            component.append(face)
            for other, flip in neighbours[face]:
                expected = orientation[face] ^ flip
                if other not in orientation:
                    orientation[other] = expected
                    pending.append(other)
                elif orientation[other] != expected:
                    raise ValueError("The source contains a non-orientable sheet. Repair it before making quads.")
        if sum(orientation[face] for face in component) > len(component) / 2:
            for face in component:
                orientation[face] = not orientation[face]
    face_weld = {}
    for edge, first, second in welds:
        face_weld[edge, first] = face_weld[edge, second] = min(first, second)
        for vertex in edge:
            a = first * 3 + triangles[first].index(vertex)
            b = second * 3 + triangles[second].index(vertex)
            parents[root(a)] = root(b)

    repaired_points, repaired, original_corners = [], [], []
    indices = {}
    for face, triangle in enumerate(triangles):
        order = (0, 2, 1) if orientation[face] else (0, 1, 2)
        original_corners.append(order)
        result = []
        for corner in order:
            key = root(face * 3 + corner)
            if key not in indices:
                indices[key] = len(repaired_points)
                repaired_points.append(points[triangle[corner]])
            result.append(indices[key])
        repaired.append(result)

    edge_counts = Counter(_edge(a, b) for tri in repaired for a, b in zip(tri, tri[1:] + tri[:1]))
    midpoints = {}
    final, provenance = [], []
    for face, mapped in enumerate(repaired):
        triangle, order = triangles[face], original_corners[face]
        polygon = []
        for i, a in enumerate(mapped):
            j = (i + 1) % 3
            b = mapped[j]
            polygon.append((a, _CORNERS[order[i]]))
            if edge_counts[_edge(a, b)] > 2:
                original = _edge(triangle[order[i]], triangle[order[j]])
                key = (original, face_weld.get((original, face), face))
                if key not in midpoints:
                    midpoints[key] = len(repaired_points)
                    repaired_points.append(tuple((x + y) / 2 for x, y in
                                                 zip(repaired_points[a], repaired_points[b])))
                weights = tuple((x + y) / 2 for x, y in zip(_CORNERS[order[i]], _CORNERS[order[j]]))
                polygon.append((midpoints[key], weights))
        if len(polygon) == 3:
            final.append(tuple(v for v, _ in polygon))
            provenance.append((face, tuple(w for _, w in polygon)))
        else:
            center = len(repaired_points)
            repaired_points.append(tuple(sum(axis) / 3 for axis in zip(*(repaired_points[v] for v in mapped))))
            for a, b in zip(polygon, polygon[1:] + polygon[:1]):
                final.append((center, a[0], b[0]))
                provenance.append((face, ((1 / 3, 1 / 3, 1 / 3), a[1], b[1])))
    return repaired_points, final, provenance


def repaired_band(triangles, faces):
    """Identify the two boundaries of a marked annulus after splitting fans."""
    counts = Counter(_edge(a, b) for face in faces for a, b in
                     zip(triangles[face], triangles[face][1:] + triangles[face][:1]))
    graph = defaultdict(set)
    for (a, b), count in counts.items():
        if count == 1:
            graph[a].add(b)
            graph[b].add(a)
    if not all(len(neighbours) == 2 for neighbours in graph.values()):
        raise ValueError("Mesh repair changed a bend's border. Mark a band on a cleaned copy.")
    remaining = set(graph)
    borders = []
    while remaining:
        queue = [remaining.pop()]
        border = set(queue)
        while queue:
            vertex = queue.pop()
            for other in graph[vertex] & remaining:
                remaining.remove(other)
                queue.append(other)
                border.add(other)
        borders.append(border)
    if len(borders) != 2:
        raise ValueError("Mesh repair changed a bend's border. Mark a band on a cleaned copy.")
    return faces, *borders


def _distances(graph, points, seeds):
    distances = {vertex: 0.0 for vertex in seeds}
    queue = [(0.0, vertex) for vertex in sorted(seeds)]
    while queue:
        distance, vertex = heappop(queue)
        if distance != distances[vertex]:
            continue
        for neighbour in sorted(graph[vertex]):
            other = distance + dist(points[vertex], points[neighbour])
            if other < distances.get(neighbour, float("inf")):
                distances[neighbour] = other
                heappush(queue, (other, neighbour))
    return distances


def _subtract(a, b):
    return tuple(x - y for x, y in zip(a, b))


def _dot(a, b):
    return sum(x * y for x, y in zip(a, b))


def _cross(a, b):
    return (a[1] * b[2] - a[2] * b[1],
            a[2] * b[0] - a[0] * b[2],
            a[0] * b[1] - a[1] * b[0])


def _quad_signature(corners):
    centre = tuple(sum(axis) / 4 for axis in zip(*corners))
    shortest = min(dist(a, b) for a, b in zip(corners, corners[1:] + corners[:1]))
    return centre, shortest


def quad_is_distorted(corners, tolerance=1e-12):
    """Find collapsed sides, concave corners, and quads with a nearly straight or acute turn."""
    edges = [_subtract(b, a) for a, b in zip(corners, corners[1:] + corners[:1])]
    lengths = [_dot(edge, edge) for edge in edges]
    normals = [_cross(edges[i - 1], edge) for i, edge in enumerate(edges)]
    normal = tuple(sum(axis) for axis in zip(*normals))
    return (min(lengths) < tolerance ** 2 or max(lengths) > 100 * min(lengths)
            or any(_dot(n, normal) <= 0 for n in normals)
            or any(_dot(edges[i - 1], edge) ** 2 > 0.883 * lengths[i - 1] * lengths[i]
                   for i, edge in enumerate(edges)))


def _layout_cell(centre, width, origin):
    return tuple(floor((value - start) / width) for value, start in zip(centre, origin))


def _face_patches(faces, indices):
    incident = defaultdict(list)
    for index in indices:
        face = faces[index]
        for a, b in zip(face, face[1:] + face[:1]):
            incident[_edge(a, b)].append(index)
    remaining = set(indices)
    while remaining:
        patch = [remaining.pop()]
        for index in patch:
            face = faces[index]
            for a, b in zip(face, face[1:] + face[:1]):
                for other in incident[_edge(a, b)]:
                    if other in remaining:
                        remaining.remove(other)
                        patch.append(other)
        yield patch


def audit_quad_flow(source_points, source_faces, points, faces, *, problems=None, checkpoint=None):
    """Detect exact triangle reuse, relaxed copies of that layout, and malformed quads."""
    source_points = [tuple(point) for point in source_points]
    points = [tuple(point) for point in points]
    origin, end = (tuple(bound(axis) for axis in zip(*points)) for bound in (min, max))
    size = dist(origin, end)
    tolerance = max(size * 1e-6, 1e-12)

    @lru_cache(maxsize=32768)
    def key(point):
        return tuple(round(value / tolerance) for value in point)

    point_keys = [key(point) for point in points]
    output_vertices = set(point_keys)
    output_quads = {frozenset(point_keys[v] for v in face): index
                    for index, face in enumerate(faces) if len(face) == 4}
    inherited = set()
    layouts = defaultdict(lambda: defaultdict(list))
    triangle_layouts = defaultdict(lambda: defaultdict(list))

    def record(corners):
        centre, shortest = _quad_signature(corners)
        if shortest > tolerance:
            level = floor(log2(shortest))
            layouts[level][_layout_cell(centre, 2.0 ** level, origin)].append((corners, centre, shortest))

    def record_subdivision(corners, centre):
        midpoints = tuple(_midpoint(a, b) for a, b in zip(corners, corners[1:] + corners[:1]))
        for i, corner in enumerate(corners):
            quad = (corner, midpoints[i], centre, midpoints[i - 1])
            record(quad)
            record_exact_splits(quad)
        return midpoints

    def record_exact_splits(corners):
        # Every split preserves the parent corners. Use the candidate's actual
        # vertices to prune the search before tracing a finer set of quads.
        signature = frozenset(key(point) for point in corners)
        if len(signature) != 4 or not signature <= output_vertices or signature in output_quads:
            return
        midpoints = tuple(_midpoint(a, b) for a, b in zip(corners, corners[1:] + corners[:1]))
        centre = _midpoint(midpoints[0], midpoints[2])
        split_vertices = {key(point) for point in (*midpoints, centre)}
        if len(split_vertices) != 5 or signature & split_vertices or not split_vertices <= output_vertices:
            return
        for i, corner in enumerate(corners):
            child = (corner, midpoints[i], centre, midpoints[i - 1])
            index = output_quads.get(frozenset(key(point) for point in child))
            if index is None:
                record_exact_splits(child)
            else:
                inherited.add(index)

    centroids = defaultdict(set)
    triangle_edges = defaultdict(list)
    source_keys = [key(point) for point in source_points]
    for index, face in enumerate(source_faces):
        if checkpoint is not None and index % 256 == 0:
            checkpoint()
        if len(face) != 3:
            continue
        a, b, c = (source_points[v] for v in face)
        centre = tuple(sum(axis) / 3 for axis in zip(a, b, c))
        shortest = min(dist(a, b), dist(b, c), dist(c, a))
        if shortest > tolerance:
            level = floor(log2(shortest))
            triangle_layouts[level][_layout_cell(centre, 2.0 ** level, origin)].append(
                (face, (a, b, c), centre, shortest)
            )
        midpoints = record_subdivision((a, b, c), centre)
        centroids[key(centre)].add(frozenset(key(point) for point in midpoints))
        for a, b, opposite in zip(face, face[1:] + face[:1], face[2:] + face[:2]):
            triangle_edges[_edge(a, b)].append(opposite)
    paired_triangles = set()
    for index, ((a, b), sides) in enumerate(triangle_edges.items()):
        if checkpoint is not None and index % 256 == 0:
            checkpoint()
        if len(sides) == 2:
            corners = frozenset(source_keys[v] for v in (a, b, *sides))
            if len(corners) == 4:
                paired_triangles.add(corners)
                boundary = tuple(source_points[v] for v in (a, sides[0], b, sides[1]))
                record(boundary)
                centre, shortest = _quad_signature(boundary)
                record_subdivision(boundary, centre)
                diagonal_midpoint = _midpoint(boundary[0], boundary[2])
                if dist(centre, diagonal_midpoint) > shortest * 0.04:
                    record_subdivision(boundary, diagonal_midpoint)

    def follows_triangle_layout(vertices, centre, shortest, corner_tolerance=0.08):
        level = floor(log2(shortest))
        shortest_diagonal = min(dist(vertices[0], vertices[2]), dist(vertices[1], vertices[3]))
        for candidate_level in range(level - 1, level + 2):
            cells = layouts.get(candidate_level)
            if cells is None:
                continue
            step = 2.0 ** candidate_level
            reach = shortest * (corner_tolerance + 0.01)
            low = _layout_cell(tuple(v - reach for v in centre), step, origin)
            high = _layout_cell(tuple(v + reach for v in centre), step, origin)
            for x in range(low[0], high[0] + 1):
                for y in range(low[1], high[1] + 1):
                    for z in range(low[2], high[2] + 1):
                        for corners, candidate_centre, edge in cells.get((x, y, z), ()):
                            limit = corner_tolerance * min(shortest, edge)
                            # Distinct output corners require distinct matches. Their means
                            # cannot be farther apart than the corner tolerance.
                            if (shortest_diagonal > 2 * limit
                                    and dist(centre, candidate_centre) > limit + tolerance):
                                continue
                            if all(any(dist(vertex, corner) <= limit for corner in corners)
                                   for vertex in vertices):
                                return True
        return False

    nearby = set()
    distorted = set()
    grids = {}
    for index, face in enumerate(faces):
        if checkpoint is not None and index % 128 == 0:
            checkpoint()
        if len(face) != 4:
            distorted.add(index)
            continue
        if frozenset(point_keys[v] for v in face) in paired_triangles:
            inherited.add(index)
        for i, vertex in enumerate(face):
            adjacent = {point_keys[face[i - 1]], point_keys[face[(i + 1) % 4]]}
            if any(adjacent <= midpoints for midpoints in centroids.get(point_keys[vertex], ())):
                inherited.add(index)
                break
        vertices = tuple(points[v] for v in face)
        centre, shortest = _quad_signature(vertices)
        if layouts:
            grids[tuple(face)] = index
        if index not in inherited and shortest > tolerance and follows_triangle_layout(vertices, centre, shortest):
            nearby.add(index)
        if quad_is_distorted(vertices, tolerance):
            distorted.add(index)

    # Follow four-quad grids while there are enough faces to form another level.
    # Share child references so overlapping grids do not store duplicate leaf sets.
    def grid_faces(grid):
        if isinstance(grid, int):
            yield grid
        else:
            for child in grid:
                yield from grid_faces(child)

    def sides_follow_edges(sides, corners, limit):
        for i, side in enumerate(sides):
            start, end = corners[i - 1], corners[i]
            edge = _subtract(end, start)
            offset = _subtract(points[side], start)
            length_sq = _dot(edge, edge)
            if length_sq <= tolerance ** 2:
                return False
            fraction = _dot(offset, edge) / length_sq
            if not 0.03 < fraction < 0.97:
                return False
            residual = _subtract(offset, tuple(fraction * value for value in edge))
            if _dot(residual, residual) > limit ** 2:
                return False
        return True

    def relaxed_triangle_fan(corners, sides, vertex):
        positions = tuple(points[corner] for corner in corners)
        centre = tuple(sum(axis) / 3 for axis in zip(*positions))
        shortest = min(dist(a, b) for a, b in zip(positions, positions[1:] + positions[:1]))
        if shortest <= tolerance:
            return
        normal = _cross(_subtract(positions[1], positions[0]), _subtract(positions[2], positions[0]))
        centre_offset = _subtract(points[vertex], positions[0])
        uneven_split = (
            _dot(normal, normal) > tolerance ** 4
            and _dot(centre_offset, normal) ** 2 <= _dot(normal, normal) * (0.07 * shortest) ** 2
            and min(_triangle_weights(points[vertex], positions)) > 0.03
            and sides_follow_edges(sides, positions, 0.07 * shortest)
        )
        level = floor(log2(shortest))
        for candidate_level in range(level - 1, level + 2):
            cells = triangle_layouts.get(candidate_level)
            if cells is None:
                continue
            width = 2.0 ** candidate_level
            reach = shortest * 0.30
            low = _layout_cell(tuple(value - reach for value in centre), width, origin)
            high = _layout_cell(tuple(value + reach for value in centre), width, origin)
            for x in range(low[0], high[0] + 1):
                for y in range(low[1], high[1] + 1):
                    for z in range(low[2], high[2] + 1):
                        for face, candidates, source_centre, source_shortest in cells.get((x, y, z), ()):
                            limit = min(shortest, source_shortest) * 0.28
                            near_centre = dist(points[vertex], source_centre) <= limit
                            if not uneven_split and not near_centre:
                                continue
                            for order in permutations(range(3)):
                                ordered = tuple(candidates[i] for i in order)
                                corner_error = max(dist(p, q) for p, q in zip(positions, ordered))
                                # The whole border must follow the original
                                # triangle, even when all split points and
                                # corners moved slightly during relaxation.
                                if (uneven_split and corner_error <= limit * 0.22
                                        and sides_follow_edges(sides, ordered, limit * 0.25)):
                                    yield tuple(face[i] for i in order), True
                                    continue
                                if ((uneven_split and corner_error <= limit * 0.43)
                                        or (near_centre and corner_error <= limit
                                            and all(dist(points[side], _midpoint(ordered[i - 1], ordered[i])) <= limit
                                                    for i, side in enumerate(sides)))):
                                    yield tuple(face[i] for i in order), False

    def flag_adjacent_triangle_fans(matches):
        by_border = defaultdict(list)
        for vertex, corners, sides, children, mapped in matches:
            for i, midpoint in enumerate(sides):
                # Adjacent triangles must agree on the midpoint and on the
                # source identity of both shared corners.
                border = tuple(sorted(((corners[i - 1], mapped[i - 1]), (corners[i], mapped[i]))))
                by_border[midpoint, border].append((vertex, frozenset(mapped), children))
        for matches in by_border.values():
            if len({face for _, face, _ in matches}) < 2 or len({vertex for vertex, _, _ in matches}) < 2:
                continue
            for _, _, children in matches:
                for child in children:
                    inherited.update(grid_faces(child))

    leaf_count = 1
    largest_source_edge = 2.0 ** (max(layouts, default=0) + 1)
    while grids and leaf_count * 3 <= len(faces):
        fans = defaultdict(list)
        for face, leaves in grids.items():
            for i, vertex in enumerate(face):
                fans[vertex].append((face[i - 1], face[(i + 1) % 4], face[(i + 2) % 4], leaves))
        parents = {}
        matches = []
        for index, (vertex, fan) in enumerate(fans.items()):
            if checkpoint is not None and index % 128 == 0:
                checkpoint()
            degree = len(fan)
            if degree not in (3, 4):
                continue
            by_side = {before: (after, opposite) for before, after, opposite, _ in fan}
            if len(by_side) != degree or {after for after, _ in by_side.values()} != by_side.keys():
                continue
            start = side = next(iter(by_side))
            sides = []
            corners = []
            for _ in range(degree):
                sides.append(side)
                side, opposite = by_side[side]
                corners.append(opposite)
            if side != start or len({vertex, *sides, *corners}) != 1 + 2 * degree:
                continue
            children = tuple(child for *_, child in fan)
            if degree == 3:
                for mapped, exact_border in relaxed_triangle_fan(corners, sides, vertex):
                    leaves = {leaf for child in children for leaf in grid_faces(child)}
                    if len(leaves) != 3 * leaf_count:
                        continue
                    # Closely matching corners and sides suffice even when the
                    # other side joins an original quad instead of another fan.
                    if exact_border:
                        inherited.update(leaves)
                    matches.append((vertex, corners, sides, children, mapped))
                continue
            positions = tuple(points[corner] for corner in corners)
            centre, shortest = _quad_signature(positions)
            if shortest <= tolerance or shortest > largest_source_edge * 1.12:
                continue
            # Smoothing can move neighbouring vertices in opposite directions.
            # The later source-corner check is stricter than this grid search.
            limit = shortest * 0.36
            near_midpoints = (dist(points[vertex], centre) <= limit
                              and all(dist(points[radial], _midpoint(positions[i - 1], positions[i])) <= limit
                                      for i, radial in enumerate(sides)))
            # An uneven subdivision still retains the parent's four sides.
            if not near_midpoints and not sides_follow_edges(sides, positions, 0.07 * shortest):
                continue
            if follows_triangle_layout(positions, centre, shortest, corner_tolerance=0.10):
                leaves = set(grid_faces(children))
                if len(leaves) == leaf_count * 4:
                    nearby.update(leaves)
            parents[tuple(corners)] = children
        flag_adjacent_triangle_fans(matches)
        grids = parents
        leaf_count *= 4

    # Isolated geometric matches can occur where a fresh layout follows the same
    # surface feature. A connected run indicates repeated triangle connectivity.
    for patch in _face_patches(faces, inherited | nearby):
        if len(patch) >= 4:
            inherited.update(patch)

    if problems is not None:
        problems.update(inherited=inherited, distorted=distorted)
    return {
        "inherited_faces": len(inherited),
        "inherited_patch": max((len(patch) for patch in _face_patches(faces, inherited)), default=0),
        "distorted_faces": len(distorted),
        "distorted_patch": max((len(patch) for patch in _face_patches(faces, distorted)), default=0),
    }


def reroute_quad_pairs(points, faces, failing, protected_edges, protected_faces, *, distorted=()):
    """Replace interior diagonals of disjoint two-quad patches with fixed borders.

    A malformed quad may also use a healthy neighbor if both replacement
    quads have valid corners and preserve the patch's winding. Inherited flow
    alone still requires two failing faces.
    """
    distorted = set(distorted)
    incidence = defaultdict(list)
    for index, face in enumerate(faces):
        for a, b in zip(face, face[1:] + face[:1]):
            incidence[_edge(a, b)].append(index)
    updated = list(faces)
    changed = set()
    occupied = set(incidence)
    # Give an edge between two failing faces first use of the local patch.
    pairs = []
    for edge, incident in incidence.items():
        if edge in protected_edges or len(incident) != 2:
            continue
        left, right = incident
        if left in protected_faces or right in protected_faces:
            continue
        if left in failing and right in failing:
            pairs.append((0, edge, left, right))
        elif left in distorted or right in distorted:
            pairs.append((1, edge, left, right))
    for _, edge, left, right in sorted(pairs, key=lambda pair: pair[0]):
        if left in changed or right in changed:
            continue
        pair = faces[left], faces[right]
        if any(len(face) != 4 for face in pair):
            continue
        outside = {
            a: b for face in pair for a, b in zip(face, face[1:] + face[:1])
            if _edge(a, b) != edge
        }
        if len(outside) != 6:
            continue
        border = [edge[0]]
        while len(border) < 6 and border[-1] in outside and outside[border[-1]] not in border:
            border.append(outside[border[-1]])
        if len(border) != 6 or outside.get(border[-1]) != border[0]:
            continue
        reference = tuple(sum(axis) for axis in zip(*(
            _cross(_subtract(points[a], points[border[0]]), _subtract(points[b], points[border[0]]))
            for a, b in zip(border[1:-1], border[2:])
        )))
        options = []
        for index in range(3):
            diagonal = _edge(border[index], border[index + 3])
            if diagonal in occupied:
                continue
            loop = border[index:] + border[:index]
            faces_new = tuple(loop[:4]), tuple(loop[3:] + loop[:1])
            corners = [tuple(points[v] for v in face) for face in faces_new]
            if any(quad_is_distorted(quad) for quad in corners):
                continue
            if any(_dot(_cross(_subtract(b, a), _subtract(d, a)), reference) <= 0
                   for a, b, _, d in corners):
                continue
            options.append((dist(points[diagonal[0]], points[diagonal[1]]), diagonal, faces_new))
        if options:
            _, diagonal, (updated[left], updated[right]) = min(options)
            occupied.add(diagonal)
            changed.update((left, right))
    return updated, changed


def _triangle_weights(at, corners):
    a, b, c = corners
    u, v, p = (_subtract(point, a) for point in (b, c, at))
    normal = _cross(u, v)
    area_squared = _dot(normal, normal)
    s = _dot(_cross(p, v), normal) / area_squared
    t = _dot(_cross(u, p), normal) / area_squared
    return (1.0 - s - t, s, t)


def _midpoint(a, b):
    return tuple((x + y) * 0.5 for x, y in zip(a, b))


def _quad_pairs(points, triangles, protected, limit, can_pair, check_diagonals):
    if limit <= 0 or can_pair is None:
        return {}
    incident = defaultdict(list)
    for face, triangle in enumerate(triangles):
        for offset, a in enumerate(triangle):
            b, opposite = triangle[(offset + 1) % 3], triangle[(offset + 2) % 3]
            incident[_edge(a, b)].append((face, a, b, opposite))
    candidates = []
    for edge, faces in incident.items():
        if len(faces) != 2:
            continue
        (first, a, b, c), (second, end, start, d) = faces
        if a != start or b != end or c == d or first in protected or second in protected:
            continue
        boundary = (a, d, b, c)
        positions = tuple(points[v] for v in boundary)
        sides = tuple(_subtract(q, p) for p, q in zip(positions, positions[1:] + positions[:1]))
        lengths = [_dot(side, side) ** 0.5 for side in sides]
        if min(lengths) <= max(lengths) * 1e-8:
            continue
        normal = _cross(_subtract(points[b], points[a]), _subtract(points[c], points[a]))
        magnitude = _dot(normal, normal) ** 0.5
        if not magnitude:
            continue
        normal = tuple(axis / magnitude for axis in normal)
        hinged = abs(_dot(_subtract(points[d], points[a]), normal)) > max(lengths) * 1e-8
        if hinged:
            other = _cross(_subtract(points[a], points[b]), _subtract(points[d], points[b]))
            other_area = _dot(other, other) ** 0.5
            # A 25-degree limit keeps folds out of broad-surface pairing.
            if check_diagonals is None or not other_area or _dot(normal, other) < 0.906307787 * other_area:
                continue
        turns = [_dot(_cross(sides[i - 1], side), normal) / (lengths[i - 1] * lengths[i])
                 for i, side in enumerate(sides)]
        if min(turns) <= 1e-8:
            continue
        # Choose the most regular patches first; face indices break ties.
        quality = min(turns) * min(lengths) / max(lengths)
        if hinged and quality < 0.20:
            continue
        cross_weights = None if hinged else (
            _triangle_weights(points[d], [points[v] for v in triangles[first]]),
            _triangle_weights(points[c], [points[v] for v in triangles[second]]),
        )
        if can_pair(first, second, edge, cross_weights):
            candidates.append((-quality, first, second, boundary, hinged))

    hinges = []
    for _, _, _, boundary, hinged in candidates:
        if hinged:
            a, d, b, c = (points[v] for v in boundary)
            center = _midpoint(a, b)
            hinges.extend(((a, _midpoint(a, d), center, _midpoint(c, a)),
                           (b, _midpoint(b, c), center, _midpoint(d, b))))
    allowed = iter(check_diagonals(hinges)) if hinges else iter(())
    verified = []
    for candidate in candidates:
        if candidate[-1]:
            first_ok, second_ok = next(allowed), next(allowed)
            if not (first_ok and second_ok):
                continue
        verified.append(candidate)

    pairs = {}
    for _, first, second, boundary, hinged in sorted(verified):
        if first not in pairs and second not in pairs:
            pairs[first] = (second, boundary, hinged)
            pairs[second] = None
            if len(pairs) == 2 * limit:
                break
    return pairs


def refine(points, triangles, bands, *, target_faces=None, can_pair=None, rings_per_bend=2,
           check_diagonals=None, required_diagonals=None, facial_bands=frozenset(),
           edge_midpoints=None, subdivided_triangles=None):
    """Return points, quad corners, per-corner triangle weights, and contour edges.

    Each band is a face-index sequence and two sequences of boundary vertex ids.
    Splitting within each triangle preserves its piecewise linear geometry and
    allows Maya's face-varying data to be reconstructed from the same weights.

    A target enables best-effort reduction in convex two-triangle patches
    away from guides. The caller must approve each pair with can_pair(first, second,
    shared_edge, extrapolated_weights) to protect source attributes. The two
    extrapolated weights map each opposite corner into the other triangle in
    first/second order. A shallow hinge uses None in place of extrapolated
    weights and requires the host to verify both crossing quads retain its
    original triangulation. In target mode the output weights identify a source
    triangle for each quad corner, as (owner, ((source, weights), ...)).
    Set rings_per_bend to three to include the centre contour.
    Facial bands start at the opening rim and place tighter support on that side.
    If supplied, subdivided_triangles records input faces whose entire boundary
    survives as output edges, including triangles cut by a guide contour.
    """
    if rings_per_bend not in (2, 3):
        raise ValueError("Choose two or three support rings per bend.")
    low_candidates = (0.26, 0.28, 0.24, 0.31, 0.33)
    high_candidates = (0.74, 0.72, 0.76, 0.69, 0.67)
    level_candidates = [low_candidates, high_candidates]
    if rings_per_bend == 3:
        level_candidates.insert(1, (0.50, 0.48, 0.52, 0.45, 0.55))
    band_faces = {}
    for index, (faces, first, second) in enumerate(bands):
        adjacency = defaultdict(set)
        for face in faces:
            if face in band_faces:
                raise ValueError("Bend guides must use separate faces.")
            triangle = triangles[face]
            for a, b in zip(triangle, triangle[1:] + triangle[:1]):
                adjacency[a].add(b)
                adjacency[b].add(a)
        if set(first).intersection(second):
            raise ValueError("A bend band's borders must use separate vertices.")
        start = _distances(adjacency, points, first)
        end = _distances(adjacency, points, second)
        field = {vertex: start[vertex] / (start[vertex] + end[vertex]) for vertex in adjacency}
        # Steer clear of source vertices so tracing a contour is unambiguous.
        candidates_for_band = level_candidates
        if index in facial_bands:
            candidates_for_band = ((0.17, 0.15, 0.19, 0.13), (0.34, 0.32, 0.36, 0.38),
                                   (0.64, 0.61, 0.66, 0.68))
        levels = tuple(next((level for level in candidates
                             if all(abs(value - level) > 1e-5 for value in field.values())), None)
                       for candidates in candidates_for_band)
        if None in levels:
            raise ValueError("The marked band has very dense geometry. Try a narrower band.")
        band_faces.update((face, (index, field, levels)) for face in faces)

    if target_faces is not None:
        dense_count = len(triangles) * 3
        guide_vertices = {vertex for face in band_faces for vertex in triangles[face]}
        for face, (_, field, levels) in band_faces.items():
            values = [field[vertex] for vertex in triangles[face]]
            dense_count += 4 * sum(min(values) < level < max(values) for level in levels)
        protected = {face for face, tri in enumerate(triangles)
                     if any(vertex in guide_vertices for vertex in tri)}
        pairs = _quad_pairs(points, triangles, protected,
                            (dense_count - target_faces + 1) // 2, can_pair, check_diagonals)
    else:
        pairs = {}

    result = list(points)
    quads = []
    weights = []
    shared = {}
    contours = [set() for _ in range(rings_per_bend * len(bands))]

    def blend(a, b, t):
        return tuple(x + (y - x) * t for x, y in zip(a, b))

    def vertex(key, triangle, corner_weights):
        if key not in shared:
            shared[key] = len(result)
            result.append(tuple(sum(points[index][axis] * w
                                    for index, w in zip(triangle, corner_weights))
                                for axis in range(3)))
        return shared[key], corner_weights

    def midpoint(a, b, triangle):
        return vertex(("mid", min(a[0], b[0]), max(a[0], b[0])), triangle,
                      blend(a[1], b[1], 0.5))

    def paired_quads(first, second, boundary, hinged):
        source_corners = {face: dict(zip(triangles[face], _CORNERS))
                          for face in (first, second)}
        center_point = (_midpoint(points[boundary[0]], points[boundary[2]]) if hinged else
                        tuple(sum(axis) / 4 for axis in zip(*(points[v] for v in boundary))))
        center = len(result)
        result.append(center_point)
        if hinged:
            center_face = first
            center_weights = blend(source_corners[first][boundary[0]], source_corners[first][boundary[2]], 0.5)
        else:
            center_sources = [(face, _triangle_weights(center_point, [points[v] for v in triangles[face]]))
                              for face in (first, second)]
            center_face, center_weights = max(center_sources, key=lambda item: min(item[1]))
            # Discard round-off at the diagonal so UV keys there remain stable.
            center_weights = tuple(0.0 if abs(w) < 1e-10 else w for w in center_weights)
        center_corner = (center_face, center_weights)
        midpoints = []
        for a, b in zip(boundary, boundary[1:] + boundary[:1]):
            face = first if a in source_corners[first] and b in source_corners[first] else second
            corners = source_corners[face]
            vertex_id, corner_weights = midpoint((a, corners[a]), (b, corners[b]), triangles[face])
            midpoints.append((vertex_id, (face, corner_weights)))
        for i, corner in enumerate(boundary):
            following, previous = midpoints[i], midpoints[i - 1]
            owner = following[1][0]
            if hinged and i % 2 == 0 and required_diagonals is not None:
                required_diagonals[len(quads)] = (corner, center)
            quads.append((corner, following[0], center, previous[0]))
            weights.append((owner, ((owner, source_corners[owner][corner]),
                                    following[1], center_corner, previous[1])))

    for face, triangle in enumerate(triangles):
        if face in pairs:
            if pairs[face] is not None:
                paired_quads(face, *pairs[face])
            continue
        if subdivided_triangles is not None:
            subdivided_triangles.add(face)
        corners = [(index, tuple(float(axis == corner) for axis in range(3)))
                   for corner, index in enumerate(triangle)]
        polygons = [corners]
        if face in band_faces:
            band, field, levels = band_faces[face]
            scalars = [field[index] for index in triangle]
            for side, level in enumerate(levels):
                polygon = polygons.pop()
                low, high, crossed = [], [], []
                for a, b in zip(polygon, polygon[1:] + polygon[:1]):
                    sa, sb = (sum(w * scalar for w, scalar in zip(c[1], scalars))
                              for c in (a, b))
                    (low if sa < level else high).append(a)
                    if (sa < level) == (sb < level):
                        continue
                    corner_weights = blend(a[1], b[1], (level - sa) / (sb - sa))
                    edge = tuple(sorted(index for index, weight in zip(triangle, corner_weights)
                                        if weight > 1e-10))
                    cut = vertex(("cut", band, side, edge), triangle, corner_weights)
                    low.append(cut)
                    high.append(cut)
                    crossed.append(cut)
                if crossed:
                    a, b = crossed
                    mid = midpoint(a, b, triangle)
                    contours[rings_per_bend * band + side].update(
                        (tuple(sorted((a[0], mid[0]))), tuple(sorted((mid[0], b[0])))))
                polygons.extend(p for p in (low, high) if p)
        for piece, polygon in enumerate(polygons):
            center_weights = tuple(sum(corner[1][axis] for corner in polygon) / len(polygon)
                                   for axis in range(3))
            center = vertex(("center", face, piece), triangle, center_weights)
            midpoints = [midpoint(a, b, triangle) for a, b in zip(polygon, polygon[1:] + polygon[:1])]
            for i, corner in enumerate(polygon):
                quad = (corner, midpoints[i], center, midpoints[i - 1])
                quads.append(tuple(c[0] for c in quad))
                corners = tuple(c[1] for c in quad)
                if target_faces is not None:
                    corners = tuple((face, corner) for corner in corners)
                weights.append((face, corners))
    if edge_midpoints is not None:
        edge_midpoints.update({(a, b): index for key, index in shared.items()
                               if key[0] == "mid" for _, a, b in (key,)})
    return result, quads, weights, contours
