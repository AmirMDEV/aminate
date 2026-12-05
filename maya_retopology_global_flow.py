"""Create fresh global quad connectivity on a disposable, sheet-constrained mesh."""

from collections import Counter, defaultdict
from bisect import bisect_right
from dataclasses import dataclass, field
from math import dist, fsum, inf, isfinite
from statistics import median

from aminate_bend_mesh import _cross, _dot, _edge, _subtract, quad_is_distorted, refine, repair_triangles
from maya_retopology_global import flow_tolerances, shape_limits_world


MINIMUM_FRESH_SOURCE_FRACTION = .8


@dataclass(frozen=True)
class GlobalQuadGeometry:
    mesh: object
    source_faces_by_result_face: tuple
    quality: dict
    automatic_feature_fields: tuple = ()
    native_by_face: tuple = ()
    exact_corner_sources: dict = field(default_factory=dict)


class _RimResolution(ValueError):
    """An opening requires more vertices than the native quad result supplied."""

    def __init__(self, required, available):
        self.required = required
        super().__init__(f"Opening needs {required} corner anchors, but the mesh has {available} rim vertices.")


def _face_edges(face):
    return tuple(_edge(a, b) for a, b in zip(face, face[1:] + face[:1]))


def _edge_faces(faces):
    incidence = defaultdict(list)
    for i, face in enumerate(faces):
        for edge in _face_edges(face):
            incidence[edge].append(i)
    return incidence


def connected_sheets(faces):
    """Walk indexed faces across manifold edges, keeping touching sheets separate."""
    incidence = _edge_faces(faces)
    if any(len(face_ids) > 2 for face_ids in incidence.values()):
        raise ValueError("Separate non-manifold source edges before global retopology.")
    neighbours = [[] for face in faces]
    for linked in incidence.values():
        if len(linked) == 2:
            a, b = linked
            neighbours[a].append(b)
            neighbours[b].append(a)
    visited = set()
    for seed in range(len(faces)):
        if seed in visited:
            continue
        sheet = {seed}
        pending = [seed]
        while pending:
            for other in neighbours[pending.pop()]:
                if other not in sheet:
                    sheet.add(other)
                    pending.append(other)
        visited.update(sheet)
        yield tuple(sorted(sheet))


def _sheet_areas(points, triangles, sheets):
    areas = [fsum(_face_area(points, triangles[face]) for face in faces) for faces in sheets]
    total = fsum(areas)
    if not isfinite(total) or total <= 0. or any(area <= 0. for area in areas):
        raise ValueError("Global retopology needs finite, positive-area source sheets.")
    return areas


def _face_area(points, face):
    """Piecewise planar area estimate using a fan from the first corner."""
    origin = points[face[0]]
    spokes = [_subtract(points[v], origin) for v in face[1:]]
    normals = (_cross(a, b) for a, b in zip(spokes, spokes[1:]))
    return 0.5 * fsum(_dot(normal, normal) ** 0.5 for normal in normals)


def _sheet_budgets(areas, face_counts, target):
    minimum = 4
    target = max(target, minimum * len(areas))
    available = target - minimum * len(areas)
    area_total, face_total = fsum(areas), sum(face_counts)
    # Source complexity protects detailed shapes, while area still allocates
    # enough geometry to sparsely triangulated sheets that cover a large region.
    shares = [available * (0.75 * faces / face_total + 0.25 * area / area_total)
              for area, faces in zip(areas, face_counts)]
    budgets = [minimum + int(share) for share in shares]
    order = sorted(range(len(shares)), key=lambda i: (int(shares[i]) - shares[i], i))
    for i in order[:target - sum(budgets)]:
        budgets[i] += 1
    return budgets


def _smooth_continuation(points, a, v, b):
    incoming = _subtract(points[v], points[a])
    outgoing = _subtract(points[b], points[v])
    alignment = _dot(incoming, outgoing)
    return alignment > 0. and 2 * alignment ** 2 >= _dot(incoming, incoming) * _dot(outgoing, outgoing)


def audit_global_rows(points, faces, *, checkpoint=None):
    """Measure continuous opposite-edge rows and area covered in both directions."""
    incidence = _edge_faces(faces)
    wedges = defaultdict(set)
    for face in faces:
        if len(face) != 4 or len(set(face)) != 4:
            raise ValueError("Global flow measurement requires valid quads.")
        for i, vertex in enumerate(face):
            wedges[vertex].add(_edge(face[i - 1], face[(i + 1) % 4]))
    continuation = defaultdict(set)
    for index, (vertex, pairs) in enumerate(wedges.items()):
        if checkpoint and index and index % 2048 == 0:
            checkpoint("Tracing quad rows across the rebuilt surface…")
        neighbours = Counter(v for pair in pairs for v in pair)
        if len(neighbours) != 4 or set(neighbours.values()) != {2}:
            continue
        edges = {_edge(vertex, a) for a in neighbours}
        if any(len(incidence[edge]) != 2 for edge in edges):
            continue
        for a in neighbours:
            across = {v for pair in pairs if a in pair for v in pair}
            b, = neighbours.keys() - across
            if a < b and _smooth_continuation(points, a, vertex, b):
                first, second = _edge(a, vertex), _edge(b, vertex)
                continuation[first].add(second)
                continuation[second].add(first)
    traversed, long_edges, closed = set(), set(), 0
    max_length = 0
    for start in continuation:
        if start in traversed:
            continue
        component, stack = {start}, [start]
        while stack:
            for other in continuation[stack.pop()]:
                if other not in component:
                    component.add(other)
                    stack.append(other)
        traversed.update(component)
        length = len(component)
        max_length = max(length, max_length)
        if length >= 5:
            long_edges.update(component)
        if (length >= 3 and all(len(continuation[edge]) == 2 for edge in component)
                and len({v for edge in component for v in edge}) == length):
            closed += 1
    one, both = 0, 0
    total_area = row_area = two_direction_area = 0.
    for face in faces:
        a, b, c, d = _face_edges(face)
        first = a in long_edges or c in long_edges
        second = b in long_edges or d in long_edges
        one += first or second
        both += first and second
        area = _face_area(points, face)
        total_area += area
        row_area += area * (first or second)
        two_direction_area += area * (first and second)
    return dict(global_row_faces=one, global_two_direction_row_faces=both,
                global_longest_row_edges=max_length, global_closed_regular_rows=closed,
                global_row_area_fraction=row_area / total_area if total_area else 0.,
                global_two_direction_row_area_fraction=two_direction_area / total_area if total_area else 0.,
                global_quad_faces=len(faces))


def measure_feature_row_regions(points, faces, loops, *, incidence=None):
    """Measure each closed row and the actual quads immediately beside it."""
    incidence = _edge_faces(faces) if incidence is None else incidence
    distortion = {}
    regions = []
    for loop in loops:
        edges = _face_edges(loop)
        incident = set().union(*(set(incidence[edge]) for edge in edges))
        for face in incident - distortion.keys():
            distortion[face] = quad_is_distorted([points[vertex] for vertex in faces[face]])
        regions.append(dict(row_edges=len(edges), two_sided_edges=sum(len(incidence[edge]) == 2 for edge in edges),
                            perimeter_world=fsum(dist(points[a], points[b]) for a, b in edges),
                            incident_quads=len(incident),
                            distorted_incident_quads=sum(distortion[face] for face in incident)))
    return tuple(regions)


def _geometry(mesh, om):
    counts, indices = mesh.getVertices()
    vertices = iter(indices)
    return ([tuple(point)[:3] for point in mesh.getPoints(om.MSpace.kWorld)],
            [tuple(next(vertices) for _ in range(count)) for count in counts])


def _create_geometry(name, points, faces, om, cmds):
    transform = cmds.createNode("transform", name=name)
    try:
        selection = om.MSelectionList()
        selection.add(transform)
        created = om.MFnMesh().create([om.MPoint(point) for point in points], [len(face) for face in faces],
                                      [v for face in faces for v in face], parent=selection.getDependNode(0))
        return transform, om.MFnMesh(om.MDagPath.getAPathTo(created))
    except Exception:
        cmds.delete(transform)
        raise


def _tag_edges(mesh, keys, cmds):
    if not keys:
        return ""
    edges = [f"e[{i}]" for i in range(mesh.numEdges) if _edge(*mesh.getEdgeVertices(i)) in keys]
    if len(edges) != len(keys):
        raise ValueError("Could not bind every original feature edge on the scratch sheet.")
    name = "aminateGlobalFeatures"
    tags = mesh.fullPathName() + ".componentTags"
    index = max(cmds.getAttr(tags, multiIndices=True) or [-1]) + 1
    tag = f"{tags}[{index}]"
    cmds.setAttr(tag + ".componentTagName", name, type="string")
    cmds.setAttr(tag + ".componentTagContents", len(edges), *edges, type="componentList")
    return name


def _euler(faces):
    return len({v for face in faces for v in face}) - len(_edge_faces(faces)) + len(faces)


def _diagonal_conflicts(faces, triangles):
    """Check that one polygon owns each of its non-boundary native edges."""
    polygons = _edge_faces(faces)
    diagonals = defaultdict(set)
    for i, face in enumerate(faces):
        border = set(_face_edges(face))
        first, second = next(triangles), next(triangles)
        for diagonal in set(_face_edges(first) + _face_edges(second)) - border:
            diagonals[diagonal].add(i)
    return {i: edge for edge, owners in diagonals.items() if edge in polygons or len(owners) > 1
            for i in owners}


def _mesh_native_triangles(mesh, faces):
    counts, indices = mesh.getTriangles()
    if len(counts) != len(faces) or any(count != 2 for count in counts):
        raise ValueError("Maya could not triangulate every regenerated quad into exactly two native faces.")
    indices = iter(indices)
    return tuple(zip(indices, indices, indices))


def _native_diagonal_conflicts(mesh, faces):
    return _diagonal_conflicts(faces, iter(_mesh_native_triangles(mesh, faces)))


def _inset_quads(points, faces, conflicts):
    """Retessellate faulty quads without moving or splitting any exterior edge."""
    positions = list(points)
    output, owners = [], []
    for i, face in enumerate(faces):
        if i not in conflicts:
            output.append(face)
            owners.append(i)
            continue
        a, b = conflicts[i]
        centre = _interpolate(points[a], points[b], .5)
        inner = tuple(range(len(positions), len(positions) + 4))
        positions.extend(_interpolate(points[v], centre, .4) for v in face)
        for corner in range(4):
            following = (corner + 1) % 4
            output.append((face[corner], face[following], inner[following], inner[corner]))
        output.append(inner)
        owners.extend([i] * 5)
    return positions, output, owners


def _bounds(points):
    axes = tuple(zip(*points))
    return tuple(fn(axis) for fn in (min, max) for axis in axes)


def _boundary_cycles(faces):
    neighbours = defaultdict(list)
    for (a, b), linked in _edge_faces(faces).items():
        if len(linked) == 1:
            neighbours[a].append(b)
            neighbours[b].append(a)
    if any(len(row) != 2 for row in neighbours.values()):
        raise ValueError("Open boundary branches at a vertex.")
    seen, rings = set(), []
    for start in neighbours:
        if start in seen:
            continue
        a, b = start, neighbours[start][0]
        ring = [a]
        while b != start:
            ring.append(b)
            a, b = b, next(v for v in neighbours[b] if v != a)
        seen.update(ring)
        rings.append(tuple(ring))
    return rings


def _interpolate(a, b, t):
    return tuple(x + t * (y - x) for x, y in zip(a, b))


def _closest_on_segment(point, a, b):
    direction = _subtract(b, a)
    length_sq = _dot(direction, direction)
    t = _dot(_subtract(point, a), direction) / length_sq if length_sq else 0.
    return _interpolate(a, b, max(0., min(1., t)))


def _segment_distance(point, a, b):
    return dist(point, _closest_on_segment(point, a, b))


def _arc_lengths(points):
    lengths = [0.]
    for a, b in zip(points, points[1:]):
        step = dist(a, b)
        if not step:
            raise ValueError("An opening has a zero-length boundary edge.")
        lengths.append(lengths[-1] + step)
    return lengths


def _anchor_corners(points, capacity, tolerance):
    if len(points) <= capacity:
        return list(range(len(points)))
    closing = points + points[:1]
    far = max(range(1, len(points)), key=lambda i: dist(points[0], points[i]))
    keep, pending = {0, far}, [(0, far), (far, len(points))]
    while pending:
        a, b = pending.pop()
        if b - a < 2:
            continue
        index = max(range(a + 1, b), key=lambda i: _segment_distance(closing[i], closing[a], closing[b]))
        if _segment_distance(closing[index], closing[a], closing[b]) > tolerance:
            keep.add(index)
            pending.extend(((a, index), (index, b)))
    if len(keep) == 2:
        keep.add(max(set(range(len(points))) - keep,
                     key=lambda i: _segment_distance(closing[i], closing[0], closing[far])))
    if len(keep) > capacity:
        raise _RimResolution(len(keep), capacity)
    return sorted(keep)


def _ordered_slots(source, target):
    """Assign corners to distinct, increasing slots with minimum squared travel."""
    width = len(target)
    costs = [dist(source[0], target[0]) ** 2] + [inf] * (width - 1)
    previous = []
    for corner in source[1:]:
        next_costs, parents = [inf] * width, [0] * width
        best = 0
        for slot in range(1, width):
            if costs[slot - 1] < costs[best]:
                best = slot - 1
            parents[slot] = best
            next_costs[slot] = costs[best] + dist(corner, target[slot]) ** 2
        previous.append(parents)
        costs = next_costs
    slot = min(range(width), key=costs.__getitem__)
    result, score = [slot], costs[slot]
    for parents in reversed(previous):
        slot = parents[slot]
        result.append(slot)
    return list(reversed(result)), score


def _fit_ring(source, target, tolerance):
    anchor_ids = _anchor_corners(source, len(target), tolerance * .25)
    anchors = [source[i] for i in anchor_ids]
    starts = sorted(range(len(target)), key=lambda i: dist(anchors[0], target[i]))[:3]
    plans = []
    for start in starts:
        for direction in (1, -1):
            order = [(start + i * direction) % len(target) for i in range(len(target))]
            slots, score = _ordered_slots(anchors, [target[i] for i in order])
            plans.append((score, order, slots))
    _, order, slots = min(plans)
    source = source + source[:1]
    source_lengths = _arc_lengths(source)
    target_ordered = [target[i] for i in order] + [target[order[0]]]
    target_lengths = _arc_lengths(target_ordered)
    slots.append(len(target))
    anchor_ids.append(len(source) - 1)
    fitted = [None] * len(target)
    distances = [0.] * (len(target) + 1)
    distances[-1] = source_lengths[-1]
    for i in range(len(slots) - 1):
        a, b = slots[i:i + 2]
        first, last = (source_lengths[j] for j in anchor_ids[i:i + 2])
        for slot in range(a, b):
            t = (target_lengths[slot] - target_lengths[a]) / (target_lengths[b] - target_lengths[a])
            s = first + t * (last - first)
            j = bisect_right(source_lengths, s) - 1
            fitted[order[slot]] = _interpolate(source[j], source[j + 1],
                                                (s - source_lengths[j]) / (source_lengths[j + 1] - source_lengths[j]))
            distances[slot] = s
    # The paired curves use the same arc parameter. Their difference is
    # piecewise linear and reaches its maximum at a vertex on either curve.
    ordered_fitted = [fitted[i] for i in order] + [fitted[order[0]]]
    bound = 0.
    for point, s in zip(source[:-1], source_lengths[:-1]):
        i = bisect_right(distances, s) - 1
        estimate = _interpolate(ordered_fitted[i], ordered_fitted[i + 1],
                                (s - distances[i]) / (distances[i + 1] - distances[i]))
        bound = max(bound, dist(point, estimate))
    if bound > tolerance:
        raise ValueError(f"Rebuilt opening has a contour error bound of {bound:.4g}, over {tolerance:.4g} scene units.")
    return fitted, bound


def _rim_distance(first, second):
    edges = tuple(zip(second, second[1:] + second[:1]))
    return fsum(min(_segment_distance(point, a, b) for a, b in edges) for point in first) / len(first)


def _curve_distance_bound(first, second, tolerance):
    """Bound complete polylines in both directions using distance's Lipschitz bound."""
    maximum = 0.
    for source, target in ((first, second), (second, first)):
        edges = tuple(zip(target, target[1:] + target[:1]))

        def nearest(point):
            return min(_segment_distance(point, a, b) for a, b in edges)

        distances = [nearest(point) for point in source]
        items = [(a, b, da, db, 0)
                 for a, b, da, db in zip(source, source[1:] + source[:1],
                                         distances, distances[1:] + distances[:1], strict=True)]
        while items:
            a, b, da, db, depth = items.pop()
            if max(da, db) > tolerance:
                raise ValueError("A closed loop does not follow its guide within the allowed distance.")
            upper = (dist(a, b) + da + db) * .5
            if upper <= tolerance:
                maximum = max(maximum, upper)
                continue
            if depth == 10:
                raise ValueError("The complete guide-loop distance could not be bounded within the tolerance.")
            midpoint = _interpolate(a, b, .5)
            distance = nearest(midpoint)
            items.extend(((a, midpoint, da, distance, depth + 1), (midpoint, b, distance, db, depth + 1)))
    return maximum


def audit_required_feature_guides(points, faces, source_scopes, fields, corridors, *, roundoff, checkpoint=None):
    """Verify ordered artist-supplied paths independently of aggregate row scores."""
    required = {index: field for index, field in enumerate(fields) if len(field) >= 4 and field[3]}
    return _audit_feature_guide_paths(points, faces, source_scopes, required, corridors, roundoff, checkpoint)


def audit_automatic_feature_guides(points, faces, source_scopes, fields, corridors, *, offset=0, checkpoint=None):
    """Independently report generated loops following a measured automatic landmark."""
    plausible = {index + offset: field for index, field in enumerate(fields) if len(field) > 5
                 and field[5] in {"indexed_opening", "skin_weight_transition"}}
    emitted = {corridor["guide"] for corridor in corridors}
    compared = {index: field for index, field in plausible.items() if index in emitted}
    audit = _audit_feature_guide_paths(points, faces, source_scopes, compared, corridors, 0., checkpoint)
    return {"landmark_proposals": len(plausible), "compared_guides": len(compared),
            "verified_guides": audit["verified_guides"], "guides": audit["guides"]}


def _audit_feature_guide_paths(points, faces, source_scopes, required, corridors, roundoff, checkpoint):
    from maya_retopology_triangle_refinement import _verify_feature_loops

    if not required:
        return {"status": "not_requested", "required_guides": 0, "verified_guides": 0, "guides": ()}
    incidence = _edge_faces(faces)
    by_guide = defaultdict(list)
    for corridor in corridors:
        by_guide[corridor["guide"]].append(corridor["loops"])
    reports = []
    for index, (_, levels, source_owners, paths, *options) in required.items():
        if checkpoint:
            checkpoint(f"Verifying the three ordered edge loops for guide {index + 1}…")
        row = {"guide": index, "status": "unverified", "verified_rows": 0}
        if len(options) > 1:
            row["landmark"] = options[1]
        reports.append(row)
        valid_paths = len(paths) == len(levels) == 3 and all(
            len(path) >= 3 and all(len(point) == 3 and all(map(isfinite, point)) for point in path)
            and all(dist(a, b) > 0. for a, b in zip(path, path[1:] + path[:1])) for path in paths)
        if not valid_paths or not source_owners:
            row["reason"] = "The guide needs three regular ordered paths and an indexed original polygon scope."
            continue
        matches = by_guide[index]
        if len(matches) != 1 or len(matches[0]) != 3:
            row["reason"] = "The rebuild did not produce three distinct indexed rows for this guide."
            continue
        loops, = matches
        if any(len(loop) < 3 for loop in loops):
            row["reason"] = "An indexed guide row contains fewer than three vertices."
            continue
        try:
            _verify_feature_loops(faces, loops, checkpoint)
        except ValueError as issue:
            row["reason"] = str(issue)
            continue
        owners = frozenset(source_owners)
        if any(not all(owners.intersection(source_scopes[face]) for face in incidence[edge])
               for loop in loops for edge in _face_edges(loop)):
            row["reason"] = "An edge loop belongs to a different indexed source region."
            continue
        row["row_regions"] = measure_feature_row_regions(points, faces, loops, incidence=incidence)
        exact = bool(options and options[0])
        intervals = []
        for first, second in zip(paths, paths[1:]):
            segments = tuple(zip(second, second[1:] + second[:1]))
            intervals.append(median(min(_segment_distance(p, a, b) for a, b in segments) for p in first))
        tolerance = roundoff if exact else .5 * min(intervals)
        if tolerance <= 0.:
            row["reason"] = "The specified guide paths do not have measurable separation."
            continue
        row["tolerance_world"] = tolerance
        limits = []
        for path, loop in zip(paths, loops, strict=True):
            curve = [points[v] for v in loop]
            try:
                if exact:
                    if len(curve) != len(path):
                        raise ValueError("An exact guide row changed its original corner count.")
                    fitted, fit_bound = _fit_ring(list(path), curve, tolerance)
                    error = fit_bound + max(dist(a, b) for a, b in zip(curve, fitted, strict=True))
                    if error > tolerance:
                        raise ValueError("A closed loop does not follow its ordered guide within the allowed distance.")
                else:
                    error = _curve_distance_bound(list(path), curve, tolerance)
            except ValueError as issue:
                row["reason"] = str(issue)
                break
            limits.append(error)
        row["verified_rows"] = len(limits)
        row["row_error_bounds_world"] = tuple(limits)
        if len(limits) == 3:
            row["status"] = "verified"
    verified = sum(row["status"] == "verified" for row in reports)
    return {"status": "verified" if verified == len(reports) else "unmet", "roundoff_world": roundoff,
            "required_guides": len(reports), "verified_guides": verified, "guides": tuple(reports)}


def _refine_opening_rim(points, faces, cycle, required, checkpoint):
    """Add two vertices at a time while keeping every non-rim edge indexed."""
    ring = list(cycle)
    while len(ring) < required:
        if checkpoint:
            checkpoint("Adding quad resolution along an undersampled opening…")
        start = max(range(len(ring)), key=lambda i: dist(points[ring[i]], points[ring[(i + 1) % len(ring)]]))
        start_vertex, end_vertex = ring[start], ring[(start + 1) % len(ring)]
        edge = _edge(start_vertex, end_vertex)
        linked = _edge_faces(faces)[edge]
        if len(linked) != 1:
            raise ValueError("Opening refinement requires a single quad owner for each rim edge.")
        owner, = linked
        face = faces[owner]
        if len(face) != 4:
            raise ValueError("Opening refinement requires quad faces beside the rim.")
        corner = next(i for i in range(4) if _edge(face[i], face[(i + 1) % 4]) == edge)
        a, b, c, d = face[corner:] + face[:corner]
        first = len(points)
        points.extend(_interpolate(points[a], points[b], fraction) for fraction in (1. / 3., 2. / 3.))
        patch, inner = _filled_transition(a, first, first + 1, b, d, c, points)
        offset = len(points)
        points.extend(inner)
        patch = [tuple(v if v >= 0 else offset - v - 1 for v in quad) for quad in patch]
        faces[owner] = patch[0]
        faces.extend(patch[1:])
        inserted = (first, first + 1) if a == start_vertex else (first + 1, first)
        ring[start + 1:start + 1] = inserted
    return ring


def _conform_opening_contours(source_points, source_faces, result_points, result_faces, *, refine_rims=False,
                              checkpoint=None):
    """Fit corresponding indexed rims with a continuous bound, optionally subdividing only rim-adjacent quads."""
    source_cycles = _boundary_cycles(source_faces)
    result_cycles = _boundary_cycles(result_faces)
    if len(source_cycles) != len(result_cycles):
        raise ValueError("The result has a different opening count.")
    original = [[source_points[v] for v in ring] for ring in source_cycles]
    rebuilt = [[result_points[v] for v in ring] for ring in result_cycles]
    matches = sorted((_rim_distance(first, second) + _rim_distance(second, first), i, j)
                     for i, first in enumerate(original) for j, second in enumerate(rebuilt))
    used_source, used_result = set(), set()
    points, bound = list(result_points), 0.
    faces = list(result_faces)
    anchors = set()
    for _, i, j in matches:
        if i in used_source or j in used_result:
            continue
        if checkpoint:
            checkpoint(f"Fitting opening {len(used_source) + 1} of {len(original)} to its original rim…")
        ring = original[i]
        bounds = _bounds(ring)
        spacing = median(dist(a, b) for a, b in zip(ring, ring[1:] + ring[:1]))
        tolerance = max(1e-9, min(.02 * dist(bounds[:3], bounds[3:]), .25 * spacing))
        result_ring = result_cycles[j]
        try:
            fitted, error = _fit_ring(ring, rebuilt[j], tolerance)
        except _RimResolution as issue:
            if not refine_rims or issue.required - len(result_ring) > min(96, 3 * len(result_ring)):
                raise
            result_ring = _refine_opening_rim(points, faces, result_ring, issue.required, checkpoint)
            fitted, error = _fit_ring(ring, [points[v] for v in result_ring], tolerance)
        bound = max(bound, error)
        for vertex, point in zip(result_ring, fitted):
            points[vertex] = point
            anchors.add(vertex)
        used_source.add(i)
        used_result.add(j)
    return points, faces, anchors, bound


def fit_opening_contours(source_points, source_faces, result_points, result_faces, *, checkpoint=None):
    """Re-fit corresponding indexed rim cycles and report a continuous error bound."""
    points, _, anchors, bound = _conform_opening_contours(
        source_points, source_faces, result_points, result_faces, checkpoint=checkpoint)
    return points, anchors, bound


def _section_segments(triangles, x, epsilon):
    """Intersect a triangulated sheet with a station in its longitudinal frame."""
    lines = []
    for triangle in triangles:
        ends = [tuple(point[1:]) for point in triangle if abs(point[0] - x) <= epsilon]
        for a, b in zip(triangle, triangle[1:] + triangle[:1]):
            if min(a[0], b[0]) + epsilon < x < max(a[0], b[0]) - epsilon:
                ends.append(_interpolate(a[1:], b[1:], (x - a[0]) / (b[0] - a[0])))
        if ends:
            lines.extend(zip(ends, ends[1:] + ends[:1]))
    return lines


def _section_rows(triangles, stations, epsilon):
    ordered = sorted((min(p[0] for p in tri), i, max(p[0] for p in tri), tri)
                     for i, tri in enumerate(triangles))
    active = {}
    cursor = 0
    for station in stations:
        while cursor < len(ordered) and ordered[cursor][0] <= station + epsilon:
            _, i, last, tri = ordered[cursor]
            active[i] = last, tri
            cursor += 1
        active = {i: (last, tri) for i, (last, tri) in active.items() if last >= station - epsilon}
        yield _section_segments((tri for _, tri in active.values()), station, epsilon)


def _section_is_unbranched(lines, epsilon):
    neighbours = defaultdict(set)
    for a, b in lines:
        a, b = (tuple(round(value / epsilon) for value in point) for point in (a, b))
        if a != b:
            neighbours[a].add(b)
            neighbours[b].add(a)
    if not neighbours or any(len(row) > 2 for row in neighbours.values()):
        return False
    visited, pending = set(), [next(iter(neighbours))]
    while pending:
        point = pending.pop()
        if point not in visited:
            visited.add(point)
            pending.extend(neighbours[point] - visited)
    return len(visited) == len(neighbours)


def _axial_triangles(points, faces):
    return [tuple(points[v] for v in (face[0], a, b))
            for face in faces for a, b in zip(face[1:], face[2:])]


def refit_longitudinal_sheet(source_points, source_faces, result_points, result_faces, *, checkpoint=None):
    """Re-expand a truncated single-opening appendage using its original cross sections."""
    import numpy as np

    rims = _boundary_cycles(source_faces)
    if len(rims) != 1:
        return result_points, False
    source = np.array(source_points, dtype=float)
    target = np.array(result_points, dtype=float)
    centre = source.mean(axis=0)
    _, _, frame = np.linalg.svd(source - centre, full_matrices=False)
    original = ((source - centre) @ frame.T).tolist()
    native = ((target - centre) @ frame.T).tolist()
    bounds = _bounds(original)
    low, high = bounds[:3], bounds[3:]
    start, end = min(point[0] for point in native), max(point[0] for point in native)
    length = high[0] - low[0]
    span = end - start
    if not (length > 2.8 * (high[1] - low[1]) and 0.15 * length < span < .9 * length):
        return result_points, False
    root = fsum(original[v][0] for v in rims[0]) / len(rims[0])
    if min(root - low[0], high[0] - root) > .2 * length:
        return result_points, False
    original_triangles = _axial_triangles(original, source_faces)
    native_triangles = _axial_triangles(native, result_faces)
    epsilon = length * 1e-9
    sorted_native = sorted(enumerate(native), key=lambda row: row[1][0])
    stations = [low[0] + (point[0] - start) * length / span for _, point in sorted_native]
    raw_sections = _section_rows(native_triangles, (row[0] for _, row in sorted_native), epsilon)
    source_sections = _section_rows(original_triangles, stations, epsilon)
    fitted = [None] * len(native)
    for step, ((i, (_, y, z)), station, candidate_section, source_section) in enumerate(
            zip(sorted_native, stations, raw_sections, source_sections)):
        if checkpoint and step and step % 128 == 0:
            checkpoint("Fitting quad rows to the original appendage sections…")
        if not candidate_section or not source_section:
            return result_points, False
        if low[0] + .05 * length < station < high[0] - .05 * length:
            if not _section_is_unbranched(source_section, epsilon):
                return result_points, False
        a, b, c, d = _bounds([point for line in candidate_section for point in line])
        e, f, g, h = _bounds([point for line in source_section for point in line])
        u = (y - a) / (c - a) if c - a > epsilon else .5
        v = (z - b) / (d - b) if d - b > epsilon else .5
        estimate = (e + u * (g - e), f + v * (h - f))
        closest = (_closest_on_segment(estimate, first, last) for first, last in source_section)
        fitted[i] = (station, *min(closest, key=lambda point: dist(estimate, point)))
    return [tuple(p) for p in (np.asarray(fitted) @ frame + centre).tolist()], True


def _resample_cycle(cycle, count):
    cycle = list(cycle) + [cycle[0]]
    lengths = _arc_lengths(cycle)
    result = []
    for i in range(count):
        along = lengths[-1] * i / count
        index = bisect_right(lengths, along) - 1
        t = (along - lengths[index]) / (lengths[index + 1] - lengths[index])
        result.append(_interpolate(cycle[index], cycle[index + 1], t))
    return result


def _phase_ring(reference, ring, *, reversible=False):
    targets = _resample_cycle(reference, len(ring))
    directions = (list(ring), list(ring)[::-1]) if reversible else (list(ring),)
    return min((row[i:] + row[:i] for row in directions for i in range(len(row))),
               key=lambda sequence: fsum(dist(a, b) ** 2 for a, b in zip(targets, sequence)))


def _sample_guide_ring(reference, path, count):
    """Shift arc-length samples continuously to a point near the previous row."""
    target = _resample_cycle(reference, count)
    direction = list(path)
    options = []
    for row in (direction, direction[::-1]):
        edges = list(zip(row, row[1:] + row[:1]))
        offsets = []
        for i, (a, b) in enumerate(edges):
            axis = _subtract(b, a)
            squared = _dot(axis, axis)
            if squared:
                t = max(0., min(1., _dot(_subtract(target[0], a), axis) / squared))
                foot = _interpolate(a, b, t)
                offsets.append((dist(target[0], foot), i, foot))
        if offsets:
            _, index, foot = min(offsets)
            anchored = [foot] + row[index + 1:] + row[:index + 1]
            options.append(_phase_ring(target, _resample_cycle(anchored, count)))
        options.append(_phase_ring(target, _resample_cycle(row, count)))
    return min(options, key=lambda row: fsum(dist(a, b) ** 2 for a, b in zip(target, row)))


def _join_rings(first, second, points, *, shaped=False, severe_budget=None):
    """Quad-zip two consistently oriented cycles without changing either boundary."""
    first, second = tuple(first), tuple(second)
    m, n = len(first), len(second)
    if (m - n) % 2 or max(m, n) > 3 * min(m, n):
        raise ValueError("The guide collar rims cannot be joined with a bounded quad transition.")
    if m == n:
        return [(a, first[(i + 1) % m], second[(i + 1) % n], second[i]) for i, a in enumerate(first)]
    first += first[:1]
    second += second[:1]
    costs, paths = {(0, 0): (0, 0, 0.)}, {}
    for i in range(m):
        for j in range(n):
            if (i, j) not in costs:
                continue
            a, b = first[i], second[j]
            for di, dj in ((1, 1), (3, 1), (1, 3)):
                u, v = i + di, j + dj
                remaining_a, remaining_b = m - u, n - v
                if (remaining_a < 0 or remaining_b < 0
                        or remaining_a > 3 * remaining_b or remaining_b > 3 * remaining_a):
                    continue
                c, d = first[u], second[v]
                if di == dj:
                    choices = [(((a, c, d, b),), ())]
                elif di > dj:
                    x, y = first[i + 1:i + 3]
                    choices = [(((a, x, y, b), (y, c, d, b)), ()), (((a, x, d, b), (x, y, c, d)), ())]
                else:
                    x, y = second[j + 1:j + 3]
                    choices = [(((a, c, x, b), (c, d, y, x)), ()), (((a, c, d, y), (a, y, x, b)), ())]

                def cost(choice):
                    quads, added = choice
                    positions = [[points[v] if v >= 0 else added[-v - 1] for v in face] for face in quads]
                    return (sum(quad_is_distorted(row) for row in positions), len(added),
                            fsum(dist(a, b) ** 2 for row in positions for a, b in zip(row, row[1:] + row[:1])))

                best_cost, best = min((cost(choice), choice) for choice in choices)
                if shaped and di != dj and best_cost[0]:
                    if di > dj:
                        filled = _filled_transition(a, x, y, c, b, d, points)
                    else:
                        quads, added = _filled_transition(b, x, y, d, a, c, points)
                        filled = tuple(face[::-1] for face in quads), added
                    filled_cost = cost(filled)
                    if filled_cost < best_cost:
                        best_cost, best = filled_cost, filled
                total = tuple(a + b for a, b in zip(costs[i, j], best_cost))
                if severe_budget is not None and total[0] > severe_budget:
                    continue
                if total < costs.get((u, v), (inf, inf, inf)):
                    costs[u, v] = total
                    paths[u, v] = (i, j), best
    cursor = m, n
    patches = []
    while cursor != (0, 0):
        if cursor not in paths:
            raise ValueError("The guide collar rims do not have a complete quad transition.")
        cursor, choice = paths[cursor]
        patches.append(choice)
    output = []
    for quads, added in reversed(patches):
        offset = len(points)
        output.extend(tuple(v if v >= 0 else offset - v - 1 for v in face) for face in quads)
        if added:
            points.extend(added)
    return output


def _filled_transition(a, x, y, c, b, d, points):
    """Bridge an extra pair of rim edges without three rim corners on one quad."""
    first = _interpolate(points[x], _interpolate(points[b], points[d], 1. / 3.), .5)
    second = _interpolate(points[y], _interpolate(points[b], points[d], 2. / 3.), .5)
    quads = ((a, x, -1, b), (x, y, -2, -1), (y, c, d, -2), (-1, -2, d, b))
    return quads, (first, second)


def _aligned_boundary(rim, patch_quads):
    a, b = rim[:2]
    if any((a, b) in zip(face, face[1:] + face[:1]) for face in patch_quads):
        return rim
    return rim[::-1]


def _guide_contours(points, triangles, field, levels, checkpoint, *, incidence=None, eligible_faces=None):
    from maya_retopology_triangle_refinement import _level_cycles

    incidence = _edge_faces(triangles) if incidence is None else incidence
    if eligible_faces is None:
        scoped = [(triangle, i // 2) for i, triangle in enumerate(triangles)]
    else:
        scoped = [(triangle, i // 2) for i, triangle in enumerate(triangles) if i // 2 in eligible_faces]
    ranges = [(min(field[v] for v in tri), max(field[v] for v in tri), tri, owner) for tri, owner in scoped]
    result = []
    for level in levels:
        crossing = [(triangle, owner) for lo, hi, triangle, owner in ranges if lo < level < hi]
        if not crossing:
            result.append([])
            continue
        crossing_triangles, owners = zip(*crossing)
        contours = []
        for ring in _level_cycles(crossing_triangles, incidence, field, level, checkpoint):
            path = []
            for (a, b), _, _ in ring:
                t = (level - field[a]) / (field[b] - field[a])
                path.append(_interpolate(points[a], points[b], t))
            if len(path) >= 6:
                covered = frozenset(owners[face] for _, _, face in ring)
                contours.append((path, covered))
        result.append(contours)
    return result


def _corridor_patch(points, faces, patch, rims, guide_rings, field, count, blend, anchor, *, exact_rings=False,
                    severe_budget=None):
    patch_faces = [faces[i] for i in sorted(patch)]
    lo, hi = sorted(rims, key=lambda rim: fsum(field[v] for v in rim) / len(rim))
    lo = _aligned_boundary(lo, patch_faces)
    hi = _aligned_boundary(hi, patch_faces)[::-1]
    new_points = list(points)
    added = []
    previous = [points[v] for v in lo]
    for path in guide_rings:
        if exact_rings:
            ring = _phase_ring(previous, path, reversible=True)
        elif anchor:
            ring = _sample_guide_ring(previous, path, count)
        else:
            ring = _phase_ring(previous, _resample_cycle(path, count), reversible=True)
        added.append(tuple(range(len(new_points), len(new_points) + count)))
        new_points.extend(ring)
        previous = ring
    hi_points = _phase_ring(previous, [points[v] for v in hi])
    start = [points[v] for v in hi].index(hi_points[0])
    hi = hi[start:] + hi[:start]
    supports = []
    for rim, guide in ((lo, added[0]), (hi, added[-1])):
        row = [new_points[v] for v in guide]
        samples = _resample_cycle([points[v] for v in rim], count)
        support = [_interpolate(a, b, blend) for a, b in zip(samples, row)]
        ids = tuple(range(len(new_points), len(new_points) + count))
        supports.append(ids)
        new_points.extend(support)
    interior_rings = [supports[0], *added, supports[1]]
    interior = [face for a, b in zip(interior_rings, interior_rings[1:]) for face in _join_rings(a, b, new_points)]
    if severe_budget is not None:
        severe_budget -= sum(quad_is_distorted([new_points[v] for v in face]) for face in interior)
        if severe_budget < 0:
            raise ValueError("The marked rows already exceed the local severe-quad budget.")
    left = _join_rings(lo, supports[0], new_points, shaped=True, severe_budget=severe_budget)
    if severe_budget is not None:
        severe_budget -= sum(quad_is_distorted([new_points[v] for v in face]) for face in left)
        if severe_budget < 0:
            raise ValueError("The first guide transition exceeds the local severe-quad budget.")
    right = _join_rings(supports[1], hi, new_points, shaped=True, severe_budget=severe_budget)
    replaced = left + interior + right
    old_incidence, new_incidence = _edge_faces(patch_faces), _edge_faces(replaced)
    if _euler(replaced) or any(len(linked) > 2 for linked in new_incidence.values()):
        raise ValueError("The guide corridor is not a manifold annulus.")
    if ({edge for edge, rows in old_incidence.items() if len(rows) == 1}
            != {edge for edge, rows in new_incidence.items() if len(rows) == 1}):
        raise ValueError("The guide corridor did not weld to both indexed rims.")
    for face in replaced:
        if _face_area(new_points, face) <= 1e-16:
            raise ValueError("The guide corridor produced a collapsed quad.")
    return new_points, replaced, added


def _best_corridor(points, faces, patch, rims, guide_rings, field, checkpoint, *, exact_rings=False,
                   severe_before):
    from maya_retopology_triangle_refinement import _verify_feature_loops

    smaller, larger = sorted(map(len, rims))
    middle = (smaller + larger) // 2
    smallest = max(6, (larger + 2) // 3)
    counts = {count + (count - smaller) % 2
              for count in (smallest, smaller, middle, larger, round(.8 * middle), round(1.25 * middle))
              if smallest <= count <= min(3 * smaller, 64)}
    if exact_rings:
        sizes = set(map(len, guide_rings))
        if len(sizes) != 1:
            return None
        count, = sizes
        if count < smallest or count > min(3 * smaller, 64) or (count - smaller) % 2:
            return None
        counts = {count}
    best = None
    variations = [(blend, anchor) for blend in (.35, .55, .75)
                  for anchor in ((False,) if exact_rings else (False, True))]
    for count in sorted(counts):
        if checkpoint:
            checkpoint("Fitting marked rows to both indexed rims…")
        for blend, anchor in variations:
            try:
                fitted, quads, loops = _corridor_patch(points, faces, patch, rims, guide_rings, field, count, blend,
                                                      anchor, exact_rings=exact_rings,
                                                      severe_budget=severe_before if best is None else best[0][0])
            except ValueError:
                continue
            severe = sum(quad_is_distorted([fitted[v] for v in face]) for face in quads)
            if severe > severe_before or severe * len(patch) > severe_before * len(quads):
                continue
            rank = (severe, severe / len(quads), abs(len(patch) - len(quads)), count)
            if best is None or rank < best[0]:
                try:
                    _verify_feature_loops(quads, loops, checkpoint)
                except ValueError:
                    continue
                best = rank, fitted, quads, loops
                if rank[:3] == (0, 0., 0):
                    return fitted, quads, loops, severe_before, severe
    if best:
        rank, fitted, quads, loops = best
        return fitted, quads, loops, severe_before, rank[0]
    return None


def insert_feature_corridors(points, faces, native_triangles, fields, *, allowed_faces=None, checkpoint=None):
    """Replace bounded native annuli with welded, valence-four three-loop corridors."""
    from maya_retopology_triangle_refinement import _verify_feature_loops

    incidence = _edge_faces(faces)
    nearby = [set() for _ in faces]
    for pair in incidence.values():
        if len(pair) == 2:
            a, b = pair
            nearby[a].add(b)
            nearby[b].add(a)
    source_points = points
    editable = set(range(len(faces))) if allowed_faces is None else set(allowed_faces)
    native_incidence = _edge_faces(native_triangles)
    original_severe = [int(quad_is_distorted([points[v] for v in face])) for face in faces]
    patch_limit = max(24, len(faces) // 12)
    removed, replacement, parent_faces, corridors = set(), [], [], []
    for index, (field, requested, *scopes) in enumerate(fields):
        if len(requested) != 3 or len(field) != len(source_points):
            continue
        preferred = editable if not scopes else editable & set(scopes[0])
        if not preferred or len(preferred - removed) * 2 < len(preferred):
            continue
        levels = sorted(requested)
        if checkpoint:
            checkpoint(f"Locating three-loop corridor for guide {index + 1}…")
        eligible = {i for i in editable if min(field[v] for v in faces[i]) < levels[-1]
                    and max(field[v] for v in faces[i]) > levels[0]}
        lower, middle, upper = _guide_contours(source_points, native_triangles, field, levels, checkpoint,
                                                incidence=native_incidence, eligible_faces=eligible)
        order = sorted(middle, key=lambda row: (-len(row[1] & preferred) / len(row[1]), len(row[1])))
        for track, centre in order:
            if (not centre.issubset(eligible) or centre & removed
                    or len(centre & preferred) * 2 < len(centre)):
                continue
            patch, pending = set(centre), list(centre)
            while pending and len(patch) <= patch_limit:
                added = nearby[pending.pop()] & eligible - patch
                patch.update(added)
                pending.extend(added)
            if patch & removed or len(patch) > patch_limit:
                continue
            before = [ring for ring, coverage in lower if coverage.issubset(patch)]
            after = [ring for ring, coverage in upper if coverage.issubset(patch)]
            if len(before) != 1 or len(after) != 1:
                continue
            accepted = None
            for _ in range(3):
                patch_faces = [faces[i] for i in sorted(patch)]
                try:
                    rims = _boundary_cycles(patch_faces)
                except ValueError:
                    rims = []
                if len(rims) == 2 and _euler(patch_faces) == 0:
                    ring_choices = []
                    exact_rings = len(scopes) > 2 and bool(scopes[2])
                    if len(scopes) > 1 and len(scopes[1]) == 3 and all(len(ring) >= 6 for ring in scopes[1]):
                        ring_choices.append(scopes[1])
                    if not exact_rings:
                        ring_choices.append((before[0], track, after[0]))
                    severe_before = sum(original_severe[i] for i in patch)
                    for rings in ring_choices:
                        accepted = _best_corridor(points, faces, patch, rims, rings, field, checkpoint,
                                                  exact_rings=exact_rings, severe_before=severe_before)
                        if accepted:
                            break
                    if accepted:
                        break
                patch.update({j for i in patch for j in nearby[i]} & editable - removed)
                if len(patch) > patch_limit:
                    break
            if not accepted:
                continue
            fitted, quads, loops, severe_before, severe_after = accepted
            points = fitted
            removed.update(patch)
            replacement.extend(quads)
            parent_faces.extend([min(patch)] * len(quads))
            corridors.append(dict(guide=index, loops=tuple(loops), replaced_quads=len(patch), new_quads=len(quads),
                                  severe_quads_before=severe_before, severe_quads_after=severe_after))
            break
    kept = [i for i in range(len(faces)) if i not in removed]
    output = [faces[i] for i in kept] + replacement
    if corridors:
        vertices = sorted({v for face in output for v in face})
        remap = {v: i for i, v in enumerate(vertices)}
        points = [points[v] for v in vertices]
        output = [tuple(remap[v] for v in face) for face in output]
        for report in corridors:
            report["loops"] = tuple(tuple(remap[v] for v in ring) for ring in report["loops"])
        _verify_feature_loops(output, [ring for report in corridors for ring in report["loops"]], checkpoint)
    return points, output, kept + parent_faces, corridors


def _exact_sheet(points, faces, source_polygons):
    refined_points, quads, weights, _ = refine(points, faces, ())
    scopes = [frozenset((source_polygons[face],)) for face, _ in weights]
    return refined_points, quads, scopes


def _try_native_sheet(original, prepared, source_points, local_faces, original_rims, budget, keys, index, *, om, cmds,
                      guided, checkpoint, fallback_keys=()):
    """Retry invalid tagged geometry without tags, on a new disposable input."""
    details = []
    strategies = [(keys, budget)] if keys else []
    if fallback_keys and fallback_keys != keys:
        strategies.append((fallback_keys, budget))
    strategies.append((set(), budget))
    for attempt, (attempt_keys, attempt_budget) in enumerate(strategies):
        if attempt and checkpoint:
            retry = ("at higher rim resolution" if attempt_budget != budget
                     else "with seam and opening tags" if attempt_keys else "without feature tags")
            checkpoint(f"Retrying surface sheet {index} {retry}…")
        working = cmds.duplicate(prepared, name="AminateGlobalRemesh", returnRootsOnly=True)[0]
        rim_rebuild = None
        try:
            native = guided._mesh(working)
            try:
                tag = _tag_edges(native, attempt_keys, cmds)
                cmds.polyRetopo(working, constructionHistory=True, replaceOriginal=True,
                               targetFaceCount=attempt_budget,
                               targetFaceCountTolerance=20, preserveHardEdges=False, preprocessMesh=False,
                               useFeatureTags=bool(tag), featureTags=tag)
                cmds.delete(working, constructionHistory=True)
                native = guided._mesh(working)
                points, faces = _geometry(native, om)
                if (not faces or any(len(face) != 4 for face in faces)
                        or any(guided._mesh_issues(native.fullPathName()).values())):
                    raise ValueError("did not produce valid quads")
                rims = guided._open_rims(native, require_cycles=True)
                if (len(rims) != len(original_rims) or len(list(connected_sheets(faces))) != 1
                        or _euler(faces) != _euler(local_faces)):
                    raise ValueError("changed the opening count or sheet topology")
            except (guided.RetopologyCancelled, guided._AutoTimeLimit):
                raise
            except (RuntimeError, ValueError) as error:
                details.append(str(error))
                continue
            try:
                restored, longitudinal = refit_longitudinal_sheet(
                    source_points, local_faces, points, faces, checkpoint=checkpoint)
                fitted, fitted_faces, boundary_vertices, bound = _conform_opening_contours(
                    source_points, local_faces, restored, faces, refine_rims=True, checkpoint=checkpoint)
                added_quads = len(fitted_faces) - len(faces)
                if not longitudinal:
                    for vertex, point in enumerate(fitted):
                        if checkpoint and vertex and vertex % 128 == 0:
                            checkpoint(f"Projecting surface sheet {index} to its original geometry…")
                        if vertex not in boundary_vertices:
                            projected, _ = original.getClosestPoint(om.MPoint(point), om.MSpace.kWorld)
                            fitted[vertex] = tuple(projected)[:3]
                if added_quads:
                    rim_rebuild, native = _create_geometry("AminateOpeningResolution", fitted, fitted_faces, om, cmds)
                    rims = guided._open_rims(native, require_cycles=True)
                    if (len(rims) != len(original_rims) or _euler(fitted_faces) != _euler(faces)
                            or any(guided._mesh_issues(native.fullPathName()).values())):
                        raise ValueError("Local rim refinement changed the opening or sheet topology.")
                else:
                    native.setPoints([om.MPoint(point) for point in fitted], om.MSpace.kWorld)
                    native.syncObject()
                guided._check_opening_contours(original, native, original_rims, rims, checkpoint)
                adjusted, readback_faces = _geometry(native, om)
                if readback_faces != fitted_faces or len(adjusted) != len(fitted):
                    raise ValueError("Maya changed the opening resolution indexing in its mesh readback.")
                # Maya stores mesh positions in float32. Include actual endpoint
                # readback error in the continuous arc correspondence bound.
                bound += max((dist(fitted[v], adjusted[v]) for v in boundary_vertices), default=0.)
                movement = max(dist(a, b) for a, b in zip(points, adjusted))
            except (guided.RetopologyCancelled, guided._AutoTimeLimit):
                raise
            except (RuntimeError, ValueError, guided._OpeningsChanged) as error:
                details.append(str(error))
                if isinstance(error, _RimResolution) and strategies[-1][1] == budget:
                    strategies.append((set(), max(2 * budget, budget + 24)))
                continue
            return (adjusted, readback_faces, len(attempt_keys), bound, movement, longitudinal, added_quads), details
        finally:
            if rim_rebuild and cmds.objExists(rim_rebuild):
                cmds.delete(rim_rebuild)
            if cmds.objExists(working):
                cmds.delete(working)
    return None, details


def _try_regional_sheet(source, original, original_rims, positions, faces, weights, witnesses, budget, index,
                        *, feature_tags, om, cmds, guided, checkpoint, witness_peaks=None,
                        peak_limit=None, protected_witnesses=(), contact_collar=False, retained=None):
    """Verify an exact regional weld with either the preceding or a fresh exterior."""
    from maya_retopology_regional_rebuild import plan_regional_rebuild, stitch_retained_exterior, weld_regional_quads

    report = {"status": "rejected", "witness_source_faces": tuple(sorted(witnesses))}
    exterior_scratch = joined_scratch = None
    try:
        if checkpoint:
            checkpoint(f"Planning exact source regions on surface sheet {index}…")
        source_polygons = [polygon for polygon, _ in weights]
        peaks = witness_peaks or {}
        ordered = sorted(witnesses, key=lambda polygon: (-peaks.get(polygon, 0.), polygon))
        critical = tuple(polygon for polygon in ordered if peak_limit is not None and peaks.get(polygon, 0.) > peak_limit)
        if contact_collar:
            attempts = [(tuple(sorted(witnesses)), 0)]
            report["regional_contact_collar"] = True
        elif critical:
            # Repair the current peak first. Historical witnesses may already be below
            # the acceptance limit, while the preceding cut may still be needed.
            focused = tuple(sorted(set(critical) | set(protected_witnesses)))
            attempts = [(focused, 0), (tuple(sorted(critical)), 0)]
            attempts.extend(((polygon,), 1) for polygon in critical[:3])
            report["regional_peak_limit_world"] = peak_limit
            report["regional_critical_witnesses"] = critical
        else:
            attempts = [(tuple(sorted(witnesses)), 1)]
            if len(ordered) > 1:
                attempts.extend(((polygon,), 1) for polygon in ordered[:3])
        attempts = tuple(dict.fromkeys(attempts))
        rejects = []
        for selected, rings in attempts:
            try:
                limits = {}
                if contact_collar:
                    selected_owners = set(selected)
                    selected_faces = [face for face, owner in zip(faces, source_polygons, strict=True)
                                      if owner in selected_owners]
                    limits.update(maximum_area_world=fsum(_face_area(positions, face) for face in selected_faces),
                                  maximum_exact_triangles=len(selected_faces))
                plan = plan_regional_rebuild(positions, faces, source_polygons, selected, rings=rings, **limits)
                if contact_collar and {source_polygons[i] for i in plan.exact_faces} != selected_owners:
                    raise ValueError("The runtime sheet no longer matches the planned indexed contact collar.")
            except ValueError as error:
                rejects.append({"source_faces": selected, "rings": rings, "reason": str(error)})
            else:
                report.update(regional_selected_witnesses=selected, regional_requested_rings=rings)
                break
        report["regional_selection_rejections"] = tuple(rejects)
        if len(rejects) == len(attempts):
            raise ValueError(rejects[0]["reason"])
        if retained is not None:
            vertices, polygons, tags, bound, movement, longitudinal, added_quads = retained["native"]
            weld = stitch_retained_exterior(positions, faces, source_polygons, plan, vertices, polygons,
                                           target_scopes=retained["scopes"], checkpoint=checkpoint)
            previous = retained["regional"] or {}
            if previous.get("status") == "applied":
                prior_triangles = previous["regional_exact_source_triangles"]
                prior_area = previous["regional_exact_area_world"]
                old_owners = set(previous["regional_exact_source_faces"])
                quality = weld.quality
                exact = set(quality["regional_exact_source_faces"])
                if exact & old_owners:
                    raise ValueError("The retained stitch would rebuild a protected exact patch.")
                quality.update(regional_exact_source_faces=tuple(sorted(exact | old_owners)),
                               regional_exact_source_triangles=quality["regional_exact_source_triangles"] + prior_triangles,
                               regional_native_source_triangles=quality["regional_native_source_triangles"] - prior_triangles,
                               regional_exact_area_world=quality["regional_exact_area_world"] + prior_area,
                               regional_native_area_world=quality["regional_native_area_world"] - prior_area)
                old_native_end = quality["regional_retained_native_quads"]
                native_end = quality["regional_native_quads"]
                native_faces = tuple(i for i in range(native_end)
                                     if i >= old_native_end or not old_owners.intersection(weld.scopes[i])
                                     or len(weld.scopes[i]) != 1)
                quality.update(regional_native_face_ids=native_faces, regional_native_quads=len(native_faces))
        else:
            exterior_source = [faces[i] for i in plan.exterior_faces]
            vertices = sorted({v for triangle in exterior_source for v in triangle})
            vertex_ids = {v: i for i, v in enumerate(vertices)}
            exterior_positions = [positions[v] for v in vertices]
            exterior_triangles = [tuple(vertex_ids[v] for v in triangle) for triangle in exterior_source]
            exterior_weights = [weights[i] for i in plan.exterior_faces]
            exterior_target = max(4, round(budget * len(exterior_triangles) / len(faces)))
            report.update(regional_target_quads=exterior_target, regional_planned_cut_rings=len(plan.cut_rings))
            exterior_scratch = guided._make_weighted_copy(
                source, "AminateRegionalExterior", exterior_positions, exterior_triangles, exterior_weights)
            exterior_mesh = guided._mesh(exterior_scratch)
            exterior_rims = guided._open_rims(exterior_mesh, require_cycles=True)
            keys = guided._retopology_feature_edges(exterior_mesh) if feature_tags else set()
            exterior, failures = _try_native_sheet(
                exterior_mesh, exterior_scratch, exterior_positions, exterior_triangles, exterior_rims,
                exterior_target, keys, index, om=om, cmds=cmds, guided=guided, checkpoint=checkpoint)
            report["regional_native_issues"] = tuple(failures)
            if exterior is None:
                raise ValueError("Native remeshing could not retain valid quads and the regional cut openings.")
            vertices, polygons, tags, bound, movement, longitudinal, added_quads = exterior
            weld = weld_regional_quads(positions, faces, source_polygons, plan, vertices, polygons, checkpoint=checkpoint)
        joined_scratch, joined = _create_geometry("AminateRegionalJoined", weld.points, weld.faces, om, cmds)
        readback, readback_faces = _geometry(joined, om)
        if (readback_faces != weld.faces or len(readback) != len(weld.points)
                or any(guided._mesh_issues(joined.fullPathName()).values())):
            raise ValueError("Maya changed the welded regional indexing or rejected the joined quad topology.")
        if retained is not None and any(readback[v] != weld.points[v]
                for quad in weld.faces[:weld.quality["regional_retained_native_quads"]] for v in quad):
            raise ValueError("The evaluated cut changed a retained quad position.")
        joined_rims = guided._open_rims(joined, require_cycles=True)
        guided._check_opening_contours(original, joined, original_rims, joined_rims, checkpoint)
        rounding = max(dist(a, b) for a, b in zip(readback, weld.points))
        report.update(weld.quality, status="applied", regional_maximum_readback_rounding_world=rounding)
        return ((readback, readback_faces, tags, bound + rounding,
                 movement + weld.quality["regional_cut_maximum_native_vertex_shift_world"],
                 longitudinal, added_quads), weld.scopes, report)
    except (guided.RetopologyCancelled, guided._AutoTimeLimit):
        raise
    except (ImportError, RuntimeError, ValueError, guided._OpeningsChanged) as error:
        report["reason"] = str(error)
        return None, None, report
    finally:
        for scratch in (joined_scratch, exterior_scratch):
            if scratch and cmds.objExists(scratch):
                cmds.delete(scratch)


def _measure_sheet_candidate(positions, faces, original_polygons, native, *, om, cmds, checkpoint):
    from types import SimpleNamespace

    from maya_retopology_global_transfer import _Projection
    from maya_retopology_regional_rebuild import measure_regional_shape

    scratch, mesh = _create_geometry("AminateSheetComparison", native[0], native[1], om, cmds)
    try:
        actual_points, actual_faces = _geometry(mesh, om)
        native_triangles = _mesh_native_triangles(mesh, actual_faces)

        def project(samples, points, triangles):
            surface = SimpleNamespace(triangle_points=[tuple(points[v] for v in face) for face in triangles],
                                      triangle_arrays=None)
            projection = _Projection(surface, range(len(triangles)))
            distances = []
            for start in range(0, len(samples), 2048):
                if checkpoint:
                    checkpoint("Comparing surface error on this indexed sheet…")
                distances.extend(projection.nearest_batch(samples[start:start + 2048])[2])
            return distances

        return measure_regional_shape(positions, faces, original_polygons, actual_points, native_triangles,
                                      project, checkpoint)
    finally:
        if cmds.objExists(scratch):
            cmds.delete(scratch)


def _sheet_shape_summary(shape):
    return {key: value for key, value in (shape or {}).items() if key != "source_face_peaks"}


def _measured_native_retry(source, original, prepared, original_rims, positions, faces, weights,
                          witnesses, budget, multiplier, index, *, feature_tags, om, cmds, guided,
                          checkpoint, previous, measure, scene_span, contact_region=(), contact_collar_stitch=True,
                          shape_tolerances=None):
    from maya_retopology_regional_rebuild import regional_shape_improved

    tolerances = flow_tolerances(shape_tolerances)
    compare_rms = tolerances["rms_percent"] is not None
    final_pass = multiplier == 4
    peak_limit, rms_limit = shape_limits_world(scene_span, tolerances)
    witness_peak_limit = scene_span * tolerances["peak_percent"] / 100. if final_pass else None
    prior_shape = previous["shape"] if previous else None
    shape = None
    native = regional_scopes = regional = crease = None
    failures, trials = [], []

    def improved(current, previous, *, allow_equivalent=False):
        return regional_shape_improved(current, previous, scene_span, allow_equivalent=allow_equivalent,
                                       compare_rms=compare_rms)

    def within_shape_limits(fit):
        return (max(fit["source_peak_world"], fit["result_peak_world"]) <= peak_limit
                and max(fit["source_rms_world"], fit["result_rms_world"]) <= rms_limit)

    def evaluate(candidate, method):
        if candidate is None or measure is None:
            return None
        try:
            fit = measure(candidate)
        except (guided.RetopologyCancelled, guided._AutoTimeLimit):
            raise
        except (RuntimeError, ValueError) as error:
            trials.append({"method": method, "measurement_issue": str(error)})
            return None
        trials.append({"method": method, **_sheet_shape_summary(fit)})
        return fit

    preserved = None
    if positions and previous and prior_shape and (contact_region or witnesses and multiplier > 1):
        before = previous["regional"] or {}
        old_exact = set(before.get("regional_exact_source_faces", ())) if before.get("status") == "applied" else set()
        editable = set(contact_region or witnesses) - old_exact
        if editable and (not contact_region or contact_collar_stitch):
            stitched, scopes, preserved = _try_regional_sheet(
                source, original, original_rims, positions, faces, weights, editable, budget, index,
                feature_tags=feature_tags, om=om, cmds=cmds, guided=guided, checkpoint=checkpoint,
                witness_peaks=prior_shape["source_face_peaks"], peak_limit=witness_peak_limit,
                contact_collar=bool(contact_region), retained=previous)
            fit = evaluate(stitched, "retained_exterior_stitch")
            comparable = fit and improved(fit, prior_shape, allow_equivalent=bool(contact_region))
            if comparable and not contact_region and final_pass:
                comparable = within_shape_limits(fit)
            if comparable:
                status = "retained_contact_exterior_welded" if contact_region else "retained_shape_exterior_welded"
                return dict(native=stitched, scopes=scopes, regional=preserved, crease=None, shape=fit, failures=(),
                            decision=dict(status=status, previous=_sheet_shape_summary(prior_shape), trials=tuple(trials)))
            if stitched:
                preserved = dict(preserved, status="rejected",
                                 reason="The retained exterior did not satisfy the measured shape retry.",
                                 trial_shape=_sheet_shape_summary(fit))

    if contact_region:
        if not previous:
            raise ValueError("Contact repair requires the previously measured native sheet.")
        native, regional_scopes, regional = _try_regional_sheet(
            source, original, original_rims, positions, faces, weights, contact_region, budget, index,
            feature_tags=feature_tags, om=om, cmds=cmds, guided=guided, checkpoint=checkpoint, contact_collar=True)
        shape = evaluate(native, "contact_collar")
        if native and shape:
            candidate = dict(native=native, scopes=regional_scopes, regional=regional, crease=None, shape=shape)
            selected = "contact_collar_welded"
        else:
            candidate = dict(previous, contact_collar_trial=regional)
            selected = "retained_previous_after_contact_collar_decline"
        candidate.update(failures=(), decision={"status": selected, "previous": _sheet_shape_summary(prior_shape),
                                                "trials": tuple(trials), "retained_exterior_trial": preserved})
        return candidate

    if witnesses and multiplier > 1:
        previous_regional = (previous or {}).get("regional") or {}
        native, regional_scopes, regional = _try_regional_sheet(
            source, original, original_rims, positions, faces, weights, witnesses, budget, index,
            feature_tags=feature_tags, om=om, cmds=cmds, guided=guided, checkpoint=checkpoint,
            witness_peaks=prior_shape["source_face_peaks"] if prior_shape else None,
            peak_limit=witness_peak_limit,
            protected_witnesses=(previous_regional.get("regional_selected_witnesses", ())
                                 if previous_regional.get("status") == "applied" else ()))
        shape = evaluate(native, "regional")
        if native and prior_shape and (shape is None or not improved(shape, prior_shape)):
            regional = dict(regional, status="rejected",
                            reason="The welded regional trial did not improve the previous measured sheet.",
                            trial_shape=_sheet_shape_summary(shape))
            native = regional_scopes = shape = None
    if native is None or (final_pass and shape and not within_shape_limits(shape)):
        keys = guided._retopology_feature_edges(original) if feature_tags else set()
        ordinary_crease = None
        fallback_keys = set()
        if witnesses:
            from maya_retopology_global_fit import select_source_crease_chains

            creases, ordinary_crease = select_source_crease_chains(positions, faces, witnesses,
                                                                  polygon_ids=[polygon for polygon, _ in weights],
                                                                  checkpoint=checkpoint)
            keys.update(creases)
        elif feature_tags:
            from maya_retopology_global_fit import source_crease_seeds

            creases, chains = source_crease_seeds(positions, faces, [polygon for polygon, _ in weights],
                                                 checkpoint=checkpoint)
            ordinary_crease = dict(initial_seed_chains=len(chains), initial_seed_edges=len(creases))
            fallback_keys = keys.copy()
            keys.update(creases)
        ordinary, failures = _try_native_sheet(original, prepared, positions, faces, original_rims, budget, keys, index,
                                              om=om, cmds=cmds, guided=guided, checkpoint=checkpoint,
                                              fallback_keys=fallback_keys)
        ordinary_shape = evaluate(ordinary, "whole_sheet")
        if native is None or (ordinary_shape and improved(ordinary_shape, shape)):
            native, shape, crease = ordinary, ordinary_shape, ordinary_crease
            if regional_scopes is not None:
                regional = dict(regional, status="rejected",
                                reason="The full sheet measured better than the regional trial.")
                regional_scopes = None
    trial_regional = regional
    if previous and (native is None or shape is None or not improved(shape, prior_shape)):
        candidate = dict(previous)
        selected = "retained_previous"
        if trial_regional:
            selected_regional = candidate["regional"]
            if selected_regional:
                candidate["regional"] = dict(selected_regional, retry_regional_trial=trial_regional)
            else:
                candidate["regional"] = dict(trial_regional, fallback="previous_measured_sheet")
    else:
        selected = "rebuilt"
        candidate = dict(native=native, scopes=regional_scopes, regional=regional, crease=crease, shape=shape)
    candidate.update(failures=failures, decision={"status": selected, "previous": _sheet_shape_summary(prior_shape),
                                                 "trials": tuple(trials), "retained_exterior_trial": preserved})
    return candidate


def _lift_global_guides(source, candidate, result_scopes, fields, checkpoint):
    from maya_retopology_global_transfer import GlobalSurfaceCorrespondence

    mapping = GlobalSurfaceCorrespondence(source, candidate, result_scopes, checkpoint)
    rows, anchors = mapping.map_vertices()
    source_faces = mapping.source.layout.owners
    source_neighbors = defaultdict(set)
    for linked in _edge_faces(mapping.source.layout.polygons).values():
        for face in linked:
            source_neighbors[face].update(linked)
    target_faces_by_source_polygon = defaultdict(set)
    for face_id, face in enumerate(mapping.target.layout.polygons):
        for vertex in face:
            target_faces_by_source_polygon[source_faces[anchors[vertex]]].add(face_id)
    projected = {}
    lifted = []
    for values, levels, *scopes in fields:
        # Several nearby contour proposals can share the same original scalar column.
        key = id(values)
        if key not in projected:
            valid = len(values) == len(mapping.source.points) and all(map(isfinite, values))
            scalars = tuple(fsum(values[v] * weight for v, weight in row) for row in rows) if valid else None
            projected[key] = (values, scalars)
        _, scalars = projected[key]
        if scalars is None:
            # Keep each generated report tied to the original guide position.
            lifted.append(((), levels))
            continue
        if scopes:
            core = frozenset(scopes[0])
            region = core.union(face for polygon in core for face in source_neighbors[polygon])
            allowed = {face for polygon in region for face in target_faces_by_source_polygon[polygon]}
            lifted.append((scalars, levels, allowed, *scopes[1:]))
        else:
            lifted.append((scalars, levels))
    return lifted


def _guide_sheet_ids(incidence, count):
    neighbors = [[] for _ in range(count)]
    for linked in incidence.values():
        if len(linked) == 2:
            a, b = linked
            neighbors[a].append(b)
            neighbors[b].append(a)
    sheet_ids = [-1] * count
    for seed in range(count):
        if sheet_ids[seed] != -1:
            continue
        sheet_ids[seed] = seed
        pending = [seed]
        while pending:
            for face in neighbors[pending.pop()]:
                if sheet_ids[face] == -1:
                    sheet_ids[face] = seed
                    pending.append(face)
    return sheet_ids


def _opening_feature_fields(points, triangles, polygons, incidence, sheet_ids, checkpoint):
    """Find three nearby nested contour rows backed by an unambiguous physical rim."""
    from maya_retopology_feature_guides import _distances, _levels
    from maya_retopology_triangle_refinement import _level_cycles

    regions = defaultdict(list)
    for face, index in enumerate(sheet_ids):
        regions[index].append(face)
    openings = []
    for index, faces in regions.items():
        try:
            rims = _boundary_cycles([triangles[i] for i in faces])
        except ValueError:
            continue
        for rim in rims:
            if len(rim) >= 6 and all(len(incidence[edge]) == 1 for edge in _face_edges(rim)):
                openings.append((index, rim))
    fields, graphs = [], {}
    ordered = sorted(openings, key=lambda row: (len(row[1]), min(row[1]), row[0]))[:8]
    for index, rim in ordered:
        if checkpoint:
            checkpoint("Tracing three contour rows from an indexed opening…")
        lengths = [dist(points[a], points[b]) for a, b in zip(rim, rim[1:] + rim[:1])]
        spacing, perimeter = median(lengths), fsum(lengths)
        if spacing <= 0. or max(lengths) > 3. * spacing:
            continue
        if index not in graphs:
            source_faces = regions[index]
            local_triangles = [triangles[i] for i in source_faces]
            graph = [[] for _ in points]
            for a, b in _edge_faces(local_triangles):
                length = dist(points[a], points[b])
                if length and len(incidence[a, b]) <= 2:
                    graph[a].append((b, length))
                    graph[b].append((a, length))
            graphs[index] = graph, local_triangles, [polygons[i] for i in source_faces]
        graph, local_triangles, local_owners = graphs[index]
        distances = _distances(graph, rim)
        finite = [value for value in distances if isfinite(value)]
        targets = tuple(spacing * step for step in (.7, 1.4, 2.1))
        levels = _levels(finite, targets, spacing * .13)
        if len(levels) != 3:
            continue
        far = max(finite) + max(1., spacing)
        values = tuple(value if isfinite(value) else far for value in distances)
        paths, scope = [], set()
        for level in levels:
            cycles = list(_level_cycles(local_triangles, incidence, values, level, checkpoint))
            if len(cycles) != 1:
                break
            cycle, = cycles
            if len(cycle) < 6:
                break
            path = tuple(_interpolate(points[a], points[b], (level - values[a]) / (values[b] - values[a]))
                         for (a, b), _, _ in cycle)
            if not .75 < fsum(dist(a, b) for a, b in zip(path, path[1:] + path[:1])) / perimeter < 1.25:
                break
            scope.update(local_owners[face] for _, _, face in cycle)
            paths.append(path)
        if len(paths) == 3:
            fields.append((values, levels, frozenset(scope), tuple(paths), False, "indexed_opening"))
    return tuple(fields)


def build_global_feature_fields(points, triangles, *, influence_fields=(), polygon_ids=None, checkpoint=None):
    """Propose closed, localized three-row collars from the original indexed surface."""
    from maya_retopology_feature_guides import _levels, build_feature_fields
    from maya_retopology_triangle_refinement import _level_cycles

    if not len(points) or not len(triangles):
        return ()
    polygons = tuple(range(len(triangles))) if polygon_ids is None else tuple(polygon_ids)
    if len(polygons) != len(triangles):
        raise ValueError("Each original guide triangle needs one source polygon ID.")
    incidence = _edge_faces(triangles)
    sheet_ids = _guide_sheet_ids(incidence, len(triangles))
    sheet_vertices = defaultdict(set)
    for triangle, sheet in zip(triangles, sheet_ids, strict=True):
        sheet_vertices[sheet].update(triangle)
    signals = [tuple(map(float, weights)) for weights in influence_fields]
    signals = [weights for weights in signals if len(weights) == len(points)
               and all(isfinite(weight) and 0. <= weight <= 1. for weight in weights)
               and any(weights)]
    active = [{v for v, weight in enumerate(weights) if weight > .025} for weights in signals]
    overlaps = [set() for _ in signals]
    for a, support in enumerate(active):
        for b in range(a):
            if len(support & active[b]) >= 3:
                overlaps[a].add(b)
                overlaps[b].add(a)
    groups = {(i,) for i in range(len(signals))}
    for start in range(len(signals)):
        for end in range(start + 2, min(len(signals), start + 4) + 1):
            group = set(range(start, end))
            if all(overlaps[i] & group for i in group):
                groups.add(tuple(sorted(group)))
        nearest = sorted(overlaps[start], key=lambda i: (-len(active[start] & active[i]), i))[:3]
        for count in range(1, len(nearest) + 1):
            groups.add(tuple(sorted([start] + nearest[:count])))

    profiles = []
    for group in sorted(groups):
        values = tuple(min(1., fsum(weights)) for weights in zip(*(signals[i] for i in group)))
        transition = sum(.05 < value < .95 for value in values)
        if transition >= 6 and min(values) < .2 and max(values) > .5:
            profiles.append((transition, group, values))
    profiles.sort(key=lambda row: (-row[0], row[1]))
    singles = [row for row in profiles if len(row[1]) == 1][:12]
    grouped = [row for row in profiles if len(row[1]) > 1][:20]
    proposals = []
    bounds = _bounds(points)
    articulation_width = .12 * dist(bounds[:3], bounds[3:])
    for _, _, values in grouped + singles:
        if checkpoint:
            checkpoint("Finding closed skin-weight collars on the original surface…")
        levels = _levels(values, tuple(.1 + i / 80 for i in range(65)), .004)
        full_transition = {sheet for sheet, vertices in sheet_vertices.items()
                           if min(values[v] for v in vertices) <= .05 and max(values[v] for v in vertices) >= .95}
        scoped_triangles, owners, domains = [], [], []
        for face, triangle in enumerate(triangles):
            lo, _, hi = sorted(values[v] for v in triangle)
            if lo < hi and hi > .095 and lo < .905:
                scoped_triangles.append(triangle)
                owners.append(polygons[face])
                domains.append(sheet_ids[face])
        contours = []
        for level in levels:
            ring_rows = []
            for ring in _level_cycles(scoped_triangles, incidence, values, level, checkpoint):
                if len(ring) < 6:
                    continue
                sheets = {domains[face] for _, _, face in ring}
                if len(sheets) != 1:
                    continue
                path = [_interpolate(points[a], points[b], (level - values[a]) / (values[b] - values[a]))
                        for (a, b), _, _ in ring]
                perimeter = fsum(dist(a, b) for a, b in zip(path, path[1:] + path[:1]))
                centre = tuple(fsum(axis) / len(path) for axis in zip(*path))
                ring_rows.append((perimeter, centre, frozenset(owners[face] for _, _, face in ring),
                                  tuple(path), next(iter(sheets))))
            contours.append(ring_rows)

        ranked = []
        for spacing in (1, 2, 4, 8):
            for i in range(spacing, len(levels) - spacing):
                lower = contours[i - spacing]
                upper = contours[i + spacing]
                for length, centre, scope, path, sheet in contours[i]:
                    if length <= 0.:
                        continue
                    def compatible(rows):
                        return min((row for row in rows if row[4] == sheet and .7 < row[0] / length < 1.4
                                    and dist(centre, row[1]) < .12 * length),
                                   key=lambda row: (-len(scope & row[2]), dist(centre, row[1])), default=None)

                    a, b = compatible(lower), compatible(upper)
                    if not a or not b:
                        continue
                    picked = (levels[i - spacing], levels[i], levels[i + spacing])
                    if picked[-1] - picked[0] > spacing * .036:
                        continue
                    complete = scope | a[2] | b[2]
                    drift = (dist(centre, a[1]) + dist(centre, b[1])) / length
                    if .006 <= drift <= .2:
                        score = abs(drift - .065) + abs(a[0] - b[0]) / length + .2 * abs(levels[i] - .5)
                        width_penalty = .12 * articulation_width / (articulation_width + length)
                        ranked.append((score, width_penalty, picked, complete, (a[3], path, b[3]),
                                       sheet in full_transition))
        choices = []
        for score, width_penalty, picked, scope, paths, confirmed in sorted(
                ranked, key=lambda row: (row[0] + row[1], row[2], min(row[3]))):
            if len(choices) == 3:
                break
            if any(len(scope & prior) > .5 * min(len(scope), len(prior)) for prior in choices):
                continue
            choices.append(scope)
            proposals.append((score + width_penalty, values, picked, scope, paths, confirmed))

    ranked = sorted(proposals, key=lambda row: (row[0], row[2], min(row[3])))
    selected = []
    alternates = []
    selected_scopes = []
    for _, values, picked, scope, paths, confirmed in ranked:
        row = (values, picked, scope, paths, False, "skin_weight_transition") if confirmed else (
            values, picked, scope, paths)
        if any(len(scope & prior) >= .65 * min(len(scope), len(prior)) for prior in selected_scopes):
            alternates.append(row)
            continue
        selected.append(row)
        selected_scopes.append(scope)
    # Give different indexed regions a first attempt before testing a nearby backup.
    # Transfer and corridor fitting can reject one side of a narrow source band.
    for row in alternates:
        scope = row[2]
        if len(selected) >= 64:
            break
        if sum(len(scope & prior) >= .65 * min(len(scope), len(prior)) for prior in selected_scopes) < 2:
            selected.append(row)
            selected_scopes.append(scope)
    intrinsic = build_feature_fields(points, triangles, influence_fields=signals, checkpoint=checkpoint)
    openings = _opening_feature_fields(points, triangles, polygons, incidence, sheet_ids, checkpoint)
    return tuple(selected[:64]) + openings + tuple(intrinsic)


def _cached_global_feature_fields(points, triangles, influence_fields, polygon_ids, cache, checkpoint):
    if cache is None:
        return build_global_feature_fields(points, triangles, influence_fields=influence_fields,
                                           polygon_ids=polygon_ids, checkpoint=checkpoint)
    key = (tuple(tuple(point) for point in points), tuple(tuple(face) for face in triangles),
           tuple(tuple(map(float, weights)) for weights in influence_fields), tuple(polygon_ids))
    entry = cache.get("global_feature_fields")
    if entry is not None and entry[0] == key:
        return entry[1]
    source_points, source_triangles, weights, owners = key
    fields = build_global_feature_fields(source_points, source_triangles, influence_fields=weights,
                                         polygon_ids=owners, checkpoint=checkpoint)
    cache["global_feature_fields"] = (key, fields)
    return fields


def _exact_guide_retry(points, faces, original_points, original_triangles, origins, native_ids,
                       polygons, uv_sets, materials, requested, influences, automatic_offset, checkpoint,
                       *, uv_coordinates=None, resolutions=None, uv_tolerance=.001, roundoff=0.,
                       source_motion_samples=None):
    from maya_retopology_exact_guide_sheet import build_exact_guide_sheet, repaired_sheet_corner_sources

    source_rows, sheet_uv = repaired_sheet_corner_sources(
        points, faces, original_points, original_triangles, origins, uv_sets)

    def lift(values):
        return tuple(fsum(values[v] * weight for v, weight in row) for row in source_rows)

    sheet_scope = frozenset(polygons)
    fields, identifiers, authored_paths = [], [], []
    for name, field in enumerate(requested):
        if len(field) < 2:
            continue
        values, levels = field[0], tuple(field[1])
        scope = sheet_scope if len(field) < 3 or field[2] is None else sheet_scope.intersection(field[2])
        fixed_path = len(field) > 4 and field[3] and field[4]
        if (scope and len(field) > 3 and field[2] is not None and field[3] and len(values) == len(original_points)
                and len(levels) == 3 and all(map(isfinite, values))):
            authored_paths.append((name, (lift(values), levels, scope, *field[3:])))
        if (scope and not fixed_path and len(values) == len(original_points) and all(map(isfinite, values))
                and levels and tuple(sorted(set(levels))) == levels and all(map(isfinite, levels))):
            fields.append((lift(values), levels, scope))
            identifiers.append(name)

    def fit_band(index, field, *, generated):
        from maya_retopology_pose_band_adapter import build_pose_band_candidate

        if checkpoint:
            checkpoint("Fitting three closed rows to the measured surface region…")
        numeric_uvs = {}
        if uv_coordinates:
            for (name, axes), corners in zip(uv_coordinates.items(), sheet_uv, strict=True):
                if all(corners):
                    numeric_uvs[name] = [tuple(tuple(fsum(axis[v] * w for v, w in row) for axis in axes)
                                                    for row in face) for face in corners]
        motion = source_motion_samples() if source_motion_samples is not None else None
        poses = []
        if motion is not None:
            for pose in motion.points:
                if len(pose) != len(original_points):
                    raise ValueError("A sampled animation frame changed the original indexed vertex count.")
                poses.append([tuple(fsum(pose[v][axis] * weight for v, weight in row) for axis in range(3))
                              for row in source_rows])
        band = build_pose_band_candidate(
            points, faces, polygons, field, native_triangle_ids=native_ids, face_uv_corners=sheet_uv,
            face_materials=materials, source_uv_corners=numeric_uvs, texture_dimensions=resolutions, pose_points=poses,
            roundoff=roundoff, slide_limit=None, uv_tolerance_texels=uv_tolerance, checkpoint=checkpoint)
        mode = "automatic_landmark" if generated else "artist_guided"
        if len(field) > 5 and field[5] == "marked_bend_annulus":
            mode = "marked_bend_proposed_rows"
        band.quality.update(guide_mode=mode, sheet_repair_method="fitted_three_row_band")
        if motion is not None:
            band.quality["source_animation_samples"] = motion.quality
        return band, (field,), (index,), (field,) if generated else ()

    fit_issue = None
    if len(authored_paths) == 1 and len(faces) >= 4:
        # Preserve a marked region before spending the retry on lower-priority inferred guides.
        index, field = authored_paths[0]
        try:
            return fit_band(index, field, generated=False)
        except ValueError as issue:
            fit_issue = str(issue)
    weights = tuple(lift(column) for column in (() if influences is None else influences)
                    if len(column) == len(original_points)
                    and all(isfinite(weight) and 0. <= weight <= 1. for weight in column))
    automatic = build_global_feature_fields(points, faces, influence_fields=weights, polygon_ids=polygons,
                                            checkpoint=checkpoint)
    fields.extend(automatic)
    identifiers.extend(range(automatic_offset, automatic_offset + len(automatic)))
    if not fields:
        if fit_issue:
            raise ValueError(fit_issue)
        raise ValueError("No measured feature guide is available on this indexed sheet.")
    try:
        candidate = build_exact_guide_sheet(points, faces, polygons, fields, native_triangle_ids=native_ids,
                                            face_uv_corners=sheet_uv, face_materials=materials, checkpoint=checkpoint)
    except ValueError as original:
        landmark = next((f for f in automatic if len(f) > 5 and f[5] in
                         {"indexed_opening", "skin_weight_transition"}), None)
        if authored_paths or landmark is None:
            raise
        try:
            return fit_band(automatic_offset, landmark, generated=True)
        except ValueError as fitted:
            raise ValueError(f"{original} Three-row landmark retry: {fitted}") from fitted
    if fit_issue:
        candidate.quality["fitted_guide_decline"] = fit_issue
    return candidate, tuple(fields), tuple(identifiers), automatic


def _exact_guide_corridors(candidate, fields, identifiers, offset):
    """Convert complete unambiguous guide rows to assembled vertex indices."""
    by_level = defaultdict(list)
    for loop in candidate.guide_loops:
        for guide, level in loop.guide_levels:
            by_level[guide, level].append(loop.vertices)
    corridors = []
    for local, (guide, field) in enumerate(zip(identifiers, fields, strict=True)):
        requested = field[1]
        matches = [by_level[local, level] for level in requested]
        if len(requested) != 3 or any(len(rows) != 1 for rows in matches):
            continue
        loops = tuple(tuple(v + offset for v in rows[0]) for rows in matches)
        if len({v for loop in loops for v in loop}) != sum(map(len, loops)):
            continue
        corridors.append(dict(guide=guide, loops=loops, method=candidate.quality.get(
            "sheet_repair_method", "owner_internal_exact_sheet")))
    return corridors


def _compose_exact_corner_sources(face_weights, prepared_origins, offset):
    """Compose each guide corner through the prepared triangle into the original native order."""
    result = {}
    for face, corners in enumerate(face_weights, offset):
        samples = []
        for prepared, weights in corners:
            original, prepared_corners = prepared_origins[prepared]
            barycentrics = tuple(fsum(weight * coefficient for weight, coefficient in
                                     zip(weights, axis, strict=True))
                                 for axis in zip(*prepared_corners, strict=True))
            samples.append((original, barycentrics))
        result[face] = tuple(samples)
    return result


def _remap_exact_corner_sources(rows, old_points, old_faces, points, faces, parents):
    """Carry certified samples through face reindexing when all ordered corners survive."""
    if not rows:
        return rows
    children = Counter(parents)
    remapped = {}
    for new, (face, owner) in enumerate(zip(faces, parents, strict=True)):
        if owner not in rows or children[owner] != 1:
            continue
        if tuple(old_points[v] for v in old_faces[owner]) == tuple(points[v] for v in face):
            remapped[new] = rows[owner]
    return remapped


def _remap_exact_guide_corridors(corridors, before, after, parents):
    if not corridors:
        return corridors
    requested = {v for report in corridors for loop in report["loops"] for v in loop}
    mapped, ambiguous = {}, set()
    for new, old in zip(after, parents, strict=True):
        for a, b in zip(before[old], new, strict=True):
            if a in requested and mapped.setdefault(a, b) != b:
                ambiguous.add(a)
    certified = mapped.keys() - ambiguous
    return [dict(report, loops=tuple(tuple(mapped[v] for v in loop) for loop in report["loops"]))
            for report in corridors if all(v in certified for loop in report["loops"] for v in loop)]


def rebuild_global_geometry(source, name, target_faces, *, feature_tags=True, checkpoint=None, sheet_density=None,
                            exact_sheet_ids=(), feature_fields=(), feature_influences=None,
                            source_feature_cache=None, crease_witnesses=None, contact_collars=None,
                            contact_collar_stitch=True, shape_tolerances=None, texture_resolutions=None,
                            source_motion_samples=None):
    """Return independent, measured native topology and exact source-sheet constraints.

    The returned mesh owns fresh connectivity only. Call the separate surface
    transfer and validation route before using it as a fidelity-preserving result.
    Sheet overrides use the lowest original polygon ID in each repaired sheet.
    Explicit guides use original vertex order, three levels, and optional polygon scope and ordered source paths.
    A fifth true value preserves every supplied sample and refuses a resampled substitute.
    Pass original vertex skin-weight columns to enable automatic articulation fields.
    A caller-owned cache keeps source guides and the better measured sheet from this command's retries.
    Witnessed sheets retried at higher density can weld exact source regions into a new quad exterior.
    The final shape retry uses the requested peak and RMS limits as percentages of the source diagonal.
    Contact collars specify exact original owners on an already measured native sheet.
    Measured exact-sheet overrides may use owner-internal guide rows while retaining exact-source classification.
    The exact corner table stores original flattened Maya triangle ordinals and barycentrics in output face order.
    """
    import maya.api.OpenMaya as om
    import maya.cmds as cmds
    import maya_guided_quadrangulation as guided
    from maya_retopology_materials import face_materials

    if not isinstance(target_faces, int) or target_faces < 4:
        raise ValueError("Choose at least four target quads for global retopology.")
    mesh = source if isinstance(source, om.MFnMesh) else guided._mesh(source)
    if guided._mesh_issues(mesh.fullPathName())["overlaps"]:
        raise ValueError("Remove source faces that duplicate indexed edges before global retopology.")
    source_points, _ = _geometry(mesh, om)
    native_retry_cache = (source_feature_cache.setdefault("native_sheet_retries", {})
                          if source_feature_cache is not None else None)
    bounds = _bounds(source_points)
    scene_span = dist(bounds[:3], bounds[3:])
    shape_tolerances = flow_tolerances(shape_tolerances)
    original_triangles, origins = guided._triangulate_source(mesh)
    requested_feature_fields = tuple(feature_fields)
    feature_fields = requested_feature_fields
    if feature_influences is not None:
        feature_influences = tuple(map(tuple, feature_influences))
        feature_fields += _cached_global_feature_fields(
            source_points, original_triangles, feature_influences, tuple(face for face, _, _ in origins),
            source_feature_cache, checkpoint)
    uv_sets = []
    uv_coordinates = {}
    for uv_name in mesh.getUVSetNames():
        corners = list(guided._uv_face_ids(mesh, uv_name))
        uv_sets.append([tuple(corners[face][i] for i in ids) if corners[face] else ()
                        for face, _, ids in origins])
    materials = face_materials(mesh, checkpoint=checkpoint)
    points, triangles, provenance = repair_triangles(source_points, original_triangles, face_uv_corners=uv_sets,
                                                     face_materials=[materials[face] for face, _, _ in origins])
    sheets = sorted(connected_sheets(triangles), key=len, reverse=True)
    face_counts = [len(sheet) for sheet in sheets]
    areas = _sheet_areas(points, triangles, sheets)
    budgets = _sheet_budgets(areas, face_counts, target_faces)
    source_weights = list(guided._source_polygon_weights(provenance, origins))
    sheet_ids = [min(source_weights[f][0] for f in sheet) for sheet in sheets]
    sheet_id_counts = Counter(sheet_ids)
    density = dict(sheet_density or {})
    exact_sheet_ids = frozenset(exact_sheet_ids)
    contact_collars = contact_collars or {}
    if (set(density) | exact_sheet_ids | contact_collars.keys()) - set(sheet_ids):
        raise ValueError("A requested retopology override does not match an original indexed surface sheet.")
    if exact_sheet_ids & contact_collars.keys():
        raise ValueError("An exact source sheet has no regenerated contact collar to repair.")
    if sheet_ids[0] in exact_sheet_ids:
        raise ValueError("The main surface sheet must have fresh topology.")
    if any(type(multiplier) is not int or not 1 <= multiplier <= 4 for multiplier in density.values()):
        raise ValueError("A sheet density multiplier must be an integer from one to four.")
    selection = om.MGlobal.getActiveSelectionList()
    result_points, result_faces, result_scopes = [], [], []
    result_native = []
    exact_corner_sources = {}
    sheet_reports, exact_corridors, exact_automatic_fields = [], [], []
    output = None
    opening_count = tagged_edges = 0
    try:
        for i, (sheet, budget, sheet_id) in enumerate(zip(sheets, budgets, sheet_ids), 1):
            multiplier = density.get(sheet_id, 1)
            budget *= multiplier
            if checkpoint:
                message = f"Rebuilding independent surface sheet {i} of {len(sheets)}…"
                if hasattr(checkpoint, "counted"):
                    checkpoint.counted(message, i - 1, len(sheets))
                else:
                    checkpoint(message)
            vertices = sorted({v for face in sheet for v in triangles[face]})
            indices = {v: j for j, v in enumerate(vertices)}
            local_faces = [tuple(indices[v] for v in triangles[f]) for f in sheet]
            weights = [source_weights[f] for f in sheet]
            source_polygons = [face for face, _ in weights]
            positions = [points[v] for v in vertices]
            prepared = guided._make_weighted_copy(mesh, "AminateGlobalSheet", positions, local_faces, weights)
            try:
                original = guided._mesh(prepared)
                original_rims = guided._open_rims(original, require_cycles=True)
                opening_count += len(original_rims)
                native_result, failures = None, []
                crease_report = regional_report = regional_scopes = retry_decision = collar_trial = exact_trial = None
                if sheet_id in exact_sheet_ids:
                    failures = ["exact refinement requested after measured surface mismatch"]
                elif len(local_faces) >= 4:
                    witnesses = (crease_witnesses or {}).get(sheet_id, ())
                    contact_region = tuple(contact_collars.get(sheet_id, ()))
                    previous = measure = None
                    request = (budget, tuple(sorted(witnesses)), contact_region,
                               bool(contact_region and contact_collar_stitch),
                               shape_tolerances["peak_percent"], shape_tolerances["rms_percent"])
                    if native_retry_cache is not None:
                        key = sheet_id, bool(feature_tags)
                        signature = tuple(positions), tuple(local_faces), tuple(source_polygons)
                        entry = native_retry_cache.get(key)
                        if entry and entry["source"] == signature:
                            previous = entry["candidate"]

                        def measure(candidate):
                            return _measure_sheet_candidate(positions, local_faces, source_polygons, candidate,
                                                            om=om, cmds=cmds, checkpoint=checkpoint)

                    if previous and entry["request"] == request:
                        choice = dict(previous, decision={"status": "reused_unchanged_request",
                                                          "previous": _sheet_shape_summary(previous["shape"]),
                                                          "trials": ()})
                    else:
                        choice = _measured_native_retry(
                            mesh, original, prepared, original_rims, positions, local_faces, weights,
                            witnesses, budget, multiplier, i, feature_tags=feature_tags, om=om, cmds=cmds,
                            guided=guided, checkpoint=checkpoint, previous=previous, measure=measure,
                            scene_span=scene_span, contact_region=contact_region,
                            contact_collar_stitch=contact_collar_stitch, shape_tolerances=shape_tolerances)
                        if native_retry_cache is not None and choice["native"] and choice["shape"]:
                            native_retry_cache[key] = {"source": signature, "request": request, "candidate": choice}
                    native_result, failures = choice["native"], choice["failures"]
                    regional_scopes, regional_report = choice["scopes"], choice["regional"]
                    crease_report, retry_decision = choice["crease"], choice["decision"]
                    collar_trial = choice.get("contact_collar_trial")
                else:
                    failures = ["fewer than four source triangles"]
                if native_result is None:
                    exact_candidate = None
                    if sheet_id in exact_sheet_ids and sheet_id_counts[sheet_id] != 1:
                        exact_trial = dict(status="declined", reason="The measured sheet ID matches multiple indexed sides.")
                    elif sheet_id in exact_sheet_ids:
                        if checkpoint:
                            checkpoint("Trying exact guide rows on the measured source sheet…")
                        try:
                            if uv_sets and not uv_coordinates:
                                uv_coordinates = {name: mesh.getUVs(name) for name in mesh.getUVSetNames()}
                            exact_candidate, local_fields, ids, local_automatic = _exact_guide_retry(
                                positions, local_faces, source_points, original_triangles,
                                [provenance[f] for f in sheet], sheet, source_polygons, uv_sets,
                                [materials[face] for face in source_polygons], requested_feature_fields,
                                feature_influences, len(feature_fields) + len(exact_automatic_fields), checkpoint,
                                uv_coordinates=uv_coordinates,
                                resolutions=texture_resolutions, uv_tolerance=shape_tolerances["uv_texels"],
                                roundoff=max(scene_span * 1e-8, 1e-10), source_motion_samples=source_motion_samples)
                        except ValueError as error:
                            exact_trial = dict(status="declined", reason=str(error))
                    if exact_candidate is None:
                        candidate_points, candidate_faces, scopes = _exact_sheet(
                            positions, local_faces, source_polygons)
                    else:
                        candidate_points, candidate_faces = exact_candidate.points, exact_candidate.quads
                        scopes = [frozenset((owner,)) for owner in exact_candidate.polygon_owners]
                        exact_corner_sources.update(_compose_exact_corner_sources(
                            exact_candidate.face_weights, provenance, len(result_faces)))
                        exact_corridors.extend(_exact_guide_corridors(
                            exact_candidate, local_fields, ids, len(result_points)))
                        exact_automatic_fields.extend(local_automatic)
                        exact_trial = dict(exact_candidate.quality)
                        exact_trial.pop("feature_flow_loops")
                        exact_trial.update(status="applied", ordered_rows=tuple(
                            dict(guide_levels=tuple((ids[guide], level) for guide, level in row.guide_levels),
                                 edges=len(row.vertices), native_triangles=len(row.native_triangle_ids),
                                 perimeter_world=row.perimeter, shortest_edge_world=row.shortest_edge,
                                 longest_edge_world=row.longest_edge, incident_quads=row.incident_quad_count,
                                 distorted_incident_quads=row.distorted_incident_quad_count)
                            for row in exact_candidate.guide_loops))
                    opening_bound = movement = 0.
                    longitudinal = False
                    opening_quads = 0
                    native_source_area = native_source_triangles = native_quads = 0
                else:
                    candidate_points, candidate_faces, tag_count, opening_bound, movement, longitudinal, opening_quads = native_result
                    if regional_scopes is not None:
                        scopes = regional_scopes
                        native_source_area = regional_report["regional_native_area_world"]
                        native_source_triangles = regional_report["regional_native_source_triangles"]
                        native_quads = regional_report["regional_native_quads"]
                    else:
                        scopes = [frozenset(source_polygons)] * len(candidate_faces)
                        native_source_area = areas[i - 1]
                        native_source_triangles = len(local_faces)
                        native_quads = len(candidate_faces)
                    tagged_edges += tag_count
                if regional_report and regional_report["status"] == "rejected" and "fallback" not in regional_report:
                    regional_report = dict(regional_report,
                                           fallback="full_native_sheet" if native_result else "exact_whole_sheet")
                bounds_error = max(abs(a - b) for a, b in zip(_bounds(positions), _bounds(candidate_points)))
                row_report = audit_global_rows(candidate_points, candidate_faces, checkpoint=checkpoint)
                sheet_reports.append(dict(sheet=i, source_sheet_id=sheet_id, native=bool(native_result),
                                          source_triangles=len(local_faces), target_quads=budget,
                                          area=areas[i - 1], openings=len(original_rims), bounds_error=bounds_error,
                                          native_source_area=native_source_area, native_source_triangles=native_source_triangles,
                                          native_quads=native_quads, regional_repair=regional_report,
                                          native_retry_choice=retry_decision,
                                          regional_contact_collar_trial=collar_trial,
                                          exact_guide_retry=exact_trial,
                                          crease_repair=crease_report, feature_tags_used=tag_count if native_result else 0,
                                          opening_refinement_added_quads=opening_quads,
                                          opening_error_bound=opening_bound, max_refit_movement=movement,
                                          longitudinal_refit=longitudinal, native_issues=tuple(failures), **row_report))
                offset = len(result_points)
                result_points.extend(candidate_points)
                result_faces.extend(tuple(v + offset for v in face) for face in candidate_faces)
                result_scopes.extend(scopes)
                native_ids = regional_report.get("regional_native_face_ids") if regional_scopes is not None else None
                native_ids = range(native_quads) if native_ids is None else set(native_ids)
                result_native.extend(face in native_ids for face in range(len(candidate_faces)))
            finally:
                if cmds.objExists(prepared):
                    cmds.delete(prepared)
        native_sheets = [report for report in sheet_reports if report["native"]]
        native_area = fsum(report["native_source_area"] for report in native_sheets) / fsum(areas)
        native_triangles = sum(report["native_source_triangles"] for report in native_sheets) / len(triangles)
        if not sheet_reports[0]["native"] or min(native_area, native_triangles) < MINIMUM_FRESH_SOURCE_FRACTION:
            failed = ", ".join(f"{report['sheet']} ({'; '.join(report['native_issues'])})"
                               for report in sheet_reports if not report["native"])
            raise ValueError(f"Global retopology rebuilt {native_area:.1%} of source area and "
                             f"{native_triangles:.1%} of source triangles. The main sheet and at least "
                             f"80% of both measures must have fresh topology. Failed sheets: {failed}.")
        output, candidate = _create_geometry(name, result_points, result_faces, om, cmds)
        assembled_points, assembled_faces = _geometry(candidate, om)
        if assembled_faces != result_faces or len(assembled_points) != len(result_points):
            raise ValueError("Maya changed rebuilt face indexing while assembling the sheets.")
        rounding = max(dist(a, b) for a, b in zip(assembled_points, result_points))
        conflicts = _native_diagonal_conflicts(candidate, assembled_faces)
        if conflicts:
            if checkpoint:
                checkpoint("Repairing local quad tessellation conflicts…")
            result_points, result_faces, owners = _inset_quads(assembled_points, assembled_faces, conflicts)
            exact_corner_sources = _remap_exact_corner_sources(
                exact_corner_sources, assembled_points, assembled_faces, result_points, result_faces, owners)
            result_scopes = [result_scopes[i] for i in owners]
            result_native = [result_native[i] for i in owners]
            cmds.delete(output)
            output, candidate = _create_geometry(name, result_points, result_faces, om, cmds)
            assembled_points, assembled_faces = _geometry(candidate, om)
            if (assembled_faces != result_faces or len(assembled_points) != len(result_points)
                    or _native_diagonal_conflicts(candidate, assembled_faces)):
                raise ValueError("Maya retained a conflicting internal diagonal after local quad repair.")
            rounding += max(dist(a, b) for a, b in zip(assembled_points, result_points))
            offset = result_offset = 0
            for report in sheet_reports:
                original_count = report["global_quad_faces"]
                fixed = sum(offset <= face < offset + original_count for face in conflicts)
                count = original_count + 4 * fixed
                if fixed:
                    report.update(audit_global_rows(assembled_points, assembled_faces[result_offset:result_offset + count],
                                                    checkpoint=checkpoint))
                    report["native_quads"] = sum(result_native[result_offset:result_offset + count])
                    report["diagonal_repairs"] = fixed
                offset += original_count
                result_offset += count
        corridors, corridor_issue = [], None
        if feature_fields:
            lifted = _lift_global_guides(mesh, candidate, result_scopes, feature_fields, checkpoint)
            native_rows = _mesh_native_triangles(candidate, assembled_faces)
            editable = {i for i, (scope, native) in enumerate(zip(result_scopes, result_native))
                        if native and len(scope) > 1}
            points, faces, parents, inserted = insert_feature_corridors(
                assembled_points, assembled_faces, native_rows, lifted, allowed_faces=editable, checkpoint=checkpoint)
            if inserted:
                trial = None
                try:
                    trial, trial_mesh = _create_geometry("AminateGlobalCorridors", points, faces, om, cmds)
                    readback_points, readback_faces = _geometry(trial_mesh, om)
                    if (readback_faces != faces or len(readback_points) != len(points)
                            or _native_diagonal_conflicts(trial_mesh, readback_faces)
                            or len(list(connected_sheets(readback_faces))) != len(sheets)):
                        raise ValueError("Maya changed the indexed guide corridor during native triangulation.")
                except (RuntimeError, ValueError) as error:
                    corridor_issue = str(error)
                else:
                    label = output
                    cmds.delete(output)
                    output = trial
                    trial = None
                    output = cmds.rename(output, label)
                    candidate = guided._mesh(output)
                    exact_corridors = _remap_exact_guide_corridors(exact_corridors, assembled_faces, faces, parents)
                    exact_corner_sources = _remap_exact_corner_sources(
                        exact_corner_sources, assembled_points, assembled_faces, points, faces, parents)
                    assembled_points, assembled_faces = readback_points, readback_faces
                    rounding += max(dist(a, b) for a, b in zip(assembled_points, points))
                    result_scopes = [result_scopes[i] for i in parents]
                    result_native = [result_native[i] for i in parents]
                    offset = 0
                    for report in sheet_reports:
                        count = report["global_quad_faces"]
                        selected_ids = [j for j, i in enumerate(parents) if offset <= i < offset + count]
                        selected = [assembled_faces[j] for j in selected_ids]
                        report.update(audit_global_rows(assembled_points, selected, checkpoint=checkpoint))
                        report["native_quads"] = sum(result_native[j] for j in selected_ids)
                        offset += count
                    corridors = inserted
                finally:
                    if trial and cmds.objExists(trial):
                        cmds.delete(trial)
        if exact_corridors:
            from maya_retopology_exact_band import _verify_feature_loops

            native_guides = {row["guide"] for row in corridors}
            exact_by_guide = defaultdict(list)
            for report in exact_corridors:
                if report["guide"] in native_guides:
                    continue
                try:
                    _verify_feature_loops(assembled_faces, report["loops"], checkpoint)
                except ValueError:
                    continue
                exact_by_guide[report["guide"]].append(report)
            corridors.extend(rows[0] for rows in exact_by_guide.values() if len(rows) == 1)
        quality = audit_global_rows(assembled_points, assembled_faces, checkpoint=checkpoint)
        quality["global_explicit_feature_guides"] = audit_required_feature_guides(
            assembled_points, assembled_faces, result_scopes, requested_feature_fields, corridors,
            roundoff=max(rounding, scene_span * 1e-8, 1e-10), checkpoint=checkpoint)
        automatic_feature_fields = feature_fields[len(requested_feature_fields):] + tuple(exact_automatic_fields)
        quality["global_automatic_feature_guides"] = audit_automatic_feature_guides(
            assembled_points, assembled_faces, result_scopes, automatic_feature_fields, corridors,
            offset=len(requested_feature_fields), checkpoint=checkpoint)
        quality.update(guided._audit_quad_flow(mesh, candidate, checkpoint=guided._paced_checkpoint(
            checkpoint, "Checking inherited triangle flow across the rebuilt surface…")))
        quality.update(global_source_sheets=len(sheets), global_source_openings=opening_count,
                       global_opening_contours_verified=True, global_opening_issues=(),
                       global_opening_error_bound=max(report["opening_error_bound"] for report in sheet_reports)
                       + rounding,
                       global_opening_refinement_added_quads=sum(row["opening_refinement_added_quads"]
                                                                for row in sheet_reports),
                       global_tagged_edges=tagged_edges, global_requested_face_target=target_faces,
                       global_native_area_fraction=native_area, global_native_triangle_fraction=native_triangles,
                       global_native_quad_fraction=sum(result_native) / len(assembled_faces),
                       global_native_sheets=len(native_sheets),
                       global_regional_rebuilds=sum(row["regional_repair"] is not None
                                                    and row["regional_repair"]["status"] == "applied"
                                                    for row in sheet_reports),
                       global_regional_rejections=sum(row["regional_repair"] is not None
                                                      and row["regional_repair"]["status"] == "rejected"
                                                      for row in sheet_reports),
                       global_longitudinal_sheets=sum(report["longitudinal_refit"] for report in native_sheets),
                       global_diagonal_repairs=len(conflicts),
                       global_feature_corridors=tuple(corridors),
                       global_feature_loop_count=len({frozenset(loop) for row in corridors for loop in row["loops"]}),
                       global_feature_guides=len(requested_feature_fields) + len(automatic_feature_fields),
                       global_feature_corridor_issue=corridor_issue,
                       global_topology_verified=True, global_sheet_flow=tuple(sheet_reports),
                       global_max_bounds_error=max(report["bounds_error"] for report in sheet_reports))
        result = GlobalQuadGeometry(candidate, tuple(result_scopes), quality, automatic_feature_fields,
                                    tuple(result_native), exact_corner_sources=exact_corner_sources)
        output = None
        return result
    finally:
        if output and cmds.objExists(output):
            cmds.delete(output)
        om.MGlobal.setActiveSelectionList(selection)
