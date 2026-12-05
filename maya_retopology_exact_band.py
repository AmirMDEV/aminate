"""Exact indexed scalar bands on native triangles, with local loop certificates."""

from collections import Counter, defaultdict
from dataclasses import dataclass
from math import fsum, isfinite

from aminate_bend_mesh import _CORNERS, _edge


def _incidence(triangles):
    edges = defaultdict(list)
    for face, triangle in enumerate(triangles):
        for a, b in zip(triangle, triangle[1:] + triangle[:1]):
            edges[_edge(a, b)].append(face)
    return edges


def _level_cycles(triangles, incidence, field, level, checkpoint):
    """Trace complete level contours without crossing open or nonmanifold edges."""
    graph = defaultdict(list)
    for face, triangle in enumerate(triangles):
        if checkpoint and face and face % 2048 == 0:
            checkpoint("Tracing closed feature contours…")
        scalars = [field[v] for v in triangle]
        if not min(scalars) < level < max(scalars) or level in scalars:
            continue
        a, b = [_edge(a, b) for a, b in zip(triangle, triangle[1:] + triangle[:1])
                if (field[a] < level) != (field[b] < level)]
        graph[a].append((b, face))
        graph[b].append((a, face))
    seen = set()
    for start in graph:
        if start in seen:
            continue
        component, pending = {start}, [start]
        while pending:
            edge = pending.pop()
            for other, _ in graph[edge]:
                if other not in component:
                    component.add(other)
                    pending.append(other)
        seen.update(component)
        if len(component) < 3 or any(len(graph[e]) != 2 or len(incidence[e]) != 2 for e in component):
            continue
        ordered = []
        edge, previous = start, None
        while True:
            other, face = next((other, face) for other, face in graph[edge] if other != previous)
            ordered.append((edge, other, face))
            if other == start:
                break
            previous, edge = edge, other
        if len(ordered) == len(component):
            yield ordered


def _clipped_cells(triangle, cuts, samples, cut_vertices):
    """Split the original triangle along chords between indexed rim samples."""
    sides = defaultdict(list)
    for loop, first, second in cuts:
        for edge in (first, second):
            sides[edge].append((samples[loop, edge], cut_vertices[loop, edge]))
    rim = []
    for i, a in enumerate(triangle):
        j = (i + 1) % 3
        b = triangle[j]
        rim.append((a, _CORNERS[i]))
        for t, vertex in sorted(sides.get(_edge(a, b), ()), reverse=a > b):
            weights = tuple((1. - t) if v == min(a, b) else t if v == max(a, b) else 0. for v in triangle)
            rim.append((vertex, weights))
    cells = [rim]
    for loop, first, second in cuts:
        a, b = cut_vertices[loop, first], cut_vertices[loop, second]
        for i, cell in enumerate(cells):
            indices = {vertex: j for j, (vertex, _) in enumerate(cell)}
            if a in indices and b in indices:
                break
        else:
            raise ValueError("Feature contours must split a source triangle without crossing.")
        start, end = sorted((indices[a], indices[b]))
        cells[i:i + 1] = [cell[start:end + 1], cell[end:] + cell[:start + 1]]
    return cells


def _sample_points(points, samples):
    return {(loop, (a, b)): tuple((1. - t) * x + t * y for x, y in zip(points[a], points[b]))
            for (loop, (a, b)), t in samples.items()}


def _cell_geometry(cell, points, source):
    centre = tuple(fsum(axis) / len(cell) for axis in zip(*(weights for _, weights in cell)))
    position = tuple(fsum(w * x for w, x in zip(centre, axis)) for axis in zip(*source))
    positions = [points[v] for v, _ in cell]
    midpoints = [tuple((x + y) / 2. for x, y in zip(a, b))
                 for a, b in zip(positions, positions[1:] + positions[:1])]
    return centre, position, positions, midpoints


def refine_clipped_triangle_cells(points, triangles, cuts, samples, loops, new_points, quads, weights,
                                  midpoints, checkpoint):
    """Replace the selected cells, sharing indexed midpoints with the existing refinement."""
    quads = [quad for quad, (face, _) in zip(quads, weights) if face not in cuts]
    weights = [(face, corners) for face, corners in weights if face not in cuts]

    def append_point(position):
        vertex = len(new_points)
        new_points.append(position)
        return vertex

    cut_vertices = {key: append_point(position) for key, position in _sample_points(points, samples).items()}
    for i, (face, chords) in enumerate(cuts.items()):
        if checkpoint and i % 128 == 0:
            checkpoint("Building exact feature-loop quads inside the source triangles…")
        triangle = triangles[face]
        source = [points[v] for v in triangle]
        for cell in _clipped_cells(triangle, chords, samples, cut_vertices):
            centre, position, _, midpoints_at_cell = _cell_geometry(cell, new_points, source)
            centre_vertex = append_point(position)
            mids = []
            for (a, aw), (b, bw), position in zip(cell, cell[1:] + cell[:1], midpoints_at_cell):
                edge = _edge(a, b)
                if edge not in midpoints:
                    midpoints[edge] = append_point(position)
                mids.append((midpoints[edge], tuple((x + y) / 2. for x, y in zip(aw, bw))))
            for j, (vertex, corner) in enumerate(cell):
                following, after = mids[j]
                previous, before = mids[j - 1]
                quads.append((vertex, following, centre_vertex, previous))
                weights.append((face, (corner, after, centre, before)))
    output_loops = []
    for loop, cycle in enumerate(loops):
        ring = []
        for first, second, _ in cycle:
            a, b = cut_vertices[loop, first], cut_vertices[loop, second]
            ring.extend((a, midpoints[_edge(a, b)]))
        output_loops.append(tuple(ring))
    return new_points, quads, weights, output_loops


def _verify_feature_loops(polygons, loops, checkpoint):
    """Each reported ring must continue across opposite edges at every vertex."""
    ring_vertices = {v for loop in loops for v in loop}
    if any(len(loop) < 3 for loop in loops) or len(ring_vertices) != sum(map(len, loops)):
        raise ValueError("The assembled feature contours share an indexed vertex.")
    wedges = defaultdict(list)
    for i, face in enumerate(polygons):
        if checkpoint and i and i % 2048 == 0:
            checkpoint("Checking opposite-edge continuation through the feature loops…")
        for i, vertex in enumerate(face):
            if vertex in ring_vertices:
                if len(face) != 4:
                    raise ValueError("A triangle is incident to an operating edge loop.")
                wedges[vertex].append((face[i - 1], face[(i + 1) % 4]))
    for loop in loops:
        for i, vertex in enumerate(loop):
            before, after = loop[i - 1], loop[(i + 1) % len(loop)]
            pairs = wedges[vertex]
            neighbours = [v for pair in pairs for v in pair]
            if (len(pairs) != 4 or len(set(neighbours)) != 4
                    or len({_edge(a, b) for a, b in pairs}) != 4
                    or any(neighbours.count(v) != 2 for v in set(neighbours))
                    or before not in neighbours or after not in neighbours
                    or any(before in pair and after in pair for pair in pairs)):
                raise ValueError("The assembled feature contour is not an opposite-edge loop.")


@dataclass
class ExactTriangleBand:
    """A regional result. Unedited triangles retain their original indices."""

    points: list
    polygons: list
    origins: list
    vertex_rows: dict
    loops: list
    cut_faces: set
    transition_faces: set
    source_edges: dict
    quality: dict

    def native(self):
        """Return the certified offline diagonal split and corresponding original faces."""
        triangles, owners = [], []
        for face, (owner, _) in zip(self.polygons, self.origins, strict=True):
            for index in range(1, len(face) - 1):
                triangles.append((face[0], face[index], face[index + 1]))
                owners.append(owner)
        return triangles, owners


def trace_band(triangles, field, levels, expected_edges, checkpoint=None):
    """Select complete indexed cycles on the explicitly identified sheet."""
    if (len(levels) < 3 or tuple(sorted(set(levels))) != tuple(levels)
            or not all(map(isfinite, (*levels, *field)))):
        raise ValueError("The band needs strictly ordered finite scalar levels.")
    incidence = _incidence(triangles)
    result = []
    for level, ring in zip(levels, expected_edges, strict=True):
        expected = frozenset(tuple(sorted(edge)) for edge in ring)
        matches = [cycle for cycle in _level_cycles(triangles, incidence, field, level, checkpoint)
                   if {a for a, _, _ in cycle} == expected]
        if len(matches) != 1:
            raise ValueError(f"Level {level} has no unique indexed cycle on the requested sheet.")
        result.append(matches[0])
    return result


def _fill_between(triangles, incidence, field, levels, cut_faces, allowed_faces):
    """Include source triangles between the support levels within the observed annulus."""
    lower, upper = levels[0], levels[-1]
    pending = sorted(cut_faces)
    visited = set(cut_faces)
    for owner in pending:
        polygon = triangles[owner]
        for a, b in zip(polygon, polygon[1:] + polygon[:1]):
            values = sorted((field[a], field[b]))
            if values[-1] <= lower or values[0] >= upper:
                continue
            edge_faces = incidence[_edge(a, b)]
            if len(edge_faces) != 2:
                continue
            for other in edge_faces:
                if other in allowed_faces and other not in visited:
                    visited.add(other)
                    pending.append(other)
    return visited


def _indexed_cuts(triangles, incidence, field, levels, cycles, required_count):
    if (len(levels) != required_count or len(cycles) != required_count
            or tuple(sorted(set(levels))) != tuple(levels) or not all(map(isfinite, (*levels, *field)))):
        raise ValueError(f"The exact band requires {required_count} ordered finite levels and indexed cycles.")
    cuts, samples, slots = defaultdict(list), {}, defaultdict(list)
    for row, (level, cycle) in enumerate(zip(levels, cycles, strict=True)):
        if len(cycle) < 3 or len({owner for _, _, owner in cycle}) != len(cycle):
            raise ValueError("An exact band contour must use distinct native triangles.")
        for index, (edge, other, owner) in enumerate(cycle):
            previous_edge, ends_at, previous_owner = cycle[index - 1]
            if (ends_at != edge or edge == other or not edge[0] < edge[1]
                    or not 0 <= owner < len(triangles)
                    or set(incidence.get(edge, ())) != {owner, previous_owner}
                    or len(incidence.get(edge, ())) != 2):
                raise ValueError("An exact band contour must stay on one closed indexed sheet.")
            cuts[owner].append((row, edge, other))
            a, b = edge
            if (field[a] < level) == (field[b] < level):
                raise ValueError("A selected edge does not cross the requested scalar level.")
            t = (level - field[a]) / (field[b] - field[a])
            if not 0. < t < 1. or t in slots[edge]:
                raise ValueError("A cut is coincident with an existing indexed sample.")
            samples[row, edge] = t
            slots[edge].append(t)
    return cuts, samples, slots


def _sourced_rows(original, polygons, origins):
    vertex_rows = {}
    for polygon, (owner, barycentric) in zip(polygons, origins, strict=True):
        for vertex, weights in zip(polygon, barycentric, strict=True):
            row = tuple(sorted((v, w) for v, w in zip(original[owner], weights, strict=True) if w))
            previous = vertex_rows.setdefault(vertex, row)
            if tuple(v for v, _ in previous) != tuple(v for v, _ in row) or any(
                    abs(a - b) > 2e-15 for (_, a), (_, b) in zip(previous, row)):
                raise ValueError("An indexed weld has different owner-side source sample weights.")
    return vertex_rows


def _checked_source(points, triangles, field):
    if (len(field) != len(points)
            or any(len(point) != 3 or not all(map(isfinite, point)) for point in points)):
        raise ValueError("An exact band needs one finite source scalar and position per indexed vertex.")
    original = tuple(map(tuple, triangles))
    if any(len(row) != 3 or len(set(row)) != 3 or min(row) < 0 or max(row) >= len(points) for row in original):
        raise ValueError("An exact band requires a native triangle source.")
    return original


def _winding_edges(polygons):
    edges = defaultdict(Counter)
    for face in polygons:
        for a, b in zip(face, face[1:] + face[:1]):
            edges[_edge(a, b)][a < b] += 1
    return edges


def _certify_band(original, output_points, polygons, origins, loops, cut_faces, transition_faces, checkpoint):
    """Check native barycentric covers, inherited welding, and actual closed loops."""
    _verify_feature_loops(polygons, loops, checkpoint)
    rows = _sourced_rows(original, polygons, origins)
    samples = defaultdict(list)
    for index, row in rows.items():
        if len(row) == 2:
            (a, _), (b, t) = row
            samples[a, b].append((t, index))
    source_edge_children = {}
    for edge in _incidence(original):
        a, b = edge
        chain = (a, *(vertex for _, vertex in sorted(samples[edge])), b)
        source_edge_children[edge] = tuple(zip(chain, chain[1:]))

    covers, areas = defaultdict(list), defaultdict(list)
    for index, (face, (owner, barycentric)) in enumerate(zip(polygons, origins, strict=True)):
        if checkpoint and index % 512 == 0:
            checkpoint("Certifying exact native triangle covers and band welding…")
        if len(face) not in (3, 4) or len(set(face)) != len(face) or any(
                min(weights) < 0. or abs(fsum(weights) - 1.) > 2e-15 for weights in barycentric):
            raise ValueError("A clipped cell escapes its original native triangle.")
        for i in range(1, len(face) - 1):
            a, b, c = barycentric[0], barycentric[i], barycentric[i + 1]
            area = (b[1] - a[1]) * (c[2] - a[2]) - (b[2] - a[2]) * (c[1] - a[1])
            if area <= 0.:
                raise ValueError("A clipped native triangle collapsed or reversed.")
            areas[owner].append(area)
            covers[owner].append((face[0], face[i], face[i + 1]))
    if set(covers) != set(range(len(original))):
        raise ValueError("An original native triangle lost all coverage.")
    area_error = max(abs(fsum(values) - 1.) for values in areas.values())
    if area_error > 2e-14:
        raise ValueError("A clipped cell partition changed the source triangle area.")

    original_edges, result_edges = _winding_edges(original), _winding_edges(polygons)
    inherited = {}
    for edge, chain in source_edge_children.items():
        for a, b in chain:
            child = _edge(a, b)
            counts = result_edges[child]
            oriented = Counter({True: counts[a < b], False: counts[a > b]})
            if oriented != original_edges[edge]:
                raise ValueError("A split edge changed original indexed winding or incidence.")
            inherited[child] = edge
    manifold = Counter({True: 1, False: 1})
    if any(counts != manifold for edge, counts in result_edges.items() if edge not in inherited):
        raise ValueError("A new interior edge has inconsistent indexed winding.")
    for owner, partition in covers.items():
        triangle = original[owner]
        expected = {_edge(*child) for a, b in zip(triangle, triangle[1:] + triangle[:1])
                    for child in source_edge_children[_edge(a, b)]}
        actual = _winding_edges(partition)
        if ({edge for edge, counts in actual.items() if sum(counts.values()) == 1} != expected
                or any(sum(counts.values()) != 1 and counts != manifold for counts in actual.values())):
            raise ValueError("A native triangle's piecewise cover has unmatched indexed edges.")
    quality = dict(local_feature_loop_count=len(loops), local_feature_loop_edges=tuple(map(len, loops)),
                   native_partition_max_area_error=area_error,
                   native_partition_smallest_triangle=min(min(group) for group in areas.values()),
                   closed_opposite_edge_cycles_certified=True)
    return ExactTriangleBand(output_points, polygons, origins, rows, loops, cut_faces, transition_faces,
                             inherited, quality)


def build_parallel_exact_band(points, triangles, field, levels, cycles, *, checkpoint=None):
    """Retain native convex cells as quads where all five contours traverse matching edges."""
    original = _checked_source(points, triangles, field)
    cuts, samples, _ = _indexed_cuts(original, _incidence(original), field, levels, cycles, 5)
    layouts = [{owner: frozenset((a, b)) for a, b, owner in cycle} for cycle in cycles]
    if any(layout != layouts[0] for layout in layouts[1:]):
        raise ValueError("The levels cross different indexed source edges and require transitions.")
    cut_vertices = {}
    result_points = list(map(tuple, points))
    for key, position in _sample_points(points, samples).items():
        cut_vertices[key] = len(result_points)
        result_points.append(position)
    result_faces, origins = [], []
    for owner, triangle in enumerate(original):
        cells = _clipped_cells(triangle, cuts.get(owner, ()), samples, cut_vertices)
        if len(cells) not in (1, len(levels) + 1):
            raise ValueError("The exact cut did not preserve the requested native intervals.")
        for cell in cells:
            vertices, rows = zip(*cell)
            if len(vertices) not in (3, 4):
                raise ValueError("The cut cell needs a nonparallel transition.")
            result_faces.append(vertices)
            origins.append((owner, rows))
    loops = [tuple(cut_vertices[index, a] for a, _, _ in cycles[index]) for index in range(1, 4)]
    return _certify_band(original, result_points, result_faces, origins, loops, set(cuts), set(), checkpoint)


def build_exact_band(points, triangles, field, levels, cycles, allowed_faces, *, checkpoint=None):
    """Cut actual chords, then weld the result to the unsplit source exterior."""
    original = _checked_source(points, triangles, field)
    incidence = _incidence(original)
    cuts, samples, slots = _indexed_cuts(original, incidence, field, levels, cycles, 3)
    cut_faces = set(cuts)
    allowed_faces = set(allowed_faces)
    if not cut_faces <= allowed_faces:
        raise ValueError("The selected contours escaped the supplied source region.")
    region = _fill_between(original, incidence, field, levels, cut_faces, allowed_faces)
    for owner in sorted(region - cut_faces):
        cuts[owner] = []
    output_points, midpoints = list(map(tuple, points)), {}
    output_points, quads, origins, loops = refine_clipped_triangle_cells(
        points, original, cuts, samples, cycles, output_points, [], [], midpoints, checkpoint)

    def add_face(polygon, owner, weights):
        quads.append(tuple(polygon))
        origins.append((owner, tuple(weights)))

    transition_faces = set()
    for owner, polygon in enumerate(original):
        if owner in region:
            continue
        rim = []
        for index, a in enumerate(polygon):
            following = (index + 1) % 3
            b = polygon[following]
            rim.append((a, _CORNERS[index]))
            key = _edge(a, b)
            if key in slots:
                raise ValueError("A level set reached an original edge without a paired owner.")
            if key in midpoints:
                weights = tuple((x + y) * .5 for x, y in zip(_CORNERS[index], _CORNERS[following]))
                rim.append((midpoints[key], weights))
        if len(rim) == 3:
            add_face(polygon, owner, _CORNERS)
            continue
        transition_faces.add(owner)
        # A transition with an odd boundary cannot be filled by quads alone.
        # Leave a one-ring triangle fan so the exterior stays exactly indexed.
        if len(rim) % 2:
            centre = len(output_points)
            centre_weights = (1. / 3.,) * 3
            output_points.append(tuple(fsum(points[v][axis] for v in polygon) / 3. for axis in range(3)))
            for (a, aw), (b, bw) in zip(rim, rim[1:] + rim[:1]):
                add_face((a, b, centre), owner, (aw, bw, centre_weights))
        else:
            # Four or six corners are enough for a small exact transition. A
            # triangle fan with collinear split edges is avoided in both cases.
            from maya_retopology_chart_lattice import _polar_cell

            if len(rim) == 4:
                extra, = [(v, row) for v, row in rim if v not in polygon]
                edge = tuple(sorted(v for v, w in zip(polygon, extra[1]) if w))
                (a, b, c), outer, inset = _polar_cell(polygon, edge)
                boundary = (a, extra[0], b, c)
                interior = []
                for row in inset:
                    interior.append(len(output_points))
                    output_points.append(tuple(fsum(w * points[v][axis] for v, w in zip(polygon, row))
                                               for axis in range(3)))
                for i in range(4):
                    j = (i + 1) % 4
                    add_face((boundary[i], boundary[j], interior[j], interior[i]), owner,
                             (outer[i], outer[j], inset[j], inset[i]))
                add_face(interior, owner, inset)
            else:
                centre = len(output_points)
                centre_weights = (1. / 3.,) * 3
                output_points.append(tuple(fsum(points[v][axis] for v in polygon) / 3. for axis in range(3)))
                for j in range(0, 6, 2):
                    (a, aw), (b, bw), (c, cw) = (rim[j], rim[(j + 1) % 6], rim[j - 1])
                    add_face((a, b, centre, c), owner, (aw, bw, centre_weights, cw))
    return _certify_band(original, output_points, quads, origins, loops, cut_faces, transition_faces, checkpoint)
