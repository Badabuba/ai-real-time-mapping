"""Paced 30 Hz comparison of tracker presets with the real DA3 depth worker.

One loaded model, identical inputs, presets interleaved inside every repeat so slow drift
(temperature, background programs) does not fall on a single configuration. GT is read after
each run, for evaluation only. Development sequences only (fr1/xyz, fr1/desk).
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

from rt_mapping.evaluation.map_geometry import evaluate_map
from rt_mapping.evaluation.trajectory import read_tum_trajectory, trajectory_metrics
from rt_mapping.fusion.voxel import VoxelFusion
from rt_mapping.streaming import replay
from rt_mapping.tracking import PRESETS, make_tracker
from rt_mapping.tracking_eval import ResourceMonitor, load_tum, loss_statistics, reference_cloud

SEQUENCES = {"xyz200": ("xyz", 200), "xyz792": ("xyz", 792), "desk": ("desk", 573)}
CODES = {None: "-", "direct": "d", "retry": "r", "chain": "c", "reloc": "x"}


def run_once(preset, interval, frames, folder, adapter, reference, gt):
    import torch

    def read_gray(frame):
        return cv2.imread(str(folder / frame.image_path), cv2.IMREAD_GRAYSCALE)

    cv2.setRNGSeed(0)
    torch.cuda.reset_peak_memory_stats()
    tracker = None if preset == "legacy" else make_tracker(preset)
    fusion = VoxelFusion(0.02)
    with ResourceMonitor() as monitor:
        rows, updates, _, elapsed = replay(frames, read_gray, adapter, fusion, interval=interval, stride=4,
                                           tracker=tracker)
    resources = monitor.summary()
    resources["gpu_peak_alloc_gib"] = torch.cuda.max_memory_allocated() / 2**30
    valid = [r for r in rows if r["T_wc"] is not None]
    latency = np.array([r["latency_ms"] for r in rows])
    ready = [u["ready_ms"] for u in updates]
    stats = loss_statistics([r["T_wc"] is not None for r in rows])
    result = dict(
        preset=preset, interval=interval, **{k: stats[k] for k in (
            "frames", "posed", "lost", "loss_runs", "longest_loss", "recovered_runs", "unrecovered_runs",
            "recovery_rate", "median_recovery_frames")},
        loss_runs_detail=stats["runs"],
        timely=sum(r["latency_ms"] <= 1000 / 30 for r in valid),
        p50_ms=float(np.median(latency)), p95_ms=float(np.percentile(latency, 95)),
        max_ms=float(latency.max()), updates=len(updates),
        update_p95_ms=float(np.percentile(ready, 95)) if ready else None, elapsed_s=elapsed,
        track_ms_median=None, resources=resources, voxels=None)
    if tracker is not None:
        t = np.array([h["ms"] for h in tracker.history])
        result["track_ms_median"], result["track_ms_p95"] = float(np.median(t)), float(np.percentile(t, 95))
        paths = {h["frame_id"]: h.get("path") for h in tracker.history}
        result["paths"] = "".join(CODES[paths.get(r["frame_id"])] for r in rows)
    result["inliers"] = [r["inliers"] for r in rows]
    result["latency_ms"] = [round(x, 2) for x in latency.tolist()]
    result["references"] = [r["reference"] for r in rows]
    points = fusion.cloud()[0]
    result["voxels"] = len(points)
    try:
        trajectory = trajectory_metrics([r["timestamp_s"] for r in valid], [r["T_wc"] for r in valid], *gt)
    except ValueError as exc:
        result["trajectory_error"] = str(exc)
        return result
    transform = trajectory["evaluation_transform"]
    if transform["scale"] != 1:
        raise ValueError("expected SE(3) alignment without scale")
    result.update({k: trajectory[k] for k in ("matched_poses", "ate_rmse_m", "ate_median_m",
                                              "rpe_translation_rmse_m", "rpe_rotation_rmse_deg")})
    aligned = points @ np.array(transform["R"]).T + transform["t"]
    metrics = evaluate_map(aligned, reference)
    result.update(chamfer_l1_m=metrics["chamfer_l1_m"], fscore_5cm=metrics["fscores"][1]["fscore"])
    return result


def main():
    from rt_mapping.adapters.da3_metric import Da3MetricAdapter, Da3MetricConfig

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sequence", choices=SEQUENCES, required=True)
    parser.add_argument("--presets", nargs="+", choices=["legacy", *sorted(PRESETS)], default=["legacy"])
    parser.add_argument("--intervals", nargs="+", type=int, default=[6])
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--process-res", type=int, default=280)
    parser.add_argument("--out", type=Path, required=True, help="new JSON file")
    args = parser.parse_args()
    if args.out.exists():
        parser.error("--out must be a new file")
    cv2.setNumThreads(4)
    sequence, count = SEQUENCES[args.sequence]
    folder, items = load_tum(ROOT, sequence)
    items = items[:count]
    frames = [x.frame for x in items]
    gt = read_tum_trajectory(folder / "groundtruth.txt")
    reference = reference_cloud(folder, items[::6], *gt)
    adapter = Da3MetricAdapter(Da3MetricConfig(process_res=args.process_res,
                                               cache_dir=ROOT / "checkpoints/huggingface"), folder)
    adapter.predict(frames[0])  # warm-up, not recorded
    with ResourceMonitor() as idle:  # GPU load of everything else on the laptop, before any run
        from time import sleep
        sleep(3)
    runs = []
    for repeat in range(1, args.repeats + 1):
        for interval in args.intervals:
            for preset in args.presets:
                started = perf_counter()
                result = run_once(preset, interval, frames, folder, adapter, reference, gt)
                runs.append(dict(repeat=repeat, **result))
                print(f"r{repeat} {args.sequence} i{interval} {preset:16s} posed {result['posed']:3d}/{result['frames']} "
                      f"longest {result['longest_loss']:3d} timely {result['timely']:3d} p95 {result['p95_ms']:5.1f} "
                      f"ate {result.get('ate_rmse_m', float('nan')) * 100:5.2f} cm "
                      f"F5 {result.get('fscore_5cm', float('nan')):.3f} "
                      f"gpu {result['resources']['gpu_util_mean_pct']} cpu {result['resources']['process_cpu_cores_mean']:.2f} "
                      f"({perf_counter() - started:.0f}s)", flush=True)
    description = adapter.describe()
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(dict(
        created_utc=datetime.now(timezone.utc).isoformat(timespec="seconds"), sequence=args.sequence,
        frames=len(frames), process_res=args.process_res, gpu=description["gpu"], cpu=platform.processor(),
        environment=description["environment"], idle_resources=idle.summary(), presets={k: PRESETS[k].__dict__ for k in args.presets if k != "legacy"},
        runs=runs), indent=1, allow_nan=False) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
