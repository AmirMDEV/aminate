"""Build a disposable Maya copy of a whole-mesh indexed strip candidate."""

from dataclasses import dataclass, replace
from math import dist, isfinite

from aminate_bend_mesh import _edge
from maya_retopology_global_flow import _face_edges, audit_global_rows, connected_sheets
from maya_retopology_indexed_strips import mismatched_native_quad_ids, plan_indexed_quad_strips


@dataclass(frozen=True)
class _Layout:
    polygons: tuple
    native_triangles_by_quad: tuple
    native_owners: tuple
    uv_sets: tuple
    loops: tuple
    sheets: tuple
    removed_diagonals: tuple
    distorted_quads: int


def _layout(points, triangles, materials, uv_sets, smoothing, creases, excluded, checkpoint):
    polygons, native_triangles, owners, loops, sheets, removed = [], [], [], [], [], []
    all_uv_rows = [list() for _ in uv_sets]
    used_vertices = set()
    distorted_quads = 0
    for sheet in connected_sheets(triangles):
        vertices = tuple(sorted({v for f in sheet for v in triangles[f]}))
        if used_vertices.intersection(vertices):
            raise ValueError("Two indexed strips share a vertex outside a manifold edge connection.")
        used_vertices.update(vertices)
        local = {v: i for i, v in enumerate(vertices)}
        local_faces = tuple(tuple(local[v] for v in triangles[f]) for f in sheet)
        edges = {edge for f in sheet for edge in _face_edges(triangles[f])}

        def edge_ids(edge):
            return _edge(*(local[v] for v in edge))

        try:
            strip = plan_indexed_quad_strips(
                (points[v] for v in vertices), local_faces,
                face_materials=(materials[f] for f in sheet),
                uv_corner_sets=tuple(tuple(layout[f] for f in sheet) for layout in uv_sets),
                hard_edges=(edge_ids(edge) for edge in edges if not smoothing[edge]),
                edge_creases=((edge_ids(edge), creases[edge]) for edge in edges if edge in creases),
                excluded_diagonals=(edge_ids(edge) for edge in edges & excluded), checkpoint=checkpoint,
            )
        except ValueError as error:
            raise ValueError(f"Source sheet {sheet[0]}: {error}") from error
        offset = len(polygons)
        sheets.append((sheet[0], tuple(range(offset, offset + len(strip.polygons)))))
        polygons.extend(tuple(vertices[v] for v in polygon) for polygon in strip.polygons)
        native_triangles.extend(tuple(tuple(vertices[v] for v in t) for t in pair)
                                for pair in strip.native_triangles_by_quad)
        owners.extend(tuple(sheet[i] for i in pair) for pair in strip.native_source_triangles_by_quad)
        loops.extend(tuple(vertices[v] for v in loop) for loop in strip.closed_loops)
        removed.extend(_edge(*(vertices[v] for v in edge)) for edge in strip.removed_diagonals)
        distorted_quads += strip.distorted_quad_count
        for target, rows in zip(all_uv_rows, strip.face_uv_sets, strict=True):
            target.extend(rows)
    if used_vertices != set(range(len(points))):
        raise ValueError("Indexed strip output cannot preserve loose source vertices.")
    return _Layout(tuple(polygons), tuple(native_triangles), tuple(owners),
                   tuple(tuple(rows) for rows in all_uv_rows), tuple(loops), tuple(sheets), tuple(removed),
                   distorted_quads)


def _rotate_layout(plan, rotations):
    polygons = []
    for face, rotated in zip(plan.polygons, rotations, strict=True):
        if rotated is None:
            rotated = face
        if not any(rotated == face[i:] + face[:i] for i in range(4)):
            raise ValueError("A native strip rotation reversed or changed the original face corners.")
        polygons.append(rotated)
    return replace(plan, polygons=tuple(polygons),
                   uv_sets=tuple(tuple(tuple(row[face.index(v)] for v in rotated) if row else ()
                                       for row, face, rotated in zip(rows, plan.polygons, polygons, strict=True))
                                 for rows in plan.uv_sets))


def _build_mesh(om, cmds, guided, source, output, points, plan, uv_names, coordinates):
    selection = om.MSelectionList()
    selection.add(output)
    node = om.MFnMesh().create([om.MPoint(*p) for p in points], [4] * len(plan.polygons),
                              [v for face in plan.polygons for v in face], parent=selection.getDependNode(0))
    result = om.MFnMesh(om.MDagPath.getAPathTo(node))
    if uv_names and "map1" not in uv_names:
        cmds.polyUVSet(result.fullPathName(), rename=True, uvSet="map1", newUVSet=uv_names[0])
    for name, coords, rows in zip(uv_names, coordinates, plan.uv_sets, strict=True):
        if name not in result.getUVSetNames():
            result.createUVSet(name)
        if coords[0]:
            result.setUVs(*coords, name)
        if any(rows):
            result.assignUVs([len(row) for row in rows], [value for row in rows for value in row], name)
    if uv_names:
        result.setCurrentUVSetName(source.currentUVSetName())
    guided._copy_face_materials(source, result, (pair[0] for pair in plan.native_owners))
    guided._copy_texture_uv_links(source, result.fullPathName())
    cmds.xform(output, worldSpace=True, matrix=list(source.getPath().inclusiveMatrix()))
    return result


def _set_edges(result, smoothing, creases, vertex_creases):
    ids, edge_smoothness, crease_ids, crease_values = [], [], [], []
    for i in range(result.numEdges):
        edge = _edge(*result.getEdgeVertices(i))
        if edge not in smoothing:
            raise ValueError("Maya introduced an edge outside the original native indexed sheet.")
        ids.append(i)
        edge_smoothness.append(smoothing[edge])
        if edge in creases:
            crease_ids.append(i)
            crease_values.append(creases[edge])
    result.setEdgeSmoothings(ids, edge_smoothness)
    result.cleanupEdgeSmoothing()
    if crease_ids:
        result.setCreaseEdges(crease_ids, crease_values)
    if vertex_creases:
        result.setCreaseVertices(list(vertex_creases), list(vertex_creases.values()))
    result.syncObject()


def _vertex_creases(mesh):
    try:
        ids, values = mesh.getCreaseVertices()
    except RuntimeError:
        return {}
    return dict(zip(ids, values, strict=True))


_NATIVE_CORNER_WEIGHTS = ((1, 0, 0), (0, 1, 0), (0, 0, 1))


def _readback_native_registration(plan, source_triangles, evaluated):
    """Bind already matched strip triangles in Maya's raw readback order."""
    readback_owners, readback_corners, registration = [], [], []
    for observed, planned, owners in zip(evaluated, plan.native_triangles_by_quad, plan.native_owners, strict=True):
        by_triangle = {frozenset(triangle): owner for triangle, owner in zip(planned, owners, strict=True)}
        ordered_owners = tuple(by_triangle[frozenset(triangle)] for triangle in observed)
        ordered_corners = tuple(tuple(source_triangles[owner].index(v) for v in triangle)
                                for triangle, owner in zip(observed, ordered_owners, strict=True))
        readback_owners.append(ordered_owners)
        readback_corners.append(ordered_corners)
        registration.append(tuple(tuple((owner, _NATIVE_CORNER_WEIGHTS[corner]) for corner in corners)
                                  for owner, corners in zip(ordered_owners, ordered_corners, strict=True)))
    return tuple(readback_owners), tuple(readback_corners), tuple(registration)


def recover_indexed_strips(source, name, *, dimensions=None, live=False, checkpoint=None, diagnostics=None,
                           uv_tolerance=.001, shape_tolerances=None, allow_binary_split=False):
    """Return a verified static (mesh, quality), or decline without scene edits.

    Every indexed sheet must yield a full strip and tip. Default Maya
    triangulation has to match during readback. The opt-in fixed native split
    has Maya Binary persistence evidence only.
    """
    def reject(reason):
        if diagnostics is not None:
            diagnostics["reason"] = reason
        return None

    if live:
        return reject("Indexed strips currently require a static mesh.")
    from maya import cmds
    from maya.api import OpenMaya as om
    import maya_guided_quadrangulation as guided
    from maya_retopology_chart_lattice import _lattice_shape_report, _shape_limit_failure
    from maya_retopology_global import GlobalFlowUnavailable, _check_geometry, _check_paint
    from maya_retopology_global_transfer import GlobalSurfaceCorrespondence, GlobalTransferRejected, verify_global_paint
    from maya_retopology_materials import face_materials
    from maya_retopology_quad_recovery import _edge_attributes, _native_faces, _native_pair_orders
    from maya_retopology_refinement_validation import _feature_loop_edges
    from maya_retopology_sector_validation import read_locked_normals
    from maya_retopology_uv_validation import texture_dimensions

    selection = om.MGlobal.getActiveSelectionList()
    output = None
    try:
        if set(source.getVertices()[0]) != {3}:
            return reject("Indexed strips require a whole triangulated mesh.")
        if source.getColorSetNames() or read_locked_normals(source)[-1]:
            return reject("Indexed strips cannot carry authored color sets or locked corner normals.")
        dimensions = dimensions or texture_dimensions(source, checkpoint=checkpoint)
        if dimensions.issues:
            return reject("Indexed strips require verifiable texture bindings.")
        native = _native_faces(source)
        if len(native) != source.numPolygons or any(len(row) != 1 for row in native):
            return reject("Each indexed source face must have one evaluated Maya triangle.")
        triangles = tuple(row[0] for row in native)
        point_rows = tuple(tuple(p)[:3] for p in source.getPoints(om.MSpace.kObject))
        original_faces = tuple(tuple(source.getPolygonVertices(i)) for i in range(len(triangles)))
        corner_order = tuple(tuple(face.index(v) for v in tri)
                             for face, tri in zip(original_faces, triangles, strict=True))
        uv_names = tuple(source.getUVSetNames())
        uv_sets, coordinates = [], []
        for uv in uv_names:
            rows = tuple(guided._uv_face_ids(source, uv))
            coords = tuple(tuple(axis) for axis in source.getUVs(uv))
            if (len(rows) != len(triangles) or any(len(row) not in (0, 3) for row in rows)
                    or any(not 0 <= i < len(coords[0]) for row in rows for i in row)
                    or any(not isfinite(v) for axis in coords for v in axis)):
                return reject("An original UV set has incomplete or invalid indexed corners.")
            uv_sets.append(tuple(tuple(row[i] for i in order) if row else ()
                                 for row, order in zip(rows, corner_order, strict=True)))
            coordinates.append(coords)
        materials = face_materials(source, checkpoint=checkpoint)
        smooth, creases = _edge_attributes(source)
        vertex_creases = _vertex_creases(source)
        excluded = set()
        for attempt in range(3):
            plan = _layout(point_rows, triangles, materials, uv_sets, smooth, creases, excluded, checkpoint)
            if not allow_binary_split:
                # The data-mesh probe can select a different cyclic starting corner.
                # Actual DAG output is still authoritative for every candidate.
                probe = [(i, i, face, pair)
                         for i, (face, pair) in enumerate(zip(plan.polygons, plan.native_triangles_by_quad, strict=True))]
                rotations = {i: tuple(face) for i, _, face in _native_pair_orders(point_rows, probe)}
                plan = _rotate_layout(plan, (rotations.get(i) for i in range(len(plan.polygons))))
            if checkpoint:
                checkpoint("Building and checking the indexed strip candidate in Maya…")
            output = cmds.createNode("transform", name=name)
            result = _build_mesh(om, cmds, guided, source, output, point_rows, plan, uv_names, coordinates)
            _set_edges(result, smooth, creases, vertex_creases)
            if allow_binary_split:
                cmds.setAttr(result.fullPathName() + ".quadSplit", 1)
                result.setPoints(result.getPoints(om.MSpace.kObject), om.MSpace.kObject)
                cmds.dgdirty(result.fullPathName())
            actual = _native_faces(result)
            misses = mismatched_native_quad_ids(plan, actual)
            if not misses:
                break
            if allow_binary_split:
                return reject("Maya did not evaluate the requested fixed native strip diagonals.")
            excluded.update(plan.removed_diagonals[i] for i in misses)
            if diagnostics is not None:
                diagnostics["indexed_strip_rejected_native_pairs"] = len(excluded)
            cmds.delete(output)
            output = None
        else:
            return reject("Default Maya triangulation changed the indexed strip diagonals.")
        if (tuple(tuple(result.getPolygonVertices(i)) for i in range(result.numPolygons)) != plan.polygons
                or any(guided._mesh_issues(result.fullPathName()).values())
                or tuple(tuple(p)[:3] for p in result.getPoints(om.MSpace.kObject)) != point_rows):
            return reject("The evaluated strip changed the indexed positions, winding or manifold layout.")
        after_smooth, after_creases = _edge_attributes(result)
        removed = set(plan.removed_diagonals)
        expected_smooth = {edge: value for edge, value in smooth.items() if edge not in removed}
        if after_smooth != expected_smooth or after_creases != creases or _vertex_creases(result) != vertex_creases:
            return reject("The evaluated strip changed original smoothing or creases.")
        if face_materials(result, checkpoint=checkpoint) != [materials[f] for f, _ in plan.native_owners]:
            return reject("The evaluated strip changed original shading groups.")
        if (set(result.getUVSetNames()) != set(uv_names)
                or uv_names and source.currentUVSetName() != result.currentUVSetName()):
            return reject("The evaluated strip changed the original UV sets.")
        for uv, expected_ids, expected_values in zip(uv_names, plan.uv_sets, coordinates, strict=True):
            if (tuple(guided._uv_face_ids(result, uv)) != expected_ids
                    or tuple(tuple(axis) for axis in result.getUVs(uv)) != expected_values):
                return reject("The evaluated strip changed original indexed UV corners.")
        scopes = tuple(frozenset(pair) for pair in plan.native_owners)
        mapping = GlobalSurfaceCorrespondence(source, result, scopes, checkpoint)
        world_source = tuple(tuple(p)[:3] for p in source.getPoints(om.MSpace.kWorld))
        world_output = tuple(tuple(p)[:3] for p in result.getPoints(om.MSpace.kWorld))
        deviation = max(dist(a, b) for a, b in zip(world_source, world_output, strict=True))
        quality = audit_global_rows(world_output, plan.polygons, checkpoint=checkpoint)
        quality.update(global_opening_contours_verified=True, global_opening_issues=[])
        distances = mapping.measure_geometry()
        _check_geometry(quality, distances, world_source, shape_tolerances)
        span = distances["source_diagonal_world"]
        if not isfinite(deviation) or deviation > max(span * 1e-12, 1e-12):
            return reject("The evaluated strip did not preserve original world-space corner positions.")
        distances = _lattice_shape_report(distances, span, deviation)
        if reason := _shape_limit_failure(distances, shape_tolerances, diagnostics):
            return reject(reason)
        contact = mapping.measure_contacts(tolerance=span * .0001, max_work=8_000_000, seconds=35.)
        if contact["status"] != "ok":
            return reject("The common contact check could not verify the exact indexed strip.")
        readback_owners, readback_corners, registration = _readback_native_registration(plan, triangles, actual)
        paint = verify_global_paint(source, result, dimensions, mapping, uv_tolerance,
                                    exact_native_corner_sources=registration)
        _check_paint(paint, uv_tolerance)
        rows = ([audit_global_rows(world_output, [plan.polygons[i] for i in faces], checkpoint=checkpoint)
                 for _, faces in plan.sheets] if len(plan.sheets) > 1 else [dict(quality)])
        if any(row["global_row_area_fraction"] < .5 or row["global_two_direction_row_area_fraction"] < .10
               for row in rows):
            return reject("Too little of an original indexed sheet supports continuous quad rows.")
        edge_loops = _feature_loop_edges(result, plan.loops)
        if len(edge_loops) != len(plan.loops):
            return reject("Maya could not resolve all planned indexed support loops as real edges.")
        quality.update(paint, global_surface=distances, global_contact=contact,
                       indexed_strip_method="exact_native_indexed_strips",
                       indexed_strip_file_mode="maya_binary" if allow_binary_split else "default_maya_split",
                       indexed_strip_sheet_rows=rows, indexed_strip_native_source_triangles=readback_owners,
                       indexed_strip_native_source_corners=readback_corners,
                       indexed_strip_distorted_quads=plan.distorted_quads,
                       feature_flow_loop_count=len(plan.loops), feature_flow_edge_loops=edge_loops)
        output = None
        return result, quality
    except (guided.RetopologyCancelled, guided._AutoTimeLimit):
        raise
    except (guided._RebuildRejected, GlobalFlowUnavailable, GlobalTransferRejected, RuntimeError, ValueError) as error:
        return reject(str(error))
    finally:
        if output and cmds.objExists(output):
            cmds.delete(output)
        om.MGlobal.setActiveSelectionList(selection)
