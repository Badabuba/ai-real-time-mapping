"""Deterministic tracker comparison on cached depth: presets x sequences x depth intervals.

Development-set experiment (fr1/xyz, fr1/desk). Depth latency is simulated as whole frames, so
results show tracking behaviour only; wall-clock behaviour comes from the paced replay runs.
"""
import argparse
import json
import platform
import sys
from datetime import datetime, timezone
from pathlib import Path

import cv2
import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from rt_mapping.evaluation.trajectory import read_tum_trajectory
from rt_mapping.tracking import PRESETS, Tracker
from rt_mapping.tracking_eval import DepthCache, load_tum, loss_statistics, simulate, trajectory_report

SEQUENCES = {"xyz200": ("xyz", 200), "xyz792": ("xyz", 792), "desk": ("desk", 573)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--caches", type=Path, required=True, help="directory with depth_<seq>_res280.npz")
    parser.add_argument("--sequences", nargs="+", choices=SEQUENCES, default=list(SEQUENCES))
    parser.add_argument("--trackers", nargs="+", choices=sorted(PRESETS), default=list(PRESETS))
    parser.add_argument("--intervals", nargs="+", type=int, default=[6])
    parser.add_argument("--delays", nargs="+", type=int, default=[3], help="depth latency in frames")
    parser.add_argument("--repeats", type=int, default=1, help="repeat to measure tracker time only")
    parser.add_argument("--out", type=Path, required=True, help="new JSON file")
    args = parser.parse_args()
    if args.out.exists():
        parser.error("--out must be a new file")
    cv2.setNumThreads(4)
    if "baseline" not in args.trackers:
        parser.error("baseline is required: other presets are also scored on the frames it posed")
    args.trackers = ["baseline"] + [t for t in args.trackers if t != "baseline"]
    results = []
    for name in args.sequences:
        sequence, count = SEQUENCES[name]
        folder, items = load_tum(ROOT, sequence)
        items = items[:count]
        cache = DepthCache(args.caches / f"depth_{sequence}_res280.npz")
        gt = read_tum_trajectory(folder / "groundtruth.txt")
        frames = [x.frame for x in items]

        def read_gray(frame, folder=folder):
            return cv2.imread(str(folder / frame.image_path), cv2.IMREAD_GRAYSCALE)

        for interval in args.intervals:
          for delay in args.delays:
            baseline_frames = None
            for preset in args.trackers:
                times = []
                for _ in range(args.repeats):
                    cv2.setRNGSeed(0)
                    rows, updates = simulate(frames, read_gray, cache, Tracker(PRESETS[preset]),
                                             interval=interval, delay=delay)
                    times.append([r["track_ms"] for r in rows])
                stats = loss_statistics([r["T_wc"] is not None for r in rows])
                if preset == "baseline":
                    baseline_frames = {r["frame_id"] for r in rows if r["T_wc"] is not None}
                # ATE restricted to the frames the baseline also posed: same trajectory segment for both
                common = [r for r in rows if r["frame_id"] in baseline_frames]
                ms = np.array(times)
                paths = {}
                for r in rows:
                    key = r["info"].get("path") or "lost"
                    paths[key] = paths.get(key, 0) + 1
                result = dict(sequence=name, tracker=preset, interval=interval, delay=delay, stats=stats,
                              trajectory=trajectory_report(rows, gt),
                              trajectory_on_baseline_frames=trajectory_report(common, gt),
                              references=len(updates), paths=paths,
                              track_ms_median=float(np.median(ms)), track_ms_p95=float(np.percentile(ms, 95)),
                              track_ms_max=float(ms.max()))
                results.append(result)
                t, c = result["trajectory"], result["trajectory_on_baseline_frames"]
                print(f"{name:7s} i{interval:<2d} d{delay} {preset:15s} posed {stats['posed']:3d}/{stats['frames']} "
                      f"lost {stats['lost']:3d} longest {stats['longest_loss']:3d} runs {stats['loss_runs']:2d} "
                      f"ate {t.get('ate_rmse_m', float('nan'))*100:6.2f} cm (common {c.get('ate_rmse_m', float('nan'))*100:5.2f}) "
                      f"track p95 {result['track_ms_p95']:5.1f} ms  {paths}", flush=True)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(dict(
        created_utc=datetime.now(timezone.utc).isoformat(timespec="seconds"), delays_frames=args.delays,
        cpu=platform.processor(), cv2=cv2.__version__, results=results), indent=1, allow_nan=False) + "\n")


if __name__ == "__main__":
    main()
