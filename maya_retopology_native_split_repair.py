"""Replace failed native diagonals by local, exactly registered all-quad cells."""

from collections import Counter, defaultdict
from dataclasses import replace
from math import copysign, dist, fsum, isfinite, ulp

from aminate_bend_mesh import quad_is_distorted
from maya_retopology_coincident_knots import _retained_uv_layout
from maya_retopology_exact_band import _verify_feature_loops
from maya_retopology_exact_mixed_sheets import _DIAGONALS, _basis, _blend, _orient_area
from maya_retopology_global_flow import _face_area, audit_global_rows
from maya_retopology_uv_contour import _seam_edges


def _edge(a, b):
    return (a, b) if a < b else (b, a)


def _sides(ring):
    return zip(ring, ring[1:] + ring[:1], strict=True)


def _native(ring, diagonal=0):
    return tuple(tuple(ring[i] for i in slots) for slots in _DIAGONALS[diagonal])


def _quad_template(boundary, interior):
    ring = tuple((a, b, interior[(i + 1) % 4], interior[i])
                 for i, (a, b) in enumerate(_sides(boundary)))
    return (*ring, interior)


def _side(triangle, raw_weights, midpoint):
    """Fit an interior convex ring inside a triangle with a collinear rim sample."""
    quads = _quad_template((0, 1, 2, 3), (4, 5, 6, 7))
    local_mid = (1. - midpoint, 0., midpoint)
    best = None
    for rim in (.09, .14, .2, .25):
        for tip in (.09, .17, .24):
            for inner_mid in (.30, .5, .70):
                mid_height = .5 * rim
                bary = ((1., 0., 0.), (0., 1., 0.), (0., 0., 1.), local_mid,
                        (1. - 2. * rim, rim, rim), (tip, 1. - 2. * tip, tip),
                        (rim, rim, 1. - 2. * rim),
                        ((1. - inner_mid) * (1. - mid_height), mid_height, inner_mid * (1. - mid_height)))
                areas = tuple(_orient_area(tuple(bary[quad[i]] for i in triangle)) for quad in quads
                              for diagonal in _DIAGONALS for triangle in diagonal)
                if min(areas) <= 1e-12:
                    continue
                xyz = tuple(_blend(triangle, row) for row in bary)
                face_points = tuple(tuple(xyz[i] for i in quad) for quad in quads)
                severe = tuple(quad_is_distorted(row) for row in face_points)
                severe_area = fsum(_face_area(xyz, quad) for quad, bad in zip(quads, severe, strict=True) if bad)
                score = severe_area, sum(severe), -min(areas)
                if best is None or score < best[0]:
                    best = score, quads, xyz, tuple(_blend(raw_weights, row) for row in bary)
    if best is None:
        raise ValueError("The local native split has no strictly convex all-quad fill.")
    return best


def _check_partition(parent, children, weights):
    """Compare directed indexed rims and signs for both possible Maya diagonals."""
    boundary = Counter(_sides(parent))
    parent_area = fsum(_orient_area(tuple(weights[v] for v in tri)) for tri in _native(parent))
    sign = copysign(1., parent_area)
    for diagonal in range(2):
        edges, areas = Counter(), []
        for child in children:
            for tri in _native(child, diagonal):
                edges.update(_sides(tri))
                areas.append(sign * _orient_area(tuple(weights[v] for v in tri)))
        if edges - Counter({(b, a): count for (a, b), count in edges.items()}) != boundary:
            raise ValueError("The local native split changed its directed boundary.")
        absolute = abs(parent_area)
        if min(areas) <= absolute * 1e-12 or abs(fsum(areas) - absolute) > 1e-12 * absolute:
            raise ValueError("The local native split is not an oriented cover of its registered owner.")


def _patch_strands(quads, outer):
    """Trace the across-face strands between the four untouched outside edges."""
    continuation = defaultdict(set)
    for quad in quads:
        edges = tuple(_edge(*side) for side in _sides(quad))
        for a, b in zip(edges[:2], edges[2:], strict=True):
            continuation[a].add(b)
            continuation[b].add(a)
    if any(len(others) != (1 if edge in outer else 2) for edge, others in continuation.items()):
        raise ValueError("Local native split found a disconnected interior quad strand.")
    pending, pairs = set(outer), []
    while pending:
        start = min(pending)
        pending.remove(start)
        previous, current = start, next(iter(continuation[start]))
        while current not in outer:
            previous, current = current, next(iter(continuation[current] - {previous}))
        pending.remove(current)
        pairs.append((start, current))
    return tuple(pairs)


def _registered_side(points, triangle, samples, raw_points, raw_triangles):
    raw = samples[0][0]
    if type(raw) is not int or not 0 <= raw < len(raw_triangles) or any(
           other != raw or len(row) != 3 or not all(isfinite(w) and -2e-15 <= w <= 1. + 2e-15 for w in row)
           or abs(fsum(row) - 1.) > 2e-15 for other, row in samples):
        raise ValueError("A failed native triangle is missing one exact raw owner.")
    corners = tuple(raw_points[i] for i in raw_triangles[raw])
    weights = tuple(row for _, row in samples)
    triangle_points = tuple(points[v] for v in triangle)
    tolerance = 32 * ulp(max(abs(axis) for p in corners for axis in p))
    if (not _orient_area(weights) or any(dist(p, _blend(corners, row)) > tolerance
                                          for p, row in zip(triangle_points, weights, strict=True))):
        raise ValueError("A failed native triangle does not match its registered source geometry.")
    return raw, weights, triangle_points


def _parent_samples(plan, face):
    if face not in plan.required_native_splits:
        return plan.exact_corner_sources[face]
    samples = {v: sample for tri, rows in zip(plan.native_triangles_by_quad[face], plan.native_corner_sources[face],
                                             strict=True) for v, sample in zip(tri, rows, strict=True)}
    return tuple(samples[v] for v in plan.polygons[face])


def repair_required_native_splits(plan, failed_faces, *, raw_points, raw_triangles, raw_polygon_owners,
                                  source_uv_sets=(), checkpoint=None):
    """Return a revised ExactMixedSheets from evaluated failed mandatory face IDs.

    The raw arrays use the same coordinate frame and Maya triangle order as the
    original planner. Old vertex IDs, successful faces and all exterior edges
    remain in place. Each failed quad becomes ten owner-internal quads. Its two
    former native sides share only their explicit two-edge diagonal. Rows that
    encounter a new pole are enumerated and excluded from the certified loops.
    """
    failed = frozenset(failed_faces)
    if not failed:
        return plan
    if not failed <= plan.required_native_splits:
        raise ValueError("Local repair needs evaluated failures of mandatory native splits.")
    if (len(raw_triangles) != len(raw_polygon_owners) or
            tuple(uv.name for uv in source_uv_sets) != tuple(uv.name for uv in plan.uv_sets)):
        raise ValueError("Local repair needs the indexed original face and UV layouts.")

    points, quads = list(plan.points), list(plan.polygons)
    owners, sheets, materials = (list(rows) for rows in (plan.source_faces_by_result_face,
                                                        plan.sheet_by_face, plan.face_materials))
    native, by_native = list(plan.native_triangles_by_quad), list(plan.native_corner_sources)
    singleton, inherited = dict(plan.exact_corner_sources), dict(plan.inherited_raw_edges)
    old_samples = samples = parents = None
    if source_uv_sets:
        old_samples = tuple(_parent_samples(plan, face) for face in range(len(quads)))
        samples = list(old_samples)
        parents = list(range(len(quads)))
    ring_by_vertex = {v: index for index, loop in enumerate(plan.loops) for v in loop}
    lost, repaired, edited_sheets = set(), [], set()
    for face in sorted(failed):
        if checkpoint:
            checkpoint("Repairing failed native diagonals without changing the surrounding quad edges…")
        a, b, c, d = ring = quads[face]
        pair = ((a, b, c), (c, d, a))
        input_weights = tuple(tuple(by_native[face][i][native[face][i].index(v)] for v in side)
                              for i, side in enumerate(pair))
        left, right = tuple(_registered_side(points, tri, registration, raw_points, raw_triangles)
                            for tri, registration in zip(pair, input_weights, strict=True))
        if frozenset(raw_polygon_owners[side[0]] for side in (left, right)) != owners[face]:
            raise ValueError("The failed diagonal has incorrect source polygon ownership.")
        a_key, c_key = (_basis(raw_triangles[left[0]], left[1][i]) for i in (0, 2))
        if (a_key, c_key) != tuple(_basis(raw_triangles[right[0]], right[1][i]) for i in (2, 0)):
            raise ValueError("The failed diagonal joins distinct indexed source sides.")

        trials = []
        for fraction in (.5, .35, .65):
            parts = _side(left[2], left[1], fraction), _side(right[2], right[1], 1. - fraction)
            score = (sum(part[0][0] for part in parts), sum(part[0][1] for part in parts),
                     max(part[0][2] for part in parts), abs(fraction - .5))
            trials.append((score, fraction, parts))
        _, fraction, parts = min(trials, key=lambda trial: trial[0])

        middle = len(points)
        points.append(_blend((points[a], points[c]), (1. - fraction, fraction)))
        source_indices = {v for row in (a_key, c_key) for v, _ in row}
        if len(source_indices) == 2:
            raw_edge = tuple(sorted(source_indices))
            inherited[_edge(a, middle)] = inherited[_edge(c, middle)] = raw_edge

        affected = {ring_by_vertex[v] for v in ring if v in ring_by_vertex}
        lost.update(affected)
        new_faces = []
        for side_ring, side, (_, local_quads, xyz, weights) in zip(pair, (left, right), parts, strict=True):
            boundary = (*side_ring, middle)
            indices = (*boundary, *range(len(points), len(points) + 4))
            points.extend(xyz[4:])
            children = tuple(tuple(indices[i] for i in quad) for quad in local_quads)
            _check_partition(boundary, children, dict(zip(indices, weights, strict=True)))
            for local, child in zip(local_quads, children, strict=True):
                new = len(quads) if new_faces else face
                rows = tuple((side[0], weights[i]) for i in local)
                pair_sources = _native(rows)
                owner = frozenset((raw_polygon_owners[side[0]],))
                if new == face:
                    quads[new], native[new], by_native[new], owners[new] = child, _native(child), pair_sources, owner
                    if samples is not None:
                        samples[new] = rows
                else:
                    quads.append(child)
                    native.append(_native(child))
                    by_native.append(pair_sources)
                    owners.append(owner)
                    sheets.append(sheets[face])
                    materials.append(materials[face])
                    if samples is not None:
                        samples.append(rows)
                        parents.append(face)
                singleton[new] = rows
                new_faces.append(new)
        edited_sheets.add(sheets[face])
        outside = tuple(_sides(ring))
        strands = _patch_strands([quads[i] for i in new_faces], {_edge(*side) for side in outside})
        repaired.append(dict(quad=face, source_diagonal=_edge(a, c), replacement_quads=tuple(new_faces),
                             diagonal_edges=(_edge(a, middle), _edge(c, middle)),
                             boundary_edges=outside, opposite_quad_strands=strands,
                             affected_original_ring_indices=tuple(sorted(affected))))

    loops = tuple(loop for i, loop in enumerate(plan.loops) if i not in lost)
    _verify_feature_loops(quads, loops, checkpoint)
    uv_sets = tuple(_retained_uv_layout(source, target, old_samples, samples, parents, failed)
                    for source, target in zip(source_uv_sets, plan.uv_sets, strict=True))
    if any(_seam_edges(plan.polygons, original.triangle_corners) != _seam_edges(quads, final.triangle_corners)
           for original, final in zip(plan.uv_sets, uv_sets, strict=True)):
        raise ValueError("Local native split repair changed indexed UV cut edges.")

    summaries = list(plan.quality["sheet_plans"])
    updated_sheets, loop_counts = defaultdict(list), Counter()
    sheet_by_vertex = {}
    for sheet, quad in zip(sheets, quads, strict=True):
        if sheet in edited_sheets:
            updated_sheets[sheet].append(quad)
        sheet_by_vertex.update(dict.fromkeys(quad, sheet))
    loop_counts.update(sheet_by_vertex[loop[0]] for loop in loops)
    for sheet, sheet_quads in updated_sheets.items():
        measured = audit_global_rows(points, sheet_quads, checkpoint=checkpoint)
        summaries[sheet] = dict(summaries[sheet], output_quads=len(sheet_quads), guide_loops=loop_counts[sheet],
                                regular_row_area_fraction=measured["global_row_area_fraction"],
                                severe_quads=sum(quad_is_distorted([points[v] for v in q]) for q in sheet_quads))
    required = plan.required_native_splits - failed
    evidence = dict(repairs=tuple(repaired), lost_original_ring_indices=tuple(sorted(lost)),
                    retained_original_rings=len(loops))
    quality = dict(plan.quality, output_quad_count=len(quads), required_native_split_count=len(required),
                   guide_loop_count=len(loops), sheet_plans=tuple(summaries), native_local_split_repair=evidence)
    return replace(plan, points=tuple(points), polygons=tuple(quads), source_faces_by_result_face=tuple(owners),
                   exact_corner_sources=singleton, native_triangles_by_quad=tuple(native),
                   native_corner_sources=tuple(by_native), required_native_splits=required, sheet_by_face=tuple(sheets),
                   uv_sets=uv_sets, face_materials=tuple(materials), inherited_raw_edges=tuple(inherited.items()),
                   loops=loops, quality=quality)
