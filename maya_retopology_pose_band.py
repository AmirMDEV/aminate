"""Fit a closed three-row band while retaining each indexed native triangle."""

from collections import defaultdict
from math import ceil

from aminate_bend_mesh import _edge, refine
from maya_retopology_exact_band import (
    _certify_band, _checked_source, _clipped_cells, _fill_between, _incidence, _indexed_cuts,
)


def _blend(first, second, fraction):
    return {v: (1. - fraction) * first.get(v, 0.) + fraction * second.get(v, 0.)
            for v in sorted(first.keys() | second.keys())}


def _sample_closed(points, step, np):
    edges = np.roll(points, -1, axis=0) - points
    lengths = np.linalg.norm(edges, axis=1)
    if np.any(lengths == 0.):
        raise ValueError("A guide ring contains a repeated consecutive point.")
    positions = np.r_[0., np.cumsum(lengths)]
    count = max(32, ceil(positions[-1] / step))
    if count > 100_000:
        raise ValueError("The feature guide tolerance requires too many ring samples.")
    samples = np.linspace(0., positions[-1], count, endpoint=False)
    i = np.searchsorted(positions, samples, side="right") - 1
    return points[i] + ((samples - positions[i]) / lengths[i])[:, None] * edges[i], float(positions[-1] / count)


def _cells_for(points, radius, np):
    cells = defaultdict(list)
    for i, row in enumerate(np.floor(points / radius).astype(np.int64)):
        cells[tuple(row)].append(i)
    return cells


def _nearby_cells(target_cells, cell):
    x, y, z = cell
    for a in range(x - 1, x + 2):
        for b in range(y - 1, y + 2):
            for c in range(z - 1, z + 2):
                yield from target_cells.get((a, b, c), ())


class _Guide:
    def __init__(self, paths, tolerance, np):
        self.np = np
        self.tolerance = tolerance
        self.reference = []
        for path in paths:
            samples, spacing = _sample_closed(path, tolerance / 16., np)
            cells = _cells_for(samples, tolerance, np)
            self.reference.append((samples, spacing, cells, {}))

    def allows(self, polygon):
        """Use spatial buckets to test the same bidirectional point distance on every move."""
        np, radius = self.np, self.tolerance
        samples, _ = _sample_closed(polygon, radius / 16., np)
        sample_cells = _cells_for(samples, radius, np)
        radius_squared = radius * radius
        for target, _, target_cells, cache in self.reference:
            covered = np.zeros(len(target), dtype=bool)
            for cell, ids in sample_cells.items():
                if cell not in cache:
                    cache[cell] = list(_nearby_cells(target_cells, cell))
                nearby = cache[cell]
                if not nearby:
                    return False
                delta = samples[ids, None, :] - target[nearby]
                close = (np.sum(delta * delta, axis=-1) <= radius_squared)
                if not close.any(axis=1).all():
                    return False
                covered[nearby] |= close.any(axis=0)
            if not covered.all():
                return False
        return True

    def measure(self, polygon, checkpoint):
        np, radius = self.np, self.tolerance

        def peak(source, target):
            squared = 0.
            block = max(1, min(128, 262_144 // len(target)))
            for start in range(0, len(source), block):
                if checkpoint and start % (block * 16) == 0:
                    checkpoint("Measuring the fitted guide against the requested path…")
                delta = source[start:start + block, None, :] - target
                squared = max(squared, float(np.sum(delta * delta, axis=-1).min(axis=1).max()))
            return squared ** .5

        output = []
        samples, spacing = _sample_closed(polygon, radius / 16., np)
        for target, target_spacing, _, _ in self.reference:
            forward, reverse = peak(target, samples), peak(samples, target)
            output.append(dict(reference_to_row_world=forward, row_to_reference_world=reverse,
                               sampled_peak_world=max(forward, reverse),
                               continuous_upper_world=max(forward + target_spacing / 2., reverse + spacing / 2.)))
        return tuple(output)


def _quad_metrics(corners, np):
    edges = np.roll(corners, -1, axis=2) - corners
    previous = np.roll(edges, 1, axis=2)
    lengths = np.sum(edges * edges, axis=-1)
    turns = np.cross(previous, edges)
    total = np.sum(turns, axis=2, keepdims=True)
    concave = np.any(np.sum(turns * total, axis=-1) <= 0., axis=2)
    dot_squared = np.sum(edges * previous, axis=-1)**2
    products = lengths * np.roll(lengths, 1, axis=2)
    severe = ((lengths.min(axis=2) < 1.e-24) | (lengths.max(axis=2) > 100. * lengths.min(axis=2))
              | concave | np.any(dot_squared > .883 * products, axis=2))
    return severe, turns, lengths, dot_squared, products


def _native_cells(triangles, cuts, samples, input_count, balanced_centres, checkpoint):
    cut_vertices = {key: input_count + i for i, key in enumerate(samples)}
    weights = [{i: 1.} for i in range(input_count)]
    weights.extend({a: 1. - value, b: value} for (_, (a, b)), value in samples.items())
    cells, sharing = [], defaultdict(list)
    for owner, triangle in enumerate(triangles):
        if checkpoint and owner % 512 == 0:
            checkpoint("Partitioning native faces along three indexed contours…")
        clipped = _clipped_cells(triangle, cuts.get(owner, ()), samples, cut_vertices)
        for cell in clipped:
            polygon = tuple(v for v, _ in cell)
            sides = tuple(_edge(a, b) for a, b in zip(polygon, polygon[1:] + polygon[:1]))
            for side, edge in enumerate(sides):
                sharing[edge].append((len(cells), side))
            cells.append((owner, polygon, sides))

    # A required midpoint continues through the opposite side of a quad.
    # The remaining cells need one midpoint on each side for the corner fan.
    pending = sorted({edge for _, polygon, sides in cells if len(polygon) != 4 for edge in sides})
    required = set(pending)
    for edge in pending:
        for i, side in sharing[edge]:
            _, polygon, sides = cells[i]
            if len(polygon) == 4 and sides[(side + 2) % 4] not in required:
                opposite = sides[(side + 2) % 4]
                required.add(opposite)
                pending.append(opposite)
    mids = {}
    for a, b in sorted(required):
        mids[a, b] = len(weights)
        weights.append(_blend(weights[a], weights[b], .5))

    quads, owners, centres = [], [], {}
    for owner, polygon, sides in cells:
        inserted = tuple(mids.get(edge) for edge in sides)
        count = sum(v is not None for v in inserted)
        if count == 0:
            layout = [polygon]
        elif count == 2 and len(polygon) == 4:
            offset = next(i for i, v in enumerate(inserted) if v is not None)
            a, b, c, d = (polygon[(i + offset) % 4] for i in range(4))
            x, y = inserted[offset], inserted[(offset + 2) % 4]
            layout = [(a, x, y, d), (x, b, c, y)]
        else:
            if count != len(polygon):
                raise ValueError("The exact cell layout would leave an indexed hanging edge.")
            v = len(weights)
            centre = defaultdict(float)
            if owner not in cuts:
                centre.update(balanced_centres[owner])
            else:
                for vertex in polygon:
                    for k, value in weights[vertex].items():
                        centre[k] += value / len(polygon)
                centres[v] = polygon
            weights.append(dict(centre))
            layout = [(a, inserted[i], v, inserted[i - 1]) for i, a in enumerate(polygon)]
        quads.extend(layout)
        owners.extend([owner] * len(layout))
    return weights, quads, owners, cut_vertices, mids, centres


def _fit_controls(source, triangles, points, weights, faces, owners, cut_vertices, mids, centres,
                  loops, guides, slide_limit, checkpoint, np):
    indices = np.asarray(faces)
    parent_triangles = source[:, np.asarray(triangles)[owners]]
    normal = np.cross(parent_triangles[:, :, 1] - parent_triangles[:, :, 0],
                      parent_triangles[:, :, 2] - parent_triangles[:, :, 0])
    row_of = {v: i for i, row in enumerate(loops) for v in row}
    mids = {v: (a, b) for (a, b), v in mids.items() if a >= len(points) or b >= len(points)}
    crossings = {v: key[1] for key, v in cut_vertices.items()} if slide_limit else {}
    controls = {*mids, *crossings, *centres}
    incidence = defaultdict(list)
    for i, face in enumerate(faces):
        for v in set(face) & controls:
            incidence[v].append(i)

    def sample(weights):
        keys = list(weights)
        return np.einsum("pij,i->pj", source[:, keys], list(weights.values()))

    positions = np.stack([sample(row) for row in weights], axis=1)
    reference = positions[0].copy()
    initial = _quad_metrics(positions[:, indices], np)[0].sum(axis=1)
    changed = set()
    guide_controls = sorted(v for v in mids if v in row_of)
    for sweep in range(12 if slide_limit else 3):
        if checkpoint:
            checkpoint("Fitting indexed feature rows across the supplied poses…")
        batch = [*crossings, *guide_controls, *(v for v in mids if v not in row_of), *centres]
        if not slide_limit:
            batch = [*mids, *centres]
        if sweep % 2:
            batch.reverse()
        moved = False
        for index, v in enumerate(batch):
            if checkpoint and index and index % 32 == 0:
                checkpoint("Checking local quad turns and guide distances…")
            affected = incidence[v]
            local_faces = indices[affected]
            local_normal = normal[:, affected]
            local_owners = {owners[i] for i in affected}
            saved = weights[v]

            def score():
                severe, turns, lengths, dot_squared, products = _quad_metrics(positions[:, local_faces], np)
                if not (np.einsum("pqji,pqi->pqj", turns, local_normal) > 0.).all():
                    return (float("inf"),) * 4
                counts = severe.sum(axis=1)
                angles = np.sqrt(dot_squared / np.maximum(products, 1.e-24))
                aspect = np.sqrt(lengths.min(axis=2) / np.maximum(lengths.max(axis=2), 1.e-24))
                penalty = np.sum(np.maximum(angles - .89, 0.)**2) + np.sum(np.maximum(.115 - aspect, 0.)**2)
                return (int(counts[0]), int(counts.max()), int(counts.sum()), float(penalty))

            if v in crossings:
                a, b = crossings[v]
                edge = points[b] - points[a]
                length = np.linalg.norm(edge)
                origin = float(np.dot(reference[v] - points[a], edge) / np.dot(edge, edge))
                phases = (-1., -.8, -.6, -.45, -.32, -.22, -.12, -.05, 0., .05, .12, .22, .32, .45, .6, .8, 1.)
                samples = (origin + phase * slide_limit / length for phase in phases)
                proposals = [{a: 1. - t, b: t} for t in samples if .001 < t < .999 and abs(saved[b] - t) > 1.e-14]
            elif v in mids:
                a, b = mids[v]
                proposals = [_blend(weights[a], weights[b], t) for t in (.12, .20, .28, .38, .45, .55, .62, .72, .80, .88)]
                if slide_limit and v in row_of and len(local_owners) == 1:
                    for key in triangles[next(iter(local_owners))]:
                        distance = np.linalg.norm(points[key] - positions[0, v])
                        if distance > 1.e-12:
                            proposals.extend(_blend(saved, {key: 1.}, min(.25, slide_limit / distance * f))
                                             for f in (.25, .50, 1.))
            else:
                proposals = [_blend(saved, weights[a], t) for a in centres[v] for t in (.10, .20, .28, .36, .48, .58)]
            best = score()
            for proposal in proposals:
                trial = sample(proposal)
                row = row_of.get(v)
                if slide_limit and row is not None and np.linalg.norm(trial[0] - reference[v]) > slide_limit + 1.e-10:
                    continue
                positions[:, v] = trial
                ranking = score()
                if ranking < best and (not guides or row is None or guides[row].allows(positions[0, list(loops[row])])):
                    best, weights[v] = ranking, proposal
                    changed.add(v)
                    moved = True
            positions[:, v] = sample(weights[v])
        if not moved:
            break
    return positions, initial.tolist(), len(changed)


def build_pose_fit_band(points, triangles, scalar_field, levels, cycles, *, pose_points=(),
                        source_uv_corners=None, texture_dimensions=None, guide_paths=(),
                        guide_tolerance=None, slide_limit=0., uv_tolerance_texels=.001, checkpoint=None):
    """Return an exact candidate and per-set UVs from explicit closed indexed contours.

    Supply three ordered cycles from trace_band or equivalent indexed tracing.
    Guide paths are three groups of world-space polylines, in cycle order. Each
    group can contain independent raw and projected paths. No curves are inferred.
    Pose arrays share the original vertex indices. Optional UV corner arrays are
    keyed by set name, with three owner-side coordinates per native face.
    The result's quality reports whether the candidate met its measured gates.
    """
    import numpy as np

    from maya_retopology_triangle_refinement import _balance_triangle_centres

    points = np.asarray(points, dtype=float)
    if points.ndim != 2 or points.shape[1] != 3:
        raise ValueError("The band needs indexed three-dimensional source points.")
    original = _checked_source(points, triangles, scalar_field)
    poses = np.asarray([points, *pose_points], dtype=float)
    if not original or poses.shape[1:] != points.shape or not np.isfinite(poses).all():
        raise ValueError("The band needs finite sampled poses on the original indexed vertices.")
    if not np.isfinite(uv_tolerance_texels) or uv_tolerance_texels < 0.:
        raise ValueError("A UV tolerance must be finite and nonnegative.")
    guide_paths = tuple(tuple(group) for group in guide_paths)
    if (not np.isfinite(slide_limit) or slide_limit < 0. or (slide_limit and not guide_paths)
            or (guide_paths and (len(guide_paths) != 3 or not guide_tolerance or not np.isfinite(guide_tolerance)
                                 or guide_tolerance <= 0. or any(not group for group in guide_paths)))):
        raise ValueError("Moving indexed contours requires explicit guides and a positive world tolerance.")
    guide_groups = []
    for group in guide_paths:
        checked = [np.asarray(path, dtype=float) for path in group]
        if any(path.ndim != 2 or path.shape[0] < 3 or path.shape[1] != 3
               or not np.isfinite(path).all() for path in checked):
            raise ValueError("Each artist guide must be a finite closed polyline with three or more points.")
        checked = [path[:-1] if len(path) > 3 and np.array_equal(path[0], path[-1]) else path
                   for path in checked]
        guide_groups.append(_Guide(checked, guide_tolerance, np))
    scale = max(map(abs, (*scalar_field, *levels)), default=0.)
    if not scale or not np.isfinite(scale):
        raise ValueError("The guide scalar has no usable range.")
    field = [x / scale for x in scalar_field]
    levels = [x / scale for x in levels]
    incidence = _incidence(original)
    cuts, samples, _ = _indexed_cuts(original, incidence, field, levels, cycles, 3)
    regions = [{owner for _, _, owner in cycle} for cycle in cycles]
    for i, (first, second) in enumerate(zip(regions, regions[1:])):
        between = _fill_between(original, incidence, field, levels[i:i + 2], first, range(len(original)))
        if not second <= between:
            raise ValueError("The three feature contours must belong to a connected indexed region.")

    static = list(map(tuple, points.tolist()))
    baseline_xyz, baseline_faces, baseline_origins, _ = refine(static, original, ())
    _balance_triangle_centres(static, original, baseline_xyz, baseline_faces, baseline_origins, checkpoint)
    balanced = {owner: dict(zip(original[owner], rows[2], strict=True))
                for owner, rows in baseline_origins[::3]}
    weights, quads, owners, crossed, mids, centres = _native_cells(
        original, cuts, samples, len(points), balanced, checkpoint)
    loops = []
    for index, cycle in enumerate(cycles):
        row = []
        for first, second, _ in cycle:
            a, b = crossed[index, first], crossed[index, second]
            row.append(a)
            middle = mids.get(_edge(a, b))
            if middle is not None:
                row.append(middle)
        loops.append(tuple(row))

    fitted, initial, altered = _fit_controls(poses, original, points, weights, quads, owners,
                                              crossed, mids, centres, loops, guide_groups, slide_limit, checkpoint, np)
    ancestry = [(owner, tuple(tuple(weights[v].get(k, 0.) for k in original[owner]) for v in face))
                for owner, face in zip(owners, quads, strict=True)]
    band = _certify_band(original, fitted[0].tolist(), quads, ancestry, loops, set(cuts), set(), checkpoint)
    # Positive corners certify both possible native quad diagonals.
    source_faces = np.asarray(original)
    source_by_owner = poses[:, source_faces[owners]]
    source_normals = np.cross(source_by_owner[:, :, 1] - source_by_owner[:, :, 0],
                              source_by_owner[:, :, 2] - source_by_owner[:, :, 0])
    severe, turns, _, _, _ = _quad_metrics(fitted[:, np.asarray(quads)], np)
    if (np.einsum("pqji,pqi->pqj", turns, source_normals) <= 0.).any():
        raise ValueError("The fitted quads do not have two oriented native diagonals in every supplied pose.")
    local = np.asarray([owner in cuts for owner in owners])
    baseline_bary = np.asarray([weights for _, weights in baseline_origins])
    baseline_ids = source_faces[[owner for owner, _ in baseline_origins]]
    baseline_posed = baseline_bary @ poses[:, baseline_ids]
    baseline_severe = _quad_metrics(baseline_posed, np)[0].sum(axis=1)
    result_severe = severe.sum(axis=1)
    poses_report = tuple(dict(baseline_severe=int(a), baseline_quads=len(baseline_faces),
                              result_severe=int(b), result_quads=len(quads), local_severe=int(c),
                              severe_fraction_passed=bool(b * len(baseline_faces) <= a * len(quads)))
                         for a, b, c in zip(baseline_severe, result_severe, severe[:, local].sum(axis=1), strict=True))

    bary = np.asarray([rows for _, rows in ancestry])
    transported = bary @ source_by_owner
    drift = float(np.linalg.norm(transported - fitted[:, np.asarray(quads)], axis=-1).max())
    uv_sets, uv_report = {}, {}
    for name, native in (source_uv_corners or {}).items():
        data = np.asarray(native, dtype=float)
        if data.shape != (len(original), 3, 2) or not np.isfinite(data).all():
            raise ValueError("Every UV set needs three finite owner-side coordinates per native triangle.")
        values = bary @ data[owners]
        uv_sets[name] = values.tolist()
        if texture_dimensions is not None and name in texture_dimensions:
            dims = np.asarray(texture_dimensions[name], dtype=float)
            if dims.shape != (2,) or not np.isfinite(dims).all() or (dims <= 0.).any():
                raise ValueError("UV texture dimensions must contain a positive finite width and height.")
            uv_report[name] = float(np.linalg.norm((values.astype(np.float32) - values) * dims, axis=-1).max())
    paths = tuple(guide.measure(fitted[0, list(row)], checkpoint) for guide, row in zip(guide_groups, loops))
    guides_ok = all(result["sampled_peak_world"] <= guide_tolerance for row in paths for result in row)
    distortion_ok = all(row["severe_fraction_passed"] for row in poses_report)
    uv_exceeded = any(value > uv_tolerance_texels for value in uv_report.values())
    uv_ok = False if uv_exceeded else True if uv_sets and len(uv_report) == len(uv_sets) else None
    band.quality.update(guide_mode="artist_guided" if guide_groups else "indexed_contours",
                        guide_tolerance_world=guide_tolerance, guide_residuals=paths,
                        sampled_pose_count=len(poses) - 1, pose_quality=poses_report,
                        prefit_severe_counts=initial, adjusted_vertex_count=altered,
                        native_owner_transport_peak_world=drift,
                        native_both_diagonals_positive=True, native_owner_float32_uv_upper_texels=uv_report,
                        uv_tolerance_texels=uv_tolerance_texels, uv_gate_passed=uv_ok,
                        distortion_gate_passed=distortion_ok, guide_distance_gate_passed=guides_ok,
                        eligible=distortion_ok and guides_ok and not uv_exceeded)
    return band, uv_sets
