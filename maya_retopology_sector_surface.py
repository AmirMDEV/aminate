"""Build a conforming, indexed quad subdivision on Maya's evaluated native triangles."""

from pathlib import Path

from maya import cmds
from maya.api import OpenMaya as om

from maya_retopology_sector_layout import build_sector_layout


def _rows(counts, values):
    offset = 0
    for count in counts:
        yield tuple(values[offset:offset + count])
        offset += count


def source_layout(mesh):
    faces = tuple(_rows(*mesh.getVertices()))
    maps = {name: tuple(_rows(*mesh.getAssignedUVs(name))) for name in mesh.getUVSetNames()}
    return build_sector_layout(faces, maps, vertex_count=mesh.numVertices,
                               uv_counts={name: mesh.numUVs(name) for name in maps})


def source_frame(mesh, layout):
    from maya_retopology_quad_recovery import _native_faces
    points = [(p.x, p.y, p.z) for p in mesh.getPoints(om.MSpace.kObject)]
    maps = {name: tuple(zip(*mesh.getUVs(name))) for name in layout.uv_faces}
    return layout.evaluate(points, _native_faces(mesh), maps)


def _write_template(layout, frame, parent, source):
    fn = om.MFnMesh()
    node = fn.create([om.MPoint(*point) for point in frame.points], [4] * len(layout.quads),
                     [vertex for quad in layout.quads for vertex in quad], parent=parent)
    template = om.MFnMesh(om.MDagPath.getAPathTo(node))
    names = source.getUVSetNames()
    if names and "map1" not in names:
        cmds.polyUVSet(template.fullPathName(), rename=True, uvSet="map1", newUVSet=names[0])
    for name in names:
        if name not in template.getUVSetNames():
            template.createUVSet(name)
        coords = frame.uv_coordinates[name]
        if coords:
            u, v = zip(*coords)
            template.setUVs(u, v, name)
            assignments = layout.uv_faces[name]
            template.assignUVs([len(row) for row in assignments],
                               [index for row in assignments for index in row], name)
    if names:
        template.setCurrentUVSetName(source.currentUVSetName())
    return template


def recover_sector_surface(source, name, *, live, dimensions, checkpoint):
    """Preserve original faces, edge features, and native splits with stable child indices."""
    from maya_guided_quadrangulation import _mesh, _copy_face_materials, _copy_texture_uv_links, _mesh_issues
    from maya_retopology_sector_validation import copy_sector_edges, copy_sector_normals, verify_sector_frame

    sizes = set(source.getVertices()[0])
    if not sizes.issubset({3, 4}) or not sizes or any(_mesh_issues(source.fullPathName()).values()):
        return None
    if dimensions and dimensions.issues:
        return None
    checkpoint("Subdividing the original native surface and UV borders…")
    try:
        layout = source_layout(source)
        frame = source_frame(source, layout)
    except ValueError:
        return None
    selection = om.MGlobal.getActiveSelectionList()
    output = cmds.createNode("transform", name=name)
    history = None
    try:
        transform = om.MSelectionList().add(output).getDependNode(0)
        template = _write_template(layout, frame, transform, source)
        if not copy_sector_edges(source, template, layout):
            return None
        if not live:
            checkpoint("Preserving the source's authored shading normals…")
            copy_sector_normals(source, template, layout, frame)
        base = template.fullPathName()
        cmds.setAttr(base + ".intermediateObject", True)
        shape = cmds.ls(cmds.createNode("mesh", parent=output, name=output + "Shape"), long=True)[0]
        labels = cmds.attributeQuery("quadSplit", node=shape, listEnum=True)[0].split(":")
        cmds.setAttr(shape + ".quadSplit", labels.index("Right"))
        cmds.setAttr(shape + ".reuseTriangles", False)
        if live:
            plugin = Path(__file__).with_name("aminateRetopologySurface.py")
            cmds.loadPlugin(str(plugin), quiet=True)
            history = cmds.createNode("aminateRetopologySurface", name=name + "Surface")
            cmds.connectAttr(base + ".outMesh", history + ".templateMesh")
            cmds.connectAttr(source.fullPathName() + ".outMesh", history + ".sourceMesh")
            cmds.connectAttr(history + ".outputMesh", shape + ".inMesh")
            source_path = source.getPath()
            source_path.pop()
            cmds.connectAttr(f"{source_path.fullPathName()}.worldMatrix[{source_path.instanceNumber()}]",
                             output + ".offsetParentMatrix")
        else:
            cmds.connectAttr(base + ".outMesh", shape + ".inMesh")
            cmds.xform(output, worldSpace=True, matrix=list(source.getPath().inclusiveMatrix()))
        result = _mesh(shape)
        source_uv = source.currentUVSetName() if source.getUVSetNames() else None
        if source_uv in result.getUVSetNames() and result.currentUVSetName() != source_uv:
            # Connecting inMesh can select the visible shape's default UV set
            # even when the intermediate template has the source set active.
            cmds.polyUVSet(shape, currentUVSet=True, uvSet=source_uv)
        _copy_face_materials(source, result, layout.face_sources)
        _copy_texture_uv_links(source, shape)
        checkpoint("Verifying every new quad against its original geometry and UVs…")
        quality = verify_sector_frame(source, result, layout, frame, dimensions, checkpoint=checkpoint)
        if not quality:
            return None
        if live:
            quality["sector_driver"] = history
        quality["sector_source_faces"] = len(layout.faces)
        output = history = None
        return result, quality
    finally:
        for node in (output, history):
            if node and cmds.objExists(node):
                cmds.delete(node)
        om.MGlobal.setActiveSelectionList(selection)
