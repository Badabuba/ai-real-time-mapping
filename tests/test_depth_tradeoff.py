"""The 384 reports here are synthetic edits of the saved 280 report, kept in tmp_path only."""
import copy
import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("analyze_depth_tradeoff", ROOT / "scripts/analyze_depth_tradeoff.py")
tradeoff = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(tradeoff)

SAVED = ROOT / "results/summaries/streaming_smoke.json"
HASH = "030ea9d630d48da3670519ccbb233228760b1748"


def synthetic_high():
    report = json.loads(SAVED.read_text(encoding="utf-8"))
    report["runs"] = [copy.deepcopy(r) for r in report["runs"] if not r["options"]["serial"]]
    for run in report["runs"]:
        run["run_id"] = "synthetic_384_" + run["run_id"]
        run["options"]["process_res"] = run["model"]["config"]["process_res"] = 384
    return report


def put(data, path, value):
    *parents, last = path.split(".")
    for key in parents:
        data = data[key]
    data[last] = value


def save(tmp_path, report):
    path = tmp_path / "high.json"
    path.write_text(json.dumps(report), encoding="utf-8")
    return path


def lose_pose(run, frame):
    """Drop one timely pose and keep the stored aggregates consistent."""
    run["lost"].append(frame)
    run["metrics"]["timely_poses"] -= 1
    run["metrics"]["tracked_after_bootstrap"] -= 1


def test_compatible_pair_keeps_every_repeat(tmp_path):
    high = save(tmp_path, synthetic_high())
    out_json, out_plot = tmp_path / "out.json", tmp_path / "out.png"
    args = ["--low", str(SAVED), "--high", str(high), "--code-low", HASH, "--code-high", HASH,
            "--out-json", str(out_json), "--out-plot", str(out_plot)]
    assert tradeoff.main(args) == 0
    result = json.loads(out_json.read_text(encoding="utf-8"))
    assert out_plot.read_bytes().startswith(b"\x89PNG")
    assert result["status"] == "compared"
    assert result["code_version"]["status"] == "declared_equal"
    assert tradeoff.analyze(SAVED, high, HASH, "0" * 40)["code_version"]["status"] == "unverified"
    low = result["groups"]["280"]
    assert low["skipped_serial_runs"] == 1
    assert [r["run_id"] for r in low["runs"]] == [
        "preview_20261214T191317432378Z", "preview_20261214T191355509103Z"]
    for group in result["groups"].values():
        assert [(r["timely_poses"], r["poses_after_bootstrap"]) for r in group["runs"]] == [(197, 199)] * 2
    before = out_json.read_bytes()
    with pytest.raises(SystemExit):  # existing results are never overwritten
        tradeoff.main(args)
    assert out_json.read_bytes() == before


@pytest.mark.parametrize("path, value", [
    ("model.gpu", "NVIDIA GeForce RTX 5070 Laptop GPU"),
    ("model.environment.torch", "2.11.0+cu128"),
    ("model.model.checkpoint", "model.safetensors@sha256:other"),
    ("archive_sha256", "other"),
    ("options.interval", 10),
    ("options.stride", 8),
    ("options.process_res", 280),
    ("model.config.process_res", 280),
    ("trajectory.alignment_mode", "sim3"),
    ("map.reference_points", 1),
    ("reference_frame_ids", [0, 10]),
])
def test_incompatible_runs_are_rejected_without_output(tmp_path, capsys, path, value):
    report = synthetic_high()
    put(report if path == "reference_frame_ids" else report["runs"][1], path, value)
    out_json, out_plot = tmp_path / "out.json", tmp_path / "out.png"
    assert tradeoff.main(["--low", str(SAVED), "--high", str(save(tmp_path, report)),
                          "--out-json", str(out_json), "--out-plot", str(out_plot)]) == 1
    message = capsys.readouterr().err
    assert path in message and repr(value) in message
    assert not out_json.exists() and not out_plot.exists()


def test_incomplete_data_is_never_filled_in(tmp_path):
    pending = tradeoff.analyze(SAVED)
    assert pending["status"] == "pending_384" and pending["comparison"] is None
    assert pending["groups"]["384"]["runs"] == []
    assert set(pending["groups"]["384"]["ranges"].values()) == {None}
    assert pending["groups"]["384"]["reason"] == "not measured"

    single = synthetic_high()
    del single["runs"][1]
    result = tradeoff.analyze(SAVED, save(tmp_path, single))
    assert result["status"] == "insufficient_repeats"
    assert len(result["groups"]["384"]["runs"]) == 1
    assert result["comparison"] is None and result["tracking_facts"] is None

    partial = synthetic_high()
    del partial["runs"][0]["map"]["chamfer_l1_m"], partial["runs"][0]["map"]["fscores"]
    result = tradeoff.analyze(SAVED, save(tmp_path, partial))
    row = result["groups"]["384"]["runs"][0]
    assert row["chamfer_l1_m"] is None and row["f1_5cm"] is None
    assert {"chamfer_l1_m", "f1_5cm"} <= row["missing"].keys()
    assert result["comparison"]["chamfer_l1_m"]["result"] is None
    assert result["comparison"]["f1_5cm"]["result"] is None
    assert result["comparison"]["ate_rmse_cm"]["result"] == "ranges_overlap"


@pytest.mark.parametrize("chamfer, f1, expected", [
    ((0.080, 0.081), (0.50, 0.51), "all_384_better"),
    ((0.095, 0.096), (0.40, 0.41), "all_384_worse"),
    ((0.080, 0.096), (0.40, 0.51), "ranges_overlap"),
])
def test_rule_facts_have_direction_but_no_verdict(tmp_path, chamfer, f1, expected):
    report = synthetic_high()
    for run, distance, score in zip(report["runs"], chamfer, f1):
        run["map"]["chamfer_l1_m"] = distance
        next(s for s in run["map"]["fscores"] if s["threshold_m"] == 0.05)["fscore"] = score
    lose_pose(report["runs"][1], 50)
    result = tradeoff.analyze(SAVED, save(tmp_path, report))
    assert result["comparison"]["chamfer_l1_m"]["result"] == expected
    assert result["comparison"]["f1_5cm"]["result"] == expected
    worse = [report["runs"][1]["run_id"]]  # one bad repeat is enough to be listed
    facts = result["tracking_facts"]
    assert facts["runs_384_losing_more_poses"] == worse
    assert facts["runs_384_with_lower_timely_share"] == worse
    assert facts["lost_frame_sets_identical"] is False
    assert not {"winner", "recommendation", "verdict"} & (result.keys() | facts.keys())


@pytest.mark.parametrize("field, value", [
    ("timely_poses", 198), ("update_p95_ms", 80.0), ("p95_ms", 10.0), ("completed_updates", 32)])
def test_aggregates_must_match_saved_arrays(tmp_path, field, value):
    report = synthetic_high()
    report["runs"][0]["metrics"][field] = value
    with pytest.raises(ValueError, match=f"metrics.{field}="):
        tradeoff.analyze(SAVED, save(tmp_path, report))
