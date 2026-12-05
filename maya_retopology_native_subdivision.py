"""Maya modifier fallback that covers the source's native triangles with quads."""

from collections import defaultdict, deque
from dataclasses import dataclass
from math import dist, hypot, isfinite, sqrt

from maya import cmds
import maya.api.OpenMaya as om


class NativeSubdivisionError(ValueError):
    """The native branch could not certify the original surface and paint."""


@dataclass(frozen=True)
class NativeSubdivisionResult:
    transform: str
    shape: str
    nodes: tuple
    face_sources: tuple
    vertex_sources: tuple
    paint: dict
    surface_max_error: float
    split_edges: int
    split_vertices: int
    isolated_faces: int


# Retained corner, outgoing edge midpoint, face centroid, incoming midpoint.
_QUAD_WEIGHTS = ((1., 0., 0.), (.5, .5, 0.), (1 / 3,) * 3, (.5, 0., .5))


def _points(mesh):
    points = [tuple(point)[:3] for point in mesh.getPoints(om.MSpace.kObject)]
    if any(not isfinite(value) for point in points for value in point):
        raise NativeSubdivisionError("The native triangle surface contains a nonfinite point.")
    return points


def _faces(mesh):
    counts, indices = mesh.getVertices()
    vertices = iter(indices)
    return [tuple(next(vertices) for _ in range(count)) for count in counts]


def _uvs(mesh):
    from maya_guided_quadrangulation import _uv_face_ids

    layouts = {}
    face_sizes, _ = mesh.getVertices()
    for name in sorted(mesh.getUVSetNames()):
        assigned, values = list(_uv_face_ids(mesh, name)), list(zip(*mesh.getUVs(name)))
        if not assigned:
            assigned = [()] * len(face_sizes)
        if len(assigned) != len(face_sizes) or any(
                len(ids) not in (0, count) or any(not 0 <= uv < len(values) for uv in ids)
                for ids, count in zip(assigned, face_sizes)):
            raise NativeSubdivisionError(f"UV set {name} has incomplete or invalid face corners.")
        layouts[name] = assigned, values
    return layouts


def _rotate(values, index):
    return values[index:] + values[:index]


def _blend(values, weights):
    return tuple(sum(weight * value for weight, value in zip(weights, axis)) for axis in zip(*values))


def _triangle_records(mesh, points, layouts):
    from maya_retopology_quad_recovery import _native_faces

    faces = _faces(mesh)
    for face, triangles in enumerate(_native_faces(mesh)):
        slots = {vertex: index for index, vertex in enumerate(faces[face])}
        for triangle in triangles:
            positions = tuple(points[vertex] for vertex in triangle)
            if len(set(positions)) != 3:
                raise NativeSubdivisionError("A source native triangle already has coincident corners.")
            uv_ids = {name: tuple(assignments[face][slots[vertex]] for vertex in triangle)
                      if assignments[face] else () for name, (assignments, _) in layouts.items()}
            keys = tuple((point, tuple(values[uv_ids[name][slot]] if uv_ids[name] else None
                                       for name, (_, values) in layouts.items()))
                         for slot, point in enumerate(positions))
            start = positions.index(min(positions))
            yield face, triangle, positions, uv_ids, _rotate(keys, start)


def _triangulation_origins(source, source_points, source_uvs, mesh, points, layouts, checkpoint):
    expected = defaultdict(deque)
    for index, (face, triangle, positions, uv_ids, key) in enumerate(
            _triangle_records(source, source_points, source_uvs)):
        if index % 2048 == 0:
            checkpoint("Recording original triangle and UV corner provenance…")
        expected[key].append((face, dict(zip(positions, triangle)),
                              {name: dict(zip(positions, ids)) for name, ids in uv_ids.items()}))
        if len(expected[key]) > 1:
            raise NativeSubdivisionError("Coincident source triangles have ambiguous corner provenance.")
    rows = []
    for face_index, triangle, positions, _, key in _triangle_records(mesh, points, layouts):
        if not expected.get(key):
            raise NativeSubdivisionError(f"Maya triangulation or fan splitting changed surface or UV corners at face {face_index}.")
        face, vertices, uv_ids = expected[key].popleft()
        rows.append((face, triangle, positions, tuple(vertices[p] for p in positions),
                     {name: tuple(ids[p] for p in positions) if ids else () for name, ids in uv_ids.items()}))
    if any(expected.values()) or len(rows) != mesh.numPolygons:
        raise NativeSubdivisionError("Maya triangulation did not retain every original native triangle.")
    return rows


def _vertex_row(ids, weights):
    row = defaultdict(float)
    for vertex, weight in zip(ids, weights):
        if weight:
            row[vertex] += weight
    return tuple(sorted(row.items()))


def _child_faces(mesh, points, rows, retained, limit, checkpoint):
    options = defaultdict(list)
    for triangle_index, (_, triangle, positions, _, _) in enumerate(rows):
        for tip, vertex in enumerate(triangle):
            corners = _rotate(positions, tip)
            options[vertex].append((triangle_index, tip, tuple(_blend(corners, row) for row in _QUAD_WEIGHTS)))
    sources = [None] * len(points)
    children = []
    surface_error = 0.
    used = set()
    for face, vertices in enumerate(_faces(mesh)):
        if face % 2048 == 0:
            checkpoint("Verifying the native quad subdivision surface…")
        old = [index for index, vertex in enumerate(vertices) if vertex < retained]
        if len(vertices) != 4 or len(old) != 1:
            raise NativeSubdivisionError("Expected one original triangle corner in each native quad.")
        corners = _rotate(vertices, old[0])
        actual = tuple(points[vertex] for vertex in corners)
        matches = []
        for triangle, tip, expected in options[corners[0]]:
            error = max(dist(a, b) for a, b in zip(actual, expected))
            if error <= limit:
                matches.append((triangle, tip, error))
        if len(matches) != 1:
            raise NativeSubdivisionError(f"Native quad {face} could not be matched uniquely to its source triangle.")
        triangle, tip, error = matches[0]
        if (triangle, tip) in used:
            raise NativeSubdivisionError("Maya repeated an original triangle sector.")
        used.add((triangle, tip))
        surface_error = max(surface_error, error)
        source_face, _, _, original, _ = rows[triangle]
        for vertex, weights in zip(corners, _QUAD_WEIGHTS):
            provenance = _vertex_row(_rotate(original, tip), weights)
            if sources[vertex] is not None and sources[vertex] != provenance:
                raise NativeSubdivisionError("A subdivided vertex crosses original triangle provenance.")
            sources[vertex] = provenance
        children.append((source_face, triangle, tip, old[0], corners))
    if len(used) != 3 * len(rows) or any(source is None for source in sources):
        raise NativeSubdivisionError("Native quads did not cover every source sector and vertex.")
    return children, tuple(sources), surface_error


def _paint(mesh, points, rows, children, source_uvs, dimensions, checkpoint):
    from maya_retopology_quad_recovery import _affine_gradients, _native_faces

    current = _uvs(mesh)
    if set(current) != set(source_uvs):
        raise NativeSubdivisionError("Native subdivision changed the named UV sets.")
    native = _native_faces(mesh)
    if any(len(triangles) != 2 for triangles in native):
        raise NativeSubdivisionError("A native subdivision quad did not cover two triangles.")
    reports = {}
    for name, (_, source_values) in source_uvs.items():
        assigned, values = current[name]
        scale = dimensions.resolutions.get(name, (2048., 2048.))
        max_texels = max_density = 0.
        native_count = 0
        old_gradients = {}
        uv_to_key, key_to_uv = {}, {}
        for face, (_, triangle, tip, start, vertices) in enumerate(children):
            if face % 2048 == 0:
                checkpoint("Verifying affine paint on native subdivision quads…")
            _, _, xyz, _, uv_sets = rows[triangle]
            ids = uv_sets[name]
            actual_ids = _rotate(assigned[face], start)
            if not ids and not actual_ids:
                continue
            if not ids or len(actual_ids) != 4:
                raise NativeSubdivisionError(f"Native subdivision changed which corners use UV set {name}.")
            original_uvs = tuple(source_values[index] for index in ids)
            if triangle not in old_gradients:
                old_gradients[triangle] = _affine_gradients(xyz, original_uvs, (0, 1, 2))
            reference = old_gradients[triangle]
            if reference is None:
                raise NativeSubdivisionError("Could not measure the original triangle's affine UV mapping.")
            gradients, original_density = reference
            current_uv = {}
            for vertex, uv, weights in zip(vertices, actual_ids, _QUAD_WEIGHTS):
                key = _vertex_row(_rotate(ids, tip), weights)
                if key_to_uv.setdefault(key, uv) != uv or uv_to_key.setdefault(uv, key) != key:
                    raise NativeSubdivisionError(f"Native subdivision changed UV seam identity in {name}.")
                actual = current_uv[vertex] = values[uv]
                vector = tuple(a - b for a, b in zip(points[vertex], xyz[0]))
                projected = [base + sum(a * b for a, b in zip(gradient, vector))
                             for base, gradient in zip(original_uvs[0], gradients)]
                error = hypot(*((a - b) * size for a, b, size in zip(actual, projected, scale)))
                if not isfinite(error) or error > .25:
                    raise NativeSubdivisionError(f"Native subdivision exceeded 0.25 texel in UV set {name} ({error:g}).")
                max_texels = max(max_texels, error)
            for child_triangle in native[face]:
                native_count += 1
                actual = _affine_gradients(points, current_uv, child_triangle)
                if actual is None or original_density * actual[1] < 0. or bool(original_density) != bool(actual[1]):
                    raise NativeSubdivisionError(f"Native subdivision changed UV orientation or density in {name}.")
                if original_density:
                    ratio = abs(actual[1] / original_density)
                    if not isfinite(ratio) or ratio <= 0.:
                        raise NativeSubdivisionError(f"Native subdivision made texel density unmeasurable in {name}.")
                    density = sqrt(max(ratio, 1 / ratio)) - 1.
                    if density > .04:
                        raise NativeSubdivisionError(f"Native subdivision exceeded 4% texel density change in {name}.")
                    max_density = max(max_density, density)
        if native_count == 0 and any(name in linked for linked in dimensions.bindings.values()):
            raise NativeSubdivisionError(f"Mapped UV set {name} has no certified triangle interiors.")
        reports[name] = dict(status="ok" if native_count else "skipped_empty", dimensions=scale,
                             resolution_basis=dimensions.resolution_sources[name],
                             max_texels=max_texels if native_count else None, triangle_count=native_count,
                             sample_count=0, max_relative_texel_density_error=max_density)
    status = "ok" if any(report["status"] == "ok" for report in reports.values()) else "no_uvs"
    return dict(status=status, method="native_subdivision_affine", threshold_texels=.25,
                continuous_maximum_certified=True, tiled_sets=sorted(dimensions.tiled_sets), sets=reports)


def _modifier(nodes, command, *components, **kwargs):
    created = command(*components, constructionHistory=True, **kwargs)
    nodes.extend([created] if isinstance(created, str) else created or ())


def _separate_fans(shape, name, nodes, checkpoint):
    """Use only reversible stock mesh history to split the offending components."""
    split_edges = split_vertices = isolated_faces = 0
    for _ in range(4):
        edges = cmds.polyInfo(shape, nonManifoldEdges=True) or ()
        vertices = cmds.polyInfo(shape, nonManifoldVertices=True) or ()
        if not edges and not vertices:
            return split_edges, split_vertices, isolated_faces
        checkpoint("Separating nonmanifold native mesh fans…")
        if edges:
            _modifier(nodes, cmds.polySplitEdge, *edges, name=name + "SplitEdges")
            split_edges += len(edges)
            vertices = cmds.polyInfo(shape, nonManifoldVertices=True) or ()
        if vertices:
            _modifier(nodes, cmds.polySplitVertex, *vertices, name=name + "SplitVertices")
            split_vertices += len(vertices)
        residual = cmds.polyInfo(shape, nonManifoldEdges=True, nonManifoldVertices=True) or ()
        if not residual:
            return split_edges, split_vertices, isolated_faces
        faces = cmds.polyListComponentConversion(residual, toFace=True) or ()
        if not faces:
            break
        # The Autodesk cleanup sequence isolates otherwise unsplittable fans
        # by extracting the involved faces without duplicating or moving them.
        _modifier(nodes, cmds.polyChipOff, *faces, keepFacesTogether=False, duplicate=False,
                  translate=(0., 0., 0.), localTranslate=(0., 0., 0.), name=name + "IsolateFanFaces")
        isolated_faces += len(cmds.ls(faces, flatten=True))
        if not cmds.polyInfo(shape, nonManifoldEdges=True, nonManifoldVertices=True):
            return split_edges, split_vertices, isolated_faces
    raise NativeSubdivisionError("Stock Maya cleanup could not separate nonmanifold source corners "
                                 f"after splitting {split_edges} edges, {split_vertices} vertices and isolating {isolated_faces} faces.")


def subdivide(source, *, live=False, face_budget=180000, name="AminateNativeQuads", checkpoint=None):
    """Build and certify a detached quad copy or an evaluated stock Maya branch."""
    from maya_guided_quadrangulation import _copy_face_materials, _copy_texture_uv_links, _mesh, _skin_rest_copy
    from maya_retopology_materials import face_materials
    from maya_retopology_uv_validation import _result_issues, texture_dimensions

    if checkpoint is None:
        def checkpoint(_):
            pass

    source = source if isinstance(source, om.MFnMesh) else _mesh(source)
    source_shape = source.fullPathName()
    if live and set(source.getVertices()[0]) != {3}:
        raise NativeSubdivisionError("Live native subdivision requires a triangulated source with stable diagonals.")
    native_count = len(source.getTriangles()[1]) // 3
    if not native_count or 3 * native_count > face_budget:
        raise NativeSubdivisionError("The exact native subdivision exceeds the quad face budget.")
    source_points = _points(source)
    source_uvs = _uvs(source)
    dimensions = texture_dimensions(source, checkpoint=checkpoint)
    if dimensions.issues:
        raise NativeSubdivisionError("Could not verify the original material texture scale: " + str(dimensions.issues))

    output = None
    nodes = []
    try:
        if live:
            output = cmds.createNode("transform", name=name)
            mesh_shape = cmds.createNode("mesh", name=name + "Shape", parent=output)
            cmds.connectAttr(source_shape + ".outMesh", mesh_shape + ".inMesh")
            matrix = f"{source_shape.rsplit('|', 1)[0]}.worldMatrix[{source.getPath().instanceNumber()}]"
            cmds.connectAttr(matrix, output + ".offsetParentMatrix")
        else:
            mesh = _skin_rest_copy(source, source.getPoints(om.MSpace.kObject), name)
            output = mesh.fullPathName().rsplit("|", 1)[0]
            cmds.xform(output, worldSpace=True, matrix=list(source.getPath().inclusiveMatrix()))

        mesh = _mesh(output)
        shape = mesh.fullPathName()
        split_edges, split_vertices, isolated_faces = _separate_fans(shape, name, nodes, checkpoint)

        mesh = _mesh(shape)
        if set(mesh.getVertices()[0]) != {3}:
            _modifier(nodes, cmds.polyTriangulate, shape + ".f[*]", name=name + "Triangles")
        mesh = _mesh(shape)
        retained = mesh.numVertices
        rows = _triangulation_origins(source, source_points, source_uvs, mesh, _points(mesh), _uvs(mesh), checkpoint)
        # The Facet modifier uses incenter weights that change with the pose.
        # Maya Catmull-Clark at zero continuity uses triangle centroids and
        # edge midpoints without moving existing points or smoothing UVs.
        _modifier(nodes, cmds.polySmooth, shape + ".f[*]", divisions=1, continuity=0.,
                  smoothUVs=False, keepBorder=True, keepHardEdge=True, propagateEdgeHardness=True,
                  subdivisionType=0, name=name + "Subdivision")
        mesh = _mesh(shape)
        points = _points(mesh)
        limit = max(1e-6, 3e-7 * max(abs(axis) for point in source_points for axis in point))
        children, vertex_sources, surface_error = _child_faces(mesh, points, rows, retained, limit, checkpoint)
        paint = _paint(mesh, points, rows, children, source_uvs, dimensions, checkpoint)
        face_sources = tuple(child[0] for child in children)
        _copy_face_materials(source, mesh, face_sources)
        _copy_texture_uv_links(source, shape)
        labels = face_materials(source)
        if face_materials(mesh) != [labels[index] for index in face_sources]:
            raise NativeSubdivisionError("Maya did not retain the original per-face materials.")
        issues = _result_issues(mesh, dimensions, checkpoint)
        if issues:
            raise NativeSubdivisionError("Maya changed the original texture bindings: " + str(issues))
        if cmds.polyInfo(shape, nonManifoldEdges=True, nonManifoldVertices=True):
            raise NativeSubdivisionError("Native subdivision left nonmanifold output geometry.")
        if not live:
            cmds.delete(output, constructionHistory=True)
            nodes.clear()
            if cmds.connectionInfo(shape + ".inMesh", isDestination=True):
                raise NativeSubdivisionError("Baked native subdivision retained live mesh history.")
        return NativeSubdivisionResult(output, shape, tuple(nodes), face_sources, vertex_sources, paint,
                                       surface_error, split_edges, split_vertices, isolated_faces)
    except BaseException:
        if output and cmds.objExists(output):
            cmds.delete(output)
        remaining = [node for node in reversed(nodes) if cmds.objExists(node)]
        if remaining:
            cmds.delete(remaining)
        raise
