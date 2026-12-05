"""Read-only, bounded UV correspondence measurements against an original mesh.

All positions and face-corner UVs are snapshotted before measuring. Distances
are Euclidean texels (UV delta scaled independently by width and height), with
no wrapping: a tile change is a texture change. This is a sampled diagnostic,
not a certified continuous maximum or a texture-content comparison.
"""

import heapq
import math
from collections import defaultdict

from maya_retopology_global_transfer import _affine_uv_bound


_MAX_SAMPLES = 50000  # Per direction, shared by all UV sets.
_MAX_QUERY_TRIANGLES = 4096  # Bound pathological coincident/overlapping geometry.
_BARYCENTRICS = ((1 / 3, 1 / 3, 1 / 3), (.8, .1, .1),
                 (.1, .8, .1), (.1, .1, .8))


class _InvalidUVInput(ValueError):
    pass


def _sub(a, b):
    return tuple(x - y for x, y in zip(a, b))


def _dot(a, b):
    return sum(x * y for x, y in zip(a, b))


def _blend(values, weights):
    return tuple(sum(v[i] * w for v, w in zip(values, weights))
                 for i in range(len(values[0])))


def _closest(p, tri):
    """Closest point barycentrics, including edge/vertex regions."""
    a, b, c = tri
    ab, ac, ap = _sub(b, a), _sub(c, a), _sub(p, a)
    d1, d2 = _dot(ab, ap), _dot(ac, ap)
    if d1 <= 0 and d2 <= 0:
        return (1., 0., 0.)
    bp = _sub(p, b)
    d3, d4 = _dot(ab, bp), _dot(ac, bp)
    if d3 >= 0 and d4 <= d3:
        return (0., 1., 0.)
    vc = d1 * d4 - d3 * d2
    if vc <= 0 and d1 >= 0 and d3 <= 0:
        v = d1 / (d1 - d3)
        return (1 - v, v, 0.)
    cp = _sub(p, c)
    d5, d6 = _dot(ab, cp), _dot(ac, cp)
    if d6 >= 0 and d5 <= d6:
        return (0., 0., 1.)
    vb = d5 * d2 - d1 * d6
    if vb <= 0 and d2 >= 0 and d6 <= 0:
        w = d2 / (d2 - d6)
        return (1 - w, 0., w)
    va = d3 * d6 - d5 * d4
    if va <= 0 and d4 - d3 >= 0 and d5 - d6 >= 0:
        w = (d4 - d3) / ((d4 - d3) + (d5 - d6))
        return (0., 1 - w, w)
    denom = va + vb + vc
    if abs(denom) < 1e-300:
        return None
    v, w = vb / denom, vc / denom
    return (1 - v - w, v, w)


class _Snapshot:
    def __init__(self, mesh, checkpoint=None):
        from maya.api import OpenMaya as om

        self.checkpoint = checkpoint
        points = [tuple(p)[:3] for p in mesh.getPoints(om.MSpace.kWorld)]
        if any(not math.isfinite(value) for point in points for value in point):
            raise _InvalidUVInput('Mesh contains nonfinite world-space coordinates.')
        self.names = list(mesh.getUVSetNames())
        counts, vertex_ids = mesh.getVertices()
        self.uvs = {}
        self.shells = {}
        self.empty_sets = set()
        self.incomplete_sets = set()
        for name in self.names:
            coords = list(zip(*mesh.getUVs(name)))
            if any(not math.isfinite(value) for uv in coords for value in uv):
                raise _InvalidUVInput('UV set contains nonfinite coordinates: ' + name)
            mapped_counts, assignments = mesh.getAssignedUVs(name)
            if (len(mapped_counts) != len(counts) or sum(mapped_counts) != len(assignments)
                    or any(i < 0 or i >= len(coords) for i in assignments)
                    or any(mapped != count for mapped, count in zip(mapped_counts, counts))):
                self.incomplete_sets.add(name)
            if not coords and not assignments and not any(mapped_counts):
                self.empty_sets.add(name)
            _, shell_ids = mesh.getUvShellsIds(name)
            faces, offset = [], 0
            shells = []
            for face, count in enumerate(counts):
                if checkpoint and face % 256 == 0:
                    checkpoint('Snapshotting face-corner UV assignments')
                mapped = mapped_counts[face] if face < len(mapped_counts) else 0
                ids = assignments[offset:offset + mapped]
                faces.append(tuple(coords[i] for i in ids)
                             if mapped == count and all(0 <= i < len(coords) for i in ids)
                             else None)
                shells.append(tuple(shell_ids[i] for i in ids) if faces[-1] is not None else None)
                offset += mapped
            self.uvs[name] = faces
            self.shells[name] = shells
        polygons, offset = [], 0
        for count in counts:
            polygons.append(tuple(vertex_ids[offset:offset + count]))
            offset += count
        tri_counts, ids = mesh.getTriangles()
        self.triangles, self.degenerate_count = [], 0
        self.untriangulated_face_count = sum(count == 0 for count in tri_counts)
        offset = 0
        for face, count in enumerate(tri_counts):
            if checkpoint and face % 256 == 0:
                checkpoint('Snapshotting UV measurement geometry')
            polygon = polygons[face]
            corners = {vertex: i for i, vertex in enumerate(polygon)}
            # Repeated vertices have no unambiguous face-corner association.
            unique = len(corners) == len(polygon)
            for j in range(count):
                verts = tuple(ids[offset + 3 * j + k] for k in range(3))
                pos = tuple(points[v] for v in verts)
                ab, ac = _sub(pos[1], pos[0]), _sub(pos[2], pos[0])
                normal = (ab[1] * ac[2] - ab[2] * ac[1],
                          ab[2] * ac[0] - ab[0] * ac[2],
                          ab[0] * ac[1] - ab[1] * ac[0])
                length = math.sqrt(_dot(normal, normal))
                if not math.isfinite(length):
                    raise _InvalidUVInput('Mesh coordinates overflow triangle arithmetic.')
                if length == 0:
                    self.degenerate_count += 1
                    continue
                uv = {name: tuple(values[face][corners[v]] for v in verts)
                      if unique and values[face] is not None else None
                      for name, values in self.uvs.items()}
                shells = {name: tuple(self.shells[name][face][corners[v]] for v in verts)
                          if unique and self.shells[name][face] is not None else None
                          for name in self.names}
                self.triangles.append((face, pos, uv, tuple(v / length for v in normal), shells))
            offset += 3 * count
        self.nodes = []
        if self.triangles:
            self._build(list(range(len(self.triangles))))

    def _build(self, indices):
        if self.checkpoint:
            self.checkpoint('Building UV measurement spatial index')
        lo = tuple(min(self.triangles[i][1][v][a] for i in indices for v in range(3))
                   for a in range(3))
        hi = tuple(max(self.triangles[i][1][v][a] for i in indices for v in range(3))
                   for a in range(3))
        node = len(self.nodes)
        self.nodes.append(None)
        if len(indices) <= 8:
            self.nodes[node] = (lo, hi, indices, None)
        else:
            axis = max(range(3), key=lambda a: hi[a] - lo[a])
            indices.sort(key=lambda i: sum(p[axis] for p in self.triangles[i][1]))
            middle = len(indices) // 2
            children = (self._build(indices[:middle]), self._build(indices[middle:]))
            self.nodes[node] = (lo, hi, None, children)
        return node

    def nearest(self, point, tolerance):
        if not self.nodes:
            return []
        best, hits, queue = float('inf'), [], [(0., 0)]
        tested = 0
        while queue:
            lower, index = heapq.heappop(queue)
            if lower > (math.sqrt(best) + tolerance) ** 2:
                continue
            lo, hi, leaves, children = self.nodes[index]
            if leaves is None:
                for child in children:
                    clo, chi = self.nodes[child][:2]
                    dist = sum(max(clo[a] - point[a], 0., point[a] - chi[a]) ** 2
                               for a in range(3))
                    heapq.heappush(queue, (dist, child))
                continue
            for triangle in leaves:
                tested += 1
                if tested > _MAX_QUERY_TRIANGLES:
                    return None  # Never report a partial search as correspondence.
                bary = _closest(point, self.triangles[triangle][1])
                if bary is None:
                    continue
                residual = _sub(point, _blend(self.triangles[triangle][1], bary))
                dist = _dot(residual, residual)
                if dist < best:
                    best = dist
                if dist <= (math.sqrt(best) + tolerance) ** 2:
                    hits.append((dist, triangle, bary))
        return [hit for hit in hits if hit[0] <= (math.sqrt(best) + tolerance) ** 2]


def _sample_indices(count):
    total = count * len(_BARYCENTRICS)
    if total <= _MAX_SAMPLES:
        for triangle in range(count):
            for bary in _BARYCENTRICS:
                yield triangle, bary
        return

    def mixed(value):
        value = (value + 0x9E3779B97F4A7C15) & ((1 << 64) - 1)
        value = ((value ^ (value >> 30)) * 0xBF58476D1CE4E5B9) & ((1 << 64) - 1)
        value = ((value ^ (value >> 27)) * 0x94D049BB133111EB) & ((1 << 64) - 1)
        return value ^ (value >> 31)

    # Stratify triangles independently from barycentric positions. The former
    # flat stride could repeatedly select centroids and miss corner drift.
    strata = min(count, _MAX_SAMPLES)
    per_stratum, remainder = divmod(_MAX_SAMPLES, strata)
    for index in range(strata):
        lo, hi = index * count // strata, (index + 1) * count // strata
        triangle = lo + mixed(index) % (hi - lo)
        for sample in range(per_stratum + int(index < remainder)):
            seed = mixed(index * 17 + sample * 131 + 1)
            first = math.sqrt((seed & 0xFFFFFFFF) / 4294967296.)
            second = (mixed(seed) & 0xFFFFFFFF) / 4294967296.
            yield triangle, tuple(.02 + .94 * weight for weight in
                                  (1 - first, first * (1 - second), first * second))


def measure_uv_accuracy(source, result, *, resolutions=None, checkpoint=None, tiled_sets=(),
                        _repair_observations=None):
    """Return JSON-safe sampled texel errors for two DAG-bound MFnMesh objects.

    ``sets[name]`` contains dimensions, resolution_basis, status/reason,
    sample_count (valid numeric comparisons), max_texels, p95_texels,
    problematic_target_face_ids (>1 texel), ambiguous_sample_count,
    missing_sample_count and per-direction counts. Null errors mean no valid
    comparisons. Status is ok, exceeds_threshold, ambiguous, missing_uvs,
    incomplete_geometry, invalid_resolution, incomplete_coverage, tile_conflict,
    layout_must_change,
    or skipped_empty (both named sets
    are empty, with zero comparisons and null metrics). Top-level status can also be
    no_uvs, invalid_input or unavailable. Any non-ok status prevents claiming a pass, except
    skipped_empty. Explicit ``tiled_sets`` require matching floor(U), floor(V)
    per corresponding sample. A floor disagreement where both values are
    within 1e-10 UV of the same integer is boundary-ambiguous, never a pass.
    Untiled repeating textures retain the unwrapped numeric drift metric.
    ``fixed_geometry_lower_bound_texels`` is a proven lower bound on the error
    of any affine UV assignment to a result triangle, using unique geometric
    correspondences from both directions. ``layout_must_change`` means that bound
    exceeds one texel; it is independent of the current result UV coordinates.
    """
    if checkpoint:
        checkpoint('Starting UV accuracy measurement')
    tiled_sets = frozenset(tiled_sets)
    report = {'status': 'ok', 'reason': '', 'threshold_texels': 1., 'sets': {},
              'tiled_sets': sorted(tiled_sets),
              'method': 'world_space_bidirectional_triangle_interiors_bvh',
              'sampling': {'samples_per_triangle': len(_BARYCENTRICS),
                           'cap_per_direction': _MAX_SAMPLES,
                           'triangle_tests_cap_per_query': _MAX_QUERY_TRIANGLES,
                           'continuous_maximum_certified': False}}
    try:
        original, target = _Snapshot(source, checkpoint), _Snapshot(result, checkpoint)
    except _InvalidUVInput as exc:
        report.update(status='invalid_input', reason=str(exc))
        return report
    except Exception as exc:
        if checkpoint or type(exc).__name__ == 'RetopologyCancelled':
            raise
        report.update(status='unavailable', reason='World-space mesh snapshot failed: ' + str(exc))
        return report
    names = sorted(set(original.names) | set(target.names))
    if tiled_sets - set(names):
        report.update(status='invalid_input', reason='Explicit tiled UV sets do not exist: ' +
                      ', '.join(sorted(tiled_sets - set(names))))
        return report
    for label, mesh in (('source', original), ('result', target)):
        total = len(mesh.triangles) * len(_BARYCENTRICS)
        report['sampling'][label] = {'triangle_count': len(mesh.triangles),
                                     'degenerate_triangle_count': mesh.degenerate_count,
                                     'untriangulated_face_count': mesh.untriangulated_face_count,
                                     'planned_samples': min(total, _MAX_SAMPLES),
                                     'capped': total > _MAX_SAMPLES}
    capped = report['sampling']['source']['capped'] or report['sampling']['result']['capped']
    report['sampling']['coverage_status'] = 'incomplete_coverage' if capped else 'all_triangle_interiors_sampled'
    if not names:
        report.update(status='no_uvs', reason='Neither mesh has a UV set.')
        return report
    all_points = [p for mesh in (original, target) for node in mesh.nodes[:1] for p in node[:2]]
    scale = max((max(p[a] for p in all_points) - min(p[a] for p in all_points)
                 for a in range(3)), default=1.)
    if not math.isfinite(scale):
        report.update(status='invalid_input', reason='Mesh extent overflows world-space arithmetic.')
        return report
    tolerance = max(scale * 1e-8, 1e-10)
    report['sampling']['spatial_tie_tolerance_world'] = tolerance
    query_cache = {}
    for name in names:
        if checkpoint:
            checkpoint('Measuring UV set ' + name)
        dimensions = (resolutions or {}).get(name, (2048, 2048))
        entry = {'status': 'ok', 'reason': '', 'dimensions': None,
                 'resolution_basis': 'provided' if name in (resolutions or {}) else 'reference_2048',
                 'sample_count': 0, 'max_texels': None, 'p95_texels': None,
                 'problematic_target_face_ids': [], 'ambiguous_sample_count': 0,
                 'missing_sample_count': 0, 'directions': {}}
        entry['search_limit_sample_count'] = 0
        entry['tiled'] = name in tiled_sets
        entry['tile_conflict_sample_count'] = 0
        entry['tile_boundary_ambiguous_sample_count'] = 0
        entry['layout_must_change'] = False
        entry['fixed_geometry_lower_bound_texels'] = None
        entry['fixed_geometry_bound_triangle_count'] = 0
        entry['fixed_geometry_bound_face_ids'] = []
        report['sets'][name] = entry
        try:
            width, height = (float(value) for value in dimensions)
            if not all(math.isfinite(v) and v > 0 for v in (width, height)):
                raise ValueError()
            entry['dimensions'] = [width, height]
        except (TypeError, ValueError):
            entry.update(status='invalid_resolution', reason='Expected two finite positive dimensions.')
            continue
        if name not in original.names or name not in target.names:
            entry.update(status='missing_uvs', reason='UV set absent from source or result.')
            continue
        if name in original.empty_sets and name in target.empty_sets:
            entry.update(status='skipped_empty', reason='Named UV set is empty and preserved on both meshes.')
            continue
        if name in original.incomplete_sets or name in target.incomplete_sets:
            entry.update(status='missing_uvs', reason='Full-mesh UV assignment check found missing, partial, or invalid face-corner assignments.')
            continue
        errors, bad_faces = [], set()
        bound_rows = defaultdict(list)
        symmetric_bounds = {}
        for direction, start, end in (('source_to_result', original, target),
                                      ('result_to_source', target, original)):
            bound_samples, bound_triangle = {}, None
            counts = {'sample_count': 0, 'ambiguous_sample_count': 0, 'missing_sample_count': 0,
                      'search_limit_sample_count': 0,
                      'tile_conflict_sample_count': 0,
                      'tile_boundary_ambiguous_sample_count': 0,
                      'attempted_sample_count': 0, 'max_surface_distance_world': None}
            entry['directions'][direction] = counts
            for index, bary in _sample_indices(len(start.triangles)):
                if index != bound_triangle:
                    bound_samples, bound_triangle = {}, index
                if checkpoint and counts['attempted_sample_count'] % 128 == 0:
                    checkpoint('Measuring UV correspondence: ' + direction)
                counts['attempted_sample_count'] += 1
                face, points, uv_sets, normal, _ = start.triangles[index]
                uv = uv_sets[name]
                point = _blend(points, bary)
                key = (direction, index, bary)
                if key in query_cache:
                    hits = query_cache[key]
                else:
                    hits = end.nearest(point, tolerance)
                    if len(query_cache) < 8192 and (hits is None or len(hits) <= 8):
                        query_cache[key] = hits
                if hits is None:
                    counts['search_limit_sample_count'] += 1
                    continue
                if uv is None or not hits:
                    counts['missing_sample_count'] += 1
                    continue
                distance = math.sqrt(min(hit[0] for hit in hits))
                counts['max_surface_distance_world'] = max(distance, counts['max_surface_distance_world'] or 0.)
                # Opposite-facing coincident sheets can be identified geometrically.
                # Never use UV agreement to select a preferred sheet/chart.
                scores = [_dot(normal, end.triangles[hit[1]][3]) for hit in hits]
                best_score = max(scores)
                hits = [hit for hit, score in zip(hits, scores) if score >= best_score - 1e-6]
                candidates = []
                for _, tri, weights in hits:
                    hit_uv = end.triangles[tri][2][name]
                    if hit_uv is None:
                        break
                    candidates.append(_blend(hit_uv, weights))
                if len(candidates) != len(hits):
                    counts['missing_sample_count'] += 1
                    continue
                if any(not math.isfinite(value) for uv_pair in candidates for value in uv_pair):
                    report.update(status='invalid_input', reason='Nonfinite interpolated UV arithmetic.')
                    return report
                first = candidates[0]
                shells = {shell for _, tri, _ in hits for shell in end.triangles[tri][4][name]}
                if len(shells) > 1 or any(math.hypot((u - first[0]) * width, (v - first[1]) * height) > 1e-5
                       for u, v in candidates[1:]):
                    counts['ambiguous_sample_count'] += 1
                    continue
                sampled = _blend(uv, bary)
                if not all(math.isfinite(value) for value in sampled):
                    report.update(status='invalid_input', reason='Nonfinite sampled UV arithmetic.')
                    return report
                if len(hits) == 1:
                    if direction == 'result_to_source':
                        bound_rows[index].append((bary, first))
                    else:
                        _, target_index, target_bary = hits[0]
                        bound_rows[target_index].append((target_bary, sampled))
                if (direction == 'result_to_source' and not report['sampling']['result']['capped']
                        and len(hits) == 1):
                    bound_samples[bary] = first
                    if bary == _BARYCENTRICS[-1] and len(bound_samples) == 4:
                        # For every affine target assignment, T(center) is the
                        # mean of the three symmetric near-corner T samples.
                        # Thus ||R(center)-mean(R(corners))|| <= 2*max||T-R||.
                        # This bound depends only on fixed geometry and unique
                        # source correspondences, never on the target UV values.
                        center = bound_samples[_BARYCENTRICS[0]]
                        near = [bound_samples[b] for b in _BARYCENTRICS[1:]]
                        delta = tuple(center[axis] - sum(p[axis] for p in near) / 3.
                                      for axis in range(2))
                        symmetric_bounds[index] = .5 * math.hypot(delta[0] * width, delta[1] * height)
                tile_conflict = boundary_ambiguous = False
                if name in tiled_sets:
                    for a, b in zip(sampled, first):
                        if math.floor(a) != math.floor(b):
                            boundary = round(a)
                            if abs(a - boundary) <= 1e-10 and abs(b - boundary) <= 1e-10:
                                boundary_ambiguous = True
                            else:
                                tile_conflict = True
                    counts['tile_conflict_sample_count'] += int(tile_conflict)
                    counts['tile_boundary_ambiguous_sample_count'] += int(boundary_ambiguous)
                error = math.hypot((sampled[0] - first[0]) * width,
                                   (sampled[1] - first[1]) * height)
                if not math.isfinite(error):
                    report.update(status='invalid_input', reason='Nonfinite UV error arithmetic.')
                    return report
                errors.append(error)
                counts['sample_count'] += 1
                if error > 1. or tile_conflict or boundary_ambiguous:
                    bad_faces.update([face] if direction == 'result_to_source'
                                     else [end.triangles[hit[1]][0] for hit in hits])
            for key in ('sample_count', 'ambiguous_sample_count', 'missing_sample_count',
                        'search_limit_sample_count', 'tile_conflict_sample_count',
                        'tile_boundary_ambiguous_sample_count'):
                entry[key] += counts[key]
        for sequence, (tri, rows) in enumerate(bound_rows.items()):
            if checkpoint and sequence % 256 == 0:
                checkpoint('Finding fixed-geometry texture limits')
            bound = _affine_uv_bound(rows, width, height)
            if tri in symmetric_bounds:
                bound = max(bound or 0., symmetric_bounds[tri])
            if bound is None:
                continue
            if not math.isfinite(bound):
                report.update(status='invalid_input', reason='Nonfinite fixed-geometry UV bound arithmetic.')
                return report
            entry['fixed_geometry_bound_triangle_count'] += 1
            entry['fixed_geometry_lower_bound_texels'] = max(
                bound, entry['fixed_geometry_lower_bound_texels'] or 0.)
            # Allow a small numerical margin at the threshold.
            if bound > 1. + 1e-7:
                entry['layout_must_change'] = True
                entry['fixed_geometry_bound_face_ids'].append(target.triangles[tri][0])
        if errors:
            errors.sort()
            entry['max_texels'] = errors[-1]
            entry['p95_texels'] = errors[max(0, math.ceil(.95 * len(errors)) - 1)]
        entry['problematic_target_face_ids'] = sorted(bad_faces)
        entry['fixed_geometry_bound_face_ids'] = sorted(set(entry['fixed_geometry_bound_face_ids']))
        if (not original.triangles or not target.triangles or original.degenerate_count
                or target.degenerate_count or original.untriangulated_face_count
                or target.untriangulated_face_count):
            entry.update(status='incomplete_geometry', reason='Empty or degenerate geometry cannot be fully measured.')
        elif entry['missing_sample_count']:
            entry.update(status='missing_uvs', reason='Samples have missing or ambiguous face-corner UV assignments.')
        elif entry['search_limit_sample_count']:
            entry.update(status='ambiguous', reason='Spatial search budget exceeded; correspondence remains unproved.')
        elif entry['ambiguous_sample_count']:
            entry.update(status='ambiguous', reason='Equidistant sheets or seams have conflicting UV correspondences.')
        elif entry['tile_conflict_sample_count']:
            entry.update(status='tile_conflict', reason='Corresponding interior samples occupy different absolute UV tiles.')
        elif entry['tile_boundary_ambiguous_sample_count']:
            entry.update(status='ambiguous', reason='Numerically boundary-adjacent samples disagree on absolute UV tile; correspondence is unproved.')
        elif entry['layout_must_change']:
            entry.update(status='layout_must_change', reason='Fixed-geometry affine UV lower bound exceeds one texel; UV-only refitting cannot meet the threshold.')
        elif capped:
            entry.update(status='incomplete_coverage', reason='Capped approximate sampling cannot certify UV correspondence over the full mesh.')
        elif bad_faces:
            entry.update(status='exceeds_threshold', reason='Sampled UV discrepancy exceeds one texel.')
        if _repair_observations is not None:
            _repair_observations[name] = bound_rows
    failed = [name for name, entry in report['sets'].items()
              if entry['status'] not in ('ok', 'skipped_empty')]
    if failed:
        report.update(status='not_passed', reason='Inspect per-set status: ' + ', '.join(failed))
    elif all(entry['status'] == 'skipped_empty' for entry in report['sets'].values()):
        report.update(status='no_uvs', reason='All named UV sets are empty on both meshes.')
    return report


def _refit_layout(mesh, name, checkpoint=None):
    """Return independent corner IDs and conservatively pinned UV IDs."""
    counts, vertices = mesh.getVertices()
    mapped, assignments = mesh.getAssignedUVs(name)
    coords = list(zip(*mesh.getUVs(name)))
    faces, polygons, incident, edges = [], [], defaultdict(set), defaultdict(list)
    offset = uv_offset = 0
    pinned = set()
    for face, count in enumerate(counts):
        if checkpoint and face % 256 == 0:
            checkpoint('Finding pinned UV boundaries')
        polygon = tuple(vertices[offset:offset + count])
        ids = tuple(assignments[uv_offset:uv_offset + mapped[face]])
        if len(ids) != count or len(set(polygon)) != count:
            return None
        faces.append(ids)
        polygons.append(polygon)
        for corner, vertex in enumerate(polygon):
            uv_id = ids[corner]
            incident[uv_id].add(face)
            following = (corner + 1) % count
            other = polygon[following]
            edge = tuple(sorted((vertex, other)))
            pair = (uv_id, ids[following]) if vertex < other else (ids[following], uv_id)
            edges[edge].append(pair)
        offset += count
        uv_offset += mapped[face]
    for uses in edges.values():
        if len(uses) != 2 or uses[0] != uses[1]:
            for pair in uses:
                pinned.update(pair)
    for uv_id, coord in enumerate(coords):
        if any(abs(value - round(value)) <= 1e-7 for value in coord):
            pinned.add(uv_id)
    tri_counts, triangle_vertices = mesh.getTriangles()
    triangles, offset = [], 0
    for face, count in enumerate(tri_counts):
        lookup = dict(zip(polygons[face], faces[face]))
        for tri in range(count):
            triangles.append(tuple(lookup[triangle_vertices[offset + tri * 3 + k]] for k in range(3)))
        offset += count * 3
    return coords, faces, polygons, incident, pinned, triangles


def _area(coords, ids):
    a, b, c = (coords[i] for i in ids)
    return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])


def _orientation_preserved(before, after):
    return (math.isfinite(before) and math.isfinite(after)
            and (abs(before) <= 1e-14 or (abs(after) > 1e-14 and before * after > 0)))


def _fit_sampled_interiors(coords, triangles, observations, eligible, dimensions,
                           max_step, checkpoint=None):
    """Fit shared corner UVs to immutable interior observations with fixed cuts."""
    if not eligible:
        return {}
    width, height = dimensions
    stencils, incident = defaultdict(list), defaultdict(list)
    eligible_set = set(eligible)
    for index, ids in enumerate(triangles):
        if checkpoint and index % 256 == 0:
            checkpoint('Building local UV fitting constraints')
        movable = eligible_set.intersection(ids)
        if not movable or len(set(ids)) != 3:
            continue
        sign = _area(coords, ids)
        for uv_id in movable:
            incident[uv_id].append((ids, sign))
        positions = [coords[i] for i in ids]
        for bary, reference in observations.get(index, ()):
            u, v = _blend(positions, bary)
            residual = [(reference[0] - u) * width, (reference[1] - v) * height]
            # Give small atlas features an influence even in the presence of
            # a few high-error correspondences. Acceptance is still checked
            # on the complete original sample set, including every outlier.
            weight = min(8., 1. + math.hypot(*residual))
            for uv_id, coefficient in zip(ids, bary):
                if uv_id in movable and coefficient > 0.:
                    stencils[uv_id].append((residual, coefficient, weight))

    fitted = list(coords)
    for _ in range(8):
        for sequence, uv_id in enumerate(eligible):
            if checkpoint and sequence % 64 == 0:
                checkpoint('Fitting shared UVs to surface samples')
            rows = stencils[uv_id]
            norm = sum(coefficient ** 2 * weight for _, coefficient, weight in rows)
            if norm <= 1e-10:
                continue
            du = sum(coefficient * weight * row[0] for row, coefficient, weight in rows) / norm
            dv = sum(coefficient * weight * row[1] for row, coefficient, weight in rows) / norm
            before = fitted[uv_id]
            original = coords[uv_id]
            for fraction in (1., .5, .25, .125):
                u = (before[0] - original[0]) * width + fraction * du
                v = (before[1] - original[1]) * height + fraction * dv
                length = math.hypot(u, v)
                if not math.isfinite(length):
                    continue
                scale = min(1., max_step / length) if length else 1.
                candidate = original[0] + u * scale / width, original[1] + v * scale / height
                if any(not math.isfinite(a) or math.floor(a) != math.floor(b)
                       for a, b in zip(candidate, original)):
                    continue
                fitted[uv_id] = candidate
                for ids, sign in incident[uv_id]:
                    if not _orientation_preserved(sign, _area(fitted, ids)):
                        break
                else:
                    for row, coefficient, _ in rows:
                        row[0] -= coefficient * (candidate[0] - before[0]) * width
                        row[1] -= coefficient * (candidate[1] - before[1]) * height
                    break
                fitted[uv_id] = before
    return {i: fitted[i] for i in eligible if fitted[i] != coords[i]}


def _fit_score(coords, triangles, observations, dimensions, proposed):
    width, height = dimensions
    errors = []
    for index, rows in observations.items():
        ids = triangles[index]
        points = [proposed.get(i, coords[i]) for i in ids]
        for bary, reference in rows:
            u, v = _blend(points, bary)
            errors.append(math.hypot((reference[0] - u) * width, (reference[1] - v) * height))
    errors.sort()
    return (errors[-1], errors[math.ceil(.95 * len(errors)) - 1]) if errors else (0., 0.)


def _safe_trial(previous, trial):
    """Require equal coverage, compatible status and nonworsening metrics."""
    if (previous.get('status') in ('invalid_input', 'unavailable')
            or trial.get('status') in ('invalid_input', 'unavailable')):
        return False, False
    if previous.get('sets', {}).keys() != trial.get('sets', {}).keys():
        return False, False
    if previous.get('tiled_sets', []) != trial.get('tiled_sets', []):
        return False, False
    improved = False
    for name, old in previous['sets'].items():
        new = trial['sets'][name]
        if new.get('tiled', False) != old.get('tiled', False):
            return False, False
        for key in ('tile_conflict_sample_count', 'tile_boundary_ambiguous_sample_count'):
            if new.get(key, 0) > old.get(key, 0):
                return False, False
        if old['status'] in ('ok', 'exceeds_threshold'):
            if new['status'] not in ('ok', 'exceeds_threshold'):
                return False, False
            if old['status'] == 'ok' and new['status'] != 'ok':
                return False, False
        elif new['status'] != old['status']:
            return False, False
        for key in ('sample_count', 'ambiguous_sample_count', 'missing_sample_count',
                    'search_limit_sample_count'):
            if new.get(key, 0) != old.get(key, 0):
                return False, False
        if new.get('dimensions') != old.get('dimensions'):
            return False, False
        if new.get('directions', {}).keys() != old.get('directions', {}).keys():
            return False, False
        for direction, counts in old.get('directions', {}).items():
            for key in ('tile_conflict_sample_count', 'tile_boundary_ambiguous_sample_count'):
                if new['directions'][direction].get(key, 0) > counts.get(key, 0):
                    return False, False
            for key in ('sample_count', 'attempted_sample_count', 'ambiguous_sample_count',
                        'missing_sample_count', 'search_limit_sample_count'):
                if counts.get(key, 0) != new['directions'][direction].get(key, 0):
                    return False, False
        for key in ('max_texels', 'p95_texels'):
            before, after = old.get(key), new.get(key)
            if before is None or after is None:
                if before != after:
                    return False, False
                continue
            if after > before + 1e-7:
                return False, False
            improved |= after < before - 1e-7
    return True, improved


def refine_uv_accuracy(source, result, baseline, *, resolutions=None, checkpoint=None, tiled_sets=()):
    """Refit only unpinned UV IDs wholly inside sampled offending patches.

    Return ``(report, repair_info)``. Try up to three fractions of each selected
    corner projection or interior-sample fit. Geometry,
    assignments and nonparticipating sets are never changed. Borders, seams,
    tile boundaries, accepted neighboring faces and ambiguous IDs stay pinned.
    Full UV arrays are restored after rejected trials and before propagating
    any exception (including checkpoint cancellation). ``baseline`` must be a
    fresh report for these meshes/resolutions; freshness is verified first.
    """
    info = {'status': 'unchanged', 'passes': 0, 'accepted_passes': 0,
            'changed_uv_ids': {}, 'eligible_uv_ids': {}, 'pinned_uv_count': {},
            'max_passes': 3, 'reason': ''}
    info['maximum_step_texels_per_id'] = 64.
    info['candidate_id_cap_per_set'] = 4096
    tiled_sets = tuple(tiled_sets)
    observations = {}
    current = measure_uv_accuracy(source, result, resolutions=resolutions,
                                  checkpoint=checkpoint, tiled_sets=tiled_sets,
                                  _repair_observations=observations)
    same, _ = _safe_trial(baseline, current)
    reverse, _ = _safe_trial(current, baseline)
    if not same or not reverse:
        info['reason'] = 'Baseline is stale or incompatible; no UVs changed.'
        return baseline, info
    if any(entry.get('layout_must_change') for entry in current['sets'].values()):
        info['layout_must_change'] = True
        info['reason'] = 'Fixed-geometry UV lower bound exceeds one texel; skip UV-only refit and retry geometry.'
        return baseline, info
    if not any(entry['status'] == 'exceeds_threshold' for entry in current['sets'].values()):
        info['reason'] = 'No fully covered numeric-error set is eligible for local refit.'
        return baseline, info
    original = _Snapshot(source, checkpoint)
    saved = {name: (list(result.getUVs(name)[0]), list(result.getUVs(name)[1]))
             for name in result.getUVSetNames()}

    def restore():
        for name, (u, v) in saved.items():
            result.setUVs(u, v, name)

    proposals, projected_fallback = {}, {}
    try:
        from maya.api import OpenMaya as om

        points = [tuple(p)[:3] for p in result.getPoints(om.MSpace.kWorld)]
        tolerance = current['sampling'].get('spatial_tie_tolerance_world', 1e-10)
        for name, entry in current['sets'].items():
            if checkpoint:
                checkpoint('Preparing local UV refit: ' + name)
            if entry['status'] != 'exceeds_threshold':
                continue
            layout = _refit_layout(result, name, checkpoint)
            if layout is None:
                continue
            coords, faces, polygons, incident, pinned, triangles = layout
            bad = set(entry['problematic_target_face_ids'])
            eligible = sorted(uv for uv, used in incident.items() if uv not in pinned and used <= bad)
            # Bound the mutation and correspondence work on unusually large patches.
            eligible = eligible[:4096]
            info['eligible_uv_ids'][name] = len(eligible)
            info['pinned_uv_count'][name] = len(coords) - len(eligible)
            locations = defaultdict(list)
            eligible_set = set(eligible)
            for face, ids in enumerate(faces):
                for corner, uv_id in enumerate(ids):
                    if uv_id in eligible_set:
                        locations[uv_id].append(points[polygons[face][corner]])
            proposed = {}
            width, height = entry['dimensions']
            for sequence, uv_id in enumerate(eligible):
                if checkpoint and sequence % 64 == 0:
                    checkpoint('Projecting local UV refit IDs')
                candidates, shells = [], set()
                for point in locations[uv_id]:
                    hits = original.nearest(point, tolerance)
                    if not hits:
                        candidates = []
                        break
                    for _, tri, bary in hits:
                        uv = original.triangles[tri][2].get(name)
                        if uv is None:
                            candidates = []
                            break
                        candidates.append(_blend(uv, bary))
                        shells.update(original.triangles[tri][4][name])
                    else:
                        continue
                    break
                if not candidates or len(shells) != 1:
                    continue
                desired = candidates[0]
                if any(math.hypot((u - desired[0]) * width, (v - desired[1]) * height) > 1e-4
                       for u, v in candidates[1:]):
                    continue
                # Do not move between UDIM tiles, even when a discontinuity lies
                # between interior coordinates rather than exactly on an integer.
                if any(math.floor(a) != math.floor(b) for a, b in zip(coords[uv_id], desired)):
                    continue
                distance = math.hypot((desired[0] - coords[uv_id][0]) * width,
                                      (desired[1] - coords[uv_id][1]) * height)
                if distance > info['maximum_step_texels_per_id']:
                    ratio = info['maximum_step_texels_per_id'] / distance
                    desired = tuple(a + ratio * (b - a) for a, b in zip(coords[uv_id], desired))
                proposed[uv_id] = desired
            if name in observations:
                samples = observations[name]
                fitted = _fit_sampled_interiors(
                    coords, triangles, samples, eligible, (width, height),
                    info['maximum_step_texels_per_id'], checkpoint,
                )
                if fitted and _fit_score(coords, triangles, samples, (width, height), fitted) < (
                        _fit_score(coords, triangles, samples, (width, height), proposed)):
                    if proposed:
                        projected_fallback[name] = (layout, proposed)
                    proposed = fitted
            if proposed:
                proposals[name] = (layout, proposed)
        if not proposals:
            info['reason'] = 'No unambiguous interior IDs in offending patches.'
            return baseline, info
        trial_sets = [proposals]
        if projected_fallback:
            trial_sets.append({**proposals, **projected_fallback})
        trials = [(proposal, fraction) for proposal in trial_sets for fraction in (1., .5, .25)]
        info['max_passes'] = len(trials)
        accepted = None
        for candidate_proposals, fraction in trials:
            if checkpoint:
                checkpoint('Trying local UV refit')
            info['passes'] += 1
            restore()
            changed, valid = {}, True
            for name, (layout, proposed) in candidate_proposals.items():
                coords, _, _, _, _, triangles = layout
                trial = list(coords)
                for uv_id, desired in proposed.items():
                    trial[uv_id] = tuple(a + fraction * (b - a) for a, b in zip(coords[uv_id], desired))
                # Preserve every noncollapsed triangle's sign. Reject any newly
                # collapsed triangle, including collapses without a sign flip.
                for ids in triangles:
                    before, after = _area(coords, ids), _area(trial, ids)
                    if not _orientation_preserved(before, after):
                        valid = False
                        break
                if not valid:
                    break
                result.setUVs([p[0] for p in trial], [p[1] for p in trial], name)
                readback = list(zip(*result.getUVs(name)))
                # Maya stores floats. Audit the assigned values, including
                # cuts and near-degenerate UV triangles, after rounding.
                if (len(readback) != len(coords)
                        or any(point != coords[i] for i, point in enumerate(readback) if i not in proposed)
                        or any(not _orientation_preserved(_area(coords, ids), _area(readback, ids))
                               for ids in triangles)):
                    valid = False
                    break
                changed[name] = sorted(i for i in proposed if readback[i] != coords[i])
            if not valid:
                continue
            trial_report = measure_uv_accuracy(source, result, resolutions=resolutions,
                                               checkpoint=checkpoint, tiled_sets=tiled_sets)
            safe, better = _safe_trial(current, trial_report)
            if safe and better:
                accepted = trial_report
                info.update(status='improved', accepted_passes=1, changed_uv_ids=changed,
                            reason='Accepted nonworsening sampled errors with preserved UV triangle signs.')
                info['accepted_constraints'] = {'max_and_p95_nonworsening': True,
                                                'coverage_unchanged': True,
                                                'new_triangle_flips': 0,
                                                'new_triangle_collapses': 0}
                break
        if accepted is None:
            restore()
            info['reason'] = 'No safe improving trial; original UV arrays restored.'
            return baseline, info
        if checkpoint:
            checkpoint('Local UV refit accepted')
        return accepted, info
    except BaseException:
        restore()
        raise
