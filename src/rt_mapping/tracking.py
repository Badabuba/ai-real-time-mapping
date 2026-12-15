"""Configurable RGB tracker for the streaming odometry (baseline plus optional recovery).

``TrackerConfig()`` reproduces ``rt_mapping.streaming.track`` exactly; every improvement is an
explicit opt-in flag so that baseline and improved behaviour can be compared on identical
inputs. The tracker never reads ground truth and never fabricates a pose: when no stage
produces a validated PnP solution it returns ``(None, 0)``.

Pipeline per frame (later stages run only when earlier ones fail):

1. direct:   Lucas-Kanade from the depth reference frame (seeded by projecting the reference
             points through the previous pose), then PnP + RANSAC + LM refinement.
2. retry:    the same without the projected seed (``retry_unseeded``).
3. chain:    Lucas-Kanade from the previous *successful* frame for the 3D-anchored tracks that
             were inliers there (``chain``). Displacements between consecutive frames are small,
             so tracks survive after the reference frame is no longer visible.
4. relocalize: ORB matches against recent depth references (``relocalize``), only while lost.
"""
from __future__ import annotations

from dataclasses import dataclass
from time import perf_counter

import cv2
import numpy as np


@dataclass(frozen=True)
class TrackerConfig:
    # --- baseline parameters (defaults reproduce streaming.track) ---
    lk_error_px: float = 25.0
    min_points: int = 12
    reproj_px: float = 3.0
    ransac_iterations: int = 80
    min_inlier_fraction: float = 0.4
    # --- optional improvements, all off by default ---
    fb_px: float | None = None          # forward-backward LK consistency threshold
    retry_unseeded: bool = False        # repeat LK without the projected seed if PnP failed
    velocity_seed: bool = False         # seed with constant-velocity prediction (seed only)
    chain: bool = False                 # frame-to-frame propagation of 3D-anchored tracks
    chain_max_gap: int = 5              # frames a chain may bridge without a new pose
    adaptive_inliers: int | None = None  # ask for a new reference when inliers drop below this
    min_reference_inliers: int | None = None  # never anchor a new reference on a pose weaker than this
    retry_wide: bool = False            # unseeded retry uses a 31 px window and 4 pyramid levels
    relocalize: bool = False            # ORB matching against the keyframe bank while lost
    reloc_lk: bool = False              # also try unseeded wide LK against banked keyframes while lost
    reloc_keyframes: int = 24           # bank size (the first keyframe is never evicted)
    reloc_spacing: int = 10             # minimum frame distance between banked keyframes
    reloc_min_quality: int = 60         # banked keyframes were anchored on at least this many inliers
    reloc_lk_tries: int = 3             # keyframes tried per attempt (round robin)
    reloc_every: int = 1                # attempt relocalization on every n-th consecutive lost frame
    reloc_min_inliers: int = 25
    diagnostics: bool = False           # extra per-frame measurements (costs a little time)

    def label(self):
        flags = [name for name in ("retry_unseeded", "retry_wide", "velocity_seed", "chain", "relocalize",
                                   "reloc_lk")
                 if getattr(self, name)]
        if self.fb_px is not None:
            flags.append(f"fb{self.fb_px:g}")
        if self.adaptive_inliers is not None:
            flags.append(f"adapt{self.adaptive_inliers}")
        if self.min_reference_inliers is not None:
            flags.append(f"gate{self.min_reference_inliers}")
        return "+".join(flags) or "baseline"


# Named presets used by experiments and the CLI (--tracker).
PRESETS = {
    # the original tracker; identical results to streaming.track
    "baseline": TrackerConfig(),
    # single-feature ablations
    "retry": TrackerConfig(retry_unseeded=True),
    "fb": TrackerConfig(fb_px=1.5),
    "velocity": TrackerConfig(velocity_seed=True),
    "adaptive": TrackerConfig(adaptive_inliers=120),
    "chain": TrackerConfig(chain=True),
    "reloc": TrackerConfig(relocalize=True),
    # combinations
    "chain_adaptive": TrackerConfig(chain=True, adaptive_inliers=120),
    "chain_retry": TrackerConfig(chain=True, retry_unseeded=True),
    "chain_fb": TrackerConfig(chain=True, fb_px=1.5),
    "chain_vel": TrackerConfig(chain=True, retry_unseeded=True, adaptive_inliers=120, velocity_seed=True),
    "chain_gate": TrackerConfig(chain=True, retry_unseeded=True, adaptive_inliers=120, min_reference_inliers=60),
    "chain_wide": TrackerConfig(chain=True, retry_unseeded=True, retry_wide=True, adaptive_inliers=120),
    "chain_wide_gate": TrackerConfig(chain=True, retry_unseeded=True, retry_wide=True, adaptive_inliers=120,
                                     min_reference_inliers=60),
    # stage 1-3 recovery without relocalization
    "chain_retry_adaptive": TrackerConfig(chain=True, retry_unseeded=True, adaptive_inliers=120),
    # stage 1-3 plus keyframe-bank relocalization by LK (one keyframe per lost frame): the proposed tracker
    "recovery": TrackerConfig(chain=True, retry_unseeded=True, adaptive_inliers=120, reloc_lk=True,
                              reloc_lk_tries=1),
    "recovery_light": TrackerConfig(chain=True, retry_unseeded=True, adaptive_inliers=120, reloc_lk=True,
                                    reloc_lk_tries=1, reloc_every=2),
    "recovery3": TrackerConfig(chain=True, retry_unseeded=True, adaptive_inliers=120, reloc_lk=True,
                               reloc_lk_tries=3),
    "recovery_orb": TrackerConfig(chain=True, retry_unseeded=True, adaptive_inliers=120, reloc_lk=True,
                                  reloc_lk_tries=3, relocalize=True),
    "recovery_fb": TrackerConfig(chain=True, retry_unseeded=True, adaptive_inliers=120, reloc_lk=True,
                                 reloc_lk_tries=1, fb_px=1.5),
}


@dataclass
class Fit:
    pose: np.ndarray
    inliers: int
    uv: np.ndarray        # inlier pixel positions in the current frame
    world: np.ndarray     # matching 3D points, world frame


def _pose_from_pnp(r, t):
    """Camera pose T_wc from a solvePnP result that maps the point frame into the camera."""
    inverse = np.eye(4)
    inverse[:3, :3] = cv2.Rodrigues(r)[0].T
    inverse[:3, 3] = -inverse[:3, :3] @ t.ravel()
    return inverse


def _world_points(ref):
    return ref.xyz @ ref.pose[:3, :3].T + ref.pose[:3, 3]


class Tracker:
    """Stateful tracker. ``track`` has the signature of ``streaming.track`` plus ``frame_id``."""

    def __init__(self, config: TrackerConfig | None = None):
        self.config = config or TrackerConfig()
        self.info = {}
        self.reset()

    def reset(self):
        self._ref_id = None
        self._keyframes = []          # keyframe bank for relocalization
        self._quality = {0: 10_000}   # frame_id -> inliers of the pose a reference was anchored on
        self._cursor = 0
        self._lost = 0                # consecutive frames without a pose
        self._orb = None
        self._desc = {}
        self._chain = None            # (gray, uv, world, frame_id)
        self._last = None             # (frame_id, pose)
        self._before_last = None
        self.want_reference = False
        self.can_submit = True
        self.info = {}
        self.history = []

    # ---------------------------------------------------------------- stages
    def _pnp(self, point_frame, uv, K, base_pose):
        c = self.config
        if len(uv) < c.min_points:
            return None, "few_points"
        ok, r, t, ids = cv2.solvePnPRansac(
            point_frame, uv, K, None, reprojectionError=c.reproj_px,
            iterationsCount=c.ransac_iterations, flags=cv2.SOLVEPNP_EPNP)
        if not ok or ids is None:
            return None, "pnp_failed"
        if len(ids) < max(c.min_points, c.min_inlier_fraction * len(uv)):
            return None, "few_inliers"
        idx = ids.ravel()
        r, t = cv2.solvePnPRefineLM(point_frame[idx], uv[idx], K, None, r, t)
        return (base_pose @ _pose_from_pnp(r, t), idx), "ok"

    def _lk(self, source, target, pixels, seed, wide=False):
        flags = cv2.OPTFLOW_USE_INITIAL_FLOW if seed is not None else 0
        window, levels = ((31, 31), 4) if wide else ((21, 21), 3)
        uv, status, error = cv2.calcOpticalFlowPyrLK(
            source, target, pixels, None if seed is None else seed.copy(),
            winSize=window, maxLevel=levels, flags=flags)
        keep = (status.ravel() == 1) & (error.ravel() < self.config.lk_error_px)
        stats = dict(lk_ok=int((status.ravel() == 1).sum()), lk_keep=int(keep.sum()))
        if self.config.fb_px is not None and keep.any():
            back, status_b, _ = cv2.calcOpticalFlowPyrLK(
                target, source, uv, pixels.copy(), winSize=window, maxLevel=levels,
                flags=cv2.OPTFLOW_USE_INITIAL_FLOW)
            consistent = (status_b.ravel() == 1) & (np.linalg.norm(back - pixels, axis=1) < self.config.fb_px)
            keep &= consistent
            stats["fb_keep"] = int(keep.sum())
        return uv, keep, stats

    def _last_pose(self):
        return None if self._last is None else self._last[1]

    def _predicted(self, previous, frame_id):
        """Pose used only to seed LK. Constant velocity when enabled and the last two frames are consecutive."""
        if previous is None or not self.config.velocity_seed or self._before_last is None or self._last is None:
            return previous
        (id1, p1), (id0, p0) = self._last, self._before_last
        if frame_id is None or id1 - id0 != 1 or frame_id - id1 != 1:
            return previous
        return p1 @ np.linalg.inv(p0) @ p1

    def _direct(self, ref, gray, K, seed_pose, seeded, wide=False):
        seed = None
        if seeded and seed_pose is not None:
            relative = np.linalg.inv(seed_pose) @ ref.pose
            projected = (ref.xyz @ relative[:3, :3].T + relative[:3, 3]) @ K.T
            seed = ref.pixels.copy()
            front = projected[:, 2] > 0.1
            seed[front] = projected[front, :2] / projected[front, 2:]
        uv, keep, stats = self._lk(ref.gray, gray, ref.pixels, seed, wide)
        self.info.update(stats)
        if self.config.diagnostics and keep.any():
            self.info["flow_median_px"] = float(np.median(np.linalg.norm(uv[keep] - ref.pixels[keep], axis=1)))
        if keep.sum() < self.config.min_points:
            return None, "few_lk"
        solved, reason = self._pnp(ref.xyz[keep], uv[keep], K, ref.pose)
        if solved is None:
            return None, reason
        pose, idx = solved
        world = _world_points(ref)[keep][idx]
        return Fit(pose, len(idx), uv[keep][idx], world), "ok"

    def _chain_step(self, gray, K, frame_id, seed_pose=None):
        prev_gray, pixels, world, last_id = self._chain
        if frame_id is not None and frame_id - last_id > self.config.chain_max_gap:
            return None, "chain_stale"
        seed = None
        if self.config.velocity_seed and seed_pose is not None and seed_pose is not self._last_pose():
            # motion-compensated seed: project the 3D tracks through the predicted pose
            camera = (world - seed_pose[:3, 3]) @ seed_pose[:3, :3]
            projected = camera @ K.T
            front = projected[:, 2] > 0.1
            seed = pixels.copy()
            seed[front] = projected[front, :2] / projected[front, 2:]
        uv, keep, stats = self._lk(prev_gray, gray, pixels, seed)
        self.info.update({"chain_" + k: v for k, v in stats.items()})
        if keep.sum() < self.config.min_points:
            return None, "few_lk"
        solved, reason = self._pnp(world[keep], uv[keep], K, np.eye(4))
        if solved is None:
            return None, reason
        pose, idx = solved
        return Fit(pose, len(idx), uv[keep][idx], world[keep][idx]), "ok"

    def _descriptors(self, ref):
        cached = self._desc.get(ref.frame_id)
        if cached is None:
            points = [cv2.KeyPoint(float(x), float(y), 31) for x, y in ref.pixels]
            source = {(float(np.float32(x)), float(np.float32(y))): i for i, (x, y) in enumerate(ref.pixels)}
            kept, desc = self._orb.compute(ref.gray, points)
            if desc is None:
                cached = (np.zeros((0, 32), np.uint8), np.zeros((0, 3)))
            else:
                ids = [source[(float(np.float32(k.pt[0])), float(np.float32(k.pt[1])))] for k in kept]
                cached = (desc, _world_points(ref)[ids])
            self._desc[ref.frame_id] = cached
        return cached

    def _relocalize_lk(self, gray, K, current):
        """Unseeded wide LK against a few banked keyframes per lost frame (round robin)."""
        tried = 0
        for _ in range(len(self._keyframes)):
            bank = self._keyframes[self._cursor % len(self._keyframes)]
            self._cursor += 1
            if bank.frame_id == current.frame_id:
                continue
            fit, reason = self._direct(bank, gray, K, None, seeded=False, wide=True)
            tried += 1
            if fit is not None and fit.inliers >= self.config.reloc_min_inliers:
                self.info["reloc_keyframe"] = bank.frame_id
                return fit, "ok"
            if tried >= self.config.reloc_lk_tries:
                break
        return None, "reloc_lk_failed"

    def _relocalize(self, gray, K):
        if self._orb is None:
            self._orb = cv2.ORB_create(nfeatures=1000)
        desc, world = [], []
        for ref in self._keyframes:
            d, w = self._descriptors(ref)
            desc.append(d)
            world.append(w)
        desc, world = np.vstack(desc), np.vstack(world)
        if len(desc) < self.config.min_points:
            return None, "few_keyframe_points"
        points, query = self._orb.detectAndCompute(gray, None)
        if query is None or len(points) < self.config.min_points:
            return None, "few_features"
        pairs = cv2.BFMatcher(cv2.NORM_HAMMING).knnMatch(query, desc, k=2)
        good = [m for m, n in (p for p in pairs if len(p) == 2) if m.distance < 0.8 * n.distance]
        self.info["reloc_matches"] = len(good)
        if len(good) < self.config.reloc_min_inliers:
            return None, "few_matches"
        uv = np.array([points[m.queryIdx].pt for m in good], dtype=np.float64)
        w = world[[m.trainIdx for m in good]]
        solved, reason = self._pnp(w, uv, K, np.eye(4))
        if solved is None:
            return None, reason
        pose, idx = solved
        if len(idx) < self.config.reloc_min_inliers:
            return None, "few_inliers"
        return Fit(pose, len(idx), uv[idx], w[idx]), "ok"

    # ------------------------------------------------------------------ API
    def track(self, ref, gray, K, previous=None, frame_id=None):
        started = perf_counter()
        c = self.config
        self.info = dict(path=None, reason=None, n_ref=len(ref.pixels), inliers=0,
                         ref_age=None if frame_id is None else frame_id - ref.frame_id)
        if ref.frame_id != self._ref_id:
            self._ref_id = ref.frame_id
            if (c.relocalize or c.reloc_lk) and self._quality.get(ref.frame_id, 0) >= c.reloc_min_quality:
                if not self._keyframes or ref.frame_id - self._keyframes[-1].frame_id >= c.reloc_spacing:
                    self._keyframes.append(ref)
                    if len(self._keyframes) > c.reloc_keyframes:
                        del self._keyframes[1]
        seed_pose = self._predicted(previous, frame_id)
        fit, reason = self._direct(ref, gray, K, seed_pose, seeded=True)
        path = "direct"
        if fit is None and c.retry_unseeded and seed_pose is not None:
            self.info["reason_seeded"] = reason
            fit, reason = self._direct(ref, gray, K, None, seeded=False, wide=c.retry_wide)
            path = "retry"
        if fit is None and c.chain and self._chain is not None:
            self.info.setdefault("reason_direct", reason)
            fit, reason = self._chain_step(gray, K, frame_id, seed_pose)
            path = "chain"
        attempt = previous is None and self._lost % max(c.reloc_every, 1) == 0
        if fit is None and c.reloc_lk and self._keyframes and attempt:
            self.info.setdefault("reason_direct", reason)
            fit, reason = self._relocalize_lk(gray, K, ref)
            path = "reloc"
        if fit is None and c.relocalize and self._keyframes and attempt:
            self.info.setdefault("reason_direct", reason)
            fit, reason = self._relocalize(gray, K)
            path = "reloc"
        self.info["reason"] = reason
        if frame_id is not None:
            self.info["frame_id"] = frame_id
        if c.diagnostics:
            self.info["sharpness"] = float(cv2.Laplacian(gray, cv2.CV_64F).var())
        self._lost = 0 if fit is not None else self._lost + 1
        if fit is None:
            self.info["path"] = None
            self.want_reference = False
            self.can_submit = False
            self.info["ms"] = (perf_counter() - started) * 1000
            self.history.append(dict(self.info))
            return None, 0
        self.info.update(path=path, inliers=fit.inliers)
        if frame_id is not None:
            self._quality[frame_id] = fit.inliers
        self._before_last, self._last = self._last, (frame_id if frame_id is not None else -1, fit.pose)
        if c.chain:
            self._chain = (gray, fit.uv.astype(np.float32).reshape(-1, 2), fit.world,
                           frame_id if frame_id is not None else 0)
        self.want_reference = c.adaptive_inliers is not None and fit.inliers < c.adaptive_inliers
        self.can_submit = c.min_reference_inliers is None or fit.inliers >= c.min_reference_inliers
        self.info["ms"] = (perf_counter() - started) * 1000
        self.history.append(dict(self.info))
        return fit.pose, fit.inliers


LEGACY = "legacy"  # the original streaming.track(); selected by name in CLIs and the live viewer
TRACKER_CHOICES = (LEGACY, *sorted(PRESETS))


def make_tracker(name_or_config):
    """Tracker from a preset name, a TrackerConfig or None.

    None and "legacy" both mean the original streaming.track (no Tracker object is created).
    A fresh Tracker is returned on every call: trackers are stateful and must not be shared
    between runs.
    """
    if name_or_config is None or name_or_config == LEGACY:
        return None
    if isinstance(name_or_config, TrackerConfig):
        return Tracker(name_or_config)
    if name_or_config not in PRESETS:
        raise ValueError(f"unknown tracker preset {name_or_config!r}; choose from {sorted(PRESETS)}")
    return Tracker(PRESETS[name_or_config])


__all__ = ["LEGACY", "PRESETS", "TRACKER_CHOICES", "Fit", "Tracker", "TrackerConfig", "make_tracker"]
