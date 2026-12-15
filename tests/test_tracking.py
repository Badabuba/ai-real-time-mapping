"""CPU-only checks for the configurable tracker: success, loss, recovery and baseline parity."""
from types import SimpleNamespace

import numpy as np
import pytest

cv2 = pytest.importorskip("cv2")
from rt_mapping import streaming
from rt_mapping.fusion.voxel import VoxelFusion
from rt_mapping.tracking import PRESETS, Tracker, TrackerConfig, make_tracker
from rt_mapping.tracking_eval import loss_statistics, simulate, trajectory_report

K = np.array([[250., 0, 160], [0, 250., 120], [0, 0, 1.]])


def texture(seed=42, size=(240, 320)):
    noise = np.random.default_rng(seed).integers(0, 256, size, dtype=np.uint8)
    return cv2.GaussianBlur(noise, (0, 0), 1.2)


def reference(gray, pose=None):
    frame = SimpleNamespace(frame_id=0, K=K, width=320, height=240, timestamp_s=0.)
    depth = np.full((120, 160), 2., dtype=np.float32)
    prediction = SimpleNamespace(depth_m=depth, valid_mask=depth > 0, K_processed=np.diag([.5, .5, 1]) @ K)
    adapter = SimpleNamespace(predict=lambda f: prediction)
    ref, _ = streaming.make_reference(frame, gray, np.eye(4) if pose is None else pose, adapter, VoxelFusion(), 4)
    return ref


def shifted(gray, dx):
    """Camera moved so the image content shifts right by dx pixels (dx>0 means camera x decreases)."""
    return np.roll(gray, dx, axis=1)


def test_baseline_tracker_equals_legacy_track():
    gray = texture()
    ref = reference(gray)
    image = shifted(gray, 5)
    legacy = streaming.track(ref, image, K)
    tracker = Tracker()
    pose, count = tracker.track(ref, image, K, None, frame_id=1)
    assert count == legacy[1] > 50
    np.testing.assert_array_equal(pose, legacy[0])
    assert tracker.info["path"] == "direct"


def test_baseline_tracker_equals_legacy_with_previous_pose():
    gray = texture()
    ref = reference(gray)
    previous = streaming.track(ref, shifted(gray, 4), K)[0]
    image = shifted(gray, 8)
    legacy = streaming.track(ref, image, K, previous)
    pose, count = Tracker().track(ref, image, K, previous, frame_id=2)
    np.testing.assert_array_equal(pose, legacy[0])
    assert count == legacy[1]


def test_successful_tracking_reports_pose_convention():
    gray = texture()
    ref = reference(gray, np.diag([1., 1, 1, 1]) + np.array([[0, 0, 0, 1.], [0] * 4, [0] * 4, [0] * 4]))
    pose, count = Tracker().track(ref, shifted(gray, 5), K, None, frame_id=1)
    assert count > 50
    np.testing.assert_allclose(pose[:3, 3], [0.96, 0, 0], atol=0.01)


@pytest.mark.parametrize("name", sorted(PRESETS))
def test_unrelated_image_is_loss_never_a_pose(name):
    ref = reference(texture())
    tracker = make_tracker(name)
    pose, count = tracker.track(ref, texture(seed=7), K, None, frame_id=1)
    assert pose is None and count == 0
    assert tracker.info["path"] is None and tracker.info["reason"] != "ok"


def test_blank_and_tiny_images_are_loss():
    ref = reference(texture())
    for image in (np.zeros((240, 320), np.uint8), np.full((240, 320), 255, np.uint8)):
        assert Tracker(PRESETS["recovery_orb"]).track(ref, image, K, None, frame_id=1) == (None, 0)


def test_insufficient_correspondences_are_rejected():
    ref = reference(texture())
    few = SimpleNamespace(gray=ref.gray, pixels=ref.pixels[:8], xyz=ref.xyz[:8], pose=ref.pose, frame_id=0)
    tracker = Tracker()
    assert tracker.track(few, shifted(texture(), 3), K, None, frame_id=1) == (None, 0)
    assert tracker.info["reason"] in ("few_lk", "few_points")


def test_invalid_depth_reference_is_not_built():
    gray = texture()
    frame = SimpleNamespace(frame_id=0, K=K, width=320, height=240, timestamp_s=0.)
    depth = np.full((120, 160), 20., dtype=np.float32)  # beyond the 8 m limit
    prediction = SimpleNamespace(depth_m=depth, valid_mask=depth > 0, K_processed=K)
    with pytest.raises(ValueError, match="insufficient valid corners"):
        streaming.make_reference(frame, gray, np.eye(4), SimpleNamespace(predict=lambda f: prediction),
                                 VoxelFusion(), 4)


def walk(gray, tracker, steps, step_px):
    """Frame-by-frame tracking as replay does it, previous pose passed along."""
    ref, pose, results = reference(gray), None, []
    for t in range(1, steps + 1):
        pose, count = tracker.track(ref, shifted(gray, t * step_px), K, pose, frame_id=t)
        results.append((pose, count))
    return ref, results


def test_chain_survives_when_direct_lk_cannot_reach_the_reference():
    """The camera drifted 130 px from the reference and the previous pose is unknown (after a loss)."""
    gray = texture()
    chain = Tracker(TrackerConfig(chain=True))
    base = Tracker()
    ref, results = walk(gray, chain, 13, 10)
    assert all(p is not None for p, _ in results), "walking with a valid seed must track"
    far = shifted(gray, 140)
    lost = base.track(ref, far, K, None, frame_id=14)
    assert lost == (None, 0), "premise: unseeded LK from the reference cannot reach 140 px"
    near = shifted(gray, 130 + 10)  # 10 px beyond the last tracked frame
    pose, count = chain.track(ref, near, K, None, frame_id=14)
    assert pose is not None and count >= 12 and chain.info["path"] == "chain"
    expected = 130 * 2 / 250 + 10 * 2 / 250
    assert abs(abs(pose[0, 3]) - expected) < 0.05  # 140 px at 2 m depth and f=250: 1.12 m


def test_chain_does_not_bridge_a_long_gap():
    gray = texture()
    chain = Tracker(TrackerConfig(chain=True, chain_max_gap=2))
    ref, _ = walk(gray, chain, 5, 10)
    pose, _ = chain.track(ref, shifted(gray, 140), K, None, frame_id=12)  # 7 frames after the last pose
    assert pose is None
    assert chain.info["reason"] in ("chain_stale", "few_lk", "few_inliers", "pnp_failed")


def test_forward_backward_check_rejects_inconsistent_flow():
    gray = texture()
    ref = reference(gray)
    plain, strict = Tracker(), Tracker(TrackerConfig(fb_px=1.5))
    plain.track(ref, shifted(gray, 5), K, None, frame_id=1)
    strict.track(ref, shifted(gray, 5), K, None, frame_id=1)
    assert strict.info["fb_keep"] <= strict.info["lk_keep"]
    assert strict.info["path"] == "direct" and strict.info["inliers"] > 50


def test_retry_unseeded_recovers_from_a_wrong_seed():
    gray = texture()
    ref = reference(gray)
    wrong = np.eye(4)
    wrong[0, 3] = -2.0  # previous pose far off: the projected seed points to the wrong place
    image = shifted(gray, 5)
    assert Tracker().track(ref, image, K, wrong, frame_id=1) == (None, 0)
    retry = Tracker(TrackerConfig(retry_unseeded=True))
    pose, count = retry.track(ref, image, K, wrong, frame_id=1)
    assert pose is not None and count > 50 and retry.info["path"] == "retry"


def test_relocalization_uses_orb_against_recent_references():
    gray = texture()
    ref = reference(gray)
    tracker = Tracker(TrackerConfig(relocalize=True))
    tracker.track(ref, gray, K, None, frame_id=0)  # registers the keyframe
    image = cv2.warpAffine(gray, np.float32([[1, 0, 25], [0, 1, 6]]), (320, 240))
    pose, count = tracker.track(ref, texture(seed=9), K, None, frame_id=1)
    assert pose is None  # unrelated scene must not relocalize
    pose, count = tracker.track(ref, image, K, None, frame_id=2)
    assert pose is None or count >= tracker.config.reloc_min_inliers


def test_adaptive_reference_and_quality_gate_flags():
    gray = texture()
    ref = reference(gray)
    tracker = Tracker(TrackerConfig(adaptive_inliers=10_000, min_reference_inliers=10_000))
    pose, _ = tracker.track(ref, shifted(gray, 3), K, None, frame_id=1)
    assert pose is not None and tracker.want_reference and not tracker.can_submit
    relaxed = Tracker(TrackerConfig(adaptive_inliers=1, min_reference_inliers=5))
    relaxed.track(ref, shifted(gray, 3), K, None, frame_id=1)
    assert not relaxed.want_reference and relaxed.can_submit
    relaxed.track(ref, texture(seed=3), K, None, frame_id=2)
    assert not relaxed.want_reference and not relaxed.can_submit  # a loss never allows a new reference


def test_history_records_every_frame():
    gray = texture()
    tracker = Tracker()
    walk(gray, tracker, 3, 4)
    tracker.track(reference(gray), texture(seed=5), K, None, frame_id=9)
    assert [h["frame_id"] for h in tracker.history] == [1, 2, 3, 9]
    assert tracker.history[-1]["reason"] != "ok"


def test_unknown_preset_is_an_error():
    with pytest.raises(ValueError, match="unknown tracker preset"):
        make_tracker("nope")
    assert make_tracker(None) is None


# ---------------------------------------------------------------- replay integration
def scene(n=8):
    gray = texture()
    frames = [SimpleNamespace(frame_id=i, K=K, width=320, height=240, timestamp_s=i / 30) for i in range(n)]
    depth = np.full((120, 160), 2., dtype=np.float32)
    prediction = SimpleNamespace(depth_m=depth, valid_mask=depth > 0, K_processed=np.diag([.5, .5, 1]) @ K)
    return gray, frames, SimpleNamespace(predict=lambda f: prediction)


def poses(rows):
    return [None if r["T_wc"] is None else np.array(r["T_wc"]) for r in rows]


def test_replay_with_baseline_tracker_matches_legacy_replay():
    gray, frames, adapter = scene()
    images = {f.frame_id: shifted(gray, 2 * f.frame_id) for f in frames}
    read = lambda f: images[f.frame_id]
    legacy = streaming.replay(frames, read, adapter, VoxelFusion(), interval=2, serial=True, hz=1000)
    tracked = streaming.replay(frames, read, adapter, VoxelFusion(), interval=2, serial=True, hz=1000,
                               tracker=Tracker())
    for a, b in zip(poses(legacy[0]), poses(tracked[0])):
        np.testing.assert_array_equal(a, b)
    assert [r["reference"] for r in legacy[0]] == [r["reference"] for r in tracked[0]]
    assert legacy[0][0].keys() == tracked[0][0].keys()


def test_replay_failed_pose_never_enters_map_with_tracker():
    gray, frames, adapter = scene()
    fusion = VoxelFusion()
    seen = []
    read = lambda f: gray if f.frame_id == 0 else texture(seed=100 + f.frame_id)
    rows, updates, _, _ = streaming.replay(frames, read, adapter, fusion, interval=1, serial=True, hz=1000,
                                           tracker=Tracker(PRESETS["recovery_orb"]),
                                           on_row=lambda frame, row: seen.append(row["frame_id"]))
    assert all(r["T_wc"] is None and not r["submitted"] for r in rows)
    assert updates == [] and fusion.input_points == 30 * 40  # only the bootstrap frame
    assert seen == [r["frame_id"] for r in rows]  # on_row sees every row, including losses


def test_replay_on_row_receives_rows_in_order_and_is_optional():
    gray, frames, adapter = scene()
    got = []
    rows, *_ = streaming.replay(frames, lambda f: gray, adapter, VoxelFusion(), interval=3, serial=True,
                                hz=1000, on_row=lambda frame, row: got.append((frame.frame_id, row)))
    assert [g[0] for g in got] == [r["frame_id"] for r in rows]
    assert all(g[1] is r for g, r in zip(got, rows))


def test_replay_adaptive_reference_requests_extra_updates():
    gray, frames, adapter = scene(10)
    images = {f.frame_id: shifted(gray, f.frame_id) for f in frames}
    read = lambda f: images[f.frame_id]
    config = TrackerConfig(adaptive_inliers=10_000)
    _, updates, _, _ = streaming.replay(frames, read, adapter, VoxelFusion(), interval=100, serial=True,
                                        hz=1000, tracker=Tracker(config))
    assert len(updates) >= 2  # no depth slot falls inside 9 frames, yet references were refreshed
    _, base_updates, _, _ = streaming.replay(frames, read, adapter, VoxelFusion(), interval=100, serial=True,
                                             hz=1000, tracker=Tracker())
    assert base_updates == []


def test_replay_quality_gate_blocks_weak_references():
    gray, frames, adapter = scene(8)
    images = {f.frame_id: shifted(gray, f.frame_id) for f in frames}
    gate = TrackerConfig(min_reference_inliers=10_000)
    _, updates, _, _ = streaming.replay(frames, lambda f: images[f.frame_id], adapter, VoxelFusion(), interval=2,
                                        serial=True, hz=1000, tracker=Tracker(gate))
    assert updates == []


# ---------------------------------------------------------------- evaluation helpers
def test_loss_statistics_runs_and_recovery():
    stats = loss_statistics([True, True, False, False, True, True, False, True, False, False])
    assert (stats["lost"], stats["loss_runs"], stats["longest_loss"]) == (5, 3, 2)
    assert stats["recovered_runs"] == 2 and stats["unrecovered_runs"] == 1
    assert stats["recovery_rate"] == pytest.approx(2 / 3) and stats["median_recovery_frames"] == 1.5
    assert stats["runs"][-1] == dict(start=8, length=2, recovered=False)
    assert loss_statistics([True] * 4)["recovery_rate"] is None


def test_simulate_reports_losses_and_never_reuses_a_pose():
    gray = texture()
    frames = [SimpleNamespace(frame_id=i, K=K, width=320, height=240, timestamp_s=i / 30) for i in range(9)]
    depth = np.full((9, 120, 160), 2., dtype=np.float16)
    cache = SimpleNamespace(prediction=lambda f: SimpleNamespace(
        depth_m=depth[f.frame_id].astype(np.float32), valid_mask=np.ones((120, 160), bool),
        K_processed=np.diag([.5, .5, 1]) @ K))
    images = {i: (gray if i < 4 else texture(seed=50 + i)) for i in range(9)}
    rows, updates = simulate(frames, lambda f: images[f.frame_id], cache, Tracker(), interval=2, delay=1)
    posed = [r["T_wc"] is not None for r in rows]
    assert posed[:3] == [True, True, True] and not any(posed[4:])
    assert all(r["T_wc"] is None for r in rows if r["inliers"] == 0)
    report = trajectory_report(rows, (np.arange(9) / 30., np.tile(np.eye(4), (9, 1, 1))))
    assert "degenerate" in report["error"]  # evaluation degrades to an error record, not an exception


# Row keys read by the live viewer (src/rt_mapping/live/session.py on feature/yulian-final-integration).
VIEWER_ROW_KEYS = {"frame_id", "timestamp_s", "reference", "inliers", "depth_slot", "submitted",
                   "latency_ms", "T_wc"}


@pytest.mark.parametrize("name", [None, "baseline", "chain_retry_adaptive", "recovery"])
def test_rows_keep_the_live_viewer_contract_for_every_tracker(name):
    gray, frames, adapter = scene()
    seen = []
    rows, *_ = streaming.replay(frames, lambda f: gray, adapter, VoxelFusion(), interval=2, serial=True, hz=1000,
                                tracker=make_tracker(name), on_row=lambda frame, row: seen.append(dict(row)))
    assert all(set(r) == VIEWER_ROW_KEYS for r in rows)
    assert len(seen) == len(rows) and all(isinstance(r["inliers"], int) for r in rows)
    assert all(r["T_wc"] is None or np.array(r["T_wc"]).shape == (4, 4) for r in rows)


def test_keyframe_bank_relocalizes_after_the_reference_is_lost():
    """The current reference shows another place; a banked keyframe shows the place the camera returned to."""
    import dataclasses

    place_a, place_b = texture(seed=1), texture(seed=2)
    bank_ref = reference(place_a)
    current = dataclasses.replace(reference(place_b), frame_id=5)
    returned = shifted(place_a, 6)
    base = Tracker(TrackerConfig(chain=True))
    assert base.track(current, returned, K, None, frame_id=9) == (None, 0)
    tracker = Tracker(TrackerConfig(chain=True, reloc_lk=True))
    tracker.track(bank_ref, place_a, K, None, frame_id=1)  # registers the keyframe, quality 10000 for frame 0
    tracker.track(current, texture(seed=3), K, None, frame_id=8)  # lost: nothing matches
    pose, count = tracker.track(current, returned, K, None, frame_id=9)
    assert pose is not None and count >= 25
    assert tracker.info["path"] == "reloc" and tracker.info["reloc_keyframe"] == 0
    assert abs(pose[0, 3] + 6 * 2 / 250) < 0.01  # pose is expressed in the keyframe's world frame


def test_weakly_anchored_references_are_not_banked():
    import dataclasses

    weak = dataclasses.replace(reference(texture(seed=4)), frame_id=30)
    tracker = Tracker(TrackerConfig(reloc_lk=True))
    tracker.track(weak, texture(seed=4), K, None, frame_id=31)
    assert [r.frame_id for r in tracker._keyframes] == []  # frame 30 has no recorded pose quality
    tracker._quality[30] = 10
    tracker._ref_id = None
    tracker.track(weak, texture(seed=4), K, None, frame_id=32)
    assert tracker._keyframes == []
    tracker._quality[30] = 200
    tracker._ref_id = None
    tracker.track(weak, texture(seed=4), K, None, frame_id=33)
    assert [r.frame_id for r in tracker._keyframes] == [30]
