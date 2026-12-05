"""Verify paint preservation at the texture scale used by the mesh's materials."""

from collections import defaultdict
from dataclasses import dataclass, field
import math
from pathlib import Path
from time import monotonic

import maya.api.OpenMaya as om
from maya import cmds

from maya_retopology_materials import face_materials
from maya_retopology_uv_accuracy import measure_uv_accuracy, refine_uv_accuracy


_REFERENCE_BASIS = "normalized 2K UV reference (no mapped image)"
_MAX_UDIM_TILES = 256  # Limit file probes to used tiles. Never sweep asset folders.
_PROCEDURAL_TEXTURES = {
    "bulge", "checker", "cloth", "fractal", "grid", "mountain", "noise", "ramp",
    "brownian", "cloud", "crater", "granite", "leather", "marble", "rock",
    "snow", "solidFractal", "stucco", "volumeNoise", "wood",
}
_PLACEMENT_VALUES = {
    "repeatU": 1., "repeatV": 1., "coverageU": 1., "coverageV": 1.,
    "rotateFrame": 0., "rotateUV": 0., "translateFrameU": 0., "translateFrameV": 0.,
    "offsetU": 0., "offsetV": 0., "noiseU": 0., "noiseV": 0.,
    "mirrorU": False, "mirrorV": False, "stagger": False, "wrapU": True, "wrapV": True,
}
_PLACEMENT_INPUTS = set(_PLACEMENT_VALUES) | {
    "repeatUV", "coverage", "translateFrame", "offset", "noiseUV", "doTransform",
}
_UV_INPUTS = {
    "uvCoord": "outUv", "vertexUvOne": "outVertexUvOne",
    "vertexUvTwo": "outVertexUvTwo", "vertexUvThree": "outVertexUvThree",
    "vertexCameraOne": "outVertexCameraOne",
}


class _UnknownTextureScale(ValueError):
    pass


@dataclass
class TextureDimensions:
    """Capture one source mesh's linked image scale and validation constraints."""

    resolutions: dict = field(default_factory=dict)
    resolution_sources: dict = field(default_factory=dict)
    issues: dict = field(default_factory=dict)
    bindings: dict = field(default_factory=dict)
    images: dict = field(default_factory=dict)
    tiled_sets: set = field(default_factory=set)


@dataclass(frozen=True)
class _ImageMapping:
    uv_set: str
    frame_limits: tuple
    tiles: dict


def _active_textures(mesh):
    """Find textures reachable from shading engines actually assigned to faces."""
    # Force the mesh output to evaluate before Maya reads the per-face sets.
    mesh.syncObject()
    if not mesh.numPolygons:
        return {}, {}, ()
    assignments = face_materials(mesh)
    active = defaultdict(set)
    for group in set(assignments) - {None}:
        for node in cmds.listHistory(group, allConnections=True, pruneDagObjects=True) or ():
            kind = cmds.nodeType(node)
            if kind in _PROCEDURAL_TEXTURES:
                continue
            classifications = cmds.getClassification(kind) or ()
            if kind in {"file", "aiImage", "projection"} or any(
                    "texture/" in category for category in classifications):
                active[node].add(group)

    linked = defaultdict(set)
    names = mesh.getUVSetNames()
    for uv_set in names:
        for texture in mesh.getAssociatedUVSetTextures(uv_set):
            name = om.MFnDependencyNode(texture).name()
            if name in active:
                linked[name].add(uv_set)
    # With implicit mapping Maya reads the first UV set, regardless of the
    # currently active UV set in the UV Editor.
    bindings = {node: frozenset(linked[node] or names[:1]) for node in active}
    return bindings, active, assignments


def _incoming(node):
    connections = iter(cmds.listConnections(
        node, source=True, destination=False, plugs=True, connections=True) or ())
    return {target.split(".", 1)[1]: source for target, source in zip(connections, connections)}


def _uv_chooser_inputs(incoming):
    """Recognize only the standard mesh UV link connections."""
    origin = incoming.get("uvCoord", "")
    chooser, _, output = origin.rpartition(".")
    if output != "outUv" or cmds.nodeType(chooser) != "uvChooser":
        return {}
    return {attr: f"{chooser}.{output}" for attr, output in _UV_INPUTS.items()}


def _mapping_values(node):
    incoming = _incoming(node)
    uv_origin = incoming.get("uvCoord", "")
    placement, _, output = uv_origin.rpartition(".")
    allowed = _uv_chooser_inputs(incoming)
    if output == "outUV" and cmds.nodeType(placement) == "place2dTexture":
        if cmds.getAttr(f"{placement}.fast"):
            raise _UnknownTextureScale("place2dTexture uses the fast mapping mode")
        allowed = {attr: f"{placement}.{attr}" for attr in _PLACEMENT_INPUTS | set(_UV_INPUTS)}
        allowed.update(uvCoord=uv_origin, uvFilterSize=f"{placement}.outUvFilterSize")
        inputs = _incoming(placement)
        chooser_inputs = _uv_chooser_inputs(inputs)
        if any(chooser_inputs.get(attr) != origin for attr, origin in inputs.items()):
            raise _UnknownTextureScale("place2dTexture has nonstandard or animated inputs")
    else:
        placement = None

    relevant = _PLACEMENT_INPUTS | set(_UV_INPUTS) | {
        "uCoord", "vCoord", "uvFilterSize", "uvFilterSizeX", "uvFilterSizeY",
        "fileTextureName", "fileTextureNamePattern", "uvTilingMode", "useFrameExtension",
        "disableFileLoad",
    }
    for attr, origin in incoming.items():
        if attr.split("[", 1)[0] in relevant and allowed.get(attr) != origin:
            raise _UnknownTextureScale(f"{attr} has a nonstandard or animated input")
    if "doTransform" not in incoming and not cmds.getAttr(f"{node}.doTransform"):
        raise _UnknownTextureScale("the file node overrides texture transformations")

    values = {attr: cmds.getAttr(f"{node}.{attr}") for attr in _PLACEMENT_VALUES}
    for attr, value in values.items():
        if placement and cmds.getAttr(f"{placement}.{attr}") != value:
            raise _UnknownTextureScale(f"file and place2dTexture disagree on {attr}")
        if attr.startswith(("repeat", "coverage")):
            if not math.isfinite(value) or value <= 0:
                raise _UnknownTextureScale(f"{attr} must be finite and positive")
        elif not attr.startswith("wrap") and value != _PLACEMENT_VALUES[attr]:
            raise _UnknownTextureScale(f"{attr} makes the texture mapping unsupported")
    return values


def _metadata_size(path):
    # QImageReader reports header dimensions without decoding large textures.
    try:
        from PySide6.QtGui import QImageReader
    except ImportError:
        from PySide2.QtGui import QImageReader
    reader = QImageReader(str(path))
    if reader.canRead() and reader.imageCount() in (0, 1):
        size = reader.size()
        if size.width() > 0 and size.height() > 0:
            return size.width(), size.height()
    return None


def _image_size(path, node=None):
    if not path.is_file() or path.stat().st_size == 0:
        raise _UnknownTextureScale(f"image {path.name} is missing or empty")
    metadata = _metadata_size(path)
    if node:
        maya_size = tuple(float(cmds.getAttr(f"{node}.outSize{axis}")) for axis in "XY")
        if all(math.isfinite(value) and value >= 1 and value.is_integer() for value in maya_size):
            maya_size = tuple(int(value) for value in maya_size)
            if maya_size != (1, 1) or metadata == (1, 1):
                if metadata and metadata != maya_size:
                    raise _UnknownTextureScale(f"Maya and image metadata disagree on {path.name}")
                return maya_size
    if metadata:
        return metadata
    raise _UnknownTextureScale(f"cannot read the resolution of {path.name}")


def _resolve_image(raw):
    if raw:
        path, exists = om.MFileObject.getResolvedFullNameAndExistsStatus(raw, om.MFileObject.kInputFile)
        if exists and Path(path).is_absolute():
            return Path(path)
    return None


def _bundled_image(project, raw):
    """Resolve the authored relative path inside the scene's own project."""
    relative = Path(raw)
    if relative.anchor or ".." in relative.parts or not relative.name:
        return None
    candidate = (project / relative).resolve()
    if candidate.is_relative_to(project) and candidate.is_file():
        return candidate
    return None


def _set_image_link(node, raw, color_space):
    cmds.setAttr(node + ".fileTextureName", raw, type="string")
    # Changing a filename may reapply Maya's input color-space rules.
    if cmds.getAttr(node + ".colorSpace") != color_space:
        cmds.setAttr(node + ".colorSpace", color_space, type="string")


def repair_portable_texture_links(mesh, rollback, checkpoint):
    scene = cmds.file(query=True, sceneName=True)
    if not scene:
        return {}
    project = next((folder for folder in Path(scene).resolve().parents
                    if (folder / "workspace.mel").is_file()), None)
    if project is None:
        return {}
    bindings, _, _ = _active_textures(mesh)
    repaired = {}
    for node in bindings:
        if cmds.nodeType(node) != "file" or cmds.referenceQuery(node, isNodeReferenced=True):
            continue
        plug = node + ".fileTextureName"
        raw = cmds.getAttr(plug)
        if not raw or not cmds.getAttr(plug, settable=True) or _resolve_image(raw):
            continue
        if cmds.getAttr(node + ".uvTilingMode") or cmds.getAttr(node + ".useFrameExtension"):
            continue
        image = _bundled_image(project, raw)
        if image is None:
            continue
        checkpoint("Reconnecting bundled paint: " + image.name)
        color_space = cmds.getAttr(node + ".colorSpace")
        rollback.callback(_set_image_link, node, raw, color_space)
        _set_image_link(node, image.as_posix(), color_space)
        if _resolve_image(cmds.getAttr(plug)) != image:
            raise ValueError(f"Maya could not reconnect {node} to {image.name}.")
        repaired[node] = image.name
    return repaired


def _face_ranges(mesh, name, groups, assignments, checkpoint):
    """Yield axis-aligned extents of face-corner UVs in the image's material regions."""
    try:
        us, vs = mesh.getUVs(name)
        counts, uv_ids = mesh.getAssignedUVs(name)
        face_counts, _ = mesh.getVertices()
    except (RuntimeError, TypeError, ValueError) as exc:
        raise _UnknownTextureScale(f"could not read mapped face UVs for {name}") from exc
    if len(counts) != len(face_counts) or len(counts) != len(assignments):
        raise _UnknownTextureScale("material assignments and face UVs do not match")
    offset = 0
    for face, count in enumerate(counts):
        if face % 256 == 0 and checkpoint:
            checkpoint("Checking mapped UV face regions")
        face_ids = uv_ids[offset:offset + count]
        offset += count
        if assignments[face] in groups:
            if (count != face_counts[face] or not face_ids
                    or any(index < 0 or index >= len(us) for index in face_ids)):
                raise _UnknownTextureScale("a mapped face has incomplete UV assignments")
            axes = tuple(tuple(axis[index] for index in face_ids) for axis in (us, vs))
            if not all(math.isfinite(value) for axis in axes for value in axis):
                raise _UnknownTextureScale("a mapped face has nonfinite UV coordinates")
            yield tuple((min(axis), max(axis)) for axis in axes)


def _tiles_in_ranges(ranges):
    tiles = set()
    for bounds in ranges:
        # Reaching a tile edge does not occupy the adjacent tile's interior.
        (u0, u1), (v0, v1) = [(math.floor(lo), max(math.floor(lo), math.ceil(hi) - 1))
                            for lo, hi in bounds]
        if u0 < 0 or u1 >= 10 or v0 < 0 or 1001 + u1 + 10 * v1 > 9999:
            raise _UnknownTextureScale("UVs fall outside the supported four-digit UDIM range")
        if (u1 - u0 + 1) * (v1 - v0 + 1) > _MAX_UDIM_TILES:
            raise _UnknownTextureScale("one mapped face spans too many UDIM tiles")
        tiles.update(1001 + u + 10 * v for u in range(u0, u1 + 1) for v in range(v0, v1 + 1))
        if len(tiles) > _MAX_UDIM_TILES:
            raise _UnknownTextureScale("the mapped texture exceeds the UDIM verification limit")
    if not tiles:
        raise _UnknownTextureScale("no mapped UV faces identify the required UDIM tiles")
    return tiles


def _udim_sizes(node, primary, tiles):
    pattern = cmds.getAttr(f"{node}.computedFileTextureNamePattern")
    if not pattern:
        pattern = cmds.getAttr(f"{node}.fileTextureNamePattern")
    if not pattern or pattern.count("<UDIM>") != 1 or "<UDIM>" not in Path(pattern).name:
        raise _UnknownTextureScale("Maya did not report a resolvable UDIM filename pattern")
    sizes = {}
    folder = primary.parent if primary else None
    for number in sorted(tiles):
        filename = pattern.replace("<UDIM>", str(number))
        path = folder / Path(filename).name if folder else _resolve_image(filename)
        if not path:
            raise _UnknownTextureScale(f"required UDIM tile {number} is missing")
        folder = path.parent
        sizes[number] = _image_size(path, node if path == primary else None)
    return sizes


def _check_frame(ranges, limits):
    for bounds in ranges:
        if any(limit is not None and (low < 0. or high > limit)
               for (low, high), limit in zip(bounds, limits)):
            raise _UnknownTextureScale("mapped UVs cross or leave the supported texture frame")


def _file_mapping(mesh, node, name, groups, assignments):
    if cmds.getAttr(f"{node}.useFrameExtension") or cmds.getAttr(f"{node}.disableFileLoad"):
        raise _UnknownTextureScale("image loading is disabled or uses an image sequence")
    values = _mapping_values(node)
    repeats = tuple(values[f"repeat{axis}"] for axis in "UV")
    coverages = tuple(values[f"coverage{axis}"] for axis in "UV")
    wraps = tuple(values[f"wrap{axis}"] for axis in "UV")
    primary = _resolve_image(cmds.getAttr(f"{node}.fileTextureName"))
    mode = cmds.getAttr(f"{node}.uvTilingMode")
    ranges = _face_ranges(mesh, name, groups, assignments, None)
    if mode:
        if mode != 3 or repeats != (1., 1.) or coverages != (1., 1.) or wraps != (True, True):
            raise _UnknownTextureScale("only untransformed Mari UDIM placement is supported")
        sizes = _udim_sizes(node, primary, _tiles_in_ranges(ranges))
        dimensions = tuple(max(axis) for axis in zip(*sizes.values()))
        return dimensions, _ImageMapping(name, (None, None), sizes)

    if not primary:
        filename = cmds.getAttr(f"{node}.fileTextureName") or "(empty filename)"
        raise _UnknownTextureScale(f"linked image file is missing: {filename}")
    limits = tuple(coverage if coverage != 1. or not wrap else None
                   for coverage, wrap in zip(coverages, wraps))
    if any(limit is not None for limit in limits):
        _check_frame(ranges, limits)
    dimensions = tuple(pixels * repeat / coverage for pixels, repeat, coverage in zip(
        _image_size(primary, node), repeats, coverages))
    if not all(math.isfinite(size) and size > 0 for size in dimensions):
        raise _UnknownTextureScale("effective texture scale is outside the numeric range")
    return dimensions, _ImageMapping(name, limits, {})


def texture_dimensions(source, *, checkpoint=None):
    """Use a conservative per-axis texel bound for all active images of each UV set."""
    data = TextureDimensions()
    source.syncObject()
    names = source.getUVSetNames()
    data.resolution_sources.update(dict.fromkeys(names, _REFERENCE_BASIS))
    try:
        data.bindings, active, assignments = _active_textures(source)
    except (RuntimeError, ValueError, TypeError, IndexError) as exc:
        data.issues.update(dict.fromkeys(names, f"Could not identify mapped textures: {exc}"))
        return data
    for node, linked_sets in data.bindings.items():
        if checkpoint:
            checkpoint("Reading texture scale for " + node)
        try:
            if cmds.nodeType(node) != "file" or len(linked_sets) != 1:
                raise _UnknownTextureScale("texture type or UV set binding is unsupported")
            name, = linked_sets
            dimensions, mapping = _file_mapping(source, node, name, active[node], assignments)
        except (RuntimeError, ValueError, TypeError, IndexError, ImportError, OSError) as exc:
            for name in linked_sets:
                data.issues[name] = f"{node}: {exc}"
            continue
        data.images[node] = mapping
        previous = data.resolutions.get(name, (0., 0.))
        data.resolutions[name] = tuple(max(a, b) for a, b in zip(previous, dimensions))
        if mapping.tiles:
            data.tiled_sets.add(name)
    for name in data.resolutions:
        data.resolution_sources[name] = ("finest mapped image sampling per axis, including used UDIM tiles"
                                         if name in data.tiled_sets else "finest mapped image sampling per axis")
    for name in data.issues:
        data.resolutions.pop(name, None)
        data.resolution_sources[name] = "mapped image scale unverified"
    return data


def _result_issues(result, data, checkpoint):
    try:
        bindings, active, assignments = _active_textures(result)
    except (RuntimeError, ValueError, TypeError, IndexError) as exc:
        return dict.fromkeys(result.getUVSetNames(), f"Could not verify result texture UV links: {exc}")
    errors = {}
    for node in data.bindings.keys() | bindings.keys():
        before = data.bindings.get(node, frozenset())
        after = bindings.get(node, frozenset())
        if before != after:
            errors.update(dict.fromkeys(before | after, f"{node}: result changed the texture UV binding"))
            continue
        mapping = data.images[node]
        if not mapping.tiles and all(limit is None for limit in mapping.frame_limits):
            continue
        try:
            ranges = _face_ranges(result, mapping.uv_set, active[node], assignments, checkpoint)
            if mapping.tiles:
                unverified = _tiles_in_ranges(ranges) - mapping.tiles.keys()
                if unverified:
                    raise _UnknownTextureScale(f"result uses new UDIM tile(s) {sorted(unverified)}")
            else:
                _check_frame(ranges, mapping.frame_limits)
        except _UnknownTextureScale as exc:
            errors[mapping.uv_set] = f"{node}: {exc}"
    return errors


def _native_triangle_corners(mesh, points, checkpoint):
    """Map each unique oriented Maya triangle to its face and ordered corner indices."""
    face_counts, face_vertices = mesh.getVertices()
    triangle_counts, triangle_vertices = mesh.getTriangles()
    if (not face_counts or len(face_counts) != mesh.numPolygons
            or len(triangle_counts) != len(face_counts) or sum(face_counts) != len(face_vertices)
            or 3 * sum(triangle_counts) != len(triangle_vertices)):
        return None
    faces = {}
    unordered = set()
    face_offset = triangle_offset = 0
    for face, (size, count) in enumerate(zip(face_counts, triangle_counts)):
        if checkpoint and face % 256 == 0:
            checkpoint("Checking exact native triangle coverage…")
        if size < 3 or count != size - 2:
            return None
        polygon = face_vertices[face_offset:face_offset + size]
        face_offset += size
        corners = {vertex: corner for corner, vertex in enumerate(polygon)}
        if len(corners) != size:
            return None
        for _ in range(count):
            vertices = tuple(triangle_vertices[triangle_offset:triangle_offset + 3])
            triangle_offset += 3
            key = tuple(sorted(vertices))
            if (key in unordered or len(set(vertices)) != 3
                    or any(v not in corners or not 0 <= v < len(points) for v in vertices)):
                return None
            unordered.add(key)
            a, b, c = (points[vertex] for vertex in vertices)
            area = ((b - a) ^ (c - a)).length()
            if not math.isfinite(area) or area == 0.:
                return None
            first = vertices.index(key[0])
            oriented = vertices[first:] + vertices[:first]
            faces[oriented] = (face, tuple(corners[vertex] for vertex in oriented))
    return faces, face_counts


def _native_uv_layout(mesh, name, face_counts):
    u, v = mesh.getUVs(name)
    counts, assignments = mesh.getAssignedUVs(name)
    if (len(u) != len(v) or len(counts) != len(face_counts) or sum(counts) != len(assignments)
            or any(not math.isfinite(value) for axis in (u, v) for value in axis)
            or any(not 0 <= uv < len(u) for uv in assignments)):
        return None
    if not u and not assignments and not any(counts):
        return [], []
    if list(counts) != list(face_counts):
        return None
    faces = []
    offset = 0
    for count in counts:
        faces.append(assignments[offset:offset + count])
        offset += count
    return list(zip(u, v)), faces


def _exact_uv_corners(before, after, triangles, checkpoint):
    source_coords, source_faces = before
    candidate_coords, candidate_faces = after
    forward, reverse = {}, {}
    for index, ((source_face, source_corners), (candidate_face, candidate_corners)) in enumerate(triangles):
        if checkpoint and index % 256 == 0:
            checkpoint("Checking exact face-corner UV assignments and cuts…")
        source_ids = tuple(source_faces[source_face][corner] for corner in source_corners)
        candidate_ids = tuple(candidate_faces[candidate_face][corner] for corner in candidate_corners)
        for source_id, candidate_id in zip(source_ids, candidate_ids):
            if (source_coords[source_id] != candidate_coords[candidate_id]
                    or forward.setdefault(source_id, candidate_id) != candidate_id
                    or reverse.setdefault(candidate_id, source_id) != source_id):
                return False
        (x, y), (bx, by), (cx, cy) = (source_coords[uv] for uv in source_ids)
        area = (bx - x) * (cy - y) - (by - y) * (cx - x)
        if not math.isfinite(area) or area == 0.:
            return False
    return True


def exact_native_paint(source, candidate, dimensions, checkpoint):
    """Certify matching paint by stable native triangle IDs, or return None."""
    start = monotonic()
    method = "exact_native_triangles"
    if checkpoint:
        checkpoint("Checking matching vertices and native paint coverage…")
    points = source.getPoints(om.MSpace.kWorld)
    candidate_points = candidate.getPoints(om.MSpace.kWorld)
    if (not len(points) or len(points) != len(candidate_points)
            or any(tuple(a) != tuple(b) or not all(math.isfinite(a[axis]) for axis in range(3))
                   for a, b in zip(points, candidate_points))):
        return None
    before = _native_triangle_corners(source, points, checkpoint)
    after = _native_triangle_corners(candidate, candidate_points, checkpoint)
    if before is None or after is None or before[0].keys() != after[0].keys():
        return None
    source_triangles, source_faces = before
    candidate_triangles, candidate_faces = after
    triangles = [(corners, candidate_triangles[triangle]) for triangle, corners in source_triangles.items()]
    source_materials = face_materials(source, checkpoint=checkpoint)
    candidate_materials = face_materials(candidate, checkpoint=checkpoint)
    if (len(source_materials) != len(source_faces) or len(candidate_materials) != len(candidate_faces)
            or any(source_materials[a] != candidate_materials[b] for (a, _), (b, _) in triangles)):
        return None
    names = set(source.getUVSetNames())
    if names != set(candidate.getUVSetNames()):
        return None
    material = {"status": "ok", "reason": "Every matching native triangle retains its shading group.",
                "method": method, "triangle_count": len(triangles), "samples": 0,
                "seconds": round(monotonic() - start, 6)}
    if not names and dimensions is None:
        return material, None
    if (dimensions is None or dimensions.issues or dimensions.tiled_sets - names
            or dimensions.bindings.keys() != dimensions.images.keys()
            or _result_issues(candidate, dimensions, checkpoint)):
        return None
    accuracy = {"status": "ok", "reason": "", "threshold_texels": 1., "sets": {},
                "method": method, "triangle_count": len(triangles),
                "continuous_maximum_certified": True, "tiled_sets": sorted(dimensions.tiled_sets)}
    for name in sorted(names):
        if checkpoint:
            checkpoint("Checking exact UV values for " + name)
        before = _native_uv_layout(source, name, source_faces)
        after = _native_uv_layout(candidate, name, candidate_faces)
        if before is None or after is None or bool(before[0]) != bool(after[0]):
            return None
        try:
            width, height = (float(value) for value in dimensions.resolutions.get(name, (2048, 2048)))
        except (TypeError, ValueError):
            return None
        if not all(math.isfinite(value) and value > 0 for value in (width, height)):
            return None
        entry = {"status": "skipped_empty", "reason": "Named UV set is empty on both meshes.",
                 "method": method, "triangle_count": 0, "sample_count": 0, "max_texels": None,
                 "p95_texels": None, "dimensions": [width, height],
                 "resolution_basis": dimensions.resolution_sources.get(name, _REFERENCE_BASIS)}
        if before[0]:
            if not _exact_uv_corners(before, after, triangles, checkpoint):
                return None
            entry.update(status="ok", reason="Native triangle positions, UV values and cuts are identical.",
                         triangle_count=len(triangles), max_texels=0., p95_texels=0.,
                         texel_density_preserved=True)
        elif any(name in bindings for bindings in dimensions.bindings.values()):
            return None
        accuracy["sets"][name] = entry
    if all(entry["status"] == "skipped_empty" for entry in accuracy["sets"].values()):
        accuracy.update(status="no_uvs", reason="All named UV sets are empty on both meshes.")
    return material, accuracy


def _unmeasurable(issues, data):
    return {"status": "unmeasurable", "reason": "Mapped texture fidelity could not be verified.",
            "threshold_texels": 1., "sets": {
                name: {"status": "unmeasurable", "reason": reason,
                       "dimensions": data.resolutions.get(name),
                       "max_texels": None, "p95_texels": None, "sample_count": 0,
                       "resolution_basis": "mapped texture scale or binding unverified"}
                for name, reason in issues.items()}}


def check_candidate(source, result, dimensions, checkpoint):
    """Verify texture bindings before measuring or refining the disposable candidate."""
    issues = dimensions.issues or _result_issues(result, dimensions, checkpoint)
    if issues:
        return _unmeasurable(issues, dimensions)
    options = dict(resolutions=dimensions.resolutions, tiled_sets=dimensions.tiled_sets,
                   checkpoint=checkpoint)
    accuracy = measure_uv_accuracy(source, result, **options)
    statuses = {entry["status"] for entry in accuracy["sets"].values()}
    if "exceeds_threshold" in statuses and "layout_must_change" not in statuses:
        accuracy, repairs = refine_uv_accuracy(source, result, accuracy, **options)
        accuracy["repair"] = repairs
        if repairs:
            issues = _result_issues(result, dimensions, checkpoint)
            if issues:
                return _unmeasurable(issues, dimensions)
    for name, entry in accuracy["sets"].items():
        entry["resolution_basis"] = dimensions.resolution_sources.get(name, _REFERENCE_BASIS)
    return accuracy


def describe_error(accuracy):
    descriptions = []
    for name, entry in accuracy["sets"].items():
        if entry["status"] in {"ok", "skipped_empty"}:
            continue
        if entry["status"] != "exceeds_threshold":
            detail = entry["reason"]
            measured = entry.get("max_texels")
            if measured is not None and measured > accuracy["threshold_texels"]:
                detail += f" Maximum sampled paint drift {measured:.3f} texels (limit 1 texel)."
            descriptions.append(f"{name}: {detail}")
            continue
        width, height = entry["dimensions"]
        descriptions.append(f"{name}: sampled paint drift {entry['max_texels']:.3f} texels "
                            f"at {width:g} × {height:g} ({entry['resolution_basis']}); limit 1 texel")
    return ". ".join(descriptions) or accuracy["reason"]
