"""Guided, non-destructive Maya retopology with local edge-loop checks."""

from array import array
from bisect import bisect_left, bisect_right
from collections import defaultdict
from contextlib import ExitStack
from dataclasses import dataclass, replace
from heapq import heappop, heappush
import hashlib
from itertools import product
import json
import math
import time
from pathlib import Path
from statistics import median

import maya.api.OpenMaya as om
import maya.api.OpenMayaAnim as oma
import maya.cmds as cmds

from aminate_bend_mesh import audit_quad_flow, quad_is_distorted, refine, repair_triangles, repaired_band, reroute_quad_pairs
from aminate_mouth_retopology import rebuild_mouth_wall
from aminate_tapered_retopology import select_tapered_layouts, tapered_layout_options
from aminate_tube_retopology import _shells, build_tubes
from maya_quad_texture_review import preview_texture, show_result_textures
from maya_retopology_uv import repair_projected_uv_splits, repair_uv_collapses, repair_uv_folds, restore_uv_cuts
from maya_retopology_uv_validation import check_candidate, describe_error, texture_dimensions


_BAND_COLORS = (
    (0.16, 0.68, 0.90), (0.94, 0.56, 0.19), (0.45, 0.80, 0.38),
    (0.79, 0.44, 0.80), (0.95, 0.78, 0.32), (0.35, 0.78, 0.72),
)
_GUIDE_EDGE_PINK = (1.0, 20 / 255, 147 / 255)
_RETOPOLOGY_SOURCE_ATTR = "aminateRetopologySource"
_RETOPOLOGY_MEASUREMENTS_ATTR = "aminateRetopologyMeasurements"


@dataclass(frozen=True)
class BendZone:
    mesh_id: str
    topology: str
    faces: tuple
    boundaries: tuple
    kind: str = "bend"
    marked_edges: tuple = ()


@dataclass(frozen=True)
class MouthCorners:
    mesh_id: str
    topology: str
    vertices: tuple


class MeshNeedsCleanup(ValueError):
    """The source must pass Maya's geometry checks before retopology."""


class RetopologyCancelled(RuntimeError):
    """Cancellation at a safe stage boundary; never retry this operation."""


def _mesh(path):
    selection = om.MSelectionList()
    selection.add(path)
    dag = selection.getDagPath(0)
    if not dag.node().hasFn(om.MFn.kMesh):
        dag.extendToShape()
    return om.MFnMesh(dag)


def _topology(mesh):
    counts, vertices = mesh.getVertices()
    digest = hashlib.sha256()
    for values in (counts, vertices):
        digest.update(len(values).to_bytes(8, "little"))
        digest.update(array("I", values).tobytes())
    return digest.hexdigest()


def _selected_mesh():
    shapes = set()
    for item in cmds.ls(selection=True, long=True, objectsOnly=True) or []:
        if cmds.nodeType(item) == "mesh":
            shapes.add(item)
        else:
            shapes.update(cmds.listRelatives(item, shapes=True, noIntermediate=True, fullPath=True, type="mesh") or [])
    if len(shapes) != 1:
        raise ValueError("Select one polygon mesh or its faces or edges.")
    path = shapes.pop()
    mesh = _mesh(path)
    if mesh.isIntermediateObject or mesh.getPath().isInstanced():
        raise ValueError("Select a non-instanced, visible polygon shape.")
    return path


def _retopology_source(shape):
    """Resolve a quad copy back to its original mesh, including after DAG renames."""
    attribute = f"{shape}.{_RETOPOLOGY_SOURCE_ATTR}"
    if not cmds.objExists(attribute):
        return shape
    connection = om.MSelectionList().add(attribute).getPlug(0).connectedTo(True, False)
    if len(connection) == 1:
        node = connection[0].node()
        if node.hasFn(om.MFn.kMesh):
            source = om.MDagPath.getAPathTo(node)
            if not source.isInstanced() and not om.MFnMesh(source).isIntermediateObject:
                return source.fullPathName()
    raise ValueError("The source for this quad copy is unavailable. Select the original mesh.")


def _cycles(mesh, edges):
    """Return edge components only when each is a simple closed cycle."""
    neighbours = defaultdict(list)
    for edge in edges:
        first, second = mesh.getEdgeVertices(edge)
        neighbours[first].append(edge)
        neighbours[second].append(edge)
    if any(len(incident) != 2 for incident in neighbours.values()):
        return ()
    remaining = set(edges)
    cycles = []
    while remaining:
        first_edge = min(remaining)
        current_edge = first_edge
        _, vertex = mesh.getEdgeVertices(current_edge)
        cycle = []
        while current_edge in remaining:
            remaining.remove(current_edge)
            cycle.append(current_edge)
            next_edge = next(edge for edge in neighbours[vertex] if edge != current_edge)
            ends = mesh.getEdgeVertices(next_edge)
            vertex = ends[1] if ends[0] == vertex else ends[0]
            current_edge = next_edge
        if current_edge != first_edge or len(cycle) < 3:
            return ()
        cycles.append(tuple(cycle))
    return tuple(cycles)


def _open_rims(mesh, *, require_cycles=False):
    edges = om.MItMeshEdge(mesh.getPath())
    boundary = []
    while not edges.isDone():
        if edges.onBoundary():
            boundary.append(edges.index())
        edges.next()
    loops = _cycles(mesh, boundary)
    if require_cycles and boundary and not loops:
        raise _OpeningsChanged("The mesh has a branching or incomplete open boundary.")
    return loops


def capture_bend_zone(*, allow_rough=False, kind="bend"):
    shape = _selected_mesh()
    components = cmds.filterExpand(selectionMask=34, expand=True, fullPath=True) or []
    faces = {int(component.rsplit("[", 1)[1][:-1]) for component in components}
    edge_components = cmds.filterExpand(selectionMask=32, expand=True, fullPath=True) or []
    edges = tuple(sorted({int(component.rsplit("[", 1)[1][:-1]) for component in edge_components}))
    if edges:
        iterator = om.MItMeshEdge(_mesh(shape).getPath())
        for edge in edges:
            iterator.setIndex(edge)
            faces.update(iterator.getConnectedFaces())
    if not faces:
        message = ("Select a few faces or edges near the joint." if allow_rough else
                   "Select a complete band of faces or an edge loop around the bend.")
        raise ValueError(message if kind == "bend" else "Select a few faces or edges touching one eyelid or lip rim.")
    return replace(_bend_zone(shape, faces, allow_rough=allow_rough), kind=kind, marked_edges=edges)


def capture_mouth_corners():
    shape = _selected_mesh()
    components = cmds.filterExpand(selectionMask=31, expand=True, fullPath=True) or []
    vertices = tuple(sorted({int(item.rsplit("[", 1)[1][:-1]) for item in components}))
    if len(vertices) != 2:
        raise ValueError("Select one vertex at each corner of the mouth.")
    return MouthCorners(cmds.ls(shape, uuid=True)[0], _topology(_mesh(shape)), vertices)


def _bend_zone(shape, faces, *, allow_rough=False):
    mesh = _mesh(shape)
    iterator = om.MItMeshPolygon(mesh.getPath())
    edge_faces = defaultdict(list)
    vertices = set()
    for face in faces:
        iterator.setIndex(face)
        vertices.update(iterator.getVertices())
        for edge in iterator.getEdges():
            edge_faces[edge].append(face)

    adjacency = defaultdict(set)
    for adjacent in edge_faces.values():
        for face in adjacent:
            adjacency[face].update(adjacent)
    pending = [min(faces)]
    visited = set()
    while pending:
        face = pending.pop()
        if face not in visited:
            visited.add(face)
            pending.extend(adjacency[face] - visited)

    boundaries = _cycles(mesh, [edge for edge, adjacent in edge_faces.items() if len(adjacent) == 1])
    if visited != faces or len(boundaries) != 2 or len(vertices) - len(edge_faces) + len(faces) != 0:
        if not allow_rough:
            raise ValueError("The selection must wrap all the way around one joint, with two closed borders.")
        boundaries = ()
    return BendZone(cmds.ls(shape, uuid=True)[0], _topology(mesh), tuple(sorted(faces)), boundaries)


def _zone_mesh(zone):
    paths = cmds.ls(zone.mesh_id, long=True) or []
    if len(paths) != 1 or _topology(_mesh(paths[0])) != zone.topology:
        raise ValueError("The marked mesh changed. Mark the bend again.")
    return paths[0]


def _complete_bend_band(shape, zone, *, mouth_corners=None):
    """Close small holes in a marked band before tracing its support rings."""
    if zone.kind == "lips" and mouth_corners is not None:
        return _closed_lip_band(shape, zone, mouth_corners)
    if zone.boundaries:
        return zone
    if zone.kind != "bend":
        return _facial_rim_band(shape, zone)
    mesh = _mesh(shape)
    polygon = om.MItMeshPolygon(mesh.getPath())
    edge = om.MItMeshEdge(mesh.getPath())
    faces = set(zone.faces)
    for _ in range(2):
        adjacent_count = defaultdict(int)
        for face in faces:
            polygon.setIndex(face)
            for index in polygon.getEdges():
                edge.setIndex(index)
                connected = edge.getConnectedFaces()
                if len(connected) == 2:
                    for neighbour in connected:
                        if neighbour not in faces:
                            adjacent_count[neighbour] += 1
        additions = {face for face, count in adjacent_count.items() if count >= 2}
        if not additions:
            break
        for face in sorted(additions, key=lambda face: (-adjacent_count[face], face)):
            closed = _bend_zone(shape, faces | {face}, allow_rough=True)
            if closed.boundaries:
                return closed
        faces.update(additions)
        closed = _bend_zone(shape, faces, allow_rough=True)
        if closed.boundaries:
            return closed
    band = _infer_bend_band(shape, zone)
    if band:
        return band
    raise ValueError("Aminate couldn't trace a closed band there. Mark a few more faces around the joint.")


def _facial_rim_band(shape, zone):
    """Expand a rough facial mark only on the rim it actually touches."""
    mesh = _mesh(shape)
    corners = {v for face in zone.faces for v in mesh.getPolygonVertices(face)}
    matches = []
    for rim in _open_rims(mesh):
        vertices = {v for index in rim for v in mesh.getEdgeVertices(index)}
        if vertices & corners:
            matches.append((rim, vertices))
    if len(matches) == 1:
        rim, vertices = matches[0]
        iterator = om.MItMeshVertex(mesh.getPath())
        faces = set()
        for vertex in vertices:
            iterator.setIndex(vertex)
            faces.update(iterator.getConnectedFaces())
        band = _bend_zone(shape, faces, allow_rough=True)
        if band.boundaries and any(set(border) == set(rim) for border in band.boundaries):
            return replace(band, kind=zone.kind)
    if zone.kind == "lips":
        raise ValueError("Mark faces at the mouth opening, or set two mouth corners and mark faces on the lips.")
    raise ValueError("Mark one opening rim, or select a complete band or loop around a closed lid crease.")


def _lip_path(neighbours, profile, corners, side, radius, excluded):
    """Trace one side of the mouth on the existing mesh edges."""
    start, end = corners
    weights = {}
    for vertex, (along, across, forward, arch, depth) in profile.items():
        if vertex in excluded or abs(along) > 1.08 or side * across < -0.035:
            continue
        if abs(across) >= 0.75 or forward < depth - 0.35:
            continue
        offset = abs(across - side * radius * arch)
        weights[vertex] = 1 + 6 * offset + 3 * max(0, depth - forward) + 1.5 * max(0, forward - depth)
    weights.update({start: 1.0, end: 1.0})
    queue, costs, previous = [(0.0, start)], {start: 0.0}, {}
    while queue:
        cost, vertex = heappop(queue)
        if vertex == end:
            path = [end]
            while path[-1] != start:
                path.append(previous[path[-1]])
            return path[::-1]
        if cost != costs[vertex]:
            continue
        for neighbour, length in neighbours[vertex]:
            if neighbour not in weights:
                continue
            next_cost = cost + length * (weights[vertex] + weights[neighbour]) / 2
            if next_cost < costs.get(neighbour, math.inf):
                costs[neighbour] = next_cost
                previous[neighbour] = vertex
                heappush(queue, (next_cost, neighbour))
    return []


def _closed_lip_band(shape, zone, corners):
    """Use two landmarks and a rough lip mark to find a local annulus."""
    if (zone.mesh_id, zone.topology) != (corners.mesh_id, corners.topology):
        raise ValueError("Set the mouth corners on the mesh you are marking.")
    failure = "Aminate couldn't trace a closed lip band. Check both corners and mark a few faces on the front of the lips."
    mesh = _mesh(shape)
    points = mesh.getPoints(om.MSpace.kObject)
    start, end = (points[vertex] for vertex in corners.vertices)
    chord = end - start
    scale = chord.length() / 2
    if scale < 1e-10:
        raise ValueError(failure)
    origin = start + chord * 0.5
    axis = chord / (2 * scale)
    polygon = om.MItMeshPolygon(mesh.getPath())
    marks = []
    for face in zone.faces:
        polygon.setIndex(face)
        marks.append((polygon.center(om.MSpace.kObject) - origin) / scale)
    mean = sum(marks, om.MVector()) / len(marks)
    forward = mean - axis * (mean * axis)
    if forward.length() < 0.05:
        raise ValueError(failure)
    forward.normalize()
    across = axis ^ forward
    depths = sorted(mark * forward for mark in marks)
    dome = depths[round(0.85 * (len(depths) - 1))]
    if dome > 1.25 or abs(mean * axis) > 0.8:
        raise ValueError(failure)
    profile = {}
    for vertex, point in enumerate(points):
        local = (point - origin) / scale
        along, height, depth = local * axis, local * across, local * forward
        arch = math.sqrt(max(0, 1 - along * along))
        profile[vertex] = along, height, depth, arch, dome * arch * arch

    neighbours = defaultdict(list)
    edge = om.MItMeshEdge(mesh.getPath())
    while not edge.isDone():
        first, second = edge.vertexId(0), edge.vertexId(1)
        if len(edge.getConnectedFaces()) in (1, 2):
            length = (points[first] - points[second]).length() / scale
            if length > 1e-9:
                neighbours[first].append((second, length))
                neighbours[second].append((first, length))
        edge.next()

    iterator = om.MItMeshVertex(mesh.getPath())
    mark_faces = set(zone.faces)
    best = None
    heights = sorted(mark * across for mark in marks)
    upper = min(0.37, max(0.15, heights[round(0.85 * (len(heights) - 1))]))
    lower = min(0.37, max(0.15, -heights[round(0.15 * (len(heights) - 1))]))
    for positive, negative in ((upper, lower), (0.13, 0.23), (0.23, 0.13), (0.27, 0.27)):
        first = _lip_path(neighbours, profile, corners.vertices, 1, positive, ())
        second = _lip_path(neighbours, profile, corners.vertices, -1, negative, set(first[1:-1]))
        if len(first) < 3 or len(second) < 3:
            continue
        faces = set()
        for vertex in first + second[1:-1]:
            iterator.setIndex(vertex)
            faces.update(iterator.getConnectedFaces())
        coverage = len(faces & mark_faces)
        if coverage * 2 < len(mark_faces):
            continue
        band = _bend_zone(shape, faces, allow_rough=True)
        if band.boundaries:
            score = (coverage, -len(faces))
            if best is None or score > best[0]:
                best = score, band
    if best is None:
        raise ValueError(failure)
    return replace(best[1], kind="lips")


def _inner_border_first(source, geometry, space, borders):
    edges = om.MItMeshEdge(source.getPath())
    points = geometry.getPoints(space)
    def rank(border):
        length, is_rim = 0.0, True
        for edge in border:
            edges.setIndex(edge)
            is_rim = is_rim and edges.onBoundary()
            a, b = source.getEdgeVertices(edge)
            length += points[a].distanceTo(points[b])
        return not is_rim, length
    # The opening rim wins over an interior border; without a rim use the shorter contour.
    return sorted(borders, key=rank)


def _infer_bend_band(shape, zone):
    """Find a compact closed cross-section that intersects the user's mark."""
    mesh = _mesh(shape)
    points = [om.MVector(point) for point in mesh.getPoints(om.MSpace.kWorld)]
    counts, indices = mesh.getVertices()
    corners = iter(indices)
    polygons = [tuple(next(corners) for _ in range(count)) for count in counts]
    normals = [((points[face[1]] - points[face[0]]) ^ (points[face[2]] - points[face[0]])).normal()
               for face in polygons]
    marked = set(zone.faces)
    vertices = {vertex for face in marked for vertex in polygons[face]}
    center = sum((points[vertex] for vertex in vertices), om.MVector()) / len(vertices)
    scale = sorted((points[a] - points[b]).length() for face in marked
                   for a, b in zip(polygons[face], polygons[face][1:] + polygons[face][:1]))
    scale = scale[len(scale) // 2]
    if scale <= 0:
        return None
    incident = defaultdict(list)
    for face, polygon in enumerate(polygons):
        for first, second in zip(polygon, polygon[1:] + polygon[:1]):
            incident[tuple(sorted((first, second)))].append(face)
    neighbours = [set() for _ in polygons]
    for faces in incident.values():
        if len(faces) == 2:
            first, second = faces
            neighbours[first].add(second)
            neighbours[second].add(first)
    directions = [om.MVector(*coords).normal() for coords in product(range(-2, 3), repeat=3)
                  if any(coords) and next(value for value in coords if value) > 0
                  and math.gcd(*coords) == 1]
    best_score, best_band = math.inf, None
    tested = set()
    for direction in directions:
        offsets = [(point - center) * direction for point in points]
        extents = [(min(offsets[v] for v in face), max(offsets[v] for v in face)) for face in polygons]
        for position, half_width in ((0.0, 0.0), (-0.4, 0.0), (0.4, 0.0), (0.0, 0.25), (0.0, 0.6)):
            low, high = (position - half_width) * scale, (position + half_width) * scale
            eligible = {face for face, (start, end) in enumerate(extents) if start < high and end > low}
            seeds = marked & eligible
            while seeds:
                island = set()
                pending = [min(seeds)]
                while pending:
                    face = pending.pop()
                    if face not in island:
                        island.add(face)
                        pending.extend((neighbours[face] & eligible) - island)
                seeds.difference_update(island)
                if len(island) < 6 or len(island) > 400:
                    continue
                key = frozenset(island)
                if key in tested:
                    continue
                tested.add(key)
                candidate = _bend_zone(shape, island, allow_rough=True)
                if not candidate.boundaries or min(map(len, candidate.boundaries)) < 5:
                    continue
                border = {v for ring in candidate.boundaries for edge in ring for v in mesh.getEdgeVertices(edge)}
                average = sum((points[v] for v in border), om.MVector()) / len(border)
                radius = sum((points[v] - average).length() for v in border) / len(border)
                thickness = max(offsets[v] for v in border) - min(offsets[v] for v in border)
                if not radius or thickness > 1.6 * radius:
                    continue
                coverage = len(marked & island) / len(marked)
                spread = sum(abs((points[v] - average).length() - radius) for v in border) / len(border)
                radial = average - center
                axial_normal = sum((normals[face] * direction) ** 2 for face in island) / len(island)
                score = (0.2 * radius / scale + thickness / radius + 3 * spread / radius
                         + 2 * abs(radial * direction) / scale
                         + 2 * abs(radial.length() - radius) / radius
                         + 8 * axial_normal) / (0.5 + coverage)
                if score < best_score:
                    best_score, best_band = score, candidate
    return best_band


def select_zone(zone):
    shape = _zone_mesh(zone)
    cmds.select([f"{shape}.f[{face}]" for face in zone.faces], replace=True)


def mirror_zone(zone, *, allow_rough=False):
    """Reflect a face band across its mesh's local X symmetry plane."""
    shape = _zone_mesh(zone)
    mesh = _mesh(shape)
    points = mesh.getPoints(om.MSpace.kObject)
    pivot = cmds.xform(shape.rsplit("|", 1)[0], query=True, objectSpace=True, rotatePivot=True)
    plane = pivot[0]
    intersector = om.MMeshIntersector()
    intersector.create(mesh.object())
    source_faces = set(zone.faces)
    mirrored = set()
    side = 0
    for face in zone.faces:
        vertices = mesh.getPolygonVertices(face)
        center = om.MPoint(*(sum(points[v][axis] for v in vertices) / len(vertices)
                             for axis in range(3)))
        face_sign = 1 if center.x > plane else -1
        if side and side != face_sign:
            raise ValueError("Mirror needs a bend on one side of the mesh's local X pivot.")
        side = face_sign
        radius = max(center.distanceTo(points[v]) for v in vertices)
        samples = [center] + [center + (points[vertex] - center) * 0.7 for vertex in vertices]
        for sample in samples:
            reflected = om.MPoint(2 * plane - sample.x, sample.y, sample.z)
            hit = intersector.getClosestPoint(reflected)
            if hit.face in source_faces or reflected.distanceTo(om.MPoint(hit.point)) > radius * 0.35:
                raise ValueError("No matching bend found across the local X pivot. Mark that side manually.")
            mirrored.add(hit.face)
    if len(mirrored) < len(source_faces) * 0.65:
        raise ValueError("The opposite side is too different to mirror. Mark that side manually.")
    try:
        return replace(_bend_zone(shape, mirrored, allow_rough=allow_rough), kind=zone.kind)
    except ValueError as error:
        raise ValueError("The mirrored selection is incomplete. Mark that side manually.") from error


def _show_zone_overlay(zone, color):
    """Draw a temporary, non-selectable face overlay without editing the source."""
    source = _mesh(_zone_mesh(zone))
    bounds = cmds.exactWorldBoundingBox(source.fullPathName())
    offset = math.dist(bounds[:3], bounds[3:]) * 0.0007
    iterator = om.MItMeshPolygon(source.getPath())
    points, counts = [], []
    for face in zone.faces:
        iterator.setIndex(face)
        normal = iterator.getNormal(om.MSpace.kWorld)
        positions = iterator.getPoints(om.MSpace.kWorld)
        counts.append(len(positions))
        points.extend(point + normal * offset for point in positions)
    return _show_guide_overlay("AminateBendGuide", points, counts, color)


def _show_guide_edges(zone):
    edges = zone.marked_edges or tuple(edge for ring in zone.boundaries for edge in ring)
    if not edges:
        return None
    source = _mesh(_zone_mesh(zone))
    world = om.MSpace.kWorld
    bounds = cmds.exactWorldBoundingBox(source.fullPathName())
    scale = math.dist(bounds[:3], bounds[3:])
    vertices = source.getPoints(world)
    edge_iter = om.MItMeshEdge(source.getPath())
    face_iter = om.MItMeshPolygon(source.getPath())
    points = []
    for index in edges:
        edge_iter.setIndex(index)
        a, b = (vertices[vertex] for vertex in source.getEdgeVertices(index))
        width = min(scale * 0.003, a.distanceTo(b) * 0.12)
        if not width:
            continue
        for face in edge_iter.getConnectedFaces():
            face_iter.setIndex(face)
            normal = face_iter.getNormal(world)
            inward = (normal ^ (b - a)).normal()
            if inward * (face_iter.center(world) - a) < 0:
                inward *= -1
            lift = normal * (scale * 0.0012)
            inner = lift + inward * width
            points.extend((a + lift, b + lift, b + inner, a + inner))
    if points:
        return _show_guide_overlay("AminatePinkGuideEdges", points, [4] * (len(points) // 4), _GUIDE_EDGE_PINK)
    return None


def _show_guide_overlay(name, points, counts, color):
    modifier = om.MDagModifier()
    root = modifier.createNode("transform")
    modifier.renameNode(root, name)
    modifier.doIt()
    try:
        root_fn = om.MFnDependencyNode(root)
        root_fn.setDoNotWrite(True)
        shape = om.MFnMesh().create(points, counts, list(range(len(points))), parent=root)
        path = om.MDagPath.getAPathTo(shape)
        mesh = om.MFnMesh(path)
        mesh.setDoNotWrite(True)
        mesh.createColorSet("bendGuide", True)
        mesh.setCurrentColorSetName("bendGuide")
        mesh.setColors([om.MColor((*color, 1))], "bendGuide")
        mesh.assignColors([0] * len(points), "bendGuide")
        mesh.findPlug("displayColors", False).setBool(True)
        root_fn.findPlug("overrideEnabled", False).setBool(True)
        root_fn.findPlug("overrideDisplayType", False).setShort(2)
        selection = om.MSelectionList()
        selection.add("initialShadingGroup")
        om.MFnSet(selection.getDependNode(0)).addMember((path, om.MObject.kNullObj))
        return om.MObjectHandle(root)
    except Exception:
        modifier.undoIt()
        raise


def _clear_zone_overlay(handle):
    if handle.isValid() and handle.isAlive():
        modifier = om.MDagModifier()
        modifier.deleteNode(handle.object())
        modifier.doIt()


def verified_face_loop(shape, loop, excluded=()):
    """Find a one-quad-wide strip next to a closed edge loop."""
    mesh = _mesh(shape)
    cycles = _cycles(mesh, loop)
    if len(cycles) != 1:
        return ()
    cycle = cycles[0]
    edge_iter = om.MItMeshEdge(mesh.getPath())
    polygon_iter = om.MItMeshPolygon(mesh.getPath())
    first_edge, second_edge = cycle[:2]
    a, b = mesh.getEdgeVertices(first_edge)
    start = b if a in mesh.getEdgeVertices(second_edge) else a
    sides = [[], []]
    for edge_index in cycle:
        a, b = mesh.getEdgeVertices(edge_index)
        end = b if a == start else a
        edge_iter.setIndex(edge_index)
        for face in edge_iter.getConnectedFaces():
            vertices = tuple(mesh.getPolygonVertices(face))
            if len(vertices) != 4 or start not in vertices or end not in vertices:
                continue
            side = int(vertices[(vertices.index(start) + 1) % 4] != end)
            polygon_iter.setIndex(face)
            edges = tuple(polygon_iter.getEdges())
            edge_offset = edges.index(edge_index)
            # Opposite edges continue across a quad. Neighbours must share one of them.
            cross_edges = {edges[(edge_offset - 1) % 4], edges[(edge_offset + 1) % 4]}
            sides[side].append((face, cross_edges))
        start = end
    for side in sides:
        faces = tuple(face for face, _ in side)
        if len(set(faces)) != len(cycle) or len(faces) != len(cycle) or set(faces).intersection(excluded):
            continue
        shared = [edges & following for (_, edges), (_, following) in zip(side, side[1:] + side[:1])]
        if any(len(pair) != 1 for pair in shared) or len(set.union(*shared)) != len(faces):
            continue
        band = _bend_zone(shape, set(faces), allow_rough=True)
        if band.boundaries and any(set(border) == set(cycle) for border in band.boundaries):
            return faces
    return ()


def _verified_face_loops(shape, matches):
    claimed = set()
    for loop in matches:
        faces = verified_face_loop(shape, loop, claimed) if loop else ()
        claimed.update(faces)
        yield faces


def _save_loop_sets(shape, matches, per_bend=2, zones=()):
    name = shape.rsplit("|", 2)[-2].rsplit(":", 1)[-1]
    for index, (loop, faces) in enumerate(zip(matches, _verified_face_loops(shape, matches))):
        if loop:
            guide, ring = divmod(index, per_bend)
            label = zones[guide].kind.capitalize() if zones else "Bend"
            cmds.sets([f"{shape}.e[{edge}]" for edge in loop],
                      name=f"{name}_{label}{guide + 1:02d}_Loop{ring + 1:02d}")
            if faces:
                cmds.sets([f"{shape}.f[{face}]" for face in faces],
                          name=f"{name}_{label}{guide + 1:02d}_FaceLoop{ring + 1:02d}")


def _segments(mesh, points, edges):
    return [
        tuple(om.MPoint(points[vertex]) for vertex in mesh.getEdgeVertices(edge))
        for edge in edges
    ]


def _distance_sq(point, segments):
    result = math.inf
    for first, second in segments:
        direction = second - first
        length_sq = direction * direction
        delta = point - first
        t = max(0.0, min(1.0, (delta * direction) / length_sq)) if length_sq else 0.0
        offset = delta - t * direction
        result = min(result, offset * offset)
    return result


def _check_opening_contours(source, result, source_loops, result_loops, checkpoint=None):
    """Pair actual boundary contours, allowing a different edge count along each one."""
    def contours(mesh, loops):
        points = mesh.getPoints(om.MSpace.kWorld)
        for loop in loops:
            segments = _segments(mesh, points, loop)
            ends = [point for segment in segments for point in segment]
            bounds = tuple(fn(point[k] for point in ends) for fn in (min, max) for k in range(3))
            yield segments, bounds

    remaining = list(contours(result, result_loops))
    for index, (original, bounds) in enumerate(contours(source, source_loops), 1):
        if checkpoint:
            checkpoint(f"Checking opening {index} of {len(source_loops)}…")
        # Scale the tolerance to each opening and its edge spacing.
        span = math.dist(bounds[:3], bounds[3:])
        local_limit = max(1e-9, min(span * 0.02, median(a.distanceTo(b) for a, b in original) * 0.25))
        squared = local_limit ** 2

        def covered(segments, other):
            axis = max(range(3), key=lambda k: bounds[k + 3] - bounds[k])
            ordered = sorted(other, key=lambda pair: min(p[axis] for p in pair))
            starts = [min(a[axis], b[axis]) for a, b in ordered]
            reach = max(abs(a[axis] - b[axis]) for a, b in ordered)
            for edge_index, (a, b) in enumerate(segments):
                if checkpoint and edge_index and edge_index % 256 == 0:
                    checkpoint(f"Checking opening {index} of {len(source_loops)}…")
                for point in (a, b, a + (b - a) * 0.5):
                    low = bisect_left(starts, point[axis] - local_limit - reach)
                    high = bisect_right(starts, point[axis] + local_limit)
                    if _distance_sq(point, ordered[low:high]) > squared:
                        return False
            return True

        matches = []
        for candidate, (rebuilt, bbox) in enumerate(remaining):
            if max(abs(a - b) for a, b in zip(bounds, bbox)) > local_limit:
                continue
            if covered(original, rebuilt) and covered(rebuilt, original):
                matches.append(candidate)
        if len(matches) != 1:
            centre = tuple((a + b) * 0.5 for a, b in zip(bounds[:3], bounds[3:]))
            raise _OpeningsChanged(
                f"Could not uniquely match source opening {index} near "
                f"({centre[0]:.4g}, {centre[1]:.4g}, {centre[2]:.4g}) "
                f"within {local_limit:.4g} scene units."
            )
        remaining.pop(matches[0])


def _match_loop(shape, mesh, segments, guide, excluded):
    # Seed Maya's own edge-loop selector near the guide, then check both
    # closure and geometric coverage so a long spiral cannot pass.
    guide_length = sum(first.distanceTo(second) for first, second in guide)
    tolerance = guide_length * 0.065
    tolerance_sq = tolerance ** 2
    guide_midpoints = [(first + (second - first) * 0.5) for first, second in guide]
    guide_points = [point for segment in guide for point in segment]
    bounds = [
        (min(point[axis] for point in guide_points) - tolerance,
         max(point[axis] for point in guide_points) + tolerance)
        for axis in range(3)
    ]
    candidates = []
    for edge, (first, second) in enumerate(segments):
        if edge in excluded:
            continue
        midpoint = first + (second - first) * 0.5
        if any(not lower <= midpoint[axis] <= upper for axis, (lower, upper) in enumerate(bounds)):
            continue
        distance = _distance_sq(midpoint, guide)
        if distance <= tolerance_sq:
            candidates.append((distance, edge))
    best = None
    seen = set()
    traced = 0
    for _, edge in sorted(candidates):
        if edge in seen:
            continue
        if traced >= 64:
            break
        loop = tuple(dict.fromkeys(cmds.polySelect(shape, edgeLoop=edge, noSelection=True) or ()))
        traced += 1
        seen.update(loop)
        if len(loop) < 4 or excluded.intersection(loop) or len(_cycles(mesh, loop)) != 1:
            continue
        loop_segments = [segments[index] for index in loop]
        length = sum(first.distanceTo(second) for first, second in loop_segments)
        if not 0.65 * guide_length <= length <= 1.4 * guide_length:
            continue
        distances = [_distance_sq(first, guide) for first, _ in loop_segments]
        distances.extend(_distance_sq(point, loop_segments) for point in guide_midpoints)
        if max(distances) <= tolerance_sq:
            error = sum(distances) / len(distances)
            if best is None or error < best[0]:
                best = error, loop
    return best[1] if best else ()


def _uv_sets(mesh):
    return [name for name in mesh.getUVSetNames() if mesh.numUVs(name)]


def _uv_layout(mesh, name):
    counts, ids = mesh.getAssignedUVs(name)
    u, v = mesh.getUVs(name)
    bounds = tuple(value for axis in (u, v) for value in (min(axis), max(axis)))
    _, shells = mesh.getUvShellsIds(name)
    sizes, _ = mesh.getVertices()
    return sum(count == size for count, size in zip(counts, sizes)), len(set(shells[index] for index in ids)), bounds


def _uv_seam_segments(mesh, name):
    uv_faces = list(_uv_face_ids(mesh, name))
    _, charts = mesh.getUvShellsIds(name)
    points = mesh.getPoints(om.MSpace.kWorld)
    kinds = (defaultdict(list), defaultdict(list))
    edge = om.MItMeshEdge(mesh.getPath())
    while not edge.isDone():
        neighbors = edge.getConnectedFaces()
        if len(neighbors) == 2:
            a, b = mesh.getEdgeVertices(edge.index())
            sides = []
            for face in neighbors:
                vertices = list(mesh.getPolygonVertices(face))
                if len(vertices) == len(uv_faces[face]):
                    sides.append(tuple(uv_faces[face][vertices.index(v)] for v in (a, b)))
            if len(sides) == 2 and sides[0] != sides[1]:
                pair = tuple(sorted(charts[side[0]] for side in sides))
                direction = points[b] - points[a]
                length = direction.length()
                if length > 1e-10:
                    kinds[pair[0] != pair[1]][pair].append((om.MPoint(points[a]), direction, length))
        edge.next()
    return kinds


def _uv_seam_displacement(source, result, distance):
    """Estimate the fraction of seam length beyond the comparison distance."""
    if not source or not result:
        return 1.0 if source or result else 0.0
    # Use surface distance in both directions so a lost path also counts.
    offsets = tuple(product(range(-2, 3), repeat=3))

    def cell(point):
        return tuple(math.floor(point[axis] / distance) for axis in range(3))

    def far_fraction(check, reference_groups):
        reference = [segment for group in reference_groups.values() for segment in group]
        grid = defaultdict(list)
        long_segments = set()
        for index, (start, direction, length) in enumerate(reference):
            divisions = max(1, math.ceil(length / distance))
            if divisions > 128:
                long_segments.add(index)
                continue
            for key in {cell(start + direction * (i / divisions)) for i in range(divisions + 1)}:
                grid[key].append(index)
        squared_threshold = distance * distance
        largest = 0.0
        for group in check.values():
            missed = total = 0.0
            for start, direction, length in group:
                divisions = min(128, max(1, math.ceil(length / distance)))
                weight = length / divisions
                total += length
                for i in range(divisions):
                    point = start + direction * ((i + .5) / divisions)
                    x, y, z = cell(point)
                    candidates = long_segments | {
                        j for dx, dy, dz in offsets for j in grid.get((x + dx, y + dy, z + dz), ())
                    }
                    for index in candidates:
                        origin, vector, size = reference[index]
                        relative = point - origin
                        fraction = min(1., max(0., (relative * vector) / (size * size)))
                        delta = relative - vector * fraction
                        if delta * delta <= squared_threshold:
                            break
                    else:
                        missed += weight
            largest = max(largest, missed / max(total, distance))
        return largest

    return max(far_fraction(source, result), far_fraction(result, source))


def _review_uv_seams(before, after, name):
    source, rebuilt = (_uv_seam_segments(mesh, name) for mesh in (before, after))
    def lengths(kinds):
        return [length for groups in kinds for segments in groups.values() for _, _, length in segments]

    distance = median(lengths(rebuilt) or lengths(source) or [0.])
    if not distance:
        return []
    issues = []
    for label, left, right in zip(("cuts within UV islands", "seams between UV islands"), source, rebuilt):
        if _uv_seam_displacement(left, right, distance) >= .1:
            issues.append(f"{name}: {label} may have shifted")
    return issues


def uv_review(source, output, *, report_existing_defects=False, compare_seams=False,
              verified_sets=None, reviewed_seams=None):
    """Compare UV layouts, optionally reporting all defects on the output."""
    before, after = _mesh(source), _mesh(output)
    names = _uv_sets(before)
    available = set(_uv_sets(after))
    issues = []
    for name in names:
        proof = (verified_sets or {}).get(name, {})
        if name not in available:
            issues.append(f"{name}: UV set missing")
            continue
        mapped, shells, bounds = _uv_layout(before, name)
        out_mapped, out_shells, out_bounds = _uv_layout(after, name)
        if mapped != before.numPolygons or out_mapped != after.numPolygons:
            issues.append(f"{name}: some faces have no UVs")
        if shells != out_shells:
            issues.append(f"{name}: {shells} to {out_shells} UV islands")
        bounds_shifted = max(abs(a - b) for a, b in zip(bounds, out_bounds)) > 0.02
        if bounds_shifted:
            issues.append(f"{name}: UV bounds shifted")
        seams_verified = False
        if (compare_seams and before.fullPathName() != after.fullPathName()
                and mapped == before.numPolygons and out_mapped == after.numPolygons):
            seams = proof.get("verified_uv_seams")
            seams_verified = bool(seams and not bounds_shifted and shells == out_shells == seams["uv_islands"])
            if seams_verified:
                if reviewed_seams is not None:
                    reviewed_seams[name] = seams
            else:
                warnings = _review_uv_seams(before, after, name)
                issues.extend(warnings)
                if not warnings and "verified_uv_seams" in proof:
                    issues.append(f"{name}: check UV cuts and mesh boundaries")
        out_total, out_folded, out_collapsed = _uv_triangle_defects(after, name)
        if not (out_folded or out_collapsed):
            continue
        total, folded, collapsed = (0, 0, 0) if report_existing_defects else _uv_triangle_defects(before, name)
        # Compare rates for rebuild validation. Artist review shows every defect
        # still present, including ones inherited from a coarser source.
        inherited = proof.get("verified_inherited_uv_defects", {}) if report_existing_defects and seams_verified else {}
        if out_folded and (not total or out_folded * total > folded * out_total):
            where = " inherited from the source" if inherited.get("folded") == out_folded else " on the mesh"
            triangles = "triangles" if out_folded != 1 else "triangle"
            issues.append(f"{name}: {out_folded:,} folded UV {triangles}{where}")
        if out_collapsed and (not total or out_collapsed * total > collapsed * out_total):
            where = " inherited from the source" if inherited.get("collapsed") == out_collapsed else " on the mesh"
            triangles = "triangles" if out_collapsed != 1 else "triangle"
            issues.append(f"{name}: {out_collapsed:,} collapsed UV {triangles}{where}")
    return names, issues


def _uv_triangle_defects(mesh, name, *, problem_faces=None, native_defects=None):
    u, v = mesh.getUVs(name)
    _, shell_for_uv = mesh.getUvShellsIds(name)
    face_sizes, vertices = mesh.getVertices()
    triangle_counts, triangles = mesh.getTriangles()
    winding = defaultdict(lambda: [0, 0])
    face_winding = defaultdict(lambda: (set(), set())) if problem_faces is not None else None
    native_winding = defaultdict(lambda: (set(), set())) if native_defects is not None else None
    collapsed = 0
    mapped_triangles = 0
    face_start = triangle_start = 0
    for face, (size, count, uv_ids) in enumerate(zip(face_sizes, triangle_counts, _uv_face_ids(mesh, name))):
        next_face = face_start + size
        next_triangle = triangle_start + 3 * count
        if len(uv_ids) != size:
            if problem_faces is not None:
                problem_faces.add(face)
            face_start, triangle_start = next_face, next_triangle
            continue
        mapped_triangles += count
        corners = dict(zip(vertices[face_start:next_face], uv_ids))
        for start in range(triangle_start, next_triangle, 3):
            a, b, c = (corners[triangles[i]] for i in range(start, start + 3))
            du1, dv1 = u[b] - u[a], v[b] - v[a]
            du2, dv2 = u[c] - u[a], v[c] - v[a]
            area = du1 * dv2 - dv1 * du2
            scale = max(du1 * du1 + dv1 * dv1, du2 * du2 + dv2 * dv2)
            if abs(area) <= scale * 1e-7:
                collapsed += 1
                if native_defects is not None:
                    native_defects["collapsed"].add(start // 3)
                if problem_faces is not None:
                    problem_faces.add(face)
            else:
                shell = shell_for_uv[a]
                reversed_uv = area < 0
                winding[shell][reversed_uv] += 1
                if face_winding is not None:
                    face_winding[shell][reversed_uv].add(face)
                if native_winding is not None:
                    native_winding[shell][reversed_uv].add(start // 3)
        face_start = next_face
        triangle_start = next_triangle
    # An entirely mirrored island is valid. Mixed winding within an island
    # reveals local folds.
    if face_winding is not None:
        for shell, (forward, reverse) in winding.items():
            if forward and reverse:
                positive, negative = face_winding[shell]
                if forward <= reverse:
                    problem_faces.update(positive)
                if reverse <= forward:
                    problem_faces.update(negative)
    if native_winding is not None:
        for (positive, negative) in native_winding.values():
            if positive and negative:
                if len(positive) <= len(negative):
                    native_defects["folded"].update(positive)
                if len(negative) <= len(positive):
                    native_defects["folded"].update(negative)
    return mapped_triangles, sum(min(signs) for signs in winding.values()), collapsed


def _uv_face_ids(mesh, name):
    counts, indices = mesh.getAssignedUVs(name)
    start = 0
    for count in counts:
        yield tuple(indices[start:start + count])
        start += count


def _uv_corner_key(ids, weights):
    blend = defaultdict(float)
    for uv_id, weight in zip(ids, weights):
        blend[uv_id] += weight
    return tuple(sorted((uv_id, round(weight, 8)) for uv_id, weight in blend.items()
                        if abs(weight) > 1e-8))


def _copy_refined_uvs(source, output, weights, *, corner_sources=False):
    names = source.getUVSetNames()
    if names and "map1" not in names:
        cmds.polyUVSet(output.fullPathName(), rename=True, uvSet="map1", newUVSet=names[0])
    for name in names:
        u, v = source.getUVs(name)
        corners = list(_uv_face_ids(source, name))
        lookup, new_u, new_v, counts, indices = {}, [], [], [], []
        for face, polygon in weights:
            samples = polygon if corner_sources else [(face, corner) for corner in polygon]
            mapped = [bool(corners[origin]) for origin, _ in samples]
            if any(mapped) and not all(mapped):
                raise ValueError("A quad would cross an unmapped UV border.")
            counts.append(len(polygon) if all(mapped) else 0)
            if not all(mapped):
                continue
            for origin, weights_at_corner in samples:
                key = _uv_corner_key(corners[origin], weights_at_corner)
                index = lookup.get(key)
                if index is None:
                    index = lookup[key] = len(new_u)
                    new_u.append(sum(u[uv_id] * weight for uv_id, weight in key))
                    new_v.append(sum(v[uv_id] * weight for uv_id, weight in key))
                indices.append(index)
        if name not in output.getUVSetNames():
            output.createUVSet(name)
        if indices:
            output.setUVs(new_u, new_v, name)
            output.assignUVs(counts, indices, name)
    if names:
        output.setCurrentUVSetName(source.currentUVSetName())


def _project_tube_attributes(source, output, points, quads):
    """Resolve each corner from its own side of a seam or cap rim."""
    names = source.getUVSetNames()
    if names and "map1" not in names:
        cmds.polyUVSet(output.fullPathName(), rename=True, uvSet="map1", newUVSet=names[0])
    path = source.getPath()
    inverse = path.inclusiveMatrixInverse()
    source_points = [point * inverse for point in points]
    surface = om.MMeshIntersector()
    surface.create(source.object())
    iterator = om.MItMeshPolygon(path)
    source_faces = []
    corner_faces = []
    for quad in quads:
        center = om.MPoint(*(sum(source_points[v][axis] for v in quad) * 0.25 for axis in range(3)))
        source_faces.append(surface.getClosestPoint(center).face)
        corner_faces.append(tuple(surface.getClosestPoint(
            source_points[v] + (center - source_points[v]) * 0.001
        ).face for v in quad))

    for name in names:
        if name not in output.getUVSetNames():
            output.createUVSet(name)
        if not source.numUVs(name):
            continue
        sizes, ids = source.getAssignedUVs(name)
        _, shell_for_uv = source.getUvShellsIds(name)
        chart_for_face = []
        start = 0
        for size in sizes:
            chart_for_face.append(shell_for_uv[ids[start]] if size else None)
            start += size
        lookup, u, v, counts, indices = {}, [], [], [], []
        for quad, faces in zip(quads, corner_faces):
            charts = [chart_for_face[face] for face in faces]
            if any(chart is None for chart in charts):
                counts.append(0)
                continue
            counts.append(4)
            for vertex, face, chart in zip(quad, faces, charts):
                iterator.setIndex(face)
                x, y = iterator.getUVAtPoint(source_points[vertex], om.MSpace.kObject, name)
                # Nearby projections from opposite triangles can differ by float
                # rounding. Preserve distinct UV values and intentionally split charts.
                candidates = lookup.setdefault((vertex, chart), [])
                index = next((i for i in candidates
                              if abs(u[i] - x) <= 2e-5 and abs(v[i] - y) <= 2e-5), None)
                if index is None:
                    index = len(u)
                    candidates.append(index)
                    u.append(x)
                    v.append(y)
                indices.append(index)
        if indices:
            output.setUVs(u, v, name)
            output.assignUVs(counts, indices, name)
    if names:
        output.setCurrentUVSetName(source.currentUVSetName())

    _copy_face_materials(source, output, source_faces)


def _copy_face_materials(source, output, source_faces):
    from maya_retopology_materials import face_materials, unassign_faces

    assignments = face_materials(source)
    components = defaultdict(list)
    for index, face in enumerate(source_faces):
        components[assignments[face]].append(index)
    holes = components.pop(None, ())
    path = output.fullPathName()
    for group, indices in components.items():
        if len(indices) == output.numPolygons:
            cmds.sets(path, edit=True, forceElement=group)
            continue
        # Maya resolves component ranges in a single native selection operation.
        # Face-by-face command strings are particularly costly on dense copies.
        members = []
        first = last = indices[0]
        for index in indices[1:]:
            if index != last + 1:
                members.append(f"{path}.f[{first}:{last}]")
                first = index
            last = index
        members.append(f"{path}.f[{first}:{last}]")
        cmds.sets(members, edit=True, forceElement=group)
    if holes:
        try:
            unassign_faces(output, holes)
        except ValueError as error:
            raise _RebuildRejected("Maya could not preserve unassigned material faces.") from error


def _project_face_materials(source, output):
    surface = om.MMeshIntersector()
    surface.create(source.object())
    inverse = source.getPath().inclusiveMatrixInverse()
    polygons = om.MItMeshPolygon(output.getPath())
    source_faces = []
    while not polygons.isDone():
        center = polygons.center(om.MSpace.kWorld) * inverse
        source_faces.append(surface.getClosestPoint(center).face)
        polygons.next()
    _copy_face_materials(source, output, source_faces)


def _copy_texture_uv_links(source, output):
    if len(source.getUVSetNames()) < 2:
        return
    for index in cmds.getAttr(f"{output}.uvSet", multiIndices=True) or []:
        destination = f"{output}.uvSet[{index}].uvSetName"
        name = cmds.getAttr(destination)
        if not name or name not in source.getUVSetNames():
            continue
        for texture in source.getAssociatedUVSetTextures(name):
            cmds.uvLink(make=True, uvSet=destination, texture=om.MFnDependencyNode(texture).name())


def _triangulate_source(source):
    counts, indices = source.getTriangles()
    triangles = list(zip(*[iter(indices)] * 3))
    origins = []
    for face, count in enumerate(counts):
        corners = list(source.getPolygonVertices(face))
        for triangle in triangles[len(origins):len(origins) + count]:
            origins.append((face, len(corners), tuple(corners.index(vertex) for vertex in triangle)))
    return triangles, origins


def _source_polygon_weights(weights, origins):
    for triangle, polygon in weights:
        face, arity, corners = origins[triangle]
        expanded = []
        for triangle_weights in polygon:
            corner = [0.0] * arity
            for index, weight in zip(corners, triangle_weights):
                corner[index] = weight
            expanded.append(corner)
        yield face, expanded


def _make_weighted_copy(source, name, points, polygons, weights, *, corner_sources=False):
    temporary = cmds.createNode("transform", name="AminateMeshWorking")
    output = None
    try:
        selection = om.MSelectionList()
        selection.add(temporary)
        node = om.MFnMesh().create([om.MPoint(point) for point in points], [len(f) for f in polygons],
                                  [vertex for face in polygons for vertex in face],
                                  parent=selection.getDependNode(0))
        mesh = om.MFnMesh(om.MDagPath.getAPathTo(node))
        _copy_refined_uvs(source, mesh, weights, corner_sources=corner_sources)
        _copy_face_materials(source, mesh, (face for face, _ in weights))
        output = cmds.duplicate(temporary, name=name, returnRootsOnly=True)[0]
        _copy_texture_uv_links(source, _mesh(output).fullPathName())
        return output
    except Exception:
        if output:
            cmds.delete(output)
        raise
    finally:
        cmds.delete(temporary)


def _mesh_issues(shape):
    return {
        "edges": len(cmds.polyInfo(shape, nonManifoldEdges=True) or []),
        "vertices": len(cmds.polyInfo(shape, nonManifoldVertices=True) or []),
        "overlaps": len(cmds.polyInfo(shape, laminaFaces=True) or []),
    }


def _verify_repair_attributes(source, result, weights, checkpoint):
    """Read back the source-face correspondence before remeshing a repaired edge fan."""
    from maya_retopology_materials import face_materials

    if result.numPolygons != len(weights):
        raise MeshNeedsCleanup("Edge repair lost the source correspondence for a face.")
    source_labels = face_materials(source, checkpoint=checkpoint)
    if face_materials(result, checkpoint=checkpoint) != [source_labels[face] for face, _ in weights]:
        raise MeshNeedsCleanup("Edge repair changed the material on a face.")
    if set(source.getUVSetNames()) != set(result.getUVSetNames()):
        raise MeshNeedsCleanup("Edge repair changed the available UV sets.")
    for name in source.getUVSetNames():
        su, sv = source.getUVs(name)
        ru, rv = result.getUVs(name)
        corners = list(_uv_face_ids(source, name))
        targets = list(_uv_face_ids(result, name))
        if len(targets) != len(weights) or len(corners) != source.numPolygons:
            raise MeshNeedsCleanup(f"Edge repair could not verify every face in {name}.")
        for index, ((face, polygon), target) in enumerate(zip(weights, targets)):
            if index % 256 == 0:
                checkpoint("Checking paint on the separated edge fans…")
            origin = corners[face]
            if not (origin or target):
                continue
            if not origin or len(target) != len(polygon):
                raise MeshNeedsCleanup(f"Edge repair changed face coverage in {name}.")
            for blend, uv in zip(polygon, target):
                u = sum(su[i] * w for i, w in zip(origin, blend))
                v = sum(sv[i] * w for i, w in zip(origin, blend))
                if not (math.isclose(ru[uv], u, rel_tol=1e-7, abs_tol=1e-7)
                        and math.isclose(rv[uv], v, rel_tol=1e-7, abs_tol=1e-7)):
                    raise MeshNeedsCleanup(f"Edge repair shifted a texture coordinate in {name}.")


def _cleaned_mesh_copy(source, name, *, vertex_fans_only=False, verify_attributes=None):
    points = [tuple(point)[:3] for point in source.getPoints(om.MSpace.kWorld)]
    triangles, origins = _triangulate_source(source)
    if verify_attributes:
        from maya_retopology_materials import face_materials

        layouts = []
        for name_uv in source.getUVSetNames():
            verify_attributes("Tracing source UV corners at ambiguous edges…")
            corners = list(_uv_face_ids(source, name_uv))
            layouts.append([tuple(corners[face][i] for i in indices) if corners[face] else ()
                            for face, _, indices in origins])
        labels = face_materials(source, checkpoint=verify_attributes)
        points, triangles, provenance = repair_triangles(
            points, triangles, face_uv_corners=layouts, face_materials=[labels[face] for face, _, _ in origins])
    else:
        points, triangles, provenance = repair_triangles(points, triangles)
    if vertex_fans_only and any(
        original != index or corners != ((1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 1.0))
        for index, (original, corners) in enumerate(provenance)
    ):
        raise MeshNeedsCleanup("Fix the mesh on a copy first. Repairing it would change the face layout.")
    weights = list(_source_polygon_weights(provenance, origins))
    output = _make_weighted_copy(source, name, points, triangles, weights)
    if verify_attributes:
        try:
            _verify_repair_attributes(source, _mesh(output), weights, verify_attributes)
        except Exception:
            cmds.delete(output)
            raise
    return output


def repair_mesh_copy(shape=None):
    """Split ambiguous face connections on a new, UV-preserving triangle mesh."""
    shape = shape or _selected_mesh()
    source = _mesh(shape)
    issues = _mesh_issues(shape)
    if issues["overlaps"]:
        raise ValueError("This mesh has duplicate faces sharing the same edges. Remove those faces with Maya Cleanup first.")
    if not (issues["edges"] or issues["vertices"]):
        raise ValueError("Maya found no non-manifold edges or vertices on this mesh.")
    name = source.fullPathName().rsplit("|", 2)[-2].rsplit(":", 1)[-1]
    previous = om.MGlobal.getActiveSelectionList()
    output = None
    cmds.undoInfo(openChunk=True, chunkName="Aminate Fix Mesh on Copy")
    try:
        output = _cleaned_mesh_copy(source, f"{name}_Repaired",
                                    verify_attributes=(lambda _message: None) if issues["edges"] else None)
        result = _mesh(output).fullPathName()
        if any(_mesh_issues(result).values()):
            raise ValueError("This mesh still needs cleanup. Maya found remaining geometry issues on the copy.")
        cmds.select(output, replace=True)
        return result, issues
    except Exception:
        if output and cmds.objExists(output):
            cmds.delete(output)
        om.MGlobal.setActiveSelectionList(previous)
        raise
    finally:
        cmds.undoInfo(closeChunk=True)


def _tube_copy(source, name, zones, target_faces):
    points, quads, rings = build_tubes(source, zones, target_faces)
    points = [om.MPoint(point) for point in points]
    temporary = cmds.createNode("transform", name="AminateQuadWorking")
    output = None
    try:
        selection = om.MSelectionList()
        selection.add(temporary)
        node = om.MFnMesh().create(points, [4] * len(quads),
                                  [vertex for quad in quads for vertex in quad],
                                  parent=selection.getDependNode(0))
        _project_tube_attributes(source, om.MFnMesh(om.MDagPath.getAPathTo(node)), points, quads)
        output = cmds.duplicate(temporary, name=name, returnRootsOnly=True)[0]
        result = _mesh(output)
        shape = result.fullPathName()
        if cmds.polyInfo(shape, nonManifoldEdges=True, nonManifoldVertices=True, laminaFaces=True):
            raise ValueError("The new rings did not form a manifold surface.")
        if cmds.polyEvaluate(shape, shell=True) != cmds.polyEvaluate(source.fullPathName(), shell=True):
            raise ValueError("The new rings changed how many separate pieces the mesh has.")
        edge_ids = {tuple(sorted(result.getEdgeVertices(edge))): edge for edge in range(result.numEdges)}
        matches = []
        for ring in (ring for bend in rings for ring in bend):
            edges = tuple(edge_ids[tuple(sorted((a, b)))] for a, b in zip(ring, (*ring[1:], ring[0])))
            selected = cmds.polySelect(shape, edgeLoop=edges[0], noSelection=True)
            if set(selected or ()) != set(edges):
                raise ValueError("Maya could not select one complete ring at a marked bend.")
            matches.append(edges)
        return shape, result.numPolygons, tuple(matches)
    except Exception:
        if output and cmds.objExists(output):
            cmds.delete(output)
        raise
    finally:
        cmds.delete(temporary)


def _density_pair_filter(source, triangles, origins, points, provenance, source_points):
    """Protect material boundaries, hard edges and face-varying UV data."""
    def original_corner(index, weights):
        if provenance is not None:
            index, triangle = provenance[index]
            weights = tuple(sum(weights[i] * triangle[i][j] for i in range(3)) for j in range(3))
        return next(_source_polygon_weights([(index, [weights])], origins))

    basis = ((1, 0, 0), (0, 1, 0), (0, 0, 1))
    samples = [[original_corner(i, weights) for weights in basis] for i in range(len(triangles))]
    _, materials = source.getConnectedShaders(source.getPath().instanceNumber())
    try:
        crease_ids, crease_values = source.getCreaseEdges()
    except RuntimeError:
        # Maya returns kFailure when this mesh has no crease data.
        crease_ids, crease_values = (), ()
    protected_edges = {edge for edge, value in zip(crease_ids, crease_values) if value > 0}
    protected_edges.update(edge for edge in range(source.numEdges) if not source.isEdgeSmooth(edge))
    features = {frozenset(source_points[vertex] for vertex in source.getEdgeVertices(edge))
                for edge in protected_edges}
    layouts = []
    for name in _uv_sets(source):
        u, v = source.getUVs(name)
        uv_ids = list(_uv_face_ids(source, name))
        keys = [[_uv_corner_key(uv_ids[face], corners[0]) for face, corners in tri] for tri in samples]
        coords = [[tuple(sum(axis[uv] * weight for uv, weight in key) for axis in (u, v))
                   for key in tri] for tri in keys]
        layouts.append((keys, coords))

    def can_pair(first, second, edge, cross_weights):
        if materials[samples[first][0][0]] != materials[samples[second][0][0]]:
            return False
        if features and frozenset(points[vertex] for vertex in edge) in features:
            return False
        for keys, coords in layouts:
            if any(keys[first][triangles[first].index(vertex)] !=
                   keys[second][triangles[second].index(vertex)] for vertex in edge):
                return False
            if bool(keys[first][0]) != bool(keys[second][0]):
                return False
            # A retained hinge preserves each triangle's own UV gradient.
            if cross_weights is None:
                continue
            for index, neighbour, weights in ((first, second, cross_weights[0]),
                                              (second, first, cross_weights[1])):
                corner = next(i for i, vertex in enumerate(triangles[neighbour]) if vertex not in edge)
                if any(abs(sum(weights[i] * coords[index][i][axis] for i in range(3))
                           - coords[neighbour][corner][axis]) > 2e-6 for axis in range(2)):
                    return False
        return True

    def sample_uvs(face, weights):
        return tuple(tuple(sum(value * corner[axis] for value, corner in zip(weights, coords[face]))
                           for axis in (0, 1)) if keys[face][0] else () for keys, coords in layouts)

    return can_pair, original_corner, sample_uvs


def _has_diagonal(mesh, face, a, b):
    triangle = mesh.getPolygonTriangleVertices(face, 0)
    return a in triangle and b in triangle


def _hinge_diagonals(quads):
    """Ask Maya how it splits the candidate quads without creating a scene node."""
    corners = [om.MPoint(*point) for quad in quads for point in quad]
    mesh_data = om.MFnMeshData().create()
    mesh = om.MFnMesh()
    mesh.create(corners, [4] * len(quads), list(range(len(corners))), parent=mesh_data)
    return [_has_diagonal(mesh, face, face * 4, face * 4 + 2) for face in range(len(quads))]


def _skin_input_geometry(source, cluster):
    node = om.MSelectionList().add(cluster).getDependNode(0)
    skin = oma.MFnSkinCluster(node)
    dependency = om.MFnDependencyNode(node)
    index = skin.indexForOutputShape(source.object())
    parent = dependency.findPlug("input", False).elementByLogicalIndex(index)
    plug = parent.child(dependency.attribute("inputGeometry"))
    return om.MFnMesh(plug.asMObject())


def _skin_input(source, *, required=False, history=None):
    shape = source.fullPathName()
    if history is None:
        history = cmds.listHistory(shape, pruneDagObjects=True) or []
    clusters = list(dict.fromkeys(node for node in history if cmds.nodeType(node) == "skinCluster"))
    if not clusters:
        if required:
            raise ValueError("Select a mesh already attached to a skeleton with a skin cluster.")
        return None
    if len(clusters) != 1:
        raise ValueError("Retopologize supports one skin cluster. This mesh has stacked skin clusters.")
    from maya_skinning_cleanup import _capture_skin_data, _unsupported_history_nodes

    cluster, = clusters
    connections = cmds.listConnections(cluster, source=True, destination=False,
                                       plugs=True, connections=True) or []
    if any(plug.partition(".")[2].split("[", 1)[0] in {"weightList", "wl", "blendWeights", "bw"}
           for plug in connections[::2]):
        raise ValueError("Retopologize cannot preserve driven per-vertex skin or blend weights.")
    other = _unsupported_history_nodes(shape, cluster)
    if other:
        raise ValueError("Retopologize cannot preserve this deformer chain. Extra deformers: " +
                         ", ".join(sorted({kind for _, kind in other})) + ".")
    input_plug = cmds.connectionInfo(shape + ".inMesh", sourceFromDestination=True)
    if not input_plug.startswith(cluster + ".outputGeometry["):
        raise ValueError("Retopologize cannot preserve geometry history after the skin cluster.")
    if (source.getPath().isInstanced() or cmds.getAttr(cluster + ".useComponents") or
            cmds.getAttr(cluster + ".relativeSpaceMode") != 0):
        raise ValueError("Retopologize requires a single mesh with standard skin cluster settings.")
    geometry = _skin_input_geometry(source, cluster)
    if _topology(geometry) != _topology(source):
        raise ValueError("The skin input topology differs from the visible mesh. Check the mesh history.")
    weights = _capture_skin_data(shape, cluster)
    weights["transform"] = cmds.listRelatives(shape, parent=True, fullPath=True)[0]
    weights["source_shape"] = shape
    weights["rest_points"] = geometry.getPoints(om.MSpace.kObject)
    return geometry, weights


def _feature_influence_fields(source, skin_input, deformation_driver):
    if skin_input:
        return tuple(entry["weights"] for entry in skin_input[1]["influences"])
    if not deformation_driver or deformation_driver.deformer_types.count("skinCluster") != 1:
        return ()
    from maya_skinning_cleanup import _capture_skin_data

    shape = source.fullPathName()
    history = cmds.listHistory(shape, pruneDagObjects=True) or []
    clusters = tuple(dict.fromkeys(node for node in history if cmds.nodeType(node) == "skinCluster"))
    if len(clusters) != 1:
        return ()
    cluster, = clusters
    try:
        if _topology(_skin_input_geometry(source, cluster)) == _topology(source):
            captured = _capture_skin_data(shape, cluster)
            return tuple(entry["weights"] for entry in captured["influences"])
    except (RuntimeError, ValueError):
        # Indexed deformation can stay valid even when the skin weights are
        # unavailable on this exact shape. Geometry fields still apply.
        pass
    return ()


def _marked_bend_feature_fields(source, points, zones, checkpoint):
    from maya_retopology_feature_guides import build_marked_bend_field

    marked = tuple(zone for zone in zones if zone.kind == "bend" and len(zone.boundaries) == 2)
    if not marked:
        return ()
    counts, indices = source.getTriangles()
    vertices = iter(indices)
    triangles = tuple(zip(vertices, vertices, vertices, strict=True))
    owners = tuple(polygon for polygon, count in enumerate(counts) for _ in range(count))
    positions = tuple(tuple(point)[:3] for point in points)
    fields = []
    for zone in marked:
        rims = tuple(tuple(source.getEdgeVertices(edge) for edge in ring) for ring in zone.boundaries)
        field = build_marked_bend_field(positions, triangles, owners, zone.faces, rims, checkpoint=checkpoint)
        if field is not None:
            fields.append(field)
    return tuple(fields)


def _retopology_deformation(source, mode, keep_skeleton):
    if keep_skeleton:
        return _skin_input(source, required=True), None
    if mode != "retopology":
        return None, None
    from maya_retopology_deformation import capture_driver

    history = cmds.listHistory(source.fullPathName(), pruneDagObjects=True) or []
    driver = capture_driver(source, history)
    if driver and driver.deformer_types == ("skinCluster",):
        try:
            # Preserve editable skin weights when the original skin permits a direct copy.
            return _skin_input(source, history=history), None
        except ValueError:
            # Nonstandard skin setups can still drive a verified vertex map.
            pass
    return None, driver


def _skin_rest_copy(source, rest_points, name):
    """Give Maya's retopology tools the pre-skin surface and original material regions."""
    output = cmds.createNode("transform", name=name)
    try:
        parent = om.MSelectionList().add(output).getDependNode(0)
        # copy() takes a mesh node. A skin input plug can expose mesh geometry
        # data that supports getPoints() but is not a copyable DAG mesh node.
        node = om.MFnMesh().copy(source.object(), parent)
        result = om.MFnMesh(om.MDagPath.getAPathTo(node))
        result.setPoints(rest_points, om.MSpace.kObject)
        if source.getUVSetNames():
            result.setCurrentUVSetName(source.currentUVSetName())
        _copy_face_materials(source, result, range(source.numPolygons))
        _copy_texture_uv_links(source, result.fullPathName())
        return result
    except Exception:
        cmds.delete(output)
        raise


def _copy_skin_input(source, destination, attribute, target_attribute=None):
    original = f"{source}.{attribute}"
    target = f"{destination}.{target_attribute or attribute}"
    connection = cmds.connectionInfo(original, sourceFromDestination=True)
    existing = cmds.connectionInfo(target, sourceFromDestination=True)
    if connection:
        if existing != connection:
            cmds.connectAttr(connection, target, force=True)
        return
    if existing:
        cmds.disconnectAttr(existing, target)
    if cmds.getAttr(target, type=True) == "matrix":
        matrix = cmds.getAttr(original)
        cmds.setAttr(target, *(matrix[0] if len(matrix) == 1 else matrix), type="matrix")
        return
    cmds.setAttr(target, cmds.getAttr(original))


def _refined_skin_samples(mesh, polygons, corner_sources, source):
    vertex_samples = {}
    ranks = {}
    for quad, (_, corners) in zip(polygons, corner_sources):
        for vertex, (face, amounts) in zip(quad, corners):
            row = [(v, amount) for v, amount in zip(source.getPolygonVertices(face), amounts) if amount]
            rank = 2 if len(row) == 1 and row[0][1] == 1.0 else int(min(amounts) >= -1e-8)
            if rank > ranks.get(vertex, -1):
                vertex_samples[vertex] = row
                ranks[vertex] = rank
    if len(vertex_samples) != mesh.numVertices:
        raise RuntimeError("Could not map every quad vertex to the original skin weights.")
    return [vertex_samples[vertex] for vertex in range(mesh.numVertices)]


def _barycentric_skin_row(vertices, u, v):
    amounts = (u, v, 1.0 - u - v)
    if any(not math.isfinite(amount) or amount < -1e-6 for amount in amounts):
        raise RuntimeError("Could not interpolate a valid skin-weight sample on the source surface.")
    positive = tuple(max(0.0, amount) for amount in amounts)
    total = sum(positive)
    return tuple((vertex, amount / total) for vertex, amount in zip(vertices, positive) if amount)


def _surface_skin_samples(source, mesh, skin_data, *, same_vertex_ids=False, checkpoint=None):
    source_points = source.getPoints(om.MSpace.kObject)
    target_points = mesh.getPoints(om.MSpace.kObject)
    if same_vertex_ids:
        if len(source_points) != len(target_points) or any(a != b for a, b in zip(source_points, target_points)):
            raise RuntimeError("Recovered vertices no longer match the original skin vertex IDs.")
        return [((vertex, 1.0),) for vertex in range(len(source_points))]
    positions = defaultdict(list)
    for vertex, point in enumerate(source_points):
        positions[tuple(point)[:3]].append(vertex)
    tolerance = _surface_tolerance(positions)
    intersector = om.MMeshIntersector()
    intersector.create(source.object())
    acceleration = source.autoUniformGridParams()
    source_normals = source.getVertexNormals(True, om.MSpace.kObject)
    target_normals = mesh.getVertexNormals(True, om.MSpace.kObject)
    influence_weights = [entry["weights"] for entry in skin_data["influences"]]
    if skin_data["blend_weights"]:
        influence_weights.append(skin_data["blend_weights"])

    def triangle_normal(vertices):
        a, b, c = (source_points[index] for index in vertices)
        return ((b - a) ^ (c - a)).normal()

    def conflicting_weights(row, other):
        return any(abs(sum(weights[index] * amount for index, amount in row)
                       - sum(weights[index] * amount for index, amount in other)) > 1e-5
                   for weights in influence_weights)

    rows = []
    for point, target_normal in zip(target_points, target_normals):
        if checkpoint:
            checkpoint()
        normal = om.MVector(target_normal)
        matches = positions.get(tuple(point)[:3])
        if matches:
            if any(values[v] != values[matches[0]] for v in matches[1:] for values in influence_weights):
                raise RuntimeError("Coincident source vertices have different skin weights, so the new vertex "
                                   "cannot be matched safely.")
            if all(normal * om.MVector(source_normals[vertex]) < -0.25 for vertex in matches):
                raise RuntimeError("A quad vertex faces away from the closest source skin surface.")
            rows.append(((matches[0], 1.0),))
            continue
        hit = intersector.getClosestPoint(point)
        vertices = source.getPolygonTriangleVertices(hit.face, hit.triangle)
        row = _barycentric_skin_row(vertices, *hit.barycentricCoords)
        sample = om.MPoint(*(sum(source_points[vertex][axis] * amount for vertex, amount in row)
                             for axis in range(3)))
        distance = point.distanceTo(sample)
        if distance > tolerance:
            raise RuntimeError("A quad vertex is too far from the pre-skin surface to transfer its skin weights.")
        nearest_normal = triangle_normal(vertices)
        alignment = normal * nearest_normal
        if alignment < -0.25:
            raise RuntimeError("A quad vertex faces away from the closest source skin surface.")
        # Check for another plausible source sheet near this vertex. Closest
        # distance alone cannot distinguish nearby lips or layers of clothing.
        hits = source.allIntersections(
            om.MFloatPoint(point), om.MFloatVector(nearest_normal), om.MSpace.kObject,
            tolerance, True, accelParams=acceleration,
        )
        if hits:
            _, distances, faces, triangles, bary_u, bary_v = hits
            near = distance + max(distance * 0.25, tolerance * 0.02)
            for ray_distance, face, triangle, u, v in zip(distances, faces, triangles, bary_u, bary_v):
                if face == hit.face or abs(ray_distance) > near:
                    continue
                other_vertices = source.getPolygonTriangleVertices(face, triangle)
                if set(vertices).intersection(other_vertices):
                    continue
                if alignment - normal * triangle_normal(other_vertices) > 0.25:
                    continue
                if conflicting_weights(row, _barycentric_skin_row(other_vertices, u, v)):
                    raise RuntimeError("Nearby source surfaces have different skin weights, so the new vertex "
                                       "cannot be matched safely.")
        rows.append(row)
    return rows


def _bind_quad_copy(output, mesh, skin_data, rows, *, checkpoint=None, verify_interpolated_pose=False):
    from maya_skinning_cleanup import _all_vertex_component

    cluster = skin_data["skin_cluster"]
    entries = {item["path"]: item for item in skin_data["influences"]}
    settings = skin_data["settings"]
    rest_points = skin_data["rest_points"]
    mesh_points = mesh.getPoints(om.MSpace.kObject)
    if len(rows) != len(mesh_points):
        raise RuntimeError("Could not verify skin weights for every quad vertex.")
    exact = [(vertex, row[0][0]) for vertex, row in enumerate(rows)
             if len(row) == 1 and row[0][1] == 1.0 and mesh_points[vertex] == rest_points[row[0][0]]]
    if not mesh.getPath().inclusiveMatrix().isEquivalent(om.MMatrix()):
        raise RuntimeError("The skin copy must be in the original mesh's object space.")
    cmds.connectAttr(skin_data["transform"] + ".worldMatrix[0]", output + ".offsetParentMatrix")
    bound = cmds.skinCluster(
        list(entries), output, name=output.rsplit("|", 1)[-1] + "_Skin",
        toSelectedBones=True, ignoreBindPose=True, normalizeWeights=0, obeyMaxInfluences=False,
        skinMethod=settings["skinningMethod"], maximumInfluences=max(1, settings["maxInfluences"]),
    )[0]
    try:
        fn = oma.MFnSkinCluster(om.MSelectionList().add(bound).getDependNode(0))
        influence_paths = fn.influenceObjects()
        if set(entries) != {influence.fullPathName() for influence in influence_paths}:
            raise RuntimeError("The quad copy did not bind to all the original skin influences.")
        _copy_skin_input(cluster, bound, "geomMatrix")
        for influence in influence_paths:
            original = entries[influence.fullPathName()]["physical_index"]
            target = fn.indexForInfluenceObject(influence)
            _copy_skin_input(cluster, bound, f"bindPreMatrix[{original}]", f"bindPreMatrix[{target}]")
            _copy_skin_input(cluster, bound, f"matrix[{original}]", f"matrix[{target}]")

        mesh = _mesh(output)
        path = mesh.getPath()
        component = _all_vertex_component(mesh.numVertices)
        ordered = [entries[influence.fullPathName()]["weights"] for influence in influence_paths]
        indices = [fn.indexForInfluenceObject(influence) for influence in influence_paths]
        initial, width = fn.getWeights(path, component)
        expected = array("d")
        # Maya commands keep authored weights in the same Undo/Redo operation as the skin node.
        for vertex, row in enumerate(rows):
            if checkpoint:
                checkpoint()
            weights = [sum(values[v] * amount for v, amount in row) for values in ordered]
            if any(not math.isfinite(weight) or weight < -1e-8 for weight in weights) or sum(weights) <= 0:
                raise RuntimeError(f"Could not transfer valid skin weights to quad vertex {vertex}.")
            weights = [max(0.0, weight) for weight in weights]
            expected.extend(weights)
            for column, (index, weight) in enumerate(zip(indices, weights)):
                if weight != initial[vertex * width + column]:
                    cmds.setAttr(f"{bound}.weightList[{vertex}].weights[{index}]", weight)
        blend = skin_data["blend_weights"]
        values = [sum(blend[v] * amount for v, amount in row) for row in rows] if blend else []
        if values:
            if any(not math.isfinite(weight) or not -1e-8 <= weight <= 1 + 1e-8 for weight in values):
                raise RuntimeError("Could not transfer valid dual-quaternion blend weights.")
            values = [min(1.0, max(0.0, weight)) for weight in values]
            cmds.setAttr(f"{bound}.blendWeights[0:{len(values) - 1}]", *values, size=len(values))
        for attribute in ("skinningMethod", "normalizeWeights", "maintainMaxInfluences", "weightDistribution",
                          "dqsSupportNonRigid", "deformUserNormals", "envelope"):
            _copy_skin_input(cluster, bound, attribute)

        actual, _ = fn.getWeights(path, component)
        actual_blend = fn.getBlendWeights(path, component) if values else ()
        if (len(actual) != len(expected) or len(actual_blend) != len(values)
                or any(not math.isclose(a, b, abs_tol=1e-8) for a, b in zip(actual, expected))
                or any(not math.isclose(a, b, abs_tol=1e-7) for a, b in zip(actual_blend, values))):
            raise RuntimeError("The quad copy failed skin-weight readback.")
        source_points = _mesh(skin_data["source_shape"]).getPoints(om.MSpace.kWorld)
        result_points = mesh.getPoints(om.MSpace.kWorld)
        tolerance = max(_surface_tolerance([tuple(point)[:3] for point in source_points]) * 0.002, 1e-6)
        if (any(not all(math.isfinite(point[axis]) for axis in range(3)) for point in result_points)
                or any(result_points[target].distanceTo(source_points[source]) > tolerance
                       for target, source in exact)):
            raise RuntimeError("The quad copy did not follow the original rig at matching vertices.")
        pose_error = max((result_points[t].distanceTo(source_points[s]) for t, s in exact), default=0.0)
        if verify_interpolated_pose and len(exact) < len(rows):
            mesh_limit = _surface_tolerance([tuple(p)[:3] for p in source_points])
            for target, row in enumerate(rows):
                if checkpoint and target % 256 == 0:
                    checkpoint()
                expected_point = om.MPoint(*(sum(source_points[v][axis] * w for v, w in row)
                                             for axis in range(3)))
                error = result_points[target].distanceTo(expected_point)
                local_span = max((source_points[v].distanceTo(source_points[u])
                                  for v, _ in row for u, _ in row), default=0.0)
                limit = max(tolerance, min(mesh_limit, local_span * 0.02))
                if not math.isfinite(error) or error > limit:
                    raise RuntimeError(f"The rebuilt skin moved vertex {target} by {error:.4g} scene units "
                                       f"in the current pose (limit {limit:.4g}).")
                pose_error = max(pose_error, error)
        return bound, len(exact), pose_error
    except Exception:
        cmds.delete(bound)
        raise


def _stitch_mouth_walls(points, quads, weights, loops, midpoints, walls, required_diagonals):
    replaced = set().union(*(wall[0] for _, wall in walls))
    retained = [i for i, (owner, _) in enumerate(weights) if owner not in replaced]
    diagonals = {new: required_diagonals[old] for new, old in enumerate(retained)
                 if old in required_diagonals}
    quads = [quads[i] for i in retained]
    weights = [weights[i] for i in retained]
    wall_loops = []
    wall_diagonals = {}
    for guide, (_, corners, faces, splits, columns, rows, score) in walls:
        vertices = []
        for key, _, position, _ in corners:
            if key is None:
                vertices.append(len(points))
                points.append(position)
            else:
                vertices.append(key[0] if len(key) == 1 else midpoints[key])
        for face, split in zip(faces, splits):
            wall_diagonals[len(quads)] = tuple(vertices[i] for i in split)
            quads.append(tuple(vertices[i] for i in face))
            samples = tuple(corners[i][1] for i in face)
            weights.append((samples[0][0], samples))
        for row in range(1, rows):
            ring = vertices[row * columns:(row + 1) * columns]
            wall_loops.append((guide, row, {tuple(sorted((a, b))) for a, b in
                                            zip(ring, ring[1:] + ring[:1])}, score))
    active = sorted({v for quad in quads for v in quad})
    compact = {v: i for i, v in enumerate(active)}

    def contour(edges):
        return {tuple(sorted((compact[a], compact[b]))) for a, b in edges}

    required_diagonals.clear()
    required_diagonals.update({face: tuple(compact[v] for v in edge) for face, edge in diagonals.items()})
    return ([points[v] for v in active], [tuple(compact[v] for v in quad) for quad in quads],
            weights, [contour(edges) for edges in loops],
            [(guide, row, contour(edges), score) for guide, row, edges, score in wall_loops],
            {face: tuple(compact[v] for v in edge) for face, edge in wall_diagonals.items()})


def _native_contour(result, edges, edge_ids):
    if not edges <= edge_ids.keys():
        return ()
    ids = sorted(edge_ids[edge] for edge in edges)
    cycles = _cycles(result, ids)
    if len(cycles) != 1:
        return ()
    expected = set(ids)
    starts = [ids[i * len(ids) // 4] for i in range(4)]
    if any(set(cmds.polySelect(result.fullPathName(), edgeLoop=start, noSelection=True) or ()) != expected
           for start in starts):
        return ()
    return cycles[0]


def _audit_quad_flow(source, result, space=om.MSpace.kWorld, *, problems=None, checkpoint=None):
    arguments = []
    for mesh in (source, result):
        points = [tuple(point)[:3] for point in mesh.getPoints(space)]
        counts, indices = mesh.getVertices()
        vertices = iter(indices)
        faces = [tuple(next(vertices) for _ in range(count)) for count in counts]
        arguments.extend((points, faces))
    return audit_quad_flow(*arguments, problems=problems, checkpoint=checkpoint)


def _pinched_patches(result, quality):
    return quality["distorted_patch"] >= 8 or quality["distorted_faces"] > 0.06 * result.numPolygons


def _check_rebuilt_flow(result, quality):
    if quality["inherited_faces"]:
        raise _InheritedTriangleFlow(
            f"{quality['inherited_faces']:,} quads still follow the source triangle layout "
            f"(largest connected patch {quality['inherited_patch']:,})."
        )
    if _pinched_patches(result, quality):
        raise _RebuildRejected(
            f"The rebuilt mesh has clusters of pinched or folded quads "
            f"({quality['distorted_faces']:,} affected, largest patch {quality['distorted_patch']:,})."
        )


def _check_guide_quad_quality(result, strips, space=om.MSpace.kWorld):
    guided_faces = {face for strip in strips for face in strip}
    if not guided_faces:
        return
    points = result.getPoints(space)
    pinched = sum(quad_is_distorted(tuple(tuple(points[vertex])[:3]
                                          for vertex in result.getPolygonVertices(face)))
                  for face in guided_faces)
    if pinched:
        raise _RebuildRejected(
            f"Marked animation loops contain {pinched:,} pinched or folded quads. "
            "Try adjusting the guide or using a different quad target."
        )


def _tapered_copy(source, name, budget, *, automatic=False, checkpoint=None):
    """Try closed quad rows on independently tapered shells with a continuous seam."""
    polygons = [tuple(source.getPolygonVertices(i)) for i in range(source.numPolygons)]
    parts = list(_shells(polygons))
    if not parts or any(sum(len(linked) == 1 for linked in edges.values()) != 4 for _, _, edges in parts):
        return None
    names = _uv_sets(source)
    if len(names) != 1:
        return None
    uv_set = names[0]
    assigned = list(_uv_face_ids(source, uv_set))
    if any(not ids for ids in assigned):
        return None
    _, charts = source.getUvShellsIds(uv_set)
    _, materials = source.getConnectedShaders(source.getPath().instanceNumber())
    if any(len({charts[index] for face in faces for index in assigned[face]}) != 1
           or (len(materials) and len({materials[face] for face in faces}) != 1)
           for faces, _, _ in parts):
        return None

    source_points = [tuple(point)[:3] for point in source.getPoints(om.MSpace.kWorld)]
    tolerance = _surface_tolerance(source_points)
    uv_positions = list(zip(*source.getUVs(uv_set)))
    triangles, origins = _triangulate_source(source)
    shell_for_face = {face: i for i, (faces, _, _) in enumerate(parts) for face in faces}
    groups = [[] for _ in parts]
    for i, (face, _, _) in enumerate(origins):
        groups[shell_for_face[face]].append(i)
    choices = []
    for i, indices in enumerate(groups, start=1):
        if checkpoint is not None:
            checkpoint(f"Fitting closed rings on shell {i} of {len(groups)}…", i - 1, len(groups))
        corners = [tuple(assigned[origins[i][0]][j] for j in origins[i][2]) for i in indices]
        layouts = tapered_layout_options(source_points, [triangles[i] for i in indices], corners, uv_positions,
                                          surface_tolerance=tolerance)
        if not layouts:
            return None
        choices.append(layouts)
    if checkpoint is not None:
        checkpoint("Finished fitting the shells. Choosing a closed-ring layout…", len(groups), len(groups))
    if automatic:
        minimum = sum(min(option[0] for option in group) for group in choices)
        budget = min(50000, max(budget, minimum))
    plan = select_tapered_layouts(choices, budget)
    if not plan:
        return None

    points, quads, weights = [], [], []
    rings = []
    for indices, (columns, layout) in zip(groups, plan):
        part_points, part_faces, samples = layout
        offset = len(points)
        points.extend(part_points)
        quads.extend(tuple(offset + vertex for vertex in face) for face in part_faces)
        for row in samples:
            corners = [next(_source_polygon_weights([(indices[face], [blend])], origins))
                       for face, blend in row]
            weights.append((corners[0][0], [(face, values[0]) for face, values in corners]))
        rows = (len(part_points) - 1) // columns
        rings.extend(tuple(range(offset + row * columns, offset + (row + 1) * columns))
                     for row in range(1, rows - 1))

    output = _make_weighted_copy(source, name, points, quads, weights, corner_sources=True)
    try:
        result = _mesh(output)
        shape = result.fullPathName()
        quality = _audit_quad_flow(source, result)
        _check_rebuilt_flow(result, quality)
        _check_protected_surface(source, result)
        if (any(_mesh_issues(shape).values())
                or cmds.polyEvaluate(shape, shell=True) != len(parts)
                or uv_review(source.fullPathName(), shape, compare_seams=True)[1]):
            cmds.delete(output)
            return None
        edge_ids = {tuple(sorted(result.getEdgeVertices(edge))): edge for edge in range(result.numEdges)}
        for ring in rings:
            edges = {edge_ids[tuple(sorted(pair))] for pair in zip(ring, (*ring[1:], ring[0]))}
            if set(cmds.polySelect(shape, edgeLoop=min(edges), noSelection=True) or ()) != edges:
                cmds.delete(output)
                return None
        return result, quality, len(parts), len(rings), budget
    except _RebuildRejected:
        cmds.delete(output)
        return None
    except Exception:
        cmds.delete(output)
        raise



def _refined_copy(source, name, zones, *, repair=False, target_faces=None, rings_per_bend=2,
                  allow_hinges=True, skin_input=None, bind_skin=None, report=None,
                  rebuild_lips=True, validate_flow=False):
    geometry, skin_data = skin_input or (source, None)
    triangles, origins = _triangulate_source(geometry)
    space = om.MSpace.kObject if skin_data else om.MSpace.kWorld
    base_points = [tuple(point)[:3] for point in geometry.getPoints(space)]
    points = base_points
    original_triangles = defaultdict(list)
    for index, (face, _, _) in enumerate(origins):
        original_triangles[face].append(index)
    bands = []
    lip_rims = {}
    provenance = None
    if repair:
        points, triangles, provenance = repair_triangles(points, triangles)
        repaired_faces = defaultdict(list)
        for index, (original, _) in enumerate(provenance):
            repaired_faces[original].append(index)
        for zone in zones:
            faces = [repaired for face in zone.faces for triangle in original_triangles[face]
                     for repaired in repaired_faces[triangle]]
            bands.append(repaired_band(triangles, faces))
    else:
        for index, zone in enumerate(zones):
            boundaries = zone.boundaries if zone.kind == "bend" else _inner_border_first(
                source, geometry, space, zone.boundaries)
            if zone.kind == "lips":
                lip_rims[index] = {tuple(sorted(source.getEdgeVertices(edge))) for edge in boundaries[0]}
            borders = [{vertex for edge in edges for vertex in source.getEdgeVertices(edge)} for edges in boundaries]
            faces = [triangle for face in zone.faces for triangle in original_triangles[face]]
            bands.append((faces, *borders))
    required_diagonals = {}
    walls = []
    wall_loops = []
    wall_diagonals = {}
    subdivided = set() if validate_flow else None
    if target_faces is not None:
        can_pair, original_corner, sample_uvs = _density_pair_filter(
            source, triangles, origins, points, provenance, base_points)
        blocked = {face for faces, _, _ in bands for face in faces}
        for index, rim in lip_rims.items() if rebuild_lips else ():
            wall = rebuild_mouth_wall(points, triangles, blocked, rim, can_pair, sample_uvs, _hinge_diagonals)
            if wall:
                walls.append((index, wall))
                blocked.update(wall[0])
        midpoints = {} if walls else None
        points, quads, weights, loops = refine(points, triangles, bands, target_faces=target_faces,
                                              can_pair=can_pair, rings_per_bend=rings_per_bend,
                                              check_diagonals=_hinge_diagonals if allow_hinges else None,
                                              required_diagonals=required_diagonals,
                                              facial_bands={i for i, zone in enumerate(zones) if zone.kind != "bend"},
                                              edge_midpoints=midpoints, subdivided_triangles=subdivided)
        if walls:
            points, quads, weights, loops, wall_loops, wall_diagonals = _stitch_mouth_walls(
                points, quads, weights, loops, midpoints, walls, required_diagonals)
        source_weights = []
        for owner, corners in weights:
            face = origins[provenance[owner][0] if provenance is not None else owner][0]
            expanded = [original_corner(index, weights_at_corner) for index, weights_at_corner in corners]
            source_weights.append((face, [(origin, values[0]) for origin, values in expanded]))
    else:
        points, quads, weights, loops = refine(points, triangles, bands, subdivided_triangles=subdivided)
        source_weights = weights
    if subdivided:
        replaced = {triangle for _, wall in walls for triangle in wall[0]}
        inherited = set()
        for triangle in subdivided - replaced:
            original = provenance[triangle][0] if provenance is not None else triangle
            face, arity, _ = origins[original]
            if arity == 3:
                inherited.add(face)
        if inherited:
            raise _InheritedTriangleFlow(
                f"{len(inherited):,} source faces would keep the source triangle layout."
            )
    if target_faces is None and repair:
        source_weights = []
        for face, quad in weights:
            original, triangle = provenance[face]
            corners = tuple(
                tuple(sum(corner[i] * triangle[i][axis] for i in range(3)) for axis in range(3))
                for corner in quad
            )
            source_weights.append((original, corners))
    if target_faces is None:
        source_weights = list(_source_polygon_weights(source_weights, origins))
    output = None
    try:
        output = _make_weighted_copy(source, name, points, quads, source_weights,
                                     corner_sources=target_faces is not None)
        result = _mesh(output)
        if any(not _has_diagonal(result, face, *edge) for face, edge in required_diagonals.items()):
            cmds.delete(output)
            output = None
            return _refined_copy(source, name, zones, repair=repair, target_faces=target_faces,
                                 rings_per_bend=rings_per_bend, allow_hinges=False, skin_input=skin_input,
                                 bind_skin=bind_skin, report=report, rebuild_lips=rebuild_lips,
                                 validate_flow=validate_flow)
        edge_ids = {tuple(sorted(result.getEdgeVertices(edge))): edge for edge in range(result.numEdges)}
        matches = []
        for contour in loops:
            ring = _native_contour(result, contour, edge_ids)
            if not ring:
                raise ValueError("The marked faces produced an incomplete loop. Try a narrower band around the joint.")
            matches.append(ring)
        inner_rings = [_native_contour(result, contour, edge_ids) for _, _, contour, _ in wall_loops]
        inner_faces = list(_verified_face_loops(result.fullPathName(), inner_rings))
        if (any(not ring or len(ring) != len(faces) for ring, faces in zip(inner_rings, inner_faces))
                or any(not _has_diagonal(result, face, *edge) for face, edge in wall_diagonals.items())):
            cmds.delete(output)
            output = None
            return _refined_copy(source, name, zones, repair=repair, target_faces=target_faces,
                                 rings_per_bend=rings_per_bend, allow_hinges=allow_hinges,
                                 skin_input=skin_input, bind_skin=bind_skin, report=report, rebuild_lips=False,
                                 validate_flow=validate_flow)
        if cmds.polyInfo(result.fullPathName(), nonManifoldEdges=True, nonManifoldVertices=True, laminaFaces=True):
            raise RuntimeError("The quad copy has invalid geometry. Check the source mesh for overlapping faces.")
        if validate_flow:
            quality = _audit_quad_flow(geometry, result, space)
            _check_rebuilt_flow(result, quality)
            guide_faces = list(_verified_face_loops(result.fullPathName(), matches))
            _check_guide_quad_quality(result, (*guide_faces, *inner_faces), space)
        if bind_skin:
            rows = _refined_skin_samples(result, quads, source_weights, source)
            result = bind_skin(output, result, rows=rows)
        inner_guides = []
        for (guide, row, _, _), ring, faces in zip(wall_loops, inner_rings, inner_faces):
            label = f"Lips {guide + 1} · mouth wall {row}"
            stem = f"{output.rsplit('|', 1)[-1]}_Lips{guide + 1:02d}_MouthWall{row:02d}"
            shape = result.fullPathName()
            cmds.sets([f"{shape}.e[{edge}]" for edge in ring], name=stem + "_Loop")
            cmds.sets([f"{shape}.f[{face}]" for face in faces], name=stem + "_FaceLoop")
            inner_guides.append((label, ring, faces))
        if report is not None:
            if validate_flow:
                report.update(quality)
            report["mouth_wall_loops"] = inner_guides
            report["mouth_walls_rebuilt"] = len(walls)
            report["mouth_wall_quality"] = [wall[-1] for _, wall in walls]
            report["mouth_walls_requested"] = len(lip_rims)
        return cmds.ls(output, long=True)[0], result.numPolygons, tuple(matches)
    except Exception:
        if output and cmds.objExists(output):
            cmds.delete(output)
        raise


class _RebuildRejected(RuntimeError):
    """A candidate mesh failed the topology or UV checks."""


class _AutoTimeLimit(RuntimeError):
    """The current Auto strategy has exhausted its verification time."""


class _OpeningsChanged(_RebuildRejected):
    """The candidate changed the source mesh's openings."""


class _RebuildUVRejected(_RebuildRejected):
    """Projection onto the candidate could not preserve the source UV layout."""


class _InheritedTriangleFlow(_RebuildRejected):
    """The candidate reproduced part of the source triangulation."""


def _surface_tolerance(points):
    axes = zip(*points)
    diagonal = sum((max(axis) - min(axis)) ** 2 for axis in axes) ** 0.5
    return max(diagonal * 0.005, 1e-9)


def _check_protected_surface(source, result, *, checkpoint=None):
    """Reject visibly displaced surfaces when exact refinement cannot be used."""
    space = om.MSpace.kWorld
    source_points = source.getPoints(space)
    tolerance = _surface_tolerance([tuple(point)[:3] for point in source_points])
    for mesh, other in ((source, result), (result, source)):
        if checkpoint is not None:
            checkpoint()
        # Bake Maya's actual triangles into transient world-space mesh data.
        # One intersector then serves all queries against that surface.
        other_points = other.getPoints(space)
        _, triangles = other.getTriangles()
        safe_radius = 0.0
        if triangles:
            surface_data = om.MFnMeshData().create()
            surface = om.MMeshIntersector()
            try:
                om.MFnMesh().create(other_points, [3] * (len(triangles) // 3), triangles, parent=surface_data)
                surface.create(surface_data)
            except (RuntimeError, ValueError):
                pass  # Maya can still query the original surface.
            else:
                roundoff = max(abs(point[axis]) for point in other_points for axis in range(3)) * 1e-6
                safe_radius = max(0.0, tolerance - roundoff)

        def check(point):
            # A close hit proves the sample is in tolerance. Use the original
            # Maya check for misses and values near the precision boundary.
            hit = surface.getClosestPoint(point, safe_radius) if safe_radius else None
            if hit is not None and point.distanceTo(om.MPoint(hit.point)) <= safe_radius:
                return
            nearest, _ = other.getClosestPoint(point, space)
            distance = point.distanceTo(nearest)
            if distance > tolerance:
                raise _RebuildRejected(f"The fresh layout moved the surface too far "
                                       f"(sample {distance:.4g}, limit {tolerance:.4g} scene units).")

        points = source_points if mesh is source else mesh.getPoints(space)
        faces = om.MItMeshPolygon(mesh.dagPath())
        while not faces.isDone():
            if checkpoint is not None and faces.index() % 128 == 0:
                checkpoint()
            check(faces.center(space))
            faces.next()
        for index, point in enumerate(points):
            if checkpoint is not None and index % 128 == 0:
                checkpoint()
            check(point)


def _match_rebuilt_guides(result, guides):
    if not guides:
        return ()
    points = result.getPoints(om.MSpace.kWorld)
    segments = _segments(result, points, range(result.numEdges))
    used = set()
    matches = []
    for guide in guides:
        loop = _match_loop(result.fullPathName(), result, segments, guide, used)
        used.update(loop)
        matches.append(loop)
    return tuple(matches)


def _repair_rebuilt_patches(source, result, guides, quality, problems, checkpoint, audit_checkpoint=None):
    """Try alternate diagonals before projecting any source attributes."""
    if not (quality["inherited_faces"] or _pinched_patches(result, quality)):
        return result, quality
    if not problems:
        return result, quality
    counts, connectivity = result.getVertices()
    vertices = iter(connectivity)
    faces = [tuple(next(vertices) for _ in range(count)) for count in counts]
    points = [tuple(point)[:3] for point in result.getPoints(om.MSpace.kWorld)]
    matches = _match_rebuilt_guides(result, guides)
    if any(not loop for loop in matches):
        return result, quality
    protected_vertices = {v for loop in matches for edge in loop for v in result.getEdgeVertices(edge)}
    protected_faces = {index for index, face in enumerate(faces) if protected_vertices.intersection(face)}
    protected_edges = _retopology_feature_edges(result)

    def try_proposal(proposal):
        if checkpoint is not None:
            checkpoint("Checking alternate edge flow in local patches…")
        old_shape = result.fullPathName()
        path = result.getPath()
        path.pop()
        new_node = om.MFnMesh().create(result.getPoints(om.MSpace.kObject), counts,
                                     [vertex for face in proposal for vertex in face], parent=path.node())
        new_path = om.MDagPath.getAPathTo(new_node)
        candidate = om.MFnMesh(new_path)
        new_problems = {}
        accepted = False
        try:
            if any(_mesh_issues(candidate.fullPathName()).values()):
                return None
            if len(_open_rims(candidate)) != len(_open_rims(result)):
                return None
            new_quality = _audit_quad_flow(source, candidate, problems=new_problems, checkpoint=audit_checkpoint)
            if any(new_problems[kind] - problems[kind] for kind in ("inherited", "distorted")):
                return None
            if not any(new_problems[kind] < problems[kind] for kind in ("inherited", "distorted")):
                return None
            try:
                _check_protected_surface(source, candidate, checkpoint=_paced_checkpoint(
                    checkpoint, "Checking the repaired surface…"))
            except _RebuildRejected:
                return None
            if matches:
                edge_ids = {tuple(sorted(candidate.getEdgeVertices(edge))): edge
                            for edge in range(candidate.numEdges)}
                for loop in matches:
                    keys = {tuple(sorted(result.getEdgeVertices(edge))) for edge in loop}
                    if not _native_contour(candidate, keys, edge_ids):
                        return None
            cmds.delete(old_shape)
            accepted = True
            return candidate, new_quality, new_problems
        finally:
            if not accepted:
                cmds.delete(new_path.fullPathName())

    current = faces
    repaired = set()
    for _ in range(2):
        failing = problems["inherited"] | problems["distorted"]
        distorted_options = ((), problems["distorted"]) if problems["distorted"] else ((),)
        previous_proposal = None
        for distorted in distorted_options:
            proposal, changed = reroute_quad_pairs(
                points, current, failing, protected_edges, protected_faces, distorted=distorted,
            )
            if not changed or proposal == previous_proposal:
                continue
            previous_proposal = proposal
            accepted = try_proposal(proposal)
            if accepted is not None:
                result, quality, problems = accepted
                current = proposal
                repaired.update(changed)
                break
        else:
            break
        if not (quality["inherited_faces"] or _pinched_patches(result, quality)):
            break
        matches = _match_rebuilt_guides(result, guides)
        if any(not loop for loop in matches):
            break
    if repaired:
        quality["locally_retopologized_faces"] = len(repaired)
    return result, quality


def _retopology_feature_edges(mesh, *, include_open=True):
    """Return existing UV cuts, material borders and open edges as vertex pairs."""
    from maya_retopology_materials import face_materials

    faces = [tuple(mesh.getPolygonVertices(face)) for face in range(mesh.numPolygons)]
    uses = defaultdict(list)
    for face, vertices in enumerate(faces):
        for a, b in zip(vertices, vertices[1:] + vertices[:1]):
            uses[tuple(sorted((a, b)))].append(face)
    materials = face_materials(mesh)
    uv_corners = [
        [dict(zip(vertices, ids)) for vertices, ids in zip(faces, _uv_face_ids(mesh, name))]
        for name in _uv_sets(mesh)
    ]
    features = set()
    for edge, linked in uses.items():
        if len(linked) != 2:
            if include_open:
                features.add(edge)
            continue
        left, right = linked
        if len(materials) and materials[left] != materials[right]:
            features.add(edge)
        elif any(any(corners[left].get(v) != corners[right].get(v) for v in edge)
                 for corners in uv_corners):
            features.add(edge)
    return features


def _paced_checkpoint(checkpoint, message):
    if checkpoint is None:
        return None
    next_update = time.monotonic()

    def update():
        nonlocal next_update
        now = time.monotonic()
        if now >= next_update:
            checkpoint(message)
            next_update = now + 0.5

    return update


def _rebuild_candidate(mesh, transform, name, target_faces, boundaries, guides, *,
                       preserve_layout, preprocess, protect_surface=False, compare_uv_seams=False,
                       checkpoint=None, feature_edges=(), paint_check=None):
    shape = mesh.fullPathName()
    output = None
    try:
        output = cmds.duplicate(transform, name=name, returnRootsOnly=True)[0]
        output = cmds.ls(output, long=True)[0]
        cmds.delete(output, constructionHistory=True)
        if output.count("|") > 1:
            output = cmds.parent(output, world=True, absolute=True)[0]
            output = cmds.ls(output, long=True)[0]
        copied_shape = cmds.listRelatives(output, shapes=True, noIntermediate=True, fullPath=True, type="mesh")[0]
        tag_name = ""
        if guides or feature_edges:
            copy = _mesh(copied_shape)
            guide_vertices = {
                tuple(sorted(mesh.getEdgeVertices(edge)))
                for edges in boundaries for edge in edges
            }
            guide_vertices.update(feature_edges)
            edge_ids = [
                edge for edge in range(copy.numEdges)
                if tuple(sorted(copy.getEdgeVertices(edge))) in guide_vertices
            ]
            if len(edge_ids) != len(guide_vertices):
                raise _RebuildRejected("Could not map all guide edges to the working mesh.")
            # Maya accepts one feature tag. Combine the seam and bend constraints in that tag.
            tag_name = "aminateRetopologyGuides"
            tag_attr = f"{copied_shape}.componentTags"
            tag_indices = cmds.getAttr(tag_attr, multiIndices=True) or []
            tag_attr += f"[{max(tag_indices, default=-1) + 1}]"
            cmds.setAttr(f"{tag_attr}.componentTagName", tag_name, type="string")
            components = [f"e[{edge}]" for edge in edge_ids]
            cmds.setAttr(f"{tag_attr}.componentTagContents",
                         len(components), *components, type="componentList")
        try:
            cmds.polyRetopo(
                output, constructionHistory=True, replaceOriginal=True,
                targetFaceCount=target_faces, targetFaceCountTolerance=20,
                preserveHardEdges=False, preprocessMesh=preprocess,
                useFeatureTags=bool(tag_name), featureTags=tag_name,
            )
        except RuntimeError as error:
            raise _RebuildRejected(f"Maya could not rebuild this candidate. {error}") from error
        cmds.delete(output, constructionHistory=True)
        result = _mesh(output)
        if checkpoint is not None:
            checkpoint("Checking rebuilt geometry…")
        if not result.numPolygons or any(count != 4 for count in result.getVertices()[0]):
            raise _RebuildRejected("Maya could not generate an all-quad mesh from this input.")
        if cmds.polyInfo(result.fullPathName(), nonManifoldEdges=True, nonManifoldVertices=True, laminaFaces=True):
            raise _RebuildRejected("Maya produced invalid geometry. Check the source mesh for overlaps or non-manifold edges.")
        source_shells = cmds.polyEvaluate(shape, shell=True)
        if cmds.polyEvaluate(output, shell=True) != source_shells:
            raise _RebuildRejected("Retopology changed the shell count. Try a higher quad target or process shells individually.")
        source_rims = _open_rims(mesh, require_cycles=paint_check is not None)
        result_rims = _open_rims(result, require_cycles=paint_check is not None)
        if len(result_rims) != len(source_rims):
            raise _OpeningsChanged(
                f"Retopology changed the number of mesh openings ({len(source_rims)} to {len(result_rims)})."
            )
        if source_rims and paint_check is not None:
            _check_opening_contours(mesh, result, source_rims, result_rims, checkpoint)
        if compare_uv_seams:
            problems = {}
            quality = _audit_quad_flow(mesh, result, problems=problems, checkpoint=_paced_checkpoint(
                checkpoint, "Checking quad shape and inherited triangle flow…"))
            result, quality = _repair_rebuilt_patches(
                mesh, result, guides, quality, problems, checkpoint,
                _paced_checkpoint(checkpoint, "Validating the repaired patches…"),
            )
        else:
            quality = _audit_quad_flow(mesh, result)
        _check_rebuilt_flow(result, quality)
        if paint_check is not None:
            quality["checked_openings"] = len(source_rims)
        if protect_surface:
            _check_protected_surface(mesh, result, checkpoint=_paced_checkpoint(
                checkpoint, "Checking the rebuilt surface…"))
        _project_face_materials(mesh, result)
        source_uv_sets = _uv_sets(mesh)
        if source_uv_sets:
            source_islands = {name: _uv_layout(mesh, name)[1] for name in source_uv_sets}
            check_uv_progress = _paced_checkpoint(checkpoint, "Checking projected UV seams and texture alignment…")

            # Closest-point projection can create extra cuts or folds where
            # Maya's projection along the normal maps the same geometry.
            for search_method in (3, 0) if preserve_layout else (3,):
                if checkpoint is not None:
                    checkpoint("Projecting and checking UVs…")
                cmds.transferAttributes(
                    shape, result.fullPathName(), transferUVs=2,
                    transferPositions=0, transferNormals=0, transferColors=0,
                    sampleSpace=0, searchMethod=search_method,
                )
                cmds.delete(output, constructionHistory=True)
                result = _mesh(output)
                transferred_uv_sets = set(_uv_sets(result))
                for uv_name in source_uv_sets:
                    if uv_name in transferred_uv_sets:
                        repair_projected_uv_splits(mesh, result, uv_name, checkpoint=check_uv_progress)
                        mapped, islands, _ = _uv_layout(result, uv_name)
                        if preserve_layout and (mapped < result.numPolygons or islands > source_islands[uv_name]):
                            # The remaining repairs cannot map missing faces or join islands.
                            continue
                        restore_uv_cuts(mesh, result, uv_name, checkpoint=check_uv_progress)
                        if check_uv_progress is not None:
                            check_uv_progress()
                        repair_uv_collapses(result, uv_name)
                        repair_uv_folds(result, uv_name)
                if not preserve_layout:
                    break
                _, uv_issues = uv_review(shape, result.fullPathName(), compare_seams=compare_uv_seams)
                if not uv_issues and paint_check is not None:
                    _copy_texture_uv_links(mesh, result.fullPathName())
                    try:
                        paint_check(result, quality)
                    except _RebuildRejected as error:
                        uv_issues = [str(error)]
                if not uv_issues:
                    break
            else:
                raise _RebuildUVRejected("The rebuilt mesh changed the UV layout. " + ". ".join(uv_issues) + ".")
        elif paint_check is not None:
            paint_check(result, quality)
        matches = _match_rebuilt_guides(result, guides)
        guide_faces = list(_verified_face_loops(result.fullPathName(), matches))
        if any(not faces for faces in guide_faces):
            raise _RebuildRejected("The rebuild could not produce all the marked loops. Refine the guide bands or raise the quad target.")
        _check_guide_quad_quality(result, guide_faces)
        if source_uv_sets:
            result_shape = result.fullPathName()
            current_uv = mesh.currentUVSetName()
            if current_uv in result.getUVSetNames():
                cmds.polyUVSet(result_shape, currentUVSet=True, uvSet=current_uv)
            _copy_texture_uv_links(mesh, result_shape)
        return result, tuple(matches), quality
    except Exception:
        if output and cmds.objExists(output):
            cmds.delete(output)
        raise


def _auto_density_targets(mesh, boundaries):
    """Estimate a starting density from input sampling and protected features."""
    face_sizes, _ = mesh.getVertices()
    triangle_equivalents = sum(size - 2 for size in face_sizes)
    chart_count = max((mesh.getUvShellsIds(name)[0] for name in mesh.getUVSetNames()), default=0)
    guide_edges = sum(len(edges) for edges in boundaries)
    # Reserve more samples for chart boundaries and marked rings. Try a
    # range around the estimate because input tessellation is only a hint.
    estimate = max(100, round(triangle_equivalents * 9 / 16), 48 * chart_count, 2 * guide_edges)
    return tuple(dict.fromkeys(min(50000, max(100, round(estimate * scale)))
                               for scale in (0.45, 0.7, 1.0, 1.45, 2.0)))


def quadrangulate(target_faces=None, zones=(), *, shape=None, preserve_uvs=None, mode="retopology",
                  keep_skeleton=False, report=None, progress=None, stage_progress=None,
                  feature_flow=False, rebake=False, feature_flow_tolerances=None, allow_surface_fallback=False,
                  auto_refine=True, quadwild=False):
    """Make a quad copy. Pass None to choose density for a whole-mesh rebuild."""
    if quadwild and (mode != "retopology" or target_faces is not None or zones or rebake
                     or preserve_uvs is not None or keep_skeleton or allow_surface_fallback):
        raise ValueError("QuadWild uses Auto density on a static mesh with its original paint and automatic features.")
    feature_flow = feature_flow or quadwild
    if feature_flow and report is None:
        report = {}
    selection = om.MGlobal.getActiveSelectionList() if feature_flow else None
    cmds.undoInfo(openChunk=True, chunkName="Aminate Quadrangulate")
    try:
        with ExitStack() as texture_rollback:
            result = _quadrangulate(target_faces, zones, shape=shape, preserve_uvs=preserve_uvs,
                                    mode=mode, keep_skeleton=keep_skeleton, report=report,
                                    progress=progress, stage_progress=stage_progress,
                                    texture_rollback=texture_rollback, feature_flow=feature_flow,
                                    rebake=rebake, feature_flow_tolerances=feature_flow_tolerances,
                                    allow_surface_fallback=allow_surface_fallback, quadwild=quadwild)
            texture_rollback.pop_all()
            if auto_refine and feature_flow and not quadwild and report.get("global_flow_status") == "review":
                def refine(shape, refinement):
                    return _quadrangulate(None, (), shape=shape, preserve_uvs=None, mode="retopology",
                                          keep_skeleton=False, report=refinement, progress=progress,
                                          stage_progress=stage_progress, texture_rollback=texture_rollback,
                                          feature_flow=True, rebake=rebake,
                                          feature_flow_tolerances=feature_flow_tolerances)

                _refine_retained_region(result[0], report, refine)
            return result
    except Exception:
        if selection is not None:
            om.MGlobal.setActiveSelectionList(selection)
        raise
    finally:
        cmds.undoInfo(closeChunk=True)


def _refine_retained_region(shape, report, refine):
    """Continue on the linked review mesh while its local solver commits a measured gain."""
    passes = []
    report["automatic_repairs"] = passes
    for _ in range(3):
        regions = report.get("review_regions") or ()
        if report.get("review_retry_reason") or not regions or not isinstance(regions[0], dict):
            break
        region = regions[0]
        prior = report.get("review_retries", 0)
        refinement = {}
        refine(shape, refinement)
        verified = refinement.get("global_flow_status") == "verified"
        improved = refinement.get("review_retries", 0) > prior
        passes.append(dict(region=region.get("kind", "geometry"),
                           faces=len(region.get("result_face_ids", ())),
                           improved=improved, verified=verified))
        report.update(refinement)
        if verified:
            for key in ("review_reason", "review_regions", "review_retry_reason"):
                report.pop(key, None)
            break
        if not improved:
            break


def _quadrangulate(target_faces, zones, *, shape, preserve_uvs, mode, keep_skeleton, report,
                   progress, stage_progress, texture_rollback, feature_flow=False, rebake=False,
                   feature_flow_tolerances=None, allow_surface_fallback=False, quadwild=False):
    if feature_flow:
        from maya_retopology_global import flow_tolerances
        feature_flow_tolerances = flow_tolerances(feature_flow_tolerances)
        if report is not None:
            report["feature_flow_tolerances"] = feature_flow_tolerances.copy()
    auto_density = target_faces is None
    if not auto_density and not 100 <= target_faces <= 50000:
        raise ValueError("Choose a target between 100 and 50,000 quad faces.")
    shape = shape or (_zone_mesh(zones[0]) if zones else _selected_mesh())
    linked_source = _retopology_source(shape)
    from maya_retopology_review import has_review, retry_review

    selected_mesh = _mesh(shape)
    quadwild_previous = None
    if quadwild:
        from maya_retopology_quadwild import quadwild_layout

        if layout := quadwild_layout(shape):
            if shape == linked_source:
                raise ValueError("The selected QuadWild copy has lost its link to the original mesh.")
            quadwild_previous = selected_mesh, layout
    if has_review(selected_mesh):
        if quadwild:
            raise ValueError("Select the original mesh to run QuadWild.")
        if zones or mode != "retopology" or preserve_uvs is not None or keep_skeleton:
            raise ValueError("Use Rebuild whole mesh on the selected review copy to retry its recorded region.")

        def review_checkpoint(message):
            if ((progress is not None and progress(message) is False)
                    or (stage_progress is not None and stage_progress(message, 0, 0) is False)):
                raise RetopologyCancelled("Local review retry cancelled. The retained copy is unchanged.")

        original = _mesh(linked_source)
        dimensions = texture_dimensions(original, checkpoint=review_checkpoint) if original.getUVSetNames() else None
        quality = retry_review(original, selected_mesh, tolerances=feature_flow_tolerances,
                               dimensions=dimensions, checkpoint=review_checkpoint)
        if report is not None:
            report.update(quality, retopology_source=linked_source, rebuild_targets=())
        cmds.select(shape.rsplit("|", 1)[0], replace=True)
        return shape, selected_mesh.numPolygons, ()
    if not zones:
        shape = linked_source
    if any(_zone_mesh(zone) != shape for zone in zones):
        raise ValueError("All bend guides must belong to the same mesh.")
    mesh = _mesh(shape)
    if preserve_uvs is not None:
        mode = "exact_uv" if preserve_uvs else "draft"
    if mode not in {"animation", "draft", "retopology", "exact_uv", "protected"}:
        raise ValueError("Choose a quadrangulation method.")
    if auto_density and mode != "retopology":
        raise ValueError("Use Rebuild whole mesh for Auto density.")
    if feature_flow and mode != "retopology":
        raise ValueError("Use Rebuild whole mesh for feature-aligned edge flow.")
    if rebake and not feature_flow:
        raise ValueError("Enable Feature-aligned edge flow to rebake paint onto new UVs.")
    if keep_skeleton and mode != "protected":
        raise ValueError("Use Preserve shape and textures to keep the skeleton on the quad copy.")
    facial = any(zone.kind != "bend" for zone in zones)
    if facial and mode != "protected":
        raise ValueError("Use Preserve shape and textures for eyelid and lip guides.")
    skin_input, deformation_driver = _retopology_deformation(mesh, mode, keep_skeleton)
    exact = mode in {"exact_uv", "protected"}
    if exact or mode == "retopology":
        zones = tuple(_complete_bend_band(shape, zone) for zone in zones)
    elif mode == "draft" and any(not zone.boundaries for zone in zones):
        raise ValueError("Select a full band around each marked joint for a whole-mesh rebuild.")
    issues = _mesh_issues(shape)
    repair = any(issues.values())
    if repair and facial:
        raise MeshNeedsCleanup("Fix the mesh on a copy first, then mark eyelid and lip guides on that copy.")
    if exact and issues["overlaps"]:
        raise MeshNeedsCleanup("Remove duplicate faces with Maya Cleanup before creating a quad copy.")
    edge_repair = (auto_density or feature_flow) and bool(issues["edges"])
    auto_repair = (mode == "retopology" and not zones and not issues["overlaps"]
                   and (edge_repair or (issues["vertices"] and not issues["edges"])))
    if repair and not exact and not auto_repair and not (feature_flow and not issues["overlaps"]):
        raise MeshNeedsCleanup("Fix the mesh geometry before creating an animation copy.")
    points = mesh.getPoints(om.MSpace.kWorld)
    boundaries = [edges for zone in zones for edges in zone.boundaries]
    guides = [_segments(mesh, points, edges) for edges in boundaries]
    transform = cmds.listRelatives(shape, parent=True, fullPath=True)[0]
    if cmds.listRelatives(transform, children=True, fullPath=True, type="transform"):
        raise ValueError("Select a mesh without child transforms.")
    if len(cmds.listRelatives(transform, shapes=True, noIntermediate=True, fullPath=True) or []) != 1:
        raise ValueError("Select a transform with one visible mesh shape.")
    name = transform.rsplit("|", 1)[-1].rsplit(":", 1)[-1]
    selection = om.MGlobal.getActiveSelectionList()
    output = None
    working = None
    rest_working = None
    rest_mesh = None
    bound = None
    deformation_nodes = ()
    # Both feature modes rebuild native sheets, fit joint rows and validate
    # contacts across several passes. Keep ordinary quadrangulation's short budget.
    deadline = time.monotonic() + (900 if feature_flow else 180)
    original_mesh, original_shape = mesh, shape
    dimensions = None
    rejected = []
    original_contact = None
    preservation_tried = False
    if report is not None:
        report["retopology_source"] = shape

    def reject(attempt, error):
        rejected.append({"attempt": attempt, "reason": str(error)})
        if report is not None:
            report["rejected_candidates"] = rejected

    def failure_summary():
        reasons = dict.fromkeys(item["reason"] for item in rejected)
        return " ".join(reasons)

    def finish(shape_copy, count, matches):
        attribute = f"{shape_copy}.{_RETOPOLOGY_SOURCE_ATTR}"
        if not cmds.objExists(attribute):
            cmds.addAttr(shape_copy, longName=_RETOPOLOGY_SOURCE_ATTR, attributeType="message", hidden=True)
        cmds.connectAttr(f"{linked_source}.message", attribute, force=True)
        cmds.select(output, replace=True)
        return shape_copy, count, matches

    def global_candidate(source, live, recover, rollback):
        nonlocal output, deformation_nodes, dimensions
        checkpoint("Checking the original topology and paint…" if auto_density and not rebake else
                   "Preparing a whole-mesh edge-flow rebuild…")
        if source.getUVSetNames():
            dimensions = texture_dimensions(source, checkpoint=checkpoint)
        influences = _feature_influence_fields(source, skin_input, deformation_driver) if live else ()
        bend_fields = _marked_bend_feature_fields(source, points, zones, checkpoint)
        guide_options = {"feature_fields": bend_fields} if bend_fields else {}
        if quadwild_previous is not None:
            guide_options["previous"] = quadwild_previous
        result, quality = recover(source, f"{name}_Quads", live=live, dimensions=dimensions,
                                  rebake=rebake, target_faces=target_faces, checkpoint=checkpoint,
                                  feature_influences=influences, allow_authored_transition=not guides,
                                  feature_flow_tolerances=feature_flow_tolerances, allow_review=not guides,
                                  **guide_options)
        try:
            shape_copy = result.fullPathName()
            output = shape_copy.rsplit("|", 1)[0]
            authored_transition = bool(quality.get("authored_transition_method"))
            review_copy = quality.get("global_flow_status") == "review"
            deformation = quality.get("deformation", {})
            deformation_nodes = tuple(deformation.get("nodes", ()))
            if authored_transition and live:
                indexed_driver = quality.get("indexed_driver")
                if not indexed_driver or indexed_driver not in deformation_nodes:
                    if indexed_driver:
                        deformation_nodes += (indexed_driver,)
                    raise _RebuildRejected("The authored transition lacks a verified indexed rig connection.")
            if deformation_nodes:
                source_types = deformation_driver.deformer_types if deformation_driver else ("skinCluster",)
                deformation["source_deformer_types" if authored_transition else "deformer_types"] = source_types
            matches = ()
            if guides:
                matches = tuple(_match_rebuilt_guides(result, guides))
                guide_faces = list(_verified_face_loops(shape_copy, matches))
                if len(guide_faces) != len(guides) or any(not faces for faces in guide_faces):
                    raise _RebuildRejected("The whole-mesh rebuild could not keep every marked bend loop.")
                _check_guide_quad_quality(result, guide_faces)
                _save_loop_sets(shape_copy, matches)
            if review_copy:
                renamed = cmds.rename(output, output.rsplit("|", 1)[-1] + "Review", ignoreShape=True)
                output = (cmds.ls(renamed, long=True) or [renamed])[0]
                result = _mesh(output)
                shape_copy = result.fullPathName()
            checkpoint("Kept the rebuilt mesh as a review copy." if review_copy else
                       "Sparse authored transitions and original paint verified." if authored_transition else
                       "Closed UV contour rows and original paint verified." if quality.get("uv_contour_method") else
                       "Whole-mesh edge flow and paint checks passed.", 1, 1)
            completed = finish(shape_copy, result.numPolygons, matches)
        except Exception:
            try:
                discard_candidate()
            finally:
                if quality.get("global_bake_cleanup"):
                    rollback(quality)
            raise
        if report is not None:
            flow_status = ("review" if review_copy else "authored_transition" if authored_transition else
                           "chart_lattice" if quality.get("chart_lattice_method") else
                           "uv_contours" if quality.get("uv_contour_method") else "verified")
            report.update(quality, rebuild_targets=(), global_flow_status=flow_status,
                          feature_flow_status="global_review" if review_copy else flow_status)
        return completed

    def surface_candidate(*, feature=False):
        nonlocal output, deformation_nodes, dimensions
        from maya_retopology_preservation import recover_surface

        message = ("Tracing connected feature loops on the original surface…" if feature else
                   "Trying a denser layout that follows the original surface…")
        checkpoint(message, 0, 3)
        live = bool(skin_input or deformation_driver)
        source = _mesh(shape) if live else original_mesh
        if dimensions is None and source.getUVSetNames():
            dimensions = texture_dimensions(source, checkpoint=checkpoint)
        options = {}
        if feature:
            fields = _feature_influence_fields(source, skin_input, deformation_driver)
            options.update(feature_flow=True, influence_fields=fields)
        verified = recover_surface(source, f"{name}_Quads", live=live, repair=auto_repair,
                                   dimensions=dimensions, checkpoint=checkpoint, **options)
        if not verified:
            if feature:
                if live and len(set(source.getVertices()[0])) > 1:
                    raise _RebuildRejected(
                        "Feature-aligned loops could not be verified on this rig's non-triangle faces."
                    )
                raise _RebuildRejected("No feature-aligned loops passed the surface and paint checks.")
            detail = "The original surface and paint could not be certified."
            if dimensions and dimensions.issues:
                detail = "Paint verification failed. " + ". ".join(
                    f"{name}: {reason}" for name, reason in dimensions.issues.items())
            reject("Source surface subdivision", detail)
            return None
        result, quality = verified
        output = result.fullPathName().rsplit("|", 1)[0]
        node = quality.get("sector_driver") or quality.get("indexed_driver")
        deformation_nodes = (node,) if node else quality.get("feature_flow_sparse_nodes", ())
        matches = ()
        try:
            if guides:
                matches = tuple(_match_rebuilt_guides(result, guides))
                guide_faces = list(_verified_face_loops(result.fullPathName(), matches))
                if any(not faces for faces in guide_faces):
                    raise _RebuildRejected("The feature-aligned copy could not preserve all marked bend loops.")
                _check_guide_quad_quality(result, guide_faces)
            checkpoint("Verified the quad surface, material assignments and UV sets.", 3, 3)
            if matches:
                _save_loop_sets(result.fullPathName(), matches)
            completed = finish(result.fullPathName(), result.numPolygons, matches)
        except Exception:
            discard_candidate()
            raise
        if report is not None:
            retained_or_sparse = quality.get("feature_flow_retained") or quality.get("feature_flow_sparse")
            report.update(quality, recovered_surface_subdivision=not retained_or_sparse,
                          rebuild_targets=(),
                          subdivision_source_faces=source.numPolygons)
            if feature:
                report["feature_flow_status"] = "local_fallback"
            if deformation_nodes:
                deformer_types = deformation_driver.deformer_types if deformation_driver else ("skinCluster",)
                report["deformation"] = dict(source=source.fullPathName(), nodes=list(deformation_nodes),
                                             deformer_types=deformer_types,
                                             exact_vertices=source.numVertices,
                                             interpolated_vertices=result.numVertices - source.numVertices)
        return completed

    def preserve_after_rejection():
        nonlocal deadline, preservation_tried
        if feature_flow and not allow_surface_fallback:
            return None
        if preservation_tried or not auto_density or mode != "retopology" or zones:
            return None
        preservation_tried = True
        # Reserve a separate verification pass after an exploratory remesh.
        deadline = time.monotonic() + 180
        return surface_candidate()

    def checkpoint(message, completed=0, total=0):
        if ((progress is not None and progress(message) is False)
                or (stage_progress is not None and stage_progress(message, completed, total) is False)):
            raise RetopologyCancelled("Retopology cancelled. The original mesh is unchanged.")
        if auto_density and time.monotonic() >= deadline:
            detail = f" Last completed check: {rejected[-1]['reason']}" if rejected else ""
            raise _AutoTimeLimit("Automatic retopology reached its time budget between stages. "
                               "The original mesh is unchanged." + detail)

    checkpoint.counted = checkpoint

    def verify_contact(mesh_to_check, label):
        from maya_retopology_quad_recovery import native_self_contact
        checkpoint(f"Checking {label} for touching or intersecting surfaces…")
        _, indices = mesh_to_check.getTriangles()
        native_vertices = iter(indices)
        triangles = zip(native_vertices, native_vertices, native_vertices)
        points = [tuple(p)[:3] for p in mesh_to_check.getPoints(om.MSpace.kWorld)]
        contact = native_self_contact(points, triangles, checkpoint=checkpoint)
        if contact["status"] == "contact":
            raise _RebuildRejected(
                f"The {label} has touching or intersecting surfaces at native triangles "
                f"{contact['pair']}. Their separate surface identities require exact reconstruction."
            )
        if contact["status"] != "clear":
            raise _RebuildRejected(f"Could not verify surface separation on the {label}. {contact['reason']}")
        return contact

    def check_paint(candidate, quality):
        nonlocal original_contact
        if not auto_density:
            return
        from maya_retopology_materials import check_materials

        if "recovery_max_vertex_error" in quality:
            from maya_retopology_uv_validation import exact_native_paint
            certified = exact_native_paint(original_mesh, candidate, dimensions, checkpoint)
            if certified is not None:
                materials, accuracy = certified
                if materials["status"] != "ok" or accuracy is not None and accuracy["status"] != "ok":
                    raise _RebuildRejected(materials["reason"] if materials["status"] != "ok"
                                           else describe_error(accuracy))
                quality["material_review"] = materials
                if accuracy is not None:
                    quality["uv_accuracy"] = accuracy
                quality["contact_preservation"] = "same_oriented_native_triangles_and_vertices"
                quality["checked_openings"] = len(_open_rims(original_mesh, require_cycles=True))
                return
        if original_contact is None:
            original_contact = verify_contact(original_mesh, "source mesh")
        verify_contact(candidate, "quad copy")
        quality["contact_preservation"] = "checked_nonincident_triangles"
        if "checked_openings" not in quality:
            source_rims = _open_rims(mesh, require_cycles=True)
            rebuilt_rims = _open_rims(candidate, require_cycles=True)
            if len(source_rims) != len(rebuilt_rims):
                raise _OpeningsChanged(
                    f"Retopology changed the number of mesh openings ({len(source_rims)} to {len(rebuilt_rims)})."
                )
            _check_opening_contours(mesh, candidate, source_rims, rebuilt_rims, checkpoint)
            quality["checked_openings"] = len(source_rims)
        checkpoint("Checking material boundaries against the original mesh…")
        material_review = check_materials(original_mesh, candidate, checkpoint=checkpoint)
        quality["material_review"] = material_review
        if material_review["status"] != "ok":
            raise _RebuildRejected(material_review["reason"])
        if dimensions is None:
            return
        checkpoint("Comparing paint placement with the original mesh…")
        accuracy = check_candidate(original_mesh, candidate, dimensions, checkpoint)
        quality["uv_accuracy"] = accuracy
        if accuracy["status"] != "ok":
            raise _RebuildRejected(describe_error(accuracy))
        if accuracy.get("repair") or edge_repair:
            _, issues = uv_review(original_shape, candidate.fullPathName(), compare_seams=True)
            if issues:
                raise _RebuildRejected("The rebuilt UVs failed the original layout checks. " + ". ".join(issues))

    def verify_deformed_patch(result, source_shape, quality, native_before, fixed_faces):
        from maya_retopology_patch_validation import verify_posed_patch_contact
        from maya_retopology_quad_recovery import _exact_patch_points, _mesh_triangles

        if fixed_faces is not None:
            from maya_retopology_fixed_diagonals import fixed_native_triangles_match

            if not fixed_native_triangles_match(result, fixed_faces):
                raise _RebuildRejected("Attaching the rig changed the verified quad diagonals.")
        source = _mesh(source_shape)
        source_points = [tuple(p)[:3] for p in source.getPoints(om.MSpace.kObject)]
        result_points = [tuple(p)[:3] for p in result.getPoints(om.MSpace.kObject)]
        if source_points != result_points[:len(source_points)]:
            # Regional contact proof assumes surviving vertex IDs also retain
            # their positions. A changed pose prefix needs both full checks.
            verify_contact(source, "posed source mesh")
            verify_contact(result, "posed quad copy")
            quality["posed_contact_preservation"] = "clear_source_and_copy"
        elif (native_before and native_before == (_mesh_triangles(source), _mesh_triangles(result))
              and _exact_patch_points(source_points, result_points, quality["recovery_vertex_sources"])):
            quality["posed_contact_preservation"] = "exact_native_surface"
        elif verify_posed_patch_contact(source, result, checkpoint):
            quality["posed_contact_preservation"] = "clear_edited_regions"
        else:
            raise _RebuildRejected("The deformed local patch could not preserve surface separation.")

    def discard_candidate():
        nonlocal output, bound, deformation_nodes
        for node in (*reversed(deformation_nodes), bound, output):
            if node and cmds.objExists(node):
                cmds.delete(node)
        output, bound, deformation_nodes = None, None, ()
        om.MGlobal.setActiveSelectionList(selection)

    def bind_skin(candidate, result, *, rows=None, same_vertex_ids=False, vertex_mapping=None,
                  local_quality=None):
        nonlocal bound, deformation_nodes
        native_before = None
        fixed_faces = None
        if local_quality and local_quality.get("recovery_corridor_patches") and (deformation_driver or skin_input):
            from maya_retopology_quad_recovery import _native_faces

            fixed_faces = _native_faces(result)
        if (local_quality and local_quality.get("recovery_local_native_cover")
                and (deformation_driver or skin_input)):
            from maya_retopology_quad_recovery import _mesh_triangles

            native_before = _mesh_triangles(original_mesh), _mesh_triangles(result)
        if deformation_driver:
            from maya_retopology_deformation import DeformationMappingError, attach_driver

            paced = _paced_checkpoint(checkpoint, "Connecting and verifying the authored deformation chain…")
            try:
                result, deformation_nodes, exact_count, pose_error = attach_driver(
                    candidate, result, deformation_driver, vertex_mapping=vertex_mapping,
                    same_vertex_ids=same_vertex_ids, checkpoint=paced)
            except DeformationMappingError as error:
                raise _RebuildRejected(str(error)) from error
            if local_quality is not None:
                verify_deformed_patch(result, deformation_driver.shape, local_quality, native_before, fixed_faces)
            if report is not None:
                report["deformation"] = {"source": deformation_driver.shape, "nodes": deformation_nodes,
                                         "deformer_types": deformation_driver.deformer_types,
                                         "exact_vertices": exact_count,
                                         "interpolated_vertices": result.numVertices - exact_count,
                                         "current_pose_max_vertex_error": pose_error}
            return result
        if not skin_input:
            return result
        checkpoint("Transferring skin weights to the existing skeleton…")
        paced = _paced_checkpoint(checkpoint, "Transferring and verifying skin weights…")
        _, skin_data = skin_input
        if rows is None and vertex_mapping is not None:
            from maya_retopology_deformation import DeformationMappingError, validated_point_rows

            try:
                rows = validated_point_rows(result.numVertices, len(skin_data["rest_points"]), vertex_mapping)
            except DeformationMappingError as error:
                raise _RebuildRejected(str(error)) from error
        if rows is None:
            rows = _surface_skin_samples(rest_mesh, result, skin_data,
                                         same_vertex_ids=same_vertex_ids, checkpoint=paced)
        bound, exact_count, pose_error = _bind_quad_copy(
            candidate, result, skin_data, rows, checkpoint=paced, verify_interpolated_pose=auto_density)
        bound_result = _mesh(candidate)
        if local_quality is not None:
            verify_deformed_patch(bound_result, skin_data["source_shape"], local_quality, native_before, fixed_faces)
        elif auto_density and not same_vertex_ids:
            verify_contact(_mesh(skin_data["source_shape"]), "posed source mesh")
            verify_contact(bound_result, "posed quad copy")
        if report is not None:
            report["skin"] = {"cluster": bound, "exact_vertices": exact_count,
                              "interpolated_vertices": len(rows) - exact_count,
                              "current_pose_max_vertex_error": pose_error}
        return bound_result

    def bind_rebuild(result, quality, *, same_vertex_ids=False, local_patch=False):
        mapping = None
        added_sources = quality.get("recovery_vertex_sources")
        if added_sources:
            if auto_repair or quality.get("recovery_source_vertex_count") != original_mesh.numVertices:
                raise _RebuildRejected("The deformation map does not refer to the original source vertices.")
            mapping = {v: ((v, 1.),) for v in range(original_mesh.numVertices)}
            mapping.update(added_sources)
        return bind_skin(output, result, same_vertex_ids=same_vertex_ids and mapping is None,
                         vertex_mapping=mapping, local_quality=quality if local_patch else None)

    try:
        if feature_flow:
            from maya_retopology_global import GlobalFlowUnavailable, recover_global_flow, rollback_global_bake

            if quadwild:
                from maya_retopology_quadwild import recover_quadwild_flow

            recover = recover_quadwild_flow if quadwild else recover_global_flow
            try:
                return global_candidate(mesh, bool(skin_input or deformation_driver),
                                        recover, rollback_global_bake)
            except (GlobalFlowUnavailable, _RebuildRejected, _AutoTimeLimit) as error:
                reject("QuadWild" if quadwild else "Whole-mesh edge flow", error)
                if report is not None:
                    report.update(global_flow_status="unavailable", global_flow_reason=str(error),
                                  feature_flow_status="unavailable", feature_flow_reason=str(error))
                    if getattr(error, "attempts", None):
                        report["global_flow_attempts"] = error.attempts
                if not allow_surface_fallback:
                    if quadwild:
                        if quadwild_previous is not None:
                            raise _RebuildRejected(f"The selected QuadWild review copy was retained. {error}") from error
                        raise _RebuildRejected(f"QuadWild did not return a verified copy. {error}") from error
                    raise _RebuildRejected(
                        "The animation edge-flow rebuild needs more work. "
                        f"{error} The original mesh is unchanged."
                    ) from error
                deadline = time.monotonic() + 180
        if not feature_flow and auto_density and mode == "retopology" and mesh.getUVSetNames():
            from maya_retopology_uv_validation import repair_portable_texture_links

            repaired_links = repair_portable_texture_links(mesh, texture_rollback, checkpoint)
            if repaired_links and report is not None:
                report["relinked_textures"] = repaired_links
        if mode == "retopology" and skin_input:
            checkpoint("Preparing the pre-skin surface without changing the pose…")
            rest_mesh = _skin_rest_copy(mesh, skin_input[1]["rest_points"], f"{name}_SkinWorking")
            rest_working = rest_mesh.fullPathName().rsplit("|", 1)[0]
            mesh, transform = rest_mesh, rest_working
            original_mesh, original_shape = rest_mesh, rest_mesh.fullPathName()
            points = rest_mesh.getPoints(om.MSpace.kWorld)
            guides = [_segments(rest_mesh, points, edges) for edges in boundaries]
        if auto_repair:
            checkpoint("Separating non-manifold fans on a working copy…")
            working = _cleaned_mesh_copy(mesh, f"{name}_RetopologyWorking",
                                         vertex_fans_only=not edge_repair,
                                         verify_attributes=checkpoint if edge_repair else None)
            mesh = _mesh(working)
            remaining = _mesh_issues(mesh.fullPathName())
            if any(remaining.values()):
                raise MeshNeedsCleanup(f"Working copy still has {remaining['edges']} non-manifold edges, "
                                       f"{remaining['vertices']} non-manifold vertices and "
                                       f"{remaining['overlaps']} lamina faces.")
            _, repair_uv_issues = uv_review(original_shape, mesh.fullPathName())
            if repair_uv_issues:
                raise MeshNeedsCleanup("The working copy failed UV preservation. " + ". ".join(repair_uv_issues))
            transform = working
            if report is not None:
                report["separated_vertex_fans"] = issues["vertices"]
                if edge_repair:
                    report["repaired_nonmanifold_edges"] = issues["edges"]
        checkpoint("Planning a new quad layout…")
        if auto_density and original_mesh.getUVSetNames():
            dimensions = texture_dimensions(original_mesh, checkpoint=checkpoint)
        if feature_flow:
            try:
                return surface_candidate(feature=True)
            except (_RebuildRejected, _AutoTimeLimit) as error:
                reject("Local feature-aligned edge flow", error)
                if report is not None:
                    report["local_flow_reason"] = str(error)
                if not auto_density:
                    raise _RebuildRejected("Whole-mesh rebuild did not pass. " + failure_summary()) from error
                deadline = time.monotonic() + 180
        targets = _auto_density_targets(mesh, boundaries) if auto_density else tuple(dict.fromkeys(
            min(50000, max(100, round(target_faces * scale))) for scale in (1.0, 1.15, 0.85)
        ))
        if mode == "animation":
            for candidate_target in targets:
                checkpoint(f"Rebuilding limb loops at about {candidate_target:,} quads…")
                shape_copy, count, matches = _tube_copy(mesh, f"{name}_Quads", zones, candidate_target)
                output = shape_copy.rsplit("|", 1)[0]
                checkpoint("Checking limb loops…")
                result = _mesh(shape_copy)
                quality = _audit_quad_flow(mesh, result)
                try:
                    _check_rebuilt_flow(result, quality)
                    _check_guide_quad_quality(result, _verified_face_loops(shape_copy, matches))
                except _RebuildRejected as error:
                    cmds.delete(output)
                    output = None
                    reject(f"{candidate_target:,} target", error)
                    continue
                _save_loop_sets(shape_copy, matches, per_bend=3)
                if report is not None:
                    report.update(quality, rebuild_targets=targets[:len(rejected) + 1])
                return finish(shape_copy, count, matches)
            raise RuntimeError("No limb rebuild passed the checks. " + failure_summary())
        protected_rebuild = False
        if exact:
            protected = mode == "protected"
            per_bend = 3 if protected else 2
            try:
                output, count, matches = _refined_copy(
                    mesh, f"{name}_Quads", zones, repair=repair,
                    target_faces=target_faces if protected else None,
                    rings_per_bend=per_bend, skin_input=skin_input,
                    bind_skin=bind_skin if skin_input else None, report=report, validate_flow=True,
                )
            except _InheritedTriangleFlow as error:
                if protected and not zones and not keep_skeleton and not repair:
                    protected_rebuild = True
                    reject("Preserve shape and textures", error)
                elif not zones and not keep_skeleton:
                    raise _RebuildRejected(f"{error} Try Rebuild whole mesh for a new layout.") from error
                else:
                    raise
            else:
                result = _mesh(output)
                checkpoint("Checking the surface-preserving copy…")
                _save_loop_sets(result.fullPathName(), matches, per_bend=per_bend, zones=zones)
                return finish(result.fullPathName(), count, matches)
        if mode == "retopology" and not zones:
            tapered_target = targets[-1] if auto_density else target_faces
            checkpoint("Checking for a closed-ring layout…")
            tapered = _tapered_copy(mesh, f"{name}_Quads", tapered_target,
                                   automatic=auto_density, checkpoint=checkpoint)
            if tapered:
                result, quality, shells, rings, tapered_target = tapered
                output = result.fullPathName().rsplit("|", 1)[0]
                try:
                    check_paint(result, quality)
                    checkpoint("Checking the closed-ring copy…", shells, shells)
                    result = bind_rebuild(result, quality)
                except _RebuildRejected as error:
                    reject("Closed rings", error)
                    discard_candidate()
                else:
                    if report is not None:
                        report.update(quality, rebuild_targets=(tapered_target,), tapered_shells=shells,
                                      tapered_rings=rings)
                    return finish(result.fullPathName(), result.numPolygons, ())
            if auto_density:
                from functools import partial
                from maya_retopology_quad_recovery import recover_mixed_quad_copy, recover_quad_copy, recover_local_quad_copy
                from maya_retopology_disk_patch import recover_disk_quad_copy
                from maya_retopology_corridor import recover_corridor_quad_copy
                from maya_retopology_local_patch import recover_strip_quad_copy
                from maya_retopology_patch_validation import certify_disk, certified_native_cover

                recoveries = [
                    (recover_quad_copy, "Recovered quads", "recovered_quads"),
                    (recover_mixed_quad_copy, "Recovered mixed patches", "recovered_mixed_quads"),
                ]
                # Local certificates refer to original vertex and face IDs.
                if not auto_repair:
                    recoveries.extend((
                        (recover_local_quad_copy, "Native surface reconstruction", "recovered_local_patch"),
                        (partial(recover_disk_quad_copy, dimensions=dimensions, certify=certify_disk),
                         "Local disk reconstruction", "recovered_local_patch"),
                        (partial(recover_strip_quad_copy, dimensions=dimensions),
                         "Local strip reconstruction", "recovered_local_patch"),
                    ))
                    rig_shape = deformation_driver.shape if deformation_driver else (
                        skin_input[1]["source_shape"] if skin_input else None)
                    # A corridor locks native diagonals across the output shape. On a
                    # moving Best Shape source even unedited eyelid quads can switch
                    # their split. A neutral-pose certificate cannot cover that change.
                    if rig_shape:
                        split_plug = rig_shape + ".quadSplit"
                        fixed_split = (cmds.getAttr(split_plug, asString=True) in ("Left", "Right")
                                       and not cmds.connectionInfo(split_plug, isDestination=True))
                    if not rig_shape or fixed_split:
                        recoveries.append((partial(recover_corridor_quad_copy, dimensions=dimensions),
                                           "Local corridor reconstruction", "recovered_local_patch"))
                    else:
                        reject("Local corridor reconstruction", "The rig can change native quad diagonals "
                               "during animation. A fixed split could alter contact on untouched faces.")
                for recover, label, flag in recoveries:
                    checkpoint(f"Checking for {label.lower()}…", 0, 2)
                    recovered = recover(mesh, f"{name}_Quads", checkpoint=checkpoint)
                    if not recovered:
                        continue
                    result, quality = recovered
                    output = result.fullPathName().rsplit("|", 1)[0]
                    try:
                        checkpoint("Measuring recovered quads against the original mesh…", 1, 2)
                        local_patch = flag == "recovered_local_patch"
                        if local_patch and quality.get("recovery_local_native_cover"):
                            certificate = certified_native_cover(original_mesh, result, dimensions, quality, checkpoint)
                            if not certificate:
                                raise _RebuildRejected("The native patch could not verify texture or contact preservation.")
                            quality.update(certificate)
                        elif not local_patch:
                            check_paint(result, quality)
                        elif not quality.get("verified_local_disks"):
                            raise _RebuildRejected("The local patch has no verified surface and paint correspondence.")
                        result = bind_rebuild(result, quality, same_vertex_ids=not auto_repair, local_patch=local_patch)
                    except _RebuildRejected as error:
                        reject(label, error)
                        discard_candidate()
                    else:
                        checkpoint("Checking the recovered quad copy…", 2, 2)
                        if local_patch:
                            quality["retained_distorted_quads"] = quality.get("distorted_faces", 0)
                        if report is not None:
                            report.update(quality, rebuild_targets=())
                            report[flag] = True
                        return finish(result.fullPathName(), result.numPolygons, ())
        preprocess = not guides
        feature_edges = set()
        opening_edges = set()
        if auto_density:
            if original_contact is None:
                try:
                    original_contact = verify_contact(original_mesh, "source mesh")
                except _RebuildRejected as error:
                    reject("Free surface rebuild", error)
                    recovered = preserve_after_rejection()
                    if recovered:
                        return recovered
                    raise RuntimeError("No verified contact-preserving layout was found. "
                                       + failure_summary()) from error
            checkpoint("Tracing UV cuts and material borders for the new layout…")
            feature_edges = _retopology_feature_edges(mesh, include_open=False)
            opening_edges = {tuple(sorted(mesh.getEdgeVertices(edge)))
                             for rim in _open_rims(mesh) for edge in rim}
        seam_retry_tried = False
        for index, candidate_target in enumerate(targets):
            methods = [(True, ())] if preprocess else []
            methods.append((False, ()))
            if index == 0 and feature_edges:
                methods.insert(0, (False, feature_edges))
            while methods:
                use_preprocess, rails = methods.pop(0)
                method = "seam-guided" if rails else "preprocessed" if use_preprocess else "direct"
                if opening_edges:
                    method += ", opening guides"
                attempt = f"Density {index + 1} of {len(targets)} · {candidate_target:,} quads ({method})"

                def check_geometry(message):
                    # The native solve has returned. Validation is the second stage of this attempt.
                    checkpoint(f"{attempt}\n{message}", 1, 2)

                checkpoint(f"{attempt}\nMaya is rebuilding the mesh…", 0, 2)
                try:
                    result, matches, quality = _rebuild_candidate(
                        mesh, transform, f"{name}_Quads", candidate_target, boundaries, guides,
                        preserve_layout=mode == "retopology" or protected_rebuild,
                        preprocess=use_preprocess, protect_surface=protected_rebuild or mode == "retopology",
                        compare_uv_seams=mode == "retopology", feature_edges=set(rails) | opening_edges,
                        checkpoint=check_geometry, paint_check=check_paint if auto_density else None,
                    )
                    output = result.fullPathName().rsplit("|", 1)[0]
                    checkpoint(f"{attempt}\nRebuild and checks complete.", 2, 2)
                    result = bind_rebuild(result, quality)
                except _RebuildRejected as error:
                    reject(f"{candidate_target:,} target ({method})", error)
                    discard_candidate()
                    if (mode == "retopology" and isinstance(error, _RebuildUVRejected)
                            and not rails and not seam_retry_tried and (not auto_density or index > 0)):
                        seam_retry_tried = True
                        feature_edges = feature_edges or _retopology_feature_edges(mesh, include_open=False)
                        if feature_edges:
                            methods.insert(0, (False, feature_edges))
                    if use_preprocess and isinstance(error, _OpeningsChanged):
                        # The source already passed geometry checks. Rebuild it
                        # directly when automatic preprocessing changes its rims.
                        preprocess = False
                    continue
                _save_loop_sets(result.fullPathName(), matches)
                if report is not None:
                    report.update(quality, rebuild_targets=targets[:index + 1])
                    if rails:
                        report["uv_material_guide_edges"] = len(rails)
                    if opening_edges:
                        report["opening_guide_edges"] = len(opening_edges)
                    if auto_density:
                        report["auto_density_passes"] = index + 1
                    if protected_rebuild:
                        report["protected_rebuild"] = True
                return finish(result.fullPathName(), result.numPolygons, matches)
        recovered = preserve_after_rejection()
        if recovered:
            return recovered
        raise RuntimeError("No whole-mesh rebuild passed the checks. " + failure_summary())
    except (_AutoTimeLimit, MeshNeedsCleanup) as error:
        discard_candidate()
        if auto_density and not preservation_tried and not zones:
            reject("Exploratory rebuild", error)
            recovered = preserve_after_rejection()
            if recovered:
                return recovered
        raise
    except Exception:
        discard_candidate()
        raise
    finally:
        if working and cmds.objExists(working):
            cmds.delete(working)
        if rest_working and cmds.objExists(rest_working):
            cmds.delete(rest_working)


def _register_panel_cleanup(panel, app, QtCore, cleanup):
    """Detach this panel's connections before either host starts destroying widgets."""
    active = True
    maya_exit_id = quit_connection = destroyed_connection = None
    connection_type = getattr(QtCore.QMetaObject, "Connection", None)

    def disconnect(owner, signal_name, connection, slot):
        if connection_type is not None and isinstance(connection, connection_type):
            # A handle can be disconnected without calling a deleted sender wrapper.
            QtCore.QObject.disconnect(connection)
        elif connection:
            from shiboken2 import isValid

            if isValid(owner):
                try:
                    getattr(owner, signal_name).disconnect(slot)
                except (RuntimeError, TypeError):
                    pass  # The older binding can report an already detached slot as an error.

    def stop(can_edit_scene, *, destroying=False):
        nonlocal active
        if not active:
            return
        active = False
        if not destroying:
            disconnect(panel, "destroyed", destroyed_connection, on_destroyed)
        disconnect(app, "aboutToQuit", quit_connection, on_host_exit)
        try:
            if maya_exit_id is not None:
                om.MMessage.removeCallback(maya_exit_id)
        except RuntimeError:
            # Maya can retire a callback while an exit notification is being delivered.
            if can_edit_scene:
                raise
        finally:
            cleanup(can_edit_scene)

    def on_host_exit(*_):
        stop(False)

    def on_destroyed(*_):
        stop(not QtCore.QCoreApplication.closingDown(), destroying=True)

    try:
        destroyed_connection = panel.destroyed.connect(on_destroyed)
        quit_connection = app.aboutToQuit.connect(on_host_exit)
        maya_exit_id = om.MSceneMessage.addCallback(om.MSceneMessage.kMayaExiting, on_host_exit)
    except (RuntimeError, TypeError):
        stop(False)
        raise


def build_panel(QtWidgets, parent, QtGui=None):
    """Build the feature-guided retopology panel using Aminate's Qt binding."""
    from maya_aminate_ui import OperationProgress, QtCore, require_widget_thread

    require_widget_thread()
    panel = QtWidgets.QWidget(parent)
    panel.setObjectName("aminateGuidedQuadrangulation")
    layout = QtWidgets.QVBoxLayout(panel)
    instruction = QtWidgets.QLabel(
        "Select a mesh to create a quad copy. Keep the original UVs or rebake paint onto new UVs."
    )
    instruction.setWordWrap(True)
    layout.addWidget(instruction)
    method = QtWidgets.QComboBox(panel)
    method.setObjectName("aminateRetopologyMethod")
    method.setAccessibleName("Quadrangulation method")
    method.addItem("Rebuild whole mesh", "retopology")
    method.addItem("QuadWild feature flow", "quadwild")
    method.addItem("Rebuild limb loops", "animation")
    method.addItem("Preserve shape and textures", "protected")
    method.setToolTip("QuadWild feature flow uses the private QuadWild runtime and keeps incomplete results for review. "
                      "Rebuild whole mesh checks the surface and UV layout. "
                      "Rebuild limb loops accepts marks on tube-shaped limbs. "
                      "Preserve shape and textures checks the existing surface topology.")
    method_label = QtWidgets.QLabel("Method", panel)
    method_label.setBuddy(method)
    method_row = QtWidgets.QHBoxLayout()
    method_row.addWidget(method_label)
    method_row.addWidget(method, 1)
    layout.addLayout(method_row)
    target = QtWidgets.QSpinBox(panel)
    target.setRange(100, 50000)
    target.setValue(2500)
    target.setGroupSeparatorShown(True)
    target.setAccessibleName("Target quad faces")
    target.setToolTip("Approximate face count for the whole copy. The result may need more quads to keep the surface, UVs and guide loops.")
    auto_density = QtWidgets.QCheckBox("Auto density", panel)
    auto_density.setChecked(True)
    auto_density.setToolTip("Rebuild whole mesh tries progressively finer layouts and keeps the first one that passes the surface, UV and guide checks.")
    density = QtWidgets.QFormLayout()
    density.addRow(auto_density)
    density.addRow("Target quad faces", target)
    generate = QtWidgets.QPushButton("Retopologize")
    generate.setObjectName("aminateRetopologize")
    feature_flow = QtWidgets.QCheckBox("Feature-aligned edge flow", panel)
    feature_flow.setObjectName("aminateFeatureAlignedEdgeFlow")
    feature_flow.setChecked(True)
    feature_flow.setToolTip("Try a whole-mesh rebuild that follows surface features. With Auto density and original "
                            "UVs, suitable quad meshes keep their layout through local triangle repairs.")
    layout.addWidget(feature_flow)
    rebake_row = QtWidgets.QWidget(panel)
    rebake_layout = QtWidgets.QHBoxLayout(rebake_row)
    rebake_layout.setContentsMargins(18, 0, 0, 0)
    rebake_paint = QtWidgets.QCheckBox("Rebake paint to new UVs", rebake_row)
    rebake_paint.setObjectName("aminateRebakePaint")
    rebake_paint.setToolTip("Allow a new UV layout and bake the source paint into new textures for the quad copy.")
    rebake_layout.addWidget(rebake_paint)
    layout.addWidget(rebake_row)
    layout.addWidget(generate)
    status = QtWidgets.QLabel("")
    status.setWordWrap(True)
    layout.addWidget(status)
    measurements = QtWidgets.QLabel(panel)
    measurements.setObjectName("aminateRetopologyMeasurements")
    measurements.setTextFormat(QtCore.Qt.PlainText)
    measurements.setWordWrap(True)
    measurements.hide()
    layout.addWidget(measurements)
    cleanup_toggle = QtWidgets.QPushButton("Mesh cleanup")
    cleanup_toggle.setCheckable(True)
    cleanup_toggle.setToolTip("Learn what non-manifold geometry means and fix it on a copy.")
    layout.addWidget(cleanup_toggle)
    cleanup_panel = QtWidgets.QWidget(panel)
    cleanup_layout = QtWidgets.QVBoxLayout(cleanup_panel)
    cleanup_layout.setContentsMargins(0, 0, 0, 0)
    explanation = QtWidgets.QLabel(
        "Two faces normally share an inside edge. When three or more share it, "
        "the geometry is non-manifold. An edge loop has no clear path through that junction."
    )
    explanation.setWordWrap(True)
    cleanup_layout.addWidget(explanation)
    if QtGui is not None:
        diagram = QtGui.QPixmap(str(Path(__file__).with_name("branding") / "non-manifold-edge.svg"))
        if not diagram.isNull():
            image = QtWidgets.QLabel(cleanup_panel)
            image.setPixmap(diagram)
            image.setScaledContents(True)
            image.setSizePolicy(QtWidgets.QSizePolicy.Ignored, QtWidgets.QSizePolicy.Fixed)
            image.setMaximumWidth(diagram.width())
            image.setFixedHeight(diagram.height())
            image.setAccessibleName("Two faces share a normal edge. Three faces share a non-manifold edge.")
            image.setObjectName("aminateNonManifoldDiagram")
            cleanup_layout.addWidget(image)
    repair_copy = QtWidgets.QPushButton("Fix on a copy")
    repair_copy.setToolTip("Split non-manifold connections on a triangulated copy. Keep the original mesh and its UVs.")
    cleanup_layout.addWidget(repair_copy)
    layout.addWidget(cleanup_panel)
    cleanup_toggle.toggled.connect(cleanup_panel.setVisible)
    cleanup_panel.hide()
    guide_toggle = QtWidgets.QPushButton("Bend guides")
    guide_toggle.setObjectName("aminateBendGuides")
    guide_toggle.setCheckable(True)
    guide_toggle.setToolTip("Mark joints, eyelids and lips where you want closed support loops.")
    layout.addWidget(guide_toggle)
    guide_panel = QtWidgets.QWidget(panel)
    guide_layout = QtWidgets.QVBoxLayout(guide_panel)
    guide_layout.setContentsMargins(0, 0, 0, 0)
    rough_hint = "Select a few faces or edges near the joint. An uneven or partial selection works."
    guide_hint = QtWidgets.QLabel(rough_hint)
    guide_hint.setWordWrap(True)
    guide_layout.addWidget(guide_hint)
    guide_type = QtWidgets.QComboBox()
    guide_type.setAccessibleName("Guide type")
    for title, value in (("Joint bend", "bend"), ("Eyelid", "eyelid"), ("Lips", "lips")):
        guide_type.addItem(title, value)
    guide_layout.addWidget(guide_type)
    set_corners = QtWidgets.QPushButton("Set mouth corners")
    set_corners.setObjectName("aminateSetMouthCorners")
    set_corners.setToolTip("For a closed mouth, select one vertex at each corner before marking the lips.")
    guide_layout.addWidget(set_corners)
    set_corners.hide()
    mouth_corners = None
    guides = QtWidgets.QListWidget(panel)
    guides.setAccessibleName("Marked guides")
    guide_layout.addWidget(guides, 1)
    guide_row = QtWidgets.QGridLayout()
    mark = QtWidgets.QPushButton("Mark bend")
    mark.setObjectName("aminateMarkTopologyGuide")
    show = QtWidgets.QPushButton("Select band")
    mirror = QtWidgets.QPushButton("Mirror bend")
    mirror.setToolTip("Find the matching bend across the mesh's local X pivot.")
    remove = QtWidgets.QPushButton("Remove band")
    show_colors = QtWidgets.QCheckBox("Show bend colours")
    show_colors.setChecked(True)
    guide_row.addWidget(mark, 0, 0, 1, 2)
    guide_row.addWidget(show, 1, 0)
    guide_row.addWidget(remove, 1, 1)
    guide_row.addWidget(mirror, 2, 0, 1, 2)
    guide_layout.addLayout(guide_row)
    guide_layout.addWidget(show_colors)
    layout.addWidget(guide_panel)
    guide_toggle.toggled.connect(guide_panel.setVisible)
    guide_panel.hide()
    options_toggle = QtWidgets.QPushButton("Options")
    options_toggle.setObjectName("aminateRetopologyOptions")
    options_toggle.setCheckable(True)
    layout.addWidget(options_toggle)
    options_panel = QtWidgets.QWidget(panel)
    options = QtWidgets.QFormLayout(options_panel)
    options.setContentsMargins(0, 0, 0, 0)
    options.addRow(density)
    limits_panel = QtWidgets.QWidget(options_panel)
    limits_form = QtWidgets.QFormLayout(limits_panel)
    limits_form.setContentsMargins(0, 0, 0, 0)
    limits_form.setRowWrapPolicy(QtWidgets.QFormLayout.WrapLongRows)
    from maya_retopology_global import DEFAULT_FLOW_TOLERANCES

    limits_form.addRow(QtWidgets.QLabel("Feature flow tolerances"))
    limits = {}
    for key, label, suffix, maximum, decimals, step, tip in (
        ("peak_percent", "Peak shape error", " %", 100., 3, .1,
         "The maximum surface distance in either direction must be below this percentage of the "
         "source bounding-box diagonal. Zero requires an exact match."),
        ("rms_percent", "RMS shape error", " %", 100., 3, .01,
         "Report the root mean square surface distance. Set a positive limit to enforce it."),
        ("contact_percent", "Contact drift limit", " %", 100., 6, .0001,
         "Maximum displacement of indexed contact lines as a percentage of the source bounding-box diagonal. "
         "Zero requires strict contact matching. A small example is 0.0001%."),
        ("uv_texels", "Original UV drift", " texels", 1000., 6, .001,
         "Maximum displacement of the original paint in texels at the source texture resolution."),
        ("paint_p95", "Rebaked RGB P95", " / 255", 255., 2, 1.,
         "Maximum 95th percentile RGB channel error from independent source paint samples."),
        ("paint_peak", "Rebaked RGB peak", " / 255", 255., 2, 1.,
         "Maximum RGB channel error from independent source paint samples."),
    ):
        field = QtWidgets.QDoubleSpinBox(limits_panel)
        field.setObjectName(f"aminateRetopologyTolerance_{key}")
        field.setDecimals(decimals)
        field.setRange(0., maximum)
        field.setSuffix(suffix)
        field.setSingleStep(step)
        if key == "rms_percent":
            field.setSpecialValueText("Report only")
        field.setValue(DEFAULT_FLOW_TOLERANCES[key] or 0.)
        field.setAccessibleName(label + suffix)
        field.setToolTip(tip)
        caption = QtWidgets.QLabel(label, limits_panel)
        caption.setBuddy(field)
        caption.setToolTip(tip)
        limits_form.addRow(caption, field)
        limits[key] = field

    def update_guide_type():
        kind = guide_type.currentData()
        set_corners.setVisible(kind == "lips" and method.currentData() == "protected")
        mark.setText({"bend": "Mark bend", "eyelid": "Mark eyelid", "lips": "Mark lips"}[kind])
        if kind == "bend":
            message = rough_hint
        elif kind == "lips":
            message = ("Select a few faces or edges on the lips, then click Mark lips."
                       if mouth_corners else
                       "Mark the opening rim. For a closed mouth, first select two corner vertices and set them here.")
        else:
            message = "Mark a few faces or edges at the opening. For a closed crease, mark a full band or loop."
        guide_hint.setText(message)

    method.currentIndexChanged.connect(lambda _: update_guide_type())
    def update_density():
        use_quadwild = method.currentData() == "quadwild"
        auto_density.setEnabled(method.currentData() == "retopology")
        target.setEnabled(not (use_quadwild or (auto_density.isEnabled() and auto_density.isChecked())))
        feature_flow.setEnabled(method.currentData() == "retopology")
        can_rebake = feature_flow.isEnabled() and feature_flow.isChecked()
        rebake_row.setVisible(can_rebake)
        rebake_paint.setEnabled(can_rebake)
        limits_panel.setVisible(can_rebake or use_quadwild)
        limits_panel.setEnabled(can_rebake or use_quadwild)
        limits["uv_texels"].setEnabled(use_quadwild or not rebake_paint.isChecked())
        limits["contact_percent"].setEnabled(not use_quadwild)
        for key in ("paint_p95", "paint_peak"):
            limits[key].setEnabled(can_rebake and rebake_paint.isChecked())

    auto_density.toggled.connect(update_density)
    feature_flow.toggled.connect(update_density)
    rebake_paint.toggled.connect(update_density)
    method.currentIndexChanged.connect(update_density)
    update_density()
    guide_type.currentIndexChanged.connect(lambda _: update_guide_type())
    keep_skeleton = QtWidgets.QCheckBox("Keep existing skeleton")
    keep_skeleton.setToolTip("Bind a surface-preserving copy to the existing skeleton. "
                             "Rebuild whole mesh keeps the source skin automatically.")
    keep_skeleton.setEnabled(method.currentData() == "protected")
    method.currentIndexChanged.connect(
        lambda _: keep_skeleton.setEnabled(method.currentData() == "protected")
    )
    options.addRow(keep_skeleton)
    options.addRow(limits_panel)
    layout.addWidget(options_panel)
    options_toggle.toggled.connect(options_panel.setVisible)
    options_panel.hide()
    loops = QtWidgets.QComboBox()
    loops.setAccessibleName("Verified edge loops")
    loops.setObjectName("aminateVerifiedEdgeLoops")
    select_loop = QtWidgets.QPushButton("Select loop")
    select_faces = QtWidgets.QPushButton("Select face loop")
    select_faces.setToolTip("Select and colour the full verified strip of quads beside this guide loop.")
    loop_row = QtWidgets.QHBoxLayout()
    loop_row.addWidget(loops, 1)
    loop_row.addWidget(select_loop)
    layout.addLayout(loop_row)
    layout.addWidget(select_faces)
    texture = QtWidgets.QPushButton("Preview textures")
    texture.setToolTip("Preview the quad copy or the selected mesh with its file textures. Undo to close it.")
    uv_problems = QtWidgets.QPushButton("Select UV problems")
    uv_problems.setToolTip("Select faces with folded, collapsed or missing UVs on the selected mesh.")
    texture_row = QtWidgets.QHBoxLayout()
    texture_row.addWidget(texture)
    texture_row.addWidget(uv_problems)
    layout.addLayout(texture_row)
    layout.addStretch(1)
    zones = []
    overlays = []
    face_overlay = None
    result = None
    busy = False
    panel_destroyed = False
    selection_callback = None
    displayed_record = None

    def clear_face_overlay():
        nonlocal face_overlay
        if face_overlay is not None:
            _clear_zone_overlay(face_overlay)
            face_overlay = None

    def invalidate_result():
        nonlocal result
        clear_face_overlay()
        result = None
        loops.clear()
        loops.hide()
        select_loop.hide()
        select_faces.hide()

    def clear_overlays():
        while overlays:
            _clear_zone_overlay(overlays.pop())

    def dispose_panel(can_edit_scene):
        nonlocal panel_destroyed, selection_callback
        panel_destroyed = True
        callback, selection_callback = selection_callback, None
        if callback is not None:
            try:
                om.MMessage.removeCallback(callback)
            except RuntimeError:
                if can_edit_scene:
                    raise
        if can_edit_scene:
            clear_overlays()
            clear_face_overlay()
        # Maya owns the non-persistent overlay nodes during process teardown.

    def update_overlays():
        clear_overlays()
        if guide_toggle.isChecked() and show_colors.isChecked():
            try:
                for index, zone in enumerate(zones):
                    overlays.append(_show_zone_overlay(zone, _BAND_COLORS[index % len(_BAND_COLORS)]))
                    edge_overlay = _show_guide_edges(zone)
                    if edge_overlay is not None:
                        overlays.append(edge_overlay)
            except (ValueError, RuntimeError):
                clear_overlays()
                raise

    def update_guide_items():
        for index, zone in enumerate(zones):
            item = guides.item(index)
            item.setText(f"{zone.kind.capitalize()} {index + 1} · {len(zone.faces)} faces")
            if QtGui is not None:
                color = QtGui.QColor.fromRgbF(*_BAND_COLORS[index % len(_BAND_COLORS)])
                icon = QtGui.QPixmap(10, 10)
                icon.fill(color)
                item.setIcon(QtGui.QIcon(icon))

    def add_zone(zone, message):
        if zones and (zone.mesh_id, zone.topology) != (zones[0].mesh_id, zones[0].topology):
            raise ValueError("Remove the existing bands before marking a different or edited mesh.")
        if any(set(zone.faces).intersection(other.faces) for other in zones):
            raise ValueError("Select a band that does not overlap an existing guide.")
        zones.append(zone)
        guides.addItem("")
        update_guide_items()
        guides.setCurrentRow(len(zones) - 1)
        invalidate_result()
        status.setText(message)
        update_overlays()

    def remove_zone():
        row = guides.currentRow()
        if row < 0:
            return
        guides.takeItem(row)
        zones.pop(row)
        update_guide_items()
        invalidate_result()
        status.setText("Band removed.")
        update_overlays()

    def measurement_lines(report, tolerances, *, returned, has_uvs=None, rebake_requested=False, face_count=None):
        def number(value):
            return value if isinstance(value, (int, float)) and math.isfinite(value) else None

        def compare(value, key, unit):
            target = tolerances[key]
            actual = f"{value:.5g}{unit}" if value is not None else "unmeasured"
            if target is None:
                return f"{actual} (report only)"
            exclusive = key == "peak_percent" and target > 0.
            operator = "<" if exclusive else "≤"
            comparison = f"{actual} (target {operator} {target:.5g}{unit})"
            if exclusive and value == target:
                comparison += ", at limit"
            elif value is not None and value > target:
                delta_unit = " percentage points" if unit == "%" else unit
                comparison += f", over by {value - target:.5g}{delta_unit}"
            return comparison

        tolerances = {**tolerances, **report.get("feature_flow_tolerances", {})}
        attempts = report.get("global_flow_attempts", ())
        candidate_names = {
            "exact_native_chart_lattice": "Chart lattice candidate",
            "exact_native_uv_contours": "Original UV contour candidate",
            "sparse_authored_transitions": "Authored transition candidate",
            "exact_mixed_static_sheets": "Mixed-sheet candidate",
            "quadwild": "QuadWild candidate",
        }

        def shape_lines(surface, scope):
            peak = number(surface.get("max_fraction_of_diagonal"))
            rms = number(surface.get("rms_fraction_of_diagonal"))
            upper = number(surface.get("certified_upper_fraction_of_diagonal"))
            peak = None if peak is None else peak * 100
            rms = None if rms is None else rms * 100
            area_weighted = surface.get("rms_basis") == "source_area_weighted_affine_correspondence"
            sampled = surface.get("rms_basis") == "bidirectional_native_samples"
            peak_label = ("Sampled shape peak" if sampled or surface.get("peak_basis") == "bidirectional_native_samples"
                          else "Shape peak")
            rms_label = "Source-area-weighted RMS" if area_weighted else "Sampled RMS" if sampled else "RMS"
            statistics = []
            if not area_weighted or peak is not None:
                statistics.append(f"{peak_label} {compare(peak, 'peak_percent', '%')}")
            statistics.append(f"{rms_label} {compare(rms, 'rms_percent', '%')}")
            shape = [f"{scope} · " + " · ".join(statistics)]
            if upper is not None:
                shape.append(f"Certified shape upper bound {compare(upper * 100, 'peak_percent', '%')}")
            if sampled:
                directions = surface.get("directions", {})
                outward = directions.get("source_to_result", {}).get("sample_count")
                inward = directions.get("result_to_source", {}).get("sample_count")
                if isinstance(outward, int) and isinstance(inward, int):
                    shape.append(f"Shape samples · {outward:,} source-to-copy / {inward:,} copy-to-source")
            elif area_weighted:
                source_triangles = surface.get("covered_source_native_triangles")
                result_triangles = surface.get("covered_result_native_triangles")
                if isinstance(source_triangles, int) and isinstance(result_triangles, int):
                    shape.append(f"Shape coverage · all {source_triangles:,} source and "
                                 f"{result_triangles:,} copy native triangles")
            return shape

        def contact_from(item):
            return (item.get("global_contact") or
                    (item.get("quality") or {}).get("global_contact") or
                    (item.get("verification_failure") or {}).get("global_contact") or item.get("contact"))

        def contact_lines(contact, scope, baseline, retries):
            rows = []
            scans = [f"{side} {'complete' if complete else 'incomplete'}"
                     for side, key in (("original", "source_scan_complete"), ("copy", "result_scan_complete"))
                     if isinstance(complete := contact.get(key), bool)]
            if (contact.get("source_scan_complete") is True and contact.get("result_scan_complete") is True
                    and contact.get("reciprocal_status") == "unverified"):
                scans.append("contact matching incomplete")
            if scans:
                rows.append(f"Contact scan · {scope} · " + " · ".join(scans))

            strict_status = contact.get("status")
            if strict_status in ("introduced_contacts", "reciprocal_missing"):
                rows.append("Strict contact matching · failed")
            elif strict_status == "unverified":
                rows.append("Strict contact matching · unverified")

            coordinate_review = contact.get("contact_coordinate_review") or {}
            review_status = coordinate_review.get("status")
            ceiling = number(coordinate_review.get("ceiling_world"))
            limit = number(tolerances.get("contact_percent"))
            if review_status in ("ok", "failed", "unverified"):
                certified = review_status == "ok" and coordinate_review.get("certified") is True
                assessment = "certified" if certified else "failed" if review_status == "failed" else "unverified"
                details = [f"Contact drift · {assessment}"]
                upper_bound = number(coordinate_review.get("certified_upper_displacement_world"))
                if certified and upper_bound is not None:
                    details.append(f"displacement ≤ {upper_bound:.5g} scene units")
                if ceiling is not None and ceiling > 0:
                    cap = f"limit {ceiling:.5g} scene units"
                    details.append(f"{cap} ({limit:.5g}%)" if limit is not None and limit > 0 else cap)
                rows.append(" · ".join(details))

            lower = number(contact.get("reciprocal_farthest_gap_lower_world"))
            upper = number(contact.get("reciprocal_farthest_gap_upper_world"))
            brackets = number(contact.get("reciprocal_distance_bracket_count"))
            if (brackets if brackets is not None else max(lower or 0, upper or 0)) > 0:
                if lower is not None and upper is not None and lower <= upper:
                    interval = f"{lower:.5g}–{upper:.5g}"
                elif lower is not None and upper is None:
                    interval = f"≥ {lower:.5g}"
                elif upper is not None and lower is None:
                    interval = f"≤ {upper:.5g}"
                else:
                    interval = None
                if interval:
                    rows.append(f"Original contact line → nearest same-side copy contact · "
                                f"max measured {interval} scene units")

            displacement = number(contact.get("peak_unmatched_displacement_world"))
            if displacement is not None and (displacement > 0 or (contact.get("displaced_contact_count") or 0) > 0):
                rows.append(f"Copy contact → original · max measured displacement {displacement:.5g} scene units")

            if retries:
                measures = ("introduced_pairs", "introduced_excess_world",
                            "reciprocal_missing_pairs", "reciprocal_gap_world")
                best = tuple(number(baseline.get(key)) for key in measures)
                baseline_verified = baseline.get("status") in ("ok", "introduced_contacts", "reciprocal_missing")
                checked = gains = 0
                for retry in retries:
                    actual = tuple(number(retry.get(key)) for key in measures)
                    measured = (baseline_verified and None not in best and None not in actual
                                and retry.get("status") in ("ok", "introduced_contacts", "reciprocal_missing"))
                    improved = retry.get("improved")
                    if not isinstance(improved, bool) and measured:
                        improved = (all(new <= old for new, old in zip(actual, best)) and actual[2:] < best[2:])
                    if isinstance(improved, bool):
                        checked += 1
                        gains += improved
                        if improved and measured:
                            best = actual
                summary = f"Contact retries · {len(retries)} {'attempt' if len(retries) == 1 else 'attempts'}"
                if checked:
                    summary += f" · {gains} with verified improvement"
                rows.append(summary)
            if rows and not scans:
                rows.insert(0, f"Contact checks · {scope}")
            return rows

        attempt = {}
        if not returned:
            attempt = next((item for item in reversed(attempts) if any(
                name in item for name in ("global_surface", "max_fraction_of_diagonal", "rms_fraction_of_diagonal",
                                          "paint_max_texels", "uv_accuracy", "independent_paint"))), {})
        surface = report.get("global_surface") or attempt.get("global_surface") or attempt
        peak = number(surface.get("max_fraction_of_diagonal"))
        rms = number(surface.get("rms_fraction_of_diagonal"))
        peak = None if peak is None else peak * 100
        rms = None if rms is None else rms * 100
        scope = (candidate_names.get(attempt.get("method"), "Last measured whole-mesh attempt") if attempt
                 else "Returned copy" if returned else "No copy returned")
        lines = shape_lines(surface, scope)
        repairs = report.get("automatic_repairs", ())
        if repairs:
            gains = sum(bool(entry["improved"]) for entry in repairs)
            lines.append(f"Automatic local repair · {len(repairs)} passes · {gains} improved the mesh.")
        if returned and not surface and (local := number(report.get("local_max_surface_error"))) is not None:
            lines.append(f"Verified local surface bound {local:.5g} scene units.")

        contact = contact_from(report)
        returned_attempt = (attempts[-1] if returned and attempts
                            and attempts[-1].get("result") in ("accepted", "review") else None)
        if returned and (contact or (returned_attempt and contact_from(returned_attempt))):
            contact_scope = "returned copy"
            contact_attempt = returned_attempt or {}
            contact = contact or contact_from(contact_attempt)
        else:
            contact_attempt = next((item for item in reversed(attempts)
                                    if contact_from(item) or item.get("contact_retries")), {})
            contact = contact or contact_from(contact_attempt)
            contact_scope = candidate_names.get(contact_attempt.get("method"), "last measured whole-mesh attempt")
        baseline = report.get("contact_retry_baseline") or contact_attempt.get("contact_retry_baseline") or {}
        retries = report.get("mixed_sheet_contact_retries") or contact_attempt.get("contact_retries") or ()
        lines.extend(contact_lines(contact or {}, contact_scope, baseline, retries))

        uv_sets = (report.get("uv_accuracy") or attempt.get("uv_accuracy") or {}).get("sets", {})
        if "paint_max_texels" in attempt:
            uv_sets = {**uv_sets, attempt.get("uv_set", "Painted UV set"): {"max_texels": attempt["paint_max_texels"]}}
        independent = (report.get("rebaked_paint") or {}).get("independent_source_paint") or attempt.get("independent_paint")
        baked = report.get("global_flow_rebaked")
        flat = report.get("flat_colour")
        is_review = report.get("global_flow_status") == "review"
        compare_bake = baked or independent or (rebake_requested and (not returned or is_review) and not uv_sets)
        if flat or compare_bake:
            lines.append("Original UV drift · not applicable")
        elif uv_sets:
            for name, entry in uv_sets.items():
                value = ("not applicable (empty)" if entry.get("status") == "skipped_empty" else
                         compare(number(entry.get("max_texels")), "uv_texels", " texels"))
                lines.append(f"Original UV drift · {name} {value}")
        elif has_uvs is False:
            lines.append("Original UV drift · not applicable")
        else:
            lines.append(f"Original UV drift · {compare(None, 'uv_texels', ' texels')}")
        if flat or not compare_bake:
            lines.append("Rebaked RGB · not applicable")
        else:
            paint = independent or {}
            paint_p95 = compare(number(paint.get("p95_max_channel_error_8bit")), "paint_p95", "/255")
            paint_peak = compare(number(paint.get("max_channel_error_8bit")), "paint_peak", "/255")
            coverage = number(paint.get("unique_probe_coverage"))
            checked = "unmeasured" if coverage is None else f"{coverage:.1%}"
            unique = paint.get("probe_counts", {}).get("unique")
            total = paint.get("attempted_probes")
            if isinstance(unique, int) and isinstance(total, int):
                checked += f" ({unique:,}/{total:,})"
            lines.append(f"Independent rebaked RGB · P95 {paint_p95} · Peak {paint_peak} · Coverage {checked}")

        for missed in attempts:
            if missed is not attempt and missed.get("shape_limit_misses") and missed.get("method") in candidate_names:
                lines.extend(shape_lines(missed["global_surface"], candidate_names[missed["method"]]))

        # Compare consecutive passes only in the same whole-mesh solver run.
        if returned and report.get("global_flow_status") == "verified" and attempts:
            latest = attempts[-1].get("pass")
            if isinstance(latest, int):
                previous = next((item for item in reversed(attempts[:-1])
                                 if item.get("pass") == latest - 1), {})
                reductions = []
                for name, actual, key in (("peak", peak, "max_fraction_of_diagonal"),
                                          ("RMS", rms, "rms_fraction_of_diagonal")):
                    old = number(previous.get(key))
                    if actual is not None and old is not None and actual < old * 100:
                        reductions.append(f"{name} down {old * 100 - actual:.5g} percentage points")
                if reductions:
                    lines.append(f"Since whole-mesh pass {latest - 1} · " + " · ".join(reductions))
        if returned:
            guides = report.get("global_explicit_feature_guides", {})
            for guide in guides.get("guides", ()):
                bounds = guide.get("row_error_bounds_world", ())
                limit = number(guide.get("tolerance_world"))
                if guide.get("status") == "verified" and bounds and limit is not None:
                    label = "Marked band" if guide.get("landmark") == "marked_bend_annulus" else "Guide"
                    lines.append(f"{label} {guide['guide'] + 1} · row distance ≤ {max(bounds):.5g} "
                                 f"scene units · limit {limit:.5g}.")
            fitted = [row["exact_guide_retry"] for row in report.get("global_sheet_flow", ())
                      if (row.get("exact_guide_retry") or {}).get("sheet_repair_method") == "fitted_three_row_band"]
            frames = {frame for region in fitted for frame in
                      region.get("source_animation_samples", {}).get("sampled_frames", ())}
            if frames:
                lines.append("Fitted rows checked at animation frames " + ", ".join(f"{t:g}" for t in sorted(frames)) + ".")
            flagged = report.get("refinement_distorted_quads",
                                 report.get("feature_flow_distorted_quads", report.get("sector_distorted_quads")))
            if isinstance(flagged, int) and face_count and 0 <= flagged <= face_count:
                lines.append(f"Quad shape · {flagged:,} of {face_count:,} flagged for distortion "
                             f"({flagged / face_count:.1%}).")
            row_coverage = number(report.get("global_two_direction_row_area_fraction"))
            if row_coverage is not None:
                lines.append(f"Continuous quad rows in both directions · {row_coverage:.1%} of surface area.")
            if report.get("review_regions"):
                lines.append("Next click retries the marked region on this copy.")
            elif report.get("feature_flow_status") == "local_fallback":
                lines.append("No local retry region was recorded. Another run starts from the original mesh.")
        return lines

    def show_measurements(lines):
        measurements.setText("\n".join(lines))
        measurements.show()

    def show_recorded_measurements(shape, snapshot, fingerprint):
        nonlocal displayed_record
        label = shape.rsplit("|", 2)[-2] if shape.count("|") > 1 else shape
        title = f"{snapshot['state']} · {label} · Recorded at build"
        if fingerprint != snapshot["topology"]:
            title += " · Connectivity changed"
        show_measurements([title, *snapshot["lines"]])
        displayed_record = shape, snapshot, fingerprint

    def recall_copy_measurements(*_):
        if panel_destroyed or busy:
            return
        try:
            shape = _selected_mesh()
            plug = f"{shape}.{_RETOPOLOGY_MEASUREMENTS_ATTR}"
            if not cmds.objExists(plug):
                if displayed_record is not None:
                    previous_shape, previous_snapshot, fingerprint = displayed_record
                    show_recorded_measurements(previous_shape, previous_snapshot, fingerprint)
                    measurements.setText("Selected mesh has no recorded measurements. Last result shown below.\n"
                                         + measurements.text())
                return
            raw = cmds.getAttr(plug)
            if not isinstance(raw, str) or len(raw) > 65536:
                return
            snapshot = json.loads(raw)
            if (not isinstance(snapshot, dict) or snapshot.get("version") != 1
                    or not isinstance(snapshot.get("state"), str)
                    or not isinstance(snapshot.get("topology"), str)
                    or not isinstance(snapshot.get("lines"), list)
                    or not all(isinstance(line, str) for line in snapshot["lines"])):
                return
            fingerprint = _topology(_mesh(shape))
            if displayed_record == (shape, snapshot, fingerprint) and not measurements.text().startswith(
                    "Selected mesh has no recorded measurements."):
                return
            show_recorded_measurements(shape, snapshot, fingerprint)
            if snapshot.get("quadwild_review"):
                status.setText("QuadWild review copy. Choose QuadWild feature flow and click Retopologize to refit this layout.")
            elif snapshot.get("retry_region"):
                status.setText("Review copy. Click Retopologize to retry the marked region.")
            else:
                status.clear()
        except (ValueError, RuntimeError):
            return

    def save_copy_measurements(shape, fingerprint, report, lines):
        state = ("Review copy" if report.get("global_flow_status") == "review" else
                 "Local fallback" if report.get("feature_flow_status") == "local_fallback" else
                 "Quad copy")
        snapshot = {"version": 1, "topology": fingerprint, "state": state, "lines": lines,
                    "retry_region": bool(report.get("review_regions")),
                    "quadwild_review": bool(report.get("quadwild_review"))}
        plug = f"{shape}.{_RETOPOLOGY_MEASUREMENTS_ATTR}"
        try:
            if not cmds.objExists(plug):
                cmds.addAttr(shape, longName=_RETOPOLOGY_MEASUREMENTS_ATTR, dataType="string", hidden=True)
            cmds.setAttr(plug, json.dumps(snapshot, separators=(",", ":")), type="string")
        except RuntimeError:
            cmds.warning("Aminate could not save the recorded measurements on this copy.")
        show_recorded_measurements(shape, snapshot, fingerprint)

    def create(report_progress):
        nonlocal result, displayed_record
        previous_record = displayed_record
        displayed_record = None
        invalidate_result()
        clear_overlays()
        use_quadwild = method.currentData() == "quadwild"
        adaptive = use_quadwild or (method.currentData() == "retopology" and auto_density.isChecked())
        feature_requested = use_quadwild or (feature_flow.isEnabled() and feature_flow.isChecked())
        rebake_requested = not use_quadwild and feature_requested and rebake_paint.isChecked()
        refit_requested = (
            use_quadwild and previous_record is not None and previous_record[1].get("quadwild_review")
            and cmds.ls(selection=True, long=True) == [previous_record[0].rsplit("|", 1)[0]]
        )
        if use_quadwild:
            status.setText("Refitting the existing QuadWild layout…" if refit_requested else
                           "Tracing QuadWild feature lines and checking the result…")
        elif feature_requested:
            status.setText("Checking the original topology and paint…" if adaptive and not rebake_requested else
                           "Trying a whole-mesh edge-flow rebuild…")
        else:
            status.setText("Finding a quad density that protects the surface and UVs…"
                           if adaptive else "Creating quad copy…")
        measurements.setText("Measurements pending…")
        measurements.show()
        cmds.refresh()
        mode = "retopology" if use_quadwild else method.currentData()
        requested_faces = None if adaptive else target.value()
        topology_report = {}
        tolerances = {key: field.value() for key, field in limits.items()}
        tolerances["rms_percent"] = tolerances["rms_percent"] or None
        if use_quadwild:
            tolerances["contact_percent"] = 0.
        cmds.undoInfo(openChunk=True, chunkName="Aminate Retopologize")
        try:
            source = _zone_mesh(zones[0]) if zones else _selected_mesh()
            shape, face_count, matches = quadrangulate(
                requested_faces, zones, shape=source, mode=mode,
                keep_skeleton=mode == "protected" and keep_skeleton.isChecked(), report=topology_report,
                stage_progress=report_progress, feature_flow=feature_requested, rebake=rebake_requested,
                feature_flow_tolerances=tolerances if feature_requested else None, quadwild=use_quadwild)
            result_mesh = _mesh(shape)
            result = (cmds.ls(shape, uuid=True)[0], _topology(result_mesh))
            lines = measurement_lines(topology_report, tolerances, returned=True, face_count=face_count,
                                      has_uvs=bool(_uv_sets(result_mesh)), rebake_requested=rebake_requested)
            save_copy_measurements(shape, result[1], topology_report, lines)
        except (ValueError, RuntimeError):
            if refit_requested:
                show_recorded_measurements(*previous_record)
            else:
                show_measurements(measurement_lines(topology_report, tolerances, returned=False,
                                                    rebake_requested=rebake_requested))
            raise
        finally:
            cmds.undoInfo(closeChunk=True)
        source = topology_report.get("retopology_source", source)
        if topology_report.get("global_flow_status") == "review":
            reason = topology_report.get("review_reason")
            regions = topology_report.get("review_regions")
            message = (f"Kept a QuadWild review copy with {face_count:,} quads." if topology_report.get("quadwild_review")
                       else f"Kept a review copy with {face_count:,} quads. It needs more work.")
            if reason:
                message += f" {reason}"
            if topology_report.get("quadwild_review"):
                message += " Click Retopologize on this copy to refit the same quad layout."
            elif topology_report.get("review_retry_reason"):
                message += f" Local repair stopped: {topology_report['review_retry_reason']}"
            elif regions:
                message += " Select the review copy and click Retopologize to retry the marked region."
            status.setText(message)
            return
        names_for_rings = ("first support", "joint centre", "second support") if mode in {"animation", "protected"} else (
            "border 1", "border 2")
        for index, (match, strip) in enumerate(zip(matches, _verified_face_loops(shape, matches))):
            if match:
                bend, ring = divmod(index, len(names_for_rings))
                kind = zones[bend].kind
                label = names_for_rings[ring] if kind == "bend" else ("inner", "middle", "outer")[ring]
                loops.addItem(f"{kind.capitalize()} {bend + 1} · {label}",
                              (match, strip))
        feature_loops = topology_report.get("feature_flow_edge_loops", ())
        for index, (ring, faces) in enumerate(zip(feature_loops, _verified_face_loops(shape, feature_loops)), 1):
            loops.addItem(f"Feature loop {index}", (ring, faces))
        inner_guides = topology_report.get("mouth_wall_loops", ())
        for label, ring, faces in inner_guides:
            loops.addItem(label, (ring, faces))
        loops.setVisible(loops.count() > 0)
        select_loop.setVisible(loops.count() > 0)
        select_faces.setVisible(loops.count() > 0)
        global_verified = topology_report.get("global_flow_status") == "verified"
        recovered_grid = topology_report.get("global_flow_status") == "chart_lattice"
        recovered_contours = topology_report.get("global_flow_status") == "uv_contours"
        authored_transition = topology_report.get("global_flow_status") == "authored_transition"
        local_fallback = topology_report.get("feature_flow_status") == "local_fallback"
        rebaked = global_verified and topology_report.get("global_flow_rebaked")
        message = (f"Created {face_count:,} quads." if global_verified or recovered_grid or recovered_contours or authored_transition or (adaptive and local_fallback) else
                   f"Created {face_count:,} quads with Auto density." if adaptive else
                   f"Created {face_count:,} quads (target {requested_faces:,}).")
        if mode == "retopology":
            if authored_transition:
                edited = topology_report["edited_face_count"]
                preserved = topology_report["preserved_quads"]
                message += (f" Repaired transitions on {edited:,} original faces and kept {preserved:,} existing quads. "
                            "Preserved the original surface, UVs and materials.")
            elif recovered_contours:
                rows = len(topology_report["uv_contour_guide_loops"])
                narrow = topology_report["uv_contour_distorted_quad_count"]
                message += (f" Traced {rows:,} closed rows from the original UVs and verified the paint."
                            f" {narrow:,} narrow or distorted quads need edge-flow review.")
            elif recovered_grid:
                pairs = topology_report["chart_lattice_reconnected_pairs"]
                message += (f" Reconnected {pairs:,} triangle pairs along the original UV grid. "
                            f"Verified {topology_report['global_closed_regular_rows']:,} closed quad rows "
                            f"and preserved the original paint.")
            elif global_verified:
                if topology_report.get("global_flow_method") == "quadwild":
                    message += " Verified the QuadWild layout, original openings and indexed sheets."
                elif topology_report.get("mixed_sheet_plan"):
                    plan = topology_report["mixed_sheet_plan"]
                    narrow = sum(sheet["severe_quads"] for sheet in plan["sheet_plans"])
                    message += (f" Rebuilt {plan['sheet_count']:,} surface sheets and traced "
                                f"{plan['guide_loop_count']:,} closed rows.")
                    if narrow:
                        message += f" {narrow:,} narrow or distorted quads need edge-flow review."
                elif topology_report.get("indexed_strip_method"):
                    message += (f" Recovered lengthwise quad strips with "
                                f"{topology_report['feature_flow_loop_count']:,} closed cross-sections.")
                    if narrow := topology_report.get("indexed_strip_distorted_quads"):
                        message += f" {narrow:,} narrow or distorted quads need edge-flow review."
                else:
                    message += " Whole-mesh quad rows verified."
                if topology_report.get("feature_flow_retained"):
                    message += " Kept the existing quad layout."
                if rebaked:
                    message += " Baked paint onto new UVs."
                elif topology_report.get("flat_colour"):
                    message += " Created new UVs and preserved the original untextured material colours."
                elif _uv_sets(_mesh(shape)):
                    message += " Kept the original UVs and paint."
                if feature_loops and not (topology_report.get("mixed_sheet_plan") or
                                          topology_report.get("indexed_strip_method")):
                    loop_label = "edge loop" if len(feature_loops) == 1 else "edge loops"
                    message += f" Verified {len(feature_loops):,} selectable feature-aligned {loop_label}."
            elif feature_requested:
                reason = topology_report.get("global_flow_reason")
                message += " Whole-mesh rebuild did not pass."
                message += " Local surface-preserving copy." if local_fallback else " Used the standard retopology method."
                if reason:
                    message += f" {reason}"
                if local_fallback and rebake_requested:
                    message += " The copy uses the original UVs."
            if local_fallback:
                loop_label = "edge loop" if len(feature_loops) == 1 else "edge loops"
                if topology_report.get("feature_flow_retained"):
                    message += f" Kept {len(feature_loops):,} existing feature-aligned {loop_label} without adding faces."
                elif topology_report.get("feature_flow_sparse"):
                    message += f" Kept {len(feature_loops):,} existing feature-aligned {loop_label} after pairing source triangles."
                elif topology_report.get("feature_flow_inherited"):
                    message += f" Kept {len(feature_loops):,} existing feature-aligned {loop_label} on the subdivided copy."
                else:
                    message += f" Verified {len(feature_loops):,} selectable feature-aligned {loop_label}."
                    cut_triangles = topology_report.get("feature_flow_cut_triangles")
                    if cut_triangles:
                        message += f" The new loops cross {cut_triangles:,} source triangles."
            if topology_report.get("recovered_surface_subdivision"):
                before = topology_report["subdivision_source_faces"]
                message += f" Preserved the source surface by subdividing {before:,} faces."
                distorted = topology_report.get("refinement_distorted_quads",
                                                topology_report.get("sector_distorted_quads"))
                if distorted:
                    message += f" {distorted:,} narrow or distorted quads need edge-flow review."
                elif skinny := topology_report.get("sector_skinny_corners_under_20_degrees"):
                    message += f" {skinny:,} corners measure under 20°."
                density = topology_report.get("local_max_density_ratio_error", 0.)
                message += f" Maximum measured texel density change: {density * 100:.4g}%."
            elif topology_report.get("recovered_quads"):
                message += " Recovered quad rows from compatible source triangles."
            elif topology_report.get("recovered_mixed_quads"):
                message += " Recovered quad patches from compatible source triangles."
            elif topology_report.get("recovered_local_patch"):
                message += " Rebuilt local patches and preserved the surrounding mesh."
                if retained_distorted := topology_report.get("retained_distorted_quads"):
                    message += f" The surrounding mesh retains {retained_distorted:,} pre-existing distorted quads."
                if (density_error := topology_report.get("local_max_density_ratio_error")) is not None:
                    message += f" Maximum verified texel density change in the patches was {density_error * 100:.3g}%."
            elif not (global_verified or recovered_contours or authored_transition or local_fallback):
                message += " Whole mesh rebuilt. Review local edge flow, textures and poses."
            if topology_report.get("separated_vertex_fans"):
                message += " Separated non-manifold vertex fans on the working copy."
            locally_rebuilt = topology_report.get("locally_retopologized_faces", 0)
            if locally_rebuilt:
                message += f" Rebuilt edge flow on {locally_rebuilt:,} quads."
            if topology_report.get("tapered_shells"):
                message += f" Verified {topology_report['tapered_rings']:,} closed rings."
            if not adaptive and len(topology_report["rebuild_targets"]) > 1:
                message += f" Used a target of {topology_report['rebuild_targets'][-1]:,} after retrying."
        elif mode == "protected":
            message += " Surface-preserving copy passed the edge flow checks."
            if topology_report.get("protected_rebuild"):
                message += " Rebuilt the layout after detecting the source triangle pattern."
            if inner_guides:
                message += f" Rebuilt mouth wall with {len(inner_guides)} selectable loops."
            if topology_report.get("mouth_walls_rebuilt", 0) < topology_report.get("mouth_walls_requested", 0):
                message += " A marked mouth wall could not be rebuilt. Inspect its edge flow."
            if face_count > requested_faces:
                message += " The count is higher to protect the surface, UVs and bends."
        if skin := topology_report.get("skin"):
            message += " Attached to the existing skeleton."
            if skin["interpolated_vertices"]:
                message += (f" Interpolated skin weights on {skin['interpolated_vertices']:,} vertices."
                            " Compare the copy in your animation poses.")
            else:
                message += " Kept the original skin weights on every vertex."
        if topology_report.get("deformation"):
            message += " Follows the authored rig. Keep the source mesh and its rig in the scene."
        if topology_report.get("feature_flow_source_linked"):
            message += " Follows the source mesh and its rig."
        if matches:
            outer_count = loops.count() - len(inner_guides) - len(feature_loops)
            message += f" {outer_count} of {len(matches)} guide loops verified."
            if outer_count + len(inner_guides):
                face_loop_count = sum(bool(loops.itemData(i)[1]) for i in
                                      (*range(outer_count), *range(loops.count() - len(inner_guides), loops.count())))
                message += f" {face_loop_count} selectable face loops. Saved in Maya selection sets."
            if outer_count < len(matches):
                message += " Inspect the unmatched bends before skinning."
        if not rebaked and topology_report.get("uv_accuracy"):
            for uv_name, entry in topology_report["uv_accuracy"]["sets"].items():
                if entry["max_texels"] is None:
                    continue
                if topology_report["uv_accuracy"].get("method") == "exact_native_triangles":
                    message += (f"\n{uv_name}: original paint placement and texel density retained on "
                                f"{entry['triangle_count']:,} verified native triangles.")
                    continue
        uv_accuracy = topology_report.get("uv_accuracy", {})
        has_refinement_proof = (uv_accuracy.get("method") == "affine_source_triangle_refinement"
                                and uv_accuracy.get("continuous_maximum_certified"))
        verified_sets = uv_accuracy.get("sets", {}) if has_refinement_proof else {}
        reviewed_seams = {}
        if rebaked:
            names, issues = _uv_sets(_mesh(shape)), ()
        else:
            names, issues = uv_review(source, shape, report_existing_defects=True, compare_seams=True,
                                      verified_sets=verified_sets, reviewed_seams=reviewed_seams)
        for uv_name, seams in reviewed_seams.items():
            message += f"\n{uv_name}: verified original UV cuts and {seams['uv_islands']:,} UV islands."
            if seams["separated_fan_seam_segments"]:
                message += (f" Fan separation exposed {seams['separated_fan_seam_segments']:,} seam segments "
                            "along source non-manifold edges.")
        if issues:
            message += "\nReview UVs in Maya's UV Editor. " + "; ".join(issues) + "."
        elif names and not rebaked and not all(name in reviewed_seams for name in names):
            if mode == "protected" and not topology_report.get("protected_rebuild"):
                message += f"\nKept the original layout of {len(names)} UV set(s)."
            else:
                message += f"\nTransferred {len(names)} UV set(s). Check seam and texture alignment in the UV Editor."
        elif not names:
            message += "\nThe source has no UV unwrap."
        if (adaptive or global_verified) and names and show_result_textures(shape):
            message += "\nTextured shading enabled for the result."
        status.setText(message)

    def result_shape():
        uuid, fingerprint = result
        paths = cmds.ls(uuid, long=True) or []
        if len(paths) != 1 or _topology(_mesh(paths[0])) != fingerprint:
            invalidate_result()
            raise ValueError("The quad copy changed. Generate again to check its loops.")
        return paths[0]

    def pick_loop():
        clear_face_overlay()
        shape = result_shape()
        cmds.select([f"{shape}.e[{edge}]" for edge in loops.currentData()[0]], replace=True)

    def pick_face_loop():
        nonlocal face_overlay
        clear_face_overlay()
        shape = result_shape()
        faces = loops.currentData()[1]
        if not faces:
            raise ValueError("This guide has a verified edge loop. The adjacent faces do not form a full strip.")
        zone = _bend_zone(shape, set(faces))
        face_overlay = _show_zone_overlay(zone, _BAND_COLORS[loops.currentIndex() % len(_BAND_COLORS)])
        cmds.select([f"{shape}.f[{face}]" for face in faces], replace=True)

    def show_texture():
        if cmds.ls(selection=True) or not result:
            shape = _selected_mesh()
        else:
            shape = result_shape()
        message = preview_texture(shape)["message"]
        _, issues = uv_review(shape, shape, report_existing_defects=True)
        if issues:
            message += "\nReview UVs in Maya's UV Editor. " + "; ".join(issues) + "."
        status.setText(message)

    def select_uv_problems():
        shape = _selected_mesh()
        mesh = _mesh(shape)
        uv_sets = _uv_sets(mesh)
        if not uv_sets:
            raise ValueError("The selected mesh has no UV unwrap.")
        faces = set()
        for uv_set in uv_sets:
            _uv_triangle_defects(mesh, uv_set, problem_faces=faces)
        if not faces:
            cmds.select(shape, replace=True)
            status.setText("No folded, collapsed or missing UVs found on the selected mesh.")
            return
        cmds.select([f"{shape}.f[{face}]" for face in sorted(faces)], replace=True)
        status.setText(f"Selected {len(faces):,} faces with folded, collapsed or missing UVs.")

    def run(action):
        try:
            action()
        except (ValueError, RuntimeError) as error:
            if not panel_destroyed:
                status.setText(str(error).strip())

    def fix_copy():
        nonlocal mouth_corners
        source = _selected_mesh()
        shape, _ = repair_mesh_copy(source)
        marked = len(zones)
        zones.clear()
        mouth_corners = None
        set_corners.setText("Set mouth corners")
        update_guide_type()
        guides.clear()
        clear_overlays()
        invalidate_result()
        message = "Created a triangulated copy. Maya found no non-manifold edges or vertices on it."
        if marked:
            message += " Mark the bends again on this copy."
        _, uv_issues = uv_review(source, shape)
        if uv_issues:
            message += "\nReview UVs in Maya's UV Editor. " + ", ".join(uv_issues) + "."
        status.setText(message)

    def update_band_actions(index):
        show.setEnabled(index >= 0)
        mirror.setEnabled(index >= 0 and zones[index].kind != "lips")
        remove.setEnabled(index >= 0)

    def add_mirror():
        zone = mirror_zone(zones[guides.currentRow()], allow_rough=True)
        if method.currentData() == "protected":
            zone = _complete_bend_band(_zone_mesh(zone), zone)
        add_zone(zone, "Mirrored guide added.")
        select_zone(zone)

    def set_mouth_corners():
        nonlocal mouth_corners
        mouth_corners = capture_mouth_corners()
        set_corners.setText("Replace mouth corners")
        update_guide_type()
        status.setText("Mouth corners saved. Select a few faces or edges on the lips.")

    def mark_bend():
        nonlocal mouth_corners
        kind = guide_type.currentData()
        if kind != "bend" and method.currentData() != "protected":
            raise ValueError("Use Preserve shape and textures to mark eyelids and lips.")
        zone = capture_bend_zone(allow_rough=True, kind=kind)
        corners = mouth_corners if kind == "lips" else None
        if method.currentData() == "protected" and (not zone.boundaries or corners is not None):
            status.setText("Finding a closed band around your mark…")
            cmds.refresh()
            zone = _complete_bend_band(_zone_mesh(zone), zone, mouth_corners=corners)
        add_zone(zone, "Guide marked. Select the band to check its position, or create the quad copy.")
        if corners is not None:
            mouth_corners = None
            set_corners.setText("Set mouth corners")
            update_guide_type()

    set_corners.clicked.connect(lambda: run(set_mouth_corners))
    mark.clicked.connect(lambda: run(mark_bend))
    show.clicked.connect(lambda: run(lambda: (select_zone(zones[guides.currentRow()]), update_overlays())))
    mirror.clicked.connect(lambda: run(add_mirror))
    remove.clicked.connect(lambda: run(remove_zone))
    show_colors.toggled.connect(lambda: run(update_overlays))
    guide_toggle.toggled.connect(lambda: run(update_overlays))
    repair_copy.clicked.connect(lambda: run(fix_copy))
    def generate_copy():
        nonlocal busy
        if busy:
            return
        progress = OperationProgress.for_operation(panel, "Retopology", "Preparing the selected mesh…",
                                                   cancellable=True)
        progress.cancel_button.setObjectName("aminateCancelRetopology")
        progress.cancel_button.setText("Cancel after current stage")
        progress.cancel_button.setToolTip("Maya's current solver call must finish before cancellation.")
        busy = True
        generate.setEnabled(False)

        def report_progress(message, completed, total):
            if panel_destroyed:
                return False
            progress.report(message, completed, total)
            cancelled = progress.poll_cancel(force=True)
            return not (panel_destroyed or cancelled)

        try:
            progress.show()
            create(report_progress)
        except RetopologyCancelled:
            if not panel_destroyed:
                update_overlays()
                status.setText("Retopology cancelled. The original mesh is unchanged.")
        except MeshNeedsCleanup:
            if not panel_destroyed:
                cleanup_toggle.setChecked(True)
                update_overlays()
            raise
        except (ValueError, RuntimeError):
            if not panel_destroyed:
                update_overlays()
            raise
        finally:
            busy = False
            if not panel_destroyed:
                progress.begin_write()
                progress.hide()
                generate.setEnabled(True)

    generate.clicked.connect(lambda: run(generate_copy))
    select_loop.clicked.connect(lambda: run(pick_loop))
    select_faces.clicked.connect(lambda: run(pick_face_loop))
    loops.currentIndexChanged.connect(lambda _: clear_face_overlay())
    texture.clicked.connect(lambda: run(show_texture))
    uv_problems.clicked.connect(lambda: run(select_uv_problems))
    guides.currentRowChanged.connect(update_band_actions)
    update_band_actions(-1)
    invalidate_result()
    selection_callback = om.MEventMessage.addEventCallback("SelectionChanged", recall_copy_measurements)
    _register_panel_cleanup(panel, QtWidgets.QApplication.instance(), QtCore, dispose_panel)
    recall_copy_measurements()
    return panel
