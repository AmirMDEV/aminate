"""Recover regular closed quad rows along coherent original UV coordinates."""

from collections import Counter, defaultdict
from heapq import heapify, heappop, heappush
from math import dist, floor, fsum, hypot, isfinite
from random import Random
from time import monotonic

from aminate_bend_mesh import _dot, _subtract, quad_is_distorted, refine
from maya_retopology_exact_band import (
    _certify_band, _level_cycles, _sourced_rows, refine_clipped_triangle_cells,
)
from maya_retopology_exact_guide_sheet import _positive_fraction, _sheet_incidence
from maya_retopology_global_flow import _face_area, audit_global_rows
from maya_retopology_triangle_refinement import (
    _balance_triangle_centres, _band_cut_plan, _retained_index_order,
)


_MAX_TRIANGLES = 1200
_MAX_SCOPED_TRIANGLES = 2400
_MAX_TRIALS = 180
_MAX_CHART_LEVELS = 13
_MAX_SCOPED_LEVELS = 40
_SEARCH_SECONDS = 24.
_MIN_EDGE_PARAMETER = .06
_GUIDES = ("U", "V", "UV inset")


def _uv_axes(points, triangles, corners, uv_points):
    """Identify charts with a single indexed U or V field, even across cuts."""
    if len(corners) != len(triangles) or not uv_points:
        return
    coordinates, plateaus = defaultdict(set), []
    if any(len(p) != 2 or not all(map(isfinite, p)) for p in uv_points):
        return
    ranges = tuple(max(axis) - min(axis) for axis in zip(*uv_points))
    for triangle, assigned in zip(triangles, corners):
        if len(assigned) != 3 or len(set(assigned)) != 3 or any(
                type(i) is not int or not 0 <= i < len(uv_points) for i in assigned):
            return
        a, b, c = (uv_points[i] for i in assigned)
        signed_area = (b[0]-a[0]) * (c[1]-a[1]) - (b[1]-a[1]) * (c[0]-a[0])
        if not isfinite(signed_area):
            return
        if abs(signed_area) <= 1e-12 * max(ranges)**2:
            plateaus.append((a, b, c))
        for vertex, i in zip(triangle, assigned):
            coordinates[vertex].add(tuple(uv_points[i]))
    if len(coordinates) != len(points) or len(plateaus) * 50 > len(triangles):
        return
    for axis, span in enumerate(ranges):
        # An isolated source plateau is copied exactly. A rank-deficient UV
        # triangle with a changing guide value cannot define a reliable cut.
        if span <= 1e-8 or any(a[axis] != b[axis] or b[axis] != c[axis] for a,b,c in plateaus):
            continue
        aliases = [set(point[axis] for point in coordinates[v]) for v in range(len(points))]
        if any(len(values) != 1 for values in aliases):
            continue
        values = tuple(next(iter(value)) for value in aliases)
        lower, upper = min(values), max(values)
        if upper - lower > 1e-8:
            yield axis, tuple((value-lower)/(upper-lower) for value in values), lower, upper


def _chart_domains(triangles, incidence, corners, uv_points):
    """Find UV-index connected faces within one tile of the original sheet."""
    if len(corners) != len(triangles) or not uv_points or any(
            len(point) != 2 or not all(map(isfinite, point)) for point in uv_points):
        return {}, []
    records = {}
    for face, (triangle, assigned) in enumerate(zip(triangles, corners)):
        if len(assigned) != 3 or len(set(assigned)) != 3 or any(
                type(index) is not int or not 0 <= index < len(uv_points) for index in assigned):
            continue
        positions = [uv_points[index] for index in assigned]
        intervals = [(min(values), max(values)) for values in zip(*positions)]
        tile = tuple(floor(low / 2. + high / 2.) for low, high in intervals)
        if any(low < index or high > index + 1 for (low, high), index in zip(intervals, tile)):
            continue
        a, b, c = positions
        area = (b[0]-a[0]) * (c[1]-a[1]) - (b[1]-a[1]) * (c[0]-a[0])
        span = max(high - low for low, high in intervals)
        if not isfinite(area) or abs(area) <= 1e-12 * span ** 2:
            continue
        records[face] = tile, dict(zip(triangle, assigned))

    links = defaultdict(list)
    for edge, sides in incidence.items():
        if len(sides) != 2 or any(side not in records for side in sides):
            continue
        left, right = sides
        tile_left, a = records[left]
        tile_right, b = records[right]
        if tile_left == tile_right and all(a[v] == b[v] for v in edge):
            links[left].append(right)
            links[right].append(left)
    remaining = set(records)
    domains = []
    for seed in records:
        if seed not in remaining:
            continue
        remaining.remove(seed)
        pending = [seed]
        for face in pending:
            for adjacent in links[face]:
                if adjacent in remaining:
                    pending.append(adjacent)
                    remaining.remove(adjacent)
        if len(pending) >= 3:
            domains.append((records[seed][0], tuple(pending)))
    return records, domains


def _uv_inset(chart_edges, uncut_edges, records, uv_points):
    """Measure distance along the original UV edges from all chart rims."""
    rim = {v for edge in chart_edges.keys() - uncut_edges for v in edge}
    if not rim:
        return {}
    adjacent = defaultdict(list)
    for (a, b), sides in chart_edges.items():
        corners = records[sides[0]][1]
        length = dist(uv_points[corners[a]], uv_points[corners[b]])
        adjacent[a].append((b, length))
        adjacent[b].append((a, length))
    measured = dict.fromkeys(rim, 0.)
    queue = [(0., v) for v in rim]
    heapify(queue)
    while queue:
        value, vertex = heappop(queue)
        if value != measured[vertex]:
            continue
        for other, length in adjacent[vertex]:
            candidate = value + length
            if candidate < measured.get(other, float("inf")):
                measured[other] = candidate
                heappush(queue, (candidate, other))
    return measured


def _chart_fields(triangles, uv_points, atlas, *, insets=True):
    records, domains = atlas
    for tile, owners in domains:
        local_triangles = tuple(triangles[face] for face in owners)
        chart_edges = defaultdict(list)
        coordinates = defaultdict(set)
        for face, triangle in zip(owners, local_triangles):
            for vertex, uv in records[face][1].items():
                coordinates[vertex].add(tuple(uv_points[uv]))
            for a, b in zip(triangle, triangle[1:] + triangle[:1]):
                chart_edges[min(a, b), max(a, b)].append(face)
        uncut = {edge for edge, sides in chart_edges.items() if len(sides) == 2
                 and all(records[sides[0]][1][v] == records[sides[1]][1][v] for v in edge)}
        for axis in (0, 1):
            aliases = {vertex: {point[axis] for point in values} for vertex, values in coordinates.items()}
            if any(len(values) != 1 for values in aliases.values()):
                continue
            values = {vertex: next(iter(group)) for vertex, group in aliases.items()}
            lower, upper = min(values.values()), max(values.values())
            if upper - lower <= 1e-8:
                continue
            domain_incidence = {}
            for edge, sides in chart_edges.items():
                if edge in uncut:
                    domain_incidence[edge] = sides
                    continue
                if len(sides) == 2:
                    # An indexed slit may close only within this same UV chart
                    # and tile, where equal scalar endpoints travel along a
                    # consistent perpendicular offset of the paired UV sides.
                    left, right = (records[face][1] for face in sides)
                    offsets = [uv_points[left[v]][1-axis] - uv_points[right[v]][1-axis] for v in edge]
                    periodic = offsets[0] != 0. and abs(offsets[0] - offsets[1]) <= 1e-12
                    if periodic:
                        domain_incidence[edge] = sides
                        continue
                domain_incidence[edge] = sides[:1]
            field = {vertex: (value - lower) / (upper - lower) for vertex, value in values.items()}
            yield min(owners), tile, axis, field, lower, upper, owners, local_triangles, domain_incidence
        if insets:
            values = _uv_inset(chart_edges, uncut, records, uv_points)
            upper = max(values.values(), default=0.)
            if upper > 1e-8:
                field = {vertex: value / upper for vertex, value in values.items()}
                domain_incidence = {edge: sides if edge in uncut else sides[:1] for edge, sides in chart_edges.items()}
                yield min(owners), tile, 2, field, 0., upper, owners, local_triangles, domain_incidence


def _trial_levels(field, triangles, incidence, checkpoint, *, owners=None):
    values = sorted(set(field if owners is None else field.values()))
    gaps = tuple((lo + hi) / 2 for lo, hi in zip(values, values[1:]) if hi - lo >= 1e-5)
    if len(gaps) > 32:
        gaps = tuple(gaps[i * (len(gaps)-1) // 31] for i in range(32))
    even = tuple(i / 40 for i in range(1, 40))
    cycles = {}
    for level in sorted(set(gaps) | set(even)):
        found = []
        for cycle in _level_cycles(triangles, incidence, field, level, checkpoint):
            parameters = {(a, b): (level - field[a]) / (field[b] - field[a]) for (a, b), _, _ in cycle}
            if all(_MIN_EDGE_PARAMETER <= t <= 1. - _MIN_EDGE_PARAMETER for t in parameters.values()):
                if owners is not None:
                    cycle = [(a, b, owners[face]) for a, b, face in cycle]
                found.append((level, cycle, parameters, {face for _, _, face in cycle}))
        if found:
            cycles[level] = found
    schedules = [tuple(level for level in pool[offset::stride] if level in cycles)
                 for stride in (3, 4, 5, 2, 6) for pool in (gaps, even) for offset in range(stride)]
    return cycles, schedules


def _balance_clipped_centres(points, quads, weights, cut_owners, checkpoint):
    """Improve convex clipped cells while pinning every contour/rim vertex."""
    groups = defaultdict(list)
    for index, (quad, (owner, _)) in enumerate(zip(quads, weights)):
        if owner in cut_owners:
            groups[quad[2]].append(index)
    for i, (centre, incident) in enumerate(groups.items()):
        if checkpoint and i % 128 == 0:
            checkpoint("Balancing narrow chart-strip corners…")
        corners = [[points[v] for v in quads[index]] for index in incident]
        best = sum(quad_is_distorted(row) for row in corners)
        if not best:
            continue
        # The corner opposite a centre, and both of its sides, are pinned.
        # They are a lower bound on the same measured distortion criterion.
        unavoidable = 0
        for corner, first, _, last in corners:
            a, b = _subtract(first, corner), _subtract(last, corner)
            p, q = _dot(a, a), _dot(b, b)
            unavoidable += (min(p, q) < 1e-24 or max(p, q) > 100 * min(p, q)
                            or _dot(a, b) ** 2 > .883 * p * q)
        if best == unavoidable:
            continue
        origin = points[centre]
        owner, first = weights[incident[0]]
        basis = first[2]
        winner = None
        for index, row in zip(incident, corners):
            outer = row[0]
            sample = weights[index][1][0]
            for fraction in (.08, .16, .24, .32):
                bary = tuple((1-fraction)*a + fraction*b for a,b in zip(basis,sample))
                for incident_index in incident:
                    a, b, _, d = weights[incident_index][1]
                    if (_positive_fraction(a, b, bary) <= 0. or _positive_fraction(a, bary, d) <= 0.
                            or _positive_fraction(b, bary, d) <= 0.):
                        break
                else:
                    pos = tuple((1-fraction)*a + fraction*b for a,b in zip(origin,outer))
                    for child in corners:
                        child[2] = pos
                    severe = sum(quad_is_distorted(child) for child in corners)
                    if severe < best:
                        best, winner = severe, (pos,bary)
                if best == unavoidable:
                    break
            if best == unavoidable:
                break
        if winner:
            points[centre], bary = winner
            for index in incident:
                a, b, _, d = weights[index][1]
                weights[index] = (owner, (a,b,bary,d))


def _interpolate(first, second, fraction):
    return tuple((1. - fraction)*a + fraction*b for a, b in zip(first, second))


def _positive_quad(weights):
    a, b, c, d = weights
    return min(_positive_fraction(a,b,c), _positive_fraction(a,c,d),
               _positive_fraction(a,b,d), _positive_fraction(b,c,d)) > 1e-12


def _reroute_chart_anchors(source_points, triangles, points, quads, origins, loops, checkpoint, deadline):
    """Adjust loop placement on indexed source edges with an exact corner update."""
    uses = defaultdict(list)
    rows_by_owner = defaultdict(dict)
    side_knots = defaultdict(set)
    chord_knots = defaultdict(list)
    anchors = {vertex for loop in loops for vertex in loop[::2]}
    for face, (quad, (owner, rows)) in enumerate(zip(quads, origins, strict=True)):
        for vertex, row in zip(quad, rows, strict=True):
            uses[vertex].append(face)
            rows_by_owner[owner][vertex] = row
        if quad[0] in anchors:
            side_knots[quad[0]].update((quad[1], quad[3]))
    for loop in loops:
        for first, knot, second in zip(loop[::2], loop[1::2], loop[2::2] + loop[:1], strict=True):
            chord_length = dist(points[first], points[second])
            if chord_length <= 1e-12:
                return 0
            fraction = dist(points[first], points[knot]) / chord_length
            chord_knots[first].append((knot, second, fraction))
            chord_knots[second].append((knot, first, 1. - fraction))
    severe = [quad_is_distorted([points[v] for v in quad]) for quad in quads]
    moved = set()
    for _ in range(2):
        improved = False
        for index, vertex in enumerate(sorted(anchors)):
            if index % 128 == 0:
                if monotonic() >= deadline:
                    return len(moved)
                if checkpoint:
                    checkpoint("Improving closed row spacing within original triangles…")
            chords = chord_knots[vertex]
            changed = {vertex, *(knot for knot, _, _ in chords)}
            faces = {face for v in changed for face in uses[v]}
            best = sum(severe[face] for face in faces)
            if not best or len(chords) != 2:
                continue
            owner = origins[uses[vertex][0]][0]
            support = {v for v, w in zip(triangles[owner], rows_by_owner[owner][vertex]) if w > 1e-10}
            if len(support) != 2 or any(not support.issubset(triangles[origins[face][0]]) for face in faces):
                continue
            a, b = sorted(support)
            start, end = source_points[a], source_points[b]
            edge = _subtract(end, start)
            length_squared = _dot(edge, edge)
            position = _dot(_subtract(points[vertex], start), edge) / length_squared
            neighbours = [_dot(_subtract(points[knot], start), edge) / length_squared
                          for knot in side_knots[vertex] - changed]
            lower = max((t for t in neighbours if t < position), default=0.)
            upper = min((t for t in neighbours if t > position), default=1.)
            if not 0. <= lower < position < upper <= 1.:
                continue
            winner = None
            for fraction in (.25, .75, .10, .90, .50):
                t = lower + fraction * (upper - lower)
                world = _interpolate(start, end, t)
                positions = {vertex: world}
                positions.update({knot: _interpolate(world, points[other], ratio)
                                  for knot, other, ratio in chords})
                updates = {}
                for face in faces:
                    native, rows = origins[face]
                    quad = quads[face]
                    at_vertex = tuple(1.-t if v == a else t if v == b else 0. for v in triangles[native])
                    candidate = {vertex: at_vertex}
                    candidate.update({
                        knot: _interpolate(at_vertex, rows_by_owner[native][other], ratio)
                        for knot, other, ratio in chords if knot in quad})
                    weights = tuple(candidate.get(v, row) for v, row in zip(quad, rows, strict=True))
                    if not _positive_quad(weights):
                        break
                    distorted = quad_is_distorted([positions.get(v, points[v]) for v in quad])
                    updates[face] = weights, distorted
                else:
                    count = sum(distorted for _, distorted in updates.values())
                    if count < best:
                        best, winner = count, (positions, updates)
                        if not best:
                            break
            if winner:
                positions, updates = winner
                for v, point in positions.items():
                    points[v] = point
                for face, (weights, distorted) in updates.items():
                    owner = origins[face][0]
                    origins[face] = owner, weights
                    rows_by_owner[owner].update(zip(quads[face], weights, strict=True))
                    severe[face] = distorted
                improved = True
                moved.add(vertex)
        if not improved:
            break
    return len(moved)


def _plan_axis(points, triangles, incidence, baseline, axis, field, lower, upper, chart_permissions,
               checkpoint, deadline):
    cycles, schedules = _trial_levels(field, triangles, incidence, checkpoint)
    permitted = {}
    for level, rows in cycles.items():
        for row in rows:
            _, cycle, edges, _ = row
            chart = chart_permissions.get(cycle[0][2])
            if (chart is not None and all(chart_permissions.get(face) is chart for _, _, face in cycle)
                    and all(len(chart[edge]) == 2 for edge in edges)):
                permitted.setdefault(level, []).append(row)
    cycles = permitted
    schedules = [tuple(level for level in schedule if level in cycles) for schedule in schedules]
    if len(cycles) < 3:
        return None
    guide = {level: lower + (upper-lower)*level for level in cycles}
    return _search_schedules(points, triangles, baseline, cycles, schedules, guide,
                             checkpoint, deadline, axis=axis)


def _search_schedules(points, triangles, baseline, cycles, schedules, guide, checkpoint, deadline,
                      *, axis=None, max_levels=_MAX_CHART_LEVELS):
    """Measure every proposed contour schedule against the complete source sheet."""
    rng = Random(184)
    base_points, base_quads, base_origins, mids, baseline_rate, baseline_flow = baseline
    records, seen = [], set()
    accepted = None
    rerouting_trials = 0

    def finish():
        if accepted:
            accepted[1]["uv_contour_trials"] = len(seen)
        return accepted

    for generation in range(5):
        if generation:
            parents = sorted(records, key=lambda trial: trial[0], reverse=True)[:8]
            schedules = []
            for _, selected in parents:
                free = sorted(cycles.keys() - set(selected))
                for _ in range(6):
                    drop = set(rng.sample(selected, 1))
                    add = set(rng.sample(free, 1)) if free else set()
                    schedules.extend((set(selected)-drop, set(selected)-drop | add))
        for schedule in schedules:
            selected = tuple(sorted(schedule))
            if len(seen) >= _MAX_TRIALS or monotonic() >= deadline:
                return finish()
            if selected in seen or not 3 <= len(selected) <= max_levels:
                continue
            if axis is None:
                counts = Counter(chart for chart, _, _ in selected)
                if (max(counts.values()) > _MAX_CHART_LEVELS
                        or len(counts) != len({item[:2] for item in selected})):
                    continue
            if checkpoint and len(seen) % 8 == 0:
                checkpoint("Comparing closed chart levels against quad flow and shape…")
            seen.add(selected)
            cut = _band_cut_plan([cycle for level in selected for cycle in cycles[level]], 0)
            if not cut:
                continue
            cuts, samples, loops = cut
            try:
                placed, quads, origins, edge_loops = refine_clipped_triangle_cells(
                    points, triangles, cuts, samples, loops, base_points.copy(),
                    base_quads, base_origins, mids.copy(), checkpoint)
            except ValueError:
                continue
            if len(quads) > min(12000, 7*len(triangles)):
                continue
            quality = audit_global_rows(placed, quads, checkpoint=checkpoint)
            row_score = min(quality["global_row_area_fraction"]/.50, quality["global_two_direction_row_area_fraction"]/.10)
            records.append(((row_score >= 1., -len(quads) if row_score >= 1. else row_score, row_score), selected))
            if (row_score < 1. or accepted and len(quads) > len(accepted[0].polygons)
                    or quality["global_row_area_fraction"] <= baseline_flow["global_row_area_fraction"] + .05):
                continue
            _balance_clipped_centres(placed, quads, origins, cuts, checkpoint)
            severe = sum(quad_is_distorted([placed[v] for v in face]) for face in quads)
            relocated = 0
            if (axis is None and rerouting_trials < 3
                    and baseline_rate < severe / len(quads) <= baseline_rate + .025 and monotonic() < deadline):
                rerouting_trials += 1
                relocated = _reroute_chart_anchors(
                    points, triangles, placed, quads, origins, edge_loops, checkpoint, deadline)
                if relocated:
                    _balance_clipped_centres(placed, quads, origins, cuts, checkpoint)
                    severe = sum(quad_is_distorted([placed[v] for v in face]) for face in quads)
            if severe / len(quads) > baseline_rate:
                continue
            quality = audit_global_rows(placed, quads, checkpoint=checkpoint)
            if quality["global_row_area_fraction"] < .5 or quality["global_two_direction_row_area_fraction"] < .10:
                continue
            rows = _sourced_rows(triangles, quads, origins)
            placed, quads, _, remap = _retained_index_order(points, placed, quads, rows)
            edge_loops = [tuple(remap[v] for v in loop) for loop in edge_loops]
            try:
                exact = _certify_band(triangles, placed, quads, origins, edge_loops, set(cuts), set(), checkpoint)
            except ValueError:
                continue
            quality.update(exact.quality, uv_contour_distorted_quad_count=severe,
                           uv_contour_distorted_quad_fraction=severe/len(quads),
                           uv_contour_control_distorted_quad_fraction=baseline_rate,
                           uv_contour_control_row_area_fraction=baseline_flow["global_row_area_fraction"],
                           uv_contour_relocated_anchors=relocated,
                           uv_contour_selected_trial=len(seen), uv_contour_guide_loops=tuple(edge_loops))
            if axis is not None:
                quality.update(uv_contour_axis=("U", "V")[axis],
                               uv_contour_levels=tuple(guide[level] for level in selected))
            else:
                chart_guides = defaultdict(list)
                for level in selected:
                    face, chart_axis, _ = level
                    tile, native_level = guide[level]
                    chart_guides[face, tile, chart_axis].append((native_level, len(cycles[level])))
                quality["uv_contour_charts"] = tuple(
                    dict(original_face_id=face, tile=tile, guide=_GUIDES[chart_axis],
                         # These are the initial scalar levels. Final knots
                         # may have moved along their indexed source edges.
                         levels=tuple(level for level, _ in levels), closed_loops=sum(n for _, n in levels))
                    for (face, tile, chart_axis), levels in chart_guides.items())
            accepted = exact, quality
    return finish()


def _plan_charts(points, triangles, uv_points, atlas, baseline, checkpoint, deadline):
    cycles, guide, schedules_by_chart = {}, {}, defaultdict(list)
    for chart, tile, axis, field, lower, upper, owners, faces, edges in _chart_fields(triangles, uv_points, atlas):
        if monotonic() >= deadline:
            return None
        if checkpoint:
            checkpoint("Tracing candidate rows within original UV islands…")
        levels, schedules = _trial_levels(field, faces, edges, checkpoint, owners=owners)
        for level, rows in levels.items():
            key = chart, axis, level
            cycles[key] = rows
            guide[key] = tile, lower + (upper - lower) * level
        schedules_by_chart[chart].extend({
            tuple((chart, axis, level) for level in schedule)
            for schedule in schedules if 1 <= len(schedule) <= _MAX_CHART_LEVELS})
    if not cycles:
        return None

    areas = tuple(_face_area(points, triangle) for triangle in triangles)
    scoped_charts = len({chart for chart, _, _ in cycles})
    # An island can still use only a small single-chart schedule. Permit
    # additional cuts on complementary islands while keeping the existing
    # whole-sheet quad-count cap and wall-clock budget.
    maximum = min(_MAX_SCOPED_LEVELS, _MAX_CHART_LEVELS + 2 * (scoped_charts - 1))
    angular_cost = _angular_cut_cost(points, cycles, baseline[4])
    shaped = _allocate_chart_levels(cycles, schedules_by_chart, areas, maximum, angular_cost)
    covered = _allocate_chart_levels(cycles, schedules_by_chart, areas, maximum)
    # Leave several quality-biased trials ahead of the first pure-coverage
    # candidate so bound cases can reach a less acute chart combination.
    schedules = [*shaped[:6], *covered[:3], *shaped[6:], *covered[3:]]
    return _search_schedules(points, triangles, baseline, cycles, schedules, guide, checkpoint, deadline,
                             max_levels=maximum)


def _angular_cut_cost(points, cycles, control_rate):
    """Count irreducible acute corners introduced by each native cut chord."""
    cost = {}
    for level, rows in cycles.items():
        acute = count = 0
        for _, cycle, parameters, _ in rows:
            positions = {edge: tuple((1.-t)*a + t*b for a,b in zip(points[edge[0]], points[edge[1]]))
                         for edge, t in parameters.items()}
            count += len(cycle)
            for first, second, _ in cycle:
                chord = _subtract(positions[first], positions[second])
                for a, b in (first, second):
                    edge = _subtract(points[b], points[a])
                    # Splitting a corner by a chord creates complementary
                    # angles on its two cells, with the same squared cosine.
                    acute += 2 * (_dot(edge,chord)**2 > .883 * _dot(edge,edge) * _dot(chord,chord))
        # Each chord adds four child quads. Measure extra acute corners
        # against the existing complete-sheet allowance for those new quads.
        cost[level] = acute - 4 * count * control_rate
    return cost


def _allocate_chart_levels(cycles, schedules_by_chart, face_areas, maximum, angular_cost=None):
    """Spend the bounded cut budget across islands with complementary world area."""
    def rank(rows, keep):
        return sorted(set(rows), key=lambda row: (-row[0], row[1]))[:keep]

    penalty = fsum(face_areas) / (2 * len(face_areas))
    budgets = {0: [(0., ())]}
    for schedules in schedules_by_chart.values():
        chart_choices = defaultdict(list)
        for row in set(schedules):
            owners = set().union(*(cycle[3] for level in row for cycle in cycles[level]))
            score = fsum(face_areas[face] for face in owners)
            if angular_cost is not None:
                score -= penalty * fsum(angular_cost[level] for level in row)
            chart_choices[len(row)].append((score, row))
        updated = {count: rows.copy() for count, rows in budgets.items()}
        for count, choices in chart_choices.items():
            choices = rank(choices, 3)
            for consumed, existing in budgets.items():
                if consumed + count > maximum:
                    continue
                updated.setdefault(consumed + count, []).extend(
                    (a + b, first + second)
                    for a, first in existing for b, second in choices)
        budgets = {count: rank(rows, 4) for count, rows in updated.items()}
    # Try physical coverage first while leaving each count for the complete
    # row/distortion audit. Coverage ranks proposals, it never accepts a mesh.
    candidates = [(area, row) for count, rows in budgets.items() if count >= 3 for area, row in rows]
    return [row for _, row in rank(candidates, 28)]


def plan_uv_contours(points, triangles, uv_corners, uv_points, *, checkpoint=None, seconds=_SEARCH_SECONDS):
    """Plan exact owner-internal quad rows within one indexed native sheet."""
    points, triangles = list(map(tuple, points)), tuple(map(tuple, triangles))
    if not 0 < len(triangles) <= _MAX_SCOPED_TRIANGLES or any(
            len(p) != 3 or not all(map(isfinite, p)) for p in points):
        return None
    incidence = _sheet_incidence(triangles, len(points))
    atlas = _chart_domains(triangles, incidence, uv_corners, uv_points)
    if not atlas[1]:
        return None
    axes = list(_uv_axes(points, triangles, uv_corners, uv_points)) if len(triangles) <= _MAX_TRIANGLES else []
    start = monotonic()
    mids = {}
    placed, quads, origins, _ = refine(points, triangles, (), edge_midpoints=mids)
    _balance_triangle_centres(points, triangles, placed, quads, origins, checkpoint)
    baseline_distortion = sum(quad_is_distorted([placed[v] for v in quad]) for quad in quads)
    baseline = placed, quads, origins, mids, baseline_distortion/len(quads), audit_global_rows(placed, quads)
    permissions = defaultdict(dict)
    if axes:
        for _, _, axis, _, _, _, owners, _, edges in _chart_fields(triangles, uv_points, atlas, insets=False):
            permissions[axis].update(dict.fromkeys(owners, edges))
    results = []
    # Give a genuinely multi-island mesh time to search chart-local fields
    # even when one globally coherent axis has a few unsuccessful contours.
    fast_seconds = seconds if len(atlas[1]) == 1 else seconds / 2
    for i, (axis, field, lower, upper) in enumerate(axes, 1):
        result = _plan_axis(points, triangles, incidence, baseline, axis, field, lower, upper, permissions[axis], checkpoint,
                            start + fast_seconds * i / len(axes))
        if result:
            results.append(result)
    if results:
        return min(results, key=lambda item: (len(item[0].polygons), -item[1]["global_row_area_fraction"]))
    return _plan_charts(points, triangles, uv_points, atlas, baseline, checkpoint, start + seconds)


def _seam_edges(polygons, uv_rows):
    from maya_retopology_global_transfer import _edge_uses

    def side_ids(face, edge):
        return tuple(uv_rows[face][polygons[face].index(v)] for v in edge) if uv_rows[face] else ()

    return {edge for edge, uses in _edge_uses(polygons).items() if len(uses) == 2
            and side_ids(uses[0][0], edge) != side_ids(uses[1][0], edge)}


def _apply_edge_attributes(source, result, inherited):
    from maya_retopology_quad_recovery import _edge_attributes

    original_smooth, original_crease = _edge_attributes(source)
    smoothing = {child: original_smooth[parent] for child, parent in inherited.items()}
    creases = {child: original_crease[parent] for child, parent in inherited.items() if parent in original_crease}
    indices = {tuple(sorted(result.getEdgeVertices(i))): i for i in range(result.numEdges)}
    if not inherited.keys() <= indices.keys():
        return False
    for edge, i in indices.items():
        result.setEdgeSmoothing(i, smoothing.get(edge, True))
    result.cleanupEdgeSmoothing()
    if creases:
        result.setCreaseEdges([indices[edge] for edge in creases], list(creases.values()))

    def vertex_creases(mesh):
        try:
            return dict(zip(*mesh.getCreaseVertices()))
        except RuntimeError:
            return {}

    original_vertices = vertex_creases(source)
    if original_vertices:
        result.setCreaseVertices(list(original_vertices), list(original_vertices.values()))
    result.syncObject()
    result_smooth, result_crease = _edge_attributes(result)
    return (result_crease == creases and vertex_creases(result) == original_vertices
            and all(result_smooth.get(edge) == smooth for edge, smooth in smoothing.items()))


def recover_uv_contour(source, name, *, dimensions, checkpoint=None, diagnostics=None, uv_tolerance=.001,
                       shape_tolerances=None):
    """Return a certified baked chart-contour candidate and measurements."""
    from maya import cmds
    from maya.api import OpenMaya as om

    import maya_guided_quadrangulation as guided
    from maya_retopology_chart_lattice import (
        ChartLattice, _lattice_shape_report, _readback_uvs, _shape_limit_failure,
    )
    from maya_retopology_global_transfer import GlobalSurfaceCorrespondence, GlobalTransferRejected
    from maya_retopology_materials import face_materials
    from maya_retopology_quad_recovery import _native_faces, _oriented
    from maya_retopology_refinement_validation import _feature_loop_edges
    from maya_retopology_sector_validation import read_locked_normals
    from maya_retopology_uv_validation import _result_issues

    def reject(reason):
        if diagnostics is not None:
            diagnostics["reason"] = reason
        return None

    if (not dimensions or dimensions.issues or not 0 < source.numPolygons <= _MAX_SCOPED_TRIANGLES
            or set(source.getVertices()[0]) != {3} or source.getColorSetNames() or read_locked_normals(source)[-1]):
        return reject("The source is outside the supported native triangle and corner-attribute limits.")
    if not (names := source.getUVSetNames()):
        return reject("The source has no original UV sets for chart contours.")
    original = tuple(tuple(source.getPolygonVertices(i)) for i in range(source.numPolygons))
    if any(len(native) != 1 or _oriented(native[0]) != _oriented(face)
           for native, face in zip(_native_faces(source), original, strict=True)):
        return reject("The source's indexed polygon and native triangle order disagree.")
    world = [tuple(point)[:3] for point in source.getPoints(om.MSpace.kWorld)]
    source_uv_ids = [tuple(guided._uv_face_ids(source, uv_set)) for uv_set in names]
    output = None
    selection = om.MGlobal.getActiveSelectionList()
    try:
        if checkpoint:
            checkpoint("Finding closed rows in the original UV coordinates…")
        guide_uv = source.currentUVSetName()
        found = plan_uv_contours(world, original, source_uv_ids[names.index(guide_uv)],
                                 list(zip(*source.getUVs(guide_uv))), checkpoint=checkpoint)
        if not found:
            return reject("No coherent UV contour schedule reached the continuous row and distortion gates.")
        plan, quality = found
        owners = [owner for owner, _ in plan.origins]
        scopes = [frozenset((owner,)) for owner in owners]
        corners = [(owner, tuple((owner, row) for row in weights)) for owner, weights in plan.origins]
        local = [tuple(p)[:3] for p in source.getPoints(om.MSpace.kObject)]
        new_local = [tuple(fsum(local[v][axis]*w for v,w in plan.vertex_rows[i]) for axis in range(3))
                     for i in range(len(local), len(plan.points))]
        output = guided._make_weighted_copy(source, name, local + new_local, plan.polygons, corners,
                                            corner_sources=True)
        cmds.xform(output, worldSpace=True, matrix=list(source.getPath().inclusiveMatrix()))
        result = guided._mesh(output)
        evaluated = tuple(tuple(result.getPolygonVertices(i)) for i in range(result.numPolygons))
        if (evaluated != tuple(plan.polygons) or any(guided._mesh_issues(result.fullPathName()).values())
                or not _apply_edge_attributes(source, result, plan.source_edges)):
            return reject("Maya readback did not preserve indexed topology and source edge attributes.")
        labels = face_materials(source, checkpoint=checkpoint)
        if face_materials(result, checkpoint=checkpoint) != [labels[owner] for owner in owners]:
            return reject("Maya changed an original shading group assignment.")

        complete, smallest = defaultdict(list), 1.
        for polygon, (owner, weights), native in zip(evaluated, plan.origins, _native_faces(result), strict=True):
            r,s,t,u = polygon
            legal = ({_oriented((r,s,t)), _oriented((r,t,u))},
                     {_oriented((r,s,u)), _oriented((s,t,u))})
            if len(native) != 2 or {_oriented(tri) for tri in native} not in legal:
                return reject("Maya introduced an unsupported native quad split.")
            positions = dict(zip(polygon, weights))
            a,b,c,d = weights
            fractions = tuple(_positive_fraction(*map(positions.__getitem__, tri)) for tri in native)
            if min(*fractions, _positive_fraction(a,b,c), _positive_fraction(a,c,d),
                   _positive_fraction(a,b,d), _positive_fraction(b,c,d)) <= 0.:
                return reject("A chart quad has a reversed Maya diagonal split.")
            smallest = min(smallest, *fractions)
            complete[owner].extend(fractions)
        if set(complete) != set(range(len(original))) or max(abs(fsum(f)-1.) for f in complete.values()) > 2e-14:
            return reject("The native output did not retain every original triangle's piecewise surface.")

        layout = ChartLattice(evaluated, corners, scopes, plan.vertex_rows, {}, 0, len(original))
        uv = _readback_uvs(source, result, layout, source_uv_ids, dimensions, checkpoint, uv_tolerance)
        if uv is None or _result_issues(result, dimensions, checkpoint):
            return reject("Maya changed the UV identity or texture binding.")
        for uv_set, original_ids in zip(names, source_uv_ids):
            before = _seam_edges(original, original_ids)
            result_ids = tuple(guided._uv_face_ids(result, uv_set))
            after = _seam_edges(evaluated, result_ids)
            children = {child for child, parent in plan.source_edges.items() if parent in before}
            if after != children or {plan.source_edges[child] for child in children} != before:
                return reject("The contour mesh moved or obscured an original indexed UV cut.")
            source_uv = tuple(zip(*source.getUVs(uv_set)))
            result_uv = tuple(zip(*result.getUVs(uv_set)))
            width, height = uv[uv_set]["dimensions"]
            peak = 0.
            for (owner, weights), ids in zip(plan.origins, result_ids, strict=True):
                source_axes = tuple(zip(*(source_uv[uv_id] for uv_id in original_ids[owner])))
                for sample, index in zip(weights, ids):
                    expected = tuple(fsum(a*b for a,b in zip(axis,sample,strict=True)) for axis in source_axes)
                    u,v = result_uv[index]
                    peak = max(peak, hypot((u-expected[0])*width,(v-expected[1])*height))
            if peak > uv_tolerance:
                return reject("The exact unrounded native UV interpolation exceeds the requested texel limit.")
            uv[uv_set].update(max_texels=peak, original_seams=len(before), preserved_child_edges=len(children))

        mapping = GlobalSurfaceCorrespondence(source, result, scopes, checkpoint)
        span = hypot(*(max(axis)-min(axis) for axis in zip(*world)))
        displacement = max(dist(a,b) for a,b in zip(mapping.target.points, plan.points, strict=True))
        distances = _lattice_shape_report(mapping.measure_geometry(), span, displacement)
        if displacement > span*1e-6 or distances["max_sample_distance_world"] > span*1e-6:
            return reject("Maya moved native geometry away from the original indexed surface.")
        if reason := _shape_limit_failure(distances, shape_tolerances, diagnostics):
            return reject(reason)
        contacts = mapping.measure_contacts(tolerance=span*1e-6, max_work=8_000_000, seconds=12.)
        if contacts["status"] != "ok":
            if diagnostics is not None:
                diagnostics["contact"] = contacts
            return reject("The rebuilt contours could not certify original indexed contact.")
        measured = audit_global_rows(mapping.target.points, evaluated, checkpoint=checkpoint)
        severe_owners = defaultdict(int)
        for owner, face in zip(owners, evaluated, strict=True):
            if quad_is_distorted([mapping.target.points[v] for v in face]):
                severe_owners[owner] += 1
        severe = sum(severe_owners.values())
        if (measured["global_row_area_fraction"] < .5 or measured["global_two_direction_row_area_fraction"] < .10
                or severe / len(evaluated) > quality["uv_contour_control_distorted_quad_fraction"]):
            return reject("Maya readback did not pass the quad-row and corner-distortion thresholds.")
        edge_loops = _feature_loop_edges(result, plan.loops)
        if len(edge_loops) != len(plan.loops):
            return reject("The certified chart loops could not be selected on the Maya output.")
        method = "exact_native_uv_contours"
        quality.update(measured, uv_contour_method=method, uv_contour_guide_set=guide_uv,
                       uv_contour_scope="baked_native_triangle_sheet",
                       feature_flow_loop_count=len(edge_loops), feature_flow_edge_loops=edge_loops,
                       uv_contour_distorted_quad_count=severe, uv_contour_distorted_quad_fraction=severe/len(evaluated),
                       uv_contour_distorted_source_faces=tuple(sorted(severe_owners.items())),
                       native_partition_smallest_triangle=smallest, global_surface=distances, global_contact=contacts,
                       material_review=dict(status="ok", method=method, verified_faces=len(evaluated)),
                       uv_accuracy=dict(status="ok", method=method, threshold_texels=uv_tolerance, sets=uv,
                                        continuous_maximum_certified=True))
        output = None
        return result, quality
    except (guided.RetopologyCancelled, guided._AutoTimeLimit):
        raise
    except (guided._RebuildRejected, GlobalTransferRejected, RuntimeError, ValueError) as error:
        return reject(str(error))
    finally:
        if output and cmds.objExists(output):
            cmds.delete(output)
        om.MGlobal.setActiveSelectionList(selection)
