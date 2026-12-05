"""Read indexed poses from a skinned Maya mesh without stepping the timeline."""

from dataclasses import dataclass
import math


_MAX_SAMPLES = 8
_MAX_DEPENDENCY_PLUGS = 30000
_MAX_KEY_INPUTS = 100000
_DAG_MATRIX_ATTRS = frozenset(("worldMatrix", "worldInverseMatrix", "parentMatrix", "parentInverseMatrix"))
_TRANSFORM_INPUTS = frozenset(("translate", "rotate", "rotateOrder", "rotateAxis", "rotatePivot",
                              "rotatePivotTranslate", "scale", "scalePivot", "scalePivotTranslate",
                              "shear", "offsetParentMatrix", "inheritsTransform", "jointOrient",
                              "inverseScale", "segmentScaleCompensate"))


@dataclass(frozen=True)
class AnimationSamples:
    points: tuple
    frames: tuple
    quality: dict


class _SamplingUnavailable(RuntimeError):
    pass


def _candidate_frames(key_frames, current_frame, max_samples):
    keys = sorted({float(frame) for frame in key_frames if math.isfinite(frame)})
    if len(keys) < 2:
        return ()
    # Keep exact authored labels, including subframes. Interior probes cover
    # motion between equal endpoint keys or when one key is the reference.
    budget = 3 * max_samples
    interior_count = max_samples + 1
    first, last = keys[0], keys[-1]
    interior = [first + (last - first) * index / interior_count
                for index in range(1, interior_count)]
    keys = [frame for frame in keys if not math.isclose(frame, current_frame, abs_tol=1e-8, rel_tol=0)]
    key_budget = min(len(keys), budget - len(interior))
    if key_budget == 1:
        ordered = [max(keys, key=lambda frame: abs(frame - current_frame))]
    else:
        ordered = [keys[round(index * (len(keys) - 1) / (key_budget - 1))]
                   for index in range(key_budget)]
        if len(ordered) > 2:
            ordered = [ordered[0], ordered[-1], *ordered[1:-1]]
    for frame in interior:
        if all(not math.isclose(frame, prior, abs_tol=1e-8, rel_tol=0)
               for prior in (current_frame, *ordered)):
            ordered.append(frame)
    return tuple(ordered[:budget])


def _mesh_dag(om, mesh):
    if isinstance(mesh, om.MFnMesh):
        return mesh.getPath()
    if isinstance(mesh, om.MDagPath):
        dag = om.MDagPath(mesh)
    else:
        selection = om.MSelectionList().add(mesh)
        if selection.length() != 1:
            raise _SamplingUnavailable("The mesh path does not identify one DAG object.")
        dag = selection.getDagPath(0)
    if not dag.node().hasFn(om.MFn.kMesh):
        shapes = []
        for index in range(dag.numberOfShapesDirectlyBelow()):
            child = om.MDagPath(dag).extendToShape(index)
            if child.node().hasFn(om.MFn.kMesh) and not om.MFnDagNode(child).isIntermediateObject:
                shapes.append(child)
        if len(shapes) != 1:
            raise _SamplingUnavailable("The transform does not have one visible mesh shape.")
        dag = shapes[0]
    return dag


def _parent_matrix(om, plug):
    """Follow inherited DAG transforms absent from the DG iterator's traversal."""
    node = plug.node()
    if (not node.hasFn(om.MFn.kDagNode) or not plug.isElement
            or om.MFnAttribute(plug.attribute()).name not in _DAG_MATRIX_ATTRS):
        return None
    instance = plug.logicalIndex()
    path = next((dag for dag in om.MDagPath.getAllPathsTo(node) if dag.instanceNumber() == instance), None)
    if path is None or path.length() < 2:
        return None
    if node.hasFn(om.MFn.kTransform):
        inherit = om.MFnDependencyNode(node).findPlug("inheritsTransform", False)
        if not inherit.isDestination and not inherit.asBool():
            return None
    path.pop()
    return path


def _transform_inputs(om, path):
    node = om.MFnDependencyNode(path.node())
    # The iterator can visit a transform's own inputs when entering from a
    # downstream node, but a graph rooted at worldMatrix omits those inputs.
    for plug in node.getConnections():
        if plug.isDestination:
            attribute = plug
            while attribute.isChild:
                attribute = attribute.parent()
            if om.MFnAttribute(attribute.attribute()).name in _TRANSFORM_INPUTS:
                yield plug
    yield node.findPlug("worldMatrix", False).elementByLogicalIndex(path.instanceNumber())


def _upstream_keys(om, oma, root):
    graph_type = om.MItDependencyGraph
    pending = [root]
    saw_skin = False
    curve_ids = set()
    parent_paths = set()
    frames = set()
    visited = 0
    key_inputs = 0
    while pending:
        graph = graph_type(pending.pop(), om.MFn.kInvalid, graph_type.kUpstream,
                           graph_type.kDepthFirst, graph_type.kPlugLevel)
        graph.traversingOverWorldSpaceDependents = True
        while not graph.isDone():
            visited += 1
            if visited > _MAX_DEPENDENCY_PLUGS:
                raise _SamplingUnavailable("The upstream mesh dependencies exceed the animation inspection budget.")
            plug = graph.currentPlug()
            node = plug.node()
            parent = _parent_matrix(om, plug)
            if parent is not None and parent.fullPathName() not in parent_paths:
                parent_paths.add(parent.fullPathName())
                pending.extend(_transform_inputs(om, parent))
            if node.hasFn(om.MFn.kSkinClusterFilter):
                saw_skin = True
            if node.hasFn(om.MFn.kAnimCurve):
                dependency = om.MFnDependencyNode(node)
                identity = dependency.uuid().asString()
                if identity not in curve_ids:
                    curve_ids.add(identity)
                    curve = oma.MFnAnimCurve(node)
                    input_plug = dependency.findPlug("input", False).source()
                    # Unconnected time curves use Maya's default clock.
                    # Driven keys instead have a unitless input.
                    if (curve.isTimeInput and curve.numKeys >= 2 and (input_plug.isNull
                            or om.MFnDependencyNode(input_plug.node()).typeName == "time")):
                        key_inputs += curve.numKeys
                        if key_inputs > _MAX_KEY_INPUTS:
                            raise _SamplingUnavailable("The upstream time keys exceed the animation inspection budget.")
                        frames.update(curve.input(key).asUnits(om.MTime.uiUnit())
                                      for key in range(curve.numKeys))
            graph.next()
    return saw_skin, frames


def _topology(mesh):
    return tuple(tuple(indices) for indices in mesh.getVertices())


def _xyz(points):
    values = tuple((point.x, point.y, point.z) for point in points)
    if not values or any(not math.isfinite(value) for point in values for value in point):
        raise _SamplingUnavailable("Maya returned an empty or non-finite evaluated mesh.")
    return values


def _max_distance(first, second):
    return max(math.dist(a, b) for a, b in zip(first, second))


def _extent(points):
    return math.dist(tuple(min(axis) for axis in zip(*points)),
                     tuple(max(axis) for axis in zip(*points)))


def _sample_context(om, plugs, frame, topology, vertex_count):
    context = om.MDGContext(om.MTime(frame, om.MTime.uiUnit()))
    local_data, matrix_data = (plug.asMObject(context) for plug in plugs)
    if local_data.isNull() or matrix_data.isNull():
        raise _SamplingUnavailable("Maya returned empty mesh or world matrix data at frame %g." % frame)
    local = om.MFnMesh(local_data)
    if local.numVertices != vertex_count or _topology(local) != topology:
        raise _SamplingUnavailable("The original indexed polygon topology changes at frame %g." % frame)
    matrix = om.MFnMatrixData(matrix_data).matrix()
    if not all(math.isfinite(value) for value in matrix):
        raise _SamplingUnavailable("Maya returned a non-finite world matrix at frame %g." % frame)
    local_points = local.getPoints(om.MSpace.kObject)
    # The mesh data object does not itself supply a world-space DAG path.
    # Use the exact instance's contextual matrix and keep the double transform.
    return _xyz(local_points), _xyz(point * matrix for point in local_points), matrix


def sample_skinned_animation(mesh, *, max_samples=4, checkpoint=None):
    """Return (world points per pose, UI frame labels, a compact quality report).

    ``mesh`` is one Maya mesh function set, DAG path, or shape/transform name.
    Each sampled pose preserves original vertex and polygon order. Discovery
    uses mesh dependencies driven by Maya's implicit or directly connected clock.
    Static, rigid-only, and unsupported evaluation return no pose arrays.
    The reference and all alternate poses are read without changing Maya time.
    """
    if type(max_samples) is not int or not 1 <= max_samples <= _MAX_SAMPLES:
        raise ValueError("max_samples must be an integer from 1 to %d." % _MAX_SAMPLES)
    import maya.api.OpenMaya as om
    import maya.api.OpenMayaAnim as oma

    current = oma.MAnimControl.currentTime().asUnits(om.MTime.uiUnit())
    quality = dict(method="maya_dg_context_out_mesh_and_world_matrix", reference_frame=current, sampled_frame_count=0,
                   sampled_frames=())

    def empty(status, reason):
        return AnimationSamples((), (), dict(quality, status=status, reason=reason))

    def read(operation, *args):
        try:
            return operation(*args)
        except (RuntimeError, TypeError, ValueError, OverflowError) as error:
            if isinstance(error, _SamplingUnavailable):
                raise
            raise _SamplingUnavailable("Maya could not evaluate the indexed animation sample: %s" % error) from error

    if checkpoint:
        checkpoint()
    try:
        dag = read(_mesh_dag, om, mesh)
        if read(om.MFnDagNode, dag).isIntermediateObject:
            return empty("unsupported", "Sampling requires the evaluated output mesh shape.")
        shape = read(om.MFnMesh, dag)
        dependency = read(om.MFnDependencyNode, dag.node())
        out_plug = read(dependency.findPlug, "outMesh", False)
        in_plug = read(dependency.findPlug, "inMesh", False)
        saw_skin, keys = read(_upstream_keys, om, oma, in_plug)
        if checkpoint:
            checkpoint()
        if not saw_skin:
            return empty("not_skinned", "The evaluated mesh has no upstream skinCluster.")
        frames = _candidate_frames(keys, current, max_samples)
        if not frames:
            return empty("no_keyed_animation", "The skinned mesh has no supported upstream animation with distinct time keys.")
        parent = om.MDagPath(dag)
        parent.pop()
        parent_dep = read(om.MFnDependencyNode, parent.node())
        matrix_plug = read(read(parent_dep.findPlug, "worldMatrix", False).elementByLogicalIndex,
                           parent.instanceNumber())
        topology = read(_topology, shape)
        vertex_count = shape.numVertices
        plugs = (out_plug, matrix_plug)
        reference_local, reference_world, reference_matrix = read(
            _sample_context, om, plugs, current, topology, vertex_count)
        live_local = _xyz(read(shape.getPoints, om.MSpace.kObject))
        live_world = _xyz(read(shape.getPoints, om.MSpace.kWorld))
        live_matrix = read(dag.inclusiveMatrix)
        world_reference_error = _max_distance(live_world, reference_world)
        local_reference_error = _max_distance(live_local, reference_local)
        matrix_error = max(abs(a - b) for a, b in zip(live_matrix, reference_matrix))
        local_tolerance = max(1e-8 * _extent(live_local), 1e-8)
        reference_tolerance = max(1e-8 * _extent(live_world), 1e-8,
                                  2e-13 * max(abs(value) for point in live_world for value in point))
        if (world_reference_error > reference_tolerance or local_reference_error > local_tolerance
                or not all(math.isclose(a, b, rel_tol=1e-10, abs_tol=1e-10)
                           for a, b in zip(live_matrix, reference_matrix))):
            return empty("unsupported", "The contextual reference does not match the current Maya mesh and matrix.")

        sampled = []
        prior_local = [reference_local]
        tested_count = 0
        for frame in frames:
            if checkpoint:
                checkpoint()
            local, world, _ = read(_sample_context, om, plugs, frame, topology, vertex_count)
            tested_count += 1
            if any(_max_distance(local, prior) <= local_tolerance for prior in prior_local):
                continue
            prior_local.append(local)
            sampled.append((frame, world))
            if len(sampled) == max_samples:
                break
        if oma.MAnimControl.currentTime().asUnits(om.MTime.uiUnit()) != current:
            return empty("unsupported", "Maya time changed during animation sampling.")
        # Alternate evaluation must not leave the normal context on another pose.
        if (_max_distance(live_world, _xyz(read(shape.getPoints, om.MSpace.kWorld))) > reference_tolerance
                or read(_topology, shape) != topology):
            return empty("unsupported", "Maya's current mesh changed during alternate-context evaluation.")
        quality.update(tested_frame_count=tested_count, reference_world_error=world_reference_error,
                       reference_matrix_error=matrix_error)
        if not sampled:
            return empty("no_deformation", "The keyed frames did not produce distinct object-space mesh poses.")
        sampled.sort(key=lambda row: row[0])
        labels, points = zip(*sampled)
        quality.update(status="sampled", sampled_frames=labels, sampled_frame_count=len(labels))
        return AnimationSamples(points, labels, quality)
    except _SamplingUnavailable as error:
        return empty("unsupported", str(error))
