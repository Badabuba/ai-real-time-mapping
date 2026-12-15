"""One demo session: streaming.replay with observers that turn state into viewer events.

The tracking loop only appends references to a queue. A publisher thread encodes
images and JSON, so its cost is visible as overhead but never blocks on the browser.
"""
from __future__ import annotations

import base64
import json
import queue
import threading
from datetime import datetime, timezone
from pathlib import Path
from time import perf_counter

import cv2
import numpy as np

from rt_mapping.evaluation.trajectory import read_tum_trajectory, trajectory_metrics
from rt_mapping.fusion.voxel import write_ply
from rt_mapping.live.mapping import ColorMapSink
from rt_mapping.streaming import replay
from rt_mapping.tracking import LEGACY, PRESETS, make_tracker
from rt_mapping.tracking_eval import loss_statistics

BUDGET_MS = 1000 / 30
MAX_DEPTH_FAILURES = 5  # consecutive failed depth references before the session gives up
DEPTH_RANGE_M = (0.3, 4.0)


def encode_array(array, dtype):
    return base64.b64encode(np.ascontiguousarray(array, dtype=dtype).tobytes()).decode("ascii")


def encode_jpeg(bgr, width, quality):
    height = round(bgr.shape[0] * width / bgr.shape[1])
    ok, data = cv2.imencode(".jpg", cv2.resize(bgr, (width, height), interpolation=cv2.INTER_AREA),
                            [cv2.IMWRITE_JPEG_QUALITY, quality])
    if not ok:
        raise OSError("JPEG encoding failed")
    return base64.b64encode(data.tobytes()).decode("ascii")


def colorize_depth(depth_m):
    near, far = DEPTH_RANGE_M
    scaled = np.clip((depth_m - near) / (far - near), 0, 1)
    return cv2.applyColorMap((scaled * 255).astype(np.uint8), cv2.COLORMAP_TURBO)


class Hub:
    """Append-only event log of the current session; any number of readers."""

    def __init__(self):
        self.condition = threading.Condition()
        self.generation = 0
        self.events = []

    def reset(self):
        with self.condition:
            self.generation += 1
            self.events = []
            self.condition.notify_all()

    def publish(self, event):
        text = json.dumps(event, allow_nan=False, separators=(",", ":"))
        with self.condition:
            self.events.append(text)
            self.condition.notify_all()

    def read(self, generation, index, timeout=1.0):
        """Events after index; (generation, new events). A changed generation restarts at 0."""
        with self.condition:
            if generation == self.generation and index >= len(self.events):
                self.condition.wait(timeout)
            if generation != self.generation:
                index = 0
            return self.generation, self.events[index:]


class StopSession(Exception):
    pass


class _Materializing:
    """Make a captured frame exist on disk before the depth adapter opens it."""

    def __init__(self, adapter, source):
        self.adapter, self.source = adapter, source

    def predict(self, frame):
        self.source.materialize(frame)
        return self.adapter.predict(frame)


class Session:
    def __init__(self, source, adapter, hub, *, out_dir, interval=3, stride=4, voxel_size_m=0.01,
                 edge_threshold=None, serial=False, hz=30, tracker=LEGACY, resources=lambda: {}):
        if tracker != LEGACY and tracker not in PRESETS:
            raise ValueError(f"unknown tracker {tracker!r}; choose {LEGACY} or one of {sorted(PRESETS)}")
        self.source, self.hub, self.out = source, hub, Path(out_dir)
        self.options = dict(interval=interval, stride=stride, voxel_size_m=voxel_size_m,
                            edge_threshold=edge_threshold, serial=serial, hz=hz,
                            process_res=adapter.config.process_res, tracker=tracker)
        self.tracker = make_tracker(tracker)  # fresh state per session; None = original streaming.track
        self._depth_failures = 0
        adapter.image_root = source.image_root
        self.adapter = adapter
        self.sink = ColorMapSink(_Materializing(adapter, source), source.read_rgb, stride=stride,
                                 voxel_size_m=voxel_size_m, edge_threshold=edge_threshold,
                                 on_update=self._on_update)
        self.resources = resources
        self.stop_requested = threading.Event()
        self._queue = queue.Queue()
        self._arrivals = {}
        self._rows = []
        self._updates = []
        self._began = None

    # --- producer side (tracking thread and depth worker) -------------------

    def _on_row(self, frame, row):
        now = perf_counter()
        self._arrivals[row["frame_id"]] = now - row["latency_ms"] / 1000
        self._rows.append(row)
        path = (self.tracker.info.get("path") if row["T_wc"] is not None else None) if self.tracker else None
        self._queue.put(("frame", now, frame, row, path))
        if self.stop_requested.is_set() or getattr(self.source, "ended", False):
            raise StopSession

    def _on_depth_error(self, exc):
        """A failed depth reference must not end a demo: keep tracking on the previous reference."""
        self._depth_failures += 1
        self.hub.publish(dict(type="warning", t=round(perf_counter() - self._began, 4),
                              message=f"depth update skipped: {type(exc).__name__}: {exc}"))
        if self._depth_failures >= MAX_DEPTH_FAILURES:
            raise RuntimeError(f"depth model failed {MAX_DEPTH_FAILURES} times in a row") from exc

    def _on_update(self, frame, prediction, slots):
        self._depth_failures = 0
        now = perf_counter()
        points, colors, counts = self.sink.map.voxels(slots)
        self._queue.put(("map", now, frame, prediction, slots, points, colors, counts,
                         len(self.sink.map), self.sink.fusion_ms[-1]))

    # --- publisher thread ---------------------------------------------------

    def _frame_event(self, now, frame, row, path):
        pose = row["T_wc"]
        return dict(
            type="frame", t=round(now - self._began, 4), i=row["frame_id"], path=path,
            pose=None if pose is None else [round(v, 5) for line in pose[:3] for v in line],
            latency=round(row["latency_ms"], 2), inliers=row["inliers"], ref=row["reference"],
            slot=row["depth_slot"], submitted=row["submitted"],
            jpeg=encode_jpeg(self.source.read_rgb(frame)[:, :, ::-1], 320, 70))

    def _map_event(self, now, frame, prediction, slots, points, colors, counts, total, fusion_ms):
        arrival = self._arrivals.get(frame.frame_id)
        ready_ms = None if arrival is None else round((now - arrival) * 1000, 1)
        if ready_ms is not None:
            self._updates.append(ready_ms)
        return dict(
            type="map", t=round(now - self._began, 4), i=frame.frame_id, ready_ms=ready_ms,
            infer_ms=round(prediction.inference_ms, 1), fusion_ms=round(fusion_ms, 2), voxels=total,
            n=len(slots), ids=encode_array(slots, "<u4"),
            xyz=encode_array(np.rint(points * 1000).clip(-32767, 32767), "<i2"),  # millimetres
            rgb=encode_array(np.rint(colors), np.uint8), count=encode_array(np.minimum(counts, 255), np.uint8),
            depth=encode_jpeg(colorize_depth(prediction.depth_m), 320, 80))

    def _publish(self):
        last_stats = 0.0
        while True:
            item = self._queue.get()
            if item is None:
                return
            kind, now, *rest = item
            try:
                if kind == "frame":
                    self.hub.publish(self._frame_event(now, *rest))
                else:
                    self.hub.publish(self._map_event(now, *rest))
                if now - last_stats > 1:
                    last_stats = now
                    self.hub.publish(dict(type="stats", t=round(now - self._began, 4), **self.resources()))
            except Exception as exc:  # the viewer must not take the pipeline down
                self.hub.publish(dict(type="error", message=f"publisher: {type(exc).__name__}: {exc}"))

    # --- run ----------------------------------------------------------------

    def run(self):
        """Process the whole source (or until stopped), save results and return the summary."""
        frames = self.source.frames
        self.hub.reset()
        started = datetime.now(timezone.utc)
        self.hub.publish(dict(
            type="start", run_id=self.out.name, started_utc=started.isoformat(timespec="seconds"),
            source=self.source.label, kind=self.source.kind, frames=len(frames),
            size=[frames[0].width, frames[0].height], K=frames[0].K.tolist(),
            budget_ms=round(BUDGET_MS, 2), depth_range_m=DEPTH_RANGE_M, **self.options,
            **self.resources()))
        self._began = perf_counter()
        publisher = threading.Thread(target=self._publish, daemon=True)
        publisher.start()
        stopped = None
        try:
            replay(frames, self.source.read_gray, self.sink, self.sink, interval=self.options["interval"],
                   stride=self.options["stride"], hz=self.options["hz"], serial=self.options["serial"],
                   on_row=self._on_row, tracker=self.tracker, on_depth_error=self._on_depth_error)
        except StopSession:
            stopped = "end of input" if getattr(self.source, "ended", False) else "stopped by user"
        except Exception as exc:
            self.hub.publish(dict(type="error", message=f"{type(exc).__name__}: {exc}"))
            raise
        finally:
            self._queue.put(None)
            publisher.join()
        elapsed = perf_counter() - self._began
        summary = self._save(started, elapsed, stopped)
        self.hub.publish(dict(type="end", t=round(elapsed, 4), **summary["metrics"],
                              ate_rmse_m=summary["trajectory"].get("ate_rmse_m")))
        return summary

    def _save(self, started, elapsed, stopped):
        rows = self._rows
        valid = [r for r in rows if r["T_wc"] is not None]
        latency = [r["latency_ms"] for r in rows]
        loss = loss_statistics([r["T_wc"] is not None for r in rows])
        points, colors = self.sink.map.colored_cloud()
        metrics = dict(
            frames_processed=len(rows), tracked_after_bootstrap=len(valid),
            pose_rate=loss["pose_rate"], loss_runs=loss["loss_runs"], longest_loss=loss["longest_loss"],
            unrecovered_runs=loss["unrecovered_runs"],
            timely_poses=sum(r["latency_ms"] <= BUDGET_MS for r in valid),
            p50_ms=float(np.median(latency)), p95_ms=float(np.percentile(latency, 95)),
            depth_slots=sum(r["depth_slot"] for r in rows), completed_updates=len(self._updates),
            update_p95_ms=float(np.percentile(self._updates, 95)) if self._updates else None,
            fusion_p95_ms=float(np.percentile(self.sink.fusion_ms, 95)),
            voxels=len(points), elapsed_s=elapsed, stopped=stopped, **self.resources())
        if self.source.kind == "dataset":
            try:  # ground truth is read only here, after all processing
                trajectory = trajectory_metrics(
                    [r["timestamp_s"] for r in valid], [r["T_wc"] for r in valid],
                    *read_tum_trajectory(self.source.image_root / "groundtruth.txt"))
            except ValueError as exc:
                trajectory = dict(error=str(exc))
        else:
            trajectory = dict(error="no ground truth for captured input")
        self.out.mkdir(parents=True, exist_ok=True)
        history = {} if self.tracker is None else dict(tracker_history=self.tracker.history)
        (self.out / "frames.json").write_text(json.dumps(dict(rows=rows, update_ready_ms=self._updates) | history))
        write_ply(self.out / "map.ply", points)
        write_color_ply(self.out / "map_color.ply", points, colors)
        report = dict(run_id=self.out.name, started_utc=started.isoformat(), source=self.source.label,
                      options=self.options, model=self.adapter.describe(), metrics=metrics,
                      tracker_config=None if self.tracker is None else self.tracker.config.__dict__,
                      loss_runs=loss["runs"], trajectory=trajectory)
        (self.out / "summary.json").write_text(json.dumps(report, indent=2, allow_nan=False) + "\n",
                                               encoding="utf-8")
        return report


def write_color_ply(path, points, colors):
    header = ("ply\nformat binary_little_endian 1.0\ncomment units meters\n"
              f"element vertex {len(points)}\nproperty float x\nproperty float y\nproperty float z\n"
              "property uchar red\nproperty uchar green\nproperty uchar blue\nend_header\n")
    data = np.empty(len(points), dtype=[("xyz", "<f4", 3), ("rgb", "u1", 3)])
    data["xyz"], data["rgb"] = points, colors
    with Path(path).open("xb") as stream:
        stream.write(header.encode("ascii"))
        stream.write(data.tobytes())


def export_replay(events, template, path):
    """A self-contained page that plays a finished session with no server or network."""
    payload = "[" + ",".join(events).replace("</", "<\\/") + "]"
    marker = "<!--RECORDED-->"
    html = Path(template).read_text(encoding="utf-8")
    if marker not in html:
        raise ValueError("viewer template lacks the recording marker")
    Path(path).write_text(html.replace(marker, f"<script>window.RECORDED={payload};</script>", 1),
                          encoding="utf-8")
