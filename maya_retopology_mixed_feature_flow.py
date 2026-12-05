"""Certify feature contours on the native triangles of an original polygon mesh."""

from collections import Counter, defaultdict
from dataclasses import dataclass
from math import dist, fsum, hypot


def _rows(counts, values):
    offset = 0
    for count in counts:
        yield tuple(values[offset:offset + count])
        offset += count


def _edges(face):
    return zip(face, face[1:] + face[:1])


def _oriented(triangle):
    start = triangle.index(min(triangle))
    return triangle[start:] + triangle[:start]


def _native_partition(face, triangles):
    if (len(triangles) != len(face) - 2
            or any(len(set(triangle)) != 3 or not set(triangle) <= set(face) for triangle in triangles)):
        return False
    rim = set(_edges(face))
    incidence = Counter(edge for triangle in triangles for edge in _edges(triangle))
    return (rim <= incidence.keys()
            and all(count == 1 and (incidence[b, a] == 0 if (a, b) in rim
                                   else (b, a) not in rim and incidence[b, a] == 1)
                    for (a, b), count in incidence.items()))


@dataclass(frozen=True)
class NativeTriangleLayout:
    polygons: tuple
    triangles: tuple
    owners: tuple
    corners: tuple
    edges: frozenset

    @classmethod
    def read(cls, mesh, checkpoint=None):
        sizes, vertices = mesh.getVertices()
        counts, indices = mesh.getTriangles()
        if (not sizes or len(sizes) != len(counts) or len(sizes) != mesh.numPolygons
                or sum(sizes) != len(vertices) or 3 * sum(counts) != len(indices)
                or any(size < 3 for size in sizes)
                or any(not 0 <= vertex < mesh.numVertices for vertex in vertices)):
            raise ValueError("Maya returned incomplete original polygon or native triangle records.")
        polygons = tuple(_rows(sizes, vertices))
        stream = iter(indices)
        grouped_triangles = _rows(counts, tuple(zip(stream, stream, stream)))
        triangles, owners, corners = [], [], []
        edge_owners = defaultdict(set)
        diagonals = set()
        for face, (polygon, records) in enumerate(zip(polygons, grouped_triangles)):
            if checkpoint and face % 512 == 0:
                checkpoint("Tracing the original Maya triangles and polygon corners…")
            slots = {vertex: corner for corner, vertex in enumerate(polygon)}
            if len(slots) != len(polygon) or not _native_partition(polygon, records):
                raise ValueError("An original polygon has an ambiguous native triangle partition.")
            rim = {tuple(sorted(edge)) for edge in _edges(polygon)}
            for triangle in sorted(map(_oriented, records)):
                triangles.append(triangle)
                owners.append(face)
                corners.append(tuple(slots[vertex] for vertex in triangle))
                for edge in _edges(triangle):
                    key = tuple(sorted(edge))
                    edge_owners[key].add(face)
                    if key not in rim:
                        diagonals.add(key)
        if any(len(edge_owners[edge]) != 1 for edge in diagonals):
            raise ValueError("An internal native diagonal shares an indexed edge with another polygon.")
        original_edges = {tuple(sorted(mesh.getEdgeVertices(edge))) for edge in range(mesh.numEdges)}
        if original_edges != edge_owners.keys() - diagonals or len(original_edges) != mesh.numEdges:
            raise ValueError("Native triangle boundaries do not match the original mesh edges.")
        return cls(polygons, tuple(triangles), tuple(owners), tuple(corners), frozenset(edge_owners))

    def corner_rows(self, sizes, indices, *, optional=False):
        if (len(sizes) != len(self.polygons) or sum(sizes) != len(indices)
                or any(size != len(face) and not (optional and size == 0)
                       for size, face in zip(sizes, self.polygons))):
            raise ValueError("Polygon attributes must account for every original face corner.")
        rows = tuple(_rows(sizes, indices))
        return [tuple(rows[owner][index] for index in slots) if rows[owner] else ()
                for owner, slots in zip(self.owners, self.corners)]

    def polygon_weights(self, weights):
        """Expand each native barycentric row into its original polygon's corners."""
        result = []
        for owner, corners in weights:
            expanded = []
            for triangle, row in corners:
                polygon = self.owners[triangle]
                weights_at_corner = [0.] * len(self.polygons[polygon])
                for index, weight in zip(self.corners[triangle], row):
                    weights_at_corner[index] = weight
                expanded.append((polygon, tuple(weights_at_corner)))
            result.append((self.owners[owner], tuple(expanded)))
        return result


class NativeTriangleView:
    """Read original values through virtual triangle corners and edge incidence."""

    def __init__(self, mesh, layout):
        self.mesh = mesh
        self.layout = layout
        self.numPolygons = len(layout.triangles)
        self.numEdges = len(layout.edges)
        self._sizes = (3,) * self.numPolygons
        self._vertices = tuple(vertex for triangle in layout.triangles for vertex in triangle)

    def getVertices(self):
        return self._sizes, self._vertices

    def getTriangles(self):
        return (1,) * self.numPolygons, self._vertices

    def getAssignedUVs(self, name):
        rows = self.layout.corner_rows(*self.mesh.getAssignedUVs(name), optional=True)
        return tuple(map(len, rows)), tuple(index for row in rows for index in row)

    def getNormalIds(self):
        rows = self.layout.corner_rows(*self.mesh.getNormalIds())
        return self._sizes, tuple(index for row in rows for index in row)

    def getPoints(self, space):
        return self.mesh.getPoints(space)

    def getPath(self):
        return self.mesh.getPath()

    def getUVs(self, name):
        return self.mesh.getUVs(name)

    def getUvShellsIds(self, name):
        return self.mesh.getUvShellsIds(name)

    def isNormalLocked(self, index):
        return self.mesh.isNormalLocked(index)

    def getNormals(self):
        return self.mesh.getNormals()


def _verify_edges(source, result, certificate):
    from maya_retopology_quad_recovery import _edge_attributes
    from maya_retopology_refinement_validation import _crease_vertices

    source_smooth, source_creases = _edge_attributes(source)
    smooth, creases = _edge_attributes(result)
    lineage = certificate.source_edges
    if (any(state != source_smooth.get(lineage.get(edge), True) for edge, state in smooth.items())
            or creases != {edge: source_creases[lineage[edge]]
                           for edge in smooth if lineage.get(edge) in source_creases}):
        return None
    expected_vertices = _crease_vertices(source)
    for vertex, row in certificate.vertex_sources.items():
        if len(row) == 1 and row[0][0] in expected_vertices:
            expected_vertices[vertex] = expected_vertices[row[0][0]]
    if _crease_vertices(result) != expected_vertices:
        return None
    return dict(refinement_verified_hard_edges=sum(not state for state in smooth.values()),
                refinement_verified_creased_edges=len(creases),
                refinement_verified_creased_vertices=len(expected_vertices))


def _verify(source, result, layout, certificate, dimensions, checkpoint):
    from maya_retopology_fixed_diagonals import fixed_native_triangles_match
    from maya_retopology_indexed_surface import verify_refinement_normals
    from maya_retopology_materials import face_materials
    from maya_retopology_refinement_validation import _native_geometry, _one_uv_set
    from maya_retopology_sector_validation import read_locked_normals
    from maya_retopology_uv_validation import TextureDimensions, _result_issues

    source.syncObject()
    result.syncObject()
    if NativeTriangleLayout.read(source, checkpoint) != layout:
        return None
    view = NativeTriangleView(source, layout)
    geometry = _native_geometry(view, result, certificate, checkpoint)
    if geometry is None or not fixed_native_triangles_match(result, geometry[2]):
        return None
    edges = _verify_edges(source, result, certificate)
    if edges is None:
        return None
    source_materials = face_materials(source, checkpoint=checkpoint)
    result_materials = face_materials(result, checkpoint=checkpoint)
    if result_materials != [source_materials[layout.owners[owner]] for owner, _ in certificate.face_weights]:
        return None
    names = source.getUVSetNames()
    if (list(names) != list(result.getUVSetNames())
            or (names and source.currentUVSetName() != result.currentUVSetName())):
        return None
    dimensions = dimensions or TextureDimensions()
    if dimensions.issues or _result_issues(result, dimensions, checkpoint):
        return None
    sets = {}
    for name in names:
        review = _one_uv_set(view, result, name, certificate, geometry, dimensions, checkpoint)
        if (review is None or review["max_relative_texel_density_error"] > .05
                or (review["status"] == "ok" and all(view.getAssignedUVs(name)[0])
                    and review["verified_uv_seams"] is None)):
            return None
        sets[name] = review
    normals = verify_refinement_normals(view, result, certificate, checkpoint)
    if normals is None:
        return None
    _, indices, _, locks = read_locked_normals(source)
    normals["source_locked_corners"] = sum(index in locks for index in indices)
    method = "affine_source_triangle_refinement"
    return dict(
        geometry[-1], **edges,
        material_review=dict(status="ok", method=method, verified_faces=len(result_materials)),
        authored_normals=normals,
        local_max_density_ratio_error=max((item["max_relative_texel_density_error"] for item in sets.values()),
                                          default=0.),
        uv_accuracy=dict(status="ok" if any(item["triangle_count"] for item in sets.values()) else "no_uvs",
                         method=method, sets=sets, threshold_texels=.25, continuous_maximum_certified=True),
    )


def _inherited_sector_loops(layout, source_loops, checkpoint=None):
    """Translate original regular edge loops into the stable names of their child edges."""
    from maya_retopology_triangle_refinement import _verify_feature_loops

    incident_faces = Counter(vertex for face in layout.faces for vertex in face)
    source_rings, result_rings = [], []
    for loop in source_loops:
        if any(incident_faces[vertex] != 4 for vertex in loop):
            continue
        edges = [tuple(sorted(edge)) for edge in _edges(loop)]
        if any(edge not in layout.edge_midpoints for edge in edges):
            continue
        mapped = tuple(index for vertex, edge in zip(loop, edges)
                       for index in (vertex, layout.edge_midpoints[edge]))
        try:
            _verify_feature_loops(layout.quads, (mapped,), checkpoint)
        except ValueError:
            continue
        source_rings.append(loop)
        result_rings.append(mapped)
    return tuple(source_rings), tuple(result_rings)


def _tube_cross_sections(points, regular_rings, checkpoint=None):
    """Find transverse rings on a closed tube using indexed neighbouring rows."""
    rings = [(loop, cross) for loop, cross in regular_rings if len(loop) >= 6]
    rows_at = defaultdict(set)
    for index, (loop, _) in enumerate(rings):
        for vertex in loop:
            rows_at[vertex].add(index)
    vertices = [set(loop) for loop, _ in rings]
    centres = [tuple(fsum(points[v][axis] for v in loop) / len(loop) for axis in range(3))
               for loop, _ in rings]
    sections = {}
    for index, (loop, cross) in enumerate(rings):
        if checkpoint and index % 128 == 0:
            checkpoint("Checking recovered tube cross-sections…")
        adjacent = set.intersection(*(rows_at[a] | rows_at[b] for a, b in cross)) - {index}
        sides = {}
        for other in adjacent:
            row = vertices[other]
            if len(row) != len(loop) or row & vertices[index]:
                continue
            matches = [row.intersection(pair) for pair in cross]
            if any(len(match) != 1 for match in matches):
                continue
            corresponding = tuple(next(iter(match)) for match in matches)
            neighbour_edges = {frozenset(edge) for edge in _edges(rings[other][0])}
            if (set(corresponding) == row
                    and all(frozenset(edge) in neighbour_edges for edge in _edges(corresponding))):
                sides[other] = corresponding
        if len(sides) != 2:
            continue
        left, right = sorted(sides)
        normal = tuple(b - a for a, b in zip(centres[left], centres[right]))
        length = hypot(*normal)
        if length <= 1e-12:
            continue
        normal = tuple(component / length for component in normal)
        centre = centres[index]

        def value(vertex):
            return fsum((coordinate - origin) * axis
                        for coordinate, origin, axis in zip(points[vertex], centre, normal))

        radii = [dist(points[vertex], centre) for vertex in loop]
        if min(radii) <= .65 * max(radii):
            continue
        offsets = []
        for vertex, a, b in zip(loop, sides[left], sides[right]):
            low, high = value(a), value(b)
            if not low < 0. < high:
                break
            offsets.append(abs(value(vertex)) / min(-low, high))
        if len(offsets) == len(loop) and max(offsets) <= .2:
            perimeter = fsum(dist(points[a], points[b]) for a, b in _edges(loop))
            sections[index] = (left, right), perimeter, max(offsets)

    unseen = set(sections)
    families = []
    while unseen:
        first = min(unseen)
        ordered, seen = [], set()
        previous, current = sections[first][0][0], first
        while current in sections and current not in seen and previous in sections[current][0]:
            ordered.append(current)
            seen.add(current)
            a, b = sections[current][0]
            previous, current = current, b if a == previous else a
        unseen.difference_update(seen)
        if current != first or len(ordered) < 5:
            continue
        region = set().union(*(vertices[index] for index in ordered))
        if len(region) != sum(len(vertices[index]) for index in ordered):
            continue
        perimeter = fsum(sections[index][1] for index in ordered) / len(ordered)
        families.append((perimeter, first, ordered, region))

    selected, offsets, covered = [], [], set()
    for _, _, family, region in sorted(families):
        if region & covered:
            continue
        covered.update(region)
        count = min(len(family), 12 - len(selected))
        for step in range(count):
            index = family[step * len(family) // count]
            selected.append(rings[index][0])
            offsets.append(sections[index][2])
        if len(selected) == 12:
            break
    return tuple(selected), max(offsets, default=0.)


def _locked_native_corners(mesh, layout):
    """Read only authored normals, keyed by oriented native triangle and corner."""
    from maya_retopology_sector_validation import read_locked_normals

    counts, indices, normals, locks = read_locked_normals(mesh)
    if not locks:
        return {}
    rows = layout.corner_rows(counts, indices)
    return {(triangle, corner): tuple(normals[index])
            for triangle, row in zip(layout.triangles, rows)
            for corner, index in enumerate(row) if index in locks}


def _recover_regular_feature_flow(source, name, *, dimensions, checkpoint, influence_fields):
    """Certify closed sections on an exact recovered static quad mesh."""
    from maya import cmds
    from maya.api import OpenMaya as om
    import maya_guided_quadrangulation as guided
    from maya_retopology_feature_guides import build_feature_fields
    from maya_retopology_fixed_diagonals import fixed_native_triangles_match
    from maya_retopology_preservation import _authored_feature_loops, _regular_quad_rings
    from maya_retopology_quad_recovery import _edge_attributes, _native_faces, recover_quad_copy
    from maya_retopology_refinement_validation import _crease_vertices, _feature_loop_edges, _world_points
    from maya_retopology_triangle_refinement import _verify_feature_loops
    from maya_retopology_uv_validation import TextureDimensions, exact_native_paint

    if set(source.getVertices()[0]) != {3, 4}:
        return None
    output = None
    selection = om.MGlobal.getActiveSelectionList()
    try:
        source.syncObject()
        native = NativeTriangleLayout.read(source, checkpoint)
        candidate = recover_quad_copy(source, name, checkpoint=checkpoint)
        if candidate is None:
            return None
        result, quality = candidate
        output = result.fullPathName().rsplit("|", 1)[0]
        result.syncObject()
        if any(guided._mesh_issues(result.fullPathName()).values()):
            return None
        recovered = NativeTriangleLayout.read(result, checkpoint)
        if Counter(native.triangles) != Counter(recovered.triangles):
            return None
        points = _world_points(source)
        if points != _world_points(result):
            return None
        fields = build_feature_fields(points, native.triangles, influence_fields=influence_fields,
                                      checkpoint=checkpoint)
        loops = _authored_feature_loops(recovered.polygons, fields)
        method = "indexed_intrinsic_field"
        offset = None
        if not loops:
            loops, offset = _tube_cross_sections(points, _regular_quad_rings(recovered.polygons), checkpoint)
            method = "indexed_closed_tube_cross_sections"
        if not loops:
            return None
        for loop in loops:
            _verify_feature_loops(recovered.polygons, (loop,), checkpoint)
        edges = _feature_loop_edges(result, loops)
        if len(edges) != len(loops):
            return None
        smooth, crease = _edge_attributes(source)
        out_smooth, out_crease = _edge_attributes(result)
        if ({edge for edge, state in smooth.items() if not state} !=
                {edge for edge, state in out_smooth.items() if not state}
                or crease != out_crease or _crease_vertices(source) != _crease_vertices(result)
                or _locked_native_corners(source, native) != _locked_native_corners(result, recovered)
                or (source.getUVSetNames() and source.currentUVSetName() != result.currentUVSetName())
                or not fixed_native_triangles_match(result, _native_faces(result))):
            return None
        paint = exact_native_paint(source, result, dimensions or TextureDimensions(), checkpoint)
        if not paint:
            return None
        materials, uv = paint
        quality.update(feature_flow_sparse=True, feature_flow_recovered=True, feature_flow_method=method,
                       feature_flow_loop_count=len(edges), feature_flow_loops=loops,
                       feature_flow_edge_loops=edges, material_review=materials)
        if offset is not None:
            quality["feature_flow_max_transverse_offset_ratio"] = offset
        if uv is not None:
            quality["uv_accuracy"] = uv
        output = None
        return result, quality
    except (guided.RetopologyCancelled, guided._AutoTimeLimit):
        raise
    except (guided._RebuildRejected, RuntimeError, ValueError):
        return None
    finally:
        if output and cmds.objExists(output):
            cmds.delete(output)
        om.MGlobal.setActiveSelectionList(selection)


def _recover_inherited_feature_flow(source, name, *, live, dimensions, checkpoint, influence_fields):
    """Retain certified source edge loops on the native sector copy."""
    from maya import cmds
    import maya_guided_quadrangulation as guided
    from maya_retopology_feature_guides import build_feature_fields
    from maya_retopology_preservation import _authored_feature_loops
    from maya_retopology_refinement_validation import _feature_loop_edges, _polygons, _world_points
    from maya_retopology_sector_surface import recover_sector_surface, source_layout

    if set(source.getVertices()[0]) != {3, 4}:
        return None
    output = driver = None
    try:
        source.syncObject()
        native = NativeTriangleLayout.read(source, checkpoint)
        layout = source_layout(source)
        if layout.faces != native.polygons:
            return None
        fields = build_feature_fields(_world_points(source), native.triangles, influence_fields=influence_fields,
                                      checkpoint=checkpoint)
        candidates = _authored_feature_loops([face for face in layout.faces if len(face) == 4], fields)
        source_loops, vertex_loops = _inherited_sector_loops(layout, candidates, checkpoint)
        if not vertex_loops:
            return None

        trial = recover_sector_surface(source, name, live=live, dimensions=dimensions, checkpoint=checkpoint)
        if not trial:
            return None
        result, quality = trial
        output = result.fullPathName().rsplit("|", 1)[0]
        driver = quality.get("sector_driver")
        if (live and not driver) or tuple(_polygons(result)) != layout.quads:
            return None
        edges = _feature_loop_edges(result, vertex_loops)
        if len(edges) != len(vertex_loops):
            return None

        quality.update(feature_flow_inherited=True, feature_flow_loop_count=len(edges),
                       feature_flow_source_loops=source_loops, feature_flow_loops=vertex_loops,
                       feature_flow_edge_loops=edges)
        output = driver = None
        return result, quality
    except (guided.RetopologyCancelled, guided._AutoTimeLimit):
        raise
    except (RuntimeError, ValueError):
        return None
    finally:
        for node in (output, driver):
            if node and cmds.objExists(node):
                cmds.delete(node)


def _recover_baked_feature_flow(source, name, *, repair, dimensions, checkpoint, influence_fields):
    from maya import cmds
    from maya.api import OpenMaya as om
    import maya_guided_quadrangulation as guided
    from maya_retopology_feature_guides import build_feature_fields
    from maya_retopology_indexed_surface import copy_refinement_normals
    from maya_retopology_materials import face_materials
    from maya_retopology_refinement_validation import (
        RefinementCertificate, _feature_loop_edges, _preserve_edge_attributes, _uv_layout, _world_points,
    )
    from maya_retopology_triangle_refinement import refine_triangle_mesh

    selection = om.MGlobal.getActiveSelectionList()
    output = None
    try:
        source.syncObject()
        layout = NativeTriangleLayout.read(source, checkpoint)
        view = NativeTriangleView(source, layout)
        points = _world_points(source)
        uv_sets = [_uv_layout(view, uv_name, 3)[0] for uv_name in source.getUVSetNames()]
        labels = face_materials(source, checkpoint=checkpoint)
        fields = build_feature_fields(points, layout.triangles, influence_fields=influence_fields,
                                      checkpoint=checkpoint)
        if not fields:
            return None
        plan = refine_triangle_mesh(points, layout.triangles, repair=repair, face_uv_corners=uv_sets,
                                    face_materials=[labels[owner] for owner in layout.owners],
                                    feature_flow=True, feature_fields=fields, checkpoint=checkpoint)
        loop_count = plan.quality.get("feature_flow_loop_count", 0)
        if not loop_count:
            return None
        certificate = RefinementCertificate(list(layout.triangles), plan.quads, plan.face_weights,
                                            plan.vertex_sources, plan.source_edges, repair, True)
        output = guided._make_weighted_copy(source, name, plan.points, plan.quads,
                                            layout.polygon_weights(plan.face_weights), corner_sources=True)
        result = guided._mesh(output)
        if not _preserve_edge_attributes(source, result, certificate):
            return None
        copy_refinement_normals(view, result, certificate, checkpoint)
        issues = guided._mesh_issues(result.fullPathName())
        if any(issues.values()):
            return None
        audit = _verify(source, result, layout, certificate, dimensions, checkpoint)
        if not audit:
            return None
        loops = _feature_loop_edges(result, plan.quality["feature_flow_loops"])
        if len(loops) != loop_count:
            return None
        quality = dict(plan.quality, **audit, feature_flow_edge_loops=loops,
                       refinement_source_vertices=source.numVertices, refinement_output_mesh_issues=issues,
                       recovery_source_vertex_count=source.numVertices)
        output = None
        return result, quality
    except (guided.RetopologyCancelled, guided._AutoTimeLimit):
        raise
    except (RuntimeError, ValueError):
        return None
    finally:
        if output and cmds.objExists(output):
            cmds.delete(output)
        om.MGlobal.setActiveSelectionList(selection)


def recover_mixed_feature_flow(source, name, *, live, repair, dimensions, checkpoint, influence_fields=()):
    """Build feature contours or retain matching source rings on the native sector copy."""
    options = dict(dimensions=dimensions, checkpoint=checkpoint, influence_fields=influence_fields)
    if not live:
        created = _recover_baked_feature_flow(source, name, repair=repair, **options)
        if created:
            return created
        recovered = _recover_regular_feature_flow(source, name, **options)
        if recovered:
            return recovered
    # A fixed triangle map cannot follow a changing native diagonal. The
    # sector copy can follow that change while preserving original edges.
    return _recover_inherited_feature_flow(source, name, live=live, **options)
