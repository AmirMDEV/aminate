"""Recover isolated triangles through protected native-triangle corridors."""

from collections import defaultdict, deque
from dataclasses import dataclass
from math import dist, isfinite
from time import monotonic

from aminate_bend_mesh import quad_is_distorted
from maya_retopology_disk_patch import _chart_points
from maya_retopology_patch_validation import (
    _area2, _mix, _overlap, _projection, _rim, _simple_rim, _tiles, _weights,
    certify_disk, patch_limits,
)
from maya_retopology_quad_recovery import (
    _compatible_corners, _edge, _edge_attributes, _face_materials, _native_faces,
    _polygon_edges, _sample_position,
)


_MAX_WALK_STATES = 6000
_MAX_CORRIDOR_FACES = 96
_MAX_PAIR_SAMPLES = 256
_MAX_ORPHANS = 16
_SEARCH_SECONDS = 65
_FIRST_HUB, _SECOND_HUB = -1, -2


@dataclass(frozen=True)
class _Merge:
    left: tuple
    right: tuple
    polygon: tuple


@dataclass(frozen=True)
class _Corridor:
    source_faces: tuple
    polygons: tuple
    triangles: tuple
    samples: dict


def _merge(first, second, shared):
    # Route on authored triangles even where a single merged quad would be poor.
    # Such merges must be resolved by a certified, boundary-preserving hexagon.
    darts = [(a, b) for tri in (first, second) for a, b in _polygon_edges(tri)
             if _edge(a, b) != shared]
    following = dict(darts)
    if len(following) != 4 or set(following) != set(following.values()):
        return ()
    ring = [darts[0][0]]
    for _ in range(3):
        ring.append(following[ring[-1]])
    if len(set(ring)) == 4 and following[ring[-1]] == ring[0]:
        return tuple(ring)
    return ()


def _route(start, targets, native, uses, linked, occupied, checkpoint, deadline):
    queue = deque([((start, 0), ())])
    seen = set()
    visits = 0
    while queue and visits < _MAX_WALK_STATES * 4:
        visits += 1
        if visits % 128 == 1:
            if monotonic() >= deadline:
                return ()
            if checkpoint:
                checkpoint("Tracing native quad corridors between isolated triangles…")
        current, path = queue.popleft()
        if current in seen:
            continue
        if len(seen) >= _MAX_WALK_STATES:
            return ()
        seen.add(current)
        f, t = current
        if f in targets:
            return path
        if len(path) >= _MAX_CORRIDOR_FACES - 1:
            continue
        visited_faces = {start, *(step.right[0] for step in path)}
        for a, b in _polygon_edges(native[f][t]):
            edge = _edge(a, b)
            for other, half in uses[edge]:
                if (other in visited_faces or other in occupied
                        or linked.get((f, other)) != edge):
                    continue
                if other not in targets and len(native[other]) != 2:
                    continue
                polygon = _merge(native[f][t], native[other][half], edge)
                if polygon:
                    following = (other, half if other in targets else 1 - half)
                    if following not in seen:
                        queue.append((following, (*path, _Merge(current, (other, half), polygon))))
    return ()


def _walk_rim(rim):
    following = dict(rim)
    ring = [next(iter(following))]
    while len(ring) < len(following):
        ring.append(following[ring[-1]])
    return ring


def _splits(quad):
    a, b, c, d = quad
    return ((a, b, c), (a, c, d)), ((a, b, d), (b, c, d))


def _quad_quality(np, quads):
    edges = np.roll(quads, -1, axis=-2) - quads
    previous = np.roll(edges, 1, axis=-2)
    lengths = np.sum(edges * edges, axis=-1)
    normals = np.cross(previous, edges)
    facing = np.sum(normals * np.sum(normals, axis=-2)[..., None, :], axis=-1)
    cosine = np.sum(previous * edges, axis=-1) ** 2 / np.maximum(
        lengths * np.roll(lengths, 1, axis=-1), 1e-40)
    weakest = np.max(cosine, axis=-1)
    shortest = np.min(lengths, axis=-1)
    return ((shortest > 1e-24) & (np.max(lengths, axis=-1) < 100 * shortest)
            & (np.min(facing, axis=-1) > 0.) & (weakest <= .883)), weakest


def _hub_options(np, ring, positions, samples):
    # Four quad template on six rim vertices. Each hub meets two rim vertices,
    # and the edge between the hubs is shared by both transition quads.
    count = len(samples)
    for shift in range(3):
        a, b, c, d, e, f = ring[shift:] + ring[:shift]
        first = (a, b, c, _FIRST_HUB)
        second = (d, e, f, _SECOND_HUB)
        bridges = ((c, d, _SECOND_HUB, _FIRST_HUB), (f, a, _FIRST_HUB, _SECOND_HUB))
        allowed = []
        for quad in (first, second):
            batch = np.concatenate((np.broadcast_to(positions[list(quad[:3])], (count, 3, 3)),
                                    samples[:, None, :]), axis=1)
            valid, weakness = _quad_quality(np, batch)
            allowed.append((np.flatnonzero(valid), weakness))
        (left, left_scores), (right, right_scores) = allowed
        if not len(left) or not len(right):
            continue
        pairs = []
        for i in left:
            p = np.broadcast_to(samples[i], (len(right), 3))
            q = samples[right]
            bridge_corners = {_FIRST_HUB: p, _SECOND_HUB: q}
            bridge_corners.update({v: np.broadcast_to(positions[v], (len(right), 3))
                                   for v in (a, c, d, f)})
            batch = np.stack([np.stack([bridge_corners[v] for v in quad], axis=1)
                              for quad in bridges], axis=1)
            valid, weakness = _quad_quality(np, batch)
            keep = np.flatnonzero(np.all(valid, axis=1))
            scores = np.maximum(np.max(weakness[keep], axis=1),
                                np.maximum(left_scores[i], right_scores[right[keep]]))
            pairs.extend((float(score), int(i), int(j)) for score, j in zip(scores, right[keep]))
        yield (first, second, *bridges), sorted(pairs)[:_MAX_PAIR_SAMPLES]


def _bbox(plane):
    return tuple(bound(axis) for axis in zip(*plane) for bound in (min, max))


def _triangle_score(tile, source, limits):
    plane, points, uv, area, densities = tile
    x0, x1, y0, y1 = _bbox(plane)
    covered = result = 0.
    for (u0, u1, v0, v1), (old, old_points, old_uv, _, old_densities) in source:
        if x1 < u0 or u1 < x0 or y1 < v0 or v1 < y0:
            continue
        polygon = _overlap(plane, old)
        if len(polygon) < 3:
            continue
        piece = sum(_area2(polygon[0], polygon[i], polygon[i + 1])
                    for i in range(1, len(polygon) - 1))
        if piece <= area * 1e-12:
            continue
        covered += piece
        for name, density in densities.items():
            ratio = density / old_densities[name]
            if ratio <= 0.:
                return None
            result = max(result, (max(ratio, 1. / ratio) ** .5 - 1.) / limits[1])
        if result > 1.:
            return None
        for point in polygon:
            weights, old_weights = _weights(point, plane), _weights(point, old)
            result = max(result, dist(_mix(weights, points), _mix(old_weights, old_points)) / limits[0])
            for name in uv:
                result = max(result, dist(_mix(weights, uv[name]), _mix(old_weights, old_uv[name])) / limits[2])
            if result > 1.:
                return None
    return result if abs(covered - area) <= area * 1e-7 else None


def _split_candidates(quads, points, chart, axes, source, limits):
    chosen = []
    for quad in quads:
        versions = []
        for split in _splits(quad):
            tiles = _tiles(points, split, axes, chart)
            if tiles is None:
                continue
            scores = [_triangle_score(tile, source, limits) for tile in tiles]
            if None not in scores:
                versions.append((max(scores), split))
        if not versions:
            return None
        chosen.append(min(versions))
    return max(score for score, _ in chosen), tuple(split for _, split in chosen)


def _replace_hexagon(np, positions, points, chart, native, left, right,
                     axes, limits, lattice, checkpoint, deadline):
    part_ids = (left.left, left.right, right.left, right.right)
    triangles = [native[f][t] for f, t in part_ids]
    rim = _rim(triangles)
    if rim is None or len(rim) != 6 or len({v for t in triangles for v in t}) != 6:
        return None
    ring = _walk_rim(rim)
    tiles = _tiles(points, triangles, axes, chart)
    if tiles is None:
        return None
    source = [(_bbox(tile[0]), tile) for tile in tiles]
    cloud = np.einsum("ij,tjk->tik", lattice, positions[np.asarray(triangles)]).reshape(-1, 3)
    best = None
    for quads, pairs in _hub_options(np, ring, positions, cloud):
        for index, (_, first, second) in enumerate(pairs):
            if index % 24 == 0:
                if monotonic() >= deadline:
                    return None
                if checkpoint:
                    checkpoint("Checking corridor quad shapes and continuous UV error…")
            samples = {}
            for marker, sample in ((_FIRST_HUB, first), (_SECOND_HUB, second)):
                group, row = divmod(sample, len(lattice))
                samples[marker] = (part_ids[group][0], tuple(zip(triangles[group], map(float, lattice[row]))))
            xyz = {v: points[v] for v in ring}
            xyz.update({_FIRST_HUB: tuple(cloud[first]), _SECOND_HUB: tuple(cloud[second])})
            uv = {name: {**coords, **{m: _sample_position(coords, s) for m, (_, s) in samples.items()}}
                  for name, coords in chart.items()}
            result = _split_candidates(quads, xyz, uv, axes, source, limits)
            if result is not None and (best is None or result[0] < best[0]):
                best = result[0], quads, result[1], samples
    return best


def _repair(np, points, native, steps, chart, checkpoint, deadline):
    triangles = [native[f][i] for step in steps for f, i in (step.left, step.right)]
    rim = _rim(triangles)
    axes = _projection(points, triangles)
    if rim is None or axes is None or not _simple_rim(points, rim, axes):
        return None
    limits = patch_limits(points, rim, triangles)
    if not all(isfinite(n) and n > 0. for n in limits):
        return None
    positions = np.asarray(points, dtype=float)
    steps_count = 18
    lattice = np.asarray([(i / steps_count, j / steps_count, (steps_count - i - j) / steps_count)
                          for i in range(1, steps_count) for j in range(1, steps_count - i)])
    bad = {i for i, merge in enumerate(steps)
           if quad_is_distorted([points[v] for v in merge.polygon])}
    plans = {len(steps): ()}
    for index in range(len(steps) - 1, -1, -1):
        if monotonic() >= deadline:
            return None
        step = steps[index]
        alternatives = []
        if index not in bad and index + 1 in plans:
            direct = (0., (step.polygon,), ((native[step.left[0]][step.left[1]],
                                             native[step.right[0]][step.right[1]]),), {})
            alternatives.append((direct, *plans[index + 1]))
        if index + 2 in plans and (index in bad or index + 1 in bad):
            repaired = _replace_hexagon(np, positions, points, chart, native, step, steps[index + 1],
                                        axes, limits, lattice, checkpoint, deadline)
            if repaired is not None:
                alternatives.append((repaired, *plans[index + 2]))
        if alternatives:
            plans[index] = min(alternatives, key=lambda plan: max(tile[0] for tile in plan))
    if 0 not in plans:
        return None
    polygons, orientations, provenance = [], [], {}
    for _, tiles, splits, samples in plans[0]:
        ids = {}
        for marker, sample in samples.items():
            vertex = -len(provenance) - 1
            ids[marker] = vertex
            provenance[vertex] = sample
        polygons.extend(tuple(ids.get(v, v) for v in polygon) for polygon in tiles)
        orientations.extend(tuple(tuple(ids.get(v, v) for v in t) for t in split) for split in splits)
    source_faces = tuple(sorted({f for step in steps for f, _ in (step.left, step.right)}))
    return _Corridor(source_faces, tuple(polygons), tuple(orientations), provenance)


def plan_corridors(points, faces, native, materials, layouts, coordinates, protected, checkpoint=None):
    """Plan small nonoverlapping corridors without modifying the Maya scene."""
    if len(faces) != len(native) or len(faces) != len(materials) or len(layouts) != len(coordinates):
        return None
    try:
        import numpy as np
    except ImportError:
        return None

    orphans = {i for i, f in enumerate(faces) if len(f) == 3}
    if not orphans or len(orphans) % 2 or len(orphans) > _MAX_ORPHANS:
        return None
    uses = defaultdict(list)
    for i, (face, triangles) in enumerate(zip(faces, native)):
        if len(face) not in (3, 4) or len(triangles) != len(face) - 2:
            return None
        if checkpoint and i % 512 == 0:
            checkpoint("Indexing native triangles for quad corridors…")
        for j, tri in enumerate(triangles):
            for a, b in _polygon_edges(tri):
                uses[_edge(a, b)].append((i, j))
    linked = {}
    for edge, sides in uses.items():
        if len(sides) > 2:
            return None
        if len(sides) != 2 or edge in protected:
            continue
        (a, _), (b, _) = sides
        if a != b and _compatible_corners(faces, materials, layouts, edge, a, b):
            linked[a, b] = linked[b, a] = edge
    plan, occupied = [], set()
    deadline = monotonic() + _SEARCH_SECONDS
    while orphans:
        start = min(orphans)
        path = _route(start, orphans - {start}, native, uses, linked, occupied, checkpoint, deadline)
        if not path:
            return None
        region = {f for step in path for f, _ in (step.left, step.right)}
        charts = _chart_points(faces, region, layouts, coordinates)
        if charts is None:
            return None
        patch = _repair(np, points, native, path, dict(enumerate(charts)), checkpoint, deadline)
        if patch is None:
            return None
        occupied.update(region)
        orphans.difference_update(region)
        plan.append(patch)
    return tuple(plan)


def _assemble(faces, native, original_points, plan):
    changed = {face for corridor in plan for face in corridor.source_faces}
    polygons, triangles, weights, patches, added = [], [], [], [], {}
    points = list(original_points)

    def append(polygon, orientation, origins):
        polygons.append(polygon)
        triangles.append(orientation)
        corners = []
        for v in polygon:
            face, samples = origins[v]
            barycentric = dict(samples)
            corners.append((face, tuple(barycentric.get(k, 0.) for k in faces[face])))
        weights.append((corners[0][0], corners))

    for index, face in enumerate(faces):
        if index not in changed:
            # The same geometric vertex may use a different UV ID in the next
            # face. Use its authored corner as the provenance on this face.
            append(face, native[index], {v: (index, ((v, 1.),)) for v in face})
    for corridor in plan:
        first = len(polygons)
        origins = {v: (face, ((v, 1.),)) for face in corridor.source_faces for v in faces[face]}
        ids = {}
        for marker, (face, samples) in corridor.samples.items():
            vertex = len(points)
            ids[marker] = vertex
            points.append(_sample_position(original_points, samples))
            origins[vertex] = (face, samples)
            added[vertex] = samples
        for polygon, orientation in zip(corridor.polygons, corridor.triangles):
            append(tuple(ids.get(v, v) for v in polygon),
                   tuple(tuple(ids.get(v, v) for v in tri) for tri in orientation), origins)
        patches.append((corridor.source_faces, tuple(range(first, len(polygons)))))
    return points, polygons, triangles, weights, patches, added


def recover_corridor_quad_copy(source, name, dimensions, checkpoint=None):
    """Generate an unchanged-rim quad copy and certify its evaluated geometry."""
    import maya.api.OpenMaya as om
    import maya.cmds as cmds
    import maya_guided_quadrangulation as guided
    from maya_retopology_fixed_diagonals import make_fixed_diagonal_copy, fixed_native_triangles_match

    faces = [tuple(source.getPolygonVertices(i)) for i in range(source.numPolygons)]
    orphans = sum(len(face) == 3 for face in faces)
    if not orphans or orphans % 2 or orphans > _MAX_ORPHANS:
        return None
    if dimensions is not None and dimensions.issues:
        return None
    native = _native_faces(source)
    world = [tuple(point)[:3] for point in source.getPoints(om.MSpace.kWorld)]
    object_points = [tuple(point)[:3] for point in source.getPoints(om.MSpace.kObject)]
    materials = _face_materials(source)
    names = source.getUVSetNames()
    if names and dimensions is None:
        return None
    layouts = [list(guided._uv_face_ids(source, set_name)) for set_name in names]
    resolutions = dimensions.resolutions if dimensions is not None else {}
    coordinates = []
    for set_name in names:
        width, height = resolutions.get(set_name, (2048, 2048))
        if not all(isfinite(axis) and axis > 0 for axis in (width, height)):
            return None
        coordinates.append([(u * width, v * height) for u, v in zip(*source.getUVs(set_name))])
    if (len(native) != len(faces)
            or any(len(layout) != len(faces) or any(len(ids) not in (0, len(face))
                                                   for ids, face in zip(layout, faces))
                   for layout in layouts)):
        return None
    smooth, creases = _edge_attributes(source)
    protected = {edge for edge, is_smooth in smooth.items() if not is_smooth} | creases.keys()
    plan = plan_corridors(world, faces, native, materials, layouts, coordinates, protected, checkpoint)
    if plan is None:
        return None
    points, polygons, triangles, weights, patches, samples = _assemble(faces, native, object_points, plan)
    selection = om.MGlobal.getActiveSelectionList()
    output = None
    try:
        output = make_fixed_diagonal_copy(source, name, points, polygons, weights, triangles, checkpoint=checkpoint)
        if output is None:
            return None
        cmds.xform(output, worldSpace=True, matrix=list(source.getPath().inclusiveMatrix()))
        candidate = guided._mesh(output)
        edges = [_edge(*candidate.getEdgeVertices(i)) for i in range(candidate.numEdges)]
        if not protected.issubset(edges):
            return None
        for i, edge in enumerate(edges):
            candidate.setEdgeSmoothing(i, smooth.get(edge, True))
        candidate.cleanupEdgeSmoothing()
        if creases:
            ids, values = zip(*((i, creases[edge]) for i, edge in enumerate(edges) if edge in creases))
            candidate.setCreaseEdges(ids, values)
        try:
            vertices, weights_by_vertex = source.getCreaseVertices()
        except RuntimeError:
            vertices, weights_by_vertex = (), ()
        if len(vertices):
            candidate.setCreaseVertices(vertices, weights_by_vertex)
        if (any(guided._mesh_issues(candidate.fullPathName()).values())
                or _face_materials(candidate) != [materials[f] for f, _ in weights]
                or not fixed_native_triangles_match(candidate, triangles)):
            return None
        problems = {}
        audit_checkpoint = (lambda: checkpoint("Auditing the reconstructed quad corridors…")) if checkpoint else None
        quality = guided._audit_quad_flow(source, candidate, problems=problems, checkpoint=audit_checkpoint)
        if quality["inherited_faces"] or any(set(ids).intersection(problems["distorted"]) for _, ids in patches):
            return None
        verified = certify_disk(source, candidate, patches, dimensions, checkpoint)
        if verified is None:
            return None
        quality.update(verified, recovery_vertex_sources=samples, recovery_source_vertex_count=len(world),
                       recovery_corridor_patches=len(patches), recovery_corridor_source_faces=sum(len(a) for a, _ in patches),
                       recovery_corridor_added_vertices=len(samples))
        output = None
        return candidate, quality
    finally:
        if output and cmds.objExists(output):
            cmds.delete(output)
        om.MGlobal.setActiveSelectionList(selection)
