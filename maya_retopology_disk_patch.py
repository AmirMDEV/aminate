"""Bounded, boundary-preserving quad candidates for small source-face disks."""

from collections import defaultdict, deque
from dataclasses import dataclass, replace
from itertools import islice, product
from math import dist

from aminate_bend_mesh import quad_is_distorted
from maya_retopology_quad_recovery import (
    _compatible_corners,
    _edge,
    _edge_attributes,
    _face_materials,
    _native_faces,
    _polygon_edges,
    _sample_position,
)


_HUB = -1
_MAX_DISK_FACES = 5
_MAX_ROUTE_VISITS = 128
_MAX_OPTIONS_PER_ROUTE = 4
_MAX_SAMPLES_PER_ROUTE = 24
_MAX_PLAN_VISITS = 128
_MAX_NATIVE_CANDIDATES = 6


@dataclass(frozen=True)
class _Disk:
    faces: tuple
    quads: tuple
    hub_face: int | None = None
    hub_weights: tuple = ()


def _oriented_boundary(faces, region, links):
    """Find a simple disk contour. Every original vertex must stay on it."""
    uses = defaultdict(list)
    vertices = set()
    for face in region:
        vertices.update(faces[face])
        for a, b in _polygon_edges(faces[face]):
            uses[_edge(a, b)].append((a, b, face))
    boundary = {}
    for darts in uses.values():
        if len(darts) == 1:
            a, b, _ = darts[0]
            if a in boundary:
                return ()
            boundary[a] = b
            continue
        if len(darts) != 2:
            return ()
        (a, b, owner), (c, d, other) = darts
        if (a, b) != (d, c) or links[owner].get(other) != _edge(a, b):
            return ()
    if boundary.keys() != vertices or len(boundary) % 2 or set(boundary.values()) != vertices:
        return ()
    start = min(boundary)
    loop = [start]
    while len(loop) < len(boundary):
        following = boundary[loop[-1]]
        if following in loop:
            return ()
        loop.append(following)
    return tuple(loop) if boundary[loop[-1]] == start else ()


def _partitions(ring):
    """Enumerate noncrossing quadrangulations of the ordered polygon."""
    if len(ring) == 2:
        yield ()
    elif len(ring) == 4:
        yield (ring,)
    else:
        for a in range(1, len(ring) - 2, 2):
            for b in range(a + 1, len(ring) - 1, 2):
                for c in range(b + 1, len(ring), 2):
                    quad = (ring[0], ring[a], ring[b], ring[c])
                    slices = ring[:a + 1], ring[a:b + 1], ring[b:c + 1], ring[c:] + ring[:1]
                    for children in product(*map(_partitions, slices)):
                        yield (quad,) + tuple(face for patch in children for face in patch)


def _hub_samples(natives, region):
    # A small, deterministic barycentric lattice preserves an exact native
    # location and provides the same interpolation weights for UVs and motion.
    steps = 24
    for face in region:
        for triangle in natives[face]:
            for a in range(1, steps - 1):
                for b in range(1, steps - a):
                    yield face, tuple(zip(triangle, (a / steps, b / steps, (steps - a - b) / steps)))


def _chart_points(faces, region, layouts, uv_coordinates):
    """A source vertex must have one unambiguous UV ID inside the patch."""
    charts = []
    for mapping, coordinates in zip(layouts, uv_coordinates):
        if not any(mapping[face] for face in region):
            continue
        corners = {}
        for face in region:
            if not mapping[face]:
                return None
            for vertex, uv in zip(faces[face], mapping[face]):
                if corners.setdefault(vertex, uv) != uv:
                    return None
        charts.append({vertex: (*coordinates[uv], 0.) for vertex, uv in corners.items()})
    return charts


def _shape_score(quads, points, charts, hub_weights=()):
    if hub_weights:
        positions = {v: points[v] for quad in quads for v in quad if v != _HUB}
        positions[_HUB] = _sample_position(points, hub_weights)
    else:
        positions = points
    score = 1.
    for quad in quads:
        xyz = [positions[v] for v in quad]
        if quad_is_distorted(xyz):
            return 0.
        lengths = [dist(xyz[a], xyz[b]) for a, b in _polygon_edges((0, 1, 2, 3))]
        score = min(score, min(lengths) / max(lengths))
    for chart in charts:
        centre = _sample_position(chart, hub_weights) if hub_weights else None
        for quad in quads:
            if quad_is_distorted([centre if v == _HUB else chart[v] for v in quad]):
                return 0.
    return score


def _disk_options(points, faces, natives, region, ring, layouts, uv_coordinates, rank):
    charts = _chart_points(faces, region, layouts, uv_coordinates)
    if charts is None:
        return ()
    options = []
    for quads in _partitions(ring):
        score = _shape_score(quads, points, charts)
        if score:
            options.append((False, -score, _Disk(region, quads)))
    if len(ring) >= 6:
        fans = [
            tuple((ring[i], ring[(i + 1) % len(ring)], ring[(i + 2) % len(ring)], _HUB)
                  for i in range(phase, len(ring), 2))
            for phase in (0, 1)
        ]
        for face, weights in _hub_samples(natives, region):
            for quads in fans:
                score = _shape_score(quads, points, charts, weights)
                if score:
                    options.append((True, -score, _Disk(region, quads, face, weights)))
    options.sort(key=lambda item: item[:2])
    if rank is not None and options:
        return rank(region, ring, charts, options[:_MAX_SAMPLES_PER_ROUTE])
    return tuple(item[2] for item in options[:_MAX_OPTIONS_PER_ROUTE])


def disk_plans(points, faces, natives, materials, layouts, uv_coordinates, protected, checkpoint=None, *, rank=None):
    """Yield bounded complete patch plans that absorb every unmatched triangle."""
    triangles = {index for index, face in enumerate(faces) if len(face) == 3}
    if not triangles or len(triangles) % 2 or len(triangles) > 32:
        return
    if any(len(face) not in (3, 4) or len(set(face)) != len(face) for face in faces):
        return
    if len(natives) != len(faces) or len(materials) != len(faces) or len(layouts) != len(uv_coordinates):
        return
    if any(len(layout) != len(faces) or any(len(ids) not in (0, len(face)) for ids, face in zip(layout, faces))
           for layout in layouts):
        return
    uses = defaultdict(list)
    for face, vertices in enumerate(faces):
        if checkpoint and face % 512 == 0:
            checkpoint("Tracing local quad patch boundaries…")
        for a, b in _polygon_edges(vertices):
            uses[_edge(a, b)].append(face)
    if any(len(incident) > 2 for incident in uses.values()):
        return
    links = [{} for _ in faces]
    for edge, incident in uses.items():
        if len(incident) == 2 and edge not in protected:
            first, second = incident
            if _compatible_corners(faces, materials, layouts, edge, first, second):
                links[first][second] = links[second][first] = edge

    cache = {}

    def choices(start, remaining, claimed):
        pending = deque([(start,)])
        for visit in range(_MAX_ROUTE_VISITS):
            if not pending:
                break
            path = pending.popleft()
            if checkpoint and visit % 8 == 0:
                checkpoint("Searching short paths between triangle faces…")
            for other in sorted(links[path[-1]]):
                if other in path or other in claimed:
                    continue
                region = path + (other,)
                if other in remaining:
                    key = tuple(sorted(region))
                    if key not in cache:
                        ring = _oriented_boundary(faces, region, links)
                        cache[key] = (_disk_options(points, faces, natives, region, ring, layouts, uv_coordinates, rank)
                                      if ring else ())
                    # A planar or lightly curved disk can have several plausible
                    # decompositions. Let Maya's actual overlay choose among them.
                    for option in cache[key]:
                        yield other, option
                elif other not in triangles and len(region) < _MAX_DISK_FACES:
                    pending.append(region)

    visits = 0

    def complete(remaining, claimed):
        nonlocal visits
        if not remaining:
            yield ()
            return
        start = min(remaining)
        for other, option in choices(start, remaining, claimed):
            visits += 1
            if visits > _MAX_PLAN_VISITS:
                break
            for tail in complete(remaining - {start, other}, claimed.union(option.faces)):
                yield (option,) + tail

    yield from complete(triangles, set())


def _assemble(faces, points, plan):
    changed = {face for patch in plan for face in patch.faces}
    polygons = [face for index, face in enumerate(faces) if index not in changed]
    origins = [tuple((index, ((v, 1.),)) for v in face)
               for index, face in enumerate(faces) if index not in changed]
    points = list(points)
    patches, mapping = [], {}
    for patch in plan:
        source_by_vertex = {v: (face, ((v, 1.),)) for face in patch.faces for v in faces[face]}
        if patch.hub_weights:
            hub = len(points)
            points.append(_sample_position(points, patch.hub_weights))
            source_by_vertex[_HUB] = patch.hub_face, patch.hub_weights
            mapping[hub] = patch.hub_weights
        else:
            hub = None
        first = len(polygons)
        for quad in patch.quads:
            origins.append(tuple(source_by_vertex[v] for v in quad))
            polygons.append(tuple(hub if v == _HUB else v for v in quad))
        patches.append((patch.faces, tuple(range(first, len(polygons)))))
    weights = [(corners[0][0], [(face, tuple(dict(samples).get(v, 0.) for v in faces[face]))
                               for face, samples in corners]) for corners in origins]
    return points, polygons, weights, patches, mapping


def _native_variants(om, points, options):
    """Batch Maya diagonal choices for all admissible cyclic corner orders."""
    corners, descriptors = [], []
    for index, (_, _, disk) in enumerate(options):
        hub = _sample_position(points, disk.hub_weights) if disk.hub_weights else None
        for face, quad in enumerate(disk.quads):
            for shift in range(4):
                ordered = quad[shift:] + quad[:shift]
                corners.extend(om.MPoint(hub if v == _HUB else points[v]) for v in ordered)
                descriptors.append((index, face, ordered))
    data = om.MFnMeshData().create()
    mesh = om.MFnMesh()
    mesh.create(corners, [4] * len(descriptors), list(range(len(corners))), parent=data)
    counts, native = mesh.getTriangles()
    variants = defaultdict(dict)
    offset = 0
    for face_id, ((index, face, quad), count) in enumerate(zip(descriptors, counts)):
        if count == 2:
            a, b = [tuple(quad[native[offset + step + j] - 4 * face_id] for j in range(3))
                    for step in (0, 3)]
            variants[index, face].setdefault(frozenset(a) & frozenset(b), (quad, (a, b)))
        offset += count * 3
    return variants


def _rank_options(points, natives, region, ring, charts, options, variants, checkpoint=None):
    """Order native-compatible candidates by the continuous error limits."""
    from maya_retopology_patch_validation import _overlay, _projection, _tiles, patch_limits

    first = [triangle for face in region for triangle in natives[face]]
    axes = _projection(points, first)
    if axes is None:
        return ()
    uv = dict(enumerate(charts))
    before = _tiles(points, first, axes, uv)
    if before is None:
        return ()
    limits = patch_limits(points, tuple(_polygon_edges(ring)), first)
    if min(limits) <= 0:
        return ()
    ranked = []
    for index, (hub, shape_rank, disk) in enumerate(options):
        if checkpoint and index % 4 == 0:
            checkpoint("Ranking Maya quad diagonals by surface and UV error…")
        xyz, paint = points, uv
        if hub:
            xyz = {v: points[v] for v in ring}
            xyz[_HUB] = _sample_position(points, disk.hub_weights)
            paint = {name: chart.copy() for name, chart in uv.items()}
            for chart in paint.values():
                chart[_HUB] = _sample_position(chart, disk.hub_weights)
        native_choices = [variants.get((index, face), {}).values() for face in range(len(disk.quads))]
        best = None
        for combination in product(*native_choices):
            quads, triangles = zip(*combination)
            after = _tiles(xyz, [triangle for pair in triangles for triangle in pair], axes, paint)
            values = _overlay(before, after, None) if after is not None else None
            if values is None:
                continue
            displacement, density, texels = values
            normalized = max(displacement / limits[0], density / limits[1], max(texels.values(), default=0.) / limits[2])
            candidate = (normalized, hub, shape_rank, replace(disk, quads=quads))
            if best is None or candidate[:3] < best[:3]:
                best = candidate
        if best is not None and best[0] <= 1.:
            ranked.append(best)
    ranked.sort(key=lambda item: item[:3])
    return tuple(item[3] for item in ranked[:_MAX_OPTIONS_PER_ROUTE])


def recover_disk_quad_copy(source, name, dimensions, checkpoint=None, *, certify):
    """Build and certify a native all-quad copy with exact retained vertices."""
    import maya.api.OpenMaya as om
    import maya.cmds as cmds
    import maya_guided_quadrangulation as guided

    faces = [tuple(source.getPolygonVertices(i)) for i in range(source.numPolygons)]
    triangle_count = sum(len(face) == 3 for face in faces)
    if not triangle_count or triangle_count % 2 or triangle_count > 32:
        return None
    natives = _native_faces(source)
    world = [tuple(point)[:3] for point in source.getPoints(om.MSpace.kWorld)]
    object_points = [tuple(point)[:3] for point in source.getPoints(om.MSpace.kObject)]
    materials = _face_materials(source)
    layouts = [list(guided._uv_face_ids(source, set_name)) for set_name in source.getUVSetNames()]
    uv_coordinates = [list(zip(*source.getUVs(set_name))) for set_name in source.getUVSetNames()]
    smooth, creases = _edge_attributes(source)
    protected = {edge for edge, is_smooth in smooth.items() if not is_smooth} | creases.keys()
    names = source.getUVSetNames()
    resolutions = dimensions.resolutions if dimensions is not None else {}
    scaled_coordinates = [[(u * width, v * height) for u, v in coordinates]
                          for name, coordinates in zip(names, uv_coordinates)
                          for width, height in (resolutions.get(name, (2048, 2048)),)]

    def rank(region, ring, charts, options):
        variants = _native_variants(om, object_points, options)
        return _rank_options(world, natives, region, ring, charts, options, variants, checkpoint)

    plans = disk_plans(world, faces, natives, materials, layouts, scaled_coordinates, protected, checkpoint, rank=rank)
    selection = om.MGlobal.getActiveSelectionList()
    try:
        for plan in islice(plans, _MAX_NATIVE_CANDIDATES):
            if checkpoint:
                checkpoint("Certifying a local quad patch on Maya's native triangles…")
            points, polygons, weights, patches, mapping = _assemble(faces, object_points, plan)
            output = guided._make_weighted_copy(source, name, points, polygons, weights, corner_sources=True)
            try:
                cmds.xform(output, worldSpace=True, matrix=list(source.getPath().inclusiveMatrix()))
                candidate = guided._mesh(output)
                edges = [_edge(*candidate.getEdgeVertices(index)) for index in range(candidate.numEdges)]
                if not protected.issubset(edges):
                    continue
                for index, edge in enumerate(edges):
                    candidate.setEdgeSmoothing(index, smooth.get(edge, True))
                candidate.cleanupEdgeSmoothing()
                if creases:
                    ids, values = zip(*((index, creases[edge]) for index, edge in enumerate(edges) if edge in creases))
                    candidate.setCreaseEdges(ids, values)
                try:
                    ids, values = source.getCreaseVertices()
                except RuntimeError:
                    ids, values = (), ()
                if len(ids):
                    candidate.setCreaseVertices(ids, values)
                if (candidate.numVertices != len(points)
                        or any(guided._mesh_issues(candidate.fullPathName()).values())
                        or [tuple(candidate.getPolygonVertices(i)) for i in range(candidate.numPolygons)] != polygons
                        or _face_materials(candidate) != [materials[face] for face, _ in weights]):
                    continue
                actual = [tuple(point)[:3] for point in candidate.getPoints(om.MSpace.kWorld)]
                if actual[:len(world)] != world:
                    continue
                problems = {}
                quality = guided._audit_quad_flow(source, candidate, problems=problems)
                changed = {face for _, target_faces in patches for face in target_faces}
                if quality["inherited_faces"] or changed.intersection(problems["distorted"]):
                    continue
                verified = certify(source, candidate, patches, dimensions, checkpoint)
                if verified is None:
                    continue
                quality.update(verified, recovery_vertex_sources=mapping,
                               recovery_source_vertex_count=len(world), recovery_disk_patches=len(patches),
                               recovery_disk_source_faces=sum(len(ids) for ids, _ in patches),
                               recovery_disk_added_vertices=len(mapping))
                output = None
                return candidate, quality
            finally:
                if output and cmds.objExists(output):
                    cmds.delete(output)
    finally:
        om.MGlobal.setActiveSelectionList(selection)
    return None
