"""Review assigned base-color files on an undoable Maya viewport copy."""

import glob
import os
import re
from collections import defaultdict

from maya import cmds
from maya.api import OpenMaya as om


_COLOR_INPUTS = {
    "lambert": "color",
    "blinn": "color",
    "phong": "color",
    "phongE": "color",
    "surfaceShader": "outColor",
    "aiStandardSurface": "baseColor",
    "aiOpenPBRSurface": "baseColor",
    "standardSurface": "baseColor",
    "openPBRSurface": "baseColor",
}
_PREVIEW_SOURCE = "aminateTextureReviewSource"


def _shape_and_path(mesh):
    matches = cmds.ls(mesh, long=True, objectsOnly=True) or []
    if len(matches) == 1:
        node = matches[0]
        if cmds.nodeType(node) == "transform":
            matches = cmds.listRelatives(node, shapes=True, noIntermediate=True,
                                         type="mesh", fullPath=True) or []
        if len(matches) == 1 and cmds.nodeType(matches[0]) == "mesh":
            shape = matches[0]
            if not cmds.getAttr(shape + ".intermediateObject"):
                return shape, om.MSelectionList().add(shape).getDagPath(0)
    raise ValueError("Choose one polygon mesh for texture review.")


def _result(status, message, *, textures=(), uv_set=None, preview=None):
    return dict(status=status, message=message, textures=list(textures),
                uv_set=uv_set, preview=preview)


def _source(plug):
    return cmds.connectionInfo(plug, sourceFromDestination=True)


def _file_color(shading_group):
    """Follow direct base-color links, including Maya's Lambert-to-Arnold bridge."""
    source = _source(shading_group + ".surfaceShader")
    visited = set()
    while source:
        node = source.split(".", 1)[0]
        if node in visited:
            break
        visited.add(node)
        node_type = cmds.nodeType(node)
        if node_type == "file" and cmds.attributeName(source, long=True) == "outColor":
            return node, False
        color = _COLOR_INPUTS.get(node_type)
        if color is None:
            break
        source = _source(f"{node}.{color}")
    return None, bool(source)


def _texture_exists(node, path):
    if not path:
        return False
    pattern = cmds.getAttr(node + ".computedFileTextureNamePattern") or ""
    for value in dict.fromkeys((path, pattern)):
        if not value:
            continue
        value = os.path.expandvars(value)
        candidates = [cmds.workspace(expandName=value)]
        if not os.path.isabs(value):
            source_images = cmds.workspace(fileRuleEntry="sourceImages") or "sourceimages"
            candidates.append(cmds.workspace(expandName=os.path.join(source_images, value)))
        for candidate in candidates:
            if os.path.isfile(candidate):
                return True
            glob_path = re.sub(
                r"(<UDIM>|<UVTILE>|<u>|<v>|<f>)", "*", glob.escape(candidate),
                flags=re.IGNORECASE,
            )
            if glob_path != glob.escape(candidate) and any(
                    os.path.isfile(match) for match in glob.iglob(glob_path)):
                return True
    return False


def _inspect(mesh):
    shape, path = _shape_and_path(mesh)
    geometry = om.MFnMesh(path)
    uv_set = geometry.currentUVSetName()
    uv_counts = geometry.getAssignedUVs(uv_set)[0] if uv_set else ()
    if not any(uv_counts):
        return _result("no_uvs", "This mesh has no assigned UVs."), shape, {}

    shading_groups, face_groups = geometry.getConnectedShaders(path.instanceNumber())
    files = {}
    unsupported = False
    for index in sorted(set(face_groups) - {-1}):
        name = om.MFnDependencyNode(shading_groups[index]).name()
        file_node, unknown_graph = _file_color(name)
        unsupported |= unknown_graph
        if file_node:
            files[index] = file_node
    paths = {
        node: cmds.getAttr(node + ".fileTextureName") or ""
        for node in dict.fromkeys(files.values())
    }
    missing = [value or "(empty file path)" for node, value in paths.items()
               if not _texture_exists(node, value)]
    details = dict(textures=paths.values(), uv_set=uv_set)
    if missing:
        return _result("missing_texture", "Missing texture file: " + ", ".join(missing),
                       **details), shape, {}
    if unsupported:
        return _result("unsupported", "An assigned base color uses a shader network "
                       "that this viewport preview cannot reproduce.", **details), shape, {}
    if not files:
        return _result("no_texture", "UVs are present, but no base-color file is assigned.",
                       **details), shape, {}

    faces = defaultdict(list)
    for face, index in enumerate(face_groups):
        if index in files:
            faces[files[index]].append(face)
    if not any(uv_counts[face] for group in faces.values() for face in group):
        return _result("no_uvs", "The faces with a base-color file have no assigned UVs.",
                       **details), shape, {}
    return _result("ready", "Assigned base-color files are available.", **details), shape, faces


def inspect_texture(mesh):
    """Return file/UV status without editing the scene."""
    try:
        return _inspect(mesh)[0]
    except (ValueError, RuntimeError) as error:
        return _result("error", str(error))


def _face_ranges(shape, faces):
    start = end = faces[0]
    for face in faces[1:]:
        if face == end + 1:
            end = face
        else:
            yield f"{shape}.f[{start}:{end}]"
            start = end = face
    yield f"{shape}.f[{start}:{end}]"


def _link_preview_uvs(file_node, source_shape, preview_shape):
    links = cmds.uvLink(query=True, texture=file_node) or []
    for plug in links:
        node = plug.split(".", 1)[0]
        if source_shape in (cmds.ls(node, long=True) or []):
            suffix = plug[len(node):]
            preview_plug = preview_shape + suffix
            if cmds.objExists(preview_plug):
                cmds.uvLink(make=True, texture=file_node, uvSet=preview_plug)


def _show_preview(*, frame_mesh=True):
    if cmds.about(batch=True):
        return False
    try:
        focused = cmds.getPanel(withFocus=True)
        visible = set(cmds.getPanel(visiblePanels=True) or [])
        panels = [panel for panel in cmds.getPanel(type="modelPanel") or [] if panel in visible]
        panel = focused if focused in panels else next(iter(panels), None)
        if not panel:
            return False
        cmds.modelEditor(panel, edit=True, displayAppearance="smoothShaded",
                         displayTextures=True, useDefaultMaterial=False)
        if frame_mesh:
            cmds.viewFit(cmds.modelPanel(panel, query=True, camera=True))
    except (RuntimeError, ValueError):
        return False
    return True


def show_result_textures(mesh):
    """Enable textured shading on the existing view for a painted, accepted copy."""
    return inspect_texture(mesh)["status"] == "ready" and _show_preview(frame_mesh=False)


def preview_texture(mesh):
    """Show a file-to-Lambert preview copy. One Undo removes it and reveals the source."""
    try:
        result, shape, faces = _inspect(mesh)
    except (ValueError, RuntimeError) as error:
        return _result("error", str(error))
    if result["status"] != "ready":
        return result

    visibility = shape + ".visibility"
    existing = cmds.listConnections(shape + ".message", source=False, destination=True,
                                    plugs=True) or []
    preview_plug = next((plug for plug in existing if plug.endswith("." + _PREVIEW_SOURCE)),
                        None)
    if preview_plug:
        preview = cmds.ls(preview_plug.split(".", 1)[0], long=True)[0]
        if cmds.ls(selection=True, long=True) != [preview]:
            cmds.select(preview, replace=True)
        return dict(result, status="preview_created", preview=preview,
                    message="Selected the existing texture preview.")

    source_transform = shape.rsplit("|", 1)[0]
    children = cmds.listRelatives(source_transform, children=True, fullPath=True) or []
    # Skinned transforms typically retain one or more intermediate mesh shapes.
    # Additional visible shapes or child transforms would also be duplicated.
    if shape not in children or any(
        child != shape and (cmds.nodeType(child) != "mesh" or not cmds.getAttr(child + ".intermediateObject"))
        for child in children
    ):
        return dict(result, status="unsupported",
                    message="Texture preview needs a transform with a single mesh shape.")
    if not cmds.getAttr(visibility, settable=True):
        return dict(result, status="unsupported", message="Unlock mesh visibility to preview the texture.")
    if not cmds.undoInfo(query=True, state=True):
        return dict(result, status="unsupported", message="Enable Maya Undo to create a texture preview.")

    label = source_transform.rsplit("|", 1)[-1].rsplit(":", 1)[-1] + "_TexturePreview"
    created = []
    cmds.undoInfo(openChunk=True, chunkName="Aminate texture preview")
    try:
        preview = cmds.duplicate(source_transform, name=label, returnRootsOnly=True)[0]
        preview = cmds.ls(preview, long=True)[0]
        created.append(preview)
        preview_shape, preview_path = _shape_and_path(preview)
        preview_mesh = om.MFnMesh(preview_path)
        cmds.setAttr(preview + ".visibility", lock=False)
        cmds.setAttr(preview + ".visibility", True)
        cmds.setAttr(preview_shape + ".visibility", True)
        cmds.setAttr(preview_shape + ".displayColors", False)
        cmds.addAttr(preview, longName=_PREVIEW_SOURCE, attributeType="message")
        cmds.connectAttr(shape + ".message", preview + "." + _PREVIEW_SOURCE)
        for file_node, assigned_faces in faces.items():
            shader = cmds.shadingNode("lambert", asShader=True, name="AminateTexturePreview")
            created.append(shader)
            shading_group = cmds.sets(renderable=True, noSurfaceShader=True, empty=True,
                                      name=shader + "SG")
            created.append(shading_group)
            cmds.connectAttr(shader + ".outColor", shading_group + ".surfaceShader")
            cmds.connectAttr(file_node + ".outColor", shader + ".color")
            if len(assigned_faces) == preview_mesh.numPolygons:
                cmds.sets(preview_shape, edit=True, forceElement=shading_group)
            else:
                cmds.sets(list(_face_ranges(preview_shape, assigned_faces)), edit=True,
                          forceElement=shading_group)
            _link_preview_uvs(file_node, shape, preview_shape)
        cmds.select(preview, replace=True)
        shown = _show_preview()
        cmds.setAttr(visibility, False)
    except (ValueError, RuntimeError) as error:
        remaining = [node for node in created if cmds.objExists(node)]
        if remaining:
            cmds.delete(remaining)
        return dict(result, status="error", message=f"Could not create texture preview: {error}")
    finally:
        cmds.undoInfo(closeChunk=True)
    message = ("Texture preview selected. Undo to remove it and restore the original mesh."
               if shown else "Texture preview created. Enable textured shading in a Maya viewport to see it.")
    return dict(result, status="preview_created", preview=preview, message=message)
