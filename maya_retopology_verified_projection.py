"""Verify nearest native-triangle seeds using the enrolled double-precision geometry."""

from math import ulp


def _distance_squared(point, bounds):
    dx = max(bounds[0] - point[0], point[0] - bounds[3], 0.)
    dy = max(bounds[1] - point[1], point[1] - bounds[4], 0.)
    dz = max(bounds[2] - point[2], point[2] - bounds[5], 0.)
    return dx * dx + dy * dy + dz * dz


class TriangleAabbIndex:
    """Keep original triangle indices, partitioned within one indexed sheet."""

    def __init__(self, triangles, indices):
        self.bounds = {}
        for index in indices:
            x, y, z = zip(*triangles[index])
            self.bounds[index] = min(x), min(y), min(z), max(x), max(y), max(z)
        self.root = self._build(list(self.bounds))

    def _build(self, indices):
        lx, ly, lz, hx, hy, hz = zip(*(self.bounds[index] for index in indices))
        bounds = min(lx), min(ly), min(lz), max(hx), max(hy), max(hz)
        if len(indices) <= 8:
            return bounds, tuple(indices), ()
        axis = max(range(3), key=lambda axis: bounds[axis + 3] - bounds[axis])
        indices.sort(key=lambda index: self.bounds[index][axis] + self.bounds[index][axis + 3])
        middle = len(indices) // 2
        return bounds, (), (self._build(indices[:middle]), self._build(indices[middle:]))

    def refine(self, point, seed, project):
        """Return (triangle, weights, distance), retaining the seeded triangle on ties."""
        best = seed
        if best[2] == 0.:
            return best
        # World-space rounding can give two projections on one shared edge
        # slightly different distances. Keep the seeded owner at that scale.
        slack = 4 * max(ulp(value) for value in (*point, best[2]))
        radius = best[2] + slack
        limit = radius * radius
        pending = [(0., self.root)]
        while pending:
            lower, (_, indices, children) = pending.pop()
            if lower > limit:
                continue
            if children:
                first, second = children
                first_distance = _distance_squared(point, first[0])
                second_distance = _distance_squared(point, second[0])
                if first_distance <= second_distance:
                    pending.extend(((second_distance, second), (first_distance, first)))
                else:
                    pending.extend(((first_distance, first), (second_distance, second)))
            for index in indices:
                if index == seed[0] or _distance_squared(point, self.bounds[index]) > limit:
                    continue
                candidate = project(point, index)
                if candidate[2] + slack < seed[2] and (candidate[2], index) < (best[2], best[0]):
                    best = candidate
                    radius = best[2] + slack
                    limit = radius * radius
        return best
