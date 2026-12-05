"""Keep a retopology mesh driven by the original evaluated Maya surface."""

from dataclasses import dataclass
import math

import maya.api.OpenMaya as om
import maya.cmds as cmds


class DeformationMappingError(RuntimeError):
    """The candidate has no verified mapping to the original driver."""


@dataclass(frozen=True)
class DeformationDriver:
    shape: str
    world_matrix: str
    deformer_types: tuple[str, ...]


def capture_driver(source, history):
    if not history:
        return None
    deformers = tuple(cmds.nodeType(node) for node in (cmds.ls(history, type="geometryFilter") or ()))
    deformers = tuple(kind for kind in deformers if kind != "tweak")
    if not deformers:
        return None
    path = source.getPath()
    if path.isInstanced():
        raise ValueError("Select a non-instanced mesh to keep the authored deformation chain.")
    shape = path.fullPathName()
    path.pop()
    return DeformationDriver(shape, path.fullPathName() + ".worldMatrix[0]", deformers)


def validated_point_rows(output_count, source_count, vertex_mapping, same_vertex_ids=False):
    """Check an indexed map of output vertices to up to three original vertex IDs."""
    if vertex_mapping is None:
        if same_vertex_ids and output_count == source_count:
            return tuple(((index, 1.0),) for index in range(output_count))
        raise DeformationMappingError("This layout has no verified vertex mapping to the authored deformation chain.")
    if len(vertex_mapping) != output_count:
        raise DeformationMappingError("The deformation mapping does not cover every output vertex.")
    rows = []
    for index in range(output_count):
        row = tuple((vertex, weight) for vertex, weight in vertex_mapping.get(index, ()) if weight != 0)
        if (not 1 <= len(row) <= 3 or len({vertex for vertex, _ in row}) != len(row)
                or any(not isinstance(vertex, int) or not 0 <= vertex < source_count
                       or not math.isfinite(weight) or weight < 0
                       for vertex, weight in row)):
            raise DeformationMappingError(f"Invalid authored deformation mapping at output vertex {index}.")
        total = sum(weight for _, weight in row)
        if abs(total - 1.0) > 1e-8:
            raise DeformationMappingError(f"The deformation weights at output vertex {index} do not sum to one.")
        rows.append(tuple((vertex, weight / total) for vertex, weight in row))
    return rows


def _point_error(actual, source_points, rows, checkpoint):
    if len(actual) != len(rows):
        raise DeformationMappingError("The live deformation changed the quad copy's vertex count.")
    maximum = 0.0
    for index, row in enumerate(rows):
        if checkpoint and index % 256 == 0:
            checkpoint()
        if len(row) == 1:
            expected = source_points[row[0][0]]
        else:
            expected = om.MPoint(*(sum(source_points[vertex][axis] * weight for vertex, weight in row)
                                   for axis in range(3)))
        distance = actual[index].distanceTo(expected)
        if not math.isfinite(distance):
            raise DeformationMappingError(f"The mapped deformation point at vertex {index} is not finite.")
        maximum = max(maximum, distance)
    return maximum


def _source_vertex_position(source, points, vertex, name, nodes):
    iterator = om.MItMeshVertex(source.getPath())
    iterator.setIndex(vertex)
    edges = iterator.getConnectedEdges()
    if not edges:
        raise DeformationMappingError(f"Mapped source vertex {vertex} has no incident mesh edge.")

    def edge_length(edge):
        first, second = source.getEdgeVertices(edge)
        return points[first].distanceTo(points[second])

    edge = max(edges, key=edge_length)
    if edge_length(edge) <= 1e-6:
        raise DeformationMappingError(f"Mapped source vertex {vertex} has no measurable incident mesh edge.")
    curve = cmds.createNode("curveFromMeshEdge", name=name + "_SourceEdge")
    nodes.append(curve)
    edge_plug = ".edgeIndex[0]" if cmds.attributeQuery("edgeIndex", node=curve, multi=True) else ".edgeIndex"
    cmds.setAttr(curve + edge_plug, edge)
    cmds.connectAttr(source.fullPathName() + ".outMesh", curve + ".inputMesh")
    sample = cmds.createNode("pointOnCurveInfo", name=name + "_SourcePoint")
    nodes.append(sample)
    cmds.setAttr(sample + ".turnOnPercentage", True)
    cmds.connectAttr(curve + ".outputCurve", sample + ".inputCurve")
    position = sample + ".position"
    plug = om.MSelectionList().add(position).getPlug(0)
    limit = min(1e-6, edge_length(edge) * .25)
    for endpoint in (0, 1):
        cmds.setAttr(sample + ".parameter", endpoint)
        actual = om.MPoint(*(plug.child(axis).asMDistance().asCentimeters() for axis in range(3)))
        if points[vertex].distanceTo(actual) <= limit:
            return position
    raise DeformationMappingError(f"The live source edge did not return vertex {vertex}.")


def _attach_inserted_vertices(shape, source, source_points, before, rows, first, name, nodes, checkpoint):
    in_mesh = shape + ".inMesh"
    upstream = cmds.connectionInfo(in_mesh, sourceFromDestination=True)
    tweak = cmds.createNode("polyTweak", name=name + "_SourcePointOffsets")
    nodes.append(tweak)
    cmds.setAttr(tweak + ".useInputComp", False)
    cmds.connectAttr(upstream, tweak + ".inputPolymesh")
    positions = {}
    for index, row in enumerate(rows, first):
        if checkpoint:
            checkpoint()
        total = cmds.createNode("plusMinusAverage", name=name + "_WeightedPoint")
        nodes.append(total)
        cmds.setAttr(total + ".input3D[0]", *(-before[index][i] for i in range(3)), type="float3")
        for slot, (vertex, weight) in enumerate(row, 1):
            if vertex not in positions:
                positions[vertex] = _source_vertex_position(source, source_points, vertex, name, nodes)
            weighted = cmds.createNode("multiplyDivide", name=name + "_SourcePointWeight")
            nodes.append(weighted)
            cmds.setAttr(weighted + ".input2", weight, weight, weight, type="float3")
            cmds.connectAttr(positions[vertex], weighted + ".input1")
            # Maya's automatic distance-to-float nodes default to the active
            # display unit. PolyTweak consumes centimeters regardless of it.
            conversions = cmds.listConnections(weighted, source=True, destination=False, type="unitConversion") or ()
            for conversion in dict.fromkeys(conversions):
                cmds.setAttr(conversion + ".conversionFactor", 1.0)
                if conversion not in nodes:
                    nodes.append(conversion)
            cmds.connectAttr(weighted + ".output", f"{total}.input3D[{slot}]")
        cmds.connectAttr(total + ".output3D", f"{tweak}.tweak[{index}]")
    return upstream, tweak + ".output"


def attach_driver(output, mesh, driver, *, vertex_mapping=None, same_vertex_ids=False, checkpoint=None):
    """Drive retained points and explicitly mapped insertions from the evaluated rig."""
    source_path = om.MSelectionList().add(driver.shape).getDagPath(0)
    source = om.MFnMesh(source_path)
    transform_input = output + ".offsetParentMatrix"
    if (mesh.object() == source.object() or cmds.listRelatives(output, parent=True)
            or cmds.connectionInfo(transform_input, isDestination=True)):
        raise DeformationMappingError("The authored deformation requires a separate quad copy at the scene root.")
    candidate_matrix = mesh.getPath().inclusiveMatrix()
    rows = validated_point_rows(mesh.numVertices, source.numVertices, vertex_mapping, same_vertex_ids)
    source_world = source.getPoints(om.MSpace.kWorld)
    # Poly mesh data is stored as single-precision coordinates. Allow its
    # rounding when the copy was baked in world space, including far from origin.
    tolerance = max(1e-6, 3e-7 * max(abs(p[axis]) for p in source_world for axis in range(3)))
    if _point_error(mesh.getPoints(om.MSpace.kWorld), source_world, rows, checkpoint) > tolerance:
        raise DeformationMappingError("The vertex mapping does not match the candidate in the current source pose.")

    topology = tuple(tuple(values) for values in mesh.getVertices())
    shape = mesh.fullPathName()
    size = len(rows)
    retained = min(size, source.numVertices)
    indices = [row[0][0] for row in rows[:retained]]
    if len(set(indices)) != retained or any(len(row) != 1 for row in rows[:retained]):
        raise DeformationMappingError("Retained vertices require unique source IDs before mapped insertions.")
    nodes = []
    reset_matrix = False
    insertion = None
    try:
        name = output.rsplit("|", 1)[-1]
        source_local = source.getPoints(om.MSpace.kObject)
        components = output if retained == size else f"{shape}.vtx[0:{retained - 1}]"
        node = cmds.deformer(components, type="morph", name=name + "_SourceDeformation")[0]
        nodes.append(node)
        geometry_index, = cmds.deformer(node, query=True, geometryIndices=True)
        cmds.setAttr(node + ".morphMode", 0)  # Absolute
        cmds.setAttr(node + ".morphSpace", 0)  # Object space
        lookup = f"{node}.componentLookupList[{geometry_index}].componentLookup[0:{retained - 1}]"
        cmds.setAttr(lookup, *indices, size=retained)
        cmds.setAttr(node + ".useComponentLookup", True)
        cmds.connectAttr(driver.shape + ".outMesh", f"{node}.morphTarget[{geometry_index}]")
        if retained < size:
            base_points = om.MFnMesh(om.MSelectionList().add(shape).getDagPath(0)).getPoints(om.MSpace.kObject)
            insertion = _attach_inserted_vertices(shape, source, source_local, base_points, rows[retained:],
                                                  retained, name, nodes, checkpoint)
            cmds.connectAttr(insertion[1], shape + ".inMesh", force=True)
        if not candidate_matrix.isEquivalent(om.MMatrix()):
            # Morph writes source object-space positions. Use only the original
            # driver's matrix to place them, even when recovery retained its pose.
            cmds.xform(output, worldSpace=True, matrix=list(om.MMatrix()))
            reset_matrix = True
        cmds.connectAttr(driver.world_matrix, transform_input)
        result = om.MFnMesh(om.MSelectionList().add(shape).getDagPath(0))
        if tuple(tuple(values) for values in result.getVertices()) != topology:
            raise DeformationMappingError("The live deformation changed the quad copy's face layout.")
        local_limit = max(1e-6, 3e-7 * max(abs(p[axis]) for p in source_local for axis in range(3)))
        local_error = _point_error(result.getPoints(om.MSpace.kObject), source_local, rows, checkpoint)
        pose_error = _point_error(result.getPoints(om.MSpace.kWorld), source_world, rows, checkpoint)
        if local_error > local_limit or pose_error > tolerance:
            raise DeformationMappingError("The quad copy did not follow the mapped vertices of the authored rig.")
        return result, tuple(nodes), sum(len(row) == 1 for row in rows), pose_error
    except Exception:
        if cmds.isConnected(driver.world_matrix, transform_input):
            cmds.disconnectAttr(driver.world_matrix, transform_input)
        if reset_matrix:
            cmds.xform(output, worldSpace=True, matrix=list(candidate_matrix))
        if insertion and cmds.isConnected(insertion[1], shape + ".inMesh"):
            cmds.connectAttr(insertion[0], shape + ".inMesh", force=True)
        if nodes:
            cmds.delete(list(reversed(nodes)))
        raise
