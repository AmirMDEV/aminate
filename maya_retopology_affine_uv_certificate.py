"""Certify indexed covers of native triangles and their affine UV fields."""

from collections import defaultdict
from dataclasses import dataclass, field, replace
from fractions import Fraction
from math import floor, hypot, inf, isfinite, nextafter
from operator import index


@dataclass(frozen=True)
class IndexedUVSet:
    source_coordinates: tuple
    source_corners: tuple
    native_coordinates: tuple
    native_corners: tuple
    resolution: tuple
    tiled: bool = False


@dataclass(frozen=True)
class AffineUVCertificate:
    passed: bool
    reason: str
    source_triangle_count: int = 0
    native_triangle_count: int = 0
    source_edge_count: int = 0
    max_uv_drift_texels: dict = field(default_factory=dict)
    worst_native_corner: dict = field(default_factory=dict)
    failure_source_triangle: int | None = None
    failure_native_triangle: int | None = None
    prepared_triangle_count: int = 0
    max_barycentric_correction: float = 0.


class _Uncertified(Exception):
    def __init__(self, reason, source=None, native=None):
        self.reason = reason
        self.source = source
        self.native = native


def _identifier(value):
    value = index(value)
    if value < 0:
        raise ValueError("An indexed ID must be nonnegative.")
    return value


def _rational(value):
    if isinstance(value, Fraction):
        return value
    if hasattr(value, "as_integer_ratio"):
        return Fraction(*value.as_integer_ratio())
    return Fraction(index(value))


def _triangle(row):
    values = tuple(map(_identifier, row))
    if len(values) != 3 or len(set(values)) != 3:
        raise ValueError("Each native triangle must have three distinct indexed vertices.")
    return values


def _weights(row):
    weights = tuple(sorted((_identifier(vertex), _rational(weight)) for vertex, weight in row))
    if any(weight <= 0 for _, weight in weights) or sum(weight for _, weight in weights) != 1:
        raise ValueError("Sparse source weights must be positive and sum to one exactly.")
    if len({vertex for vertex, _ in weights}) != len(weights):
        raise ValueError("Source vertex IDs must be unique in a weight row.")
    return weights


def _sides(row):
    return zip(row, (*row[1:], row[0]))


def _signed_area(a, b, c):
    return (b[1] - a[1]) * (c[2] - a[2]) - (b[2] - a[2]) * (c[1] - a[1])


def _cover_boundaries(face, children):
    # The oriented boundary of the sum of positive child triangles is the
    # source boundary. Its winding number is therefore one in the source
    # interior, proving coverage and no positive-area overlap.
    uses = defaultdict(list)
    for native_id, vertices, bary in children:
        if _signed_area(*bary) <= 0:
            raise _Uncertified("nonpositive_child", face, native_id)
        for (u, v), (start, stop) in zip(_sides(vertices), _sides(bary), strict=True):
            uses[min(u, v), max(u, v)].append((u, v, start, stop))

    chains = [[], [], []]
    for rows in uses.values():
        if len(rows) == 2 and rows[0][:2] == rows[1][:2][::-1]:
            continue
        if len(rows) != 1:
            raise _Uncertified("uncancelled_internal_edge", face)
        u, v, a, b = rows[0]
        boundary = [i for i in range(3) if a[i] == b[i] == 0]
        if len(boundary) != 1:
            raise _Uncertified("uncancelled_internal_edge", face)
        edge = boundary[0]
        following = (edge + 2) % 3
        if a[following] >= b[following]:
            raise _Uncertified("reversed_boundary", face)
        chains[edge].append((a[following], b[following], u, v))

    boundary_rows = []
    for chain in chains:
        previous = (0, None)
        vertices = []
        for start, stop, u, v in sorted(chain):
            if start != previous[0] or (vertices and u != previous[1]):
                raise _Uncertified("incomplete_boundary_chain", face)
            vertices.append(u)
            previous = (stop, v)
        if previous[0] != 1:
            raise _Uncertified("incomplete_boundary_chain", face)
        boundary_rows.append((*vertices, previous[1]))
    return boundary_rows


def _chart_corner(coordinates, corners):
    if corners is None:
        return None
    corners = tuple(map(_identifier, corners))
    if len(corners) != 3 or any(i >= len(coordinates) for i in corners):
        raise ValueError("UV assignments must give either three valid corner IDs or None.")
    return corners


def _uv_coordinates(rows):
    coords = tuple(tuple(map(_rational, row)) for row in rows)
    if any(len(uv) != 2 for uv in coords):
        raise ValueError("A UV coordinate must contain two finite values.")
    return coords


def _corner_key(ids, bary):
    weights = defaultdict(Fraction)
    for uv, weight in zip(ids, bary, strict=True):
        if weight:
            weights[uv] += weight
    return tuple(sorted(weights.items()))


def _upper_norm(delta, squared):
    try:
        upper = hypot(*map(float, delta))
    except OverflowError:
        return inf
    while isfinite(upper) and Fraction(upper) ** 2 < squared:
        upper = nextafter(upper, inf)
    return upper


def _read_uv_set(uv_set, source_count, native_count):
    source_coords = _uv_coordinates(uv_set.source_coordinates)
    native_coords = _uv_coordinates(uv_set.native_coordinates)
    source_corners = tuple(_chart_corner(source_coords, row) for row in uv_set.source_corners)
    native_corners = tuple(_chart_corner(native_coords, row) for row in uv_set.native_corners)
    if len(source_corners) != source_count or len(native_corners) != native_count:
        raise ValueError("Each UV set must provide one corner row per triangle.")
    # Texture placement can give a fractional effective number of texels per
    # UV unit. Only vertex/face indices require integers.
    width, height = map(_rational, uv_set.resolution)
    if width <= 0 or height <= 0:
        raise ValueError("Effective texture resolution must be positive on both axes.")
    return source_coords, source_corners, native_coords, native_corners, (width, height), uv_set.tiled


def _same_tile_partition(expected, observed):
    """Check both affine UV fields choose the same integer tile everywhere on a triangle."""
    if expected == observed:
        return True
    for axis in (0, 1):
        for i, j in ((0, 1), (1, 2), (2, 0)):
            a, b = expected[i][axis], expected[j][axis]
            c, d = observed[i][axis], observed[j][axis]
            if floor(a) != floor(c) or floor(b) != floor(d):
                return False
            if floor(a) == floor(b):
                continue
            # A clipped affine half-plane is determined by its crossings on
            # the boundary. Edge crossing parameter equality is linear in the
            # tile index, so the first and last threshold suffice for any span.
            lo, hi = sorted((floor(a), floor(b)))
            for border in {lo + 1, hi}:
                if (border - a) * (d - c) != (border - c) * (b - a):
                    return False
    return True


def _certify_uv(uv_set, children, checkpoint):
    source_coords, source_corners, native_coords, native_corners, (width, height), tiled = uv_set
    uv_by_identity, identity_by_uv = {}, {}
    peak, worst, delta = Fraction(), None, (0, 0)
    for face, owned in enumerate(children):
        if checkpoint is not None:
            checkpoint()
        original = source_corners[face]
        for native_id, vertices, barycentric in owned:
            readback = native_corners[native_id]
            if original is None or readback is None:
                if original != readback:
                    raise _Uncertified("uv_assignment_changed", face, native_id)
                continue
            expected = []
            for corner, (vertex, bary, uv) in enumerate(zip(vertices, barycentric, readback, strict=True)):
                identity = _corner_key(original, bary)
                if (uv_by_identity.setdefault((vertex, identity), uv) != uv
                        or identity_by_uv.setdefault((vertex, uv), identity) != identity):
                    raise _Uncertified("uv_cut_identity_changed", face, native_id)
                u, v = native_coords[uv]
                expected_u = sum(source_coords[uv_id][0] * w for uv_id, w in identity)
                expected_v = sum(source_coords[uv_id][1] * w for uv_id, w in identity)
                if tiled:
                    expected.append((expected_u, expected_v))
                error = ((u - expected_u) * width, (v - expected_v) * height)
                squared = error[0] ** 2 + error[1] ** 2
                if worst is None or squared > peak:
                    peak, worst, delta = squared, (native_id, corner), error
            if tiled and not _same_tile_partition(expected, [native_coords[uv] for uv in readback]):
                raise _Uncertified("udim_tile_changed", face, native_id)
    return peak, worst, _upper_norm(delta, peak)


def certify_affine_uv_cover(source_triangles, native_triangles, native_owners, vertex_provenance,
                            uv_sets, source_materials, native_materials, *,
                            uv_limit_texels, checkpoint=None):
    """Prove a complete affine UV cover in the original indexed native charts.

    The source and result rows use their actual native winding and vertex IDs.
    `native_owners[result_triangle_id]` is its original native triangle ID.
    `vertex_provenance[result_vertex_id]` supplies authoritative positive exact
    `(source_vertex_id, weight)` rows summing to one (use Fraction for ratios
    such as thirds). The host must independently bind provenance to evaluated
    points and supply every native triangle in the source and result scope.

    Provide all source UV sets as name -> IndexedUVSet, with actual indexed
    UV corners in native triangle order. None means no corner assignment.
    Material indices must share the same identity space. This checks UV
    coordinates and cuts, while shader graphs and pixels need separate proof.
    """
    try:
        source = tuple(map(_triangle, source_triangles))
        native = tuple(map(_triangle, native_triangles))
        owners = tuple(map(_identifier, native_owners))
        old_materials, new_materials = tuple(source_materials), tuple(native_materials)
        limit = _rational(uv_limit_texels)
        if (not source or not native or limit < 0 or len(owners) != len(native)
                or len(old_materials) != len(source) or len(new_materials) != len(native)
                or len(set(map(frozenset, source))) != len(source)):
            return AffineUVCertificate(False, "invalid_inputs")
        checked_uv_sets = {name: _read_uv_set(uv_set, len(source), len(native))
                           for name, uv_set in uv_sets.items()}
    except (AttributeError, TypeError, ValueError, OverflowError):
        return AffineUVCertificate(False, "invalid_inputs")

    children = [[] for _ in source]
    position_by_vertex, vertex_by_position = {}, {}
    try:
        for native_id, (vertices, owner, material) in enumerate(zip(native, owners, new_materials, strict=True)):
            if checkpoint is not None and native_id % 128 == 0:
                checkpoint()
            if owner >= len(source):
                raise _Uncertified("unknown_source_owner", native=native_id)
            if material != old_materials[owner]:
                raise _Uncertified("material_changed", owner, native_id)
            original = source[owner]
            barycentric = []
            for vertex in vertices:
                if vertex not in position_by_vertex:
                    try:
                        position = _weights(vertex_provenance[vertex])
                    except (IndexError, KeyError, TypeError, ValueError, OverflowError):
                        raise _Uncertified("invalid_vertex_provenance", owner, native_id) from None
                    if vertex_by_position.setdefault(position, vertex) != vertex:
                        raise _Uncertified("duplicated_indexed_position", owner, native_id)
                    position_by_vertex[vertex] = dict(position)
                position = position_by_vertex[vertex]
                if any(v not in original for v in position):
                    raise _Uncertified("wrong_source_support", owner, native_id)
                barycentric.append(tuple(position.get(v, 0) for v in original))
            children[owner].append((native_id, vertices, barycentric))

        source_edges = defaultdict(list)
        for owner, face in enumerate(source):
            if checkpoint is not None:
                checkpoint()
            if not children[owner]:
                raise _Uncertified("missing_source_owner", owner)
            chains = _cover_boundaries(owner, children[owner])
            for omitted, chain in enumerate(chains):
                a, b = face[(omitted + 1) % 3], face[(omitted + 2) % 3]
                source_edges[min(a, b), max(a, b)].append((a, b, chain))
        for rows in source_edges.values():
            if len(rows) == 1:
                continue
            if len(rows) != 2 or rows[0][:2] != rows[1][:2][::-1]:
                raise _Uncertified("ambiguous_source_edge")
            if rows[0][2] != rows[1][2][::-1]:
                raise _Uncertified("unwelded_source_edge_chain")

        maxima, worst, over_limit = {}, {}, False
        for name, uv_set in checked_uv_sets.items():
            peak, worst[name], maxima[name] = _certify_uv(uv_set, children, checkpoint)
            over_limit |= peak > limit ** 2
    except _Uncertified as error:
        return AffineUVCertificate(False, error.reason, len(source), len(native),
                                   failure_source_triangle=error.source,
                                   failure_native_triangle=error.native)
    return AffineUVCertificate(not over_limit, "uv_limit_exceeded" if over_limit else "certified",
                               len(source), len(native), len(source_edges), maxima, worst)


def _dense_barycentric(row, tolerance):
    weights = tuple(map(_rational, row))
    total = sum(weights)
    if len(weights) != 3 or min(weights) < 0 or total <= 0 or abs(total - 1) > tolerance:
        raise ValueError("Each corner needs nonnegative barycentric weights with unit sum.")
    return tuple(weight / total for weight in weights), abs(total - 1)


def _prepare_cover(source, prepared, prepared_origins, reversed_owners, tolerance, checkpoint):
    by_original = [[] for _ in source]
    charts, corrections, raw_identity = [], [], {}
    if len(prepared) != len(prepared_origins):
        raise ValueError("Each prepared triangle needs its original chart.")
    for i, (tri, (owner, corners)) in enumerate(zip(prepared, prepared_origins, strict=True)):
        if checkpoint is not None and i % 128 == 0:
            checkpoint()
        owner = _identifier(owner)
        if owner >= len(source):
            raise _Uncertified("unknown_prepared_owner", native=i)
        chart, adjustment = zip(*(_dense_barycentric(bary, tolerance) for bary in corners), strict=True)
        if len(chart) != 3:
            raise ValueError("Each prepared triangle needs three chart corners.")
        determinant = _signed_area(*chart)
        reverse = owner in reversed_owners
        if determinant == 0 or (determinant < 0) != reverse:
            raise _Uncertified("unexpected_prepared_winding", owner, i)
        for vertex, bary in zip(tri, chart, strict=True):
            identity = _corner_key(source[owner], bary)
            if raw_identity.setdefault(vertex, identity) != identity:
                raise _Uncertified("welded_different_source_vertices", owner, i)
        by_original[owner].append((i, tri[::-1], chart[::-1]) if reverse else (i, tri, chart))
        charts.append((owner, chart, determinant))
        corrections.extend(adjustment)
    for owner, children in enumerate(by_original):
        if checkpoint is not None:
            checkpoint()
        if not children:
            raise _Uncertified("missing_prepared_owner", owner)
        position_by_vertex, vertex_by_position = {}, {}
        for child, vertices, chart in children:
            for vertex, position in zip(vertices, chart, strict=True):
                if (position_by_vertex.setdefault(vertex, position) != position
                        or vertex_by_position.setdefault(position, vertex) != vertex):
                    raise _Uncertified("ambiguous_prepared_position", owner, child)
        _cover_boundaries(owner, children)
    return charts, max(corrections, default=Fraction())


def _local_weights(point, chart, determinant, tolerance):
    a, b, c = chart
    second = _signed_area(a, point, c) / determinant
    third = _signed_area(a, b, point) / determinant
    weights = (1 - second - third, second, third)
    if min(weights) < -tolerance:
        return None
    positive = tuple(weight if weight > tolerance else 0 for weight in weights)
    total = sum(positive)
    return tuple(weight / total for weight in positive) if total else None


def _prepared_uv_set(uv_set, charts):
    source_coords, source_corners, native_coords, native_corners, resolution, tiled = uv_set
    coords, corner_rows, known = [], [], {}
    for owner, chart, _ in charts:
        corners = source_corners[owner]
        if corners is None:
            corner_rows.append(None)
            continue
        uv_row = []
        for bary in chart:
            identity = _corner_key(corners, bary)
            if identity not in known:
                known[identity] = len(coords)
                coords.append(tuple(sum(source_coords[uv][axis] * weight for uv, weight in identity)
                                    for axis in (0, 1)))
            uv_row.append(known[identity])
        corner_rows.append(uv_row)
    return IndexedUVSet(coords, corner_rows, native_coords, native_corners, resolution, tiled)


def certify_repaired_affine_uv_cover(source_triangles, prepared_triangles, prepared_origins,
                                     native_triangles, native_prepared_owners, native_raw_corners,
                                     uv_sets, source_materials, native_materials, *,
                                     uv_limit_texels, barycentric_roundoff=0,
                                     reversed_source_owners=(), verify_reconstructed_corner=None,
                                     checkpoint=None):
    """Certify a raw-to-prepared partition and a welded prepared-to-result cover.

    Each prepared native triangle has a (raw owner ID, three dense original
    barycentric rows) descriptor in its prepared winding. Each final native
    triangle has a prepared owner ID and three raw barycentric corner rows in
    actual output winding. Known raw owners reversed by repair must be listed
    explicitly. UV and material inputs use the raw and final native layouts.

    The host supplies authoritative prepared indices (including the intended
    fan splits), original chart/cut incidence, and source correspondence bound
    to actual evaluated geometry. The raw proof is per owner because separate
    prepared fan sides may have coincident original edges. The final proof
    checks all indexed incidence on the independently supplied prepared mesh.

    Optional barycentric_roundoff bounds the exact L1 correction per raw row.
    It also caps projected simplex and shared-vertex discrepancies. After
    correcting only within that explicit budget, every edge/cover proof and
    UV bound is exact on the reconstructed partition. The host must verify
    evaluated positions against this reconstruction within its shape limit.
    For changed rows `verify_reconstructed_corner(native_id, corner, raw_owner,
    raw_weights)` can bind the exact corrected weights to an evaluated point.
    A false result rejects the cover.
    """
    try:
        source = tuple(map(_triangle, source_triangles))
        prepared = tuple(map(_triangle, prepared_triangles))
        originals = tuple(prepared_origins)
        native = tuple(map(_triangle, native_triangles))
        owners = tuple(map(_identifier, native_prepared_owners))
        raw_corners = tuple(native_raw_corners)
        materials = tuple(source_materials)
        reverse = set(map(_identifier, reversed_source_owners))
        tolerance = _rational(barycentric_roundoff)
        if (not source or not prepared or not native or not 0 <= tolerance < Fraction(1, 3)
                or len(materials) != len(source) or len(owners) != len(native) or len(raw_corners) != len(native)
                or any(owner >= len(source) for owner in reverse)):
            return AffineUVCertificate(False, "invalid_inputs")
        checked_uvs = {name: _read_uv_set(uv, len(source), len(native)) for name, uv in uv_sets.items()}
    except (AttributeError, TypeError, ValueError, OverflowError):
        return AffineUVCertificate(False, "invalid_inputs")

    try:
        charts, max_correction = _prepare_cover(source, prepared, originals, reverse, tolerance, checkpoint)
        provenance = {}
        for i, (vertices, owner, corners) in enumerate(zip(native, owners, raw_corners, strict=True)):
            if checkpoint is not None and i % 128 == 0:
                checkpoint()
            if owner >= len(prepared):
                raise _Uncertified("unknown_prepared_owner", native=i)
            raw_owner, chart, determinant = charts[owner]
            for corner, (vertex, row) in enumerate(zip(vertices, corners, strict=True)):
                weights, adjustment = _dense_barycentric(row, tolerance)
                local = _local_weights(weights, chart, determinant, tolerance)
                if local is None:
                    raise _Uncertified("corner_outside_prepared_owner", raw_owner, i)
                candidate = {v: w for v, w in zip(prepared[owner], local, strict=True) if w}
                existing = provenance.setdefault(vertex, candidate)
                correction = sum(abs(existing.get(v, 0) - candidate.get(v, 0)) for v in existing.keys() | candidate.keys())
                if correction > tolerance or any(v not in prepared[owner] for v in existing):
                    raise _Uncertified("inconsistent_repaired_vertex", raw_owner, i)
                actual_raw = tuple(sum(existing.get(v, 0) * bary[axis]
                                       for v, bary in zip(prepared[owner], chart, strict=True)) for axis in range(3))
                raw_correction = adjustment + sum(abs(a - b) for a, b in zip(weights, actual_raw, strict=True))
                if raw_correction > tolerance:
                    raise _Uncertified("barycentric_roundoff_exceeded", raw_owner, i)
                if (raw_correction and verify_reconstructed_corner is not None
                        and not verify_reconstructed_corner(i, corner, raw_owner, actual_raw)):
                    raise _Uncertified("reconstructed_corner_did_not_match", raw_owner, i)
                max_correction = max(max_correction, raw_correction)

        prepared_uvs = {name: _prepared_uv_set(uv, charts) for name, uv in checked_uvs.items()}
        result = certify_affine_uv_cover(prepared, native, owners, {v: tuple(w.items()) for v, w in provenance.items()},
                                          prepared_uvs, [materials[owner] for owner, _, _ in charts], native_materials,
                                          uv_limit_texels=uv_limit_texels, checkpoint=checkpoint)
    except _Uncertified as error:
        return AffineUVCertificate(False, error.reason, len(source), len(native),
                                   failure_source_triangle=error.source, failure_native_triangle=error.native,
                                   prepared_triangle_count=len(prepared))
    except (TypeError, ValueError, OverflowError):
        return AffineUVCertificate(False, "invalid_inputs", len(source), len(native),
                                   prepared_triangle_count=len(prepared))
    failure = result.failure_source_triangle
    return replace(result, source_triangle_count=len(source), prepared_triangle_count=len(prepared),
                   failure_source_triangle=charts[failure][0] if failure is not None else None,
                   max_barycentric_correction=_upper_norm((max_correction, 0), max_correction ** 2))
