"""Aminate's automatic and guided retopology workflows."""

from array import array
from collections import Counter, defaultdict
from hashlib import sha256
from math import isfinite
from pathlib import Path
import shutil
from statistics import median

import maya.api.OpenMaya as om
from maya import cmds
from PySide6 import QtCore, QtWidgets


def selected_mesh():
    selection = om.MGlobal.getActiveSelectionList()
    if selection.length() != 1:
        raise ValueError("Select one polygon mesh.")
    path = selection.getDagPath(0)
    if path.hasFn(om.MFn.kTransform):
        shapes = cmds.listRelatives(
            path.fullPathName(), shapes=True, noIntermediate=True, fullPath=True, type="mesh",
        ) or []
        if len(shapes) != 1:
            raise ValueError("Select a transform with one visible mesh.")
        mesh_selection = om.MSelectionList()
        mesh_selection.add(shapes[0])
        path = mesh_selection.getDagPath(0)
    if not path.hasFn(om.MFn.kMesh):
        raise ValueError("Select one polygon mesh.")
    return om.MFnMesh(path)


def select_component_loop(*, faces=False):
    selection = om.MGlobal.getActiveSelectionList()
    message = "Select one polygon edge to set the loop direction."
    if selection.length() != 1:
        raise ValueError(message)
    try:
        path, component = selection.getComponent(0)
    except TypeError as exc:
        raise ValueError(message) from exc
    if not component.hasFn(om.MFn.kMeshEdgeComponent):
        raise ValueError(message)
    indices = om.MFnSingleIndexedComponent(component).getElements()
    if len(indices) != 1:
        raise ValueError(message)
    shape = path.fullPathName()
    seed = indices[0]
    if faces:
        ring = set(cmds.polySelect(shape, edgeRing=seed, noSelection=True) or ())
        edge_iterator = om.MItMeshEdge(path)
        polygon = om.MItMeshPolygon(path)
        candidates = set()
        for edge in ring:
            edge_iterator.setIndex(edge)
            candidates.update(edge_iterator.getConnectedFaces())
        components = []
        for face in sorted(candidates):
            polygon.setIndex(face)
            edges = polygon.getEdges()
            if len(edges) == 4 and (
                (edges[0] in ring and edges[2] in ring) or
                (edges[1] in ring and edges[3] in ring)
            ):
                components.append(f"{shape}.f[{face}]")
    else:
        loop = cmds.polySelect(shape, edgeLoop=seed, noSelection=True) or ()
        components = [f"{shape}.e[{edge}]" for edge in dict.fromkeys(loop)]
    if not components:
        raise ValueError("No loop follows the selected edge. Try an edge on a quad strip.")
    cmds.select(components, replace=True)
    return len(components)


def write_obj(filename, mesh):
    _, triangles = mesh.getTriangles()
    with filename.open("w", encoding="ascii") as stream:
        for point in mesh.getPoints(om.MSpace.kWorld):
            stream.write(f"v {point.x:.17g} {point.y:.17g} {point.z:.17g}\n")
        vertices = iter(triangles)
        for a, b, c in zip(vertices, vertices, vertices):
            stream.write(f"f {a + 1} {b + 1} {c + 1}\n")


def validate_input(mesh):
    _, indices = mesh.getTriangles()
    corners = iter(indices)
    edges = Counter()
    for a, b, c in zip(corners, corners, corners):
        for start, end in ((a, b), (b, c), (c, a)):
            edges[min(start, end), max(start, end)] += 1
    if not edges:
        raise ValueError("The selected mesh has no faces.")
    nonmanifold = sum(count > 2 for count in edges.values())
    if nonmanifold:
        raise ValueError(
            f"The input has {nonmanifold:,} edges shared by more than two faces. "
            "Clean up non-manifold geometry before running Retop Tool."
        )


def read_quad_obj(filename):
    points, faces = [], []
    with Path(filename).open(encoding="utf-8-sig") as stream:
        for line in stream:
            keys = line.partition("#")[0].split()
            if keys[:1] == ["v"]:
                points.append(tuple(map(float, keys[1:4])))
            elif keys[:1] == ["f"]:
                ids = [int(key.split("/")[0]) for key in keys[1:]]
                if 0 in ids:
                    raise ValueError("OBJ vertex indices start at 1.")
                faces.append([i - 1 if i > 0 else len(points) + i for i in ids])
    if any(len(point) != 3 or not all(map(isfinite, point)) for point in points):
        raise ValueError("OBJ vertices must have three finite coordinates.")
    if not faces or any(len(set(face)) != 4 or len(face) != 4 or
                        min(face) < 0 or max(face) >= len(points) for face in faces):
        raise ValueError("The selected OBJ must contain a non-empty all-quad mesh.")
    return points, faces


def create_mesh(name, points, counts, indices):
    result = cmds.createNode("transform", name=name, skipSelect=True)
    try:
        parents = om.MSelectionList()
        parents.add(result)
        shape = om.MFnMesh().create(
            points, counts, indices, parent=parents.getDependNode(0),
        )
        cmds.sets(om.MFnDagNode(shape).fullPathName(), edit=True, forceElement="initialShadingGroup")
    except Exception:
        cmds.delete(result)
        raise
    return result


def import_quad_obj(filename, name):
    points, faces = read_quad_obj(filename)
    cmds.undoInfo(openChunk=True, chunkName="Retop Tool")
    try:
        result = create_mesh(name, [om.MPoint(*point) for point in points],
                             [4] * len(faces), [index for face in faces for index in face])
        cmds.select(result, replace=True)
    finally:
        cmds.undoInfo(closeChunk=True)
    return len(faces)


def transfer_appearance(source, result, transform, *, repair_splits=False):
    from maya_guided_quadrangulation import (
        _copy_texture_uv_links, _mesh, _project_face_materials, _uv_layout,
    )
    from maya_retopology_uv import repair_projected_uv_splits, restore_uv_cuts

    _project_face_materials(source, result)
    source_sets = [name for name in source.getUVSetNames() if source.numUVs(name)]
    if not source_sets:
        return []

    cmds.transferAttributes(
        source.fullPathName(), result.fullPathName(), transferUVs=2,
        transferPositions=0, transferNormals=0, transferColors=0,
        sampleSpace=0, searchMethod=3,
    )
    cmds.delete(transform, constructionHistory=True)
    result = _mesh(transform)
    output_shape = result.fullPathName()
    review = []
    for name in source_sets:
        if name not in result.getUVSetNames() or not result.numUVs(name):
            review.append(name)
            continue
        if repair_splits:
            repair_projected_uv_splits(source, result, name)
        restore_uv_cuts(source, result, name)
        mapped, islands, _ = _uv_layout(result, name)
        _, source_islands, _ = _uv_layout(source, name)
        if mapped < result.numPolygons or islands != source_islands:
            review.append(name)
    if source.currentUVSetName() in result.getUVSetNames():
        cmds.polyUVSet(output_shape, currentUVSet=True, uvSet=source.currentUVSetName())
    _copy_texture_uv_links(source, output_shape)
    return review


def selected_guide_edges():
    selection = om.MGlobal.getActiveSelectionList()
    path = None
    edges = set()
    for index in range(selection.length()):
        try:
            current, component = selection.getComponent(index)
        except TypeError as exc:
            raise ValueError("Select guide edges on one polygon mesh.") from exc
        if not component.hasFn(om.MFn.kMeshEdgeComponent) or (path is not None and path != current):
            raise ValueError("Select guide edges on one polygon mesh.")
        path = current
        edges.update(om.MFnSingleIndexedComponent(component).getElements())
    if not edges:
        raise ValueError("Select the edges you want to use as guides.")
    return path, edges


def guide_set(path):
    shape = path.fullPathName()
    sets = cmds.listConnections(shape + ".message", source=False, destination=True,
                                plugs=True, type="objectSet") or []
    return next((plug.rsplit(".", 1)[0] for plug in sets
                 if plug.endswith(".aminateGuideMesh")), None)


def guide_topology(path):
    counts, vertices = om.MFnMesh(path).getVertices()
    digest = sha256(array("i", counts).tobytes())
    digest.update(array("i", vertices).tobytes())
    return digest.hexdigest()


def saved_guide_edges(path):
    node = guide_set(path)
    if node is None:
        return set()
    if cmds.getAttr(node + ".aminateGuideTopology") != guide_topology(path):
        raise ValueError("The source topology changed. Clear the guides and mark them again.")
    members = om.MFnSet(om.MSelectionList().add(node).getDependNode(0)).getMembers(False)
    edges = set()
    for index in range(members.length()):
        member, component = members.getComponent(index)
        if member != path or not component.hasFn(om.MFn.kMeshEdgeComponent):
            raise ValueError("Guide marks no longer match this mesh. Clear them and mark again.")
        edges.update(om.MFnSingleIndexedComponent(component).getElements())
    return edges


def save_guide_edges(path, selected):
    if path.isInstanced():
        raise ValueError("Mark guides on a unique mesh. Duplicate the instance first.")
    mesh = om.MFnMesh(path)
    edges = saved_guide_edges(path) | set(selected)
    list(edge_paths(mesh, edges))
    node = guide_set(path)
    shape = path.fullPathName()
    cmds.undoInfo(openChunk=True, chunkName="Mark Guide Edges")
    try:
        if node is None:
            node = cmds.sets(empty=True, name="aminateRetopGuides")
            try:
                cmds.addAttr(node, longName="aminateGuideMesh", attributeType="message")
                cmds.addAttr(node, longName="aminateGuideTopology", dataType="string")
                cmds.setAttr(node + ".aminateGuideTopology", guide_topology(path), type="string")
                cmds.connectAttr(shape + ".message", node + ".aminateGuideMesh")
                cmds.sets([f"{shape}.e[{edge}]" for edge in sorted(edges)], add=node)
            except Exception:
                cmds.delete(node)
                raise
        else:
            cmds.sets([f"{shape}.e[{edge}]" for edge in sorted(selected)], add=node)
    finally:
        cmds.undoInfo(closeChunk=True)
    return len(edges)


def edge_paths(mesh, edges):
    endpoints = {edge: mesh.getEdgeVertices(edge) for edge in edges}
    incident = defaultdict(set)
    for edge, vertices in endpoints.items():
        for vertex in vertices:
            incident[vertex].add(edge)
    if any(len(neighbours) > 2 for neighbours in incident.values()):
        raise ValueError("Guide edges must form separate paths or loops. Remove branching marks.")
    remaining = set(edges)
    while remaining:
        pending = [remaining.pop()]
        path = []
        tips = set()
        while pending:
            edge = pending.pop()
            path.append(edge)
            for vertex in endpoints[edge]:
                neighbours = incident[vertex]
                if len(neighbours) == 1:
                    tips.add(vertex)
                unseen = remaining.intersection(neighbours)
                remaining.difference_update(unseen)
                pending.extend(unseen)
        yield path, tips


class GuideMatchError(ValueError):
    """A disposable guided result did not pass validation."""


def match_guide_paths(source, output, guides):
    from maya_guided_quadrangulation import _cycles, _distance_sq, _segments, verified_face_loop

    source_points = source.getPoints(om.MSpace.kWorld)
    output_points = output.getPoints(om.MSpace.kWorld)
    output_segments = _segments(output, output_points, range(output.numEdges))
    edge_spacing = median(a.distanceTo(b) for a, b in output_segments)
    matched = set()
    face_loops = 0
    errors = []
    for index, (path, tips) in enumerate(guides, 1):
        segments = _segments(source, source_points, path)
        tolerance = min(median(a.distanceTo(b) for a, b in segments) * 0.3, edge_spacing * 0.35)
        limit = tolerance ** 2
        positions = [point for segment in segments for point in segment]
        bounds = [(min(p[axis] for p in positions) - tolerance,
                   max(p[axis] for p in positions) + tolerance) for axis in range(3)]

        def samples(segment):
            a, b = segment
            return (a, a + (b - a) * 0.5, b)

        candidates = []
        seeds = []
        for edge, segment in enumerate(output_segments):
            if edge in matched:
                continue
            first, midpoint, last = samples(segment)
            if not all(low <= midpoint[axis] <= high for axis, (low, high) in enumerate(bounds)):
                continue
            distance = _distance_sq(midpoint, segments)
            if distance > limit:
                continue
            if not tips:
                seeds.append((distance, edge))
            if all(_distance_sq(point, segments) <= limit for point in (first, last)):
                candidates.append(edge)

        def closed_paths():
            traced = set()
            for _, seed in sorted(seeds):
                if seed in traced:
                    continue
                loop = tuple(dict.fromkeys(cmds.polySelect(
                    output.fullPathName(), edgeLoop=seed, noSelection=True,
                ) or ()))
                traced.update(loop or (seed,))
                if loop and not matched.intersection(loop) and len(_cycles(output, loop)) == 1:
                    yield loop, ()

        if tips:
            try:
                paths = list(edge_paths(output, candidates))
            except ValueError:
                paths = []
        else:
            paths = closed_paths()
        for edges, output_tips in paths:
            if len(tips) != len(output_tips):
                continue
            if any(not any(source_points[tip].distanceTo(output_points[end]) <= tolerance
                           for end in output_tips) for tip in tips):
                continue
            rebuilt = [output_segments[edge] for edge in edges]
            reverse_error = max(_distance_sq(point, segments)
                                for segment in rebuilt for point in samples(segment))
            if reverse_error > limit:
                continue
            forward_error = max(_distance_sq(point, rebuilt)
                                for segment in segments for point in samples(segment))
            if forward_error > limit:
                continue
            if not verified_face_loop(output.fullPathName(), edges, allow_open=bool(tips)):
                continue
            face_loops += 1
            matched.update(edges)
            errors.append({"distance": max(forward_error, reverse_error) ** .5,
                           "tolerance": tolerance, "output_edges": len(edges)})
            break
        else:
            requirement = "quad face loop" if not tips else "continuous quad strip"
            raise GuideMatchError(f"Maya could not verify a {requirement} for guide {index}.")
    return sorted(matched), face_loops, errors


def solve_retop_copy(mesh, name, target, guides, guide_pairs, hard_pairs, progress):
    from maya_guided_quadrangulation import _mesh
    from maya_retopology_global_flow import _tag_edges

    _, indices = mesh.getTriangles()
    result = create_mesh(name, mesh.getPoints(om.MSpace.kWorld),
                         [3] * (len(indices) // 3), indices)
    try:
        working = _mesh(result)
        edges = list(range(working.numEdges))
        working.setEdgeSmoothings(edges, [
            tuple(sorted(working.getEdgeVertices(edge))) not in hard_pairs for edge in edges
        ])
        working.cleanupEdgeSmoothing()
        working.updateSurface()
        tag = _tag_edges(working, guide_pairs, cmds)
        if progress is not None:
            progress(f"Maya is remeshing at a {target:,}-face target…", 2, 5)
        cmds.polyRetopo(
            result, constructionHistory=True, replaceOriginal=True,
            targetFaceCount=target, targetFaceCountTolerance=20,
            preserveHardEdges=bool(hard_pairs), preprocessMesh=not guides,
            useFeatureTags=bool(tag), featureTags=tag,
        )
        if progress is not None:
            progress("Checking the quad result…", 3, 5)
        cmds.delete(result, constructionHistory=True)
        output = _mesh(result)
        counts, _ = output.getVertices()
        if not len(counts) or set(counts) != {4}:
            error = GuideMatchError if guides else ValueError
            raise error("Maya did not produce an all-quad mesh.")
        verified = match_guide_paths(mesh, output, guides) if guides else ([], 0, [])
        return result, output, len(counts), verified
    except Exception:
        cmds.delete(result)
        raise


def guided_targets(requested, source_faces):
    """Search from the requested density with a bounded geometric ladder."""
    ceiling = min(500000, max(requested * 2, source_faces))
    target = requested
    for _ in range(7):
        yield target
        if target >= ceiling:
            return
        target = min(ceiling, (target * 5 + 3) // 4)


def quad_count_rank(count, requested):
    return abs(count - requested), count


def bounded_guided_targets(requested, source_faces, accepted):
    """Try the density ladder and at most three extra midpoints."""
    coarse = guided_targets(requested, source_faces)
    tried = list(dict.fromkeys((next(coarse), max(16, requested * 7 // 8), *coarse)))
    yield from tried
    for _ in range(3):
        anchor = min(accepted, key=lambda trial: quad_count_rank(trial[1], requested))[0] if accepted else requested
        ordered = sorted(tried)
        intervals = [(low, high) for low, high in zip(ordered, ordered[1:]) if high - low > 1]
        if not intervals:
            return
        low, high = min(intervals, key=lambda span: (
            max(span[0] - anchor, anchor - span[1], 0), span[0] - span[1],
        ))
        midpoint = (low + high) // 2
        tried.append(midpoint)
        yield midpoint


def check_guided_candidate(source, output, rims, shells, dimensions, *, certified=False):
    from maya_guided_quadrangulation import (
        _check_opening_contours, _check_protected_surface, _mesh_issues, _open_rims, uv_review,
    )
    from maya_retopology_uv_validation import check_candidate, describe_error

    path = output.fullPathName()
    if any(_mesh_issues(path).values()):
        raise GuideMatchError("The mesh has non-manifold or overlapping components.")
    if cmds.polyEvaluate(path, shell=True) != shells:
        raise GuideMatchError("The number of mesh shells changed.")
    rebuilt_rims = _open_rims(output, require_cycles=True)
    if len(rebuilt_rims) != len(rims):
        raise GuideMatchError("The number of mesh openings changed.")
    _, issues = uv_review(source.fullPathName(), path, compare_seams=not certified)
    if issues:
        raise GuideMatchError(issues[0])
    if certified:
        return
    _check_opening_contours(source, output, rims, rebuilt_rims)
    _check_protected_surface(source, output)
    if dimensions.resolutions:
        paint = check_candidate(source, output, dimensions, None)
        issue = describe_error(paint)
        if issue:
            raise GuideMatchError(issue)


def run_instant_retop(target, progress=None, *, report=None, guide_path=None, guide_edges=(),
                      bounded_search=False):
    from maya_guided_quadrangulation import _mesh, _open_rims, _RebuildRejected

    if progress is not None:
        progress("Checking the selected mesh…", 0, 5)
    mesh = om.MFnMesh(guide_path) if guide_path is not None else selected_mesh()
    validate_input(mesh)
    guides = list(edge_paths(mesh, guide_edges))
    bounded_search = bool(guides and bounded_search)
    guide_pairs = {tuple(sorted(mesh.getEdgeVertices(edge))) for edge in guide_edges}
    name = mesh.name().rsplit("|", 1)[-1].rsplit(":", 1)[-1]
    selection = om.MGlobal.getActiveSelectionList()
    source_transform = mesh.fullPathName().rsplit("|", 1)[0]
    rotate_pivot = cmds.xform(source_transform, query=True, worldSpace=True, rotatePivot=True)
    scale_pivot = cmds.xform(source_transform, query=True, worldSpace=True, scalePivot=True)
    hard_pairs = {
        tuple(sorted(mesh.getEdgeVertices(edge))) for edge in range(mesh.numEdges)
        if not mesh.isEdgeSmooth(edge)
    }
    if progress is not None:
        progress("Preparing a separate mesh…", 1, 5)
    if guides:
        from maya_retopology_uv_validation import texture_dimensions

        rims = _open_rims(mesh, require_cycles=True)
        shells = cmds.polyEvaluate(mesh.fullPathName(), shell=True)
        dimensions = texture_dimensions(mesh)
        if dimensions.issues:
            raise ValueError("Cannot verify the source textures. " + str(dimensions.issues))
    cmds.undoInfo(openChunk=True, chunkName="Instant Retop")
    result = None
    winner = None
    try:
        suffix = "_guidedRetop" if guides else "_instantRetop"
        rejected = []
        accepted = []
        preserved_layout = False
        if bounded_search:
            targets = bounded_guided_targets(target, mesh.numPolygons, accepted)
        else:
            targets = guided_targets(target, mesh.numPolygons) if guides else (target,)
        for attempt_target in targets:
            try:
                result, output, count, verified = solve_retop_copy(
                    mesh, name + suffix, attempt_target, guides, guide_pairs, hard_pairs, progress,
                )
                if progress is not None:
                    progress("Transferring UVs and materials…", 4, 5)
                review = transfer_appearance(mesh, output, result, repair_splits=bool(guides))
                if guides:
                    output = _mesh(result)
                    if progress is not None:
                        progress("Verifying UVs, openings and surface…", 4, 5)
                    check_guided_candidate(mesh, output, rims, shells, dimensions)
            except (GuideMatchError, _RebuildRejected) as error:
                if not guides:
                    raise
                rejected.append((attempt_target, str(error)))
                if result:
                    cmds.delete(result)
                    result = None
                continue
            accepted.append((attempt_target, count))
            if winner is None or quad_count_rank(count, target) < quad_count_rank(winner[1], target):
                if winner is not None:
                    cmds.delete(winner[0])
                winner = (result, count, verified, review, attempt_target)
            else:
                cmds.delete(result)
            result = None
            if not bounded_search or count == target:
                break
        if winner is not None:
            result, count, verified, review, attempt_target = winner
        else:
            from maya_retopology_preservation import recover_surface

            def preserving(message="Building a surface-preserving quad layout…"):
                if progress is not None:
                    progress(message, 4, 5)

            preserving()
            recovered = None
            if any(tips for _, tips in guides):
                from maya_retopology_quad_recovery import recover_open_guide_pairs
                from maya_retopology_sector_surface import recover_sector_surface

                paired = recover_open_guide_pairs(mesh, name + "_guidePairs", guide_pairs, preserving)
                if paired is not None:
                    paired_mesh, _ = paired
                    try:
                        recovered = recover_sector_surface(paired_mesh, name + suffix, live=False,
                                                           dimensions=dimensions, checkpoint=preserving)
                        if recovered is not None:
                            candidate, _ = recovered
                            result = candidate.fullPathName().rsplit("|", 1)[0]
                            try:
                                match_guide_paths(mesh, candidate, guides)
                                check_guided_candidate(mesh, candidate, rims, shells, dimensions, certified=True)
                            except GuideMatchError:
                                cmds.delete(result)
                                result = None
                                recovered = None
                    finally:
                        cmds.delete(paired_mesh.fullPathName().rsplit("|", 1)[0])
            if recovered is None:
                recovered = recover_surface(mesh, name + suffix, live=False, repair=False,
                                            dimensions=dimensions, checkpoint=preserving)
            if recovered is None:
                raise GuideMatchError(
                    f"No guided result passed through the {attempt_target:,}-face target. "
                    f"Last issue: {rejected[-1][1]}"
                )
            output, _ = recovered
            result = output.fullPathName().rsplit("|", 1)[0]
            count = output.numPolygons
            if not count or set(output.getVertices()[0]) != {4}:
                raise GuideMatchError("The surface-preserving result was not all quads.")
            verified = match_guide_paths(mesh, output, guides)
            check_guided_candidate(mesh, output, rims, shells, dimensions, certified=True)
            review = []
            attempt_target = None
            preserved_layout = True
        matched, face_loops, guide_errors = verified
        if progress is not None:
            progress("Restoring source pivots…", 4, 5)
        cmds.xform(result, worldSpace=True, preserve=True, rotatePivot=rotate_pivot)
        cmds.xform(result, worldSpace=True, preserve=True, scalePivot=scale_pivot)
        if matched:
            shape = _mesh(result).fullPathName()
            cmds.select([f"{shape}.e[{edge}]" for edge in matched], replace=True)
        else:
            cmds.select(result, replace=True)
        if report is not None:
            report["uv_review"] = review
            report["guides_matched"] = len(guides)
            report["face_loops"] = face_loops
            report["guide_errors"] = guide_errors
            report["solve_target"] = attempt_target
            report["rejected_targets"] = rejected
            report["preserved_layout"] = preserved_layout
            report["accepted_targets"] = accepted
            report["bounded_search"] = bounded_search
        if progress is not None:
            progress("Quad mesh ready.", 5, 5)
        return count
    except Exception:
        for node in {result, winner[0] if winner else None} - {None}:
            if cmds.objExists(node):
                cmds.delete(node)
        om.MGlobal.setActiveSelectionList(selection)
        raise
    finally:
        cmds.undoInfo(closeChunk=True)


def instant_meshes_executable():
    tools = Path(cmds.internalVar(userScriptDir=True)) / "AminateRetopTool"
    candidate = tools / "Instant Meshes.exe"
    if candidate.is_file():
        return str(candidate)
    local = QtCore.QStandardPaths.writableLocation(
        QtCore.QStandardPaths.StandardLocation.GenericDataLocation,
    )
    if local:
        candidate = Path(local) / "Aminate" / "RetopTool" / "Instant Meshes.exe"
        if candidate.is_file():
            return str(candidate)
    return shutil.which("Instant Meshes") or shutil.which("instant-meshes") or ""


class RetopPanel(QtWidgets.QWidget):
    def __init__(self, parent):
        super().__init__(parent)
        self.setObjectName("aminateRetopTool")
        self.guide_path = None
        layout = QtWidgets.QVBoxLayout(self)
        self.status = QtWidgets.QLabel()
        self.status.setWordWrap(True)

        automatic, form = self.group("Instant Retop · Maya")
        self.target = QtWidgets.QSpinBox()
        self.target.setRange(16, 500000)
        self.target.setValue(5000)
        form.addRow("Starting target", self.target)
        self.auto_button = QtWidgets.QPushButton("Run Instant Retop")
        self.auto_button.clicked.connect(self.run_auto)
        form.addRow(self.auto_button)
        layout.addWidget(automatic)

        guided, form = self.group("Guided Retop")
        instructions = QtWidgets.QLabel("Select edges where you want the new edge flow.")
        instructions.setWordWrap(True)
        form.addRow(instructions)
        mark = QtWidgets.QPushButton("Mark Guide Edges")
        mark.clicked.connect(self.mark_guides)
        form.addRow(mark)
        self.guide_count = QtWidgets.QLabel("Guide marks are saved with the scene.")
        form.addRow(self.guide_count)
        self.bounded_search = QtWidgets.QCheckBox("Search for closest quad count")
        self.bounded_search.setToolTip("Try more targets and keep the passing result closest to the requested quad count.")
        form.addRow(self.bounded_search)
        self.guided_button = QtWidgets.QPushButton("Remesh with Guides")
        self.guided_button.clicked.connect(lambda: self.run_auto(guided=True))
        form.addRow(self.guided_button)
        self.clear_guides_button = QtWidgets.QPushButton("Clear Guides")
        self.clear_guides_button.clicked.connect(self.clear_guides)
        form.addRow(self.clear_guides_button)
        layout.addWidget(guided)

        loops, form = self.group("Loop Selection")
        hint = QtWidgets.QLabel("Select one edge to set the loop direction.")
        hint.setWordWrap(True)
        form.addRow(hint)
        edge_loop = QtWidgets.QPushButton("Select Edge Loop")
        edge_loop.clicked.connect(lambda: self.select_loop(faces=False))
        form.addRow(edge_loop)
        face_loop = QtWidgets.QPushButton("Select Face Loop")
        face_loop.clicked.connect(lambda: self.select_loop(faces=True))
        form.addRow(face_loop)
        layout.addWidget(loops)

        layout.addWidget(self.status)
        layout.addStretch()

    def group(self, title):
        group = QtWidgets.QGroupBox(title)
        return group, QtWidgets.QFormLayout(group)

    def run_auto(self, *, guided=False):
        if not self.auto_button.isEnabled():
            return
        self.auto_button.setEnabled(False)
        self.guided_button.setEnabled(False)
        try:
            from maya_aminate_ui import OperationProgress

            self.status.clear()
            target = self.target.value()
            details = {}
            options = self.guide_options() if guided else {}
            with OperationProgress.for_operation(
                self, "Guided Retop" if guided else "Instant Retop", "Checking the selected mesh…",
            ) as report:
                count = run_instant_retop(
                    target, progress=report, report=details,
                    bounded_search=guided and self.bounded_search.isChecked(), **options,
                )
            message = f"Created a separate mesh with {count:,} quads."
            if guided:
                message += f" Matched and selected {details['guides_matched']} guide paths."
                if details["face_loops"]:
                    message += f" Verified {details['face_loops']} adjacent quad strips."
                if details["bounded_search"]:
                    attempts = len(details["accepted_targets"]) + len(details["rejected_targets"])
                    message += (f" Requested {target:,}. Closest verified result found: "
                                f"{count:,} quads ({attempts} targets tried).")
                    if details["preserved_layout"]:
                        message += " Used the surface-preserving layout."
                elif details["preserved_layout"]:
                    message += (f" Started at {target:,}. The {count:,}-quad surface-preserving "
                                "result was the first to pass the checks.")
                elif details["solve_target"] != target:
                    message += (f" Started at {target:,}. The {details['solve_target']:,}-face target "
                                "was the first to pass the checks.")
            if details["uv_review"]:
                message += " Check UV seams or missing UVs in " + ", ".join(details["uv_review"]) + "."
            self.status.setText(message)
        except (ValueError, RuntimeError) as exc:
            self.status.setText(str(exc))
        finally:
            self.auto_button.setEnabled(True)
            self.guided_button.setEnabled(True)

    def mark_guides(self):
        try:
            path, selected = selected_guide_edges()
            count = save_guide_edges(path, selected)
            self.guide_path = path
            self.guide_count.setText(f"{count:,} guide edges marked")
            self.status.clear()
        except (ValueError, RuntimeError) as exc:
            self.status.setText(str(exc))

    def guide_source(self):
        if om.MGlobal.getActiveSelectionList().length():
            return selected_mesh().getPath()
        if self.guide_path is None or not self.guide_path.isValid():
            raise ValueError("Select the source mesh with saved guide edges.")
        return self.guide_path

    def guide_options(self):
        path = self.guide_source()
        edges = saved_guide_edges(path)
        if not edges:
            raise ValueError("Select source edges and click Mark Guide Edges first.")
        self.guide_path = path
        self.guide_count.setText(f"{len(edges):,} guide edges marked")
        return {"guide_path": path, "guide_edges": tuple(sorted(edges))}

    def clear_guides(self):
        try:
            node = guide_set(self.guide_source())
            if node:
                cmds.delete(node)
            self.guide_path = None
            self.guide_count.setText("No guide edges marked")
            self.status.clear()
        except (ValueError, RuntimeError) as exc:
            self.status.setText(str(exc))

    def select_loop(self, *, faces):
        try:
            count = select_component_loop(faces=faces)
        except (ValueError, RuntimeError) as exc:
            self.status.setText(str(exc))
        else:
            self.status.setText(f"Selected {count:,} {'faces' if faces else 'edges'}.")


def build_panel(parent):
    return RetopPanel(parent)
