"""Per-frame tracking diagnostics for the baseline tracker on cached depth (no GPU needed)."""
import argparse
import json
import sys
from pathlib import Path

import cv2
import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from rt_mapping.evaluation.trajectory import associate_timestamps, read_tum_trajectory
from rt_mapping.tracking import PRESETS, Tracker, TrackerConfig
from rt_mapping.tracking_eval import DepthCache, load_tum, loss_statistics, simulate, trajectory_report


def gt_motion(items, gt_times, gt_poses):
    """Evaluation-only camera motion between consecutive frames: (metres, degrees) per frame."""
    matches = dict(associate_timestamps([x.frame.timestamp_s for x in items], gt_times))
    out = [None] * len(items)
    for i in range(1, len(items)):
        if i in matches and i - 1 in matches:
            a, b = gt_poses[matches[i - 1]], gt_poses[matches[i]]
            rel = np.linalg.inv(a) @ b
            ang = np.degrees(np.arccos(np.clip((np.trace(rel[:3, :3]) - 1) / 2, -1, 1)))
            out[i] = (float(np.linalg.norm(rel[:3, 3])), float(ang))
    return out


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("sequence", choices=("xyz", "desk"))
    parser.add_argument("--cache", type=Path, required=True)
    parser.add_argument("--count", type=int, default=None)
    parser.add_argument("--tracker", default="baseline", choices=sorted(PRESETS))
    parser.add_argument("--interval", type=int, default=6)
    parser.add_argument("--delay", type=int, default=3)
    parser.add_argument("--set", nargs="*", default=[], metavar="FIELD=VALUE",
                        help="override TrackerConfig fields, e.g. lk_error_px=60 (causal ablations)")
    parser.add_argument("--out", type=Path, required=True, help="new JSON file")
    args = parser.parse_args()
    if args.out.exists():
        parser.error("--out must be a new file")
    cv2.setNumThreads(4)
    folder, items = load_tum(ROOT, args.sequence)
    items = items[:args.count]
    cache = DepthCache(args.cache)
    gt = read_tum_trajectory(folder / "groundtruth.txt")

    def read_gray(frame):
        return cv2.imread(str(folder / frame.image_path), cv2.IMREAD_GRAYSCALE)

    config = PRESETS[args.tracker]
    overrides = {k: json.loads(v) for k, v in (item.split("=", 1) for item in args.set)}
    config = TrackerConfig(**{**config.__dict__, **overrides, "diagnostics": True})
    cv2.setRNGSeed(0)
    rows, updates = simulate([x.frame for x in items], read_gray, cache, Tracker(config),
                             interval=args.interval, delay=args.delay)
    motion = gt_motion(items, *gt)
    for r in rows:
        m = motion[r["frame_id"]]
        r["gt_step_m"], r["gt_step_deg"] = (None, None) if m is None else m
    stats = loss_statistics([r["T_wc"] is not None for r in rows])
    out = dict(sequence=args.sequence, tracker=args.tracker, config=config.__dict__, overrides=overrides, interval=args.interval,
               delay=args.delay, stats=stats, trajectory=trajectory_report(rows, gt), updates=updates, rows=rows)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(out, allow_nan=False) + "\n", encoding="utf-8")
    print({k: stats[k] for k in ("frames", "posed", "lost", "loss_runs", "longest_loss")}, out["trajectory"])


if __name__ == "__main__":
    main()
