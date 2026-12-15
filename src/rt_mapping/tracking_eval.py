"""Evaluation helpers for streaming tracking: sequence loading, loss statistics, simulation.

Ground truth is read only here, for evaluation and diagnostics, never by the tracker.
"""
from __future__ import annotations

import json
from pathlib import Path

import numpy as np

TUM_SEQUENCES = {
    "xyz": ("tum_fr1_xyz.json", "smoke", 200),
    "desk": ("tum_fr1_desk_development.json", "development", 573),
}


def load_tum(root, name):
    """Verify the frozen split against its manifest, then return every associated frame."""
    from rt_mapping.data import tum
    from rt_mapping.runs.geometry_run import verify_tum_split

    manifest_name, split, count = TUM_SEQUENCES[name]
    manifest = json.loads((Path(root) / "data/manifests" / manifest_name).read_text(encoding="utf-8"))
    folder = Path(root) / manifest["extracted_dir"]
    verify_tum_split(manifest, folder, split, count, folder.with_suffix(".tgz"))
    return folder, tum.load_sequence(folder, sequence_id=manifest["sequence_id"])


def loss_statistics(posed):
    """Loss counts and runs from a per-frame list of booleans (True = a pose was produced).

    A run is a maximal block of consecutive frames without a pose. Recovery time is the
    run length in frames: how long the system stayed without a pose before it produced one
    again. Runs still open at the end of the sequence are counted as unrecovered.
    """
    posed = [bool(x) for x in posed]
    runs, start = [], None
    for i, ok in enumerate(posed):
        if not ok and start is None:
            start = i
        elif ok and start is not None:
            runs.append((start, i - start, True))
            start = None
    if start is not None:
        runs.append((start, len(posed) - start, False))
    recovered = [length for _, length, closed in runs if closed]
    return dict(
        frames=len(posed), posed=sum(posed), lost=len(posed) - sum(posed),
        pose_rate=sum(posed) / max(len(posed), 1),
        loss_runs=len(runs), longest_loss=max((r[1] for r in runs), default=0),
        recovered_runs=len(recovered), unrecovered_runs=len(runs) - len(recovered),
        recovery_rate=len(recovered) / len(runs) if runs else None,
        median_recovery_frames=float(np.median(recovered)) if recovered else None,
        runs=[dict(start=s, length=n, recovered=c) for s, n, c in runs])


class DepthCache:
    """Per-frame DA3 predictions stored by scripts/cache_depth.py (float16 depth, metres)."""

    def __init__(self, path):
        data = np.load(path)
        self.depth = data["depth"]
        self.K_processed = data["K_processed"]
        self.inference_ms = data["inference_ms"]
        self.meta = json.loads(str(data["meta"]))

    def __len__(self):
        return len(self.depth)

    def prediction(self, frame):
        from types import SimpleNamespace

        depth = self.depth[frame.frame_id].astype(np.float32)
        return SimpleNamespace(depth_m=depth, valid_mask=np.isfinite(depth) & (depth > 0),
                               K_processed=self.K_processed)


class _NullFusion:
    def add(self, points):
        pass


def simulate(frames, read_gray, cache, tracker, *, interval=6, delay=3, stride=4):
    """Deterministic replay: same decisions as streaming.replay, depth latency in whole frames.

    A reference submitted at frame i becomes available at frame i + delay (delay=3 matches the
    measured ~80 ms DA3 + fusion update at 30 Hz). One reference may be pending at a time and a
    pose is required to submit, exactly as in the paced replay. Returns rows with the tracker's
    per-frame diagnostics in ``info``. No wall-clock timing is involved except ``track_ms``.
    """
    from time import perf_counter
    from types import SimpleNamespace

    from rt_mapping import streaming

    adapter = SimpleNamespace(predict=lambda frame: cache.prediction(frame))
    fusion = _NullFusion()
    first = frames[0]
    ref, _ = streaming.make_reference(first, read_gray(first), np.eye(4), adapter, fusion, stride)
    rows, updates = [], []
    pending, pose = None, None
    for i, frame in enumerate(frames[1:], start=1):
        if pending is not None and i >= pending[1]:
            ref = pending[0]
            updates.append(dict(frame_id=ref.frame_id, adopted_at=frame.frame_id))
            pending = None
        gray = read_gray(frame)
        started = perf_counter()
        if tracker is None:
            pose, inliers = streaming.track(ref, gray, frame.K, pose)
            info = {}
        else:
            pose, inliers = tracker.track(ref, gray, frame.K, pose, frame_id=frame.frame_id)
            info = dict(tracker.info)
        track_ms = (perf_counter() - started) * 1000
        slot = i % interval == 0
        wanted = tracker is not None and tracker.want_reference
        allowed = tracker is None or tracker.can_submit
        submit = (slot or wanted) and pending is None and pose is not None and allowed
        if submit:
            made, _ = streaming.make_reference(frame, gray, pose, adapter, fusion, stride)
            pending = (made, i + delay)
        rows.append(dict(frame_id=frame.frame_id, timestamp_s=frame.timestamp_s, reference=ref.frame_id,
                         inliers=inliers, depth_slot=slot, submitted=bool(submit), track_ms=track_ms,
                         T_wc=None if pose is None else pose.tolist(), info=info))
    return rows, updates


def trajectory_report(rows, gt):
    """ATE/RPE of the rows that carry a pose, SE(3) alignment without scale. Evaluation only."""
    from rt_mapping.evaluation.trajectory import trajectory_metrics

    valid = [r for r in rows if r["T_wc"] is not None]
    try:
        report = trajectory_metrics([r["timestamp_s"] for r in valid], [r["T_wc"] for r in valid], *gt)
    except ValueError as exc:
        return dict(error=str(exc))
    return {k: report[k] for k in ("matched_poses", "ate_rmse_m", "ate_median_m",
                                   "rpe_translation_rmse_m", "rpe_rotation_rmse_deg")}


def reference_cloud(folder, items, gt_times, gt_poses):
    """Evaluation-only GT cloud (every 8th pixel of GT depth, 0.1-8 m); same sampling as compare_streaming.py."""
    import cv2

    from rt_mapping.data import tum
    from rt_mapping.evaluation.trajectory import associate_timestamps
    from rt_mapping.geometry.projection import back_project

    matches = associate_timestamps([x.frame.timestamp_s for x in items], gt_times)
    chunks = []
    for i, j in matches:
        item = items[i]
        depth = cv2.imread(str(Path(folder) / item.gt_depth_path), cv2.IMREAD_UNCHANGED)
        if depth is None or depth.dtype != np.uint16:
            raise ValueError(f"cannot read GT depth {item.gt_depth_path}")
        z = depth[::8, ::8] / tum.TUM_DEPTH_FACTOR
        v, u = np.nonzero((z >= 0.1) & (z <= 8))
        points = back_project(np.column_stack((u, v)) * 8, z[v, u], item.frame.K)
        chunks.append(points @ gt_poses[j, :3, :3].T + gt_poses[j, :3, 3])
    return np.vstack(chunks)


class ResourceMonitor:
    """Samples GPU utilisation and memory via a long-lived ``nvidia-smi -lms`` process and process CPU time."""

    def __init__(self, period_ms=500):
        self.period_ms, self.samples = period_ms, []
        self._proc = self._thread = None

    def __enter__(self):
        import subprocess
        import threading

        import psutil

        self._cpu0, self._wall0 = psutil.Process().cpu_times(), _now()
        self._psutil = psutil
        try:
            self._proc = subprocess.Popen(
                ["nvidia-smi", "--query-gpu=utilization.gpu,memory.used,power.draw",
                 "--format=csv,noheader,nounits", "-lms", str(self.period_ms)],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        except OSError:
            self._proc = None
        if self._proc is not None:
            def read():
                for line in self._proc.stdout:
                    try:
                        util, mem, power = (float(x) for x in line.split(","))
                        self.samples.append((util, mem, power))
                    except ValueError:
                        pass

            self._thread = threading.Thread(target=read, daemon=True)
            self._thread.start()
        return self

    def __exit__(self, *exc):
        cpu1, wall = self._psutil.Process().cpu_times(), _now() - self._wall0
        self.cpu_cores = ((cpu1.user - self._cpu0.user) + (cpu1.system - self._cpu0.system)) / max(wall, 1e-9)
        if self._proc is not None:
            self._proc.terminate()
            self._proc.wait(timeout=5)
        return False

    def summary(self):
        s = np.array(self.samples) if self.samples else np.zeros((0, 3))
        return dict(process_cpu_cores_mean=float(self.cpu_cores),
                    gpu_util_mean_pct=float(s[:, 0].mean()) if len(s) else None,
                    gpu_util_max_pct=float(s[:, 0].max()) if len(s) else None,
                    gpu_mem_max_mib=float(s[:, 1].max()) if len(s) else None,
                    gpu_power_mean_w=float(s[:, 2].mean()) if len(s) else None, gpu_samples=len(s))


def _now():
    from time import perf_counter

    return perf_counter()
