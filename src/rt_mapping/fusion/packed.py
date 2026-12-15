"""Array-backed voxel fusion with the same output as VoxelFusion, plus optional colour.

VoxelFusion keeps one Python object per voxel, so its update cost grows with the
number of touched voxels. Here the three integer voxel coordinates are packed into
one int64 and all accumulation is done by NumPy on arrays sorted by that key.
Points and counts are identical to VoxelFusion, including order. VoxelFusion stays
the reference implementation for the offline pipeline.
"""
from __future__ import annotations

import numpy as np

from rt_mapping.alignment.estimators import AlignmentError

_BITS = 21
_OFFSET = 1 << (_BITS - 1)


class PackedVoxelFusion:
    def __init__(self, voxel_size_m=0.02, max_voxels=2_000_000):
        if not np.isfinite(voxel_size_m) or voxel_size_m <= 0:
            raise ValueError("voxel size must be finite and positive")
        if type(max_voxels) is not int or max_voxels < 1:
            raise ValueError("max_voxels must be a positive integer")
        self.voxel_size_m, self.max_voxels = float(voxel_size_m), max_voxels
        self.input_points = 0
        self._keys = np.empty(0, np.int64)  # sorted voxel keys
        self._slot = np.empty(0, np.int64)  # row in the accumulators, same order as _keys
        self._sums = np.empty((0, 3))
        self._rgb = np.empty((0, 3))
        self._counts = np.empty(0, np.int64)

    def __len__(self):
        return len(self._keys)

    @property
    def nbytes(self):
        """Bytes held by the map arrays, including spare capacity."""
        return sum(a.nbytes for a in (self._keys, self._slot, self._sums, self._rgb, self._counts))

    def _reserve(self, size):
        capacity = len(self._counts)
        if size <= capacity:
            return
        extra = max(size, 2 * capacity, 1024) - capacity
        self._sums = np.concatenate((self._sums, np.zeros((extra, 3))))
        self._rgb = np.concatenate((self._rgb, np.zeros((extra, 3))))
        self._counts = np.concatenate((self._counts, np.zeros(extra, np.int64)))

    def add(self, points, colors=None):
        """Accumulate points; return the stable slot ids of the voxels that changed."""
        points = np.asarray(points, dtype=float)
        if points.ndim != 2 or points.shape[1] != 3 or not np.isfinite(points).all():
            raise ValueError("points must be finite (N, 3)")
        if colors is not None:
            colors = np.asarray(colors, dtype=float)
            if colors.shape != points.shape:
                raise ValueError("colors must match points (N, 3)")
        if not len(points):
            return np.empty(0, np.int64)
        scaled = np.floor(points / self.voxel_size_m)
        if not np.isfinite(scaled).all() or np.any(np.abs(scaled) >= _OFFSET):
            raise ValueError(f"voxel coordinates exceed +/-{_OFFSET} cells")
        cells = scaled.astype(np.int64) + _OFFSET
        packed = (cells[:, 0] << (2 * _BITS)) | (cells[:, 1] << _BITS) | cells[:, 2]
        keys, inverse, counts = np.unique(packed, return_inverse=True, return_counts=True)

        position = np.searchsorted(self._keys, keys)
        found = np.zeros(len(keys), bool)
        inside = position < len(self._keys)
        found[inside] = self._keys[position[inside]] == keys[inside]
        fresh = int((~found).sum())
        total = len(self._keys) + fresh
        if total > self.max_voxels:
            raise AlignmentError("map_capacity_exceeded", "voxel limit exceeded; increase size/limit explicitly")

        slots = np.empty(len(keys), np.int64)
        slots[found] = self._slot[position[found]]
        slots[~found] = np.arange(len(self._keys), total)
        self._reserve(total)
        for axis in range(3):
            self._sums[slots, axis] += np.bincount(inverse, weights=points[:, axis], minlength=len(keys))
            if colors is not None:
                self._rgb[slots, axis] += np.bincount(inverse, weights=colors[:, axis], minlength=len(keys))
        self._counts[slots] += counts
        if fresh:
            self._keys = np.insert(self._keys, position[~found], keys[~found])
            self._slot = np.insert(self._slot, position[~found], slots[~found])
        self.input_points += len(points)
        return slots

    def voxels(self, slots):
        """Centroids, mean colours and observation counts for the given slot ids."""
        counts = self._counts[slots]
        return self._sums[slots] / counts[:, None], self._rgb[slots] / counts[:, None], counts

    def cloud(self, min_observations=1):
        if type(min_observations) is not int or min_observations < 1:
            raise ValueError("min_observations must be a positive integer")
        order = self._slot[self._counts[self._slot] >= min_observations]
        points, _, counts = self.voxels(order)
        return points, counts

    def colored_cloud(self, min_observations=1):
        order = self._slot[self._counts[self._slot] >= min_observations]
        points, colors, _ = self.voxels(order)
        return points, np.clip(np.rint(colors), 0, 255).astype(np.uint8)
