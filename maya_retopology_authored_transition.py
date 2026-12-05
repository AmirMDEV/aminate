"""Plan sparse all-quad transitions between authored odd faces."""

from collections import Counter, defaultdict, deque
from dataclasses import dataclass
from functools import cache
from itertools import combinations
from math import dist, fsum, hypot, isfinite, sqrt

from aminate_bend_mesh import _cross, _dot, _edge, _subtract
from maya_retopology_chart_lattice import _polar_cell
from maya_retopology_global_flow import _face_area
from maya_retopology_global_transfer import _edge_uses, _indexed_sheets
from maya_retopology_indexed_surface import _material_chart
from maya_retopology_mixed_feature_flow import _native_partition, _oriented


_EXACT_TERMINAL_LIMIT = 12
_MIN_DEFAULT_EDITED_FACES = 256
_MAX_DEFAULT_EDITED_FACES = 512
_RIM_TERMINAL = -1


@dataclass(frozen=True)
class AuthoredTransition:
    source_faces: tuple
    polygons: tuple
    owners: tuple
    corner_charts: tuple
    added_vertices: tuple
    edited_faces: tuple
    split_edges: tuple
    source_vertices: int


def _sides(face):
    return tuple(_edge(a, b) for a, b in zip(face, face[1:] + face[:1]))


def _valid_shape(points):
    length = max(dist(a, b) for a, b in combinations(points, 2))
    normals = {ids: _cross(_subtract(points[ids[1]], points[ids[0]]), _subtract(points[ids[2]], points[ids[0]]))
               for ids in combinations(range(len(points)), 3)}
    return (all(_dot(normal, normal) > length ** 4 * 1e-12 for normal in normals.values())
            and (len(points) == 3 or (_dot(normals[0, 1, 2], normals[0, 2, 3]) > 0.
                                     and _dot(normals[0, 1, 3], normals[1, 2, 3]) > 0.)))


def _parity_graph(faces, points, edges, odd, allowed_rim, protected):
    suitable = {i for i, face in enumerate(faces) if _valid_shape([points[v] for v in face])}
    if not set(odd) <= suitable:
        raise ValueError("An odd source face is collapsed.")
    adjacent, rim = defaultdict(list), {}
    for edge, uses in edges.items():
        faces_using = [row[0] for row in uses]
        if edge in protected or any(face not in suitable for face in faces_using):
            continue
        if len(uses) == 2:
            a, b = faces_using
            adjacent[a].append((b, edge))
            adjacent[b].append((a, edge))
        elif edge in allowed_rim:
            rim.setdefault(faces_using[0], edge)
    return {face: tuple(sorted(neighbors)) for face, neighbors in adjacent.items()}, rim


def _route_visits(first, adjacent, previous):
    previous[first] = None
    pending = deque([(first, 0)])
    while pending:
        face, steps = pending.popleft()
        yield face, steps
        for neighbor, edge in adjacent.get(face, ()):
            if neighbor not in previous:
                previous[neighbor] = face, edge
                pending.append((neighbor, steps + 1))


def _path_edges(destination, previous):
    edges = []
    while previous[destination] is not None:
        destination, edge = previous[destination]
        edges.append(edge)
    return tuple(edges)


def _eligible_components(odd, adjacent, rim):
    remaining = set(odd)
    while remaining:
        first = min(remaining)
        connected = {face for face, _ in _route_visits(first, adjacent, {})}
        terminals = tuple(sorted(remaining & connected))
        openings = {face: rim[face] for face in connected & rim.keys()}
        remaining.difference_update(terminals)
        yield terminals, openings


def _terminal_routes(odd, adjacent, rim, *, exact):
    """Shortest indexed routes and nearest authorized open boundary for each terminal."""
    routes = {}
    for i, first in enumerate(odd):
        targets = set(odd[i + 1:])
        find_rim = bool(rim)
        if not targets and not find_rim:
            continue
        previous = {}
        for face, steps in _route_visits(first, adjacent, previous):
            if face in targets:
                pair = first, face
                path = tuple(sorted(_path_edges(face, previous))) if exact else pair
                routes[pair] = steps, path, face
                targets.remove(face)
            if find_rim and face in rim:
                pair = first, _RIM_TERMINAL
                path = tuple(sorted((*_path_edges(face, previous), rim[face]))) if exact else pair
                routes[pair] = steps + 1, path, face
                find_rim = False
            if not targets and not find_rim:
                break
    return routes


def _minimum_matching(odd, routes):
    @cache
    def match(left):
        if not left:
            return 0, (), ()
        first, *remaining = left
        best = []
        for other in (*remaining, _RIM_TERMINAL):
            pair = first, other
            if pair not in routes:
                continue
            rest = match(tuple(face for face in remaining if face != other))
            if rest is not None:
                cost, tie, _ = routes[pair]
                best.append((cost + rest[0], (tie, *rest[1]), (pair, *rest[2])))
        return min(best, default=None)

    return match(odd)


def _bounded_matching(odd, routes):
    """Pair the nearest terminals and improve exchanges of at most four ends."""
    available, pairs = set(odd), []
    for first, second in sorted(routes, key=lambda pair: (routes[pair][0], pair)):
        if first not in available or (second != _RIM_TERMINAL and second not in available):
            continue
        available.discard(first)
        available.discard(second)
        pairs.append((first, second))
    if available:
        raise ValueError("No suitable parity paths join the odd faces or an allowed open boundary.")

    # The distance closure of each eligible component is complete. A nearest
    # pairing therefore balances all terminals in an even closed component,
    # and the optional rim can absorb parity separately in open components.
    for _ in range(4):
        changed = False
        for left, right in combinations(tuple(pairs), 2):
            if left not in pairs or right not in pairs:
                continue
            terminals = tuple(sorted(set((*left, *right)) - {_RIM_TERMINAL}))
            option = _minimum_matching(terminals, routes)
            if option[0] >= routes[left][0] + routes[right][0]:
                continue
            pairs.remove(left)
            pairs.remove(right)
            pairs.extend(option[2])
            changed = True
        if not changed:
            break
    return pairs


def _least_split_edges(faces, points, edges, odd, allowed_rim, protected):
    adjacent, rim = _parity_graph(faces, points, edges, odd, allowed_rim, protected)
    components = tuple(_eligible_components(odd, adjacent, rim))
    unbalanced = [terminals for terminals, openings in components if len(terminals) % 2 and not openings]
    if unbalanced:
        first = unbalanced[0]
        raise ValueError(
            f"No suitable parity paths: {len(unbalanced)} admissible component(s) have an odd number of "
            f"triangles and no allowed open boundary (first: {len(first)} triangle(s), source face {first[0]}).")

    selected, exact = set(), True
    for terminals, openings in components:
        small = len(terminals) <= _EXACT_TERMINAL_LIMIT
        routes = _terminal_routes(terminals, adjacent, openings, exact=small)
        if small:
            for path in _minimum_matching(terminals, routes)[1]:
                selected.symmetric_difference_update(path)
        else:
            exact = False
            for pair in _bounded_matching(terminals, routes):
                first, other = pair
                _, _, destination = routes[pair]
                previous = {}
                for face, _ in _route_visits(first, adjacent, previous):
                    if face == destination:
                        selected.symmetric_difference_update(_path_edges(destination, previous))
                        if other == _RIM_TERMINAL:
                            selected.symmetric_difference_update((openings[destination],))
                        break
    return tuple(sorted(selected)), exact


def _mean(rows):
    return tuple(fsum(axis) / len(rows) for axis in zip(*rows))


def _sector_quads(v, coords, middle, allocate):
    """Fill a triangle with either one or three bisected source edges."""
    if len(middle) == 3:
        centre = allocate(_mean(coords))
        return [(v[i], middle[i], centre, middle[(i - 1) % 3]) for i in range(3)]
    i, = middle
    order, _, inner = _polar_cell((0, 1, 2), _edge(i, (i + 1) % 3))
    a, b, c = (v[j] for j in order)
    outer = a, middle[i], b, c
    inside = tuple(allocate(tuple(fsum(w * p[axis] for w, p in zip(weights, coords)) for axis in range(2)))
                   for weights in inner)
    return [(outer[i], outer[(i + 1) % 4], inside[(i + 1) % 4], inside[i]) for i in range(4)] + [inside]


def _radial_splits(exterior):
    for count in range(5):
        for chosen in combinations(range(4), count):
            if all((int(i in exterior) + int(i in chosen) + int((i + 1) % 4 in chosen)) % 2
                   for i in range(4)):
                return chosen
    raise ValueError("An authored quad transition has invalid cut parity.")


def plan_authored_transitions(points, faces, *, protected_edges=(), static_boundary_edges=(), max_edited_faces=None):
    """Balance source face parity and keep every unaffected source quad literal.

    The default allows 2.5% of the authored faces, with a 256-face floor and a
    512-face ceiling to bound terminal search and generated transition density.
    An explicit max_edited_faces remains the caller's hard limit.
    """
    faces = tuple(map(tuple, faces))
    if set(map(len, faces)) != {3, 4}:
        raise ValueError("Sparse transitions require a mixed mesh of authored quads and triangles.")
    if max_edited_faces is None:
        max_edited_faces = min(_MAX_DEFAULT_EDITED_FACES, max(_MIN_DEFAULT_EDITED_FACES, len(faces) // 40))
    odd = tuple(i for i, face in enumerate(faces) if len(face) == 3)
    if len(odd) > max(max_edited_faces, _EXACT_TERMINAL_LIMIT):
        raise ValueError(f"The {len(odd)} odd faces alone exceed the sparse budget of {max_edited_faces} faces.")
    if any(len(set(face)) != len(face) or any(not 0 <= v < len(points) for v in face) for face in faces):
        raise ValueError("The original indexed faces contain invalid vertex IDs.")
    _indexed_sheets(faces)
    edges = _edge_uses(faces)
    rims = set(static_boundary_edges)
    if any(len(edges.get(edge, ())) != 1 for edge in rims):
        raise ValueError("Only indexed physical boundary edges may absorb static transition parity.")
    split, exact = _least_split_edges(faces, points, edges, odd, rims, set(protected_edges))
    edited = {row[0] for edge in split for row in edges[edge]}
    if len(edited) > max_edited_faces:
        quality = "The minimum" if exact else "Bounded"
        raise ValueError(f"{quality} parity paths affect {len(edited)} faces, above the sparse budget of "
                         f"{max_edited_faces} faces.")
    split_set = set(split)
    if any((len(face) + sum(edge in split_set for edge in _sides(face))) % 2 for face in faces):
        raise ValueError("The selected source edges do not balance every authored face.")

    edge_ids = {edge: len(points) + i for i, edge in enumerate(split)}
    added = [None] * len(split)
    polygons, owners, charts = [], [], []
    for owner, face in enumerate(faces):
        coords = _material_chart(len(face))
        if owner not in edited:
            polygons.append(face)
            owners.append(owner)
            charts.append(coords)
            continue
        by_vertex = dict(zip(face, coords))

        def allocate(uv):
            v = len(points) + len(added)
            by_vertex[v] = uv
            added.append((owner, uv))
            return v

        exterior = {}
        for i, edge in enumerate(_sides(face)):
            if edge in edge_ids:
                v = exterior[i] = edge_ids[edge]
                uv = by_vertex[v] = _mean((coords[i], coords[(i + 1) % len(face)]))
                if added[v - len(points)] is None:
                    added[v - len(points)] = owner, uv
        if len(face) == 3:
            children = _sector_quads(face, coords, exterior, allocate)
        else:
            centre = allocate((.5, .5))
            radial = {i: allocate(_mean((coords[i], (.5, .5)))) for i in _radial_splits(exterior)}
            children = []
            for i, a in enumerate(face):
                j = (i + 1) % 4
                sector = a, face[j], centre
                mids = {k: table[index] for k, (table, index) in enumerate(((exterior, i), (radial, j), (radial, i)))
                        if index in table}
                children.extend(_sector_quads(sector, tuple(by_vertex[v] for v in sector), mids, allocate))
        for polygon in children:
            polygons.append(tuple(polygon))
            owners.append(owner)
            charts.append(tuple(by_vertex[v] for v in polygon))
    plan = AuthoredTransition(faces, tuple(polygons), tuple(owners), tuple(charts), tuple(added),
                              tuple(sorted(edited)), split, len(points))
    _indexed_sheets(plan.polygons)
    _verify_partitions(plan)
    return plan


def _turn(a, b, c):
    return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])


def _verify_partitions(plan):
    edited = set(plan.edited_faces)
    totals = defaultdict(float)
    for polygon, face, chart in zip(plan.polygons, plan.owners, plan.corner_charts, strict=True):
        if face not in edited:
            if polygon != plan.source_faces[face]:
                raise ValueError("An unaffected authored quad changed.")
            continue
        if any(_turn(chart[i - 2], chart[i - 1], chart[i]) <= 1e-12 for i in range(4)):
            raise ValueError("A seam transition is not strictly convex.")
        if len(plan.source_faces[face]) == 4:
            for separation in ([u - v for u, v in chart], [u + v - 1. for u, v in chart]):
                if min(separation) < -1e-12 and max(separation) > 1e-12:
                    raise ValueError("A child quad crosses a possible native source diagonal.")
        totals[face] += (_turn(*chart[:3]) + _turn(chart[0], *chart[2:])) / 2.
    if (totals.keys() != edited
            or any(abs(area - (len(plan.source_faces[face]) - 2) * .5) > 1e-12 for face, area in totals.items())):
        raise ValueError("The generated quads do not cover their source charts.")


def verify_native_transition(plan, source_native, result_native):
    """Confirm observed child partitions and literal unchanged native source triangles."""
    if len(source_native) != len(plan.source_faces) or len(result_native) != len(plan.polygons):
        raise ValueError("Observed native triangle counts are incompatible with the plan.")
    edited = set(plan.edited_faces)
    for face, triangles in enumerate(source_native):
        if not _native_partition(plan.source_faces[face], triangles):
            raise ValueError(f"The source changed its native partition on face {face}.")
    for i, (face, polygon, triangles) in enumerate(zip(plan.owners, plan.polygons, result_native, strict=True)):
        if not _native_partition(polygon, triangles):
            raise ValueError(f"Result face {i} has no oriented native partition.")
        if face not in edited and Counter(map(_oriented, triangles)) != Counter(map(_oriented, source_native[face])):
            raise ValueError(f"Maya chose a different native diagonal on retained source face {face}.")


def measure_authored_shape(plan, source_points, result_points, source_native, result_native, weights, span,
                           checkpoint=None):
    """Integrate squared affine correspondence error over the verified source partition."""
    if not isfinite(span) or span <= 0.:
        raise ValueError("The authored transition has no finite source diagonal.")
    edited = set(plan.edited_faces)
    peak = 0.
    areas, squared_integrals = [], []
    for index, (owner, polygon, triangles, rows) in enumerate(
            zip(plan.owners, plan.polygons, result_native, weights, strict=True)):
        if checkpoint and index % 128 == 0:
            checkpoint("Measuring displacement over the verified native surface…")
        if owner in edited:
            original = [source_points[vertex] for vertex in plan.source_faces[owner]]
            reference = [tuple(fsum(point[axis] * weight for point, weight in zip(original, row, strict=True))
                               for axis in range(3)) for row in rows]
        else:
            reference = [source_points[vertex] for vertex in polygon]
        corners = dict(zip(polygon, reference, strict=True))
        displacement = {vertex: _subtract(result_points[vertex], point) for vertex, point in corners.items()}
        magnitudes = [hypot(*delta) for delta in displacement.values()]
        if not all(map(isfinite, magnitudes)):
            raise ValueError("An authored transition corner has nonfinite displacement.")
        corner_peak = max(magnitudes)
        peak = max(peak, corner_peak)
        for triangle in triangles:
            area = _face_area(corners, triangle)
            areas.append(area)
            if corner_peak:
                deltas = [displacement[vertex] for vertex in triangle]
                summed = tuple(fsum(axis) for axis in zip(*deltas))
                # On a triangle the mean barycentric square is 1/6 and each
                # cross product of two distinct barycentric coordinates is 1/12.
                mean_square = (fsum(_dot(delta, delta) for delta in deltas) + _dot(summed, summed)) / 12.
                squared_integrals.append(area * mean_square)
    area = fsum(areas)
    integral = fsum(squared_integrals)
    if not isfinite(area) or area <= 0. or not isfinite(integral):
        raise ValueError("The authored transition has no finite source-area RMS measurement.")
    rms = sqrt(integral / area)
    return dict(method="native_authored_affine_correspondence",
                source_diagonal_world=span, rms_distance_world=rms, rms_fraction_of_diagonal=rms / span,
                rms_basis="source_area_weighted_affine_correspondence",
                certified_upper_distance_world=peak, certified_upper_fraction_of_diagonal=peak / span,
                continuous_maximum_certified=True, source_area_covered_world=area,
                covered_source_native_triangles=sum(map(len, source_native)),
                covered_result_native_triangles=len(areas))


def _weights(chart, diagonal, arity):
    u, v = chart
    if arity == 3:
        row = (1. - u - v, u, v)
    elif diagonal == 0:
        row = (1. - u, u - v, v, 0.) if u >= v else (1. - v, 0., u, v - u)
    else:
        row = (1. - u - v, u, 0., v) if u + v <= 1. else (0., 1. - v, u + v - 1., 1. - u)
    return tuple(max(value, 0.) for value in row)


def evaluate_authored_transitions(plan, points, native_faces, *, uv_sets=None):
    """Evaluate original face weights and UV side assignments on the current source split."""
    if len(points) != plan.source_vertices or len(native_faces) != len(plan.source_faces):
        raise ValueError("The evaluated source topology is incompatible with the saved transition.")
    diagonal = {}
    for face in plan.edited_faces:
        ring, triangles = plan.source_faces[face], native_faces[face]
        if not _native_partition(ring, triangles) or not _valid_shape([points[v] for v in ring]):
            raise ValueError(f"Evaluated source face {face} is folded, collapsed or no longer partitions.")
        if len(ring) == 4:
            shared = set(triangles[0]) & set(triangles[1])
            diagonal[face] = int(shared != {ring[0], ring[2]})

    def corner_weights(face, chart):
        return _weights(chart, diagonal.get(face), len(plan.source_faces[face]))

    vertices = list(points)
    for face, chart in plan.added_vertices:
        weights = corner_weights(face, chart)
        vertices.append(tuple(fsum(points[v][axis] * w for v, w in zip(plan.source_faces[face], weights))
                              for axis in range(3)))
    weights = tuple(tuple(corner_weights(face, chart) for chart in corners)
                    if face in diagonal or len(plan.source_faces[face]) == 3
                    else tuple(tuple(float(i == j) for i in range(4)) for j in range(4))
                    for face, corners in zip(plan.owners, plan.corner_charts))
    uv_rows = {}
    for name, (source_values, source_ids) in (uv_sets or {}).items():
        if len(source_ids) != len(plan.source_faces):
            raise ValueError(f"Incomplete face-corner indexing for {name}.")
        samples = []
        for face, corners in zip(plan.owners, weights):
            ids = source_ids[face]
            if len(ids) not in (0, len(plan.source_faces[face])):
                raise ValueError(f"Incomplete original UV corner assignment on face {face}.")
            samples.append(tuple(tuple(fsum(source_values[i][axis] * w for i, w in zip(ids, row))
                                       for axis in range(2)) for row in corners) if ids else ())
        uv_rows[name] = tuple(samples)
    return vertices, weights, uv_rows
