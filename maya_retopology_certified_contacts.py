"""Independent contact comparison on a registered, exact native triangle cover."""

from collections import defaultdict
from fractions import Fraction
from functools import lru_cache
from heapq import heappush, heappushpop
from math import dist, hypot, isfinite, ldexp, nextafter, sqrt, ulp
from operator import index as integer_index
from time import monotonic

from maya_retopology_quad_recovery import native_self_contact


class _BudgetExhausted(ValueError):
    pass


def _sub(a, b):
    return tuple(x-y for x, y in zip(a, b, strict=True))


def _dot(a, b):
    return sum(x*y for x, y in zip(a, b, strict=True))


def _cross(a, b):
    return (a[1]*b[2]-a[2]*b[1], a[2]*b[0]-a[0]*b[2], a[0]*b[1]-a[1]*b[0])


def _cross_2d(a, b):
    return a[0]*b[1]-a[1]*b[0]


def _mix(a, b, t):
    return tuple(x + t*(y-x) for x, y in zip(a, b, strict=True))


def _edges(row):
    return zip(row[-1:] + row[:-1], row, strict=True)


def _cut(polygon, side, *, positive=True):
    """Clip an ordered convex polygon using rational signed distances."""
    result = []
    for a, b in _edges(polygon):
        s, t = side(a), side(b)
        if (s < 0 < t) or (t < 0 < s):
            result.append(_mix(a, b, s/(s-t)))
        if (t >= 0 if positive else t <= 0):
            result.append(b)
    return tuple(dict.fromkeys(result))


def _polygon_normal(points):
    a = points[0]
    for b, c in zip(points[1:], points[2:]):
        normal = _cross(_sub(b, a), _sub(c, a))
        if any(normal):
            return normal
    return None


def _reduce(points):
    """Return the convex region's polygon vertices, two segment ends, or one point."""
    if len(points) < 3 or _polygon_normal(points) is not None:
        return points
    return min(points), max(points)


def _face_side(a, b, normal, point):
    return _dot(_cross(_sub(b, a), _sub(point, a)), normal)


def _plane_boundary(first, second, normal):
    signs = tuple(_dot(_sub(point, second[0]), normal) for point in first)
    cut = [point for point, sign in zip(first, signs, strict=True) if sign == 0]
    for i, j in ((0, 1), (1, 2), (2, 0)):
        if signs[i]*signs[j] < 0:
            cut.append(_mix(first[i], first[j], signs[i]/(signs[i]-signs[j])))
    return tuple(point for point in cut if all(_face_side(a, b, normal, point) >= 0 for a, b in _edges(second)))


def _region(first, second):
    """Return exact convex intersection extrema of the represented native XYZ."""
    a, b = _polygon_normal(first), _polygon_normal(second)
    if a is None or b is None:
        raise ValueError("A scanned native contact has a degenerate triangle.")
    if all(_dot(_sub(point, first[0]), a) == 0 for point in second):
        result = first
        for start, end in _edges(second):
            result = _cut(result, lambda p: _face_side(start, end, b, p))
        return _reduce(result)
    points = tuple(dict.fromkeys(_plane_boundary(first, second, b) + _plane_boundary(second, first, a)))
    return (min(points), max(points)) if len(points) > 2 else points


def _segment_nearest(point, a, b):
    delta = _sub(b, a)
    t = _dot(_sub(point, a), delta) / _dot(delta, delta)
    return _mix(a, b, min(1, max(0, t)))


def _distance_squared(point, region):
    if len(region) == 1:
        delta = _sub(point, region[0])
        return _dot(delta, delta)
    if len(region) > 2:
        normal = _polygon_normal(region)
        if all(_face_side(a, b, normal, point) >= 0 for a, b in _edges(region)):
            plane = _dot(_sub(point, region[0]), normal)
            return plane*plane / _dot(normal, normal)
    offsets = [_sub(point, _segment_nearest(point, a, b)) for a, b in _edges(region)]
    return min(_dot(delta, delta) for delta in offsets)


def _linear_coverage(original, pieces, spend):
    start, stop = original
    edge = _sub(stop, start)
    length_squared = _dot(edge, edge)
    intervals = []
    for region, tolerance in pieces:
        spend()
        ends = []
        for point in region:
            delta = _sub(point, start)
            t = _dot(delta, edge) / length_squared
            foot = _mix(start, stop, t)
            gap = _sub(point, foot)
            remaining = tolerance*tolerance - _dot(gap, gap)
            if remaining >= 0:
                bound = remaining / length_squared
                pad_float = nextafter(sqrt(float(bound)), 0.)
                pad = Fraction(pad_float)
                while pad*pad > bound:
                    pad_float = nextafter(pad_float, 0.)
                    pad = Fraction(pad_float)
                ends.extend((t - pad, t + pad))
        # The offset of a convex contact region is convex. Every intervening
        # parameter is supported once the two extrema are supported.
        if ends:
            intervals.append((min(ends), max(ends)))
    reach = 0
    for left, right in sorted(intervals):
        if left > reach:
            break
        reach = max(reach, right)
        if reach >= 1:
            return True
    return False


def _linear_gap(original, pieces, spend):
    """Bracket farthest distance to the actual same-owner contact union."""
    if not pieces:
        return None
    start, stop = original
    edge = _sub(stop, start)
    length_squared = _dot(edge, edge)
    intervals, offset = [], 0
    for region in pieces:
        spend()
        parameters = []
        for point in region:
            t = _dot(_sub(point, start), edge) / length_squared
            error = _sub(point, _mix(start, stop, t))
            offset = max(offset, _dot(error, error))
            parameters.append(t)
        intervals.append((min(parameters), max(parameters)))
    gaps, candidates, reach = [], [0, Fraction(1, 2), 1], None
    for left, right in sorted(intervals):
        if reach is None:
            if left >= 0:
                gaps.append(left)
            reach = right
        elif left > reach:
            lo, hi = max(0, reach), min(1, left)
            if lo < hi:
                centre = min(hi, max(lo, (left + reach) / 2))
                candidates.append(centre)
                gaps.append(min(centre - reach, left - centre))
            reach = right
        else:
            reach = max(reach, right)
    if reach < 1:
        gaps.append(1-reach)
    tangent_squared = max(gaps, default=0)**2 * length_squared
    measured = tangent_squared
    for t in candidates:
        point = _mix(start, stop, t)
        nearest = None
        for region in pieces:
            spend()
            distance = _distance_squared(point, region)
            nearest = distance if nearest is None else min(nearest, distance)
        measured = max(measured, nearest)
    return sqrt(float(measured)), sqrt(float(tangent_squared + offset))


def _line_uncertainty(original, source_triangles, actual_triangles):
    """Enclose transverse contact from measured plane and boundary violations."""
    if len(original) != 2:
        return None
    start, stop = original
    axis = _sub(stop, start)
    length_squared = _dot(axis, axis)
    a, b = map(_polygon_normal, source_triangles)
    common = _cross(a, b)
    if not any(common):
        return None
    sine_squared = _dot(common, common) / (_dot(a, a) * _dot(b, b))
    first, second = _cross(b, axis), _cross(axis, a)
    u = tuple(value / _dot(first, a) for value in first)
    v = tuple(value / _dot(second, b) for value in second)
    plane_ranges = []
    for tri, normal in zip(actual_triangles, (a, b), strict=True):
        offsets = tuple(_dot(_sub(p, start), normal) for p in tri)
        plane_ranges.append((min(offsets), max(offsets)))
    perp = tuple(tuple(i*x + j*y for x, y in zip(u, v, strict=True))
                 for i in plane_ranges[0] for j in plane_ranges[1])
    normal_squared = max(_dot(point, point) for point in perp)
    lower, upper = [], []
    for original_tri, native_tri, normal in zip(source_triangles, actual_triangles, (a, b), strict=True):
        for p, q in _edges(original_tri):
            inward = _cross(normal, _sub(q, p))
            slope = _dot(inward, axis)
            if slope == 0:
                continue
            violation = min(_dot(_sub(vertex, p), inward) for vertex in native_tri)
            plane_shift = max(_dot(inward, point) for point in perp)
            limit = (violation - plane_shift - _dot(_sub(start, p), inward)) / slope
            (lower if slope > 0 else upper).append(limit)
    if not lower or not upper:
        return None
    lo, hi = max(lower), min(upper)
    # The overlap of the actual child pairs must be inside this parameter
    # interval. This is an enclosure, not a proof that the interval is filled.
    length = sqrt(float(length_squared))
    lateral = max(0., float(-lo), float(hi-1)) * length
    return dict(line_parameter_interval=(float(lo), float(hi)),
                inverse_plane_sine=1./sqrt(float(sine_squared)),
                plane_bound_world=sqrt(float(normal_squared)), endpoint_overrun_bound_world=lateral,
                displacement_bound_world=hypot(sqrt(float(normal_squared)), lateral))


def _polygon_area(polygon):
    return sum(_cross_2d(a, b) for a, b in _edges(polygon))


def _surface_coverage(original, pieces, spend):
    normal = _polygon_normal(original)
    base = original[0]
    norm_squared = _dot(normal, normal)
    axes = [i for i in range(3) if i != max(range(3), key=lambda i: abs(normal[i]))]

    def flatten(point):
        return tuple(point[i] for i in axes)

    remainder = [tuple(map(flatten, original))]
    for region, allowance in pieces:
        if len(region) < 3:
            continue
        slopes = [_dot(_sub(point, base), normal) for point in region]
        if max(s*s for s in slopes) > allowance*allowance*norm_squared:
            continue
        projected = tuple(flatten(tuple(p - s*n/norm_squared for p, n in zip(point, normal, strict=True)))
                          for point, s in zip(region, slopes, strict=True))
        area = _polygon_area(projected)
        if not area:
            continue
        direction = 1 if area > 0 else -1
        new_remainder = []
        for polygon in remainder:
            for a, b in _edges(projected):
                spend()

                def side(point):
                    return direction * _cross_2d(_sub(b, a), _sub(point, a))

                exterior = _cut(polygon, side, positive=False)
                if _polygon_area(exterior):
                    new_remainder.append(exterior)
                polygon = _cut(polygon, side)
                if not _polygon_area(polygon):
                    break
        remainder = new_remainder
        if not remainder:
            return True
    return False


def _reciprocal(original, pieces, spend):
    if len(original) == 1:
        for region, allowance in pieces:
            spend()
            if _distance_squared(original[0], region) <= allowance*allowance:
                return True
        return False
    if len(original) == 2:
        return _linear_coverage(original, pieces, spend)
    return _surface_coverage(original, pieces, spend)


def _sqrt_upper(value):
    """Round outwards only for reporting an already exact squared bound."""
    if not value:
        return 0.
    value = Fraction(value)
    scale = (value.numerator.bit_length() - value.denominator.bit_length()) // 2
    upper = ldexp(sqrt(float(value / Fraction(2) ** (2 * scale))), scale)
    while Fraction(upper) ** 2 < value:
        upper = nextafter(upper, float("inf"))
    return upper


def _contact_chain_upper_squared(original, regions, spend):
    """Prove the same-owner union is a single arc and bound both directions."""
    start, stop = original
    axis = _sub(stop, start)
    length_squared = _dot(axis, axis)
    charts = set()
    radial_squared = 0
    for region in regions:
        spend()
        if len(region) > 2:
            raise ValueError("A source contact segment expanded into an area.")
        chart = []
        for point in region:
            t = _dot(_sub(point, start), axis) / length_squared
            radial = _sub(point, _mix(start, stop, t))
            radial_squared = max(radial_squared, _dot(radial, radial))
            chart.append((t, point))
        first, last = min(chart), max(chart)
        if first[0] == last[0] and first != last:
            raise ValueError("An evaluated contact segment doubles back across its original direction.")
        charts.add((first, last))
    if not charts:
        raise ValueError("An original contact has no evaluated same-owner support.")

    def lift(chart, t):
        (lo, a), (hi, b) = chart
        return a if lo == hi else _mix(a, b, (t - lo) / (hi - lo))

    ordered = sorted(charts)
    leftmost = reach = ordered[0][0][0]
    active = []
    for chart in ordered:
        spend()
        lo, hi = chart[0][0], chart[1][0]
        if lo > reach:
            raise ValueError("An original contact segment split into disconnected evaluated pieces.")
        active = [piece for piece in active if piece[1][0] >= lo]
        for piece in active:
            spend()
            shared_end = min(hi, piece[1][0])
            if any(lift(chart, t) != lift(piece, t) for t in (lo, shared_end)):
                raise ValueError("An original contact segment branched or split on its registered sides.")
        active.append(chart)
        reach = max(reach, hi)
    if reach == leftmost:
        raise ValueError("An original contact segment collapsed to an evaluated point.")

    # The connected projected interval has an actual point at every parameter.
    # Clamp in either direction and add orthogonal distance by Pythagoras.
    parameter_drift = max(abs(leftmost), abs(reach - 1))
    return radial_squared + length_squared * parameter_drift ** 2


def _transverse_contact(first, second):
    def crosses(triangle, plane):
        normal = _polygon_normal(plane)
        signed = [_dot(_sub(point, plane[0]), normal) for point in triangle]
        return min(signed) < 0 < max(signed)

    return crosses(first, second) and crosses(second, first)


def _measure_contact_coordinate_review(report, fraction, bounds, *, source_pairs, source_region,
                                       source_geometry, target_geometry, prepared_owners, observed, side_witnesses,
                                       raw_forward, affected, spend):
    """Certify a separate, bounded coordinate-equivalence verdict, or decline."""
    audit = report["contact_coordinate_review"]
    pair = None
    try:
        diagonal_squared = sum((Fraction(hi) - Fraction(lo)) ** 2 for lo, hi in bounds)
        if not diagonal_squared:
            raise ValueError("The original contact coordinate scale is zero.")
        ceiling_squared = diagonal_squared * Fraction(fraction) ** 2
        audit["ceiling_world"] = _sqrt_upper(ceiling_squared)

        @lru_cache(maxsize=16384)
        def source_normal(index):
            return _polygon_normal(source_geometry(index))

        @lru_cache(maxsize=16384)
        def target_normal(index):
            return _polygon_normal(target_geometry(index))

        if report["unregistered_owner_contact_count"]:
            raise ValueError("A contact on new indexed sides cannot receive coordinate equivalence.")
        pair = min(affected - source_pairs, default=None)
        if pair is not None:
            raise ValueError("A new contact outside an original common indexed boundary cannot receive equivalence.")

        for index, owner in enumerate(prepared_owners):
            spend()
            original = source_normal(owner)
            evaluated = target_normal(index)
            if not original or not evaluated or _dot(original, evaluated) <= 0:
                raise ValueError("An evaluated native triangle changed its original indexed side orientation.")
        upper = raw_forward
        for pair in sorted(source_pairs):
            spend()
            original = source_region(pair)
            regions = observed[pair]
            if not regions:
                raise ValueError("An original contact has no evaluated same-owner support.")
            transverse = len(original) == 2 and _transverse_contact(*(source_geometry(i) for i in pair))
            if pair in affected and not transverse:
                raise ValueError("Only a transverse source contact may receive a coordinate exception.")
            if transverse:
                reference = _cross(*map(source_normal, pair))
                for first, second in side_witnesses[pair]:
                    spend()
                    if prepared_owners[first] != pair[0]:
                        first, second = second, first
                    if _dot(reference, _cross(target_normal(first), target_normal(second))) <= 0:
                        raise ValueError("An evaluated contact changed its original transverse side orientation.")
            if len(original) == 1:
                actual = {point for region in regions for point in region}
                if len(actual) != 1:
                    raise ValueError("An original point contact changed dimension or connectedness.")
                bound = _distance_squared(actual.pop(), original)
            elif len(original) == 2:
                bound = _contact_chain_upper_squared(original, regions, spend)
            else:
                if (any(_distance_squared(point, original) != 0 for region in regions for point in region)
                        or not _surface_coverage(original, ((region, 0) for region in regions), spend)):
                    raise ValueError("An original coplanar contact has no exact continuous evaluated cover.")
                bound = 0
            upper = max(upper, bound)
            audit["owner_pairs_verified"] += 1

        audit.update(indexed_sides_verified=True, dimensions_and_connectivity_verified=True,
                     bidirectional_coverage_verified=True,
                     certified_upper_displacement_world=_sqrt_upper(upper))
        if upper > ceiling_squared:
            audit.update(status="failed", reason="The certified contact displacement exceeds the coordinate ceiling.")
        else:
            audit.update(status="ok", certified=True)
    except _BudgetExhausted as error:
        audit.update(reason=str(error), failed_prepared_source_pair=pair)
    except (ValueError, OverflowError) as error:
        audit.update(status="failed", reason=str(error), failed_prepared_source_pair=pair)


def certify_registered_contacts(source_points, source_triangles, target_points, target_triangles,
                                prepared_owners, registered_corners, *, coverage_passed,
                                verify_storage_corner, max_work=8_000_000, seconds=45., checkpoint=None,
                                contact_coordinate_fraction=None):
    """Compare scanned contacts by the certified prepared owner and continuous witness region.

    Call only after an independent exact owner-cover certificate. Prepared
    IDs index source_triangles, and registered_corners are the expected world
    positions from that cover in actual target native triangle corner order.
    verify_storage_corner(native_id, corner_id, expected_xyz) must verify
    exact Maya storage of that registered position, independently of proximity.
    A result contact requires original indexed support on the same pair.
    Status "ok" requires complete scans and forward and reciprocal coverage.
    Conditioned interval estimates explain transverse motion without
    changing the forward or reciprocal decision.

    An optional diagonal fraction requests a separate coordinate-equivalence
    certificate. It cannot change this function's strict result. That review
    permits a displaced transverse contact only within a proven same-owner
    bidirectional envelope and checks dimensions and connectedness independently.
    """
    report = dict(status="unverified", reason=None, source_scan_complete=False, result_scan_complete=False,
                  source_pair_count=None, result_pair_count=None, compared_result_pairs=0, matched_pair_count=0,
                  introduced_pair_count=0, unregistered_owner_contact_count=0, displaced_contact_count=0,
                  introduced_pairs=[], reciprocal_status="unverified",
                  reciprocal_owner_pairs_checked=0, reciprocal_missing_pair_count=0, reciprocal_missing_pairs=[],
                  reciprocal_ranked_segment_gaps=[],
                  peak_unmatched_displacement_world=0., peak_unmatched_excess_world=0.,
                  reciprocal_farthest_gap_lower_world=0., reciprocal_farthest_gap_upper_world=0.,
                  reciprocal_distance_bracket_count=0, reciprocal_peak_gap_witness=None,
                  conditioned_contact_diagnostic_count=0,
                  peak_inverse_plane_sine=0., peak_conditioned_displacement_world=0.,
                  contact_localization="exact_prepared_owner_intersection_extrema",
                  continuous_contact_matching_certified=False, max_registered_storage_error_world=None)
    coordinate_review = contact_coordinate_fraction is not None
    if coordinate_review:
        fraction = contact_coordinate_fraction
        if isinstance(fraction, bool) or not isinstance(fraction, (int, float)) or not isfinite(fraction) or not 0 <= fraction <= 1:
            raise ValueError("Contact coordinate fraction must be between zero and one.")
        report["contact_coordinate_review"] = dict(
            status="unverified", certified=False, reason=None, ceiling_fraction=fraction, ceiling_world=None,
            native_storage_verified=False, indexed_sides_verified=False, dimensions_and_connectivity_verified=False,
            bidirectional_coverage_verified=False, owner_pairs_verified=0,
            certified_upper_displacement_world=None, failed_prepared_source_pair=None)
    if not coverage_passed or verify_storage_corner is None:
        report["reason"] = "Missing independent exact native cover and storage registration."
        return report
    max_work = integer_index(max_work)
    if not isfinite(seconds) or seconds < 0. or max_work < 0:
        raise ValueError("Contact certification budgets must be finite and nonnegative.")
    deadline = monotonic() + seconds
    work = 0

    def spend():
        nonlocal work
        work += 1
        if work > max_work or monotonic() >= deadline:
            raise _BudgetExhausted("Registered contact region comparison reached its budget.")
        if checkpoint and work % 1024 == 1:
            checkpoint("Certifying native contacts on their original indexed sides…")

    @lru_cache(maxsize=16384)
    def source_region(pair):
        first, second = pair
        return _region(source_geometry(first), source_geometry(second))

    @lru_cache(maxsize=16384)
    def source_geometry(index):
        return tuple(tuple(Fraction(value) for value in source_points[v]) for v in source_triangles[index])

    @lru_cache(maxsize=16384)
    def target_geometry(index):
        return tuple(tuple(Fraction(value) for value in target_points[v]) for v in target_triangles[index])

    def storage_allowance(first, second):
        numeric = max(ulp(value) for i in (first, second) for point in registered_corners[i] for value in point)
        return Fraction(nextafter(storage_error[first]+storage_error[second]+4.*numeric, float("inf")))

    try:
        if len(target_triangles) != len(registered_corners) or len(target_triangles) != len(prepared_owners):
            raise ValueError("Incomplete actual target native owner registration.")
        storage_error = []
        for i, (tri, corners, owner) in enumerate(zip(target_triangles, registered_corners, prepared_owners, strict=True)):
            spend()
            if not 0 <= owner < len(source_triangles) or len(corners) != 3 or len(tri) != 3:
                raise ValueError("Invalid prepared owner or target native corner row.")
            offsets = []
            for corner, (vertex, expected) in enumerate(zip(tri, corners, strict=True)):
                if (len(expected) != 3 or not all(map(isfinite, expected))
                        or not verify_storage_corner(i, corner, expected)):
                    raise ValueError(f"Target native triangle {i} lost its registered source corner.")
                actual = target_points[vertex]
                offsets.append(dist(actual, expected))
            storage_error.append(max(offsets))
        report["max_registered_storage_error_world"] = max(storage_error, default=0.)
        if coordinate_review:
            report["contact_coordinate_review"]["native_storage_verified"] = True

        scans = []
        for label, points, triangles in (("source", source_points, source_triangles),
                                         ("result", target_points, target_triangles)):
            scan = native_self_contact(points, triangles, max_work=max_work,
                                       seconds=max(0., deadline-monotonic()), collect_all=True, checkpoint=checkpoint)
            report[f"{label}_pair_count"] = len(scan["pairs"])
            report[f"{label}_checked_pairs"] = scan["checked_pairs"]
            report[f"{label}_scan_complete"] = scan["status"] != "incomplete"
            if scan["status"] == "incomplete":
                report["reason"] = f"{label.capitalize()} native scan incomplete. {scan['reason']}"
                return report
            scans.append(scan)
        bounds = tuple((min(axis), max(axis)) for axis in zip(*source_points, strict=True))
        if len(bounds) != 3:
            raise ValueError("Invalid original prepared positions.")
        diagonal = dist(*(tuple(extent) for extent in zip(*bounds, strict=True)))
        report["source_diagonal_world"] = diagonal
        source_pairs = frozenset(scans[0]["pairs"])
        target_pairs = frozenset(scans[1]["pairs"])
        by_source, observed_by_source = defaultdict(list), defaultdict(list)
        result_triangles = tuple(map(frozenset, target_triangles))
        prepared_triangles = tuple(map(frozenset, source_triangles))
        raw_forward, affected = 0, set()
        side_witnesses = defaultdict(list) if coordinate_review else None
        for first, second in scans[1]["pairs"]:
            spend()
            a, b = sorted((prepared_owners[first], prepared_owners[second]))
            source_pair = a, b
            actual = _region(target_geometry(first), target_geometry(second))
            if not actual:
                raise ValueError(f"Native contact {(first, second)} could not be independently localized.")
            if source_pair in source_pairs:
                original = source_region(source_pair)
                if not original:
                    raise ValueError(f"Original native contact {source_pair} could not be independently localized.")
                observed_by_source[source_pair].append(actual)
                if side_witnesses is not None and len(actual) == 2:
                    side_witnesses[source_pair].append((first, second))
            elif a == b:
                by_vertex = dict(zip(target_triangles[first], registered_corners[first], strict=True))
                original = tuple(tuple(Fraction(axis) for axis in by_vertex[v])
                                 for v in sorted(result_triangles[first] & result_triangles[second]))
            else:
                shared = prepared_triangles[a] & prepared_triangles[b]
                original = tuple(tuple(Fraction(axis) for axis in source_points[v]) for v in sorted(shared))
            allowance = storage_allowance(first, second)
            if len(original) == 3 and source_pair not in source_pairs:
                raise ValueError("Native registration duplicates a complete indexed triangle.")
            distance_squared, worst = max((_distance_squared(point, original), point) for point in actual) if original else (
                float("inf"), actual[0])
            report["compared_result_pairs"] += 1
            if coordinate_review and original:
                raw_forward = max(raw_forward, distance_squared)
            if distance_squared > allowance*allowance:
                if coordinate_review:
                    affected.add(source_pair)
                report["introduced_pair_count"] += 1
                counter = "displaced_contact_count" if original else "unregistered_owner_contact_count"
                report[counter] += 1
                displacement = sqrt(float(distance_squared)) if original else None
                excess = max(0., displacement-float(allowance)) if original else None
                if original:
                    report["peak_unmatched_displacement_world"] = max(report["peak_unmatched_displacement_world"], displacement)
                    report["peak_unmatched_excess_world"] = max(report["peak_unmatched_excess_world"], excess)
                conditioned = None
                if source_pair in source_pairs:
                    sides = (first, second) if prepared_owners[first] == a else (second, first)
                    conditioned = _line_uncertainty(original, (source_geometry(a), source_geometry(b)),
                                                    tuple(target_geometry(i) for i in sides))
                if conditioned:
                    report["conditioned_contact_diagnostic_count"] += 1
                    report["peak_inverse_plane_sine"] = max(report["peak_inverse_plane_sine"], conditioned["inverse_plane_sine"])
                    report["peak_conditioned_displacement_world"] = max(
                        report["peak_conditioned_displacement_world"], conditioned["displacement_bound_world"])
                if len(report["introduced_pairs"]) < 64:
                    report["introduced_pairs"].append(dict(
                        result_native_triangles=(first, second), prepared_source_triangles=source_pair,
                        unmatched_witness_world=tuple(map(float, worst)), storage_bound_world=float(allowance),
                        original_contact_region_dimension=min(2, len(original)-1),
                        displacement_world=displacement, displacement_excess_world=excess,
                        conditioned_uncertainty=conditioned))
                continue
            report["matched_pair_count"] += 1
            if source_pair in source_pairs:
                by_source[source_pair].append((actual, allowance))

        # A result edge may be legitimately indexed even where two source
        # owners had an overlap beyond their shared topology. Include the
        # actual common vertex/edge there when checking reciprocal coverage.
        later_owners = defaultdict(list)
        for a, b in source_pairs:
            later_owners[a].append(b)
        uses = defaultdict(list)
        for i, (owner, tri) in enumerate(zip(prepared_owners, target_triangles, strict=True)):
            spend()
            for vertex in tri:
                uses[vertex, owner].append(i)
        shared_result_pairs = set()
        for (vertex, a), first_triangles in uses.items():
            for b in later_owners.get(a, ()):
                spend()
                for first in first_triangles:
                    for second in uses.get((vertex, b), ()):
                        spend()
                        key = tuple(sorted((first, second)))
                        if key in target_pairs or key in shared_result_pairs:
                            continue
                        shared_result_pairs.add(key)
                        piece = tuple(tuple(Fraction(value) for value in target_points[v])
                                      for v in sorted(result_triangles[first] & result_triangles[second]))
                        observed_by_source[a, b].append(piece)
                        if side_witnesses is not None and len(piece) == 2:
                            side_witnesses[a, b].append((first, second))
                        allowance = storage_allowance(first, second)
                        original = source_region((a, b))
                        if all(_distance_squared(point, original) <= allowance*allowance for point in piece):
                            by_source[a, b].append((piece, allowance))
        report["observed_shared_target_pairs"] = len(shared_result_pairs)

        ranked_gaps = []
        for pair in sorted(source_pairs):
            spend()
            original = source_region(pair)
            if not original:
                raise ValueError(f"Original native contact {pair} could not be independently localized.")
            report["reciprocal_owner_pairs_checked"] += 1
            if not _reciprocal(original, by_source[pair], spend):
                if coordinate_review:
                    affected.add(pair)
                report["reciprocal_missing_pair_count"] += 1
                gap = _linear_gap(original, observed_by_source[pair], spend) if len(original) == 2 else None
                if gap is not None:
                    report["reciprocal_distance_bracket_count"] += 1
                    if gap[0] > 0.:
                        # Keep the largest measured gaps even when their owner IDs occur late in the scan.
                        entry = (gap[0], -pair[0], -pair[1], gap[1], len(by_source[pair]))
                        if len(ranked_gaps) < 128:
                            heappush(ranked_gaps, entry)
                        else:
                            heappushpop(ranked_gaps, entry)
                    if gap[0] > report["reciprocal_farthest_gap_lower_world"]:
                        report["reciprocal_peak_gap_witness"] = dict(
                            prepared_source_triangles=pair, matched_target_pairs=len(by_source[pair]),
                            observed_target_regions=len(observed_by_source[pair]),
                            indexed_source_vertices=sorted(prepared_triangles[pair[0]] & prepared_triangles[pair[1]]),
                            source_segment_world=[tuple(map(float, p)) for p in original],
                            farthest_gap_bracket_world=gap)
                    report["reciprocal_farthest_gap_lower_world"] = max(report["reciprocal_farthest_gap_lower_world"], gap[0])
                    report["reciprocal_farthest_gap_upper_world"] = max(report["reciprocal_farthest_gap_upper_world"], gap[1])
                if len(report["reciprocal_missing_pairs"]) < 64:
                    report["reciprocal_missing_pairs"].append(dict(
                        prepared_source_triangles=pair, region_dimension=min(2, len(original)-1),
                        matched_target_pairs=len(by_source[pair]), farthest_gap_bracket_world=gap))
        report["reciprocal_ranked_segment_gaps"] = [
            dict(prepared_source_triangles=(-a, -b), region_dimension=1, matched_target_pairs=matched,
                 farthest_gap_bracket_world=(lower, upper))
            for lower, a, b, upper, matched in sorted(ranked_gaps, reverse=True)]
        if diagonal:
            for key in ("peak_unmatched_displacement", "peak_unmatched_excess", "reciprocal_farthest_gap_lower",
                        "reciprocal_farthest_gap_upper", "peak_conditioned_displacement"):
                report[f"{key}_percent_diagonal"] = 100.*report[f"{key}_world"]/diagonal
        missing = report["reciprocal_missing_pair_count"]
        report["reciprocal_status"] = "missing" if missing else "complete"
        if report["introduced_pair_count"]:
            report["status"] = "introduced_contacts"
            report["reason"] = "Result contacts exceed the registered original owner-side regions."
        elif missing:
            report["status"] = "reciprocal_missing"
            report["reason"] = "Actual result contacts leave part of an original owner-side region uncovered."
        else:
            report["status"] = "ok"
            report["continuous_contact_matching_certified"] = True
        if coordinate_review:
            _measure_contact_coordinate_review(
                report, fraction, bounds, source_pairs=source_pairs, source_region=source_region,
                source_geometry=source_geometry, target_geometry=target_geometry, prepared_owners=prepared_owners,
                observed=observed_by_source, side_witnesses=side_witnesses, raw_forward=raw_forward,
                affected=affected, spend=spend)
        return report
    except (ValueError, IndexError, TypeError) as error:
        report["reason"] = str(error)
        return report
