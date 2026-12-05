"""Read back native Maya affine triangle refinement and its correspondence."""

from collections import Counter, defaultdict
from dataclasses import dataclass
from math import dist, fsum, hypot, isfinite, sqrt

from aminate_bend_mesh import _cross, _dot, _subtract
from maya_retopology_quad_recovery import _affine_gradients, _edge_attributes, _float32, _native_faces, _oriented
from maya_retopology_triangle_refinement import refine_triangle_mesh


@dataclass
class RefinementCertificate:
    source_faces: list
    result_faces: list
    face_weights: list
    vertex_sources: dict
    source_edges: dict
    repaired: bool
    feature_flow: bool = False


class _UncertifiedRefinement(ValueError):
    pass


def _polygons(mesh):
    counts, indices = mesh.getVertices()
    vertices = iter(indices)
    return [tuple(next(vertices) for _ in range(count)) for count in counts]


def _world_points(mesh):
    from maya.api import OpenMaya as om

    return [tuple(point)[:3] for point in mesh.getPoints(om.MSpace.kWorld)]


def _interpolate(points, row):
    through = tuple((points[index], weight) for index, weight in row)
    return tuple(fsum(point[axis] * weight for point, weight in through)
                 for axis in range(len(through[0][0])))


def _normal(points, triangle):
    a, b, c = (points[v] for v in triangle)
    return _cross(_subtract(b, a), _subtract(c, a))


def _covers_source_rim(edges, positive):
    rims = [[], [], []]
    for (a, b), count in edges.items():
        excess = count - edges[b, a]
        if excess <= 0:
            continue
        axes = [axis for axis in range(3) if a[axis] == b[axis] == 0.]
        if excess != 1 or len(axes) != 1:
            return False
        axis = axes[0]
        along = (axis + 1) % 3
        if (a[along] > b[along]) != positive:
            return False
        rims[axis].append(tuple(sorted((a[along], b[along]))))
    for intervals in rims:
        end = 0.
        for start, next_end in sorted(intervals):
            if abs(start - end) > 1e-12 or next_end <= start:
                return False
            end = next_end
        if abs(end - 1.) > 1e-12:
            return False
    return True


def _native_geometry(source, result, certificate, checkpoint):
    from maya.api import OpenMaya as om

    original = certificate.source_faces
    polygons = certificate.result_faces
    if _polygons(source) != original or _polygons(result) != polygons:
        return None
    source_native = _native_faces(source)
    if (len(source_native) != len(original)
            or any(len(native) != 1 or _oriented(native[0]) != _oriented(face)
                   for face, native in zip(original, source_native))):
        return None
    points = _world_points(source)
    actual = _world_points(result)
    added = certificate.vertex_sources
    if len(actual) != len(points) + len(added) or added.keys() != set(range(len(points), len(actual))):
        return None
    expected = points + [_interpolate(points, added[i]) for i in range(len(points), len(actual))]
    stored_source, stored_result = points, actual
    if source.getPath().inclusiveMatrix() == result.getPath().inclusiveMatrix():
        # The live branch stores samples in source object space. A translation
        # or rotation can cancel much of a world coordinate without improving
        # the precision of the corresponding stored float32 value.
        stored_source = [tuple(point)[:3] for point in source.getPoints(om.MSpace.kObject)]
        stored_result = [tuple(point)[:3] for point in result.getPoints(om.MSpace.kObject)]
    errors = []
    for index, (want, read) in enumerate(zip(expected, actual)):
        row = added.get(index, ((index, 1.),))
        stored_want = _interpolate(stored_source, row)
        for axis, (value, measured) in enumerate(zip(stored_want, stored_result[index])):
            # A single float32 storage step plus equivalent cancellation in a DG interpolation.
            scale = max(abs(stored_source[v][axis]) for v, _ in row)
            if not isfinite(measured) or abs(measured - value) > max(abs(_float32(value) - value),
                                                                        1.2e-7 * scale):
                return None
        if not all(isfinite(value) for value in (*want, *read)):
            return None
        errors.append(dist(want, read))
    native = _native_faces(result)
    if len(native) != len(polygons) or len(certificate.face_weights) != len(polygons):
        return None
    normals = [_normal(points, triangle) for triangle in original]
    areas = defaultdict(list)
    perimeters = defaultdict(Counter)
    relative_height_error = 0.
    smallest_faces = {}
    for i, (face, triangles, (owner, corners)) in enumerate(zip(polygons, native, certificate.face_weights)):
        if checkpoint and i % 512 == 0:
            checkpoint("Reading native triangles and affine surface coverage…")
        if len(face) != 4 or len(set(face)) != 4 or len(corners) != 4 or len(triangles) != 2:
            return None
        rows = {}
        for vertex, (origin, weights) in zip(face, corners):
            if (origin != owner or len(weights) != 3 or any(w < 0. or w > 1. for w in weights)
                    or abs(fsum(weights) - 1.) > 1e-12):
                return None
            row = dict(added.get(vertex, ((vertex, 1.),)))
            wanted = {v: w for v, w in zip(original[owner], weights) if w}
            if row.keys() != wanted.keys() or any(abs(w - row[v]) > 1e-12 for v, w in wanted.items()):
                return None
            rows[vertex] = weights
        if owner not in smallest_faces:
            a, b, c = (points[v] for v in original[owner])
            longest = max(dist(a, b), dist(b, c), dist(c, a))
            height = hypot(*normals[owner]) / longest if longest else 0.
            if not isfinite(height) or height <= 0.:
                return None
            smallest_faces[owner] = height
        relative_height_error = max(relative_height_error, max(errors[v] for v in face) / smallest_faces[owner])
        for triangle in triangles:
            if len(set(triangle)) != 3 or any(vertex not in rows for vertex in triangle):
                return None
            a, b, c = (rows[v] for v in triangle)
            determinant = (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])
            if determinant == 0. or _dot(normals[owner], _normal(actual, triangle)) * determinant <= 0.:
                return None
            if determinant < 0. and not certificate.repaired:
                return None
            areas[owner].append(determinant)
            a, b, c = (tuple(round(w, 14) for w in row) for row in (a, b, c))
            perimeters[owner].update(((a, b), (b, c), (c, a)))
    if relative_height_error > .005 or len(areas) != len(original):
        return None
    flipped = 0
    for owner, fractions in areas.items():
        signed = fsum(fractions)
        if not certificate.feature_flow and (len(fractions) < 6
                                             or not certificate.repaired and len(fractions) != 6):
            return None
        if (abs(abs(signed) - 1.) > 1e-12 or any(signed * area <= 0. for area in fractions)
                or not _covers_source_rim(perimeters[owner], signed > 0.)):
            return None
        flipped += signed < 0.
    return expected, actual, native, {
        "refinement_verified_source_triangles": len(areas),
        "refinement_native_output_triangles": 2 * len(native),
        "refinement_reoriented_source_triangles": flipped,
        "local_max_surface_error": max(errors),
        "refinement_max_relative_triangle_height_error": relative_height_error,
        "contact_preservation": "source_triangle_cover_with_measured_roundoff",
    }


def _uv_layout(mesh, name, size):
    counts, indices = mesh.getAssignedUVs(name)
    u, v = mesh.getUVs(name)
    if (len(u) != len(v) or len(counts) != mesh.numPolygons or sum(counts) != len(indices)
            or any(count not in (0, size) for count in counts)
            or any(not 0 <= index < len(u) for index in indices)):
        raise _UncertifiedRefinement(f"Maya returned invalid face corners in UV set {name}.")
    stream = iter(indices)
    return [tuple(next(stream) for _ in range(count)) for count in counts], list(zip(u, v))


def _uv_identity(uv_ids, weights):
    rows = defaultdict(list)
    for uid, weight in zip(uv_ids, weights):
        if weight:
            rows[uid].append(weight)
    return tuple((uid, round(fsum(rows[uid]), 8)) for uid in sorted(rows))


def _uv_edge_sides(faces, rows):
    edges = defaultdict(list)
    for face, (vertices, uv_ids) in enumerate(zip(faces, rows)):
        for a, b, ua, ub in zip(vertices, vertices[1:] + vertices[:1], uv_ids, uv_ids[1:] + uv_ids[:1]):
            if a > b:
                a, b, ua, ub = b, a, ub, ua
            edges[a, b].append((face, (ua, ub)))
    return edges


def _verified_uv_seams(certificate, source_rows, result_rows, source_charts, result_charts, identities, edge_counts):
    """Certify two-sided UV cuts and distinguish fan adjacency from moved cuts."""
    if not all(source_rows) or not all(result_rows):
        return None  # The general review still reports partially mapped sets.
    charts, reverse = {}, {}
    for output_id, identity in identities.items():
        result_chart = result_charts[output_id]
        for source_id, _ in identity:
            source_chart = source_charts[source_id]
            if (charts.setdefault(source_chart, result_chart) != result_chart
                    or reverse.setdefault(result_chart, source_chart) != source_chart):
                return None
    if len(charts) != len({source_charts[i] for row in source_rows for i in row}):
        return None
    original = _uv_edge_sides(certificate.source_faces, source_rows)
    output = _uv_edge_sides(certificate.result_faces, result_rows)
    if (len(original), len(output)) != edge_counts:
        return None
    spans = defaultdict(list)
    fan_edges = set()
    cuts = fan_seams = 0
    for edge, sides in output.items():
        owners = {certificate.face_weights[face][0] for face, _ in sides}
        rows = [dict(certificate.vertex_sources.get(v, ((v, 1.),))) for v in edge]
        origin = tuple(sorted(rows[0].keys() | rows[1].keys()))
        is_cut = len(sides) == 2 and sides[0][1] != sides[1][1]
        if origin not in original:
            if len(sides) != 2 or len(owners) != 1 or is_cut:
                return None
            continue
        original_sides = dict(original[origin])
        if len(owners) != len(sides) or not owners <= original_sides.keys() or len(sides) > 2:
            return None
        if len(original_sides) <= 2:
            if owners != original_sides.keys() or is_cut != (len(set(original_sides.values())) == 2):
                return None
            cuts += is_cut
        else:
            if not certificate.repaired:
                return None
            fan_edges.add(origin)
            fan_seams += is_cut
        interval = tuple(sorted(row.get(origin[1], 0.) for row in rows))
        for owner in owners:
            spans[origin, owner].append(interval)
    for edge, sides in original.items():
        for owner, _ in sides:
            end = 0.
            for start, finish in sorted(spans[edge, owner]):
                if abs(start - end) > 1e-12 or finish <= start:
                    return None
                end = finish
            if abs(end - 1.) > 1e-12:
                return None
    return {"uv_islands": len(charts), "manifold_cut_segments": cuts,
            "separated_fan_source_edges": len(fan_edges), "separated_fan_seam_segments": fan_seams}


def _inherited_uv_defects(source, result, name, face_weights):
    from maya_guided_quadrangulation import _uv_triangle_defects

    source_defects = {"folded": set(), "collapsed": set()}
    result_defects = {"folded": set(), "collapsed": set()}
    _, folded, collapsed = _uv_triangle_defects(result, name, native_defects=result_defects)
    if not (folded or collapsed):
        return {}
    _uv_triangle_defects(source, name, native_defects=source_defects)
    inherited = {}
    for defect, count in (("folded", folded), ("collapsed", collapsed)):
        if count and all(face_weights[index // 2][0] in source_defects[defect] for index in result_defects[defect]):
            inherited[defect] = count
    return inherited


def _one_uv_set(source, result, name, certificate, geometry, dimensions, checkpoint):
    source_rows, source_uv = _uv_layout(source, name, 3)
    result_rows, result_uv = _uv_layout(result, name, 4)
    width, height = dimensions.resolutions.get(name, (2048, 2048))
    identities, reverse = {}, {}
    density_error = texel_error = gradient_error = relative_gradient_error = 0.
    mapped = inherited_collapsed = negative = 0
    original_points, result_points, native, _ = geometry
    for index, ((owner, corners), assigned) in enumerate(zip(certificate.face_weights, result_rows)):
        if checkpoint and index % 512 == 0:
            checkpoint("Checking native texel density and UV seams…")
        source_ids = source_rows[owner]
        if bool(source_ids) != bool(assigned):
            return None
        if not assigned:
            continue
        vertices = certificate.result_faces[index]
        expected, actual = {}, {}
        mapped += len(native[index])
        for vertex, uid, (_, weights) in zip(vertices, assigned, corners):
            identity = _uv_identity(source_ids, weights)
            if identities.setdefault(identity, uid) != uid or reverse.setdefault(uid, identity) != identity:
                return None
            expected[vertex] = _interpolate(source_uv, tuple(zip(source_ids, weights)))
            actual[vertex] = result_uv[uid]
            u, v = _subtract(actual[vertex], expected[vertex])
            texel_error = max(texel_error, hypot(u * width, v * height))
        for triangle in native[index]:
            want = _affine_gradients(original_points, expected, triangle)
            seen = _affine_gradients(result_points, actual, triangle)
            if want is None or seen is None or not all(isfinite(value) for value in (want[1], seen[1])):
                return None
            if want[1] == seen[1] == 0.:
                inherited_collapsed += 1
            elif want[1] * seen[1] <= 0.:
                return None
            else:
                negative += seen[1] < 0.
                ratio = abs(seen[1] / want[1])
                density_error = max(density_error, sqrt(max(ratio, 1. / ratio)) - 1.)
            for before, after in zip(want[0], seen[0]):
                error = dist(before, after)
                length = hypot(*before)
                gradient_error = max(gradient_error, error)
                if length:
                    relative_gradient_error = max(relative_gradient_error, error / length)
    if texel_error > .25 or not all(isfinite(v) for v in (texel_error, density_error, gradient_error)):
        return None
    if not mapped and any(name in names for names in dimensions.bindings.values()):
        return None
    seams = inherited_defects = None
    if mapped and all(source_rows) and all(result_rows):
        _, source_charts = source.getUvShellsIds(name)
        _, result_charts = result.getUvShellsIds(name)
        seams = _verified_uv_seams(certificate, source_rows, result_rows, source_charts, result_charts, reverse,
                                   (source.numEdges, result.numEdges))
        if seams:
            inherited_defects = _inherited_uv_defects(source, result, name, certificate.face_weights)
    return {
        "status": "ok" if mapped else "skipped_empty",
        "dimensions": [width, height],
        "triangle_count": mapped,
        "sample_count": 0,
        "max_texels": texel_error if mapped else None,
        "max_relative_texel_density_error": density_error,
        "max_uv_gradient_error": gradient_error,
        "max_relative_uv_gradient_error": relative_gradient_error,
        "inherited_collapsed_native_triangles": inherited_collapsed,
        "negative_winding_native_triangles": negative,
        "verified_uv_identities": len(identities),
        "verified_uv_seams": seams,
        "verified_inherited_uv_defects": inherited_defects or {},
    }


def verify_triangle_refinement(source, result, certificate, dimensions, checkpoint=None):
    """Verify current Maya output against the original indexed source at its current pose."""
    from maya_retopology_indexed_surface import verify_refinement_normals
    from maya_retopology_materials import face_materials
    from maya_retopology_uv_validation import _result_issues, TextureDimensions

    source.syncObject()
    result.syncObject()
    geometry = _native_geometry(source, result, certificate, checkpoint)
    if geometry is None:
        return None
    original_materials = face_materials(source, checkpoint=checkpoint)
    result_materials = face_materials(result, checkpoint=checkpoint)
    if result_materials != [original_materials[owner] for owner, _ in certificate.face_weights]:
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
        review = _one_uv_set(source, result, name, certificate, geometry, dimensions, checkpoint)
        if review is None:
            return None
        sets[name] = review
    normals = verify_refinement_normals(source, result, certificate, checkpoint)
    if normals is None:
        return None
    method = "affine_source_triangle_refinement"
    metrics = geometry[-1]
    metrics.update(
        material_review=dict(status="ok", method=method, verified_faces=len(result_materials)),
        authored_normals=normals,
        local_max_density_ratio_error=max((data["max_relative_texel_density_error"] for data in sets.values()),
                                          default=0.),
        uv_accuracy=dict(status="ok" if any(s["triangle_count"] for s in sets.values()) else "no_uvs",
                         method=method, sets=sets, threshold_texels=.25, continuous_maximum_certified=True),
    )
    return metrics


def _crease_vertices(mesh):
    try:
        indices, values = mesh.getCreaseVertices()
    except RuntimeError:
        return {}
    return {index: value for index, value in zip(indices, values) if value > 0.}


def _preserve_edge_attributes(source, result, certificate):
    smooth, creases = _edge_attributes(source)
    expected_smooth, expected_creases = {}, {}
    edge_ids, edge_values = [], []
    for edge in range(result.numEdges):
        key = tuple(sorted(result.getEdgeVertices(edge)))
        origin = certificate.source_edges.get(key)
        is_smooth = smooth.get(origin, True)
        expected_smooth[key] = is_smooth
        result.setEdgeSmoothing(edge, is_smooth)
        if origin in creases:
            expected_creases[key] = creases[origin]
            edge_ids.append(edge)
            edge_values.append(creases[origin])
    result.cleanupEdgeSmoothing()
    if edge_ids:
        result.setCreaseEdges(edge_ids, edge_values)
    vertex_values = _crease_vertices(source)
    expected_vertices = dict(vertex_values)
    for vertex, row in certificate.vertex_sources.items():
        if len(row) == 1 and row[0][0] in vertex_values:
            expected_vertices[vertex] = vertex_values[row[0][0]]
    if expected_vertices:
        result.setCreaseVertices(list(expected_vertices), list(expected_vertices.values()))
    result.updateSurface()
    return (_edge_attributes(result) == (expected_smooth, expected_creases)
            and _crease_vertices(result) == expected_vertices)


def _feature_loop_edges(mesh, vertex_loops):
    """Read the ordered, simple contours back from Maya's two-sided quad edges."""
    from maya.api import OpenMaya as om

    edges = {tuple(sorted(mesh.getEdgeVertices(edge))): edge for edge in range(mesh.numEdges)}
    iterator = om.MItMeshEdge(mesh.getPath())
    result = []
    for loop in vertex_loops:
        if len(loop) < 3 or len(set(loop)) != len(loop):
            return ()
        ring = []
        for start, end in zip(loop, (*loop[1:], loop[0])):
            edge = edges.get(tuple(sorted((start, end))))
            if edge is None:
                return ()
            iterator.setIndex(edge)
            if len(iterator.getConnectedFaces()) != 2:
                return ()
            ring.append(edge)
        result.append(tuple(ring))
    return tuple(result)


def recover_triangle_refinement(source, name, *, repair, dimensions, checkpoint=None,
                                feature_flow=False, influence_fields=()):
    """Build and certify a disposable world-space quad candidate from a triangle mesh."""
    from maya.api import OpenMaya as om
    from maya import cmds
    import maya_guided_quadrangulation as guided
    from maya_retopology_indexed_surface import copy_refinement_normals
    from maya_retopology_materials import face_materials

    if not isinstance(source, om.MFnMesh):
        source = guided._mesh(source)
    counts, _ = source.getVertices()
    if not counts or set(counts) != {3}:
        return None
    source_faces = _polygons(source)
    try:
        uv = [_uv_layout(source, name, 3)[0] for name in source.getUVSetNames()]
        materials = face_materials(source, checkpoint=checkpoint)
        points = _world_points(source)
        options = {}
        if feature_flow:
            from maya_retopology_feature_guides import build_feature_fields

            fields = build_feature_fields(points, source_faces, influence_fields=influence_fields,
                                          checkpoint=checkpoint)
            options.update(feature_flow=True, feature_fields=fields)
        plan = refine_triangle_mesh(points, source_faces, repair=repair, face_uv_corners=uv,
                                    face_materials=materials, checkpoint=checkpoint, **options)
    except ValueError:
        return None
    if feature_flow and not plan.quality.get("feature_flow_loop_count"):
        return None
    certificate = RefinementCertificate(source_faces, plan.quads, plan.face_weights,
                                        plan.vertex_sources, plan.source_edges, repair, feature_flow)
    selection = om.MGlobal.getActiveSelectionList()
    output = None
    try:
        output = guided._make_weighted_copy(source, name, plan.points, plan.quads,
                                            plan.face_weights, corner_sources=True)
        result = guided._mesh(output)
        if not _preserve_edge_attributes(source, result, certificate):
            return None
        copy_refinement_normals(source, result, certificate, checkpoint)
        issues = guided._mesh_issues(result.fullPathName())
        if (repair or feature_flow) and any(issues.values()):
            return None
        audit = verify_triangle_refinement(source, result, certificate, dimensions, checkpoint)
        if audit is None:
            return None
        quality = dict(plan.quality, **audit, recovery_source_vertex_count=source.numVertices,
                       refinement_output_mesh_issues=issues, _triangle_refinement_certificate=certificate)
        if feature_flow:
            edge_loops = _feature_loop_edges(result, quality["feature_flow_loops"])
            if not edge_loops or len(edge_loops) != quality["feature_flow_loop_count"]:
                return None
            quality["feature_flow_edge_loops"] = edge_loops
        output = None
        return result, quality
    except guided.RetopologyCancelled:
        raise
    except (RuntimeError, ValueError, OverflowError):
        return None
    finally:
        if output:
            cmds.delete(output)
        om.MGlobal.setActiveSelectionList(selection)
