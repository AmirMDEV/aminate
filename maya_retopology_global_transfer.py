"""Indexed-sheet correspondence and paint transfer for a fresh whole-mesh quad layout."""

from collections import defaultdict
from math import ceil, dist, floor, fsum, hypot, isfinite, sqrt, ulp
from struct import Struct
from time import monotonic


class GlobalTransferRejected(RuntimeError):
    def __init__(self, message, report=None):
        super().__init__(message)
        self.report = report if report is not None else {}


def _edges(face):
    return zip(face, face[1:] + face[:1])


def _edge_uses(polygons):
    uses = defaultdict(list)
    for face, polygon in enumerate(polygons):
        for a, b in _edges(polygon):
            uses[min(a, b), max(a, b)].append((face, a, b))
    return uses


def _indexed_sheets(polygons):
    adjacent = [[] for _ in polygons]
    for uses in _edge_uses(polygons).values():
        if len(uses) == 1:
            continue
        if len(uses) != 2 or uses[0][1:] != uses[1][1:][::-1]:
            raise GlobalTransferRejected("An indexed source edge has non-manifold or inconsistent winding.")
        a, b = uses[0][0], uses[1][0]
        adjacent[a].append(b)
        adjacent[b].append(a)
    unvisited = set(range(len(polygons)))
    by_face = [-1] * len(polygons)
    sheets = []
    while unvisited:
        start = min(unvisited)
        unvisited.remove(start)
        faces = [start]
        for face in faces:
            by_face[face] = len(sheets)
            for next_face in adjacent[face]:
                if next_face in unvisited:
                    unvisited.remove(next_face)
                    faces.append(next_face)
        sheets.append(frozenset(faces))
    return tuple(sheets), tuple(by_face)


def _blend(points, weights):
    return tuple(fsum(coordinate * weight for coordinate, weight in zip(axis, weights))
                 for axis in zip(*points))


def _unit_normal(a, b, c):
    x, y, z = (v - u for u, v in zip(a, b))
    u, v, w = (b - a for a, b in zip(a, c))
    normal = (y * w - z * v, z * u - x * w, x * v - y * u)
    length = hypot(*normal)
    if not length or not isfinite(length):
        raise GlobalTransferRejected("A native triangle has a nonfinite or zero-area surface.")
    return tuple(value / length for value in normal)


def _agreement(a, b):
    return sum(x * y for x, y in zip(a, b))


def _delta(a, b):
    return tuple(x - y for x, y in zip(a, b))


def _cross(a, b):
    x, y, z = a
    u, v, w = b
    return y * w - z * v, z * u - x * w, x * v - y * u


def _on_triangle(point, triangle, normal, epsilon):
    return (abs(_agreement(_delta(point, triangle[0]), normal)) <= epsilon
            and all(_agreement(_cross(_delta(b, a), _delta(point, a)), normal)
                    >= -epsilon * dist(a, b) for a, b in _edges(triangle)))


def _edge_plane_hits(first, second, normal, epsilon):
    for a, b in _edges(first):
        low, high = (_agreement(_delta(point, second[0]), normal) for point in (a, b))
        if low * high < 0.:
            fraction = low / (low - high)
            point = _blend((a, b), (1. - fraction, fraction))
            if _on_triangle(point, second, normal, epsilon):
                yield point


def _plane_edge_hits(first, second, normal, epsilon):
    drop = max(range(3), key=lambda axis: abs(normal[axis]))
    i, j = [axis for axis in range(3) if axis != drop]
    for a, b in _edges(first):
        u = _delta(b, a)
        for c, d in _edges(second):
            v = _delta(d, c)
            determinant = u[i] * v[j] - u[j] * v[i]
            if determinant == 0.:
                continue
            w = _delta(c, a)
            t = (w[i] * v[j] - w[j] * v[i]) / determinant
            s = (w[i] * u[j] - w[j] * u[i]) / determinant
            if 0. <= t <= 1. and 0. <= s <= 1.:
                point = _blend((a, b), (1. - t, t))
                if _on_triangle(point, second, normal, epsilon):
                    yield point


def _contact_witnesses(first, second, epsilon):
    """Locate boundaries of an intersecting native pair already proved by the exact scan."""
    normals = (_unit_normal(*first), _unit_normal(*second))
    a, b = normals
    coplanar = all(abs(_agreement(_delta(point, first[0]), a)) <= epsilon for point in second)
    hits = [point for tri, other, normal in ((first, second, b), (second, first, a))
            for point in tri if _on_triangle(point, other, normal, epsilon)]
    if coplanar:
        hits.extend(_plane_edge_hits(first, second, b, epsilon))
    else:
        hits.extend(_edge_plane_hits(first, second, b, epsilon))
        hits.extend(_edge_plane_hits(second, first, a, epsilon))
    unique = []
    for point in hits:
        if all(dist(point, existing) > epsilon for existing in unique):
            unique.append(point)
    return tuple(unique), coplanar, normals


def _near_contact(point, region, tolerance):
    first, second, witnesses, coplanar, normals = region
    if coplanar:
        return (_on_triangle(point, first, normals[0], tolerance)
                and _on_triangle(point, second, normals[1], tolerance))
    if len(witnesses) == 1:
        return dist(point, witnesses[0]) <= tolerance
    ends = max(((a, b) for a in witnesses for b in witnesses), key=lambda pair: dist(*pair))
    delta = _delta(ends[1], ends[0])
    fraction = min(1., max(0., _agreement(_delta(point, ends[0]), delta) / _agreement(delta, delta)))
    return dist(point, _blend(ends, (1. - fraction, fraction))) <= tolerance


def _contact_samples(witnesses):
    yield from witnesses
    if len(witnesses) > 1:
        for i, first in enumerate(witnesses):
            for second in witnesses[i + 1:]:
                yield _blend((first, second), (.5, .5))
    if len(witnesses) > 2:
        yield _blend(witnesses, (1. / len(witnesses),) * len(witnesses))


def _closest_rows(points, triangles):
    """Vectorized closest points on selected triangles, with their original corner weights."""
    import numpy as np

    if not len(points):
        return np.empty((0, 3)), np.empty(0)
    a, b, c = triangles.transpose((1, 0, 2))
    ab, ac, ap = b - a, c - a, points - a

    def dot(u, v):
        return np.einsum("ij,ij->i", u, v)

    normal = np.cross(ab, ac)
    squared = dot(normal, normal)
    if np.any(squared <= 0.) or not np.all(np.isfinite(squared)):
        raise GlobalTransferRejected("A native projected triangle has no usable barycentric coordinates.")
    w_b = dot(np.cross(ap, ac), normal) / squared
    w_c = dot(np.cross(ab, ap), normal) / squared
    weights = np.column_stack((1. - w_b - w_c, w_b, w_c))
    outside = (weights < 0.).any(axis=1)
    if np.any(outside):
        nearby = points[outside]
        nearby_triangles = triangles[outside]
        best = np.full(len(nearby), np.inf)
        segment_weights = np.zeros((len(nearby), 3))
        for first, last in ((0, 1), (1, 2), (2, 0)):
            start = nearby_triangles[:, first]
            edge = nearby_triangles[:, last] - start
            fraction = np.clip(dot(nearby - start, edge) / dot(edge, edge), 0., 1.)
            residual = nearby - start - fraction[:, None] * edge
            distance = dot(residual, residual)
            wins = distance < best
            best[wins] = distance[wins]
            segment_weights[wins] = 0.
            segment_weights[wins, first] = 1. - fraction[wins]
            segment_weights[wins, last] = fraction[wins]
        weights[outside] = segment_weights
    closest = np.einsum("ij,ijk->ik", weights, triangles)
    return weights, np.linalg.norm(closest - points, axis=1)


class _Projection:
    """A transient Maya surface containing only the supplied native triangles."""

    def __init__(self, surface, indices):
        from maya.api import OpenMaya as om
        from maya_retopology_uv_accuracy import _closest

        self.surface = surface
        self.indices = tuple(indices)
        self.point_type = om.MPoint
        self.closest_barycentric = _closest
        self.verified_index = None
        # Use independent native triangles so a repair's separated edge fans
        # cannot be rewelded merely because their original indices coincided.
        points = [om.MPoint(*point) for i in self.indices for point in surface.triangle_points[i]]
        faces = list(range(len(points)))
        self.data = om.MFnMeshData().create()
        self.mesh = om.MFnMesh().create(points, [3] * len(self.indices), faces, parent=self.data)
        self.intersector = om.MMeshIntersector()
        self.intersector.create(self.data)

    def _hit_index(self, hit):
        if hit is None or not 0 <= hit.face < len(self.indices):
            raise GlobalTransferRejected("Maya could not locate the expected indexed sheet.")
        return self.indices[hit.face]

    def nearest(self, point):
        index = self._hit_index(self.intersector.getClosestPoint(self.point_type(*point)))
        return self._project(point, index)

    def nearest_verified(self, point):
        seed = self.nearest(point)
        if seed[2] == 0.:
            return seed
        if self.verified_index is None:
            from maya_retopology_verified_projection import TriangleAabbIndex

            self.verified_index = TriangleAabbIndex(self.surface.triangle_points, self.indices)
        return self.verified_index.refine(point, seed, self._project)

    def _project(self, point, index):
        triangle = self.surface.triangle_points[index]
        weights = self.closest_barycentric(point, triangle)
        if weights is None:
            raise GlobalTransferRejected("A native triangle has no usable barycentric coordinates.")
        return index, weights, dist(point, _blend(triangle, weights))

    def nearest_batch(self, points):
        import numpy as np

        points = np.asarray(points, dtype=np.float64)
        if points.ndim != 2 or points.shape[1] != 3 or not np.all(np.isfinite(points)):
            raise GlobalTransferRejected("Native projection points must be finite world-space triples.")
        nearest = self.intersector.getClosestPoint
        make_point = self.point_type
        indices = np.fromiter((self._hit_index(nearest(make_point(*point))) for point in points),
                              dtype=np.intp, count=len(points))
        surface = self.surface
        if surface.triangle_arrays is None:
            surface.triangle_arrays = np.asarray(surface.triangle_points)
        weights, distances = _closest_rows(points, surface.triangle_arrays[indices])
        return indices, weights, distances


def _repaired_sheets(mesh, points, polygons, checkpoint):
    """Trace the same UV-aware fan repair as the geometry builder to original face IDs."""
    import maya_guided_quadrangulation as guided
    from aminate_bend_mesh import repair_triangles
    from maya_retopology_global_flow import connected_sheets
    from maya_retopology_materials import face_materials

    triangles, origins = guided._triangulate_source(mesh)
    sets = []
    for name in mesh.getUVSetNames():
        rows = list(guided._uv_face_ids(mesh, name))
        sets.append([tuple(rows[face][corner] for corner in corners) if rows[face] else ()
                     for face, _, corners in origins])
    labels = face_materials(mesh, checkpoint=checkpoint)
    positions, repaired, provenance = repair_triangles(points, triangles, face_uv_corners=sets,
                                                        face_materials=[labels[face] for face, _, _ in origins])
    owners = [origins[index][0] for index, _ in provenance]
    scopes = [frozenset(owners[index] for index in sheet) for sheet in connected_sheets(repaired)]
    surfaces = sorted(scopes, key=min)
    origin_sheet = [-1] * len(polygons)
    for sheet, faces in enumerate(surfaces):
        for face in faces:
            if origin_sheet[face] != -1:
                raise GlobalTransferRejected("A repaired source polygon cannot be uniquely assigned to an indexed sheet.")
            origin_sheet[face] = sheet
    if -1 in origin_sheet:
        raise GlobalTransferRejected("An original polygon is missing from the repaired indexed sheets.")
    source_keys = [(origins[index][0], tuple(sorted(triangles[index]))) for index, _ in provenance]
    winding = {}
    for face, native in zip(repaired, source_keys):
        winding[native] = _unit_normal(*(positions[v] for v in face))
    contact_records = (positions, repaired, source_keys)
    fan_provenance = (triangles, tuple(face for face, _, _ in origins), repaired, provenance)
    return tuple(surfaces), tuple(origin_sheet), winding, contact_records, fan_provenance


class _NativeSurface:
    def __init__(self, mesh, checkpoint, *, repair_source=False):
        from maya.api import OpenMaya as om
        from maya_retopology_mixed_feature_flow import NativeTriangleLayout

        mesh.syncObject()
        self.mesh = mesh
        self.storage = None
        self.layout = NativeTriangleLayout.read(mesh, checkpoint)
        self.points = tuple(tuple(point)[:3] for point in mesh.getPoints(om.MSpace.kWorld))
        if not all(isfinite(value) for point in self.points for value in point):
            raise GlobalTransferRejected("The mesh contains nonfinite world-space positions.")
        self.triangle_points = tuple(tuple(self.points[v] for v in triangle)
                                     for triangle in self.layout.triangles)
        self.triangle_arrays = None
        self.native_normals = tuple(_unit_normal(*row) for row in self.triangle_points)
        self.normals = self.native_normals
        self.contact_points = self.points
        self.contact_triangles = self.layout.triangles
        self.contact_owners = tuple(range(len(self.layout.triangles)))
        self.contact_repaired = False
        self.repaired_fan_edges = ()
        self.prepared_affine_origins = ()
        try:
            self.sheets, self.sheet_by_face = _indexed_sheets(self.layout.polygons)
        except GlobalTransferRejected:
            if not repair_source:
                raise
            from maya_retopology_repaired_seams import repaired_fan_edges

            self.sheets, self.sheet_by_face, corrected, contact, fan = _repaired_sheets(
                mesh, self.points, self.layout.polygons, checkpoint)
            native_keys = tuple((owner, tuple(sorted(triangle)))
                                for owner, triangle in zip(self.layout.owners, self.layout.triangles))
            self.normals = tuple(corrected[key] for key in native_keys)
            native_index = {key: index for index, key in enumerate(native_keys)}
            self.contact_points, self.contact_triangles, contact_owners = contact
            self.contact_owners = tuple(native_index[key] for key in contact_owners)
            self.contact_repaired = True
            raw_triangles, raw_faces, prepared_triangles, provenance = fan
            canonical_indices = tuple(native_index[face, tuple(sorted(triangle))]
                                      for face, triangle in zip(raw_faces, raw_triangles, strict=True))
            self.prepared_affine_origins = tuple(
                (canonical_indices[raw], tuple(tuple(weights[raw_triangles[raw].index(v)]
                                                      for v in self.layout.triangles[canonical_indices[raw]])
                                                for weights in rows)) for raw, rows in provenance)
            self.repaired_fan_edges = repaired_fan_edges(self.layout.polygons, raw_triangles, raw_faces,
                                                        canonical_indices, prepared_triangles, provenance)
        self.triangles_by_face = [[] for _ in self.layout.polygons]
        self.triangles_by_sheet = [[] for _ in self.sheets]
        for index, face in enumerate(self.layout.owners):
            self.triangles_by_face[face].append(index)
            self.triangles_by_sheet[self.sheet_by_face[face]].append(index)
        self.projections = {}
        self.tolerance = max(1e-10, max((max(axis) - min(axis) for axis in zip(*self.points)), default=1.) * 1e-8)

    def matches_stored_corner(self, vertex, world):
        from maya.api import OpenMaya as om

        if self.storage is None:
            transform = self.mesh.getPath().inclusiveMatrix()
            if transform.isSingular():
                return False
            self.storage = transform.inverse(), self.mesh.getPoints(om.MSpace.kObject)
        inverse, stored = self.storage
        local = om.MPoint(*world) * inverse
        return _same_storage_point(tuple(local)[:3], tuple(stored[vertex])[:3])

    def projection(self, sheet):
        if sheet not in self.projections:
            self.projections[sheet] = _Projection(self, self.triangles_by_sheet[sheet])
        return self.projections[sheet]


def _sheet_mapping(source, target, hints):
    if len(source.sheets) != len(target.sheets):
        raise GlobalTransferRejected("The regenerated mesh changed the number of indexed sheets.")
    if hints is not None:
        if len(hints) != len(target.layout.polygons):
            raise GlobalTransferRejected("Source-sheet provenance is incomplete.")
        source_ids = {sheet: index for index, sheet in enumerate(source.sheets)}
        scopes = {}
        result = []
        for sheet in target.sheets:
            used = {id(hints[face]): hints[face] for face in sheet}
            scope = frozenset().union(*(scopes.setdefault(key, frozenset(hint)) for key, hint in used.items()))
            if scope not in source_ids or any(not hint for hint in used.values()):
                raise GlobalTransferRejected("A regenerated sheet has conflicting indexed source identities.")
            result.append(source_ids[scope])
    elif len(source.sheets) == 1:
        result = [0]
    else:
        result = []
        for triangle_ids in target.triangles_by_sheet:
            choices = set()
            for offset in {0, len(triangle_ids) // 2, len(triangle_ids) - 1}:
                index = triangle_ids[offset]
                point = _blend(target.triangle_points[index], (1 / 3,) * 3)
                normal = target.normals[index]
                candidates = []
                for shell in range(len(source.sheets)):
                    hit, _, distance = source.projection(shell).nearest(point)
                    candidates.append((distance, _agreement(source.normals[hit], normal), shell))
                smallest = min(distance for distance, _, _ in candidates)
                close = sorted(((-score, shell) for distance, score, shell in candidates
                                if distance <= smallest + source.tolerance))
                if len(close) > 1 and close[1][0] - close[0][0] <= .2:
                    raise GlobalTransferRejected("Nearby source sheets cannot be distinguished at a regenerated face.")
                choices.add(close[0][1])
            if len(choices) != 1:
                raise GlobalTransferRejected("A regenerated sheet spans more than one original surface.")
            result.append(next(iter(choices)))
    if len(set(result)) != len(source.sheets):
        raise GlobalTransferRejected("Regenerated sheets do not correspond one-to-one with original indexed sheets.")
    return tuple(result)


class GlobalSurfaceCorrespondence:
    """Exact native triangle identities and the indexed sheet for each projected sample."""

    def __init__(self, source, target, source_faces_by_result_face=None, checkpoint=None):
        self._source_mesh = source
        self.source = _NativeSurface(source, checkpoint, repair_source=source_faces_by_result_face is not None)
        self.target = _NativeSurface(target, checkpoint)
        self.target_to_source = _sheet_mapping(self.source, self.target, source_faces_by_result_face)
        self.source_to_target = {source: target for target, source in enumerate(self.target_to_source)}
        self.checkpoint = checkpoint
        self.source_face_scopes = source_faces_by_result_face
        self._scoped_projections = {}

    def _source_projection(self, output_face):
        sheet = self.target_to_source[self.target.sheet_by_face[output_face]]
        if self.source_face_scopes is None:
            return self.source.projection(sheet)
        scope = self.source_face_scopes[output_face]
        if not isinstance(scope, frozenset):
            scope = frozenset(scope)
        # Sheet mapping already proved that these faces belong to this sheet.
        if len(scope) == len(self.source.sheets[sheet]):
            return self.source.projection(sheet)
        if scope not in self._scoped_projections:
            by_face = self.source.triangles_by_face
            if len(scope) == 1:
                indices = by_face[next(iter(scope))]
            else:
                indices = tuple(index for face in sorted(scope) for index in by_face[face])
            self._scoped_projections[scope] = _Projection(self.source, indices)
        return self._scoped_projections[scope]

    def source_hit(self, output_face, point):
        return self._source_projection(output_face).nearest(point)

    def source_hits(self, output_face, points):
        """Return arrays of exact source triangle IDs, corner weights, and distances."""
        return self._source_projection(output_face).nearest_batch(points)

    def target_hit(self, source_face, point):
        sheet = self.source_to_target[self.source.sheet_by_face[source_face]]
        return self.target.projection(sheet).nearest_verified(point)

    def _exact_vertex_sources(self, raw_by_face):
        samples = _canonical_corner_sources(self._source_mesh, self.source.layout, raw_by_face)
        verified = {}
        for face, corners in sorted(samples.items()):
            if not 0 <= face < len(self.target.layout.polygons):
                continue
            polygon = self.target.layout.polygons[face]
            if _verified_exact_corners(self, face, polygon, corners) is None:
                continue
            sheet = self.target.sheet_by_face[face]
            for vertex, (triangle, weights) in zip(polygon, corners, strict=True):
                row = _indexed_vertex_row(self.source.layout.triangles[triangle], weights)
                previous, _ = verified.setdefault((vertex, sheet), (row, triangle))
                if len(previous) != len(row) or any(a != b or abs(w - other) > 2e-15
                                                     for (a, w), (b, other) in zip(previous, row)):
                    raise GlobalTransferRejected("A regenerated vertex has conflicting certified indexed corner weights.")
        return verified

    def map_vertices(self, *, exact_corner_sources=None):
        """Return original vertex rows and canonical native triangle IDs for pose mapping."""
        exact = self._exact_vertex_sources(exact_corner_sources) if exact_corner_sources else {}
        rows = [None] * len(self.target.points)
        triangle_ids = [None] * len(rows)
        verified = set()
        for face, polygon in enumerate(self.target.layout.polygons):
            if self.checkpoint and face % 128 == 0:
                self.checkpoint("Binding each regenerated vertex to its original indexed sheet…")
            for vertex in polygon:
                key = vertex, self.target.sheet_by_face[face]
                if key in verified:
                    continue
                verified.add(key)
                certified = exact.get(key)
                if certified is None:
                    triangle, weights, _ = self.source_hit(face, self.target.points[vertex])
                    row = _indexed_vertex_row(self.source.layout.triangles[triangle], weights)
                else:
                    row, triangle = certified
                if rows[vertex] is not None and rows[vertex] != row:
                    raise GlobalTransferRejected("One regenerated vertex spans different original indexed sheets.")
                rows[vertex] = row
                triangle_ids[vertex] = triangle
        if any(row is None for row in rows):
            raise GlobalTransferRejected("A regenerated vertex lacks original indexed correspondence.")
        return tuple(rows), tuple(triangle_ids)

    def map_polygon_vertices(self, *, exact_corner_sources=None):
        """Return a pose-aware indexed mapping, its current world points and the exact vertex count."""
        from maya_retopology_indexed_surface import capture_polygon_coordinates

        rows, native_triangles = self.map_vertices(exact_corner_sources=exact_corner_sources)
        mapping = capture_polygon_coordinates(self.source.layout, rows, native_triangles)
        positions = [_blend([self.source.points[index] for index, _ in row], [weight for _, weight in row])
                     for row in rows]
        return mapping, positions, sum(len(row) == 1 for row in rows)

    def bound_geometry_peak(self, tolerance, *, max_cells=150000):
        """Cover every native triangle in both directions on its corresponding indexed sheet."""
        from maya_retopology_uv_accuracy import _closest

        upper, cells = 0., 0
        for direction, start, end, query in (
                ("source_to_result", self.source, self.target, self.target_hit),
                ("result_to_source", self.target, self.source, self.source_hit)):
            for triangle, face in enumerate(start.layout.owners):
                pending = [(start.triangle_points[triangle], 0)]
                while pending:
                    vertices, depth = pending.pop()
                    if cells >= max_cells or depth > 20:
                        return dict(status="unresolved", direction=direction, cells=cells, triangle=triangle)
                    if self.checkpoint and cells % 256 == 0:
                        self.checkpoint("Checking surface deviation between measured points…")
                    cells += 1
                    centre = _blend(vertices, (1 / 3,) * 3)
                    hit, _, distance = query(face, centre)
                    if not isfinite(distance):
                        return dict(status="unresolved", direction=direction, cells=cells, triangle=triangle)
                    if distance > tolerance:
                        source_face = face if direction == "source_to_result" else end.layout.owners[hit]
                        return dict(status="over_limit", direction=direction, cells=cells, triangle=triangle,
                                    sheet=start.sheet_by_face[face], source_face_id=source_face,
                                    result_face_id=end.layout.owners[hit] if direction == "source_to_result" else face,
                                    sample_kind="subtriangle_centre", distance_world=distance, point_world=centre)
                    target = end.triangle_points[hit]
                    # Interpolating the three projections within one convex target
                    # triangle provides a counterpart for every source point.
                    offsets = []
                    for vertex in vertices:
                        weights = _closest(vertex, target)
                        if weights is None or any(not isfinite(w) or w < 0. for w in weights):
                            offsets.append(min(dist(vertex, p) for p in target))
                        else:
                            offsets.append(dist(vertex, _blend(target, weights)))
                    if not all(map(isfinite, offsets)):
                        return dict(status="unresolved", direction=direction, cells=cells, triangle=triangle)
                    bound = max(offsets)
                    if bound <= tolerance:
                        upper = max(upper, bound)
                        continue
                    i = max(range(3), key=lambda j: dist(vertices[j], vertices[(j + 1) % 3]))
                    a, b, c = vertices[i], vertices[(i + 1) % 3], vertices[(i + 2) % 3]
                    mid = _blend((a, b), (.5, .5))
                    pending.extend([((a, mid, c), depth + 1), ((mid, b, c), depth + 1)])
        return dict(status="bounded", cells=cells, upper_world=upper)

    def measure_geometry(self, tolerance=None, *, collect_review_witnesses=False):
        """Measure bidirectional distances at every native corner, edge midpoint and centre."""
        directions = {}
        review_peaks = defaultdict(dict)
        source_sheet_ids = tuple(map(min, self.source.sheets))
        for label, start, end, query in (
            ("source_to_result", self.source, self.target, self.target_hit),
            ("result_to_source", self.target, self.source, self.source_hit),
        ):
            corners, midpoints = set(), set()
            maximum, count, squared, opposed = 0., 0, 0., 0
            totals_by_sheet = {}
            face_residuals = defaultdict(dict)
            worst = None
            for index, face in enumerate(start.layout.owners):
                if self.checkpoint and index % 128 == 0:
                    self.checkpoint("Measuring whole-mesh surface correspondence…")
                vertices = start.layout.triangles[index]
                positions = start.triangle_points[index]
                centre = _blend(positions, (1 / 3,) * 3)
                hit, _, distance = query(face, centre)
                opposed_sample = _agreement(start.normals[index], end.normals[hit]) < 0.
                opposed += opposed_sample
                samples = [(distance, "triangle_centre", index, centre, hit)]
                sheet = start.sheet_by_face[face]
                source_to_result = label == "source_to_result"
                source_sheet = sheet if source_to_result else self.target_to_source[sheet]
                for vertex, point in zip(vertices, positions):
                    key = sheet, vertex
                    if key not in corners:
                        corners.add(key)
                        hit, _, distance = query(face, point)
                        samples.append((distance, "native_vertex", vertex, point, hit))
                for a, b in _edges(vertices):
                    key = sheet, min(a, b), max(a, b)
                    if key not in midpoints:
                        midpoints.add(key)
                        point = _blend((start.points[a], start.points[b]), (.5, .5))
                        hit, _, distance = query(face, point)
                        samples.append((distance, "native_edge_midpoint", key[1:], point, hit))
                sheet_stats = totals_by_sheet.setdefault(sheet, dict(
                    source_sheet_id=source_sheet_ids[source_sheet], sample_count=0,
                    opposed_native_centres=0, samples_above_tolerance=0, worst_sample=None, squared_distance=0.))
                sheet_stats["sample_count"] += len(samples)
                sheet_stats["opposed_native_centres"] += opposed_sample
                count += len(samples)
                sum_squared = fsum(sample[0] ** 2 for sample in samples)
                squared += sum_squared
                sheet_stats["squared_distance"] += sum_squared
                for distance, kind, item, point, hit in samples:
                    original_face = face if source_to_result else end.layout.owners[hit]
                    peaks = face_residuals[sheet]
                    if distance > peaks.get(original_face, 0.):
                        peaks[original_face] = distance
                    if tolerance is not None:
                        if distance > tolerance:
                            sheet_stats["samples_above_tolerance"] += 1
                        if collect_review_witnesses and distance > tolerance * .5:
                            result_face = end.layout.owners[hit] if source_to_result else face
                            peaks_by_result = review_peaks[result_face]
                            peaks_by_result[original_face] = max(distance, peaks_by_result.get(original_face, 0.))
                    previous = sheet_stats["worst_sample"]
                    if previous is None or distance > previous["distance_world"]:
                        matched_face = end.layout.owners[hit]
                        sheet_stats["worst_sample"] = dict(
                            distance_world=distance, sample_kind=kind, sample_id=item,
                            point_world=point, starting_face=face, matched_face=matched_face, sheet=sheet,
                            source_sheet_id=sheet_stats["source_sheet_id"],
                            source_face_id=face if source_to_result else matched_face,
                            result_face_id=matched_face if source_to_result else face)
                    if worst is None or distance > maximum:
                        maximum, worst = distance, sheet_stats["worst_sample"]
            for sheet, sheet_stats in totals_by_sheet.items():
                peaks = face_residuals[sheet]
                sheet_stats["worst_source_faces"] = sorted(peaks.items(), key=lambda row: (-row[1], row[0]))[:16]
                sheet_stats["rms_distance_world"] = sqrt(sheet_stats.pop("squared_distance") / sheet_stats["sample_count"])
            directions[label] = dict(max_sample_distance_world=maximum,
                                     rms_distance_world=sqrt(squared / count),
                                     sample_count=count, opposed_native_centres=opposed,
                                     worst_sample=worst, sheets=totals_by_sheet)
        report = dict(method="bidirectional_indexed_sheet_native_samples", directions=directions,
                    max_sample_distance_world=max(d["max_sample_distance_world"] for d in directions.values()),
                    continuous_maximum_certified=False, indexed_sheets=len(self.target_to_source),
                    tolerance_world=tolerance)
        if collect_review_witnesses:
            report["review_face_witnesses"] = dict(review_peaks)
        return report

    def measure_contacts(self, *, tolerance, max_work=2_000_000, seconds=8.0):
        """Exhaustively detect native contacts and compare measured contact regions by original side."""
        from maya_retopology_quad_recovery import native_self_contact

        if not isfinite(tolerance) or tolerance < 0.:
            raise ValueError("Contact matching requires a nonnegative finite world-space tolerance.")
        report = dict(status="unverified", reason=None, tolerance_world=tolerance,
                      contact_localization="intersection_extrema_midpoints_and_indexed_side_projection",
                      continuous_contact_matching_certified=False, source_pair_count=None, result_pair_count=None,
                      source_used_fan_repair=getattr(self.source, "contact_repaired", False),
                      source_scan_complete=False, result_scan_complete=False,
                      source_checked_pairs=None, result_checked_pairs=None, compared_result_pairs=0,
                      matched_pair_count=0, introduced_pair_count=0, introduced_pairs=[])
        scans = []
        for label, surface in (("source", self.source), ("result", self.target)):
            scan = native_self_contact(surface.contact_points, surface.contact_triangles,
                                       checkpoint=self.checkpoint, max_work=max_work, seconds=seconds,
                                       collect_all=True)
            scans.append(scan)
            report[f"{label}_pair_count"] = len(scan["pairs"])
            report[f"{label}_checked_pairs"] = scan["checked_pairs"]
            report[f"{label}_scan_complete"] = scan["status"] != "incomplete"
            if scan["status"] == "incomplete":
                report["reason"] = f"{label.capitalize()} contact scan incomplete. {scan['reason']}"
                return report
        old, new = scans
        source_sheet_ids = tuple(map(min, self.source.sheets))
        if len(source_sheet_ids) > 1 and old["pairs"]:
            from maya_retopology_regional_rebuild import contact_visibility_seeds

            seeds, between_sheets = contact_visibility_seeds(self.source, old["pairs"])
            report.update(source_visibility_probe_triangles=seeds, source_cross_sheet_contact_pairs=between_sheets)
        source_pairs = defaultdict(list)
        for i, j in old["pairs"]:
            a, b = self.source.contact_owners[i], self.source.contact_owners[j]
            if a != b:
                source_pairs[min(a, b), max(a, b)].append((i, j))
        regions = {}
        deadline = monotonic() + seconds
        work = 0
        for pair_number, pair in enumerate(new["pairs"]):
            if pair_number % 16 == 0 and self.checkpoint:
                self.checkpoint("Comparing each regenerated contact with its original indexed sides…")
            triangles = tuple(self.target.contact_owners[i] for i in pair)
            faces = tuple(self.target.layout.owners[i] for i in triangles)
            geometry = tuple(self.target.triangle_points[i] for i in triangles)
            try:
                witnesses, _, normals = _contact_witnesses(*geometry, self.target.tolerance)
            except GlobalTransferRejected as exc:
                report["reason"] = str(exc)
                return report
            if not witnesses:
                report["reason"] = f"Could not localize regenerated native contact {triangles}."
                return report
            centres = tuple(_blend(points, (1. / 3,) * 3) for points in geometry)
            source_sheets = tuple(self.target_to_source[self.target.sheet_by_face[face]] for face in faces)
            unmatched = None
            source_face_ids = ()
            source_supported_face_ids = ()
            for point in _contact_samples(witnesses):
                work += 1
                if work > max_work or monotonic() >= deadline:
                    report["reason"] = "Contact correspondence reached its localization budget."
                    return report
                sides = []
                projected = []
                for face, centre, normal in zip(faces, centres, normals):
                    candidates = set()
                    source_triangles = set()
                    for fraction in (.005, .025, .1):
                        inset = _blend((point, centre), (1. - fraction, fraction))
                        try:
                            hit, _, drift = self.source_hit(face, inset)
                        except RuntimeError as exc:
                            report["reason"] = f"Could not project regenerated contact side {face}. {exc}"
                            return report
                        source_triangles.add(hit)
                        if (_agreement(normal, self.source.normals[hit]) >= 0.
                                and drift <= tolerance + dist(point, inset)):
                            candidates.add(hit)
                    sides.append(candidates)
                    projected.append(tuple(sorted({self.source.layout.owners[i] for i in source_triangles})))
                possible = {(min(a, b), max(a, b)) for a in sides[0] for b in sides[1]} & source_pairs.keys()
                matched = False
                for exact_pair in (pair for original in sorted(possible) for pair in source_pairs[original]):
                    work += 1
                    if work > max_work or monotonic() >= deadline:
                        report["reason"] = "Contact correspondence reached its localization budget."
                        return report
                    if exact_pair not in regions:
                        original_geometry = tuple(tuple(self.source.contact_points[v]
                                                        for v in self.source.contact_triangles[i]) for i in exact_pair)
                        try:
                            intersections, coplanar, original_normals = _contact_witnesses(
                                *original_geometry, self.source.tolerance)
                        except GlobalTransferRejected as exc:
                            report["reason"] = str(exc)
                            return report
                        if not intersections:
                            report["reason"] = f"Could not localize scanned original contact {exact_pair}."
                            return report
                        regions[exact_pair] = (*original_geometry, intersections, coplanar, original_normals)
                    if _near_contact(point, regions[exact_pair], tolerance):
                        matched = True
                        break
                if not matched:
                    unmatched = point
                    source_face_ids = tuple(projected)
                    source_supported_face_ids = tuple(
                        tuple(sorted({self.source.layout.owners[i] for i in side})) for side in sides)
                    break
            report["compared_result_pairs"] += 1
            if unmatched is None:
                report["matched_pair_count"] += 1
                continue
            report["introduced_pair_count"] += 1
            report["introduced_pairs"].append(dict(result_native_triangles=triangles, result_faces=faces,
                                                   same_sheet=source_sheets[0] == source_sheets[1],
                                                   source_sheet_ids=tuple(source_sheet_ids[i] for i in source_sheets),
                                                   source_face_ids=source_face_ids,
                                                   source_supported_face_ids=source_supported_face_ids,
                                                   unmatched_witness_world=unmatched))
        report["status"] = "introduced_contacts" if report["introduced_pair_count"] else "ok"
        if report["introduced_pair_count"]:
            report["reason"] = "Regenerated native contacts lack matching measured original sides and locations."
            owners = tuple(self.source.layout.owners[native] for native in self.source.contact_owners)
            sides = tuple((source_sheet_ids[self.source.sheet_by_face[face]], face) for face in owners)
            report["original_contact_face_pairs"] = tuple(sorted({
                tuple(sorted((sides[a], sides[b]))) for a, b in old["pairs"] if owners[a] != owners[b]
            }))
        return report


def map_global_vertices(source, result, sheets, checkpoint=None):
    """Bind every regenerated vertex to original native vertex weights without editing either mesh."""
    return GlobalSurfaceCorrespondence(source, result, sheets, checkpoint).map_vertices()


def _measured_regional_peak_improvement(sheet, peak_tolerance):
    repair = sheet.get("regional_repair") or {}
    retry = sheet.get("native_retry_choice") or {}
    if repair.get("status") != "applied" or not repair.get("regional_cut_edges") or retry.get("status") != "rebuilt":
        return False
    trial = next((row for row in retry.get("trials", ()) if row.get("method") == "regional"), {})
    previous = retry.get("previous") or {}
    shape = ("source_peak_world", "result_peak_world", "source_rms_world", "result_rms_world")
    if any(key not in row or not isfinite(row[key]) or row[key] < 0. for row in (trial, previous) for key in shape):
        return False
    before = max(previous[key] for key in shape[:2])
    after = max(trial[key] for key in shape[:2])
    epsilon = max(1e-8, peak_tolerance * .001)
    return before - after > epsilon and all(
        trial[key] <= previous[key] + max(epsilon, .03 * previous[key]) for key in shape[2:])


def paint_failure_sheets(mapping, report):
    """Localize independently measured cuts and drift to original indexed sheets."""
    failures = defaultdict(set)
    sets = report.get("uv_accuracy", {}).get("sets", {})
    rows = [row for row in sets.values() if row.get("status") not in {"ok", "skipped_empty"}]
    material = report.get("material_review", {})
    if material.get("status") == "unsafe":
        rows.append(material)
    if not rows:
        return failures
    sheet_ids = tuple(map(min, mapping.source.sheets))
    target_faces = {face for row in rows for key in ("split_required_target_face_ids", "problematic_target_face_ids")
                    for face in row.get(key, ())}
    for surface, key in ((mapping.source, "unrepresented_source_edges"), (mapping.target, "unexpected_result_edges")):
        missing = {tuple(sorted(edge)) for row in rows for edge in row.get(key, ())}
        if not missing:
            continue
        for face, polygon in enumerate(surface.layout.polygons):
            if mapping.checkpoint and face % 1024 == 0:
                mapping.checkpoint("Locating the source surfaces affected by measured paint errors…")
            if not any((min(a, b), max(a, b)) in missing for a, b in _edges(polygon)):
                continue
            if surface is mapping.source:
                failures[sheet_ids[surface.sheet_by_face[face]]].add(face)
            else:
                target_faces.add(face)
    for face in target_faces:
        sheet_id = sheet_ids[mapping.target_to_source[mapping.target.sheet_by_face[face]]]
        witnesses = failures[sheet_id]
        if mapping.source_face_scopes and len(mapping.source_face_scopes[face]) == 1:
            witnesses.update(mapping.source_face_scopes[face])
    return failures


def plan_global_retry(distances, contacts, sheet_flow, *, peak_tolerance, rms_tolerance,
                      sheet_density=None, exact_sheet_ids=(), paint_sheets=None, guide_sheets=None):
    """Choose one bounded next pass from measurements with original source sheet identities."""
    sheets = {row['source_sheet_id']: row for row in sheet_flow}
    if not sheets:
        return None
    primary = min(sheets, key=lambda sheet: sheets[sheet]['sheet'])
    density = dict(sheet_density or {})
    exact = set(exact_sheet_ids)
    nonnative = exact | {key for key, row in sheets.items() if not row['native']}
    reasons, faces = defaultdict(set), defaultdict(set)
    minimum_native_area = .8 * fsum(row['area'] for row in sheets.values())
    minimum_native_triangles = .8 * sum(row['source_triangles'] for row in sheets.values())

    def can_keep_exact(sheet):
        if sheet == primary or (density.get(sheet, 1) < 2 and sheet not in (paint_sheets or {})
                                and sheet not in (guide_sheets or {})):
            return False
        remaining = [row for key, row in sheets.items() if key not in nonnative and key != sheet]
        return (fsum(row.get('native_source_area', row['area']) for row in remaining) >= minimum_native_area
                and sum(row.get('native_source_triangles', row['source_triangles']) for row in remaining)
                >= minimum_native_triangles)

    for direction in (distances or {}).get('directions', {}).values():
        squared_limit = rms_tolerance ** 2
        excess = direction['sample_count'] * (direction['rms_distance_world'] ** 2 - squared_limit)
        rms_contributors = []
        for row in direction['sheets'].values():
            sheet = row['source_sheet_id']
            if sheet not in sheets:
                continue
            worst = row['worst_sample']
            peak_failed = worst['distance_world'] > peak_tolerance
            if peak_failed:
                reasons[sheet].add('surface_peak')
                faces[sheet].update(face for face, distance in row.get('worst_source_faces', ())
                                    if distance > peak_tolerance)
                faces[sheet].add(worst['source_face_id'])
            contribution = row['sample_count'] * (row['rms_distance_world'] ** 2 - squared_limit)
            if excess > 0 and contribution > 0 and sheet not in nonnative:
                rms_contributors.append((peak_failed, contribution, sheet, worst['source_face_id']))

        # Start with sheets already due for peak repair, then the largest
        # remaining contributors to this direction's whole-mesh RMS error.
        for _, contribution, sheet, face in sorted(rms_contributors, reverse=True):
            reasons[sheet].add('surface_rms')
            faces[sheet].add(face)
            excess -= contribution
            if excess <= 0:
                break

    contact = contacts or {}
    if contact.get('status') == 'introduced_contacts':
        for pair in contact['introduced_pairs']:
            side_ids = pair['source_sheet_ids']
            candidates = {sheet for sheet in set(side_ids) & (sheets.keys() - nonnative)
                          if density.get(sheet, 1) < 4 or can_keep_exact(sheet)}
            measured = {sheet for sheet in candidates if reasons.get(sheet, set()) & {'surface_peak', 'surface_rms'}}
            if measured:
                candidates = measured
            elif primary in candidates and len(candidates) > 1:
                candidates.remove(primary)
            for sheet, source_faces in zip(side_ids, pair['source_face_ids']):
                if sheet in candidates:
                    reasons[sheet].add('contact_side')
                    faces[sheet].update(source_faces)

    for sheet, source_faces in (paint_sheets or {}).items():
        if sheet in sheets and sheet not in nonnative:
            reasons[sheet].add('original_paint')
            faces[sheet].update(source_faces)

    for sheet, source_faces in (guide_sheets or {}).items():
        if sheet in sheets and sheet not in nonnative:
            reasons[sheet].add('unmet_guide')
            faces[sheet].update(source_faces)

    decisions = []
    for sheet in sorted(reasons, key=lambda i: (sheets[i]['area'], sheets[i]['source_triangles'], i)):
        if sheet in nonnative:
            continue
        multiplier = density.get(sheet, 1)
        exact_available = can_keep_exact(sheet)
        regional_peak_retry = (exact_available and multiplier == 2 and "surface_peak" in reasons[sheet]
                               and _measured_regional_peak_improvement(sheets[sheet], peak_tolerance))
        if exact_available and not regional_peak_retry:
            action = 'retain_exact_sheet'
            exact.add(sheet)
            nonnative.add(sheet)
            density.pop(sheet, None)
        elif multiplier < 4 and reasons[sheet] != {'original_paint'}:
            action = 'increase_native_density'
            density[sheet] = min(4, 2 * multiplier)
        else:
            continue
        decision = dict(source_sheet_id=sheet, source_face_ids=tuple(sorted(faces[sheet])),
                        reasons=tuple(sorted(reasons[sheet])), action=action)
        if regional_peak_retry:
            decision["preserve_native_reason"] = "measured_regional_peak_improvement"
        decisions.append(decision)
    if not decisions:
        return None
    return dict(sheet_density=density, exact_sheet_ids=tuple(sorted(exact)), decisions=decisions)


class _UV:
    def __init__(self, mesh, layout, name):
        self.coordinates = tuple(zip(*mesh.getUVs(name)))
        counts, assignments = mesh.getAssignedUVs(name)
        if (len(counts) != len(layout.polygons) or sum(counts) != len(assignments)
                or any(count not in (0, len(poly)) for count, poly in zip(counts, layout.polygons))
                or not all(isfinite(value) for pair in self.coordinates for value in pair)
                or any(not 0 <= index < len(self.coordinates) for index in assignments)):
            raise GlobalTransferRejected(f"UV set {name} has invalid face-corner assignments.")
        self.faces = []
        offset = 0
        for count in counts:
            self.faces.append(tuple(assignments[offset:offset + count]))
            offset += count
        self.triangles = [tuple(self.faces[face][corner] for corner in corners) if self.faces[face] else ()
                          for face, corners in zip(layout.owners, layout.corners)]
        _, shells = mesh.getUvShellsIds(name) if assignments else (0, ())
        self.charts = []
        for row in self.faces:
            identifiers = {shells[index] for index in row}
            if len(identifiers) > 1:
                raise GlobalTransferRejected(f"A face in UV set {name} spans conflicting source charts.")
            self.charts.append(next(iter(identifiers), None))
        self.cuts = _uv_cuts(layout.polygons, self.faces)
        self.cut_faces = {face for sides in self.cuts.values() for face in sides}

    def sample(self, triangle, weights):
        row = self.triangles[triangle]
        if row:
            return _blend([self.coordinates[index] for index in row], weights)


def _uv_cuts(polygons, uv_faces):
    """Include internal slits defined by UV IDs even inside one Maya UV island."""
    cuts = {}
    for edge, uses in _edge_uses(polygons).items():
        if len(uses) != 2:
            continue
        a, b = (row[0] for row in uses)
        pair = [tuple(uv_faces[face][polygons[face].index(vertex)] for vertex in edge)
                if uv_faces[face] else () for face in (a, b)]
        if pair[0] != pair[1]:
            cuts[edge] = (a, b)
    return cuts


_INTERIOR = ((1 / 3,) * 3, (.8, .1, .1), (.1, .8, .1), (.1, .1, .8))


def _native_order_map(mesh, layout):
    from maya_retopology_mixed_feature_flow import _oriented

    canonical = {(owner, tri): index for index, (owner, tri) in enumerate(zip(layout.owners, layout.triangles))}
    counts, indices = mesh.getTriangles()
    vertices = iter(indices)
    by_raw = []
    for owner, count in enumerate(counts):
        for _ in range(count):
            raw = next(vertices), next(vertices), next(vertices)
            ordered = _oriented(raw)
            index = canonical.get((owner, ordered))
            by_raw.append(None if index is None else (index, tuple(raw.index(v) for v in ordered)))
    return by_raw


def _canonical_corner_sources(mesh, layout, raw_by_face):
    """Translate raw Maya triangle ordinals and weights into the transfer layout's order."""
    if not raw_by_face:
        return {}
    by_raw = _native_order_map(mesh, layout)
    result = {}
    for face, samples in raw_by_face.items():
        corners = []
        for raw, weights in samples:
            if not 0 <= raw < len(by_raw) or by_raw[raw] is None:
                break
            index, order = by_raw[raw]
            corners.append((index, tuple(weights[slot] for slot in order)))
        else:
            result[face] = tuple(corners)
    return result


def _registered_native_corners(mapping, source_mesh, result_mesh, raw_by_face):
    """Bind independently owned result triangles to actual Maya triangle and corner order."""
    source, target = mapping.source, mapping.target
    source_map = _native_order_map(source_mesh, source.layout)
    target_map = _native_order_map(result_mesh, target.layout)
    counts = result_mesh.getTriangles()[0]
    if (mapping.source_face_scopes is None or len(raw_by_face) != len(counts)
            or len(target_map) != len(target.layout.triangles)):
        raise GlobalTransferRejected("Incomplete native paint registration.")
    canonical = [None] * len(target_map)
    raw_target = 0
    for face, (records, count) in enumerate(zip(raw_by_face, counts, strict=True)):
        if len(records) != count:
            raise GlobalTransferRejected("Native paint registration omitted a result triangle.")
        face_owners = set()
        for corners in records:
            mapped = target_map[raw_target]
            raw_target += 1
            if mapped is None or len(corners) != 3:
                raise GlobalTransferRejected("The evaluated result changed its registered native layout.")
            index, order = mapped
            source_indices = {raw for raw, _ in corners}
            if len(source_indices) != 1:
                raise GlobalTransferRejected("A result triangle spans multiple registered source triangles.")
            raw_source = next(iter(source_indices))
            if not 0 <= raw_source < len(source_map) or source_map[raw_source] is None:
                raise GlobalTransferRejected("A registered original triangle could not be identified.")
            owner, source_order = source_map[raw_source]
            face_owners.add(source.layout.owners[owner])
            barycentric = []
            for vertex, slot in zip(target.layout.triangles[index], order, strict=True):
                _, raw = corners[slot]
                if (len(raw) != 3 or any(not isfinite(v) or not 0 <= v <= 1 for v in raw)
                        or abs(fsum(raw) - 1) > 1e-12):
                    raise GlobalTransferRejected("Invalid source weights on a registered result corner.")
                row = tuple(raw[i] for i in source_order)
                if not target.matches_stored_corner(vertex, _blend(source.triangle_points[owner], row)):
                    raise GlobalTransferRejected("A result vertex moved outside its registered source corner.")
                barycentric.append(row)
            if canonical[index] is not None:
                raise GlobalTransferRejected("More than one native triangle claimed the same result triangle.")
            canonical[index] = (owner, tuple(barycentric))
        if face_owners != mapping.source_face_scopes[face]:
            raise GlobalTransferRejected("A result face does not match its registered original surface sides.")
    if any(record is None for record in canonical):
        raise GlobalTransferRejected("The evaluated result contains an unregistered native triangle.")
    return canonical


def _indexed_vertex_row(triangle, weights):
    return tuple(sorted((vertex, weight) for vertex, weight in zip(triangle, weights) if weight > 0.))


_FLOAT_COORD = Struct("=f")
_FLOAT_COORD_BITS = Struct("=i")


def _adjacent_float32(before, after):
    """Compare stored float32 coordinates, treating both signs of zero alike."""
    if not isfinite(before) or not isfinite(after):
        return False

    def ordered_bits(value):
        bits, = _FLOAT_COORD_BITS.unpack(_FLOAT_COORD.pack(value))
        return bits if bits >= 0 else -(bits & 0x7fffffff)

    try:
        return abs(ordered_bits(before) - ordered_bits(after)) <= 1
    except OverflowError:
        return False


def verify_roundtrip_coordinate_storage(warm_object, cold_object, warm_world, cold_world, span):
    """Bound ASCII drift independently of shape, UV and contact budgets."""
    if not isfinite(span) or span <= 0. or not len(warm_object) or not (
            len(warm_object) == len(cold_object) == len(warm_world) == len(cold_world)):
        raise GlobalTransferRejected("Maya file readback changed the vertex storage domain.")
    if any(not _adjacent_float32(a, b) for warm, cold in zip(warm_object, cold_object, strict=True)
           for a, b in zip(warm, cold, strict=True)):
        raise GlobalTransferRejected("Maya file readback moved an object-space coordinate by more than one float32 step.")
    deltas = tuple(dist(a, b) for a, b in zip(warm_world, cold_world, strict=True))
    limit = span * 1e-8
    if any(not isfinite(delta) or delta > limit for delta in deltas):
        raise GlobalTransferRejected("Maya file readback moved vertices outside the independent world storage bound.")
    return {"max_world_storage_delta": max(deltas), "world_storage_limit": limit,
            "max_object_storage_delta": max(dist(a, b) for a, b in zip(warm_object, cold_object, strict=True))}


def _same_storage_point(expected, observed):
    """Accept double coordinates or their Maya float mesh storage values."""
    for value, actual in zip(expected, observed, strict=True):
        if not isfinite(value) or not isfinite(actual):
            return False
        arithmetic = max(1e-12, 8 * ulp(value))
        if abs(value - actual) <= arithmetic:
            continue
        # An inverse transform can land a few double ULPs either side of an
        # exact float midpoint. Only accept a value that really rounds there.
        try:
            if not any(_FLOAT_COORD.unpack(_FLOAT_COORD.pack(v))[0] == actual
                       for v in (value, value - arithmetic, value + arithmetic)):
                return False
        except OverflowError:
            return False
    return True


def _verified_exact_corners(mapping, face, polygon, samples):
    """Use stored triangle corners only while they still reconstruct this native output face."""
    if not samples or len(samples) != len(polygon) or mapping.source_face_scopes is None:
        return None
    source = mapping.source
    triangle = samples[0][0]
    if not 0 <= triangle < len(source.triangle_points):
        return None
    owner = source.layout.owners[triangle]
    if mapping.source_face_scopes[face] != frozenset((owner,)):
        return None
    points = source.triangle_points[triangle]
    for vertex, (index, weights) in zip(polygon, samples):
        if (index != triangle or len(weights) != 3 or not all(isfinite(w) and 0. <= w <= 1. for w in weights)
                or abs(fsum(weights) - 1.) > 1e-12):
            return None
        expected = _blend(points, weights)
        if hasattr(mapping.target, "matches_stored_corner"):
            agrees = mapping.target.matches_stored_corner(vertex, expected)
        else:
            agrees = _same_storage_point(expected, mapping.target.points[vertex])
        if not agrees:
            return None
    return owner


def _face_transfers(mapping, exact_corner_sources=None):
    source, target = mapping.source, mapping.target
    corners, interiors = [], []
    for face, polygon in enumerate(target.layout.polygons):
        if mapping.checkpoint and face % 128 == 0:
            mapping.checkpoint("Mapping new face corners against original indexed paint charts…")
        samples = exact_corner_sources.get(face) if exact_corner_sources else None
        owner = _verified_exact_corners(mapping, face, polygon, samples) if samples else None
        if owner is not None:
            corners.append([(triangle, triangle, weights) for triangle, weights in samples])
            interiors.append([owner])
            continue
        inside = _blend([target.points[v] for v in polygon], (1 / len(polygon),) * len(polygon))
        row = []
        for vertex in polygon:
            point = target.points[vertex]
            anchor, _, _ = mapping.source_hit(face, _blend((point, inside), (.98, .02)))
            nearest, weights, _ = mapping.source_hit(face, point)
            row.append((anchor, nearest, weights))
        corners.append(row)
        samples = []
        for index in target.triangles_by_face[face]:
            for weights in _INTERIOR:
                triangle, _, _ = mapping.source_hit(face, _blend(target.triangle_points[index], weights))
                samples.append(source.layout.owners[triangle])
        interiors.append(samples)
    return corners, interiors


def _build_uv_rows(mapping, source_uv, corners, interiors):
    from maya_retopology_uv_accuracy import _closest

    source, target = mapping.source, mapping.target
    counts, assignments, coordinates = [], [], []
    incompatible_faces = []
    index_at = defaultdict(list)
    for face, (polygon, row, samples) in enumerate(zip(target.layout.polygons, corners, interiors)):
        expected = source_uv.charts[samples[0]]
        if any(source_uv.charts[sample] != expected for sample in samples):
            incompatible_faces.append(face)
        if expected is None:
            counts.append(0)
            continue
        counts.append(len(polygon))
        for vertex, (anchor, nearest, weights) in zip(polygon, row):
            if source_uv.charts[source.layout.owners[anchor]] != expected:
                anchor = next(index for index in source.triangles_by_face[samples[0]]
                              if source_uv.triangles[index])
            first = source.layout.owners[anchor]
            second = source.layout.owners[nearest]
            shared = set(source.layout.polygons[first]) & set(source.layout.polygons[second])
            across_uncut_edge = len(shared) == 2 and tuple(sorted(shared)) not in source_uv.cuts
            both_cut_faces = first in source_uv.cut_faces and second in source_uv.cut_faces
            can_follow = (source_uv.charts[second] == expected
                          and (first == second or not both_cut_faces or across_uncut_edge))
            if not can_follow:
                nearest = anchor
                weights = _closest(target.points[vertex], source.triangle_points[anchor])
            position = source_uv.sample(nearest, weights)
            # Keep different source corners distinct even when a deliberately
            # split UV pair happens to have the same numeric coordinates.
            source_ids = source_uv.triangles[nearest]
            basis = tuple(sorted(index for index, weight in zip(source_ids, weights) if weight > 1e-7))
            matches = index_at[vertex, expected]
            chosen = next((index for index, keys in matches
                           if basis == keys and dist(position, coordinates[index]) <= 2e-7), None)
            if chosen is None:
                chosen = len(coordinates)
                coordinates.append(position)
                matches.append((chosen, basis))
            assignments.append(chosen)
    return counts, assignments, coordinates, incompatible_faces


def _write_uvs(source, result, names, rows):
    from maya import cmds

    shape = result.fullPathName()
    old_names = tuple(result.getUVSetNames())
    if old_names and names and old_names[0] not in names:
        cmds.polyUVSet(shape, rename=True, uvSet=old_names[0], newUVSet=names[0])
    for name in names:
        if name not in result.getUVSetNames():
            result.createUVSet(name)
        counts, indices, positions, _ = rows[name]
        result.clearUVs(name)
        if positions:
            u, v = zip(*positions)
            result.setUVs(u, v, name)
            result.assignUVs(counts, indices, name)
    if names:
        result.setCurrentUVSetName(source.currentUVSetName())
    for name in set(result.getUVSetNames()) - set(names):
        cmds.polyUVSet(shape, delete=True, uvSet=name)
    if set(result.getUVSetNames()) != set(names):
        raise GlobalTransferRejected("Maya could not preserve the original named UV sets.")


def _seam_segments(surface, cuts, labels, sheet_ids):
    rows = defaultdict(list)
    for edge, (left, right) in cuts.items():
        sheet = surface.sheet_by_face[left]
        if sheet != surface.sheet_by_face[right]:
            raise GlobalTransferRejected("A paint border has faces on different indexed sheets.")
        start, end = (surface.points[vertex] for vertex in edge)
        key = sheet_ids[sheet], frozenset((labels[left], labels[right]))
        rows[key].append((edge, start, end))
    return rows


def _seam_segment_covered(start, end, segments, tolerance):
    length = dist(start, end)
    if length <= tolerance:
        return False
    axis = tuple((b - a) / length for a, b in zip(start, end))
    bounds = tuple((min(a, b) - tolerance, max(a, b) + tolerance) for a, b in zip(start, end))
    intervals = []
    for _, first, last in segments:
        if any((a < low and b < low) or (a > high and b > high)
               for a, b, (low, high) in zip(first, last, bounds)):
            continue
        distances = tuple(sum((value - a) * direction for value, a, direction in zip(point, start, axis))
                          for point in (first, last))
        low, high = sorted(distances)
        if high < -tolerance or low > length + tolerance:
            continue
        if any(dist(point, tuple(a + direction * along for a, direction in zip(start, axis))) > tolerance
               for point, along in zip((first, last), distances)):
            continue
        intervals.append((max(0., low), min(length, high)))
    covered = 0.
    for low, high in sorted(intervals):
        if high <= low + tolerance:
            continue
        if low > covered + tolerance:
            return False
        if low < covered - tolerance:
            return False
        covered = max(covered, high)
    return covered >= length - tolerance


def _indexed_seam_parents(mapping, target_cuts, exact_corners, native_registration=None):
    """Read indexed edge ownership only from current, verified native face corners."""
    source, target = mapping.source, mapping.target
    parents, verified = {}, {}
    for index, (edge, sides) in enumerate(target_cuts.items()):
        if mapping.checkpoint and index % 128 == 0:
            mapping.checkpoint("Verifying indexed paint border subdivisions…")
        rows = []
        for face in sides:
            if native_registration is not None:
                # A quad may contain two original triangles. Its boundary
                # segment belongs to the evaluated triangle on this side.
                incident = [i for i in target.triangles_by_face[face]
                            if all(v in target.layout.triangles[i] for v in edge)]
                if len(incident) != 1:
                    break
                native, = incident
                triangle, weights = native_registration[native]
                owner = source.layout.owners[triangle]
                corners = {vertex: dict(_indexed_vertex_row(source.layout.triangles[triangle], bary))
                           for vertex, bary in zip(target.layout.triangles[native], weights, strict=True)}
            elif face not in verified:
                polygon = target.layout.polygons[face]
                samples = exact_corners.get(face)
                owner = _verified_exact_corners(mapping, face, polygon, samples)
                verified[face] = None if owner is None else (owner, {
                    vertex: dict(_indexed_vertex_row(source.layout.triangles[triangle], weights))
                    for vertex, (triangle, weights) in zip(polygon, samples, strict=True)
                })
            if native_registration is None:
                record = verified[face]
                if record is None:
                    break
                owner, corners = record
            first, last = (corners[vertex] for vertex in edge)
            support = tuple(sorted(first.keys() | last.keys()))
            sheet = mapping.target_to_source[target.sheet_by_face[face]]
            if len(support) != 2 or source.sheet_by_face[owner] != sheet:
                break
            end = support[-1]
            rows.append((owner, support, (first.get(end, 0.), last.get(end, 0.))))
        if len(rows) != 2:
            continue
        (left, support, parameters), (right, other_support, other_parameters) = rows
        if (left != right and support == other_support and parameters[0] != parameters[1]
                and all(abs(a - b) <= 2e-15 for a, b in zip(parameters, other_parameters))):
            parents[edge] = support, (left, right), parameters
    return parents


def _indexed_seam_coverage(source_cuts, target_cuts, source_labels, target_labels, parents):
    """Prove each original cut has a complete, welded chain on the same two sides."""
    if not parents:
        return set(), set()
    spans = defaultdict(list)
    for edge, faces in target_cuts.items():
        evidence = parents.get(edge)
        if evidence is None:
            continue
        support, owners, parameters = evidence
        cut_sides = source_cuts.get(support)
        if cut_sides is None or set(cut_sides) != set(owners):
            continue
        if any(target_labels[face] != source_labels[owner] for face, owner in zip(faces, owners)):
            continue
        first, last = parameters
        start, end = edge
        if first > last:
            first, last, start, end = last, first, end, start
        spans[support].append((first, last, start, end, edge))

    source_proven, target_proven = set(), set()
    for support, pieces in spans.items():
        pieces.sort()
        if (pieces[0][0] == 0. and pieces[-1][1] == 1.
                and all(abs(a[1] - b[0]) <= 2e-15 and a[3] == b[2]
                        for a, b in zip(pieces, pieces[1:]))):
            source_proven.add(support)
            target_proven.update(piece[-1] for piece in pieces)
    return source_proven, target_proven


def _seam_misses(mapping, source_cuts, target_cuts, source_labels, target_labels, *, indexed=((), ())):
    """Check full edge coverage in both directions on the same sheet and paint identities."""
    source, target = mapping.source, mapping.target
    source_proven, target_proven = indexed
    # A proven subdivision belongs exclusively to its indexed original cut.
    # It cannot hide the loss of a different, geometrically neighboring slit.
    if source_proven:
        source_cuts = {edge: sides for edge, sides in source_cuts.items() if edge not in source_proven}
    if target_proven:
        target_cuts = {edge: sides for edge, sides in target_cuts.items() if edge not in target_proven}
    source_rows = _seam_segments(source, source_cuts, source_labels, range(len(source.sheets)))
    target_rows = _seam_segments(target, target_cuts, target_labels, mapping.target_to_source)
    tolerance = 4. * max(source.tolerance, target.tolerance)

    def missing(rows, other):
        misses = []
        index = 0
        for key, segments in rows.items():
            candidates = other.get(key, ())
            for edge, start, end in segments:
                if mapping.checkpoint and index % 128 == 0:
                    mapping.checkpoint("Checking original UV and material border coverage…")
                if not _seam_segment_covered(start, end, candidates, tolerance):
                    misses.append(edge)
                index += 1
        return sorted(misses)

    return missing(source_rows, target_rows), missing(target_rows, source_rows)


def _uv_chart_conflicts(expected, assigned):
    from_source, from_target = defaultdict(set), defaultdict(set)
    for original, actual in zip(expected, assigned):
        from_source[original].add(actual)
        from_target[actual].add(original)
    return {face for face, (original, actual) in enumerate(zip(expected, assigned))
            if (original is None) != (actual is None) or len(from_source[original]) != 1
            or len(from_target[actual]) != 1}


def _material_edges(polygons, labels):
    return {edge: (uses[0][0], uses[1][0]) for edge, uses in _edge_uses(polygons).items()
            if len(uses) == 2 and labels[uses[0][0]] != labels[uses[1][0]]}


def _affine_uv_bound(samples, width, height):
    """Lower-bound the largest sampled error of every affine UV assignment."""
    if len(samples) < 4:
        return None
    (a, uv_a), (b, uv_b), (c, uv_c) = (max(samples, key=lambda row: row[0][axis]) for axis in range(3))
    ab = b[0] - a[0], b[1] - a[1]
    ac = c[0] - a[0], c[1] - a[1]
    determinant = ab[0] * ac[1] - ab[1] * ac[0]
    if abs(determinant) < 1e-6:
        return None
    bound = 0.
    for bary, uv in samples:
        x, y = bary[0] - a[0], bary[1] - a[1]
        wb = (x * ac[1] - y * ac[0]) / determinant
        wc = (ab[0] * y - ab[1] * x) / determinant
        wa = 1. - wb - wc
        # The target evaluation is this affine combination of its anchor UVs.
        # Bound the mismatch by the sum of the four absolute coefficients.
        du = (uv[0] - uv_a[0]) - wb * (uv_b[0] - uv_a[0]) - wc * (uv_c[0] - uv_a[0])
        dv = (uv[1] - uv_a[1]) - wb * (uv_b[1] - uv_a[1]) - wc * (uv_c[1] - uv_a[1])
        error = hypot(du * width, dv * height)
        if not isfinite(error):
            return error
        bound = max(bound, error / (1. + abs(wa) + abs(wb) + abs(wc)))
    return bound


def _measure_paint(mapping, names, before, after, source_labels, result_labels, dimensions, uv_tolerance=1.):
    """Read back actual UV corners, then sample every native triangle in both directions."""
    errors = {name: [] for name in names}
    constraints = {name: defaultdict(list) for name in names}
    missing = dict.fromkeys(names, 0)
    tiles = dict.fromkeys(names, 0)
    reversal = dict.fromkeys(names, 0)
    resolutions = {name: dimensions.resolutions.get(name, (2048, 2048)) for name in names}
    material_misses, sample_count = 0, 0
    bad_faces = {name: set() for name in names}
    for start, end, query, src_uv, dst_uv, src_labels, dst_labels in (
        (mapping.source, mapping.target, mapping.target_hit, before, after, source_labels, result_labels),
        (mapping.target, mapping.source, mapping.source_hit, after, before, result_labels, source_labels),
    ):
        for index, face in enumerate(start.layout.owners):
            if mapping.checkpoint and index % 128 == 0:
                mapping.checkpoint("Measuring bidirectional paint drift on native triangles…")
            for weights in _INTERIOR:
                hit, bary, _ = query(face, _blend(start.triangle_points[index], weights))
                dst_face = end.layout.owners[hit]
                material_misses += src_labels[face] != dst_labels[dst_face]
                sample_count += 1
                for name in names:
                    u = src_uv[name].sample(index, weights)
                    v = dst_uv[name].sample(hit, bary)
                    if u is None or v is None:
                        missing[name] += (u is None) != (v is None)
                        continue
                    width, height = resolutions[name]
                    error = hypot((u[0] - v[0]) * width, (u[1] - v[1]) * height)
                    errors[name].append(error)
                    if start is mapping.target:
                        constraints[name][index].append((weights, v))
                    else:
                        constraints[name][hit].append((bary, u))
                    if error > uv_tolerance:
                        bad_faces[name].add(face if start is mapping.target else dst_face)
                    if name in dimensions.tiled_sets:
                        tiles[name] += any(floor(a) != floor(b) for a, b in zip(u, v))
                    if weights is _INTERIOR[0]:
                        orientation_1 = _uv_orientation(src_uv[name], index)
                        orientation_2 = _uv_orientation(dst_uv[name], hit)
                        if _agreement(start.native_normals[index], end.native_normals[hit]) < 0.:
                            orientation_2 = -orientation_2
                        reversal[name] += orientation_1 != orientation_2
    sets = {}
    for name in names:
        values = sorted(errors[name])
        maximum = values[-1] if values else None
        bounds = [value for samples in constraints[name].values()
                  if (value := _affine_uv_bound(samples, *resolutions[name])) is not None]
        status = ("missing_uvs" if missing[name] else "tile_conflict" if tiles[name] else
                  "orientation_conflict" if reversal[name] else
                  "exceeds_threshold" if maximum is not None and maximum > uv_tolerance else
                  "ok" if values else "skipped_empty")
        sets[name] = dict(status=status, dimensions=list(resolutions[name]), sample_count=len(values),
                          max_texels=maximum, p95_texels=values[ceil(.95 * len(values)) - 1] if values else None,
                          minimum_affine_error_texels=max(bounds, default=None),
                          affine_bound_triangles=len(bounds),
                          missing_sample_count=missing[name], tile_conflict_sample_count=tiles[name],
                          changed_uv_orientation_samples=reversal[name], problematic_target_face_ids=sorted(bad_faces[name]),
                          resolution_basis=dimensions.resolution_sources.get(name, "normalized 2K UV reference"))
    return sets, material_misses, sample_count


def _uv_orientation(layout, triangle):
    a, b, c = (layout.coordinates[index] for index in layout.triangles[triangle])
    determinant = (b[0] - a[0]) * (c[1] - a[1]) - (c[0] - a[0]) * (b[1] - a[1])
    return 1 if determinant > 1e-13 else -1 if determinant < -1e-13 else 0


def _prepared_native_owners(origins, owners, raw_rows):
    if not origins:
        return owners
    by_raw = defaultdict(list)
    for index, (original, _) in enumerate(origins):
        by_raw[original].append(index)

    def side(a, b, p):
        return (b[1] - a[1]) * (p[2] - a[2]) - (b[2] - a[2]) * (p[1] - a[1])

    def contains(chart, rows):
        a, b, c = chart
        sign = side(a, b, c)
        return sign != 0 and all(side(start, stop, point) / sign >= -1e-12
                                 for start, stop in ((a, b), (b, c), (c, a)) for point in rows)

    native_prepared = []
    for native, original in enumerate(owners):
        choices = by_raw[original]
        if len(choices) != 1:
            choices = [index for index in choices if contains(origins[index][1], raw_rows[native])]
        if len(choices) != 1:
            return None
        native_prepared.append(choices[0])
    return native_prepared


def _certify_prepared_paint(mapping, owners, raw_rows, uv_sets, old_labels, new_labels, limit, checkpoint):
    from maya_retopology_affine_uv_certificate import certify_repaired_affine_uv_cover

    source, target = mapping.source, mapping.target
    origins = getattr(source, "prepared_affine_origins", ())
    native_prepared = _prepared_native_owners(origins, owners, raw_rows)
    if native_prepared is None:
        return None
    if origins:
        prepared = source.contact_triangles
        reversed_owners = {i for i, (actual, corrected) in enumerate(zip(source.native_normals, source.normals, strict=True))
                           if _agreement(actual, corrected) < 0}
    else:
        # Float barycentrics on an unchanged manifold still need a storage check.
        prepared = source.layout.triangles
        basis = ((1, 0, 0), (0, 1, 0), (0, 0, 1))
        origins = ((i, basis) for i in range(len(prepared)))
        reversed_owners = ()

    def check_corner(native, corner, raw, bary):
        vertex = target.layout.triangles[native][corner]
        point = _blend(source.triangle_points[raw], tuple(map(float, bary)))
        return target.matches_stored_corner(vertex, point)

    return certify_repaired_affine_uv_cover(
        source.layout.triangles, prepared, origins, target.layout.triangles, native_prepared,
        raw_rows, uv_sets, old_labels, new_labels, uv_limit_texels=limit, barycentric_roundoff=1e-12,
        reversed_source_owners=reversed_owners, checkpoint=checkpoint, verify_reconstructed_corner=check_corner)


def _measure_registered_paint(mapping, before, after, source_labels, target_labels, dimensions,
                              exact_corners, uv_tolerance, native_registration=None):
    """Measure the entire UV field when the evaluated source and result admit an indexed cover."""
    from maya_retopology_affine_uv_certificate import IndexedUVSet, certify_affine_uv_cover

    source, target = mapping.source.layout, mapping.target.layout
    if native_registration is None and (not exact_corners or len(exact_corners) != len(target.polygons)):
        return None
    native_by_face, weights = [], {}
    prepared = bool(getattr(mapping.source, "prepared_affine_origins", ()))
    for face, polygon in enumerate(target.polygons if native_registration is None else ()):
        if mapping.checkpoint and face % 128 == 0:
            mapping.checkpoint("Checking indexed source ownership for continuous paint verification…")
        samples = exact_corners.get(face)
        if _verified_exact_corners(mapping, face, polygon, samples) is None:
            return None
        original = samples[0][0]
        native_by_face.append(original)
        for vertex, (_, bary) in zip(polygon, samples, strict=True):
            row = _indexed_vertex_row(source.triangles[original], bary)
            if not prepared and weights.setdefault(vertex, row) != row:
                return None
    if native_registration is None:
        owners = tuple(native_by_face[face] for face in target.owners)
        raw_rows = None
    else:
        owners, raw_rows = zip(*native_registration, strict=True)
    uv_sets = {name: IndexedUVSet(layout.coordinates, tuple(row or None for row in layout.triangles),
                                  after[name].coordinates, tuple(row or None for row in after[name].triangles),
                                  dimensions.resolutions.get(name, (2048, 2048)), tiled=name in dimensions.tiled_sets)
               for name, layout in before.items()}

    ticks = 0

    def checkpoint():
        nonlocal ticks
        if ticks % 128 == 0:
            mapping.checkpoint("Checking complete native UV coverage and maximum texel drift…")
        ticks += 1

    progress = checkpoint if mapping.checkpoint else None
    old_labels = [source_labels[face] for face in source.owners]
    new_labels = [target_labels[face] for face in target.owners]
    if prepared or native_registration is not None:
        if raw_rows is None:
            raw_rows = [tuple(exact_corners[face][slot][1] for slot in corners)
                        for face, corners in zip(target.owners, target.corners, strict=True)]
        proof = _certify_prepared_paint(mapping, owners, raw_rows, uv_sets, old_labels, new_labels,
                                        uv_tolerance, progress)
    else:
        proof = certify_affine_uv_cover(source.triangles, target.triangles, owners, weights, uv_sets,
                                        old_labels, new_labels, uv_limit_texels=uv_tolerance, checkpoint=progress)
    if proof is not None and not proof.passed and proof.reason != "uv_limit_exceeded" and native_registration is not None:
        failed_native = proof.failure_native_triangle
        failed_face = target.owners[failed_native] if failed_native is not None else None
        raise GlobalTransferRejected(
            f"Original paint coverage failed ({proof.reason}).",
            {"paint_coverage_failure": {"reason": proof.reason, "source_triangle": proof.failure_source_triangle,
                                        "target_triangle": failed_native, "target_face": failed_face}})
    if proof is None or (not proof.passed and proof.reason != "uv_limit_exceeded"):
        return None
    sets = {}
    for name, uv_set in uv_sets.items():
        maximum = proof.max_uv_drift_texels[name]
        count = sum(3 for row in after[name].triangles if row)
        bad = set()
        reversed_uvs = 0
        for native, owner in enumerate(owners):
            if not after[name].triangles[native]:
                continue
            source_sign = _uv_orientation(before[name], owner)
            if prepared and _agreement(mapping.source.native_normals[owner], mapping.source.normals[owner]) < 0:
                source_sign = -source_sign
            if _uv_orientation(after[name], native) != source_sign:
                reversed_uvs += 1
                bad.add(target.owners[native])
        if maximum > uv_tolerance:
            native, _ = proof.worst_native_corner[name]
            bad.add(target.owners[native])
        status = ("orientation_conflict" if reversed_uvs else "exceeds_threshold" if maximum > uv_tolerance
                  else "ok" if count else "skipped_empty")
        sets[name] = dict(status=status, dimensions=list(uv_set.resolution), sample_count=count,
                          max_texels=maximum if count else None, p95_texels=None,
                          continuous_maximum_certified=True, source_native_triangles=proof.source_triangle_count,
                          result_native_triangles=proof.native_triangle_count, missing_sample_count=0,
                          tile_conflict_sample_count=0, changed_uv_orientation_samples=reversed_uvs,
                          problematic_target_face_ids=sorted(bad),
                          resolution_basis=dimensions.resolution_sources.get(name, "normalized 2K UV reference"))
    return sets, 0, proof.native_triangle_count


def transfer_global_surface(source, result, dimensions=None, *, source_faces_by_result_face=None,
                            checkpoint=None, allow_inexact_paint=False, correspondence=None, measured_geometry=None,
                            uv_tolerance=1., exact_corner_sources=None):
    """Transfer onto a disposable result and verify the measured geometry and paint."""
    import maya_guided_quadrangulation as guided
    from maya_retopology_materials import face_materials
    from maya_retopology_uv_validation import TextureDimensions, _result_issues

    mapping = correspondence or GlobalSurfaceCorrespondence(source, result, source_faces_by_result_face, checkpoint)
    report = {"global_surface": mapping.measure_geometry() if measured_geometry is None else measured_geometry}
    dimensions = dimensions or TextureDimensions()
    names = tuple(source.getUVSetNames())
    if dimensions.issues or dimensions.tiled_sets - set(names):
        raise GlobalTransferRejected("The original texture scale or UV binding could not be measured.", report)
    source_labels = face_materials(source, checkpoint=checkpoint)
    names_before = {name: _UV(source, mapping.source.layout, name) for name in names}
    exact = _canonical_corner_sources(source, mapping.source.layout, exact_corner_sources)
    corners, interior = _face_transfers(mapping, exact)
    rows = {name: _build_uv_rows(mapping, layout, corners, interior) for name, layout in names_before.items()}
    source_faces = [samples[0] for samples in interior]
    _write_uvs(source, result, names, rows)
    guided._copy_face_materials(source, result, source_faces)
    guided._copy_texture_uv_links(source, result.fullPathName())
    result.syncObject()
    problems = _result_issues(result, dimensions, checkpoint)
    if problems:
        raise GlobalTransferRejected("Maya could not preserve all original texture mappings.", dict(report, texture_issues=problems))
    return _read_global_paint(source, result, mapping, dimensions, source_labels, names_before, source_faces,
                              {name: built[-1] for name, built in rows.items()}, report, allow_inexact_paint,
                              uv_tolerance, exact)


def verify_global_paint(source, result, dimensions, mapping, uv_tolerance, *, allow_inexact_paint=False,
                        exact_corner_sources=None, exact_native_corner_sources=None, verify_contacts=False,
                        contact_seconds=45., contact_coordinate_fraction=None):
    """Read back current paint, optionally revalidating raw native corner provenance."""
    from maya_retopology_materials import face_materials
    from maya_retopology_uv_validation import TextureDimensions, _result_issues

    dimensions = dimensions or TextureDimensions()
    names = tuple(source.getUVSetNames())
    if dimensions.issues or set(names) != set(result.getUVSetNames()):
        raise GlobalTransferRejected("The retained copy no longer has the measured original UV sets.")
    problems = _result_issues(result, dimensions, mapping.checkpoint)
    if problems:
        raise GlobalTransferRejected("The retained copy cannot verify its original texture mappings.",
                                     {"texture_issues": problems})
    labels = face_materials(source, checkpoint=mapping.checkpoint)
    before = {name: _UV(source, mapping.source.layout, name) for name in names}
    exact = _canonical_corner_sources(source, mapping.source.layout, exact_corner_sources)
    native = None
    if exact_native_corner_sources is None:
        _, interior = _face_transfers(mapping, exact)
        source_faces = [samples[0] for samples in interior]
    else:
        native = _registered_native_corners(mapping, source, result, exact_native_corner_sources)
        source_faces = [mapping.source.layout.owners[native[indices[0]][0]]
                        for indices in mapping.target.triangles_by_face]
    report = _read_global_paint(source, result, mapping, dimensions, labels, before,
                                source_faces, {}, {}, allow_inexact_paint, uv_tolerance, exact, native)
    if verify_contacts:
        report["global_contact"] = _verify_registered_contacts(
            mapping, native, report, seconds=contact_seconds, contact_coordinate_fraction=contact_coordinate_fraction)
    return report


def _verify_registered_contacts(mapping, native, paint, *, seconds=45., contact_coordinate_fraction=None):
    from maya_retopology_certified_contacts import certify_registered_contacts

    source, target = mapping.source, mapping.target
    uv = paint["uv_accuracy"]
    if (not native or not uv["continuous_maximum_certified"] or uv["status"] not in ("ok", "no_uvs")
            or paint["material_review"]["status"] != "ok"):
        raise GlobalTransferRejected("Contact verification needs complete indexed surface and material coverage.", paint)
    owners, rows = zip(*native, strict=True)
    prepared = _prepared_native_owners(source.prepared_affine_origins, owners, rows)
    if prepared is None:
        raise GlobalTransferRejected("Original contact sides have ambiguous prepared owners.", paint)
    expected = tuple(tuple(_blend(source.triangle_points[raw], weights) for weights in corners)
                     for raw, corners in native)
    cells = target.layout.triangles
    return certify_registered_contacts(
        source.contact_points, source.contact_triangles, target.points, cells, prepared, expected,
        coverage_passed=True, verify_storage_corner=lambda i, c, point: target.matches_stored_corner(cells[i][c], point),
        checkpoint=mapping.checkpoint, seconds=seconds, contact_coordinate_fraction=contact_coordinate_fraction)


def _read_repaired_fan_cuts(mapping, cuts, parents, exact_corners, exact_triangles,
                            source_labels, target_labels, *, before=None, after=None):
    from maya_retopology_repaired_seams import certify_fan_cuts, fan_uv_readback

    source_ids = target_uv = None
    if before is not None:
        polygons = mapping.target.layout.polygons

        def verify(face, samples):
            return _verified_exact_corners(mapping, face, polygons[face], samples)

        source_ids, target_uv = fan_uv_readback(
            mapping.source.layout.triangles, before.triangles, before.coordinates,
            polygons, after.faces, after.coordinates, exact_corners, verify, _same_storage_point)
    return certify_fan_cuts(mapping.source.repaired_fan_edges, cuts, parents, source_labels, target_labels,
                            uv_endpoint_ids=source_ids, verify_uv_side=target_uv,
                            exact_triangle_by_face=exact_triangles)


def _read_global_paint(source, result, mapping, dimensions, source_labels, names_before, source_faces,
                       row_conflicts, report, allow_inexact_paint, uv_tolerance, exact_corners, native_registration=None):
    from maya_retopology_materials import face_materials

    names = tuple(names_before)
    labels_after = face_materials(result, checkpoint=mapping.checkpoint)
    names_after = {name: _UV(result, mapping.target.layout, name) for name in names}
    registered = _measure_registered_paint(mapping, names_before, names_after, source_labels, labels_after,
                                            dimensions, exact_corners, uv_tolerance, native_registration)
    if native_registration is not None and registered is None:
        raise GlobalTransferRejected("The registered native triangles could not certify original paint coverage.", report)
    if registered is None:
        sets, material_misses, samples = _measure_paint(mapping, names, names_before, names_after, source_labels,
                                                        labels_after, dimensions, uv_tolerance)
    else:
        sets, material_misses, samples = registered
    layout = mapping.target.layout
    source_borders = _material_edges(mapping.source.layout.polygons, source_labels)
    result_borders = _material_edges(layout.polygons, labels_after)
    parents = {}
    repaired_fans = getattr(mapping.source, "repaired_fan_edges", ()) if exact_corners else ()
    exact_triangles = {face: row[0][0] for face, row in exact_corners.items() if row} if repaired_fans else {}
    if exact_corners or native_registration is not None:
        paint_edges = result_borders.copy()
        for after in names_after.values():
            paint_edges.update(after.cuts)
        parents = _indexed_seam_parents(mapping, paint_edges, exact_corners, native_registration)
    for name in names:
        before, after = names_before[name], names_after[name]
        expected_charts = [before.charts[face] for face in source_faces]
        indexed = _indexed_seam_coverage(before.cuts, after.cuts, before.charts, expected_charts, parents)
        missing_prepared = ()
        certified_targets = indexed[1]
        if repaired_fans:
            fan_cuts = _read_repaired_fan_cuts(mapping, after.cuts, parents, exact_corners, exact_triangles,
                                                source_labels, labels_after, before=before, after=after)
            certified_targets = certified_targets | fan_cuts.target
            missing_prepared = sorted(fan_cuts.missing)
            sets[name].update(prepared_fan_source_cut_count=len(fan_cuts.source),
                              prepared_fan_result_segment_count=len(fan_cuts.target),
                              unrepresented_prepared_fan_edges=missing_prepared)
        missing_edges, extra_edges = _seam_misses(mapping, before.cuts, after.cuts, before.charts, expected_charts,
                                                 indexed=(indexed[0], certified_targets))
        if indexed[0]:
            sets[name].update(indexed_source_cut_count=len(indexed[0]), indexed_result_segment_count=len(indexed[1]))
        incompatible = sorted(set(row_conflicts.get(name, ())) | _uv_chart_conflicts(expected_charts, after.charts))
        if missing_edges or extra_edges or missing_prepared or incompatible:
            sets[name].update(status="layout_must_change",
                              reason="Original UV cuts and regenerated face edges do not correspond.",
                              unrepresented_source_edges=missing_edges, unexpected_result_edges=extra_edges,
                              split_required_target_face_ids=incompatible)
    indexed = _indexed_seam_coverage(source_borders, result_borders, source_labels, labels_after, parents)
    missing_prepared_materials = ()
    certified_material_targets = indexed[1]
    fan_borders = None
    if repaired_fans:
        fan_borders = _read_repaired_fan_cuts(mapping, result_borders, parents, exact_corners, exact_triangles,
                                              source_labels, labels_after)
        certified_material_targets = certified_material_targets | fan_borders.target
        missing_prepared_materials = sorted(fan_borders.missing)
    material_edges, extra_material_edges = _seam_misses(mapping, source_borders, result_borders,
                                                       source_labels, labels_after,
                                                       indexed=(indexed[0], certified_material_targets))
    material_ok = (not material_misses and not material_edges and not extra_material_edges and not missing_prepared_materials
                   and set(source_labels) == set(labels_after)
                   and labels_after == [source_labels[face] for face in source_faces])
    method = "indexed_native_affine_cover" if registered is not None else "bidirectional_indexed_sheet_native_samples"
    report["material_review"] = dict(status="ok" if material_ok else "unsafe", samples=samples,
                                      method=method, material_disagreement_samples=material_misses,
                                      unrepresented_source_edges=material_edges,
                                      unexpected_result_edges=extra_material_edges)
    if indexed[0]:
        report["material_review"].update(indexed_source_cut_count=len(indexed[0]),
                                         indexed_result_segment_count=len(indexed[1]))
    if fan_borders is not None:
        report["material_review"].update(prepared_fan_source_cut_count=len(fan_borders.source),
                                         prepared_fan_result_segment_count=len(fan_borders.target),
                                         unrepresented_prepared_fan_edges=missing_prepared_materials)
    valid = material_ok and all(row["status"] in {"ok", "skipped_empty"} for row in sets.values())
    report["uv_accuracy"] = dict(status=("ok" if any(row["sample_count"] for row in sets.values()) else "no_uvs")
                                        if valid else "unsafe",
                                 method=method, sets=sets, threshold_texels=uv_tolerance,
                                 continuous_maximum_certified=registered is not None)
    if not valid and not allow_inexact_paint:
        raise GlobalTransferRejected("The regenerated topology cannot preserve all sampled original UV cuts, paint or material borders.",
                                     report)
    return report
