"""Weld small exact source regions into a freshly retopologized exterior sheet."""

from collections import Counter, defaultdict, deque
from dataclasses import dataclass
from math import ceil, dist, fsum, isclose, isfinite
from statistics import median

from aminate_bend_mesh import quad_is_distorted
from maya_retopology_global_flow import (
    MINIMUM_FRESH_SOURCE_FRACTION,
    _arc_lengths, _boundary_cycles, _cross, _dot, _edge, _edge_faces, _euler, _face_area, _interpolate,
    _ordered_slots, _refine_opening_rim, _rim_distance, _segment_distance, _subtract, connected_sheets,
)


@dataclass(frozen=True)
class RegionalPlan:
    exterior_faces: tuple
    exact_faces: tuple
    cut_rings: tuple
    exterior_area_world: float
    exact_area_world: float


@dataclass(frozen=True)
class RegionalRebuild:
    points: list
    faces: list
    scopes: list
    quality: dict


def measure_regional_shape(source_points, source_triangles, source_owners, result_points, result_triangles,
                           project_distances, checkpoint=None):
    """Sample both indexed surfaces on every vertex, edge midpoint and triangle centre."""
    def samples(points, triangles, owners):
        row, keys = [], []
        vertices, edges = set(), set()
        for i, (triangle, owner) in enumerate(zip(triangles, owners)):
            if checkpoint and i % 2048 == 0:
                checkpoint("Sampling indexed sheet geometry for the regional retry…")
            row.append(tuple(fsum(axis) / 3. for axis in zip(*(points[v] for v in triangle))))
            keys.append(owner)
            for vertex in triangle:
                if vertex not in vertices:
                    vertices.add(vertex)
                    row.append(points[vertex])
                    keys.append(owner)
            for a, b in _ordered_edges(triangle):
                edge = _edge(a, b)
                if edge not in edges:
                    edges.add(edge)
                    row.append(_interpolate(points[a], points[b], .5))
                    keys.append(owner)
        return row, keys

    first, origins = samples(source_points, source_triangles, source_owners)
    second, _ = samples(result_points, result_triangles, range(len(result_triangles)))
    forward = project_distances(first, result_points, result_triangles)
    reverse = project_distances(second, source_points, source_triangles)
    if (len(forward) != len(first) or len(reverse) != len(second)
            or not all(isfinite(distance) and distance >= 0. for row in (forward, reverse) for distance in row)):
        raise ValueError("The regional retry did not produce valid bidirectional surface measurements.")
    worst = defaultdict(float)
    for owner, distance in zip(origins, forward):
        worst[owner] = max(worst[owner], float(distance))
    return {
        "source_peak_world": float(max(forward)), "result_peak_world": float(max(reverse)),
        "source_rms_world": (fsum(value ** 2 for value in forward) / len(forward)) ** .5,
        "result_rms_world": (fsum(value ** 2 for value in reverse) / len(reverse)) ** .5,
        "source_face_peaks": dict(worst),
    }


def regional_shape_improved(current, previous, scene_span, *, allow_equivalent=False, compare_rms=True):
    """Retain the prior retry for a regression or a numerically equivalent remesh."""
    epsilon = max(1e-8, scene_span * 1e-5)
    before_peak = max(previous["source_peak_world"], previous["result_peak_world"])
    after_peak = max(current["source_peak_world"], current["result_peak_world"])
    if after_peak > before_peak + epsilon:
        return False
    rms = ("source_rms_world", "result_rms_world")
    if compare_rms and any(current[key] > previous[key] + max(epsilon, .03 * previous[key]) for key in rms):
        return False
    return (allow_equivalent or after_peak < before_peak - epsilon
            or (compare_rms and fsum(current[key] for key in rms) < fsum(previous[key] for key in rms) - epsilon))


def _patch_from_witnesses(triangles, owners, seeds, incidence, source_openings, rings, protected_openings=()):
    patch = set(seeds)
    nearby = defaultdict(set)
    for linked in incidence.values():
        for face in linked:
            nearby[face].update(linked)
    for _ in range(rings):
        patch.update(face for old in patch.copy() for face in nearby[old])

    owner_faces, vertex_faces = defaultdict(set), defaultdict(set)
    for face, (triangle, owner) in enumerate(zip(triangles, owners)):
        owner_faces[owner].add(face)
        for vertex in triangle:
            vertex_faces[vertex].add(face)
    opening_fans = []
    for opening in source_openings:
        fan = set().union(*(vertex_faces[vertex] for vertex in opening))
        collar = set().union(*(nearby[face] for face in fan)) if tuple(opening) in protected_openings else fan
        opening_fans.append((fan, collar))
    while True:
        included = set().union(*(owner_faces[owners[face]] for face in patch))
        for fan, collar in opening_fans:
            if included & fan:
                included.update(collar)
        if included == patch:
            return patch
        patch = included


def plan_regional_rebuild(points, triangles, source_polygon_ids, witness_source_faces, *, rings=1,
                          maximum_fraction=.15, maximum_area_world=None, maximum_exact_triangles=None,
                          opening_witnesses=()):
    """Select a bounded exact patch using witnessed original polygon IDs.

    A patch touching a real opening takes its complete indexed fan, so the
    exterior receives closed artificial cuts and never a partial source opening.
    Confirmed visibility witnesses also protect the indexed neighbors of their
    original rim fan. An explicit area ceiling can account for the full mesh
    while the local triangle fraction still bounds the size of that fan.
    """
    owners = tuple(source_polygon_ids)
    if len(owners) != len(triangles) or any(len(face) != 3 for face in triangles):
        raise ValueError("A regional rebuild needs an owner for every indexed source triangle.")
    witnesses = frozenset(witness_source_faces)
    if not witnesses:
        return None
    missing = witnesses - set(owners)
    if missing:
        raise ValueError(f"Regional witnesses do not belong to this source sheet: {sorted(missing)}.")
    if type(rings) is not int or rings < 0 or not 0. < maximum_fraction < 1.:
        raise ValueError("Regional patch limits must specify nonnegative rings and a fraction between zero and one.")
    if maximum_area_world is not None and (not isfinite(maximum_area_world) or maximum_area_world < 0.):
        raise ValueError("A regional exact-area ceiling must be finite and nonnegative.")
    if maximum_exact_triangles is not None and (type(maximum_exact_triangles) is not int or maximum_exact_triangles < 0):
        raise ValueError("A regional triangle budget must be a nonnegative integer.")
    if len(list(connected_sheets(triangles))) != 1:
        raise ValueError("A regional rebuild only partitions one connected indexed surface sheet.")
    incidence = _edge_faces(triangles)
    source_openings = _boundary_cycles(triangles)
    seeds = {i for i, owner in enumerate(owners) if owner in witnesses}
    witnessed_vertices = {vertex for i in seeds if owners[i] in opening_witnesses for vertex in triangles[i]}
    protected = {tuple(opening) for opening in source_openings if witnessed_vertices.intersection(opening)}
    areas = [_face_area(points, triangle) for triangle in triangles]
    source_area = fsum(areas)
    area_limit = maximum_fraction * source_area if maximum_area_world is None else maximum_area_world
    triangle_limit = maximum_fraction * len(triangles)
    if maximum_exact_triangles is not None:
        triangle_limit = min(triangle_limit, maximum_exact_triangles)
    rejection = "The source witnesses do not leave a bounded connected exterior."
    for rings_to_try in range(rings, -1, -1):
        patch = _patch_from_witnesses(triangles, owners, seeds, incidence, source_openings, rings_to_try, protected)
        exact_area = fsum(areas[i] for i in sorted(patch))
        exterior = tuple(i for i in range(len(triangles)) if i not in patch)
        if len(exterior) < 4 or len(patch) > triangle_limit or exact_area > area_limit:
            continue
        exterior_triangles = [triangles[i] for i in exterior]
        patch_triangles = [triangles[i] for i in sorted(patch)]
        try:
            if len(list(connected_sheets(exterior_triangles))) != 1:
                continue
            _boundary_cycles(patch_triangles)
            exterior_rings = _boundary_cycles(exterior_triangles)
        except ValueError as issue:
            rejection = str(issue)
            continue
        real_openings = {frozenset(ring) for ring in source_openings}
        cuts = tuple(tuple(ring) for ring in exterior_rings if frozenset(ring) not in real_openings)
        cut_edges = {_edge(a, b) for ring in cuts for a, b in zip(ring, ring[1:] + ring[:1])}
        shared = {edge for edge, linked in incidence.items()
                  if len(linked) == 2 and (linked[0] in patch) != (linked[1] in patch)}
        if cuts and cut_edges == shared:
            return RegionalPlan(exterior, tuple(sorted(patch)), cuts, fsum(areas[i] for i in exterior), exact_area)
    raise ValueError(rejection)


def summarize_contact_failure(contact, face_scopes=None, *, limit=12):
    """Retain bounded, original-side diagnostics from the final native contact check."""
    pairs = contact.get("introduced_pairs", ())
    by_sheet, by_side = defaultdict(list), Counter()
    support_counts = Counter()
    for pair in pairs:
        sheets = pair["source_sheet_ids"]
        by_sheet[tuple(sorted(sheets))].append(pair)
        for sheet, faces in zip(sheets, pair["source_face_ids"], strict=True):
            by_side.update((sheet, face) for face in faces)
        if "source_supported_face_ids" in pair:
            support_counts[sum(bool(faces) for faces in pair["source_supported_face_ids"])] += 1
    groups = sorted(by_sheet, key=lambda group: (-len(by_sheet[group]), group))
    first = [by_sheet[group][0] for group in groups[:limit]]
    extra = (pair for group in groups for pair in by_sheet[group][1:])
    witnesses = first + [pair for _, pair in zip(range(limit - len(first)), extra)]
    width_counts = Counter()
    sample_rows = []
    if face_scopes is not None:
        for pair in pairs:
            width_counts[sum(len(face_scopes[face]) == 1 for face in pair["result_faces"])] += 1
    for witness in witnesses:
        row = dict(witness)
        if face_scopes is not None:
            row["source_scope_sizes"] = tuple(len(face_scopes[face]) for face in row["result_faces"])
        sample_rows.append(row)
    counts = ("status", "reason", "source_pair_count", "result_pair_count", "matched_pair_count",
              "introduced_pair_count", "compared_result_pairs", "source_scan_complete", "result_scan_complete")
    return {**{key: contact.get(key) for key in counts}, "sheet_pair_groups": len(groups),
            "same_source_sheet_pairs": sum(len(by_sheet[group]) for group in groups if group[0] == group[1]),
            "source_side_faces": len(by_side), "pairs_by_single_owner_sides": dict(sorted(width_counts.items())),
            "pairs_by_orientation_and_distance_supported_sides": dict(sorted(support_counts.items())),
            "top_sheet_pairs": tuple((group, len(by_sheet[group])) for group in groups[:limit]),
            "top_source_faces": tuple((side, count) for side, count in
                                      sorted(by_side.items(), key=lambda row: (-row[1], row[0]))[:limit]),
            "witnesses": tuple(sample_rows)}


def measure_directional_layers(source_points, source_domains, result_points, result_domains, rays, *,
                               tolerance, maximum_layer_gap, source_owners=None, result_scopes=None,
                               source_normals=None, checkpoint=None):
    """Find rays where the result exposes the original, independently identified rear sheet.

    Triangle arrays contain world-space corners. Each ray starts outside the
    surfaces and points into them. Domains are original indexed sheet IDs.
    Contacts at tied depths, unrelated hits and unrelated rear scopes cannot
    nominate an original foreground owner. This samples visibility only for
    the supplied rays and does not certify the rest of the surface.
    """
    import numpy as np

    if not (isfinite(tolerance) and isfinite(maximum_layer_gap) and 0. < tolerance < maximum_layer_gap):
        raise ValueError("Directional checks need finite ordered world-distance bounds.")
    source_owners = tuple(range(len(source_points))) if source_owners is None else tuple(source_owners)
    if len(source_owners) != len(source_points) or (result_scopes is not None and len(result_scopes) != len(result_points)):
        raise ValueError("Directional checks need complete indexed triangle ownership.")

    def triangles(points, domains, orientation=None):
        points = np.asarray(points, dtype=float)
        if points.shape != (len(domains), 3, 3) or not np.isfinite(points).all():
            raise ValueError("Directional checks need finite triangles and one domain per triangle.")
        first, middle, last = points.transpose((1, 0, 2))
        u, v = middle - first, last - first
        area = np.cross(u, v)
        norms = np.linalg.norm(area, axis=1)
        normal = np.divide(area, norms[:, None], out=np.zeros_like(area), where=norms[:, None] != 0.)
        if orientation is not None:
            orientation = np.asarray(orientation, dtype=float)
            if orientation.shape != normal.shape or not np.isfinite(orientation).all():
                raise ValueError("Directional checks need complete source triangle orientation.")
            flip = np.einsum("ij,ij->i", normal, orientation) < 0.
            normal[flip] *= -1.
        return first, u, v, normal, norms, tuple(domains)

    def hits(scene, origin, direction):
        first, u, v, _, areas, _ = scene
        cross = np.cross(direction, v)
        determinant = np.einsum("ij,ij->i", u, cross)
        rows = np.flatnonzero((areas > 0.) & (abs(determinant) > areas * 1e-9))
        delta = origin - first[rows]
        second = np.einsum("ij,ij->i", delta, cross[rows]) / determinant[rows]
        work = np.cross(delta, u[rows])
        third = np.einsum("ij,j->i", work, direction) / determinant[rows]
        depth = np.einsum("ij,ij->i", work, v[rows]) / determinant[rows]
        inside = (second >= -1e-9) & (third >= -1e-9) & (second + third <= 1. + 1e-9) & (depth >= 0.)
        return sorted(zip(depth[inside], rows[inside]), key=lambda pair: (pair[0], pair[1]))

    def first_layer(rows, domains, epsilon):
        depth = rows[0][0]
        end = next((i for i, row in enumerate(rows) if row[0] - depth > epsilon), len(rows))
        ids = tuple(int(row[1]) for row in rows[:end])
        scopes = {domains[index] for index in ids}
        return (float(depth), ids, next(iter(scopes)) if len(scopes) == 1 else None), rows[end:]

    original = triangles(source_points, source_domains, source_normals)
    candidate = triangles(result_points, result_domains)
    counts = Counter(sampled_rays=0, layered_source_rays=0, ambiguous_rays=0, exposed_rays=0)
    witnesses = []
    depth_epsilon = tolerance * .001
    for ray, (start, incoming) in enumerate(rays):
        if checkpoint and ray % 24 == 0:
            checkpoint("Checking sampled contact visibility by original indexed sides…")
        origin, direction = np.asarray(start, dtype=float), np.asarray(incoming, dtype=float)
        length = np.linalg.norm(direction)
        if (origin.shape != (3,) or direction.shape != (3,) or not np.isfinite(origin).all()
                or not isfinite(length) or length <= 0.):
            raise ValueError("Directional checks require finite rays with nonzero directions.")
        direction = direction / length
        counts["sampled_rays"] += 1
        source_hits = hits(original, origin, direction)
        if len(source_hits) < 2:
            continue
        front, rest = first_layer(source_hits, original[-1], depth_epsilon)
        if front[2] is None:
            counts["ambiguous_rays"] += 1
            continue
        rear = None
        while rest and rest[0][0] - front[0] <= maximum_layer_gap:
            layer, rest = first_layer(rest, original[-1], depth_epsilon)
            if layer[2] is None:
                counts["ambiguous_rays"] += 1
                break
            if layer[2] != front[2]:
                rear = layer
                break
        if rear is None:
            continue
        gap = rear[0] - front[0]
        counts["layered_source_rays"] += 1
        result_hits = hits(candidate, origin, direction)
        if not result_hits:
            continue
        visible, _ = first_layer(result_hits, candidate[-1], depth_epsilon)
        if visible[2] is None:
            counts["ambiguous_rays"] += 1
            continue
        if visible[2] != rear[2] or abs(visible[0] - rear[0]) > min(tolerance, gap * .5):
            continue
        pair = next(((back, output) for back in rear[1] for output in visible[1]
                     if (result_scopes is None or source_owners[back] in result_scopes[output])
                     and float(original[3][back] @ candidate[3][output]) >= .25), None)
        if pair is None:
            continue
        back, output = pair
        front_owners = tuple(sorted({source_owners[tri] for tri in front[1]}))
        witnesses.append(dict(ray=ray, source_sheet_ids=(front[2], rear[2]),
                              foreground_native_triangles=front[1], foreground_source_faces=front_owners,
                              rear_native_triangle=back, result_native_triangle=output,
                              foreground_world=tuple(map(float, origin + front[0] * direction)),
                              layer_gap_world=gap, rear_depth_drift_world=abs(visible[0] - rear[0])))
        counts["exposed_rays"] += 1
    return {**counts, "witnesses": tuple(witnesses)}


def contact_visibility_seeds(surface, contact_pairs, *, limit=32):
    """Choose representative triangles at verified original cross-sheet intersections."""
    by_pair = defaultdict(set)
    for first, second in contact_pairs:
        a, b = surface.contact_owners[first], surface.contact_owners[second]
        sides = tuple(sorted(surface.sheet_by_face[surface.layout.owners[i]] for i in (a, b)))
        if sides[0] != sides[1]:
            by_pair[sides].add(tuple(sorted((a, b))))
    count = sum(map(len, by_pair.values()))
    groups = [sorted(by_pair[key]) for key in sorted(by_pair, key=lambda ids: (-len(by_pair[ids]), ids))]
    # Visit each group before increasing its sample depth. Index quantiles keep
    # a large aligned contact from consuming its full allowance on one end.
    streams = []
    for group in groups[:limit]:
        size = min(len(group), limit)
        sampled = [group[(2 * slot + 1) * len(group) // (2 * size)] for slot in range(size)]
        streams.append(iter(sampled))
    seeds = set()
    for _ in range(limit):
        for stream in streams:
            pair = next(stream, ())
            if len(seeds | set(pair)) <= limit:
                seeds.update(pair)
    return tuple(sorted(seeds)), count


def contact_visibility_rays(points, triangle_points, normals, seeds):
    """Probe normal and oblique directions around the indexed contact faces."""
    rays = []
    span = dist(*(tuple(f(axis) for axis in zip(*points, strict=True)) for f in (min, max)))
    if span <= 0.:
        return ()
    for index in seeds:
        triangle = triangle_points[index]
        normal = normals[index]
        edge = max((_subtract(triangle[b], triangle[a]) for a, b in ((0, 1), (1, 2), (2, 0))),
                   key=lambda delta: _dot(delta, delta))
        length = _dot(edge, edge) ** .5
        if length <= 0.:
            continue
        tangent = tuple(value / length for value in edge)
        across = _cross(normal, tangent)
        centres = ((1., 1., 1.), (5., 2., 2.), (2., 5., 2.), (2., 2., 5.))
        bearings = (normal, *(tuple(n + side * .8 * t for n, t in zip(normal, shift))
                              for shift in (tangent, across) for side in (-1., 1.)))
        for weights, bearing in zip(centres + (centres[0],), bearings, strict=True):
            centre = tuple(fsum(w * x for w, x in zip(weights, axis)) / fsum(weights) for axis in zip(*triangle))
            start = tuple(point + direction * (2. * span) for point, direction in zip(centre, bearing))
            rays.append((start, tuple(-coord for coord in bearing)))
    return tuple(rays)


def measure_contact_visibility(mapping, contact, *, maximum_layer_gap, checkpoint=None):
    """Measure sampled visibility using final result topology and original triangle domains."""
    original, candidate = mapping.source, mapping.target
    seeds = contact.get("source_visibility_probe_triangles", ())
    scopes = mapping.source_face_scopes
    tolerance = contact["tolerance_world"]
    # Five full triangle passes per seed. Bound this extra sampled check on
    # larger meshes independently of the certified contact intersection scan.
    triangles = len(original.triangle_points) + len(candidate.triangle_points)
    budget = min(len(seeds), 4_000_000 // (5 * max(1, triangles))) if maximum_layer_gap > tolerance else 0
    seeds = tuple(seeds[i * len(seeds) // budget] for i in range(budget))
    rays = contact_visibility_rays(original.points + candidate.points, original.triangle_points,
                                   original.normals, seeds)
    if not rays:
        return dict(probe_seed_triangles=0, sampled_rays=0, layered_source_rays=0,
                    ambiguous_rays=0, exposed_rays=0, witnesses=())
    keys = tuple(map(min, original.sheets))
    before = [keys[original.sheet_by_face[owner]] for owner in original.layout.owners]
    after = [keys[mapping.target_to_source[candidate.sheet_by_face[owner]]] for owner in candidate.layout.owners]
    measured = measure_directional_layers(
        original.triangle_points, before, candidate.triangle_points, after, rays,
        tolerance=tolerance, maximum_layer_gap=maximum_layer_gap,
        source_owners=original.layout.owners,
        result_scopes=None if scopes is None else [scopes[owner] for owner in candidate.layout.owners],
        source_normals=original.normals,
        checkpoint=checkpoint)
    return dict(measured, probe_seed_triangles=len(seeds),
                tolerance_world=tolerance, maximum_layer_gap_world=maximum_layer_gap)


def summarize_contact_visibility(directional, *, limit=12):
    observed = directional["witnesses"]
    by_side = Counter(row["source_sheet_ids"] for row in observed)
    ranked = sorted(by_side.items(), key=lambda row: (-row[1], row[0]))
    status = ("sampled_exposure" if observed else
              "no_exposure_observed" if directional["sampled_rays"] else "unsampled")
    return dict(directional, status=status, witnesses=observed[:limit], top_sheet_pairs=tuple(ranked[:limit]))


def _fresh_source_headroom(sheet_flow, by_sheet):
    """Compute how much additional exact source can fit without crossing the global gate."""
    if {row["source_sheet_id"] for row in sheet_flow} != by_sheet.keys():
        return None
    fields = ("area", "source_triangles", "native_source_area", "native_source_triangles")
    if not all(all(key in row for key in fields) for row in sheet_flow):
        return None
    if any(not 0. <= row["native_source_area"] <= row["area"] < float("inf")
           or not 0 <= row["native_source_triangles"] <= row["source_triangles"] for row in sheet_flow):
        raise ValueError("The measured source-sheet coverage is inconsistent.")
    minimum = MINIMUM_FRESH_SOURCE_FRACTION
    area = fsum(row["native_source_area"] for row in sheet_flow) - minimum * fsum(row["area"] for row in sheet_flow)
    triangles = (sum(row["native_source_triangles"] for row in sheet_flow)
                 - ceil(minimum * sum(row["source_triangles"] for row in sheet_flow)))
    return max(0., area), max(0, triangles)


def plan_contact_collars(surface, contact, sheet_flow, face_scopes, *, directional=None, checkpoint=None):
    """Select exact collars from unmatched native contacts and measured foreground loss.

    Each proposal stays on its original indexed sheet, preserves earlier
    exact regions and leaves an intact connected exterior.
    """
    if not contact.get("source_scan_complete") or not contact.get("result_scan_complete"):
        return {}, ()
    sheet_flow = tuple(sheet_flow)
    native = {row["source_sheet_id"]: row for row in sheet_flow if row["native"]}
    by_sheet = {min(faces): faces for faces in surface.sheets}
    priority = defaultdict(Counter)
    paired_sides = defaultdict(Counter)
    affected = set()
    for pair in contact.get("introduced_pairs", ()) if contact.get("status") == "introduced_contacts" else ():
        supported = pair.get("source_supported_face_ids", ((), ()))
        editable_sides = {}
        affected.update(pair["source_sheet_ids"])
        for sheet, faces, target in zip(pair["source_sheet_ids"], supported,
                                        pair["result_faces"], strict=True):
            if sheet in native and faces and len(face_scopes[target]) > 1:
                faces = set(faces) & by_sheet[sheet]
                if faces and sheet in editable_sides:
                    first, second = sorted((tuple(sorted(editable_sides[sheet])), tuple(sorted(faces))))
                    paired_sides[sheet][first, second] += 1
                editable_sides[sheet] = faces
                priority[sheet].update(faces)
    original_faces = defaultdict(Counter)
    original_pairs = defaultdict(Counter)
    for (front_sheet, front), (back_sheet, back) in contact.get("original_contact_face_pairs", ()):
        for sheet, face in ((front_sheet, front), (back_sheet, back)):
            if sheet in affected and sheet in native and face in by_sheet[sheet]:
                original_faces[sheet][face] += 1
                priority.setdefault(sheet, Counter())
        if front_sheet == back_sheet and front in original_faces[front_sheet] and back in original_faces[front_sheet]:
            original_pairs[front_sheet][front, back] += 1
    directional_priority = defaultdict(Counter)
    for row in (directional or {}).get("witnesses", ()):
        sheet = row["source_sheet_ids"][0]
        if sheet in native:
            directional_priority[sheet].update(set(row["foreground_source_faces"]) & by_sheet[sheet])
    for sheet, faces in directional_priority.items():
        if faces:
            priority[sheet].update(faces)
    headroom = _fresh_source_headroom(sheet_flow, by_sheet) if priority else None
    triangles = defaultdict(list)
    owners = defaultdict(list)
    sheet_keys = tuple(map(min, surface.sheets))
    for triangle, native_triangle in zip(surface.contact_triangles, surface.contact_owners, strict=True):
        face = surface.layout.owners[native_triangle]
        sheet = sheet_keys[surface.sheet_by_face[face]]
        if sheet in priority:
            triangles[sheet].append(triangle)
            owners[sheet].append(face)

    plans, report = {}, []
    for sheet in sorted(priority, key=lambda s: (-directional_priority[s].total(), -priority[s].total(), s))[:3]:
        if checkpoint:
            checkpoint("Selecting indexed contact regions with weldable boundaries…")
        by_face = priority[sheet]
        visible = directional_priority[sheet]
        originals = original_faces[sheet]
        ranked = tuple(sorted(by_face.keys() | originals.keys(),
                              key=lambda face: (-visible[face], -originals[face], -by_face[face], face)))
        previous = native[sheet].get("regional_repair") or {}
        required = set(previous.get("regional_exact_source_faces", ())) if previous.get("status") == "applied" else set()
        local_triangles, local_owners = triangles[sheet], owners[sheet]
        opens = _boundary_cycles(local_triangles)
        rim_vertices = {vertex for opening in opens for vertex in opening}
        rim_witnesses = {owner for triangle, owner in zip(local_triangles, local_owners, strict=True)
                         if (owner in visible or owner in originals) and rim_vertices.intersection(triangle)}
        old_area = old_triangles = 0
        if headroom is not None:
            row = native[sheet]
            old_area = row["area"] - row["native_source_area"]
            old_triangles = row["source_triangles"] - row["native_source_triangles"]
        # Nearby but unwelded surfaces never contribute a neighbor to this graph.
        beside = defaultdict(set)
        for uses in _edge_faces(local_triangles).values():
            if len(uses) == 2:
                a, b = (local_owners[index] for index in uses)
                beside[a].add(b)
                beside[b].add(a)
        pairs = paired_sides[sheet]
        trials = [ranked, tuple(originals)] if originals else []
        trials.extend(ranked[:n] for n in (64, 24, 12, 6, 3))
        for (first, second), _ in pairs.most_common(4):
            trials.append((*first, *second))
        for face in ranked[:4]:
            trials.extend(((face, *sorted(set(by_face) & beside[face])), (face,)))
        best = None
        rejection = None
        for selected in dict.fromkeys(tuple(sorted(group)) for group in trials if group):
            try:
                limits = {}
                if headroom is not None:
                    area, triangle_count = headroom
                    openings = set(selected) & rim_witnesses
                    limit = old_area + area
                    limits.update(maximum_area_world=limit if openings else min(limit, .15 * native[sheet]["area"]),
                                  maximum_exact_triangles=old_triangles + triangle_count,
                                  opening_witnesses=openings)
                plan = plan_regional_rebuild(surface.contact_points, local_triangles, local_owners,
                                             required | set(selected), rings=1, **limits)
                cuts = {_edge(a, b) for ring in plan.cut_rings for a, b in _ordered_edges(ring)}
                faces = set(selected)
                if any(cuts.intersection(_edge(a, b) for a, b in _ordered_edges(tri))
                       for tri, owner in zip(local_triangles, local_owners) if owner in faces):
                    raise ValueError("A measured contact side would lie against a new weld edge.")
            except ValueError as error:
                rejection = str(error)
                continue
            exact = tuple(sorted({local_owners[i] for i in plan.exact_faces}))
            hits = sum(by_face[owner] for owner in exact)
            exposed = sum(visible[owner] for owner in exact)
            exact_faces = set(exact)
            paired = sum(count for (first, second), count in pairs.items()
                         if any(a != b for a in exact_faces.intersection(first)
                                for b in exact_faces.intersection(second)))
            preserved = sum(count for (a, b), count in original_pairs[sheet].items()
                            if a in exact_faces and b in exact_faces)
            original_hits = sum(originals[face] for face in exact)
            score = (-exposed, -preserved, -original_hits, -paired, -hits, len(plan.exact_faces), exact)
            if best is None or score < best[0]:
                best = score, plan.exact_area_world, tuple(sorted(limits.get("opening_witnesses", ())))
        row = dict(source_sheet_id=sheet, witnessed_faces=len(by_face), side_observations=by_face.total(),
                   paired_observations=pairs.total(),
                   directional_observations=visible.total(), original_side_observations=originals.total(),
                   original_pair_observations=original_pairs[sheet].total())
        if best is None:
            row.update(status="declined", reason=rejection or "No original side could be selected.")
        else:
            (exposed, preserved, original_hits, paired, hits, count, exact), exact_area, opening_witnesses = best
            plans[sheet] = exact
            row.update(status="planned", exact_source_triangles=count, covered_side_observations=-hits,
                       exact_source_faces=exact, covered_directional_observations=-exposed,
                       covered_paired_observations=-paired,
                       covered_original_side_observations=-original_hits, covered_original_pair_observations=-preserved,
                       exact_area_world=exact_area, opening_witnesses=opening_witnesses)
            if headroom is not None:
                headroom = max(0., headroom[0] - max(0., exact_area - old_area)), headroom[1] - max(0, count - old_triangles)
                row.update(remaining_fresh_area_world=headroom[0], remaining_fresh_source_triangles=headroom[1])
        report.append(row)
    return plans, tuple(report)


def _pin_cut(source_points, source_ring, target_points, target_ring):
    source = [source_points[v] for v in source_ring]
    count = len(target_ring)
    target = [target_points[v] for v in target_ring]
    starts = sorted(range(count), key=lambda i: (dist(source[0], target[i]), i))[:3]
    candidates = []
    for start in starts:
        for direction in (1, -1):
            order = [(start + direction * i) % count for i in range(count)]
            locations = [target[i] for i in order]
            slots, cost = _ordered_slots(source, locations)
            if isfinite(cost):
                candidates.append((cost, order, slots, locations))
    if not candidates:
        raise ValueError("The native cut has too few vertices for the original corners.")
    _, order, slots, positions = min(candidates)
    vertices = [target_ring[i] for i in order]
    vertices.append(vertices[0])
    distances = _arc_lengths(positions + positions[:1])
    slots.append(count)
    chains, corners = {}, {}
    movement = 0.
    for i, (first, last) in enumerate(zip(slots, slots[1:])):
        a, b = source_ring[i], source_ring[(i + 1) % len(source_ring)]
        subpath = vertices[first:last + 1]
        length = distances[last] - distances[first]
        if length <= 0. or dist(source_points[a], source_points[b]) <= 0.:
            raise ValueError("An indexed cut contains a collapsed edge.")
        corners[a] = subpath[0]
        for slot, vertex in enumerate(subpath[:-1], first):
            t = (distances[slot] - distances[first]) / length
            new_point = _interpolate(source_points[a], source_points[b], t)
            movement = max(movement, dist(target_points[vertex], new_point))
            target_points[vertex] = new_point
        chains[_edge(a, b)] = tuple(subpath if a < b else reversed(subpath))
    return chains, corners, movement


def _match_cuts(points, triangles, plan, target_points, target_faces, checkpoint, bridges=None):
    source_rings = _boundary_cycles([triangles[i] for i in plan.exterior_faces])
    target_rings = _boundary_cycles(target_faces)
    if len(source_rings) != len(target_rings):
        raise ValueError("Native remeshing changed the number of original openings and artificial cuts.")
    source_cycles = [[points[v] for v in ring] for ring in source_rings]
    target_cycles = [[target_points[v] for v in ring] for ring in target_rings]
    ranking = sorted((_rim_distance(a, b) + _rim_distance(b, a), i, j)
                     for i, a in enumerate(source_cycles) for j, b in enumerate(target_cycles))
    cut_keys = {frozenset(row) for row in plan.cut_rings}
    mapped_source, mapped_target = set(), set()
    matched = []
    for _, i, j in ranking:
        if i in mapped_source or j in mapped_target:
            continue
        mapped_source.add(i)
        mapped_target.add(j)
        source_ring, target_ring = source_rings[i], target_rings[j]
        is_cut = frozenset(source_ring) in cut_keys
        if is_cut:
            missing = len(source_ring) - len(target_ring)
            if missing > min(96, 3 * len(target_ring)):
                raise ValueError("The native cut has too few vertices to anchor the indexed source corners.")
            if missing > 0:
                if bridges is not None:
                    raise ValueError("Anchoring the original corners would split a retained rim edge.")
                target_ring = _refine_opening_rim(target_points, target_faces, target_ring, len(source_ring), checkpoint)
        matched.append((source_ring, list(target_ring), is_cut))
    parity_edits = (_conform_cut_parity(triangles, plan, matched, target_points, target_faces, checkpoint)
                    if bridges is None else 0)
    chains, corners, cut_vertices = {}, {}, set()
    maximum_movement = 0.
    for source_ring, target_ring, is_cut in matched:
        if not is_cut:
            continue
        if checkpoint:
            checkpoint("Pinning an exact regional cut to its indexed original corners…")
        raw_ring = target_ring
        if bridges is not None:
            first = len(target_points)
            target_ring = list(range(first, first + len(raw_ring)))
            target_points.extend(target_points[vertex] for vertex in raw_ring)
        added_chains, added_corners, shift = _pin_cut(points, source_ring, target_points, target_ring)
        if bridges is not None:
            if shift == 0.:
                del target_points[first:]
                original = dict(zip(target_ring, raw_ring, strict=True))
                added_chains = {edge: tuple(original[v] for v in chain) for edge, chain in added_chains.items()}
                added_corners = {v: original[target] for v, target in added_corners.items()}
                target_ring = raw_ring
            else:
                bridges.append(dict(zip(raw_ring, target_ring, strict=True)))
        chains.update(added_chains)
        corners.update(added_corners)
        cut_vertices.update(target_ring)
        maximum_movement = max(maximum_movement, shift)
    return chains, corners, cut_vertices, maximum_movement, parity_edits


def _rim_strip(faces, rings, first, last, limit):
    """Find a shortest native face strip between two disjoint boundary sets."""
    incidence = _edge_faces(faces)
    first_edges = {_edge(a, b): index for index in sorted(first) for a, b in _ordered_edges(rings[index])}
    last_edges = {_edge(a, b): index for index in sorted(last) for a, b in _ordered_edges(rings[index])}
    reached = {}
    queue = deque()
    for edge in sorted(first_edges):
        owner, = incidence[edge]
        if owner not in reached:
            reached[owner] = None, edge, 1
            queue.append(owner)
    while queue:
        face = queue.popleft()
        _, entrance, length = reached[face]
        for a, b in _ordered_edges(faces[face]):
            edge = _edge(a, b)
            if edge in last_edges:
                strip = [(face, entrance, edge)]
                rim_last = last_edges[edge]
                previous = reached[face][0]
                while previous is not None:
                    face, edge = previous, entrance
                    previous, entrance, _ = reached[face]
                    strip.append((face, entrance, edge))
                return strip[::-1], first_edges[entrance], rim_last
            for neighbor in incidence[edge]:
                if neighbor not in reached and length < limit:
                    reached[neighbor] = face, edge, length + 1
                    queue.append(neighbor)
    raise ValueError("An odd native regional rim has no bounded conforming route to another opening.")


def _split_rim_strip(points, faces, strip):
    split_edges = {edge for _, first, second in strip for edge in (first, second)}
    inserted = {}
    for a, b in sorted(split_edges):
        inserted[a, b] = len(points)
        points.append(_interpolate(points[a], points[b], .5))
    for owner, first, second in strip:
        splits = {edge: inserted[edge] for edge in (first, second)}
        a, b, c, d = faces[owner]
        normal = _area_normal(points, faces[owner])
        alternatives = [((a, c), ((a, b, c), (a, c, d))), ((b, d), ((a, b, d), (b, c, d)))]
        valid = [(dist(points[diagonal[0]], points[diagonal[1]]), diagonal, triangles)
                 for diagonal, triangles in alternatives
                 if all(_dot(normal, _area_normal(points, triangle)) > 0. for triangle in triangles)]
        if not valid:
            raise ValueError("A native collar quad is folded and cannot transport cut parity.")
        _, diagonal, native_triangles = min(valid)
        first_triangle = native_triangles[0]
        if sum(_edge(x, y) in splits for x, y in _ordered_edges(first_triangle)) % 2 == 0:
            splits[_edge(*diagonal)] = len(points)
            points.append(_interpolate(points[diagonal[0]], points[diagonal[1]], .5))
        replacement = []
        for triangle in native_triangles:
            paths = [(x, splits[_edge(x, y)], y) if _edge(x, y) in splits else (x, y)
                     for x, y in _ordered_edges(triangle)]
            replacement.extend(_quad_triangle([points[v] for v in triangle], paths, points))
        faces[owner] = replacement[0]
        faces.extend(replacement[1:])
    return inserted


def _conform_cut_parity(triangles, plan, matches, points, faces, checkpoint):
    patch = [triangles[i] for i in plan.exact_faces]
    rings = [target_ring for _, target_ring, _ in matches]
    patch_incidence = _edge_faces(patch)
    component_of = {face: index for index, component in enumerate(connected_sheets(patch)) for face in component}
    groups, real_openings = defaultdict(set), set()
    for i, (source, _, is_cut) in enumerate(matches):
        if is_cut:
            owner, = patch_incidence[_edge(source[0], source[1])]
            groups[component_of[owner]].add(i)
        else:
            real_openings.add(i)
    odd = {key for key, group in groups.items() if sum(len(rings[i]) for i in group) % 2}
    edits, limit = 0, max(12, min(48, len(faces) // 12))
    while odd:
        if checkpoint:
            checkpoint("Balancing odd indexed cut perimeters through a local quad collar…")
        current = min(odd)
        partners = set().union(real_openings, *(groups[key] for key in sorted(odd - {current})))
        strip, start, end = _rim_strip(faces, rings, groups[current], partners, limit)
        inserted = _split_rim_strip(points, faces, strip)
        for rim, edge in ((start, strip[0][1]), (end, strip[-1][2])):
            ring = rings[rim]
            after = next(i for i, (a, b) in enumerate(_ordered_edges(ring)) if _edge(a, b) == edge)
            ring.insert(after + 1, inserted[edge])
        edits += len(strip)
        odd.remove(current)
        odd.difference_update(key for key, group in groups.items() if end in group)
    return edits


def _balance_parity(patch_triangles, chains, *, fixed_boundary=None):
    """Toggle internal edge midpoints so every exact face has an even rim."""
    adjacency = defaultdict(list)
    incidence = _edge_faces(patch_triangles)
    odd = [sum(len(chains[_edge(a, b)]) - 1 for a, b in zip(face, face[1:] + face[:1])) % 2
           for face in patch_triangles]
    for edge, linked in incidence.items():
        if len(linked) == 2:
            a, b = linked
            adjacency[a].append((b, edge))
            adjacency[b].append((a, edge))
    parent = {}
    opening_edits = 0
    for root in range(len(patch_triangles)):
        if root in parent:
            continue
        parent[root] = None
        stack = [root]
        for face in stack:
            for neighbor, edge in adjacency[face]:
                if neighbor not in parent:
                    parent[neighbor] = face, edge
                    stack.append(neighbor)
        if fixed_boundary is not None and sum(odd[face] for face in stack) % 2:
            openings = sorted((face, edge) for face in stack for a, b in _ordered_edges(patch_triangles[face])
                              if len(incidence[edge := _edge(a, b)]) == 1 and edge not in fixed_boundary
                              and len(chains[edge]) == 3)
            if openings:
                face, edge = openings[0]
                chain = chains[edge]
                # This midpoint lies on a physical opening fully inside the patch.
                # Removing it leaves the exact opening contour and stitched cut intact.
                chains[edge] = chain[0], chain[-1]
                odd[face] ^= 1
                opening_edits += 1
        for face in reversed(stack[1:]):
            if odd[face]:
                previous, edge = parent[face]
                chain = chains[edge]
                chains[edge] = chain[0], chain[-1]
                odd[previous] ^= 1
        if odd[root]:
            raise ValueError("An exact regional component has an odd native cut perimeter; retry the exterior mesh.")
    return opening_edits


def _quad_triangle(source, edge_paths, output):
    boundary = tuple(v for path in edge_paths for v in path[:-1])
    centre = tuple(fsum(coordinates) / 3. for coordinates in zip(*source))
    if all(len(path) == 3 for path in edge_paths):
        middle = len(output)
        output.append(centre)
        return [(boundary[i], boundary[i + 1], middle, boundary[i - 1]) for i in (0, 2, 4)]
    if len(boundary) < 4 or len(boundary) % 2:
        raise ValueError("The exact regional triangle does not have an even quad rim.")
    # A strictly convex inner polygon avoids three collinear corners, including
    # where the exterior puts several native vertices on one original edge.
    radius = .6 * min(_segment_distance(centre, a, b) for a, b in zip(source, source[1:] + source[:1]))
    if radius <= 0.:
        raise ValueError("The regional patch contains a degenerate source triangle.")
    first = len(output)
    output.extend(_interpolate(centre, output[v], radius / dist(centre, output[v])) for v in boundary)
    inner = tuple(range(first, len(output)))
    quads = [(a, boundary[(i + 1) % len(boundary)], inner[(i + 1) % len(inner)], inner[i])
             for i, a in enumerate(boundary)]
    best = None
    for offset in range(0, len(inner), 2):
        cycle = inner[offset:] + inner[:offset]
        fan = [(cycle[0], cycle[i], cycle[i + 1], cycle[i + 2]) for i in range(1, len(cycle) - 2, 2)]
        score = (sum(quad_is_distorted([output[v] for v in face]) for face in fan), offset)
        if best is None or score < best[0]:
            best = score, fan
    return quads + best[1]


def _ordered_edges(face):
    return zip(face, face[1:] + face[:1])


def _area_normal(points, face):
    origin = points[face[0]]
    rays = [_subtract(points[v], origin) for v in face[1:]]
    return tuple(map(fsum, zip(*(_cross(a, b) for a, b in zip(rays, rays[1:])))))


def _retained_face_owners(source_points, triangles, owners, points, faces, scopes, checkpoint):
    import numpy as np

    from maya_retopology_global_transfer import _closest_rows

    surface = np.asarray(source_points)[np.asarray(triangles)]
    lower, upper = surface.min(axis=1), surface.max(axis=1)
    normals = np.cross(surface[:, 1] - surface[:, 0], surface[:, 2] - surface[:, 0])
    lengths = np.linalg.norm(normals, axis=1)
    by_owner = defaultdict(list)
    for index, owner in enumerate(owners):
        by_owner[owner].append(index)
    memberships = {scope: np.array(sorted(i for owner in scope for i in by_owner[owner]), dtype=np.intp)
                   for scope in set(scopes)}
    locations = np.asarray(points)[np.asarray(faces)]
    centres = locations.mean(axis=1)
    corners = locations - centres[:, None]
    directions = np.cross(corners, np.roll(corners, -1, axis=1)).sum(axis=1)
    for i, (scope, centre, direction) in enumerate(zip(scopes, centres, directions, strict=True)):
        if checkpoint and i % 128 == 0:
            checkpoint("Matching retained quads to their original sides before cutting…")
        indices = memberships[scope]
        aligned = indices[(normals[indices] @ direction) > lengths[indices] * np.linalg.norm(direction) * .25]
        boxes = np.linalg.norm(np.maximum(np.maximum(lower[aligned] - centre, centre - upper[aligned]), 0.), axis=1)
        order = np.argsort(boxes, kind="stable")
        best = float("inf"), -1
        for start in range(0, len(order), 24):
            if boxes[order[start]] > best[0]:
                break
            batch = aligned[order[start:start + 24]]
            _, errors = _closest_rows(np.broadcast_to(centre, (len(batch), 3)), surface[batch])
            best = min(best, min((float(error), int(index)) for error, index in zip(errors, batch, strict=True)))
        yield owners[best[1]] if best[1] >= 0 else None


def _matched_physical_rims(source_points, triangles, points, faces):
    """Match the prior sheet's actual openings before any new cuts are made."""
    available = list(_boundary_cycles(faces))
    source_rims = _boundary_cycles(triangles)
    if len(source_rims) != len(available):
        raise ValueError("The prior sheet has different physical openings.")
    for rim in source_rims:
        reference = [source_points[v] for v in rim]
        spacing = median(dist(reference[a - 1], point) for a, point in enumerate(reference))
        span = dist(tuple(map(min, zip(*reference))), tuple(map(max, zip(*reference))))
        tolerance = max(1e-9, min(span * .02, spacing * .25))
        matches = []
        for candidate in available:
            contour = [points[v] for v in candidate]
            if dist(reference[0], contour[0]) > span + tolerance:
                continue
            if max(_rim_distance(reference, contour), _rim_distance(contour, reference)) <= tolerance:
                matches.append(candidate)
        if len(matches) != 1:
            raise ValueError("An original physical opening cannot be matched uniquely to the retained sheet.")
        match, = matches
        available.remove(match)
        yield frozenset(rim), frozenset(match)


def stitch_retained_exterior(points, triangles, owners, plan, target_points, target_quads, *,
                             target_scopes=None, checkpoint=None):
    """Replace a bounded indexed cut while preserving every retained quad and its positions."""
    target_quads = [tuple(face) for face in target_quads]
    original_scope = frozenset(owners)
    scopes = [original_scope] * len(target_quads) if target_scopes is None else target_scopes
    selected = {owners[i] for i in plan.exact_faces}
    assigned = _retained_face_owners(points, triangles, owners, target_points, target_quads, scopes, checkpoint)
    cut = {i for i, owner in enumerate(assigned) if owner in selected}
    retained_rims = {frozenset(rim) for rim in _boundary_cycles([triangles[i] for i in plan.exterior_faces])}
    vertex_faces = defaultdict(set)
    for i, quad in enumerate(target_quads):
        for vertex in quad:
            vertex_faces[vertex].add(i)
    kept_opening_faces = set()
    for source, result in _matched_physical_rims(points, triangles, target_points, target_quads):
        fan = set().union(*(vertex_faces[vertex] for vertex in result))
        if source in retained_rims:
            kept_opening_faces.update(fan)
        else:
            cut.update(fan)
    neighborhood = defaultdict(set)
    for linked in _edge_faces(target_quads).values():
        for face in linked:
            neighborhood[face].update(linked)
    limit = max(4, min(600, len(target_quads) * 15 // 100))
    error = "No matching cut leaves a bounded retained exterior."
    if not cut:
        raise ValueError("No prior quad belongs to the witnessed original region.")
    for removed in (cut, cut | {j for i in cut for j in neighborhood[i]}):
        if len(removed) > limit or kept_opening_faces & removed or (target_scopes is not None
                and any(len(scopes[i]) == 1 for i in removed)):
            continue
        kept = [i for i in range(len(target_quads)) if i not in removed]
        try:
            weld = weld_regional_quads(points, triangles, owners, plan, target_points,
                                       [target_quads[i] for i in kept], checkpoint=checkpoint,
                                       retained_scopes=[scopes[i] for i in kept])
        except ValueError as issue:
            error = str(issue)
            continue
        weld.quality.update(regional_previous_quads=len(target_quads), regional_removed_previous_quads=len(removed))
        return weld
    raise ValueError(error)


def weld_regional_quads(points, triangles, source_polygon_ids, plan, remeshed_points, remeshed_quads, *,
                        checkpoint=None, retained_scopes=None):
    """Conform a valid exterior quad result to the original cut and weld exact quads."""
    owners = tuple(source_polygon_ids)
    if len(owners) != len(triangles):
        raise ValueError("Regional source polygon ownership changed between planning and assembly.")
    output = [tuple(point) for point in remeshed_points]
    exterior = [tuple(face) for face in remeshed_quads]
    if (not exterior or any(len(face) != 4 or len(set(face)) != 4 for face in exterior)
            or len(list(connected_sheets(exterior))) != 1):
        raise ValueError("Regional welding requires a single quad exterior.")
    exterior_source = [triangles[i] for i in plan.exterior_faces]
    if _euler(exterior) != _euler(exterior_source):
        raise ValueError("Native remeshing changed the topology of the regional exterior.")
    bridges = [] if retained_scopes is not None else None
    chains, mapped, cut_vertices, shift, parity_edits = _match_cuts(
        points, triangles, plan, output, exterior, checkpoint, bridges)
    if not chains:
        raise ValueError("The native exterior did not retain an indexed regional cut.")
    exterior_snapshot = list(exterior)
    cut_incidence = _edge_faces(exterior_snapshot)
    for i, face in enumerate(exterior_snapshot):
        if not cut_vertices.intersection(face):
            continue
        if _face_area(output, face) <= 0.:
            raise ValueError("An exactly pinned regional cut collapsed an adjacent exterior quad.")
        if i < len(remeshed_quads) and face == tuple(remeshed_quads[i]):
            if _dot(_area_normal(output, face), _area_normal(remeshed_points, face)) <= 0.:
                raise ValueError("An exactly pinned regional cut reversed an adjacent exterior quad.")

    patch_triangles = [tuple(triangles[i]) for i in plan.exact_faces]
    for vertex in sorted({v for face in patch_triangles for v in face} - mapped.keys()):
        mapped[vertex] = len(output)
        output.append(tuple(points[vertex]))
    cut_chains = tuple(chains.values())
    fixed = set(chains) if bridges is not None else None
    for edge in sorted(_edge_faces(patch_triangles)):
        if edge not in chains:
            a, b = edge
            chains[edge] = mapped[a], len(output), mapped[b]
            output.append(_interpolate(points[a], points[b], .5))
    opening_edits = _balance_parity(patch_triangles, chains, fixed_boundary=fixed)
    source_scope = frozenset(owners[i] for i in plan.exterior_faces)
    scopes = ([source_scope] * len(exterior) if retained_scopes is None
              else [source_scope.intersection(scope) for scope in retained_scopes])
    if len(scopes) != len(exterior) or any(not scope for scope in scopes):
        raise ValueError("A retained quad lost its original source scope.")
    bridge_quads = []
    if bridges:
        inner_to_edge = {_edge(a, b): edge for edge, chain in chains.items()
                         for a, b in zip(chain, chain[1:])}
        original_incidence = _edge_faces(triangles)
        for bridge in bridges:
            for a, b in _ordered_edges(tuple(bridge)):
                inside_a, inside_b = bridge[a], bridge[b]
                owner, = cut_incidence[_edge(a, b)]
                if (a, b) not in _ordered_edges(exterior[owner]):
                    a, b, inside_a, inside_b = b, a, inside_b, inside_a
                quad = b, a, inside_a, inside_b
                if (quad_is_distorted([output[vertex] for vertex in quad])
                        or _dot(_area_normal(output, exterior[owner]), _area_normal(output, quad)) <= 0.):
                    raise ValueError("The retained and source rims would form a collapsed or reversed quad collar.")
                edge = inner_to_edge[_edge(inside_a, inside_b)]
                bridge_quads.append(quad)
                scopes.append(frozenset(owners[index] for index in original_incidence[edge]))
        cut_incidence = _edge_faces(exterior + bridge_quads)
    exact_quads = []
    for original, triangle in zip(plan.exact_faces, patch_triangles):
        if checkpoint and original % 32 == 0:
            checkpoint("Quadrangulating the regional patch inside the original source triangles…")
        paths = [chains[_edge(a, b)] if a < b else chains[_edge(a, b)][::-1] for a, b in _ordered_edges(triangle)]
        source = [points[v] for v in triangle]
        patch = _quad_triangle(source, paths, output)
        covered = fsum(_face_area(output, face) for face in patch)
        if not isclose(covered, _face_area(points, triangle), rel_tol=1e-8, abs_tol=1e-12):
            raise ValueError("An exact regional quad patch did not cover its native triangle.")
        exact_quads.extend(patch)
        scopes.extend([frozenset((owners[original],))] * len(patch))

    output_faces = exterior + bridge_quads + exact_quads
    incidence = _edge_faces(output_faces)
    for chain in cut_chains:
        for a, b in zip(chain, chain[1:]):
            edge = _edge(a, b)
            outside = cut_incidence.get(edge, ())
            linked = incidence[edge]
            if len(outside) != 1 or len(linked) != 2 or linked[0] != outside[0]:
                raise ValueError("The regional cut failed to weld to a common indexed edge.")
            forward = [(a, b) in _ordered_edges(output_faces[i]) for i in linked]
            if forward[0] == forward[1]:
                raise ValueError("The welded regional cut has inconsistent face orientation.")
    if (_euler(output_faces) != _euler(triangles)
            or len(_boundary_cycles(output_faces)) != len(_boundary_cycles(triangles))
            or len(list(connected_sheets(output_faces))) != 1):
        raise ValueError("The welded sheet changed the original openings or topology.")
    used = sorted({v for face in output_faces for v in face})
    remap = {v: i for i, v in enumerate(used)}
    quality = {
        "regional_exact_source_faces": tuple(sorted({owners[i] for i in plan.exact_faces})),
        "regional_exact_source_triangles": len(plan.exact_faces),
        "regional_native_source_triangles": len(plan.exterior_faces),
        "regional_exact_area_world": plan.exact_area_world,
        "regional_native_area_world": plan.exterior_area_world,
        "regional_cut_rings": len(plan.cut_rings),
        "regional_cut_edges": sum(len(chain) - 1 for chain in cut_chains),
        "regional_parity_collar_edited_quads": parity_edits,
        "regional_native_quads": len(exterior) + len(bridge_quads),
        "regional_exact_quads": len(exact_quads),
        "regional_cut_maximum_native_vertex_shift_world": shift if bridges is None else 0.,
    }
    if bridges is not None:
        quality.update(regional_retained_native_quads=len(exterior), regional_bridge_quads=len(bridge_quads),
                       regional_bridge_width_world=shift, regional_physical_opening_parity_edges=opening_edits)
    return RegionalRebuild([output[v] for v in used], [tuple(remap[v] for v in face) for face in output_faces],
                           scopes, quality)
