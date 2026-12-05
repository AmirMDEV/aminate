"""Last-resort Auto recovery using indexed source surface and chart correspondence."""

from collections import Counter, defaultdict
from math import fsum

from maya import cmds


def _native_bake(source, name, checkpoint):
    from maya_guided_quadrangulation import _mesh
    from maya_retopology_native_subdivision import NativeSubdivisionError, subdivide
    from maya_retopology_quad_recovery import _edge_attributes

    if any(source.isNormalLocked(i) for i in range(source.numNormals)):
        return None
    smooth, creases = _edge_attributes(source)
    try:
        creased_vertices = source.getCreaseVertices()[0]
    except RuntimeError:
        creased_vertices = ()
    if creases or len(creased_vertices) or not all(smooth.values()):
        return None
    try:
        trial = subdivide(source, live=False, name=name, checkpoint=checkpoint)
    except NativeSubdivisionError:
        return None
    return _mesh(trial.shape), {
        "material_review": {"status": "ok", "verified_faces": len(trial.face_sources)},
        "uv_accuracy": trial.paint,
        "contact_preservation": "source_triangle_cover_with_measured_roundoff",
        "local_max_surface_error": trial.surface_max_error,
        "local_max_density_ratio_error": max((s["max_relative_texel_density_error"]
                                              for s in trial.paint["sets"].values()), default=0.),
    }


def _regular_quad_rings(quads):
    """Return regular closed edge loops and their neighbouring vertices across the loop."""
    wedges = defaultdict(list)
    for face in quads:
        for i, v in enumerate(face):
            wedges[v].append((face[i - 1], face[(i + 1) % 4]))
    transverse = {}
    for v, pairs in wedges.items():
        ring = {n for pair in pairs for n in pair}
        if len(pairs) != 4 or len(ring) != 4 or len({frozenset(pair) for pair in pairs}) != 4:
            continue
        neighbours = defaultdict(set)
        for a, b in pairs:
            neighbours[a].add(b)
            neighbours[b].add(a)
        if any(len(adjacent) != 2 for adjacent in neighbours.values()):
            continue
        for edge, adjacent in neighbours.items():
            other, = ring - adjacent - {edge}
            transverse[v, edge] = other, tuple(sorted(adjacent))
    used = set()
    rings = []
    for edge in sorted(transverse):
        start, following = edge
        loop, cross = [], []
        previous, current = start, following
        while (current, previous) in transverse and (previous, current) not in used:
            used.update(((previous, current), (current, previous)))
            loop.append(current)
            after, across = transverse[current, previous]
            cross.append(across)
            previous, current = current, after
        if (previous, current) == edge and len(loop) >= 3 and len(set(loop)) == len(loop):
            rings.append((tuple(loop), cross))
    return rings


def _authored_feature_loops(quads, fields):
    """Find existing regular quad loops across the supplied feature bands."""
    rings = _regular_quad_rings(quads)
    selected = {}
    for values, levels in fields:
        for level in levels:
            best = None
            for loop, cross in rings:
                offsets = []
                for v, (left, right) in zip(loop, cross):
                    low, high = sorted((values[left], values[right]))
                    centre = values[v]
                    if low < centre < high and low <= level <= high:
                        offsets.append(abs(centre - level) / (high - low))
                if len(offsets) < len(loop) or max(offsets) > .4:
                    continue
                score = fsum(offsets) / len(offsets)
                if best is None or score < best[0]:
                    best = score, loop
            if best is not None:
                selected[best[1]] = None
                if len(selected) == 12:
                    return tuple(selected)
    return tuple(selected)


def _corner_normals(mesh):
    normals = [tuple(normal) for normal in mesh.getNormals()]
    locked = [mesh.isNormalLocked(i) for i in range(len(normals))]
    _, corners = mesh.getNormalIds()
    return [(normals[index], locked[index]) for index in corners]


def _native_corner_normals(mesh):
    from maya_retopology_quad_recovery import _native_faces, _oriented
    from maya_retopology_refinement_validation import _polygons

    normals = iter(_corner_normals(mesh))
    entries = {}
    for face, triangles in zip(_polygons(mesh), _native_faces(mesh)):
        corners = {vertex: next(normals) for vertex in face}
        for triangle in triangles:
            oriented = _oriented(triangle)
            entries[oriented] = tuple(corners[vertex] for vertex in oriented)
    return entries


def _existing_feature_loops(source, influence_fields, checkpoint):
    from maya_retopology_feature_guides import build_feature_fields
    from maya_retopology_quad_recovery import _native_faces
    from maya_retopology_refinement_validation import _polygons, _world_points

    fields = build_feature_fields(_world_points(source), [t for face in _native_faces(source) for t in face],
                                  influence_fields=influence_fields, checkpoint=checkpoint)
    return _authored_feature_loops((face for face in _polygons(source) if len(face) == 4), fields)


def _recover_authored_features(source, name, *, live, dimensions, checkpoint, influence_fields):
    from maya.api import OpenMaya as om
    import maya_guided_quadrangulation as guided
    from maya_retopology_quad_recovery import _edge_attributes
    from maya_retopology_refinement_validation import _crease_vertices, _feature_loop_edges, _polygons
    from maya_retopology_uv_validation import exact_native_paint

    quads = _polygons(source)
    loops = _existing_feature_loops(source, influence_fields, checkpoint)
    if not loops:
        return None
    checkpoint("Checking existing feature-aligned loops without adding faces…")
    output = None
    selection = om.MGlobal.getActiveSelectionList()
    try:
        output = cmds.createNode("transform", name=name)
        output = cmds.ls(output, long=True)[0]
        path = source.fullPathName()
        if live:
            shape = cmds.createNode("mesh", parent=output)
            shape = cmds.ls(shape, long=True)[0]
            cmds.connectAttr(path + ".outMesh", shape + ".inMesh")
        else:
            parent = om.MSelectionList().add(output).getDependNode(0)
            node = om.MFnMesh().copy(source.object(), parent)
            shape = om.MDagPath.getAPathTo(node).fullPathName()
        for attribute in ("quadSplit", "reuseTriangles"):
            if live:
                cmds.connectAttr(f"{path}.{attribute}", f"{shape}.{attribute}")
            else:
                cmds.setAttr(f"{shape}.{attribute}", cmds.getAttr(f"{path}.{attribute}"))
        if live:
            source_transform = source.getPath()
            source_transform.pop()
            cmds.connectAttr(f"{source_transform.fullPathName()}.worldMatrix[{source_transform.instanceNumber()}]",
                             output + ".offsetParentMatrix")
        else:
            cmds.setAttr(output + ".offsetParentMatrix", *source.getPath().inclusiveMatrix(), type="matrix")
        result = guided._mesh(shape)
        if source.getUVSetNames() and result.currentUVSetName() != source.currentUVSetName():
            result.setCurrentUVSetName(source.currentUVSetName())
        guided._copy_face_materials(source, result, range(source.numPolygons))
        guided._copy_texture_uv_links(source, shape)
        if _polygons(result) != quads or any(guided._mesh_issues(shape).values()):
            return None
        source_smoothing, source_creases = _edge_attributes(source)
        result_smoothing, result_creases = _edge_attributes(result)
        edge_incidence = Counter(tuple(sorted((face[i - 1], vertex)))
                                 for face in quads for i, vertex in enumerate(face))
        # Maya normalizes the smooth flag on open borders, where there is only one face.
        if (source_creases != result_creases
                or any(source_smoothing[edge] != result_smoothing[edge]
                       for edge, count in edge_incidence.items() if count == 2)
                or _crease_vertices(result) != _crease_vertices(source)
                or _corner_normals(result) != _corner_normals(source)
                or (source.getUVSetNames() and result.currentUVSetName() != source.currentUVSetName())):
            return None
        proof = exact_native_paint(source, result, dimensions, checkpoint)
        if proof is None:
            return None
        edge_loops = _feature_loop_edges(result, loops)
        if len(edge_loops) != len(loops):
            return None
        materials, uv = proof
        quality = dict(feature_flow_retained=True, feature_flow_source_linked=live,
                       feature_flow_loop_count=len(edge_loops), feature_flow_edge_loops=edge_loops,
                       material_review=materials)
        if uv is not None:
            quality["uv_accuracy"] = uv
        output = None
        return result, quality
    except guided.RetopologyCancelled:
        raise
    except (RuntimeError, ValueError):
        return None
    finally:
        if output and cmds.objExists(output):
            cmds.delete(output)
        om.MGlobal.setActiveSelectionList(selection)


def _recover_sparse_features(source, name, *, live, dimensions, checkpoint, influence_fields):
    """Use exact pairing before subdivision when the source native splits cannot drift."""
    import maya_guided_quadrangulation as guided
    from maya_retopology_deformation import DeformationMappingError, attach_driver, capture_driver
    from maya_retopology_quad_recovery import recover_quad_copy, recover_mixed_quad_copy
    from maya_retopology_refinement_validation import _feature_loop_edges, _polygons
    from maya_retopology_triangle_refinement import _verify_feature_loops
    from maya_retopology_uv_validation import exact_native_paint

    shape = source.fullPathName()
    split = shape + ".quadSplit"
    driver = None
    if live:
        # Free-running Maya triangulation could choose a different diagonal in a
        # quad assembled from two different source faces during animation.
        if (cmds.getAttr(split, asString=True) not in ("Left", "Right")
                or cmds.connectionInfo(split, isDestination=True)):
            return None
        driver = capture_driver(source, cmds.listHistory(shape, pruneDagObjects=True) or ())
        if not driver:
            return None
    original_loops = _existing_feature_loops(source, influence_fields, checkpoint)
    if not original_loops:
        return None
    source_normals = _native_corner_normals(source)
    for recover in (recover_quad_copy, recover_mixed_quad_copy):
        output = None
        nodes = ()
        try:
            candidate = recover(source, name, checkpoint=checkpoint)
            if candidate is None:
                continue
            result, quality = candidate
            output = result.fullPathName().rsplit("|", 1)[0]
            quads = _polygons(result)
            surviving = []
            for loop in original_loops:
                try:
                    _verify_feature_loops(quads, (loop,), checkpoint)
                except ValueError:
                    continue
                surviving.append(loop)
            if not surviving:
                continue
            if driver:
                cmds.setAttr(result.fullPathName() + ".quadSplit", cmds.getAttr(split))
                result, nodes, _, _ = attach_driver(
                    output, result, driver, same_vertex_ids=True,
                    checkpoint=lambda: checkpoint("Checking the retained loops on the original rig…")
                )
            proof = exact_native_paint(source, result, dimensions, checkpoint)
            if proof is None or _native_corner_normals(result) != source_normals:
                continue
            edges = _feature_loop_edges(result, surviving)
            if not edges:
                continue
            materials, uv = proof
            quality.update(feature_flow_sparse=True, feature_flow_inherited=True, feature_flow_loop_count=len(edges),
                           feature_flow_edge_loops=edges, feature_flow_sparse_nodes=nodes, material_review=materials)
            if uv is not None:
                quality["uv_accuracy"] = uv
            output, nodes = None, ()
            return result, quality
        except guided.RetopologyCancelled:
            raise
        except (guided._RebuildRejected, DeformationMappingError, ValueError):
            continue
        finally:
            for owned in (*reversed(nodes), output):
                if owned and cmds.objExists(owned):
                    cmds.delete(owned)
    return None


def recover_surface(source, name, *, live, repair, dimensions, checkpoint,
                    feature_flow=False, influence_fields=()):
    from maya_guided_quadrangulation import _mesh
    from maya_retopology_refinement_validation import recover_triangle_refinement, verify_triangle_refinement
    from maya_retopology_sector_surface import recover_sector_surface

    arities = set(source.getVertices()[0])
    if feature_flow and arities == {4} and not repair:
        return _recover_authored_features(source, name, live=live, dimensions=dimensions,
                                          checkpoint=checkpoint, influence_fields=influence_fields)
    if arities != {3}:
        if feature_flow:
            from maya_retopology_mixed_feature_flow import recover_mixed_feature_flow

            if arities == {3, 4} and not repair:
                sparse = _recover_sparse_features(source, name, live=live, dimensions=dimensions,
                                                  checkpoint=checkpoint, influence_fields=influence_fields)
                if sparse is not None:
                    return sparse
            return recover_mixed_feature_flow(source, name, live=live, repair=repair,
                                              dimensions=dimensions, checkpoint=checkpoint,
                                              influence_fields=influence_fields)
        candidate = recover_sector_surface(source, name, live=live, dimensions=dimensions, checkpoint=checkpoint)
        if candidate or live or repair:
            return candidate
        return _native_bake(source, name, checkpoint)
    options = dict(feature_flow=True, influence_fields=influence_fields) if feature_flow else {}
    trial = recover_triangle_refinement(source, name, repair=repair, dimensions=dimensions,
                                        checkpoint=checkpoint, **options)
    if trial is None:
        return None
    result, quality = trial
    certificate = quality.pop("_triangle_refinement_certificate")
    output = result.fullPathName().rsplit("|", 1)[0]
    node = None
    try:
        if live:
            from maya_retopology_indexed_surface import attach_indexed_surface

            checkpoint("Connecting separated surface regions to the original rig…")
            node = attach_indexed_surface(source, result, certificate)
            result = _mesh(output)
            audit = verify_triangle_refinement(source, result, certificate, dimensions, checkpoint)
            if not audit:
                return None
            quality.update(audit, indexed_driver=node)
            if feature_flow:
                from maya_retopology_refinement_validation import _feature_loop_edges

                loops = _feature_loop_edges(result, quality["feature_flow_loops"])
                if not loops:
                    return None
                quality["feature_flow_edge_loops"] = loops
        if quality["local_max_density_ratio_error"] > .05:
            return None
        quality["refinement_source_vertices"] = source.numVertices
        output = node = None
        return result, quality
    finally:
        for owned in (output, node):
            if owned and cmds.objExists(owned):
                cmds.delete(owned)
