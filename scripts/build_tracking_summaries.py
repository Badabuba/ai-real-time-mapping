"""Compact committed summaries (results/summaries/final_c_*.json) from local experiment outputs.

Inputs are local, uncommitted files written by run_tracking_experiments.py,
sim_tracking_matrix.py and diagnose_tracking.py. Nothing is recomputed or filtered here except
dropping per-frame arrays that figures do not use and rounding.
"""
import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "results/summaries"
DIAG_KEYS = ("frame_id", "reference", "inliers", "submitted")
INFO_KEYS = ("path", "reason", "ref_age", "lk_ok", "lk_keep", "fb_keep", "flow_median_px", "sharpness", "ms",
             "reloc_keyframe")


def load(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def write(name, payload):
    target = OUT / name
    if target.exists():
        sys.exit(f"{target} exists; summaries are never overwritten")
    target.write_text(json.dumps(payload, indent=1, allow_nan=False) + "\n", encoding="utf-8")
    print(target, target.stat().st_size)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--paced", type=Path, help="directory with xyz200.json, xyz792.json, desk.json")
    parser.add_argument("--sim", type=Path, help="sim_tracking_matrix.py output")
    parser.add_argument("--diag", nargs="*", default=[], help="diagnose_tracking.py outputs (name=path)")
    parser.add_argument("--ablation", nargs="*", default=[], help="diagnose_tracking.py --set outputs")
    args = parser.parse_args()
    if args.paced:
        for name in ("xyz200", "xyz792", "desk"):
            data = load(args.paced / f"{name}.json")
            for run in data["runs"]:
                run["latency_ms"] = [round(x, 1) for x in run["latency_ms"]]
            write(f"final_c_paced_{name}.json", data)
    if args.sim:
        write("final_c_sim_matrix.json", load(args.sim))
    if args.ablation:
        table = []
        for path in args.ablation:
            data = load(path)
            stats, trajectory = data["stats"], data["trajectory"]
            table.append(dict(sequence=data["sequence"], frames=stats["frames"], tracker=data["tracker"],
                              overrides=data.get("overrides", {}), interval=data["interval"],
                              delay_frames=data["delay"], posed=stats["posed"], lost=stats["lost"],
                              loss_runs=stats["loss_runs"], longest_loss=stats["longest_loss"],
                              ate_rmse_m=trajectory.get("ate_rmse_m"),
                              rpe_translation_rmse_m=trajectory.get("rpe_translation_rmse_m")))
        table.sort(key=lambda r: (r["sequence"], r["frames"], json.dumps(r["overrides"]), r["delay_frames"]))
        write("final_c_ablation_gates.json", dict(
            note="Baseline tracker with one gate changed; deterministic simulation on cached DA3 depth.",
            results=table))
    for item in args.diag:
        name, path = item.split("=", 1)
        data = load(path)
        rows = [dict({k: r[k] for k in DIAG_KEYS}, **{k: r["info"].get(k) for k in INFO_KEYS},
                     gt_step_m=r.get("gt_step_m"), gt_step_deg=r.get("gt_step_deg")) for r in data["rows"]]
        for r in rows:
            for k, v in r.items():
                if isinstance(v, float):
                    r[k] = round(v, 3)
        write(f"final_c_diag_{name}.json", dict(sequence=data["sequence"], tracker=data["tracker"],
                                                interval=data["interval"], delay_frames=data["delay"],
                                                stats=data["stats"], trajectory=data["trajectory"],
                                                updates=data["updates"], rows=rows))


if __name__ == "__main__":
    main()
