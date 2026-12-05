"""Rebake a direct image albedo onto a new global retopology UV atlas."""

from copy import copy
from dataclasses import dataclass
from hashlib import sha256
from math import ceil, cos, isfinite, pi, sin, sqrt
from pathlib import Path
from tempfile import NamedTemporaryFile
from time import monotonic
import os


class GlobalBakeRejected(RuntimeError):
    """The requested bake could not safely represent the source paint."""


class _AtlasLayoutRejected(GlobalBakeRejected):
    """The UV layout cannot represent the entire surface at this resolution."""


class _LocalAtlasBudget(Exception):
    """Stop the local search while retaining any completed chart trials."""


class IndependentSourcePaintRejected(GlobalBakeRejected):
    """The staged PNG failed paint comparison against separate source rays."""

    def __init__(self, message, measurement):
        super().__init__(message)
        self.measurement = measurement


_SRGB_SPACES = frozenset({"sRGB", "sRGB - Texture", "Utility - sRGB - Texture",
                          "sRGB Encoded Rec.709", "sRGB Encoded Rec.709 (sRGB)"})
_LINEAR_SPACES = frozenset({"Raw", "Utility - Raw", "Linear sRGB", "Linear Rec.709 (sRGB)"})
_DEFAULT_PAINT_P95 = 1.
_DEFAULT_PAINT_PEAK = 2.
_LOCAL_PAINT_SECONDS = 18.
_LOCAL_PAINT_CHARTS = 24


@dataclass(frozen=True)
class BakedPaintReview:
    """Verified indexed paint and its temporary PNG, valid during the review sink."""

    staged_png: Path
    texture_sha256: str
    source_texture_sha256: str
    native_layout: object
    source_native_layout: object
    source_uv_set: str
    source_uv_digest: str
    source_shader_signature: tuple
    source_geometry_digest: str
    target_geometry_digest: str
    uvs: tuple
    uv_counts: tuple
    uv_ids: tuple
    tiles: tuple
    phases: tuple
    reference_reach: tuple
    padding: int
    resolution: int
    color_space: str
    verification: dict
    local_faces: tuple


def _paint_limits(p95, peak):
    try:
        p95, peak = float(p95), float(peak)
    except (TypeError, ValueError, OverflowError) as error:
        raise GlobalBakeRejected("Enter finite paint tolerances between 0 and 255.") from error
    if not isfinite(p95) or not isfinite(peak) or not 0 <= p95 <= 255 or not 0 <= peak <= 255:
        raise GlobalBakeRejected("Paint tolerances must be between zero and 255.")
    return p95, peak


def _file_identity(path):
    stat = path.lstat()
    return [stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns]


def _owned_node(cmds, node):
    paths = cmds.ls(node, long=True) or ()
    ids = cmds.ls(node, uuid=True) or ()
    if len(paths) != 1 or len(ids) != 1:
        raise GlobalBakeRejected("A newly created bake node does not have a unique Maya identity.")
    return {"path": paths[0], "uuid": ids[0]}


def rollback_bake(report):
    """Remove only identified bake nodes and the byte-identical owned PNG."""
    if not report:
        return
    try:
        if report.get("review_binding"):
            _rollback_review_binding(report)
    finally:
        _rollback_bake_artifacts(report)


def _rollback_bake_artifacts(report):
    try:
        records = report.get("created_nodes", ())
        if records:
            from maya import cmds

            owned = [row["path"] for row in records
                     if cmds.ls(row["path"], long=True) == [row["path"]]
                     and cmds.ls(row["path"], uuid=True) == [row["uuid"]]]
            if owned:
                cmds.delete(owned)
    finally:
        if all(key in report for key in ("texture", "texture_sha256", "texture_file_identity")):
            path = Path(report["texture"])
            try:
                identity = report["texture_file_identity"]
                if (not path.is_symlink() and _file_identity(path) == identity
                        and sha256(path.read_bytes()).hexdigest() == report["texture_sha256"]
                        and _file_identity(path) == identity):
                    path.unlink()
            except FileNotFoundError:
                pass


def _read_rgb(path):
    import numpy as np

    try:
        from PySide6.QtGui import QImage
    except ImportError:
        try:
            from PySide2.QtGui import QImage
        except ImportError:
            from PIL import Image

            with Image.open(path) as image:
                if image.mode not in {"RGB", "RGBA", "P", "L", "LA"}:
                    raise GlobalBakeRejected(f"Unsupported texture pixel format: {image.mode}.")
                return np.array(image.convert("RGB"))
    image = QImage(str(path))
    if image.isNull():
        raise GlobalBakeRejected(f"Could not decode the image {Path(path).name}.")
    if image.depth() > 32 or image.format() == getattr(QImage, "Format_Grayscale16", None):
        raise GlobalBakeRejected("The albedo image exceeds the supported 8-bit channel precision.")
    image = image.convertToFormat(QImage.Format_RGB888)
    bits = image.constBits()
    if hasattr(bits, "setsize"):
        bits.setsize(image.sizeInBytes())
    rows = np.frombuffer(bits, dtype=np.uint8).reshape(image.height(), image.bytesPerLine())
    return rows[:, :3 * image.width()].reshape(image.height(), image.width(), 3).copy()


def _write_png(path, pixels, srgb):
    try:
        from PySide6.QtGui import QColorSpace, QImage
    except ImportError:
        try:
            from PySide2.QtGui import QColorSpace, QImage
        except ImportError:
            from PIL import Image, ImageCms

            profile = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes() if srgb else None
            Image.fromarray(pixels).save(path, format="PNG", icc_profile=profile)
            return
    height, width, _ = pixels.shape
    image = QImage(pixels.data, width, height, pixels.strides[0], QImage.Format_RGB888)
    if srgb:
        image.setColorSpace(QColorSpace(QColorSpace.SRgb))
    if not image.save(str(path), "PNG"):
        raise GlobalBakeRejected("Could not write the baked PNG.")


def _decode(rgb, srgb):
    import numpy as np

    normalized = rgb.astype(np.float32) / 255.
    if not srgb:
        return normalized
    return np.where(normalized <= .04045, normalized / 12.92, ((normalized + .055) / 1.055) ** 2.4)


def _encode(linear, srgb):
    import numpy as np

    linear = np.clip(linear, 0., 1.)
    if srgb:
        linear = np.where(linear <= .0031308, 12.92 * linear, 1.055 * linear ** (1 / 2.4) - .055)
    return 255. * linear


def _filtered(image, uv, wrap):
    import numpy as np

    height, width, _ = image.shape
    x = uv[:, 0] * width - .5
    y = (1. - uv[:, 1]) * height - .5
    ix = np.floor(x).astype(np.int64)
    iy = np.floor(y).astype(np.int64)
    fx = (x - ix)[:, None]
    fy = (y - iy)[:, None]
    x0, x1 = ((ix % width, (ix + 1) % width) if wrap[0]
              else (np.clip(ix, 0, width - 1), np.clip(ix + 1, 0, width - 1)))
    y0, y1 = ((iy % height, (iy + 1) % height) if wrap[1]
              else (np.clip(iy, 0, height - 1), np.clip(iy + 1, 0, height - 1)))
    return ((image[y0, x0] * (1. - fx) + image[y0, x1] * fx) * (1. - fy)
            + (image[y1, x0] * (1. - fx) + image[y1, x1] * fx) * fy)


def _triangle_rows(uv, size):
    """Enumerate covered pixel centres and target-native barycentric coordinates."""
    import numpy as np

    screen = np.column_stack((uv[:, 0], 1. - uv[:, 1])) * size - .5
    minimum = np.maximum(0, np.ceil(screen.min(axis=0) - 1e-8).astype(int))
    maximum = np.minimum(size - 1, np.floor(screen.max(axis=0) + 1e-8).astype(int))
    origin, b, c = screen
    basis = np.stack((b - origin, c - origin), axis=1)
    if abs(np.linalg.det(basis)) <= 1e-10:
        raise _AtlasLayoutRejected("The new atlas contains a collapsed native UV triangle.")
    inverse = np.linalg.inv(basis)
    cols = np.arange(minimum[0], maximum[0] + 1)
    for start in range(minimum[1], maximum[1] + 1, 32):
        rows = np.arange(start, min(start + 32, maximum[1] + 1))
        u, v = np.meshgrid(cols, rows)
        xy = np.column_stack((u.ravel(), v.ravel()))
        bc = (xy - origin) @ inverse.T
        weights = np.column_stack((1. - bc.sum(axis=1), bc))
        covered = np.all(weights >= -1e-8, axis=1)
        yield xy[covered], weights[covered]


def _source_sample(points, face, hit, source_uvs, texture, wrap, max_distance, *, batch_hit=None):
    import numpy as np

    if batch_hit is None:
        found = tuple(hit(face, tuple(point)) for point in points)
        index, weights, distances = map(np.asarray, zip(*found))
    else:
        index, weights, distances = map(np.asarray, batch_hit(face, points))
    if (index.shape != (len(points),) or index.dtype.kind not in "iu"
            or np.any(index < 0) or np.any(index >= len(source_uvs))
            or weights.shape != (len(points), 3) or not np.isfinite(weights).all()
            or np.any(weights < -1e-6) or not np.allclose(weights.sum(axis=1), 1., atol=1e-6)
            or distances.shape != (len(points),) or not np.isfinite(distances).all()
            or np.any(distances < 0.)):
        raise GlobalBakeRejected("Indexed source correspondence did not supply valid paint samples.")
    worst = float(distances.max())
    if max_distance is not None and worst > max_distance:
        raise GlobalBakeRejected(f"Paint sampling exceeded the source correspondence distance ({worst:g}).")
    uv = np.einsum("ij,ijk->ik", weights, source_uvs[index])
    return _filtered(texture, uv, wrap), worst


def _pad(pixels, coverage, steps):
    """Extend nearest available island texels into unused atlas space."""
    grown = coverage.copy()
    for _ in range(steps):
        previous = grown.copy()
        for dst, src in (
            ((slice(1, None), slice(None)), (slice(None, -1), slice(None))),
            ((slice(None, -1), slice(None)), (slice(1, None), slice(None))),
            ((slice(None), slice(1, None)), (slice(None), slice(None, -1))),
            ((slice(None), slice(None, -1)), (slice(None), slice(1, None))),
        ):
            available = previous[src] & ~grown[dst]
            pixels[dst][available] = pixels[src][available]
            grown[dst][available] = True
    return int(grown.sum() - coverage.sum())


def _verify_saved(path, checks, *, target_points, target_faces, source_uvs, source_hit,
                  texture, wrap, srgb, max_distance, size, checkpoint, source_ray_readback):
    import numpy as np

    actual = _read_rgb(path)
    if actual.shape != (size, size, 3):
        raise GlobalBakeRejected("The saved texture has the wrong image dimensions.")
    errors = []
    at_surface_errors = []
    decoded = _decode(actual, srgb)
    for index, target_uv, xy, weights in checks:
        if index % 128 == 0 and checkpoint:
            checkpoint("Checking saved texels against the raster correspondence…")
        points = target_points[index]
        face = target_faces[index]
        if len(xy):
            truth, _ = _source_sample(weights @ points, face, source_hit, source_uvs,
                                      texture, wrap, max_distance)
            observed = actual[xy[:, 1], xy[:, 0]]
            errors.extend(np.max(np.abs(_encode(truth, srgb) - observed), axis=1))
        # Also compare source and atlas at off-centre points which were never
        # used for raster generation. Seam filtering can incur genuine error.
        probe_weights = np.array([[.173, .283, .544], [.547, .181, .272]])
        source, _ = _source_sample(probe_weights @ points, face, source_hit, source_uvs,
                                   texture, wrap, max_distance)
        mapped = _filtered(decoded, probe_weights @ target_uv, (False, False))
        at_surface_errors.extend(np.max(np.abs(_encode(source, srgb) - _encode(mapped, srgb)), axis=1))
    if not errors or max(errors) > 1.05:
        raise GlobalBakeRejected("Saved texels failed colour readback against the raster correspondence.")
    report = {
        "verified_texel_samples": len(errors),
        "max_texel_channel_error_8bit": float(max(errors)),
        "surface_samples": len(at_surface_errors),
        "p95_surface_channel_error_8bit": float(np.percentile(at_surface_errors, 95)),
        "max_surface_channel_error_8bit": float(max(at_surface_errors)),
    }
    if source_ray_readback is not None:
        try:
            report["independent_source_paint"] = source_ray_readback.verify(
                decoded, texture, source_uvs, wrap, srgb, checkpoint)
        except IndependentSourcePaintRejected as error:
            error.measurement["saved_surface_verification"] = report.copy()
            witness = error.measurement["worst_probe"]
            if witness is not None:
                triangle = witness["target_triangle"]
                probe = np.asarray(_IndependentSourcePaint.PROBE_WEIGHTS[witness["probe"]])
                point = probe @ target_points[triangle]
                try:
                    mapped, _ = _source_sample(point[None], target_faces[triangle], source_hit,
                                                source_uvs, texture, wrap, max_distance)
                except GlobalBakeRejected as mapping_error:
                    witness["continuous_bake_mapping_error"] = str(mapping_error)
                else:
                    mapped = _encode(mapped, srgb)[0]
                    witness["continuous_bake_mapping_rgb_8bit"] = mapped.tolist()
                    witness["source_to_mapping_peak_8bit"] = float(np.abs(witness["source_rgb_8bit"] - mapped).max())
                    witness["mapping_to_saved_peak_8bit"] = float(np.abs(witness["saved_rgb_8bit"] - mapped).max())
            raise
    return report


def _local_chart_uv(uv, before, side, phase, margin, resolution):
    import numpy as np

    x, y, old_side = before
    origin = np.asarray((x, y)) + margin / 2.
    return (uv * resolution - origin) * ((side - margin) / (old_side - margin)) + margin / 2. + phase


def _virtual_chart_errors(chart_uv, probes, points, triangle_ids, sample, srgb):
    import numpy as np

    positions, expected = [], []
    for uv, (weights, reference) in zip(chart_uv, probes, strict=True):
        positions.extend(weights @ uv)
        expected.extend(reference)
    if not positions:
        return np.empty(0)
    screen = np.asarray(positions) - .5
    origin = np.floor(screen)
    fractions = screen - origin
    taps = (origin[:, None] + ((0, 0), (1, 0), (0, 1), (1, 1))).reshape(-1, 2) + .5
    barycentric = []
    for uv in chart_uv:
        coordinates = (taps - uv[0]) @ np.linalg.inv(uv[1:] - uv[0])
        barycentric.append(np.column_stack((1. - coordinates.sum(axis=1), coordinates)))
    candidates = np.argmax(np.asarray(barycentric).min(axis=2), axis=0)
    texels = np.zeros((len(taps), 3), dtype=np.uint8)
    for index, triangle in enumerate(triangle_ids):
        mask = candidates == index
        if not mask.any():
            continue
        weights = np.maximum(0., barycentric[index][mask])
        weights /= weights.sum(axis=1, keepdims=True)
        values, _ = sample(triangle, weights @ points[triangle])
        texels[mask] = np.rint(_encode(values, srgb)).astype(np.uint8)
    decoded = _decode(texels.reshape(-1, 4, 3), srgb)
    x, y = fractions.T[:, :, None]
    simulated = (decoded[:, 0] * (1. - x) + decoded[:, 1] * x) * (1. - y) + (
        decoded[:, 2] * (1. - x) + decoded[:, 3] * x) * y
    return np.abs(_encode(simulated, srgb) - expected).max(axis=1)


def _find_chart_slot(blocked, side, stride=8):
    import numpy as np

    cells = ceil(side / stride)
    if cells > min(blocked.shape):
        return None
    integral = np.pad(blocked.cumsum(axis=0, dtype=np.int32).cumsum(axis=1), ((1, 0), (1, 0)))
    occupied = (integral[cells:, cells:] - integral[:-cells, cells:]
                - integral[cells:, :-cells] + integral[:-cells, :-cells])
    empty = np.flatnonzero(occupied == 0)
    if not len(empty):
        return None
    row, column = np.unravel_index(empty[0], occupied.shape)
    return int(column) * stride, int(row) * stride, side


def _block_chart(blocked, tile, stride=8):
    x, y, side = tile
    blocked[y // stride:ceil((y + side) / stride), x // stride:ceil((x + side) / stride)] = True


def _chart_stencil(probes, side, radii):
    import numpy as np

    shifts = np.asarray(((1., -1., 0.), (-1., 1., 0.), (1., 0., -1.),
                         (-1., 0., 1.), (0., 1., -1.), (0., -1., 1.)))
    return np.concatenate([(probes[:, None] + radius / side * shifts).reshape(-1, 3) for radius in radii])


def _choose_chart_trial(triangles, uv, tile, slots, margin, size, readback, texture, source_uvs, wrap,
                        sample, srgb, checkpoint, deadline):
    import numpy as np

    probes = np.asarray(readback.PROBE_WEIGHTS)
    train = _chart_stencil(probes, tile[2] - margin, (.17, .41, .82))
    heldout = _chart_stencil(probes, tile[2] - margin, (.26, .56, 1.13))
    train, heldout = train[(train > 0.).all(axis=1)], heldout[(heldout > 0.).all(axis=1)]
    training = [readback.local_reference(index, train, texture, source_uvs, wrap, srgb) for index in triangles]
    validation = [readback.local_reference(index, heldout, texture, source_uvs, wrap, srgb) for index in triangles]
    if sum(len(weights) for weights, _ in training) < 8 or sum(len(w) for w, _ in validation) < 8:
        return None

    def errors(candidate, references):
        slot, phase = candidate
        xy = _local_chart_uv(uv, tile, slot[2], phase, margin, size)
        return _virtual_chart_errors(xy, references, readback.target, triangles, sample, srgb)

    baseline = (tile, (0., 0.))
    before = errors(baseline, training)
    before_validation = errors(baseline, validation)
    best = (float(before.max()), float(np.percentile(before, 90)))
    ranked = []
    for slot in slots:
        for phase in ((0., 0.), (-.33, 0.), (.33, 0.), (0., -.33), (0., .33),
                      (-.33, -.33), (-.33, .33), (.33, -.33), (.33, .33)):
            if monotonic() >= deadline:
                return None
            if (slot, phase) == baseline:
                continue
            candidate = (slot, phase)
            trial = errors(candidate, training)
            score = (float(trial.max()), float(np.percentile(trial, 90)))
            if score < best:
                ranked.append((score, candidate))
    for _, (slot, phase) in sorted(ranked):
        if monotonic() >= deadline:
            return None
        if checkpoint:
            checkpoint("Validating a measured local paint chart…")
        after = errors((slot, phase), validation)
        if (float(after.max()) <= float(before_validation.max())
                and float(np.percentile(after, 90)) <= float(np.percentile(before_validation, 90))):
            return slot, phase, float(before_validation.max()), float(after.max())
    return None


def _reraster_chart(pixels, target_uvs, checks, triangles, tile, sample, points, srgb, padding, size,
                    checkpoint, deadline):
    import numpy as np

    x, y, side = tile
    row = size - y - side
    local = np.zeros((side, side, 3), dtype=np.uint8)
    covered = np.zeros((side, side), dtype=np.bool_)
    interior = covered.copy()
    local_checks, coverage = {}, {}
    max_distance = 0.
    for index in triangles:
        count, probes = 0, []
        uv = target_uvs[index]
        for xy, weights in _triangle_rows(uv, size):
            if monotonic() >= deadline:
                raise _LocalAtlasBudget
            if checkpoint:
                checkpoint("Rerasterizing measured local paint charts…")
            xs, ys = xy.T - np.asarray(((x,), (row,)))
            if not len(xy):
                continue
            if min(xs.min(), ys.min()) < 0 or max(xs.max(), ys.max()) >= side:
                raise _AtlasLayoutRejected("A localized UV chart reached outside its tile.")
            count += len(xy)
            inside = np.min(weights, axis=1) > 1e-7
            if np.any(interior[ys, xs] & inside):
                raise _AtlasLayoutRejected("A localized UV chart overlaps its native triangles.")
            use = ~covered[ys, xs] | (inside & ~interior[ys, xs])
            xy, weights, xs, ys, inside = xy[use], weights[use], xs[use], ys[use], inside[use]
            if not len(xy):
                continue
            values, distance = sample(index, weights @ points[index])
            max_distance = max(max_distance, distance)
            local[ys, xs] = np.rint(_encode(values, srgb)).astype(np.uint8)
            covered[ys, xs] = True
            interior[ys, xs] = inside
            central = np.flatnonzero(inside)
            for probe in sorted({len(central) // 3, 2 * len(central) // 3}) if len(central) else ():
                sample_id = central[probe]
                probes.append((xy[sample_id], weights[sample_id]))
        if not count:
            raise _AtlasLayoutRejected("A localized chart lost native triangle coverage.")
        local_checks[index] = (index, uv, np.asarray([p for p, _ in probes]), np.asarray([w for _, w in probes]))
        coverage[index] = count
    padded = _pad(local, covered, padding)
    pixels[row:row + side, x:x + side] = local
    for index, row in local_checks.items():
        checks[index] = row
    return coverage, int(covered.sum()), padded, max_distance


def _repair_paint_charts(pixels, occupied, uv, tiles, initial, readback, texture, source_uvs, wrap, sample,
                         srgb, padding, size, checks, checkpoint):
    import numpy as np

    started = monotonic()
    deadline = started + _LOCAL_PAINT_SECONDS
    blocked = np.zeros((size // 8, size // 8), dtype=np.bool_)
    for tile in tiles:
        _block_chart(blocked, tile)
    owners = readback.mapping.target.layout.owners
    triangles_by_face = [[] for _ in tiles]
    for index, face in enumerate(owners):
        triangles_by_face[face].append(index)
    points, trial_images, trial_checks = readback.target, pixels.copy(), list(checks)
    target_uvs, updated = uv.copy(), list(tiles)
    phases = [(0., 0.)] * len(tiles)
    rows, changed = initial.get("paint_error_faces", ()), []
    margin = 2 * (padding + 1)
    updated_counts = {}
    occupied_delta, padded_delta, distance = 0, 0, 0.
    for row in rows[:_LOCAL_PAINT_CHARTS]:
        if monotonic() >= deadline:
            break
        if checkpoint:
            checkpoint("Checking localized paint chart density and texel alignment…")
        face = row["target_face"]
        triangles = triangles_by_face[face]
        if len(triangles) != 2:
            continue
        tile = tiles[face]
        old = tile[2]
        slots = [tile]
        for side in sorted({min(256, round(old * 1.5)), min(256, round(old * 2.))}):
            if side > old:
                slot = _find_chart_slot(blocked, side)
                if slot:
                    slots.append(slot)
        proposal = _choose_chart_trial(triangles, uv[triangles], tile, slots, margin, size, readback, texture,
                                       source_uvs, wrap, sample, srgb, checkpoint, deadline)
        if proposal is None:
            continue
        replacement, phase, before, after = proposal
        x, y, span = replacement
        radius = (span - margin) / 2.
        center = (x + span / 2. + phase[0], y + span / 2. + phase[1])
        corners = (np.asarray(((-radius, -radius), (radius, -radius), (radius, radius), (-radius, radius)))
                   + center) / size
        slots = [readback.mapping.target.layout.corners[index] for index in triangles]
        # Maya's stored UV arrays are single precision. Verify the same coordinates it will use.
        target_uvs[triangles] = corners[np.asarray(slots)].astype(np.float32)
        try:
            counts, covered, padded, max_distance = _reraster_chart(
                trial_images, target_uvs, trial_checks, triangles, replacement, sample, points,
                srgb, padding, size, checkpoint, deadline)
        except _LocalAtlasBudget:
            target_uvs[triangles] = uv[triangles]
            break
        ox, oy, span = tile
        old_mask = occupied[size - oy - span:size - oy, ox:ox + span]
        occupied_delta += covered - int(old_mask.sum())
        padded_delta += padded - _pad(np.zeros((span, span, 3), dtype=np.uint8), old_mask, padding)
        updated_counts.update(counts)
        distance = max(distance, max_distance)
        _block_chart(blocked, replacement)
        updated[face], phases[face] = replacement, phase
        changed.append({"target_face": face, "old_tile": tile, "new_tile": replacement, "phase_px": phase,
                        "heldout_peak_before_8bit": before, "heldout_peak_after_8bit": after})
    if not changed:
        return None
    return (trial_images, target_uvs, trial_checks, tuple(updated), tuple(phases),
            (updated_counts, occupied_delta, padded_delta, distance),
            {"charts": changed, "unchanged_chart_count": len(tiles) - len(changed),
             "search_seconds": monotonic() - started, "search_budget_seconds": _LOCAL_PAINT_SECONDS,
             "face_budget": _LOCAL_PAINT_CHARTS})


def _surface_paint_passes(verification, readback):
    return (verification.get("p95_surface_channel_error_8bit", float("inf")) <= readback.p95_limit
            and verification.get("max_surface_channel_error_8bit", float("inf")) <= readback.peak_limit)


def _localized_paint_rank(measurement, readback):
    return (not _surface_paint_passes(measurement.get("saved_surface_verification", {}), readback),
            measurement.get("p95_max_channel_error_8bit", float("inf")) > readback.p95_limit,
            _paint_error_ratio(measurement), measurement.get("probes_above_maximum", float("inf")))


def _local_paint_review_faces(measurement, readback):
    rows = measurement.get("paint_error_faces", ())
    unique = int(measurement.get("probe_counts", {}).get("unique", 0))
    count = int(measurement.get("probes_above_maximum", 0))
    if (not unique or not 0 < count <= max(1, min(48, int(.01 * unique)))
            or not 0 < len(rows) <= _LOCAL_PAINT_CHARTS
            or measurement.get("p95_max_channel_error_8bit", float("inf")) > readback.p95_limit
            or measurement.get("max_channel_error_8bit", float("inf")) > 4. * readback.peak_limit
            or not _surface_paint_passes(measurement.get("saved_surface_verification", {}), readback)):
        return ()
    return tuple(row["target_face"] for row in rows)


def bake_albedo(output_path, *, source_path, target_points, target_uvs, target_faces,
                source_uvs, source_hit, color_space="sRGB", resolution=2048, padding=4,
                wrap=(True, True), max_distance=None, batch_hit=None, checkpoint=None,
                source_ray_readback=None, isolated_tiles=None, verified_atlas=None, review_atlas=None):
    """Rasterize a complete atlas, project each texel into its indexed source sheet,
    independently read back the encoded image, then publish without overwriting.
    """
    import numpy as np

    destination = Path(output_path).absolute()
    output_path = destination.parent.resolve() / destination.name
    source_path = Path(source_path).absolute()
    if (output_path.suffix.lower() != ".png" or output_path.exists() or output_path.is_symlink()
            or not output_path.parent.is_dir()):
        raise GlobalBakeRejected("Choose a new PNG in an existing destination folder for the rebake.")
    if (not isinstance(resolution, int) or not 16 <= resolution <= 4096
            or not isinstance(padding, int) or not 0 <= padding <= 16):
        raise GlobalBakeRejected("The atlas needs a supported resolution and padding.")
    if color_space not in _SRGB_SPACES | _LINEAR_SPACES:
        raise GlobalBakeRejected(f"The source image colour space is unsupported: {color_space}.")
    srgb = color_space in _SRGB_SPACES
    target_points, target_uvs, source_uvs = (
        np.asarray(values, dtype=np.float64) for values in (target_points, target_uvs, source_uvs))
    count = len(target_faces)
    if (not count or target_points.shape != (count, 3, 3) or target_uvs.shape != (count, 3, 2)
            or source_uvs.ndim != 3 or source_uvs.shape[1:] != (3, 2) or not len(source_uvs)
            or not all(np.isfinite(values).all() for values in (target_points, target_uvs, source_uvs))
            or np.any(target_uvs < -1e-7) or np.any(target_uvs > 1. + 1e-7)):
        raise GlobalBakeRejected("Complete, finite native UV triangles inside the new atlas are required.")
    source_digest = sha256(source_path.read_bytes()).hexdigest() if review_atlas else None
    source_rgb = _read_rgb(source_path)
    texture = _decode(source_rgb, srgb)
    pixels = np.zeros((resolution, resolution, 3), dtype=np.uint8)
    occupied = np.zeros((resolution, resolution), dtype=np.bool_)
    interior = occupied.copy()
    coverage = []
    worst_distance = 0.
    checks = []
    for index, (points, uv, face) in enumerate(zip(target_points, target_uvs, target_faces, strict=True)):
        if index % 32 == 0 and checkpoint:
            if hasattr(checkpoint, "counted"):
                checkpoint.counted("Baking source albedo to the new UV atlas…", index, len(target_faces))
            else:
                checkpoint("Baking source albedo to the new UV atlas…")
        count = 0
        probes = []
        for xy, weights in _triangle_rows(uv, resolution):
            if not len(xy):
                continue
            x, y = xy.T
            inside = np.min(weights, axis=1) > 1e-7
            if np.any(interior[y, x] & inside):
                raise _AtlasLayoutRejected("The new UV atlas overlaps at covered interior texels.")
            available = ~occupied[y, x] | (inside & ~interior[y, x])
            count += len(xy)
            xy, weights, inside = xy[available], weights[available], inside[available]
            if not len(xy):
                continue
            values, distance = _source_sample(weights @ points, face, source_hit, source_uvs,
                                              texture, wrap, max_distance, batch_hit=batch_hit)
            worst_distance = max(worst_distance, distance)
            x, y = xy.T
            pixels[y, x] = np.rint(_encode(values, srgb)).astype(np.uint8)
            occupied[y, x] = True
            interior[y, x] = inside
            central = np.flatnonzero(inside)
            for probe in sorted({len(central) // 3, 2 * len(central) // 3}) if len(central) else ():
                sample = central[probe]
                probes.append((xy[sample], weights[sample]))
        coverage.append(count)
        checks.append((index, uv, np.array([point for point, _ in probes]),
                       np.array([bary for _, bary in probes])))
    if not all(coverage):
        raise _AtlasLayoutRejected(
            f"{sum(count == 0 for count in coverage)} target UV triangles have no texel centres at {resolution}px.")
    padded = _pad(pixels, occupied, padding)
    covered_texels = int(occupied.sum())
    with NamedTemporaryFile(prefix=".aminate-paint-", suffix=".png", dir=output_path.parent,
                            delete=False) as staging:
        temporary = Path(staging.name)
    trial_path = None
    try:
        _write_png(temporary, pixels, srgb)

        def verify(path, readback, rows):
            return _verify_saved(path, rows, target_points=target_points, target_faces=target_faces,
                                 source_uvs=source_uvs, source_hit=source_hit, texture=texture, wrap=wrap,
                                 srgb=srgb, max_distance=max_distance, size=resolution, checkpoint=checkpoint,
                                 source_ray_readback=readback)

        selected_path, selected_tiles, selected_phases = temporary, isolated_tiles, None
        try:
            verification = verify(temporary, source_ray_readback, checks)
        except IndependentSourcePaintRejected as initial:
            if isolated_tiles is None or not initial.measurement.get("paint_error_faces"):
                raise
            selected_error = initial
            selected_phases = ((0., 0.),) * len(isolated_tiles)

            def sample(triangle, positions):
                return _source_sample(positions, target_faces[triangle], source_hit, source_uvs,
                                      texture, wrap, max_distance, batch_hit=batch_hit)

            try:
                trial = _repair_paint_charts(pixels, occupied, target_uvs, isolated_tiles, initial.measurement,
                                             source_ray_readback, texture, source_uvs, wrap, sample, srgb,
                                             padding, resolution, checks, checkpoint)
            except GlobalBakeRejected as error:
                trial = None
                initial.measurement["localized_chart_retry"] = {"status": "raster_rejected", "reason": str(error)}
            if trial is not None:
                trial_images, trial_uvs, trial_checks, trial_tiles, trial_phases, raster_stats, local_report = trial
                trial_readback = copy(source_ray_readback)
                trial_readback.uv = trial_uvs
                trial_readback.reference_reach = True
                with NamedTemporaryFile(prefix=".aminate-paint-", suffix=".png", dir=output_path.parent,
                                        delete=False) as staging:
                    trial_path = Path(staging.name)
                _write_png(trial_path, trial_images, srgb)
                readback_started = monotonic()
                use_trial = False
                try:
                    trial_verification = verify(trial_path, trial_readback, trial_checks)
                    independent = trial_verification["independent_source_paint"]
                    if not _surface_paint_passes(trial_verification, trial_readback):
                        local_report.update(status="surface_tolerance_rejected", trial_surface=trial_verification)
                    elif independent["probe_counts"] == initial.measurement["probe_counts"]:
                        use_trial = True
                        selected_error = None
                        verification = trial_verification
                except IndependentSourcePaintRejected as revised:
                    refreshed = revised.measurement
                    stable_coverage = refreshed["probe_counts"] == initial.measurement["probe_counts"]
                    if (stable_coverage and _localized_paint_rank(refreshed, trial_readback)
                            < _localized_paint_rank(initial.measurement, source_ray_readback)):
                        use_trial, selected_error = True, revised
                    local_report["other_independent_measurement"] = (
                        initial.measurement.copy() if use_trial else refreshed.copy())
                except GlobalBakeRejected as error:
                    local_report.update(status="readback_rejected", reason=str(error))
                local_report["full_readback_seconds"] = monotonic() - readback_started
                if use_trial:
                    selected_path, selected_tiles, selected_phases = trial_path, trial_tiles, trial_phases
                    counts, covered_delta, pad_delta, local_distance = raster_stats
                    covered_texels += covered_delta
                    padded += pad_delta
                    worst_distance = max(worst_distance, local_distance)
                    for index, count in counts.items():
                        coverage[index] = count
                local_report.setdefault("status", "verified" if selected_error is None else
                                        "improved_rejected" if use_trial else "initial_retained")
                if selected_error is not None:
                    selected_error.measurement["localized_chart_retry"] = local_report
                else:
                    verification["localized_chart_retry"] = local_report
            if selected_error is not None:
                near_faces = _local_paint_review_faces(selected_error.measurement, source_ray_readback)
                if review_atlas and near_faces and sha256(source_path.read_bytes()).hexdigest() == source_digest:
                    review_atlas(selected_path, source_digest, selected_tiles, selected_phases,
                                 tuple(float(value) for value in source_ray_readback.reach),
                                 selected_error.measurement, near_faces)
                raise selected_error from None
            if verified_atlas is None:
                raise GlobalBakeRejected("The accepted local atlas requires a receiver for its verified UV layout.")
            verified_atlas(selected_tiles, selected_phases, trial_uvs)
        digest = sha256(selected_path.read_bytes()).hexdigest()
        file_identity = _file_identity(selected_path)
        try:
            # A same-volume hard link publishes the complete bytes atomically
            # and fails if a different writer already owns the requested path.
            os.link(selected_path, output_path)
        except OSError as error:
            raise GlobalBakeRejected(f"Could not publish a new baked PNG without overwriting: {error}.") from error
    finally:
        temporary.unlink(missing_ok=True)
        if trial_path is not None:
            trial_path.unlink(missing_ok=True)
    return {
        "status": "verified_sampled_albedo",
        "texture": str(output_path),
        "texture_sha256": digest,
        "texture_file_identity": file_identity,
        "color_space": color_space,
        "resolution": [resolution, resolution],
        "source_resolution": list(source_rgb.shape[:2][::-1]),
        "target_native_triangles": len(coverage),
        "min_covered_texels_per_triangle": min(coverage),
        "covered_texels": covered_texels,
        "padding_texels": padded,
        "max_projection_distance": worst_distance,
        **verification,
    }


_SHADER_COLOR = {
    "lambert": {"color"}, "blinn": {"color"}, "phong": {"color"}, "phongE": {"color"},
    "standardSurface": {"baseColor"}, "aiStandardSurface": {"base_color", "baseColor"},
    "surfaceShader": {"outColor"},
}


def _shader_albedo_input(cmds, shader):
    names = _SHADER_COLOR.get(cmds.nodeType(shader), ()) if shader else ()
    if not names:
        raise GlobalBakeRejected("The source surface shader does not have a supported albedo input.")
    links = cmds.listConnections(shader, source=True, destination=False, plugs=True, connections=True) or ()
    if len(links) != 2:
        raise GlobalBakeRejected("The source shader must have exactly one driven input for an albedo-only rebake.")
    target, source = links
    attribute = target.split(".", 1)[1]
    if attribute not in names:
        raise GlobalBakeRejected("The source shader must be driven through its albedo input.")
    return attribute, source


def _maya_source_albedo(mesh, checkpoint):
    from maya import cmds
    from maya_retopology_materials import face_materials
    from maya_retopology_uv_validation import (
        _active_textures, _bundled_image, _mapping_values, _PLACEMENT_VALUES, _resolve_image, _UnknownTextureScale,
    )

    groups = set(face_materials(mesh, checkpoint=checkpoint))
    if len(groups) != 1 or None in groups:
        raise GlobalBakeRejected("Albedo rebake requires one assigned source shader across the chosen mesh.")
    group, = groups
    if any(cmds.connectionInfo(f"{group}.{plug}", isDestination=True)
           for plug in ("displacementShader", "volumeShader")):
        raise GlobalBakeRejected("Source displacement and volume graphs are unsupported for an albedo rebake.")
    source = cmds.connectionInfo(f"{group}.surfaceShader", sourceFromDestination=True)
    shader, _, shader_output = source.partition(".")
    attribute, color = _shader_albedo_input(cmds, shader)
    passthrough = None
    inner_shader, _, inner_output = color.partition(".")
    if inner_shader and cmds.nodeType(inner_shader) in _SHADER_COLOR:
        if shader_output not in {"outColor", "out", "oc"} or inner_output not in {"outColor", "out", "oc"}:
            raise GlobalBakeRejected("The source shader chain has an unsupported colour output.")
        passthrough = shader, attribute, shader_output
        shader, shader_output = inner_shader, inner_output
        attribute, color = _shader_albedo_input(cmds, shader)
    file_node, _, output = color.partition(".")
    if output not in {"outColor", "oc"} or cmds.nodeType(file_node) != "file":
        raise GlobalBakeRejected("Connect a single Maya image file directly to the source albedo input to rebake it.")
    if any(cmds.getAttr(f"{file_node}.{plug}") for plug in ("uvTilingMode", "useFrameExtension", "disableFileLoad")):
        raise GlobalBakeRejected("Tiled, animated, or disabled image inputs are unsupported for this rebake.")
    try:
        mapping = _mapping_values(file_node)
    except _UnknownTextureScale as error:
        raise GlobalBakeRejected(f"The source texture placement is unsupported: {error}.") from error
    if any(mapping[plug] != value for plug, value in _PLACEMENT_VALUES.items()
           if plug not in {"wrapU", "wrapV"}):
        raise GlobalBakeRejected("This rebake requires an untransformed 2D image placement.")
    for plug, expected in (("colorGain", (1., 1., 1.)), ("colorOffset", (0., 0., 0.)), ("invert", False)):
        value = cmds.getAttr(f"{file_node}.{plug}")
        addresses = [f"{file_node}.{plug}"]
        if isinstance(expected, tuple):
            value = tuple(value[0])
            addresses.extend(f"{file_node}.{plug}{axis}" for axis in "RGB")
        if value != expected or any(cmds.connectionInfo(address, isDestination=True) for address in addresses):
            raise GlobalBakeRejected("Animated or adjusted file-node colour requires a different baking engine.")
    bindings, _, _ = _active_textures(mesh)
    uv_sets = bindings.get(file_node, ())
    if len(uv_sets) != 1:
        raise GlobalBakeRejected("The source albedo must use exactly one known source UV set.")
    authored_path = cmds.getAttr(f"{file_node}.fileTextureName")
    source_path = _resolve_image(authored_path)
    if not source_path and authored_path:
        scene = cmds.file(query=True, sceneName=True)
        project = next((folder for folder in Path(scene).resolve().parents
                        if (folder / "workspace.mel").is_file()), None) if scene else None
        if project:
            source_path = _bundled_image(project, authored_path)
    if not source_path:
        raise GlobalBakeRejected("The source albedo file cannot be resolved from the current Maya project.")
    return (shader, attribute, shader_output, source_path, next(iter(uv_sets)),
            cmds.getAttr(f"{file_node}.colorSpace"), (mapping["wrapU"], mapping["wrapV"]), passthrough)


def _native_uv_triangles(mesh, layout, uv_set):
    coordinates = tuple(zip(*mesh.getUVs(uv_set)))
    counts, ids = mesh.getAssignedUVs(uv_set)
    try:
        rows = layout.corner_rows(counts, ids)
    except ValueError as error:
        raise GlobalBakeRejected(f"UV set {uv_set} contains unmapped native polygon corners.") from error
    if any(index < 0 or index >= len(coordinates) for row in rows for index in row):
        raise GlobalBakeRejected(f"UV set {uv_set} contains invalid texture coordinate IDs.")
    return tuple(tuple(coordinates[index] for index in row) for row in rows)


def _pack_square_tiles(sizes, resolution):
    tiles = [None] * len(sizes)
    shelves = []
    occupied_height = 0
    for index in sorted(range(len(sizes)), key=lambda index: (-sizes[index], index)):
        size = sizes[index]
        for shelf, (end, y) in enumerate(shelves):
            if end + size <= resolution:
                tiles[index] = (end, y, size)
                shelves[shelf] = (end + size, y)
                break
        else:
            if occupied_height + size > resolution:
                return None
            tiles[index] = (0, occupied_height, size)
            shelves.append((size, occupied_height))
            occupied_height += size
    return tiles


def _detail_tiles(scores, resolution, padding):
    """Give the highest sampled colour changes more texel area within the atlas."""
    count = len(scores)
    baseline = resolution // ceil(sqrt(count))
    margin = 2 * (padding + 1)
    core = baseline - margin
    if core < 8:
        return None
    # Reserve extra area for at most one chart in twenty. Flat charts do not
    # warrant extra texels, even if they happen to rank in the upper group.
    hot = sorted(range(count), key=lambda index: (-scores[index], index))[:ceil(count / 20)]
    hot = [index for index in hot if scores[index] > 8.]
    if not hot:
        return None
    largest = min(resolution, round(1.75 * core) + margin)
    hot_ids = set(hot)
    for small in range(baseline, margin + max(5, ceil(core * .88)) - 1, -1):
        tiles = _pack_square_tiles([largest if index in hot_ids else small for index in range(count)], resolution)
        if tiles is not None:
            return tiles
    return None


def _paint_retry_tiles(scores, resolution, padding, p95_limit, peak_limit, *, previous_sizes=None):
    """Reserve texels for measured filter errors while keeping every chart padded."""
    count = len(scores)
    margin = 2 * (padding + 1)
    baseline = resolution // ceil(sqrt(count)) - margin
    if baseline < 5:
        return None
    cores = ([size - margin for size in previous_sizes] if previous_sizes is not None
             else [baseline] * count)
    demand = []
    for error in scores:
        if error > peak_limit:
            # A fixed floor for peak failures allocates space to both sides of a sharp transition.
            scale = min(6., max(2.5, (error / max(peak_limit, 1.)) ** .75))
        elif error > p95_limit:
            scale = 1.5
        else:
            scale = 1.
        demand.append(scale - 1.)
    # Preserve previous core spans first. An integer translation keeps the sample
    # phase of every untouched isolated chart, including the original dark fringe.
    for keep, extra_steps in ((1., (1., .65, .35, .20)), (.85, (1., .65, .35, .20))):
        for extra in extra_steps:
            sizes = [min(resolution, margin + max(5, round(core * (keep + extra * grow))))
                     for core, grow in zip(cores, demand, strict=True)]
            if not any(size > core + margin for size, core in zip(sizes, cores, strict=True)):
                continue
            tiles = _pack_square_tiles(sizes, resolution)
            if tiles is not None:
                return tiles
    return None


def _polygon_atlas(polygons, resolution, padding, tiles=None, phases=None):
    """Pack convex, mutually separated polygon charts for a paint-only UV set."""
    columns = ceil(sqrt(len(polygons)))
    size = resolution // columns
    margin = padding + 1
    if size - 2 * margin < 5:
        raise GlobalBakeRejected("The atlas resolution cannot give every polygon a padded paint chart.")
    u, v, ids = [], [], []
    for index, polygon in enumerate(polygons):
        row, column = divmod(index, columns)
        start_x, start_y, span = (column * size, row * size, size) if tiles is None else tiles[index]
        x, y = start_x + .5 * span, start_y + .5 * span
        if phases is not None:
            dx, dy = phases[index]
            x, y = x + dx, y + dy
        count = len(polygon)
        radius = (span - 2 * margin) * .5
        if count == 3:
            positions = ((-radius, -radius), (radius, -radius), (radius, radius))
        elif count == 4:
            positions = ((-radius, -radius), (radius, -radius), (radius, radius), (-radius, radius))
        else:
            positions = tuple((radius * cos(2 * pi * corner / count), radius * sin(2 * pi * corner / count))
                              for corner in range(count))
        for du, dv in positions:
            ids.append(len(u))
            u.append((x + du) / resolution)
            v.append((y + dv) / resolution)
    return u, v, ids


def _texel_world_spans(target, uv, resolution):
    import numpy as np

    delta = uv[:, 1:] - uv[:, :1]
    determinant = delta[:, 0, 0] * delta[:, 1, 1] - delta[:, 0, 1] * delta[:, 1, 0]
    valid = np.abs(determinant) > 1e-14
    spans = np.zeros(len(uv))
    derivatives = np.linalg.inv(delta[valid]) @ (target[valid, 1:] - target[valid, :1])
    spans[valid] = np.linalg.norm(derivatives, axis=2).max(axis=1) / resolution
    return spans


class _IndependentSourcePaint:
    """Read original UVs by bounded normal rays, without using the bake's hits."""

    PROBE_WEIGHTS = ((.224, .491, .285), (.592, .265, .143))

    def __init__(self, correspondence, uv, size, distance, *, paint_p95=_DEFAULT_PAINT_P95,
                 paint_peak=_DEFAULT_PAINT_PEAK, reference_reach=None):
        import numpy as np

        self.mapping = correspondence
        self.p95_limit, self.peak_limit = _paint_limits(paint_p95, paint_peak)
        self.reference_reach = reference_reach is not None
        self.uv = np.asarray(uv)
        self.target = np.asarray(correspondence.target.triangle_points)
        self.normals = np.asarray(correspondence.target.normals)
        self.reach = (4. * _texel_world_spans(self.target, self.uv, size) if reference_reach is None
                      else np.asarray(reference_reach))
        if distance is not None:
            self.reach = np.minimum(self.reach, distance)
        source = np.asarray(correspondence.source.triangle_points)
        self.source_origin = source[:, 0]
        self.source_min, self.source_max = source.min(axis=1), source.max(axis=1)
        self.source_edge_a, self.source_edge_b = np.moveaxis(source[:, 1:] - source[:, :1], 1, 0)
        self.source_facing = np.asarray(correspondence.source.normals)
        self.source_plane = np.cross(self.source_edge_a, self.source_edge_b)
        self.source_area_squared = np.einsum("ij,ij->i", self.source_plane, self.source_plane)

    def _ray(self, point, normal, reach, candidates):
        import numpy as np

        signed = ((self.source_origin[candidates] - point) * self.source_plane[candidates]).sum(axis=1)
        distance = signed / (self.source_plane[candidates] @ normal)
        near = np.abs(distance) <= reach + 1e-12
        index, distance = candidates[near], distance[near]
        offset = point + distance[:, None] * normal - self.source_origin[index]
        b = np.einsum("ij,ij->i", np.cross(offset, self.source_edge_b[index]), self.source_plane[index])
        c = np.einsum("ij,ij->i", np.cross(self.source_edge_a[index], offset), self.source_plane[index])
        b, c = b / self.source_area_squared[index], c / self.source_area_squared[index]
        barycentric = np.column_stack((1. - b - c, b, c))
        hits = np.flatnonzero((barycentric >= -1e-7).all(axis=1))
        if not len(hits):
            return "misses", None
        if len(hits) > 1:
            return "ambiguous", None
        hit = hits[0]
        if min(barycentric[hit]) <= 1e-6:
            return "boundary", None
        return "unique", (int(index[hit]), barycentric[hit], float(distance[hit]))

    def _candidates(self, triangle):
        import numpy as np

        points, normal, reach = self.target[triangle], self.normals[triangle], self.reach[triangle]
        face = self.mapping.target.layout.owners[triangle]
        candidates = np.asarray(self.mapping._source_projection(face).indices, dtype=int)
        bounds_min, bounds_max = points.min(axis=0) - reach, points.max(axis=0) + reach
        candidates = candidates[(self.source_min[candidates] <= bounds_max).all(axis=1)
                                & (self.source_max[candidates] >= bounds_min).all(axis=1)]
        return candidates[(self.source_facing[candidates] @ normal > 1e-7)
                          & (np.abs(self.source_plane[candidates] @ normal)
                             > 1e-8 * np.sqrt(self.source_area_squared[candidates]))
                          & (self.source_area_squared[candidates] > 0.)]

    def local_reference(self, triangle, weights, source_image, source_uvs, wrap, srgb):
        import numpy as np

        candidates = self._candidates(triangle)
        indices, uvs = [], []
        normal, reach = self.normals[triangle], self.reach[triangle]
        for index, point in enumerate(weights @ self.target[triangle]):
            _, hit = self._ray(point, normal, reach, candidates)
            if hit is not None:
                source_id, barycentric, _ = hit
                indices.append(index)
                uvs.append(barycentric @ source_uvs[source_id])
        if not indices:
            return weights[:0], np.empty((0, 3))
        return weights[indices], _encode(_filtered(source_image, np.asarray(uvs), wrap), srgb)

    def verify(self, atlas, source_image, source_uvs, wrap, srgb, checkpoint=None):
        import numpy as np

        # These fixed interior locations differ from both raster and former readback probes.
        weights = np.asarray(self.PROBE_WEIGHTS)
        counts = dict.fromkeys(("unique", "misses", "ambiguous", "boundary"), 0)
        errors = []
        worst = None
        face_errors = {}
        verified_triangles = 0
        for triangle, (points, normal, reach) in enumerate(zip(self.target, self.normals, self.reach, strict=True)):
            if checkpoint and triangle % 128 == 0:
                checkpoint("Comparing saved atlas paint to independent source-surface rays…")
            face = self.mapping.target.layout.owners[triangle]
            candidates = self._candidates(triangle)
            positions = weights @ points
            atlas_uv = weights @ self.uv[triangle]
            observed = _encode(_filtered(atlas, atlas_uv, (False, False)), srgb)
            verified = False
            for probe, point in enumerate(positions):
                kind, hit = self._ray(point, normal, reach, candidates)
                counts[kind] += 1
                if hit is None:
                    continue
                verified = True
                source_id, barycentric, distance = hit
                source_uv = barycentric @ source_uvs[source_id]
                expected = _encode(_filtered(source_image, source_uv[None], wrap), srgb)[0]
                error = np.abs(expected - observed[probe])
                errors.append(error)
                maximum = float(error.max())
                face_errors[face] = max(maximum, face_errors.get(face, 0.))
                if worst is None or maximum > worst["max_channel_error_8bit"]:
                    worst = {"target_face": int(face), "target_triangle": triangle, "probe": probe,
                             "source_triangle": source_id, "source_ray_distance": distance,
                             "source_uv": source_uv.tolist(), "target_uv": atlas_uv[probe].tolist(),
                             "source_rgb_8bit": expected.tolist(), "saved_rgb_8bit": observed[probe].tolist(),
                             "channel_error_rgb_8bit": error.tolist(), "max_channel_error_8bit": maximum}
            verified_triangles += verified
        attempted = sum(counts.values())
        report = {"probe_counts": counts, "attempted_probes": attempted,
                  "unique_probe_coverage": counts["unique"] / attempted if attempted else 0.,
                  "native_triangles_with_unique_probes": verified_triangles,
                  "native_triangles_probed": len(self.target),
                  "probes_above_maximum": 0,
                  "reference_ray_support_reused": self.reference_reach,
                  "p95_limit_8bit": self.p95_limit, "maximum_limit_8bit": self.peak_limit,
                  "worst_probe": worst}
        if not errors:
            raise IndependentSourcePaintRejected("No unambiguous source-surface paint probes survived.", report)
        channel_errors = np.asarray(errors)
        peak = channel_errors.max(axis=1)
        p95, maximum = float(np.percentile(peak, 95)), float(peak.max())
        report.update(mean_channel_error_rgb_8bit=channel_errors.mean(axis=0).tolist(),
                      p95_channel_error_rgb_8bit=np.percentile(channel_errors, 95, axis=0).tolist(),
                      max_channel_error_rgb_8bit=channel_errors.max(axis=0).tolist(),
                      probes_above_maximum=int(np.count_nonzero(peak > self.peak_limit)),
                      p95_max_channel_error_8bit=p95, max_channel_error_8bit=maximum)
        if p95 > self.p95_limit or maximum > self.peak_limit:
            concern = self.peak_limit if p95 <= self.p95_limit else self.p95_limit
            report["paint_error_faces"] = [
                {"target_face": int(face), "error_8bit": error}
                for face, error in sorted(face_errors.items(), key=lambda row: (-row[1], row[0]))[:256]
                if error > concern
            ]
            raise IndependentSourcePaintRejected(
                f"Independent paint readback exceeded tolerance for {counts['unique']} unique source rays. "
                f"The 95th percentile RGB channel error was {p95:.2f}/255, with a peak of {maximum:.2f}/255 "
                f"on target face {worst['target_face']} projected to source triangle {worst['source_triangle']}.",
                report)
        return report


class _OrientedAlbedoHits:
    """Prefer facing source surfaces and optionally reproject local atlas texels."""

    _MIN_FACING_DOT = .25

    def __init__(self, correspondence, limit, target_uvs=None, resolution=None, *, directional=False,
                 reference_reach=None):
        import numpy as np

        self.mapping = correspondence
        self.limit = limit
        self.source = np.asarray(correspondence.source.triangle_points)
        self.source_normals = np.asarray(correspondence.source.normals)
        self.source_min, self.source_max = self.source.min(axis=1), self.source.max(axis=1)
        self.target = np.asarray(correspondence.target.triangle_points)
        self.target_normals = np.asarray(correspondence.target.normals)
        self.target_span = np.linalg.norm(np.ptp(self.target, axis=1), axis=1)
        self.corrected = self.unresolved = 0
        self.coherent_corrected = 0
        self.near_interior_preserved = 0
        self.directional_corrected = 0
        self.directional_changed_triangle = 0
        self.directional = directional
        self._reference_reach = reference_reach
        self._patches = {}
        self._texel_span = None
        if target_uvs is not None:
            self._init_source_neighborhoods(np.asarray(target_uvs), resolution)
        if directional:
            self._directional_planes = np.cross(self.source[:, 1] - self.source[:, 0],
                                                self.source[:, 2] - self.source[:, 0])
            self._directional_areas = np.linalg.norm(self._directional_planes, axis=1)
            self._directional_neighborhoods = {}

    def _init_source_neighborhoods(self, uv, resolution):
        import numpy as np

        surface = self.mapping.source
        edges = {}
        for vertices, index in zip(surface.contact_triangles, surface.contact_owners, strict=True):
            for a, b in zip(vertices, (*vertices[1:], vertices[0]), strict=True):
                edges.setdefault((min(a, b), max(a, b)), []).append(index)
        self._neighbors = [set() for _ in self.source]
        for indices in edges.values():
            if len(indices) == 2:
                a, b = indices
                self._neighbors[a].add(b)
                self._neighbors[b].add(a)
        self._face_triangles = {}
        for triangle, face in enumerate(self.mapping.target.layout.owners):
            self._face_triangles.setdefault(face, []).append(triangle)
        self._face_anchors = {}

        # Convert the atlas filter's one-texel support to a world-space distance.
        self._texel_span = _texel_world_spans(self.target, uv, resolution)

    def _face_anchor_hits(self, face):
        import numpy as np

        if face not in self._face_anchors:
            weights = np.array(((1/3, 1/3, 1/3), (.6, .2, .2), (.2, .6, .2), (.2, .2, .6),
                                (.44, .44, .12), (.44, .12, .44), (.12, .44, .44)))
            targets = self.target[self._face_triangles[face]]
            probes = (weights @ targets).reshape((-1, 3))
            indices, _, distances = self.mapping.source_hits(face, probes)
            if self.limit is not None:
                indices = indices[distances <= self.limit]
            self._face_anchors[face] = indices
        return self._face_anchors[face]

    def _connected_patch(self, triangle):
        import numpy as np

        if triangle not in self._patches:
            face = self.mapping.target.layout.owners[triangle]
            candidates = self._facing_candidates(face, self.target_normals[triangle])
            target = self.target[self._face_triangles[face]].reshape((-1, 3))
            reach = self.target_span[triangle] if self.limit is None else self.limit
            candidates = self._near_triangles(candidates, target, reach)
            if not len(candidates):
                self._patches[triangle] = None
                return None
            remaining = set(candidates)
            components = []
            labels = {}
            while remaining:
                active = [remaining.pop()]
                component = []
                while active:
                    index = active.pop()
                    component.append(index)
                    labels[index] = len(components)
                    nearby = remaining & self._neighbors[index]
                    remaining.difference_update(nearby)
                    active.extend(nearby)
                components.append(sorted(component))
            votes = [labels[index] for index in self._face_anchor_hits(face) if index in labels]
            support = np.bincount(votes, minlength=len(components))
            winner = int(support.argmax())
            if support[winner] >= 2 and support[winner] * 2 > len(votes):
                unsupported = {index for index, component in labels.items() if support[component] == 0}
                patch = np.asarray(components[winner]), unsupported
            else:
                patch = None
            self._patches[triangle] = patch
        return self._patches[triangle]

    def _correct_edge_fallback(self, triangle, points, indices, weights, distances):
        import numpy as np
        from maya_retopology_global_transfer import _closest_rows

        if self._texel_span is None or not self._texel_span[triangle]:
            return 0
        edge_hits = np.flatnonzero(np.min(weights, axis=1) <= 1e-10)
        if not len(edge_hits):
            return 0
        patch = self._connected_patch(triangle)
        if patch is None:
            return 0
        neighbors, unsupported = patch
        # Only reconsider earlier wrong-facing fallbacks on an unanchored patch.
        # A direct source hit or a supported contact side keeps its own mapping.
        edge_hits = np.asarray([row for row in edge_hits if indices[row] in unsupported], dtype=int)
        if not len(edge_hits):
            return 0
        count = len(neighbors)
        alternative_weights, alternative_distances = _closest_rows(
            np.repeat(points[edge_hits], count, axis=0), np.tile(self.source[neighbors], (len(edge_hits), 1, 1)))
        best = alternative_distances.reshape((len(edge_hits), count)).argmin(axis=1)
        best_flat = np.arange(len(edge_hits)) * count + best
        alternate = neighbors[best]
        normal = self.target_normals[triangle]
        maximum = distances[edge_hits] + self._texel_span[triangle]
        if self.limit is not None:
            maximum = np.minimum(maximum, self.limit)
        accepted = ((np.min(alternative_weights[best_flat], axis=1) > 1e-10)
                    & (alternative_distances[best_flat] <= maximum)
                    & (self.source_normals[alternate] @ normal > self.source_normals[indices[edge_hits]] @ normal))
        output_rows = edge_hits[accepted]
        best_flat = best_flat[accepted]
        indices[output_rows] = alternate[accepted]
        weights[output_rows] = alternative_weights[best_flat]
        distances[output_rows] = alternative_distances[best_flat]
        return len(output_rows)

    def _facing_candidates(self, face, normal):
        import numpy as np

        candidates = np.asarray(self.mapping._source_projection(face).indices)
        # Keep exact per-face provenance when the builder supplied it.
        return candidates[self.source_normals[candidates] @ normal >= self._MIN_FACING_DOT]

    def _near_triangles(self, candidates, target, reach):
        import numpy as np

        lower_bounds = np.maximum(self.source_min[candidates] - target.max(axis=0),
                                  target.min(axis=0) - self.source_max[candidates])
        return candidates[np.linalg.norm(np.maximum(0., lower_bounds), axis=1) <= reach]

    def _facing_hits(self, triangle, points, original_ids, weights, distances):
        import numpy as np
        from maya_retopology_global_transfer import _closest_rows

        normal = self.target_normals[triangle]
        alignment = self.source_normals[original_ids] @ normal
        grazing = np.flatnonzero(alignment < self._MIN_FACING_DOT)
        if not len(grazing):
            return 0, 0, 0, 0
        face = self.mapping.target.layout.owners[triangle]
        candidates = self._facing_candidates(face, normal)
        reach = self.limit
        if reach is None:
            reach = distances[grazing] + self.target_span[triangle]
        candidates = self._near_triangles(candidates, self.target[triangle], np.max(reach))
        if not len(candidates):
            return 0, len(grazing), 0, 0
        corrected = 0
        coherent = 0
        preserved = 0
        for start in range(0, len(grazing), 32):
            rows = grazing[start:start + 32]
            count = len(candidates)
            alternative_weights, alternative_distances = _closest_rows(
                np.repeat(points[rows], count, axis=0), np.tile(self.source[candidates], (len(rows), 1, 1)))
            best = alternative_distances.reshape((len(rows), count)).argmin(axis=1)
            best_flat = np.arange(len(rows)) * count + best
            maximum = distances[rows] + self.target_span[triangle] if self.limit is None else self.limit
            accepted = alternative_distances[best_flat] <= maximum
            if self._texel_span is not None:
                # Avoid jumping from a close, forward-facing interior to a separate
                # surface solely because the rebuilt face is slanted relative to it.
                nearer = ((alignment[rows] > 0.) & (weights[rows].min(axis=1) > 1e-10)
                          & (alternative_distances[best_flat] > distances[rows] + self._texel_span[triangle]))
                preserved += int(np.count_nonzero(accepted & nearer))
                accepted &= ~nearer
            winners, best_flat = rows[accepted], best_flat[accepted]
            out_ids = candidates[best[accepted]]
            out_weights = alternative_weights[best_flat]
            out_distances = alternative_distances[best_flat]
            if len(winners):
                coherent += self._correct_edge_fallback(triangle, points[winners], out_ids, out_weights, out_distances)
            original_ids[winners] = out_ids
            weights[winners] = out_weights
            distances[winners] = out_distances
            corrected += len(winners)
        return corrected, len(grazing) - corrected - preserved, coherent, preserved

    def _directional_neighborhood(self, triangle):
        import numpy as np

        if triangle not in self._directional_neighborhoods:
            mapping = self.mapping
            face = mapping.target.layout.owners[triangle]
            candidates = np.asarray(mapping._source_projection(face).indices, dtype=int)
            # Only documented source-face ownership can authorize switching triangles.
            has_indexed_scope = getattr(mapping, "source_face_scopes", None) is not None
            # Restrict casts to the atlas filter's local footprint and the
            # already-verified shape transfer distance.
            reach = (4. * self._texel_span[triangle] if self._reference_reach is None
                     else self._reference_reach[triangle])
            if self.limit is not None:
                reach = min(reach, self.limit)
            candidates = self._near_triangles(candidates, self.target[triangle], reach)
            normal = self.target_normals[triangle]
            plane_dot = self._directional_planes[candidates] @ normal
            facing = ((self.source_normals[candidates] @ normal > 1e-7)
                      & (abs(plane_dot) > 1e-8 * self._directional_areas[candidates]))
            candidates, plane_dot = candidates[facing], plane_dot[facing]
            planes = self._directional_planes[candidates]
            self._directional_neighborhoods[triangle] = candidates, planes, plane_dot, reach, has_indexed_scope
        return self._directional_neighborhoods[triangle]

    def _directional_hits(self, triangle, points, indices, weights, distances):
        import numpy as np
        from maya_retopology_global_transfer import _closest_rows

        if not self.directional or self._texel_span is None or not self._texel_span[triangle]:
            return 0, 0
        candidates, planes, plane_dot, reach, has_indexed_scope = self._directional_neighborhood(triangle)
        if not len(candidates):
            return 0, 0
        normal = self.target_normals[triangle]
        origin = self.target[triangle, 0]
        offsets = np.einsum("ij,ij->i", self.source[candidates, 0] - origin, planes)
        corrected = changed_triangles = 0
        batch_size = max(1, 65536 // len(candidates))
        for start in range(0, len(points), batch_size):
            samples = points[start:start + batch_size]
            signed = (offsets - (samples - origin) @ planes.T) / plane_dot
            rows, columns = np.nonzero(np.abs(signed) <= reach)
            if not len(rows):
                continue
            source_ids = candidates[columns]
            signed = signed[rows, columns]
            projected = samples[rows] + signed[:, None] * normal
            barycentric, residual = _closest_rows(projected, self.source[source_ids])
            touching = residual <= 1e-10 + reach * 1e-7
            unique = np.bincount(rows[touching], minlength=len(samples)) == 1
            same_triangle = indices[start + rows] == source_ids
            # Ambiguity at a fold retains the established facing/closest hit.
            # An owner change requires a unique hit inside documented source scope.
            accepted = (touching & unique[rows] & (barycentric.min(axis=1) > 1e-7)
                        & (same_triangle | has_indexed_scope))
            selected = start + rows[accepted]
            indices[selected] = source_ids[accepted]
            weights[selected] = barycentric[accepted]
            distances[selected] = abs(signed[accepted])
            corrected += len(selected)
            changed_triangles += int(np.count_nonzero(accepted & ~same_triangle))
        return corrected, changed_triangles

    def many(self, triangle, points):
        face = self.mapping.target.layout.owners[triangle]
        indices, weights, distances = self.mapping.source_hits(face, points)
        fixed, unresolved, coherent, preserved = self._facing_hits(triangle, points, indices, weights, distances)
        self.corrected += fixed
        self.unresolved += unresolved
        self.coherent_corrected += coherent
        self.near_interior_preserved += preserved
        directional, changed = self._directional_hits(triangle, points, indices, weights, distances)
        self.directional_corrected += directional
        self.directional_changed_triangle += changed
        return indices, weights, distances

    def one(self, triangle, point):
        import numpy as np

        face = self.mapping.target.layout.owners[triangle]
        index, weights, distance = self.mapping.source_hit(face, point)
        indices, weights, distances = np.array([index]), np.array([weights]), np.array([distance])
        points = np.asarray([point])
        self._facing_hits(triangle, points, indices, weights, distances)
        self._directional_hits(triangle, points, indices, weights, distances)
        return int(indices[0]), tuple(weights[0]), float(distances[0])


def _paint_error_ratio(proof):
    p95 = proof.get("p95_max_channel_error_8bit", float("inf"))
    peak = proof.get("max_channel_error_8bit", float("inf"))
    return max(p95 / max(1e-12, proof["p95_limit_8bit"]),
               peak / max(1e-12, proof["maximum_limit_8bit"]))


def _bake_with_directional_retry(bake, checkpoint):
    try:
        return bake(False)
    except IndependentSourcePaintRejected as original:
        if not original.measurement["probe_counts"]["unique"]:
            raise
        if checkpoint:
            checkpoint("Retrying paint with bounded local surface rays…")
        try:
            report = bake(True)
        except IndependentSourcePaintRejected as directional:
            best = min((original, directional), key=lambda error: _paint_error_ratio(error.measurement))
            other = directional if best is original else original
            best.measurement["directional_retry"] = {
                "status": "both_rejected",
                "reported_projection": "nearest" if best is original else "directional",
                "other_projection_measurement": other.measurement.copy(),
            }
            if best is original:
                raise original from None
            raise
        except GlobalBakeRejected as directional:
            original.measurement["directional_retry"] = {"status": "raster_rejected", "reason": str(directional)}
            raise original from None
        report["directional_retry"] = {"status": "verified_after_nearest_rejection",
                                       "nearest_measurement": original.measurement}
        return report


def _face_colour_detail(correspondence, source_uvs, image, color_space, wrap, limit, checkpoint):
    """Estimate visible source paint variation before allocating isolated charts."""
    import numpy as np

    srgb = color_space in _SRGB_SPACES
    texture = _decode(_read_rgb(image), srgb)
    projection = _OrientedAlbedoHits(correspondence, limit)
    target = correspondence.target
    expected = np.asarray(source_uvs)
    probes = np.array(((.76, .12, .12), (.12, .76, .12), (.12, .12, .76),
                       (.48, .44, .08), (.08, .48, .44), (.44, .08, .48), (1/3, 1/3, 1/3)))
    detail = np.zeros(len(target.layout.polygons))
    for index, (points, face) in enumerate(zip(target.triangle_points, target.layout.owners, strict=True)):
        if index % 128 == 0 and checkpoint:
            checkpoint("Measuring source paint detail for atlas texel allocation…")
        color, _ = _source_sample(probes @ points, index, projection.one, expected, texture, wrap, None,
                                  batch_hit=projection.many)
        detail[face] = max(detail[face], np.ptp(_encode(color, srgb), axis=0).max())
    return detail


def _attach_maya_albedo(result, shader, attribute, shader_output, path, uv_set, color_space, nodes, passthrough):
    from maya import cmds
    from maya.api import OpenMaya as om
    from maya_retopology_materials import face_materials

    shape = result.fullPathName()
    clone, = cmds.duplicate(shader, name="AminateRebakedSurface#")
    nodes.append(_owned_node(cmds, clone))
    group = cmds.sets(renderable=True, noSurfaceShader=True, empty=True, name="AminateRebakedSurfaceSG#")
    nodes.append(_owned_node(cmds, group))
    texture = cmds.shadingNode("file", asTexture=True, isColorManaged=True, name="AminateRebakedAlbedo#")
    nodes.append(_owned_node(cmds, texture))
    placement = cmds.shadingNode("place2dTexture", asUtility=True, name="AminateRebakePlacement#")
    nodes.append(_owned_node(cmds, placement))
    cmds.setAttr(f"{texture}.fileTextureName", Path(path).as_posix(), type="string")
    cmds.setAttr(f"{texture}.ignoreColorSpaceFileRules", True)
    cmds.setAttr(f"{texture}.colorSpace", color_space, type="string")
    for axis in "UV":
        cmds.setAttr(f"{placement}.wrap{axis}", False)
        cmds.connectAttr(f"{placement}.wrap{axis}", f"{texture}.wrap{axis}")
    for output, input in (("outUV", "uvCoord"), ("outUvFilterSize", "uvFilterSize"),
                          ("vertexUvOne", "vertexUvOne"), ("vertexUvTwo", "vertexUvTwo"),
                          ("vertexCameraOne", "vertexCameraOne")):
        cmds.connectAttr(f"{placement}.{output}", f"{texture}.{input}")
    cmds.connectAttr(f"{texture}.outColor", f"{clone}.{attribute}", force=True)
    surface_plug = f"{clone}.{shader_output}"
    graph_root = clone
    if passthrough:
        outer_shader, outer_attribute, outer_output = passthrough
        graph_root, = cmds.duplicate(outer_shader, name="AminateRebakedOutput#")
        nodes.append(_owned_node(cmds, graph_root))
        cmds.connectAttr(surface_plug, f"{graph_root}.{outer_attribute}", force=True)
        surface_plug = f"{graph_root}.{outer_output}"
    cmds.connectAttr(surface_plug, f"{group}.surfaceShader", force=True)
    uv_plugs = (f"{shape}.uvSet[{index}].uvSetName"
                for index in cmds.getAttr(f"{shape}.uvSet", multiIndices=True) or ())
    uv_plug = next((plug for plug in uv_plugs if cmds.getAttr(plug) == uv_set), None)
    if not uv_plug:
        raise GlobalBakeRejected("The newly assigned atlas UV set was not found.")
    cmds.uvLink(make=True, uvSet=uv_plug, texture=texture)
    cmds.sets(shape, edit=True, forceElement=group)
    result.syncObject()
    links = {om.MFnDependencyNode(node).name() for node in result.getAssociatedUVSetTextures(uv_set)}
    if (set(face_materials(result)) != {group} or cmds.getAttr(f"{texture}.colorSpace") != color_space
            or Path(cmds.getAttr(f"{texture}.fileTextureName")).resolve() != Path(path).resolve()
            or texture not in links):
        raise GlobalBakeRejected("Maya did not verify the new material, atlas UV link and texture colour space.")
    return {"shader": graph_root, "albedo_shader": clone, "shading_group": group, "texture_node": texture,
            "uv_set": uv_set, "outer_shader_color_input": passthrough[1] if passthrough else None}


def _uv_identity(mesh, uv_set):
    u, v = mesh.getUVs(uv_set)
    counts, ids = mesh.getAssignedUVs(uv_set)
    return _uv_digest(u, v, counts, ids)


def _uv_digest(u, v, counts, ids):
    import numpy as np

    digest = sha256()
    for data, datatype in ((u, '<f4'), (v, '<f4'), (counts, '<i4'), (ids, '<i4')):
        values = np.asarray(tuple(data), dtype=datatype)
        digest.update(len(values).to_bytes(8, 'little'))
        digest.update(values.tobytes())
    return digest.hexdigest()


def _geometry_identity(mesh):
    import numpy as np
    from maya.api import OpenMaya as om

    world_position = np.asarray([(p.x, p.y, p.z) for p in mesh.getPoints(om.MSpace.kWorld)], dtype='<f8')
    return sha256(world_position.tobytes()).hexdigest()


def _shader_signature(shader, attribute, shader_output, image, source_uv, color_space, wrap, passthrough):
    from maya import cmds

    _, image_plug = _shader_albedo_input(cmds, shader)
    image_node = image_plug.partition('.')[0]
    graph = (shader, image_node) + ((passthrough[0],) if passthrough else ())
    return (tuple((_owned_node(cmds, node)['uuid'], cmds.nodeType(node)) for node in graph),
            shader, attribute, shader_output, image_plug, str(Path(image).resolve()), source_uv,
            color_space, tuple(wrap), passthrough)


def _new_uv_name(mesh, prefix):
    used = set(mesh.getUVSetNames())
    suffix = 0
    while (name := f"{prefix}{suffix or ''}") in used:
        suffix += 1
    return name


def _restore_materials(cmds, shape, original, faces=None):
    groups = {}
    for face, group in enumerate(original):
        if group and (faces is None or face in faces):
            groups.setdefault(group, []).append(f"{shape}.f[{face}]")
    for group, members in groups.items():
        cmds.sets(members, edit=True, forceElement=group)


def _rollback_review_binding(report):
    from maya import cmds
    from maya_retopology_materials import _mesh, face_materials

    binding = report["review_binding"]
    shape = binding["shape"]["path"]
    if cmds.ls(shape, uuid=True) != [binding["shape"]["uuid"]]:
        return
    mesh = _mesh(shape)
    current = face_materials(mesh)
    shading_group = report["shading_group"]
    if (cmds.ls(shading_group, uuid=True) == [binding["shading_group_uuid"]]
            and len(current) == len(binding["prior_materials"])):
        owned_faces = {face for face, group in enumerate(current) if group == shading_group}
        _restore_materials(cmds, shape, binding["prior_materials"], owned_faces)
    uv_set = report["uv_set"]
    if uv_set in mesh.getUVSetNames() and _uv_identity(mesh, uv_set) == binding["atlas_uv_digest"]:
        prior_uv = binding["prior_uv"]
        if mesh.currentUVSetName() == uv_set and prior_uv in mesh.getUVSetNames():
            mesh.setCurrentUVSetName(prior_uv)
        cmds.polyUVSet(shape, delete=True, uvSet=uv_set)


def attach_baked_paint_review(source, result, bundle, output_path, *, checkpoint=None):
    """Attach a paint-only review atlas on the exact disposable indexed candidate."""
    from maya import cmds
    from maya_retopology_materials import _mesh, face_materials

    source, result = _mesh(source), _mesh(result)
    layout_type = type(bundle.native_layout)
    if (source.object() == result.object()
            or layout_type.read(source, checkpoint) != bundle.source_native_layout
            or layout_type.read(result, checkpoint) != bundle.native_layout
            or _geometry_identity(source) != bundle.source_geometry_digest
            or _geometry_identity(result) != bundle.target_geometry_digest):
        raise GlobalBakeRejected("The source or review mesh changed since paint was measured.")
    source_info = _maya_source_albedo(source, checkpoint)
    shader, attribute, shader_output, image, source_uv, color_space, _, passthrough = source_info
    if (source_uv != bundle.source_uv_set or color_space != bundle.color_space
            or sha256(Path(image).read_bytes()).hexdigest() != bundle.source_texture_sha256
            or _shader_signature(*source_info) != bundle.source_shader_signature
            or _uv_identity(source, source_uv) != bundle.source_uv_digest):
        raise GlobalBakeRejected("The source shader, albedo file or UV assignment changed after paint verification.")
    staged = Path(bundle.staged_png)
    destination = Path(output_path).absolute()
    destination = destination.parent.resolve() / destination.name
    if (destination.suffix.lower() != '.png' or destination.exists() or destination.is_symlink()
            or not destination.parent.is_dir() or staged.is_symlink()):
        raise GlobalBakeRejected("Choose a new PNG destination for the disposable paint review.")
    file_identity = _file_identity(staged)
    if (sha256(staged.read_bytes()).hexdigest() != bundle.texture_sha256 or _file_identity(staged) != file_identity
            or _read_rgb(staged).shape[:2] != (bundle.resolution, bundle.resolution)):
        raise GlobalBakeRejected("The paint review PNG changed after independent readback.")
    uv_set = _new_uv_name(result, "AminateReviewRebake")
    shape = result.fullPathName()
    old_uv = result.currentUVSetName()
    old_groups = face_materials(result, checkpoint=checkpoint)
    uv_digest = _uv_digest(*bundle.uvs, bundle.uv_counts, bundle.uv_ids)
    nodes, report = [], {}
    try:
        if checkpoint:
            checkpoint("Binding the separately labeled paint review…")
        cmds.polyUVSet(shape, create=True, uvSet=uv_set)
        result.syncObject()
        result.setUVs(*bundle.uvs, uv_set)
        result.assignUVs(bundle.uv_counts, bundle.uv_ids, uv_set)
        if (_uv_identity(result, uv_set) != uv_digest
                or layout_type.read(result, checkpoint) != bundle.native_layout):
            raise GlobalBakeRejected("Maya did not preserve the review's measured indexed UV layout.")
        try:
            os.link(staged, destination)
        except OSError as error:
            raise GlobalBakeRejected(f"Could not retain the verified review PNG without overwriting: {error}.") from error
        report.update(texture=str(destination), texture_sha256=bundle.texture_sha256,
                      texture_file_identity=file_identity)
        if _file_identity(destination) != file_identity or _file_identity(staged) != file_identity:
            raise GlobalBakeRejected("The paint review PNG changed during publication.")
        report.update(_attach_maya_albedo(
            result, shader, attribute, shader_output, destination, uv_set, color_space, nodes, passthrough))
        result.setCurrentUVSetName(uv_set)
        return {**bundle.verification, **report, "status": "review_sampled_albedo", "created_nodes": nodes,
                "resolution": [bundle.resolution, bundle.resolution], "color_space": color_space,
                "source_texture": str(image), "source_uv_set": source_uv,
                "review_binding": {"shape": _owned_node(cmds, shape), "prior_uv": old_uv,
                                   "prior_materials": old_groups, "atlas_uv_digest": uv_digest,
                                   "shading_group_uuid": _owned_node(cmds, report["shading_group"])["uuid"]}}
    except Exception:
        try:
            _rollback_bake_artifacts({**report, "created_nodes": nodes})
        finally:
            if nodes:
                _restore_materials(cmds, shape, old_groups)
            result.syncObject()
            if uv_set in result.getUVSetNames():
                if old_uv in result.getUVSetNames():
                    result.setCurrentUVSetName(old_uv)
                cmds.polyUVSet(shape, delete=True, uvSet=uv_set)
        raise


def bake_maya_albedo(source, result, output_path, *, correspondence=None,
                     source_faces_by_result_face=None, resolution=2048, padding=4,
                     max_distance=None, checkpoint=None, paint_p95=_DEFAULT_PAINT_P95,
                     paint_peak=_DEFAULT_PAINT_PEAK, review_sink=None):
    """Create and validate an albedo atlas on a distinct disposable Maya copy before binding it."""
    from maya import cmds
    from maya_retopology_global_transfer import GlobalSurfaceCorrespondence
    from maya_retopology_materials import _mesh, face_materials

    paint_p95, paint_peak = _paint_limits(paint_p95, paint_peak)
    source, result = _mesh(source), _mesh(result)
    if source.object() == result.object():
        raise GlobalBakeRejected("Rebake requires a separate rebuilt Maya mesh.")
    source_info = _maya_source_albedo(source, checkpoint)
    shader, attribute, shader_output, image, source_uv, color_space, wrap, passthrough = source_info
    correspondence = correspondence or GlobalSurfaceCorrespondence(
        source, result, source_faces_by_result_face=source_faces_by_result_face, checkpoint=checkpoint)
    original_uv = result.currentUVSetName()
    original_groups = face_materials(result)
    uv_set = _new_uv_name(result, "AminateRebake")
    shape = result.fullPathName()
    nodes = []
    report = None
    try:
        if checkpoint:
            checkpoint("Unwrapping a new UV atlas on the quad copy…")
        faces = f"{shape}.f[*]"
        cmds.polyAutoProjection(faces, createNewMap=True, uvSetName=uv_set, planes=12,
                                layout=0, scaleMode=0, optimize=0, skipIntersect=False,
                                constructionHistory=False)
        cmds.polyLayoutUV(faces, uvSetName=uv_set, separate=2, layout=2, layoutMethod=0,
                          rotateForBestFit=1, scale=1, percentageSpace=.25, constructionHistory=False)
        result.syncObject()
        old_layout = correspondence.target.layout
        if type(old_layout).read(result, checkpoint) != old_layout:
            raise GlobalBakeRejected("The new atlas changed the target's verified native triangles.")
        source_uvs = _native_uv_triangles(source, correspondence.source.layout, source_uv)
        if review_sink:
            source_uv_digest = _uv_identity(source, source_uv)
            source_shader_signature = _shader_signature(*source_info)
            source_geometry_digest = _geometry_identity(source)
            target_geometry_digest = _geometry_identity(result)
        uv_counts = tuple(len(polygon) for polygon in old_layout.polygons)

        reference_reach = None

        def assign_isolated_charts(tiles, phases=None):
            u, v, ids = _polygon_atlas(old_layout.polygons, resolution, padding, tiles, phases)
            result.clearUVs(uv_set)
            result.setUVs(u, v, uv_set)
            result.assignUVs(uv_counts, ids, uv_set)

        def bake_atlas(*, density_retry=False, preceding_error=None):
            import numpy as np

            nonlocal reference_reach
            target_uvs = _native_uv_triangles(result, old_layout, uv_set)
            source_readback = _IndependentSourcePaint(
                correspondence, target_uvs, resolution, max_distance, paint_p95=paint_p95,
                paint_peak=paint_peak, reference_reach=reference_reach)

            def keep_verified(verified_tiles, phases, measured_uvs):
                nonlocal tiles

                assign_isolated_charts(verified_tiles, phases)
                result.syncObject()
                if (type(old_layout).read(result, checkpoint) != old_layout
                        or not np.array_equal(_native_uv_triangles(result, old_layout, uv_set), measured_uvs)):
                    raise GlobalBakeRejected("Maya did not retain the verified local atlas texel coordinates.")
                tiles = verified_tiles

            def retain_review(staged, source_sha, review_tiles, phases, reach, measurement, local_faces):
                if (preceding_error and _paint_error_ratio(preceding_error) < _paint_error_ratio(measurement)):
                    return
                u, v, ids = _polygon_atlas(old_layout.polygons, resolution, padding, review_tiles, phases)
                verification = {**measurement["saved_surface_verification"],
                                "independent_source_paint": measurement.copy()}
                review_sink(BakedPaintReview(
                    staged_png=staged, texture_sha256=sha256(staged.read_bytes()).hexdigest(),
                    source_texture_sha256=source_sha, native_layout=old_layout,
                    source_native_layout=correspondence.source.layout, source_uv_set=source_uv,
                    source_uv_digest=source_uv_digest, source_shader_signature=source_shader_signature,
                    source_geometry_digest=source_geometry_digest, target_geometry_digest=target_geometry_digest,
                    uvs=(tuple(u), tuple(v)), uv_counts=uv_counts, uv_ids=tuple(ids), tiles=tuple(review_tiles),
                    phases=tuple(phases), reference_reach=reach, padding=padding, resolution=resolution,
                    color_space=color_space, verification=verification, local_faces=tuple(local_faces)))

            def bake_projection(directional):
                projection = _OrientedAlbedoHits(correspondence, max_distance, target_uvs, resolution,
                                                  directional=directional, reference_reach=source_readback.reach)
                # A UV overlap can prevent the first layout from defining a valid
                # reference. Only lock ray support after a complete PNG was tested.
                nonlocal reference_reach
                try:
                    baked = bake_albedo(
                        output_path, source_path=image, target_points=correspondence.target.triangle_points,
                        target_uvs=target_uvs, target_faces=range(len(old_layout.owners)),
                        source_uvs=source_uvs, source_hit=projection.one, color_space=color_space,
                        resolution=resolution, padding=padding, wrap=wrap, max_distance=max_distance,
                        batch_hit=projection.many, checkpoint=checkpoint, source_ray_readback=source_readback,
                        isolated_tiles=tiles if density_retry else None,
                        verified_atlas=keep_verified if density_retry else None,
                        review_atlas=retain_review if density_retry and review_sink else None,
                    )
                except IndependentSourcePaintRejected:
                    reference_reach = source_readback.reach
                    raise
                baked["source_side_raster_samples_corrected"] = projection.corrected
                baked["source_side_raster_samples_reanchored"] = projection.coherent_corrected
                baked["source_side_raster_samples_preserved_nearer_interior"] = projection.near_interior_preserved
                baked["source_side_raster_samples_without_nearby_match"] = projection.unresolved
                baked["source_side_min_facing_dot"] = projection._MIN_FACING_DOT
                if directional:
                    baked["directional_raster_samples"] = projection.directional_corrected
                    baked["directional_raster_samples_changed_source_triangle"] = projection.directional_changed_triangle
                return baked

            return (bake_projection(True) if density_retry
                    else _bake_with_directional_retry(bake_projection, checkpoint))

        native_atlas_limit = None
        atlas_method = "native_auto_projection_and_intersection_layout"
        tiles = None
        try:
            try:
                report = bake_atlas()
            except _AtlasLayoutRejected as error:
                native_atlas_limit = str(error)
                if checkpoint:
                    checkpoint("Packing isolated polygon charts for an overlap-free paint atlas…")
                scores = _face_colour_detail(correspondence, source_uvs, image, color_space, wrap,
                                             max_distance, checkpoint)
                tiles = _detail_tiles(scores, resolution, padding)
                assign_isolated_charts(tiles)
                atlas_method = "isolated_polygon_charts"
                report = bake_atlas()
        except IndependentSourcePaintRejected as error:
            rows = error.measurement.get("paint_error_faces")
            if not rows:
                raise
            scores = [0.] * len(old_layout.polygons)
            for row in rows:
                scores[row["target_face"]] = row["error_8bit"]
            previous_sizes = None
            if atlas_method == "isolated_polygon_charts":
                previous_sizes = ([tile[2] for tile in tiles] if tiles is not None
                                  else [resolution // ceil(sqrt(len(scores)))] * len(scores))
            tiles = _paint_retry_tiles(scores, resolution, padding, paint_p95, paint_peak,
                                       previous_sizes=previous_sizes)
            if not tiles:
                raise
            if checkpoint:
                checkpoint("Repacking paint charts with greater density around measured errors…")
            assign_isolated_charts(tiles)
            retry = {"initial_measurement": error.measurement.copy()}
            try:
                report = bake_atlas(density_retry=True, preceding_error=error.measurement)
            except IndependentSourcePaintRejected as rebaked:
                if _paint_error_ratio(error.measurement) <= _paint_error_ratio(rebaked.measurement):
                    error.measurement["density_retry"] = {
                        "status": "rejected", "reported_layout": "initial",
                        "other_layout_measurement": rebaked.measurement.copy(),
                    }
                    raise error from None
                rebaked.measurement["density_retry"] = {
                    "status": "rejected", "reported_layout": "repacked", **retry,
                }
                raise rebaked from None
            report["density_retry"] = {"status": "verified", **retry}
            atlas_method = "isolated_polygon_charts_with_measured_density"
        report["atlas_method"] = atlas_method
        if native_atlas_limit:
            report["native_atlas_limit"] = native_atlas_limit
        if tiles:
            sizes = tuple(tile[2] - 2 * (padding + 1) for tile in tiles)
            report["isolated_chart_size_px"] = [min(sizes), max(sizes)]
            report["isolated_charts_with_extra_density"] = sum(size > min(sizes) for size in sizes)
        report.update(_attach_maya_albedo(
            result, shader, attribute, shader_output, report["texture"], uv_set, color_space, nodes, passthrough))
        result.setCurrentUVSetName(uv_set)
        report["source_texture"] = str(image)
        report["source_uv_set"] = source_uv
        report["scope"] = "Direct 8-bit RGB image albedo sampled on the neutral source surface."
        report["created_nodes"] = nodes
        return report
    except Exception:
        try:
            rollback_bake({**(report or {}), "created_nodes": nodes})
        finally:
            if nodes:
                _restore_materials(cmds, shape, original_groups)
            result.syncObject()
            if uv_set in result.getUVSetNames():
                if original_uv:
                    result.setCurrentUVSetName(original_uv)
                cmds.polyUVSet(shape, delete=True, uvSet=uv_set)
        raise
