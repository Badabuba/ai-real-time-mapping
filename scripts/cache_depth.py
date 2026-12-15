"""Cache DA3 depth for every frame of a TUM sequence (offline tracking experiments).

Tracking experiments need a depth reference at arbitrary frames. Running DA3 once per frame
and replaying the stored depth makes tracker comparisons deterministic and GPU-free. The
cache is a local artefact (gitignored); it is an input to experiments, not a result.
"""
import argparse
import json
import os
import sys
from pathlib import Path

os.environ.setdefault("DA3_LOG_LEVEL", "WARN")
import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from rt_mapping.tracking_eval import load_tum


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("sequence", choices=("xyz", "desk"))
    parser.add_argument("--count", type=int, default=None)
    parser.add_argument("--process-res", type=int, default=280)
    parser.add_argument("--out", type=Path, required=True, help="new .npz file")
    args = parser.parse_args()
    if args.out.exists():
        parser.error("--out must be a new file")
    from rt_mapping.adapters.da3_metric import Da3MetricAdapter, Da3MetricConfig

    folder, items = load_tum(ROOT, args.sequence)
    items = items[:args.count]
    adapter = Da3MetricAdapter(Da3MetricConfig(process_res=args.process_res,
                                               cache_dir=ROOT / "checkpoints/huggingface"), folder)
    adapter.predict(items[0].frame)  # warm-up
    depth, ms, k = [], [], None
    for item in items:
        p = adapter.predict(item.frame)
        depth.append(p.depth_m.astype(np.float16))
        ms.append(p.inference_ms)
        k = p.K_processed
    args.out.parent.mkdir(parents=True, exist_ok=True)
    np.savez_compressed(args.out, depth=np.stack(depth), K_processed=k, inference_ms=np.array(ms),
                        frame_ids=np.array([x.frame.frame_id for x in items]),
                        meta=json.dumps(dict(sequence=args.sequence, process_res=args.process_res,
                                             model=adapter.describe()["model"], dtype="float16")))
    print(args.out, len(depth), depth[0].shape, float(np.median(ms)))


if __name__ == "__main__":
    main()
