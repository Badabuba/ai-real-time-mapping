"""Demo: live RGB odometry and dense mapping with a browser viewer.

    python scripts/run_live_demo.py                      # recorded TUM fr1/xyz fed at 30 Hz
    python scripts/run_live_demo.py --source desk        # harder TUM fr1/desk (tracking is lost)
    python scripts/run_live_demo.py --tracker legacy     # original tracker, no recovery
    python scripts/run_live_demo.py --source clip.mp4    # any video file (uncalibrated)
    python scripts/run_live_demo.py --source camera      # laptop camera (uncalibrated, NOT validated)

Open http://127.0.0.1:8765 and press the start button; the tracker (and, for TUM input, the
sequence) can be changed in the page before each run. Every session is saved under
results/runs/live_<time>/ with replay.html, a self-contained offline recording.
"""
import argparse
import os
import sys
import threading
import traceback
import webbrowser
from datetime import datetime, timezone
from pathlib import Path

os.environ.setdefault("DA3_LOG_LEVEL", "WARN")

import cv2
import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from rt_mapping.adapters.da3_metric import Da3MetricAdapter, Da3MetricConfig
from rt_mapping.contracts.frame import FrameRecord
from rt_mapping.live.server import VIEWER, make_server
from rt_mapping.live.session import Hub, Session, export_replay
from rt_mapping.live.sources import TUM_SEQUENCES, CaptureSource, TumSource
from rt_mapping.tracking import LEGACY, TRACKER_CHOICES

DEFAULT_TRACKER = "recovery"


def resource_sampler():
    """Process memory and torch GPU allocation, when the packages can report them."""
    import torch
    try:
        import psutil
        process = psutil.Process()
    except ImportError:
        process = None

    def sample():
        result = dict(gpu_peak_gb=round(torch.cuda.max_memory_allocated() / 1024**3, 3))
        if process is not None:
            result["ram_gb"] = round(process.memory_info().rss / 1024**3, 3)
        return result
    return sample


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--source", default="xyz",
                        help="xyz | desk (TUM, recorded) | camera | camera:N | path to a video file")
    parser.add_argument("--start", type=int, default=0, help="first TUM frame")
    parser.add_argument("--frames", type=int, help="number of TUM frames (default: all)")
    parser.add_argument("--seconds", type=int, default=60, help="camera or video time limit")
    parser.add_argument("--hfov", type=float, default=65.0, help="assumed horizontal FOV for camera/video")
    parser.add_argument("--process-res", type=int, default=280)
    parser.add_argument("--interval", type=int, default=3,
                        help="depth every N-th frame (preview baseline: 6)")
    parser.add_argument("--tracker", choices=TRACKER_CHOICES, default=DEFAULT_TRACKER,
                        help=f"{LEGACY} = original streaming.track; recovery = chain + keyframe "
                             f"relocalisation (default); other rt_mapping.tracking presets for experiments")
    parser.add_argument("--stride", type=int, default=4)
    parser.add_argument("--voxel-cm", type=float, default=1.0)
    parser.add_argument("--edge-threshold", type=float, help="drop depth-edge pixels, e.g. 0.05")
    parser.add_argument("--serial", action="store_true", help="wait for depth (control mode)")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--no-browser", action="store_true", help="do not open the browser")
    parser.add_argument("--headless", action="store_true", help="run one session without a server")
    args = parser.parse_args()
    if min(args.interval, args.stride) < 1 or args.voxel_cm <= 0 or args.process_res < 14:
        parser.error("interval, stride, voxel and resolution must be positive (resolution >= 14)")
    cv2.setNumThreads(4)

    runs = ROOT / "results/runs"
    tum_sources = {}

    def tum_source(name):
        if name not in tum_sources:  # verified once per name; the manifest check hashes the data
            print(f"Verifying TUM fr1/{name} against its manifest...")
            tum_sources[name] = TumSource(ROOT, name, args.start, args.frames)
        return tum_sources[name]

    def make_source(out, name):
        if name in TUM_SEQUENCES:
            return tum_source(name)
        camera = name == "camera" or name.startswith("camera:")
        target = int(name.partition(":")[2] or 0) if camera else Path(name)
        return CaptureSource(target, out / "frames", hfov_deg=args.hfov, seconds=args.seconds)

    try:
        if args.source in TUM_SEQUENCES:
            tum_source(args.source)  # fail before loading the model if the data is missing
        print("Loading DA3...")
        adapter = Da3MetricAdapter(
            Da3MetricConfig(process_res=args.process_res, cache_dir=ROOT / "checkpoints/huggingface"), ROOT)
        warm = runs / "_warmup.png"
        warm.parent.mkdir(parents=True, exist_ok=True)
        cv2.imwrite(str(warm), np.zeros((480, 640, 3), np.uint8))
        adapter.image_root = warm.parent
        K = np.array([[525.0, 0, 319.5], [0, 525.0, 239.5], [0, 0, 1]])
        adapter.predict(FrameRecord("warmup", 0, 0.0, warm.name, 640, 480, K))
        warm.unlink()
    except (OSError, ValueError, RuntimeError, ImportError) as exc:
        sys.exit(f"Cannot start the demo: {type(exc).__name__}: {exc}\n"
                 "Check docs/REPRODUCIBILITY.md: TUM data in data/raw, DA3 weights in checkpoints/, CUDA torch.")
    sample = resource_sampler()
    hub = Hub()
    current = [None]

    def run_session(choice):
        cv2.setRNGSeed(0)
        out = runs / datetime.now(timezone.utc).strftime("live_%Y%m%dT%H%M%S%fZ")
        source = None
        try:
            source = make_source(out, choice["source"])
            session = Session(source, adapter, hub, out_dir=out, interval=choice["interval"], stride=args.stride,
                              voxel_size_m=args.voxel_cm / 100, edge_threshold=args.edge_threshold,
                              serial=args.serial, tracker=choice["tracker"], resources=sample)
            current[0] = session
            report = session.run()
        except Exception as exc:  # report to the viewer and the console; the server stays up
            traceback.print_exc()
            if current[0] is None:  # failed before Session.run could announce anything
                hub.reset()
                hub.publish(dict(type="error", message=f"{type(exc).__name__}: {exc}"))
            report = None
        finally:
            current[0] = None
            if source is not None and source.kind != "dataset":
                source.close()
        if hub.events and out.is_dir():
            export_replay(hub.events, VIEWER, out / "replay.html")  # also keeps partial sessions
        if report is not None:
            metrics = report["metrics"]
            print(f"{out}\n  tracker {choice['tracker']}, depth every {choice['interval']}, timely {metrics['timely_poses']}/"
                  f"{metrics['frames_processed']}, pose p95 {metrics['p95_ms']:.1f} ms, "
                  f"longest loss {metrics['longest_loss']}, updates {metrics['completed_updates']}, "
                  f"voxels {metrics['voxels']}, ATE {report['trajectory'].get('ate_rmse_m')}")

    interval_choices = sorted({3, 6, args.interval})

    def parse_choice(options):
        tracker = options.get("tracker", args.tracker)
        if tracker not in TRACKER_CHOICES:
            raise ValueError(f"unknown tracker {tracker!r}")
        name = options.get("source", args.source)
        if name != args.source and not (name in TUM_SEQUENCES and args.source in TUM_SEQUENCES):
            raise ValueError(f"source {name!r} is not available in this session")
        interval = options.get("interval", args.interval)
        if interval not in interval_choices:
            raise ValueError(f"depth interval {interval!r} is not one of {interval_choices}")
        return dict(tracker=tracker, source=name, interval=interval)

    if args.headless:
        run_session(parse_choice({}))
        return

    worker = [None]
    lock = threading.Lock()

    def control(action, options):
        with lock:
            running = worker[0] is not None and worker[0].is_alive()
            if action == "start":
                if running:
                    return "already running"
                try:
                    choice = parse_choice(options)
                except ValueError as exc:
                    return f"rejected: {exc}"
                worker[0] = threading.Thread(target=run_session, args=(choice,), daemon=True)
                worker[0].start()
                return "started"
            if running and current[0] is not None:
                current[0].stop_requested.set()
                return "stopping"
            return "idle"

    choices = list(dict.fromkeys([LEGACY, DEFAULT_TRACKER, args.tracker]))
    page = dict(trackers=choices, tracker=args.tracker,
                sources=[n for n in TUM_SEQUENCES] if args.source in TUM_SEQUENCES else [args.source],
                source=args.source, intervals=interval_choices, interval=args.interval)
    server = make_server(hub, control, args.port, config=page)
    url = f"http://127.0.0.1:{args.port}"
    print(f"Viewer: {url}   (Ctrl+C to quit)")
    if not args.no_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if current[0] is not None:
            current[0].stop_requested.set()
        if worker[0] is not None:
            worker[0].join(timeout=10)
        server.server_close()


if __name__ == "__main__":
    main()
