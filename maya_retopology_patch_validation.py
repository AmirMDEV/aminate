"""Verify a local quad edit against the two actual Maya-native triangulations."""

from collections import Counter, defaultdict
from math import dist, hypot, isfinite
from time import monotonic


def _area2(a, b, c):
    return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])


def _normal(a, b, c):
    ux, uy, uz = (y - x for x, y in zip(a, b))
    vx, vy, vz = (y - x for x, y in zip(a, c))
    return uy * vz - uz * vy, uz * vx - ux * vz, ux * vy - uy * vx


def _weights(p, tri):
    a, b, c = tri
    d = _area2(a, b, c)
    return _area2(b, c, p) / d, _area2(c, a, p) / d, _area2(a, b, p) / d


def _mix(weights, values):
    return tuple(sum(w * x for w, x in zip(weights, axis)) for axis in zip(*values))


def _overlap(first, second):
    """Clip one CCW native triangle against the other in the common projection."""
    polygon = list(first)
    for a, b in zip(second, second[1:] + second[:1]):
        if not polygon:
            break
        clipped = []
        p = polygon[-1]
        sp = _area2(a, b, p)
        for q in polygon:
            sq = _area2(a, b, q)
            if (sp < 0) != (sq < 0):
                t = sp / (sp - sq)
                clipped.append(tuple(x + (y - x) * t for x, y in zip(p, q)))
            if sq >= 0:
                clipped.append(q)
            p, sp = q, sq
        polygon = clipped
    return polygon


def _rim(triangles):
    edges = Counter((a, b) for tri in triangles for a, b in zip(tri, tri[1:] + tri[:1]))
    if any(count != 1 for count in edges.values()):
        return None
    boundary = {edge for edge in edges if edge[::-1] not in edges}
    following = dict(boundary)
    if len(following) != len(boundary) or not following:
        return None
    first = next(iter(following))
    current, seen = first, set()
    while current in following and current not in seen:
        seen.add(current)
        current = following[current]
    if current != first or len(seen) != len(boundary):
        return None
    return boundary


def _projection(points, triangles):
    normals = [_normal(*(points[v] for v in tri)) for tri in triangles]
    total = tuple(sum(axis) for axis in zip(*normals))
    axis = max(range(3), key=lambda i: abs(total[i]))
    if not total[axis] or any(n[axis] * total[axis] <= 0 for n in normals):
        return None
    axes = [i for i in range(3) if i != axis]
    if (axis == 1) == (total[axis] > 0):
        axes.reverse()
    return axes


def _simple_rim(points, rim, axes):
    """A single native boundary must project to a simple polygon."""
    projected = {v: tuple(points[v][i] for i in axes) for edge in rim for v in edge}
    edges = list(rim)
    for i, (u, v) in enumerate(edges):
        a, b = projected[u], projected[v]
        if a == b:
            return False
        for s, t in edges[i + 1 :]:
            if u in (s, t) or v in (s, t):
                continue
            c, d = projected[s], projected[t]
            if any(max(a[k], b[k]) < min(c[k], d[k]) or max(c[k], d[k]) < min(a[k], b[k]) for k in range(2)):
                continue
            if _area2(a, b, c) * _area2(a, b, d) <= 0 and _area2(c, d, a) * _area2(c, d, b) <= 0:
                return False
    return True


def _tiles(points, triangles, axes, uv_by_vertex):
    tiles = []
    for ids in triangles:
        xyz = tuple(points[v] for v in ids)
        uv = {name: tuple(coords[v] for v in ids) for name, coords in uv_by_vertex.items()}
        plane = tuple(tuple(point[i] for i in axes) for point in xyz)
        area = _area2(*plane)
        space = hypot(*_normal(*xyz))
        if not isfinite(area) or area <= 0 or not isfinite(space) or space <= 0:
            return None
        density = {name: _area2(*coords) / space for name, coords in uv.items()}
        if any(not isfinite(value) or not value for value in density.values()):
            return None
        tiles.append((plane, xyz, uv, area, density))
    return tiles


def _overlay(first, second, checkpoint):
    # The patch rim, oriented native connectivity and both coverages are checked
    # independently. The UV and position maps are affine on each clipped cell.
    count = len(first) * len(second)
    if count > 160000:
        return None
    covered_a, covered_b = [0.0] * len(first), [0.0] * len(second)
    shape, density, drift = 0.0, 0.0, {}
    for i, (a, xyz_a, uv_a, area_a, density_a) in enumerate(first):
        if checkpoint and i % 16 == 0:
            checkpoint("Comparing UVs and surface displacement inside the local patch…")
        for j, (b, xyz_b, uv_b, area_b, density_b) in enumerate(second):
            if any(
                max(v[k] for v in a) < min(v[k] for v in b) or max(v[k] for v in b) < min(v[k] for v in a)
                for k in (0, 1)
            ):
                continue
            poly = _overlap(a, b)
            if len(poly) < 3:
                continue
            size = sum(_area2(poly[0], poly[h], poly[h + 1]) for h in range(1, len(poly) - 1))
            if size <= 0:
                continue
            covered_a[i] += size
            covered_b[j] += size
            for name, v in density_a.items():
                if v * density_b[name] <= 0:
                    return None
                ratio = max(v / density_b[name], density_b[name] / v) ** 0.5
                density = max(density, ratio - 1)
            for p in poly:
                wa, wb = _weights(p, a), _weights(p, b)
                shape = max(shape, dist(_mix(wa, xyz_a), _mix(wb, xyz_b)))
                for name, coords in uv_a.items():
                    error = dist(_mix(wa, coords), _mix(wb, uv_b[name]))
                    drift[name] = max(drift.get(name, 0.0), error)
    for tiles, areas in ((first, covered_a), (second, covered_b)):
        if any(abs(found - tile[3]) > tile[3] * 1e-7 for tile, found in zip(tiles, areas)):
            return None
    return shape, density, drift


def _read(mesh, names, checkpoint):
    import maya.api.OpenMaya as om
    from maya_retopology_uv_validation import _native_triangle_corners, _native_uv_layout
    from maya_retopology_materials import face_materials

    native_points = mesh.getPoints(om.MSpace.kWorld)
    native = _native_triangle_corners(mesh, native_points, checkpoint)
    if native is None:
        return None
    triangles, counts = native
    layouts = {name: _native_uv_layout(mesh, name, counts) for name in names}
    if any(value is None for value in layouts.values()):
        return None
    by_face = defaultdict(list)
    for tri, (face, _) in triangles.items():
        by_face[face].append(tri)
    return (
        [tuple(p)[:3] for p in native_points],
        triangles,
        by_face,
        layouts,
        face_materials(mesh, checkpoint=checkpoint),
    )


def _uv_vertices(tris, lookup, layout):
    coords, faces = layout
    result = {}
    for tri in tris:
        face, corners = lookup[tri]
        for v, c in zip(tri, corners):
            uv = faces[face][c]
            if result.setdefault(v, uv) != uv:
                return None
    return result


def patch_limits(points, rim, triangles):
    """Scale the existing surface tolerance to the edited patch and its rim."""
    shortest = min(dist(points[x], points[y]) for x, y in rim)
    patch_points = [points[v] for tri in triangles for v in tri]
    span = hypot(*(max(axis) - min(axis) for axis in zip(*patch_points)))
    return min(shortest * 0.03, span * 0.005), 0.04, 0.25


def certify_disk(source, result, patches, dimensions, checkpoint=None):
    """Read back both meshes. Accept only disjoint disks with identical rims."""
    from maya_retopology_quad_recovery import native_self_contact
    from maya_retopology_uv_validation import _result_issues

    start = monotonic()
    names = set(source.getUVSetNames())
    if names != set(result.getUVSetNames()) or (names and dimensions is None):
        return None
    if dimensions is not None and (dimensions.issues or _result_issues(result, dimensions, checkpoint)):
        return None
    left, right = _read(source, names, checkpoint), _read(result, names, checkpoint)
    if not left or not right:
        return None
    a, before, faces_a, uv_a, mat_a = left
    b, after, faces_b, uv_b, mat_b = right
    if len(b) < len(a) or a != b[: len(a)] or not all(isfinite(x) for p in b for x in p):
        return None
    active = {n for n in names if uv_a[n][0]}
    if active != {n for n in names if uv_b[n][0]}:
        return None
    if dimensions and any(n not in active for mapped in dimensions.bindings.values() for n in mapped):
        return None
    sizes = {n: tuple(dimensions.resolutions.get(n, (2048, 2048))) for n in active}
    if any(len(s) != 2 or any(not isfinite(v) or v <= 0 for v in s) for s in sizes.values()):
        return None
    forward, reverse = {n: {} for n in active}, {n: {} for n in active}
    added_uvs = {name: {} for name in active}

    def match(name, original, candidate):
        return (
            uv_a[name][0][original] == uv_b[name][0][candidate]
            and forward[name].setdefault(original, candidate) == candidate
            and reverse[name].setdefault(candidate, original) == original
        )

    covered_a, covered_b, used_faces_a, used_faces_b = set(), set(), set(), set()
    max_shape = max_density = 0.0
    max_drift = {name: 0.0 for name in active}
    if not patches:
        return None
    for original_ids, candidate_ids in patches:
        ids_a, ids_b = set(original_ids), set(candidate_ids)
        if (
            not ids_a
            or not ids_b
            or ids_a & used_faces_a
            or ids_b & used_faces_b
            or not ids_a <= faces_a.keys()
            or not ids_b <= faces_b.keys()
        ):
            return None
        used_faces_a.update(ids_a)
        used_faces_b.update(ids_b)
        if len({mat_a[f] for f in ids_a} | {mat_b[f] for f in ids_b}) != 1:
            return None
        first = [t for f in ids_a for t in faces_a[f]]
        second = [t for f in ids_b for t in faces_b[f]]
        rim = _rim(first)
        if not rim or rim != _rim(second):
            return None
        axes = _projection(a, first)
        if axes is None or not _simple_rim(a, rim, axes):
            return None
        coords_a, coords_b = {}, {}
        for n in active:
            src, dst = _uv_vertices(first, before, uv_a[n]), _uv_vertices(second, after, uv_b[n])
            if src is None or dst is None or not src.keys() <= dst.keys():
                return None
            if any(not match(n, original, dst[v]) for v, original in src.items()):
                return None
            for vertex in dst.keys() - src.keys():
                if vertex < len(a) or added_uvs[n].setdefault(dst[vertex], vertex) != vertex:
                    return None
            coords_a[n] = {v: tuple(x * y for x, y in zip(uv_a[n][0][uv], sizes[n])) for v, uv in src.items()}
            coords_b[n] = {v: tuple(x * y for x, y in zip(uv_b[n][0][uv], sizes[n])) for v, uv in dst.items()}
        aa, bb = _tiles(a, first, axes, coords_a), _tiles(b, second, axes, coords_b)
        if not aa or not bb:
            return None
        values = _overlay(aa, bb, checkpoint)
        if values is None:
            return None
        shape, density, drift = values
        shape_limit, density_limit, paint_limit = patch_limits(a, rim, first)
        if shape > shape_limit or density > density_limit or any(v > paint_limit for v in drift.values()):
            return None
        max_shape, max_density = max(max_shape, shape), max(max_density, density)
        for n, v in drift.items():
            max_drift[n] = max(max_drift[n], v)
        covered_a.update(first)
        covered_b.update(second)

    retained = before.keys() - covered_a
    if retained != after.keys() - covered_b:
        return None
    for i, tri in enumerate(retained):
        if checkpoint and i % 512 == 0:
            checkpoint("Verifying untouched native triangles and UV seams…")
        fa, ca = before[tri]
        fb, cb = after[tri]
        if mat_a[fa] != mat_b[fb]:
            return None
        for name in active:
            if not all(match(name, uv_a[name][1][fa][x], uv_b[name][1][fb][y]) for x, y in zip(ca, cb)):
                return None
    if any(added_uvs[name].keys() & reverse[name].keys() for name in active):
        return None
    # Only genuinely changed native triangles need to be clear. Identical
    # triangle IDs, positions and orientation retain all pre-existing contacts.
    for points, tris, other in ((a, before, after), (b, after, before)):
        edited = {i for i, t in enumerate(tris) if t not in other}
        if (
            edited
            and native_self_contact(points, tris, edited_triangles=edited, checkpoint=checkpoint)["status"]
            != "clear"
        ):
            return None
    method = "local_native_overlay"
    per_set = {
        n: {
            "status": "ok" if n in active else "skipped_empty",
            "method": method,
            "sample_count": 0,
            "triangle_count": len(after),
            "max_texels": max_drift.get(n),
            "dimensions": sizes.get(n),
            "p95_texels": None,
        }
        for n in names
    }
    return dict(
        verified_local_disks=len(patches),
        unchanged_native_triangles=len(retained),
        contact_preservation="unchanged_or_clear_edited_regions",
        local_max_surface_error=max_shape,
        local_max_density_ratio_error=max_density,
        material_review=dict(status="ok", method=method, seconds=round(monotonic() - start, 6)),
        uv_accuracy=dict(
            status="ok" if active else "no_uvs",
            method=method,
            sets=per_set,
            threshold_texels=0.25,
            continuous_maximum_certified=True,
        ),
    )


def verify_posed_patch_contact(source, result, checkpoint):
    """The same source vertex prefix names the two posed meshes."""
    import maya.api.OpenMaya as om
    from maya_retopology_quad_recovery import _oriented, native_self_contact

    groups = []
    for mesh in (source, result):
        _, indices = mesh.getTriangles()
        native = iter(indices)
        triangles = [tuple(tri) for tri in zip(native, native, native)]
        groups.append(
            (
                triangles,
                {_oriented(t) for t in triangles},
                [tuple(p)[:3] for p in mesh.getPoints(om.MSpace.kWorld)],
            )
        )
    for i, (tris, _, points) in enumerate(groups):
        changed = {j for j, t in enumerate(tris) if _oriented(t) not in groups[1 - i][1]}
        if (
            changed
            and native_self_contact(points, tris, edited_triangles=changed, checkpoint=checkpoint)["status"]
            != "clear"
        ):
            return False
    return True


def certified_native_cover(source, result, dimensions, quality, checkpoint):
    """Read texture bindings and convert verified per-coordinate rounding bounds to texels."""
    from maya_retopology_uv_validation import _result_issues

    names = set(source.getUVSetNames())
    if names != set(result.getUVSetNames()) or names != set(quality["recovery_local_uv"]):
        return None
    if names and (dimensions is None or dimensions.issues or _result_issues(result, dimensions, checkpoint)):
        return None
    contact = quality.get("recovery_local_contact")
    if contact not in ("exact_native_surface", "regional_roundoff_clear"):
        return None
    audit = {}
    max_density = 0.0
    for name, values in quality["recovery_local_uv"].items():
        width, height = dimensions.resolutions.get(name, (2048, 2048))
        u, v = values["max_uv_error"]
        error = hypot(u * width, v * height)
        gradients = values["max_relative_uv_gradient_error"]
        density_error = values["max_relative_texel_density_error"]
        if not isfinite(density_error) or density_error > 0.04:
            return None
        max_density = max(max_density, density_error)
        if not isfinite(error) or error > 0.25 or any(not isfinite(g) or g > 0.01 for g in gradients):
            return None
        if not values["native_triangles"] and any(name in mapped for mapped in dimensions.bindings.values()):
            return None
        audit[name] = dict(
            status="ok" if values["native_triangles"] else "skipped_empty",
            max_texels=error if values["native_triangles"] else None,
            dimensions=[width, height],
            triangle_count=values["native_triangles"],
            sample_count=0,
        )
    return dict(
        contact_preservation=contact,
        local_max_density_ratio_error=max_density,
        material_review=dict(status="ok", method="native_patch_cover"),
        uv_accuracy=dict(
            status="ok" if audit else "no_uvs",
            method="native_patch_cover",
            sets=audit,
            threshold_texels=0.25,
            continuous_maximum_certified=True,
        ),
    )
