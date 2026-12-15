"""Replay the frozen fr1/xyz RGB smoke split at 30 Hz with online DA3 odometry."""
import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import cv2
import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from rt_mapping.adapters.da3_metric import Da3MetricAdapter, Da3MetricConfig
from rt_mapping.evaluation.trajectory import read_tum_trajectory, trajectory_metrics
from rt_mapping.fusion.voxel import VoxelFusion, write_ply
from rt_mapping.runs.geometry_run import verify_tum_split
from rt_mapping.streaming import replay
from rt_mapping.tracking import PRESETS, make_tracker


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--interval", type=int, default=6)
    parser.add_argument("--stride", type=int, default=4)
    parser.add_argument("--process-res", type=int, default=280)
    parser.add_argument("--serial", action="store_true")
    parser.add_argument("--tracker", choices=["legacy", *sorted(PRESETS)], default="legacy",
                        help="legacy = original streaming.track (default); others are rt_mapping.tracking presets")
    args = parser.parse_args()
    if min(args.interval, args.stride) < 1 or args.process_res < 14:
        parser.error("interval and stride must be positive, resolution >= 14")
    cv2.setNumThreads(4)
    cv2.setRNGSeed(0)
    manifest = json.loads((ROOT / "data/manifests/tum_fr1_xyz.json").read_text())
    folder = ROOT / manifest["extracted_dir"]
    inputs = verify_tum_split(manifest, folder, "smoke", 200, folder.with_suffix(".tgz"))
    config = Da3MetricConfig(process_res=args.process_res, cache_dir=ROOT / "checkpoints/huggingface")
    adapter = Da3MetricAdapter(config, folder)
    fusion = VoxelFusion()
    out = ROOT / "results/runs" / datetime.now(timezone.utc).strftime("preview_%Y%m%dT%H%M%S%fZ")
    out.mkdir(parents=True)

    def read_gray(frame):
        gray = cv2.imread(str(folder / frame.image_path), cv2.IMREAD_GRAYSCALE)
        if gray is None:
            raise OSError(frame.image_path)
        return gray

    tracker = None if args.tracker == "legacy" else make_tracker(args.tracker)
    rows, updates, bootstrap, elapsed = replay(
        [x.frame for x in inputs], read_gray, adapter, fusion, interval=args.interval,
        stride=args.stride, serial=args.serial,
        tracker=tracker)
    (out / "frames.json").write_text(json.dumps(dict(rows=rows, updates=updates) | (
        {} if tracker is None else dict(tracker_history=tracker.history))))
    points, _ = fusion.cloud()
    write_ply(out / "map.ply", points)
    valid = [r for r in rows if r["T_wc"] is not None]
    latency = [r["latency_ms"] for r in rows]
    metrics = dict(inputs=len(inputs), tracked_after_bootstrap=len(valid),
                   timely_poses=sum(r["latency_ms"] <= 1000 / 30 for r in valid),
                   p50_ms=float(np.median(latency)), p95_ms=float(np.percentile(latency, 95)),
                   depth_slots=sum(r["depth_slot"] for r in rows), completed_updates=len(updates),
                   update_p95_ms=float(np.percentile([u["ready_ms"] for u in updates], 95)) if updates else None,
                   voxels=len(points), model_load_s=adapter.load_seconds, bootstrap_s=bootstrap,
                   replay_with_drain_s=elapsed)
    try:
        trajectory = trajectory_metrics([r["timestamp_s"] for r in valid],
                                        [r["T_wc"] for r in valid],
                                        *read_tum_trajectory(folder / "groundtruth.txt"))
    except ValueError as exc:
        trajectory = dict(error=str(exc))
    report = dict(run_id=out.name, options=vars(args), model=adapter.describe(),
                  tracker_config=None if args.tracker == "legacy" else PRESETS[args.tracker].__dict__,
                  archive_sha256=manifest["source"]["archive_sha256"], metrics=metrics, trajectory=trajectory)
    (out / "summary.json").write_text(json.dumps(report, indent=2, allow_nan=False) + "\n")
    print(out, metrics, trajectory.get("ate_rmse_m"))


if __name__ == "__main__":
    main()
