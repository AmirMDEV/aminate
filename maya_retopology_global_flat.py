"""Prepare an independent UV atlas while retaining constant Maya surface shaders."""

from math import isfinite


class FlatColourRejected(ValueError):
    """The rebuilt faces cannot independently verify the original flat materials and atlas."""


_COLOUR_PLUGS = {
    "lambert": "color", "blinn": "color", "phong": "color", "phongE": "color",
    "standardSurface": "baseColor", "surfaceShader": "outColor",
}


def _flat_shader(cmds, group):
    for plug in ("displacementShader", "volumeShader", "aiSurfaceShader", "aiDisplacementShader", "aiVolumeShader"):
        if (cmds.attributeQuery(plug, node=group, exists=True)
                and cmds.connectionInfo(f"{group}.{plug}", isDestination=True)):
            return None
    source = cmds.connectionInfo(f"{group}.surfaceShader", sourceFromDestination=True) or ""
    shader, _, output = source.partition(".")
    if not shader or output not in {"outColor", "oc"}:
        return None
    shader_type = cmds.nodeType(shader)
    colour_plug = _COLOUR_PLUGS.get(shader_type)
    if not colour_plug or cmds.listConnections(shader, source=True, destination=False, plugs=True):
        return None
    colour = tuple(cmds.getAttr(f"{shader}.{colour_plug}")[0])
    weight = cmds.getAttr(f"{shader}.base") if shader_type == "standardSurface" else None
    if len(colour) != 3 or not all(map(isfinite, colour)) or weight is not None and not isfinite(weight):
        return None
    return dict(shader=shader, shader_type=shader_type, colour_plug=colour_plug, colour_rgb=colour, base_weight=weight)


def _material_owners(mapping, labels):
    from maya_retopology_global_transfer import _blend, _INTERIOR

    if len(set(labels)) == 1:
        return [0] * len(mapping.target.layout.polygons)
    result = [None] * len(mapping.target.layout.polygons)
    for index, face in enumerate(mapping.target.layout.owners):
        if index % 128 == 0 and mapping.checkpoint:
            mapping.checkpoint("Tracing original flat material regions…")
        for weights in _INTERIOR:
            point = _blend(mapping.target.triangle_points[index], weights)
            triangle, _, _ = mapping.source_hit(face, point)
            original_face = mapping.source.layout.owners[triangle]
            if result[face] is not None and labels[original_face] != labels[result[face]]:
                raise FlatColourRejected("A rebuilt face crosses an original material border.")
            result[face] = original_face
    return result


def _atlas_readback(result, layout, name, checkpoint):
    from maya_retopology_global_transfer import GlobalTransferRejected, _UV, _uv_orientation
    from maya_retopology_quad_recovery import native_self_contact

    result.syncObject()
    if type(layout).read(result, checkpoint) != layout:
        raise FlatColourRejected("Adding a UV atlas changed the rebuilt native triangles.")
    try:
        atlas = _UV(result, layout, name)
    except GlobalTransferRejected as error:
        raise FlatColourRejected(str(error)) from error
    if any(not row for row in atlas.faces) or any(not 0. <= value <= 1. for uv in atlas.coordinates for value in uv):
        raise FlatColourRejected("The UV atlas has unmapped corners or coordinates outside the first tile.")
    if any(not _uv_orientation(atlas, i) for i in range(len(atlas.triangles))):
        raise FlatColourRejected("The UV atlas has a collapsed native UV triangle.")
    contact = native_self_contact([(*uv, 0.) for uv in atlas.coordinates], atlas.triangles, checkpoint=checkpoint)
    if contact['status'] != 'clear':
        raise FlatColourRejected(f"The UV atlas could not verify distinct triangle interiors. {contact['reason']}")
    return dict(uv_shells=len(set(atlas.charts)), uv_coordinates=len(atlas.coordinates),
                native_triangles_checked=len(atlas.triangles), overlapping_uv_triangles=0)


def _make_atlas(result, layout, checkpoint):
    from maya import cmds
    from maya_retopology_global_bake import _polygon_atlas

    used = set(result.getUVSetNames())
    name, suffix = "AminateRebake", 1
    while name in used:
        name = f"AminateRebake{suffix}"
        suffix += 1
    method, native_issue = "native_auto_projection_and_intersection_layout", None
    if checkpoint:
        checkpoint("Unwrapping an independent UV atlas for the flat materials…")
    faces = result.fullPathName() + ".f[*]"
    try:
        cmds.polyAutoProjection(faces, createNewMap=True, uvSetName=name, planes=12,
                                layout=0, scaleMode=0, optimize=0, skipIntersect=False, constructionHistory=False)
        cmds.polyLayoutUV(faces, uvSetName=name, separate=2, layout=2, layoutMethod=0,
                          rotateForBestFit=1, scale=1, percentageSpace=.25, constructionHistory=False)
    except RuntimeError as error:
        native_issue = str(error)
    if native_issue is None:
        try:
            report = _atlas_readback(result, layout, name, checkpoint)
        except FlatColourRejected as error:
            native_issue = str(error)
    if native_issue is not None:
        result.syncObject()
        if name not in result.getUVSetNames():
            result.createUVSet(name)
        u, v, ids = _polygon_atlas(layout.polygons, 2048, 4)
        result.clearUVs(name)
        result.setUVs(u, v, name)
        result.assignUVs([len(face) for face in layout.polygons], ids, name)
        report = _atlas_readback(result, layout, name, checkpoint)
        method = "isolated_polygon_charts"
        report['native_atlas_issue'] = native_issue
    result.setCurrentUVSetName(name)
    if result.currentUVSetName() != name:
        raise FlatColourRejected("Maya did not select the independent UV atlas.")
    return dict(report, uv_set=name, atlas_method=method)


def prepare_flat_colour(source, result, correspondence, *, checkpoint=None):
    """Preserve supported constant source shaders and return verified atlas details, or None for other graphs."""
    from maya import cmds
    from maya_guided_quadrangulation import _copy_face_materials
    from maya_retopology_global_transfer import _material_edges, _measure_paint, _seam_misses
    from maya_retopology_materials import face_materials

    if source.object() == result.object():
        raise FlatColourRejected("Flat material transfer requires a separate disposable rebuilt mesh.")
    if cmds.getAttr(source.fullPathName() + ".displayColors") and source.getColorSetNames():
        return None
    original = face_materials(source, checkpoint=checkpoint)
    groups = set(original)
    if not groups or None in groups:
        return None
    before = {group: _flat_shader(cmds, group) for group in sorted(groups)}
    if any(shader is None for shader in before.values()):
        return None
    owners = _material_owners(correspondence, original)
    report = _make_atlas(result, correspondence.target.layout, checkpoint)
    _copy_face_materials(source, result, owners)
    result.syncObject()
    assigned = face_materials(result, checkpoint=checkpoint)
    if assigned != [original[face] for face in owners] or set(assigned) != groups:
        raise FlatColourRejected("Maya did not preserve the original flat shading group assignments.")
    after = {group: _flat_shader(cmds, group) for group in sorted(set(assigned))}
    if after != before or face_materials(source, checkpoint=checkpoint) != original:
        raise FlatColourRejected("The original flat shader identities, colours or assignments changed.")
    samples = borders = 0
    if len(groups) > 1:
        _, missed, samples = _measure_paint(correspondence, (), {}, {}, original, assigned, None)
        original_edges = _material_edges(correspondence.source.layout.polygons, original)
        result_edges = _material_edges(correspondence.target.layout.polygons, assigned)
        missing_edges, extra_edges = _seam_misses(correspondence, original_edges, result_edges, original, assigned)
        if missed or missing_edges or extra_edges:
            raise FlatColourRejected("The rebuilt faces do not preserve the sampled flat material regions and borders.")
        borders = len(original_edges) + len(result_edges)
    return dict(report, status="verified", method="original_flat_shader_readback", shading_groups=after,
                verified_face_assignments=len(assigned), material_region_samples=samples,
                material_border_edges_checked=borders)
