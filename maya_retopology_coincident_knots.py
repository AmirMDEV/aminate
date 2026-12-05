"""Synchronize child edges of an exact prepared cover without welding its sides."""

from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from fractions import Fraction
from math import dist, isfinite, ulp
from time import monotonic

from maya_retopology_authored_transition import _least_split_edges, _parity_graph, _route_visits


@dataclass(frozen=True)
class CoincidentKnotPlan:
    points: tuple
    quads: tuple
    prepared_owners: tuple
    prepared_corner_weights: tuple
    parent_quads: tuple
    edited_quads: tuple
    result_edge_children: dict
    synchronized_edges: tuple
    parity_edges: tuple
    normalized_vertices: tuple
    skipped_groups: tuple
    coupled_parity_knots: int = 0
    guide_loops: tuple = ()


def _edge(a, b):
    return (a, b) if a < b else (b, a)


def _sides(row):
    return zip(row, row[1:] + row[:1], strict=True)


def _uses(rows):
    uses = defaultdict(list)
    for face, row in enumerate(rows):
        for a, b in _sides(row):
            uses[_edge(a, b)].append((face, a, b))
    return uses


def _mix(a, b, t):
    return tuple(x + t*(y-x) for x, y in zip(a, b, strict=True))


def _turn(a, b, c):
    return (b[1]-a[1])*(c[2]-a[2]) - (b[2]-a[2])*(c[1]-a[1])


def _convex(rows):
    return all(_turn(rows[i-1], a, rows[(i+1) % len(rows)]) > 0 for i, a in enumerate(rows))


def _centre(rows):
    return tuple(sum(axis)/len(rows) for axis in zip(*rows, strict=True))


def _fill_ring(ring, weights, allocate):
    chart = tuple(weights[v] for v in ring)
    for offset in (0, 1):
        rotated = ring[offset:] + ring[:offset]
        center = _centre(chart)
        triples = [(rotated[i], rotated[i+1], rotated[(i+2) % len(ring)]) for i in range(0, len(ring), 2)]
        if all(_convex((center, *(weights[v] for v in row))) for row in triples):
            pivot = allocate(center)
            return tuple((pivot, *row) for row in triples)

    center = _centre(chart)
    # A slight convex radial offset makes collinear boundary samples
    # strictly convex on the inner ring, while the outer ring stays fixed.
    for exponent in range(2, 46):
        epsilon = Fraction(1, 2**exponent)
        inner = tuple(_mix(center, p, 1/(2 + epsilon * sum((u-v)**2 for u, v in zip(p, center, strict=True))))
                      for p in chart)
        if (_convex(inner) and all(_convex((chart[i-1], chart[i], inner[i], inner[i-1]))
                                   for i in range(len(ring)))):
            inset = tuple(allocate(row) for row in inner)
            collar = tuple((ring[i-1], ring[i], inset[i], inset[i-1]) for i in range(len(ring)))
            fan = tuple((inset[0], inset[i], inset[i+1], inset[i+2]) for i in range(1, len(ring)-2, 2))
            return collar + fan
    raise ValueError("A knot transition could not produce strictly convex quads.")


def _fill_guide_cell(ring, weights, allocate, guide_counts, guide_sides):
    """Retile one chart while keeping the original guide corners and new row vertices regular."""
    def accepts(children):
        incidences = Counter(v for row in children for v in row if v in guide_counts)
        return incidences == guide_counts

    # Each outer ear removes two consecutive vertices. Reject branches as
    # soon as they retire a guide vertex with an incorrect fan.
    attempts = 192

    def ears(boundary, cut):
        nonlocal attempts
        attempts -= 1
        if attempts <= 0:
            return None
        if len(boundary) == 4:
            children = cut + (boundary,)
            if _convex(tuple(weights[v] for v in boundary)) and accepts(children):
                return children
            return None
        for offset in range(len(boundary)):
            row = boundary[offset:] + boundary[:offset]
            ear = row[:4]
            if not _convex(tuple(weights[v] for v in ear)):
                continue
            chosen = cut + (ear,)
            if any(v in guide_counts and sum(v in q for q in chosen) != guide_counts[v] for v in ear[1:3]):
                continue
            if children := ears((row[0], *row[3:]), chosen):
                return children
        return None

    if len(ring) <= 16 and (children := ears(ring, ())):
        return children

    center = _centre(tuple(weights[v] for v in ring))
    for offset in (0, 1):
        row = ring[offset:] + ring[:offset]
        triples = tuple((row[i], row[i+1], row[(i+2) % len(row)]) for i in range(0, len(row), 2))
        if accepts(triples) and all(_convex((center, *(weights[v] for v in tri))) for tri in triples):
            pivot = allocate(center)
            return tuple((pivot, *tri) for tri in triples)

    # Keep this guide side in one local strip. Terminate the strip at the
    # first lateral boundary knots, leaving the original guide ends in one
    # face and each inserted guide knot in two.
    for near, right, far, left in guide_sides:
        a, b = weights[near[0]], weights[near[-1]]
        first, last = left[-2], right[1]
        d, c = weights[first], weights[last]
        axis = next(i for i, (x, y) in enumerate(zip(a, b, strict=True)) if x != y)
        for inset in (Fraction(1, 2), Fraction(2, 3), Fraction(3, 4), Fraction(1, 3)):
            temporary = {}

            def preview(row):
                v = -1-len(temporary)
                temporary[v] = row
                return v

            middle = [first]
            for v in near[1:-1]:
                t = (weights[v][axis]-a[axis])/(b[axis]-a[axis])
                middle.append(preview(_mix(weights[v], _mix(d, c, t), inset)))
            middle.append(last)
            chart = weights | temporary
            strip = tuple((a, b, v, u) for a, b, u, v in
                          zip(near[:-1], near[1:], middle[:-1], middle[1:], strict=True))
            if not all(_convex(tuple(chart[v] for v in q)) for q in strip):
                continue
            back = (right[1:-1] + far[:-1] + left[:-1])
            end = back.index(first)
            rest = (*middle, *back[1:end])
            if len(rest) < 4 or len(rest) % 2:
                continue
            try:
                inside = _fill_ring(rest, chart, preview)
                chart.update(temporary)
                children = strip + inside
                if not accepts(children):
                    continue
                _verify_cell(ring, children, chart)
            except ValueError:
                continue
            assigned = {v: allocate(row) for v, row in temporary.items()}
            return tuple(tuple(assigned.get(v, v) for v in q) for q in children)
    raise ValueError("A knot transition could not preserve the ordered guide row inside its source chart.")


def _split_guide_rows(loops, children):
    result = []
    for row in loops:
        expanded = []
        for a, b in _sides(row):
            chain = children.get(_edge(a, b), _edge(a, b))
            expanded.extend(chain[:-1] if a < b else chain[:0:-1])
        result.append(tuple(expanded))
    return tuple(result)


def _verify_cell(ring, children, weights):
    def area(vertices):
        chart = tuple(weights[v] for v in vertices)
        return sum(a[1]*b[2]-a[2]*b[1] for a, b in _sides(chart))

    used = _uses(children)
    boundary = {(uses[0][1], uses[0][2]) for uses in used.values() if len(uses) == 1}
    if (boundary != set(_sides(ring))
            or any(len(uses) != 1 and (len(uses) != 2 or uses[0][1:] != uses[1][:0:-1])
                   for uses in used.values())
            or any(not _convex(tuple(weights[v] for v in row)) for row in children)
            or sum(area(row) for row in children) != area(ring)):
        raise ValueError("A knot transition lost an oriented owner partition.")


def _world(weights, triangle, points):
    terms = zip(*[points[v] for v in triangle], strict=True)
    return tuple(float(sum(Fraction(value)*w for value, w in zip(axis, weights, strict=True))) for axis in terms)


def _canonical_row(row, budget):
    row = tuple(map(Fraction, row))
    if len(row) != 3 or min(row) < -budget or abs(sum(row)-1) > budget:
        raise ValueError("A prepared corner lies outside its registered owner.")
    values = [max(v, Fraction(0)).limit_denominator(2**32) for v in row]
    pivot = max(range(3), key=values.__getitem__)
    values[pivot] += 1-sum(values)
    if sum(abs(a-b) for a, b in zip(row, values, strict=True)) > budget:
        raise ValueError("The prepared corner repair exceeds the barycentric roundoff budget.")
    return tuple(values)


def _coincident_edges(points, triangle_uses):
    grouped = defaultdict(list)
    for edge in triangle_uses:
        a, b = sorted((points[v] for v in edge))
        if a != b:
            grouped[a, b].append(edge)
    return [(ends, tuple(sorted(edges))) for ends, edges in sorted(grouped.items()) if len(edges) > 1]


def _matches_witness(edges, triangle_uses, contact_pairs):
    return any(_edge(a[0], b[0]) in contact_pairs
               for i, left in enumerate(edges) for right in edges[i+1:]
               for a in triangle_uses[left] for b in triangle_uses[right])


def _coupled_parity_option(quads, points, uses, odd, rim, protected, options, check):
    adjacent, openings = _parity_graph(quads, points, uses, odd, rim, protected)
    closed = {}

    def closed_mask(faces):
        parity = set()
        for face in faces:
            if face not in closed:
                component = {i for i, _ in _route_visits(face, adjacent, {})}
                label = min(component) if component.isdisjoint(openings) else None
                closed.update(dict.fromkeys(component, label))
            if closed[face] is not None:
                parity.symmetric_difference_update((closed[face],))
        return parity

    needed = closed_mask(odd)
    if not needed:
        return None
    for option in options:
        check()
        _, _, _, splits = option
        touched = [face for edge, _ in splits for face, _, _ in uses[edge]]
        if closed_mask(touched) == needed:
            balanced = tuple(sorted(set(odd).symmetric_difference(
                face for face, count in Counter(touched).items() if count % 2)))
            return option, balanced
    return None


def synchronize_coincident_edge_knots(source_points, source_triangles, points, quads, prepared_owners,
                                     prepared_corner_weights, *, coverage_passed, contact_pairs=None,
                                     locked_result_edges=(), excluded_prepared_owners=(),
                                     skip_locked_groups=False, max_synchronized_groups=None,
                                     max_edited_quads=128, seconds=12.,
                                     barycentric_roundoff=1e-12, guide_loops=(), checkpoint=None):
    """Conform coincident whole prepared edges of a certified single-owner quad cover.

    Ordered corner rows follow each prepared source triangle's vertex order.
    Exact XYZ endpoint identity groups prepared edges. Existing indexed shared
    vertices stay shared and a newly synchronized point gets one ID per
    prepared edge. Separate per-owner corner rows preserve transfer identity.
    The result's two native diagonal choices stay within the same owner.
    Locked edges keep their indexed chain. Any existing vertex XYZ normalized
    within its owner roundoff budget is listed separately.
    Partial collinear overlaps require a different constraint and stay outside
    this repair. A fresh real native contact proof is required after storage.
    """
    if not coverage_passed:
        raise ValueError("Knot repair requires an independently certified prepared cover.")
    if max_edited_quads < 0 or not isfinite(seconds) or seconds <= 0.:
        raise ValueError("Knot repair needs a positive finite time budget.")
    if max_synchronized_groups is not None and max_synchronized_groups < 0:
        raise ValueError("The coincident group budget cannot be negative.")
    budget = Fraction(barycentric_roundoff)
    if not 0 <= budget < Fraction(1, 100_000):
        raise ValueError("Invalid prepared corner roundoff budget.")
    deadline = monotonic() + seconds

    def check(message=None):
        if monotonic() >= deadline:
            raise ValueError("Coincident-edge knot repair reached its time limit.")
        if checkpoint is not None and message:
            checkpoint(message)

    source_points = tuple(tuple(Fraction(v) for v in p) for p in source_points)
    triangles, quads = tuple(map(tuple, source_triangles)), tuple(map(tuple, quads))
    points = list(map(tuple, points))
    owners = tuple(prepared_owners)
    raw_rows = tuple(tuple(map(tuple, corners)) for corners in prepared_corner_weights)
    guide_loops = tuple(map(tuple, guide_loops))
    guide_vertices = {v for row in guide_loops for v in row}
    guide_edges = {_edge(a, b) for row in guide_loops for a, b in _sides(row)}
    if (len(quads) != len(owners) or len(quads) != len(raw_rows)
            or any(len(face) != 4 or len(set(face)) != 4 or min(face) < 0 or max(face) >= len(points)
                   for face in quads)
            or any(len(face) != 3 or len(set(face)) != 3 or min(face) < 0 or max(face) >= len(source_points)
                   for face in triangles)
            or any((bool(rows) if owner is None else len(rows) != 4 or not 0 <= owner < len(triangles))
                   for owner, rows in zip(owners, raw_rows, strict=True))):
        raise ValueError("Invalid prepared owner or quad corner registration.")
    source_uses, result_uses = _uses(triangles), _uses(quads)
    pairs = None if contact_pairs is None else {_edge(*pair) for pair in contact_pairs}
    groups, skipped, unselected = [], [], set()
    for ends, edges in _coincident_edges(source_points, source_uses):
        if pairs is not None and not _matches_witness(edges, source_uses, pairs):
            unselected.update(edges)
            continue
        if any(owner in excluded_prepared_owners for edge in edges for owner, _, _ in source_uses[edge]):
            unselected.update(edges)
            skipped.append(("required_native_split", edges))
        else:
            groups.append((ends, edges))
    if not groups:
        return CoincidentKnotPlan(tuple(points), quads, owners, raw_rows, tuple(range(len(quads))),
                                  (), {}, (), (), (), tuple(skipped), guide_loops=guide_loops)
    source_group_edges = unselected | {edge for _, edges in groups for edge in edges}
    source_edges_by_face = defaultdict(set)
    for edge in source_group_edges:
        for owner, _, _ in source_uses[edge]:
            source_edges_by_face[owner].add(edge)
    check("Tracing exact prepared-edge children…")

    canonical = {}

    def face_weights(face):
        if face not in canonical:
            canonical[face] = dict(zip(quads[face], (_canonical_row(row, budget) for row in raw_rows[face]), strict=True))
        return canonical[face]

    def verify_old_point(vertex, expected, scale):
        observed = points[vertex]
        precision = 8.*max(ulp(value) for value in expected)
        if dist(expected, observed) > precision + scale*float(budget):
            raise ValueError("A retained vertex disagrees with its exact prepared corner registration.")

    traces = defaultdict(lambda: defaultdict(set))
    for face, (quad, owner) in enumerate(zip(quads, owners, strict=True)):
        if face % 128 == 0:
            check()
        for source_edge in source_edges_by_face.get(owner, ()):
            first, second = sorted(source_edge, key=source_points.__getitem__)
            tri = triangles[owner]
            end_corner = tri.index(second)
            outside = next(i for i, v in enumerate(tri) if v not in source_edge)
            weights = face_weights(face)
            for a, b in _sides(quad):
                if weights[a][outside] == weights[b][outside] == 0:
                    t_a, t_b = weights[a][end_corner], weights[b][end_corner]
                    if t_a == t_b:
                        raise ValueError("A coincident child edge has zero exact span.")
                    left, right = (a, b) if t_a < t_b else (b, a)
                    traces[source_edge][owner].add((min(t_a, t_b), max(t_a, t_b), left, right))

    protected = {_edge(left, right) for edge in unselected for chain in traces[edge].values()
                 for _, _, left, right in chain}
    splits, synchronized, registered_world = {}, [], {}
    coupled_options = []
    locked = {_edge(*edge) for edge in locked_result_edges}
    locked.update(_edge(a, b) for face, owner in enumerate(owners) if owner is None for a, b in _sides(quads[face]))
    fixed_vertices = guide_vertices | {v for edge in locked for v in edge}
    reserved_faces = set()
    groups.sort(key=lambda group: (-dist(*group[0]), group[1]))
    for (a, b), edges in groups:
        check()
        per_side = {}
        for edge in edges:
            chains = [tuple(sorted(traces[edge][owner])) for owner, _, _ in source_uses[edge]]
            chain = chains[0]
            if (any(x != chain for x in chains) or not chain or chain[0][0] != 0 or chain[-1][1] != 1
                    or any(x[1] != y[0] or x[3] != y[2] for x, y in zip(chain, chain[1:]))):
                raise ValueError("An exact coincident prepared edge lacks a complete welded child chain.")
            per_side[edge] = chain
        knots = sorted({t for chain in per_side.values() for segment in chain for t in segment[:2]})
        protected.update(_edge(left, right) for chain in per_side.values() for _, _, left, right in chain)
        affected_edges = {_edge(left, right) for chain in per_side.values() for start, stop, left, right in chain
                          if any(start < t < stop for t in knots)}
        if affected_edges & locked:
            if not skip_locked_groups:
                raise ValueError("A synchronized knot would split a locked result edge.")
            skipped.append(("locked_result_edge", edges))
            continue
        touched = {face for edge in affected_edges for face, _, _ in result_uses[edge]}
        if affected_edges and max_synchronized_groups is not None and len(synchronized) >= max_synchronized_groups:
            skipped.append(("group_budget", edges))
            continue
        if len(reserved_faces | touched) > max_edited_quads:
            if not skip_locked_groups:
                raise ValueError("Too many quads need coincident knots for a sparse repair.")
            skipped.append(("quad_budget", edges))
            continue
        reserved_faces |= touched
        scale = dist(a, b)
        values = {t: tuple(map(float, _mix(a, b, t))) for t in knots}
        fixed = defaultdict(set)
        for chain in per_side.values():
            for start, stop, left, right in chain:
                for t, vertex in ((start, left), (stop, right)):
                    if vertex in fixed_vertices:
                        verify_old_point(vertex, values[t], scale)
                        fixed[t].add(points[vertex])
        if any(len(values) != 1 for values in fixed.values()):
            if not skip_locked_groups:
                raise ValueError("Coincident sides disagree at locked result vertices.")
            skipped.append(("locked_result_position", edges))
            continue
        values.update((t, next(iter(fixed_values))) for t, fixed_values in fixed.items())
        recorded = []
        inserted = 0
        edge_by_vertex = {}
        for edge, chain in per_side.items():
            vertices = {t: v for start, stop, left, right in chain for t, v in ((start, left), (stop, right))}
            source_start, source_stop = sorted(edge, key=source_points.__getitem__)
            for t, vertex in vertices.items():
                source_endpoint = {0: source_start, 1: source_stop}.get(t)
                known_edge, known_endpoint = edge_by_vertex.setdefault(vertex, (edge, source_endpoint))
                if known_edge != edge and (source_endpoint is None or source_endpoint != known_endpoint):
                    raise ValueError("Distinct coincident sides already share an unregistered result vertex.")
                verify_old_point(vertex, values[t], scale)
                if registered_world.setdefault(vertex, values[t]) != values[t]:
                    raise ValueError("A synchronized knot conflicts with another indexed edge.")
            for start, stop, left, right in chain:
                key = _edge(left, right)
                added = []
                for t in knots:
                    if not start < t < stop:
                        continue
                    vertex = vertices[t] = len(points)
                    points.append(values[t])
                    added.append(((t-start)/(stop-start), vertex))
                if added:
                    if key in splits:
                        raise ValueError("Two coincident constraints address one indexed child edge.")
                    if left != key[0]:
                        added = [(1-t, v) for t, v in reversed(added)]
                    inserted += len(added)
                    splits[key] = tuple(added)
            recorded.append((edge, tuple(vertices[t] for t in knots)))
        if inserted:
            for slot, (start, stop) in enumerate(zip(knots, knots[1:]), 1):
                midpoint = (start + stop) / 2
                value = tuple(map(float, _mix(a, b, midpoint)))
                if value in (values[start], values[stop]):
                    continue
                cuts = []
                for chain in per_side.values():
                    first, last, left, right = next(row for row in chain if row[0] < midpoint < row[1])
                    key = _edge(left, right)
                    t = (midpoint-first)/(last-first)
                    cuts.append((key, t if left == key[0] else 1-t))
                if not any(edge in locked for edge, _ in cuts):
                    coupled_options.append((len(synchronized), slot, value, cuts))
            synchronized.append(tuple(recorded))
    normalized = tuple(sorted(vertex for vertex, value in registered_world.items() if points[vertex] != value))
    for vertex, value in registered_world.items():
        points[vertex] = value
    check("Balancing sparse quad transitions across indexed edges…")

    initial = Counter()
    for edge, children in splits.items():
        for face, _, _ in result_uses[edge]:
            initial[face] += len(children)
    if len(initial) > max_edited_quads:
        raise ValueError("Too many quads need coincident knots for a sparse repair.")
    odd = tuple(sorted(face for face, count in initial.items() if count % 2))
    coupled_parity = 0
    if odd:
        rim = {edge for edge, uses in result_uses.items() if len(uses) == 1}
        blocked = protected | locked | guide_edges
        try:
            parity_edges, _ = _least_split_edges(quads, points, result_uses, odd, rim, blocked)
        except ValueError:
            fallback = _coupled_parity_option(quads, points, result_uses, odd, rim, blocked, coupled_options, check)
            if fallback is None:
                raise
            (group, slot, value, cuts), balanced = fallback
            updated = []
            for (source_edge, chain), (edge, t) in zip(synchronized[group], cuts, strict=True):
                vertex = len(points)
                points.append(value)
                splits[edge] = tuple(sorted((*splits.get(edge, ()), (t, vertex))))
                updated.append((source_edge, chain[:slot] + (vertex,) + chain[slot:]))
            synchronized[group] = tuple(updated)
            coupled_parity = 1
            parity_edges, _ = _least_split_edges(quads, points, result_uses, balanced, rim, blocked)
    else:
        parity_edges = ()
    check()
    for edge in parity_edges:
        a, b = edge
        face = result_uses[edge][0][0]
        expected = _world(_mix(face_weights(face)[a], face_weights(face)[b], Fraction(1, 2)),
                          triangles[owners[face]], source_points)
        splits[edge] = ((Fraction(1, 2), len(points)),)
        points.append(expected)
    edited = {face for edge in splits for face, _, _ in result_uses[edge]}
    if len(edited) > max_edited_quads:
        raise ValueError("Balancing coincident knots exceeds the sparse quad budget.")
    new_quads, new_owners, new_rows, parents = [], [], [], []
    for face, (quad, owner, rows) in enumerate(zip(quads, owners, raw_rows, strict=True)):
        if face % 128 == 0:
            check()
        if face not in edited:
            children, charts = (quad,), (rows,)
        else:
            weights = dict(face_weights(face))
            ring = []
            guide_counts = {v: 1 for v in quad if v in guide_vertices}
            chains = []
            triangle = triangles[owner]
            scale = max(dist(source_points[a], source_points[b]) for a, b in _sides(triangle))
            for a, b in _sides(quad):
                ring.append(a)
                edge = _edge(a, b)
                chain = [a]
                for t, vertex in splits.get(edge, ())[::1 if a == edge[0] else -1]:
                    weights[vertex] = _mix(weights[edge[0]], weights[edge[1]], t)
                    ring.append(vertex)
                    chain.append(vertex)
                    if edge in guide_edges:
                        guide_counts[vertex] = 2
                chains.append((*chain, b))
                verify_old_point(a, _world(weights[a], triangle, source_points), scale)
            if len(ring) % 2:
                raise ValueError("An edited quad has unmatched boundary parity.")
            for vertex in ring:
                verify_old_point(vertex, _world(weights[vertex], triangle, source_points), scale)

            def allocate(row):
                vertex = len(points)
                points.append(_world(row, triangle, source_points))
                weights[vertex] = row
                return vertex

            if guide_counts:
                guide_sides = [chains[i:] + chains[:i] for i, (a, b) in enumerate(_sides(quad))
                               if _edge(a, b) in guide_edges]
                try:
                    children = _fill_guide_cell(tuple(ring), weights, allocate, guide_counts, guide_sides)
                except ValueError as exc:
                    raise ValueError(f"Could not preserve the guide row at candidate quad {face}: {exc}") from exc
            else:
                children = _fill_ring(tuple(ring), weights, allocate)
            _verify_cell(tuple(ring), children, weights)
            charts = tuple(tuple(weights[v] for v in child) for child in children)
        new_quads.extend(children)
        new_owners.extend([owner]*len(children))
        new_rows.extend(charts)
        parents.extend([face]*len(children))
    child_edges = {edge: (edge[0], *(v for _, v in row), edge[1]) for edge, row in splits.items()}
    expanded_loops = _split_guide_rows(guide_loops, child_edges)
    if expanded_loops:
        from maya_retopology_exact_band import _verify_feature_loops

        _verify_feature_loops(new_quads, expanded_loops, checkpoint)
    return CoincidentKnotPlan(tuple(points), tuple(new_quads), tuple(new_owners), tuple(new_rows), tuple(parents),
                              tuple(sorted(edited)), child_edges, tuple(synchronized), tuple(parity_edges), normalized,
                              tuple(skipped), coupled_parity, expanded_loops)


def _children(edge, splits):
    chain = splits.get(edge)
    return (edge,) if chain is None else tuple(_edge(a, b) for a, b in zip(chain, chain[1:]))


def _retained_uv_layout(source, baseline, old_samples, samples, parents, edited):
    from maya_retopology_exact_mixed_sheets import NativeUVSet, _basis, _blend

    def signature(raw, row):
        ids = source.triangle_corners[raw]
        return _basis(ids, row) if ids else ()

    coordinates = list(baseline.coordinates)
    old_ids = {}
    for corner_ids, source_corners in zip(baseline.triangle_corners, old_samples, strict=True):
        if not corner_ids:
            continue
        for idx, (raw, row) in zip(corner_ids, source_corners, strict=True):
            key = signature(raw, row)
            if not key or old_ids.setdefault(key, idx) != idx:
                raise ValueError("Baseline UV registration no longer matches its original indexed chart.")
    output = []
    for parent, source_corners in zip(parents, samples, strict=True):
        if parent not in edited:
            output.append(baseline.triangle_corners[parent])
            continue
        corner_ids = []
        for raw, row in source_corners:
            key = signature(raw, row)
            if not key:
                continue
            if key not in old_ids:
                ids = source.triangle_corners[raw]
                old_ids[key] = len(coordinates)
                coordinates.append(_blend(tuple(source.coordinates[i] for i in ids), row))
            corner_ids.append(old_ids[key])
        if corner_ids and len(corner_ids) != len(source_corners):
            raise ValueError("A knot transition joins mapped and unmapped UV corners.")
        output.append(tuple(corner_ids))
    return NativeUVSet(source.name, tuple(coordinates), tuple(output))


def synchronize_exact_mixed_candidate(candidate, source_points, source_triangles, ancestry, prepared_owners,
                                      prepared_weights, required_split_owners, source_uv_sets, old_samples,
                                      *, contact_pairs, checkpoint=None):
    """Apply the sparse repair while retaining the planner's native transfer metadata."""
    from aminate_bend_mesh import quad_is_distorted
    from maya_retopology_exact_mixed_sheets import _DIAGONALS, _compose, _material_borders
    from maya_retopology_global_flow import audit_global_rows
    from maya_retopology_uv_contour import _seam_edges

    try:
        plan = synchronize_coincident_edge_knots(
            source_points, source_triangles, candidate.points, candidate.polygons, prepared_owners, prepared_weights,
            coverage_passed=True, contact_pairs=contact_pairs, excluded_prepared_owners=required_split_owners,
            guide_loops=candidate.loops,
            skip_locked_groups=True, max_synchronized_groups=8, checkpoint=checkpoint)
        if plan.edited_quads or plan.normalized_vertices:
            rebuilt = _transfer_exact_mixed_candidate(candidate, plan, ancestry, source_uv_sets, old_samples,
                                                      _DIAGONALS[0], _compose)
            for before, after in zip(candidate.uv_sets, rebuilt.uv_sets, strict=True):
                prior = _seam_edges(candidate.polygons, before.triangle_corners)
                expected = {new for edge in prior for new in _children(edge, plan.result_edge_children)}
                if _seam_edges(rebuilt.polygons, after.triangle_corners) != expected:
                    raise ValueError("Coincident-knot repair changed an original sided UV seam.")
            prior = _material_borders(candidate.polygons, candidate.face_materials)
            expected = {new for edge in prior for new in _children(edge, plan.result_edge_children)}
            if _material_borders(rebuilt.polygons, rebuilt.face_materials) != expected:
                raise ValueError("Coincident-knot repair changed an original material seam.")
        else:
            rebuilt = candidate
    except ValueError as exc:
        return replace(candidate, quality=dict(candidate.quality,
                                                coincident_edge_knots=dict(status="unavailable", reason=str(exc))))

    edited_sheets = {candidate.sheet_by_face[face] for face in plan.edited_quads}
    summaries = list(candidate.quality["sheet_plans"])
    by_sheet = defaultdict(list)
    for sheet, quad in zip(rebuilt.sheet_by_face, rebuilt.polygons, strict=True):
        if sheet in edited_sheets:
            by_sheet[sheet].append(quad)
    for sheet, quads in by_sheet.items():
        measured = audit_global_rows(rebuilt.points, quads, checkpoint=checkpoint)
        summaries[sheet] = dict(summaries[sheet], output_quads=len(quads),
                                regular_row_area_fraction=measured["global_row_area_fraction"],
                                severe_quads=sum(quad_is_distorted([rebuilt.points[v] for v in quad]) for quad in quads))
    evidence = dict(status="planned" if plan.edited_quads or plan.normalized_vertices else "unchanged",
                    edited_quads=len(plan.edited_quads), synchronized_groups=len(plan.synchronized_edges),
                    witnessed_prepared_pairs=tuple(contact_pairs),
                    coupled_parity_knots=plan.coupled_parity_knots,
                    inserted_guide_vertices=sum(map(len, rebuilt.loops)) - sum(map(len, candidate.loops)),
                    prepared_edge_groups=tuple(tuple(edge for edge, _ in group) for group in plan.synchronized_edges),
                    normalized_vertices=len(plan.normalized_vertices), skipped_groups=plan.skipped_groups)
    return replace(rebuilt, quality=dict(rebuilt.quality, output_quad_count=len(rebuilt.polygons),
                                          sheet_plans=tuple(summaries), coincident_edge_knots=evidence))


def _transfer_exact_mixed_candidate(candidate, plan, ancestry, source_uv_sets, old_samples, diagonals, compose):
    edited = frozenset(plan.edited_quads)
    required, singleton, native, native_sources, uv_samples = set(), {}, [], [], []
    for i, (quad, parent, owner, chart) in enumerate(zip(plan.quads, plan.parent_quads, plan.prepared_owners,
                                                        plan.prepared_corner_weights, strict=True)):
        if parent in edited:
            samples = tuple(compose(ancestry, owner, tuple(map(float, row))) for row in chart)
            singleton[i] = samples
            native.append(tuple(tuple(quad[c] for c in row) for row in diagonals))
            native_sources.append(tuple(tuple(samples[c] for c in row) for row in diagonals))
        else:
            samples = old_samples[parent]
            if parent in candidate.required_native_splits:
                required.add(i)
            else:
                singleton[i] = candidate.exact_corner_sources[parent]
            native.append(candidate.native_triangles_by_quad[parent])
            native_sources.append(candidate.native_corner_sources[parent])
        uv_samples.append(samples)

    def inherited(entries):
        return tuple((child, parent) for edge, parent in entries for child in _children(edge, plan.result_edge_children))

    return replace(candidate, points=plan.points, polygons=plan.quads, loops=plan.guide_loops,
                   native_triangles_by_quad=tuple(native),
                   native_corner_sources=tuple(native_sources), exact_corner_sources=singleton,
                   required_native_splits=frozenset(required),
                   source_faces_by_result_face=tuple(candidate.source_faces_by_result_face[i] for i in plan.parent_quads),
                   sheet_by_face=tuple(candidate.sheet_by_face[i] for i in plan.parent_quads),
                   face_materials=tuple(candidate.face_materials[i] for i in plan.parent_quads),
                   uv_sets=tuple(_retained_uv_layout(source, target, old_samples, uv_samples, plan.parent_quads, edited)
                                 for source, target in zip(source_uv_sets, candidate.uv_sets, strict=True)),
                   source_edge_children=inherited(candidate.source_edge_children),
                   inherited_raw_edges=inherited(candidate.inherited_raw_edges))
