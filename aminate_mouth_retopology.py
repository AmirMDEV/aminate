"""Build a quad grid across a lip wall without carrying over its triangle edges."""

from collections import defaultdict
from heapq import heappop, heappush
from math import dist, sqrt

from aminate_bend_mesh import _cross, _dot, _edge, _subtract


def _annulus(triangles, blocked, rim, can_cross):
    incident = defaultdict(list)
    for face, tri in enumerate(triangles):
        for a, b in zip(tri, tri[1:] + tri[:1]):
            incident[_edge(a, b)].append((face, a, b))
    starts = {face for edge in rim for face, _, _ in incident[edge] if face not in blocked}
    if not starts:
        return
    faces = [min(starts)]
    seen = set(faces)
    for face in faces:
        tri = triangles[face]
        for a, b in zip(tri, tri[1:] + tri[:1]):
            edge = _edge(a, b)
            for neighbour, _, _ in incident[edge]:
                if neighbour not in seen and neighbour not in blocked and can_cross(face, neighbour, edge, None):
                    seen.add(neighbour)
                    faces.append(neighbour)
    if not starts <= seen:
        return
    patch = defaultdict(list)
    for face in faces:
        tri = triangles[face]
        for a, b in zip(tri, tri[1:] + tri[:1]):
            patch[_edge(a, b)].append((face, a, b))
    boundary = {edge: refs[0][1:] for edge, refs in patch.items() if len(refs) == 1}
    if not rim <= boundary.keys() or len(boundary) != 2 * len(rim):
        return
    if any(len(refs) > 2 or (len(refs) == 2 and
                             (refs[0][1:] != refs[1][1:][::-1] or
                              not can_cross(refs[0][0], refs[1][0], edge, None)))
           for edge, refs in patch.items()):
        return
    rings = []
    for edges in (rim, boundary.keys() - rim):
        following = dict(boundary[edge] for edge in edges)
        if len(following) != len(edges) or set(following) != set(following.values()):
            return
        ring = [min(following)]
        while following[ring[-1]] != ring[0]:
            ring.append(following[ring[-1]])
        if len(ring) != len(edges):
            return
        rings.append(ring)
    a, b = rings
    if set(a) & set(b):
        return
    return sorted(faces), patch, a, b[::-1]


def _cut_path(points, adjacency, start, end, blocked):
    distances = {start: 0.0}
    queue = [(0.0, start)]
    previous = {}
    while queue:
        cost, vertex = heappop(queue)
        if vertex == end:
            path = [end]
            while path[-1] != start:
                path.append(previous[path[-1]])
            return path[::-1]
        if cost != distances[vertex]:
            continue
        for other in adjacency[vertex] - blocked:
            new_cost = cost + dist(points[vertex], points[other])
            if new_cost < distances.get(other, float("inf")):
                distances[other] = new_cost
                previous[other] = vertex
                heappush(queue, (new_cost, other))


def _solve_coordinates(adjacency, pins):
    free = sorted(adjacency.keys() - pins.keys())
    index = {vertex: i for i, vertex in enumerate(free)}
    degree = [len(adjacency[v]) for v in free]
    neighbours = [[index[j] for j in sorted(adjacency[v]) if j in index] for v in free]
    coordinates = []
    for axis in range(2):
        result = [0.0] * len(free)
        residual = [sum(pins[j][axis] for j in sorted(adjacency[v]) if j in pins) for v in free]
        direction = [r / d for r, d in zip(residual, degree)]
        energy = _dot(residual, direction)
        for _ in range(min(len(free) * 2, 800)):
            if energy < 1e-20:
                break
            projected = [d * p - sum(direction[j] for j in row)
                         for d, p, row in zip(degree, direction, neighbours)]
            step = energy / _dot(direction, projected)
            result = [x + step * p for x, p in zip(result, direction)]
            residual = [r - step * q for r, q in zip(residual, projected)]
            scaled = [r / d for r, d in zip(residual, degree)]
            next_energy = _dot(residual, scaled)
            direction = [r + next_energy / energy * p for r, p in zip(scaled, direction)]
            energy = next_energy
        if energy > 1e-16:
            return
        coordinates.append(result)
    return pins | dict(zip(free, zip(*coordinates)))


def _unwrap(points, triangles, faces, incident, a, b, path):
    cuts = {_edge(i, j) for i, j in zip(path, path[1:])}
    parents = {3 * face + i: 3 * face + i for face in faces for i in range(3)}

    def root(i):
        while parents[i] != i:
            parents[i] = parents[parents[i]]
            i = parents[i]
        return i

    for edge, refs in incident.items():
        if edge not in cuts and len(refs) == 2:
            first, second = (ref[0] for ref in refs)
            for v in edge:
                parents[root(3 * first + triangles[first].index(v))] = root(3 * second + triangles[second].index(v))
    chart = {face: tuple(root(3 * face + i) for i in range(3)) for face in faces}
    split = defaultdict(set)
    adjacency = defaultdict(set)
    for face, tri in chart.items():
        for i, vertex in enumerate(tri):
            split[triangles[face][i]].add(vertex)
            adjacency[vertex].update(set(tri) - {vertex})
    if any(len(split[v]) != (2 if v in path else 1) for v in split):
        return
    first = [next((i for i in split[ring[0]] if adjacency[i] & split[ring[1]]), None)
             for ring in (a, b)]
    if None in first:
        return
    last = [next(iter(split[ring[0]] - {first[i]})) for i, ring in enumerate((a, b))]
    lengths = [0.0]
    for i, j in zip(path, path[1:]):
        lengths.append(lengths[-1] + dist(points[i], points[j]))
    if lengths[-1] <= 0:
        return
    pins = {}
    for side, endpoints in enumerate((first, last)):
        vertex = endpoints[0]
        pins[vertex] = (side, 0.0)
        for i, length in zip(path[1:], lengths[1:]):
            choices = (adjacency[vertex] & split[i]) - pins.keys()
            if len(choices) != 1:
                return
            vertex = choices.pop()
            pins[vertex] = (side, length / lengths[-1])
        if vertex != endpoints[1]:
            return
    for y, ring in enumerate((a, b)):
        for i, vertex in enumerate(ring[1:], 1):
            pins[next(iter(split[vertex]))] = (i / len(ring), y)
    coordinates = _solve_coordinates(adjacency, pins)
    if coordinates is not None:
        return {face: tuple(coordinates[v] for v in tri) for face, tri in chart.items()}


def _sampler(chart, points, triangles, uv_sample):
    bins = defaultdict(list)
    resolution = max(4, min(32, int(sqrt(len(chart)))))
    direction = None
    for face, (a, b, c) in chart.items():
        ax, ay = a
        bx, by = b[0] - ax, b[1] - ay
        cx, cy = c[0] - ax, c[1] - ay
        determinant = bx * cy - by * cx
        if abs(determinant) < 1e-12 or (direction is not None and determinant * direction < 0):
            return
        direction = determinant
        xs, ys = zip(a, b, c)
        for i in range(int(min(xs) * resolution), int(max(xs) * resolution) + 1):
            for j in range(int(min(ys) * resolution), int(max(ys) * resolution) + 1):
                bins[i, j].append((face, ax, ay, bx, by, cx, cy, determinant))

    def read(face, weights):
        position = tuple(_dot(weights, axis) for axis in zip(*(points[v] for v in triangles[face])))
        return (face, weights), position, uv_sample(face, weights)

    def sample(x, y):
        for face, ax, ay, bx, by, cx, cy, det in bins[int(x * resolution), int(y * resolution)]:
            beta = ((x - ax) * cy - (y - ay) * cx) / det
            gamma = (bx * (y - ay) - by * (x - ax)) / det
            weights = (1 - beta - gamma, beta, gamma)
            if min(weights) >= -1e-8:
                return read(face, weights)

    return sample, read, direction > 0


def _grid(points, triangles, incident, rings, rows, sampler, first_diagonals):
    sample, read, forward = sampler
    columns = 2 * len(rings[0])
    corners = []
    for row in range(rows + 1):
        for col in range(columns):
            if 0 < row < rows:
                item = sample(col / columns, row / rows)
                if item is None:
                    return
                corners.append((None, *item))
                continue
            ring = rings[bool(row)]
            a, b = ring[col // 2], ring[(col // 2 + 1) % len(ring)]
            edge = _edge(a, b)
            face = incident[edge][0][0]
            key = edge if col % 2 else (a,)
            barycentric = tuple((1.0 / len(key)) if v in key else 0.0 for v in triangles[face])
            corners.append((key, *read(face, barycentric)))
    quads = [
        (row * columns + col, row * columns + (col + 1) % columns,
         (row + 1) * columns + (col + 1) % columns, (row + 1) * columns + col)
        for row in range(rows) for col in range(columns)
    ]
    ordered = quads if forward else [quad[::-1] for quad in quads]
    diags = ([True] * len(quads) if first_diagonals is None else
             [first == forward for first in first_diagonals([[corners[v][2] for v in q] for q in ordered])])
    samples = {
        True: ((.7, .3, (.3, .4, .3, 0)), (.3, .7, (.3, 0, .3, .4))),
        False: ((.3, .3, (.4, .3, 0, .3)), (.7, .7, (0, .3, .4, .3))),
    }
    distorted = 0
    skinny = 0
    geometry_errors = []
    uv_errors = []
    for index, (quad, diagonal) in enumerate(zip(quads, diags)):
        row, col = divmod(index, columns)
        positions = [corners[v][2] for v in quad]
        edges = [_subtract(b, a) for a, b in zip(positions, positions[1:] + positions[:1])]
        lengths = [sqrt(_dot(edge, edge)) for edge in edges]
        if min(lengths) <= 1e-12:
            return
        distorted += any(abs(_dot(edges[i - 1], edges[i]) / (lengths[i - 1] * lengths[i])) > 0.8660254
                         for i in range(4))
        skinny += max(lengths) > 4 * min(lengths)
        quad_uvs = [corners[v][3] for v in quad]
        # Check the two triangles Maya will evaluate for this quad.
        for x, y, weights in samples[diagonal]:
            item = sample((col + x) / columns, (row + y) / rows)
            if item is None:
                return
            (face, _), position, uvs = item
            tri = [p for p, weight in zip(positions, weights) if weight]
            old = [points[v] for v in triangles[face]]
            dot = _dot(_cross(_subtract(tri[1], tri[0]), _subtract(tri[2], tri[0])),
                       _cross(_subtract(old[1], old[0]), _subtract(old[2], old[0])))
            if (dot if forward else -dot) <= 0:
                return
            geometry_errors.append(dist(position, tuple(_dot(weights, axis) for axis in zip(*positions))))
            for i, expected in enumerate(uvs):
                if expected:
                    uv_errors.append(dist(expected, tuple(_dot(weights, axis)
                                                          for axis in zip(*(uv[i] for uv in quad_uvs)))))
    diagonals = [(q[0], q[2]) if first else (q[1], q[3]) for q, first in zip(quads, diags)]
    return corners, ordered, diagonals, (distorted, skinny, max(geometry_errors), max(uv_errors, default=0.0))


def rebuild_mouth_wall(points, triangles, blocked, rim, can_cross, uv_sample, first_diagonals=None):
    """Return a verified annular grid and its source surface samples, if supported."""
    annulus = _annulus(triangles, blocked, rim, can_cross)
    if annulus is None:
        return
    faces, incident, a, b = annulus
    if not 4 <= len(a) <= 128 or len(faces) > 5000:
        return
    n = len(a)
    shift = min(range(n), key=lambda s: sum(dist(points[v], points[b[(i + s) % n]]) ** 2
                                            for i, v in enumerate(a)))
    b = b[shift:] + b[:shift]
    adjacency = defaultdict(set)
    for v, neighbour in incident:
        adjacency[v].add(neighbour)
        adjacency[neighbour].add(v)
    boundary = set(a) | set(b)
    scale = dist(*(tuple(f(axis) for axis in zip(*(points[v] for v in boundary))) for f in (min, max)))
    if scale <= 0:
        return
    best = None
    best_score = None
    # Spread trial cuts around the band. Moving the cut can eliminate pinching.
    trials = min(n, 64 if n <= 64 else 32)
    for trial in range(trials):
        phase = trial * n // trials
        path = _cut_path(points, adjacency, a[phase], b[phase], boundary - {a[phase], b[phase]})
        if path is None:
            continue
        rings = (a[phase:] + a[:phase], b[phase:] + b[:phase])
        chart = _unwrap(points, triangles, faces, incident, *rings, path)
        sampler = _sampler(chart, points, triangles, uv_sample) if chart is not None else None
        if sampler is None:
            continue
        rows = 6
        grid = _grid(points, triangles, incident, rings, rows, sampler, first_diagonals)
        if grid is None:
            continue
        corners, quads, diagonals, (distorted, skinny, error, uv_error) = grid
        if distorted > 0.05 * len(quads) or error > 0.03 * scale or uv_error > 0.002:
            continue
        score = (distorted, skinny, error, uv_error)
        if best_score is None or score < best_score:
            best_score = score
            best = (set(faces), corners, quads, diagonals, 2 * n, rows, score)
    return best
