"""Create and verify a static Maya mesh from the exact mixed-sheet planner."""

from array import array
from collections import defaultdict
from dataclasses import dataclass
from itertools import chain
from math import dist, fsum, isfinite
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from maya_retopology_exact_mixed_sheets import (
    NativeUVSet,
    plan_exact_mixed_sheets,
    resolve_native_corner_sources,
)
from maya_retopology_indexed_strips import mismatched_native_quad_ids


@dataclass(frozen=True)
class _Source:
    points: tuple
    triangles: tuple
    owners: tuple
    uv_sets: tuple
    materials: tuple
    smooth: dict
    edge_creases: dict
    vertex_creases: dict
    normal_ids: tuple
    normal_vectors: tuple
    locked_normals: frozenset


def _read_source(source, guided, om, checkpoint):
    from maya_retopology_indexed_strips_native import _vertex_creases
    from maya_retopology_materials import face_materials
    from maya_retopology_quad_recovery import _edge_attributes, _native_faces
    from maya_retopology_sector_validation import read_locked_normals

    point_rows = tuple(tuple(p)[:3] for p in source.getPoints(om.MSpace.kObject))
    native = _native_faces(source)
    polygons = tuple(tuple(source.getPolygonVertices(face)) for face in range(source.numPolygons))
    if (any(len(poly) < 3 or len(poly) != len(set(poly)) for poly in polygons)
            or source.getHoles() or len(source.getInvisibleFaces())):
        raise ValueError("An original polygon has an unsupported hole, visibility flag or vertex ring.")
    if any(len(rows) != len(poly) - 2 for rows, poly in zip(native, polygons, strict=True)):
        raise ValueError("An original face has incomplete evaluated Maya triangles.")
    owners = tuple(face for face, rows in enumerate(native) for _ in rows)
    triangles = tuple(tri for rows in native for tri in rows)
    if {v for tri in triangles for v in tri} != set(range(len(point_rows))):
        raise ValueError("An original vertex has no native surface coverage.")
    corner_order = tuple(tuple(polygons[face].index(v) for v in tri)
                         for face, tri in zip(owners, triangles, strict=True))
    counts, normal_ids, normal_vectors, locked = read_locked_normals(source)
    if counts != tuple(map(len, polygons)) or sum(counts) != len(normal_ids):
        raise ValueError("Original indexed normal corners are incomplete.")
    normals = iter(normal_ids)
    by_polygon = tuple(tuple(next(normals) for _ in range(count)) for count in counts)
    native_normals = tuple(tuple(by_polygon[face][i] for i in order)
                          for face, order in zip(owners, corner_order, strict=True))
    uv_sets = []
    for name in source.getUVSetNames():
        if source.isUVSetPerInstance(name):
            raise ValueError(f"{name} contains per-instance UV assignments.")
        rows = tuple(guided._uv_face_ids(source, name))
        if any(len(row) not in (0, len(poly)) for row, poly in zip(rows, polygons, strict=True)):
            raise ValueError(f"{name} has incomplete indexed UV corners.")
        corners = tuple(tuple(rows[face][i] for i in order) if rows[face] else ()
                        for face, order in zip(owners, corner_order, strict=True))
        uv_sets.append(NativeUVSet(name, tuple(zip(*source.getUVs(name), strict=True)), corners))
    materials = face_materials(source, checkpoint=checkpoint)
    smooth, creases = _edge_attributes(source)
    return _Source(point_rows, triangles, owners, tuple(uv_sets), tuple(materials[face] for face in owners),
                   smooth, creases, _vertex_creases(source), native_normals, normal_vectors, frozenset(locked))


def _normal_protected_edges(source):
    if not source.locked_normals:
        return set()
    rows = defaultdict(set)
    for triangle, ids in zip(source.triangles, source.normal_ids, strict=True):
        for a, b in ((0, 1), (1, 2), (2, 0)):
            if triangle[a] > triangle[b]:
                a, b = b, a
            edge = triangle[a], triangle[b]
            rows[edge].add((ids[a], ids[b]))
    protected = set()
    for edge, pairs in rows.items():
        if len(pairs) < 2:
            continue
        for side in zip(*pairs, strict=True):
            locks = set(side) & source.locked_normals
            if locks and (locks != set(side) or any(
                    dist(source.normal_vectors[side[0]], source.normal_vectors[index]) > 1e-6
                    for index in side[1:])):
                protected.add(edge)
                break
    return protected


def _redundant_hard_edges(source):
    """Find hard flags on continuous, fully locked, two-sided diagonal candidates."""
    if not source.locked_normals:
        return set()
    hard = {edge for edge, smooth in source.smooth.items() if not smooth} - source.edge_creases.keys()
    incidences = defaultdict(list)
    for owner, tri in enumerate(source.triangles):
        for a, b in ((0, 1), (1, 2), (2, 0)):
            ascending = tri[a] < tri[b]
            first, last = (a, b) if ascending else (b, a)
            edge = tri[first], tri[last]
            if edge in hard:
                incidences[edge].append((owner, first, last, ascending))

    def sides(owner, a, b, _):
        ids = source.normal_ids[owner][a], source.normal_ids[owner][b]
        uv = tuple((uv_rows[a], uv_rows[b]) if (uv_rows := layout.triangle_corners[owner]) else ()
                   for layout in source.uv_sets)
        return ids, uv, source.materials[owner]

    redundant = set()
    for edge, incident in incidences.items():
        if len(incident) != 2 or incident[0][-1] == incident[1][-1]:
            continue
        first, second = (sides(*row) for row in incident)
        if first[1:] != second[1:] or not source.locked_normals.issuperset(first[0] + second[0]):
            continue
        if all(dist(source.normal_vectors[a], source.normal_vectors[b]) <= 1e-6
               for a, b in zip(first[0], second[0], strict=True)):
            redundant.add(edge)
    return redundant


def _prepared_source(world_points, data):
    """Use the same world-space fan selection as the common native verifier."""
    from aminate_bend_mesh import repair_triangles

    points, triangles, origins = repair_triangles(world_points, data.triangles,
                                                 face_uv_corners=[uv.triangle_corners for uv in data.uv_sets],
                                                 face_materials=data.materials)
    positions = [None] * len(points)
    for tri, (owner, rows) in zip(triangles, origins, strict=True):
        axes = tuple(zip(*(data.points[v] for v in data.triangles[owner])))
        for v, weights in zip(tri, rows, strict=True):
            if positions[v] is None:
                positions[v] = tuple(fsum(p * weight for p, weight in zip(axis, weights, strict=True)) for axis in axes)
    return positions, triangles, origins


def _retry_sheet_scopes(plan, missed_faces):
    sheets = {plan.sheet_by_face[face] for face in missed_faces}
    return frozenset(frozenset(plan.quality["sheet_plans"][sheet]["source_polygon_ids"]) for sheet in sheets)


def _retry_native_refinement(plan, missed_faces):
    missed = _retry_sheet_scopes(plan, missed_faces)
    sparse = {frozenset(row["source_polygon_ids"]) for row in plan.quality["sheet_plans"]
              if row.get("sparse_corridors")}
    return missed & sparse, missed - sparse


def _contact_owner_ids(source, data, prepared_origins):
    """Map contact-report owners to the planner's exact prepared triangle order."""
    def ancestry_keys(triangles, owners, origins):
        keys = []
        for owner, rows in origins:
            triangle = triangles[owner]
            order = sorted(range(3), key=triangle.__getitem__)
            keys.append((owners[owner], tuple(triangle[i] for i in order),
                         tuple(sorted(tuple(row[i] for i in order) for row in rows))))
        return tuple(keys)

    planned = ancestry_keys(data.triangles, data.owners, prepared_origins)
    layout = source.layout
    basis = ((1., 0., 0.), (0., 1., 0.), (0., 0., 1.))
    observed_origins = source.prepared_affine_origins
    if not source.contact_repaired:
        observed_origins = tuple((i, basis) for i in range(len(layout.triangles)))
    observed = ancestry_keys(layout.triangles, layout.owners, observed_origins)
    reverse = {key: i for i, key in enumerate(planned)}
    if len(reverse) != len(planned) or len(observed) != len(planned) or set(observed) != reverse.keys():
        return ()
    return tuple(reverse[key] for key in observed)


def _reciprocal_witnesses(contact, owner_ids):
    """Rank measured missing segment intervals in planner IDs, peak first."""
    if (not owner_ids or contact.get("reciprocal_status") != "missing"
            or not contact.get("source_scan_complete") or not contact.get("result_scan_complete")):
        return ()
    rows = (*contact.get("reciprocal_ranked_segment_gaps", ()), *contact.get("reciprocal_missing_pairs", ()),
            contact.get("reciprocal_peak_gap_witness") or {})
    gaps = {}
    for row in rows:
        owners = row.get("prepared_source_triangles", ())
        bounds = row.get("farthest_gap_bracket_world")
        if (row.get("region_dimension", 1) != 1 or len(owners) != 2 or owners[0] == owners[1]
                or not all(type(i) is int and 0 <= i < len(owner_ids) for i in owners)
                or not bounds or len(bounds) != 2 or not all(isfinite(x) for x in bounds)
                or not 0. < bounds[0] <= bounds[1]):
            continue
        pair = tuple(sorted(owner_ids[i] for i in owners))
        gaps[pair] = max(gaps.get(pair, 0.), bounds[0])
    return tuple(sorted(gaps, key=lambda pair: (-gaps[pair], pair)))


def _disjoint_contact_group(ranked, limit):
    owners, group = set(), []
    for pair in ranked:
        if owners.isdisjoint(pair):
            group.append(pair)
            owners.update(pair)
            if len(group) == limit:
                break
    return tuple(group)


def _contact_counts(attempt):
    contact = attempt.get("quality", {}).get("global_contact", {})
    return dict(status=contact.get("status"), introduced_pairs=contact.get("introduced_pair_count"),
                unregistered_owner_pairs=contact.get("unregistered_owner_contact_count"),
                reciprocal_missing_pairs=contact.get("reciprocal_missing_pair_count"),
                reciprocal_gap_world=contact.get("reciprocal_farthest_gap_lower_world"),
                introduced_excess_world=contact.get("peak_unmatched_excess_world"))


def _contact_improved(previous, measured):
    if None in previous.values() or None in measured.values():
        return False
    keys = ("introduced_pairs", "unregistered_owner_pairs", "introduced_excess_world", "reciprocal_missing_pairs",
            "reciprocal_gap_world")
    return all(measured[key] <= previous[key] for key in keys) and any(measured[key] < previous[key] for key in keys)


def _prepared_contact_groups(points, triangles):
    from maya_retopology_coincident_knots import _coincident_edges, _uses

    uses = _uses(triangles)
    by_pair = defaultdict(set)
    for _, edges in _coincident_edges(points, uses):
        signature = frozenset(edges)
        for i, left in enumerate(edges):
            for right in edges[i+1:]:
                for a, *_ in uses[left]:
                    for b, *_ in uses[right]:
                        if a != b:
                            by_pair[tuple(sorted((a, b)))].add(signature)
    return by_pair


def _blocked_witnesses(pairs, groups, repair):
    if groups is None or not repair or repair.get("status") != "unchanged":
        return set()
    locked = {frozenset(tuple(edge) for edge in edges) for reason, edges in repair.get("skipped_groups", ())
              if reason in ("locked_result_edge", "locked_result_position", "required_native_split")}
    return {pair for pair in pairs if groups.get(pair) and groups[pair] <= locked}


def _contact_proposals(ranked, groups, *, include_peak=False):
    if groups is None:
        eligible = list(ranked)
    else:
        eligible, covered = [], set()
        for pair in ranked:
            families = groups.get(pair, set())
            if families - covered:
                eligible.append(pair)
                covered.update(families)
    if include_peak and ranked and ranked[0] not in eligible:
        eligible.insert(0, ranked[0])
    while eligible:
        group = _disjoint_contact_group(eligible, 4)
        yield group
        if len(group) > 1:
            yield from ((pair,) for pair in group)
        used = set(group)
        eligible = [pair for pair in eligible if pair not in used]


def _retry_reciprocal_contacts(run, diagnostics, checkpoint, *, groups=None, discard=None,
                               max_native_trials=3, max_plan_trials=6):
    """Keep better measured trial geometry private until every gate passes."""
    ranked = diagnostics.pop("_contact_witnesses", ())
    if not ranked:
        return None
    pending = (((), proposal) for proposal in _contact_proposals(ranked, groups, include_peak=True))
    ranks_by_basis = {(): ranked}
    blocked_by_basis = defaultdict(set)
    seen, history = set(), []
    baseline = _contact_counts(diagnostics)
    best, retained, native_trials = baseline, None, 0
    diagnostics["contact_retry_baseline"] = baseline
    diagnostics["contact_retries"] = history
    try:
        while len(history) < max_plan_trials and native_trials < max_native_trials:
            for basis, proposed in pending:
                blocked = blocked_by_basis[basis]
                additions = tuple(pair for pair in proposed if pair not in blocked)
                if additions:
                    break
            else:
                break
            group = basis + additions
            signature = frozenset(group)
            if signature in seen:
                continue
            seen.add(signature)
            if checkpoint:
                checkpoint("Rebuilding measured original contact intervals on a separate candidate…")
            attempt = {}
            result = run(group, attempt, max_native_trials - native_trials)
            proposed_output = attempt.pop("_contact_trial_output", None)
            native_evaluations = attempt.pop("_contact_native_evaluations", 0)
            complete = attempt.pop("_contact_trial_complete", False)
            witness_ids = attempt.pop("_contact_witnesses", ())
            native_trials += native_evaluations
            measured = _contact_counts(attempt)
            repair = attempt.get("planned_sheets", {}).get("coincident_edge_knots")
            newly_blocked = _blocked_witnesses(ranks_by_basis[basis], groups, repair) - blocked
            blocked.update(newly_blocked)
            if newly_blocked:
                residual = tuple(pair for pair in additions if pair not in blocked)
                if residual:
                    pending = chain(((basis, residual),), pending)
            progress = complete and _contact_improved(best, measured)
            history.append(dict(prepared_triangle_pairs=group, **measured, native_evaluations=native_evaluations,
                                blocked_pairs=tuple(sorted(newly_blocked)), strict_progress=progress, repair=repair,
                                reason=attempt.get("reason"), native_sheet_retries=attempt.get("native_sheet_retries", ())))
            if result is not None:
                diagnostics.pop("reason", None)
                diagnostics.pop("verification_failure", None)
                diagnostics.update(attempt)
                result[1]["mixed_sheet_contact_retries"] = history
                return result
            if progress:
                if retained is not None:
                    discard(retained)
                best, retained = measured, proposed_output
                diagnostics["contact_retry_best"] = dict(prepared_triangle_pairs=group, **best)
                used = {owner for pair in group for owner in pair}
                remaining = tuple(pair for pair in witness_ids if used.isdisjoint(pair))
                ranks_by_basis[group] = remaining
                proposed = tuple((group, addition) for addition in _contact_proposals(remaining, groups, include_peak=True))
                pending = chain(proposed, pending)
            elif proposed_output is not None:
                discard(proposed_output)
        return None
    finally:
        if retained is not None:
            discard(retained)


def _native_orders(plan):
    from maya_retopology_quad_recovery import _native_pair_orders

    choices = [(face, face, plan.polygons[face], plan.native_triangles_by_quad[face])
               for face in sorted(plan.required_native_splits)]
    orders = {face: polygon for face, _, polygon in _native_pair_orders(plan.points, choices)}
    return tuple(tuple(orders.get(face, polygon)) for face, polygon in enumerate(plan.polygons)), (
        plan.required_native_splits - orders.keys())


def _local_required_split_plan(plan, misses, data, checkpoint):
    from maya_retopology_native_split_repair import repair_required_native_splits

    # A local patch adds nine quads per missed cell. Large split failures
    # continue through the existing sheet-scoped recovery.
    if not 0 < len(misses) <= 32 or not misses <= plan.required_native_splits:
        return None
    return repair_required_native_splits(
        plan, misses, raw_points=data.points, raw_triangles=data.triangles,
        raw_polygon_owners=data.owners, source_uv_sets=data.uv_sets, checkpoint=checkpoint,
    )


def _verify_native_split_roundtrip(result, actual, polygons, scene_type, source_span, checkpoint):
    """Require the intended native face registration after a real cold import."""
    from maya import cmds
    from maya.api import OpenMaya as om
    from maya_retopology_global_transfer import verify_roundtrip_coordinate_storage
    from maya_retopology_quad_recovery import _native_faces

    if checkpoint:
        checkpoint("Checking that Maya can reopen the recovered native diagonals…")
    namespace = "aminateNativeCheck_" + uuid4().hex
    expected_native = tuple(actual)
    expected_object = tuple(tuple(point)[:3] for point in result.getPoints(om.MSpace.kObject))
    expected_world = tuple(tuple(point)[:3] for point in result.getPoints(om.MSpace.kWorld))
    expected_uvs = {name: (tuple(tuple(axis) for axis in result.getAssignedUVs(name)),
                           tuple(tuple(axis) for axis in result.getUVs(name))) for name in result.getUVSetNames()}
    selection = om.MGlobal.getActiveSelectionList()
    transform = om.MFnDagNode(result.getPath()).parent(0)
    transform = om.MFnDagNode(transform).fullPathName()
    scene_name = cmds.file(query=True, sceneName=True)
    scene_modified = cmds.file(query=True, modified=True)
    with TemporaryDirectory(prefix="aminate-native-split-") as directory:
        suffix = ".mb" if scene_type == "mayaBinary" else ".ma"
        path = str(Path(directory) / ("surface" + suffix))
        try:
            cmds.select(transform, replace=True)
            cmds.file(path, exportSelected=True, force=True, type=scene_type,
                      preserveReferences=False, shader=False, constructionHistory=False)
            nodes = cmds.file(path, i=True, namespace=":" + namespace, returnNewNodes=True,
                              preserveReferences=False, executeScriptNodes=False)
            shapes = cmds.ls(nodes, type="mesh", long=True, noIntermediate=True) or []
            shapes = [shape for shape in shapes if shape.rsplit("|", 1)[-1].startswith(namespace + ":")]
            if len(shapes) != 1:
                raise ValueError("The recovered diagonals could not be isolated on Maya file readback.")
            probe = om.MSelectionList().add(shapes[0]).getDagPath(0)
            reopened = om.MFnMesh(probe)
            cold_polygons = tuple(tuple(reopened.getPolygonVertices(i)) for i in range(reopened.numPolygons))
            cold_native = tuple(_native_faces(reopened))
            if cold_polygons != polygons or cold_native != expected_native:
                raise ValueError("Maya file readback changed recovered indexed faces or native diagonals.")
            cold_object = tuple(tuple(point)[:3] for point in reopened.getPoints(om.MSpace.kObject))
            cold_world = tuple(tuple(point)[:3] for point in reopened.getPoints(om.MSpace.kWorld))
            storage = verify_roundtrip_coordinate_storage(
                expected_object, cold_object, expected_world, cold_world, source_span)
            largest_uv_change = {}
            if set(reopened.getUVSetNames()) != expected_uvs.keys():
                raise ValueError("Maya file readback changed the recovered UV set names.")
            for name, (assignments, coordinates) in expected_uvs.items():
                if tuple(tuple(axis) for axis in reopened.getAssignedUVs(name)) != assignments:
                    raise ValueError(f"Maya file readback changed the recovered {name} indexed UV corners.")
                largest_uv_change[name] = tuple(
                    max((abs(a - b) for a, b in zip(expected_axis, cold_axis, strict=True)), default=0.)
                    for expected_axis, cold_axis in zip(coordinates, reopened.getUVs(name), strict=True)
                )
        finally:
            if cmds.namespace(exists=":" + namespace):
                cmds.namespace(removeNamespace=":" + namespace, deleteNamespaceContent=True)
            om.MGlobal.setActiveSelectionList(selection)
            if cmds.file(query=True, sceneName=True) == scene_name:
                cmds.file(modified=scene_modified)
    return dict(status="verified", format=scene_type, quads=len(polygons),
                native_triangles=sum(map(len, expected_native)), **storage,
                indexed_uv_corners={name: len(uv[0][1]) for name, uv in expected_uvs.items()},
                max_uv_storage_delta_by_axis=largest_uv_change)


def _planned_uv_rows(uv, original_polygons, evaluated_polygons):
    return tuple(tuple(row[original.index(v)] for v in created) if row else ()
                 for row, original, created in zip(uv.triangle_corners, original_polygons,
                                                   evaluated_polygons, strict=True))


def _read_back_uvs(result, plan, polygons):
    mapped = {}
    if tuple(sorted(result.getUVSetNames())) != tuple(sorted(uv.name for uv in plan.uv_sets)):
        raise ValueError("Maya changed the list of original UV sets.")
    for uv in plan.uv_sets:
        counts, indices = result.getAssignedUVs(uv.name)
        expected = _planned_uv_rows(uv, plan.polygons, polygons)
        if tuple(counts) != tuple(map(len, expected)) or tuple(indices) != tuple(v for row in expected for v in row):
            raise ValueError(f"Maya changed {uv.name} indexed UV assignment "
                             f"({len(indices)} of {sum(map(len, expected))} planned corner IDs).")
        actual = tuple(array("f", axis) for axis in result.getUVs(uv.name))
        expected_values = (tuple(array("f", axis) for axis in zip(*uv.coordinates, strict=True))
                           if uv.coordinates else (array("f"), array("f")))
        if actual != expected_values:
            raise ValueError(f"Maya changed {uv.name} stored UV coordinates.")
        mapped[uv.name] = len(indices)
    return mapped


def _write_attributes(source, result, guided, plan, polygons):
    from maya import cmds

    shape = result.fullPathName()
    names = tuple(uv.name for uv in plan.uv_sets)
    if names and "map1" not in names:
        cmds.polyUVSet(shape, rename=True, uvSet="map1", newUVSet=names[0])
    for uv in plan.uv_sets:
        if uv.name not in result.getUVSetNames():
            result.createUVSet(uv.name)
    guided._copy_face_materials(source, result, (min(row) for row in plan.source_faces_by_result_face))
    guided._copy_texture_uv_links(source, shape)
    # After native geometry edits, the Maya UV API can accept coordinates but
    # drop every assigned index unless we bind the edited DAG and current set
    # after the material commands and before writing the indexed UV buffer.
    result.syncObject()
    result = guided._mesh(shape)
    if names:
        result.setCurrentUVSetName(source.currentUVSetName())
    for uv in plan.uv_sets:
        if uv.coordinates:
            result.setUVs(*tuple(zip(*uv.coordinates, strict=True)), uv.name)
        rows = _planned_uv_rows(uv, plan.polygons, polygons)
        if any(rows):
            result.assignUVs([len(row) for row in rows], [uv_id for row in rows for uv_id in row], uv.name)
    result.syncObject()
    if names and result.currentUVSetName() != source.currentUVSetName():
        raise ValueError("Maya changed the current original UV set.")
    return result


def _edge_expectations(plan, source, actual, redundant_hard=()):
    inherited = dict(plan.inherited_raw_edges)
    protected = {edge for edge, smooth in source.smooth.items() if not smooth} | source.edge_creases.keys()
    if not inherited.keys() <= actual or not protected - set(redundant_hard) <= set(inherited.values()):
        raise ValueError("A protected original hard or creased edge has no evaluated child.")
    smooth = {edge: source.smooth.get(inherited.get(edge), True) for edge in actual}
    creases = {edge: source.edge_creases[parent] for edge, parent in inherited.items()
               if parent in source.edge_creases}
    return smooth, creases


def _vertex_crease_rows(source, native, provenance):
    creases = {}
    found = set()
    for pair, rows in zip(native, provenance, strict=True):
        for tri, corners in zip(pair, rows, strict=True):
            for vertex, (owner, weights) in zip(tri, corners, strict=True):
                if 1. not in weights:
                    continue
                raw = source.triangles[owner][weights.index(1.)]
                if raw in source.vertex_creases:
                    value = source.vertex_creases[raw]
                    if creases.setdefault(vertex, value) != value:
                        raise ValueError("An output vertex joins distinct original vertex creases.")
                    found.add(raw)
    if found != source.vertex_creases.keys():
        raise ValueError("An original vertex crease has no evaluated child.")
    return creases


def _apply_creases(result, plan, source, native, provenance, redundant_hard):
    from maya_retopology_indexed_strips_native import _vertex_creases
    from maya_retopology_quad_recovery import _edge_attributes

    edges = {tuple(sorted(result.getEdgeVertices(i))): i for i in range(result.numEdges)}
    smooth, creases = _edge_expectations(plan, source, edges.keys(), redundant_hard)
    vertex_creases = _vertex_crease_rows(source, native, provenance) if source.vertex_creases else {}
    result.setEdgeSmoothings(list(edges.values()), [smooth[edge] for edge in edges])
    result.cleanupEdgeSmoothing()
    if creases:
        result.setCreaseEdges([edges[edge] for edge in creases], list(creases.values()))
    if vertex_creases:
        result.setCreaseVertices(list(vertex_creases), list(vertex_creases.values()))
    result.syncObject()
    if _edge_attributes(result) != (smooth, creases) or _vertex_creases(result) != vertex_creases:
        raise ValueError("Maya changed original edge smoothing or creases.")
    return dict(hard_edges=sum(not value for value in smooth.values()), creased_edges=len(creases),
                creased_vertices=len(vertex_creases),
                redundant_hard_edges_removed=tuple(sorted(redundant_hard - set(dict(plan.inherited_raw_edges).values()))))


def _locked_normal_samples(data, native, provenance, transform=None, checkpoint=None):
    from maya_retopology_sector_validation import weighted_locked_normal

    samples = {}
    for face, (pair, rows) in enumerate(zip(native, provenance, strict=True)):
        if checkpoint and face % 512 == 0:
            checkpoint("Preserving original sided locked corner normals…")
        for tri, corners in zip(pair, rows, strict=True):
            for vertex, (owner, weights) in zip(tri, corners, strict=True):
                ids = data.normal_ids[owner]
                normal = weighted_locked_normal(data.normal_vectors, ids, weights, data.locked_normals, allow_zero=True)
                if normal is not None and transform is not None and any(normal):
                    normal = transform(normal)
                existing = samples.setdefault((face, vertex), normal)
                if (existing is None) != (normal is None) or (
                        normal is not None and not dist(existing, normal) <= 1e-6):
                    raise ValueError("One evaluated quad corner needs two different original authored normals.")
    return {key: vector for key, vector in samples.items() if vector is not None}


def _write_normals(source, result, data, native, provenance, expected_smoothing, inherited, checkpoint):
    from maya.api import OpenMaya as om
    from maya_retopology_indexed_surface import _normal_basis
    from maya_retopology_sector_validation import set_locked_normals

    if not data.locked_normals:
        return {}
    basis = _normal_basis(source, result)
    transform = None if basis is None else lambda row: tuple(om.MVector(*row).transformAsNormal(basis).normal())
    samples = _locked_normal_samples(data, native, provenance, transform, checkpoint)
    set_locked_normals(result, ((face, vertex, normal) for (face, vertex), normal in samples.items()),
                       preserve_smoothing=True)
    if samples:
        # Maya's normal-palette writer can read back correctly in memory yet
        # serialize stale face-corner directions after a native split refresh.
        # Finish with the indexed corner writer, then check smoothing and locks.
        keys = tuple(samples)
        result.setFaceVertexNormals([om.MVector(*samples[key]) for key in keys],
                                    [face for face, _ in keys], [v for _, v in keys], om.MSpace.kObject)
        # The indexed writer can add hard flags to previously shared locked
        # normals. Restore only original edge flags, then evaluate both channels.
        changed = {}
        for index in range(result.numEdges):
            edge = tuple(sorted(result.getEdgeVertices(index)))
            if edge in inherited and result.isEdgeSmooth(index) != expected_smoothing[edge]:
                changed[index] = expected_smoothing[edge]
        if changed:
            result.setEdgeSmoothings(list(changed), list(changed.values()))
            result.cleanupEdgeSmoothing()
    return samples


def _verify_normals(result, polygons, samples):
    from maya_retopology_sector_validation import read_locked_normals

    result.syncObject()
    counts, ids, vectors, locked = read_locked_normals(result)
    if counts != (4,) * len(polygons) or len(ids) != 4 * len(polygons):
        raise ValueError("Maya changed evaluated corner normal assignments.")
    maximum = 0.
    observed = {}
    for face, poly in enumerate(polygons):
        for slot, vertex in enumerate(poly):
            normal_id = ids[4 * face + slot]
            expected = samples.get((face, vertex))
            if (normal_id in locked) != (expected is not None):
                raise ValueError("Maya changed the lock status of an original sided corner.")
            if expected is not None:
                error = dist(vectors[normal_id], expected)
                if not error <= 2e-6:
                    raise ValueError("An evaluated corner normal differs from its original authored direction.")
                maximum = max(maximum, error)
                observed[face, vertex] = vectors[normal_id]
    return dict(verified_locked_corners=len(samples), max_locked_normal_chord_error=maximum), observed


def _verify_normal_edge_flags(polygons, expected, observed, inherited, locked):
    """Keep inherited edge state and verify every added hard flag is appearance-neutral."""
    from maya_retopology_global_flow import _edge_faces

    if expected.keys() != observed.keys():
        raise ValueError("Writing original sided normals changed the evaluated edge indices.")
    changed = {edge for edge, smooth in expected.items() if observed[edge] != smooth}
    if not changed:
        return 0
    if changed & inherited.keys() or any(observed[edge] for edge in changed):
        raise ValueError("Writing original sided normals changed an inherited smoothing flag.")
    edges = _edge_faces(polygons)
    for edge in changed:
        faces = edges[edge]
        if len(faces) not in (1, 2):
            raise ValueError("An added hard edge has invalid indexed sides.")
        for v in edge:
            sides = [locked.get((face, v)) for face in faces]
            if any(normal is None for normal in sides) or dist(sides[0], sides[-1]) > 1e-6:
                raise ValueError("An added hard edge would change the original locked normal field.")
    return len(changed)


def _surface_corner_error(source, target, original_triangles, expected, provenance, checkpoint=None):
    maximum = 0.
    for face, (pair, rows) in enumerate(zip(expected, provenance, strict=True)):
        if checkpoint and face % 512 == 0:
            checkpoint("Checking every evaluated native corner against its original triangle…")
        for tri, corners in zip(pair, rows, strict=True):
            owners = {owner for owner, _ in corners}
            if len(owners) != 1:
                raise ValueError("An evaluated native triangle crosses its registered original support.")
            for vertex, (owner, weights) in zip(tri, corners, strict=True):
                raw = tuple(source[v] for v in original_triangles[owner])
                position = tuple(fsum(p * w for p, w in zip(axis, weights, strict=True)) for axis in zip(*raw))
                error = dist(position, target[vertex])
                if not isfinite(error):
                    raise ValueError("Evaluated native corners have no finite surface error.")
                maximum = max(maximum, error)
    return maximum


def _opening_edge_count(source, source_triangles, target, target_polygons, source_edges, tolerance):
    from maya_retopology_global_flow import _edge_faces

    source_boundary = {edge for edge, sides in _edge_faces(source_triangles).items() if len(sides) == 1}
    target_boundary = {edge for edge, sides in _edge_faces(target_polygons).items() if len(sides) == 1}
    ancestors = dict(source_edges)
    intervals = defaultdict(list)
    for edge in target_boundary:
        original = ancestors.get(edge)
        if original not in source_boundary:
            raise ValueError("An evaluated opening edge is outside its original indexed contour.")
        a, b = (source[v] for v in original)
        direction = tuple(last - first for first, last in zip(a, b, strict=True))
        length = dist(a, b)
        if length == 0.:
            raise ValueError("An original opening has a collapsed indexed edge.")
        tangent = tuple(delta / length for delta in direction)
        offsets = []
        for v in edge:
            point = target[v]
            offset = fsum((value - base) * axis for value, base, axis in zip(point, a, tangent, strict=True))
            snapped = tuple(base + offset * axis for base, axis in zip(a, tangent, strict=True))
            if not -tolerance <= offset <= length + tolerance or dist(point, snapped) > tolerance:
                raise ValueError("An evaluated border vertex moved outside its original opening segment.")
            offsets.append(offset)
        intervals[original].append((*sorted(offsets), length))
    if intervals.keys() != source_boundary:
        raise ValueError("The evaluated mesh omitted an original indexed opening segment.")
    for ranges in intervals.values():
        end = 0.
        for start, stop, length in sorted(ranges):
            if abs(start - end) > 2. * tolerance:
                raise ValueError("An evaluated opening contains a gap or overlap.")
            end = stop
        if abs(end - length) > tolerance:
            raise ValueError("An evaluated opening did not reach an original endpoint.")
    return len(source_boundary), len(target_boundary)


def _mixed_cut_count(prepared_triangles, prepared_origins, polygons, source_edges, native, provenance):
    from maya_retopology_global_flow import _edge_faces

    mixed = {face for face, rows in enumerate(provenance) if rows[0][0][0] != rows[1][0][0]}
    source_incidence = _edge_faces(prepared_triangles)
    ancestors = dict(source_edges)
    count = 0
    for edge, faces in _edge_faces(polygons).items():
        if len(faces) != 2 or (faces[0] in mixed) == (faces[1] in mixed):
            continue
        sides = []
        for face in faces:
            incident = [(triangle, row) for triangle, row in zip(native[face], provenance[face], strict=True)
                        if set(edge).issubset(triangle)]
            if len(incident) != 1:
                raise ValueError("An evaluated mixed interface has ambiguous native triangle sides.")
            triangle, row = incident[0]
            sides.append((row[0][0], tuple(row[triangle.index(vertex)][1] for vertex in edge)))
        first, second = sides
        original_edge = ancestors.get(edge)
        if original_edge is None:
            # Sparse corridors can cut an indexed pair into a mixed-owner cell
            # and an adjacent cell on the same original triangle.
            valid = first[0] == second[0] and all(dist(a, b) <= 1e-12 for a, b in zip(first[1], second[1]))
        else:
            source_faces = source_incidence.get(original_edge, ())
            expected = sorted(prepared_origins[owner][0] for owner in source_faces)
            valid = len(expected) == 2 and sorted((first[0], second[0])) == expected
        if not valid:
            raise ValueError(f"An evaluated mixed interface lost its shared indexed source cut at edge {edge}.")
        count += 1
    return count


def _has_blind_data(mesh, om):
    return any(mesh.hasBlindData(component) for component in (
        om.MFn.kMeshVertComponent, om.MFn.kMeshEdgeComponent,
        om.MFn.kMeshPolygonComponent,
    ))


def recover_exact_mixed_sheets(source, name, *, dimensions=None, live=False, checkpoint=None, diagnostics=None,
                               uv_tolerance=.001, shape_tolerances=None, allow_binary_split=False,
                               preferred_sheet_plan=None, source_guides=False):
    """Return (mesh, quality) for a proved static candidate, or cleanly decline.

    Best Shape uses a bounded owner-local partition for an evaluated split
    failure before replacing the affected sheet plans. A Binary scene can
    also retry Maya's explicit Right diagonal. Either repair needs an exact
    cold native readback before the static result can pass the normal gates.
    """
    diagnostics = {} if diagnostics is None else diagnostics
    if live:
        diagnostics["reason"] = "Exact mixed-sheet recovery requires a static result."
        return None

    from maya import cmds
    from maya.api import OpenMaya as om
    import maya_guided_quadrangulation as guided
    from maya_retopology_chart_lattice import _lattice_shape_report, _shape_limit_failure
    from maya_retopology_global import GlobalFlowUnavailable, _check_geometry, _check_paint, flow_tolerances
    from maya_retopology_global_flow import _create_geometry, audit_global_rows, measure_feature_row_regions
    from maya_retopology_global_transfer import GlobalSurfaceCorrespondence, GlobalTransferRejected, verify_global_paint
    from maya_retopology_indexed_strips_native import _vertex_creases
    from maya_retopology_materials import face_materials
    from maya_retopology_quad_recovery import _edge_attributes, _native_faces
    from maya_retopology_refinement_validation import _feature_loop_edges
    from maya_retopology_uv_validation import texture_dimensions

    selection = om.MGlobal.getActiveSelectionList()
    try:
        if source.getPath().isInstanced() or source.getColorSetNames() or _has_blind_data(source, om):
            raise ValueError("Exact mixed sheets require noninstanced geometry without authored color or blind data.")
        if not isfinite(uv_tolerance) or uv_tolerance < 0.:
            raise ValueError("Original UV fidelity needs a finite nonnegative texel limit.")
        tolerances = flow_tolerances(shape_tolerances)
        dimensions = dimensions or texture_dimensions(source, checkpoint=checkpoint)
        if dimensions.issues:
            diagnostics["texture_issues"] = dimensions.issues
            raise ValueError("Original texture bindings or dimensions could not be verified.")
        data = _read_source(source, guided, om, checkpoint)
        matrix = source.getPath().inclusiveMatrix()
        if matrix.isSingular():
            raise ValueError("The original mesh has a singular transform.")
        source_hard = {edge for edge, smooth in data.smooth.items() if not smooth}
        redundant_hard = _redundant_hard_edges(data)
        protected = (source_hard - redundant_hard) | data.edge_creases.keys()
        normal_edges = _normal_protected_edges(data)
        protected.update(normal_edges)
        world_points = tuple(tuple(point)[:3] for point in source.getPoints(om.MSpace.kWorld))
        span = dist(tuple(min(axis) for axis in zip(*world_points)), tuple(max(axis) for axis in zip(*world_points)))
        repaired = _prepared_source(world_points, data)
        diagnostics.update(source_hard_edges=len(source_hard), redundant_locked_hard_edges=len(redundant_hard),
                           protected_native_normal_edges=len(normal_edges))
        excluded, excluded_sparse, cache = set(), set(), {}
        seen_layouts = set()
        scene_path = cmds.file(query=True, sceneName=True)
        binary_scene = allow_binary_split or bool(
            scene_path and tuple(cmds.file(query=True, type=True) or ()) == ("mayaBinary",))

        def attempt(contact_pairs, diagnostics, native_budget=0):
            output = None
            skip_strip = set(excluded) if contact_pairs else excluded
            skip_sparse = set(excluded_sparse) if contact_pairs else excluded_sparse
            next_plan = None
            repair_base = None
            repair_misses = frozenset()
            right = allow_binary_split
            cold = None
            local_repair_tried = False
            right_retry_tried = allow_binary_split
            try:
                diagnostics["native_sheet_retries"] = []
                diagnostics["native_split_recovery"] = []
                while True:
                    plan, next_plan = next_plan, None
                    if plan is None:
                        plan = plan_exact_mixed_sheets(
                            data.points, data.triangles, data.owners, uv_sets=data.uv_sets, materials=data.materials,
                            repaired=repaired, preferred_sheet_plan=preferred_sheet_plan, excluded_strip_sheets=skip_strip,
                            excluded_sparse_strip_sheets=skip_sparse, protected_native_edges=protected,
                            sheet_plan_cache=cache, coincident_contact_pairs=contact_pairs, checkpoint=checkpoint,
                            source_guides=source_guides,
                        )
                    diagnostics["planned_sheets"] = plan.quality
                    if contact_pairs:
                        evidence = plan.quality.get("coincident_edge_knots", {})
                        if evidence.get("status") != "planned":
                            raise ValueError(evidence.get("reason") or "Measured contact intervals produced no changed plan.")
                    layout = (right, plan.points, plan.polygons, plan.native_triangles_by_quad, plan.required_native_splits)
                    if layout in seen_layouts:
                        raise ValueError("Measured contact intervals produced a previously evaluated native plan.")
                    if contact_pairs:
                        evaluations = diagnostics.get("_contact_native_evaluations", 0)
                        if evaluations >= native_budget:
                            raise ValueError("The measured contact repair reached its native candidate limit.")
                        diagnostics["_contact_native_evaluations"] = evaluations + 1
                    seen_layouts.add(layout)
                    if right:
                        polygons, misses = plan.polygons, ()
                    else:
                        polygons, misses = _native_orders(plan)
                    stage = "mesh_data_best_shape"
                    if not misses:
                        if checkpoint:
                            checkpoint("Reading Maya's evaluated quad diagonals on the disposable mixed-sheet copy…")
                        output, result = _create_geometry(name, plan.points, polygons, om, cmds)
                        cmds.xform(output, worldSpace=True, matrix=list(matrix))
                        if right:
                            cmds.setAttr(result.fullPathName() + ".quadSplit", 1)
                        if right or plan.required_native_splits:
                            result.setPoints(result.getPoints(om.MSpace.kObject), om.MSpace.kObject)
                        result.syncObject()
                        native = _native_faces(result)
                        misses = plan.required_native_splits.intersection(mismatched_native_quad_ids(plan, native))
                        stage = "dag_right" if right else "dag_best_shape"
                        if not misses:
                            if (tuple(tuple(result.getPolygonVertices(i)) for i in range(result.numPolygons)) != polygons
                                    or any(guided._mesh_issues(result.fullPathName()).values())):
                                raise ValueError("Maya changed the planned quad rings, winding or indexed manifold layout.")
                            provenance = resolve_native_corner_sources(plan, native)
                            attributes = _apply_creases(result, plan, data, native, provenance, redundant_hard)
                            expected_edges = _edge_attributes(result)
                            expected_vertices = _vertex_creases(result)
                            inherited = dict(plan.inherited_raw_edges)
                            samples = _write_normals(
                                source, result, data, native, provenance, expected_edges[0], inherited, checkpoint)
                            result = _write_attributes(source, result, guided, plan, polygons)
                            normals, locked = _verify_normals(result, polygons, samples)
                            smoothing, edge_creases = _edge_attributes(result)
                            if edge_creases != expected_edges[1] or _vertex_creases(result) != expected_vertices:
                                raise ValueError("Preserving original sided normals changed an original crease.")
                            new_hard = _verify_normal_edge_flags(polygons, expected_edges[0], smoothing, inherited, locked)
                            attributes.update(normals, protected_native_normal_edges=len(normal_edges),
                                              new_locked_continuous_hard_edges=new_hard,
                                              hard_edges=sum(not value for value in smoothing.values()))
                            attributes["indexed_uv_corners"] = _read_back_uvs(result, plan, polygons)
                            native = _native_faces(result)
                            misses = plan.required_native_splits.intersection(mismatched_native_quad_ids(plan, native))
                            stage = "dag_after_corner_attributes"
                            if not misses:
                                if right or repair_base is not None:
                                    cold = _verify_native_split_roundtrip(
                                        result, native, polygons, "mayaBinary" if binary_scene else "mayaAscii",
                                        span, checkpoint,
                                    )
                                    diagnostics["native_split_cold_readback"] = cold
                                break
                        cmds.delete(output)
                        output = None
                    failures = tuple(dict(quad=face, polygon=polygons[face],
                                          required=plan.native_triangles_by_quad[face],
                                          required_source_corners=plan.native_corner_sources[face],
                                          evaluated=None if stage == "mesh_data_best_shape" else native[face],
                                          original_faces=tuple(sorted(plan.source_faces_by_result_face[face])))
                                     for face in sorted(misses)[:128])
                    if binary_scene and not right_retry_tried:
                        right_retry_tried = right = True
                        next_plan = plan
                        diagnostics["native_split_recovery"].append(
                            dict(method="maya_binary_right", stage=stage, native_split_witnesses=failures))
                        continue
                    if repair_base is None and not local_repair_tried:
                        local_repair_tried = True
                        try:
                            next_plan = _local_required_split_plan(plan, misses, data, checkpoint)
                        except ValueError as error:
                            diagnostics["native_local_split_rejection"] = str(error)
                        if next_plan is not None:
                            repair_base, repair_misses = plan, misses
                            right = False
                            diagnostics["native_split_recovery"].append(
                                dict(method="owner_local_best_shape", stage=stage,
                                     native_split_witnesses=failures,
                                     output_quad_count=len(next_plan.polygons),
                                     retained_feature_loops=len(next_plan.loops)))
                            continue
                    original_plan = repair_base if repair_base is not None else plan
                    without_sparse, without_pairs = _retry_native_refinement(original_plan, misses | repair_misses)
                    repair_base, repair_misses = None, frozenset()
                    right = allow_binary_split
                    if without_sparse <= skip_sparse and without_pairs <= skip_strip:
                        raise ValueError("A changed Maya native strip split did not resolve on its own original sheet.")
                    diagnostics["native_sheet_retries"].append(
                        dict(stage=stage, mismatched_quads=len(misses),
                             source_sheet_ids=tuple(sorted(map(min, without_sparse | without_pairs))),
                             disable_sparse_corridor_sheet_ids=tuple(sorted(map(min, without_sparse))),
                             disable_strip_pairing_sheet_ids=tuple(sorted(map(min, without_pairs))),
                             native_split_witnesses=failures))
                    skip_sparse.update(without_sparse)
                    skip_strip.update(without_pairs)

                if face_materials(result, checkpoint=checkpoint) != list(plan.face_materials):
                    raise ValueError("Maya changed an original face's shading group.")
                provenance = resolve_native_corner_sources(plan, native)
                edge_loops = _feature_loop_edges(result, plan.loops)
                if len(edge_loops) != len(plan.loops):
                    raise ValueError("Maya could not read back every certified two-sided quad row.")
                mapping = GlobalSurfaceCorrespondence(source, result, plan.source_faces_by_result_face, checkpoint)
                world_source, world_target = mapping.source.points, mapping.target.points
                quality = audit_global_rows(world_target, polygons, checkpoint=checkpoint)
                quality.update(feature_flow_loop_count=len(edge_loops), feature_flow_edge_loops=edge_loops,
                               feature_flow_row_regions=measure_feature_row_regions(world_target, polygons, plan.loops),
                               mixed_sheet_plan=plan.quality, mixed_sheet_attributes=attributes,
                               mixed_sheet_native_split=("right_maya_binary" if right else
                                                        "best_shape_owner_local" if repair_base is not None else "best_shape"),
                               mixed_sheet_native_retries=diagnostics["native_sheet_retries"],
                               mixed_sheet_native_split_recovery=diagnostics["native_split_recovery"])
                if cold:
                    quality["mixed_sheet_native_cold_readback"] = cold
                diagnostics["quality"] = quality

                world_error = _surface_corner_error(world_source, world_target, data.triangles, native, provenance, checkpoint)
                if not span or world_error > span * 1e-6:
                    raise ValueError("An evaluated corner moved outside the exact original surface storage tolerance.")
                prepared_world = [tuple(om.MPoint(*point) * matrix)[:3] for point in repaired[0]]
                before, after = _opening_edge_count(prepared_world, repaired[1], world_target, polygons,
                                                   plan.source_edge_children, max(world_error * 2., span * 1e-12))
                mixed_cuts = _mixed_cut_count(repaired[1], repaired[2], polygons, plan.source_edge_children, native, provenance)
                quality.update(global_opening_contours_verified=True, global_opening_issues=[],
                               source_opening_edges=before, rebuilt_opening_edges=after, verified_mixed_cut_edges=mixed_cuts)
                distances = _lattice_shape_report(mapping.measure_geometry(), span, world_error)
                quality["global_surface"] = distances
                if reason := _shape_limit_failure(distances, tolerances, diagnostics):
                    raise ValueError(reason)
                if distances["max_sample_distance_world"] > span * 1e-6:
                    raise ValueError("Evaluated bidirectional samples do not preserve the exact original surface.")
                _check_geometry(quality, distances, world_source, tolerances)
                if checkpoint:
                    checkpoint("Verifying original indexed UV cuts, UV drift and texture bindings…")
                _read_back_uvs(result, plan, polygons)
                paint = verify_global_paint(source, result, dimensions, mapping, uv_tolerance,
                                            exact_corner_sources=plan.exact_corner_sources,
                                            exact_native_corner_sources=provenance, verify_contacts=True,
                                            contact_seconds=100.,
                                            contact_coordinate_fraction=tolerances["contact_percent"] / 100 or None)
                _check_paint(paint, uv_tolerance)
                quality.update(paint)
                contact = paint["global_contact"]
                strict_contact = contact["status"] == "ok" and contact["continuous_contact_matching_certified"]
                coordinate_review = contact.get("contact_coordinate_review", {})
                bounded_contact = (tolerances["contact_percent"] > 0 and coordinate_review.get("status") == "ok"
                                   and coordinate_review.get("certified") is True)
                if not (strict_contact or bounded_contact):
                    if contact.get("reciprocal_status") == "missing":
                        owner_ids = _contact_owner_ids(mapping.source, data, repaired[2])
                        diagnostics["_contact_witnesses"] = _reciprocal_witnesses(contact, owner_ids)
                        if not owner_ids:
                            diagnostics["contact_retry_ancestry"] = "Prepared contact owners could not be matched exactly."
                    if (contact_pairs and contact["source_scan_complete"] and contact["result_scan_complete"]
                            and contact.get("reciprocal_status") in ("missing", "complete")):
                        diagnostics["_contact_trial_complete"] = True
                        diagnostics["_contact_trial_output"] = output
                        output = None
                    raise ValueError(contact.get("reason") or "Original indexed contact could not be verified.")
                quality["method"] = "exact_mixed_static_sheets"
                output = None
                return result, quality
            except (guided.RetopologyCancelled, guided._AutoTimeLimit):
                raise
            except (guided._RebuildRejected, GlobalFlowUnavailable, GlobalTransferRejected,
                    RuntimeError, ValueError) as error:
                diagnostics["reason"] = str(error)
                if getattr(error, "report", None):
                    diagnostics["verification_failure"] = error.report
                return None
            finally:
                if output and cmds.objExists(output):
                    cmds.delete(output)

        initial = attempt((), diagnostics)
        if initial is not None:
            return initial
        guided_sheets = [row for row in diagnostics.get("planned_sheets", {}).get("sheet_plans", ())
                         if row["method"] == "source_owned_feature_collars"]
        groups = None

        def retry_contacts():
            nonlocal groups
            if not diagnostics.get("_contact_witnesses"):
                return None
            if groups is None:
                groups = _prepared_contact_groups(repaired[0], repaired[1])

            def discard_contact_output(output):
                if cmds.objExists(output):
                    cmds.delete(output)

            return _retry_reciprocal_contacts(attempt, diagnostics, checkpoint, groups=groups,
                                              discard=discard_contact_output)

        if source_guides and guided_sheets:
            guide_trial = dict(reason=diagnostics.get("reason"), sheets=len(guided_sheets),
                               guide_loops=sum(row["guide_loops"] for row in guided_sheets))
            repaired_contacts = retry_contacts()
            if repaired_contacts is not None:
                return repaired_contacts
            for key in ("reason", "verification_failure", "quality", "_contact_witnesses", "planned_sheets"):
                diagnostics.pop(key, None)
            diagnostics["source_guide_retry"] = guide_trial
            source_guides = False
            excluded.clear()
            excluded_sparse.clear()
            if checkpoint:
                checkpoint("Retrying the verified source layouts after the new collars failed a mesh check…")
            initial = attempt((), diagnostics)
            if initial is not None:
                return initial
        return retry_contacts()
    except (guided.RetopologyCancelled, guided._AutoTimeLimit):
        raise
    except (guided._RebuildRejected, GlobalFlowUnavailable, GlobalTransferRejected, RuntimeError, ValueError) as error:
        diagnostics["reason"] = str(error)
        if getattr(error, "report", None):
            diagnostics["verification_failure"] = error.report
        return None
    finally:
        om.MGlobal.setActiveSelectionList(selection)
