"""Coloured map that plugs into streaming.replay as both its adapter and its fusion.

replay() calls adapter.predict(frame) and then fusion.add(points) for the same
frame on its single depth worker. ColorMapSink keeps the prediction from the first
call to colour and filter the points of the second. The tracker sees the unchanged
prediction, so map settings here do not change which corners it uses.
"""
from __future__ import annotations

from time import perf_counter

import numpy as np

from rt_mapping.fusion.packed import PackedVoxelFusion

# The same depth range as the defaults of rt_mapping.fusion.voxel.depth_points.
MIN_DEPTH_M, MAX_DEPTH_M = 0.1, 8.0


def sampled_pixels(prediction, stride):
    """(v, u) of the pixels depth_points() keeps at its default depth range, same order."""
    mask = prediction.valid_mask & (prediction.depth_m >= MIN_DEPTH_M) & (prediction.depth_m <= MAX_DEPTH_M)
    v, u = np.nonzero(mask[::stride, ::stride])
    return v * stride, u * stride


def depth_edge_keep(depth, threshold):
    """False where depth jumps to a 4-neighbour by more than threshold * depth.

    Such pixels sit between a near and a far surface and back-project into free space.
    """
    jump = np.zeros(depth.shape, dtype=np.float32)
    horizontal = np.abs(np.diff(depth, axis=1))
    vertical = np.abs(np.diff(depth, axis=0))
    jump[:, 1:] = horizontal
    np.maximum(jump[:, :-1], horizontal, out=jump[:, :-1])
    np.maximum(jump[1:], vertical, out=jump[1:])
    np.maximum(jump[:-1], vertical, out=jump[:-1])
    return jump <= threshold * depth


class ColorMapSink:
    """adapter + fusion pair for replay(); on_update runs on the depth worker thread."""

    def __init__(self, adapter, read_rgb, *, stride=2, voxel_size_m=0.02,
                 edge_threshold=None, on_update=None):
        if edge_threshold is not None and not edge_threshold > 0:
            raise ValueError("edge threshold must be positive")
        self.adapter, self.read_rgb = adapter, read_rgb
        self.stride, self.edge_threshold = stride, edge_threshold
        self.map = PackedVoxelFusion(voxel_size_m)
        self.on_update = on_update
        self.fusion_ms = []
        self._pending = None

    def predict(self, frame):
        prediction = self.adapter.predict(frame)
        self._pending = (frame, prediction)
        return prediction

    def add(self, points):
        if self._pending is None:
            raise RuntimeError("add() needs the prediction of the same frame")
        (frame, prediction), self._pending = self._pending, None
        started = perf_counter()
        v, u = sampled_pixels(prediction, self.stride)
        if len(v) != len(points):
            raise ValueError("points do not match the sampled depth pixels; check stride and depth range")
        rgb = self.read_rgb(frame)
        height, width = prediction.depth_m.shape
        # Nearest raw pixel under each processed-grid pixel centre.
        rows = ((v + 0.5) * rgb.shape[0] / height).astype(int)
        columns = ((u + 0.5) * rgb.shape[1] / width).astype(int)
        colors = rgb[rows, columns]
        if self.edge_threshold is not None:
            keep = depth_edge_keep(prediction.depth_m, self.edge_threshold)[v, u]
            points, colors = points[keep], colors[keep]
        slots = self.map.add(points, colors)
        self.fusion_ms.append((perf_counter() - started) * 1000)
        if self.on_update is not None:
            self.on_update(frame, prediction, slots)
