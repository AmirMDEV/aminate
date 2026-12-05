"""Recover a mixed chart lattice while keeping its actual native paint surface."""

from collections import Counter, defaultdict
from dataclasses import dataclass
from math import dist, floor, fsum, hypot, isfinite

from maya_retopology_global_flow import _face_area
from maya_retopology_global_transfer import _edge_uses, _indexed_sheets
from maya_retopology_quad_recovery import _compatible_corners, _oriented, _pair_boundary


@dataclass
class ChartLattice:
    polygons: list
    corner_sources: list
    scopes: list
    vertex_sources: dict
    split_edges: dict
    pair_count: int
    transition_count: int


def _rectangle(corners):
    if len(corners) != 4 or not all(isfinite(value) for point in corners for value in point):
        return False
    # Artists can rotate and mirror a UV island without changing its grid.
    edges = [(b[0] - a[0], b[1] - a[1]) for a, b in zip(corners, corners[1:] + corners[:1])]
    lengths = [hypot(*edge) for edge in edges]
    if min(lengths) < 1e-6:
        return False
    for index, (x, y) in enumerate(edges):
        next_x, next_y = edges[(index + 1) % 4]
        if abs(x * next_x + y * next_y) > 2e-4 * lengths[index] * lengths[(index + 1) % 4]:
            return False
        opposite_x, opposite_y = edges[(index + 2) % 4]
        if hypot(x + opposite_x, y + opposite_y) > 2e-4 * min(lengths):
            return False
    return True


def _origin(face, polygon, vertex):
    return face, tuple(float(candidate == vertex) for candidate in polygon)


def _chart_pairs(points, faces, materials, corners, positions, protected, native_orders, checkpoint,
                 diagnostics=None, alternate_edges=None):
    choices = []
    for index, (edge, uses) in enumerate(_edge_uses(faces).items()):
        if checkpoint and index % 128 == 0:
            checkpoint("Finding native diagonals inside original UV chart cells…")
        if len(uses) != 2 or edge in protected:
            continue
        first, second = (use[0] for use in uses)
        triangles = faces[first], faces[second]
        if any(len(face) != 3 for face in triangles):
            continue
        if not _compatible_corners(faces, materials, corners, edge, first, second):
            continue
        quad = _pair_boundary(points, edge, triangles)
        if quad is None:
            continue
        origins = [(first, faces[first].index(v)) if v in faces[first] else (second, faces[second].index(v))
                   for v in quad]
        if any(uv[first] and _rectangle([values[uv[face][corner]] for face, corner in origins])
               for uv, values in zip(corners, positions)):
            choices.append((first, second, quad, triangles))
            if alternate_edges is not None:
                alternate_edges[(first, second)] = edge
    matches = list(native_orders(choices))
    count = Counter(face for first, second, _ in matches for face in (first, second))
    selected = [(first, second, tuple(quad)) for first, second, quad in matches if count[first] == count[second] == 1]
    if diagnostics is not None:
        diagnostics.update(chart_cells_tested=len(choices), native_chart_diagonals=len(matches),
                           unambiguous_native_cells=len(selected))
    return selected


def _transition_pairs(faces, remaining, protected, alternate_edges=None, diagnostics=None, odd_fans=None):
    unmatched = set(remaining)
    result = []
    # Keep an incompatible native chart split inside its own cell. In particular,
    # it must not consume a radial neighbour and break a previously closed cap.
    preferred = alternate_edges or {}
    counts = Counter(face for pair in preferred if set(pair) <= unmatched for face in pair)
    for (first, second), edge in preferred.items():
        if first in unmatched and second in unmatched and counts[first] == counts[second] == 1:
            result.append((first, second, edge))
            unmatched.difference_update((first, second))
    neighbours = defaultdict(dict)
    for edge, uses in _edge_uses(faces).items():
        if len(uses) == 2 and edge not in protected:
            first, second = (use[0] for use in uses)
            if first in unmatched and second in unmatched:
                neighbours[first][second] = neighbours[second][first] = edge
    degrees = Counter(len(neighbours[face]) for face in unmatched)
    if diagnostics is not None:
        diagnostics.update(transition_native_split_pairs=len(result), unmatched_triangle_degrees=dict(degrees))
    if degrees.keys() - {1, 2}:
        return None
    if odd_fans is not None:
        unseen = unmatched.copy()
        while unseen:
            first = min(unseen)
            component = {first}
            pending = [first]
            unseen.remove(first)
            for face in pending:
                for other in neighbours[face].keys() & unseen:
                    unseen.remove(other)
                    component.add(other)
                    pending.append(other)
            if len(component) % 2 == 0:
                continue
            hub = set.intersection(*(set(faces[face]) for face in component))
            if len(hub) != 1 or any(len(neighbours[face]) != 2 for face in component):
                return None
            centre, = hub
            rim = {tuple(sorted(set(faces[face]) - hub)): face for face in sorted(component)}
            if len(rim) != len(component) or set(Counter(v for edge in rim for v in edge).values()) != {2}:
                return None
            odd_fans.append((centre, rim, neighbours))
            unmatched.difference_update(component)
    while unmatched:
        first = min(unmatched, key=lambda face: (len(unmatched.intersection(neighbours[face])), face))
        next_faces = sorted(unmatched.intersection(neighbours[first]))
        if not next_faces:
            return None
        second = next_faces[0]
        result.append((first, second, neighbours[first][second]))
        unmatched.difference_update((first, second))
    return result


def _fan_routes(faces, paired, odd_fans, protected, checkpoint):
    """Find unshared opposite-edge strips between odd rims or physical boundaries."""
    rims = {edge: index for index, (_, rim, _) in enumerate(odd_fans) for edge in rim}
    if len(rims) != sum(len(rim) for _, rim, _ in odd_fans):
        return None
    original = _edge_uses(faces)
    cells = _edge_uses([quad for _, _, quad in paired])
    quad_edges = [tuple(tuple(sorted((a, b))) for a, b in zip(quad, quad[1:] + quad[:1]))
                  for _, _, quad in paired]
    routes = []
    for ordinal, (start, first) in enumerate(rims.items()):
        if checkpoint and ordinal % 32 == 0:
            checkpoint("Routing exact closure strips between odd indexed cap rims…")
        visits, edges, cell = set(), [start], None
        while True:
            next_cells = [use[0] for use in cells.get(edges[-1], ()) if use[0] != cell]
            if len(next_cells) != 1 or next_cells[0] in visits or len(visits) >= 128:
                break
            cell = next_cells[0]
            visits.add(cell)
            sides = quad_edges[cell]
            end = sides[(sides.index(edges[-1]) + 2) % 4]
            edges.append(end)
            if end in rims or len(original[end]) == 1:
                second = rims.get(end)
                if second is None or first < second:
                    routes.append((sum(edge in protected for edge in edges), len(visits), first, second,
                                   tuple(edges), visits))
                break
        if len(original[start]) == 1:
            routes.append((int(start in protected), 0, first, None, (start,), set()))
    free, used_cells, used_edges = set(range(len(odd_fans))), set(), set()
    selected = []
    for _, _, first, second, edges, visits in sorted(routes, key=lambda r: (r[3] is None, *r[:3], r[4])):
        if first not in free or (second is not None and second not in free):
            continue
        if visits & used_cells or used_edges.intersection(edges):
            continue
        free.remove(first)
        if second is not None:
            free.remove(second)
        used_cells.update(visits)
        used_edges.update(edges)
        selected.append((first, second, edges))
    return None if free else (selected, used_cells)


def _polar_cell(polygon, edge):
    start = next(i for i in range(3) if tuple(sorted((polygon[i], polygon[(i + 1) % 3]))) == edge)
    a, b, c = (polygon[(start + i) % 3] for i in range(3))
    corner = {vertex: tuple(float(v == vertex) for v in polygon) for vertex in polygon}
    middle = tuple((x + y) * .5 for x, y in zip(corner[a], corner[b]))
    boundary = corner[a], middle, corner[b], corner[c]
    centre = tuple(.5 if vertex == c else .25 for vertex in polygon)
    inset = tuple(tuple((1. - amount) * x + amount * y for x, y in zip(row, centre))
                  for row, amount in zip(boundary, (.5, .25, .5, .5)))
    return (a, b, c), boundary, inset


def polar_triangle_quads(triangle, edge, midpoint, add_inset):
    """Cover a source triangle with five quads, splitting only the supplied edge.

    add_inset allocates a vertex from barycentric weights in triangle order.
    Each returned polygon carries the same source coordinates for its corners.
    Both possible native diagonals stay on the original triangle.
    """
    (a, b, c), outer, inner = _polar_cell(triangle, edge)
    boundary = (a, midpoint, b, c)
    inset = tuple(add_inset(row) for row in inner)
    for i in range(4):
        j = (i + 1) % 4
        yield (boundary[i], boundary[j], inset[j], inset[i]), (outer[i], outer[j], inner[j], inner[i])
    yield inset, inner


def build_chart_lattice(points, faces, materials, corners, positions, protected, native_orders, checkpoint=None,
                        diagnostics=None, *, face_area=None):
    sizes = set(map(len, faces))
    if 3 not in sizes or not sizes <= {3, 4} or not corners:
        return None
    alternate_edges = {}
    paired = _chart_pairs(points, faces, materials, corners, positions, protected, native_orders, checkpoint,
                          diagnostics, alternate_edges)
    occupied = {face for first, second, _ in paired for face in (first, second)}
    remaining = {face for face, polygon in enumerate(faces) if len(polygon) == 3 and face not in occupied}
    sheets, _ = _indexed_sheets(faces)
    areas = [_face_area(points, face) for face in faces] if face_area is None else face_area
    total_area = [fsum(areas[face] for face in sheet) for sheet in sheets]
    if not all(area > 0. for area in total_area):
        return None
    transition_area = [fsum(areas[face] for face in remaining & sheet) / area
                       for sheet, area in zip(sheets, total_area)]
    if diagnostics is not None:
        diagnostics.update(sheet_source_faces=[len(sheet) for sheet in sheets],
                           sheet_transition_triangles=[len(remaining & sheet) for sheet in sheets],
                           sheet_transition_area=transition_area)
    if not paired or any(area > .20 for area in transition_area):
        return None
    odd_fans = []
    transitions = _transition_pairs(faces, remaining, protected, alternate_edges, diagnostics, odd_fans)
    if transitions is None:
        return None
    routes, routed_cells = [], set()
    if odd_fans:
        result = _fan_routes(faces, paired, odd_fans, protected, checkpoint)
        if result is None:
            if diagnostics is not None:
                diagnostics.update(odd_fan_caps=len(odd_fans), odd_fan_route_failed=True)
            return None
        routes, routed_cells = result
    if diagnostics is not None:
        diagnostics.update(odd_fan_caps=len(odd_fans), odd_fan_strips=len(routes),
                           routed_native_chart_cells=len(routed_cells))
    plan = ChartLattice([], [], [], {}, {}, len(paired), len(remaining))

    def add_face(polygon, corners, scopes):
        plan.polygons.append(tuple(polygon))
        plan.corner_sources.append((corners[0][0], tuple(corners)))
        plan.scopes.append(frozenset(scopes))

    def add_vertex(polygon, weights):
        index = len(points) + len(plan.vertex_sources)
        plan.vertex_sources[index] = tuple((v, w) for v, w in zip(polygon, weights) if w)
        return index

    def polar(face, vertices, weights, edge, middle):
        def source_weights(row):
            return tuple(sum(w * value for w, value in zip(row, axis)) for axis in zip(*weights))

        def add_inset(row):
            return add_vertex(faces[face], source_weights(row))

        for polygon, rows in polar_triangle_quads(vertices, edge, middle, add_inset):
            add_face(polygon, [(face, source_weights(row)) for row in rows], (face,))

    def native_polar(face, edge, middle):
        polygon = faces[face]
        polar(face, polygon, [_origin(face, polygon, vertex)[1] for vertex in polygon], edge, middle)

    endpoints = {}
    for first, second, edges in routes:
        endpoints[first] = edges[0]
        if second is not None:
            endpoints[second] = edges[-1]
        for edge in edges:
            plan.split_edges[edge] = add_vertex(edge, (.5, .5))

    for face, polygon in enumerate(faces):
        if len(polygon) == 4:
            add_face(polygon, [_origin(face, polygon, vertex) for vertex in polygon], (face,))
    for index, (first, second, quad) in enumerate(paired):
        if index in routed_cells:
            for face in (first, second):
                polygon = faces[face]
                edge, = (tuple(sorted((a, b))) for a, b in zip(polygon, polygon[1:] + polygon[:1])
                         if tuple(sorted((a, b))) in plan.split_edges)
                native_polar(face, edge, plan.split_edges[edge])
            continue
        origins = [first if vertex in faces[first] else second for vertex in quad]
        add_face(quad, [_origin(face, faces[face], vertex) for face, vertex in zip(origins, quad)], (first, second))
    for first, second, edge in transitions:
        middle = plan.split_edges[edge] = add_vertex(edge, (.5, .5))
        for face in (first, second):
            native_polar(face, edge, middle)
    for index, (hub, rim, neighbours) in enumerate(odd_fans):
        end = endpoints[index]
        adjoining = rim[end]
        pending = set(rim.values()) - {adjoining}
        splits = {adjoining: end}
        while pending:
            first = min(pending, key=lambda face: (len(neighbours[face].keys() & pending), face))
            second, = neighbours[first].keys() & pending
            splits[first] = splits[second] = neighbours[first][second]
            pending.difference_update((first, second))

        # Carry the odd split through three concentric native annuli. The two
        # interior rows stay regular even though the fan centre needs poles.
        vertices = sorted({v for edge in rim for v in edge})
        layers = [{v: v for v in vertices}]
        radii = (1., .75, .5, .25)
        for radius in radii[1:]:
            layers.append({v: add_vertex((hub, v), (1. - radius, radius)) for v in vertices})
        middle = [plan.split_edges[end]]
        for radius in radii[1:]:
            middle.append(add_vertex((hub, *end), (1. - radius, radius * .5, radius * .5)))
        radial_midpoints = {edge: add_vertex((hub, next(v for v in edge if v != hub)), (.875, .125))
                            for edge in sorted(set(splits.values()) - {end})}
        for edge, face in rim.items():
            polygon = faces[face]
            start = next(i for i, v in enumerate(polygon) if v == hub)
            a, b = polygon[(start + 1) % 3], polygon[(start + 2) % 3]

            def samples(radius):
                left = tuple(1. - radius if v == hub else radius if v == a else 0. for v in polygon)
                right = tuple(1. - radius if v == hub else radius if v == b else 0. for v in polygon)
                return left, right

            for row in range(len(radii) - 1):
                outer, inner = samples(radii[row]), samples(radii[row + 1])
                upper, lower = layers[row], layers[row + 1]
                if face == adjoining:
                    outer_middle = tuple((x + y) * .5 for x, y in zip(*outer))
                    inner_middle = tuple((x + y) * .5 for x, y in zip(*inner))
                    add_face((upper[a], middle[row], middle[row + 1], lower[a]),
                             [(face, w) for w in (outer[0], outer_middle, inner_middle, inner[0])], (face,))
                    add_face((middle[row], upper[b], lower[b], middle[row + 1]),
                             [(face, w) for w in (outer_middle, outer[1], inner[1], inner_middle)], (face,))
                else:
                    add_face((upper[a], upper[b], lower[b], lower[a]),
                             [(face, w) for w in (*outer, inner[1], inner[0])], (face,))
            layer = layers[-1]
            left, right = samples(radii[-1])
            core = (hub, layer[a], layer[b])
            split = splits[face]
            if face == adjoining:
                local_edge, midpoint = tuple(sorted((layer[a], layer[b]))), middle[-1]
            else:
                local_edge = tuple(sorted((hub, layer[next(v for v in split if v != hub)])))
                midpoint = radial_midpoints[split]
            polar(face, core, (_origin(face, polygon, hub)[1], left, right), local_edge, midpoint)
    return plan


def _changed_pair_diagonals(plan, native_before, native_after):
    """Return original triangle pairs where Maya evaluated the other legal quad split."""
    if len(native_after) != len(plan.polygons):
        return set()
    changed = set()
    for polygon, scope, triangles in zip(plan.polygons, plan.scopes, native_after, strict=True):
        if len(scope) != 2 or any(vertex in plan.vertex_sources for vertex in polygon):
            continue
        first, second = sorted(scope)
        if len(native_before[first]) != 1 or len(native_before[second]) != 1:
            continue
        a, b, c, d = polygon
        legal = (Counter(map(_oriented, ((a, b, c), (a, c, d)))),
                 Counter(map(_oriented, ((a, b, d), (b, c, d)))))
        expected = Counter(map(_oriented, (*native_before[first], *native_before[second])))
        actual = Counter(map(_oriented, triangles))
        if expected != actual and expected in legal and actual in legal:
            changed.add((first, second))
    return changed


def _verify_cover(plan, native_before, native_after, faces):
    area = defaultdict(float)
    covered = set()
    for polygon, scope, (owner, samples), triangles in zip(plan.polygons, plan.scopes, plan.corner_sources, native_after):
        if len(triangles) != 2:
            return False
        if all(vertex not in plan.vertex_sources for vertex in polygon):
            expected = Counter(_oriented(tri) for face in scope for tri in native_before[face])
            if covered.intersection(scope) or Counter(map(_oriented, triangles)) != expected:
                return False
            covered.update(scope)
            continue
        if scope != {owner} or len(faces[owner]) != 3 or any(face != owner for face, _ in samples):
            return False
        by_vertex = {vertex: row for vertex, (_, row) in zip(polygon, samples)}
        for triangle in triangles:
            a, b, c = (by_vertex[vertex] for vertex in triangle)
            determinant = (b[1] - a[1]) * (c[2] - a[2]) - (b[2] - a[2]) * (c[1] - a[1])
            if determinant <= 0.:
                return False
            area[owner] += determinant
    return not covered.intersection(area) and len(covered) + len(area) == len(faces) and all(v == 1. for v in area.values())


def _split_edge_children(edge, splits):
    if edge not in splits:
        return (edge,)
    return tuple(tuple(sorted((vertex, splits[edge]))) for vertex in edge)


def _verified_lattice_incidence(faces, plan):
    before = _edge_uses(faces)
    after = _edge_uses(plan.polygons)
    if any(len(uses) != 2 or uses[0][1:] != uses[1][1:][::-1] for edge, uses in after.items() if len(uses) != 1):
        return False
    expected = {child for edge, uses in before.items() if len(uses) == 1
                for child in _split_edge_children(edge, plan.split_edges)}
    if expected != {edge for edge, uses in after.items() if len(uses) == 1}:
        return False
    return all(len(after.get(child, ())) == len(before[edge]) for edge in plan.split_edges
               for child in _split_edge_children(edge, plan.split_edges))


def _readback_uvs(source, result, plan, source_rows, dimensions, checkpoint, uv_tolerance=.001):
    from maya_guided_quadrangulation import _uv_corner_key, _uv_face_ids

    names = tuple(source.getUVSetNames())
    if set(names) != set(result.getUVSetNames()) or source.currentUVSetName() != result.currentUVSetName():
        return None
    report = {}
    for name, source_ids in zip(names, source_rows):
        width, height = dimensions.resolutions.get(name, (2048, 2048))
        original = tuple(zip(*source.getUVs(name)))
        observed = tuple(zip(*result.getUVs(name)))
        output_ids = list(_uv_face_ids(result, name))
        if len(output_ids) != len(plan.polygons):
            return None
        aliases, reverse_aliases = {}, {}
        peak = 0.
        for index, ((_, corners), assigned) in enumerate(zip(plan.corner_sources, output_ids)):
            if checkpoint and index % 128 == 0:
                checkpoint("Reading every original chart corner and its preserved UV identity…")
            if not source_ids[corners[0][0]]:
                if assigned:
                    return None
                continue
            if len(assigned) != 4:
                return None
            for (face, weights), target in zip(corners, assigned):
                key = _uv_corner_key(source_ids[face], weights)
                if aliases.setdefault(key, target) != target or reverse_aliases.setdefault(target, key) != key:
                    return None
                expected = tuple(sum(original[index][axis] * weight for index, weight in key) for axis in range(2))
                value = observed[target]
                if name in dimensions.tiled_sets and any(floor(a) != floor(b) for a, b in zip(value, expected)):
                    return None
                peak = max(peak, hypot((expected[0] - value[0]) * width, (expected[1] - value[1]) * height))
        if peak > uv_tolerance:
            return None
        report[name] = dict(status="ok" if aliases else "skipped_empty", dimensions=(width, height),
                            max_texels=peak, verified_uv_identities=len(aliases),
                            native_triangles=2 * len(plan.polygons))
    return report


def _shape_limit_failure(surface, tolerances, diagnostics):
    if tolerances is None:
        return None
    checks = (
        ("shape_peak", "Sampled shape peak", "max_fraction_of_diagonal", "peak_percent"),
        ("shape_peak_bound", "Certified shape upper bound", "certified_upper_fraction_of_diagonal", "peak_percent"),
        ("shape_rms", "Shape RMS", "rms_fraction_of_diagonal", "rms_percent"),
    )
    misses = []
    for statistic, label, field, key in checks:
        limit = tolerances[key]
        if field not in surface or limit is None:
            continue
        fraction = surface[field]
        threshold = limit / 100.
        if fraction > threshold or (key == "peak_percent" and threshold > 0. and fraction == threshold):
            misses.append(dict(statistic=statistic, label=label, actual_percent=100. * fraction,
                               limit_percent=limit))
    if not misses:
        return None
    if diagnostics is not None:
        diagnostics.update(global_surface=surface, shape_limit_misses=misses)
    return ", ".join(f"{row['label']} {row['actual_percent']:.7g}% does not meet the {row['limit_percent']:.7g}% target"
                     for row in misses) + "."


def _lattice_shape_report(distances, span, corner_error):
    peak = distances["max_sample_distance_world"]
    directional_rms = [direction["rms_distance_world"] for direction in distances["directions"].values()]
    if not all(map(isfinite, (peak, corner_error, span, *directional_rms))) or span <= 0.:
        raise ValueError("The chart lattice has no finite world-space shape measurements.")
    rms = max(directional_rms)
    # Each observed triangle corresponds affinely to an exact source triangle or
    # subtriangle. The displacement inside it is bounded by its largest corner error.
    return dict(distances, source_diagonal_world=span, rms_distance_world=rms,
                max_fraction_of_diagonal=peak / span, rms_fraction_of_diagonal=rms / span,
                rms_basis="bidirectional_native_samples", peak_basis="bidirectional_native_samples",
                certified_upper_distance_world=corner_error,
                certified_upper_fraction_of_diagonal=corner_error / span,
                continuous_maximum_certified=True)


def recover_chart_lattice(source, name, *, dimensions, checkpoint=None, diagnostics=None, uv_tolerance=.001,
                          shape_tolerances=None):
    """Return a verified baked chart lattice and its original face scopes, if one exists."""
    from maya import cmds
    from maya.api import OpenMaya as om
    import maya_guided_quadrangulation as guided
    from maya_retopology_global_flow import audit_global_rows
    from maya_retopology_global_transfer import GlobalSurfaceCorrespondence, GlobalTransferRejected
    from maya_retopology_materials import face_materials
    from maya_retopology_quad_recovery import _edge_attributes, _native_faces, _native_pair_orders
    from maya_retopology_sector_validation import read_locked_normals
    from maya_retopology_uv_validation import _result_issues

    def reject(reason):
        if diagnostics is not None:
            diagnostics["reason"] = reason
        return None

    sizes = set(source.getVertices()[0])
    if (3 not in sizes or not sizes <= {3, 4} or dimensions.issues or source.getColorSetNames()
            or read_locked_normals(source)[-1]):
        return reject("Unsupported source face or corner attributes.")
    output = None
    selection = om.MGlobal.getActiveSelectionList()
    try:
        faces = [tuple(source.getPolygonVertices(i)) for i in range(source.numPolygons)]
        points = [tuple(point)[:3] for point in source.getPoints(om.MSpace.kObject)]
        names = tuple(source.getUVSetNames())
        corners = [list(guided._uv_face_ids(source, name)) for name in names]
        if any(len(rows) != len(faces) or any(len(row) not in (0, len(face)) for row, face in zip(rows, faces))
               for rows in corners):
            return reject("Incomplete original UV chart rows.")
        uv_points = [tuple(zip(*source.getUVs(name))) for name in names]
        materials = face_materials(source, checkpoint=checkpoint)
        smooth, crease = _edge_attributes(source)
        protected = {edge for edge, smooth_edge in smooth.items() if not smooth_edge} | crease.keys()
        native_before = _native_faces(source)
        world_points = [tuple(point)[:3] for point in source.getPoints(om.MSpace.kWorld)]
        areas = [fsum(_face_area(world_points, triangle) for triangle in native) for native in native_before]
        lattice_diagnostics = {}
        declined_pairs = set()

        def native_orders(choices):
            return ((first, second, quad) for first, second, quad in _native_pair_orders(points, choices)
                    if tuple(sorted((first, second))) not in declined_pairs)

        while True:
            plan = build_chart_lattice(points, faces, materials, corners, uv_points, protected,
                                       native_orders, checkpoint, lattice_diagnostics, face_area=areas)
            if diagnostics is not None:
                diagnostics.update(lattice_diagnostics, native_diagonal_repairs=len(declined_pairs))
            if plan is None:
                return reject("No chart grid with sparse adjacent unmatched triangles was found.")
            if not _verified_lattice_incidence(faces, plan):
                return reject("The chart lattice closure did not preserve indexed winding and physical boundaries.")
            if diagnostics is not None:
                diagnostics.update(reconnected_pairs=plan.pair_count, transition_triangles=plan.transition_count)
            new_points = points + [tuple(sum(points[v][axis] * w for v, w in row) for axis in range(3))
                                   for row in plan.vertex_sources.values()]
            output = guided._make_weighted_copy(source, name, new_points, plan.polygons, plan.corner_sources,
                                                corner_sources=True)
            cmds.xform(output, worldSpace=True, matrix=list(source.getPath().inclusiveMatrix()))
            result = guided._mesh(output)
            if (result.numPolygons != len(plan.polygons)
                    or any(tuple(result.getPolygonVertices(i)) != quad for i, quad in enumerate(plan.polygons))):
                return reject("Maya changed the indexed chart cells.")
            native_after = _native_faces(result)
            changed = _changed_pair_diagonals(plan, native_before, native_after) - declined_pairs
            if not changed:
                break
            declined_pairs.update(changed)
            if checkpoint:
                checkpoint("Restoring original diagonals only in chart cells whose paint surface changed…")
            cmds.delete(output)
            output = None
        if (not _verify_cover(plan, native_before, native_after, faces)
                or any(guided._mesh_issues(result.fullPathName()).values())
                or face_materials(result, checkpoint=checkpoint) != [materials[face] for face, _ in plan.corner_sources]):
            return reject("The evaluated Maya mesh did not retain native covers, face order, topology or shading groups.")
        expected_smooth = {child: value for edge, value in smooth.items()
                           for child in _split_edge_children(edge, plan.split_edges)}
        expected_crease = {child: value for edge, value in crease.items()
                           for child in _split_edge_children(edge, plan.split_edges)}
        protected_children = {child for edge in protected for child in _split_edge_children(edge, plan.split_edges)}
        crease_ids, crease_values, edges = [], [], set()
        for index in range(result.numEdges):
            edge = tuple(sorted(result.getEdgeVertices(index)))
            edges.add(edge)
            result.setEdgeSmoothing(index, expected_smooth.get(edge, True))
            if edge in expected_crease:
                crease_ids.append(index)
                crease_values.append(expected_crease[edge])
        if not protected_children <= edges:
            return reject("A protected source edge is missing.")
        result.cleanupEdgeSmoothing()
        if crease_ids:
            result.setCreaseEdges(crease_ids, crease_values)
        try:
            crease_vertices, vertex_values = source.getCreaseVertices()
        except RuntimeError:
            crease_vertices, vertex_values = (), ()
        if len(crease_vertices):
            result.setCreaseVertices(crease_vertices, vertex_values)
        result.syncObject()
        after_smooth, after_crease = _edge_attributes(result)
        if (after_crease != expected_crease
                or any(after_smooth.get(edge) != expected_smooth[edge] for edge in protected_children)):
            return reject("Maya changed a protected edge attribute.")
        if len(crease_vertices):
            observed_vertices, observed_values = result.getCreaseVertices()
            if dict(zip(observed_vertices, observed_values)) != dict(zip(crease_vertices, vertex_values)):
                return reject("Maya changed a protected vertex crease.")
        uv = _readback_uvs(source, result, plan, corners, dimensions, checkpoint, uv_tolerance)
        if uv is None or _result_issues(result, dimensions, checkpoint):
            return reject("Maya chart-corner assignment readback failed the fidelity threshold.")
        mapping = GlobalSurfaceCorrespondence(source, result, plan.scopes, checkpoint)
        world_source, world_output = mapping.source.points, mapping.target.points
        world_reference = (*world_source, *(tuple(sum(world_source[v][axis] * w for v, w in row)
                                                  for axis in range(3)) for row in plan.vertex_sources.values()))
        span = hypot(*(max(axis) - min(axis) for axis in zip(*world_source)))
        if len(world_output) != len(world_reference) or not span:
            return reject("Maya output positions do not match the indexed source layout.")
        corner_errors = [dist(a, b) for a, b in zip(world_output, world_reference)]
        world_error = max(corner_errors)
        if not all(map(isfinite, corner_errors)) or world_error > span * 1e-6:
            return reject("Maya output corner positions moved from the exact lattice.")
        distances = _lattice_shape_report(mapping.measure_geometry(), span, world_error)
        if distances["max_sample_distance_world"] > span * 1e-6:
            return reject("Bidirectional surface samples exceed exact lattice tolerance.")
        contact = mapping.measure_contacts(tolerance=span * 1e-6, max_work=8_000_000, seconds=35.)
        if contact["status"] != "ok":
            if diagnostics is not None:
                diagnostics["contact"] = contact
            return reject("The exact chart lattice could not certify the original sheet contact.")
        quality = audit_global_rows(world_output, plan.polygons, checkpoint=checkpoint)
        if quality["global_row_area_fraction"] < .5 or quality["global_two_direction_row_area_fraction"] < .10:
            return reject("Recovered UV grid has insufficient continuous quad rows over the surface.")
        output_sheets, _ = _indexed_sheets(plan.polygons)
        sheet_rows = [audit_global_rows(world_output, [plan.polygons[i] for i in sorted(sheet)], checkpoint=checkpoint)
                      for sheet in output_sheets] if len(output_sheets) > 1 else [quality.copy()]
        if any(row["global_row_area_fraction"] < .5 or row["global_two_direction_row_area_fraction"] < .10
               for row in sheet_rows):
            if diagnostics is not None:
                diagnostics["sheet_rows"] = sheet_rows
            return reject("Too little of an original indexed sheet supports continuous quad rows.")
        if reason := _shape_limit_failure(distances, shape_tolerances, diagnostics):
            if diagnostics is not None:
                diagnostics["uv_accuracy"] = dict(sets=uv, threshold_texels=uv_tolerance,
                                                  continuous_maximum_certified=True)
            return reject(reason)
        method = "exact_native_chart_lattice"
        quality.update(chart_lattice_method=method, chart_lattice_reconnected_pairs=plan.pair_count,
                       chart_lattice_pole_transitions=plan.transition_count,
                       chart_lattice_original_polygon_scopes=[tuple(sorted(scope)) for scope in plan.scopes],
                       chart_lattice_max_world_corner_error=world_error, chart_lattice_new_vertices=len(plan.vertex_sources),
                       chart_lattice_preserved_quads=sum(len(face) == 4 for face in faces),
                       chart_lattice_sheet_transition_area=lattice_diagnostics['sheet_transition_area'],
                       chart_lattice_native_split_pairs=lattice_diagnostics['transition_native_split_pairs'],
                       chart_lattice_odd_fan_caps=lattice_diagnostics['odd_fan_caps'],
                       chart_lattice_odd_fan_strips=lattice_diagnostics['odd_fan_strips'],
                       chart_lattice_routed_native_cells=lattice_diagnostics['routed_native_chart_cells'],
                       chart_lattice_sheet_rows=sheet_rows,
                       global_surface=distances, global_contact=contact,
                       material_review=dict(status="ok", method=method, verified_faces=result.numPolygons),
                       uv_accuracy=dict(status="ok", method=method, threshold_texels=uv_tolerance, sets=uv,
                                        continuous_maximum_certified=True))
        output = None
        return result, quality
    except (guided.RetopologyCancelled, guided._AutoTimeLimit):
        raise
    except (guided._RebuildRejected, GlobalTransferRejected, RuntimeError, ValueError) as error:
        return reject(str(error))
    finally:
        if output and cmds.objExists(output):
            cmds.delete(output)
        om.MGlobal.setActiveSelectionList(selection)
