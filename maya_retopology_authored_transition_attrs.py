"""Preserve face-corner attributes on sparse authored Maya transitions."""

from dataclasses import dataclass
from math import dist, fsum, isfinite


_COLOR_DISPLAY = ("displayColors", "displayColorChannel", "materialBlend",
                  "displayAlphaAsGreyScale", "displayColorAsGreyScale",
                  "displayRedColorChannel", "displayGreenColorChannel", "displayBlueColorChannel")
_CORNER_TOLERANCE = 2e-6
_WEIGHT_TOLERANCE = 2e-12


@dataclass(frozen=True)
class _ColorSet:
    clamped: bool
    representation: int
    palette: tuple
    indices: tuple


def _rows(counts, flat):
    start = 0
    for count in counts:
        yield tuple(flat[start:start + count])
        start += count


def _color_indices(mesh, name, rings):
    return tuple(tuple(mesh.getColorIndex(face, corner, name) for corner in range(len(ring)))
                 for face, ring in enumerate(rings))


def _read_color_sets(mesh, rings, *, check_instance):
    sets = {}
    for name in mesh.getColorSetNames():
        if check_instance and mesh.isColorSetPerInstance(name):
            raise ValueError(f"Per-instance vertex color set {name!r} has no shared corner mapping.")
        palette = tuple(tuple(channels) for channels in mesh.getColors(name)) if mesh.numColors(name) else ()
        if any(len(color) != 4 or not all(map(isfinite, color)) for color in palette):
            raise ValueError(f"Vertex color set {name!r} has invalid palette values.")
        indices = _color_indices(mesh, name, rings) if palette else ()
        if any(index < -1 or index >= len(palette) for ring in indices for index in ring):
            raise ValueError(f"Vertex color set {name!r} has invalid corner indices.")
        sets[name] = _ColorSet(mesh.isColorClamped(name), mesh.getColorRepresentation(name), palette, indices)
    return sets


def _transfer_colors(data, polygons, owners, weights):
    if not data.palette:
        return data
    colors, indices, samples = list(data.palette), [], {}
    for polygon, owner, rows in zip(polygons, owners, weights, strict=True):
        original = data.indices[owner]
        corners = []
        for vertex, row in zip(polygon, rows, strict=True):
            support = tuple((index, weight) for index, weight in zip(original, row, strict=True)
                            if weight > _WEIGHT_TOLERANCE)
            ids = {index for index, _ in support}
            if not ids or (-1 in ids and len(ids) > 1):
                raise ValueError("A transition corner mixes assigned and unassigned vertex colors.")
            if len(ids) == 1:
                corners.append(next(iter(ids)))
                continue
            total = fsum(weight for _, weight in support)
            sample = tuple(fsum(data.palette[index][channel] * weight for index, weight in support) / total
                           for channel in range(4))
            key = owner, vertex
            if key not in samples:
                samples[key] = len(colors)
                colors.append(sample)
            elif dist(colors[samples[key]], sample) > _WEIGHT_TOLERANCE:
                raise ValueError("An inserted vertex has inconsistent source color weights within an authored face.")
            corners.append(samples[key])
        indices.append(tuple(corners))
    return _ColorSet(data.clamped, data.representation, tuple(colors), tuple(indices))


def _write_colors(mesh, sets, *, create):
    from maya.api import OpenMaya as om

    for name, data in sets.items():
        if create and name not in mesh.getColorSetNames():
            if mesh.createColorSet(name, data.clamped, data.representation) != name:
                raise ValueError(f"Maya changed the name of vertex color set {name!r}.")
            mesh.syncObject()
        if name not in mesh.getColorSetNames():
            raise ValueError(f"The authored output lost vertex color set {name!r}.")
        if (mesh.isColorClamped(name) != data.clamped or
                mesh.getColorRepresentation(name) != data.representation):
            raise ValueError(f"The authored output changed the representation of vertex color set {name!r}.")
        previous_count = mesh.numColors(name)
        if previous_count > len(data.palette):
            mesh.clearColors(name)
        if not data.palette:
            continue
        mesh.setColors([om.MColor(color) for color in data.palette], name, data.representation)
        indices = tuple(index for ring in data.indices for index in ring)
        if -1 not in indices:
            mesh.assignColors(indices, name)
        else:
            # Keep genuinely empty corners empty. assignColors requires a valid
            # palette ID for every corner, so use named individual assignments.
            for face, ring in enumerate(data.indices):
                for corner, index in enumerate(ring):
                    if index >= 0:
                        mesh.assignColor(face, corner, index, name)
                    elif previous_count and mesh.getColorIndex(face, corner, name) != -1:
                        raise ValueError(f"The evaluated coverage of partial vertex color set {name!r} changed.")


def _read_normals(mesh, rings):
    from maya_retopology_sector_validation import read_locked_normals

    counts, flat, vectors, locked = read_locked_normals(mesh)
    if counts != tuple(map(len, rings)) or sum(counts) != len(flat):
        raise ValueError("Evaluated Maya normals do not match the authored polygon corners.")
    if locked and any(index < 0 or index >= len(vectors) for index in flat):
        raise ValueError("An authored locked normal uses an invalid source ID.")
    return tuple(_rows(counts, flat)), vectors, locked


def _normal_samples(data, polygons, owners, weights, basis=None):
    from maya.api import OpenMaya as om
    from maya_retopology_sector_validation import weighted_locked_normal

    indices, vectors, locked = data
    rows = {}
    if not locked:
        return rows
    for face, (polygon, owner, corners) in enumerate(zip(polygons, owners, weights, strict=True)):
        normal_ids = indices[owner]
        if locked.isdisjoint(normal_ids):
            continue
        for vertex, row in zip(polygon, corners, strict=True):
            if max(row) > 1. - _WEIGHT_TOLERANCE:
                index = normal_ids[row.index(max(row))]
                normal = vectors[index] if index in locked else None
            else:
                support = tuple(weight if weight > _WEIGHT_TOLERANCE else 0. for weight in row)
                normal = weighted_locked_normal(vectors, normal_ids, support, locked, allow_zero=True)
            if normal is None:
                continue
            if not all(map(isfinite, normal)):
                raise ValueError("A source locked corner normal has no finite direction.")
            if basis is not None and any(normal):
                normal = tuple(om.MVector(*normal).transformAsNormal(basis).normal())
            rows[face, vertex] = normal
    return rows


def _write_normals(mesh, polygons, samples):
    from maya.api import OpenMaya as om
    from maya_retopology_sector_validation import set_locked_normals

    previous, _, locked = _read_normals(mesh, polygons)
    existing = {(face, vertex): index for face, (polygon, ids) in enumerate(zip(polygons, previous, strict=True))
                for vertex, index in zip(polygon, ids, strict=True) if index in locked}
    if samples and samples.keys() == existing.keys():
        # The live template already owns these locks. Update vectors by Maya
        # normal ID without splitting or recomputing its edges on every pose.
        by_index = {}
        for key, normal in samples.items():
            index = existing[key]
            if dist(by_index.setdefault(index, normal), normal) > 1e-6:
                break
        else:
            values = mesh.getNormals()
            for index, normal in by_index.items():
                values[index] = om.MFloatVector(*normal)
            mesh.setNormals(values, om.MSpace.kObject)
            return
    stale = existing.keys() - samples.keys()
    if stale:
        faces, vertices = zip(*stale)
        mesh.unlockFaceVertexNormals(faces, vertices)
    if samples:
        set_locked_normals(mesh, ((face, vertex, normal) for (face, vertex), normal in samples.items()),
                           preserve_smoothing=True)


def _display_settings(mesh):
    from maya import cmds

    name = mesh.fullPathName()
    return {attr: cmds.getAttr(f"{name}.{attr}") for attr in _COLOR_DISPLAY
            if cmds.attributeQuery(attr, node=name, exists=True)}


def copy_authored_corner_attributes(source, result, plan, weights, checkpoint=None):
    """Initialize supported color sets and locked normals on a disposable DAG mesh."""
    from maya import cmds
    from maya_retopology_indexed_surface import _normal_basis

    if checkpoint:
        checkpoint("Transferring original vertex colors and locked corner normals…")
    sets = _read_color_sets(source, plan.source_faces, check_instance=True)
    colors = {name: _transfer_colors(data, plan.polygons, plan.owners, weights) for name, data in sets.items()}
    _write_colors(result, colors, create=True)
    if sets:
        current = source.currentColorSetName()
        if current:
            result.setCurrentColorSetName(current)
        for name, value in _display_settings(source).items():
            plug = f"{result.fullPathName()}.{name}"
            if isinstance(value, str):
                cmds.setAttr(plug, value, type="string")
            else:
                cmds.setAttr(plug, value)
    normal_data = _read_normals(source, plan.source_faces)
    if normal_data[2]:
        normals = _normal_samples(normal_data, plan.polygons, plan.owners, weights, _normal_basis(source, result))
        _write_normals(result, plan.polygons, normals)
    result.syncObject()


def verify_authored_corner_attributes(source, result, plan, weights, checkpoint=None):
    """Verify evaluated color values, assignments, and every requested normal lock."""
    from maya.api import OpenMaya as om
    from maya_retopology_indexed_surface import _normal_basis

    if checkpoint:
        checkpoint("Reading back original vertex colors and locked corner normals…")
    sets = _read_color_sets(source, plan.source_faces, check_instance=True)
    output = _read_color_sets(result, plan.polygons, check_instance=True)
    if (sets.keys() != output.keys() or
            (sets and (source.currentColorSetName() != result.currentColorSetName()
                       or _display_settings(source) != _display_settings(result)))):
        raise ValueError("The authored result changed vertex color set names, current set or display settings.")
    populated, empty = {}, []
    for name, data in sets.items():
        expected = _transfer_colors(data, plan.polygons, plan.owners, weights)
        actual = output[name]
        if (expected.clamped != actual.clamped or expected.representation != actual.representation
                or len(expected.palette) != len(actual.palette) or expected.indices != actual.indices):
            raise ValueError(f"The authored result changed vertex color assignment or metadata in {name!r}.")
        if not expected.palette:
            empty.append(name)
            continue
        if expected.representation == om.MFnMesh.kAlpha:
            channels = (3,)
        elif expected.representation == om.MFnMesh.kRGB:
            channels = (0, 1, 2)
        else:
            channels = (0, 1, 2, 3)
        maximum = 0.
        for wanted, seen in zip(expected.palette, actual.palette, strict=True):
            for channel in channels:
                error = abs(wanted[channel] - seen[channel])
                if error > _CORNER_TOLERANCE * max(1., abs(wanted[channel])):
                    raise ValueError(f"The authored result changed a vertex color value in {name!r}.")
                maximum = max(maximum, error)
        populated[name] = {"verified_assigned_corners": sum(index >= 0 for ring in actual.indices for index in ring),
                           "verified_unassigned_corners": sum(index < 0 for ring in actual.indices for index in ring),
                           "max_channel_error": maximum}

    source_normals = _read_normals(source, plan.source_faces)
    basis = _normal_basis(source, result) if source_normals[2] else None
    samples = _normal_samples(source_normals, plan.polygons, plan.owners, weights, basis)
    indices, vectors, locked = _read_normals(result, plan.polygons)
    observed = {(face, vertex): vectors[index]
                for face, (polygon, ids) in enumerate(zip(plan.polygons, indices, strict=True))
                for vertex, index in zip(polygon, ids, strict=True) if index in locked}
    if samples.keys() != observed.keys():
        raise ValueError("The authored result changed the planned face-corner normal locks.")
    if any(not all(map(isfinite, normal)) for normal in observed.values()):
        raise ValueError("The authored result has a nonfinite locked corner normal.")
    peak = max((dist(normal, observed[key]) for key, normal in samples.items()), default=0.)
    if not peak <= _CORNER_TOLERANCE:
        raise ValueError(f"The authored result changed a locked corner normal by {peak:g}.")
    return {"verified_empty_color_sets": empty, "verified_color_sets": populated,
            "source_locked_corners": sum(index in source_normals[2] for ring in source_normals[0] for index in ring),
            "verified_locked_normal_corners": len(observed), "max_locked_normal_chord_error": peak}


def capture_authored_corner_mapping(source, plan):
    """Store only ownership and edited corner charts needed by the indexed driver."""
    from maya_retopology_sector_validation import read_locked_normals

    colors = tuple(name for name in source.getColorSetNames() if source.numColors(name))
    normals = bool(read_locked_normals(source)[-1])
    if not colors and not normals:
        return None
    modified = set(plan.edited_faces)
    return {"version": 1, "owners": plan.owners,
            "edited": [(face, chart) for face, (owner, chart) in
                       enumerate(zip(plan.owners, plan.corner_charts, strict=True)) if owner in modified],
            "colors": colors, "normals": normals}


def apply_authored_corner_frame(mesh, source, mapping, source_polygons, charts):
    """Drive current corner attributes on the DG mesh in source object space."""
    from maya_retopology_indexed_surface import _polygon_coordinate_row

    if mapping["version"] != 1:
        raise ValueError("Unsupported indexed authored corner attributes version.")
    counts, flat = mesh.getVertices()
    polygons = tuple(_rows(counts, flat))
    edited = dict(mapping["edited"])
    owners = mapping["owners"]
    positions, weights = {}, []
    for face, (polygon, owner) in enumerate(zip(polygons, owners, strict=True)):
        ring = source_polygons[owner]
        if face not in edited:
            if polygon != ring:
                raise ValueError("A retained indexed output face changed its original corner order.")
            weights.append(tuple(tuple(float(i == j) for i in range(len(ring))) for j in range(len(ring))))
            continue
        indices = positions.setdefault(owner, {v: i for i, v in enumerate(ring)})
        rows = []
        for u, v in edited[face]:
            row = [0.] * len(ring)
            for vertex, weight in _polygon_coordinate_row(charts[owner], u, v):
                row[indices[vertex]] = weight
            rows.append(tuple(row))
        if len(rows) != len(polygon):
            raise ValueError("An indexed transition face lost its original authored corner chart.")
        weights.append(tuple(rows))
    if mapping["colors"]:
        colors = _read_color_sets(source, source_polygons, check_instance=False)
        if any(name not in colors for name in mapping["colors"]):
            raise ValueError("The source lost an indexed vertex color set.")
        output = {name: _transfer_colors(colors[name], polygons, owners, weights) for name in mapping["colors"]}
        _write_colors(mesh, output, create=False)
    if mapping["normals"]:
        normals = _normal_samples(_read_normals(source, source_polygons), polygons, owners, weights)
        _write_normals(mesh, polygons, normals)
