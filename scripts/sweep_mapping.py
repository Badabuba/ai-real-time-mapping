"""Compare mapping settings on identical depth predictions and poses (offline).

One serial pass of the streaming odometry records keyframe depth and poses. Every
setting is then fused from that same record, so differences come from mapping only.
GT depth and poses enter after fusion, for evaluation. Settings are chosen on the
development range and checked once on a different range; see docs/final/A.md.
"""
import argparse
import json
import sys
from pathlib import Path
from time import perf_counter

import cv2
import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from rt_mapping.adapters.da3_metric import Da3MetricAdapter, Da3MetricConfig
from rt_mapping.data.tum import TUM_DEPTH_FACTOR
from rt_mapping.evaluation.map_geometry import evaluate_map
from rt_mapping.evaluation.trajectory import read_tum_trajectory, trajectory_metrics
from rt_mapping.fusion.packed import PackedVoxelFusion
from rt_mapping.fusion.voxel import VoxelFusion, depth_points
from rt_mapping.live.mapping import depth_edge_keep, sampled_pixels
from rt_mapping.live.sources import load_tum, reference_cloud
from rt_mapping.streaming import replay

BASELINE = dict(stride=4, voxel_size_m=0.02, min_observations=1, edge_threshold=None)
# One change at a time against the baseline, then combinations of the useful ones.
VARIANTS = {
    "baseline": {},
    "stride_8": dict(stride=8),
    "stride_2": dict(stride=2),
    "stride_1": dict(stride=1),
    "voxel_1cm": dict(voxel_size_m=0.01),
    "voxel_4cm": dict(voxel_size_m=0.04),
    "min_obs_2": dict(min_observations=2),
    "min_obs_3": dict(min_observations=3),
    "edge_0.02": dict(edge_threshold=0.02),
    "edge_0.05": dict(edge_threshold=0.05),
    "stride_2+edge_0.05": dict(stride=2, edge_threshold=0.05),
    "stride_2+min_obs_2": dict(stride=2, min_observations=2),
    "stride_2+min_obs_3": dict(stride=2, min_observations=3),
    "stride_2+edge_0.05+min_obs_2": dict(stride=2, edge_threshold=0.05, min_observations=2),
    "stride_1+min_obs_3": dict(stride=1, min_observations=3),
}


def record(frames, folder, process_res, interval):
    """Serial replay: poses do not depend on timing, so the record is repeatable."""
    adapter = Da3MetricAdapter(
        Da3MetricConfig(process_res=process_res, cache_dir=ROOT / "checkpoints/huggingface"), folder)
    predictions = {}

    class Recorder:
        def predict(self, frame):
            predictions[frame.frame_id] = prediction = adapter.predict(frame)
            return prediction

    def read_gray(frame):
        return cv2.imread(str(folder / frame.image_path), cv2.IMREAD_GRAYSCALE)

    rows, updates, _, _ = replay(frames, read_gray, Recorder(), VoxelFusion(),
                                 interval=interval, stride=4, hz=1000, serial=True)
    poses = {frames[0].frame_id: np.eye(4)}
    poses.update({r["frame_id"]: np.asarray(r["T_wc"]) for r in rows if r["T_wc"] is not None})
    keyframes = [frames[0].frame_id] + [u["frame_id"] for u in updates]
    return predictions, poses, keyframes, rows


def fuse(predictions, poses, keyframes, settings):
    fusion = PackedVoxelFusion(settings["voxel_size_m"])
    times = []
    for frame_id in keyframes:
        prediction, stride = predictions[frame_id], settings["stride"]
        started = perf_counter()
        points = depth_points(prediction, poses[frame_id], pixel_stride=stride)
        if settings["edge_threshold"] is not None:
            v, u = sampled_pixels(prediction, stride)
            points = points[depth_edge_keep(prediction.depth_m, settings["edge_threshold"])[v, u]]
        fusion.add(points, np.zeros_like(points))
        times.append((perf_counter() - started) * 1000)
    cloud = fusion.cloud(settings["min_observations"])[0]
    return cloud, dict(map_points=len(cloud), fused_samples=fusion.input_points,
                       fusion_median_ms=float(np.median(times[1:])),
                       fusion_p95_ms=float(np.percentile(times[1:], 95)),
                       map_mib=fusion.nbytes / 2**20)


def depth_diagnostic(predictions, keyframes, folder, items):
    """Evaluation only: how much of the depth error is a single scale factor per frame."""
    by_id = {x.frame.frame_id: x for x in items}
    ratios, raw, rescaled = [], [], []
    for frame_id in keyframes:
        depth = predictions[frame_id].depth_m
        truth = cv2.imread(str(folder / by_id[frame_id].gt_depth_path), cv2.IMREAD_UNCHANGED) / TUM_DEPTH_FACTOR
        truth = cv2.resize(truth, depth.shape[::-1], interpolation=cv2.INTER_NEAREST)
        valid = (truth >= 0.1) & (truth <= 8)
        predicted, truth = depth[valid], truth[valid]
        ratio = float(np.median(truth / predicted))
        ratios.append(ratio)
        raw.append(np.mean(np.abs(predicted - truth) / truth))
        rescaled.append(np.mean(np.abs(predicted * ratio - truth) / truth))
    return dict(keyframes=len(ratios), gt_over_predicted_median_ratio=dict(
        mean=float(np.mean(ratios)), std=float(np.std(ratios)), min=min(ratios), max=max(ratios)),
        absrel=float(np.mean(raw)), absrel_after_gt_scale_per_frame=float(np.mean(rescaled)),
        note="the rescaled value uses ground truth; it is an oracle diagnostic, not a method")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sequence", choices=("xyz", "desk"), default="xyz")
    parser.add_argument("--start", type=int, default=0)
    parser.add_argument("--count", type=int, default=200)
    parser.add_argument("--process-res", type=int, default=280)
    parser.add_argument("--interval", type=int, default=6)
    parser.add_argument("--only", nargs="*", choices=VARIANTS, help="variants to run")
    parser.add_argument("--out", type=Path, required=True, help="new JSON file")
    args = parser.parse_args()
    if args.out.exists():
        parser.error("--out must be a new file")
    cv2.setNumThreads(4)
    cv2.setRNGSeed(0)

    folder, items = load_tum(ROOT, args.sequence)
    items = items[args.start:args.start + args.count]
    if len(items) < 2:
        parser.error("empty frame range")
    frames = [x.frame for x in items]
    predictions, poses, keyframes, rows = record(frames, folder, args.process_res, args.interval)

    times, gt_poses = read_tum_trajectory(folder / "groundtruth.txt")
    valid = [r for r in rows if r["T_wc"] is not None]
    trajectory = trajectory_metrics([r["timestamp_s"] for r in valid], [r["T_wc"] for r in valid],
                                    times, gt_poses)
    transform = trajectory["evaluation_transform"]
    if transform["scale"] != 1:
        raise ValueError("expected SE(3) alignment without scale")
    R, t = np.array(transform["R"]), np.array(transform["t"])
    reference = reference_cloud(folder, items[::args.interval], times, gt_poses)

    results = []
    for name in args.only or VARIANTS:
        settings = BASELINE | VARIANTS[name]
        cloud, stats = fuse(predictions, poses, keyframes, settings)
        metrics = evaluate_map(cloud @ R.T + t, reference)
        at5 = metrics["fscores"][1]
        results.append(dict(variant=name, settings=settings, **stats,
                            accuracy_mean_m=metrics["accuracy_mean_m"],
                            completeness_mean_m=metrics["completeness_mean_m"],
                            chamfer_l1_m=metrics["chamfer_l1_m"],
                            precision_5cm=at5["precision"], recall_5cm=at5["recall"],
                            fscore_5cm=at5["fscore"]))
        print(f"{name:30s} points={stats['map_points']:7d} chamfer={metrics['chamfer_l1_m']:.4f} "
              f"F5={at5['fscore']:.3f} fusion={stats['fusion_median_ms']:.1f} ms")

    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(dict(
        sequence=args.sequence, start=args.start, count=len(frames), process_res=args.process_res,
        interval=args.interval, frames_posed=len(valid) + 1, keyframes=len(keyframes),
        ate_rmse_m=trajectory["ate_rmse_m"], reference_points_before_voxel=len(reference),
        depth_diagnostic=depth_diagnostic(predictions, keyframes, folder, items),
        results=results), indent=2, allow_nan=False) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
