"""Frame sources for the demo: verified TUM sequences, a video file or a camera.

Every source offers frames (FrameRecord list), read_gray(frame), read_rgb(frame),
image_root and materialize(frame). materialize() makes frame.image_path exist
under image_root before the depth adapter reads it.
"""
from __future__ import annotations

import json
import math
import threading
from pathlib import Path

import cv2
import numpy as np

from rt_mapping.contracts.frame import FrameRecord
from rt_mapping.data import tum
from rt_mapping.evaluation.trajectory import associate_timestamps
from rt_mapping.geometry.projection import back_project
from rt_mapping.runs.geometry_run import verify_tum_split

TUM_SEQUENCES = {
    "xyz": ("tum_fr1_xyz.json", "smoke", 200),
    "desk": ("tum_fr1_desk_development.json", "development", 573),
}


def load_tum(root, name):
    """Verify the frozen split against its manifest, then return every associated frame."""
    manifest_name, split, count = TUM_SEQUENCES[name]
    manifest = json.loads((Path(root) / "data/manifests" / manifest_name).read_text(encoding="utf-8"))
    folder = Path(root) / manifest["extracted_dir"]
    verify_tum_split(manifest, folder, split, count, folder.with_suffix(".tgz"))
    return folder, tum.load_sequence(folder, sequence_id=manifest["sequence_id"])


def reference_cloud(folder, items, gt_times, gt_poses):
    """Evaluation-only GT cloud; same sampling as scripts/compare_streaming.py."""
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


class TumSource:
    kind = "dataset"

    def __init__(self, root, name, start=0, count=None):
        folder, items = load_tum(root, name)
        items = items[start:None if count is None else start + count]
        if len(items) < 2:
            raise ValueError("need at least two frames")
        self.items, self.image_root = items, folder
        self.frames = [x.frame for x in items]
        self.label = f"TUM fr1/{name}, frames {start}-{start + len(items) - 1}, recorded RGB"

    def read_gray(self, frame):
        gray = cv2.imread(str(self.image_root / frame.image_path), cv2.IMREAD_GRAYSCALE)
        if gray is None:
            raise OSError(frame.image_path)
        return gray

    def read_rgb(self, frame):
        image = cv2.imread(str(self.image_root / frame.image_path), cv2.IMREAD_COLOR)
        if image is None:
            raise OSError(frame.image_path)
        return image[:, :, ::-1]

    def materialize(self, frame):
        return None


def pinhole_from_fov(width, height, hfov_deg):
    """Approximate K for an uncalibrated camera: square pixels, centred principal point."""
    if not 20 <= hfov_deg <= 140:
        raise ValueError("horizontal field of view must be within 20-140 degrees")
    focal = width / 2 / math.tan(math.radians(hfov_deg) / 2)
    return np.array([[focal, 0, (width - 1) / 2], [0, focal, (height - 1) / 2], [0, 0, 1.0]])


class CaptureSource:
    """Video file (every frame in order, about 30 Hz) or camera (latest frame).

    Intrinsics are guessed from the field of view, so depth scale and poses are
    approximate and there is no ground truth.
    """

    WIDTH = 640

    def __init__(self, target, image_root, *, hfov_deg=65.0, seconds=60, hz=30):
        self.is_camera = isinstance(target, int)
        self.kind = "camera" if self.is_camera else "video"
        self._capture = cv2.VideoCapture(target, cv2.CAP_DSHOW) if self.is_camera else cv2.VideoCapture(str(target))
        ok, first = self._capture.read()
        if not ok:
            raise OSError(f"cannot read from {target!r}")
        height, width = first.shape[:2]
        self.size = (self.WIDTH, round(height * self.WIDTH / width))
        self._latest = cv2.resize(first, self.size, interpolation=cv2.INTER_AREA)
        fps = self._capture.get(cv2.CAP_PROP_FPS)
        self._step = 1 if self.is_camera or not fps or fps != fps else max(1, round(fps / hz))
        count = seconds * hz
        if not self.is_camera:
            total = int(self._capture.get(cv2.CAP_PROP_FRAME_COUNT))
            if total > 0:
                count = min(count, total // self._step)
        if count < 2:
            raise ValueError("the input is shorter than two frames")
        K = pinhole_from_fov(*self.size, hfov_deg)
        self.image_root = Path(image_root)
        self.image_root.mkdir(parents=True, exist_ok=True)
        self.frames = [FrameRecord("capture", i, i / hz, f"frame_{i:06d}.png", *self.size, K)
                       for i in range(count)]
        origin = "laptop camera" if self.is_camera else f"video file {Path(target).name}"
        self.label = f"{origin}, assumed horizontal FOV {hfov_deg:g} deg (uncalibrated)"
        self._images = {}
        self._lock = threading.Lock()
        self._closed = False
        self._thread = None
        self.ended = False
        if self.is_camera:
            self._thread = threading.Thread(target=self._grab, daemon=True)
            self._thread.start()

    def _grab(self):
        while not self._closed:
            ok, image = self._capture.read()
            if not ok:
                self.ended = True
                return
            image = cv2.resize(image, self.size, interpolation=cv2.INTER_AREA)
            with self._lock:
                self._latest = image

    def _next(self, frame_id):
        if self.is_camera:
            with self._lock:
                return self._latest
        if frame_id == 0:
            return self._latest
        for _ in range(self._step - 1):
            self._capture.grab()
        ok, image = self._capture.read()
        if not ok:
            self.ended = True
            return self._latest
        self._latest = cv2.resize(image, self.size, interpolation=cv2.INTER_AREA)
        return self._latest

    def read_gray(self, frame):
        image = self._next(frame.frame_id)
        with self._lock:
            self._images[frame.frame_id] = image
            self._images.pop(frame.frame_id - 300, None)
        return cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)

    def read_bgr(self, frame):
        with self._lock:
            return self._images[frame.frame_id]

    def read_rgb(self, frame):
        return self.read_bgr(frame)[:, :, ::-1]

    def materialize(self, frame):
        if not cv2.imwrite(str(self.image_root / frame.image_path), self.read_bgr(frame)):
            raise OSError(f"cannot write {frame.image_path}")

    def close(self):
        self._closed = True
        if self._thread is not None:
            self._thread.join(timeout=2)
        self._capture.release()
