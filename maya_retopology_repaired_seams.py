"""Exact cut coverage on original face pairs selected by indexed fan repair."""

from collections import defaultdict
from dataclasses import dataclass
from math import fsum, isfinite


_PARAMETER_EPSILON = 2e-15


def _near(first, second):
    return abs(first - second) <= _PARAMETER_EPSILON


def _edge_uses(polygons):
    result = defaultdict(list)
    for face, polygon in enumerate(polygons):
        for a, b in zip(polygon, polygon[1:] + polygon[:1]):
            result[tuple(sorted((a, b)))].append(face)
    return result


@dataclass(frozen=True)
class RepairedFanEdge:
    vertices: tuple
    support: tuple
    owners: tuple
    triangles: tuple
    parameters: tuple


def repaired_fan_edges(original_polygons, raw_triangles, raw_faces, canonical_indices,
                       repaired_triangles, provenance):
    """Find the two exact original sides at every repaired nonmanifold fan edge."""
    raw_uses = _edge_uses(original_polygons)
    ambiguous = {edge: set(faces) for edge, faces in raw_uses.items() if len(faces) > 2}
    if not ambiguous:
        return ()
    candidates = []
    for vertices, prepared in _edge_uses(repaired_triangles).items():
        if len(prepared) != 2:
            continue
        rows = []
        for face in prepared:
            raw, weights = provenance[face]
            raw_triangle = raw_triangles[raw]
            weights = tuple(weights[repaired_triangles[face].index(v)] for v in vertices)
            support = tuple(sorted(v for i, v in enumerate(raw_triangle) if any(row[i] > 0. for row in weights)))
            owner = raw_faces[raw]
            if support not in ambiguous or owner not in ambiguous[support]:
                break
            parameters = tuple(row[raw_triangle.index(support[1])] for row in weights)
            rows.append((support, owner, canonical_indices[raw], parameters))
        if len(rows) != 2:
            continue
        (support, first, first_triangle, start), (other, second, second_triangle, end) = rows
        if (first == second or support != other or _near(*start)
                or not all(_near(a, b) for a, b in zip(start, end, strict=True))):
            continue
        if start[0] > start[1]:
            vertices, start = vertices[::-1], start[::-1]
        candidates.append(RepairedFanEdge(vertices, support, (first, second),
                                          (first_triangle, second_triangle), start))
    return tuple(candidates)


@dataclass(frozen=True)
class FanCutCoverage:
    source: frozenset
    target: frozenset
    missing: frozenset


def fan_uv_readback(original_triangles, source_uv_rows, source_coordinates, polygons, result_uv_rows,
                    result_coordinates, exact_corners, verify_registered_face, matches_storage):
    """Read side UV values and ID aliases against registered original corner bases."""
    by_id, by_vertex = defaultdict(list), defaultdict(list)
    for face, (polygon, ids) in enumerate(zip(polygons, result_uv_rows, strict=True)):
        for corner, (vertex, uv) in enumerate(zip(polygon, ids, strict=True) if ids else ()):
            occurrence = face, corner
            by_id[uv].append(occurrence)
            by_vertex[vertex].append(occurrence)

    def source_ids(triangle, support):
        ids = source_uv_rows[triangle]
        return tuple(ids[original_triangles[triangle].index(v)] for v in support) if ids else ()

    registered, signatures = {}, {}

    def corner_row(face, corner):
        key = face, corner
        if key in signatures:
            return signatures[key]
        samples = exact_corners.get(face)
        if face not in registered:
            registered[face] = verify_registered_face(face, samples) is not None
        if not registered[face]:
            return None
        triangle, weights = samples[corner]
        totals = defaultdict(list)
        for uv, weight in zip(source_uv_rows[triangle], weights):
            if weight > 0.:
                totals[uv].append(weight)
        signature = tuple((uv, fsum(parts)) for uv, parts in sorted(totals.items()))
        signatures[key] = signature
        return signature

    def same_basis(first, second):
        return second is not None and len(first) == len(second) and all(
            a[0] == b[0] and _near(a[1], b[1]) for a, b in zip(first, second))

    def check(face, edge, triangle):
        ids = result_uv_rows[face]
        if not ids or not source_uv_rows[triangle]:
            return not ids and not source_uv_rows[triangle]
        for vertex in edge:
            corner = polygons[face].index(vertex)
            uv = ids[corner]
            signature = corner_row(face, corner)
            if not signature:
                return False
            expected = tuple(fsum(source_coordinates[index][axis] * weight for index, weight in signature)
                             for axis in range(2))
            if not matches_storage(expected, result_coordinates[uv]):
                return False
            if any(not same_basis(signature, corner_row(other_face, other_corner))
                   for other_face, other_corner in by_id[uv]):
                return False
            if any(result_uv_rows[other_face][other_corner] != uv
                   and same_basis(signature, corner_row(other_face, other_corner))
                   for other_face, other_corner in by_vertex[vertex]):
                return False
        return True

    return source_ids, check


def certify_fan_cuts(fan_edges, target_cuts, parents, source_materials, target_materials, *,
                     uv_endpoint_ids=None, verify_uv_side=None, exact_triangle_by_face):
    """Prove complete welded spans against concrete repaired incidence pairs.

    The supplied child parents must have passed source-scope and stored-corner
    checks for both target faces. An optional UV verifier reads actual endpoint
    assignments on each of the expected source triangle sides.
    """
    if (uv_endpoint_ids is None) != (verify_uv_side is None):
        raise ValueError("UV cuts require both original UV identities and target readback.")
    expected = set()
    by_support = defaultdict(list)
    for parent in fan_edges:
        if uv_endpoint_ids is None:
            a, b = parent.owners
            is_cut = source_materials[a] != source_materials[b]
        else:
            a, b = parent.triangles
            is_cut = uv_endpoint_ids(a, parent.support) != uv_endpoint_ids(b, parent.support)
        if is_cut:
            expected.add(parent)
            by_support[parent.support, tuple(sorted(parent.owners))].append(parent)

    spans = defaultdict(list)
    for edge, faces in target_cuts.items():
        record = parents.get(edge)
        if record is None:
            continue
        support, owners, parameters = record
        if not all(isfinite(p) for p in parameters):
            continue
        start, end = parameters
        a, b = edge
        if start > end:
            start, end, a, b = end, start, b, a
        if _near(start, end):
            continue
        for parent in by_support.get((support, tuple(sorted(owners))), ()):
            low, high = parent.parameters
            if start < low - _PARAMETER_EPSILON or end > high + _PARAMETER_EPSILON:
                continue
            original_sides = dict(zip(parent.owners, parent.triangles, strict=True))
            if all(exact_triangle_by_face.get(face) == original_sides[owner]
                   and target_materials[face] == source_materials[owner]
                   and (verify_uv_side is None or verify_uv_side(face, edge, original_sides[owner]))
                   for face, owner in zip(faces, owners, strict=True)):
                spans[parent].append((start, end, a, b, edge))
                break

    proven, endpoint_vertices, target_vertices = {}, defaultdict(set), defaultdict(set)
    for parent, pieces in spans.items():
        pieces.sort()
        if (_near(pieces[0][0], parent.parameters[0]) and _near(pieces[-1][1], parent.parameters[1])
                and all(_near(a[1], b[0]) and a[3] == b[2] for a, b in zip(pieces, pieces[1:]))):
            anchors = tuple(zip(parent.vertices, (pieces[0][2], pieces[-1][3]), strict=True))
            proven[parent] = anchors, {piece[-1] for piece in pieces}
            for original, result in anchors:
                endpoint_vertices[original].add(result)
                target_vertices[result].add(original)

    source, target = set(), set()
    for parent, (anchors, children) in proven.items():
        if all(len(endpoint_vertices[a]) == len(target_vertices[b]) == 1 for a, b in anchors):
            source.add(parent)
            target.update(children)
    return FanCutCoverage(frozenset(tuple(sorted(parent.vertices)) for parent in source),
                          frozenset(target),
                          frozenset(tuple(sorted(parent.vertices)) for parent in expected - source))
