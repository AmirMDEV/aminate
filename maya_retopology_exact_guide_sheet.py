"""Owner-internal guide contours for one indexed native triangle sheet."""

from collections import defaultdict
from dataclasses import dataclass
from math import dist, fsum, isfinite, ulp

from aminate_bend_mesh import _edge, quad_is_distorted
from maya_retopology_exact_band import _certify_band, _incidence, _winding_edges
from maya_retopology_quad_recovery import _compatible_corners
from maya_retopology_triangle_refinement import refine_triangle_mesh


@dataclass(frozen=True)
class ExactGuideLoop:
    vertices: tuple
    guide_levels: tuple
    native_triangle_ids: tuple
    perimeter: float
    shortest_edge: float
    longest_edge: float
    incident_quad_count: int
    distorted_incident_quad_count: int


@dataclass
class ExactGuideSheet:
    points: list
    quads: list
    triangle_owners: tuple
    polygon_owners: tuple
    face_weights: tuple
    vertex_sources: dict
    source_edges: dict
    rim_edges: dict
    seam_edges: dict
    guide_loops: tuple
    quality: dict


def _weighted_indices(indices, weights):
    rows = defaultdict(list)
    for index, weight in zip(indices, weights, strict=True):
        if weight:
            rows[index].append(weight)
    return tuple((index, fsum(rows[index])) for index in sorted(rows))


def repaired_sheet_corner_sources(points, triangles, original_points, original_triangles, origins, uv_sets):
    """Lift a prepared sheet from its original native corners without proximity matching."""
    vertex_sources = {}
    layout = [[] for _ in uv_sets]
    for face, (original, corners) in zip(triangles, origins, strict=True):
        source = original_triangles[original]
        axes = tuple(zip(*(original_points[v] for v in source)))
        for vertex, weights in zip(face, corners, strict=True):
            if not all(isfinite(weight) and 0. <= weight <= 1. for weight in weights) or abs(
                    fsum(weights) - 1.) > 2e-15:
                raise ValueError("A repaired sheet has invalid original corner weights.")
            row = _weighted_indices(source, weights)
            previous = vertex_sources.setdefault(vertex, row)
            if (len(previous) != len(row) or any(a != b or abs(x - y) > 2e-15
                                                 for (a, x), (b, y) in zip(previous, row))):
                raise ValueError("A repaired sheet weld joins different original indexed side samples.")
            for sample, axis in zip(points[vertex], axes, strict=True):
                expected = fsum(a * b for a, b in zip(weights, axis, strict=True))
                if not isfinite(expected) or not isfinite(sample) or abs(sample - expected) > 8 * ulp(
                        max(map(abs, axis))):
                    raise ValueError("A repaired sheet corner moved from its original native triangle.")
        for source_uvs, target_uvs in zip(uv_sets, layout, strict=True):
            source_ids = source_uvs[original]
            target_uvs.append(tuple(_weighted_indices(source_ids, weights) for weights in corners)
                              if source_ids else ())
    if set(vertex_sources) != set(range(len(points))):
        raise ValueError("A repaired sheet has vertices without original corner samples.")
    return tuple(vertex_sources[v] for v in range(len(points))), tuple(layout)


def _reachable(graph):
    start = next(iter(graph))
    seen, pending = {start}, [start]
    while pending:
        for other in graph[pending.pop()]:
            if other not in seen:
                seen.add(other)
                pending.append(other)
    return seen


def _sheet_incidence(triangles, point_count):
    if (not triangles or any(len(face) != 3 or len(set(face)) != 3
                            or any(type(v) is not int or not 0 <= v < point_count for v in face)
                            for face in triangles)):
        raise ValueError("Exact guide rebuilding needs valid indexed native triangles.")
    edges = _incidence(triangles)
    winding = _winding_edges(triangles)
    if any(len(faces) > 2 or len(faces) == 2 and len(winding[edge]) != 2
           for edge, faces in edges.items()):
        raise ValueError("Exact guide rebuilding needs a consistently oriented manifold sheet.")
    adjacency = {owner: [] for owner in range(len(triangles))}
    for faces in edges.values():
        if len(faces) == 2:
            a, b = faces
            adjacency[a].append(b)
            adjacency[b].append(a)
    if len(_reachable(adjacency)) != len(triangles):
        raise ValueError("Supply one edge-connected source sheet at a time.")
    links = defaultdict(lambda: defaultdict(list))
    for a, b, c in triangles:
        for v, before, after in ((a, c, b), (b, a, c), (c, b, a)):
            links[v][before].append(after)
            links[v][after].append(before)
    if any(any(len(neighbours) != len(set(neighbours)) for neighbours in link.values())
           or len(_reachable(link)) != len(link) for link in links.values()):
        raise ValueError("A source vertex joins distinct indexed sides of the sheet.")
    return edges


def _prepare_guides(fields, owners, point_count):
    guides = []
    indexed_owners = set(owners)
    for field in fields:
        if len(field) < 2:
            raise ValueError("A guide needs indexed scalar values and ordered cut levels.")
        values, levels = tuple(field[0]), tuple(field[1])
        if (len(values) != point_count or not levels or tuple(sorted(set(levels))) != levels
                or not all(map(isfinite, (*values, *levels)))):
            raise ValueError("Guide scalars and strictly ordered levels must be finite.")
        scope = None if len(field) == 2 or field[2] is None else set(field[2])
        if scope is not None and not scope <= indexed_owners:
            raise ValueError("A guide's polygon scope escapes this indexed sheet.")
        local_scope = frozenset(i for i, owner in enumerate(owners) if scope is None or owner in scope)
        guides.append((values, levels, local_scope))
    return guides


def _positive_fraction(a, b, c):
    return (b[1] - a[1]) * (c[2] - a[2]) - (b[2] - a[2]) * (c[1] - a[1])


def _exact_quad_corners(original_points, triangles, refined, checkpoint):
    origins = []
    largest_point_error, smallest_fraction = 0., float("inf")
    for index, (quad, (owner, corners), cover) in enumerate(
            zip(refined.quads, refined.face_weights, refined.covered_faces, strict=True)):
        if checkpoint and index % 512 == 0:
            checkpoint("Checking both diagonal splits on the original indexed sheet…")
        if cover != (owner,) or len(quad) != 4 or any(face != owner for face, _ in corners):
            raise ValueError("A guide-sheet quad must stay in exactly one original native triangle.")
        weights = tuple(row for _, row in corners)
        a, b, c, d = weights
        fractions = (_positive_fraction(a, b, c), _positive_fraction(a, c, d),
                     _positive_fraction(a, b, d), _positive_fraction(b, c, d))
        if min(fractions) <= 0.:
            raise ValueError("A native quad diagonal would reverse or collapse a child triangle.")
        smallest_fraction = min(smallest_fraction, *fractions)
        axes = tuple(zip(*(original_points[v] for v in triangles[owner])))
        for vertex, row in zip(quad, weights, strict=True):
            for output, original in zip(refined.points[vertex], axes, strict=True):
                expected = fsum(a * b for a, b in zip(row, original, strict=True))
                error = abs(output - expected)
                if not isfinite(error) or error > 8 * ulp(max(map(abs, original))):
                    raise ValueError("A generated corner moved off its indexed source triangle.")
                largest_point_error = max(largest_point_error, error)
        origins.append((owner, weights))
    return origins, largest_point_error, smallest_fraction


def _verified_rows(refined, triangles, native_ids, guide_fields, edge_faces, checkpoint):
    # The clipped kernel already picks source cycles. Match the emitted mesh
    # back to the supplied guide fields using indexed owners and barycentrics.
    rows = []
    distortion = {}
    for ring in refined.quality["feature_flow_loops"]:
        if checkpoint:
            checkpoint("Measuring the certified closed guide rows…")
        edges = [_edge(a, b) for a, b in zip(ring, ring[1:] + ring[:1])]
        faces = set()
        native_owners = set()
        for edge in edges:
            neighbours = edge_faces[edge]
            owners = {refined.covered_faces[face][0] for face in neighbours}
            if len(neighbours) != 2 or len(owners) != 1 or edge in refined.source_edges:
                raise ValueError("A generated guide row crosses an unverified indexed side.")
            faces.update(neighbours)
            native_owners.update(owners)
        matches = []
        for guide, (values, levels, scope) in enumerate(guide_fields):
            if not native_owners <= scope:
                continue
            owner_ranges = [tuple(sorted(values[v] for v in triangles[owner])) for owner in native_owners]
            source_scale = max(abs(value) for ends in owner_ranges for value in ends)
            interpolated = [fsum(values[source] * weight
                                 for source, weight in refined.vertex_sources[v]) for v in ring]
            lo, hi = min(interpolated), max(interpolated)
            for level in levels:
                tolerance = 32 * ulp(max(abs(level), abs(lo), abs(hi), source_scale))
                if (lo >= level - tolerance and hi <= level + tolerance and all(
                        lower < level < upper for lower, _, upper in owner_ranges)):
                    matches.append((guide, level))
        if not matches:
            raise ValueError("An emitted loop does not follow a requested indexed guide level.")
        for face in faces - distortion.keys():
            distortion[face] = quad_is_distorted([refined.points[v] for v in refined.quads[face]])
        lengths = [dist(refined.points[a], refined.points[b]) for a, b in edges]
        rows.append(ExactGuideLoop(ring, tuple(matches),
                                   tuple(native_ids[owner] for owner in sorted(native_owners)),
                                   fsum(lengths), min(lengths), max(lengths), len(faces),
                                   sum(distortion[face] for face in faces)))
    return tuple(rows)


def build_exact_guide_sheet(points, triangles, polygon_owners, feature_fields, *,
                           native_triangle_ids=None, face_uv_corners=(), face_materials=None,
                           checkpoint=None):
    """Rebuild one indexed sheet with conforming, exact owner-internal quads.

    Guides contain scalar values in input vertex order, ordered levels and an
    optional scope of original polygon IDs. Additional source-guide metadata
    is irrelevant to clipping. The output retains the supplied vertex index
    space. Each quad's corner samples name its original native triangle and
    use the corresponding input corner order. Separate corner attributes can
    therefore be transferred without welding UVs, materials, or source sides.
    Boundary edges retain their indexed chain with inserted vertices. Reusing
    this inside a larger mesh still requires a matching exterior boundary.
    """
    points, triangles = tuple(map(tuple, points)), tuple(map(tuple, triangles))
    owners = tuple(polygon_owners)
    native_ids = tuple(range(len(triangles)) if native_triangle_ids is None else native_triangle_ids)
    if (len(owners) != len(triangles) or any(type(owner) is not int or owner < 0 for owner in owners)
            or len(native_ids) != len(triangles) or len(set(native_ids)) != len(native_ids)
            or any(type(owner) is not int or owner < 0 for owner in native_ids)):
        raise ValueError("Each indexed triangle needs a unique native ID and its original polygon ID.")
    if checkpoint:
        checkpoint("Checking the indexed source sheet and guide scope…")
    source_incidence = _sheet_incidence(triangles, len(points))
    guides = _prepare_guides(feature_fields, owners, len(points))
    if not guides or not any(scope for _, _, scope in guides):
        raise ValueError("No feature guide is scoped to this indexed sheet.")
    uv_sets = tuple(tuple(map(tuple, rows)) for rows in face_uv_corners)
    materials = tuple(face_materials) if face_materials is not None else (None,) * len(triangles)
    refined = refine_triangle_mesh(points, triangles, feature_flow=True, feature_fields=guides,
                                   face_uv_corners=uv_sets, face_materials=materials, checkpoint=checkpoint)
    if not refined.quality["feature_flow_loops"]:
        raise ValueError("No scoped closed guide contour passed clipping and quad quality checks.")
    origins, point_error, smallest_fraction = _exact_quad_corners(points, triangles, refined, checkpoint)
    output_incidence = _incidence(refined.quads)
    rows = _verified_rows(refined, triangles, native_ids, guides, output_incidence, checkpoint)
    exact = _certify_band(triangles, refined.points, refined.quads, origins, [row.vertices for row in rows],
                          set(), set(), checkpoint)
    if exact.source_edges != refined.source_edges:
        raise ValueError("The generated sheet does not retain its original indexed edge chains.")
    rim_edges, seam_edges = {}, {}
    for child, source in exact.source_edges.items():
        sides = source_incidence[source]
        if len(sides) == 1:
            rim_edges[child] = source
        elif not _compatible_corners(triangles, materials, uv_sets, source, *sides):
            seam_edges[child] = source
    internal_edges = len(output_incidence) - len(exact.source_edges)
    quality = dict(refined.quality, **exact.quality)
    quality.update(native_partition_smallest_triangle=smallest_fraction,
                   max_corner_coordinate_error=point_error,
                   indexed_source_edge_count=len(source_incidence),
                   inherited_edge_segment_count=len(exact.source_edges),
                   new_owner_internal_edge_count=internal_edges,
                   guide_loop_edge_count=sum(len(row.vertices) for row in rows),
                   original_rim_edge_count=len(set(rim_edges.values())),
                   inherited_rim_segment_count=len(rim_edges),
                   original_seam_edge_count=len(set(seam_edges.values())),
                   inherited_seam_segment_count=len(seam_edges),
                   output_quad_count=len(refined.quads))
    return ExactGuideSheet(refined.points, refined.quads, tuple(native_ids[owner] for owner, _ in origins),
                           tuple(owners[owner] for owner, _ in origins),
                           tuple(tuple((native_ids[owner], row) for row in weights) for owner, weights in origins),
                           refined.vertex_sources, exact.source_edges, rim_edges, seam_edges, rows, quality)
