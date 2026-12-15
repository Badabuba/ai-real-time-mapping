"""VoxelFusion against PackedVoxelFusion on the same recorded depth keyframes.

Time covers one fusion add() per keyframe (back-projection excluded). The two maps
must be identical, otherwise the script fails. Memory is what tracemalloc sees as
allocated by each finished map.
"""
import argparse
import json
import platform
import sys
import tracemalloc
from pathlib import Path
from time import perf_counter

import cv2
import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

from rt_mapping.fusion.packed import PackedVoxelFusion
from rt_mapping.fusion.voxel import VoxelFusion, depth_points
from rt_mapping.live.sources import load_tum
from sweep_mapping import record


def timed_build(kind, batches, voxel_size):
    fusion, times = kind(voxel_size), []
    for points in batches:
        started = perf_counter()
        fusion.add(points)
        times.append((perf_counter() - started) * 1000)
    return fusion, times


def map_bytes(kind, batches, voxel_size):
    tracemalloc.start()
    fusion, _ = timed_build(kind, batches, voxel_size)
    used = tracemalloc.get_traced_memory()[0]
    tracemalloc.stop()
    del fusion
    return used


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--count", type=int, default=200)
    parser.add_argument("--process-res", type=int, default=280)
    parser.add_argument("--repeats", type=int, default=5)
    parser.add_argument("--out", type=Path, required=True, help="new JSON file")
    args = parser.parse_args()
    if args.out.exists():
        parser.error("--out must be a new file")
    cv2.setNumThreads(4)
    cv2.setRNGSeed(0)
    folder, items = load_tum(ROOT, "xyz")
    predictions, poses, keyframes, _ = record(
        [x.frame for x in items[:args.count]], folder, args.process_res, 6)

    results = []
    for stride, voxel_size in ((4, 0.02), (2, 0.02), (1, 0.02), (4, 0.01), (2, 0.01)):
        batches = [depth_points(predictions[k], poses[k], pixel_stride=stride) for k in keyframes]
        row = dict(stride=stride, voxel_size_m=voxel_size, keyframes=len(batches),
                   median_points_per_keyframe=int(np.median([len(b) for b in batches])))
        maps = {}
        for name, kind in (("reference", VoxelFusion), ("packed", PackedVoxelFusion)):
            times = []
            for _ in range(args.repeats):
                maps[name], run = timed_build(kind, batches, voxel_size)
                times.extend(run)
            row[name] = dict(median_ms=float(np.median(times)), p95_ms=float(np.percentile(times, 95)),
                             map_mib=map_bytes(kind, batches, voxel_size) / 2**20)
        expected, actual = maps["reference"].cloud(), maps["packed"].cloud()
        if not (np.array_equal(expected[0], actual[0]) and np.array_equal(expected[1], actual[1])):
            raise AssertionError(f"maps differ at stride {stride}, voxel {voxel_size}")
        row.update(identical_output=True, voxels=len(actual[0]),
                   speedup=row["reference"]["median_ms"] / row["packed"]["median_ms"])
        results.append(row)
        print(f"stride {stride} voxel {voxel_size}: {row['reference']['median_ms']:.2f} -> "
              f"{row['packed']['median_ms']:.2f} ms ({row['speedup']:.1f}x), {row['voxels']} voxels")

    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(dict(
        sequence="tum fr1/xyz", frames=args.count, process_res=args.process_res, repeats=args.repeats,
        cpu=platform.processor(), python=platform.python_version(), numpy=np.__version__,
        results=results), indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
