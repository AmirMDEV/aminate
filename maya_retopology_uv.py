"""Restore simple UV cuts which native projection welded during retopology."""

from array import array
from collections import Counter, defaultdict
from heapq import heappop, heappush
from math import hypot, inf
from statistics import median

import maya.api.OpenMaya as om


def _edge(a, b):
    return (a, b) if a < b else (b, a)


class _Layout:
    def __init__(self, mesh, name):
        self.points = mesh.getPoints(om.MSpace.kWorld)
        self.uv = list(zip(*mesh.getUVs(name)))
        self.faces = []
        self.corners = []
        self.edges = defaultdict(list)
        self.at_vertex = defaultdict(list)
        self.triangles = []
        counts, vertices = mesh.getVertices()
        uv_counts, assignments = mesh.getAssignedUVs(name)
        _, uv_shells = mesh.getUvShellsIds(name)
        self.charts = []
        offset = uv_offset = 0
        for face, (count, mapped) in enumerate(zip(counts, uv_counts)):
            if count != mapped:
                self.faces = []
                return
            polygon = tuple(vertices[offset:offset + count])
            ids = list(assignments[uv_offset:uv_offset + count])
            self.faces.append(polygon)
            self.corners.append(ids)
            self.charts.append(uv_shells[ids[0]])
            for prev, current in zip(polygon[-1:] + polygon[:-1], polygon):
                self.edges[_edge(prev, current)].append((face, prev, current))
                self.at_vertex[current].append(face)
            offset += count
            uv_offset += count
        triangle_counts, triangles = mesh.getTriangles()
        offset = 0
        for face, count in enumerate(triangle_counts):
            corners = {vertex: i for i, vertex in enumerate(self.faces[face])}
            for j in range(offset, offset + 3 * count, 3):
                self.triangles.append((face, tuple(corners[triangles[j + i]] for i in range(3))))
            offset += 3 * count

    def corner(self, face, vertex):
        return self.corners[face][self.faces[face].index(vertex)]

    def edge_ids(self, edge, uses):
        return [tuple(self.corner(face, vertex) for vertex in edge) for face, _, _ in uses]

    def cut_groups(self):
        groups, border = defaultdict(set), defaultdict(set)
        for edge, uses in self.edges.items():
            charts = {self.charts[face] for face, _, _ in uses}
            if len(uses) == 2 and len(charts) == 1:
                a, b = self.edge_ids(edge, uses)
                if a != b:
                    groups[self.charts[uses[0][0]]].add(edge)
            else:
                for chart in charts:
                    border[chart].update(edge)
        return groups, border

    def uvs_for_triangles(self, corners):
        return [(face, tuple(corners[face][i] for i in indices)) for face, indices in self.triangles]


def _chains(edges, border):
    graph = defaultdict(set)
    for a, b in edges:
        graph[a].add(b)
        graph[b].add(a)
    for root in sorted(border & graph.keys()):
        if len(graph[root]) != 1:
            continue
        path = [root, min(graph[root])]
        while len(graph[path[-1]]) == 2:
            path.append(next(iter(graph[path[-1]] - {path[-2]})))
        if len(graph[path[-1]]) == 1 and not border.intersection(path[1:]):
            yield path


def _sample(point, segments):
    best = (inf, 0, 0.)
    for index, (origin, delta, length_sq) in enumerate(segments):
        relative = point - origin
        fraction = max(0., min(1., (relative * delta) / length_sq))
        residual = relative - delta * fraction
        best = min(best, (residual * residual, index, fraction))
    return best


def _segments(points, edges):
    segments = []
    for a, b in edges:
        start = points[a]
        delta = points[b] - start
        length_sq = delta * delta
        if length_sq > 1e-16:
            segments.append((start, delta, length_sq))
    return segments


def _route(layout, chart, border, cuts, start, end, source, checkpoint):
    scale = median(length_sq ** .5 for _, _, length_sq in source)
    source_length = sum(length_sq ** .5 for _, _, length_sq in source)
    bounds = [(min(a[axis] for a in (start, end, *(seg[0] for seg in source))) - 3 * scale,
               max(a[axis] for a in (start, end, *(seg[0] for seg in source))) + 3 * scale)
              for axis in range(3)]

    def nearby(point):
        return all(lo <= point[i] <= hi for i, (lo, hi) in enumerate(bounds))

    existing = _segments(layout.points, cuts)
    if existing and sum(_sample(a + delta * .5, existing)[0] <= scale ** 2
                        for a, delta, _ in source) >= .5 * len(source):
        return []
    previous_cuts = {v for pair in cuts for v in pair}
    root = min(border - previous_cuts, key=lambda i: (layout.points[i].distanceTo(start), i), default=None)
    if root is None or layout.points[root].distanceTo(start) > scale:
        return []
    forbidden = (previous_cuts | border) - {root}
    graph = defaultdict(list)
    for index, ((a, b), uses) in enumerate(layout.edges.items()):
        if checkpoint is not None and index % 256 == 0:
            checkpoint()
        if not (len(uses) == 2 and all(layout.charts[f] == chart for f, _, _ in uses)):
            continue
        if a in forbidden or b in forbidden:
            continue
        first, second = layout.points[a], layout.points[b]
        center = first + (second - first) * .5
        if not nearby(center):
            continue
        error_sq = _sample(center, source)[0]
        if error_sq > (2.5 * scale) ** 2:
            continue
        length = first.distanceTo(second)
        cost = length * (.1 + error_sq / scale ** 2)
        graph[a].append((b, cost))
        graph[b].append((a, cost))
    tip = min(graph.keys() - {root}, key=lambda i: (layout.points[i].distanceTo(end), i), default=None)
    if tip is None or layout.points[tip].distanceTo(end) > scale:
        return []
    closest, previous, queue = {root: 0.}, {}, [(0., root)]
    while queue:
        cost, vertex = heappop(queue)
        if cost != closest[vertex]:
            continue
        if vertex == tip:
            break
        for neighbor, weight in graph[vertex]:
            proposed = cost + weight
            if proposed < closest.get(neighbor, inf):
                closest[neighbor] = proposed
                previous[neighbor] = vertex
                heappush(queue, (proposed, neighbor))
    if tip not in previous:
        return []
    path = [tip]
    while path[-1] != root:
        path.append(previous[path[-1]])
    path.reverse()
    routed = _segments(layout.points, zip(path, path[1:]))
    if (len(path) < 3 or sum(length_sq ** .5 for _, _, length_sq in routed) > source_length * 1.8
            or any(_sample(a + delta * .5, routed)[0] > scale ** 2 for a, delta, _ in source)):
        return []
    return path


def _source_uvs(layout, path):
    result = []
    for a, b in zip(path, path[1:]):
        side = sorted(layout.edges[_edge(a, b)], key=lambda item: item[1] != a)
        if side[0][1] != a or side[1][1] != b:
            return []
        result.append([[layout.uv[layout.corner(face, vertex)] for vertex in (a, b)]
                       for face, _, _ in side])
    return result


def _split(layout, path, segments, source_uv, coords, corners):
    cut = {_edge(a, b) for a, b in zip(path, path[1:])}
    touched = set()
    accumulated = -1.
    lengths = [size ** .5 for _, _, size in segments]
    for vertex, next_vertex in zip(path, path[1:]):
        _, segment, fraction = _sample(layout.points[vertex], segments)
        parameter = sum(lengths[:segment]) + fraction * lengths[segment]
        # A reversed sample would fold the UV outline back along itself.
        if parameter < accumulated - 1e-8:
            return set()
        accumulated = parameter
        fans = defaultdict(set)
        for face in layout.at_vertex[vertex]:
            polygon = layout.faces[face]
            index = polygon.index(vertex)
            for other in (polygon[index - 1], polygon[(index + 1) % len(polygon)]):
                edge = _edge(vertex, other)
                uses = layout.edges[edge]
                if edge in cut or len(uses) != 2:
                    continue
                a, b = layout.edge_ids(edge, uses)
                if a == b:
                    first, second = (row[0] for row in uses)
                    fans[first].add(second)
                    fans[second].add(first)
        seen = set()
        for face, a, _ in layout.edges[_edge(vertex, next_vertex)]:
            members, pending = {face}, [face]
            while pending:
                for other in fans[pending.pop()] - members:
                    members.add(other)
                    pending.append(other)
            if members & seen:
                return set()
            seen.update(members)
            first, second = source_uv[segment][a != vertex]
            index = len(coords)
            coords.append(tuple(x + fraction * (y - x) for x, y in zip(first, second)))
            for member in members:
                corners[member][layout.faces[member].index(vertex)] = index
            touched.update(members)
    return touched


def _signed(coords, triangle):
    a, b, c = (coords[i] for i in triangle)
    return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])


def _flat_margin(coords, triangle):
    a, b, c = (coords[i] for i in triangle)
    return max(sum((p - q) ** 2 for p, q in zip(a, b)),
               sum((p - q) ** 2 for p, q in zip(a, c))) * 1e-7 + 1e-16


def _defects(coords, triangles, sign):
    collapsed = folds = 0
    for triangle in triangles:
        area = _signed(coords, triangle)
        flat = abs(area) <= _flat_margin(coords, triangle)
        collapsed += flat
        folds += sign * area < 0 and not flat
    return collapsed, folds


def _orientation(coords, triangle):
    area = _signed(coords, triangle)
    if abs(area) <= _flat_margin(coords, triangle):
        return 0
    return 1 if area > 0 else -1


def _repair_collapses(layout):
    """Open numerically flat UV triangles using at most a quarter texel at 2K."""
    coords = layout.uv[:]
    limit = .25 / 2048
    triangles = layout.uvs_for_triangles(layout.corners)
    incident = defaultdict(set)
    sign_votes = Counter()
    flat = []
    for index, (face, tri) in enumerate(triangles):
        sign = _orientation(coords, tri)
        sign_votes[layout.charts[face]] += sign
        if not sign:
            flat.append(index)
        for uv in tri:
            incident[uv].add(index)

    repaired = 0
    chart_signs = {chart: (votes > 0) - (votes < 0) for chart, votes in sign_votes.items()}
    for index in flat:
        face, tri = triangles[index]
        if _orientation(coords, tri) or len(set(tri)) != 3:
            continue
        # A mirrored island can use the opposite winding. Ignore islands
        # with no reliable orientation.
        sign = chart_signs[layout.charts[face]]
        if not sign:
            continue
        best = None
        for i, uv in enumerate(tri):
            first, second = (coords[tri[(i + shift) % 3]] for shift in (1, 2))
            normal = (sign * (first[1] - second[1]), sign * (second[0] - first[0]))
            size = hypot(*normal)
            if not size:
                continue
            old = coords[uv]
            valid_orientations = []
            for neighbor in incident[uv]:
                adjacent_face, adjacent_tri = triangles[neighbor]
                winding = _orientation(coords, adjacent_tri)
                allowed = (winding,) if winding else (0, chart_signs[layout.charts[adjacent_face]])
                valid_orientations.append((adjacent_tri, allowed))
            for scale in (.005, .015, .05, .15, .5, 1.):
                proposal = tuple(array("f", (a + b * (limit * scale / size) for a, b in zip(old, normal))))
                distance = hypot(*(a - b for a, b in zip(proposal, layout.uv[uv])))
                if distance > limit or (best is not None and distance >= best[0]):
                    continue
                coords[uv] = proposal
                if (sign * _signed(coords, tri) > 10 * _flat_margin(coords, tri)
                        and all(_orientation(coords, triangle) in allowed
                                for triangle, allowed in valid_orientations)):
                    best = distance, uv, proposal
                coords[uv] = old
        if best:
            _, uv, coords_uv = best
            coords[uv] = coords_uv
            repaired += 1
    return coords, repaired


def repair_uv_collapses(mesh, name):
    """Remove small collapses while retaining UV indices and island connectivity."""
    layout = _Layout(mesh, name)
    if not layout.faces:
        return 0
    coords, repaired = _repair_collapses(layout)
    if repaired:
        mesh.setUVs(*zip(*coords), name)
    return repaired


def repair_projected_uv_splits(source_mesh, target_mesh, name, *, checkpoint=None):
    """Weld extra UV islands along coincident UVs away from source cuts."""
    _, original = source_mesh.getAssignedUVs(name)
    _, original_charts = source_mesh.getUvShellsIds(name)
    source_count = len({original_charts[uv] for uv in original})
    counts, before = target_mesh.getAssignedUVs(name)
    _, target_charts = target_mesh.getUvShellsIds(name)
    old_count = len({target_charts[uv] for uv in before})
    if source_count >= old_count:
        return 0
    source, target = _Layout(source_mesh, name), _Layout(target_mesh, name)
    if not source.faces or not target.faces:
        return 0

    seams = [edge for edge, uses in source.edges.items()
             if len(uses) == 2 and len(set(source.edge_ids(edge, uses))) > 1]
    segments = _segments(source.points, seams)
    uv_vertices = defaultdict(set)
    for corners, polygon in zip(target.corners, target.faces):
        for uv, vertex in zip(corners, polygon):
            uv_vertices[uv].add(vertex)
    parents = list(range(len(target.uv)))

    def root(index):
        while parents[index] != index:
            parents[index] = parents[parents[index]]
            index = parents[index]
        return index

    for index, (edge, uses) in enumerate(target.edges.items()):
        if checkpoint is not None and index % 256 == 0:
            checkpoint()
        if len(uses) != 2 or target.charts[uses[0][0]] == target.charts[uses[1][0]]:
            continue
        first, second = target.edge_ids(edge, uses)
        if any(target.uv[a] != target.uv[b] or uv_vertices[a] != {vertex} or uv_vertices[b] != {vertex}
               for vertex, a, b in zip(edge, first, second)):
            continue
        a, b = (target.points[i] for i in edge)
        tolerance = a.distanceTo(b) * .75
        if segments and any(_sample(point, segments)[0] <= tolerance ** 2
                            for point in (a, a + (b - a) * .5, b)):
            continue
        for left, right in zip(first, second):
            parents[root(right)] = root(left)

    after = [root(uv) for uv in before]
    if all(a == b for a, b in zip(before, after)):
        return 0
    target_mesh.assignUVs(counts, after, name)
    _, new_charts = target_mesh.getUvShellsIds(name)
    new_count = len({new_charts[uv] for uv in after})
    if source_count <= new_count < old_count:
        return old_count - new_count
    target_mesh.assignUVs(counts, before, name)
    return 0


def _untangle(coords, triangles, pinned, sign, limit):
    """Try small moves of interior UVs that improve their incident triangles."""
    neighbors = defaultdict(list)
    for triangle in triangles:
        for vertex in triangle:
            neighbors[vertex].append(triangle)
    original = coords[:]
    for _ in range(6):
        improved = False
        for triangle in triangles:
            if sign * _signed(coords, triangle) > _flat_margin(coords, triangle):
                continue
            for vertex in triangle:
                if vertex in pinned:
                    continue
                old = coords[vertex]
                incident = neighbors[vertex]
                baseline = _defects(coords, incident, sign)
                a = triangle.index(vertex)
                b, c = (coords[triangle[(a + i) % 3]] for i in (1, 2))
                normal = ((b[1] - c[1]) * sign, (c[0] - b[0]) * sign)
                denominator = sum(value * value for value in normal)
                if not denominator:
                    continue
                minimum = _flat_margin(coords, triangle)
                step = (10 * minimum - sign * _signed(coords, triangle)) / denominator
                new = tuple(array("f", (value + step * direction for value, direction in zip(old, normal))))
                if hypot(*(a - b for a, b in zip(new, original[vertex]))) > limit:
                    continue
                coords[vertex] = new
                score = _defects(coords, incident, sign)
                if score < baseline and score[0] == 0:
                    improved = True
                    break
                coords[vertex] = old
        if not improved:
            break


def repair_uv_folds(mesh, name):
    """Untangle small interior folds while retaining every UV cut and border.

    The two-texel bound at 2K applies to each UV coordinate. Trial coordinates
    use Maya float precision and retain the winding of every valid triangle.
    """
    layout = _Layout(mesh, name)
    if not layout.faces:
        return 0
    groups = defaultdict(list)
    for face, triangle in layout.uvs_for_triangles(layout.corners):
        groups[layout.charts[face]].append(triangle)
    pinned = set()
    for edge, uses in layout.edges.items():
        ids = layout.edge_ids(edge, uses)
        if len(ids) != 2 or ids[0] != ids[1]:
            pinned.update(index for pair in ids for index in pair)
    changed = layout.uv[:]
    initial_folds = remaining_folds = 0
    signs = {}
    for chart, triangles in groups.items():
        votes = sum(_orientation(layout.uv, triangle) for triangle in triangles)
        if not votes:
            continue
        sign = signs[chart] = 1 if votes > 0 else -1
        baseline = _defects(layout.uv, triangles, sign)
        initial_folds += baseline[1]
        best, best_movement, best_coords = baseline, 0., layout.uv
        if baseline[1]:
            for budget in (.5, 1., 2.):
                coords = layout.uv[:]
                _untangle(coords, triangles, pinned, sign, budget / 2048)
                score = _defects(coords, triangles, sign)
                valid_preserved = all(_orientation(coords, triangle) == sign for triangle in triangles
                                      if _orientation(layout.uv, triangle) == sign)
                movement = max(hypot(*(a - b for a, b in zip(coords[index], layout.uv[index])))
                               for index in {v for triangle in triangles for v in triangle})
                if (valid_preserved and score[0] <= baseline[0] and score[1] < baseline[1]
                        and (score, movement) < (best, best_movement)):
                    best, best_movement, best_coords = score, movement, coords
        remaining_folds += best[1]
        if best_coords is not layout.uv:
            for triangle in triangles:
                for index in triangle:
                    changed[index] = best_coords[index]
    if remaining_folds >= initial_folds:
        return 0

    accepted = False
    try:
        mesh.setUVs(*zip(*changed), name)
        actual = list(zip(*mesh.getUVs(name)))
        # Recheck the assigned values so float rounding cannot conceal a fold.
        accepted = (all(actual[index] == layout.uv[index] for index in pinned)
                    and all(hypot(*(a - b for a, b in zip(old, new))) <= 2 / 2048
                            for old, new in zip(layout.uv, actual))
                    and all(_defects(actual, triangles, signs[chart])
                            == _defects(changed, triangles, signs[chart])
                            for chart, triangles in groups.items() if chart in signs))
        return initial_folds - remaining_folds if accepted else 0
    finally:
        if not accepted:
            mesh.setUVs(*zip(*layout.uv), name)


def _chart_reference(source, chart):
    data = om.MFnMeshData().create()
    reference = om.MFnMesh()
    entries = [(face, indices) for face, indices in source.triangles if source.charts[face] == chart]
    triangle_vertices = [source.faces[face][i] for face, indices in entries for i in indices]
    remap = {i: index for index, i in enumerate(sorted(set(triangle_vertices)))}
    reference.create([source.points[i] for i in remap], [3] * len(entries),
                     [remap[i] for i in triangle_vertices], parent=data)
    coords = [source.uv[source.corners[face][i]] for face, indices in entries for i in indices]
    reference.setUVs(*zip(*coords))
    reference.assignUVs([3] * len(entries), list(range(len(coords))))
    return data, reference


def _texture_error(reference, target, triangles, coords, checkpoint):
    errors = []
    for index, (face, indices, uv_ids) in enumerate(triangles):
        if checkpoint is not None and index % 32 == 0:
            checkpoint()
        positions = [target.points[target.faces[face][i]] for i in indices]
        for weights in ((.23, .30, .47), (.47, .23, .30), (.30, .47, .23)):
            point = positions[0] + sum(((positions[i] - positions[0]) * weights[i]
                                       for i in (1, 2)), om.MVector())
            u, v, _ = reference.getUVAtPoint(point, om.MSpace.kObject)
            du = sum(coords[j][0] * value for j, value in zip(uv_ids, weights)) - u
            dv = sum(coords[j][1] * value for j, value in zip(uv_ids, weights)) - v
            errors.append(hypot(du, dv))
    errors.sort()
    return sum(errors) / len(errors), errors[int(.95 * (len(errors) - 1))], errors[-1]


def _candidate(source, source_chart, target, chart, path, segments, sides, references, checkpoint):
    coords = target.uv[:]
    corners = [row[:] for row in target.corners]
    touched = _split(target, path, segments, sides, coords, corners)
    if not touched:
        return None
    # Maya stores UVs as float32. Validate the same coordinates it will use.
    for i in range(len(target.uv), len(coords)):
        coords[i] = tuple(array("f", coords[i]))
    old_triangles = [tri for face, tri in target.uvs_for_triangles(target.corners)
                     if target.charts[face] == chart]
    sign = 1 if sum(1 if _signed(target.uv, tri) > 0 else -1 for tri in old_triangles) >= 0 else -1
    mapped = target.uvs_for_triangles(corners)
    chart_triangles = [tri for face, tri in mapped if target.charts[face] == chart]
    sides_count = Counter(_edge(a, b) for tri in chart_triangles for a, b in zip(tri, tri[1:] + tri[:1]))
    pins = {vertex for edge, count in sides_count.items() if count == 1 for vertex in edge}
    cut_neighbors = {uv for face, ids in mapped if face in touched for uv in ids}
    pins.update(uv for face, ids in mapped if target.charts[face] != chart for uv in ids)
    pins.update(set(i for triangle in chart_triangles for i in triangle) - cut_neighbors)
    _untangle(coords, chart_triangles, pins, sign, 12 / 2048)
    before, after = _defects(target.uv, old_triangles, sign), _defects(coords, chart_triangles, sign)
    if after[0] > before[0] or after[1] > before[1]:
        return None
    if any(_orientation(target.uv, old) == sign and _orientation(coords, new) != sign
           for old, new in zip(old_triangles, chart_triangles)):
        return None
    changed_uv = {index for index, xy in enumerate(target.uv) if coords[index] != xy}
    selection = [i for i, (face, ids) in enumerate(mapped) if face in touched or changed_uv.intersection(ids)]
    original = [(target.triangles[i][0], target.triangles[i][1],
                 tuple(target.corners[target.triangles[i][0]][corner] for corner in target.triangles[i][1]))
                for i in selection]
    rebuilt = [(mapped[i][0], target.triangles[i][1], mapped[i][1]) for i in selection]
    if source_chart not in references:
        references[source_chart] = _chart_reference(source, source_chart)
    _, reference = references[source_chart]
    prior = _texture_error(reference, target, original, target.uv, checkpoint)
    proposed = _texture_error(reference, target, rebuilt, coords, checkpoint)
    if proposed[0] >= prior[0] or proposed[1] >= prior[1] or proposed[2] > prior[2]:
        return None
    return coords, corners


def restore_uv_cuts(source_mesh, target_mesh, name, *, checkpoint=None):
    """Repair supported lost UV cuts in one mapped set and return the count kept."""
    source = _Layout(source_mesh, name)
    if not source.faces:
        return 0
    source_cuts, source_borders = source.cut_groups()
    paths = [(chart, path) for chart, edges in source_cuts.items()
             for path in _chains(edges, source_borders[chart]) if len(path) >= 3]
    if not paths:
        return 0
    target = _Layout(target_mesh, name)
    if not target.faces:
        return 0
    target_cuts, borders = target.cut_groups()
    count = 0
    references = {}
    for source_chart, path in paths:
        if checkpoint is not None:
            checkpoint()
        original_edges = list(zip(path, path[1:]))
        source_segments = _segments(source.points, original_edges)
        if len(source_segments) != len(original_edges):
            continue
        sides = _source_uvs(source, path)
        if not sides:
            continue
        votes = Counter()
        for index in range(0, len(original_edges), max(1, len(original_edges) // 12)):
            for face, _, _ in source.edges[_edge(*original_edges[index])]:
                points = [source.points[i] for i in source.faces[face]]
                center = points[0] + sum((p - points[0] for p in points[1:]), om.MVector()) / len(points)
                _, nearest = target_mesh.getClosestPoint(center, om.MSpace.kWorld)
                votes[target.charts[nearest]] += 1
        chart, votes_for_chart = votes.most_common(1)[0]
        if votes_for_chart * 5 < sum(votes.values()) * 4:
            continue
        routed = _route(target, chart, borders[chart], target_cuts[chart], source.points[path[0]],
                        source.points[path[-1]], source_segments, checkpoint)
        if not routed:
            continue
        trial = _candidate(source, source_chart, target, chart, routed, source_segments, sides,
                           references, checkpoint)
        if trial:
            target.uv, target.corners = trial
            # Route later cuts against the updated layout so they cannot overwrite a restored seam.
            target_cuts, borders = target.cut_groups()
            count += 1
    if count:
        old = target_mesh.getUVs(name)
        old_counts, old_indices = target_mesh.getAssignedUVs(name)
        try:
            target_mesh.setUVs(*zip(*target.uv), name)
            target_mesh.assignUVs(old_counts, [i for face in target.corners for i in face], name)
        except RuntimeError:
            target_mesh.clearUVs(name)
            target_mesh.setUVs(*old, name)
            target_mesh.assignUVs(old_counts, old_indices, name)
            raise
    return count
