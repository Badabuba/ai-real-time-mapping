"""Demo: live RGB odometry and dense mapping with a browser viewer.

    python scripts/run_live_demo.py                      # recorded TUM fr1/xyz fed at 30 Hz
    python scripts/run_live_demo.py --source camera      # laptop camera (uncalibrated)
    python scripts/run_live_demo.py --source clip.mp4    # any video file (uncalibrated)

Open http://127.0.0.1:8765 and press the start button. Every session is saved under
results/runs/live_<time>/ with replay.html, a self-contained offline recording.
"""
import argparse
import os
import sys
import threading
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
from rt_mapping.live.sources import CaptureSource, TumSource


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
    tum = None
    if args.source in ("xyz", "desk"):
        print("Verifying dataset against its manifest...")
        tum = TumSource(ROOT, args.source, args.start, args.frames)

    def make_source(out):
        if tum is not None:
            return tum
        camera = args.source == "camera" or args.source.startswith("camera:")
        target = int(args.source.partition(":")[2] or 0) if camera else Path(args.source)
        return CaptureSource(target, out / "frames", hfov_deg=args.hfov, seconds=args.seconds)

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
    sample = resource_sampler()
    hub = Hub()

    def run_session():
        cv2.setRNGSeed(0)
        out = runs / datetime.now(timezone.utc).strftime("live_%Y%m%dT%H%M%S%fZ")
        source = make_source(out)
        try:
            session = Session(source, adapter, hub, out_dir=out, interval=args.interval, stride=args.stride,
                              voxel_size_m=args.voxel_cm / 100, edge_threshold=args.edge_threshold,
                              serial=args.serial, resources=sample)
            current[0] = session
            report = session.run()
        finally:
            if source.kind != "dataset":
                source.close()
        export_replay(hub.events, VIEWER, out / "replay.html")
        metrics = report["metrics"]
        print(f"{out}\n  timely {metrics['timely_poses']}/{metrics['frames_processed']}, "
              f"pose p95 {metrics['p95_ms']:.1f} ms, updates {metrics['completed_updates']}, "
              f"voxels {metrics['voxels']}, ATE {report['trajectory'].get('ate_rmse_m')}")

    current = [None]
    if args.headless:
        run_session()
        return

    worker = [None]
    lock = threading.Lock()

    def control(action):
        with lock:
            running = worker[0] is not None and worker[0].is_alive()
            if action == "start":
                if running:
                    return "already running"
                worker[0] = threading.Thread(target=run_session, daemon=True)
                worker[0].start()
                return "started"
            if running and current[0] is not None:
                current[0].stop_requested.set()
                return "stopping"
            return "idle"

    server = make_server(hub, control, args.port)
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
