"""CPU-only checks for streaming pose convention and bounded depth scheduling."""
from types import SimpleNamespace

import numpy as np
import pytest

cv2 = pytest.importorskip("cv2")
from rt_mapping import streaming
from rt_mapping.fusion.voxel import VoxelFusion


def scene():
    gray = np.random.default_rng(42).integers(0, 256, (240, 320), dtype=np.uint8)
    K = np.array([[250., 0, 160], [0, 250., 120], [0, 0, 1.]])
    frames = [SimpleNamespace(frame_id=i, K=K, width=320, height=240, timestamp_s=i / 30)
              for i in range(7)]
    depth = np.full((120, 160), 2., dtype=np.float32)
    prediction = SimpleNamespace(depth_m=depth, valid_mask=depth > 0,
                                 K_processed=np.diag([0.5, 0.5, 1]) @ K)
    return gray, frames, SimpleNamespace(predict=lambda frame: prediction)


def test_pose_is_camera_to_world():
    gray, frames, adapter = scene()
    pose = np.eye(4)
    pose[0, 3] = 1.
    ref, _ = streaming.make_reference(frames[0], gray, pose, adapter, VoxelFusion(), 4)
    estimate, count = streaming.track(ref, np.roll(gray, 5, axis=1), frames[0].K)
    assert count > 50
    np.testing.assert_allclose(estimate[:3, 3], [0.96, 0, 0], atol=0.005)


def test_serial_reference_and_fusion():
    gray, frames, adapter = scene()
    fusion = VoxelFusion()
    rows, updates, _, _ = streaming.replay(frames, lambda _: gray, adapter, fusion,
                                            interval=2, serial=True, hz=1000)
    assert [r["reference"] for r in rows] == [0, 0, 2, 2, 4, 4]
    assert [u["frame_id"] for u in updates] == [2, 4, 6]
    assert fusion.input_points == 4 * 30 * 40


def test_busy_worker_skips_slots_and_drains(monkeypatch):
    gray, frames, adapter = scene()
    from threading import Event
    release = Event()
    predict = adapter.predict

    def delayed(frame):
        if frame.frame_id:
            assert release.wait(timeout=5)
        return predict(frame)

    def read(frame):
        if frame.frame_id == 6:
            release.set()
        return gray

    adapter.predict = delayed
    monkeypatch.setattr(streaming, "track", lambda *_: (np.eye(4), 40))
    rows, updates, _, _ = streaming.replay(frames, read, adapter, VoxelFusion(), interval=1, hz=1000)
    assert [u["frame_id"] for u in updates] == [1]
    assert all(r["reference"] == 0 for r in rows)


def test_failed_pose_never_enters_map(monkeypatch):
    gray, frames, adapter = scene()
    monkeypatch.setattr(streaming, "track", lambda *_: (None, 0))
    rows, updates, _, _ = streaming.replay(frames, lambda _: gray, adapter, VoxelFusion(),
                                            interval=1, hz=1000)
    assert updates == []
    assert all(r["T_wc"] is None and not r["submitted"] for r in rows)
