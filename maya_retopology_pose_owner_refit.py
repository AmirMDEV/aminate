"""Improve sampled pose quality without moving exact sheet boundaries or guide rows."""

from collections import defaultdict
from dataclasses import dataclass

from maya_retopology_exact_band import _certify_band
from maya_retopology_pose_band import _quad_metrics


@dataclass(frozen=True)
class ExactOwnerPoseRefit:
    """Candidate changes only. The host retains its face, seam and material topology."""

    points: list
    face_weights: tuple
    vertex_sources: dict
    moved_vertices: tuple
    quality: dict


_DESTINATIONS = ((1., 0., 0.), (0., 1., 0.), (0., 0., 1.),
                 (0., .5, .5), (.5, 0., .5), (.5, .5, 0.), (1/3, 1/3, 1/3))
_STEPS = (.05, .12, .25, .40, .60)


def _assess(corners, normals, np):
    severe, turns, lengths, dot_squared, products = _quad_metrics(corners, np)
    winding = np.einsum("pqji,pqi->pqj", turns, normals) > 0.
    angle = np.sqrt(dot_squared / np.maximum(products, 1e-24))
    aspect = np.sqrt(lengths.min(axis=2) / np.maximum(lengths.max(axis=2), 1e-24))
    penalty = np.sum(np.maximum(angle - .89, 0.)**2) + np.sum(np.maximum(.115 - aspect, 0.)**2)
    return winding, severe, float(penalty)


def _owner_samples(triangles, candidate, native_ids):
    native_to_local = {native: i for i, native in enumerate(native_ids)}
    if len(native_ids) != len(triangles) or len(native_to_local) != len(triangles):
        raise ValueError("Pose refitting requires unique prepared native triangle IDs.")
    ancestry = []
    for vertices, owner, samples in zip(
            candidate.quads, candidate.triangle_owners, candidate.face_weights, strict=True):
        if (len(vertices) != 4 or len(samples) != 4 or owner not in native_to_local
                or any(native != owner or len(weights) != 3 for native, weights in samples)):
            raise ValueError("Every quad corner must identify the same prepared native owner.")
        ancestry.append((native_to_local[owner], tuple(weights for _, weights in samples)))
    return ancestry


def refit_exact_owner_poses(points, triangles, candidate, *, pose_points=(), native_triangle_ids=None,
                            local_native_triangle_ids=(), maximum_controls=180, checkpoint=None):
    """Return revised owner-barycentric rows for an already exact indexed guide sheet.

    Posed samples have the prepared source-vertex order. This changes only added
    vertices strictly internal to one original native triangle. Source vertices,
    indexed boundary chains, chart sides and the supplied closed guide rows are
    fixed. Neither native diagonal may reverse in a supplied sample. The result
    cannot increase severe-quad counts in any supplied sample.

    Apply points, face weights and vertex sources together. Maya-facing users
    still verify stored points, UVs and native triangles after reconstruction.
    """
    import numpy as np

    if type(maximum_controls) is not int or maximum_controls < 0:
        raise ValueError("The pose refit control budget must be a nonnegative integer.")
    triangles = tuple(map(tuple, triangles))
    native_ids = tuple(range(len(triangles)) if native_triangle_ids is None else native_triangle_ids)
    ancestry = _owner_samples(triangles, candidate, native_ids)
    poses = np.asarray([points, *pose_points], dtype=float)
    original = np.asarray(triangles, dtype=np.intp)
    quads = np.asarray(candidate.quads, dtype=np.intp)
    target = np.asarray(candidate.points, dtype=float)
    bary = np.asarray([weights for _, weights in ancestry], dtype=float)
    owners = np.asarray([owner for owner, _ in ancestry], dtype=np.intp)
    if (not len(ancestry) or poses.ndim != 3 or poses.shape[2] != 3
            or not np.isfinite(poses).all() or not np.isfinite(target).all()
            or original.shape != (len(triangles), 3) or original.min() < 0 or original.max() >= poses.shape[1]
            or target.ndim != 2 or target.shape[1] != 3 or len(target) < poses.shape[1]
            or quads.min() < 0 or quads.max() >= len(target)
            or not np.isfinite(bary).all() or (bary < 0.).any()
            or (np.abs(bary.sum(axis=-1) - 1.) > 2e-15).any()):
        raise ValueError("The exact sheet and sampled poses need finite matching indexed geometry.")
    source = poses[:, original[owners]]
    corners = bary @ source
    normals = np.cross(source[:, :, 1] - source[:, :, 0], source[:, :, 2] - source[:, :, 0])
    scale = np.max(np.abs(source[0]), axis=1)[:, None, :]
    if (np.abs(corners[0] - target[quads]) > 16. * np.spacing(scale)).any():
        raise ValueError("The exact sheet's stored vertices disagree with their prepared owner samples.")
    incoming, initial_severe, _ = _assess(corners, normals, np)
    if not incoming.all():
        raise ValueError("A sampled pose has a collapsed or reversed native corner.")
    before = initial_severe.sum(axis=1)

    loops = tuple(row.vertices for row in candidate.guide_loops)
    protected = {v for loop in loops for v in loop}
    incidence = defaultdict(list)
    for face, quad in enumerate(candidate.quads):
        for corner, v in enumerate(quad):
            if v >= poses.shape[1] and v not in protected:
                incidence[v].append((face, corner))
    controls = []
    for v, occurrences in incidence.items():
        faces, slots = np.asarray(occurrences).T
        weights = bary[faces, slots]
        if len(faces) < 3 or np.any(owners[faces] != owners[faces[0]]) or not (weights > 0.).all():
            continue
        if not np.allclose(weights, weights[0], rtol=0., atol=2e-15):
            raise ValueError("An interior refit vertex has inconsistent owner coordinates.")
        local = initial_severe[:, faces].sum(axis=1)
        controls.append((-int(np.ptp(local)), -int(local.sum()), v, faces, slots))
    moved = []
    result_points = list(candidate.points)
    offsets = np.asarray(_DESTINATIONS)
    for index, (_, _, v, faces, slots) in enumerate(sorted(controls, key=lambda row: row[:3])[:maximum_controls]):
        if checkpoint and index % 16 == 0:
            checkpoint("Fitting exact owner-internal quads across the supplied poses…")
        local = corners[:, faces].copy()
        local_normals = normals[:, faces]
        base = bary[faces[0], slots[0]].copy()
        owner_source = source[:, faces[0]]
        _, severity, penalty = _assess(local, local_normals, np)
        prior = severity.sum(axis=1)
        best, rank = base, (int(prior.max()), int(prior.sum()), penalty)
        columns = np.arange(len(faces))
        for destination in offsets:
            for fraction in _STEPS:
                weights = (1. - fraction) * base + fraction * destination
                local[:, columns, slots] = (weights @ owner_source)[:, None, :]
                winding, severity, penalty = _assess(local, local_normals, np)
                counts = severity.sum(axis=1)
                order = int(counts.max()), int(counts.sum()), penalty
                if order < rank and winding.all() and np.all(counts <= prior):
                    best, rank = weights, order
        if not np.array_equal(best, base):
            moved.append(v)
            bary[faces, slots] = best
            corners[:, faces, slots] = (best @ owner_source)[:, None, :]
            result_points[v] = tuple(best @ owner_source[0])

    winding, final_severe, _ = _assess(corners, normals, np)
    after = final_severe.sum(axis=1)
    if not winding.all() or (after > before).any():
        raise ValueError("An owner-internal refit regressed the supplied pose checks.")
    updated_ancestry = [(owner, tuple(map(tuple, rows))) for owner, rows in zip(owners.tolist(), bary, strict=True)]
    certified = _certify_band(triangles, result_points, candidate.quads, updated_ancestry, loops, set(), set(), checkpoint)
    if certified.source_edges != candidate.source_edges:
        raise ValueError("The owner-internal refit changed an indexed source edge chain.")
    face_weights = tuple(tuple((native_ids[owner], corner) for corner in weights)
                         for owner, weights in updated_ancestry)
    local_ids = frozenset(local_native_triangle_ids)
    local = np.asarray([native_ids[owner] in local_ids for owner in owners])
    source_vertices = np.zeros((len(target), 3), dtype=np.intp)
    vertex_weights = np.zeros((len(target), 3), dtype=float)
    for v, row in certified.vertex_rows.items():
        count = len(row)
        source_vertices[v, :count], vertex_weights[v, :count] = zip(*row, strict=True)
    vertex_samples = np.einsum("pvkd,vk->pvd", poses[:, source_vertices], vertex_weights)
    transport = float(np.linalg.norm(vertex_samples[:, quads] - corners, axis=-1).max())
    quality = dict(certified.quality, adjusted_vertex_count=len(moved),
                   trained_pose_count=len(poses)-1, controls_considered=min(len(controls), maximum_controls),
                   result_quads=len(quads), severe_before=tuple(map(int, before)), severe_after=tuple(map(int, after)),
                   local_severe_after=tuple(map(int, final_severe[:, local].sum(axis=1))),
                   native_owner_transport_peak_world=transport,
                   both_native_diagonals_oriented_in_supplied_poses=True,
                   locked_guide_vertices=len(protected))
    return ExactOwnerPoseRefit(result_points, face_weights, certified.vertex_rows, tuple(moved), quality)
