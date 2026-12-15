"""Compare saved background reports for DA3 process_res 280 and 384.

Reads comparison.json files from compare_streaming.py; never reruns SLAM, DA3 or map metrics.
It reports facts for the team rule in docs/FINAL_HANDOFF.md. The decision stays with people.
"""
import argparse
import hashlib
import io
import json
import math
import re
import sys
from pathlib import Path

from matplotlib.figure import Figure

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from rt_mapping.evaluation.timing import summarize_timings

LOW_RES, HIGH_RES = 280, 384
COLORS = {LOW_RES: "#40C4B4", HIGH_RES: "#B794F4"}  # teal 280, purple 384, as on slide 4
DEADLINE_MS = 1000 / 30
ROUNDING_MS = 0.0005  # compare_streaming.py stores latency_ms with 3 decimals
MISSING = "<missing>"
# name: (unit, better direction)
METRICS = {
    "update_p95_ms": ("ms", "lower"),
    "timely_share": ("fraction", "higher"),
    "lost_poses": ("poses", "lower"),
    "completed_share": ("fraction", "higher"),
    "response_p95_ms": ("ms", "lower"),
    "ate_rmse_cm": ("cm", "lower"),
    "chamfer_l1_m": ("m", "lower"),
    "f1_5cm": ("fraction", "higher"),
    "precision_5cm": ("fraction", "higher"),
    "recall_5cm": ("fraction", "higher"),
}
LIMITATIONS = [
    "update_p95_ms runs from scheduled frame arrival to the end of fusion; it is not DA3 inference time",
    "One 200-frame fr1/xyz replay per run; repeats do not show generalization to other sequences",
    "ATE uses only tracked poses matched to ground truth, so different lost frames mean different samples",
    "Fusion stride is fixed in model pixels, so a higher process_res also adds more points per update",
]


def get(data, path):
    for key in path.split("."):
        if not isinstance(data, dict) or key not in data:
            return MISSING
        data = data[key]
    return data


def flatten(data, prefix):
    if isinstance(data, dict) and data:
        return {k: v for key, value in data.items() for k, v in flatten(value, f"{prefix}.{key}").items()}
    return {prefix: data}


def number(run, path):
    """Finite number or None when the report has no such metric."""
    value = get(run, path)
    if value is None or value == MISSING:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"{run.get('run_id')}: {path} is not a finite number: {value!r}")
    return value


def load_group(path, resolution):
    """Background runs of one report plus the number of skipped serial controls."""
    raw = Path(path).read_bytes()
    report = json.loads(raw)
    runs = []
    for run in report["runs"]:
        serial = get(run, "options.serial")
        if not isinstance(serial, bool):
            raise ValueError(f"{run.get('run_id')}: options.serial must be true or false, got {serial!r}")
        if not serial:
            runs.append(run)
    if not runs:
        raise ValueError(f"{path}: no background runs")
    for run in runs:
        for key in ("options.process_res", "model.config.process_res"):
            if get(run, key) != resolution:
                raise ValueError(f"{run.get('run_id')}: {key} is {get(run, key)!r}, expected {resolution}")
    return dict(
        process_res=resolution, runs=runs, reference_frame_ids=report["reference_frame_ids"],
        skipped_serial=len(report["runs"]) - len(runs),
        # LF-normalized, so the hash does not depend on the checkout's line endings.
        source=dict(file=Path(path).name, sha256_lf=hashlib.sha256(raw.replace(b"\r\n", b"\n")).hexdigest()))


def check_compatible(groups):
    """Every background run must differ only in process_res."""
    entries = [(group, run) for group in groups for run in group["runs"]]
    ids = [run["run_id"] for _, run in entries]
    if len(set(ids)) != len(ids):
        raise ValueError(f"Duplicate run_id: {sorted(i for i in set(ids) if ids.count(i) > 1)}")

    problems = []
    fixed = {"options.interval": 6, "options.stride": 4}
    se3 = {"trajectory.alignment_mode": "se3", "trajectory.evaluation_transform.scale": 1,
           "trajectory.scale_fitted_for_evaluation": False, "trajectory.max_timestamp_delta_s": 0.02}

    def fields(group, run):
        found = {"archive_sha256": get(run, "archive_sha256"),
                 "reference_frame_ids": group["reference_frame_ids"],
                 "model.gpu": get(run, "model.gpu"),
                 "metrics.inputs": get(run, "metrics.inputs"),
                 "metrics.depth_slots": get(run, "metrics.depth_slots"),
                 "latency_ms.length": len(run["latency_ms"])}
        for section in ("options", "model"):
            found.update(flatten(run[section], section))
        for key in ("options.process_res", "options.serial", "model.config.process_res"):
            found.pop(key, None)
        return found

    def map_fields(run):
        found = {f"map.{k}": get(run, f"map.{k}") for k in
                 ("voxel_size_m", "crop_bounds_m", "reference_points", "chamfer_definition")}
        if run["map"].get("fscores"):
            found["map.fscores.threshold_m"] = [s["threshold_m"] for s in run["map"]["fscores"]]
        return found

    def compare(found, base, run_id, base_id):
        for key in sorted(found.keys() | base.keys()):
            a, b = base.get(key, MISSING), found.get(key, MISSING)
            if a != b:
                problems.append(f"{key}: {base_id}={a!r}, {run_id}={b!r}")

    first = fields(*entries[0])
    problems += [f"{key}: missing in {ids[0]}" for key, value in first.items() if value == MISSING]
    first_map = None
    for group, run in entries:
        compare(fields(group, run), first, run["run_id"], ids[0])
        required = dict(fixed)
        if get(run, "trajectory.ate_rmse_m") != MISSING:
            required.update(se3)
        problems += [f"{key}: {run['run_id']}={get(run, key)!r}, required {value!r}"
                     for key, value in required.items() if get(run, key) != value]
        if isinstance(run.get("map"), dict):
            found = map_fields(run)
            first_map = first_map or (run["run_id"], found)
            shared = found.keys() & first_map[1].keys()  # absent F-scores are reported as missing metrics
            compare({k: found[k] for k in shared}, {k: first_map[1][k] for k in shared},
                    run["run_id"], first_map[0])
    if problems:
        raise ValueError("Incompatible runs:\n  " + "\n  ".join(dict.fromkeys(problems)))


def check_integrity(run):
    """Stored aggregates must follow from the stored per-frame arrays."""
    name, latency, lost = run["run_id"], run["latency_ms"], run["lost"]
    updates = [u["ready_ms"] for u in run["updates"]]
    if len(set(lost)) != len(lost) or not set(lost) <= set(range(1, len(latency) + 1)):
        raise ValueError(f"{name}: lost has duplicate or unknown frame ids")
    valid = [ms for frame, ms in enumerate(latency, 1) if frame not in set(lost)]
    surely = sum(ms <= DEADLINE_MS - ROUNDING_MS for ms in valid)
    possibly = sum(ms <= DEADLINE_MS + ROUNDING_MS for ms in valid)

    def require(field, ok, expected):
        stored = get(run, f"metrics.{field}")
        if stored is not None and stored != MISSING and not ok(stored):
            raise ValueError(f"{name}: metrics.{field}={stored!r} does not match the arrays ({expected})")

    require("inputs", lambda x: x == len(latency) + 1, len(latency) + 1)
    require("tracked_after_bootstrap", lambda x: x == len(valid), len(valid))
    require("timely_poses", lambda x: surely <= x <= possibly, surely)
    require("completed_updates", lambda x: x == len(updates), len(updates))
    p95 = summarize_timings(latency, warmup=0, stage="pose_response").warm_p95_ms
    require("p95_ms", lambda x: abs(x - p95) <= 2 * ROUNDING_MS, p95)
    if updates:
        p95 = summarize_timings(updates, warmup=0, stage="map_update").warm_p95_ms
        require("update_p95_ms", lambda x: abs(x - p95) <= 1e-6, p95)


def make_row(run):
    check_integrity(run)
    poses = len(run["latency_ms"])
    timely = number(run, "metrics.timely_poses")
    done, slots = number(run, "metrics.completed_updates"), number(run, "metrics.depth_slots")
    ate = number(run, "trajectory.ate_rmse_m")
    scores = (run.get("map") or {}).get("fscores") or []
    score = next((s for s in scores if s["threshold_m"] == 0.05), {})
    ready = [u["ready_ms"] for u in run["updates"]]
    spread = summarize_timings(ready, warmup=0, stage="map_update") if ready else None
    row = dict(
        run_id=run["run_id"], process_res=run["options"]["process_res"],
        timely_poses=timely, poses_after_bootstrap=poses,
        timely_share=None if timely is None else timely / poses,
        lost_poses=len(run["lost"]), lost_frame_ids=run["lost"],
        completed_updates=done, scheduled_updates=slots,
        completed_share=None if done is None or not slots else done / slots,
        update_p95_ms=number(run, "metrics.update_p95_ms"),
        update_median_ms=spread.warm_median_ms if spread else None,
        update_max_ms=spread.warm_max_ms if spread else None,
        response_p95_ms=number(run, "metrics.p95_ms"),
        ate_rmse_cm=None if ate is None else ate * 100,
        matched_poses=number(run, "trajectory.matched_poses"),
        chamfer_l1_m=number(run, "map.chamfer_l1_m"),
        f1_5cm=number(score, "fscore"), precision_5cm=number(score, "precision"),
        recall_5cm=number(score, "recall"), estimate_points=number(run, "map.estimate_points"))
    row["missing"] = {k: "not present in the source report" for k, v in row.items() if v is None}
    return row


def value_range(rows, metric):
    values = [row[metric] for row in rows]
    if not values or None in values:
        return None
    return dict(min=min(values), max=max(values))


def compare_metric(low, high, metric):
    unit, better = METRICS[metric]
    a, b = value_range(low, metric), value_range(high, metric)
    if a is None or b is None:
        return dict(unit=unit, better=better, result=None, reason="metric missing in at least one run")
    above, below = b["min"] > a["max"], b["max"] < a["min"]
    result = "ranges_overlap"
    if above or below:
        result = "all_384_better" if above == (better == "higher") else "all_384_worse"
    return dict(unit=unit, better=better, result=result,
                difference_384_minus_280=dict(min=b["min"] - a["max"], max=b["max"] - a["min"]))


def tracking_facts(low, high):
    """Compare each 384 run with the worst 280 run, as the team rule looks at every repeat."""
    facts = dict(lost_frame_sets_identical=len({tuple(r["lost_frame_ids"]) for r in low + high}) == 1)
    facts["runs_384_losing_more_poses"] = [
        r["run_id"] for r in high if r["lost_poses"] > max(x["lost_poses"] for x in low)]
    if None in [r["timely_share"] for r in low + high]:
        facts["runs_384_with_lower_timely_share"] = None
    else:
        facts["runs_384_with_lower_timely_share"] = [
            r["run_id"] for r in high if r["timely_share"] < min(x["timely_share"] for x in low)]
    return facts


def code_version(low, high):
    for value in (low, high):
        if value is not None and not re.fullmatch(r"[0-9a-f]{40}", value):
            raise ValueError(f"Expected a full 40-character Git hash, got {value!r}")
    if low and low == high:
        return dict(status="declared_equal", src_rt_mapping_280=low, src_rt_mapping_384=high)
    return dict(status="unverified", src_rt_mapping_280=low, src_rt_mapping_384=high,
                warning="The src/rt_mapping hashes are missing or different: "
                        "differences may come from code, not only from process_res")


def analyze(low_path, high_path=None, code_low=None, code_high=None):
    groups = [load_group(low_path, LOW_RES)]
    if high_path is not None:
        groups.append(load_group(high_path, HIGH_RES))
    check_compatible(groups)
    result = dict(schema="rt_mapping.depth_tradeoff/v1", status="pending_384", gpu=groups[0]["runs"][0]["model"]["gpu"],
                  code_version=code_version(code_low, code_high), groups={},
                  comparison=None, tracking_facts=None, limitations=LIMITATIONS)
    for group in groups:
        rows = [make_row(run) for run in group["runs"]]
        result["groups"][str(group["process_res"])] = dict(
            source=group["source"], skipped_serial_runs=group["skipped_serial"], runs=rows,
            ranges={metric: value_range(rows, metric) for metric in METRICS})
    if high_path is None:
        result["reason"] = "No background report for process_res 384 was provided"
        result["groups"][str(HIGH_RES)] = dict(
            source=None, skipped_serial_runs=None, runs=[], ranges=dict.fromkeys(METRICS),
            reason="not measured")
        return result
    low, high = (result["groups"][str(r)]["runs"] for r in (LOW_RES, HIGH_RES))
    if min(len(low), len(high)) < 2:
        result.update(status="insufficient_repeats",
                      reason=f"Need at least 2 runs per group, got {len(low)} and {len(high)}")
        return result
    result.update(status="compared", tracking_facts=tracking_facts(low, high),
                  comparison={metric: compare_metric(low, high, metric) for metric in METRICS})
    return result


def plot(result):
    """PNG bytes: one panel per metric, one dot per run, every axis from zero."""
    panels = [("update_p95_ms", "p95 оновлення карти, мс", "↓", "{:.1f}"),
              ("timely_poses", "Вчасні пози", "↑", "{:.0f}"),
              ("completed_updates", "Виконані оновлення", "↑", "{:.0f}"),
              ("ate_rmse_cm", "ATE RMSE, см", "↓", "{:.2f}"),
              ("chamfer_l1_m", "Chamfer L1, м", "↓", "{:.4f}"),
              ("f1_5cm", "F1 @ 5 см", "↑", "{:.3f}")]
    ink, muted = "#191919", "#666666"
    fig = Figure(figsize=(11, 6), layout="constrained", facecolor="white")
    for ax, (key, title, arrow, form) in zip(fig.subplots(2, 3).flat, panels):
        top = 0
        for x, (resolution, color) in enumerate(COLORS.items()):
            rows = result["groups"][str(resolution)]["runs"]
            if not rows:
                ax.text(x, 0.5, "не виміряно", transform=ax.get_xaxis_transform(), ha="center",
                        va="center", color=muted, fontsize=10, backgroundcolor="white")
            for i, row in enumerate(rows):
                offset = x + (i - (len(rows) - 1) / 2) * 0.4
                if row[key] is None:
                    ax.text(offset, 0.5, "немає", transform=ax.get_xaxis_transform(), ha="center", color=muted)
                    continue
                top = max(top, row[key])
                ax.scatter(offset, row[key], s=70, color=color, zorder=3)
                ax.annotate(form.format(row[key]).replace(".", ","), (offset, row[key]), (0, 9),
                            textcoords="offset points", ha="center", color=ink, fontsize=10)
        total = {"timely_poses": "poses_after_bootstrap", "completed_updates": "scheduled_updates"}.get(key)
        if total:
            limit = result["groups"][str(LOW_RES)]["runs"][0][total]
            title += f" із {limit}"
            top = max(top, limit)
        ax.set_title(f"{title} {arrow}", loc="left", color=ink, fontsize=11, weight="bold")
        ax.set(xlim=(-0.6, 1.6), ylim=(0, top * 1.22 or 1), xticks=(0, 1))
        ax.set_xticklabels([str(LOW_RES), str(HIGH_RES)])
        ax.tick_params(colors=muted, length=0)
        ax.spines[["top", "right", "left"]].set_visible(False)
        ax.spines["bottom"].set_color("#cccccc")
        ax.grid(axis="y", color="#e6e6e6", lw=0.8)
        ax.set_axisbelow(True)
    gpu = result["gpu"]
    fig.suptitle(f"DA3 process_res у фоновому режимі: fr1/xyz, 200 кадрів, {gpu}", x=0.01, ha="left",
                 color=ink, fontsize=12)
    fig.supxlabel("process_res. Одна точка відповідає одному прогону. ↓ менше краще, ↑ більше краще. "
                  "p95 оновлення включає очікування, DA3 і злиття.", color=muted, fontsize=9)
    buffer = io.BytesIO()
    fig.savefig(buffer, format="png", dpi=150)
    return buffer.getvalue()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--low", type=Path, required=True, help="comparison.json for process_res 280")
    parser.add_argument("--high", type=Path, help="comparison.json for process_res 384")
    parser.add_argument("--code-low", help="git rev-parse HEAD:src/rt_mapping for the 280 runs")
    parser.add_argument("--code-high", help="git rev-parse HEAD:src/rt_mapping for the 384 runs")
    parser.add_argument("--out-json", type=Path, required=True)
    parser.add_argument("--out-plot", type=Path, required=True)
    args = parser.parse_args(argv)
    outputs = [args.out_json, args.out_plot]
    if args.out_json.resolve() == args.out_plot.resolve():
        parser.error("--out-json and --out-plot must be different files")
    for path in outputs:
        if path.exists():
            parser.error(f"{path} already exists")
    try:
        result = analyze(args.low, args.high, args.code_low, args.code_high)
        image = plot(result)
        text = json.dumps(result, indent=2, ensure_ascii=False, allow_nan=False) + "\n"
    except (ValueError, KeyError, TypeError) as exc:
        print(f"error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    for path, data in zip(outputs, (text.encode(), image)):
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("xb") as file:
            file.write(data)
    print(f"status: {result['status']}; code_version: {result['code_version']['status']}")
    for group in result["groups"].values():
        for row in group["runs"]:
            print(row["process_res"], row["run_id"], f"timely {row['timely_poses']}/{row['poses_after_bootstrap']}",
                  f"lost {row['lost_frame_ids']}", f"updates {row['completed_updates']}/{row['scheduled_updates']}",
                  f"update_p95_ms {row['update_p95_ms']}", f"ate_cm {row['ate_rmse_cm']}",
                  f"chamfer_m {row['chamfer_l1_m']}", f"f1_5cm {row['f1_5cm']}")
    if "warning" in result["code_version"]:
        print("warning:", result["code_version"]["warning"], file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
