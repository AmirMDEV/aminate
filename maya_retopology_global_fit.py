"""Fit a rebuilt quad surface to both directions of its native correspondence."""

from collections import Counter, defaultdict
from copy import copy
from dataclasses import dataclass
from math import acos, cos, degrees, hypot, isfinite, radians

from maya_retopology_global_flow import _edge_faces, audit_global_rows
from maya_retopology_global_transfer import (
    GlobalTransferRejected, _NativeSurface, _agreement, _closest_rows, _cross, _delta, _sheet_mapping, _unit_normal,
)


def _crease_adjacency(points, triangles, owners, checkpoint):
    uses, face_neighbors, fans = defaultdict(list), defaultdict(set), defaultdict(lambda: defaultdict(set))
    normals = []
    for index, triangle in enumerate(triangles):
        if checkpoint and index % 512 == 0:
            checkpoint("Measuring indexed source creases around the surface errors…")
        try:
            normals.append(_unit_normal(*(points[vertex] for vertex in triangle)))
        except GlobalTransferRejected:
            normals.append(None)
        for a, b in zip(triangle, triangle[1:] + triangle[:1]):
            uses[min(a, b), max(a, b)].append((index, a, b))
    edges = {}
    for edge, rows in uses.items():
        if len(rows) != 2 or rows[0][1:] != rows[1][1:][::-1]:
            continue
        (first, a, b), (second, _, _) = rows
        if not normals[first] or not normals[second]:
            continue
        for vertex in edge:
            fans[vertex][first].add(second)
            fans[vertex][second].add(first)
        x, y = owners[first], owners[second]
        if x == y:
            continue
        face_neighbors[x].add(y)
        face_neighbors[y].add(x)
        normal_a, normal_b = normals[first], normals[second]
        angle = degrees(acos(max(-1., min(1., _agreement(normal_a, normal_b)))))
        side = _agreement(_cross(normal_a, normal_b), _delta(points[b], points[a]))
        sign = (1 if side > 0. else -1) if abs(side) > hypot(*_delta(points[b], points[a])) * 1.e-8 else 0
        edges[edge] = (angle, sign, first, second)
    return edges, face_neighbors, fans


def _same_indexed_fan(links, first, second):
    reachable = set(first)
    queue = list(first)
    for face in queue:
        if face in second:
            return True
        others = links.get(face, ())
        for other in others:
            if other not in reachable:
                reachable.add(other)
                queue.append(other)
    return False


def _crease_chains(points, candidate, fans, maximum_turn):
    touches = defaultdict(list)
    for edge in candidate:
        for vertex in edge:
            touches[vertex].append(edge)
    limit = cos(radians(maximum_turn))
    choices = {}
    for vertex, edges in touches.items():
        rays = {edge: _delta(points[edge[1] if edge[0] == vertex else edge[0]], points[vertex])
                for edge in edges}
        for edge in edges:
            _, sign, first, second = candidate[edge]
            similar = []
            for other in edges:
                angle, other_sign, a, b = candidate[other]
                if other == edge or sign != other_sign:
                    continue
                straight = -_agreement(rays[edge], rays[other]) / (hypot(*rays[edge]) * hypot(*rays[other]))
                if straight >= limit and _same_indexed_fan(fans[vertex], (first, second), (a, b)):
                    similar.append((straight, angle, other))
            if similar:
                choices[edge, vertex] = max(similar)[-1]

    adjacency = defaultdict(set)
    for (edge, vertex), other in choices.items():
        if choices.get((other, vertex)) == edge:
            adjacency[edge].add(other)
    remaining = set(adjacency)
    endpoints = {edge for edge, linked in adjacency.items() if len(linked) == 1}
    chains = []
    while remaining:
        start = min(endpoints if endpoints else remaining)
        chain = [start]
        remaining.remove(start)
        while continuations := (adjacency[chain[-1]] & remaining):
            following = min(continuations)
            remaining.remove(following)
            chain.append(following)
        endpoints.difference_update(chain)
        chains.append(tuple(chain))
    return chains


def source_crease_seeds(points, triangles, polygon_ids, *, checkpoint=None):
    """Seed coherent creases before remeshing and discard isolated decimation edges."""
    edges, _, fans = _crease_adjacency(points, triangles, polygon_ids, checkpoint)
    bends = {edge: row for edge, row in edges.items() if row[0] >= 40. and row[1]}
    chains = tuple(chain for chain in _crease_chains(points, bends, fans, 35.) if len(chain) >= 3)
    return {edge for chain in chains for edge in chain}, chains


def select_source_crease_chains(points, native_triangles, witness_polygon_ids, *, polygon_ids=None, rings=2,
                                minimum_angle=40., maximum_turn=45., checkpoint=None):
    """Return original mesh edge keys supported by a continuous signed crease near a failed sample.

    Polygon IDs map native triangles back to original polygons. Native diagonals, physical
    boundaries, unreliable orientation changes and isolated edges are excluded. Only
    indexed adjacency contributes to the neighborhood and a shared vertex is insufficient
    to splice separate triangle fans. The receipt distinguishes smooth and unconfirmed sites.
    """
    triangles = tuple(map(tuple, native_triangles))
    owners = tuple(range(len(triangles))) if polygon_ids is None else tuple(polygon_ids)
    witnesses = tuple(sorted(set(witness_polygon_ids)))
    if len(owners) != len(triangles) or not set(witnesses) <= set(owners):
        raise ValueError("Native triangle owners must include every requested source witness polygon.")
    if (not isinstance(rings, int) or not 0 <= rings <= 8 or not isfinite(minimum_angle)
            or not isfinite(maximum_turn) or not 0. < minimum_angle < 180. or not 0. < maximum_turn < 90.):
        raise ValueError("Crease guidance requires bounded rings and usable bend and turn angles.")
    if not witnesses:
        return frozenset(), {"selected_edge_count": 0, "covered_witness_count": 0, "witnesses": {}}
    edges, neighbors, fans = _crease_adjacency(points, triangles, owners, checkpoint)
    local_edges = defaultdict(set)
    for edge, (_, _, first, second) in edges.items():
        for owner in (owners[first], owners[second]):
            local_edges[owner].add(edge)

    selected, receipts = set(), {}
    for witness in witnesses:
        levels = {witness: 0}
        boundary = {witness}
        for level in range(1, rings + 1):
            boundary = {other for owner in boundary for other in neighbors[owner]} - levels.keys()
            levels.update((owner, level) for owner in boundary)
        depth = {}
        for owner in levels:
            for edge in local_edges[owner]:
                depth[edge] = min(levels[owner], depth.get(edge, rings + 1))
        candidate = {edge: edges[edge] for edge in depth if edges[edge][0] >= minimum_angle and edges[edge][1]}
        chains = tuple(chain for chain in _crease_chains(points, candidate, fans, maximum_turn)
                       if min(depth[edge] for edge in chain) <= min(1, rings))
        chosen = {edge for chain in chains for edge in chain}
        selected.update(chosen)
        maximum = max((edges[edge][0] for edge in depth), default=0.)
        receipts[witness] = dict(
            status="crease_chain" if chosen else ("locally_smooth" if maximum < minimum_angle else "unconfirmed"),
            max_native_dihedral_degrees=maximum, sharp_candidate_edge_count=len(candidate),
            selected_edges=tuple(sorted(chosen)), chains=chains,
            nearest_selected_ring=min((depth[edge] for edge in chosen), default=None))
    return frozenset(selected), dict(selected_edge_count=len(selected),
                                     covered_witness_count=sum(bool(row["chains"]) for row in receipts.values()),
                                     witnesses=receipts)


_ROW_METRICS = (
    "global_row_faces", "global_two_direction_row_faces", "global_longest_row_edges",
    "global_closed_regular_rows", "global_row_area_fraction", "global_two_direction_row_area_fraction",
)


def _protected_vertices(polygons, sheet_by_face, count, requested, np):
    fixed = {vertex for edge, uses in _edge_faces(polygons).items() if len(uses) != 2 for vertex in edge}
    owners = {}
    for face, vertices in enumerate(polygons):
        for vertex in vertices:
            sheet = sheet_by_face[face]
            if owners.setdefault(vertex, sheet) != sheet:
                fixed.add(vertex)
    if any(vertex < 0 or vertex >= count for vertex in requested):
        raise ValueError("A protected vertex does not belong to the rebuilt mesh.")
    fixed.update(requested)
    free = np.ones(count, dtype=bool)
    free[list(fixed)] = False
    return free


def _native_samples(surface, np):
    """Sample original ids at each native centre and each per-sheet vertex and edge."""
    seen_vertices, seen_edges = set(), set()
    triangle_ids, weights = [], []
    corner = np.eye(3)
    for index, (face, vertices) in enumerate(zip(surface.layout.owners, surface.layout.triangles)):
        sheet = surface.sheet_by_face[face]
        triangle_ids.append(index)
        weights.append((1 / 3,) * 3)
        for offset, vertex in enumerate(vertices):
            key = sheet, vertex
            if key not in seen_vertices:
                seen_vertices.add(key)
                triangle_ids.append(index)
                weights.append(corner[offset])
            other = (offset + 1) % 3
            key = sheet, *sorted((vertex, vertices[other]))
            if key not in seen_edges:
                seen_edges.add(key)
                triangle_ids.append(index)
                weights.append((corner[offset] + corner[other]) * .5)
    return np.asarray(triangle_ids, dtype=np.intp), np.asarray(weights)


def _nearest(points, groups, checkpoint, np):
    indices = np.empty(len(points), dtype=np.intp)
    weights = np.empty((len(points), 3))
    for projection, rows in groups.items():
        for start in range(0, len(rows), 512):
            if checkpoint:
                checkpoint("Fitting native samples within each original surface sheet…")
            batch = rows[start:start + 512]
            indices[batch], weights[batch], _ = projection.nearest_batch(points[batch])
    return indices, weights


def _sample_residuals(mapping, forward, samples, checkpoint, np):
    start, end = (mapping.source, mapping.target) if forward else (mapping.target, mapping.source)
    triangle_ids, start_weights = samples
    start_triangles = np.asarray(start.layout.triangles, dtype=np.intp)[triangle_ids]
    points = np.einsum("ij,ijk->ik", start_weights, np.asarray(start.points)[start_triangles])
    groups, projections = defaultdict(list), {}
    for row, triangle in enumerate(triangle_ids):
        face = start.layout.owners[triangle]
        if face not in projections:
            if forward:
                sheet = mapping.source_to_target[start.sheet_by_face[face]]
                projections[face] = end.projection(sheet)
            else:
                projections[face] = mapping._source_projection(face)
        groups[projections[face]].append(row)
    hit, end_weights = _nearest(points, groups, checkpoint, np)
    end_triangles = np.asarray(end.layout.triangles, dtype=np.intp)[hit]
    ends = np.einsum("ij,ijk->ik", end_weights, np.asarray(end.points)[end_triangles])
    normals_agree = np.einsum("ij,ij->i", np.asarray(start.normals)[triangle_ids],
                              np.asarray(end.normals)[hit]) >= 0.
    if forward:
        corners, coefficients, residuals = end_triangles, end_weights, points - ends
    else:
        corners, coefficients, residuals = start_triangles, start_weights, ends - points
    return corners, coefficients, residuals, normals_agree


def _weights(residuals, agrees, floor, np):
    lengths = np.linalg.norm(residuals, axis=1)
    scale = max(floor, float(np.percentile(lengths, 85)), float(lengths.max()) * .10)
    emphasis = 1. + np.minimum((lengths / scale) ** 2, 36.)
    return np.where(agrees, emphasis / len(lengths), 0.)


def _spread(corners, weights, values, vertex_count, np):
    vectors = weights[:, :, None] * values[:, None, :]
    return np.stack([np.bincount(corners, weights=vectors[..., axis].ravel(), minlength=vertex_count)
                     for axis in range(values.shape[1])], axis=1)


def _solve_displacement(count, edges, free, rows, floor, np):
    """Matrix-free weighted least squares with a first-order smoothing penalty."""
    corners, coefficients, residuals, sample_weights = (np.concatenate(items) for items in zip(*rows))
    root = np.sqrt(sample_weights)[:, None]
    basis = coefficients * root
    flat_corners = corners.ravel()
    mass = np.bincount(flat_corners, weights=(basis ** 2).ravel(), minlength=count)
    start, end = edges.T
    smoothing = .08 * np.minimum(mass[start], mass[end])
    damping = .04 * mass + floor ** 2
    diagonal = mass + damping + np.bincount(np.r_[start, end], np.r_[smoothing, smoothing], minlength=count)

    def multiply(values):
        sampled = np.einsum("ij,ijk->ik", basis, values[corners])
        gradient = _spread(flat_corners, basis, sampled, count, np) + damping[:, None] * values
        edge_gradient = smoothing[:, None] * (values[start] - values[end])
        for axis in range(3):
            gradient[:, axis] += np.bincount(start, edge_gradient[:, axis], minlength=count)
            gradient[:, axis] -= np.bincount(end, edge_gradient[:, axis], minlength=count)
        gradient[~free] = 0.
        return gradient

    remainder = _spread(flat_corners, basis, residuals * root, count, np)
    remainder[~free] = 0.
    movement = np.zeros_like(remainder)
    direction = remainder / diagonal[:, None]
    energy = float(np.sum(remainder * direction))
    convergence = max(1e-26, energy * 1e-8)
    for _ in range(20):
        if energy <= convergence:
            break
        image = multiply(direction)
        denominator = float(np.sum(direction * image))
        if denominator <= 0.:
            break
        step = energy / denominator
        movement += step * direction
        remainder -= step * image
        preconditioned = remainder / diagonal[:, None]
        next_energy = float(np.sum(remainder * preconditioned))
        direction = preconditioned + (next_energy / energy) * direction
        energy = next_energy
    return movement


def _crosses(points, triangles, np):
    a, b, c = points[triangles].transpose(1, 0, 2)
    return np.cross(b - a, c - a)


def _unstable_vertices(before, after, triangles, edges, quad_diagonals, np):
    first, second = (_crosses(points, triangles, np) for points in (before, after))
    magnitude = np.linalg.norm(first, axis=1)
    new_magnitude = np.linalg.norm(second, axis=1)
    alignment = np.einsum("ij,ij->i", first, second)
    edge_before, edge_after = (np.linalg.norm(points[edges[:, 0]] - points[edges[:, 1]], axis=1)
                               for points in (before, after))
    unstable = (new_magnitude <= .25 * magnitude) | (alignment < .5 * magnitude * new_magnitude)
    collapsed_edge = edge_after < .40 * edge_before
    left, right = quad_diagonals.T
    previous_length = magnitude[left] * magnitude[right]
    current_length = new_magnitude[left] * new_magnitude[right]
    previous = np.divide(np.einsum("ij,ij->i", first[left], first[right]), previous_length,
                         out=np.zeros_like(previous_length), where=previous_length > 0.)
    current = np.divide(np.einsum("ij,ij->i", second[left], second[right]), current_length,
                        out=np.zeros_like(current_length), where=current_length > 0.)
    allowed = np.minimum(previous, np.maximum(0., previous - .5))
    folded = current < allowed - 1.e-10
    parts = (triangles[unstable], edges[collapsed_edge], triangles[left[folded]], triangles[right[folded]])
    return np.unique(np.concatenate([part.ravel() for part in parts]))


def _geometric_guard(before, after, triangles, edges, quad_diagonals, np):
    return not len(_unstable_vertices(before, after, triangles, edges, quad_diagonals, np))


def _straight_turns(polygons, incidences, np):
    wedges = defaultdict(list)
    for face in polygons:
        for index, vertex in enumerate(face):
            wedges[vertex].append((face[index - 1], face[(index + 1) % len(face)]))
    turns = []
    for vertex, pairs in wedges.items():
        if len(pairs) != 4:
            continue
        neighbours = {a for pair in pairs for a in pair}
        if len(neighbours) != 4 or any(len(incidences[tuple(sorted((vertex, a)))]) != 2 for a in neighbours):
            continue
        for a in sorted(neighbours):
            adjacent = {v for pair in pairs if a in pair for v in pair}
            others = neighbours - adjacent
            if len(others) == 1:
                b, = others
                if a < b:
                    turns.append((a, vertex, b))
    return np.asarray(turns, dtype=np.intp).reshape((-1, 3))


def _smooth_turns(points, turns, np):
    a, v, b = points[turns].transpose(1, 0, 2)
    incoming, outgoing = v - a, b - v
    alignment = np.einsum("ij,ij->i", incoming, outgoing)
    squares = np.einsum("ij,ij->i", incoming, incoming) * np.einsum("ij,ij->i", outgoing, outgoing)
    return (alignment > 0.) & (2. * alignment ** 2 >= squares)


def _stabilize(original, accepted, trial, triangles, edges, diagonals, preserve_turns, np):
    """Remove only motions that break an existing triangle or smooth continuation."""
    for _ in range(5):
        unstable = _unstable_vertices(original, trial, triangles, edges, diagonals, np)
        bad_turns = preserve_turns[~_smooth_turns(trial, preserve_turns, np)]
        vertices = np.unique(np.r_[unstable, bad_turns.ravel()])
        if not len(vertices):
            return True
        if np.array_equal(trial[vertices], accepted[vertices]):
            break
        trial[vertices] = accepted[vertices]
    return False


def _bounded(movement, limit, np):
    distance = np.linalg.norm(movement, axis=1)
    return movement * np.minimum(1., limit / np.maximum(distance, np.finfo(float).tiny))[:, None]


def _project_vertices(points, original, mapping, free, limits, checkpoint, np):
    """Project toward the oriented source sheet, taking a partial step if necessary."""
    moved = np.flatnonzero(free & np.any(points != original, axis=1))
    if not len(moved):
        return original.copy()
    target = mapping.target
    owner_by_vertex = [None] * len(points)
    for face, vertices in enumerate(target.layout.polygons):
        for vertex in vertices:
            if owner_by_vertex[vertex] is None:
                owner_by_vertex[vertex] = face
    target_triangles = np.asarray(target.layout.triangles, dtype=np.intp)
    vertex_normals = _spread(target_triangles.ravel(), np.ones_like(target_triangles),
                             _crosses(original, target_triangles, np), len(points), np)
    groups = defaultdict(list)
    for row, vertex in enumerate(moved):
        groups[mapping._source_projection(owner_by_vertex[vertex])].append(row)
    hit, weight = _nearest(points[moved], groups, checkpoint, np)
    source_triangles = np.asarray(mapping.source.layout.triangles, dtype=np.intp)[hit]
    projected = np.einsum("ij,ijk->ik", weight, np.asarray(mapping.source.points)[source_triangles])
    oriented = np.einsum("ij,ij->i", vertex_normals[moved], np.asarray(mapping.source.normals)[hit]) > 0.
    placement = original.copy()
    eligible = moved[oriented]
    placement[eligible] += _bounded(projected[oriented] - original[eligible], limits[eligible], np)
    return placement


def _rms(distances):
    return max(direction["rms_distance_world"] for direction in distances["directions"].values())


def _verified_gain(before, after, epsilon):
    if (after["max_sample_distance_world"] >= before["max_sample_distance_world"] - epsilon
            or _rms(after) >= _rms(before) - epsilon):
        return False
    for label, initial in before["directions"].items():
        trial = after["directions"][label]
        if (trial["rms_distance_world"] > initial["rms_distance_world"] + epsilon
                or trial["max_sample_distance_world"] > initial["max_sample_distance_world"] + epsilon
                or trial["opposed_native_centres"] > initial["opposed_native_centres"]):
            return False
        if any(trial["sheets"][sheet]["opposed_native_centres"] > row["opposed_native_centres"]
               for sheet, row in initial["sheets"].items()):
            return False
    return True


def _write_points(result, points):
    from maya.api import OpenMaya as om

    result.setPoints([om.MPoint(*point) for point in points], om.MSpace.kWorld)
    result.syncObject()


def _updated_mapping(mapping, result, scopes, checkpoint):
    updated = copy(mapping)
    updated.target = _NativeSurface(result, checkpoint)
    if (updated.target.layout != mapping.target.layout
            or _sheet_mapping(updated.source, updated.target, scopes) != mapping.target_to_source):
        raise GlobalTransferRejected("Surface fitting changed the candidate's native triangle or sheet indices.")
    return updated


def _opposed_motion_vertices(proposed, centres, reference, checkpoint, np):
    offenders = []
    for forward, samples in centres.items():
        earlier_corners, earlier_agreed = reference[forward]
        corners, _, _, agreed = _sample_residuals(proposed, forward, samples, checkpoint, np)
        newly_opposed = earlier_agreed & ~agreed
        offenders.extend((earlier_corners[newly_opposed].ravel(), corners[newly_opposed].ravel()))
    return np.unique(np.concatenate(offenders))


@dataclass(frozen=True)
class LocalizedSurfaceFitTrial:
    points: tuple
    faces: tuple
    parent_face_ids: tuple
    moved_vertices: tuple
    report: dict


def _local_closest(points, triangles, checkpoint, np):
    """Exact portable closest points in a bounded set of candidate triangles."""
    winners, weights, distances = [], [], []
    width = len(triangles)
    for start in range(0, len(points), 64):
        if checkpoint:
            checkpoint("Measuring the localized surface fit…")
        block = points[start:start + 64]
        coefficients, errors = _closest_rows(np.repeat(block, width, axis=0), np.tile(triangles, (len(block), 1, 1)))
        indices = np.argmin(errors.reshape(-1, width), axis=1)
        flat = width * np.arange(len(block)) + indices
        winners.extend(indices)
        weights.extend(coefficients[flat])
        distances.extend(errors[flat])
    return np.asarray(winners, dtype=np.intp), np.asarray(weights), np.asarray(distances)


def _local_region(faces, by_vertex, seed, sheet_faces):
    region = {seed}
    for _ in range(2):
        vertices = {vertex for face in region for vertex in faces[face]}
        region |= {f for vertex in vertices for f in by_vertex[vertex] if f in sheet_faces}
        if len(region) > 120:
            return ()
    return tuple(sorted(region))


def _fit_local_region(mapping, original, region, vertices, witness, source_faces, target_sheet, checkpoint, np):
    target = mapping.target
    source = mapping.source
    if checkpoint:
        checkpoint("Fitting both sides of a localized surface crease…")
    native = np.asarray(target.layout.triangles, dtype=np.intp)
    indices = [i for face in region for i in target.triangles_by_face[face]]
    local = native[indices]
    vertices = np.asarray(sorted(vertices), dtype=np.intp)
    local_ids = np.full(len(original), -1, dtype=np.intp)
    local_ids[vertices] = np.arange(len(vertices))
    source_geometry = np.asarray(source.triangle_points)
    source_faces = frozenset(source_faces)
    source_ids = [i for face in sorted(source_faces) for i in source.triangles_by_face[face]]
    distance = np.linalg.norm(source_geometry[source_ids] - witness, axis=2).min(axis=1)
    closest = np.argsort(distance, kind="stable")[:96]
    _, _, anchor = _local_closest(np.asarray([witness]), original[local], checkpoint, np)
    radius = max(float(distance.min()), 2.12 * float(anchor[0]))
    source_ids = np.asarray(source_ids)[closest[distance[closest] <= radius]]
    weights = np.asarray([(a / 4, b / 4, (4 - a - b) / 4)
                          for a in range(5) for b in range(5 - a)])
    training = np.einsum("wi,tic->twc", weights, source_geometry[source_ids]).reshape(-1, 3)
    if float(np.linalg.norm(training - witness, axis=1).min()) > 1.e-8:
        training = np.vstack((witness, training))
    full_projection = target.projection(target_sheet)
    fixed_hit, _, fixed_distance = _nearest_training(full_projection, training, checkpoint, np)
    edited = np.any(local_ids[local] >= 0, axis=1)
    fixed_distance = np.where(np.isin(fixed_hit, np.asarray(indices)[edited]), np.inf, fixed_distance)
    _, _, local_distance = _local_closest(training, original[local], checkpoint, np)
    forward_weights = np.where(np.minimum(local_distance, fixed_distance) >= .4 * anchor[0], 2., 1.)

    reverse_weights = np.asarray(((1 / 3, 1 / 3, 1 / 3), (.5, .5, 0), (.5, 0, .5), (0, .5, .5),
                                  (1., 0., 0.), (0., 1., 0.), (0., 0., 1.)))
    reverse_corners = np.repeat(local[edited], len(reverse_weights), axis=0)
    width = len(reverse_weights)
    reverse_weights = np.tile(reverse_weights, (np.count_nonzero(edited), 1))
    reverse_projections = defaultdict(list)
    for row, index in enumerate(np.asarray(indices)[edited]):
        reverse_projections[mapping._source_projection(target.layout.owners[index])].extend(
            range(row * width, (row + 1) * width))
    alternative = []
    for face in region:
        a, b, c, d = target.layout.polygons[face]
        opposite = set(target.layout.triangles[target.triangles_by_face[face][0]]) & set(
            target.layout.triangles[target.triangles_by_face[face][1]])
        alternative.extend(((a, b, d), (b, c, d)) if opposite == {a, c} else ((a, b, c), (a, c, d)))
    alternative = np.asarray(alternative)
    alternative = alternative[np.any(local_ids[alternative] >= 0, axis=1)]
    guards = [(part, _crosses(original, part, np)) for part in (local[edited], alternative)]
    positions = original.copy()
    floor = max(1.e-10, anchor[0] * 1.e-7)
    damp = .45
    regularize = np.eye(len(vertices)) * damp
    for _ in range(12):
        hits, weights, distance = _local_closest(training, positions[local], checkpoint, np)
        use = distance <= fixed_distance
        corners = local[hits[use]]
        weights = weights[use]
        residual = training[use] - np.einsum("ni,nic->nc", weights, positions[corners])
        reverse_points = np.einsum("ni,nic->nc", reverse_weights, positions[reverse_corners])
        hit, coefficients = _nearest(reverse_points, reverse_projections, checkpoint, np)
        reverse_delta = np.einsum("ni,nic->nc", coefficients, source_geometry[hit]) - reverse_points
        coefficients = np.r_[weights * forward_weights[use, None], reverse_weights * 1.75]
        ids = local_ids[np.r_[corners, reverse_corners]]
        matrix = np.zeros((len(ids), len(vertices)))
        rows, columns = np.nonzero(ids >= 0)
        np.add.at(matrix, (rows, ids[rows, columns]), coefficients[rows, columns])
        rhs = np.r_[residual * forward_weights[use, None], reverse_delta * 1.75,
                    damp * (original[vertices] - positions[vertices])]
        delta = np.linalg.lstsq(np.vstack((matrix, regularize)), rhs, rcond=None)[0]
        if float(np.linalg.norm(delta, axis=1).max()) <= floor:
            break
        for scale in (1., .5, .25, .125, .0625, .03125):
            trial = positions.copy()
            trial[vertices] += delta * scale
            if all(np.all(np.einsum("ij,ij->i", _crosses(trial, part, np), normals) >
                          .015 * np.sum(normals ** 2, axis=1)) for part, normals in guards):
                positions = trial
                break
        else:
            break
    return positions - original


def _nearest_training(projection, points, checkpoint, np):
    rows = []
    for i in range(0, len(points), 128):
        if checkpoint:
            checkpoint("Finding the measured source samples near this crease…")
        rows.append(projection.nearest_batch(points[i:i + 128]))
    return tuple(np.concatenate(columns) for columns in zip(*rows))


def _split_native_quad(points, native, np):
    """Make the measured diagonal real topology while keeping the four outer edges."""
    halves = [list(row) for row in native]
    a, b = sorted(set(halves[0]) & set(halves[1]))
    midpoint = len(points)
    points.append((np.asarray(points[a]) + points[b]) * .5)
    children = []
    for start_triangle, half in zip(native, halves):
        join = next(i for i, end in enumerate(half) if {half[i - 1], end} == {a, b})
        half.insert(join, midpoint)
        ring = np.asarray([points[v] for v in half])
        centre = ring.mean(axis=0)
        inner = centre + .60 * (ring - centre)
        inner[join] = centre + .78 * (ring[join] - centre)
        start = len(points)
        points.extend(inner)
        strip = [(half[i], half[(i + 1) % 4], start + (i + 1) % 4, start + i) for i in range(4)]
        strip.append(tuple(range(start, start + 4)))
        coordinates = np.asarray(points)
        expected = _crosses(coordinates, np.asarray([start_triangle]), np)[0]
        for diagonal in ([(0, 1, 2), (0, 2, 3)], [(0, 1, 3), (1, 2, 3)]):
            triangles = np.asarray(strip)[:, diagonal].reshape(-1, 3)
            if np.any(_crosses(coordinates, triangles, np) @ expected <= np.dot(expected, expected) * 1.e-8):
                raise ValueError("A protected-diagonal child collapsed or reversed.")
        children.extend(strip)
    return children


def _boundary_edges(faces):
    counts = Counter((face[i - 1], vertex) for face in faces for i, vertex in enumerate(face))
    result = {}
    for edge, count in counts.items():
        reverse = counts[edge[::-1]]
        if count > 1:
            raise ValueError("A localized patch repeated a directed edge.")
        if not reverse:
            result[edge] = count
    return result


def _fit_subdivision(before, after, polygons, native_by_face, split, np):
    """Return paired layouts with exact oriented patch boundaries and stable vertex IDs."""
    old, new = list(before), list(after)
    faces, native = list(polygons), list(native_by_face)
    parents = list(range(len(faces)))
    for face in sorted(split):
        original = polygons[face]
        saved = native_by_face[face]
        if (len(saved) != 2 or len(set(saved[0]) & set(saved[1])) != 2
                or set(saved[0]) | set(saved[1]) != set(original)):
            raise ValueError("The saved native triangles do not form an indexed quad.")
        baseline = _split_native_quad(old, saved, np)
        children = _split_native_quad(new, saved, np)
        if baseline != children or _boundary_edges(children) != _boundary_edges([original]):
            raise ValueError("The localized split changed the oriented patch boundary.")
        faces[face] = children[0]
        faces.extend(children[1:])
        parents.extend([face] * (len(children) - 1))
        triangles = [((a, b, c), (a, c, d)) for a, b, c, d in children]
        native[face] = triangles[0]
        native.extend(triangles[1:])
    return np.asarray(old), np.asarray(new), tuple(faces), tuple(native), tuple(parents)


def _fit_contact_pairs(before, after, native, alternate, edited, checkpoint, np, triangle_budget):
    from maya_retopology_quad_recovery import native_self_contact

    layout = alternate.reshape(-1, 3) if alternate is not None else np.asarray(native).reshape(-1, 3)
    changed = np.isin(np.arange(len(layout)) // 2, edited)
    extent = np.r_[before[layout[changed]].reshape(-1, 3), after[layout[changed]].reshape(-1, 3)]
    geometry = before[layout]
    nearby = ((geometry.max(axis=1) >= extent.min(axis=0)).all(axis=1) &
              (geometry.min(axis=1) <= extent.max(axis=0)).all(axis=1))
    selected = np.flatnonzero(changed | nearby)
    if len(selected) > triangle_budget:
        raise ValueError("Localized contact verification exceeded its triangle budget.")
    options = dict(edited_triangles=np.flatnonzero(changed[selected]).tolist(), collect_all=True,
                   checkpoint=checkpoint, seconds=4., max_work=350000)
    scans = [native_self_contact(points, layout[selected], **options) for points in (before, after)]
    if any(scan["status"] == "incomplete" for scan in scans):
        raise ValueError("Localized contact verification did not finish.")
    return {(int(selected[i]) // 2, int(selected[j]) // 2)
            for i, j in set(scans[1]["pairs"]) - set(scans[0]["pairs"])}


def _local_fit_guard(before, after, faces, native, edited, checkpoint, np, *, triangle_budget=2500):
    alternate = np.asarray(native, dtype=np.intp).copy()
    for face in edited:
        a, b, c, d = faces[face]
        diagonal = set(native[face][0]) & set(native[face][1])
        alternate[face] = ((a, b, d), (b, c, d)) if diagonal == {a, c} else ((a, b, c), (a, c, d))
    for layout in (np.asarray(native), alternate):
        triangles = layout[edited].reshape(-1, 3)
        normals = _crosses(before, triangles, np)
        updated = _crosses(after, triangles, np)
        if np.any(np.einsum("ij,ij->i", normals, updated) <= .04 * np.sum(normals ** 2, axis=1)):
            raise ValueError("A localized fit collapsed or reversed a possible native triangle.")
    native_contacts = _fit_contact_pairs(before, after, native, None, edited, checkpoint, np, triangle_budget)
    alternate_contacts = _fit_contact_pairs(before, after, native, alternate, edited, checkpoint, np, triangle_budget)
    return native_contacts, alternate_contacts


def _distributed_fit_trial(mapping, distances, original, polygons, native, free, vertex_faces, incidences,
                           checkpoint, np):
    """Fit the strongest residuals across a sheet without moving its verified constraints."""
    source_to_result = distances["directions"]["source_to_result"]["rms_distance_world"]
    result_to_source = distances["directions"]["result_to_source"]["rms_distance_world"]
    if source_to_result <= result_to_source or len(polygons) > 8000:
        return
    if checkpoint:
        checkpoint("Fitting distributed surface residuals on the original indexed sheets…")
    original_rows = audit_global_rows(original, polygons, checkpoint=checkpoint)
    edges = np.asarray(tuple(incidences), dtype=np.intp)
    span = distances["source_diagonal_world"]
    epsilon = max(1.e-12, span * 1.e-9)
    limits = np.full(len(original), span * .014)
    edge_lengths = np.linalg.norm(original[edges[:, 0]] - original[edges[:, 1]], axis=1)
    for endpoint in edges.T:
        np.minimum.at(limits, endpoint, .48 * edge_lengths)
    rows = []
    for forward, start in ((True, mapping.source), (False, mapping.target)):
        samples = _native_samples(start, np)
        corners, bary, residuals, agrees = _sample_residuals(mapping, forward, samples, checkpoint, np)
        rows.append((corners, bary, residuals, _weights(residuals, agrees, epsilon, np)))
    movement = _bounded(_solve_displacement(len(original), edges, free, rows, epsilon, np), limits, np)
    lengths = np.linalg.norm(movement, axis=1)
    ranked = np.argsort(-lengths, kind="stable")[:len(original) // 8]
    active = ranked[free[ranked] & (lengths[ranked] > epsilon)]
    if not len(active):
        return
    triangles = np.asarray(mapping.target.layout.triangles, dtype=np.intp)
    diagonals = np.asarray(mapping.target.triangles_by_face, dtype=np.intp)
    turns = _straight_turns(polygons, incidences, np)
    preserve_turns = turns[_smooth_turns(original, turns, np)]
    trial = original.copy()
    # Preserve the least-squares compromise. Snapping each new vertex to
    # the surface can undo the gain at an original native corner or crease.
    trial[active] += .65 * movement[active]
    fixed_contact_vertices = set()
    for _ in range(2):
        if not _stabilize(original, original, trial, triangles, edges, diagonals, preserve_turns, np):
            return
        moved = tuple(np.flatnonzero(np.any(trial != original, axis=1)).tolist())
        if not moved:
            return
        edited = sorted(set().union(*(vertex_faces[i] for i in moved)))
        existing, alternate = _local_fit_guard(original, trial, polygons, native, edited, checkpoint, np,
                                               triangle_budget=16000)
        if existing:
            return
        if not alternate:
            break
        fixed = sorted({vertex for pair in alternate for face in pair for vertex in polygons[face]})
        fixed_contact_vertices.update(fixed)
        trial[fixed] = original[fixed]
    else:
        return
    displacement = trial - original
    estimated = []
    for corners, bary, residuals, _ in rows:
        baseline = np.linalg.norm(residuals, axis=1)
        proposed = np.linalg.norm(residuals - np.einsum("ij,ijk->ik", bary, displacement[corners]), axis=1)
        initial_rms, fitted_rms = (float(np.sqrt(np.mean(values ** 2))) for values in (baseline, proposed))
        if proposed.max() > baseline.max() + epsilon or fitted_rms > initial_rms + epsilon:
            return
        estimated.append((initial_rms, fitted_rms))
    if estimated[0][1] >= estimated[0][0] * .95:
        return
    trial_rows = audit_global_rows(trial, polygons, checkpoint=checkpoint)
    if any(trial_rows[key] + epsilon < original_rows[key] for key in _ROW_METRICS):
        return
    return LocalizedSurfaceFitTrial(
        tuple(map(tuple, trial.tolist())), polygons, tuple(range(len(polygons))), moved,
        dict(method="distributed_bidirectional_fit", split_faces=[], moved_vertex_count=len(moved),
             affected_face_count=len(edited), protected_contact_vertex_count=len(fixed_contact_vertices),
             estimated_source_rms_before_world=estimated[0][0],
             estimated_source_rms_after_world=estimated[0][1],
             max_vertex_movement_world=float(np.linalg.norm(displacement, axis=1).max()),
             original_vertex_prefix_stable=True, oriented_patch_boundary_preserved=True,
             indexed_contact_comparison="no_new_local_pairs"))


def iter_localized_surface_fit_trials(mapping, *, protected_vertices=(), checkpoint=None, max_witnesses=3,
                                      distances=None, rejections=None):
    """Yield bounded pure geometry proposals for normal native reconstruction and acceptance."""
    rejected = defaultdict(int) if rejections is None else rejections
    try:
        import numpy as np
    except ImportError:
        rejected["NumPy is unavailable."] = 1
        return

    target, source = mapping.target, mapping.source
    if distances is None:
        distances = mapping.measure_geometry()
    directions = distances.get("directions", {}).get("source_to_result", {})
    witnesses = [row.get("worst_sample") for row in directions.get("sheets", {}).values()]
    witnesses = [row for row in witnesses if row and row.get("distance_world", 0.) > 0.]
    witnesses.sort(key=lambda row: (-row["distance_world"], row["source_face_id"], row["result_face_id"]))
    if not witnesses:
        rejected["no_source_to_result_witness"] = rejected.get("no_source_to_result_witness", 0) + 1
        return
    vertices = defaultdict(set)
    original = np.asarray(target.points)
    polygons = tuple(map(tuple, target.layout.polygons))
    native = tuple(tuple(target.layout.triangles[index] for index in indices)
                   for indices in target.triangles_by_face)
    protected_vertices = frozenset(protected_vertices)
    free = _protected_vertices(polygons, target.sheet_by_face, len(original), protected_vertices, np)
    for face, polygon in enumerate(polygons):
        for vertex in polygon:
            vertices[vertex].add(face)
    all_edges = _edge_faces(polygons)
    yielded = 0
    if max_witnesses and "source_diagonal_world" in distances:
        try:
            distributed = _distributed_fit_trial(mapping, distances, original, polygons, native, free, vertices,
                                                  all_edges, checkpoint, np)
        except (GlobalTransferRejected, ValueError, np.linalg.LinAlgError) as error:
            reason = str(error)
            rejected[reason] = rejected.get(reason, 0) + 1
        else:
            if distributed is not None:
                yield distributed
    for record in witnesses[:max(0, min(3, max_witnesses))]:
        face, source_face = record["result_face_id"], record["source_face_id"]
        point = np.asarray(record["point_world"])
        sheet = target.sheet_by_face[face]
        sheet_faces = frozenset(target.sheets[sheet])
        edge_triangles, bary, baseline = _local_closest(np.asarray([point]), original[np.asarray(native[face])],
                                                       checkpoint, np)
        carrier = set(polygons[face])
        support = [v for v, weight in zip(native[face][int(edge_triangles[0])], bary[0]) if weight > 1.e-7]
        if len(support) == 2:
            incident = sorted(i for i in all_edges.get(tuple(sorted(support)), ()) if i in sheet_faces)
            if incident:
                face = incident[0]
                carrier.update(v for i in incident for v in polygons[i])
        region = _local_region(polygons, vertices, face, sheet_faces)
        region_set = frozenset(region)
        interior = {v for i in region for v in polygons[i] if free[v] and vertices[v] <= region_set}
        if not interior:
            rejected["no_free_local_region"] = rejected.get("no_free_local_region", 0) + 1
            continue
        source_faces = source.sheets[source.sheet_by_face[source_face]]
        try:
            move = _fit_local_region(mapping, original, region, interior, point, source_faces, sheet, checkpoint, np)
        except (GlobalTransferRejected, np.linalg.LinAlgError):
            reason = "The localized fit could not solve its indexed correspondence."
            rejected[reason] = rejected.get(reason, 0) + 1
            continue
        carrier &= interior
        if not carrier:
            rejected["no_free_witness_carrier"] = rejected.get("no_free_witness_carrier", 0) + 1
            continue
        for scale in (.4, .32, .55):
            trial = original.copy()
            ids = sorted(carrier)
            trial[ids] += scale * move[ids]
            moved = tuple(i for i in ids if np.any(trial[i] != original[i]))
            if not moved:
                rejected["no_measurable_movement"] = rejected.get("no_measurable_movement", 0) + 1
                continue
            edited = sorted(set().union(*(vertices[i] for i in moved)))
            attempted = np.asarray([t for i in edited for t in native[i]], dtype=np.intp)
            _, _, current = _local_closest(np.asarray([point]), trial[attempted], checkpoint, np)
            if current[0] >= baseline[0] * .97:
                rejected["local_witness_gain"] = rejected.get("local_witness_gain", 0) + 1
                continue
            try:
                existing, alternate = _local_fit_guard(original, trial, polygons, native, edited, checkpoint, np)
                if existing:
                    raise ValueError("The localized movement introduced saved-layout contacts.")
                split = {i for pair in alternate for i in pair if i in edited}
                scopes = mapping.source_face_scopes
                # Mixed-scope quads may share frozen corners. The split keeps
                # those corner IDs and every existing outer edge exactly.
                if len(split) > 2 or any(set(polygons[i]) <= protected_vertices or
                                         (scopes is not None and len(scopes[i]) == 1) for i in split):
                    raise ValueError("The diagonal stabilization would change a protected or oversized region.")
                old, new, faces, stabilized, parents = _fit_subdivision(original, trial, polygons, native, split, np)
                if split:
                    affected = sorted(set(edited) | set(range(len(polygons), len(faces))))
                    first, second = _local_fit_guard(old, new, faces, stabilized, affected, checkpoint, np)
                    if first or second:
                        raise ValueError("The stabilized split still introduced localized contacts.")
            except ValueError as error:
                reason = str(error)
                rejected[reason] = rejected.get(reason, 0) + 1
                continue
            report = dict(method="localized_bidirectional_fit", source_face=source_face, result_face=face,
                          witness_before_world=float(record["distance_world"]),
                          witness_after_world=float(current[0]), split_faces=sorted(split),
                          moved_vertex_count=len(moved), original_vertex_prefix_stable=True,
                          oriented_patch_boundary_preserved=True, indexed_contact_comparison="no_new_local_pairs")
            yielded += 1
            yield LocalizedSurfaceFitTrial(tuple(map(tuple, new.tolist())), faces, parents, moved, report)
            if yielded >= 3:
                return


def fit_global_surface(source, result, scopes, correspondence, distances, *, protected_vertices=(), checkpoint=None):
    """Improve a disposable Maya quad candidate, preserving all indexed rims and authored constraints."""
    try:
        import numpy as np
    except ImportError:
        return correspondence, distances, {"status": "unavailable", "reason": "NumPy is unavailable."}

    mapping, current = correspondence, distances
    original = np.asarray(mapping.target.points)
    polygons = mapping.target.layout.polygons
    triangles = np.asarray(mapping.target.layout.triangles, dtype=np.intp)
    quad_diagonals = np.asarray(mapping.target.triangles_by_face, dtype=np.intp)
    if source.numVertices != len(mapping.source.points) or result.numVertices != len(original):
        raise ValueError("Surface fitting requires the previously measured source and target.")
    incidences = _edge_faces(polygons)
    edges = np.asarray(tuple(incidences), dtype=np.intp)
    free = _protected_vertices(polygons, mapping.target.sheet_by_face, len(original), tuple(protected_vertices), np)
    position = original.copy()
    report = dict(status="unchanged", accepted_steps=0, tried_steps=0,
                  protected_vertex_count=int(np.sum(~free)), before_max_distance=distances["max_sample_distance_world"],
                  before_rms_distance=_rms(distances))
    rejected = defaultdict(int)
    report["rejected_steps"] = rejected
    span = float(np.linalg.norm(np.ptp(np.asarray(mapping.source.points), axis=0)))
    epsilon = max(1.e-12, span * 1.e-9)
    if not (np.any(free) and len(edges) and span > 0. and report["before_max_distance"] > epsilon):
        return correspondence, distances, report
    limits = np.full(len(original), span * .014)
    edge_lengths = np.linalg.norm(original[edges[:, 0]] - original[edges[:, 1]], axis=1)
    for end in edges.T:
        np.minimum.at(limits, end, .48 * edge_lengths)
    limits[~free] = 0.
    source_samples = _native_samples(mapping.source, np)
    target_samples = _native_samples(mapping.target, np)
    samples_by_direction = {True: source_samples, False: target_samples}
    centre_masks = {forward: weights[:, 0] == 1. / 3. for forward, (_, weights) in samples_by_direction.items()}
    centre_samples = {}
    for forward, (indices, weights) in samples_by_direction.items():
        mask = centre_masks[forward]
        centre_samples[forward] = indices[mask], weights[mask]
    row_quality = audit_global_rows(position, polygons, checkpoint=checkpoint)
    straight_turns = _straight_turns(polygons, incidences, np)
    scene_edited = False
    try:
        for _ in range(2):
            rows = []
            reference_centres = {}
            for forward, samples in samples_by_direction.items():
                corners, coefficients, residuals, agrees = _sample_residuals(mapping, forward, samples, checkpoint, np)
                mask = centre_masks[forward]
                reference_centres[forward] = corners[mask], agrees[mask]
                rows.append((corners, coefficients, residuals, _weights(residuals, agrees, epsilon, np)))
            movement = _bounded(_solve_displacement(len(position), edges, free, rows, epsilon, np), limits, np)
            if float(np.linalg.norm(movement, axis=1).max()) <= epsilon:
                break
            preserve_turns = straight_turns[_smooth_turns(position, straight_turns, np)]
            for scale in (1., .5, .25, .125):
                trial = original + _bounded(position + scale * movement - original, limits, np)
                trial = _project_vertices(trial, position, mapping, free, scale * limits, checkpoint, np)
                trial = original + _bounded(trial - original, limits, np)
                if np.array_equal(trial, position):
                    rejected["movement_limit"] += 1
                    continue
                candidate = None
                for _ in range(3):
                    if not _stabilize(original, position, trial, triangles, edges, quad_diagonals, preserve_turns, np):
                        rejected["native_triangle_shape"] += 1
                        break
                    if np.array_equal(trial, position):
                        rejected["unchanged_after_shape_guards"] += 1
                        break
                    quality = audit_global_rows(trial, polygons, checkpoint=checkpoint)
                    if any(quality[key] + epsilon < row_quality[key] for key in _ROW_METRICS):
                        rejected["quad_row_quality"] += 1
                        break
                    report["tried_steps"] += 1
                    scene_edited = True
                    _write_points(result, trial)
                    try:
                        projected = _updated_mapping(mapping, result, scopes, checkpoint)
                    except GlobalTransferRejected:
                        rejected["native_layout"] += 1
                        break
                    unsafe = _opposed_motion_vertices(projected, centre_samples, reference_centres, checkpoint, np)
                    if not len(unsafe):
                        candidate = projected
                        break
                    if np.array_equal(trial[unsafe], position[unsafe]):
                        rejected["opposed_native_centres"] += 1
                        break
                    trial[unsafe] = position[unsafe]
                else:
                    rejected["opposed_native_centres"] += 1
                if candidate is None:
                    if scene_edited:
                        _write_points(result, position)
                    continue
                measured = candidate.measure_geometry(tolerance=distances.get("tolerance_world"))
                if not _verified_gain(current, measured, epsilon):
                    rejected["bidirectional_geometry"] += 1
                    _write_points(result, position)
                    continue
                # Verify the evaluated Maya coordinates still hold all frozen vertices and angle gates.
                evaluated = np.asarray(candidate.target.points)
                evaluated_quality = audit_global_rows(evaluated, polygons, checkpoint=checkpoint)
                if (not np.array_equal(evaluated[~free], original[~free])
                        or not _geometric_guard(original, evaluated, triangles, edges, quad_diagonals, np)
                        or any(evaluated_quality[key] + epsilon < row_quality[key] for key in _ROW_METRICS)):
                    rejected["evaluated_geometry"] += 1
                    _write_points(result, position)
                    continue
                mapping, current, position, row_quality = candidate, measured, evaluated, evaluated_quality
                report["accepted_steps"] += 1
                break
            else:
                break
        if report["accepted_steps"]:
            report.update(status="accepted", moved_vertex_count=int(np.count_nonzero(np.any(position != original, axis=1))),
                          after_max_distance=current["max_sample_distance_world"], after_rms_distance=_rms(current),
                          row_quality=row_quality)
        return mapping, current, report
    except BaseException:
        if scene_edited:
            _write_points(result, original)
        raise
