"""Bounded material checks and exact unassigned-face restoration for Maya meshes."""

from time import monotonic

import maya.api.OpenMaya as om


_MAX_SECONDS = 8.0
_MAX_SAMPLES = 100000
_INTERIOR_WEIGHTS = ((1 / 3, 1 / 3, 1 / 3), (.8, .1, .1), (.1, .8, .1), (.1, .1, .8))


class _BudgetExceeded(RuntimeError):
    pass


def _mesh(value):
    if isinstance(value, om.MFnMesh):
        return value
    selection = om.MSelectionList()
    selection.add(value)
    path = selection.getDagPath(0)
    if not path.node().hasFn(om.MFn.kMesh):
        path.extendToShape()
    return om.MFnMesh(path)


def face_materials(mesh, *, checkpoint=None, deadline=None):
    # getConnectedShaders can report shader slot zero for holes in partial set
    # membership. Read actual renderable-set components to distinguish a true
    # unassigned face from initialShadingGroup instead of trusting that fallback.
    groups, _ = mesh.getConnectedSetsAndMembers(mesh.getPath().instanceNumber(), True)
    labels = [None] * mesh.numPolygons
    for group in groups:
        name = om.MFnDependencyNode(group).name()
        membership = om.MFnSet(group).getMembers(False)
        for index in range(membership.length()):
            if index % 128 == 0:
                if checkpoint:
                    checkpoint("Reading shading-group memberships…")
                if deadline is not None and monotonic() > deadline:
                    raise _BudgetExceeded
            path, component = membership.getComponent(index)
            if path.node().hasFn(om.MFn.kTransform):
                path.extendToShape()
            if path.node() != mesh.object() or path.instanceNumber() != mesh.getPath().instanceNumber():
                continue
            if component.isNull():
                members = range(mesh.numPolygons)
            elif component.hasFn(om.MFn.kMeshPolygonComponent):
                function = om.MFnSingleIndexedComponent(component)
                members = function.getElements()
            else:
                continue
            for face in members:
                if face % 4096 == 0 and deadline is not None and monotonic() > deadline:
                    raise _BudgetExceeded
                labels[face] = name
    return labels


def unassign_faces(mesh, faces):
    """Remove shading membership from only the explicitly supplied face indices.

    Maya can refill a removed initialShadingGroup membership with its default.
    Try an owned non-default set before removing membership. Maya can still
    refuse some partial unassignments. Read actual set membership afterward; a
    failed postcondition raises and the caller must reject its disposable copy.
    """
    import maya.cmds as cmds

    mesh = _mesh(mesh)
    faces = sorted(set(faces))
    if any(not isinstance(face, int) or not 0 <= face < mesh.numPolygons for face in faces):
        raise ValueError('Unassigned face indices must belong to the exact target mesh.')
    if not faces:
        return
    before = face_materials(mesh)
    if all(before[face] is None for face in faces):
        return
    members = [f'{mesh.fullPathName()}.f[{face}]' for face in faces]
    group = cmds.sets(renderable=True, noSurfaceShader=True, empty=True,
                      name='AminateUnassignedWorkingSG')
    try:
        cmds.sets(members, edit=True, forceElement=group)
        cmds.sets(members, edit=True, remove=group)
    finally:
        if cmds.objExists(group):
            cmds.delete(group)
    expected = list(before)
    for face in faces:
        expected[face] = None
    if face_materials(mesh) != expected:
        raise ValueError('Maya did not preserve the requested unassigned faces and other materials.')


def check_materials(original, candidate, *, checkpoint=None):
    """Return an ok/unsafe receipt; never accept incomplete spatial coverage.

    Uniform equal assignments need no projection. Varying assignments require
    all four interior samples of every native triangle in both directions.
    This is finite sampling, not an exact proof of arbitrary material borders.
    Cancellation from checkpoint propagates without being converted to unsafe.
    """
    start = monotonic()
    samples = 0

    def receipt(status, reason, **extra):
        return dict(status=status, reason=reason, samples=samples,
                    seconds=round(monotonic() - start, 6), **extra)

    if checkpoint:
        checkpoint("Checking material assignments…")
    original, candidate = _mesh(original), _mesh(candidate)
    try:
        labels = [face_materials(mesh, checkpoint=checkpoint, deadline=start + _MAX_SECONDS)
                  for mesh in (original, candidate)]
    except _BudgetExceeded:
        return receipt('unsafe', 'Material verification exceeded its time budget.')
    if not all(labels):
        return receipt('unsafe', 'An empty mesh cannot establish material preservation.')
    used = [set(items) for items in labels]
    if used[0] != used[1]:
        return receipt('unsafe', 'Shading groups or unassigned faces were lost or introduced.')
    if len(used[0]) == 1:
        return receipt('ok', 'Uniform shading-group assignment is unchanged.', method='uniform')
    if monotonic() - start > _MAX_SECONDS:
        return receipt('unsafe', 'Material verification exceeded its time budget.')

    triangles = [mesh.getTriangles() for mesh in (original, candidate)]
    required = sum(len(indices) // 3 for _, indices in triangles) * len(_INTERIOR_WEIGHTS)
    if required > _MAX_SAMPLES:
        return receipt('unsafe', 'Complete material sampling exceeds the bounded sample budget.',
                       required_samples=required)
    # Build target accelerators once. Query points and nearest points both live
    # in each target's object space, including instanced/transformed meshes.
    surfaces = []
    for mesh in (original, candidate):
        if checkpoint:
            checkpoint("Preparing spatial material checks…")
        if monotonic() - start > _MAX_SECONDS:
            return receipt('unsafe', 'Material verification exceeded its time budget.')
        surface = om.MMeshIntersector()
        surface.create(mesh.object())
        surfaces.append(surface)
    for direction, (source, target) in enumerate(((original, candidate), (candidate, original))):
        if checkpoint:
            checkpoint("Checking spatial material regions…")
        matrix = source.getPath().inclusiveMatrix() * target.getPath().inclusiveMatrixInverse()
        points = source.getPoints(om.MSpace.kObject)
        counts, indices = triangles[direction]
        offset = 0
        for face, count in enumerate(counts):
            for _ in range(count):
                corners = [points[indices[offset + i]] for i in range(3)]
                offset += 3
                for weights in _INTERIOR_WEIGHTS:
                    if samples % 128 == 0:
                        if checkpoint:
                            checkpoint("Checking spatial material regions…")
                        if monotonic() - start > _MAX_SECONDS:
                            return receipt('unsafe', 'Material verification exceeded its time budget.')
                    point = om.MPoint(*(sum(p[axis] * weight for p, weight in zip(corners, weights))
                                        for axis in range(3))) * matrix
                    mapped = surfaces[1 - direction].getClosestPoint(point).face
                    samples += 1
                    if labels[direction][face] != labels[1 - direction][mapped]:
                        return receipt('unsafe', 'An interior surface sample maps to a different shading group.',
                                       direction='original_to_candidate' if direction == 0 else 'candidate_to_original',
                                       source_face=face, mapped_face=mapped)
    return receipt('ok', 'All bidirectional interior samples preserve shading-group identity.',
                   method='bidirectional_interior', required_samples=required)
