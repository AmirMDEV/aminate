"""Keep indexed vertices and source polygon material coordinates attached to the rig."""

import json
from functools import lru_cache
from math import cos, dist, fsum, sin, tau
from pathlib import Path


def _weighted(values, row, size):
    return tuple(sum(values[index][axis] * weight for index, weight in row) for axis in range(size))


@lru_cache(maxsize=32)
def _material_chart(arity):
    if arity == 3:
        return ((0., 0.), (1., 0.), (0., 1.))
    if arity == 4:
        return ((0., 0.), (1., 0.), (1., 1.), (0., 1.))
    return tuple((cos(tau * i / arity), sin(tau * i / arity)) for i in range(arity))


def capture_polygon_coordinates(layout, vertex_rows, native_triangles):
    """Store source face rings and convex material coordinates for target vertices."""
    rings = {}
    coordinates = []
    for row, triangle in zip(vertex_rows, native_triangles, strict=True):
        face = layout.owners[triangle]
        if face not in rings:
            polygon = layout.polygons[face]
            rings[face] = polygon, dict(zip(polygon, _material_chart(len(polygon))))
        _, chart = rings[face]
        u, v = (fsum(chart[vertex][axis] * weight for vertex, weight in row) for axis in range(2))
        coordinates.append((face, u, v))
    return {"polygonVertices": coordinates,
            "polygonRings": [(face, polygon) for face, (polygon, _) in sorted(rings.items())],
            "uvs": {}}


def _chart_triangles(polygon, native_triangles):
    from maya_retopology_mixed_feature_flow import _native_partition

    if not _native_partition(polygon, native_triangles):
        raise ValueError("The evaluated native triangles no longer partition the indexed source polygon.")
    chart = dict(zip(polygon, _material_chart(len(polygon))))
    rows = []
    for triangle in native_triangles:
        (ax, ay), (bx, by), (cx, cy) = (chart[v] for v in triangle)
        abx, aby, acx, acy = bx - ax, by - ay, cx - ax, cy - ay
        inverse = 1. / (abx * acy - aby * acx)
        rows.append((triangle, ax, ay, aby, abx, acy, acx, inverse))
    return rows


def _polygon_coordinate_row(triangles, u, v):
    for ids, ax, ay, aby, abx, acy, acx, inverse in triangles:
        x, y = u - ax, v - ay
        wb, wc = (x * acy - y * acx) * inverse, (y * abx - x * aby) * inverse
        weights = (1. - wb - wc, wb, wc)
        if min(weights) >= -2e-12:
            nonnegative = tuple(max(weight, 0.) for weight in weights)
            total = sum(nonnegative)
            return tuple((index, weight / total) for index, weight in zip(ids, nonnegative) if weight)
    raise ValueError("A material coordinate is outside its evaluated source polygon.")


def _evaluate_polygon_coordinate(points, triangles, u, v):
    return _weighted(points, _polygon_coordinate_row(triangles, u, v), 3)


def evaluate_polygon_coordinates(points, polygons, native_faces, mapping):
    """Evaluate each fixed material coordinate on the current native triangle of its source face."""
    charts = {}
    for face, original_ring in mapping["polygonRings"]:
        polygon = tuple(original_ring)
        if not 0 <= face < len(polygons) or polygons[face] != polygon:
            raise ValueError(f"The indexed source ring for polygon {face} changed.")
        charts[face] = _chart_triangles(polygon, native_faces[face])
    return [_evaluate_polygon_coordinate(points, charts[face], u, v)
            for face, u, v in mapping["polygonVertices"]]


def _authored_uv_layout(mesh, name, polygons):
    from maya_retopology_mixed_feature_flow import _rows

    coordinates = tuple(zip(*mesh.getUVs(name), strict=True))
    counts, ids = mesh.getAssignedUVs(name)
    if (len(counts) != len(polygons) or sum(counts) != len(ids)
            or any(count not in (0, len(ring)) for count, ring in zip(counts, polygons))
            or any(not 0 <= index < len(coordinates) for index in ids)):
        raise ValueError(f"Invalid authored face-corner UV assignments in {name}.")
    return coordinates, tuple(_rows(counts, ids))


def _authored_uv_row(coordinate, charts, source_ids):
    face, u, v = coordinate
    row = {}
    for vertex, weight in _polygon_coordinate_row(charts[face], u, v):
        index = source_ids[face][vertex]
        row[index] = row.get(index, 0.) + weight
    return row


def _same_uv_row(first, second):
    return all(abs(first.get(index, 0.) - second.get(index, 0.)) <= 2e-12
               for index in first.keys() | second.keys())


def _alternate_quad_layouts(polygons):
    first, second = [], []
    for polygon in polygons:
        if len(polygon) == 3:
            first.append((polygon,))
            second.append((polygon,))
        else:
            a, b, c, d = polygon
            first.append(((a, b, c), (a, c, d)))
            second.append(((a, b, d), (b, c, d)))
    return ({face: _chart_triangles(ring, triangles)
             for face, (ring, triangles) in enumerate(zip(polygons, layout))}
            for layout in (first, second))


def _verify_uv_aliases(samples, first_layout, second_layout, source_ids, name):
    for aliases in samples:
        if len(aliases) < 2:
            continue
        first = [_authored_uv_row(item, first_layout, source_ids) for item in aliases]
        second = [_authored_uv_row(item, second_layout, source_ids) for item in aliases]
        different_owners = any(item[0] != aliases[0][0] for item in aliases)
        if (any(not _same_uv_row(first[0], row) for row in first[1:])
                or any(not _same_uv_row(second[0], row) for row in second[1:])
                or (different_owners and not _same_uv_row(first[0], second[0]))):
            raise ValueError(f"An output UV in {name} aliases different authored face-corner samples.")


def capture_authored_transition_mapping(source, result, plan):
    """Store transition chart samples with stable output UV IDs for either native diagonal."""
    from maya_retopology_authored_transition_attrs import capture_authored_corner_mapping
    from maya_retopology_mixed_feature_flow import _rows

    source_polygons = tuple(_rows(*source.getVertices()))
    result_polygons = tuple(_rows(*result.getVertices()))
    if (source.numVertices != plan.source_vertices or source_polygons != plan.source_faces
            or result.numVertices != plan.source_vertices + len(plan.added_vertices)
            or result_polygons != plan.polygons):
        raise ValueError("The meshes do not match the authored transition plan.")
    names = source.getUVSetNames()
    if set(names) != set(result.getUVSetNames()):
        raise ValueError("The authored transition changed the available UV sets.")
    first_layout, second_layout = _alternate_quad_layouts(source_polygons)
    uv_sets = {}
    for name in names:
        _, original_ids = _authored_uv_layout(source, name, source_polygons)
        result_uvs, target_ids = _authored_uv_layout(result, name, result_polygons)
        source_ids = tuple(dict(zip(polygon, ids)) for polygon, ids in zip(source_polygons, original_ids))
        samples = [set() for _ in result_uvs]
        for owner, charts, target in zip(plan.owners, plan.corner_charts, target_ids, strict=True):
            if bool(original_ids[owner]) != bool(target):
                raise ValueError(f"The authored transition changed UV face coverage in {name}.")
            if target:
                for (u, v), index in zip(charts, target, strict=True):
                    samples[index].add((owner, u, v))
        samples = tuple(tuple(sorted(aliases)) for aliases in samples)
        _verify_uv_aliases(samples, first_layout, second_layout, source_ids, name)
        uv_sets[name] = {"samples": samples, "unmappedFaces": [i for i, ids in enumerate(original_ids) if not ids]}
    transition = {"version": 1, "sourceVertexCount": plan.source_vertices,
                  "sourceRings": source_polygons, "addedVertices": plan.added_vertices,
                  "uvSets": uv_sets}
    corner_attributes = capture_authored_corner_mapping(source, plan)
    if corner_attributes is not None:
        transition["cornerAttributes"] = corner_attributes
    return {"authoredTransition": transition}


def _authored_transition_frame(mesh, source, points, mapping):
    from maya_retopology_mixed_feature_flow import _rows
    from maya_retopology_quad_recovery import _native_faces

    if mapping["version"] != 1:
        raise ValueError("Unsupported indexed authored transition version.")
    polygons = tuple(_rows(*source.getVertices()))
    if (len(points) != mapping["sourceVertexCount"]
            or polygons != tuple(map(tuple, mapping["sourceRings"]))):
        raise ValueError("The indexed source topology for the authored transition changed.")
    native_faces = _native_faces(source)
    charts = {face: _chart_triangles(ring, native) for face, (ring, native) in
              enumerate(zip(polygons, native_faces, strict=True))}
    positions = list(points)
    positions.extend(_evaluate_polygon_coordinate(points, charts[face], *coordinate)
                     for face, coordinate in mapping["addedVertices"])

    uv_sets = {}
    if set(source.getUVSetNames()) != set(mapping["uvSets"]):
        raise ValueError("The indexed source UV sets for the authored transition changed.")
    for name, saved in mapping["uvSets"].items():
        source_uvs, original_ids = _authored_uv_layout(source, name, polygons)
        if [i for i, ids in enumerate(original_ids) if not ids] != list(saved["unmappedFaces"]):
            raise ValueError(f"The indexed source UV face coverage changed in {name}.")
        target = list(zip(*mesh.getUVs(name), strict=True))
        if len(target) != len(saved["samples"]):
            raise ValueError(f"The indexed output UV table changed in {name}.")
        source_ids = tuple(dict(zip(polygon, ids)) for polygon, ids in zip(polygons, original_ids))
        for index, aliases in enumerate(saved["samples"]):
            if not aliases:
                continue
            row = _authored_uv_row(aliases[0], charts, source_ids)
            if any(not _same_uv_row(row, _authored_uv_row(item, charts, source_ids)) for item in aliases[1:]):
                raise ValueError(f"The indexed source UV aliases changed in {name}.")
            target[index] = _weighted(source_uvs, row.items(), 2)
        if target:
            uv_sets[name] = tuple(zip(*target))
    return positions, uv_sets, polygons, charts


def _normal_faces(certificate, normal_data):
    sizes, indices, _, locked = normal_data
    if not locked:
        return ()
    if sizes != (3,) * len(certificate.source_faces):
        raise ValueError("Authored normals do not match the original triangle corners.")
    return tuple((face, owner, tuple((vertex, weights) for vertex, (_, weights) in zip(vertices, corners)))
                 for face, (vertices, (owner, corners)) in enumerate(zip(certificate.result_faces,
                                                                        certificate.face_weights))
                 if locked.intersection(indices[3 * owner:3 * owner + 3]))


def _normal_entries(rows, normal_data, matrix=None):
    from maya.api import OpenMaya as om
    from maya_retopology_sector_validation import weighted_locked_normal

    _, indices, vectors, locked = normal_data
    for face, owner, corners in rows:
        source_ids = indices[3 * owner:3 * owner + 3]
        for vertex, weights in corners:
            # Exactly opposed authored endpoints can cancel inside a source
            # triangle. Holding the same zero sample preserves that field.
            normal = weighted_locked_normal(vectors, source_ids, weights, locked, allow_zero=True)
            if normal is not None:
                if matrix is not None and any(normal):
                    normal = tuple(om.MVector(*normal).transformAsNormal(matrix).normal())
                yield face, vertex, normal


def _normal_basis(source, result):
    source_matrix = source.getPath().inclusiveMatrix()
    result_path = result.getPath()
    if source_matrix != result_path.inclusiveMatrix():
        return source_matrix * result_path.inclusiveMatrixInverse()
    return None


def copy_refinement_normals(source, result, certificate, checkpoint=None):
    from maya_retopology_sector_validation import read_locked_normals, set_locked_normals

    data = read_locked_normals(source)
    rows = _normal_faces(certificate, data)
    if rows:
        if checkpoint:
            checkpoint("Preserving authored face-corner normals…")
        set_locked_normals(result, _normal_entries(rows, data, _normal_basis(source, result)), preserve_smoothing=True)


def verify_refinement_normals(source, result, certificate, checkpoint=None):
    from maya_retopology_sector_validation import read_locked_normals

    data = read_locked_normals(source)
    rows = _normal_faces(certificate, data)
    metrics = {"source_locked_corners": sum(index in data[3] for index in data[1]),
               "verified_derived_locked_corners": 0, "zero_locked_normal_samples": 0,
               "max_locked_normal_chord_error": 0.}
    if not rows:
        return metrics
    if checkpoint:
        checkpoint("Checking authored face-corner normals…")
    sizes, indices, vectors, locked = read_locked_normals(result)
    if sizes != (4,) * len(certificate.result_faces):
        return None
    for face, vertex, normal in _normal_entries(rows, data, _normal_basis(source, result)):
        corner = certificate.result_faces[face].index(vertex)
        index = indices[4 * face + corner]
        if index not in locked:
            return None
        error = dist(normal, vectors[index])
        if not error <= 2e-6:
            return None
        metrics["verified_derived_locked_corners"] += 1
        metrics["zero_locked_normal_samples"] += not any(normal)
        metrics["max_locked_normal_chord_error"] = max(metrics["max_locked_normal_chord_error"], error)
    return metrics


def capture_rows(source, result, certificate):
    from maya_guided_quadrangulation import _uv_face_ids
    from maya_retopology_sector_validation import read_locked_normals

    rows = [((v, 1.),) for v in range(source.numVertices)]
    rows.extend(certificate.vertex_sources[v] for v in range(source.numVertices, result.numVertices))
    uv_sets = {}
    for name in source.getUVSetNames():
        source_faces = list(_uv_face_ids(source, name))
        samples = [None] * result.numUVs(name)
        for target, (_, corners) in zip(_uv_face_ids(result, name), certificate.face_weights):
            for index, (face, weights) in zip(target, corners):
                row = tuple((v, w) for v, w in zip(source_faces[face], weights) if w)
                if samples[index] is None:
                    samples[index] = row
        if any(row is None for row in samples):
            raise ValueError("A generated UV has no source face-corner correspondence.")
        uv_sets[name] = samples
    return {"vertices": rows, "uvs": uv_sets, "normalFaces": _normal_faces(certificate, read_locked_normals(source))}


def apply_indexed_frame(mesh, source, mapping):
    from maya.api import OpenMaya as om

    original = [(p.x, p.y, p.z) for p in source.getPoints()]
    if "authoredTransition" in mapping:
        transition = mapping["authoredTransition"]
        positions, uv_sets, polygons, charts = _authored_transition_frame(mesh, source, original, transition)
        mesh.setPoints([om.MPoint(*point) for point in positions])
        for name, (u, v) in uv_sets.items():
            mesh.setUVs(u, v, name)
        if "cornerAttributes" in transition:
            from maya_retopology_authored_transition_attrs import apply_authored_corner_frame

            apply_authored_corner_frame(mesh, source, transition["cornerAttributes"], polygons, charts)
        return
    if "polygonVertices" in mapping:
        from maya_retopology_mixed_feature_flow import _rows
        from maya_retopology_quad_recovery import _native_faces

        polygons = tuple(_rows(*source.getVertices()))
        positions = evaluate_polygon_coordinates(original, polygons, _native_faces(source), mapping)
    else:
        positions = [_weighted(original, row, 3) for row in mapping["vertices"]]
    mesh.setPoints([om.MPoint(*point) for point in positions])
    for name, samples in mapping["uvs"].items():
        if samples:
            coords = list(zip(*source.getUVs(name)))
            u, v = zip(*(_weighted(coords, row, 2) for row in samples))
            mesh.setUVs(u, v, name)
    if mapping.get("normalFaces"):
        from maya_retopology_sector_validation import read_locked_normals, set_locked_normals

        data = read_locked_normals(source)
        set_locked_normals(mesh, _normal_entries(mapping["normalFaces"], data), preserve_smoothing=True)


def attach_indexed_surface(source, result, certificate):
    """Attach a single persistent DG node. The caller owns the disposable result."""
    return attach_indexed_mapping(source, result, capture_rows(source, result, certificate))


def attach_indexed_mapping(source, result, mapping):
    """Drive a disposable output with indexed vertex rows or source polygon coordinates."""
    from maya import cmds
    from maya.api import OpenMaya as om

    transform, shape = result.fullPathName().rsplit("|", 1)
    parent = om.MSelectionList().add(transform).getDependNode(0)
    template = om.MFnMesh().copy(result.object(), parent)
    base = om.MDagPath.getAPathTo(template).fullPathName()
    cmds.setAttr(base + ".intermediateObject", True)
    plugin = Path(__file__).with_name("aminateRetopologySurface.py")
    cmds.loadPlugin(str(plugin), quiet=True)
    node = cmds.createNode("aminateRetopologySurface", name=shape + "IndexedSurface")
    try:
        cmds.setAttr(node + ".indexedSamples", json.dumps(mapping, separators=(",", ":")), type="string")
        cmds.connectAttr(base + ".outMesh", node + ".templateMesh")
        cmds.connectAttr(source.fullPathName() + ".outMesh", node + ".sourceMesh")
        cmds.connectAttr(node + ".outputMesh", result.fullPathName() + ".inMesh")
        path = source.getPath()
        path.pop()
        cmds.connectAttr(f"{path.fullPathName()}.worldMatrix[{path.instanceNumber()}]",
                         transform + ".offsetParentMatrix")
        return node
    except Exception:
        cmds.delete(node)
        raise
