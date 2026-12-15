"""Paced 30 Hz runs of several streaming configurations, interleaved and repeated.

All configurations share one loaded model and one process. Each repeat runs every
configuration once, so slow drift (temperature, background programs) does not fall
on a single configuration. GT is read after each run, for evaluation only.
"""
import argparse
import json
import os
import platform
import sys
from datetime import datetime, timezone
from pathlib import Path
from time import perf_counter

os.environ.setdefault("DA3_LOG_LEVEL", "WARN")

import cv2
import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from rt_mapping.adapters.da3_metric import Da3MetricAdapter, Da3MetricConfig
from rt_mapping.evaluation.map_geometry import evaluate_map
from rt_mapping.evaluation.trajectory import read_tum_trajectory, trajectory_metrics
from rt_mapping.fusion.packed import PackedVoxelFusion
from rt_mapping.fusion.voxel import VoxelFusion
from rt_mapping.live.mapping import ColorMapSink
from rt_mapping.live.sources import load_tum, reference_cloud
from rt_mapping.streaming import replay

# fusion: "reference" = VoxelFusion as in the preview script, "packed" = same work with
# PackedVoxelFusion, "color" = the demo sink (packed, plus RGB per voxel).
BASE = dict(fusion="reference", stride=4, interval=6, voxel_size_m=0.02, serial=False)
CONFIGS = {
    "serial": dict(serial=True),
    "background": {},
    "packed": dict(fusion="packed"),
    "demo": dict(fusion="color", voxel_size_m=0.01),
    "stride1_reference": dict(stride=1),
    "stride1_packed": dict(stride=1, fusion="packed"),
    "stride8": dict(stride=8),
    "interval3": dict(interval=3, fusion="packed"),
    "interval12": dict(interval=12, fusion="packed"),
    "demo_interval3": dict(fusion="color", voxel_size_m=0.01, interval=3),
}


class Timed:
    def __init__(self, fusion):
        self.fusion, self.ms = fusion, []

    def add(self, points):
        started = perf_counter()
        self.fusion.add(points)
        self.ms.append((perf_counter() - started) * 1000)


def run_once(settings, frames, folder, adapter, reference, gt):
    import psutil
    import torch

    def read_gray(frame):
        return cv2.imread(str(folder / frame.image_path), cv2.IMREAD_GRAYSCALE)

    def read_rgb(frame):
        return cv2.imread(str(folder / frame.image_path), cv2.IMREAD_COLOR)[:, :, ::-1]

    cv2.setRNGSeed(0)
    torch.cuda.reset_peak_memory_stats()
    model = adapter
    if settings["fusion"] == "color":
        model = fusion = ColorMapSink(adapter, read_rgb, stride=settings["stride"],
                                      voxel_size_m=settings["voxel_size_m"])
        store, times = fusion.map, fusion.fusion_ms
    else:
        kind = PackedVoxelFusion if settings["fusion"] == "packed" else VoxelFusion
        store = kind(settings["voxel_size_m"])
        fusion = Timed(store)
        times = fusion.ms
    rows, updates, _, elapsed = replay(frames, read_gray, model, fusion, interval=settings["interval"],
                                       stride=settings["stride"], serial=settings["serial"])
    points = store.cloud()[0]
    valid = [r for r in rows if r["T_wc"] is not None]
    latency = [r["latency_ms"] for r in rows]
    ready = [u["ready_ms"] for u in updates]
    result = dict(
        frames=len(rows), posed=len(valid), lost=len(rows) - len(valid),
        timely=sum(r["latency_ms"] <= 1000 / 30 for r in valid),
        p50_ms=float(np.median(latency)), p95_ms=float(np.percentile(latency, 95)),
        updates=len(updates), update_hz=len(updates) / elapsed,
        update_p95_ms=float(np.percentile(ready, 95)) if ready else None,
        fusion_median_ms=float(np.median(times[1:])) if len(times) > 1 else None,
        voxels=len(points), gpu_peak_gib=torch.cuda.max_memory_allocated() / 2**30,
        rss_gib=psutil.Process().memory_info().rss / 2**30)
    trajectory = trajectory_metrics([r["timestamp_s"] for r in valid], [r["T_wc"] for r in valid], *gt)
    transform = trajectory["evaluation_transform"]
    if transform["scale"] != 1:
        raise ValueError("expected SE(3) alignment without scale")
    aligned = points @ np.array(transform["R"]).T + transform["t"]
    metrics = evaluate_map(aligned, reference)
    result.update(ate_rmse_m=trajectory["ate_rmse_m"], chamfer_l1_m=metrics["chamfer_l1_m"],
                  fscore_5cm=metrics["fscores"][1]["fscore"])
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sequence", choices=("xyz", "desk"), default="xyz")
    parser.add_argument("--count", type=int, default=200)
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--configs", nargs="+", choices=CONFIGS, default=list(CONFIGS))
    parser.add_argument("--process-res", type=int, default=280)
    parser.add_argument("--out", type=Path, required=True, help="new JSON file")
    args = parser.parse_args()
    if args.out.exists():
        parser.error("--out must be a new file")
    if args.repeats < 1 or args.count < 2:
        parser.error("need at least one repeat and two frames")
    cv2.setNumThreads(4)

    folder, items = load_tum(ROOT, args.sequence)
    items = items[:args.count]
    frames = [x.frame for x in items]
    gt = read_tum_trajectory(folder / "groundtruth.txt")
    reference = reference_cloud(folder, items[::6], *gt)
    adapter = Da3MetricAdapter(
        Da3MetricConfig(process_res=args.process_res, cache_dir=ROOT / "checkpoints/huggingface"), folder)
    adapter.predict(frames[0])  # warm-up, not recorded

    runs = []
    for repeat in range(1, args.repeats + 1):
        for name in args.configs:
            settings = BASE | CONFIGS[name]
            result = run_once(settings, frames, folder, adapter, reference, gt)
            runs.append(dict(config=name, repeat=repeat, settings=settings, **result))
            print(f"{repeat} {name:18s} timely {result['timely']}/{result['frames']} lost {result['lost']:3d} "
                  f"p95 {result['p95_ms']:6.1f} update_p95 {result['update_p95_ms']:6.1f} "
                  f"fusion {result['fusion_median_ms']:5.1f} ms F5 {result['fscore_5cm']:.3f}", flush=True)

    description = adapter.describe()
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(dict(
        created_utc=datetime.now(timezone.utc).isoformat(timespec="seconds"), sequence=args.sequence,
        count=len(frames), process_res=args.process_res, gpu=description["gpu"],
        cpu=platform.processor(), environment=description["environment"], runs=runs),
        indent=2, allow_nan=False) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
