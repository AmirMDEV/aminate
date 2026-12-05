"""Stable quad sectors for an authored triangle or Maya-native quad split."""

from collections import defaultdict
from dataclasses import dataclass
from functools import cached_property
from math import isfinite
from types import MappingProxyType


def _edge(a, b):
    return (a, b) if a < b else (b, a)


def _triangle_key(triangle):
    tri = tuple(triangle)
    if len(tri) != 3:
        raise ValueError("Every native tile must have three corners.")
    start = tri.index(min(tri))
    return tri[start:] + tri[:start]


def _native_key(triangles):
    return tuple(sorted(map(_triangle_key, triangles)))


def _splits(face):
    if len(face) == 3:
        return ((_native_key((face,)), (0, 1, 2)),)
    a, b, c, d = face
    return (
        (_native_key(((a, b, c), (a, c, d))), (0, 2)),
        (_native_key(((a, b, d), (b, c, d))), (1, 3)),
    )


def _coordinate_rows(values, count, dimension):
    rows = tuple(tuple(p) for p in values)
    if len(rows) != count or any(len(p) != dimension or not all(map(isfinite, p)) for p in rows):
        raise ValueError("The evaluated coordinates must match the source layout.")
    return rows


def _midpoint(a, b):
    return tuple((x + y) * .5 for x, y in zip(a, b))


def _centre(points, vertices):
    if len(vertices) == 2:
        a, b = vertices
        return _midpoint(points[a], points[b])
    a, b, c = vertices
    return tuple((x + y + z) / 3 for x, y, z in zip(points[a], points[b], points[c]))


@dataclass(frozen=True)
class _UVLayout:
    coordinate_count: int
    old_faces: tuple
    edge_midpoints: tuple
    centre_faces: tuple
    faces: tuple

    def evaluate(self, coordinates, centre_corners):
        old = _coordinate_rows(coordinates, self.coordinate_count, 2)
        mids = tuple(_midpoint(old[a], old[b]) for a, b in self.edge_midpoints)
        centres = tuple(
            _centre(old, tuple(self.old_faces[f][corner] for corner in centre_corners[f]))
            for f in self.centre_faces
        )
        return old + mids + centres


@dataclass(frozen=True)
class SectorFrame:
    layout: "SectorLayout"
    points: tuple
    uv_coordinates: MappingProxyType
    centre_corners: tuple

    @cached_property
    def vertex_sources(self):
        """Source vertex weights for the appended edge and face samples."""
        layout = self.layout
        result = {index: ((a, .5), (b, .5)) for (a, b), index in layout.edge_midpoints.items()}
        for face, index, corners in zip(layout.faces, layout.face_centres, self.centre_corners):
            weight = 1 / len(corners)
            result[index] = tuple((face[c], weight) for c in corners)
        return MappingProxyType(result)

    @cached_property
    def corner_sources(self):
        """Source-face and local corner weights, including each side of a seam."""
        sources = []
        for f, (face, centre) in enumerate(zip(self.layout.faces, self.centre_corners)):
            count = len(face)
            at_centre = (f, tuple(1 / len(centre) if k in centre else 0. for k in range(count)))
            at_vertex = tuple((f, tuple(float(c == k) for k in range(count))) for c in range(count))
            at_edge = tuple((f, tuple(.5 if k in (c, (c + 1) % count) else 0. for k in range(count)))
                            for c in range(count))
            sources.extend((f, (at_vertex[c], at_edge[c], at_centre, at_edge[c - 1])) for c in range(count))
        return tuple(sources)


@dataclass(frozen=True)
class SectorLayout:
    vertex_count: int
    faces: tuple
    quads: tuple
    face_sources: tuple
    native_triangles: tuple
    edge_midpoints: MappingProxyType
    face_centres: tuple
    uv_faces: MappingProxyType
    _native_options: tuple
    _uv_layouts: MappingProxyType

    def evaluate(self, points, native_triangles_by_face, uv_coordinates):
        """Use the evaluated native splits to locate centre samples each frame."""
        points = _coordinate_rows(points, self.vertex_count, 3)
        if len(native_triangles_by_face) != len(self.faces) or uv_coordinates.keys() != self.uv_faces.keys():
            raise ValueError("The evaluated face and UV sets must match the source layout.")
        centre_corners = []
        for native, options in zip(native_triangles_by_face, self._native_options):
            key = _native_key(native)
            for candidate, corners in options:
                if key == candidate:
                    centre_corners.append(corners)
                    break
            else:
                raise ValueError("The evaluated native triangles changed face topology or winding.")
        mids = tuple(_midpoint(points[a], points[b]) for a, b in self.edge_midpoints)
        centres = tuple(_centre(points, tuple(face[c] for c in corners))
                        for face, corners in zip(self.faces, centre_corners))
        corners = tuple(centre_corners)
        texcoords = {name: layout.evaluate(uv_coordinates[name], corners)
                     for name, layout in self._uv_layouts.items()}
        return SectorFrame(self, points + mids + centres, MappingProxyType(texcoords), corners)


def _build_uv_layout(faces, layout, count):
    old_faces = tuple(tuple(row) for row in layout)
    if len(old_faces) != len(faces):
        raise ValueError("Every UV set must describe every source face.")
    if any(row and len(row) != len(face) for row, face in zip(old_faces, faces)):
        raise ValueError("A source face must be mapped at every corner or left unmapped.")
    if any(not isinstance(v, int) or v < 0 for row in old_faces for v in row):
        raise ValueError("UV corner IDs must be nonnegative integers.")
    needed = max((v for row in old_faces for v in row), default=-1) + 1
    count = needed if count is None else count
    if not isinstance(count, int) or count < needed:
        raise ValueError("UV corner IDs must be within their source coordinate array.")

    midpoint_ids = {}
    by_face, centres = [], []
    for f, (face, uv_ids) in enumerate(zip(faces, old_faces)):
        edges = []
        if uv_ids:
            centres.append(f)
            for i, (a, b) in enumerate(zip(face, face[1:] + face[:1])):
                x, y = uv_ids[i], uv_ids[(i + 1) % len(uv_ids)]
                key = (a, b, x, y) if a < b else (b, a, y, x)
                edges.append(midpoint_ids.setdefault(key, count + len(midpoint_ids)))
        by_face.append(tuple(edges))

    centre_ids = {f: count + len(midpoint_ids) + i for i, f in enumerate(centres)}
    quads = []
    for f, (face, uv_ids, mids) in enumerate(zip(faces, old_faces, by_face)):
        if uv_ids:
            quads.extend((uv, mids[c], centre_ids[f], mids[c - 1]) for c, uv in enumerate(uv_ids))
        else:
            quads.extend(((),) * len(face))
    return _UVLayout(count, old_faces, tuple((a, b) for _, _, a, b in midpoint_ids),
                     tuple(centres), tuple(quads))


def build_sector_layout(faces, uv_layouts, *, vertex_count=None, uv_counts=None):
    """Build immutable mixed-face sectors, keeping source vertex and UV ID prefixes."""
    faces = tuple(tuple(face) for face in faces)
    if not faces or any(len(face) not in (3, 4) or len(set(face)) != len(face) for face in faces):
        raise ValueError("Sector layout requires simple triangles and quads.")
    if any(not isinstance(v, int) or v < 0 for face in faces for v in face):
        raise ValueError("Source vertex IDs must be nonnegative integers.")
    needed = max(v for face in faces for v in face) + 1
    vertex_count = needed if vertex_count is None else vertex_count
    if not isinstance(vertex_count, int) or vertex_count < needed:
        raise ValueError("Face corners must be within the source vertex array.")
    uv_counts = {} if uv_counts is None else uv_counts
    if not uv_counts.keys() <= uv_layouts.keys():
        raise ValueError("UV coordinate counts refer to an unknown source set.")

    uses = defaultdict(list)
    incident = defaultdict(lambda: defaultdict(list))
    face_edges = []
    for f, face in enumerate(faces):
        edges = []
        for i, (a, b) in enumerate(zip(face, face[1:] + face[:1])):
            key = _edge(a, b)
            uses[key].append((a, b))
            incident[a][key].append(f)
            incident[a][_edge(a, face[i - 1])].append(f)
            edges.append(key)
        face_edges.append(tuple(edges))
    if any(len(sides) > 2 or (len(sides) == 2 and sides[0] != sides[1][::-1]) for sides in uses.values()):
        raise ValueError("Source edges must have consistent winding and at most two sides.")
    for links in incident.values():
        # Manifold vertices have one connected fan. An untouched isolated point
        # belongs to the stable source prefix and requires no sectors.
        neighbors = defaultdict(list)
        for sides in links.values():
            for f in sides:
                neighbors[f].extend(sides)
        first = next(iter(neighbors))
        seen, pending = {first}, [first]
        for f in pending:
            for other in neighbors[f]:
                if other not in seen:
                    seen.add(other)
                    pending.append(other)
        if len(seen) != len(neighbors):
            raise ValueError("Source vertices must have a single manifold fan.")

    midpoint_ids = {edge: vertex_count + i for i, edge in enumerate(uses)}
    centre_start = vertex_count + len(midpoint_ids)
    centres = tuple(range(centre_start, centre_start + len(faces)))
    quads, face_sources = [], []
    for f, (face, edges) in enumerate(zip(faces, face_edges)):
        face_sources.extend((f,) * len(face))
        quads.extend((v, midpoint_ids[edges[c]], centres[f], midpoint_ids[edges[c - 1]])
                     for c, v in enumerate(face))
    native = tuple(((a, b, c), (a, c, d)) for a, b, c, d in quads)
    uv = {name: _build_uv_layout(faces, data, uv_counts.get(name)) for name, data in uv_layouts.items()}
    return SectorLayout(
        vertex_count, faces, tuple(quads), tuple(face_sources), native, MappingProxyType(midpoint_ids), centres,
        MappingProxyType({name: layout.faces for name, layout in uv.items()}),
        tuple(_splits(face) for face in faces), MappingProxyType(uv),
    )
