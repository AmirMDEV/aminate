"""Exact, low-face-count ring corridors for already paired native strips."""

from collections import defaultdict
from dataclasses import dataclass
from fractions import Fraction
from functools import lru_cache
from itertools import product
from math import dist, fsum

from aminate_bend_mesh import _edge, quad_is_distorted
from maya_retopology_affine_uv_certificate import certify_affine_uv_cover
from maya_retopology_exact_band import _verify_feature_loops
from maya_retopology_global_flow import _edge_faces, _face_area, _face_edges, audit_global_rows
from maya_retopology_indexed_ring_refinement import _CORNERS, _lerp, _triangle_layout


_SPLITS = (((0, 1, 2), (0, 2, 3)), ((0, 1, 3), (1, 2, 3)))
_UNIFORM_LEVELS = tuple(tuple(Fraction(i, n) for i in range(1, n)) for n in (7, 8))
_END_WIDTHS = ((5, 4), (6, 4), (5, 5), (5, 6), (6, 6), (6, 3))
_TIP_LEVELS = tuple(tuple(Fraction(a, 24) + j * Fraction(24 - a - b, 24 * bands)
                          for j in range(bands + 1))
                    for bands in (3, 4) for a, b in ((3, 3), (5, 5), (3, 5), (5, 3)))
_ROW_AREA_FIELDS = ("global_row_area_fraction", "global_two_direction_row_area_fraction")


@dataclass(frozen=True)
class SparseCorridor:
    points: tuple
    polygons: tuple
    native: tuple
    vertex_origins: tuple
    source_faces: frozenset
    loops: tuple
    severe_faces: int
    severe_area: float


@dataclass(frozen=True)
class _StripGeometry:
    points: tuple
    polygons: tuple


def _basis(indices, weights):
    total = defaultdict(Fraction)
    for index, weight in zip(indices, weights, strict=True):
        if weight:
            total[index] += weight
    return tuple(sorted(total.items()))


def _close_ring(edges):
    neighbors = defaultdict(set)
    for a, b in edges:
        neighbors[a].add(b)
        neighbors[b].add(a)
    if not neighbors or any(len(row) != 2 for row in neighbors.values()):
        return ()
    start = min(neighbors)
    loop = [start, min(neighbors[start])]
    while len(loop) < len(neighbors):
        following, = neighbors[loop[-1]] - {loop[-2]}
        if following == start:
            return ()
        loop.append(following)
    return tuple(loop) if start in neighbors[loop[-1]] else ()


def _paired_quad(first, second, diagonal):
    if len(set(first + second)) != 4:
        return ()
    following = {a: b for tri in (first, second) for a, b in zip(tri, tri[1:] + tri[:1])
                 if _edge(a, b) != diagonal}
    if len(following) != 4:
        return ()
    a = min(diagonal)
    b, c = following[a], following[following[a]]
    d = following[c]
    if len({a, b, c, d}) != 4 or following[d] != a or _edge(a, c) != diagonal:
        return ()
    return a, b, c, d


def _best_matching(native, materials, uv_sets, blocked, cost):
    twins, options = defaultdict(list), defaultdict(list)
    for index, triangle in enumerate(native):
        for edge in _face_edges(triangle):
            if edge not in blocked:
                twins[edge].append(index)
    for edge, uses in twins.items():
        if len(uses) != 2:
            continue
        i, j = uses
        if materials[i] != materials[j]:
            continue
        if any(rows[i][native[i].index(v)] != rows[j][native[j].index(v)] for rows in uv_sets for v in edge):
            continue
        face = _paired_quad(native[i], native[j], edge)
        if not face:
            continue
        severe, area = cost(face)
        options[i].append((j, severe, area, face))
        options[j].append((i, severe, area, face))

    @lru_cache(maxsize=8192)
    def solve(remaining):
        if not remaining:
            return 0, 0., ()
        first = min(remaining, key=lambda v: (sum(row[0] in remaining for row in options[v]), v))
        valid = []
        for second, severe, area, face in options[first]:
            if second in remaining:
                rest = solve(remaining - {first, second})
                if rest is not None:
                    valid.append((severe + rest[0], area + rest[1], (*rest[2], (face, first, second))))
        return min(valid, default=None)

    return solve(frozenset(range(len(native))))


def _band_winner(cells, points, materials, uv_sets, blocked, checkpoint):
    patterns = (_SPLITS if len(ids) == 4 else (((0, 1, 2),),) for _, ids, _ in cells)
    cell_uv = tuple(tuple(tuple(_basis(uv[owner], bary) if uv[owner] else () for bary in weights)
                          for uv in uv_sets) for owner, _, weights in cells)

    @lru_cache(maxsize=256)
    def cost(face):
        severe = quad_is_distorted([points[v] for v in face])
        return severe, _face_area(points, face) if severe else 0.

    winner = None
    for i, pattern in enumerate(product(*patterns)):
        if checkpoint and i and not i % 128:
            checkpoint("Matching exact native triangles inside a strip corridor…")
        triangles, owners, triangle_uv = [], [], [[] for _ in uv_sets]
        for (owner, ids, _), splits, uv_by_chart in zip(cells, pattern, cell_uv, strict=True):
            for order in splits:
                tri = tuple(ids[j] for j in order)
                owners.append(owner)
                triangles.append(tri)
                for k, chart in enumerate(uv_by_chart):
                    triangle_uv[k].append(tuple(chart[j] for j in order))
        score = _best_matching(triangles, [materials[o] for o in owners], triangle_uv, blocked, cost)
        if score is not None and (winner is None or score[:2] < winner[0][:2]):
            winner = score, triangles, owners
            if score[:2] == (0, 0.):
                break
    return winner


def _weights(vertex_origin, source_triangle):
    support = dict(vertex_origin)
    return tuple(support.get(v, Fraction()) for v in source_triangle)


def build_sparse_indexed_ring_corridor(points, triangles, section_rings, segment, levels, *,
                                       materials, uv_sets=(), protected_edges=(), section_field=(), checkpoint=None):
    """Propose one conforming corridor with an explicit native 0–2 split per quad.

    The two boundary rings stay untouched. The candidate may pair across an old
    diagonal only if every indexed UV set, material, and authored edge permits
    it. An optional scalar field places interior rows on true level sets in the
    interval shared by both rims' edges. Ordered native corner weights remain
    exact against their source owner.
    The caller must resolve the actual native split after host creation.
    """
    rings = tuple(map(tuple, section_rings))
    if not 0 <= segment < len(rings) - 1 or any(not 3 <= len(ring) <= 4 for ring in rings):
        return None
    levels = (Fraction(), *map(Fraction, levels), Fraction(1))
    if not 5 <= len(levels) <= 9 or any(a >= b for a, b in zip(levels, levels[1:])):
        return None
    points, triangles = list(map(tuple, points)), tuple(map(tuple, triangles))
    materials = tuple(materials)
    uv_sets = tuple(tuple(map(tuple, uv)) for uv in uv_sets)
    if len(materials) != len(triangles) or any(len(uv) != len(triangles) for uv in uv_sets):
        raise ValueError("Strip attributes must use original native triangle order.")
    if any(len(chart) not in (0, 3) for uv in uv_sets for chart in uv):
        raise ValueError("Each mapped native triangle needs exactly three UV corner IDs.")
    layout = _triangle_layout(triangles, rings)
    scope = [(owner, side, base < tip) for owner, (side, base, tip) in enumerate(layout)
             if tip is not None and min(base, tip) == segment]
    if len(scope) != len(rings[segment]) + len(rings[segment + 1]):
        return None
    plane_levels = {}
    if section_field:
        if len(section_field) != len(points):
            raise ValueError("A strip section field needs one value per indexed source point.")
        field = tuple(map(Fraction, section_field))
        start = max(field[v] for v in rings[segment])
        end = min(field[v] for v in rings[segment + 1])
        if start >= end:
            return None
        plane_levels = {level: start + level * (end - start) for level in levels[1:-1]}
    source_faces = frozenset(owner for owner, _, _ in scope)
    protected = set(map(tuple, protected_edges))
    origins = [((vertex, Fraction(1)),) for vertex in range(len(points))]
    ids = {row: i for i, row in enumerate(origins)}

    def add(owner, bary):
        signature = _basis(triangles[owner], bary)
        if signature not in ids:
            ids[signature] = len(points)
            origins.append(signature)
            anchor = points[signature[0][0]]
            points.append(tuple(x + fsum(float(w) * (points[v][axis] - x) for v, w in signature)
                                for axis, x in enumerate(anchor)))
        return ids[signature]

    faces, native_rows, loops = [], [], []
    bad_faces, bad_area = 0, 0.
    for lower, upper in zip(levels, levels[1:]):
        cells, blocked, cross_edges = [], set(), []
        for owner, side, forward in scope:
            a, b, c = (_CORNERS[(side + i) % 3] for i in range(3))
            near, far = (lower, upper) if forward else (upper, lower)

            def on_rail(level, corner):
                if level in plane_levels:
                    triangle = triangles[owner]
                    base = field[triangle[(side + corner) % 3]]
                    tip = field[triangle[(side + 2) % 3]]
                    return (plane_levels[level] - base) / (tip - base)
                return level if forward else 1 - level

            start, end = _lerp(a, c, on_rail(near, 0)), _lerp(b, c, on_rail(near, 1))
            across, back = _lerp(b, c, on_rail(far, 1)), _lerp(a, c, on_rail(far, 0))
            rows = (start, end, across) if across == back else (start, end, across, back)
            vertices = tuple(add(owner, row) for row in rows)
            blocked.add(_edge(*vertices[:2]))
            if len(vertices) == 4:
                blocked.add(_edge(*vertices[-2:]))
            for u, v in _face_edges(vertices):
                ancestors = tuple(sorted({i for index in (u, v) for i, _ in origins[index]}))
                if ancestors in protected:
                    blocked.add(_edge(u, v))
            if upper != 1:
                cross_edges.append(tuple(add(owner, _lerp(x, c, on_rail(upper, corner)))
                                         for corner, x in enumerate((a, b))))
            cells.append((owner, vertices, rows))
        winner = _band_winner(cells, points, materials, uv_sets, blocked, checkpoint)
        if winner is None:
            return None
        score, source_native, owners = winner
        bad_faces += score[0]
        bad_area += score[1]
        for face, first, second in score[2]:
            matches = {frozenset(source_native[i]): owners[i] for i in (first, second)}
            samples = []
            for slots in _SPLITS[0]:
                vertices = tuple(face[i] for i in slots)
                owner = matches[frozenset(vertices)]
                samples.append(tuple((owner, _weights(origins[v], triangles[owner])) for v in vertices))
            faces.append(face)
            native_rows.append(tuple(samples))
        cycle = _close_ring(cross_edges)
        if cycle:
            loops.append(cycle)
    verified = []
    for loop in loops:
        try:
            _verify_feature_loops(faces, (loop,), None)
        except ValueError:
            continue
        verified.append(loop)
    if not verified:
        return None
    boundary = {edge for edge, uses in _edge_faces(faces).items() if len(uses) == 1}
    if boundary != set(_face_edges(rings[segment])) | set(_face_edges(rings[segment + 1])):
        return None
    return SparseCorridor(tuple(points), tuple(faces), tuple(native_rows), tuple(origins), source_faces,
                          tuple(verified), bad_faces, bad_area)


def _strip_segments(sheet, plan):
    if not 3 <= len(plan.section_rings[0]) <= 4 or len(plan.section_rings) > 12:
        return
    try:
        layout = _triangle_layout(sheet.triangles, plan.section_rings)
    except ValueError:
        return
    source_segments = {owner: min(base, tip) for owner, (_, base, tip) in enumerate(layout) if tip is not None}
    targets = defaultdict(list)
    for face, owners in enumerate(plan.native_source_triangles_by_quad):
        segments = {source_segments.get(owner) for owner in owners}
        if len(segments) == 1 and None not in segments:
            targets[next(iter(segments))].append(face)
    for segment, occupied in targets.items():
        severe = [plan.polygons[f] for f in occupied if quad_is_distorted([plan.points[v] for v in plan.polygons[f]])]
        yield fsum(_face_area(plan.points, face) for face in severe), segment, len(severe), tuple(occupied)


def _candidates(sheet, plan, protected, target, checkpoint):
    before, segment, bad_count, occupied = target
    old_owners = {owner for face in occupied for owner in plan.native_source_triangles_by_quad[face]}
    uneven = (tuple(Fraction(a, 32) + Fraction(i * (32 - a - b), 192) for i in range(7))
              for a, b in _END_WIDTHS)
    candidates = {}
    for levels in (*_UNIFORM_LEVELS, *uneven):
        trial = build_sparse_indexed_ring_corridor(
            sheet.points, sheet.triangles, plan.section_rings, segment, levels,
            materials=sheet.face_materials, uv_sets=[uv.triangle_corners for uv in sheet.uv_sets],
            protected_edges=protected, checkpoint=checkpoint,
        )
        if trial is None or trial.severe_area >= before or trial.source_faces != old_owners:
            continue
        key = trial.severe_faces - bad_count, len(trial.polygons) - len(occupied)
        gain = before - trial.severe_area
        if gain > candidates.get(key, (-1., None))[0] and _welded_cover(sheet, trial):
            candidates[key] = gain, trial
    return [(bad, count, area, trial, occupied) for (bad, count), (area, trial) in candidates.items()]


def _welded_cover(sheet, trial):
    source = sorted(trial.source_faces)
    index = {owner: i for i, owner in enumerate(source)}
    target, owners, materials = [], [], []
    for polygon, samples in zip(trial.polygons, trial.native, strict=True):
        for order, row in zip(_SPLITS[0], samples, strict=True):
            owner = row[0][0]
            target.append(tuple(polygon[i] for i in order))
            owners.append(index[owner])
            materials.append(sheet.face_materials[owner])
    return certify_affine_uv_cover(
        [sheet.triangles[i] for i in source], target, owners, trial.vertex_origins, {},
        [sheet.face_materials[i] for i in source], materials, uv_limit_texels=0,
    ).passed


def _unfixed_corners(face, rows, trial, sheet):
    owners = {owner for row in rows for owner, _ in row}
    if len(owners) != 1:
        return ()
    owner, = owners
    barycentrics = tuple(_weights(trial.vertex_origins[v], sheet.triangles[owner]) for v in face)
    for order in _SPLITS[1]:
        a, b, c = (barycentrics[i] for i in order)
        if (b[1] - a[1]) * (c[2] - a[2]) - (b[2] - a[2]) * (c[1] - a[1]) <= 0:
            return ()
    return tuple((owner, weights) for weights in barycentrics)


def _stitch(sheet, base, corridors):
    method, plan, _, _, by_native, loops = base
    omitted = {i for _, faces in corridors for i in faces}
    points = list(plan.points)
    polygons = [face for i, face in enumerate(plan.polygons) if i not in omitted]
    native = [row for i, row in enumerate(by_native) if i not in omitted]
    corners = [()] * len(polygons)
    lineage = {edge: edge for edge in _edge_faces(sheet.triangles)}
    for trial, _ in corridors:
        first = len(points)
        original_count = len(sheet.points)
        points.extend(trial.points[original_count:])
        index = tuple(range(original_count)) + tuple(range(first, len(points)))
        polygons.extend(tuple(index[v] for v in face) for face in trial.polygons)
        native.extend(trial.native)
        corners.extend(_unfixed_corners(face, rows, trial, sheet)
                       for face, rows in zip(trial.polygons, trial.native, strict=True))
        loops += tuple(tuple(index[v] for v in loop) for loop in trial.loops)
        for local_edge in _edge_faces(trial.polygons):
            support = tuple(sorted({v for i in local_edge for v, _ in trial.vertex_origins[i]}))
            if support in lineage:
                lineage[tuple(index[i] for i in local_edge)] = support
    edges = {edge: lineage[edge] for edge in _edge_faces(polygons) if edge in lineage}
    supported = []
    for ring in loops:
        try:
            _verify_feature_loops(polygons, (ring,), None)
        except ValueError:
            continue
        supported.append(ring)
    return method, _StripGeometry(tuple(points), tuple(polygons)), edges, tuple(corners), tuple(native), tuple(supported)


def _extend_strip_at_tip(sheet, base, protected, corridors, current, fits_budget, checkpoint):
    strip = base[1]
    final_segment = len(strip.section_rings) - 2
    terminal = next((row for row in _strip_segments(sheet, strip) if row[1] == final_segment), None)
    if terminal is None:
        return None
    _, segment, old_bad, occupied = terminal
    if any(set(occupied).intersection(faces) for _, faces in corridors):
        return None
    source_owners = {owner for face in occupied for owner in strip.native_source_triangles_by_quad[face]}
    start, end = strip.centerline[0], strip.centerline[-1]
    axis = tuple(b - a for a, b in zip(start, end, strict=True))
    field = tuple(fsum((x - a) * v for x, a, v in zip(point, start, axis, strict=True))
                  for point in sheet.points)
    required = {frozenset(ring) for ring in current[-1]} - {frozenset(strip.section_rings[-1])}
    old_areas = audit_global_rows(current[1].points, current[1].polygons, checkpoint=checkpoint)
    charts = [uv.triangle_corners for uv in sheet.uv_sets]
    best = None
    for levels in _TIP_LEVELS:
        trial = build_sparse_indexed_ring_corridor(
            sheet.points, sheet.triangles, strip.section_rings, segment, levels,
            materials=sheet.face_materials, uv_sets=charts, protected_edges=protected,
            section_field=field, checkpoint=checkpoint,
        )
        if trial is None or trial.source_faces != source_owners:
            continue
        bad, added = trial.severe_faces - old_bad, len(trial.polygons) - len(occupied)
        if not fits_budget(bad, added):
            continue
        distorted = {v for face in trial.polygons if quad_is_distorted([trial.points[i] for i in face]) for v in face}
        clean = [ring for ring in trial.loops if distorted.isdisjoint(ring)]
        priority = (len(clean), -added, -bad)
        if len(clean) < 2 or (best and priority <= best[0]) or not _welded_cover(sheet, trial):
            continue
        choice = _stitch(sheet, base, (*corridors, (trial, occupied)))
        rings = {frozenset(ring) for ring in choice[-1]}
        # Appending the last corridor preserves all earlier vertex IDs. The
        # original tip rim keeps its edges and can become a transition row.
        offset = len(current[1].points) - len(sheet.points)
        clean_rings = {frozenset(v if v < len(sheet.points) else v + offset for v in ring) for ring in clean}
        if not required <= rings or not clean_rings <= rings:
            continue
        new_areas = audit_global_rows(choice[1].points, choice[1].polygons, checkpoint=checkpoint)
        if all(new_areas[key] >= old_areas[key] - 1e-10 for key in _ROW_AREA_FIELDS):
            best = priority, choice, bad, added
    return best[1:] if best else None


def rebalance_indexed_strips(selections, *, excluded=(), checkpoint=None):
    """Choose profitable corridor replacements within the base mesh's severe-face fraction."""
    excluded = {frozenset(scope) for scope in excluded}
    eligible = [(i, sheet, selected, protected) for i, (sheet, selected, protected) in enumerate(selections)
                if selected[0] == "indexed_strips" and sheet.source_faces not in excluded]
    total = sum(len(row[1][1].polygons) for row in selections)
    limit = min(512, total // 20)
    if not eligible or limit < 48:
        return {}
    old_severe = sum(quad_is_distorted([selected[1].points[v] for v in face])
                     for _, selected, _ in selections for face in selected[1].polygons)
    proposals = []
    for index, sheet, selected, protected in eligible:
        proposals.extend((target, index, sheet, selected[1], protected)
                         for target in _strip_segments(sheet, selected[1]) if target[2])
    states = {(0, 0): (0., ())}
    for target, index, sheet, plan, protected in sorted(proposals, key=lambda row: -row[0][0])[:16]:
        options = _candidates(sheet, plan, protected, target, checkpoint)
        following = dict(states)
        for (severe, added), (score, chosen) in states.items():
            for bad, count, area, candidate, faces in options:
                new = severe + bad, added + count
                if new[1] <= limit and score + area > following.get(new, (-1., ()))[0]:
                    following[new] = score + area, (*chosen, (index, candidate, faces))
        states = following
    accepted = [(score, -added, bad, chosen) for (bad, added), (score, chosen) in states.items()
                if bad * total <= old_severe * added]
    _, negative_added, bad, best = max(accepted, key=lambda option: option[:2])
    added = -negative_added
    by_sheet = defaultdict(list)
    for index, candidate, faces in best:
        by_sheet[index].append((candidate, faces))
    result = {index: _stitch(selections[index][0], selections[index][1], rows) for index, rows in by_sheet.items()}
    # Keep the original distortion-repair allocation separate from the
    # support rows at strip tips. All changes share the severe-face limit.
    extension_limit = min(768, total * 6 // 100)

    def fits_budget(extra_bad, extra_faces):
        return (added + extra_faces <= extension_limit
                and (bad + extra_bad) * total <= old_severe * (added + extra_faces))

    extensions = []
    for index, rows in by_sheet.items():
        sheet, baseline, protected = selections[index]
        extension = _extend_strip_at_tip(sheet, baseline, protected, rows, result[index], fits_budget, checkpoint)
        if extension:
            strip = baseline[1]
            rim_edges = [edge for ring in strip.section_rings[-2:] for edge in _face_edges(ring)]
            width = fsum(dist(strip.points[a], strip.points[b]) for a, b in rim_edges) / len(rim_edges)
            # Spend the remaining faces where the unserved span is longest
            # relative to its own width, independent of object size.
            elongation = dist(*strip.centerline[-2:]) / width
            extensions.append((elongation, index, extension))
    for _, index, (choice, extra_bad, extra_faces) in sorted(extensions, key=lambda row: -row[0]):
        if fits_budget(extra_bad, extra_faces):
            result[index] = choice
            bad += extra_bad
            added += extra_faces
    row_changes = defaultdict(float)
    for index, choice in result.items():
        sheet, baseline, _ = selections[index]
        area = fsum(_face_area(sheet.points, tri) for tri in sheet.triangles)
        old, new = (audit_global_rows(row[1].points, row[1].polygons, checkpoint=checkpoint)
                    for row in (baseline, choice))
        for field in _ROW_AREA_FIELDS:
            row_changes[field] += (new[field] - old[field]) * area
    return result if all(value >= -1e-10 for value in row_changes.values()) else {}
