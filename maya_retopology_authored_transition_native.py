"""Build and verify sparse authored transitions in baked and pose-following Maya meshes."""

from collections import Counter, defaultdict
from math import dist, hypot, isfinite
from types import SimpleNamespace

from maya_retopology_authored_transition import (evaluate_authored_transitions, measure_authored_shape,
                                                plan_authored_transitions, verify_native_transition)
from maya_retopology_chart_lattice import _shape_limit_failure


def _locked_hard_edges(faces, hard_edges, normal_data):
    """Allow exact bisection only when both source sides have both endpoint normals."""
    from maya_retopology_global_transfer import _edge_uses

    counts, indices, vectors, locked = normal_data
    if not hard_edges or not locked:
        return set()
    if tuple(map(len, faces)) != counts or len(indices) != sum(counts):
        raise ValueError("The original hard-edge normals do not match native face corners.")
    valid = {index for index in locked if 0 <= index < len(vectors) and all(map(isfinite, vectors[index]))}
    assigned = []
    offset = 0
    for face in faces:
        row = indices[offset:offset + len(face)]
        assigned.append({vertex for vertex, index in zip(face, row) if index in valid})
        offset += len(face)
    uses = _edge_uses(faces)
    return {edge for edge in hard_edges if len(uses[edge]) == 2
            and all(a in assigned[face] and b in assigned[face] for face, a, b in uses[edge])}


def _inherited_edge_smoothing(plan, smoothing):
    """Test oriented source-side incidence and map each split edge to its two halves."""
    from maya_retopology_global_transfer import _edge_uses

    before, after = _edge_uses(plan.source_faces), _edge_uses(plan.polygons)
    inherited = dict(smoothing)
    for index, edge in enumerate(plan.split_edges, plan.source_vertices):
        a, b = edge
        if edge in after:
            raise ValueError(f"The transition retains unsplit edge {edge} beside its two child edges.")
        smooth = inherited.pop(edge)
        for left, right in ((a, index), (b, index)):
            half = tuple(sorted((left, right)))
            expected = Counter((owner, left, index) if origin == left else (owner, index, left)
                               for owner, origin, _ in before[edge])
            observed = Counter((plan.owners[face], start, end) for face, start, end in after[half])
            if expected != observed or not expected:
                raise ValueError(f"A child of source edge {edge} changed its original side or winding.")
            inherited[half] = smooth
    return inherited


def plan_maya_authored_transition(source):
    """Capture source rings and allow supported hard edges to retain both locked sides."""
    from maya.api import OpenMaya as om
    from maya_retopology_quad_recovery import _edge_attributes
    from maya_retopology_sector_validation import read_locked_normals

    faces = [tuple(source.getPolygonVertices(i)) for i in range(source.numPolygons)]
    world = [tuple(point)[:3] for point in source.getPoints(om.MSpace.kWorld)]
    smoothing, creases = _edge_attributes(source)
    hard = {edge for edge, smooth in smoothing.items() if not smooth}
    safe = _locked_hard_edges(faces, hard, read_locked_normals(source)) if hard else set()
    protected = (hard - safe) | creases.keys()
    return plan_authored_transitions(world, faces, protected_edges=protected), smoothing, creases, protected


def verify_authored_transition_frame(source, result, plan, dimensions, checkpoint=None, diagnostics=None, uv_tolerance=.001):
    """Compare the evaluated result with exact current source material coordinates."""
    from maya.api import OpenMaya as om
    from maya_guided_quadrangulation import _uv_face_ids
    from maya_retopology_authored_transition_attrs import verify_authored_corner_attributes
    from maya_retopology_chart_lattice import _readback_uvs
    from maya_retopology_materials import face_materials
    from maya_retopology_quad_recovery import _edge_attributes, _native_faces
    from maya_retopology_sector_validation import read_locked_normals
    from maya_retopology_uv_validation import _result_issues

    source.syncObject()
    result.syncObject()
    if (result.numPolygons != len(plan.polygons)
            or any(tuple(result.getPolygonVertices(i)) != face for i, face in enumerate(plan.polygons))):
        raise ValueError("The evaluated output no longer has the planned authored quad rings.")
    source_smooth, source_crease = _edge_attributes(source)
    hard_splits = {edge for edge in plan.split_edges if not source_smooth[edge]}
    if hard_splits and _locked_hard_edges(plan.source_faces, hard_splits, read_locked_normals(source)) != hard_splits:
        raise ValueError("An authored hard-edge transition lost locked normals on an original side.")
    inherited = _inherited_edge_smoothing(plan, source_smooth)
    observed_smooth, observed_crease = _edge_attributes(result)
    if observed_crease != source_crease or any(observed_smooth.get(edge) != smooth for edge, smooth in inherited.items()):
        raise ValueError("The evaluated transition changed an original crease or missed an inherited edge's hardness.")
    native = _native_faces(source)
    result_native = _native_faces(result)
    verify_native_transition(plan, native, result_native)
    world = [tuple(point)[:3] for point in source.getPoints(om.MSpace.kWorld)]
    expected, weights, _ = evaluate_authored_transitions(plan, world, native)
    observed = [tuple(point)[:3] for point in result.getPoints(om.MSpace.kWorld)]
    span = hypot(*(max(axis) - min(axis) for axis in zip(*world)))
    error = max(dist(a, b) for a, b in zip(observed, expected, strict=True))
    if not span or error > span * 1e-6:
        raise ValueError(f"The evaluated Maya corners depart from the certified surface by {error:g}.")
    rows = [(face, tuple((face, row) for row in corners)) for face, corners in zip(plan.owners, weights)]
    source_rows = [list(_uv_face_ids(source, uv)) for uv in source.getUVSetNames()]
    if any(len(rows) != len(plan.source_faces)
           or any(len(row) not in (0, len(face)) for row, face in zip(rows, plan.source_faces))
           for rows in source_rows):
        raise ValueError("An original UV set has partial source corner indexing.")
    uv_plan = SimpleNamespace(polygons=plan.polygons, corner_sources=rows)
    uv = _readback_uvs(source, result, uv_plan, source_rows, dimensions, checkpoint, uv_tolerance)
    if uv is None or _result_issues(result, dimensions, checkpoint):
        raise ValueError("The native result changed an original UV identity, texture binding or corner value.")
    source_materials = face_materials(source, checkpoint=checkpoint)
    expected_materials = [source_materials[face] for face in plan.owners]
    observed_materials = face_materials(result, checkpoint=checkpoint)
    if diagnostics is not None or observed_materials != expected_materials:
        disagreements = [(index, owner, expected_materials[index], observed_materials[index])
                         for index, owner in enumerate(plan.owners)
                         if expected_materials[index] != observed_materials[index]]
        if diagnostics is not None:
            groups, slots = result.getConnectedShaders(result.getPath().instanceNumber())
            native_groups = [om.MFnDependencyNode(group).name() for group in groups]
            native_slots = Counter(native_groups[slot] if 0 <= slot < len(native_groups) else None for slot in slots)
            diagnostics.update(source_groups=list(Counter(source_materials).items()),
                               expected_groups=list(Counter(expected_materials).items()),
                               result_groups=list(Counter(observed_materials).items()),
                               result_render_slots=list(native_slots.items()),
                               mismatched_faces=len(disagreements), witness=disagreements[:12])
        if disagreements:
            index, owner, expected_group, observed_group = disagreements[0]
            raise ValueError(f"The native result changed {len(disagreements)} original face shader assignments. "
                             f"Output face {index} from source face {owner} expected {expected_group!r}, "
                             f"but found {observed_group!r}.")
    attributes = verify_authored_corner_attributes(source, result, plan, weights, checkpoint)
    surface = measure_authored_shape(plan, world, observed, native, result_native, weights, span, checkpoint)
    if surface["certified_upper_distance_world"] > span * 1e-6:
        raise ValueError("An evaluated Maya face corner exceeds the exact source partition tolerance.")
    return dict(world_corner_error=error, native_partitions_verified=True,
                verified_split_hard_edges=len(hard_splits), verified_split_hard_edge_halves=2 * len(hard_splits),
                **attributes,
                global_surface=surface,
                verified_material_faces=result.numPolygons,
                uv_accuracy=dict(sets=uv, threshold_texels=uv_tolerance, continuous_maximum_certified=True))


def _component_shading_groups(mesh, labels):
    """Capture native group IDs behind a disposable result's exact per-face assignments."""
    from maya.api import OpenMaya as om

    if len(set(labels)) <= 1:
        return ()
    faces_by_group = defaultdict(list)
    for face, group in enumerate(labels):
        if group is not None:
            faces_by_group[group].append(face)
    geometry = mesh.object()
    geometry_node = om.MFnDependencyNode(geometry)
    object_groups = geometry_node.attribute("objectGroups")
    group_id_attribute = geometry_node.attribute("objectGroupId")
    groups = []
    for name, faces in faces_by_group.items():
        shading = om.MFnDependencyNode(om.MSelectionList().add(name).getDependNode(0))
        members = shading.findPlug("dagSetMembers", False)
        inputs = []
        for i in range(members.numConnectedElements()):
            membership = members.connectionByPhysicalIndex(i).source()
            if (membership.isNull or membership.node() != geometry or membership.attribute() != object_groups
                    or membership.array().parent().logicalIndex() != mesh.getPath().instanceNumber()):
                continue
            group_id = membership.child(group_id_attribute).source()
            if not group_id.isNull:
                inputs.append(group_id.name())
        if len(inputs) != 1:
            raise ValueError(f"The output material {name!r} has ambiguous component-group ownership.")
        groups.append((inputs[0], tuple(faces)))
    return tuple(groups)


def _restore_component_shading_on_mesh_input(result, driver, groups, created):
    """Persist shader face components in native geometry history across recompute and reopen."""
    from maya import cmds
    from maya.api import OpenMaya as om

    if not groups:
        return
    output = driver + ".outputMesh"
    for group_id, faces in groups:
        node = cmds.createNode("groupParts", name="AminateTransitionMaterialParts#", skipSelect=True)
        created.append(node)
        component = om.MFnSingleIndexedComponent()
        polygons = component.create(om.MFn.kMeshPolygonComponent)
        component.addElements(faces)
        components = om.MFnComponentListData()
        data = components.create()
        components.add(polygons)
        owner = om.MFnDependencyNode(om.MSelectionList().add(node).getDependNode(0))
        owner.findPlug("inputComponents", False).setMObject(data)
        cmds.connectAttr(group_id, node + ".groupId")
        cmds.connectAttr(output, node + ".inputGeometry")
        output = node + ".outputGeometry"
    cmds.connectAttr(output, result.fullPathName() + ".inMesh", force=True)


def build_authored_transition(source, name, *, dimensions, live=False, checkpoint=None, diagnostics=None,
                              uv_tolerance=.001, shape_tolerances=None):
    """Return a verified evaluated candidate and report, or decline and remove the candidate."""
    from maya import cmds
    from maya.api import OpenMaya as om
    import maya_guided_quadrangulation as guided
    from maya_retopology_authored_transition_attrs import copy_authored_corner_attributes
    from maya_retopology_materials import face_materials
    from maya_retopology_quad_recovery import _native_faces
    from maya_retopology_sector_validation import read_locked_normals

    def reject(reason):
        if diagnostics is not None:
            diagnostics["reason"] = reason
        return None

    output = None
    driver = None
    shader_parts = []
    selection = om.MGlobal.getActiveSelectionList()
    try:
        colour_sets = {name: source.numColors(name) for name in source.getColorSetNames()}
        locked = read_locked_normals(source)[-1]
        if diagnostics is not None:
            diagnostics.update(source_texture_issues=dimensions.issues, source_color_sets=colour_sets,
                               locked_normal_ids=len(locked))
        if dimensions.issues:
            return reject("Original texture dimensions or bindings are unverified. " +
                          "; ".join(f"{name}: {issue}" for name, issue in dimensions.issues.items()))
        if checkpoint:
            checkpoint("Finding the smallest transitions between isolated original triangles…")
        plan, smoothing, creases, _ = plan_maya_authored_transition(source)
        native_source = _native_faces(source)
        points = [tuple(point)[:3] for point in source.getPoints(om.MSpace.kObject)]
        if diagnostics is not None:
            diagnostics.update(edited_faces=plan.edited_faces, split_edges=len(plan.split_edges),
                               planned_quads=len(plan.polygons))
        new_object, weights, _ = evaluate_authored_transitions(plan, points, native_source)
        corner_sources = [(face, tuple((face, row) for row in rows)) for face, rows in zip(plan.owners, weights)]
        if checkpoint:
            checkpoint("Creating a disposable Maya mesh with original corner and shader ownership…")
        output = guided._make_weighted_copy(source, name, new_object, plan.polygons, corner_sources,
                                            corner_sources=True)
        cmds.xform(output, worldSpace=True, matrix=list(source.getPath().inclusiveMatrix()))
        result = guided._mesh(output)
        if (result.numPolygons != len(plan.polygons)
                or any(tuple(result.getPolygonVertices(i)) != face for i, face in enumerate(plan.polygons))
                or any(guided._mesh_issues(result.fullPathName()).values())):
            return reject("The evaluated Maya output does not match the all-quad transition rings.")

        crease_ids, crease_values = [], []
        inherited = _inherited_edge_smoothing(plan, smoothing)
        for i in range(result.numEdges):
            edge = tuple(sorted(result.getEdgeVertices(i)))
            result.setEdgeSmoothing(i, inherited.get(edge, True))
            if edge in creases:
                crease_ids.append(i)
                crease_values.append(creases[edge])
        result.cleanupEdgeSmoothing()
        if crease_ids:
            result.setCreaseEdges(crease_ids, crease_values)
        try:
            vertex_ids, vertex_values = source.getCreaseVertices()
        except RuntimeError:
            vertex_ids, vertex_values = (), ()
        if len(vertex_ids):
            result.setCreaseVertices(vertex_ids, vertex_values)
        result.syncObject()
        if len(vertex_ids):
            copied_ids, copied_values = result.getCreaseVertices()
            if dict(zip(copied_ids, copied_values)) != dict(zip(vertex_ids, vertex_values)):
                return reject("Maya changed an authored crease vertex.")
        copy_authored_corner_attributes(source, result, plan, weights, checkpoint)
        if checkpoint:
            checkpoint("Reading native Maya child triangles, weights, texture links and materials…")
        frame = verify_authored_transition_frame(source, result, plan, dimensions, checkpoint, uv_tolerance=uv_tolerance)
        if live:
            from maya_retopology_indexed_surface import attach_indexed_mapping, capture_authored_transition_mapping

            if checkpoint:
                checkpoint("Attaching the authored transition with both source diagonal and UV states verified…")
            mapping = capture_authored_transition_mapping(source, result, plan)
            component_shading = _component_shading_groups(result, face_materials(result))
            cmds.xform(output, objectSpace=True, matrix=list(om.MMatrix()))
            driver = attach_indexed_mapping(source, result, mapping)
            _restore_component_shading_on_mesh_input(result, driver, component_shading, shader_parts)
            result = guided._mesh(output)
            material_diagnostics = diagnostics.setdefault("live_neutral_materials", {}) if diagnostics is not None else None
            frame = verify_authored_transition_frame(source, result, plan, dimensions, checkpoint, material_diagnostics, uv_tolerance)
        if reason := _shape_limit_failure(frame["global_surface"], shape_tolerances, diagnostics):
            if diagnostics is not None:
                diagnostics["uv_accuracy"] = frame["uv_accuracy"]
            return reject(reason)
        quality = dict(method="sparse_authored_transitions", source_faces=len(plan.source_faces), output_quads=result.numPolygons,
                       edited_faces=plan.edited_faces, edited_face_count=len(plan.edited_faces),
                       preserved_quads=len(plan.source_faces) - len(plan.edited_faces),
                       original_split_edges=len(plan.split_edges), new_vertices=len(plan.added_vertices), **frame)
        if driver:
            quality.update(indexed_driver=driver, shader_group_parts=shader_parts,
                           deformation=dict(source=source.fullPathName(), nodes=[driver, *shader_parts],
                           deformer_types=["indexed authored transition surface"],
                           current_pose_max_vertex_error=frame["world_corner_error"]))
        output = driver = None
        shader_parts = []
        return result, quality
    except (guided.RetopologyCancelled, guided._AutoTimeLimit):
        raise
    except (guided._RebuildRejected, RuntimeError, ValueError) as error:
        return reject(str(error))
    finally:
        for node in reversed(shader_parts):
            if cmds.objExists(node):
                cmds.delete(node)
        if driver and cmds.objExists(driver):
            cmds.delete(driver)
        if output and cmds.objExists(output):
            cmds.delete(output)
        om.MGlobal.setActiveSelectionList(selection)
