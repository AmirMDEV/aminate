"""Intrinsic scalar fields for narrow bands of deformation loops.

Fields live on indexed mesh vertices. Separate sheets which happen to touch
in world space never acquire a connection through this calculation.
"""

from bisect import bisect_left
from collections import Counter, defaultdict
from heapq import heappop, heappush
from math import dist, inf, isfinite
from statistics import median

MARKED_BEND_LANDMARK = "marked_bend_annulus"


def _distances(graph, seeds):
    values = [inf] * len(graph)
    queue = []
    for vertex in seeds:
        values[vertex] = 0.0
        heappush(queue, (0.0, vertex))
    while queue:
        distance, vertex = heappop(queue)
        if distance != values[vertex]:
            continue
        for other, length in graph[vertex]:
            candidate = distance + length
            if candidate < values[other]:
                values[other] = candidate
                heappush(queue, (candidate, other))
    return values


def _levels(values, targets, window):
    """Prefer a neighbouring empty scalar interval to cutting through a vertex."""
    samples = sorted(set(values))
    levels = []
    for target in targets:
        begin = max(0, bisect_left(samples, target - window) - 1)
        end = min(len(samples) - 1, bisect_left(samples, target + window))
        best = None
        for index in range(begin, end):
            low, high = samples[index:index + 2]
            low, high = max(low, target - window), min(high, target + window)
            if low >= high:
                continue
            middle = (low + high) * 0.5
            score = (high - low, -abs(middle - target))
            if best is None or score > best[0]:
                best = score, middle
        if best is not None and (not levels or best[1] > levels[-1]):
            levels.append(best[1])
    return tuple(levels)


def _components(graph):
    remaining = {vertex for vertex, edges in enumerate(graph) if edges}
    while remaining:
        seed = min(remaining)
        walk, region = [seed], {seed}
        remaining.remove(seed)
        while walk:
            vertex = walk.pop()
            for other, _ in graph[vertex]:
                if other in remaining:
                    remaining.remove(other)
                    region.add(other)
                    walk.append(other)
        yield region


def _annulus_rim(edges):
    neighbors = defaultdict(set)
    for a, b in edges:
        if a == b:
            return None
        neighbors[a].add(b)
        neighbors[b].add(a)
    if len(neighbors) < 3 or len(edges) != len(neighbors) or any(len(row) != 2 for row in neighbors.values()):
        return None
    first = min(neighbors)
    previous, vertex = first, min(neighbors[first])
    count = 1
    while vertex != first:
        count += 1
        previous, vertex = vertex, next(iter(neighbors[vertex] - {previous}))
    return frozenset(neighbors) if count == len(neighbors) else None


def _marked_annulus(triangles, incidence, rim_edges, rims):
    boundary = {edge for edge, linked in incidence.items() if len(linked) == 1}
    if boundary != rim_edges or any(len(linked) > 2 for linked in incidence.values()):
        return False
    incident = defaultdict(set)
    for face, triangle in enumerate(triangles):
        for vertex in triangle:
            incident[vertex].add(face)
    if len(incident) - len(incidence) + len(triangles) != 0:
        return False
    fans = defaultdict(list)
    neighbors = [[] for _ in triangles]
    for (a, b), linked in incidence.items():
        if len(linked) == 2:
            left, right = linked
            # Two consistently wound triangles traverse their common side oppositely.
            if ((triangles[left][(triangles[left].index(a) + 1) % 3] == b)
                    == (triangles[right][(triangles[right].index(a) + 1) % 3] == b)):
                return False
            neighbors[left].append(right)
            neighbors[right].append(left)
            fans[a].append((left, right))
            fans[b].append((left, right))
    reached, pending = {0}, [0]
    while pending:
        for other in neighbors[pending.pop()]:
            if other not in reached:
                reached.add(other)
                pending.append(other)
    if len(reached) != len(triangles):
        return False
    for vertex, faces in incident.items():
        sides = defaultdict(set)
        for a, b in fans[vertex]:
            sides[a].add(b)
            sides[b].add(a)
        if len(fans[vertex]) != len(faces) - (vertex in rims):
            return False
        seed = min(faces)
        reached, pending = {seed}, [seed]
        while pending:
            for other in sides[pending.pop()] - reached:
                reached.add(other)
                pending.append(other)
        if reached != faces:
            return False
    return True


def build_marked_bend_field(points, triangles, polygon_ids, marked_polygons, rim_edges, *, checkpoint=None):
    """Propose three closed source contours from an artist-marked indexed annulus."""
    from maya_retopology_exact_band import _incidence, _level_cycles
    from maya_retopology_triangle_refinement import _FEATURE_EDGE_GAP

    scope = frozenset(marked_polygons)
    if len(rim_edges) != 2 or not scope or len(triangles) != len(polygon_ids):
        return None
    rim_edges = tuple(tuple(tuple(sorted(edge)) for edge in ring) for ring in rim_edges)
    rims = tuple(_annulus_rim(edges) for edges in rim_edges)
    if not all(rims) or not rims[0].isdisjoint(rims[1]):
        return None
    rims = tuple(sorted(rims, key=min))

    local, exterior = [], []
    owners = set()
    for index, (triangle, polygon) in enumerate(zip(triangles, polygon_ids, strict=True)):
        if checkpoint and index % 4096 == 0:
            checkpoint("Tracing support rows inside the marked bend zone…")
        if polygon in scope:
            if len(triangle) != 3 or len(set(triangle)) != 3 or not all(0 <= v < len(points) for v in triangle):
                return None
            local.append(tuple(triangle))
            owners.add(polygon)
        else:
            exterior.append(tuple(triangle))
    if owners != scope:
        return None
    incidence = _incidence(local)
    boundary = set().union(*rim_edges)
    if not _marked_annulus(local, incidence, boundary, rims[0] | rims[1]):
        return None

    graph = [[] for _ in points]
    for a, b in incidence:
        length = dist(points[a], points[b])
        if not isfinite(length) or length <= 0.:
            return None
        graph[a].append((b, length))
        graph[b].append((a, length))
    local_vertices = {vertex for edge in incidence for vertex in edge}
    d0, d1 = (_distances(graph, rim) for rim in rims)
    values = [0.] * len(points)
    for vertex in local_vertices:
        total = d0[vertex] + d1[vertex]
        if not isfinite(total) or total <= 0.:
            return None
        values[vertex] = d0[vertex] / total
    local_values = [values[vertex] for vertex in local_vertices]
    levels = _levels(local_values, (0.30, 0.50, 0.70), 0.04)
    if len(levels) != 3:
        return None

    paths, previous_crossings = [], {}
    for level in levels:
        cycles = tuple(_level_cycles(local, incidence, values, level, checkpoint))
        if len(cycles) != 1:
            return None
        cycle, = cycles
        crossings = {(a, b) for a, b in incidence if (values[a] < level) != (values[b] < level)}
        if {edge for edge, _, _ in cycle} != crossings:
            return None
        path = []
        for (a, b), _, _ in cycle:
            t = (level - values[a]) / (values[b] - values[a])
            if not _FEATURE_EDGE_GAP <= t <= 1. - _FEATURE_EDGE_GAP:
                return None
            if any(abs(t - previous) < _FEATURE_EDGE_GAP for previous in previous_crossings.get((a, b), ())):
                return None
            previous_crossings.setdefault((a, b), []).append(t)
            path.append(tuple((1. - t) * x + t * y for x, y in zip(points[a], points[b], strict=True)))
        if len(set(path)) != len(path):
            return None
        paths.append(tuple(path))

    # Extend each rim's scalar through its adjacent exterior before global
    # projection. Disconnected geometry cannot change any indexed crossing.
    outside_graph = [[] for _ in points]
    outside_edges = _incidence(exterior)
    if any(len(incidence[edge]) + len(linked) > 2 for edge, linked in outside_edges.items() if edge in incidence):
        return None
    interior = local_vertices - rims[0] - rims[1]
    for a, b in outside_edges:
        if a in interior or b in interior:
            continue
        length = dist(points[a], points[b])
        if isfinite(length) and length > 0.:
            outside_graph[a].append((b, length))
            outside_graph[b].append((a, length))
    e0, e1 = (_distances(outside_graph, rim) for rim in rims)
    for vertex in range(len(points)):
        if vertex not in local_vertices and e1[vertex] < e0[vertex]:
            values[vertex] = 1.
    return tuple(values), levels, scope, tuple(paths), False, MARKED_BEND_LANDMARK


def build_feature_fields(points, triangles, *, influence_fields=(), checkpoint=None):
    """Return (vertex values, requested levels) in anatomical priority order.

    Skin-weight transitions identify articulation on a rig. True boundary
    cycles provide offset collars around openings. For an unmarked limb, a
    field measured along mesh edges proposes rings near its first constriction.
    The mesh builder checks closure and regularity after assembly.
    """
    if not len(points) or not len(triangles):
        return ()
    triangles = [tuple(face) for face in triangles]
    incidence = Counter()
    for face in triangles:
        for a, b in zip(face, face[1:] + face[:1]):
            if a != b:
                incidence[min(a,b), max(a,b)] += 1
    graph = [[] for _ in points]
    border = defaultdict(list)
    for (a,b), count in incidence.items():
        length = dist(points[a], points[b])
        if not isfinite(length) or length == 0:
            continue
        graph[a].append((b,length))
        graph[b].append((a,length))
        if count == 1:
            border[a].append(b)
            border[b].append(a)
    fields = []
    weighted = []
    for index, values in enumerate(influence_fields):
        values = tuple(map(float, values))
        if len(values) != len(points) or not all(map(isfinite, values)):
            continue
        transition = sum(0.05 < x < 0.95 for x in values)
        if not transition or max(values) <= 0.5 or min(values) >= 0.5:
            continue
        levels = _levels(values, (0.3,0.5,0.7), 0.035)
        if levels:
            weighted.append((transition, index, (values, levels)))
    fields.extend(row[2] for row in sorted(weighted, key=lambda row: (-row[0],row[1]))[:12])

    loops = []
    unseen = set(border)
    while unseen:
        seed = min(unseen)
        walk, group = [seed], {seed}
        unseen.remove(seed)
        while walk:
            for other in border[walk.pop()]:
                if other in unseen:
                    unseen.remove(other)
                    group.add(other)
                    walk.append(other)
        if 4 <= len(group) and all(len(border[v]) == 2 for v in group):
            lengths = [dist(points[a],points[b]) for a in group for b in border[a] if a < b]
            loops.append((sum(lengths), min(group), group, median(lengths)))
    def add_distance_field(distances, targets, window):
        finite = [x for x in distances if isfinite(x)]
        if not finite:
            return
        levels = _levels(finite, targets, window)
        if levels:
            far = max(max(finite), levels[-1]) + max(window, 1.0)
            fields.append((tuple(x if isfinite(x) else far for x in distances), levels))

    for _, _, ring, spacing in sorted(loops)[:8]:
        if checkpoint:
            checkpoint("Tracing collars around mesh openings…")
        add_distance_field(_distances(graph, ring), (0.7*spacing,1.4*spacing,2.1*spacing), 0.13*spacing)

    # Extremities are intrinsic farthest points from the middle of each shell.
    # Limit the number of fields on highly fragmented imported geometry.
    candidates = []
    for region in sorted(_components(graph), key=lambda r: (-len(r),min(r)))[:8]:
        if len(region) < 12:
            continue
        if checkpoint:
            checkpoint("Finding branch ends and changes in cross-section…")
        start = min(region)
        distances = _distances(graph, [start])
        end = max(region, key=lambda v: (distances[v],-v))
        along = _distances(graph, [end])
        opposite = max(region, key=lambda v: (along[v],-v))
        back = _distances(graph, [opposite])
        extent = along[opposite]
        middle = min(region, key=lambda v: (max(along[v], back[v]),v))
        outward = _distances(graph, [middle])
        peaks = [v for v in region if all(outward[v] >= outward[n] for n,_ in graph[v])]
        accepted = []
        for tip in sorted(peaks, key=lambda v: (-outward[v],v)):
            if outward[tip] < extent * 0.2 or any(ds[tip] < extent * 0.17 for ds in accepted):
                continue
            ds = _distances(graph, [tip])
            accepted.append(ds)
            # Use a local minimum of the cross-sectional perimeter. Integrating
            # actual cut lengths avoids bias from changes in triangle density.
            limit = outward[tip]
            trials = [limit*(0.23+i*0.045) for i in range(11)]
            widths = [0.0]*len(trials)
            for face in triangles:
                if face[0] not in region:
                    continue
                ordered = sorted(face, key=ds.__getitem__)
                a,b,c = ordered
                for i in range(bisect_left(trials, ds[a]), bisect_left(trials, ds[c])):
                    value = trials[i]
                    u,v = (a,b) if value < ds[b] else (b,c)
                    if ds[c] == ds[a] or ds[v] == ds[u]:
                        continue
                    t, s = (value-ds[a])/(ds[c]-ds[a]), (value-ds[u])/(ds[v]-ds[u])
                    delta = [points[a][k]+t*(points[c][k]-points[a][k])
                             -points[u][k]-s*(points[v][k]-points[u][k]) for k in range(3)]
                    widths[i] += sum(x*x for x in delta)**0.5
            minima = [i for i in range(1,len(trials)-1) if 0 < widths[i] <= min(widths[i-1],widths[i+1])]
            if minima:
                at = max(minima,key=lambda i: ((widths[i-1]+widths[i+1])/widths[i],-i))
            else:
                at = len(trials)//2
            centre = trials[at]
            step = min(limit*0.08, max(limit*0.035, median(length for _,length in graph[tip])*0.6))
            candidates.append((outward[tip]/extent, tip, ds, centre, step))
            if len(accepted) >= 6:
                break
    for _, _, distances, centre, step in sorted(candidates, key=lambda v: (-v[0],v[1]))[:10]:
        add_distance_field(distances, (centre-step,centre,centre+step), step*0.18)
    return tuple(fields)
