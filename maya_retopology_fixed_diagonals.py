"""Build an all-quad Maya copy with independently verified native diagonals."""

from maya_retopology_quad_recovery import _native_faces, _oriented


def _oriented_pair(triangles):
    return tuple(sorted(_oriented(tuple(triangle)) for triangle in triangles))


def _prepare_fixed_diagonals(polygons, corner_sources, native_triangles):
    if not polygons or len(polygons) != len(corner_sources) or len(polygons) != len(native_triangles):
        return None
    ordered, weights, expected = [], [], []
    for polygon, (material_face, corners), triangles in zip(polygons, corner_sources, native_triangles):
        if len(polygon) == len(set(polygon)) == len(corners) == 3 and _oriented_pair(triangles) == _oriented_pair((polygon,)):
            ordered.append(tuple(polygon))
            weights.append((material_face, tuple(corners)))
            expected.append(_oriented_pair(triangles))
            continue
        if (len(polygon) != 4 or len(set(polygon)) != 4 or len(corners) != 4
                or len(triangles) != 2 or any(len(triangle) != 3 for triangle in triangles)):
            return None
        wanted = _oriented_pair(triangles)
        polygon, corners = tuple(polygon), tuple(corners)
        for offset in (0, 1):
            a, b, c, d = polygon[offset:] + polygon[:offset]
            if _oriented_pair(((a, b, c), (a, c, d))) == wanted:
                ordered.append((a, b, c, d))
                weights.append((material_face, corners[offset:] + corners[:offset]))
                expected.append(wanted)
                break
        else:
            return None
    return ordered, weights, expected


def fixed_native_triangles_match(mesh, native_triangles):
    """Check every oriented triangle on the DAG shape and its evaluated outMesh."""
    import maya.api.OpenMaya as om

    expected = [_oriented_pair(face) for face in native_triangles]
    try:
        dependency = om.MFnDependencyNode(mesh.object())
        data = dependency.findPlug("outMesh", False).asMObject()
        for candidate in (mesh, om.MFnMesh(data)):
            if [_oriented_pair(face) for face in _native_faces(candidate)] != expected:
                return False
    except (RuntimeError, TypeError):
        return False
    return True


def make_fixed_diagonal_copy(source, name, points, polygons, corner_sources, native_triangles,
                             *, checkpoint=None):
    """Create a fresh copy using corner weights in the format of `_make_weighted_copy`."""
    import maya.api.OpenMaya as om
    import maya.cmds as cmds
    import maya_guided_quadrangulation as guided

    prepared = _prepare_fixed_diagonals(polygons, corner_sources, native_triangles)
    if prepared is None:
        return None
    ordered, weights, expected = prepared
    if checkpoint:
        checkpoint("Writing fixed native quad diagonals…")
    selection = om.MGlobal.getActiveSelectionList()
    output = None
    temporary = None
    try:
        output = guided._make_weighted_copy(source, name, points, ordered, weights, corner_sources=True)
        mesh = guided._mesh(output)
        shape = mesh.fullPathName()
        base_points = [tuple(point) for point in mesh.getPoints()]
        # Feed the visible shape through Maya's DG so quadSplit is used when it
        # computes the output. An immediate intermediate mesh keeps the copy
        # compatible with tools that accept one visible shape and no child transforms.
        temporary = cmds.duplicate(output, name="AminateDiagonalInput", returnRootsOnly=True)[0]
        shapes = cmds.listRelatives(temporary, shapes=True, noIntermediate=True, fullPath=True, type="mesh") or []
        if len(shapes) != 1:
            return None
        moved = cmds.parent(shapes[0], output, shape=True, relative=True) or []
        if len(moved) != 1:
            return None
        paths = cmds.ls(moved[0], long=True) or []
        if len(paths) != 1:
            return None
        input_shape = paths[0]
        cmds.delete(temporary)
        temporary = None
        cmds.setAttr(input_shape + ".intermediateObject", True)
        cmds.setAttr(shape + ".reuseTriangles", False)
        enums = cmds.attributeQuery("quadSplit", node=shape, listEnum=True)
        labels = enums[0].split(":") if enums else ()
        # Maya 2026's evaluated Right mode puts the split at corners 0 and 2.
        if "Right" not in labels:
            return None
        cmds.setAttr(shape + ".quadSplit", labels.index("Right"))
        cmds.connectAttr(input_shape + ".outMesh", shape + ".inMesh")
        if not fixed_native_triangles_match(guided._mesh(shape), expected):
            return None
        cmds.setAttr(shape + ".reuseTriangles", True)
        mesh = guided._mesh(output)
        if (mesh.fullPathName() != shape
                or any(tuple(mesh.getPolygonVertices(face)) != polygon for face, polygon in enumerate(ordered))
                or [tuple(point) for point in mesh.getPoints()] != base_points
                or not fixed_native_triangles_match(mesh, expected)):
            return None
        result, output = output, None
        return result
    except RuntimeError:
        return None
    finally:
        if temporary and cmds.objExists(temporary):
            cmds.delete(temporary)
        if output and cmds.objExists(output):
            cmds.delete(output)
        om.MGlobal.setActiveSelectionList(selection)
