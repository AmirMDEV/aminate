"""Run the separately installed QuadWild-BiMDF solver on owned indexed sheets."""

from collections import defaultdict
from hashlib import sha256
import json
from math import dist, isfinite
import os
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
from time import monotonic

from aminate_bend_mesh import _cross, _dot, _subtract, quad_is_distorted
from maya_retopology_global import GlobalFlowUnavailable, _check_geometry, flow_tolerances, shape_limits_world
from maya_retopology_global_flow import _boundary_cycles, _create_geometry, audit_global_rows
from maya_retopology_global_transfer import (GlobalSurfaceCorrespondence, GlobalTransferRejected, _NativeSurface,
                                             _edge_uses, _indexed_sheets, _unit_normal, transfer_global_surface)


_LAYOUT_ATTR = "aminateQuadWildLayout"
_LAYOUT_VERSION = 1


def _installation():
    value = os.environ.get("AMINATE_QUADWILD_DIR")
    local_data = os.environ.get("LOCALAPPDATA")
    default = Path(local_data) / "Aminate" / "Tools" / "QuadWild-BiMDF" / "0.0.2-preserve-input" if local_data else None
    root = Path(value).resolve() if value else default
    if root is None or not root.is_dir():
        raise GlobalFlowUnavailable("The private QuadWild-BiMDF runtime is missing from the Aminate local app data folder.")
    executable_dir = Path(os.environ["AMINATE_QUADWILD_BIN_DIR"]).resolve() if "AMINATE_QUADWILD_BIN_DIR" in os.environ else root
    if (executable_dir / "bin" / "quadwild.exe").is_file():
        executable_dir /= "bin"
    tracer = executable_dir / "quadwild.exe"
    solver = executable_dir / "quad_from_patches.exe"
    preparation = root / "config" / "prep_config" / "basic_setup_Mechanical.txt"
    flow = root / "config" / "main_config" / "flow.txt"
    for path in (tracer, solver, preparation, flow,
                 root / "config" / "main_config" / "flow_virtual_simple.json",
                 root / "config" / "satsuma" / "default.json"):
        if not path.is_file():
            raise GlobalFlowUnavailable(f"The QuadWild-BiMDF installation is missing {path.name}.")
    return root, tracer, solver, preparation, flow


def _run(command, directory, log, message, checkpoint):
    with log.open("wb") as stream:
        with subprocess.Popen([str(value) for value in command], cwd=directory, stdin=subprocess.DEVNULL,
                              stdout=stream, stderr=subprocess.STDOUT,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)) as process:
            deadline = monotonic() + 240
            try:
                while process.poll() is None:
                    if checkpoint:
                        checkpoint(message)
                    remaining = deadline - monotonic()
                    if remaining <= 0:
                        raise GlobalFlowUnavailable(f"{message} QuadWild reached its time limit.")
                    try:
                        process.wait(timeout=min(.25, remaining))
                    except subprocess.TimeoutExpired:
                        continue
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait()
            status = process.returncode
    if status:
        raise GlobalFlowUnavailable(f"{message} QuadWild exited with status 0x{status & 0xffffffff:08X}.")


def _read_quad_obj(path):
    points, faces = [], []
    with path.open(encoding="ascii") as stream:
        for line in stream:
            fields = line.partition("#")[0].split()
            if not fields:
                continue
            if fields[0] == "v":
                point = tuple(map(float, fields[1:]))
                if len(point) != 3 or not all(map(isfinite, point)):
                    raise ValueError("QuadWild returned an invalid position.")
                points.append(point)
            elif fields[0] == "f":
                indices = tuple(int(item.split("/")[0]) for item in fields[1:])
                face = tuple(index - 1 if index > 0 else len(points) + index for index in indices)
                if (len(face) != 4 or len(set(face)) != 4 or 0 in indices
                        or any(not 0 <= index < len(points) for index in face)):
                    raise ValueError("QuadWild returned a face with invalid quad connectivity.")
                faces.append(face)
    if not faces:
        raise ValueError("QuadWild returned no quads.")
    if len({vertex for face in faces for vertex in face}) != len(points):
        raise ValueError("QuadWild returned vertices outside its quad faces.")
    sheets, _ = _indexed_sheets(faces)
    if len(sheets) != 1:
        raise ValueError(f"QuadWild split one indexed source sheet into {len(sheets)} sheets.")
    return points, faces


def _patch_border_vertices(path, faces):
    label = None
    labels = []
    with path.open(encoding="ascii") as stream:
        for line in stream:
            if line.startswith("usemtl "):
                label = line.strip()
            elif line.startswith("f "):
                labels.append(label)
    if len(labels) != len(faces) or None in labels:
        raise ValueError("QuadWild did not label every quad patch.")
    return sorted({vertex for edge, sides in _edge_uses(faces).items()
                   if len(sides) != 2 or labels[sides[0][0]] != labels[sides[1][0]]
                   for vertex in edge})


def _edge_features(points, triangles, source_triangles, charts, materials):
    """Trace indexed opening rims, UV cuts and material borders."""
    incidences = defaultdict(list)
    normals = []
    for face, triangle in enumerate(triangles):
        a, b, c = (points[vertex] for vertex in triangle)
        normals.append(_unit_normal(a, b, c))
        for edge, (a, b) in enumerate(zip(triangle, triangle[1:] + triangle[:1])):
            incidences[tuple(sorted((a, b)))].append((face, edge, a < b))
    result = []
    for sides in incidences.values():
        face, edge, forward = sides[0]
        sharp_kind = 1
        if len(sides) == 2:
            other, other_edge, other_forward = sides[1]
            sa, sb = source_triangles[face], source_triangles[other]
            seam = materials[sa] != materials[sb]
            for chart in charts:
                left = chart[face]
                right = chart[other]
                if left and right:
                    left = left[edge], left[(edge + 1) % 3]
                    right = right[other_edge], right[(other_edge + 1) % 3]
                    seam |= (left != (right if forward == other_forward else right[::-1]))
            first, second = normals[face], normals[other]
            if not seam:
                continue
            triangle = triangles[face]
            tangent = _subtract(points[triangle[(edge + 1) % 3]], points[triangle[edge]])
            sharp_kind = int(_dot(_cross(first, second), tangent) >= 0)
        result.append((sharp_kind, face, edge))
    return result


def _trace_sheet(installation, folder, points, faces, features, label, checkpoint):
    root, tracer, solver, preparation, flow = installation
    obj = folder / "sheet.obj"
    with obj.open("w", encoding="ascii", newline="\n") as stream:
        for point in points:
            stream.write("v " + " ".join(format(value, ".17g") for value in point) + "\n")
        for face in faces:
            stream.write("f " + " ".join(str(vertex + 1) for vertex in face) + "\n")
    config = preparation.read_text(encoding="ascii")
    settings = {"do_remesh": "0", "sharp_feature_thr": "-1", "alpha": "0.02", "scaleFact": "1"}
    for key, value in settings.items():
        config, replacements = re.subn(rf"(?m)^{key} [^\n]+$", f"{key} {value}", config)
        if replacements != 1:
            raise GlobalFlowUnavailable(f"The QuadWild preparation profile has an unsupported {key} setting.")
    config = re.sub(r"(?m)^preserve_input_topology [01]\n?", "", config)
    prep = folder / "direct.txt"
    prep.write_text(config.rstrip() + "\npreserve_input_topology 1\n", encoding="ascii")
    sharp = folder / "sheet.sharp"
    sources = ("\n".join(",".join(map(str, row)) for row in features) + "\n") if features else ""
    sharp.write_text(f"{len(features)}\n{sources}", encoding="ascii")
    args = [tracer, obj, "2", prep]
    if features:
        args.append(sharp)
    _run(args, root, folder / "trace.log", f"Tracing QuadWild feature lines on {label}…", checkpoint)
    patch = folder / "sheet_rem_p0.obj"
    if not patch.is_file():
        raise GlobalFlowUnavailable(f"QuadWild produced no traced patches for {label}.")
    _run([solver, patch, "1", flow], root, folder / "solve.log",
         f"Solving QuadWild quad patches on {label}…", checkpoint)
    output = folder / "sheet_rem_p0_1_quadrangulation.obj"
    if not output.is_file():
        raise GlobalFlowUnavailable(f"QuadWild produced no quad mesh for {label}.")
    points, quads = _read_quad_obj(output)
    return points, quads, _patch_border_vertices(output, quads)


def _sheet_triangle_charts(source, surface):
    """Resolve ordered UV corners after any source fan repair, retaining UV IDs across face cuts."""
    from maya_guided_quadrangulation import _uv_face_ids

    layout = surface.layout
    chart_rows = [list(_uv_face_ids(source, name)) for name in source.getUVSetNames()]
    original = []
    for rows in chart_rows:
        uv_triangles = []
        for face, triangle in zip(layout.owners, layout.triangles, strict=True):
            polygon = layout.polygons[face]
            uv_triangles.append(tuple(rows[face][polygon.index(v)] for v in triangle) if rows[face] else ())
        if surface.contact_repaired:
            repaired = []
            for index, weights in surface.prepared_affine_origins:
                uv = uv_triangles[index]
                # A weighted vertex on an original edge inherits that edge's UV identities.
                repaired.append(tuple(tuple(sorted((key, weight) for key, weight in zip(uv, row) if weight))
                                      for row in weights) if uv else ())
            original.append(repaired)
        else:
            original.append(uv_triangles)
    return original


def _solve(source, installation, directory, checkpoint):
    from maya_retopology_global_flow import fit_opening_contours
    from maya_retopology_materials import face_materials

    surface = _NativeSurface(source, checkpoint, repair_source=True)
    charts = _sheet_triangle_charts(source, surface)
    materials = face_materials(source, checkpoint=checkpoint)
    records = [[] for _ in surface.sheets]
    for index, native in enumerate(surface.contact_owners):
        face = surface.layout.owners[native]
        records[surface.sheet_by_face[face]].append((index, face))
    all_points, all_faces, hints, stats = [], [], [], []
    for ordinal, (scope, records_for_sheet) in enumerate(zip(surface.sheets, records, strict=True), 1):
        indices, owners = map(tuple, zip(*records_for_sheet))
        triangles = tuple(surface.contact_triangles[index] for index in indices)
        vertex_ids = sorted({vertex for face in triangles for vertex in face})
        local = {vertex: index for index, vertex in enumerate(vertex_ids)}
        points = [surface.contact_points[vertex] for vertex in vertex_ids]
        triangles = [tuple(local[vertex] for vertex in face) for face in triangles]
        source_sheets, _ = _indexed_sheets(triangles)
        if len(source_sheets) != 1:
            raise GlobalFlowUnavailable(f"Source sheet {ordinal} has inconsistent prepared ownership.")
        openings = len(_boundary_cycles(triangles))
        feature_lines = _edge_features(points, triangles, owners,
                                       [[chart[index] for index in indices] for chart in charts], materials)
        folder = directory / f"sheet-{ordinal}"
        folder.mkdir()
        label = f"source sheet {ordinal} of {len(records)}"
        try:
            quads_points, quads, locked = _trace_sheet(installation, folder, points, triangles, feature_lines,
                                                       label, checkpoint)
            if len(_boundary_cycles(quads)) != openings:
                raise ValueError(f"QuadWild changed the number of openings on {label}.")
        except (ValueError, OSError) as error:
            raise GlobalFlowUnavailable(f"{label.capitalize()} could not verify. {error}") from error
        opening_issue = None
        try:
            quads_points, _, bound = fit_opening_contours(
                points, triangles, quads_points, quads, checkpoint=checkpoint)
        except ValueError as error:
            bound = None
            opening_issue = f"{label.capitalize()} opening could not be fitted. {error}"
        offset = len(all_points)
        all_points.extend(quads_points)
        all_faces.extend(tuple(offset + vertex for vertex in quad) for quad in quads)
        hints.extend([frozenset(scope)] * len(quads))
        stats.append(dict(source_sheet_id=min(scope), global_quad_faces=len(quads), source_openings=openings,
                          opening_error_bound=bound, opening_issue=opening_issue, tagged_edges=len(feature_lines),
                          protected_vertices=[offset + vertex for vertex in locked]))
    return all_points, all_faces, tuple(hints), stats


def _fingerprint(rows):
    return sha256(repr(tuple(rows)).encode("ascii")).hexdigest()


def quadwild_layout(shape):
    from maya import cmds

    plug = f"{shape}.{_LAYOUT_ATTR}"
    if not cmds.objExists(plug):
        return None
    layout = json.loads(cmds.getAttr(plug))
    if not isinstance(layout, dict) or layout.get("version") != _LAYOUT_VERSION:
        raise ValueError("This QuadWild layout uses an unsupported format. Select the original mesh to trace it again.")
    return layout


def _reuse_layout(source, selected, layout, checkpoint):
    from maya.api import OpenMaya as om

    surface = _NativeSurface(source, checkpoint, repair_source=True)
    if _fingerprint(surface.layout.polygons) != layout["source_topology"]:
        raise GlobalFlowUnavailable("The original indexed topology changed. Select the original mesh to trace it again.")
    faces = tuple(tuple(selected.getPolygonVertices(face)) for face in range(selected.numPolygons))
    if _fingerprint(faces) != layout["quad_topology"]:
        raise GlobalFlowUnavailable("The selected QuadWild connectivity changed.")
    points = [tuple(point)[:3] for point in selected.getPoints(om.MSpace.kWorld)]
    sheets = {min(scope): scope for scope in surface.sheets}
    stats = layout["sheets"]
    if set(sheets) != {row["source_sheet_id"] for row in stats}:
        raise GlobalFlowUnavailable("The original indexed source-sheet ownership changed.")
    hints = tuple(frozenset(sheets[row["source_sheet_id"]])
                  for row in stats for _ in range(row["global_quad_faces"]))
    return points, faces, hints, stats


def _measure_layout(source, mesh, hints, stats, dimensions, tolerances, checkpoint, refit):
    from maya_retopology_global_fit import fit_global_surface

    mapping = GlobalSurfaceCorrespondence(source, mesh, hints, checkpoint)
    distances = mapping.measure_geometry()
    fit = {}
    if refit:
        protected = [vertex for row in stats for vertex in row["protected_vertices"]]
        before = count_distorted_quads(mapping)
        mapping, distances, fit = fit_global_surface(source, mesh, hints, mapping, distances,
                                                      protected_vertices=protected, checkpoint=checkpoint)
        if not fit.get("accepted_steps"):
            raise GlobalFlowUnavailable("Refitting the same QuadWild layout produced no verified shape improvement.")
        after = count_distorted_quads(mapping)
        if after > before:
            raise GlobalFlowUnavailable("The refit introduced more distorted QuadWild faces.")
        fit.update(distorted_quads_before=before, distorted_quads_after=after)
    quality = audit_global_rows(mapping.target.points, mapping.target.layout.polygons, checkpoint=checkpoint)
    opening_issues = [(row["source_sheet_id"], row["opening_issue"]) for row in stats if row["opening_issue"]]
    bounds = [row["opening_error_bound"] for row in stats if row["opening_error_bound"] is not None]
    quality.update(global_flow_method="quadwild", global_sheet_flow=tuple(stats), global_source_sheets=len(stats),
                   global_source_openings=sum(row["source_openings"] for row in stats),
                   global_opening_contours_verified=not opening_issues, global_opening_issues=opening_issues,
                   global_opening_error_bound=max(bounds, default=None),
                   global_surface_fit=fit, global_tagged_edges=sum(row["tagged_edges"] for row in stats),
                   global_topology_verified=True, global_surface=distances)
    axes = tuple(zip(*mapping.source.points))
    span = dist(tuple(map(min, axes)), tuple(map(max, axes)))
    if not span:
        raise GlobalFlowUnavailable("The original mesh has zero spatial extent.")
    peak_limit, _ = shape_limits_world(span, tolerances)
    sampled_peak = distances["max_sample_distance_world"]
    distances.update(source_diagonal_world=span, max_fraction_of_diagonal=sampled_peak / span,
                     rms_fraction_of_diagonal=max(row["rms_distance_world"]
                                                  for row in distances["directions"].values()) / span)
    issues = []
    try:
        _check_geometry(quality, distances, mapping.source.points, tolerances)
    except GlobalFlowUnavailable as error:
        issues.append(str(error))
    if sampled_peak <= peak_limit:
        bound = mapping.bound_geometry_peak(peak_limit)
        distances["peak_bound"] = bound
        if bound["status"] == "bounded":
            distances.update(continuous_maximum_certified=True,
                             certified_upper_fraction_of_diagonal=bound["upper_world"] / span)
        elif bound["status"] == "over_limit":
            distances["max_fraction_of_diagonal"] = bound["distance_world"] / span
            issues.append(f"An interior surface point differs by {bound['distance_world'] / span:.6%} of the source diagonal.")
        else:
            issues.append("The full bidirectional shape peak could not be certified.")
    contact = mapping.measure_contacts(tolerance=span * tolerances["contact_percent"] / 100,
                                       max_work=8_000_000, seconds=35.)
    quality["global_contact"] = contact
    if contact["status"] != "ok":
        issues.append(contact.get("reason") or "QuadWild contacts could not be measured.")
    elif contact["source_pair_count"] or contact["result_pair_count"]:
        issues.append("Contact ownership has no reciprocal certificate.")
    else:
        contact.update(reciprocal_status="ok", continuous_contact_matching_certified=True)
    try:
        paint = transfer_global_surface(source, mesh, dimensions, correspondence=mapping,
                                        measured_geometry=distances, checkpoint=checkpoint,
                                        allow_inexact_paint=True, uv_tolerance=tolerances["uv_texels"])
        quality.update(paint)
        uv = paint["uv_accuracy"]
        materials = paint["material_review"]
        if uv["status"] == "unsafe":
            issues.append("The original UV cuts, paint or material borders did not verify.")
        elif uv["status"] != "no_uvs" and not uv["continuous_maximum_certified"]:
            issues.append("Paint drift has no continuous certificate.")
        if materials["status"] != "ok":
            issues.append("Original material boundaries did not verify.")
        if not uv["continuous_maximum_certified"] and len(set(face_material_labels(source, checkpoint))) > 1:
            issues.append("Material ownership has no continuous certificate.")
    except GlobalTransferRejected as error:
        quality.update(error.report)
        issues.append(str(error))
    if issues:
        quality.update(global_flow_status="review", global_flow_quality="review", review_reason=" ".join(issues),
                       quadwild_review=True)
    else:
        quality.update(global_flow_status="verified", global_flow_quality="measured")
    return quality, mapping.source.layout.polygons


def count_distorted_quads(mapping):
    points = mapping.target.points
    return sum(quad_is_distorted([points[vertex] for vertex in quad]) for quad in mapping.target.layout.polygons)


def face_material_labels(source, checkpoint):
    from maya_retopology_materials import face_materials

    return face_materials(source, checkpoint=checkpoint)


def recover_quadwild_flow(source, name, *, live, dimensions, rebake, target_faces, checkpoint,
                          feature_influences=(), feature_flow_tolerances=None, feature_fields=(),
                          allow_authored_transition=False, allow_review=False, previous=None):
    """Keep the QuadWild wire available for review while checking original surface and paint."""
    from maya import cmds
    from maya.api import OpenMaya as om
    from maya_guided_quadrangulation import RetopologyCancelled, _AutoTimeLimit

    if live or rebake or target_faces is not None or feature_fields:
        raise GlobalFlowUnavailable("QuadWild uses Auto density on static meshes with original paint and automatic features.")
    output = None
    try:
        if previous is not None:
            points, faces, hints, stats = _reuse_layout(source, *previous, checkpoint)
        else:
            installation = _installation()
            with TemporaryDirectory(prefix="aminate-quadwild-", dir=os.environ.get("AMINATE_QUADWILD_WORK_DIR")) as scratch:
                points, faces, hints, stats = _solve(source, installation, Path(scratch), checkpoint)
        output, mesh = _create_geometry(name, points, faces, om, cmds)
        if mesh.numVertices != len(points) or tuple(map(tuple, faces)) != tuple(
                tuple(mesh.getPolygonVertices(face)) for face in range(mesh.numPolygons)):
            raise GlobalFlowUnavailable("Maya changed the indexed QuadWild layout on import.")
        quality, original_faces = _measure_layout(source, mesh, hints, stats, dimensions,
                                                  flow_tolerances(feature_flow_tolerances), checkpoint,
                                                  refit=previous is not None)
        data = dict(version=_LAYOUT_VERSION, source_topology=_fingerprint(original_faces),
                    quad_topology=_fingerprint(faces), sheets=stats)
        path = mesh.fullPathName()
        cmds.addAttr(path, longName=_LAYOUT_ATTR, dataType="string", hidden=True)
        cmds.setAttr(f"{path}.{_LAYOUT_ATTR}", json.dumps(data, separators=(",", ":")), type="string")
        output = None
        return mesh, quality
    except (RetopologyCancelled, _AutoTimeLimit):
        raise
    except (ValueError, OSError, RuntimeError) as error:
        failure = error if isinstance(error, GlobalFlowUnavailable) else GlobalFlowUnavailable(str(error))
        failure.attempts = [dict(failure.measurement, method="quadwild", reason=str(failure), result="declined")]
        if failure is error:
            raise
        raise failure from error
    finally:
        if output and cmds.objExists(output):
            cmds.delete(output)
