"""Keep and retry a bounded region of a measured Maya retopology near miss."""

from collections import defaultdict
from hashlib import sha256
import json
from math import dist, inf, isfinite


REVIEW_ATTRIBUTE = "aminateRetopologyReview"
_VERSION = 1


class ReviewUnavailable(ValueError):
    """The retained state or requested local operation cannot be certified."""


def _fingerprint(value):
    return sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def _rms(measured):
    return max(row["rms_distance_world"] for row in measured["directions"].values())


def _limits_world(measured, tolerances):
    from maya_retopology_global import shape_limits_world

    return shape_limits_world(measured["source_diagonal_world"], tolerances)


def witness_tolerance(measured, tolerances):
    """Collect a margin around actual failed peak and RMS limits."""
    peak, rms = _limits_world(measured, tolerances)
    return min(peak if measured["max_sample_distance_world"] > peak else inf,
               2 * rms if _rms(measured) > rms else inf)


def plan_review_regions(polygons, witnesses, *, protected=(), max_fraction=.15, max_faces=192):
    """Freeze physical rims, cross-fan vertices and the exterior shading one-ring."""
    if not witnesses or len(witnesses) > max_faces:
        return None
    incidence, vertex_faces, vertices_by_vertex = defaultdict(list), defaultdict(set), defaultdict(set)
    for face, polygon in enumerate(polygons):
        for vertex in polygon:
            vertex_faces[vertex].add(face)
            vertices_by_vertex[vertex].update(polygon)
        for a, b in zip(polygon, polygon[1:] + polygon[:1]):
            incidence[min(a, b), max(a, b)].append((face, a, b))
    adjacent = defaultdict(set)
    fixed = set(protected)
    for edge, uses in incidence.items():
        if len(uses) == 2 and uses[0][1:] == uses[1][1:][::-1]:
            first, second = (row[0] for row in uses)
            adjacent[first].add(second)
            adjacent[second].add(first)
        else:
            fixed.update(edge)
    budget = min(max_faces, max(9, int(len(polygons) * max_fraction)), len(polygons) - 1)
    region = set(witnesses)
    # A vertex-sharing step includes corner normals evaluated through the same fan.
    for _ in range(2):
        expanded = region | {other for face in region for vertex in polygons[face] for other in vertex_faces[vertex]}
        if len(expanded) > budget:
            break
        region = expanded
    if len(region) > budget:
        return None
    inside = {vertex for vertex, faces in vertex_faces.items() if faces <= region}
    candidates = inside - fixed
    # A point shared only by topologically disconnected surface fans is immutable.
    for vertex in tuple(candidates):
        owned = vertex_faces[vertex]
        reached = {min(owned)}
        queue = list(reached)
        for face in queue:
            new = (adjacent[face] & owned) - reached
            reached.update(new)
            queue.extend(new)
        if reached != owned or not vertices_by_vertex[vertex] <= inside:
            candidates.remove(vertex)
    if not candidates or any(not any(vertex in candidates for vertex in polygons[face]) for face in witnesses):
        return None
    return dict(result_face_ids=sorted(region), movable_vertex_ids=sorted(candidates),
                violating_result_face_ids=sorted(witnesses),
                original_face_ids=sorted({face for peaks in witnesses.values() for face in peaks}))


def _uuid(node):
    from maya import cmds

    identities = cmds.ls(node, uuid=True) or []
    if len(identities) != 1:
        raise ReviewUnavailable("A review object no longer resolves to one Maya UUID.")
    return identities[0]


def _uuid_plug(plug):
    node, attribute = plug.split(".", 1)
    return _uuid(node), attribute


_ARNOLD_SHADING_ENGINE_DEFAULTS = {
    "aiOverride": ("aiOverride", True),
    **{f"{slot}{channel}": (slot, 0.0) for slot in ("aiSurfaceShader", "aiVolumeShader") for channel in "RGB"},
}


def _shader_graph(groups, *, implicit_extensions=None):
    """Fingerprint material upstream connections, readable scalar inputs and file assets."""
    from maya import cmds
    from pathlib import Path

    nodes = sorted(set(groups) - {None})
    checked = {}
    for node in nodes:
        identity = _uuid(node)
        if identity in checked:
            continue
        if len(checked) >= 128:
            raise ReviewUnavailable("The review material graph exceeded its verification budget.")
        incoming = cmds.listConnections(node, source=True, destination=False, plugs=True,
                                        connections=True, skipConversionNodes=False) or []
        # Ignore renderable set membership connections from geometry and Maya partitions.
        node_type = cmds.nodeType(node)
        renderer_defaults = _ARNOLD_SHADING_ENGINE_DEFAULTS if node_type == "shadingEngine" else {}
        if node_type == "shadingEngine":
            incoming = [plug for pair in zip(incoming[::2], incoming[1::2])
                        if (pair[0].rsplit(".", 1)[-1].lower().endswith("shader")
                            or pair[0].rsplit(".", 1)[-1] in renderer_defaults) for plug in pair]
        elif node_type == "mesh":
            # A UV chooser can traverse its mesh. Aminate provenance is checked separately.
            incoming = [plug for pair in zip(incoming[::2], incoming[1::2])
                        if not (pair[0].endswith(".aminateRetopologySource") and pair[1].endswith(".message"))
                        for plug in pair]
        destinations = {plug.rsplit(".", 1)[-1] for plug in incoming[::2]}
        connections = sorted((_uuid_plug(a), _uuid_plug(b)) for a, b in zip(incoming[::2], incoming[1::2]))
        nodes.extend(plug.split(".", 1)[0] for plug in incoming[1::2])
        values = {}
        for attribute in cmds.listAttr(node, read=True, write=True, scalar=True) or ():
            plug = f"{node}.{attribute}"
            if not cmds.objExists(plug):
                continue
            try:
                if cmds.getAttr(plug, type=True) in {"double", "float", "long", "short", "byte", "bool", "enum",
                                                   "doubleLinear", "doubleAngle", "string"}:
                    value = cmds.getAttr(plug)
                    default = renderer_defaults.get(attribute)
                    # Loading Arnold registers these plug defaults on existing shading engines.
                    if default is not None and value == default[1] and not {attribute, default[0]} & destinations:
                        if implicit_extensions is not None:
                            implicit_extensions.setdefault(identity, {})[attribute] = value
                        continue
                    values[attribute] = value
            except (ValueError, RuntimeError):
                continue
        if node_type == "file":
            from maya_retopology_uv_validation import _resolve_image

            asset = cmds.getAttr(node + ".fileTextureName")
            resolved = _resolve_image(asset)
            if not resolved or not Path(resolved).is_file():
                raise ReviewUnavailable("A source material file could not be fingerprinted for local retry.")
            with Path(resolved).open("rb") as image:
                digest = sha256()
                for chunk in iter(lambda: image.read(1 << 20), b""):
                    digest.update(chunk)
            values["review_file_sha256"] = digest.hexdigest()
        checked[identity] = (node_type, values, connections)
    return checked


def _skin_state(mesh):
    from maya import cmds
    from maya.api import OpenMaya as om, OpenMayaAnim as oma

    state = []
    for node in cmds.listHistory(mesh.fullPathName(), pruneDagObjects=True) or ():
        if cmds.nodeType(node) != "skinCluster":
            continue
        selection = om.MSelectionList().add(node)
        skin = oma.MFnSkinCluster(selection.getDependNode(0))
        component = om.MFnSingleIndexedComponent()
        vertices = component.create(om.MFn.kMeshVertComponent)
        component.setCompleteData(mesh.numVertices)
        # The cluster may feed an upstream deformer. Use its own indexed output.
        output = skin.getPathAtIndex(skin.indexForOutputConnection(0))
        weights, influence_count = skin.getWeights(output, vertices)
        blend_weights = skin.getBlendWeights(output, vertices)
        state.append((_uuid(node), [_uuid(path.fullPathName()) for path in skin.influenceObjects()],
                      len(weights), influence_count, tuple(weights), tuple(blend_weights)))
    return state


def _mesh_state(mesh, layout, *, faces=None, include_skin=False, shader_graph=False, checkpoint=None,
                recorded_hash=None):
    from maya.api import OpenMaya as om
    from maya_retopology_materials import face_materials
    from maya_retopology_mixed_feature_flow import _rows

    mesh.syncObject()
    faces = tuple(range(len(layout.polygons))) if faces is None else faces
    positions = mesh.getPoints(om.MSpace.kWorld)
    materials = face_materials(mesh, checkpoint=checkpoint)
    material_ids = {name: _uuid(name) for name in set(materials) if name is not None}
    uv_sets = {}
    for name in mesh.getUVSetNames():
        palette = tuple(zip(*mesh.getUVs(name), strict=True))
        counts, ids = mesh.getAssignedUVs(name)
        rows = tuple(_rows(counts, ids))
        if len(rows) != len(layout.polygons):
            raise ReviewUnavailable(f"The retained {name} UV set lacks complete face rows.")
        uv_sets[name] = rows, palette, sorted(om.MFnDependencyNode(node).uuid().asString()
                                             for node in mesh.getAssociatedUVSetTextures(name))
    native = defaultdict(list)
    for owner, tri in zip(layout.owners, layout.triangles):
        native[owner].append(tri)
    counts, ids = mesh.getNormalIds()
    normal_ids = tuple(_rows(counts, ids))
    normal_values = mesh.getNormals(om.MSpace.kObject)
    face_rows = []
    for face in faces:
        polygon = layout.polygons[face]
        normals = tuple((tuple(normal_values[index]), bool(mesh.isNormalLocked(index))) for index in normal_ids[face])
        face_rows.append((face, polygon, native[face], tuple(tuple(positions[v])[:3] for v in polygon),
                          normals, material_ids.get(materials[face]),
                          {name: [(index, palette[index]) for index in rows[face]]
                           for name, (rows, palette, _) in uv_sets.items()}))
    edges = []
    kept = {tuple(sorted((a, b))) for f in faces
            for a, b in zip(layout.polygons[f], layout.polygons[f][1:] + layout.polygons[f][:1])}
    kept_vertices = {vertex for edge in kept for vertex in edge}
    for edge in range(mesh.numEdges):
        pair = tuple(sorted(mesh.getEdgeVertices(edge)))
        if pair in kept:
            edges.append((pair, bool(mesh.isEdgeSmooth(edge))))
    try:
        crease_edges, crease_amounts = mesh.getCreaseEdges()
    except RuntimeError:
        crease_edges, crease_amounts = (), ()
    try:
        crease_vertices, crease_vertex_amounts = mesh.getCreaseVertices()
    except RuntimeError:
        crease_vertices, crease_vertex_amounts = (), ()
    crease = ([(edge, weight) for edge, weight in zip(crease_edges, crease_amounts)
               if tuple(sorted(mesh.getEdgeVertices(edge))) in kept],
              [(vertex, weight) for vertex, weight in zip(crease_vertices, crease_vertex_amounts)
               if vertex in kept_vertices])
    colors = {}
    for name in mesh.getColorSetNames():
        values = mesh.getFaceVertexColors(name)
        if len(values) != sum(map(len, layout.polygons)):
            raise ReviewUnavailable(f"The retained {name} color set lacks complete face rows.")
        cursor, rows = 0, {}
        selected = set(faces)
        for face, polygon in enumerate(layout.polygons):
            if face in selected:
                rows[face] = [tuple(values[index]) for index in range(cursor, cursor + len(polygon))]
            cursor += len(polygon)
        colors[name] = rows
    implicit = {} if recorded_hash is not None else None
    graph = _shader_graph(materials, implicit_extensions=implicit) if shader_graph else None
    payload = (face_rows, edges, crease, colors, mesh.currentUVSetName(),
               {name: links for name, (_, _, links) in uv_sets.items()}, mesh.displayColors,
               graph, _skin_state(mesh) if include_skin else None)
    current = _fingerprint(payload)
    if implicit and current != recorded_hash:
        # A review recorded before normalization may already include the same unconnected defaults.
        for identity, values in implicit.items():
            graph[identity][1].update(values)
        if _fingerprint(payload) == recorded_hash:
            return recorded_hash
    return current


def _state_attribute(mesh):
    return f"{mesh.fullPathName()}.{REVIEW_ATTRIBUTE}"


def has_review(mesh):
    from maya import cmds

    return cmds.objExists(_state_attribute(mesh))


def _write_state(mesh, state):
    from maya import cmds

    plug = _state_attribute(mesh)
    if not cmds.objExists(plug):
        cmds.addAttr(mesh.fullPathName(), longName=REVIEW_ATTRIBUTE, dataType="string", hidden=True)
    cmds.setAttr(plug, lock=False)
    cmds.setAttr(plug, json.dumps(state, separators=(",", ":"), allow_nan=False), type="string")
    cmds.setAttr(plug, lock=True)


def _read_state(mesh):
    from maya import cmds

    try:
        state = json.loads(cmds.getAttr(_state_attribute(mesh)))
        if state["version"] != _VERSION or state["result_uuid"] != _uuid(mesh.fullPathName()):
            raise ValueError("wrong review version or UUID")
        return state
    except (RuntimeError, TypeError, KeyError, ValueError) as error:
        raise ReviewUnavailable("The selected mesh lacks readable review state for this exact copy.") from error


def _driver_state(result, source, expected=None):
    from maya import cmds

    plug = cmds.connectionInfo(result.fullPathName() + ".inMesh", sourceFromDestination=True)
    if not plug and expected is None:
        return None, None
    if not plug or not plug.endswith(".outputMesh"):
        raise ReviewUnavailable("The retained review mesh no longer has its recorded indexed rig input.")
    node = plug.rsplit(".", 1)[0]
    if cmds.nodeType(node) != "aminateRetopologySurface" or (expected is not None and _uuid(node) != expected):
        raise ReviewUnavailable("The retained review mesh has a different deformer.")
    source_plug = cmds.connectionInfo(node + ".sourceMesh", sourceFromDestination=True)
    if not source_plug or _uuid(source_plug.rsplit(".", 1)[0]) != _uuid(source.fullPathName()):
        raise ReviewUnavailable("The retained indexed rig no longer reads the original source mesh.")
    result_parent = result.fullPathName().rsplit("|", 1)[0]
    source_parent = source.fullPathName().rsplit("|", 1)[0]
    matrix = cmds.connectionInfo(result_parent + ".offsetParentMatrix", sourceFromDestination=True)
    if not matrix or _uuid(matrix.split(".", 1)[0]) != _uuid(source_parent):
        raise ReviewUnavailable("The retained indexed rig no longer inherits the recorded source transform.")
    template_plug = cmds.connectionInfo(node + ".templateMesh", sourceFromDestination=True)
    template = template_plug.rsplit(".", 1)[0] if template_plug else None
    parents = cmds.listRelatives(template, parent=True, fullPath=True) if template else None
    if (not parents or _uuid(parents[0]) != _uuid(result_parent) or not cmds.getAttr(template + ".intermediateObject")):
        raise ReviewUnavailable("The retained indexed rig no longer has an independent output template.")
    raw = cmds.getAttr(node + ".indexedSamples")
    return node, raw


def _scopes_for_storage(scopes):
    indices = {}
    face_scopes = [indices.setdefault(tuple(sorted(scope)), len(indices)) for scope in scopes]
    return list(indices), face_scopes


def retain_review(source, result, mapping, region, reason, tolerances, quality, *, checkpoint=None):
    """Persist the actual generated candidate and its narrow repair scope on the DAG mesh."""
    if checkpoint:
        checkpoint("Recording the small review region and its unchanged exterior…")
    count = len(mapping.target.layout.polygons)
    selected = set(region["result_face_ids"])
    exterior = tuple(face for face in range(count) if face not in selected)
    index, by_face = _scopes_for_storage(mapping.source_face_scopes)
    driver, raw = _driver_state(result, source)
    source_hash = _mesh_state(source, mapping.source.layout, include_skin=bool(driver),
                              shader_graph=True, checkpoint=checkpoint)
    bake = quality.get("rebaked_paint", {})
    state = dict(version=_VERSION, result_uuid=_uuid(result.fullPathName()),
                 source_uuid=_uuid(source.fullPathName()), original_sha256=source_hash,
                 result_sha256=_mesh_state(result, mapping.target.layout, shader_graph=True, checkpoint=checkpoint),
                 exterior_sha256=_mesh_state(result, mapping.target.layout, faces=exterior, checkpoint=checkpoint),
                 scope_index=index, scopes_by_face=by_face, region=dict(region), reason=reason, limits=tolerances,
                 driver_uuid=_uuid(driver) if driver else None, driver_sha256=_fingerprint(raw),
                 rebake=bool(quality.get("global_flow_new_uvs")), flat_colour=quality.get("flat_colour"),
                 baked_atlas={key: bake[key] for key in ("texture", "uv_set", "resolution", "color_space")
                              if key in bake},
                 feature_loops={key: quality[key] for key in ("feature_flow_edge_loops", "feature_flow_loop_count")
                                if key in quality},
                 rows={key: quality[key] for key in ("global_row_area_fraction", "global_two_direction_row_area_fraction")},
                 source_openings=quality["global_source_openings"], retries=0,
                 measurements=_review_measurements(quality))
    if region.get("kind") in {"uv", "baked_paint"}:
        state["verified_surface"] = {key: quality["global_surface"][key] for key in (
            "method", "source_diagonal_world", "max_fraction_of_diagonal", "rms_fraction_of_diagonal",
            "max_sample_distance_world", "continuous_maximum_certified", "peak_bound",
            "certified_upper_fraction_of_diagonal") if key in quality["global_surface"]}
    if region.get("kind") == "baked_paint":
        state["paint_retry"] = {key: state["region"].pop(key) for key in ("tiles", "padding", "reference_reach")}
        state["paint_retry"].update(texture_node_uuid=_uuid(bake["texture_node"]),
                                    shade_group_uuid=_uuid(bake["shading_group"]),
                                    texture_sha256=bake["texture_sha256"])
        _baked_review_rectangles(result, mapping, state)
    _write_state(result, state)
    if _read_state(result) != json.loads(json.dumps(state)):
        raise ReviewUnavailable("Maya could not read back the retained review region.")
    return _review_report(dict(state, measurements={}))


def _review_report(state):
    return dict(global_flow_status="review", feature_flow_status="global_review",
                review_reason=state["reason"], review_regions=[state["region"]],
                review_limits=state["limits"], review_source_uuid=state["source_uuid"],
                review_exterior_sha256=state["exterior_sha256"], review_retries=state["retries"],
                **state["measurements"])


def _review_measurements(quality):
    result = {}
    if "global_surface" in quality:
        result["global_surface"] = {key: quality["global_surface"][key] for key in (
            "method", "source_diagonal_world", "max_fraction_of_diagonal", "rms_fraction_of_diagonal",
            "max_sample_distance_world", "continuous_maximum_certified", "peak_bound",
            "certified_upper_fraction_of_diagonal") if key in quality["global_surface"]}
    for key in ("uv_accuracy", "flat_colour"):
        if key in quality:
            result[key] = quality[key]
    if "rebaked_paint" in quality:
        provided = quality["rebaked_paint"]
        result["rebaked_paint"] = {key: provided[key] for key in (
            "independent_source_paint", "p95_surface_channel_error_8bit", "max_surface_channel_error_8bit")
                                   if key in provided}
    return result


def locate_review_region(mapping, measured, tolerances, *, protected=()):
    """Require a small region with a genuine measured miss before retaining geometry."""
    peak, rms = _limits_world(measured, tolerances)
    threshold = witness_tolerance(measured, tolerances)
    if (not isfinite(threshold) or measured["max_sample_distance_world"] > 2 * peak
            or _rms(measured) > 2 * rms):
        return None
    evidence = mapping.measure_geometry(tolerance=threshold, collect_review_witnesses=True)
    return plan_review_regions(mapping.target.layout.polygons, evidence["review_face_witnesses"],
                               protected=protected)


def _paint_structure_ok(transfer):
    return (transfer.get("material_review", {}).get("status") == "ok"
            and all(row["status"] in {"ok", "skipped_empty", "exceeds_threshold"}
                    and not any(row.get(key) for key in ("missing_sample_count", "tile_conflict_sample_count",
                                                         "changed_uv_orientation_samples"))
                    for row in transfer["uv_accuracy"]["sets"].values()))


def locate_baked_paint_review(mapping, bundle, limits):
    """Admit finite, small RGB misses on isolated indexed atlas charts only."""
    layout = mapping.target.layout
    count = len(layout.polygons)
    faces = tuple(sorted(set(bundle.local_faces)))
    proof = bundle.verification.get("independent_source_paint", bundle.verification)
    surface = proof.get("saved_surface_verification", bundle.verification)
    p95 = proof.get("p95_max_channel_error_8bit", inf)
    peak = proof.get("max_channel_error_8bit", inf)
    unique = proof.get("probe_counts", {}).get("unique", 0)
    misses = proof.get("probes_above_maximum", 0)
    witnesses = {row["target_face"] for row in proof.get("paint_error_faces", ())}
    if (bundle.native_layout != layout or not 0 < len(faces) <= min(24, max(1, count // 10))
            or not all(type(face) is int and 0 <= face < count for face in faces)
            or not witnesses or witnesses - set(faces) or len(bundle.tiles) != count
            or proof.get("unique_probe_coverage", 0.) < .95
            or proof.get("native_triangles_with_unique_probes", 0) < .95 * len(layout.owners)
            or not 0 < misses <= max(1, min(48, unique // 100))
            or not 0 <= p95 <= limits["paint_p95"] or not limits["paint_peak"] < peak <= 4 * limits["paint_peak"]
            or not 0 <= surface.get("p95_surface_channel_error_8bit", inf) <= limits["paint_p95"]
            or not 0 <= surface.get("max_surface_channel_error_8bit", inf) <= limits["paint_peak"]):
        return None
    reach = tuple(bundle.reference_reach)
    if (len(reach) != len(layout.owners) or not all(isfinite(value) and value > 0 for value in reach)
            or not 0 <= bundle.padding <= 16):
        return None
    worst = proof.get("worst_probe") or {}
    source = worst.get("source_triangle")
    owners = mapping.source.layout.owners
    if type(source) is not int or not 0 <= source < len(owners):
        return None
    return dict(kind="baked_paint", result_face_ids=list(faces), movable_vertex_ids=[],
                violating_result_face_ids=sorted(witnesses), original_face_ids=[owners[source]],
                tiles={str(face): tuple(bundle.tiles[face]) for face in faces}, padding=bundle.padding,
                reference_reach=reach)


def _baked_review_rectangles(result, mapping, state):
    from maya_retopology_global_bake import _native_uv_triangles

    size, height = state["baked_atlas"]["resolution"]
    if type(size) is not int or not 16 <= size <= 4096 or size != height:
        raise ReviewUnavailable("The retained paint atlas has unsupported dimensions.")
    manifest = state["paint_retry"]
    padding = manifest["padding"]
    if type(padding) is not int or not 0 <= padding <= 16:
        raise ReviewUnavailable("The retained paint atlas has unsupported padding.")
    layout = mapping.target.layout
    uv = _native_uv_triangles(result, layout, state["baked_atlas"]["uv_set"])
    boxes = _isolated_paint_boxes(layout.owners, uv, size, manifest["tiles"], state["region"]["result_face_ids"])
    return uv, boxes


def _isolated_paint_boxes(owners, uv_triangles, size, tiles, selected):
    """Prove that no bilinear sample on any other face can read the editable pixels."""
    from math import floor

    footprints = defaultdict(list)
    for face, triangle in zip(owners, uv_triangles, strict=True):
        for u, v in triangle:
            if not (0 <= u <= 1 and 0 <= v <= 1):
                raise ReviewUnavailable("A retained paint chart leaves the texture tile.")
            footprints[face].append((u * size - .5, (1 - v) * size - .5))

    def overlaps(a, b):
        return a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]

    bounds = {}
    for face, screen in footprints.items():
        x, y = zip(*screen)
        bounds[face] = (max(0, floor(min(x))), max(0, floor(min(y))),
                        min(size, floor(max(x)) + 2), min(size, floor(max(y)) + 2))
    boxes = {}
    if set(tiles) != {str(face) for face in selected}:
        raise ReviewUnavailable("The paint chart scope differs from the marked faces.")
    for face in selected:
        x, v, width = tiles[str(face)]
        if not all(type(value) is int for value in (x, v, width)) or not (
                0 <= x < x + width <= size and 0 <= v < v + width <= size):
            raise ReviewUnavailable("A retained paint chart rectangle is invalid.")
        box = (x, size - v - width, x + width, size - v)
        a, b, c, d = bounds[face]
        if not (box[0] <= a < c <= box[2] and box[1] <= b < d <= box[3]):
            raise ReviewUnavailable("The retained face does not fit inside its recorded paint rectangle.")
        if (any(overlaps(box, other) for neighbor, other in bounds.items() if neighbor != face)
                or any(overlaps(box, existing) for existing in boxes.values())):
            raise ReviewUnavailable("Another retained face can sample the marked paint rectangle.")
        boxes[face] = box
    return boxes


def locate_uv_review_region(result, mapping, transfer, tolerance):
    """Keep only small finite UV displacement with original island sides and materials proved."""
    from maya_retopology_global_transfer import _UV

    if not _paint_structure_ok(transfer):
        return None
    affected = {name: row["problematic_target_face_ids"] for name, row in transfer["uv_accuracy"]["sets"].items()
                if row["status"] == "exceeds_threshold" and row["problematic_target_face_ids"]}
    if not affected or any(transfer["uv_accuracy"]["sets"][name]["max_texels"] > 2 * tolerance for name in affected):
        return None
    faces = mapping.target.layout.polygons
    region = plan_review_regions(faces, {face: {} for rows in affected.values() for face in rows})
    if region is None:
        return None
    selected = set(region["result_face_ids"])
    moves = {}
    for name, witnesses in affected.items():
        uv = _UV(result, mapping.target.layout, name)
        seam_ids = {index for edge, owners in uv.cuts.items() for face in owners if uv.faces[face]
                    for vertex in edge for index in [uv.faces[face][faces[face].index(vertex)]]}
        outside = {index for face, row in enumerate(uv.faces) if face not in selected for index in row}
        edits = {index for face in witnesses for index in uv.faces[face]} - seam_ids - outside
        if not edits or any(not edits.intersection(uv.faces[face]) for face in witnesses):
            return None
        moves[name] = sorted(edits)
    region.update(kind="uv", movable_vertex_ids=[], movable_uv_ids=moves)
    return region


def _eligible_review(regions, faces):
    region = set(regions["result_face_ids"])
    vertices = set(regions["movable_vertex_ids"])
    if not region or not vertices or region >= set(range(len(faces))):
        raise ReviewUnavailable("The review scope cannot keep a distinct outside surface.")
    if any(not any(vertex in vertices for vertex in faces[face])
           for face in regions["violating_result_face_ids"]):
        raise ReviewUnavailable("The review region no longer covers each measured failure.")
    if any(vertices.intersection(polygon) for face, polygon in enumerate(faces) if face not in region):
        raise ReviewUnavailable("The review region attempts to move an exterior vertex.")
    return tuple(face for face in range(len(faces)) if face not in region), vertices


def _local_uv_changes(source, result, mapping, region):
    import numpy as np
    from maya_retopology_global_transfer import _UV, _INTERIOR, _blend

    changes = {}
    for name, selected_ids in region["movable_uv_ids"].items():
        target = _UV(result, mapping.target.layout, name)
        original = _UV(source, mapping.source.layout, name)
        ids = {index: slot for slot, index in enumerate(selected_ids)}
        rows, desired, source_faces = [], [], set()
        for index, face in enumerate(mapping.target.layout.owners):
            if not ids.keys() & set(target.triangles[index]):
                continue
            for weights in _INTERIOR:
                point = _blend(mapping.target.triangle_points[index], weights)
                hit, bary, _ = mapping.source_hit(face, point)
                expected = original.sample(hit, bary)
                source_faces.add(mapping.source.layout.owners[hit])
                if expected is not None:
                    _add_local_constraint(rows, desired, ids, target.triangles[index], weights,
                                          target.sample(index, weights), expected)
        for face in source_faces:
            for index in mapping.source.triangles_by_face[face]:
                for weights in _INTERIOR:
                    point = _blend(mapping.source.triangle_points[index], weights)
                    hit, bary, _ = mapping.target_hit(face, point)
                    expected = original.sample(index, weights)
                    if expected is not None and target.triangles[hit]:
                        _add_local_constraint(rows, desired, ids, target.triangles[hit], bary,
                                              target.sample(hit, bary), expected)
        if rows:
            solution, _, _, _ = np.linalg.lstsq(np.asarray(rows), np.asarray(desired), rcond=1.e-10)
            changes[name] = {index: (target.coordinates[index], tuple(solution[slot]))
                             for index, slot in ids.items() if np.any(solution[slot])}
    return changes


def _finish_review(result, state, remaining, quality):
    from maya import cmds

    state["retries"] += 1
    if remaining:
        state["reason"] = remaining
        state["measurements"] = _review_measurements(quality)
        _write_state(result, state)
        quality.update({key: value for key, value in _review_report(state).items() if key not in quality})
    else:
        plug = _state_attribute(result)
        cmds.setAttr(plug, lock=False)
        cmds.deleteAttr(plug)
        quality.update(global_flow_status="verified", feature_flow_status="verified",
                       review_retries=state["retries"], review_exterior_sha256=state["exterior_sha256"])
    quality.update(feature_flow_tolerances=state["limits"], global_flow_new_uvs=state["rebake"],
                   global_flow_rebaked=bool(state["baked_atlas"]))
    quality.update(state["feature_loops"])
    return quality


def _retry_uv_review(source, result, mapping, state, limits, dimensions, driver, checkpoint):
    from maya import cmds
    from maya_retopology_global_transfer import GlobalSurfaceCorrespondence, GlobalTransferRejected, verify_global_paint

    region = state["region"]
    geometry = state["verified_surface"]
    peak, rms = _limits_world({"source_diagonal_world": 1.}, limits)
    if geometry["certified_upper_fraction_of_diagonal"] > peak or geometry["rms_fraction_of_diagonal"] > rms:
        return dict(_review_report(state), review_retry_reason=
                    "The requested geometry tolerance is lower than the retained UV-only copy was verified against.")
    inside = set(region["result_face_ids"])
    exterior = tuple(face for face in range(result.numPolygons) if face not in inside)
    if not exterior or not inside:
        raise ReviewUnavailable("An original-UV review cannot cover the whole retained surface.")
    if checkpoint:
        checkpoint("Refitting only the retained interior UV coordinates…")
    raw_state = json.loads(json.dumps(state))
    old = verify_global_paint(source, result, dimensions, mapping, limits["uv_texels"], allow_inexact_paint=True)
    if not _paint_structure_ok(old):
        raise ReviewUnavailable("The retained UV charts or original material sides no longer verify.")
    changes = _local_uv_changes(source, result, mapping, region)
    target = result.fullPathName()
    if driver:
        template = cmds.connectionInfo(driver + ".templateMesh", sourceFromDestination=True)
        if not template or not template.endswith(".outMesh"):
            raise ReviewUnavailable("The retained rig no longer exposes the original fixed UV template.")
        target = template.rsplit(".", 1)[0]

    def write_uv(scale):
        for name, edits in changes.items():
            for index, (before, delta) in edits.items():
                u, v = (value + scale * step for value, step in zip(before, delta))
                cmds.polyEditUV(f"{target}.map[{index}]", uvSetName=name, relative=False, uValue=u, vValue=v)
        result.syncObject()

    reason = "No supported interior UV move improved the measured paint correspondence."
    for scale in (1., .5, .25):
        if not any(changes.values()):
            break
        commit = False
        try:
            write_uv(scale)
            trial = GlobalSurfaceCorrespondence(source, result, mapping.source_face_scopes, checkpoint)
            if trial.target.layout != mapping.target.layout or trial.target.points != mapping.target.points:
                raise ReviewUnavailable("Local UV fitting changed the retained indexed geometry.")
            if _mesh_state(result, trial.target.layout, faces=exterior, checkpoint=checkpoint) != state["exterior_sha256"]:
                raise ReviewUnavailable("Local UV fitting changed the retained exterior UV charts or shading.")
            after = verify_global_paint(source, result, dimensions, trial, limits["uv_texels"], allow_inexact_paint=True)
            if not _paint_structure_ok(after):
                raise ReviewUnavailable("Local UV fitting changed an original island side, tile, material or handedness.")
            previous = old["uv_accuracy"]["sets"]
            current = after["uv_accuracy"]["sets"]
            peaks = {name: row["max_texels"] - previous[name]["max_texels"] for name, row in current.items()
                     if row.get("max_texels") is not None}
            if not peaks or max(peaks.values()) > 1.e-8 or min(peaks.values()) >= -1.e-8:
                raise ReviewUnavailable(reason)
            outstanding = [name for name, row in current.items() if row["status"] == "exceeds_threshold"]
            if any(set(current[name]["problematic_target_face_ids"]) - inside for name in outstanding):
                raise ReviewUnavailable("Local UV fitting moved the paint violation outside the retained region.")
            remaining = ("Local UV fitting improved paint drift. Some retained coordinates still exceed the limit."
                         if outstanding else None)
            state.update(result_sha256=_mesh_state(result, trial.target.layout, shader_graph=True,
                                                   checkpoint=checkpoint), limits=limits)
            quality = dict(after, global_surface=state["verified_surface"], review_local_uvs=sum(map(len, changes.values())))
            quality = _finish_review(result, state, remaining, quality)
            commit = True
            return quality
        except (ReviewUnavailable, GlobalTransferRejected) as error:
            reason = str(error)
        finally:
            if not commit:
                write_uv(0.)
                if state != raw_state:
                    _write_state(result, raw_state)
                    state = json.loads(json.dumps(raw_state))
                if _mesh_state(result, mapping.target.layout, shader_graph=True,
                               recorded_hash=state["result_sha256"]) != state["result_sha256"]:
                    raise ReviewUnavailable("Maya could not restore the exact retained UV values.")
    return dict(_review_report(state), review_retry_reason=reason, feature_flow_tolerances=limits)


def _local_positions(mapping, region, vertices, span):
    """Solve a small displacement system using only retained faces and source witnesses."""
    try:
        import numpy as np
    except ImportError as error:
        raise ReviewUnavailable("NumPy is required to fit the retained review region.") from error
    from maya_retopology_global_transfer import _blend, _agreement

    vertex_ids = sorted(vertices)
    slots = {vertex: index for index, vertex in enumerate(vertex_ids)}
    target, source = mapping.target, mapping.source
    result_faces = set(region["result_face_ids"])
    rows, desired = [], []
    limits = dict.fromkeys(vertices, span * .015)
    for face in result_faces:
        for triangle in target.triangles_by_face[face]:
            polygon = target.layout.triangles[triangle]
            points = target.triangle_points[triangle]
            for local, vertex in enumerate(polygon):
                if vertex in limits:
                    limits[vertex] = min(limits[vertex], .24 * min(dist(points[local], points[other])
                                                                 for other in range(3) if other != local))
            if not vertices.intersection(polygon):
                continue
            for weights in _SAMPLES:
                point = _blend(points, weights)
                hit, bary, _ = mapping.source_hit(face, point)
                if _agreement(target.normals[triangle], source.normals[hit]) <= 0.:
                    continue
                _add_local_constraint(rows, desired, slots, polygon, weights, point,
                                      _blend(source.triangle_points[hit], bary))
    for face in region["original_face_ids"]:
        for triangle in source.triangles_by_face[face]:
            for weights in _SAMPLES:
                point = _blend(source.triangle_points[triangle], weights)
                hit, bary, _ = mapping.target_hit(face, point)
                if (target.layout.owners[hit] in result_faces
                        and _agreement(source.normals[triangle], target.normals[hit]) > 0.):
                    _add_local_constraint(rows, desired, slots, target.layout.triangles[hit], bary,
                                          _blend(target.triangle_points[hit], bary), point)
    if not rows:
        return {}, {}
    matrix, right = np.asarray(rows), np.asarray(desired)
    solution = np.linalg.solve(matrix.T @ matrix + .025 * np.eye(len(vertices)), matrix.T @ right)
    return ({v: list(solution[i]) for i, v in enumerate(vertex_ids)}, limits)


_SAMPLES = ((1 / 3,) * 3, (.5, .5, 0.), (0., .5, .5), (.5, 0., .5),
            (1., 0., 0.), (0., 1., 0.), (0., 0., 1.))


def _add_local_constraint(rows, desired, slots, polygon, weights, before, after):
    if not any(vertex in slots and weight > 0. for vertex, weight in zip(polygon, weights)):
        return
    row = [0.] * len(slots)
    for vertex, weight in zip(polygon, weights):
        if vertex in slots:
            row[slots[vertex]] = weight
    rows.append(row)
    desired.append([new - old for old, new in zip(before, after)])


def _trial_points(initial, movement, limits, scale):
    points = {}
    for vertex, delta in movement.items():
        norm = dist(delta, (0.,) * 3)
        if norm:
            step = min(scale, limits[vertex] / norm)
            points[vertex] = tuple(value + step * amount for value, amount in zip(initial[vertex], delta))
    return points


def _trial_driver(mapping, raw, points, region):
    """Change only material-coordinate rows for the selected interior vertex IDs."""
    from maya_retopology_global_transfer import _blend
    from maya_retopology_indexed_surface import capture_polygon_coordinates

    data = json.loads(raw)
    if not {"polygonRings", "polygonVertices"} <= data.keys() or data.get("uvs"):
        raise ReviewUnavailable("The retained rig does not have supported fixed UV and indexed vertex rows.")
    owner = {}
    for face in region:
        for vertex in mapping.target.layout.polygons[face]:
            if vertex in points:
                owner.setdefault(vertex, face)
    rings = {face: list(ring) for face, ring in data["polygonRings"]}
    weights, triangles, expected = [], [], {}
    for vertex, point in points.items():
        triangle, bary, _ = mapping.source_hit(owner[vertex], point)
        original = mapping.source.layout.triangles[triangle]
        weights.append(tuple((index, weight) for index, weight in zip(original, bary) if weight > 0.))
        triangles.append(triangle)
        expected[vertex] = _blend(mapping.source.triangle_points[triangle], bary)
    additions = capture_polygon_coordinates(mapping.source.layout, weights, triangles)
    for vertex, coordinate in zip(points, additions["polygonVertices"]):
        data["polygonVertices"][vertex] = coordinate
    rings.update((face, list(ring)) for face, ring in additions["polygonRings"])
    data["polygonRings"] = sorted(rings.items())
    return json.dumps(data, separators=(",", ":")), expected


def _read_paint(source, result, mapping, state, dimensions, limits):
    if not state["rebake"]:
        from maya_retopology_global import _check_paint
        from maya_retopology_global_transfer import verify_global_paint

        report = verify_global_paint(source, result, dimensions, mapping, limits["uv_texels"])
        _check_paint(report, limits["uv_texels"])
        return report
    if state["flat_colour"]:
        from maya_retopology_global_flat import _atlas_readback, _material_owners
        from maya_retopology_materials import face_materials
        from maya_retopology_global_transfer import _material_edges, _seam_misses

        material = face_materials(source, checkpoint=mapping.checkpoint)
        assigned = face_materials(result, checkpoint=mapping.checkpoint)
        owners = _material_owners(mapping, material)
        missing, extra = _seam_misses(mapping, _material_edges(mapping.source.layout.polygons, material),
                                     _material_edges(mapping.target.layout.polygons, assigned), material, assigned)
        if missing or extra or assigned != [material[face] for face in owners]:
            raise ReviewUnavailable("Local fitting could not keep the verified flat material boundaries.")
        _atlas_readback(result, mapping.target.layout, state["flat_colour"]["uv_set"], mapping.checkpoint)
        return {"flat_colour": state["flat_colour"]}
    from maya_retopology_global_bake import (_IndependentSourcePaint, _decode, _maya_source_albedo, _native_uv_triangles,
                                              _read_rgb, _SRGB_SPACES)

    baked = state["baked_atlas"]
    _, _, _, image, source_uv, color_space, wrap, _ = _maya_source_albedo(source, mapping.checkpoint)
    if color_space != baked["color_space"]:
        raise ReviewUnavailable("The original and retained atlas colour spaces no longer agree.")
    before = _native_uv_triangles(source, mapping.source.layout, source_uv)
    after = _native_uv_triangles(result, mapping.target.layout, baked["uv_set"])
    readback = _IndependentSourcePaint(mapping, after, baked["resolution"][0], None,
                                       paint_p95=limits["paint_p95"], paint_peak=limits["paint_peak"])
    srgb = color_space in _SRGB_SPACES
    proof = readback.verify(_decode(_read_rgb(baked["texture"]), srgb), _decode(_read_rgb(image), srgb), before, wrap,
                            srgb, mapping.checkpoint)
    return {"rebaked_paint": dict(baked, independent_source_paint=proof)}


def _review_texture_plug(result, state):
    from maya import cmds
    from maya_retopology_materials import face_materials
    from pathlib import Path

    manifest = state["paint_retry"]
    shape = result.fullPathName()
    group, texture = [(cmds.ls(manifest[key], long=True) or [None])[0]
                      for key in ("shade_group_uuid", "texture_node_uuid")]
    if not group or not texture or cmds.nodeType(texture) != "file" or set(face_materials(result)) != {group}:
        raise ReviewUnavailable("The retained atlas no longer has its recorded isolated material.")
    member_paths = cmds.ls(cmds.sets(group, query=True) or [], long=True, objectsOnly=True) or []
    if not member_paths or set(member_paths) - {shape, shape.rsplit("|", 1)[0]}:
        raise ReviewUnavailable("The retained atlas material is shared with a different mesh.")
    pending, seen = [texture], set()
    while pending:
        node = pending.pop()
        if node in seen or node == group:
            continue
        seen.add(node)
        if len(seen) > 4:
            raise ReviewUnavailable("The retained albedo has unexpected downstream shader consumers.")
        links = cmds.listConnections(node, source=False, destination=True, plugs=True, connections=True) or []
        sinks = {destination.split(".", 1)[0] for origin, destination in zip(links[::2], links[1::2])
                 if origin.rsplit(".", 1)[-1] != "message"}
        if not sinks or any(cmds.nodeType(sink) not in {"shadingEngine", "lambert", "blinn", "phong", "phongE",
                                                       "surfaceShader", "standardSurface", "aiStandardSurface"}
                            for sink in sinks) or any(sink != group and cmds.nodeType(sink) == "shadingEngine"
                                                     for sink in sinks):
            raise ReviewUnavailable("The retained albedo graph is shared or has an unexpected connection.")
        pending.extend(sinks)
    plug = texture + ".fileTextureName"
    raw = cmds.getAttr(plug)
    path = Path(raw)
    if (path.is_symlink() or path.resolve(strict=True) != Path(state["baked_atlas"]["texture"]).resolve(strict=True)
            or sha256(path.read_bytes()).hexdigest() != manifest["texture_sha256"]):
        raise ReviewUnavailable("The retained atlas file changed since the review was recorded.")
    return plug, raw, path


def _chart_texel_fit(pixels, box, probes, srgb):
    """Fit a small linear-RGB correction to off-probe source samples inside a fixed chart."""
    import numpy as np
    from maya_retopology_global_bake import _decode

    if len(probes) < 8:
        return None
    size = len(pixels)
    uv, expected = (np.asarray(values) for values in zip(*probes))
    screen = np.column_stack((uv[:, 0], 1. - uv[:, 1])) * size - .5
    base = np.floor(screen).astype(np.int64)
    fractions = screen - base
    taps = base[:, None] + np.asarray(((0, 0), (1, 0), (0, 1), (1, 1)))
    left, top, right, bottom = box
    if (np.any(taps[:, :, 0] < left) or np.any(taps[:, :, 0] >= right)
            or np.any(taps[:, :, 1] < top) or np.any(taps[:, :, 1] >= bottom)):
        raise ReviewUnavailable("A local colour constraint reads outside its recorded chart.")
    indices, slots = np.unique(taps.reshape(-1, 2), axis=0, return_inverse=True)
    slots = slots.reshape(-1, 4)
    x, y = fractions.T
    weights = np.column_stack(((1. - x) * (1. - y), x * (1. - y), (1. - x) * y, x * y))
    systems = np.zeros((len(probes), len(indices)))
    systems[np.arange(len(probes))[:, None], slots] = weights
    x, y = indices.T
    old = _decode(pixels[y, x], srgb)
    residual = _decode(expected, srgb) - systems @ old
    regularizer = .18 ** 2 * np.eye(len(probes))
    change = systems.T @ np.linalg.solve(systems @ systems.T + regularizer, residual)
    return x, y, old, change


def _measure_revised_paint(path, source_image, source_uv, uv, mapping, manifest, limits, color_space, wrap,
                           limit, checkpoint):
    import numpy as np
    from maya_retopology_global_bake import (_IndependentSourcePaint, _OrientedAlbedoHits, _SRGB_SPACES,
                                              _decode, _encode, _filtered, _read_rgb, _source_sample)

    srgb = color_space in _SRGB_SPACES
    pixels = _read_rgb(path)
    atlas = _decode(pixels, srgb)
    size = len(pixels)
    independent = _IndependentSourcePaint(mapping, uv, size, None, paint_p95=limits["paint_p95"],
                                          paint_peak=limits["paint_peak"], reference_reach=manifest["reference_reach"])
    proof = independent.verify(atlas, source_image, source_uv, wrap, srgb, checkpoint)
    witnesses = np.asarray(((.173, .283, .544), (.547, .181, .272)))
    projection = _OrientedAlbedoHits(mapping, limit, uv, size, directional=True, reference_reach=independent.reach)
    errors = []
    for index, (tri, chart) in enumerate(zip(mapping.target.triangle_points, uv, strict=True)):
        if checkpoint and index % 128 == 0:
            checkpoint("Checking the saved local colour repair against the source paint…")
        reference, _ = _source_sample(witnesses @ tri, index, projection.one, source_uv, source_image,
                                      wrap, limit, batch_hit=projection.many)
        read = _filtered(atlas, witnesses @ chart, (False, False))
        errors.extend(np.max(np.abs(_encode(reference, srgb) - _encode(read, srgb)), axis=1))
    peak, p95 = float(max(errors)), float(np.percentile(errors, 95))
    if p95 > limits["paint_p95"] or peak > limits["paint_peak"]:
        raise ReviewUnavailable(f"Colour readback still differs by up to {peak:.3g}/255 outside the independent probes.")
    return {"independent_source_paint": proof, "p95_surface_channel_error_8bit": p95,
            "max_surface_channel_error_8bit": peak}


def _retry_baked_paint(source, result, mapping, state, limits, checkpoint):
    import os
    from pathlib import Path
    from tempfile import TemporaryDirectory
    import numpy as np
    from maya import cmds
    from maya_retopology_global import _check_geometry, _paint_destination
    from maya_retopology_global_bake import (GlobalBakeRejected, _IndependentSourcePaint, _SRGB_SPACES,
                                              _chart_stencil, _decode, _encode, _file_identity, _maya_source_albedo,
                                              _native_uv_triangles, _read_rgb, _write_png, rollback_bake)

    manifest, baked = state["paint_retry"], state["baked_atlas"]
    plug, original_plug_value, atlas_path = _review_texture_plug(result, state)
    uv, boxes = _baked_review_rectangles(result, mapping, state)
    distances = mapping.measure_geometry()
    rows = dict(state["rows"], global_opening_contours_verified=True, global_source_openings=state["source_openings"])
    _check_geometry(rows, distances, mapping.source.points, limits)
    span = distances["source_diagonal_world"]
    limit, _ = _limits_world(distances, limits)
    stored = state["verified_surface"]
    if stored["certified_upper_fraction_of_diagonal"] <= _limits_world({"source_diagonal_world": 1.}, limits)[0]:
        distances.update({key: stored[key] for key in ("peak_bound", "continuous_maximum_certified",
                                                          "certified_upper_fraction_of_diagonal")})
    else:
        bound = mapping.bound_geometry_peak(limit)
        if bound["status"] != "bounded":
            raise ReviewUnavailable("The unchanged copy did not meet the requested continuous shape limit.")
        distances.update(peak_bound=bound, continuous_maximum_certified=True,
                         certified_upper_fraction_of_diagonal=bound["upper_world"] / span)
    contacts = mapping.measure_contacts(tolerance=span * .0001, max_work=8_000_000, seconds=35.)
    if contacts["status"] != "ok":
        raise ReviewUnavailable("The unchanged copy could not verify its source-side contacts.")

    _, _, _, source_path, source_set, color_space, wrap, _ = _maya_source_albedo(source, checkpoint)
    if color_space != baked["color_space"]:
        raise ReviewUnavailable("The source and retained atlas colour spaces differ.")
    srgb = color_space in _SRGB_SPACES
    source_image = _decode(_read_rgb(source_path), srgb)
    source_uv = np.asarray(_native_uv_triangles(source, mapping.source.layout, source_set))
    pixels = _read_rgb(atlas_path)
    size = baked["resolution"][0]
    if pixels.shape != (size, size, 3):
        raise ReviewUnavailable("The retained atlas could not be decoded at its recorded resolution.")
    # The stored reach retains the producer's exact independent support.
    # Shape tolerance is checked separately on the unchanged copy.
    readback = _IndependentSourcePaint(mapping, uv, size, None, paint_p95=limits["paint_p95"],
                                       paint_peak=limits["paint_peak"], reference_reach=manifest["reference_reach"])
    fit, layout = [], mapping.target.layout
    mesh_without_shader = _mesh_state(result, layout)
    for face, box in boxes.items():
        if checkpoint:
            checkpoint("Fitting colour only inside the marked paint charts…")
        width = box[2] - box[0]
        sample = _chart_stencil(np.asarray(readback.PROBE_WEIGHTS), width, (.11, .22, .46, .83))
        sample = sample[(sample > 0.).all(axis=1)]
        probes = []
        for index in mapping.target.triangles_by_face[face]:
            bary, expected = readback.local_reference(index, sample, source_image, source_uv, wrap, srgb)
            probes.extend(zip(bary @ np.asarray(uv[index]), expected, strict=True))
        trial = _chart_texel_fit(pixels, box, probes, srgb)
        if trial is not None:
            fit.append(trial)
    if not fit:
        return dict(_review_report(state), review_retry_reason="The marked charts lack enough isolated paint samples.")

    path = _paint_destination(source)
    initial = json.loads(json.dumps(state))
    unchanged = np.ones((size, size), dtype=bool)
    for x0, y0, x1, y1 in boxes.values():
        unchanged[y0:y1, x0:x1] = False
    baseline_counts = state["measurements"]["rebaked_paint"]["independent_source_paint"]["probe_counts"]
    reason = "Local colour changes could not improve the retained atlas."
    for scale in (1., .5):
        image = pixels.copy()
        for x, y, old, delta in fit:
            original = pixels[y, x].astype(np.int16)
            encoded = np.rint(_encode(old + scale * delta, srgb)).astype(np.int16)
            image[y, x] = np.clip(encoded, original - 12, original + 12).astype(np.uint8)
        if np.array_equal(image, pixels):
            continue
        publication = None
        switched = committed = False
        try:
            with TemporaryDirectory(prefix=".aminate-local-paint-", dir=path.parent) as tmp:
                staged = Path(tmp) / "local.png"
                _write_png(staged, image, srgb)
                actual = _read_rgb(staged)
                if not np.array_equal(actual[unchanged], pixels[unchanged]):
                    raise ReviewUnavailable("An accepted exterior atlas texel changed during local repair.")
                paint = _measure_revised_paint(staged, source_image, source_uv, uv, mapping, manifest, limits,
                                               color_space, wrap, limit, checkpoint)
                if paint["independent_source_paint"]["probe_counts"] != baseline_counts:
                    raise ReviewUnavailable("Independent coverage changed during the local paint retry.")
                identity = _file_identity(staged)
                digest = sha256(staged.read_bytes()).hexdigest()
                os.link(staged, path)
                publication = dict(texture=str(path), texture_file_identity=identity, texture_sha256=digest)
                if _file_identity(path) != identity or sha256(path.read_bytes()).hexdigest() != digest:
                    raise ReviewUnavailable("The verified local texture changed during publication.")
            _review_texture_plug(result, state)
            current_layout = type(layout).read(result)
            current_source_layout = type(layout).read(source)
            if (_mesh_state(source, current_source_layout, include_skin=bool(state["driver_uuid"]), shader_graph=True,
                            recorded_hash=state["original_sha256"]) != state["original_sha256"]):
                raise ReviewUnavailable("The original changed while checking the local paint retry.")
            _, driver_mapping = _driver_state(result, source, state["driver_uuid"])
            if (_fingerprint(driver_mapping) != state["driver_sha256"] or _read_state(result) != initial
                    or _mesh_state(result, current_layout, shader_graph=True, recorded_hash=state["result_sha256"])
                    != state["result_sha256"]):
                raise ReviewUnavailable("The review copy changed while checking the local paint retry.")
            switched = True
            cmds.setAttr(plug, path.as_posix(), type="string")
            if Path(cmds.getAttr(plug)).resolve() != path.resolve():
                raise ReviewUnavailable("Maya did not read back the verified local atlas.")
            if _mesh_state(result, type(layout).read(result)) != mesh_without_shader:
                raise ReviewUnavailable("The retained geometry, normals, UVs or material assignments changed.")
            state["limits"] = limits
            baked = dict(baked, **paint)
            baked.update(publication)
            quality = dict(rows, global_surface=distances, global_contact=contacts, rebaked_paint=baked,
                           review_local_paint_faces=len(boxes), review_exterior_paint_unchanged=True)
            quality = _finish_review(result, state, None, quality)
            committed = True
            return quality
        except (ReviewUnavailable, GlobalBakeRejected, OSError) as error:
            reason = str(error)
        finally:
            if not committed:
                try:
                    if switched:
                        cmds.setAttr(plug, original_plug_value, type="string")
                        if state != initial or not has_review(result):
                            _write_state(result, initial)
                        state = json.loads(json.dumps(initial))
                        if (_mesh_state(result, layout, shader_graph=True, recorded_hash=state["result_sha256"])
                                != state["result_sha256"]):
                            raise ReviewUnavailable("Maya could not restore the exact retained paint preview.")
                finally:
                    rollback_bake(publication)
    return dict(_review_report(state), review_retry_reason=reason, feature_flow_tolerances=limits)


def _verify_review_candidate(source, result, baseline, trial, measured, state, limits, dimensions, exterior,
                             checkpoint):
    from maya_retopology_global import GlobalFlowUnavailable, _check_geometry
    from maya_retopology_global_fit import _geometric_guard, _verified_gain
    from maya_retopology_global_flow import _edge_faces
    from maya_retopology_global_flow import audit_global_rows
    import numpy as np

    if baseline.target.layout.polygons != trial.target.layout.polygons:
        raise ReviewUnavailable("Local fitting changed the retained polygon indices.")
    before, after = np.asarray(baseline.target.points), np.asarray(trial.target.points)
    edges = np.asarray(tuple(_edge_faces(baseline.target.layout.polygons)))
    for surface in (baseline.target, trial.target):
        if not _geometric_guard(before, after, np.asarray(surface.layout.triangles), edges,
                                np.asarray(surface.triangles_by_face), np):
            raise ReviewUnavailable("Local fitting folded or collapsed retained quad geometry.")
    if _mesh_state(result, trial.target.layout, faces=exterior, checkpoint=checkpoint) != state["exterior_sha256"]:
        raise ReviewUnavailable("Local fitting changed measured exterior geometry, normals, UVs or shading.")
    span = measured["source_diagonal_world"]
    distances = trial.measure_geometry()
    if not _verified_gain(measured, distances, max(1.e-12, span * 1.e-9)):
        raise ReviewUnavailable("Local fitting did not reduce the measured peak and RMS without regressions.")
    contacts = trial.measure_contacts(tolerance=span * .0001, max_work=8_000_000, seconds=35.)
    if contacts["status"] != "ok":
        raise ReviewUnavailable("Local fitting introduced an unmatched or unverified surface contact.")
    rows = audit_global_rows(trial.target.points, trial.target.layout.polygons, checkpoint=checkpoint)
    rows.update(global_opening_contours_verified=True, global_source_openings=state["source_openings"])
    if any(rows[key] + 1.e-9 < prior for key, prior in state["rows"].items()):
        raise ReviewUnavailable("Local fitting reduced the retained regular quad rows.")
    paint = _read_paint(source, result, trial, state, dimensions, limits)
    reason = None
    try:
        _check_geometry(rows, distances, trial.source.points, limits)
    except GlobalFlowUnavailable as error:
        reason = str(error)
        if (rows["global_row_area_fraction"] < .5 or rows["global_two_direction_row_area_fraction"] < .10
                or not isfinite(witness_tolerance(distances, limits))):
            raise ReviewUnavailable(reason) from error
        evidence = trial.measure_geometry(tolerance=witness_tolerance(distances, limits), collect_review_witnesses=True)
        if set(evidence["review_face_witnesses"]) - set(state["region"]["result_face_ids"]):
            raise ReviewUnavailable("The remaining violation moved outside the retained review region.")
    else:
        bound = trial.bound_geometry_peak(_limits_world(distances, limits)[0])
        distances["peak_bound"] = bound
        if bound["status"] == "bounded":
            distances.update(continuous_maximum_certified=True,
                             certified_upper_fraction_of_diagonal=bound["upper_world"] / span)
        elif bound["status"] == "over_limit" and bound["result_face_id"] not in state["region"]["result_face_ids"]:
            raise ReviewUnavailable("A continuous surface violation remains outside the retained review region.")
        else:
            reason = "The local fit improved the measured samples. The continuous peak still needs verification."
    return dict(rows, **paint, global_surface=distances, global_contact=contacts), reason


def retry_review(source, result, *, tolerances=None, dimensions=None, checkpoint=None):
    """Retry only retained interior vertices; commit verified gain or restore this same copy."""
    from maya import cmds
    from maya_retopology_global import GlobalFlowUnavailable, flow_tolerances
    from maya_retopology_global_transfer import GlobalSurfaceCorrespondence, GlobalTransferRejected

    state = _read_state(result)
    original_state = json.loads(json.dumps(state))
    if _uuid(source.fullPathName()) != state["source_uuid"]:
        raise ReviewUnavailable("The selected review copy does not link to its recorded original.")
    indices = [frozenset(scope) for scope in state["scope_index"]]
    scopes = tuple(indices[index] for index in state["scopes_by_face"])
    mapping = GlobalSurfaceCorrespondence(source, result, scopes, checkpoint)
    driver, raw = _driver_state(result, source, state["driver_uuid"])
    if _fingerprint(raw) != state["driver_sha256"]:
        raise ReviewUnavailable("The retained indexed skin mapping changed since the review was saved.")
    if (_mesh_state(source, mapping.source.layout, include_skin=bool(driver), shader_graph=True,
                    checkpoint=checkpoint, recorded_hash=state["original_sha256"]) != state["original_sha256"]):
        raise ReviewUnavailable("The original evaluated mesh, paint or skin changed. Restore the recorded state.")
    if (_mesh_state(result, mapping.target.layout, shader_graph=True, checkpoint=checkpoint,
                    recorded_hash=state["result_sha256"]) != state["result_sha256"]):
        raise ReviewUnavailable("The retained review copy changed since it was recorded.")
    limits = flow_tolerances(state["limits"] if tolerances is None else tolerances)
    if state["region"].get("kind") == "uv":
        return _retry_uv_review(source, result, mapping, state, limits, dimensions, driver, checkpoint)
    if state["region"].get("kind") == "baked_paint":
        return _retry_baked_paint(source, result, mapping, state, limits, checkpoint)
    exterior, vertices = _eligible_review(state["region"], mapping.target.layout.polygons)
    axes = list(zip(*mapping.source.points))
    span = dist(tuple(min(axis) for axis in axes), tuple(max(axis) for axis in axes))
    measured = mapping.measure_geometry()
    measured["source_diagonal_world"] = span
    if checkpoint:
        checkpoint("Refitting only the interior of the retained review region…")
    movement, bounds = _local_positions(mapping, state["region"], vertices, span)
    initial = mapping.target.points
    shape = result.fullPathName()
    reason = "The retained region has no measurable, supported movement."
    from maya_retopology_global_bake import GlobalBakeRejected

    def write_points(points):
        for vertex, point in points.items():
            cmds.xform(f"{shape}.vtx[{vertex}]", worldSpace=True, translation=point)
        result.syncObject()

    for scale in (1., .5, .25):
        points = _trial_points(initial, movement, bounds, scale)
        if not points:
            break
        keep = False
        try:
            if driver:
                updated_raw, expected = _trial_driver(mapping, raw, points, state["region"]["result_face_ids"])
                cmds.setAttr(driver + ".indexedSamples", updated_raw, type="string")
                result.syncObject()
            else:
                write_points(points)
                updated_raw, expected = None, points
            trial = GlobalSurfaceCorrespondence(source, result, scopes, checkpoint)
            if any(dist(trial.target.points[vertex], point) > span * 1.e-7 for vertex, point in expected.items()):
                raise ReviewUnavailable("Maya did not evaluate the proposed local indexed coordinates.")
            quality, remaining_reason = _verify_review_candidate(
                source, result, mapping, trial, measured, state, limits, dimensions, exterior, checkpoint)
            state.update(result_sha256=_mesh_state(result, trial.target.layout, shader_graph=True, checkpoint=checkpoint),
                         driver_sha256=_fingerprint(updated_raw), limits=limits)
            quality = _finish_review(result, state, remaining_reason, dict(quality, review_local_vertices=len(points)))
            keep = True
            return quality
        except (GlobalTransferRejected, GlobalFlowUnavailable, GlobalBakeRejected, ReviewUnavailable) as error:
            reason = str(error)
        finally:
            if not keep:
                if driver:
                    cmds.setAttr(driver + ".indexedSamples", raw, type="string")
                    result.syncObject()
                else:
                    write_points({vertex: initial[vertex] for vertex in points})
                # Only rewrite the persisted receipt if the transaction reached its update.
                if state != original_state:
                    _write_state(result, original_state)
                    state = json.loads(json.dumps(original_state))
                if _mesh_state(result, mapping.target.layout, shader_graph=True,
                               recorded_hash=state["result_sha256"]) != state["result_sha256"]:
                    raise ReviewUnavailable("Maya could not restore the exact retained review mesh.")
    return dict(_review_report(state), review_retry_reason=reason, feature_flow_tolerances=limits)
