"""Rebuild straight tubular shells as circumferential rows of quads."""

from bisect import bisect_right
from collections import defaultdict
from dataclasses import dataclass
import math

import maya.api.OpenMaya as om


class UnsupportedTube(ValueError):
    """The source cannot be represented faithfully as straight tubular rows."""


@dataclass
class _Section:
    center: tuple
    segments: list

    def point(self, angle):
        dx, dy = math.cos(angle), math.sin(angle)
        cx, cy = self.center
        distances = []
        for (ax, ay), (bx, by) in self.segments:
            sx, sy = bx - ax, by - ay
            determinant = dx * sy - dy * sx
            if abs(determinant) <= math.hypot(sx, sy) * 1e-10:
                continue
            ax, ay = ax - cx, ay - cy
            distance = (ax * sy - ay * sx) / determinant
            fraction = (ax * dy - ay * dx) / determinant
            if distance > 0 and -1e-7 <= fraction <= 1 + 1e-7:
                distances.append(distance)
        if not distances or max(distances) - min(distances) > max(distances) * 1e-5:
            raise UnsupportedTube("A cross-section must form one simple ring around the tube axis.")
        distance = max(distances)
        return cx + dx * distance, cy + dy * distance


def _average(points):
    result = om.MVector()
    for point in points:
        result += point
    return result / len(points)


def _shells(polygons):
    edge_faces = defaultdict(list)
    adjacency = defaultdict(set)
    for face, vertices in enumerate(polygons):
        for first, second in zip(vertices, vertices[1:] + vertices[:1]):
            edge = tuple(sorted((first, second)))
            for other in edge_faces[edge]:
                adjacency[other].add(face)
                adjacency[face].add(other)
            edge_faces[edge].append(face)
    if any(len(faces) > 2 for faces in edge_faces.values()):
        raise UnsupportedTube("Repair non-manifold edges before rebuilding the tube.")
    remaining = set(range(len(polygons)))
    while remaining:
        pending = [min(remaining)]
        faces = set()
        while pending:
            face = pending.pop()
            if face in remaining:
                remaining.remove(face)
                faces.add(face)
                pending.extend(adjacency[face] & remaining)
        vertices = {vertex for face in faces for vertex in polygons[face]}
        edges = {edge: linked for edge, linked in edge_faces.items() if linked[0] in faces}
        yield faces, vertices, edges


def _rims(edges):
    neighbours = defaultdict(set)
    for (first, second), faces in edges.items():
        if len(faces) == 1:
            neighbours[first].add(second)
            neighbours[second].add(first)
    if any(len(linked) != 2 for linked in neighbours.values()):
        raise UnsupportedTube("Each open end must have one complete boundary loop.")
    remaining = set(neighbours)
    rims = []
    while remaining:
        pending = [min(remaining)]
        rim = set()
        while pending:
            vertex = pending.pop()
            if vertex in remaining:
                remaining.remove(vertex)
                rim.add(vertex)
                pending.extend(neighbours[vertex] & remaining)
        rims.append(rim)
    return rims


def _axis_choices(relative, triangles, guide_rims, rims, vertices):
    normals = []
    for a, b, c in triangles:
        cross = (relative[b] - relative[a]) ^ (relative[c] - relative[a])
        area = cross.length()
        if not area:
            continue
        normal = cross / area
        for group in normals:
            if abs(group[0] * normal) >= 0.9999:
                group[1] += area
                break
        else:
            normals.append([normal, area])
    axes = []
    for first, second in (*guide_rims, *([rims] if len(rims) == 2 else [])):
        direction = _average([relative[v] for v in second]) - _average([relative[v] for v in first])
        if direction.length():
            axes.append(direction.normal())
    # Prefer the covariance axis for elongated shells whose wall faces can be larger than the caps.
    centered = [relative[vertex] for vertex in sorted(vertices)]
    covariance = [[sum(p[i] * p[j] for p in centered) for j in range(3)] for i in range(3)]
    direction = om.MVector(*covariance[max(range(3), key=lambda i: covariance[i][i])])
    for _ in range(12):
        if not direction.length():
            break
        direction = om.MVector(*(sum(row[j] * direction[j] for j in range(3))
                                for row in covariance)).normal()
    elongated = False
    if direction.length():
        projections = [point * direction for point in centered]
        elongated = max(projections) - min(projections) > 5 * max(
            (point ^ direction).length() for point in centered)
        if elongated:
            axes.append(direction)
    axes.extend(normal for normal, _ in sorted(normals, key=lambda pair: -pair[1])[:16])
    if direction.length() and not elongated:
        axes.append(direction)
    seen = []
    for axis in axes:
        if all(abs(axis * other) < 1 - 1e-10 for other in seen):
            seen.append(axis)
            yield axis


def _section(triangles, coordinates, height, epsilon):
    segments = []
    for a, b, c in triangles:
        intersections = []
        for first, second in ((a, b), (b, c), (c, a)):
            x1, y1, z1 = coordinates[first]
            x2, y2, z2 = coordinates[second]
            if abs(z1 - height) <= epsilon:
                intersections.append((x1, y1))
            elif (z1 < height < z2 or z2 < height < z1) and abs(z2 - height) > epsilon:
                fraction = (height - z1) / (z2 - z1)
                intersections.append((x1 + fraction * (x2 - x1), y1 + fraction * (y2 - y1)))
        if len(intersections) >= 2:
            if len(intersections) == 3:
                raise UnsupportedTube("A tube wall must not contain flat shelves across its axis.")
            segments.append(intersections)
    if not segments:
        raise UnsupportedTube("The tube wall does not span its full length.")
    points = [point for segment in segments for point in segment]
    center = tuple((min(p[i] for p in points) + max(p[i] for p in points)) / 2 for i in range(2))
    return _Section(center, segments)


def _seam_angle(mesh, polygons, edges, coordinates, base, roof, section):
    uv_sets = mesh.getUVSetNames()
    if not uv_sets:
        return None
    uv_set = mesh.currentUVSetName()
    candidates = []
    height = roof - base
    for (first, second), linked in edges.items():
        if len(linked) != 2:
            continue
        a, b = coordinates[first], coordinates[second]
        dz = abs(a[2] - b[2])
        if dz <= height * 1e-7 or dz < math.dist(a[:2], b[:2]) * .2:
            continue
        try:
            ids = [tuple(mesh.getPolygonUVid(face, polygons[face].index(vertex), uv_set)
                         for vertex in (first, second)) for face in linked]
        except RuntimeError:
            continue
        if ids[0] != ids[1]:
            x = (a[0] + b[0]) / 2 - section.center[0]
            y = (a[1] + b[1]) / 2 - section.center[1]
            candidates.append((math.atan2(y, x), dz))
    if not candidates:
        return None
    return max(candidates, key=lambda candidate: sum(
        length for angle, length in candidates
        if abs(math.remainder(angle - candidate[0], math.tau)) < .08))[0]


def _columns(section, count, phase, multiple):
    """Keep prominent corners from becoming bevels across the longitudinal rails."""
    neighbors = defaultdict(set)
    cx, cy = section.center
    scale = max(math.hypot(x - cx, y - cy) for segment in section.segments for x, y in segment)
    precision = scale * 1e-7
    samples = {}
    for segment in section.segments:
        keys = [tuple(round(value / precision) for value in p) for p in segment]
        if keys[0] != keys[1]:
            for key, other, point in zip(keys, reversed(keys), segment):
                samples[key] = point
                neighbors[key].add(other)
    corners = []
    for key, adjacent in neighbors.items():
        if len(adjacent) != 2:
            continue
        x, y = samples[key]
        first, second = ((samples[other][0] - x, samples[other][1] - y) for other in adjacent)
        cosine = sum(a * b for a, b in zip(first, second)) / (math.hypot(*first) * math.hypot(*second))
        if cosine > -math.cos(math.radians(27)):
            corners.append(math.atan2(y - cy, x - cx))
    if phase is None:
        phase = min(corners) if corners else 0
    anchors = sorted({0, *(round((angle - phase) % math.tau, 10) for angle in corners)})
    anchors = [anchor for anchor in anchors if 1e-5 < anchor < math.tau - 1e-5]
    anchors = [0] + anchors + [math.tau]
    counts = [max(1, round((b - a) * count / math.tau)) for a, b in zip(anchors, anchors[1:])]
    while sum(counts) % multiple:
        widest = max(range(len(counts)), key=lambda i: (anchors[i + 1] - anchors[i]) / counts[i])
        counts[widest] += 1
    return [phase + start + (end - start) * k / subdivisions
            for start, end, subdivisions in zip(anchors, anchors[1:], counts)
            for k in range(subdivisions)]


def _rows(base, roof, guide_levels, count, epsilon):
    levels = [base] + [level for band in sorted(guide_levels) for level in band] + [roof]
    if any(b - a <= epsilon for a, b in zip(levels, levels[1:])):
        raise UnsupportedTube("Bend guides need distinct rows inside the tube and cannot overlap.")
    locked = {(a, b) for band in guide_levels for a, b in zip(band, band[1:])}
    subdivisions = [1] * (len(levels) - 1)
    free = [i for i in range(len(subdivisions)) if (levels[i], levels[i + 1]) not in locked]
    while sum(subdivisions) < count:
        index = max(free, key=lambda i: (levels[i + 1] - levels[i]) / subdivisions[i])
        subdivisions[index] += 1
    rows = [start + (end - start) * k / pieces
            for start, end, pieces in zip(levels, levels[1:], subdivisions) for k in range(pieces)]
    return rows + [roof]


def _segment_distance(point, start, end):
    vector = tuple(b - a for a, b in zip(start, end))
    squared = sum(value * value for value in vector)
    if not squared:
        return math.dist(point, start)
    fraction = sum((p - a) * v for p, a, v in zip(point, start, vector)) / squared
    return math.dist(point, tuple(a + min(1, max(0, fraction)) * v for a, v in zip(start, vector)))


def _verify_sections(wall, coordinates, rows, rings, epsilon, tolerance):
    message = "These rows would alter the tube silhouette. Increase Target Quads or use a straighter shell."
    for index, (low, high) in enumerate(zip(rows, rows[1:])):
        midpoint = (low + high) / 2
        section = _section(wall, coordinates, midpoint, epsilon)
        interpolated = [tuple((a + b) / 2 for a, b in zip(first, second))
                        for first, second in zip(rings[index], rings[index + 1])]
        perimeter = list(zip(interpolated, interpolated[1:] + interpolated[:1]))
        if any(min(_segment_distance(point, a, b) for a, b in perimeter) > tolerance
               for segment in section.segments for point in segment):
            raise UnsupportedTube(message)
        if any(min(_segment_distance(point, a, b) for a, b in section.segments) > tolerance
               for point in interpolated):
            raise UnsupportedTube(message)
    for vertex in {vertex for triangle in wall for vertex in triangle}:
        x, y, height = coordinates[vertex]
        index = min(len(rows) - 2, bisect_right(rows, height) - 1)
        fraction = (height - rows[index]) / (rows[index + 1] - rows[index])
        outline = [(a + fraction * (c - a), b + fraction * (d - b))
                   for (a, b), (c, d) in zip(rings[index], rings[index + 1])]
        if min(_segment_distance((x, y), a, b) for a, b in zip(outline, outline[1:] + outline[:1])) > tolerance:
            raise UnsupportedTube(message)


def _guide_levels(borders, marked_wall, coordinates, relative, base, roof, radius, budget):
    length = roof - base
    if borders:
        heights = [tuple(coordinates[vertex][2] for vertex in rim) for rim in borders]
        tolerance = max(length * .025, radius * .07)
        if all(max(row) - min(row) <= tolerance for row in heights):
            low, high = sorted(sum(row) / len(row) for row in heights)
            return low, (low + high) / 2, high

    # A rough mark is an area hint. Weight by surface area so decimation does
    # not give a dense cluster of tiny triangles extra influence.
    samples = sorted(((coordinates[a][2] + coordinates[b][2] + coordinates[c][2]) / 3,
                      ((relative[b] - relative[a]) ^ (relative[c] - relative[a])).length())
                     for a, b, c in marked_wall)
    remaining = sum(area for _, area in samples) / 2
    if not remaining:
        raise UnsupportedTube("Mark a few faces on the side of the limb near the joint.")
    for center, area in samples:
        remaining -= area
        if remaining <= 0:
            break
    spacing = math.sqrt(length * math.tau * radius / budget)
    half_width = min(max(radius * .20, spacing * .65), radius * .50,
                     min(center - base, roof - center) * .55)
    return center - half_width, center, center + half_width


def _cap_grid(points, first, count):
    """Join the round rim to an inset grid without a high-valence centre pole."""
    side = count // 4
    rim = points[first:first + count]
    centre = _average(rim)
    a, b, c, d = [centre + (rim[index] - centre) * .52 for index in range(0, count, side)]
    start = len(points)
    stride = side + 1
    for row in range(stride):
        v = row / side
        left, right = a * (1 - v) + d * v, b * (1 - v) + c * v
        for column in range(stride):
            u = column / side
            points.append(left * (1 - u) + right * u)
    perimeter = [start + i for i in range(side)]
    perimeter.extend(start + row * stride + side for row in range(side))
    perimeter.extend(start + side * stride + i for i in range(side, 0, -1))
    perimeter.extend(start + row * stride for row in range(side, 0, -1))
    faces = [(first + i, first + (i + 1) % count, perimeter[(i + 1) % count], perimeter[i])
             for i in range(count)]
    for row in range(side):
        for column in range(side):
            base = start + row * stride + column
            faces.append((base, base + 1, base + stride + 1, base + stride))
    return faces


def _build_shell(mesh, polygons, triangles, vertices, edges, guides, points, budget):
    origin = _average([points[vertex] for vertex in sorted(vertices)])
    relative = {vertex: points[vertex] - origin for vertex in vertices}
    rims = _rims(edges)
    if len(rims) > 2 or len(vertices) - len(edges) + len(polygons) != 2 - len(rims):
        raise UnsupportedTube("Use independent tube shells with up to two open ends.")
    error = None
    guide_rims = [borders for borders, _ in guides if borders]
    for axis in _axis_choices(relative, triangles, guide_rims, rims, vertices):
        try:
            return _build_axis(mesh, polygons, triangles, edges, guides, rims, origin, relative, axis, budget)
        except UnsupportedTube as failure:
            if error is None:
                error = failure
    raise error or UnsupportedTube("The mesh does not have a usable tube axis.")


def _build_axis(mesh, polygons, triangles, edges, guides, rims, origin, relative, axis, budget):
    reference = om.MVector(1, 0, 0) if abs(axis.x) < .8 else om.MVector(0, 1, 0)
    horizontal = (reference ^ axis).normal()
    vertical = axis ^ horizontal
    coordinates = {vertex: (point * horizontal, point * vertical, point * axis)
                   for vertex, point in relative.items()}
    base = min(p[2] for p in coordinates.values())
    roof = max(p[2] for p in coordinates.values())
    length = roof - base
    if length <= 0:
        raise UnsupportedTube("The tube must have two distinct ends.")
    planar_tolerance = length * 2e-5
    epsilon = length * 1e-9
    end_sets = [{vertex for vertex, point in coordinates.items() if abs(point[2] - end) <= planar_tolerance}
                for end in (base, roof)]
    rim_counts = [sum(rim <= end for rim in rims) for end in end_sets]
    if sum(rim_counts) != len(rims) or any(count > 1 for count in rim_counts):
        raise UnsupportedTube("The tube ends must lie in planes perpendicular to its axis.")
    caps = [any(all(vertex in end for vertex in triangle) for triangle in triangles)
            for end in end_sets]
    for cap, rim_count in zip(caps, rim_counts):
        if cap == bool(rim_count):
            raise UnsupportedTube("Use a straight tube with flat caps or planar open ends.")
    wall = [triangle for triangle in triangles if not any(set(triangle) <= end for end in end_sets)]
    if not wall:
        raise UnsupportedTube("The mesh has no tube wall.")
    section = _section(wall, coordinates, (base + roof) / 2, epsilon)
    radius = max(math.dist(point, section.center) for segment in section.segments for point in segment)
    if not radius or length < radius * .15:
        raise UnsupportedTube("The tube needs enough length for longitudinal rails.")
    wall_triangles = set(wall)
    guides_at = [_guide_levels(borders, [tri for tri in marked if tri in wall_triangles],
                              coordinates, relative, base, roof, radius, budget)
                 for borders, marked in guides]
    phase = _seam_angle(mesh, polygons, edges, coordinates, base, roof, section)
    multiple = 4 if any(caps) else 2
    estimated = round(math.sqrt(budget * math.tau * radius / length) / multiple) * multiple
    minimum_intervals = max(4, 3 * len(guides_at) + 1)
    column_budget = max(8, min(128, multiple * math.floor(budget / minimum_intervals / multiple)))
    closed_ends = sum(caps)
    while column_budget > 8 and (column_budget * (minimum_intervals + closed_ends)
                                 + closed_ends * (column_budget // 4) ** 2 > budget):
        column_budget -= multiple
    angles = _columns(section, max(8, min(estimated, column_budget)), phase, multiple)
    count = len(angles)
    wall_budget = budget - closed_ends * (count + (count // 4) ** 2)
    rows = _rows(base, roof, guides_at, max(4, round(wall_budget / count)), epsilon)
    # Move planes a negligible distance into the wall at nearly planar extreme rings.
    rings = []
    for height in rows:
        sample_height = min(roof - planar_tolerance, max(base + planar_tolerance, height))
        if height in (base, roof):
            sample_height = height if all(abs(coordinates[v][2] - height) <= epsilon
                                          for v in end_sets[int(height == roof)]) else sample_height
        slice_at = _section(wall, coordinates, sample_height, epsilon)
        rings.append([slice_at.point(angle) for angle in angles])
    _verify_sections(wall, coordinates, rows, rings, epsilon, radius * .075)
    new_points = [origin + horizontal * x + vertical * y + axis * height
                  for height, ring in zip(rows, rings) for x, y in ring]
    quads = [(row * count + col, row * count + (col + 1) % count,
              (row + 1) * count + (col + 1) % count, (row + 1) * count + col)
             for row in range(len(rows) - 1) for col in range(count)]
    for index, capped in enumerate(caps):
        if capped:
            row = len(rows) - 1 if index else 0
            first = row * count
            cap = _cap_grid(new_points, first, count)
            quads.extend(cap if index else [tuple(reversed(face)) for face in cap])
    loops = [tuple(tuple(range(rows.index(height) * count, (rows.index(height) + 1) * count))
                   for height in band) for band in guides_at]
    return new_points, quads, loops


def build_tubes(source, zones, target_faces):
    """Return world-space points, quads, and three vertex cycles per input zone."""
    points = [om.MVector(p.x, p.y, p.z) for p in source.getPoints(om.MSpace.kWorld)]
    polygons = [tuple(source.getPolygonVertices(face)) for face in range(source.numPolygons)]
    counts, indices = source.getTriangles()
    triangles = [tuple(indices[index:index + 3]) for index in range(0, len(indices), 3)]
    face_triangles = []
    offset = 0
    for count in counts:
        face_triangles.append(triangles[offset:offset + count])
        offset += count
    output_points, output_quads = [], []
    output_loops = [None] * len(zones)
    for faces, vertices, edges in _shells(polygons):
        matched = [(index, zone) for index, zone in enumerate(zones) if set(zone.faces) & faces]
        if any(not set(zone.faces) <= faces for _, zone in matched):
            raise UnsupportedTube("Each bend guide must belong to one tube shell.")
        guides = [(tuple({vertex for edge in boundary for vertex in source.getEdgeVertices(edge)}
                         for boundary in zone.boundaries),
                   [triangle for face in zone.faces for triangle in face_triangles[face]])
                  for _, zone in matched]
        shell_points, shell_quads, shell_loops = _build_shell(
            source, {face: polygons[face] for face in faces},
            [triangle for face in sorted(faces) for triangle in face_triangles[face]],
            vertices, edges, guides, points, max(48, round(target_faces * len(faces) / len(polygons))))
        offset = len(output_points)
        output_points.extend((point.x, point.y, point.z) for point in shell_points)
        output_quads.extend(tuple(vertex + offset for vertex in face) for face in shell_quads)
        for (index, _), bands in zip(matched, shell_loops):
            output_loops[index] = tuple(tuple(vertex + offset for vertex in cycle) for cycle in bands)
    if not output_quads or any(band is None for band in output_loops):
        raise UnsupportedTube("The tube mesh or a marked bend guide could not be found.")
    return output_points, output_quads, output_loops
