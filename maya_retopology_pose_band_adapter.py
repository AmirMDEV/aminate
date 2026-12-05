"""Adapt an indexed pose band to the exact guide-sheet assembly contract."""

from dataclasses import replace
from math import dist, fsum, isfinite
from statistics import median

from aminate_bend_mesh import _edge, quad_is_distorted
from maya_retopology_exact_band import _fill_between, _incidence, _level_cycles
from maya_retopology_exact_guide_sheet import ExactGuideLoop, ExactGuideSheet, _sheet_incidence
from maya_retopology_global_flow import (
    _curve_distance_bound, _segment_distance, audit_required_feature_guides,
)
from maya_retopology_pose_band import build_pose_fit_band
from maya_retopology_quad_recovery import _compatible_corners


def _lift_scalars(values, vertex_rows, count):
    if not all(map(isfinite, values)):
        raise ValueError("The guide scalar needs finite indexed values.")
    if vertex_rows is None:
        if len(values) != count:
            raise ValueError("The guide scalar must match the prepared vertices.")
        return values
    if len(vertex_rows) != count:
        raise ValueError("The original guide samples do not cover the prepared vertices.")
    result = []
    for index in range(count):
        row = tuple(vertex_rows[index])
        if (not row or any(type(v) is not int or not 0 <= v < len(values)
                           or not isfinite(w) or not 0. <= w <= 1. for v, w in row)
                or abs(fsum(w for _, w in row) - 1.) > 2e-15):
            raise ValueError("A prepared guide vertex has invalid original indexed weights.")
        result.append(fsum(values[v] * w for v, w in row))
    return tuple(result)


def _nearest_points(first, second):
    edges = tuple(zip(second, second[1:] + second[:1], strict=True))
    return tuple(min(_segment_distance(point, a, b) for a, b in edges) for point in first)


def _path_tolerance(paths, fixed, roundoff, slide):
    if not paths:
        if fixed or slide:
            raise ValueError("Fixed or movable guides need three explicit artist paths.")
        return None
    if len(paths) != 3 or any(len(path) < 3 or any(
            len(p) != 3 or not all(map(isfinite, p)) for p in path) or any(
            dist(a, b) == 0. for a, b in zip(path, path[1:] + path[:1], strict=True)) for path in paths):
        raise ValueError("The guide needs three regular ordered artist paths.")
    if fixed and slide:
        raise ValueError("The exact fixed guide does not allow a contour slide.")
    tolerance = roundoff if fixed else .5 * min(median(_nearest_points(first, second))
                                                for first, second in zip(paths, paths[1:]))
    if not isfinite(tolerance) or tolerance <= 0.:
        raise ValueError("The ordered guide paths need a positive distance tolerance.")
    return tolerance


def _trace_cycles(points, triangles, incidence, values, levels, scope, paths,
                  tolerance, slide, fixed, checkpoint):
    scale = max(map(abs, (*values, *levels)))
    if not scale:
        raise ValueError("The guide scalar has no usable range.")
    field = tuple(value / scale for value in values)
    normalized = tuple(level / scale for level in levels)
    cycles = []
    for row, level in enumerate(normalized):
        matches = []
        for cycle in _level_cycles(triangles, incidence, field, level, checkpoint):
            if any(owner not in scope for _, _, owner in cycle):
                continue
            if paths:
                path = paths[row]
                polygon = []
                for (a, b), _, _ in cycle:
                    t = (level - field[a]) / (field[b] - field[a])
                    polygon.append(tuple((1. - t)*x + t*y for x, y in zip(points[a], points[b], strict=True)))
                # Exact paths get their ordered corner and continuous check after
                # subdivision. At this stage exclude unrelated cycles using the
                # necessary vertex-to-segment distance without a sampling grid.
                if fixed:
                    if max(max(_nearest_points(polygon, path)), max(_nearest_points(path, polygon))) > tolerance:
                        continue
                else:
                    try:
                        _curve_distance_bound(polygon, path, tolerance + slide)
                    except ValueError:
                        continue
            matches.append(cycle)
            if len(matches) > 1:
                break
        if len(matches) != 1:
            raise ValueError(f"Guide level {levels[row]} has no unique closed contour in the requested indexed scope.")
        cycles.append(matches[0])
    regions = [{owner for _, _, owner in cycle} for cycle in cycles]
    for i, (first, second) in enumerate(zip(regions, regions[1:])):
        between = _fill_between(triangles, incidence, field, normalized[i:i + 2], first, scope)
        if not second <= between:
            raise ValueError("The three guide contours do not share a connected indexed scope.")
    return cycles


def _guide_rows(band, cycles, levels, native_ids):
    incidence = _incidence(band.polygons)
    rows = []
    for loop, cycle, level in zip(band.loops, cycles, levels, strict=True):
        edges = tuple(_edge(a, b) for a, b in zip(loop, loop[1:] + loop[:1], strict=True))
        face_ids = {face for edge in edges for face in incidence[edge]}
        native = {owner for _, _, owner in cycle}
        if (any(len(incidence[edge]) != 2 or edge in band.source_edges for edge in edges)
                or any(len({band.origins[i][0] for i in incidence[edge]}) != 1 for edge in edges)
                or {band.origins[i][0] for i in face_ids} != native):
            raise ValueError("A fitted guide row changed its indexed source side.")
        lengths = [dist(band.points[a], band.points[b]) for a, b in edges]
        distorted = sum(quad_is_distorted([band.points[v] for v in band.polygons[i]]) for i in face_ids)
        rows.append(ExactGuideLoop(loop, ((0, level),), tuple(native_ids[i] for i in sorted(native)),
                                   fsum(lengths), min(lengths), max(lengths), len(face_ids), distorted))
    return tuple(rows)


def _refit_sampled_band(candidate, band, points, triangles, cycles, levels, native_ids, pose_points,
                        source_uv_corners, texture_dimensions, uv_tolerance, checkpoint):
    import numpy as np

    from maya_retopology_pose_owner_refit import refit_exact_owner_poses

    try:
        refit = refit_exact_owner_poses(
            points, triangles, candidate, pose_points=pose_points, native_triangle_ids=native_ids,
            local_native_triangle_ids=(native_ids[i] for i in band.cut_faces), checkpoint=checkpoint)
    except ValueError as error:
        candidate.quality["owner_pose_refit"] = dict(status="declined", reason=str(error))
        return candidate

    if not refit.moved_vertices:
        candidate.quality["owner_pose_refit"] = dict(refit.quality, status="unchanged")
        return candidate

    uv_report = {}
    if source_uv_corners and texture_dimensions:
        bary = np.asarray([tuple(weights for _, weights in face) for face in refit.face_weights])
        owners = np.asarray([owner for owner, _ in band.origins])
        for name, corners in source_uv_corners.items():
            if name not in texture_dimensions:
                continue
            values = bary @ np.asarray(corners, dtype=float)[owners]
            dimensions = np.asarray(texture_dimensions[name], dtype=float)
            uv_report[name] = float(np.linalg.norm((values.astype(np.float32) - values) * dimensions,
                                                   axis=-1).max())
    if any(error > uv_tolerance for error in uv_report.values()):
        candidate.quality["owner_pose_refit"] = dict(status="declined", reason="Refitted owner UVs exceed the texel limit.",
                                                    native_owner_float32_uv_upper_texels=uv_report)
        return candidate

    pose_quality = tuple(dict(row, result_severe=severe, local_severe=local,
                              severe_fraction_passed=severe * row["baseline_quads"]
                              <= row["baseline_severe"] * row["result_quads"])
                         for row, severe, local in zip(candidate.quality["pose_quality"],
                                                       refit.quality["severe_after"],
                                                       refit.quality["local_severe_after"], strict=True))
    distortion_ok = all(row["severe_fraction_passed"] for row in pose_quality)
    quality = dict(candidate.quality, pose_quality=pose_quality, distortion_gate_passed=distortion_ok,
                   eligible=distortion_ok and candidate.quality["guide_distance_gate_passed"],
                   native_owner_float32_uv_upper_texels=uv_report,
                   native_owner_transport_peak_world=refit.quality["native_owner_transport_peak_world"],
                   native_partition_max_area_error=refit.quality["native_partition_max_area_error"],
                   native_partition_smallest_triangle=refit.quality["native_partition_smallest_triangle"],
                   owner_pose_refit=dict(refit.quality, status="applied"))
    loops = _guide_rows(replace(band, points=refit.points), cycles, levels, native_ids)
    return replace(candidate, points=refit.points, face_weights=refit.face_weights,
                   vertex_sources=refit.vertex_sources, guide_loops=loops, quality=quality)


def build_pose_band_candidate(points, triangles, polygon_owners, feature_field, *,
                              vertex_rows=None, native_triangle_ids=None, pose_points=(),
                              source_uv_corners=None, texture_dimensions=None, face_uv_corners=(),
                              face_materials=None, roundoff=0., slide_limit=0., uv_tolerance_texels=.001,
                              checkpoint=None):
    """Build an exact, pose-fitted three-row candidate for one prepared sheet.

    The field supplies scalar values, three levels, original polygon scope,
    three ordered paths in the same space as the points, and a fixed-path flag.
    Scope is optional for indexed fields with no artist paths. With vertex_rows
    the scalar values refer to original vertices. Pose and UV arrays are already
    in prepared order. Output corner samples use the supplied prepared native IDs
    for composition back through the preparation provenance. Pose samples also
    allow a bounded refit of owner-interior controls with the three rows fixed.
    """
    if len(feature_field) < 2:
        raise ValueError("The band needs scalar values and three ordered levels.")
    values, levels = map(tuple, feature_field[:2])
    if len(levels) != 3 or not all(map(isfinite, levels)) or tuple(sorted(set(levels))) != levels:
        raise ValueError("The band needs exactly three strictly ordered finite levels.")
    if not isfinite(roundoff) or roundoff < 0. or (
            slide_limit is not None and (not isfinite(slide_limit) or slide_limit < 0.)):
        raise ValueError("Guide roundoff and slide limits must be finite and nonnegative.")

    points, triangles = tuple(map(tuple, points)), tuple(map(tuple, triangles))
    if any(len(point) != 3 or not all(map(isfinite, point)) for point in points):
        raise ValueError("The prepared vertices must be finite three-dimensional points.")
    owners = tuple(polygon_owners)
    native_ids = tuple(range(len(triangles)) if native_triangle_ids is None else native_triangle_ids)
    if (len(owners) != len(triangles) or len(native_ids) != len(triangles)
            or len(set(native_ids)) != len(native_ids)
            or any(type(owner) is not int or owner < 0 for owner in (*owners, *native_ids))):
        raise ValueError("Each indexed triangle needs its original polygon and a unique prepared native ID.")
    uv_ids = tuple(tuple(map(tuple, uv_set)) for uv_set in face_uv_corners)
    materials = (None,) * len(triangles) if face_materials is None else tuple(face_materials)
    if (len(materials) != len(triangles) or any(len(uv_set) != len(triangles) or
            any(row and len(row) != 3 for row in uv_set) for uv_set in uv_ids)):
        raise ValueError("Seam provenance needs one original material and UV corner row per prepared triangle.")
    incidence = _sheet_incidence(triangles, len(points))
    requested_scope = feature_field[2] if len(feature_field) > 2 else None
    paths = tuple(tuple(map(tuple, path)) for path in feature_field[3]) if len(feature_field) > 3 and feature_field[3] else ()
    if paths and requested_scope is None:
        raise ValueError("Artist paths need an indexed original polygon scope.")
    polygon_scope = frozenset(owners)
    if requested_scope is not None:
        polygon_scope = polygon_scope.intersection(requested_scope)
    if not polygon_scope:
        raise ValueError("The guide has no original polygon scope on this indexed sheet.")
    scope = {i for i, owner in enumerate(owners) if owner in polygon_scope}
    values = _lift_scalars(values, vertex_rows, len(points))
    fixed = bool(len(feature_field) > 4 and feature_field[4])
    tolerance = _path_tolerance(paths, fixed, roundoff, slide_limit)
    if slide_limit is None:
        slide_limit = tolerance if paths and not fixed else 0.
    cycles = _trace_cycles(points, triangles, incidence, values, levels, scope, paths,
                           tolerance, slide_limit, fixed, checkpoint)

    # For exact paths a sampled proximity test is insufficient and can consume
    # the search budget at roundoff scale. The ordered verification below is
    # the same independent audit used by the assembled mesh.
    guide_paths = tuple((path,) for path in paths) if paths and not fixed else ()
    pose_points = tuple(pose_points)
    try:
        band, _ = build_pose_fit_band(
            points, triangles, values, levels, cycles, pose_points=pose_points, source_uv_corners=source_uv_corners,
            texture_dimensions=texture_dimensions, guide_paths=guide_paths,
            guide_tolerance=tolerance if guide_paths else None, slide_limit=slide_limit,
            uv_tolerance_texels=uv_tolerance_texels, checkpoint=checkpoint)
    except ModuleNotFoundError as issue:
        if issue.name != "numpy":
            raise
        raise ValueError("The fitted pose band needs NumPy in the Maya Python runtime.") from issue
    if not band.quality["eligible"] and (not pose_points or not band.quality["guide_distance_gate_passed"]
                                        or band.quality["uv_gate_passed"] is False):
        raise ValueError("The fitted pose band failed its measured distortion, guide or UV limits.")
    loops = _guide_rows(band, cycles, levels, native_ids)
    quality = dict(band.quality, feature_flow_loop_count=len(loops),
                   feature_flow_loops=tuple(loop.vertices for loop in loops),
                   requested_guide_levels=levels, guide_loop_edge_count=sum(len(loop.vertices) for loop in loops),
                   output_quad_count=len(band.polygons))
    polygon_owners = tuple(owners[owner] for owner, _ in band.origins)
    if paths:
        required = (values, levels, polygon_scope, paths, fixed)
        audit = audit_required_feature_guides(
            band.points, band.polygons, tuple(frozenset((owner,)) for owner in polygon_owners), (required,),
            (dict(guide=0, loops=quality["feature_flow_loops"]),), roundoff=roundoff, checkpoint=checkpoint)
        measured, = audit["guides"]
        if audit["status"] != "verified":
            raise ValueError(measured["reason"])
        quality.update(guide_mode="artist_guided", guide_tolerance_world=tolerance,
                       guide_policy="fixed_ordered_samples" if fixed else "ordered_continuous_paths",
                       guide_path_audit=measured)

    rims, seams = {}, {}
    for child, ancestor in band.source_edges.items():
        sides = incidence[ancestor]
        if len(sides) == 1:
            rims[child] = ancestor
        elif not _compatible_corners(triangles, materials, uv_ids, ancestor, *sides):
            seams[child] = ancestor
    quality.update(original_rim_edge_count=len(set(rims.values())), inherited_rim_segment_count=len(rims),
                   original_seam_edge_count=len(set(seams.values())), inherited_seam_segment_count=len(seams))
    result = ExactGuideSheet(
        band.points, band.polygons, tuple(native_ids[owner] for owner, _ in band.origins), polygon_owners,
        tuple(tuple((native_ids[owner], row) for row in weights) for owner, weights in band.origins),
        band.vertex_rows, band.source_edges, rims, seams, loops, quality)
    if pose_points:
        result = _refit_sampled_band(result, band, points, triangles, cycles, levels, native_ids, pose_points,
                                     source_uv_corners, texture_dimensions, uv_tolerance_texels, checkpoint)
    if not result.quality["eligible"]:
        raise ValueError("The fitted pose band failed its measured distortion, guide or UV limits.")
    return result
