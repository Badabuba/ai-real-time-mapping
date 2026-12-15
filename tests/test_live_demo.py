"""CPU checks for the demo layer: coloured map, session events, server and capture input."""
import base64
import json
import threading
import urllib.error
import urllib.request
from types import SimpleNamespace

import numpy as np
import pytest

cv2 = pytest.importorskip("cv2")
from rt_mapping import streaming
from rt_mapping.contracts.frame import FrameRecord
from rt_mapping.fusion.voxel import VoxelFusion, depth_points
from rt_mapping.live.mapping import ColorMapSink, depth_edge_keep, sampled_pixels
from rt_mapping.live.server import VIEWER, make_server
from rt_mapping.live.session import Hub, Session, export_replay
from rt_mapping.live.sources import CaptureSource, pinhole_from_fov

K = np.array([[250.0, 0, 160], [0, 250.0, 120], [0, 0, 1.0]])
GRAY = np.random.default_rng(42).integers(0, 256, (240, 320), dtype=np.uint8)


def make_prediction():
    depth = np.full((120, 160), 2.0, dtype=np.float32)
    depth[:10] = 20.0  # beyond the fused range
    return SimpleNamespace(depth_m=depth, valid_mask=depth > 0, inference_ms=1.0,
                           K_processed=np.diag([0.5, 0.5, 1]) @ K)


class FakeAdapter:
    config = SimpleNamespace(process_res=280)
    image_root = None

    def predict(self, frame):
        return make_prediction()

    def describe(self):
        return {"model": "fake"}


class FakeSource:
    kind = "video"
    label = "synthetic"

    def __init__(self, root, count=13):
        self.image_root = root
        self.frames = [FrameRecord("fake", i, i / 30, f"{i}.png", 320, 240, K) for i in range(count)]

    def read_gray(self, frame):
        return GRAY

    def read_rgb(self, frame):
        return np.dstack((GRAY, GRAY, GRAY))

    def materialize(self, frame):
        return None


def test_sampled_pixels_match_fused_points():
    prediction = make_prediction()
    prediction.valid_mask[50:60, 40:80] = False
    for stride in (1, 3, 4):
        points = depth_points(prediction, np.eye(4), pixel_stride=stride)
        v, u = sampled_pixels(prediction, stride)
        assert len(v) == len(points)
        np.testing.assert_allclose(points[:, 2], prediction.depth_m[v, u])
        np.testing.assert_allclose(points[:, 0], (u - 80) / 125 * 2)


def test_edge_filter_drops_both_sides_of_a_step():
    depth = np.ones((4, 6), dtype=np.float32)
    depth[:, 3:] = 2.0
    keep = depth_edge_keep(depth, 0.05)
    assert not keep[:, 2:4].any() and keep[:, :2].all() and keep[:, 4:].all()
    # The threshold is relative: a 1 m step is within 0.6 of the far side only.
    loose = depth_edge_keep(depth, 0.6)
    assert not loose[:, 2].any() and loose[:, 3].all()


def test_colour_sink_builds_the_same_geometry_as_the_reference_fusion():
    frames = FakeSource(None, 7).frames
    reference = VoxelFusion()
    plain = streaming.replay(frames, lambda _: GRAY, FakeAdapter(), reference, interval=2,
                             serial=True, hz=1000)
    updates = []
    sink = ColorMapSink(FakeAdapter(), lambda _: np.full((240, 320, 3), 7, np.uint8), stride=4,
                        on_update=lambda frame, prediction, slots: updates.append(frame.frame_id))
    seen = []
    rows = streaming.replay(frames, lambda _: GRAY, sink, sink, interval=2, serial=True, hz=1000,
                            on_row=lambda frame, row: seen.append(row["frame_id"]))[0]
    assert seen == [r["frame_id"] for r in rows] == [1, 2, 3, 4, 5, 6]
    assert updates == [0, 2, 4, 6]
    assert [r["T_wc"] for r in rows] == [r["T_wc"] for r in plain[0]]
    points, colors = sink.map.colored_cloud()
    np.testing.assert_array_equal(points, reference.cloud()[0])
    assert np.all(colors == 7)


def test_session_publishes_events_and_saves_results(tmp_path):
    hub = Hub()
    session = Session(FakeSource(tmp_path), FakeAdapter(), hub, out_dir=tmp_path / "run",
                      interval=6, serial=True, hz=1000)
    report = session.run()
    events = [json.loads(e) for e in hub.events]
    kinds = [e["type"] for e in events]
    assert kinds[0] == "start" and kinds[-1] == "end" and "error" not in kinds
    assert kinds.count("frame") == 12 and kinds.count("map") == 3
    first_map = next(e for e in events if e["type"] == "map")
    assert len(base64.b64decode(first_map["xyz"])) == 6 * first_map["n"]
    assert len(base64.b64decode(first_map["ids"])) == 4 * first_map["n"]
    assert report["metrics"]["frames_processed"] == 12
    assert report["trajectory"] == {"error": "no ground truth for captured input"}
    for name in ("frames.json", "summary.json", "map.ply", "map_color.ply"):
        assert (tmp_path / "run" / name).is_file()

    export_replay(hub.events, VIEWER, tmp_path / "replay.html")
    page = (tmp_path / "replay.html").read_text(encoding="utf-8")
    assert "window.RECORDED=" in page and "<!--RECORDED-->" not in page


def test_stop_request_ends_the_session(tmp_path):
    session = Session(FakeSource(tmp_path, 40), FakeAdapter(), Hub(), out_dir=tmp_path / "run", hz=200)
    session.stop_requested.set()
    report = session.run()
    assert report["metrics"]["frames_processed"] == 1
    assert report["metrics"]["stopped"] == "stopped by user"


def test_viewer_loads_nothing_from_the_network():
    page = VIEWER.read_text(encoding="utf-8")
    assert "https://" not in page and "src=\"http" not in page


def test_server_serves_page_events_and_local_control_only():
    hub, actions = Hub(), []
    server = make_server(hub, lambda action, options: actions.append((action, options)) or "ok", port=0,
                         config={"trackers": ["legacy"]})
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        assert b"<canvas" in urllib.request.urlopen(base + "/", timeout=5).read()
        hub.publish({"type": "stats"})
        with urllib.request.urlopen(base + "/events", timeout=5) as stream:
            lines = [stream.readline() for _ in range(3)]
        assert lines[0] == b'data: {"type":"reset"}\n' and lines[2] == b'data: {"type":"stats"}\n'
        assert json.loads(urllib.request.urlopen(base + "/config", timeout=5).read()) == {"trackers": ["legacy"]}
        urllib.request.urlopen(urllib.request.Request(base + "/start", method="POST"), timeout=5)
        body = json.dumps({"tracker": "recovery"}).encode()
        urllib.request.urlopen(urllib.request.Request(
            base + "/start", data=body, method="POST", headers={"Content-Type": "application/json"}), timeout=5)
        for bad in (b"not json", b"[1]"):
            with pytest.raises(urllib.error.HTTPError) as error:
                urllib.request.urlopen(urllib.request.Request(base + "/start", data=bad, method="POST"), timeout=5)
            assert error.value.code == 400
        for headers in ({"Origin": "http://evil.example"}, {"Host": "evil.example"}):
            with pytest.raises(urllib.error.HTTPError) as error:
                urllib.request.urlopen(urllib.request.Request(base + "/stop", method="POST",
                                                              headers=headers), timeout=5)
            assert error.value.code == 403
        assert actions == [("start", {}), ("start", {"tracker": "recovery"})]
    finally:
        server.shutdown()
        server.server_close()


def test_capture_source_reads_a_video_file(tmp_path):
    path = tmp_path / "clip.avi"
    writer = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"MJPG"), 30, (320, 180))
    for value in range(0, 200, 20):
        writer.write(np.full((180, 320, 3), value, np.uint8))
    writer.release()
    source = CaptureSource(path, tmp_path / "frames", hfov_deg=90, seconds=5)
    try:
        assert len(source.frames) == 10 and source.size == (640, 360)
        assert source.frames[0].K[0, 0] == pytest.approx(320)
        values = [int(source.read_gray(f).mean()) for f in source.frames]
        assert values == pytest.approx(list(range(0, 200, 20)), abs=3)
        source.materialize(source.frames[3])
        assert int(cv2.imread(str(tmp_path / "frames/frame_000003.png")).mean()) == pytest.approx(60, abs=3)
    finally:
        source.close()


def test_field_of_view_bounds():
    with pytest.raises(ValueError):
        pinhole_from_fov(640, 480, 5)


class FlakyAdapter(FakeAdapter):
    """Depth model that fails on the listed call numbers (1 = the bootstrap frame)."""

    def __init__(self, failing):
        self.calls, self.failing = 0, failing

    def predict(self, frame):
        self.calls += 1
        if self.calls in self.failing:
            raise ValueError("insufficient valid corners for depth reference")
        return make_prediction()


def test_tracker_choices_include_legacy_and_recovery():
    from rt_mapping.tracking import TRACKER_CHOICES, make_tracker

    assert {"legacy", "recovery"} <= set(TRACKER_CHOICES)
    assert make_tracker("legacy") is None
    assert make_tracker("recovery") is not make_tracker("recovery")  # never share state between runs


@pytest.mark.parametrize("name", ["legacy", "recovery"])
def test_session_runs_with_either_tracker_and_records_it(tmp_path, name):
    hub = Hub()
    session = Session(FakeSource(tmp_path), FakeAdapter(), hub, out_dir=tmp_path / "run", interval=3,
                      serial=True, hz=1000, tracker=name)
    report = session.run()
    frames = [json.loads(e) for e in hub.events if json.loads(e)["type"] == "frame"]
    assert len(frames) == 12 and all("path" in f for f in frames)
    assert report["options"]["tracker"] == name
    assert (report["tracker_config"] is None) == (name == "legacy")
    metrics = report["metrics"]
    assert metrics["pose_rate"] == 1 and metrics["longest_loss"] == 0 and metrics["loss_runs"] == 0
    saved = json.loads((tmp_path / "run" / "frames.json").read_text())
    assert ("tracker_history" in saved) == (name != "legacy")
    if name == "recovery":
        assert {f["path"] for f in frames} <= {"direct", "retry", "chain", "reloc"}
        assert len(saved["tracker_history"]) == 12


def test_session_rejects_an_unknown_tracker(tmp_path):
    with pytest.raises(ValueError, match="unknown tracker"):
        Session(FakeSource(tmp_path), FakeAdapter(), Hub(), out_dir=tmp_path / "run", tracker="nope")


def test_one_failed_depth_update_is_a_warning_not_the_end_of_the_session(tmp_path):
    hub = Hub()
    session = Session(FakeSource(tmp_path), FlakyAdapter({3}), hub, out_dir=tmp_path / "run", interval=2,
                      serial=True, hz=1000)
    report = session.run()
    kinds = [json.loads(e)["type"] for e in hub.events]
    assert kinds.count("warning") == 1 and "error" not in kinds and kinds[-1] == "end"
    assert report["metrics"]["frames_processed"] == 12


def test_repeated_depth_failures_end_the_session_with_an_error_event(tmp_path):
    hub = Hub()
    session = Session(FakeSource(tmp_path, 30), FlakyAdapter(set(range(2, 100))), hub,
                      out_dir=tmp_path / "run", interval=2, serial=True, hz=1000)
    with pytest.raises(RuntimeError, match="failed 5 times"):
        session.run()
    kinds = [json.loads(e)["type"] for e in hub.events]
    assert kinds.count("warning") == 5 and kinds[-1] == "error"


def test_replay_depth_errors_raise_without_a_handler():
    frames = FakeSource(None, 7).frames
    with pytest.raises(ValueError, match="insufficient"):
        streaming.replay(frames, lambda _: GRAY, FlakyAdapter({2}), VoxelFusion(), interval=2,
                         serial=True, hz=1000)
