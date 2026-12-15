"""Legacy against recovery tracker through the real demo Session, paced at 30 Hz.

Each repeat runs every (interval, tracker) pair once, so slow drift (GPU temperature, background
programs) does not fall on a single configuration. All runs share one loaded DA3 model and one
process. This is the code path of scripts/run_live_demo.py (Session, ColorMapSink,
PackedVoxelFusion, 1 cm voxels, fusion stride 4). Ground truth is read after each run, for
evaluation only: SE(3) trajectory alignment without scale, 20 ms association tolerance and a
map scored against GT depth with the transform of that trajectory (no ICP).

    python scripts/run_integration_matrix.py --sequence xyz --intervals 3 6 --repeats 3 \
        --out results/summaries/integration_matrix_xyz.json

Close other GPU programs first; background load is recorded in idle_resources but not removed.
"""
import argparse
import json
import os
import platform
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from time import perf_counter, sleep

os.environ.setdefault("DA3_LOG_LEVEL", "WARN")

import cv2
import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from rt_mapping.adapters.da3_metric import Da3MetricAdapter, Da3MetricConfig
from rt_mapping.evaluation.map_geometry import evaluate_map
from rt_mapping.evaluation.trajectory import read_tum_trajectory
from rt_mapping.live.session import BUDGET_MS, Hub, Session
from rt_mapping.live.sources import TumSource
from rt_mapping.tracking import LEGACY, TRACKER_CHOICES
from rt_mapping.tracking_eval import ResourceMonitor, reference_cloud


def git_state():
    def run(*args):
        return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True).stdout.strip()

    return dict(commit=run("rev-parse", "HEAD"), branch=run("rev-parse", "--abbrev-ref", "HEAD"),
                dirty=bool(run("status", "--porcelain", "--untracked-files=no")))


def run_once(source, adapter, reference, tracker, interval, out_dir, voxel_size_m):
    import psutil
    import torch

    cv2.setRNGSeed(0)
    torch.cuda.reset_peak_memory_stats()
    session = Session(source, adapter, Hub(), out_dir=out_dir, interval=interval, stride=4,
                      voxel_size_m=voxel_size_m, tracker=tracker)
    with ResourceMonitor() as monitor:
        report = session.run()
    rows = session._rows
    metrics = report["metrics"]
    posed = [r for r in rows if r["T_wc"] is not None]
    timely = sum(r["latency_ms"] <= BUDGET_MS for r in posed)
    tracker_ms = [h["ms"] for h in session.tracker.history] if session.tracker is not None else []
    result = dict(
        frames=len(rows), posed=len(posed), lost=len(rows) - len(posed), timely=timely,
        pose_rate=metrics["pose_rate"], loss_runs=metrics["loss_runs"], longest_loss=metrics["longest_loss"],
        unrecovered_runs=metrics["unrecovered_runs"],
        loss_runs_detail=report["loss_runs"],
        p50_ms=metrics["p50_ms"], p95_ms=metrics["p95_ms"], max_ms=float(max(r["latency_ms"] for r in rows)),
        throughput_fps=len(rows) / metrics["elapsed_s"], elapsed_s=metrics["elapsed_s"],
        updates=metrics["completed_updates"], update_hz=metrics["completed_updates"] / metrics["elapsed_s"],
        update_p95_ms=metrics["update_p95_ms"], fusion_p95_ms=metrics["fusion_p95_ms"],
        voxels=metrics["voxels"], tracker_ms_p50=float(np.median(tracker_ms)) if tracker_ms else None,
        tracker_ms_p95=float(np.percentile(tracker_ms, 95)) if tracker_ms else None,
        reloc_frames=sum(h.get("path") == "reloc" for h in session.tracker.history) if tracker_ms else 0,
        chain_frames=sum(h.get("path") == "chain" for h in session.tracker.history) if tracker_ms else 0,
        gpu_peak_gib=torch.cuda.max_memory_allocated() / 2**30, rss_gib=psutil.Process().memory_info().rss / 2**30,
        resources=monitor.summary())
    trajectory = report["trajectory"]
    if "ate_rmse_m" not in trajectory:
        return result | dict(trajectory_error=trajectory.get("error")), report
    transform = trajectory["evaluation_transform"]
    if transform["scale"] != 1:
        raise ValueError("expected SE(3) alignment without scale")
    points = session.sink.map.colored_cloud()[0]
    aligned = points @ np.array(transform["R"]).T + transform["t"]
    scores = evaluate_map(aligned, reference)
    result.update(ate_rmse_m=trajectory["ate_rmse_m"], rpe_translation_rmse_m=trajectory.get("rpe_translation_rmse_m"),
                  gt_matched_poses=trajectory.get("matched_poses"), chamfer_l1_m=scores["chamfer_l1_m"],
                  fscore_5cm=scores["fscores"][1]["fscore"])
    return result, report


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--sequence", choices=("xyz", "desk"), default="xyz")
    parser.add_argument("--trackers", nargs="+", choices=TRACKER_CHOICES, default=[LEGACY, "recovery"])
    parser.add_argument("--intervals", nargs="+", type=int, default=[3, 6])
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--process-res", type=int, default=280)
    parser.add_argument("--voxel-cm", type=float, default=1.0)
    parser.add_argument("--out", type=Path, required=True, help="new JSON file")
    args = parser.parse_args()
    if args.out.exists():
        parser.error("--out must be a new file")
    if args.repeats < 1 or min(args.intervals) < 1:
        parser.error("need at least one repeat and positive intervals")
    cv2.setNumThreads(4)

    source = TumSource(ROOT, args.sequence)
    folder, items = source.image_root, source.items
    gt = read_tum_trajectory(folder / "groundtruth.txt")
    reference = reference_cloud(folder, items[::6], *gt)
    adapter = Da3MetricAdapter(Da3MetricConfig(process_res=args.process_res,
                                               cache_dir=ROOT / "checkpoints/huggingface"), folder)
    adapter.predict(source.frames[0])  # warm-up, not recorded
    with ResourceMonitor() as idle:  # load of everything else on the machine, before any run
        sleep(3)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    scratch = ROOT / "results/runs" / f"integration_{args.sequence}_{stamp}"  # local, not committed

    runs = []
    for repeat in range(1, args.repeats + 1):
        for interval in args.intervals:
            for tracker in args.trackers:
                started = perf_counter()
                out = scratch / f"r{repeat}_i{interval}_{tracker}"
                result, _ = run_once(source, adapter, reference, tracker, interval, out, args.voxel_cm / 100)
                runs.append(dict(repeat=repeat, tracker=tracker, interval=interval, **result))
                print(f"r{repeat} {args.sequence} i{interval} {tracker:9s} posed {result['posed']:3d}/{result['frames']} "
                      f"timely {result['timely']:3d} longest {result['longest_loss']:3d} p95 {result['p95_ms']:5.1f} ms "
                      f"upd {result['update_hz']:4.1f} Hz ate {result.get('ate_rmse_m', float('nan')) * 100:5.2f} cm "
                      f"F5 {result.get('fscore_5cm', float('nan')):.3f} cpu {result['resources']['process_cpu_cores_mean']:.2f} "
                      f"gpu {result['resources']['gpu_util_mean_pct']} ({perf_counter() - started:.0f}s)", flush=True)

    description = adapter.describe()
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(dict(
        created_utc=datetime.now(timezone.utc).isoformat(timespec="seconds"), git=git_state(),
        sequence=args.sequence, frames=len(source.frames), process_res=args.process_res,
        voxel_cm=args.voxel_cm, stride=4, hz=30, budget_ms=BUDGET_MS, gpu=description["gpu"],
        cpu=platform.processor(), environment=description["environment"], idle_resources=idle.summary(),
        protocol="paced 30 Hz via live.Session; trackers interleaved per repeat; GT read after each run",
        runs=runs), indent=1, allow_nan=False) + "\n", encoding="utf-8")
    print("wrote", args.out)


if __name__ == "__main__":
    main()
