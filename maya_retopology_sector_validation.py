"""Independently certify a sector mesh against Maya's current source triangles."""

from collections import Counter, defaultdict
from math import atan2, degrees, dist, fsum, hypot, isfinite, sqrt

from aminate_bend_mesh import _cross, _dot, _subtract
from maya_retopology_quad_recovery import _affine_gradients, _edge_attributes, _native_faces, _oriented
from maya_retopology_refinement_validation import _covers_source_rim, _crease_vertices, _interpolate


def _polygons(mesh):
    counts, indices = mesh.getVertices()
    stream = iter(indices)
    return tuple(tuple(next(stream) for _ in range(count)) for count in counts)


def _native_key(triangles):
    return tuple(sorted(_oriented(triangle) for triangle in triangles))


def verify_sector_native(mesh, layout):
    """Verify the required corner-to-centre diagonal in raw mesh data or in a DAG."""
    actual = _native_faces(mesh)
    if _polygons(mesh) != layout.quads or len(actual) != len(layout.quads):
        return False
    for quad, native in zip(layout.quads, actual):
        corner, after, centre, before = quad
        expected = ((corner, after, centre), (corner, centre, before))
        if _native_key(native) != _native_key(expected):
            return False
    return True


def _edge_targets(source, result, layout):
    smoothing, creases = _edge_attributes(source)
    inherited = {}
    for edge, mid in layout.edge_midpoints.items():
        a, b = edge
        inherited[tuple(sorted((a, mid)))] = edge
        inherited[tuple(sorted((b, mid)))] = edge
    edges = [tuple(sorted(result.getEdgeVertices(i))) for i in range(result.numEdges)]
    smooth = {edge: smoothing.get(inherited.get(edge), True) for edge in edges}
    sharp = {edge: creases[inherited[edge]] for edge in edges if inherited.get(edge) in creases}
    return edges, smooth, sharp, _crease_vertices(source)


def _edges_match(result, smooth, sharp, vertex_creases):
    return _edge_attributes(result) == (smooth, sharp) and _crease_vertices(result) == vertex_creases


def copy_sector_edges(source, result, layout):
    """Copy and read back hard and creased source edges on their two child edges."""
    edges, smooth, sharp, vertex_creases = _edge_targets(source, result, layout)
    change_ids, change_values = [], []
    crease_ids, crease_values = [], []
    for index, edge in enumerate(edges):
        if result.isEdgeSmooth(index) != smooth[edge]:
            change_ids.append(index)
            change_values.append(smooth[edge])
        if edge in sharp:
            crease_ids.append(index)
            crease_values.append(sharp[edge])
    if change_ids:
        result.setEdgeSmoothings(change_ids, change_values)
        result.cleanupEdgeSmoothing()
    if crease_ids:
        result.setCreaseEdges(crease_ids, crease_values)
    if vertex_creases:
        result.setCreaseVertices(list(vertex_creases), list(vertex_creases.values()))
    result.updateSurface()
    return _edges_match(result, smooth, sharp, vertex_creases)


def _points(mesh, space):
    return [tuple(point)[:3] for point in mesh.getPoints(space)]


def _normal(points, triangle):
    a, b, c = (points[v] for v in triangle)
    return _cross(_subtract(b, a), _subtract(c, a))


def _same_points(expected, actual, reference):
    return all(isfinite(b) and abs(a - b) <= 1.2e-7 * reference[axis]
               for want, seen in zip(expected, actual) for axis, (a, b) in enumerate(zip(want, seen)))


def _skinny_corners(points, quads):
    """Count geometric corners narrower than 20 degrees, including folded sectors."""
    threshold = .88302222156  # cos(20 degrees) squared
    skinny = 0
    for quad in quads:
        for i, vertex in enumerate(quad):
            centre = points[vertex]
            a = _subtract(points[quad[i - 1]], centre)
            b = _subtract(points[quad[(i + 1) % 4]], centre)
            dot = _dot(a, b)
            skinny += dot > 0 and dot * dot > threshold * _dot(a, a) * _dot(b, b)
    return skinny


def _sector_coverage(source, result, layout, frame, checkpoint):
    from maya.api import OpenMaya as om

    original = _points(source, om.MSpace.kWorld)
    actual = _points(result, om.MSpace.kWorld)
    if (len(original) != layout.vertex_count or len(actual) != len(frame.points)
            or _polygons(source) != layout.faces):
        return None
    source_native = _native_faces(source)
    if len(source_native) != len(layout.faces):
        return None
    centre_rows = {}
    reference_tiles = {}
    for i, (face, native) in enumerate(zip(layout.faces, source_native)):
        if len(native) != len(face) - 2 or any(len(set(tri)) != 3 or not set(tri) <= set(face) for tri in native):
            return None
        centre = set(face) if len(face) == 3 else set(native[0]).intersection(native[1])
        if len(centre) != (3 if len(face) == 3 else 2):
            return None
        corners = tuple(k for k, vertex in enumerate(face) if vertex in centre)
        if corners != tuple(sorted(frame.centre_corners[i])):
            return None
        centre_rows[layout.face_centres[i]] = tuple((face[k], 1. / len(centre)) for k in corners)
        for index, triangle in enumerate(native):
            normal = _normal(original, triangle)
            a, b, c = (original[v] for v in triangle)
            longest = max(dist(a, b), dist(b, c), dist(c, a))
            height = hypot(*normal) / longest if longest else 0.
            if not isfinite(height) or height <= 0.:
                return None
            reference_tiles[i, index] = (triangle, normal, height)
    midpoint_rows = {mid: ((a, .5), (b, .5)) for (a, b), mid in layout.edge_midpoints.items()}
    provenance = midpoint_rows | centre_rows
    if (len(actual) != len(original) + len(provenance)
            or provenance.keys() != frame.vertex_sources.keys()
            or any(dict(row) != dict(frame.vertex_sources[vertex]) for vertex, row in provenance.items())):
        return None
    expected = original + [_interpolate(original, provenance[v]) for v in range(len(original), len(actual))]
    local_source = _points(source, om.MSpace.kObject)
    local_result = _points(result, om.MSpace.kObject)
    row_scale = [max(map(abs, axis)) for axis in zip(*local_source)]
    expected_local = local_source + [_interpolate(local_source, provenance[v])
                                     for v in range(len(local_source), len(local_result))]
    if (not _same_points(expected_local, frame.points, row_scale)
            or not _same_points(expected_local, local_result, row_scale)
            or any(not isfinite(value) for point in actual for value in point)):
        return None
    errors = [dist(a, b) for a, b in zip(expected, actual)]
    perimeters = defaultdict(Counter)
    area_fractions = defaultdict(list)
    tiles = []
    max_relative_error = 0.
    for i, (face, owner, triangles) in enumerate(zip(layout.quads, layout.face_sources, _native_faces(result))):
        if checkpoint and i % 512 == 0:
            checkpoint("Reading source-relative coverage of the native quad sectors…")
        weights = {vertex: dict(provenance.get(vertex, ((vertex, 1.),))) for vertex in face}
        source_face = layout.faces[owner]
        if any(not set(row) <= set(source_face) for row in weights.values()):
            return None
        targets = []
        for triangle in triangles:
            support = set().union(*(weights[v] for v in triangle))
            matches = [index for index, original in enumerate(source_native[owner]) if support <= set(original)]
            if len(matches) != 1:
                return None
            key = (owner, matches[0])
            ref, normal, height = reference_tiles[key]
            bary = [tuple(weights[v].get(r, 0.) for r in ref) for v in triangle]
            a, b, c = bary
            fraction = (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])
            if fraction <= 0. or _dot(normal, _normal(actual, triangle)) <= 0.:
                return None
            max_relative_error = max(max_relative_error, max(errors[v] for v in triangle) / height)
            area_fractions[key].append(fraction)
            perimeters[key].update(((a, b), (b, c), (c, a)))
            targets.append((triangle, ref, bary))
        tiles.append(targets)
    if (max_relative_error > .005 or area_fractions.keys() != reference_tiles.keys()
            or any(abs(fsum(fractions) - 1.) > 1e-12 or not _covers_source_rim(perimeters[key], True)
                   for key, fractions in area_fractions.items())):
        return None
    metrics = {
        "sector_verified_source_triangles": len(reference_tiles),
        "sector_verified_source_faces": len(layout.faces),
        "sector_native_output_triangles": 2 * len(tiles),
        "sector_skinny_corners_under_20_degrees": _skinny_corners(actual, layout.quads),
        "sector_max_relative_triangle_height_error": max_relative_error,
        "local_max_surface_error": max(errors),
        "contact_preservation": "source_triangle_cover_with_measured_roundoff",
    }
    return original, expected, actual, tiles, metrics


def _uv_layout(mesh, name, faces):
    counts, indices = mesh.getAssignedUVs(name)
    u, v = mesh.getUVs(name)
    if (len(counts) != len(faces) or sum(counts) != len(indices) or len(u) != len(v)
            or any(count not in (0, len(face)) for count, face in zip(counts, faces))
            or any(not 0 <= index < len(u) for index in indices)
            or any(not all(map(isfinite, axis)) for axis in (u, v))):
        return None
    stream = iter(indices)
    return tuple(tuple(next(stream) for _ in range(count)) for count in counts), tuple(zip(u, v))


def _uv_corner_ids(source_face, uv_ids, corner):
    def edge(a, b):
        a, b = sorted((a, b), key=source_face.__getitem__)
        return ("edge", source_face[a], source_face[b], uv_ids[a], uv_ids[b])

    following = (corner + 1) % len(source_face)
    previous = (corner - 1) % len(source_face)
    return ("source", uv_ids[corner]), edge(corner, following), ("centre",), edge(previous, corner)


def _sector_uv(source, result, name, layout, frame, geometry, dimensions, checkpoint):
    original_uv = _uv_layout(source, name, layout.faces)
    candidate_uv = _uv_layout(result, name, layout.quads)
    if original_uv is None or candidate_uv is None:
        return None
    source_rows, source_values = original_uv
    result_rows, result_values = candidate_uv
    if (result_rows != layout.uv_faces[name] or len(result_values) != len(frame.uv_coordinates[name])
            or result_values[:len(source_values)] != source_values):
        return None
    width, height = dimensions.resolutions.get(name, (2048, 2048))
    _, expected_points, actual_points, geometry_tiles, _ = geometry
    identities, reverse = {}, {}
    texel_error = density_error = gradient_error = 0.
    triangles = collapsed = 0
    for index, (owner, quad, assigned, tiles) in enumerate(
            zip(layout.face_sources, layout.quads, result_rows, geometry_tiles)):
        if checkpoint and index % 512 == 0:
            checkpoint("Reading affine UV seams and native texel density…")
        old_ids = source_rows[owner]
        if bool(assigned) != bool(old_ids):
            return None
        if not assigned:
            continue
        face = layout.faces[owner]
        corner = face.index(quad[0])
        if assigned[0] != old_ids[corner]:
            return None
        signatures = _uv_corner_ids(face, old_ids, corner)
        for uid, signature in zip(assigned, signatures):
            if signature == ("centre",):
                signature = ("centre", owner)
            if identities.setdefault(signature, uid) != uid or reverse.setdefault(uid, signature) != signature:
                return None
        old_values = dict(zip(face, (source_values[uid] for uid in old_ids)))
        new_values = dict(zip(quad, (result_values[uid] for uid in assigned)))
        triangles += len(tiles)
        for triangle, ref, bary in tiles:
            wanted = {}
            for vertex, weights in zip(triangle, bary):
                value = wanted[vertex] = tuple(fsum(old_values[old][axis] * weight
                                                    for old, weight in zip(ref, weights))
                                               for axis in (0, 1))
                u, v = _subtract(new_values[vertex], value)
                texel_error = max(texel_error, hypot(u * width, v * height))
            want = _affine_gradients(expected_points, wanted, triangle)
            seen = _affine_gradients(actual_points, new_values, triangle)
            if want is None or seen is None or not all(isfinite(value) for value in (want[1], seen[1])):
                return None
            if want[1] == seen[1] == 0.:
                collapsed += 1
            elif want[1] * seen[1] <= 0.:
                return None
            else:
                ratio = abs(seen[1] / want[1])
                density_error = max(density_error, sqrt(max(ratio, 1. / ratio)) - 1.)
            gradient_error = max(gradient_error, *(dist(a, b) for a, b in zip(want[0], seen[0])))
    if (texel_error > .25 or density_error > .05
            or not all(isfinite(value) for value in (texel_error, density_error, gradient_error))
            or (not triangles and any(name in names for names in dimensions.bindings.values()))):
        return None
    return {
        "status": "ok" if triangles else "skipped_empty",
        "dimensions": [width, height],
        "triangle_count": triangles,
        "sample_count": 0,
        "max_texels": texel_error if triangles else None,
        "max_relative_texel_density_error": density_error,
        "max_uv_gradient_error": gradient_error,
        "inherited_collapsed_native_triangles": collapsed,
        "verified_uv_identities": len(identities),
    }


def read_locked_normals(mesh):
    """Read evaluated face-corner IDs and authored normal locks in object space."""
    counts, ids = mesh.getNormalIds()
    ids = tuple(ids)
    locked = {i for i in set(ids) if mesh.isNormalLocked(i)}
    vectors = tuple(tuple(n) for n in mesh.getNormals()) if locked else ()
    return tuple(counts), ids, vectors, locked


def weighted_locked_normal(vectors, ids, weights, locked, *, allow_zero=False):
    """Interpolate the authored normal field wherever a locked corner contributes."""
    basis = tuple((i, w) for i, w in zip(ids, weights) if w)
    if not any(i in locked for i, _ in basis):
        return None
    value = _interpolate(vectors, basis)
    length = hypot(*value)
    if not length and allow_zero:
        return value
    if not isfinite(length) or not length:
        raise ValueError("An authored source corner has no finite normal direction.")
    return tuple(axis / length for axis in value)


def set_locked_normals(mesh, entries, *, preserve_smoothing=False):
    """Assign and lock the requested face-vertex normals."""
    from maya.api import OpenMaya as om

    faces, vertices, normals = [], [], []
    for face, vertex, normal in entries:
        faces.append(face)
        vertices.append(vertex)
        normals.append(om.MVector(*normal))
    if not faces:
        return
    smoothing = [mesh.isEdgeSmooth(i) for i in range(mesh.numEdges)] if preserve_smoothing else []
    mesh.setFaceVertexNormals(normals, faces, vertices, om.MSpace.kObject)
    mesh.lockFaceVertexNormals(faces, vertices)
    # Maya can harden a smooth edge when assigning individual face-vertex
    # normals, including internal edges whose endpoint samples are identical.
    changed = [i for i, smooth in enumerate(smoothing) if mesh.isEdgeSmooth(i) != smooth]
    if changed:
        mesh.setEdgeSmoothings(changed, [smoothing[i] for i in changed])
        mesh.cleanupEdgeSmoothing()
    if preserve_smoothing:
        # Cleanup can recompute values after rebuilding Maya's normal IDs.
        # Reapply directions by the final IDs without splitting edges again.
        counts, ids = mesh.getNormalIds()
        offsets = [0]
        for count in counts:
            offsets.append(offsets[-1] + count)
        face_corners, directions = {}, {}
        for face, vertex, vector in zip(faces, vertices, normals):
            corner = face_corners.get(face)
            if corner is None:
                corner = face_corners[face] = {v: i for i, v in enumerate(mesh.getPolygonVertices(face))}
            normal_id = ids[offsets[face] + corner[vertex]]
            value = tuple(vector)
            previous = directions.get(normal_id)
            if previous is not None and dist(previous, value) > 1e-6:
                raise ValueError("A smooth edge shares distinct authored corner normals.")
            directions[normal_id] = value
        final = mesh.getNormals()
        for normal_id, value in directions.items():
            final[normal_id] = om.MFloatVector(*value)
        mesh.setNormals(final, om.MSpace.kObject)


def copy_sector_normals(source, result, layout, frame):
    """Preserve authored source normals and interpolate their inserted samples."""
    sizes, indices, normals, locked = read_locked_normals(source)
    if not locked:
        return
    if sizes != tuple(map(len, layout.faces)):
        raise ValueError("Authored normals do not match the source polygon corners.")

    def entries():
        offset = 0
        for count, centre_corners in zip(sizes, frame.centre_corners):
            ids = indices[offset:offset + count]
            if locked.intersection(ids):
                edges = [weighted_locked_normal(normals, (ids[i], ids[(i + 1) % count]), (.5, .5), locked)
                         for i in range(count)]
                centre = weighted_locked_normal(normals, tuple(ids[i] for i in centre_corners),
                                                (1. / len(centre_corners),) * len(centre_corners), locked)
                for i, normal in enumerate(ids):
                    sample = normals[normal] if normal in locked else None
                    index = offset + i
                    for vertex, value in zip(layout.quads[index], (sample, edges[i], centre, edges[i - 1])):
                        if value is not None:
                            yield index, vertex, value
            offset += count

    set_locked_normals(result, entries(), preserve_smoothing=True)


def _authored_normals(source, result, layout, geometry=None):
    source_counts, source_ids, original, source_locked = read_locked_normals(source)
    if source_counts != tuple(map(len, layout.faces)):
        return None
    if not source_locked:
        return {"source_locked_corners": 0, "result_locked_original_corners": 0,
                "max_original_corner_angle_degrees": None}
    result_counts, result_ids, seen, target_locked = read_locked_normals(result)
    if result_counts != (4,) * len(layout.quads) or len(result_ids) != 4 * len(source_ids):
        return None
    if not seen:  # Read angles even when every lock was lost.
        seen = tuple(tuple(n) for n in result.getNormals())

    def angle(a, b):
        if not all(map(isfinite, (*a, *b))) or not hypot(*a) or not hypot(*b):
            raise ValueError("An authored corner has no finite normal direction.")
        return degrees(atan2(hypot(*_cross(a, b)), _dot(a, b)))

    corners = retained = 0
    max_angle = 0.
    for source_id, result_id in zip(source_ids, result_ids[::4]):
        if source_id in source_locked:
            corners += 1
            retained += result_id in target_locked
            max_angle = max(max_angle, angle(original[source_id], seen[result_id]))
    report = {"source_locked_corners": corners, "result_locked_original_corners": retained,
              "max_original_corner_angle_degrees": max_angle}
    if geometry is None:
        return report
    offset = 0
    references = []
    for face, count in zip(layout.faces, source_counts):
        references.append(dict(zip(face, source_ids[offset:offset + count])))
        offset += count
    samples = locks = 0
    inserted_angle = 0.
    previous_owner = None
    expected = {}
    for output, (owner, quad, tiles) in enumerate(zip(layout.face_sources, layout.quads, geometry[3])):
        if owner != previous_owner:
            corner_ids = references[owner]
            has_authored_normals = bool(source_locked.intersection(corner_ids.values()))
            expected.clear()
            previous_owner = owner
        if not has_authored_normals:
            continue
        for triangle, ref, bary in tiles:
            ids = tuple(corner_ids[v] for v in ref)
            for vertex, weights in zip(triangle, bary):
                if vertex != quad[0] and vertex not in expected:
                    expected[vertex] = weighted_locked_normal(original, ids, weights, source_locked)
        for corner, vertex in enumerate(quad[1:], 1):
            wanted = expected[vertex]
            if wanted is None:
                continue
            result_id = result_ids[4 * output + corner]
            samples += 1
            locks += result_id in target_locked
            inserted_angle = max(inserted_angle, angle(wanted, seen[result_id]))
    report.update(inserted_authored_samples=samples, result_locked_inserted_corners=locks,
                  max_inserted_corner_angle_degrees=inserted_angle)
    return report


def verify_sector_frame(source, result, layout, frame, dimensions, checkpoint=None):
    """Read back fixed native splits, preserved material/UV, and source-relative motion."""
    from maya.api import OpenMaya as om
    from maya_retopology_materials import face_materials
    from maya_retopology_uv_validation import TextureDimensions, _result_issues

    source.syncObject()
    result.syncObject()
    source_matrix = tuple(source.getPath().inclusiveMatrix())
    result_matrix = tuple(result.getPath().inclusiveMatrix())
    if (frame.layout is not layout
            or any(abs(a - b) > 1e-12 * max(1., abs(a), abs(b)) for a, b in zip(source_matrix, result_matrix))):
        return None
    raw = om.MFnDependencyNode(result.object()).findPlug("outMesh", False).asMObject()
    if not verify_sector_native(om.MFnMesh(raw), layout) or not verify_sector_native(result, layout):
        return None
    _, smooth, sharp, vertex_creases = _edge_targets(source, result, layout)
    if not _edges_match(result, smooth, sharp, vertex_creases):
        return None
    geometry = _sector_coverage(source, result, layout, frame, checkpoint)
    if geometry is None:
        return None
    normals = _authored_normals(source, result, layout, geometry)
    if (normals is None or normals["source_locked_corners"] != normals["result_locked_original_corners"]
            or (normals["max_original_corner_angle_degrees"] or 0.) > .01
            or normals.get("inserted_authored_samples") != normals.get("result_locked_inserted_corners")
            or (normals.get("max_inserted_corner_angle_degrees") or 0.) > .01):
        return None
    source_materials = face_materials(source, checkpoint=checkpoint)
    result_materials = face_materials(result, checkpoint=checkpoint)
    if result_materials != [source_materials[owner] for owner in layout.face_sources]:
        return None
    names = tuple(source.getUVSetNames())
    if (names != tuple(result.getUVSetNames()) or set(names) != layout.uv_faces.keys()
            or (names and source.currentUVSetName() != result.currentUVSetName())):
        return None
    dimensions = dimensions or TextureDimensions()
    if dimensions.issues or _result_issues(result, dimensions, checkpoint):
        return None
    sets = {}
    for name in names:
        report = _sector_uv(source, result, name, layout, frame, geometry, dimensions, checkpoint)
        if report is None:
            return None
        sets[name] = report
    method = "affine_source_native_sector_cover"
    metrics = geometry[-1]
    metrics.update(
        sector_verified_split="source_corner_to_face_centre_raw_and_dag",
        sector_verified_hard_edges=sum(not value for value in smooth.values()),
        sector_verified_creased_edges=len(sharp),
        sector_verified_creased_vertices=len(vertex_creases),
        sector_authored_normals=normals,
        local_max_density_ratio_error=max((s["max_relative_texel_density_error"] for s in sets.values()),
                                          default=0.),
        material_review=dict(status="ok", method=method, verified_faces=len(result_materials)),
        uv_accuracy=dict(status="ok" if any(s["triangle_count"] for s in sets.values()) else "no_uvs",
                         method=method, sets=sets, threshold_texels=.25, continuous_maximum_certified=True),
    )
    return metrics
