"""Redistribute existing exact quad rows inside their indexed native owners."""

from collections import Counter, defaultdict
from math import fsum

import numpy as np

from aminate_bend_mesh import quad_is_distorted
from maya_retopology_exact_mixed_sheets import OwnerQuadPlan, _material_borders, _owner_plan
from maya_retopology_global_flow import _face_area, audit_global_rows
from maya_retopology_uv_contour import _seam_edges


_BOTH_DIAGONALS = np.asarray(((0, 1, 2), (0, 2, 3), (0, 1, 3), (1, 2, 3)))
_REGULAR_TURN = np.pi / 4.


def measure_exact_flow(points, faces, *, checkpoint=None):
    """Keep both face counts and physical-area coverage in the comparison."""
    distorted = tuple(i for i, face in enumerate(faces) if quad_is_distorted([points[v] for v in face]))
    areas = [_face_area(points, face) for face in faces]
    rows = audit_global_rows(points, faces, checkpoint=checkpoint)
    total = fsum(areas)
    severe = fsum(areas[i] for i in distorted)
    return dict(rows, area=total, severe_faces=len(distorted), severe_area=severe,
                severe_area_fraction=severe/total if total else 0., severe_face_ids=distorted)


def _supports(faces, owners, weights, triangles, pinned_edges):
    uses, support = defaultdict(list), {}
    opposite = defaultdict(set)
    for face_index, (face, owner, weight) in enumerate(zip(faces, owners, weights, strict=True)):
        triangle = triangles[owner]
        for i, (vertex, row) in enumerate(zip(face, weight, strict=True)):
            uses[vertex].append((face_index, i))
            current = tuple(sorted(v for v, w in zip(triangle, row, strict=True) if w > 1e-12))
            if support.setdefault(vertex, current) != current:
                raise ValueError("An output vertex has inconsistent indexed source support.")
            opposite[vertex].add(frozenset((face[i - 1], face[(i + 1) % 4])))
    passages = defaultdict(set)
    for vertex, adjacent in opposite.items():
        counts = Counter(v for pair in adjacent for v in pair)
        if len(adjacent) != 4 or len(counts) != 4 or set(counts.values()) != {2}:
            continue
        for before in counts:
            after, = counts.keys() - {v for pair in adjacent if before in pair for v in pair}
            if before < after:
                row = (before, vertex, after)
                for v in row:
                    passages[v].add(row)
    movable = {v: ids for v, ids in support.items() if len(ids) > 1 and ids not in pinned_edges}
    return uses, movable, passages


def _trials(old, support, fraction):
    identity = np.eye(len(support))
    targets = np.concatenate((identity, (identity + np.roll(identity, 1, axis=0)) * .5,
                              np.full((1, len(support)), 1 / len(support))))
    proposals = np.concatenate((old[None], (1.-fraction) * old + fraction * targets,
                                (1.-fraction*.35) * old + fraction*.35 * targets))
    return proposals


def _valid_rows(weights):
    a, b, c = np.moveaxis(weights[:, :, _BOTH_DIAGONALS, 1:], 3, 0)
    u, v = b-a, c-a
    return np.all(u[..., 0]*v[..., 1] - u[..., 1]*v[..., 0] > 1.e-12, axis=(1, 2))


def _local_severity(positions):
    edges = np.roll(positions, -1, axis=2) - positions
    length = np.sum(edges**2, axis=-1)
    shortest, longest = length.min(axis=2), length.max(axis=2)
    turn = np.sum(edges * np.roll(edges, 1, axis=2), axis=-1)**2
    corner = turn / np.maximum(length * np.roll(length, 1, axis=2), 1.e-48)
    ratio = longest / np.maximum(shortest, 1.e-48)
    # Trial barycentrics have positive turns in one affine native triangle.
    severe = (shortest < 1.e-24) | (ratio > 100.) | (corner.max(axis=2) > .883)
    quality_loss = np.maximum(corner - .50, 0.).sum(axis=2) + .20 * np.log(np.maximum(ratio / 4., 1.))
    return severe, quality_loss


def _turn_cosines(points, vertex, locations, indices):
    rows = np.repeat(points[indices][None], len(locations), axis=0)
    rows[:, indices == vertex] = locations[:, None]
    incoming, outgoing = rows[:, :, 1] - rows[:, :, 0], rows[:, :, 2] - rows[:, :, 1]
    return np.sum(incoming * outgoing, axis=2) / np.maximum(
        np.linalg.norm(incoming, axis=2) * np.linalg.norm(outgoing, axis=2), 1.e-24)


def _ring_constraints(points, loops):
    constraints = defaultdict(list)
    for ring in loops:
        ring = tuple(ring)
        triples = np.asarray(list(zip(ring[-1:] + ring[:-1], ring, ring[1:] + ring[:1], strict=True)))
        paths = points[triples]
        start, end = paths[:, 1] - paths[:, 0], paths[:, 2] - paths[:, 1]
        cosine = np.sum(start * end, axis=1) / np.maximum(
            np.linalg.norm(start, axis=1) * np.linalg.norm(end, axis=1), 1.e-24)
        turns = np.arccos(np.clip(cosine, -1., 1.))
        limits = np.minimum(np.where(turns <= _REGULAR_TURN, _REGULAR_TURN, np.pi),
                            np.maximum(np.radians(25.), turns + np.radians(5.)))
        for row, threshold in zip(triples, np.cos(limits), strict=True):
            for vertex in row:
                constraints[vertex].append((row, threshold))
    by_vertex = {}
    for vertex, items in constraints.items():
        rows, thresholds = zip(*items, strict=True)
        by_vertex[vertex] = np.asarray(rows), np.asarray(thresholds)
    return by_vertex


def _relocate_vertex(vertex, support, uses, passages, triangles, source, faces, points, weights, areas, fraction,
                     guide_constraints):
    rows, slots = map(np.asarray, zip(*uses[vertex], strict=True))
    corner_vertices = triangles[rows]
    mapped = corner_vertices[..., None] == np.asarray(support)[None, None]
    old = weights[rows[0], slots[0]] @ mapped[0]
    trial = _trials(old, support, fraction)
    locations = trial @ source[list(support)]
    candidate_rows = np.repeat(weights[rows][None], len(trial), axis=0)
    candidate_rows[:, np.arange(len(rows)), slots] = np.einsum('ts,ics->tic', trial, mapped)
    valid = _valid_rows(candidate_rows)
    if vertex in guide_constraints:
        indices, minima = guide_constraints[vertex]
        valid &= (_turn_cosines(points, vertex, locations, indices) >= minima - 1.e-12).all(axis=1)
    if not valid[1:].any():
        return False
    incident_points = np.repeat(points[faces[rows]][None], len(trial), axis=0)
    incident_points[:, np.arange(len(rows)), slots] = locations[:, None]
    severe, loss = _local_severity(incident_points)
    influence = areas[rows] / areas[rows].sum()
    # Physical area fixes the priority before trial geometry can change it.
    objective = 6. * (severe @ influence) + .24 * severe.mean(axis=1) + loss @ influence
    if passages.get(vertex):
        turns = _turn_cosines(points, vertex, locations, np.asarray(sorted(passages[vertex])))
        objective += .6 * np.mean((1. - turns)**2 + .4 * (turns < np.cos(_REGULAR_TURN)), axis=1)
    objective[~valid] = np.inf
    winner = int(objective.argmin())
    if winner == 0 or objective[winner] >= objective[0] - 1.e-9:
        return False
    points[vertex] = locations[winner]
    weights[rows, slots] = candidate_rows[winner, np.arange(len(rows)), slots]
    return True


def rebalance_exact_sheet(sheet, plan, *, sweeps=4, fixed_vertices=(), protected_edges=(), checkpoint=None):
    """Keep UV/material seam knots, artist-fixed vertices, and all original vertices pinned.

    New interior knots can move only within one original owner. A new shared
    edge knot uses the same two indexed endpoints on each side. The accepted
    result keeps face and loop IDs and is checked on both native diagonals.
    Existing guide turns below 45 degrees stay below that threshold.
    """
    if not isinstance(sweeps, int) or sweeps < 0:
        raise ValueError("Rebalance sweeps must be a nonnegative integer.")
    before = measure_exact_flow(plan.points, plan.polygons, checkpoint=checkpoint)
    if not before['severe_faces'] or not sweeps:
        return plan, dict(accepted=False, moved_vertices=0, before=before, after=before)
    old_sources, _, _ = _owner_plan(sheet, plan, checkpoint)
    pinned_edges = {tuple(sorted(edge)) for edge in protected_edges}
    pinned_edges.update(_material_borders(sheet.triangles, sheet.face_materials))
    for uv in sheet.uv_sets:
        pinned_edges |= _seam_edges(sheet.triangles, uv.triangle_corners)
    owners, original_weights = zip(*plan.origins, strict=True)
    points, weights = np.asarray(plan.points, dtype=float).copy(), np.asarray(original_weights, dtype=float).copy()
    triangles = np.asarray(sheet.triangles)[list(owners)]
    source, faces = np.asarray(sheet.points, dtype=float), np.asarray(plan.polygons)
    uses, movable, passages = _supports(plan.polygons, owners, weights, sheet.triangles, pinned_edges)
    fixed = set(fixed_vertices)
    guide_constraints = _ring_constraints(points, plan.loops)
    areas = np.asarray([_face_area(plan.points, face) for face in plan.polygons])
    moved = set()
    for sweep in range(sweeps):
        if checkpoint:
            checkpoint("Redistributing existing owner-local quad rows…")
        xyz_severe, _ = _local_severity(points[faces][None])
        priority = [(sum(areas[f] for f, _ in uses[v] if xyz_severe[0, f]), v)
                    for v in movable if v not in fixed]
        changed = set()
        for index, (_, v) in enumerate(sorted(priority, reverse=True)):
            if checkpoint and index and index % 512 == 0:
                checkpoint("Checking native partition and opposite-edge row spacing…")
            if _relocate_vertex(v, movable[v], uses, passages, triangles, source, faces, points, weights, areas,
                                .42 if sweep < 2 else .22, guide_constraints):
                changed.add(v)
        if not changed:
            break
        moved.update(changed)
    proposed = OwnerQuadPlan(tuple(map(tuple, points.tolist())), plan.polygons,
                             tuple((owner, tuple(map(tuple, row))) for owner, row in zip(
                                 owners, weights.tolist(), strict=True)),
                             plan.loops)
    after = measure_exact_flow(proposed.points, proposed.polygons, checkpoint=checkpoint)
    if (after['severe_faces'] >= before['severe_faces'] or after['severe_area'] >= before['severe_area']
            or after['global_row_area_fraction'] < before['global_row_area_fraction']
            or after['global_two_direction_row_area_fraction'] < before['global_two_direction_row_area_fraction']):
        return plan, dict(accepted=False, moved_vertices=0, before=before, after=before, rejected_trial=after)
    try:
        inherited, _, _ = _owner_plan(sheet, proposed, checkpoint)
    except ValueError as error:
        return plan, dict(accepted=False, moved_vertices=0, before=before, after=before,
                          rejected_trial=after, rejected_reason=str(error))
    if inherited != old_sources:
        return plan, dict(accepted=False, moved_vertices=0, before=before, after=before, rejected_trial=after,
                          rejected_reason="Indexed source-edge child identities changed.")
    return proposed, dict(accepted=True, moved_vertices=len(moved), before=before, after=after)
