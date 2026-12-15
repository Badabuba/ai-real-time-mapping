"""Experimental RGB odometry. One depth worker, no queued keyframes."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from time import perf_counter, sleep

import cv2
import numpy as np

from rt_mapping.fusion.voxel import depth_points


@dataclass
class Reference:
    gray: np.ndarray
    pixels: np.ndarray
    xyz: np.ndarray
    pose: np.ndarray
    frame_id: int


def make_reference(frame, gray, pose, adapter, fusion, stride):
    prediction = adapter.predict(frame)
    pixels = cv2.goodFeaturesToTrack(gray, 450, 0.01, 9)
    if pixels is None:
        raise ValueError("no corners for depth reference")
    pixels = pixels.reshape(-1, 2)
    h, w = prediction.depth_m.shape
    u, v = ((pixels + 0.5) * [w / frame.width, h / frame.height]).astype(int).T
    z = prediction.depth_m[v, u]
    keep = prediction.valid_mask[v, u] & (z >= 0.1) & (z <= 8)
    if keep.sum() < 12:
        raise ValueError("insufficient valid corners for depth reference")
    rays = cv2.undistortPoints(pixels[keep], frame.K, None).reshape(-1, 2)
    xyz = np.column_stack((rays * z[keep, None], z[keep]))
    fusion.add(depth_points(prediction, pose, pixel_stride=stride))
    return Reference(gray, pixels[keep], xyz, pose, frame.frame_id), perf_counter()


def track(ref, gray, K, previous=None):
    """Estimate current camera relative to a completed depth reference."""
    # Project reference points into the previous view to seed large displacements.
    seed = None
    if previous is not None:
        relative = np.linalg.inv(previous) @ ref.pose
        projected = (ref.xyz @ relative[:3, :3].T + relative[:3, 3]) @ K.T
        seed = ref.pixels.copy()
        front = projected[:, 2] > 0.1
        seed[front] = projected[front, :2] / projected[front, 2:]
    uv, status, error = cv2.calcOpticalFlowPyrLK(
        ref.gray, gray, ref.pixels, seed, winSize=(21, 21), maxLevel=3,
        flags=cv2.OPTFLOW_USE_INITIAL_FLOW if seed is not None else 0)
    keep = (status.ravel() == 1) & (error.ravel() < 25)
    if keep.sum() < 12:
        return None, 0
    xyz, uv = ref.xyz[keep], uv[keep]
    ok, r, t, ids = cv2.solvePnPRansac(
        xyz, uv, K, None, reprojectionError=3.0, iterationsCount=80,
        flags=cv2.SOLVEPNP_EPNP)
    if not ok or ids is None or len(ids) < max(12, 0.4 * len(uv)):
        return None, 0
    idx = ids.ravel()
    r, t = cv2.solvePnPRefineLM(xyz[idx], uv[idx], K, None, r, t)
    inverse = np.eye(4)
    inverse[:3, :3] = cv2.Rodrigues(r)[0].T
    inverse[:3, 3] = -inverse[:3, :3] @ t.ravel()
    return ref.pose @ inverse, len(idx)


def replay(frames, read_gray, adapter, fusion, *, interval=6, stride=4, hz=30, serial=False,
           on_row=None, tracker=None, on_depth_error=None):
    """Bootstrap frame zero separately. Missed depth slots never delay RGB input.

    tracker=None keeps the original track(); a rt_mapping.tracking.Tracker adds the optional
    recovery stages and may ask for extra depth references. Rows keep the same keys either way;
    per-frame tracker diagnostics are in tracker.history. on_row(frame, row), when given, observes
    every row as it is produced (used by the live viewer); its time counts against the next frame.
    A failing depth reference raises by default; with on_depth_error(exc) the run continues on the
    previous reference (the live viewer reports it as a warning). Frame 0 always raises.
    """
    if interval < 1 or stride < 1 or hz <= 0 or len(frames) < 2:
        raise ValueError("need two frames and positive interval, stride and rate")
    begin = perf_counter()
    first = frames[0]
    ref, ready = make_reference(first, read_gray(first), np.eye(4), adapter, fusion, stride)
    rows, updates = [], []
    pending = None
    pose = None

    def collect(job, current):
        try:
            reference, done = job.result()
        except Exception as exc:
            if on_depth_error is None:
                raise
            on_depth_error(exc)
            return current
        updates.append(dict(frame_id=reference.frame_id, ready_ms=(done - due) * 1000))
        return reference

    with ThreadPoolExecutor(max_workers=1) as pool:
        start = perf_counter()
        for i, frame in enumerate(frames[1:]):
            arrival = start + i / hz
            delay = arrival - perf_counter()
            if delay > 0:
                sleep(delay)
            if pending is not None and pending.done():
                ref = collect(pending, ref)
                pending = None
            gray = read_gray(frame)
            if tracker is None:
                pose, inliers = track(ref, gray, frame.K, pose)
            else:
                pose, inliers = tracker.track(ref, gray, frame.K, pose, frame_id=frame.frame_id)
            reference_id = ref.frame_id
            slot = (i + 1) % interval == 0
            wanted = tracker is not None and tracker.want_reference
            allowed = tracker is None or tracker.can_submit
            submit = (slot or wanted) and pending is None and pose is not None and allowed
            if submit:
                due = arrival
                pending = pool.submit(make_reference, frame, gray, pose, adapter, fusion, stride)
                if serial:
                    ref = collect(pending, ref)
                    pending = None
            rows.append(dict(frame_id=frame.frame_id, timestamp_s=frame.timestamp_s,
                             reference=reference_id, inliers=inliers, depth_slot=slot,
                             submitted=submit, latency_ms=(perf_counter() - arrival) * 1000,
                             T_wc=None if pose is None else pose.tolist()))
            if on_row is not None:  # observer; its time counts against the next frame
                on_row(frame, rows[-1])
        if pending is not None:
            collect(pending, ref)
    return rows, updates, ready - begin, perf_counter() - start
