"""Build exact static quad candidates from heterogeneous indexed native sheets."""

from collections import Counter, defaultdict
from dataclasses import dataclass
from math import fsum, isfinite, ulp
from time import monotonic

from aminate_bend_mesh import quad_is_distorted, refine, repair_triangles
from maya_retopology_exact_band import (
    _certify_band, _indexed_cuts, _level_cycles, _verify_feature_loops, refine_clipped_triangle_cells,
)
from maya_retopology_global_flow import (
    _boundary_cycles, _edge_faces, _euler, _face_area, audit_global_rows, connected_sheets,
    measure_feature_row_regions,
)
from maya_retopology_indexed_strips import plan_indexed_quad_strips
from maya_retopology_uv_contour import _balance_triangle_centres, _seam_edges, plan_uv_contours


_BASIS = ((1., 0., 0.), (0., 1., 0.), (0., 0., 1.))
_DIAGONALS = (((0, 1, 2), (0, 2, 3)), ((1, 2, 3), (1, 3, 0)))


@dataclass(frozen=True)
class NativeUVSet:
    name: str
    coordinates: tuple
    triangle_corners: tuple


@dataclass(frozen=True)
class PreparedSheet:
    points: tuple
    triangles: tuple
    prepared_triangle_ids: tuple
    raw_triangle_ids: tuple
    raw_corner_weights: tuple
    prepared_vertex_ids: tuple
    source_faces: frozenset
    uv_sets: tuple
    face_materials: tuple


@dataclass(frozen=True)
class OwnerQuadPlan:
    """A proposed plan with one prepared native owner and four weights per quad."""

    points: tuple
    polygons: tuple
    origins: tuple
    loops: tuple


@dataclass(frozen=True)
class ExactMixedSheets:
    points: tuple
    polygons: tuple
    source_faces_by_result_face: tuple
    exact_corner_sources: dict
    native_triangles_by_quad: tuple
    native_corner_sources: tuple
    required_native_splits: frozenset
    sheet_by_face: tuple
    uv_sets: tuple
    face_materials: tuple
    source_edge_children: tuple
    inherited_raw_edges: tuple
    loops: tuple
    quality: dict


def _blend(rows, weights):
    return tuple(fsum(a * b for a, b in zip(axis, weights, strict=True)) for axis in zip(*rows, strict=True))


def _basis(ids, weights):
    by_id = defaultdict(list)
    for index, weight in zip(ids, weights, strict=True):
        if weight > 2e-15:
            by_id[index].append(weight)
    return tuple((i, round(fsum(values), 12)) for i, values in sorted(by_id.items()))


def _allocate_uv(source, samples_by_corner):
    values, exact_ids, rows = [], {}, []
    for samples in samples_by_corner:
        row = []
        for raw, weights in samples:
            source_ids = source.triangle_corners[raw]
            if not source_ids:
                continue
            signature = _basis(source_ids, weights)
            if signature not in exact_ids:
                exact_ids[signature] = len(values)
                values.append(_blend([source.coordinates[i] for i in source_ids], weights))
            row.append(exact_ids[signature])
        if row and len(row) != len(samples):
            raise ValueError("A new face joins mapped and unmapped native corners.")
        rows.append(tuple(row))
    return NativeUVSet(source.name, tuple(values), tuple(rows))


def _orient_area(weights):
    a, b, c = weights
    return (b[1] - a[1]) * (c[2] - a[2]) - (b[2] - a[2]) * (c[1] - a[1])


def _verify_repair_connectivity(faces, origins):
    """Check a supplied repair's per-owner directed partition and full raw rim."""
    sides = defaultdict(Counter)
    weights_by_vertex = {}
    for face, (raw, rows) in zip(faces, origins, strict=True):
        for vertex, row in zip(face, rows, strict=True):
            if weights_by_vertex.setdefault((raw, vertex), row) != row:
                raise ValueError("A repaired vertex changes weights within its original triangle.")
        for a, b in zip(face, face[1:] + face[:1]):
            sides[raw][a, b] += 1
    for raw, directed in sides.items():
        boundary = [[], [], []]
        for (a, b), count in directed.items():
            if count != 1:
                raise ValueError("A repaired triangle contains duplicated indexed sides.")
            if (b, a) in directed:
                continue
            first, last = (weights_by_vertex[raw, vertex] for vertex in (a, b))
            zero = [i for i in range(3) if first[i] == last[i] == 0.]
            if len(zero) != 1:
                raise ValueError("A repaired original triangle has an open interior partition edge.")
            edge, = zero
            boundary[edge].append(tuple(sorted((first[(edge + 1) % 3], last[(edge + 1) % 3]))))
        for spans in boundary:
            spans.sort()
            if (not spans or spans[0][0] != 0. or spans[-1][1] != 1.
                    or any(low >= high for low, high in spans)
                    or any(a[1] != b[0] for a, b in zip(spans, spans[1:]))):
                raise ValueError("Repaired child edges do not cover the complete original indexed triangle rim.")


def _source_storage(points, triangles, original_faces, uv_sets, materials, repaired):
    if any(len(p) != 3 or not all(map(isfinite, p)) for p in points) or not triangles:
        raise ValueError("Exact sheet generation needs finite source positions and native triangles.")
    if (any(len(row) != 3 or len(set(row)) != 3 or any(type(v) is not int or not 0 <= v < len(points) for v in row)
            for row in triangles) or len(original_faces) != len(triangles)
            or any(type(i) is not int or i < 0 for i in original_faces) or len(materials) != len(triangles)):
        raise ValueError("Every native triangle needs three valid indices, its polygon ID and material.")
    if len({uv.name for uv in uv_sets}) != len(uv_sets):
        raise ValueError("UV sets must have unique names.")
    if any(not 0. < _face_area(points, row) < float("inf") for row in triangles):
        raise ValueError("An original native triangle has no finite positive area.")
    for uv in uv_sets:
        if (any(len(coord) != 2 or not all(map(isfinite, coord)) for coord in uv.coordinates)
                or len(uv.triangle_corners) != len(triangles)
                or any(len(row) not in (0, 3) or any(type(v) is not int or not 0 <= v < len(uv.coordinates) for v in row)
                       for row in uv.triangle_corners)):
            raise ValueError("Every UV set needs valid native corner IDs and UV values.")
    supplied_repair = repaired is not None
    if not supplied_repair:
        repaired = repair_triangles(points, triangles, face_uv_corners=[uv.triangle_corners for uv in uv_sets],
                                    face_materials=materials)
    prepared, faces, origins = repaired
    prepared, faces = tuple(map(tuple, prepared)), tuple(map(tuple, faces))
    origins = tuple((raw, tuple(map(tuple, weights))) for raw, weights in origins)
    if (not faces or len(faces) != len(origins)
            or any(len(p) != 3 or not all(map(isfinite, p)) for p in prepared)):
        raise ValueError("Prepared triangles need complete indexed geometry and original provenance.")
    areas = defaultdict(list)
    for face, (raw, weights) in zip(faces, origins, strict=True):
        if (type(raw) is not int or not 0 <= raw < len(triangles)
                or len(face) != 3 or len(set(face)) != 3 or len(weights) != 3
                or any(type(v) is not int or not 0 <= v < len(prepared) for v in face)):
            raise ValueError("Prepared triangles reference inconsistent original native owners.")
        source = tuple(points[v] for v in triangles[raw])
        for vertex, row in zip(face, weights, strict=True):
            if (len(row) != 3 or any(not 0. <= v <= 1. for v in row) or abs(fsum(row) - 1.) > 2e-15
                    or not _same_position(_blend(source, row), prepared[vertex])):
                raise ValueError("A prepared corner moved outside its indexed raw source triangle.")
        areas[raw].append(_orient_area(weights))
    if (len(areas) != len(triangles) or any(abs(fsum(map(abs, values)) - 1.) > 2e-14
            or any(x * values[0] <= 0. for x in values) for values in areas.values())):
        raise ValueError("Fan repair did not partition every raw native triangle exactly once.")
    if supplied_repair:
        _verify_repair_connectivity(faces, origins)
    return prepared, faces, origins


def _same_position(expected, actual):
    return all(isfinite(a) and isfinite(b) and abs(a - b) <= max(2e-12, 16 * ulp(a))
               for a, b in zip(expected, actual, strict=True))


def _compose(origins, owner, weights):
    raw, corners = origins[owner]
    return raw, _blend(corners, weights)


def _prepared_sheet(points, triangles, origins, member_faces, source_faces, uv, material):
    indices = sorted({v for i in member_faces for v in triangles[i]})
    local = {v: i for i, v in enumerate(indices)}
    rows = tuple(origins[i] for i in member_faces)
    raw_ids = tuple(raw for raw, _ in rows)
    samples = tuple(tuple((raw, corner) for corner in weights) for raw, weights in rows)
    prepared_uv = tuple(_allocate_uv(uv_set, samples) for uv_set in uv)
    sheet = PreparedSheet(tuple(points[v] for v in indices),
                          tuple(tuple(local[v] for v in triangles[i]) for i in member_faces),
                          tuple(member_faces), raw_ids, tuple(weights for _, weights in rows), tuple(indices),
                          frozenset(source_faces[i] for i in raw_ids),
                          prepared_uv, tuple(material[i] for i in raw_ids))
    return sheet, rows, indices


def _owner_plan(sheet, proposed, checkpoint):
    points, faces, origins = proposed.points, proposed.polygons, proposed.origins
    loops = tuple(map(tuple, proposed.loops))
    if (len(origins) != len(faces) or not faces or any(len(face) != 4 for face in faces)
            or any(len(weights) != 4 or not 0 <= owner < len(sheet.triangles) for owner, weights in origins)):
        raise ValueError("An exact sheet needs one native owner and four corners per output quad.")
    for face, (owner, weights) in zip(faces, origins, strict=True):
        source = tuple(sheet.points[v] for v in sheet.triangles[owner])
        if any(not _same_position(_blend(source, row), points[v]) for v, row in zip(face, weights, strict=True)):
            raise ValueError("An exact sheet plan moved a corner beyond its native owner.")
    if ((_euler(sheet.triangles), len(_boundary_cycles(sheet.triangles)))
            != (_euler(faces), len(_boundary_cycles(faces)))):
        raise ValueError("An exact sheet plan changed indexed topology or the number of physical openings.")
    exact = _certify_band(sheet.triangles, points, faces, origins, loops, (), (), checkpoint)
    rotated = [face[1:] + face[:1] for face in faces]
    rotated_origins = [(owner, rows[1:] + rows[:1]) for owner, rows in origins]
    other = _certify_band(sheet.triangles, points, rotated, rotated_origins, loops, (), (), checkpoint)
    if exact.source_edges != other.source_edges:
        raise ValueError("The two native interpretations disagree about inherited indexed borders.")
    by_corner = tuple(tuple((owner, row) for row in rows) for owner, rows in origins)
    native = tuple(tuple(tuple(samples[i] for i in tri) for tri in _DIAGONALS[0]) for samples in by_corner)
    return exact.source_edges, by_corner, native


def _strip_plan(sheet, protected, checkpoint):
    plan = plan_indexed_quad_strips(sheet.points, sheet.triangles, face_materials=sheet.face_materials,
                                    uv_corner_sets=[uv.triangle_corners for uv in sheet.uv_sets],
                                    excluded_diagonals=protected,
                                    checkpoint=checkpoint)
    by_native = []
    for owners, corner_indices in zip(plan.native_source_triangles_by_quad, plan.native_source_corners_by_quad, strict=True):
        by_native.append(tuple(tuple((owner, _BASIS[corner]) for corner in indices)
                               for owner, indices in zip(owners, corner_indices, strict=True)))
    native_edges = _edge_faces(sheet.triangles)
    edge_map = {edge: edge for edge in _edge_faces(plan.polygons) if edge in native_edges}
    return plan, edge_map, tuple(by_native)


def _guide_cycles(triangles, incidence, values, levels, checkpoint):
    first, center, last = (
        [(cycle, {owner for _, _, owner in cycle}) for cycle in
         _level_cycles(triangles, incidence, values, level, checkpoint)]
        for level in levels
    )
    for cycle, owners in center:
        if not 6 <= len(cycle) <= 64:
            continue
        flanks = []
        for choices in (first, last):
            match = max(choices, key=lambda row: len(row[1] & owners), default=None)
            if match is None or len(match[1] & owners) * 2 < min(len(match[1]), len(owners)):
                break
            flanks.append(match)
        if len(flanks) == 2:
            yield (flanks[0][0], cycle, flanks[1][0]), owners | flanks[0][1] | flanks[1][1]


def _source_owned_plan(sheet, checkpoint):
    """Retain the original triangle owners while adding three-row branch collars."""
    from maya_retopology_feature_guides import _levels, build_feature_fields

    points, triangles = sheet.points, sheet.triangles
    fields = build_feature_fields(points, triangles, checkpoint=checkpoint)
    if not fields:
        return None
    incidence = _edge_faces(triangles)
    cuts, samples, cycles, occupied = {}, {}, [], set()
    for values, levels in fields:
        if len(levels) != 3:
            continue
        center = levels[1]
        # Retry closer support on the same source branch when the wider collar
        # reaches a junction. Leave previously selected collars intact.
        options = [levels]
        for fraction in (.35, .22, .12):
            step = (levels[-1] - levels[0]) * fraction
            narrow = _levels(values, (center - step, center + step), step * .1)
            if len(narrow) == 2:
                options.append((narrow[0], center, narrow[1]))
        for stations in options:
            candidates = _guide_cycles(triangles, incidence, values, stations, checkpoint)
            chosen = min(((rings, owners) for rings, owners in candidates if owners.isdisjoint(occupied)),
                         key=lambda row: (len(row[1]), min(row[1])), default=None)
            if chosen is None:
                continue
            rings, owners = chosen
            try:
                new_cuts, new_samples, _ = _indexed_cuts(triangles, incidence, values, stations, rings, 3)
                local_points, local_faces, _, local_loops = refine_clipped_triangle_cells(
                    points, triangles, new_cuts, new_samples, rings, list(points), [], [], {}, checkpoint)
            except ValueError:
                continue
            regions = measure_feature_row_regions(local_points, local_faces, local_loops)
            if any(2 * row["distorted_incident_quads"] >= row["incident_quads"] for row in regions):
                continue
            offset = len(cycles)
            cuts.update((owner, [(row + offset, a, b) for row, a, b in entries])
                        for owner, entries in new_cuts.items())
            samples.update(((row + offset, edge), t) for (row, edge), t in new_samples.items())
            cycles.extend(rings)
            occupied.update(owners)
            break
        if len(cycles) == 12:
            break
    if not cycles:
        return None

    mids = {}
    output, faces, origins, _ = refine(points, triangles, (), edge_midpoints=mids)
    output, faces, origins, loops = refine_clipped_triangle_cells(
        points, triangles, cuts, samples, cycles, output, faces, origins, mids, checkpoint)
    retained = set(range(len(points))).union(v for face in faces for v in face)
    indices = {vertex: number for number, vertex in enumerate(sorted(retained))}
    return OwnerQuadPlan(tuple(output[v] for v in sorted(retained)),
                         tuple(tuple(indices[v] for v in face) for face in faces), tuple(origins),
                         tuple(tuple(indices[v] for v in ring) for ring in loops))


def _boundary_knots(sheet, plan, selected):
    faces = [plan.polygons[i] for i in selected]
    boundary = {v for edge, owners in _edge_faces(faces).items() if len(owners) == 1 for v in edge}
    knots = defaultdict(dict)
    for i in selected:
        owner, rows = plan.origins[i]
        for vertex, row in zip(plan.polygons[i], rows, strict=True):
            if vertex in boundary:
                support = tuple(sorted((source, weight) for source, weight in
                                       zip(sheet.triangles[owner], row, strict=True) if weight > 0.))
                knots[tuple(source for source, _ in support)][vertex] = tuple(w for _, w in support)
    return knots


def _insert_collar(sheet, baseline, guided, region, rings, checkpoint):
    old_patch = [i for i, (owner, _) in enumerate(baseline.origins) if owner in region]
    new_patch = [i for i, (owner, _) in enumerate(guided.origins) if owner in region]
    old_knots = _boundary_knots(sheet, baseline, old_patch)
    new_knots = _boundary_knots(sheet, guided, new_patch)
    if (old_knots.keys() != new_knots.keys()
            or any(len(row) != len(old_knots[support]) for support, row in new_knots.items())):
        return None
    protected = {v for ring in baseline.loops for v in ring}
    if any(protected.intersection(baseline.polygons[i]) for i in old_patch):
        return None
    borrowed = {}
    for support, new in new_knots.items():
        old = old_knots[support]
        for a, b in zip(sorted(new, key=new.get), sorted(old, key=old.get), strict=True):
            borrowed[a] = b, dict(zip(support, old[b], strict=True))
    if any(v in borrowed for ring in rings for v in ring):
        return None

    points = list(baseline.points)
    indices = {v: v for v in range(len(sheet.points))}
    indices.update((a, b) for a, (b, _) in borrowed.items())
    old_patch = set(old_patch)
    faces = [f for i, f in enumerate(baseline.polygons) if i not in old_patch]
    origins = [row for i, row in enumerate(baseline.origins) if i not in old_patch]
    for i in new_patch:
        face, (owner, rows) = guided.polygons[i], guided.origins[i]
        polygon, weights = [], []
        for vertex, row in zip(face, rows, strict=True):
            if vertex not in indices:
                indices[vertex] = len(points)
                points.append(guided.points[vertex])
            polygon.append(indices[vertex])
            if vertex in borrowed:
                support = borrowed[vertex][1]
                row = tuple(support.get(v, 0.) for v in sheet.triangles[owner])
            weights.append(row)
        faces.append(tuple(polygon))
        origins.append((owner, tuple(weights)))
    loops = baseline.loops + tuple(tuple(indices[v] for v in ring) for ring in rings)
    used = sorted(set(range(len(sheet.points))).union(v for face in faces for v in face))
    compact = {v: i for i, v in enumerate(used)}
    proposed = OwnerQuadPlan(tuple(points[v] for v in used),
                             tuple(tuple(compact[v] for v in face) for face in faces), tuple(origins),
                             tuple(tuple(compact[v] for v in ring) for ring in loops))
    try:
        _owner_plan(sheet, proposed, checkpoint)
    except ValueError:
        return None
    rows = measure_feature_row_regions(proposed.points, proposed.polygons, proposed.loops[-len(rings):])
    if any(2 * row["distorted_incident_quads"] >= row["incident_quads"] for row in rows):
        return None
    return proposed


def _merge_source_collars(sheet, baseline, guided, checkpoint):
    incidence = _edge_faces(guided.polygons)
    accepted = baseline
    for start in range(0, len(guided.loops), 3):
        rings = guided.loops[start:start + 3]
        region = {guided.origins[i][0] for ring in rings for a, b in zip(ring, ring[1:] + ring[:1])
                  for i in incidence[tuple(sorted((a, b)))]}
        trial = _insert_collar(sheet, accepted, guided, region, rings, checkpoint)
        if trial is not None:
            accepted = trial
    return accepted if accepted is not baseline else None


def _select_sheet(sheet, preferred, use_strip, protected, contour_seconds, checkpoint):
    if preferred is not None:
        requested = preferred(sheet)
        if requested is not None:
            edges, corners, native = _owner_plan(sheet, requested, checkpoint)
            return "protected_exact_plan", requested, edges, corners, native, requested.loops
    if use_strip:
        try:
            strip, edges, native = _strip_plan(sheet, protected, checkpoint)
        except ValueError:
            pass
        else:
            return "indexed_strips", strip, edges, (), native, strip.closed_loops
    if contour_seconds > 0.:
        deadline = monotonic() + contour_seconds
        for uv in sheet.uv_sets:
            remaining = deadline - monotonic()
            if remaining <= 0.:
                break
            trial = plan_uv_contours(sheet.points, sheet.triangles, uv.triangle_corners, uv.coordinates,
                                     checkpoint=checkpoint, seconds=remaining)
            if trial:
                proposed, _ = trial
                edges, corners, native = _owner_plan(sheet, proposed, checkpoint)
                return "uv_contours", proposed, edges, corners, native, proposed.loops
    points, faces, origins, _ = refine(sheet.points, sheet.triangles, ())
    _balance_triangle_centres(sheet.points, sheet.triangles, points, faces, origins, checkpoint)
    exact = OwnerQuadPlan(points, faces, origins, ())
    edges, corners, native = _owner_plan(sheet, exact, checkpoint)
    return "exact_owner_subdivision", exact, edges, corners, native, ()


def _material_borders(faces, materials):
    return {edge for edge, uses in _edge_faces(faces).items()
            if len(uses) == 2 and materials[uses[0]] != materials[uses[1]]}


def _raw_edge_ancestors(sheet, raw_triangles):
    ancestors = {}
    for tri, raw, weights in zip(sheet.triangles, sheet.raw_triangle_ids, sheet.raw_corner_weights, strict=True):
        for a, b in ((0, 1), (1, 2), (2, 0)):
            support = tuple(sorted(v for i, v in enumerate(raw_triangles[raw])
                                   if weights[a][i] > 0. or weights[b][i] > 0.))
            if len(support) == 2:
                edge = tuple(sorted((tri[a], tri[b])))
                if ancestors.setdefault(edge, support) != support:
                    raise ValueError("A repaired edge joins two different original indexed sides.")
    return ancestors


def plan_exact_mixed_sheets(points, native_triangles, native_faces, *, uv_sets=(), materials=None, repaired=None,
                           preferred_sheet_plan=None, paired_strips=True, excluded_strip_sheets=(),
                           protected_native_edges=(), sheet_plan_cache=None, contour_seconds=45.,
                           sheet_contour_seconds=22., rebalance_contours=True, rebalance_strips=True,
                           excluded_sparse_strip_sheets=(), synchronize_coincident_edges=True,
                           coincident_contact_pairs=(), checkpoint=None, source_guides=False):
    """Return exact full-mesh static geometry and original native corner owners.

    Native triangles and their original polygon numbers follow Maya native
    order. UV sets use that same triangle corner order and may contain empty
    rows. An optional trusted repair supplies points, triangles, and their
    raw native triangle IDs/weights in the format of repair_triangles.
    preferred_sheet_plan can supply a prepared owner-internal quad plan for
    marked guides. Each such plan is re-certified on both diagonals. Merged
    strip quads require their specified native split after mesh creation.
    Protected original vertex pairs remain in the mesh, including their
    exact subdivided children in inherited_raw_edges.
    An operation-local sheet_plan_cache preserves verified sheet selections
    when a native split retry changes the eligibility of other sheets. Reuse
    requires identical prepared source data, protected edges and chooser.
    Automatic contour sheets may redistribute existing, unprotected knots
    inside the same native owners. Explicit preferred plans stay fixed.
    Eligible narrow strips may gain exact, rim-preserving interior rows when
    the combined candidate reduces severe area without raising its severe
    quad fraction. A native split retry can omit sparse refinements on
    specific original sheet scopes while retaining its existing strip plan.
    A contact retry can supply witnessed pairs of prepared triangle IDs in
    coincident_contact_pairs. Exact coincident segments may then share a
    subdivision pattern while retaining independent sides and guide rows.
    Source guides build exact closed branch collars on sheets that lack
    an existing indexed strip.
    """
    if any(not isfinite(value) or value < 0. for value in (contour_seconds, sheet_contour_seconds)):
        raise ValueError("UV contour search needs finite nonnegative time budgets.")
    points, raw_triangles, native_faces = tuple(map(tuple, points)), tuple(map(tuple, native_triangles)), tuple(native_faces)
    uv_sets = tuple(uv_sets)
    materials = (None,) * len(raw_triangles) if materials is None else tuple(materials)
    prepared, triangles, ancestry = _source_storage(points, raw_triangles, native_faces, uv_sets, materials, repaired)
    coincident_contact_pairs = tuple(coincident_contact_pairs) if synchronize_coincident_edges else ()
    if any(len(pair) != 2 or pair[0] == pair[1] or any(
            not isinstance(owner, int) or not 0 <= owner < len(triangles) for owner in pair)
           for pair in coincident_contact_pairs):
        raise ValueError("Coincident-contact retry needs distinct prepared triangle ID pairs.")
    protected = {tuple(sorted(edge)) for edge in protected_native_edges}
    if protected and not protected <= _edge_faces(raw_triangles).keys():
        raise ValueError("A protected edge does not exist in the original indexed native triangles.")
    sheets = sorted((sorted(row) for row in connected_sheets(triangles)), key=lambda row: (-len(row), row[0]))
    excluded = {frozenset(scope) for scope in excluded_strip_sheets}
    deadline = monotonic() + contour_seconds
    positions, polygons, face_scopes, native, native_sources, output_uv_corners = [], [], [], [], [], []
    output_materials, sheet_by_face, edge_children, loops, summaries = [], [], [], [], []
    inherited_raw_edges = []
    singleton, required_splits, seen_faces = {}, set(), set()
    prepared_owners, prepared_weights, split_prepared_owners = [], [], set()
    planned = []

    for members in sheets:
        if checkpoint:
            checkpoint("Planning exact indexed topology for the next original sheet…")
        sheet, origins, original_vertices = _prepared_sheet(
            prepared, triangles, ancestry, members, native_faces, uv_sets, materials)
        if seen_faces & sheet.source_faces:
            raise ValueError("One original polygon belongs to multiple prepared sheets.")
        seen_faces.update(sheet.source_faces)
        budget = min(sheet_contour_seconds, deadline - monotonic())
        raw_edges = _raw_edge_ancestors(sheet, raw_triangles)
        local_protected = {edge for edge, raw in raw_edges.items() if raw in protected}
        allow_strip = paired_strips and sheet.source_faces not in excluded
        cache_key = sheet.source_faces, allow_strip
        snapshot = sheet, frozenset(local_protected), preferred_sheet_plan, rebalance_contours, source_guides
        cached = None if sheet_plan_cache is None else sheet_plan_cache.get(cache_key)
        rebalance = None
        if cached is not None and cached[0] == snapshot:
            _, selected, rebalance = cached
        else:
            selected = _select_sheet(sheet, preferred_sheet_plan, allow_strip, local_protected, budget, checkpoint)
            if rebalance_contours and selected[0] == "uv_contours":
                # Loading locally also leaves exact strip/subdivision-only jobs
                # independent of the optional contour optimizer.
                from maya_retopology_exact_flow_rebalance import rebalance_exact_sheet

                started = monotonic()
                improved, trial = rebalance_exact_sheet(sheet, selected[1], protected_edges=local_protected,
                                                       checkpoint=checkpoint)
                if trial["accepted"]:
                    child_edges, source_corners, source_native = _owner_plan(sheet, improved, checkpoint)
                    selected = selected[0], improved, child_edges, source_corners, source_native, improved.loops
                rebalance = {
                    "accepted": trial["accepted"], "moved_vertices": trial["moved_vertices"],
                    "before": _row_comparison(trial["before"]), "after": _row_comparison(trial["after"]),
                }
                # Optimization must not consume later sheets' contour search time.
                deadline += monotonic() - started
            if source_guides and selected[0] in ("uv_contours", "exact_owner_subdivision"):
                started = monotonic()
                try:
                    guided = _source_owned_plan(sheet, checkpoint)
                    combined = _merge_source_collars(sheet, selected[1], guided, checkpoint) if guided else None
                    if combined:
                        child_edges, source_corners, source_native = _owner_plan(sheet, combined, checkpoint)
                        selected = ("source_owned_feature_collars", combined, child_edges, source_corners,
                                    source_native, combined.loops)
                except ValueError:
                    pass
                finally:
                    deadline += monotonic() - started
        planned.append((sheet, selected, local_protected, origins, original_vertices, raw_edges, rebalance,
                        cache_key, snapshot))
    corridor_choices = {}
    if rebalance_strips:
        from maya_retopology_indexed_sparse_corridor import rebalance_indexed_strips

        corridor_choices = rebalance_indexed_strips([row[:3] for row in planned],
                                                     excluded=excluded_sparse_strip_sheets, checkpoint=checkpoint)
    for sheet_index, row in enumerate(planned):
        sheet, baseline, local_protected, origins, original_vertices, raw_edges, rebalance, cache_key, snapshot = row
        selected = corridor_choices.get(sheet_index, baseline)
        method, plan, edges, corners, by_native, rings = selected
        if not local_protected <= set(edges.values()):
            raise ValueError("An exact sheet plan removed a protected original indexed edge.")
        vertex_offset, face_offset = len(positions), len(polygons)
        positions.extend(plan.points)
        polygons.extend(tuple(v + vertex_offset for v in face) for face in plan.polygons)
        sheet_by_face.extend([sheet_index] * len(plan.polygons))
        loops.extend(tuple(v + vertex_offset for v in row) for row in rings)
        edge_children.extend((tuple(v + vertex_offset for v in child), tuple(original_vertices[v] for v in parent))
                             for child, parent in edges.items())
        inherited_raw_edges.extend((tuple(v + vertex_offset for v in child), raw_edges[parent])
                                   for child, parent in edges.items() if parent in raw_edges)
        sheet_uv_corners = []
        for face, (poly, rows) in enumerate(zip(plan.polygons, by_native, strict=True), face_offset):
            triangles_out = tuple(tuple(poly[slot] + vertex_offset for slot in slots) for slots in _DIAGONALS[0])
            native.append(triangles_out)
            composed = tuple(tuple(_compose(origins, owner, weights) for owner, weights in row) for row in rows)
            native_sources.append(composed)
            raw_ids = {raw for row in composed for raw, _ in row}
            face_scopes.append(frozenset(native_faces[i] for i in raw_ids))
            labels = {materials[i] for i in raw_ids}
            if len(labels) != 1:
                raise ValueError("A new quad crosses an original material border.")
            output_materials.append(next(iter(labels)))
            if corners and (face_corners := corners[face - face_offset]):
                samples = tuple(_compose(origins, owner, weights) for owner, weights in face_corners)
                singleton[face] = samples
                if coincident_contact_pairs:
                    owner = face_corners[0][0]
                    if any(other != owner for other, _ in face_corners):
                        raise ValueError("A certified owner-internal quad has several prepared owners.")
                    prepared_owners.append(sheet.prepared_triangle_ids[owner])
                    prepared_weights.append(tuple(weights for _, weights in face_corners))
            else:
                required_splits.add(face)
                if coincident_contact_pairs:
                    prepared_owners.append(None)
                    prepared_weights.append(())
                    split_prepared_owners.update(sheet.prepared_triangle_ids[owner] for row in rows for owner, _ in row)
                at_vertex = defaultdict(list)
                for tri, row in zip(triangles_out, composed, strict=True):
                    for v, sample in zip(tri, row, strict=True):
                        at_vertex[v].append(sample)
                for choices in at_vertex.values():
                    for uv in uv_sets:
                        keys = {(_basis(uv.triangle_corners[raw], weights) if uv.triangle_corners[raw] else ())
                                for raw, weights in choices}
                        if len(keys) != 1:
                            raise ValueError("A merged native diagonal would remove an original UV cut.")
                samples = tuple(at_vertex[v + vertex_offset][0] for v in poly)
            sheet_uv_corners.append(samples)
        for original_uv, prepared_uv in zip(uv_sets, sheet.uv_sets, strict=True):
            observed = _allocate_uv(original_uv, sheet_uv_corners)
            old = _seam_edges(sheet.triangles, prepared_uv.triangle_corners)
            new = _seam_edges(plan.polygons, observed.triangle_corners)
            if new != {child for child, parent in edges.items() if parent in old}:
                raise ValueError("An exact sheet plan changed an indexed original UV seam.")
        source_borders = _material_borders(sheet.triangles, sheet.face_materials)
        result_borders = _material_borders(plan.polygons, output_materials[face_offset:])
        if result_borders != {child for child, parent in edges.items() if parent in source_borders}:
            raise ValueError("An exact sheet plan changed an indexed original material seam.")
        if sheet_plan_cache is not None:
            sheet_plan_cache[cache_key] = snapshot, baseline, rebalance
        output_uv_corners.extend(sheet_uv_corners)
        rows = audit_global_rows(plan.points, plan.polygons, checkpoint=checkpoint)
        summaries.append(dict(method=method, source_polygons=len(sheet.source_faces),
                              source_polygon_ids=tuple(sorted(sheet.source_faces)),
                              prepared_native_triangles=len(sheet.triangles), output_quads=len(plan.polygons),
                              guide_loops=len(rings), regular_row_area_fraction=rows["global_row_area_fraction"],
                              severe_quads=sum(quad_is_distorted([plan.points[v] for v in q]) for q in plan.polygons)))
        if rebalance is not None:
            summaries[-1]["contour_rebalance"] = rebalance
        if sheet_index in corridor_choices:
            old_plan = baseline[1]
            summaries[-1]["sparse_corridors"] = {"added_quads": len(plan.polygons) - len(old_plan.polygons),
                                                  "before_guide_loops": len(baseline[-1])}
    _verify_feature_loops(polygons, loops, checkpoint)
    quality = dict(sheet_count=len(sheets), original_native_triangle_count=len(raw_triangles),
                   output_quad_count=len(polygons), required_native_split_count=len(required_splits),
                   sheet_plans=tuple(summaries), guide_loop_count=len(loops))
    candidate = ExactMixedSheets(tuple(positions), tuple(polygons), tuple(face_scopes), singleton, tuple(native),
                                 tuple(native_sources), frozenset(required_splits), tuple(sheet_by_face),
                                 tuple(_allocate_uv(uv, output_uv_corners) for uv in uv_sets), tuple(output_materials),
                                 tuple(edge_children), tuple(inherited_raw_edges), tuple(loops), quality)
    if coincident_contact_pairs:
        from maya_retopology_coincident_knots import synchronize_exact_mixed_candidate

        candidate = synchronize_exact_mixed_candidate(
            candidate, prepared, triangles, ancestry, prepared_owners, prepared_weights,
            split_prepared_owners, uv_sets, output_uv_corners, contact_pairs=coincident_contact_pairs,
            checkpoint=checkpoint)
    return candidate


def _row_comparison(quality):
    fields = ("severe_faces", "severe_area_fraction", "global_row_area_fraction",
              "global_two_direction_row_area_fraction")
    return {field: quality[field] for field in fields}


def resolve_native_corner_sources(plan, native_readback):
    """Resolve raw provenance in the actual ordered triangles, rejecting changed strip splits."""
    result = []
    for face, (quad, actual) in enumerate(zip(plan.polygons, native_readback, strict=True)):
        actual = tuple(map(tuple, actual))
        options = _DIAGONALS[:1] if face in plan.required_native_splits else _DIAGONALS
        for option in options:
            expected = tuple(tuple(quad[i] for i in slots) for slots in option)
            face_by_cycle = {frozenset(row): i for i, row in enumerate(expected)}
            if len(actual) != 2 or {frozenset(row) for row in actual} != face_by_cycle.keys():
                continue
            aligned = []
            for row in actual:
                slot = face_by_cycle[frozenset(row)]
                triangle = expected[slot]
                rotation = triangle.index(row[0])
                if row != triangle[rotation:] + triangle[:rotation]:
                    break
                if face in plan.required_native_splits:
                    raw = plan.native_corner_sources[face][slot]
                    aligned.append(raw[rotation:] + raw[:rotation])
                else:
                    aligned.append(tuple(plan.exact_corner_sources[face][quad.index(v)] for v in row))
            if len(aligned) == 2:
                result.append(tuple(aligned))
                break
        else:
            raise ValueError(f"Native triangulation changed orientation or a registered split on quad {face}.")
    return tuple(result)
