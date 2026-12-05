"""Conforming quads with exact native-triangle and corner provenance."""

from collections import defaultdict
from dataclasses import dataclass
from math import fsum, isfinite

from aminate_bend_mesh import _CORNERS, _cross, _dot, _edge, _subtract, quad_is_distorted, refine, repair_triangles
from maya_retopology_exact_band import (
    _cell_geometry, _clipped_cells, _incidence, _level_cycles, _sample_points,
    _verify_feature_loops, refine_clipped_triangle_cells,
)


@dataclass
class TriangleRefinement:
    points: list
    quads: list
    face_weights: list
    covered_faces: list
    vertex_sources: dict
    source_edges: dict
    quality: dict


def _triangle_sliver(points):
    edges = [_subtract(b, a) for a, b in zip(points, points[1:] + points[:1])]
    lengths = [_dot(edge, edge) for edge in edges]
    normal = _cross(edges[0], edges[1])
    if not all(isfinite(value) for value in (*lengths, *normal)) or not any(normal):
        raise ValueError("Exact refinement needs finite nonzero-area source triangles.")
    return (min(lengths) < 1e-24 or max(lengths) > 100 * min(lengths)
            or any(_dot(edges[i - 1], edge) ** 2 > .883 * lengths[i - 1] * lengths[i]
                   for i, edge in enumerate(edges)))


def _paired_components(points, triangles, pairs, materials, uv_sets, protected):
    """Validate native orders on whole edge-connected components only."""
    from maya_retopology_quad_recovery import _compatible_corners, _pair_boundary

    owners = set()
    for first, second, quad in pairs:
        if (not 0 <= first < len(triangles) or not 0 <= second < len(triangles)
                or first == second or owners.intersection((first, second))):
            raise ValueError("Native quad pairs must use each source face at most once.")
        triangles_in_pair = triangles[first], triangles[second]
        shared = tuple(sorted(set.intersection(*map(set, triangles_in_pair))))
        if (len(shared) != 2 or shared in protected
                or not _compatible_corners(triangles, materials, uv_sets, shared, first, second)):
            raise ValueError("A native quad pair may not remove a protected source edge.")
        boundary = _pair_boundary(points, shared, triangles_in_pair)
        if boundary is None or not any(list(quad) == boundary[i:] + boundary[:i] for i in range(4)):
            raise ValueError("A native quad pair must have a valid oriented source boundary.")
        owners.update((first, second))
    if owners and any(owners.intersection(faces) and
                      (len(faces) > 2 or not owners.issuperset(faces))
                      for faces in _incidence(triangles).values()):
        raise ValueError("Unsplit native pairs must cover a complete manifold-edge component.")
    return owners


def _balance_triangle_centres(points, triangles, refined, quads, weights, checkpoint, changes=None):
    """Improve narrow child quads while keeping every indexed edge sample fixed."""
    # Centres inside the triangle formed by the three edge midpoints preserve
    # the orientation of all four corners of each child under either Maya split.
    candidates = sorted(((a / 16., b / 16., (16 - a - b) / 16.)
                         for a in range(1, 8) for b in range(1, 8) if 0 < 16 - a - b < 8),
                        key=lambda row: sum((w - 1 / 3) ** 2 for w in row))
    prevented = adjusted = 0
    for face, indices in enumerate(triangles):
        if checkpoint and face % 128 == 0:
            checkpoint("Improving narrow quads inside their original triangles…")
        start = 3 * face
        children = quads[start:start + 3]
        corners = [[refined[i] for i in child] for child in children]
        baseline = sum(quad_is_distorted(child) for child in corners)
        if not baseline:
            continue
        original = [points[i] for i in indices]
        # The source angle at each original corner survives every centre move.
        lower_bound = 0
        for i, vertex in enumerate(original):
            a = _subtract(original[i - 1], vertex)
            b = _subtract(original[(i + 1) % 3], vertex)
            lower_bound += _dot(a, b) ** 2 > .883 * _dot(a, a) * _dot(b, b)
        if baseline <= lower_bound:
            continue
        best = baseline
        winner = None
        for row in candidates:
            position = tuple(sum(w * p[k] for w, p in zip(row, original)) for k in range(3))
            for child in corners:
                child[2] = position
            count = sum(quad_is_distorted(child) for child in corners)
            if count < best:
                best, winner = count, (row, position)
                if best == lower_bound:
                    break
        if winner:
            row, position = winner
            refined[children[0][2]] = position
            for index in range(start, start + 3):
                owner, corners_at_face = weights[index]
                weights[index] = (owner, (*corners_at_face[:2], row, corners_at_face[3]))
            prevented += baseline - best
            adjusted += 1
            if changes is not None:
                changes[face] = baseline - best
    return adjusted, prevented


def _original_corner(provenance, face, weights):
    origin, corners = provenance[face]
    return origin, tuple(sum(weight * corner[axis] for weight, corner in zip(weights, corners))
                         for axis in range(3))


def _vertex_rows(triangles, quads, face_weights):
    rows = {}
    for quad, (_, corners) in zip(quads, face_weights):
        for vertex, (face, weights) in zip(quad, corners):
            row = tuple(sorted((v, w) for v, w in zip(triangles[face], weights) if w))
            previous = rows.setdefault(vertex, row)
            if len(previous) != len(row) or any(v != a or abs(w - b) > 1e-12
                                                for (v, w), (a, b) in zip(previous, row)):
                raise ValueError("A refined vertex has conflicting original face provenance.")
    return rows


def _retained_index_order(points, solved_points, quads, rows):
    result = list(points)
    claimed = set()
    remap, added = {}, {}
    for index, point in enumerate(solved_points):
        if index not in rows:
            continue
        row = rows[index]
        origin, weight = row[0]
        if len(row) == 1 and weight == 1. and origin not in claimed:
            claimed.add(origin)
            remap[index] = origin
        else:
            remap[index] = len(result)
            added[len(result)] = row
            result.append(point)
    return result, [tuple(remap[v] for v in quad) for quad in quads], added, remap


_FEATURE_EDGE_GAP = 1e-4
_FEATURE_MAX_LEVEL_LOOPS = 8
_FEATURE_MAX_BAND_TRIALS = 36


def _field_on_repair(values, triangles, solved_faces, provenance, vertex_count):
    field = [None] * vertex_count
    for triangle, (owner, corners) in zip(solved_faces, provenance):
        scalars = [values[v] for v in triangles[owner]]
        for vertex, weights in zip(triangle, corners):
            field[vertex] = fsum(value * weight for value, weight in zip(scalars, weights))
    return field


def _feature_cuts(points, triangles, solved_points, solved_faces, provenance, fields, repair, baseline, checkpoint):
    cuts, samples = {}, {}
    loops = []
    incidence = _incidence(solved_faces)
    for descriptor in fields:
        if len(descriptor) not in (2, 3):
            raise ValueError("Feature fields need a scalar row, cut levels and an optional source-face scope.")
        values, levels = descriptor[:2]
        scope = set(descriptor[2]) if len(descriptor) == 3 else None
        if scope is not None and any(not isinstance(face, int) or not 0 <= face < len(triangles) for face in scope):
            raise ValueError("Feature scope must name original source faces.")
        values, levels = tuple(values), tuple(sorted(set(levels)))
        if len(values) != len(points) or not all(map(isfinite, (*values, *levels))):
            raise ValueError("Feature fields need finite scalars for every source vertex and cut level.")
        # Normalization keeps scalar differences finite without changing the contours.
        scale = max(map(abs, (*values, *levels)), default=0.)
        if not scale or not levels:
            continue
        values = [value / scale for value in values]
        field = (_field_on_repair(values, triangles, solved_faces, provenance, len(solved_points))
                 if repair else values)
        choices = []
        for value in levels:
            if checkpoint:
                checkpoint("Finding manifold feature contours…")
            level = value / scale
            eligible = []
            for cycle in _level_cycles(solved_faces, incidence, field, level, checkpoint):
                faces = {face for _, _, face in cycle}
                if scope is not None and any(provenance[face][0] not in scope for face in faces):
                    continue
                if faces.intersection(cuts):
                    continue
                parameters = {(a, b): (level - field[a]) / (field[b] - field[a]) for (a, b), _, _ in cycle}
                if any(not _FEATURE_EDGE_GAP <= t <= 1. - _FEATURE_EDGE_GAP for t in parameters.values()):
                    continue
                eligible.append((cycle, parameters, faces))
            choices.append(sorted(eligible, key=lambda item: -len(item[0]))[:_FEATURE_MAX_LEVEL_LOOPS])
        if checkpoint:
            checkpoint("Comparing local feature bands against the original quad quality…")
        best = _best_feature_band(choices, incidence, solved_points, solved_faces, baseline, len(loops), checkpoint)
        if best:
            band_cuts, band_samples, band_loops = best
            cuts.update(band_cuts)
            samples.update(band_samples)
            loops.extend(band_loops)
    return cuts, samples, loops


def _band_candidates(choices, incidence, triangles):
    """Connect consecutive levels only when they follow the same source patch."""
    groups, active, seen = [], [], set()
    serial = 0
    for candidates in choices:
        following = []
        for cycle, parameters, faces in candidates:
            nearby = set(faces)
            for face in faces:
                triangle = triangles[face]
                for a, b in zip(triangle, triangle[1:] + triangle[:1]):
                    nearby.update(incidence[_edge(a, b)])
            predecessor = max((band for band in active if band[-1][3].intersection(nearby)),
                              key=lambda band: (len(band[-1][3].intersection(faces)),
                                                len(band[-1][3].intersection(nearby)), len(band)), default=[])
            band = [*predecessor, (serial, cycle, parameters, faces)]
            serial += 1
            following.append(band)
            for start in range(len(band)):
                section = band[start:]
                key = tuple(row[0] for row in section)
                if key not in seen:
                    seen.add(key)
                    groups.append(section)
        active = following
    return sorted(groups, key=lambda band: (-len(band), -sum(len(row[1]) for row in band)))


def _band_cut_plan(band, first_loop):
    cuts, samples, slots = defaultdict(list), {}, defaultdict(list)
    loops = []
    for loop, (_, cycle, parameters, _) in enumerate(band, first_loop):
        loops.append(cycle)
        for edge, t in parameters.items():
            if any(abs(t - old) < _FEATURE_EDGE_GAP for old in slots[edge]):
                return None
            slots[edge].append(t)
            samples[loop, edge] = t
        for a, b, face in cycle:
            cuts[face].append((loop, a, b))
    return cuts, samples, loops


def _band_distortion(points, triangles, cuts, samples, checkpoint):
    vertex_ids = {key: len(points) + i for i, key in enumerate(samples)}
    indexed = {vertex_ids[key]: position for key, position in _sample_points(points, samples).items()}
    quads = distorted = 0
    for i, (face, chords) in enumerate(cuts.items()):
        if checkpoint and i and i % 512 == 0:
            checkpoint("Measuring distortion within a candidate feature band…")
        triangle = triangles[face]
        source = [points[v] for v in triangle]
        indexed.update(zip(triangle, source))
        for cell in _clipped_cells(triangle, chords, samples, vertex_ids):
            _, centre, corners, mids = _cell_geometry(cell, indexed, source)
            quads += len(cell)
            distorted += sum(quad_is_distorted([corner, mids[i], centre, mids[i - 1]])
                             for i, corner in enumerate(corners))
    return quads, distorted


def _best_feature_band(choices, incidence, points, triangles, baseline, first_loop, checkpoint):
    """Choose a connected band only if it preserves or improves mesh-wide distortion prevalence."""
    best, best_score = None, None
    baseline_distorted = sum(baseline)
    baseline_quads = 3 * len(baseline)
    groups = _band_candidates(choices, incidence, triangles)
    for trial, band in enumerate(groups[:_FEATURE_MAX_BAND_TRIALS]):
        if best_score is not None and len(band) < -best_score[0]:
            break
        if checkpoint and trial and trial % 8 == 0:
            checkpoint("Comparing local feature bands against the original quad quality…")
        plan = _band_cut_plan(band, first_loop)
        if plan is None:
            continue
        cuts, samples, _ = plan
        quads, distorted = _band_distortion(points, triangles, cuts, samples, checkpoint)
        added_quads = quads - 3 * len(cuts)
        added_distortion = distorted - sum(baseline[face] for face in cuts)
        if added_distortion * baseline_quads > added_quads * baseline_distorted:
            continue
        score = -len(band), (baseline_distorted + added_distortion) / (baseline_quads + added_quads)
        if best_score is None or score < best_score:
            best, best_score = plan, score
    return best


def refine_triangle_mesh(points, triangles, *, repair=False, face_uv_corners=(), face_materials=None,
                         native_pairs=(), protected_edges=(), feature_flow=False, feature_fields=(), checkpoint=None):
    """Subdivide triangles without changing their piecewise-affine surface.

    Every added point records its original indexed geometry samples. Face
    corners carry their own source face and barycentric coordinates for UV
    seams, empty UV sets, unmapped faces, and per-face material assignment.
    Callers can supply Maya-verified quad orders on fully paired components.
    Feature flow accepts per-source-vertex scalars and cut levels, followed
    optionally by the original face IDs in the intended region.
    It records only closed, regular loops on the assembled quad mesh.
    """
    points = [tuple(point) for point in points]
    triangles = [tuple(face) for face in triangles]
    uv_sets = tuple(face_uv_corners)
    materials = [None] * len(triangles) if face_materials is None else face_materials
    native_pairs = tuple(native_pairs)
    if (not triangles or any(len(point) != 3 or not all(map(isfinite, point)) for point in points)
            or any(len(face) != 3 or len(set(face)) != 3
                   or not all(isinstance(v, int) and 0 <= v < len(points) for v in face)
                   for face in triangles)):
        raise ValueError("Exact triangle refinement needs a triangle-only surface with valid vertex indices.")
    if (len(materials) != len(triangles) or
            any(len(rows) != len(triangles) or any(len(row) not in (0, 3) for row in rows) for rows in uv_sets)):
        raise ValueError("Refinement material and UV rows must match the source face corners.")
    if repair and native_pairs:
        raise ValueError("Native pairs must be certified against the already repaired triangle connectivity.")
    if feature_flow and native_pairs:
        raise ValueError("Feature contours and preverified cross-face quads are separate refinement plans.")
    if checkpoint:
        checkpoint("Planning conforming quads on the original triangles…")
    slivers = {i for i, face in enumerate(triangles) if _triangle_sliver([points[v] for v in face])}
    paired = _paired_components(points, triangles, native_pairs, materials, uv_sets,
                                {_edge(*edge) for edge in protected_edges})
    if repair:
        solved_points, solved_faces, provenance = repair_triangles(
            points, triangles, face_uv_corners=uv_sets, face_materials=materials)
    else:
        solved_points, solved_faces = points, triangles
        provenance = [(i, _CORNERS) for i in range(len(triangles))]
    remaining = [i for i in range(len(solved_faces)) if i not in paired]
    output_loops, cuts = [], {}
    if feature_flow:
        midpoints, changes = {}, {}
        new_points, quads, weights, _ = refine(solved_points, solved_faces, (), edge_midpoints=midpoints)
        adjusted, prevented = _balance_triangle_centres(solved_points, solved_faces, new_points, quads,
                                                        weights, checkpoint, changes)
        baseline = [sum(quad_is_distorted([new_points[v] for v in quad]) for quad in quads[i:i + 3])
                    for i in range(0, len(quads), 3)]
        cuts, samples, loops = _feature_cuts(points, triangles, solved_points, solved_faces, provenance,
                                            feature_fields, repair, baseline, checkpoint)
        if cuts:
            new_points, quads, weights, output_loops = refine_clipped_triangle_cells(
                solved_points, solved_faces, cuts, samples, loops, new_points, quads, weights, midpoints, checkpoint)
            _verify_feature_loops(quads, output_loops, checkpoint)
            used_changes = [count for face, count in changes.items() if face not in cuts]
            adjusted, prevented = len(used_changes), sum(used_changes)
    else:
        to_refine = [solved_faces[i] for i in remaining]
        new_points, quads, weights, _ = refine(solved_points, to_refine, ())
        adjusted, prevented = _balance_triangle_centres(solved_points, to_refine, new_points, quads,
                                                        weights, checkpoint)
        weights = [(remaining[face], corners) for face, corners in weights]
    face_weights, covered = [], []
    for solver_face, corners in weights:
        owner = provenance[solver_face][0]
        face_weights.append((owner, tuple(_original_corner(provenance, solver_face, w) for w in corners)))
        covered.append((owner,))
    for first, second, quad in native_pairs:
        source_corners = {v: (second, corner) for v, corner in zip(triangles[second], _CORNERS)}
        source_corners.update({v: (first, corner) for v, corner in zip(triangles[first], _CORNERS)})
        quads.append(tuple(quad))
        face_weights.append((first, tuple(source_corners[v] for v in quad)))
        covered.append((first, second))
    rows = _vertex_rows(triangles, quads, face_weights)
    new_points, quads, added, remap = _retained_index_order(points, new_points, quads, rows)
    if checkpoint:
        checkpoint("Reading source edge and deformation correspondence…")
    edges = _incidence(triangles)
    samples = {index: {v for v, _ in row} for index, row in added.items()}
    source_edges = {}
    distorted = from_slivers = 0
    feature_distorted = 0
    for i, (quad, origins) in enumerate(zip(quads, covered)):
        for a, b in zip(quad, quad[1:] + quad[:1]):
            members = samples.get(a, {a}) | samples.get(b, {b})
            if len(members) == 2:
                source = tuple(sorted(members))
                if source in edges:
                    source_edges[_edge(a, b)] = source
        if quad_is_distorted([new_points[v] for v in quad]):
            distorted += 1
            from_slivers += bool(slivers.intersection(origins))
            feature_distorted += bool(cuts) and weights[i][0] in cuts
    quality = {
        "refinement_balanced_centres": adjusted,
        "refinement_distorted_quads_prevented": prevented,
        "refinement_source_triangles": len(triangles),
        "refinement_subdivided_triangles": len(remaining),
        "refinement_repaired_source": repair,
        "refinement_native_pairs": len(native_pairs),
        "refinement_inherited_triangle_faces": len(triangles) - len(paired),
        "refinement_source_slivers": len(slivers),
        "refinement_distorted_quads": distorted,
        "refinement_distorted_quads_from_slivers": from_slivers,
        "refinement_distorted_quads_on_other_triangles": distorted - from_slivers,
    }
    if feature_flow:
        baseline_distorted = sum(baseline)
        baseline_quads = 3 * len(baseline)
        if distorted * baseline_quads > baseline_distorted * len(quads):
            raise ValueError("The assembled feature bands increased the proportion of distorted quads.")
        quality.update(feature_flow_loop_count=len(output_loops),
                       feature_flow_loops=[tuple(remap[v] for v in loop) for loop in output_loops],
                       feature_flow_cut_triangles=len({provenance[face][0] for face in cuts}),
                       feature_flow_cut_quad_count=sum(face in cuts for face, _ in weights),
                       feature_flow_distorted_quads=feature_distorted,
                       feature_flow_baseline_distorted_quads=baseline_distorted,
                       feature_flow_baseline_quad_count=baseline_quads,
                       feature_flow_baseline_cut_quad_count=3 * len(cuts),
                       feature_flow_baseline_cut_distorted_quads=sum(baseline[face] for face in cuts),
                       feature_flow_distorted_share=distorted / len(quads),
                       feature_flow_baseline_distorted_share=baseline_distorted / baseline_quads)
    return TriangleRefinement(new_points, quads, face_weights, covered, added, source_edges, quality)
