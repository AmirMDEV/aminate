"""Build a whole-surface candidate and verify it before handing it to the panel."""

from math import ceil, dist, inf, isfinite, nextafter
from pathlib import Path
from uuid import uuid4


DEFAULT_FLOW_TOLERANCES = dict(peak_percent=.5, rms_percent=None, contact_percent=0.,
                               uv_texels=.001, paint_p95=1., paint_peak=2.)


def flow_tolerances(overrides=None):
    """Normalize per-operation limits. Percentages refer to the source bounding-box diagonal."""
    values = DEFAULT_FLOW_TOLERANCES.copy()
    maxima = dict(peak_percent=100., rms_percent=100., contact_percent=100.,
                  uv_texels=1000., paint_p95=255., paint_peak=255.)
    for key, value in (overrides or {}).items():
        if key == "rms_percent" and value is None:
            values[key] = None
            continue
        if key not in values or isinstance(value, bool) or not isinstance(value, (float, int)):
            raise ValueError(f"Invalid edge-flow tolerance {key!r}.")
        if not isfinite(value) or not 0. <= value <= maxima[key]:
            raise ValueError(f"{key} must be between zero and {maxima[key]:g}.")
        values[key] = float(value)
    return values


def shape_limits_world(span, tolerances):
    """Use an exclusive positive peak budget, with zero reserved for exact matches."""
    peak = span * (tolerances["peak_percent"] / 100.)
    rms = tolerances["rms_percent"]
    return nextafter(peak, 0.), inf if rms is None else span * (rms / 100.)


class GlobalFlowUnavailable(ValueError):
    """The whole-mesh candidate failed a measured acceptance condition."""

    def __init__(self, message, *, measurement=None):
        super().__init__(message)
        self.measurement = {} if measurement is None else measurement
        self.attempts = []


class _GeometryRetry(GlobalFlowUnavailable):
    def __init__(self, reason, plan, measurement):
        super().__init__(reason, measurement=measurement)
        self.plan = plan


class _ContactRetry(_GeometryRetry):
    """Keep the independently measured sheet repair available if the collars fail."""

    def __init__(self, reason, collars, measurement, *, sheet_plan=None):
        super().__init__(reason, collars, measurement)
        self.sheet_plan = sheet_plan


class _PaintNeedsFeatureTags(GlobalFlowUnavailable):
    """Try guiding rebuilt edges along source UV cuts and material boundaries."""


class _StrictPaintFailure(GlobalFlowUnavailable):
    """A specific built candidate reached strict original-paint verification."""

    def __init__(self, reason, measurement, plan):
        super().__init__(reason, measurement=measurement)
        self.plan = plan


def _paint_destination(source):
    from maya import cmds

    scene_name = cmds.file(query=True, sceneName=True)
    scene = Path(scene_name).resolve() if scene_name else None
    project = next((p for p in scene.parents if (p / "workspace.mel").is_file()), None) if scene else None
    if project is None:
        project = Path(cmds.workspace(query=True, rootDirectory=True))
    folder = project / "sourceimages" / "AminateRetopology"
    folder.mkdir(parents=True, exist_ok=True)
    stem = source.name().split(":")[-1]
    return folder / f"{stem}_{uuid4().hex}_albedo.png"


def rollback_global_bake(quality):
    from maya_retopology_global_bake import rollback_bake

    if quality.get("global_bake_cleanup"):
        rollback_bake(quality["global_bake_cleanup"])


def _check_geometry(quality, distances, points, tolerances=None):
    tolerances = flow_tolerances(tolerances)
    guides = quality.get("global_explicit_feature_guides", {})
    if guides.get("status") == "unmet":
        missing = next(row for row in guides["guides"] if row["status"] != "verified")
        raise GlobalFlowUnavailable(f"Explicit guide {missing['guide'] + 1} did not verify. {missing['reason']}",
                                    measurement={"global_explicit_feature_guides": guides})
    axes = list(zip(*points))
    span = dist(tuple(min(axis) for axis in axes), tuple(max(axis) for axis in axes))
    if not span:
        raise GlobalFlowUnavailable("The source has zero spatial extent.")
    if not quality["global_opening_contours_verified"]:
        raise GlobalFlowUnavailable(quality["global_opening_issues"][0][1])
    if quality["global_row_area_fraction"] < .5 or quality["global_two_direction_row_area_fraction"] < .10:
        raise GlobalFlowUnavailable("Too little of the rebuilt surface supports continuous quad rows.")
    worst = distances["max_sample_distance_world"]
    rms = max(row["rms_distance_world"] for row in distances["directions"].values())
    distances.update(source_diagonal_world=span, max_fraction_of_diagonal=worst/span,
                     rms_fraction_of_diagonal=rms/span)
    distances.setdefault("peak_basis", "bidirectional_native_samples")
    distances.setdefault("rms_basis", "bidirectional_native_samples")
    peak_limit, rms_limit = shape_limits_world(span, tolerances)
    if worst > peak_limit or rms > rms_limit:
        raise GlobalFlowUnavailable(f"Rebuilt surface differs by {worst:g} scene units at sampled points "
                                    f"({worst/span:.2%} of the source diagonal, RMS {rms:g}).")


def _check_paint(transfer, threshold=None):
    threshold = DEFAULT_FLOW_TOLERANCES["uv_texels"] if threshold is None else threshold
    for name, row in transfer["uv_accuracy"]["sets"].items():
        peak = row.get("max_texels")
        if peak is None and row.get("status") == "skipped_empty" and row.get("sample_count") == 0:
            continue
        if peak is None or not isfinite(peak):
            raise GlobalFlowUnavailable(f"{name} has no finite paint displacement measurement.")
        if peak > threshold:
            raise GlobalFlowUnavailable(f"{name} moved by {peak:g} texels. The original UV option allows {threshold:g} texel.",
                                        measurement={"uv_set": name, "paint_max_texels": peak})
    transfer["uv_accuracy"]["threshold_texels"] = threshold


def _bake_verified(source, result, dimensions, mapping, limit, checkpoint, tolerances=None, *, allow_review=False):
    from contextlib import nullcontext
    from dataclasses import replace
    from shutil import copyfile
    from tempfile import TemporaryDirectory

    from maya_retopology_global_bake import IndependentSourcePaintRejected, bake_maya_albedo

    tolerances = flow_tolerances(tolerances)
    sizes = dimensions.resolutions.values() if dimensions else ()
    resolution = ceil(max((max(size) for size in sizes), default=2048))
    output = _paint_destination(source)
    args = dict(correspondence=mapping, resolution=resolution, max_distance=limit, checkpoint=checkpoint,
                paint_p95=tolerances["paint_p95"], paint_peak=tolerances["paint_peak"])
    storage = TemporaryDirectory(prefix=".aminate-review-", dir=output.parent) if allow_review else nullcontext()
    with storage as staging:
        candidate = None

        def remember(bundle):
            nonlocal candidate
            from maya_retopology_review import locate_baked_paint_review

            scope = locate_baked_paint_review(mapping, bundle, tolerances)
            if scope:
                path = Path(staging) / "retained.png"
                copyfile(bundle.staged_png, path)
                candidate = replace(bundle, staged_png=path), scope

        if allow_review:
            args["review_sink"] = remember
        try:
            bake = bake_maya_albedo(source, result, output, **args)
        except IndependentSourcePaintRejected as error:
            if candidate is None:
                raise _PaintNeedsFeatureTags(str(error), measurement={"independent_paint": error.measurement}) from error
            from maya_retopology_global_bake import GlobalBakeRejected, attach_baked_paint_review

            bundle, scope = candidate
            try:
                bake = attach_baked_paint_review(source, result, bundle, output, checkpoint=checkpoint)
            except GlobalBakeRejected as binding:
                raise _PaintNeedsFeatureTags(str(error), measurement={"independent_paint": error.measurement,
                                                                      "review_binding_rejection": str(binding)}) from binding
            bake["retained_paint_scope"] = scope
            return bake
    if (bake["p95_surface_channel_error_8bit"] <= tolerances["paint_p95"] and
            bake["max_surface_channel_error_8bit"] <= tolerances["paint_peak"]):
        return bake
    from maya_retopology_global_bake import rollback_bake

    rollback_bake(bake)
    raise _PaintNeedsFeatureTags(
        f"Paint resampling exceeds the visual tolerance. The 95th percentile channel error was "
        f"{bake['p95_surface_channel_error_8bit']:.2f}/255 and the maximum was "
        f"{bake['max_surface_channel_error_8bit']:.2f}/255.", measurement={
            "paint_p95_channel_error": bake["p95_surface_channel_error_8bit"],
            "paint_max_channel_error": bake["max_surface_channel_error_8bit"]})


def _mixed_attempt_report(diagnostic, quality, accepted):
    attempt = dict(method="exact_mixed_static_sheets", result="accepted" if accepted else "declined")
    if not accepted:
        attempt.update(reason=diagnostic.get("reason"), native_sheet_retries=diagnostic.get("native_sheet_retries", []))
    contact = quality.get("global_contact") or diagnostic.get("verification_failure", {}).get("global_contact")
    if contact:
        fields = ("status", "reason", "source_scan_complete", "result_scan_complete", "source_pair_count",
                  "result_pair_count", "compared_result_pairs", "reciprocal_status", "reciprocal_owner_pairs_checked",
                  "reciprocal_missing_pair_count", "introduced_pair_count", "unregistered_owner_contact_count",
                  "displaced_contact_count", "peak_unmatched_displacement_world", "peak_unmatched_excess_world",
                  "reciprocal_distance_bracket_count", "reciprocal_farthest_gap_lower_world",
                  "reciprocal_farthest_gap_upper_world", "continuous_contact_matching_certified")
        attempt["global_contact"] = {key: contact[key] for key in fields if key in contact}
        if review := contact.get("contact_coordinate_review"):
            fields = ("status", "certified", "ceiling_world", "certified_upper_displacement_world")
            attempt["global_contact"]["contact_coordinate_review"] = {
                key: review[key] for key in fields if key in review}
    if "contact_retry_baseline" in diagnostic:
        attempt["contact_retry_baseline"] = diagnostic["contact_retry_baseline"]
    if "contact_retries" in diagnostic:
        fields = ("status", "reason", "introduced_pairs", "reciprocal_missing_pairs", "reciprocal_gap_world",
                  "introduced_excess_world", "improved")
        attempt["contact_retries"] = [{key: trial[key] for key in fields if key in trial}
                                      for trial in diagnostic["contact_retries"]]
    if "source_guide_retry" in diagnostic:
        attempt["source_guide_retry"] = diagnostic["source_guide_retry"]
    return attempt


def recover_global_flow(source, name, *, live, dimensions, rebake, checkpoint, target_faces=None,
                        feature_influences=(), allow_authored_transition=True, feature_flow_tolerances=None,
                        allow_review=True, feature_fields=()):
    tolerances = flow_tolerances(feature_flow_tolerances)
    attempts = []
    feature_fields = tuple(feature_fields)
    automatic_strict = not rebake and target_faces is None and not feature_fields
    face_counts = tuple(source.getVertices()[0]) if automatic_strict else ()
    mixed_quads = set(face_counts) == {3, 4}
    if set(face_counts) == {3} and not live and dimensions and allow_authored_transition:
        from maya_retopology_indexed_strips_native import recover_indexed_strips

        diagnostic = {}
        if checkpoint:
            checkpoint("Tracing closed rings and lengthwise edges on the original surface…")
        strip = recover_indexed_strips(source, name, dimensions=dimensions, checkpoint=checkpoint,
                                      diagnostics=diagnostic, uv_tolerance=tolerances["uv_texels"],
                                      shape_tolerances=tolerances)
        if strip:
            result, quality = strip
            quality.update(global_flow_new_uvs=False, global_flow_rebaked=False,
                           global_flow_attempts=[{"method": "indexed_ring_strips", "result": "accepted"}])
            return result, quality
        attempts.append({"method": "indexed_ring_strips", "result": "declined", **diagnostic})
    if (mixed_quads or set(face_counts) == {3}) and not live and dimensions:
        from maya_retopology_chart_lattice import recover_chart_lattice

        diagnostic = {}
        if checkpoint:
            checkpoint("Checking the source triangles for an original UV-aligned grid…")
        lattice = recover_chart_lattice(source, name, dimensions=dimensions, checkpoint=checkpoint,
                                        diagnostics=diagnostic, uv_tolerance=tolerances["uv_texels"],
                                        shape_tolerances=tolerances)
        if lattice:
            result, quality = lattice
            quality.update(global_flow_new_uvs=False, global_flow_rebaked=False,
                           global_flow_attempts=attempts + [{"method": "exact_native_chart_lattice", "result": "accepted"}])
            return result, quality
        attempts.append({"method": "exact_native_chart_lattice", "result": "declined", **diagnostic})
    if set(face_counts) == {3} and not live and dimensions and allow_authored_transition:
        from maya_retopology_exact_mixed_sheets_native import recover_exact_mixed_sheets

        diagnostic = {}
        if checkpoint:
            checkpoint("Tracing closed rows and repairing touching surfaces sheet by sheet…")
        candidate = recover_exact_mixed_sheets(
            source, name, dimensions=dimensions, checkpoint=checkpoint, diagnostics=diagnostic,
            uv_tolerance=tolerances["uv_texels"], shape_tolerances=tolerances, source_guides=True)
        if candidate:
            result, quality = candidate
            quality.update(global_flow_new_uvs=False, global_flow_rebaked=False,
                           global_flow_attempts=attempts + [_mixed_attempt_report(diagnostic, quality, True)])
            return result, quality
        attempts.append(_mixed_attempt_report(diagnostic, diagnostic.get("quality", {}), False))
    if mixed_quads and allow_authored_transition and face_counts.count(3) < face_counts.count(4):
        from maya_retopology_authored_transition_native import build_authored_transition

        transition_dimensions = dimensions
        if transition_dimensions is None:
            from maya_retopology_uv_validation import TextureDimensions

            transition_dimensions = TextureDimensions()

        diagnostic = {}
        method = "sparse_authored_transitions"
        transition = build_authored_transition(source, name, dimensions=transition_dimensions,
                                               live=live, checkpoint=checkpoint, diagnostics=diagnostic,
                                               uv_tolerance=tolerances["uv_texels"], shape_tolerances=tolerances)
        if transition:
            result, quality = transition
            quality.update(authored_transition_method=method, global_flow_new_uvs=False, global_flow_rebaked=False,
                           global_flow_attempts=attempts + [{"method": method, "result": "accepted"}])
            return result, quality
        attempts.append({"method": method, "result": "declined", **diagnostic})
    options = {}
    source_feature_cache = {}
    crease_witnesses = {}
    feature_tags = not rebake
    geometry_pass = 1
    contact_retry = False
    contact_alternative = None
    tried_paint_sheets = set()

    def next_contact_repair(row):
        nonlocal contact_alternative, options
        if (options.get("contact_collars") and options.get("contact_collar_stitch", True)
                and row.get("retained_contact_exterior")):
            attempts.append(dict(row, repairs=["remesh_exterior_at_indexed_contact_collars"]))
            options["contact_collar_stitch"] = False
            if checkpoint:
                checkpoint("Trying a fresh exterior around the measured contact collars…")
            return True
        if contact_alternative is None:
            return False
        plan, original_sheets = contact_alternative
        contact_alternative = None
        source_feature_cache["native_sheet_retries"] = original_sheets
        options = {key: plan[key] for key in ("sheet_density", "exact_sheet_ids")}
        attempts.append(dict(row, repairs=plan["decisions"]))
        if checkpoint:
            checkpoint("Rebuilding the measured contact sides from the previous sheet layouts…")
        return True

    while True:
        number = len(attempts) + 1
        try:
            result, quality = _attempt(source, name, live=live, dimensions=dimensions, rebake=rebake,
                                       checkpoint=checkpoint, target_faces=target_faces, options=options,
                                       feature_influences=feature_influences, feature_tags=feature_tags,
                                       feature_fields=feature_fields,
                                       source_feature_cache=source_feature_cache, crease_witnesses=crease_witnesses,
                                       tolerances=tolerances, allow_contact_retry=not contact_retry,
                                       allow_local_repair=geometry_pass == 3 or contact_retry,
                                       allow_review=allow_review)
            status = "review" if quality.get("global_flow_status") == "review" else "accepted"
            quality["global_flow_attempts"] = attempts + [{"pass": number, "result": status}]
            return result, quality
        except _ContactRetry as error:
            row = {"pass": number, "reason": str(error), **error.measurement}
            contact_retry = True
            if error.sheet_plan:
                # A collar trial replaces individual cache entries. Keep the measured pre-collar sheets
                # so a different contact repair starts from that geometry, including unaffected sheets.
                contact_alternative = error.sheet_plan, dict(source_feature_cache.get("native_sheet_retries", {}))
            if not error.plan and next_contact_repair(row):
                continue
            attempts.append(dict(row, repairs=["weld_indexed_contact_collars"]))
            options = dict(options, contact_collars=error.plan)
            if checkpoint:
                checkpoint("Welding small original surface regions at measured contact sides…")
        except _StrictPaintFailure as error:
            row = {"pass": number, "reason": str(error), **error.measurement}
            plan = error.plan
            if plan and set(plan["exact_sheet_ids"]) - tried_paint_sheets:
                tried_paint_sheets.update(plan["exact_sheet_ids"])
                options.update(sheet_density=plan["sheet_density"], exact_sheet_ids=plan["exact_sheet_ids"])
                if options.get("contact_collars"):
                    options["contact_collars"] = {sheet: collar for sheet, collar in options["contact_collars"].items()
                                                  if sheet not in plan["exact_sheet_ids"]}
                    if not options["contact_collars"]:
                        options.pop("contact_collar_stitch", None)
                        del options["contact_collars"]
                attempts.append(dict(row, repairs=plan["decisions"]))
                if checkpoint:
                    checkpoint("Rebuilding the measured paint regions along original UV cuts…")
                continue
            if next_contact_repair(row):
                continue
            if (automatic_strict and not live and allow_authored_transition and not feature_influences
                    and dimensions and set(face_counts) == {3}
                    and error.measurement.get("contact_status") == "ok"
                    and error.measurement.get("uv_accuracy", {}).get("status") == "unsafe"
                    and "texture_issues" not in error.measurement):
                from maya_retopology_uv_contour import recover_uv_contour

                diagnostic = {}
                attempts.append(row)
                if checkpoint:
                    checkpoint("Tracing closed rows in the original UVs to repair the remaining paint error…")
                candidate = recover_uv_contour(source, name, dimensions=dimensions, checkpoint=checkpoint,
                                               diagnostics=diagnostic, uv_tolerance=tolerances["uv_texels"],
                                               shape_tolerances=tolerances)
                contour = dict(method="exact_native_uv_contours", **diagnostic)
                if candidate:
                    result, quality = candidate
                    quality.update(global_flow_new_uvs=False, global_flow_rebaked=False,
                                   global_flow_attempts=attempts + [dict(contour, result="accepted")])
                    return result, quality
                error.attempts = attempts + [dict(contour, result="declined")]
                raise
            error.attempts = attempts + [row]
            raise
        except _PaintNeedsFeatureTags as error:
            row = {"pass": number, "reason": str(error), **error.measurement}
            if next_contact_repair(row):
                continue
            if feature_tags:
                error.attempts = attempts + [row]
                raise
            attempts.append(dict(row, repairs=["follow_source_uv_cuts"]))
            feature_tags = True
            geometry_pass = 1
            options.pop("contact_collars", None)
            options.pop("contact_collar_stitch", None)
            if checkpoint:
                checkpoint("Rebuilding along original UV cuts to repair the measured paint error…")
        except _GeometryRetry as error:
            row = {"pass": number, "reason": str(error), **error.measurement}
            if next_contact_repair(row):
                continue
            if geometry_pass == 3:
                rejected = GlobalFlowUnavailable(f"Three measured whole-mesh passes failed. {error}")
                rejected.attempts = attempts + [row]
                raise rejected from error
            plan = error.plan
            attempts.append(dict(row, repairs=plan["decisions"]))
            options = {key: plan[key] for key in ("sheet_density", "exact_sheet_ids")}
            for decision in plan["decisions"]:
                if decision["action"] == "increase_native_density" and (
                        "surface_peak" in decision["reasons"] or "surface_rms" in decision["reasons"]):
                    crease_witnesses.setdefault(decision["source_sheet_id"], set()).update(decision["source_face_ids"])
            geometry_pass += 1
            if checkpoint:
                checkpoint(f"Repairing measured surface errors in pass {geometry_pass} of 3…")
        except GlobalFlowUnavailable as error:
            row = {"pass": number, "reason": str(error), **error.measurement}
            if next_contact_repair(row):
                continue
            error.attempts = attempts + [row]
            raise


def _build_local_trial(name, trial, base, original_mapping, feature_fields, checkpoint):
    """Read the edited Maya candidate back and recompute flow measures before full verification."""
    from collections import defaultdict
    from maya import cmds
    from maya.api import OpenMaya as om
    from maya_retopology_global_flow import (
        GlobalQuadGeometry, _create_geometry, _geometry, _native_diagonal_conflicts,
        audit_automatic_feature_guides, audit_global_rows, audit_required_feature_guides,
    )

    node, mesh = _create_geometry(name, trial.points, trial.faces, om, cmds)
    try:
        points, faces = _geometry(mesh, om)
        if (len(points) != len(trial.points) or tuple(faces) != trial.faces
                or _native_diagonal_conflicts(mesh, faces)):
            raise GlobalFlowUnavailable("Maya changed a localized repair's indexed connectivity.")
        parents = trial.parent_face_ids
        scopes = tuple(base.source_faces_by_result_face[parent] for parent in parents)
        native = tuple(base.native_by_face[parent] for parent in parents)
        groups = defaultdict(list)
        sheet_ids = [min(original_mapping.source.sheets[sheet]) for sheet in original_mapping.target_to_source]
        for face, parent in enumerate(parents):
            groups[sheet_ids[original_mapping.target.sheet_by_face[parent]]].append(face)
        reports = []
        for original in base.quality["global_sheet_flow"]:
            indices = groups[original["source_sheet_id"]]
            measures = audit_global_rows(points, [faces[i] for i in indices], checkpoint=checkpoint)
            reports.append({**original, **measures, "native_quads": sum(native[i] for i in indices)})
        quality = dict(base.quality)
        quality.update(audit_global_rows(points, faces, checkpoint=checkpoint))
        quality.update(global_sheet_flow=tuple(reports), global_native_quad_fraction=sum(native) / len(faces))
        corridors = quality["global_feature_corridors"]
        explicit = quality.get("global_explicit_feature_guides", {})
        if explicit.get("required_guides"):
            quality["global_explicit_feature_guides"] = audit_required_feature_guides(
                points, faces, scopes, feature_fields, corridors, roundoff=explicit["roundoff_world"], checkpoint=checkpoint)
        automatic = quality.get("global_automatic_feature_guides", {})
        if automatic.get("compared_guides"):
            observed = audit_automatic_feature_guides(points, faces, scopes, base.automatic_feature_fields,
                                                       corridors, offset=len(feature_fields), checkpoint=checkpoint)
            if observed["verified_guides"] < automatic["verified_guides"]:
                raise GlobalFlowUnavailable("The localized repair lost a previously verified landmark guide.")
            quality["global_automatic_feature_guides"] = observed
        quality["global_localized_fit"] = trial.report
        exact = {face: base.exact_corner_sources[parent] for face, parent in enumerate(parents)
                 if parent in base.exact_corner_sources and faces[face] == original_mapping.target.layout.polygons[parent]}
        result = GlobalQuadGeometry(mesh, scopes, quality, base.automatic_feature_fields, native, exact)
        node = None
        return result
    finally:
        if node and cmds.objExists(node):
            cmds.delete(node)


def _attempt(source, name, *, live, dimensions, rebake, checkpoint, target_faces, options, feature_influences,
             feature_tags, source_feature_cache, crease_witnesses, tolerances, allow_contact_retry=True,
             allow_review=False, feature_fields=(), allow_local_repair=False, prepared=None):
    from maya import cmds
    from maya.api import OpenMaya as om
    from maya_guided_quadrangulation import RetopologyCancelled, _AutoTimeLimit
    from maya_retopology_global_flow import (
        audit_automatic_feature_guides, audit_global_rows, audit_required_feature_guides, rebuild_global_geometry,
    )
    from maya_retopology_global_fit import fit_global_surface
    from maya_retopology_global_transfer import (GlobalSurfaceCorrespondence, GlobalTransferRejected,
                                                 plan_global_retry, transfer_global_surface)

    target = target_faces if target_faces is not None else max(24, source.numPolygons)
    output = driver = None
    quality = {}
    retained_contact_exterior = False
    try:
        built = prepared
        if built is None:
            motion_cache = {} if source_feature_cache is None else source_feature_cache

            def source_motion():
                from maya_retopology_animation_samples import sample_skinned_animation

                if "keyed_source_motion" not in motion_cache:
                    motion_cache["keyed_source_motion"] = sample_skinned_animation(source, checkpoint=checkpoint)
                return motion_cache["keyed_source_motion"]

            built = rebuild_global_geometry(source, name, target, feature_tags=feature_tags, checkpoint=checkpoint,
                                            feature_influences=feature_influences, source_feature_cache=source_feature_cache,
                                            feature_fields=feature_fields, crease_witnesses=crease_witnesses,
                                            shape_tolerances=tolerances,
                                            texture_resolutions=getattr(dimensions, "resolutions", None),
                                            source_motion_samples=source_motion if live else None, **options)
        result = built.mesh
        output = result.fullPathName().rsplit("|", 1)[0]
        quality.update(built.quality)
        retained_contact_exterior = any((row.get("native_retry_choice") or {}).get("status")
                                        == "retained_contact_exterior_welded"
                                        for row in quality["global_sheet_flow"])
        if retained_contact_exterior:
            allow_review = False  # This provisional trial has one distinct exterior alternative.
        mapping = GlobalSurfaceCorrespondence(source, result, built.source_faces_by_result_face, checkpoint)
        distances = mapping.measure_geometry()
        protected = {vertex for guide in quality.get("global_feature_corridors", ())
                     for loop in guide["loops"] for vertex in loop}
        for polygon, scope in zip(mapping.target.layout.polygons, built.source_faces_by_result_face):
            if len(scope) == 1:
                protected.update(polygon)
        if prepared is None:
            mapping, distances, fit = fit_global_surface(
                source, result, built.source_faces_by_result_face, mapping, distances,
                protected_vertices=protected, checkpoint=checkpoint)
        else:
            fit = quality["global_localized_fit"]
        quality["global_surface_fit"] = fit
        if fit.get("row_quality"):
            quality.update(fit["row_quality"])
        driver_mapping = None
        exact_vertices = 0
        if live:
            driver_mapping, positions, exact_vertices = mapping.map_polygon_vertices(
                exact_corner_sources=built.exact_corner_sources)
            scopes = {}
            driver_mapping["faceScopes"] = [scopes.setdefault(scope, len(scopes))
                                            for scope in built.source_faces_by_result_face]
            driver_mapping["sheetScopes"] = [sorted(scope) for scope in scopes]
            result.setPoints([om.MPoint(*point) for point in positions], om.MSpace.kWorld)
            result.syncObject()
            mapping = GlobalSurfaceCorrespondence(source, result, built.source_faces_by_result_face, checkpoint)
            distances = mapping.measure_geometry()
            quality.update(audit_global_rows(mapping.target.points, mapping.target.layout.polygons, checkpoint=checkpoint))
            guide_proof = quality.get("global_explicit_feature_guides", {})
            if guide_proof.get("required_guides"):
                quality["global_explicit_feature_guides"] = audit_required_feature_guides(
                    mapping.target.points, mapping.target.layout.polygons, built.source_faces_by_result_face,
                    feature_fields, quality["global_feature_corridors"],
                    roundoff=guide_proof["roundoff_world"], checkpoint=checkpoint)
            if quality.get("global_automatic_feature_guides", {}).get("compared_guides"):
                quality["global_automatic_feature_guides"] = audit_automatic_feature_guides(
                    mapping.target.points, mapping.target.layout.polygons, built.source_faces_by_result_face,
                    built.automatic_feature_fields, quality["global_feature_corridors"],
                    offset=len(feature_fields), checkpoint=checkpoint)
        contact = directional = directional_summary = review_region = review_reason = None
        try:
            try:
                _check_geometry(quality, distances, mapping.source.points, tolerances)
            except GlobalFlowUnavailable as error:
                if allow_local_repair and "source_diagonal_world" in distances:
                    from maya_retopology_global_fit import iter_localized_surface_fit_trials

                    local_trials = []
                    paint_failure = None
                    skipped = {}
                    quality["global_localized_attempts"] = dict(trials=local_trials, skipped=skipped)
                    if checkpoint:
                        checkpoint("Repairing the worst surface crease and testing it in Maya…")
                    for trial in iter_localized_surface_fit_trials(
                            mapping, distances=distances, protected_vertices=protected,
                            rejections=skipped, checkpoint=checkpoint):
                        try:
                            candidate = _build_local_trial(name, trial, built, mapping, feature_fields, checkpoint)
                            return _attempt(source, name, live=live, dimensions=dimensions, rebake=rebake,
                                            checkpoint=checkpoint, target_faces=target_faces, options=options,
                                            feature_influences=feature_influences, feature_tags=feature_tags,
                                            source_feature_cache=source_feature_cache, crease_witnesses=crease_witnesses,
                                            tolerances=tolerances, allow_contact_retry=False, allow_review=False,
                                            feature_fields=feature_fields, prepared=candidate)
                        except (RetopologyCancelled, _AutoTimeLimit):
                            raise
                        except _StrictPaintFailure as failed:
                            local_trials.append(dict(trial.report, reason=str(failed),
                                                     contact_status=failed.measurement["contact_status"]))
                            if paint_failure is None or (failed.plan and not paint_failure.plan):
                                paint_failure = failed
                        except (ValueError, RuntimeError) as failed:
                            local_trials.append(dict(trial.report, reason=str(failed),
                                                     contact_status=getattr(failed, "measurement", {}).get("contact_status")))
                    if paint_failure is not None and not allow_review:
                        raise paint_failure
                else:
                    paint_failure = None
                if not allow_review or "source_diagonal_world" not in distances:
                    raise
                from maya_retopology_review import locate_review_region

                review_region = locate_review_region(mapping, distances, tolerances, protected=protected)
                if review_region is None:
                    if paint_failure is not None:
                        raise paint_failure
                    raise
                review_reason = str(error)
            contact = mapping.measure_contacts(tolerance=distances["source_diagonal_world"] * .0001,
                                               max_work=8_000_000, seconds=35.)
            if contact.get("source_visibility_probe_triangles") and contact["result_scan_complete"]:
                from maya_retopology_regional_rebuild import measure_contact_visibility, summarize_contact_visibility

                directional = measure_contact_visibility(
                    mapping, contact,
                    maximum_layer_gap=distances["source_diagonal_world"] * tolerances["peak_percent"] / 100,
                    checkpoint=checkpoint)
                directional_summary = summarize_contact_visibility(directional)
            if contact["status"] != "ok":
                reason = contact.get("reason") or "Regenerated contacts could not be verified."
                raise GlobalFlowUnavailable(
                    f"{reason} Source pairs {contact['source_pair_count']}, result pairs "
                    f"{contact['result_pair_count']}, unmatched result pairs {contact['introduced_pair_count']}.")
            span = distances["source_diagonal_world"]
            peak_limit, _ = shape_limits_world(span, tolerances)
            bound = (mapping.bound_geometry_peak(peak_limit) if not review_region else
                     {"status": "measured_over_limit", "reason": review_reason})
            distances["peak_bound"] = bound
            if bound["status"] == "bounded":
                distances["continuous_maximum_certified"] = True
                distances["certified_upper_fraction_of_diagonal"] = bound["upper_world"] / span
            elif bound["status"] == "over_limit":
                distance = bound["distance_world"]
                direction = distances["directions"][bound["direction"]]
                sheet = direction["sheets"][bound["sheet"]]
                sheet["worst_sample"] = direction["worst_sample"] = bound
                sheet["worst_source_faces"] = [(bound["source_face_id"], distance), *sheet["worst_source_faces"]]
                distances.update(max_sample_distance_world=distance, max_fraction_of_diagonal=distance / span)
                raise GlobalFlowUnavailable(
                    f"An interior surface point differs by {distance/span:.3%} of the source diagonal.",
                    measurement={"peak_bound": bound})
            elif not live and not review_region:
                raise GlobalFlowUnavailable("Could not certify the maximum shape error between sampled points.",
                                            measurement={"peak_bound": bound})
        except _StrictPaintFailure as failed:
            failed.measurement["localized_attempts"] = quality["global_localized_attempts"]
            raise
        except GlobalFlowUnavailable as error:
            if "global_localized_attempts" in quality:
                error.measurement["localized_attempts"] = quality["global_localized_attempts"]
            error.measurement.update(
                quads=result.numPolygons, support_loops=quality.get("global_feature_loop_count", 0),
                sheet_repairs=[{k: v for k, v in sheet.items()
                                if k in ("source_sheet_id", "native", "native_issues", "crease_repair", "native_retry_choice")
                                or k.startswith("regional")}
                               for sheet in quality["global_sheet_flow"]
                               if sheet.get("crease_repair") or sheet.get("native_retry_choice") or any(k.startswith("regional") and v
                                                                  for k, v in sheet.items())],
                peak_world=distances["max_sample_distance_world"],
                max_fraction_of_diagonal=distances.get("max_fraction_of_diagonal"),
                rms_fraction_of_diagonal=distances.get("rms_fraction_of_diagonal"),
                directions={k: {"rms_world": v["rms_distance_world"], "worst_sample": v["worst_sample"]}
                            for k, v in distances["directions"].items()},
                contact_status=contact["status"] if contact else None)
            if directional_summary is not None:
                error.measurement["contact_visibility"] = directional_summary
            if contact and contact["status"] != "ok":
                from maya_retopology_regional_rebuild import plan_contact_collars, summarize_contact_failure

                scopes = built.source_faces_by_result_face
                error.measurement["contact"] = summarize_contact_failure(contact, scopes)
                if allow_contact_retry:
                    plan, summary = plan_contact_collars(mapping.source, contact, quality["global_sheet_flow"],
                                                         scopes, directional=directional, checkpoint=checkpoint)
                    error.measurement["contact_collar_plan"] = summary
                    if (contact["status"] == "introduced_contacts"
                            and contact["source_scan_complete"] and contact["result_scan_complete"]):
                        peak_limit, rms_limit = shape_limits_world(distances["source_diagonal_world"], tolerances)
                        sheet_plan = plan_global_retry(
                            distances, contact, quality["global_sheet_flow"],
                            peak_tolerance=peak_limit, rms_tolerance=rms_limit,
                            sheet_density=options.get("sheet_density"), exact_sheet_ids=options.get("exact_sheet_ids", ()))
                    else:
                        sheet_plan = None
                    if plan or sheet_plan:
                        raise _ContactRetry(str(error), plan, error.measurement, sheet_plan=sheet_plan) from error
                raise
            guide_audit = error.measurement.get("global_explicit_feature_guides")
            if guide_audit and not options.get("contact_collars"):
                missed_faces = {owner for row in guide_audit["guides"] if row["status"] != "verified"
                                for owner in (feature_fields[row["guide"]][2] or ())}
                missed = {min(sheet): failed for sheet in mapping.source.sheets
                          if (failed := missed_faces.intersection(sheet))}
                plan = plan_global_retry(None, None, quality["global_sheet_flow"],
                                         peak_tolerance=0., rms_tolerance=0., guide_sheets=missed, **options)
                if plan:
                    raise _GeometryRetry(str(error), plan, error.measurement) from error
            span = distances.get("source_diagonal_world")
            if span and not options.get("contact_collars"):
                peak_limit, rms_limit = shape_limits_world(span, tolerances)
                plan = plan_global_retry(distances, {}, quality["global_sheet_flow"],
                                         peak_tolerance=peak_limit, rms_tolerance=rms_limit, **options)
                if plan:
                    raise _GeometryRetry(str(error), plan, error.measurement) from error
            raise
        quality["global_surface"] = distances
        quality["global_contact"] = contact
        if directional_summary is not None:
            quality["global_contact_visibility"] = directional_summary
        vertex_loops = tuple(
            loop for guide in quality.get("global_feature_corridors", ()) for loop in guide["loops"])
        if vertex_loops:
            from maya_retopology_refinement_validation import _feature_loop_edges
            edge_loops = _feature_loop_edges(result, vertex_loops)
            if len(edge_loops) != len(vertex_loops):
                raise GlobalFlowUnavailable("Maya could not resolve every support loop on the assembled mesh.")
            quality.update(feature_flow_edge_loops=edge_loops, feature_flow_loop_count=len(edge_loops))
        if rebake:
            from maya_retopology_global_flat import prepare_flat_colour
            flat = prepare_flat_colour(source, result, mapping, checkpoint=checkpoint)
            if flat is None:
                bake = _bake_verified(source, result, dimensions, mapping,
                                      distances["source_diagonal_world"] * tolerances["peak_percent"] / 100,
                                      checkpoint, tolerances, allow_review=(allow_review and not review_region
                                                                           and distances.get("continuous_maximum_certified")
                                                                           and contact["status"] == "ok"))
                if scope := bake.pop("retained_paint_scope", None):
                    review_region = scope
                    review_reason = "Rebaked paint review. A small region exceeds the independent RGB error limits."
                quality.update(global_bake_cleanup=bake, rebaked_paint=bake)
            else:
                quality["flat_colour"] = flat
        else:
            try:
                transfer = transfer_global_surface(source, result, dimensions, correspondence=mapping,
                                                   measured_geometry=distances, checkpoint=checkpoint,
                                                   uv_tolerance=tolerances["uv_texels"],
                                                   exact_corner_sources=built.exact_corner_sources)
            except GlobalTransferRejected as error:
                measurement = {key: error.report[key] for key in ("uv_accuracy", "material_review", "texture_issues")
                               if key in error.report}
                if (allow_review and not review_region and distances.get("continuous_maximum_certified")
                        and "uv_accuracy" in measurement and "texture_issues" not in measurement):
                    from maya_retopology_review import locate_uv_review_region

                    review_region = locate_uv_review_region(result, mapping, error.report, tolerances["uv_texels"])
                if not review_region or review_region.get("kind") != "uv":
                    from maya_retopology_global_transfer import paint_failure_sheets

                    measurement.update(quads=result.numPolygons, contact_status=contact["status"],
                                       max_fraction_of_diagonal=distances.get("max_fraction_of_diagonal"),
                                       rms_fraction_of_diagonal=distances.get("rms_fraction_of_diagonal"),
                                       continuous_maximum_certified=distances.get("continuous_maximum_certified", False))
                    sheets = paint_failure_sheets(mapping, measurement)
                    plan = plan_global_retry(None, None, quality["global_sheet_flow"],
                                             peak_tolerance=0., rms_tolerance=0., paint_sheets=sheets,
                                             sheet_density=options.get("sheet_density"),
                                             exact_sheet_ids=options.get("exact_sheet_ids", ())) if sheets else None
                    raise _StrictPaintFailure(str(error), measurement, plan) from error
                review_reason = "The original UV charts and materials verify. A small region exceeds the paint drift limit."
                transfer = error.report
            if not review_region or review_region.get("kind") != "uv":
                _check_paint(transfer, tolerances["uv_texels"])
            quality.update(transfer)
        if live:
            from maya_retopology_indexed_surface import attach_indexed_mapping
            expected = result.getPoints(om.MSpace.kWorld)
            driver = attach_indexed_mapping(source, result, driver_mapping)
            quality["indexed_driver"] = driver
            result.syncObject()
            observed = result.getPoints(om.MSpace.kWorld)
            error = max(a.distanceTo(b) for a,b in zip(expected,observed))
            if len(expected) != len(observed) or error > distances["source_diagonal_world"] * 1e-6:
                raise GlobalFlowUnavailable(f"Rig attachment moved the rebuilt surface by {error:g} scene units.")
            quality["deformation"] = dict(source=source.fullPathName(), nodes=[driver],
                                          deformer_types=["indexed source surface"], current_pose_max_vertex_error=error,
                                          exact_vertices=exact_vertices,
                                          interpolated_vertices=result.numVertices - exact_vertices,
                                          polygon_coordinates=result.numVertices)
        quality.update(global_flow_rebaked="rebaked_paint" in quality, global_flow_new_uvs=rebake,
                       global_flow_quality="measured", checked_openings=quality["global_source_openings"])
        if review_region:
            from maya_retopology_review import retain_review

            quality.update(retain_review(source, result, mapping, review_region, review_reason, tolerances,
                                         quality, checkpoint=checkpoint), global_flow_quality="review")
        output = driver = None
        return result, quality
    except GlobalFlowUnavailable as error:
        if retained_contact_exterior:
            error.measurement["retained_contact_exterior"] = True
        raise
    except (RetopologyCancelled, _AutoTimeLimit):
        raise
    except (ValueError, RuntimeError, OSError) as error:
        measurement = {"retained_contact_exterior": True} if retained_contact_exterior else None
        raise GlobalFlowUnavailable(str(error), measurement=measurement) from error
    finally:
        if output:
            try:
                for node in (driver, output):
                    if node and cmds.objExists(node):
                        cmds.delete(node)
            finally:
                rollback_global_bake(quality)
