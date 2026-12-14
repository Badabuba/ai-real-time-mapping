"""Offline comparison of paced runs. GT data only enters after the maps are saved."""
import argparse
import json
import sys
from pathlib import Path

import cv2
import numpy as np
from matplotlib.figure import Figure

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from rt_mapping.data.tum import TUM_DEPTH_FACTOR
from rt_mapping.evaluation.map_geometry import evaluate_map
from rt_mapping.evaluation.trajectory import associate_timestamps, read_tum_trajectory
from rt_mapping.geometry.projection import back_project
from rt_mapping.runs.geometry_run import verify_tum_split


def reference_cloud(interval):
    manifest = json.loads((ROOT / "data/manifests/tum_fr1_xyz.json").read_text())
    folder = ROOT / manifest["extracted_dir"]
    frames = verify_tum_split(manifest, folder, "smoke", 200, folder.with_suffix(".tgz"))[::interval]
    times, poses = read_tum_trajectory(folder / "groundtruth.txt")
    matches = associate_timestamps([x.frame.timestamp_s for x in frames], times)
    chunks, ids = [], []
    for i, j in matches:
        item = frames[i]
        depth = cv2.imread(str(folder / item.gt_depth_path), cv2.IMREAD_UNCHANGED)
        if depth is None or depth.dtype != np.uint16:
            raise ValueError(item.gt_depth_path)
        z = depth[::8, ::8] / TUM_DEPTH_FACTOR
        v, u = np.nonzero((z >= 0.1) & (z <= 8))
        points = back_project(np.column_stack((u, v)) * 8, z[v, u], item.frame.K)
        chunks.append(points @ poses[j, :3, :3].T + poses[j, :3, 3])
        ids.append(item.frame.frame_id)
    return np.vstack(chunks), ids, manifest["source"]["archive_sha256"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("runs", type=Path, nargs="+")
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    reports = [json.loads((p / "summary.json").read_text()) for p in args.runs]
    options = reports[0]["options"]
    settings = options | {"serial": False}
    reference, ids, digest = reference_cloud(options["interval"])
    fig = Figure(figsize=(11, 5), layout="constrained")
    ax = fig.subplots()
    ax.axhline(1000 / 30, ls="--", color="#99512a", label="30 Hz deadline")
    seen = set()
    for path, report in zip(args.runs, reports):
        if (report["archive_sha256"] != digest or (report["options"] | {"serial": False})
                != settings or report["model"] != reports[0]["model"]):
            raise ValueError("Different data, settings, model or environment")
        transform = report["trajectory"]["evaluation_transform"]
        if transform["scale"] != 1:
            raise ValueError("Require SE(3) alignment")
        points = np.loadtxt(path / "map.ply", skiprows=8, ndmin=2)
        aligned = points @ np.array(transform["R"]).T + transform["t"]
        report["map"] = evaluate_map(aligned, reference)
        data = json.loads((path / "frames.json").read_text())
        rows = data["rows"]
        lost = [r for r in rows if r["T_wc"] is None]
        report["lost"] = [r["frame_id"] for r in lost]
        report["latency_ms"] = [round(r["latency_ms"], 3) for r in rows]
        report["updates"] = data["updates"]
        serial = report["options"]["serial"]
        count = report["metrics"]["timely_poses"]
        name = "Serial" if serial else "Background"
        color = "#66758c" if serial else "#008075"
        label = f"{name}  ·  {count}/{len(rows)} on time"
        ax.plot([r["frame_id"] for r in rows], report["latency_ms"], color=color, lw=1.3,
                label=label if label not in seen else None)
        seen.add(label)
        if lost:
            ax.scatter(report["lost"], [r["latency_ms"] for r in lost], marker="x",
                       color="#c03243", zorder=5, label="Lost" if "Lost" not in seen else None)
            seen.add("Lost")
    ax.set(xlabel="Frame after initialization", ylabel="Time from scheduled arrival (ms)", ylim=(0, None))
    ax.set_title("TUM fr1/xyz   /   Pose latency during 30 Hz RGB replay", loc="left", weight="bold", pad=16)
    ax.spines[["right", "top"]].set_visible(False)
    ax.grid(axis="y", alpha=0.15)
    ax.legend(ncols=4, loc="lower center", bbox_to_anchor=(0.5, 1.1), frameon=False)
    args.out.mkdir(parents=True)
    fig.savefig(args.out / "latency.png", dpi=120)
    (args.out / "comparison.json").write_text(json.dumps(
        dict(reference_frame_ids=ids, runs=reports), indent=2, allow_nan=False) + "\n")


if __name__ == "__main__":
    main()
