# DA3 280 vs 384 · B-08 / B-09

These are the original reports generated on 15 December 2026 from a clean checkout of 7bafd2fae8a48002e4b0f3b5467b47bf6e541220. The summaries and frame logs were published in 0d2a89b. No inference or map evaluation was repeated for this handoff.

## Run selection

| Order | Label | Run ID | DA3 | Mode |
|---|---|---|---:|---|
| 1 | CONTROL | preview_20261215T142603805286Z | 280 | Serial, A only |
| 2 | BG1 | preview_20261215T142626224535Z | 280 | Background |
| 3 | HIGH1 | preview_20261215T142648095050Z | 384 | Background |
| 4 | HIGH2 | preview_20261215T142709547296Z | 384 | Background |
| 5 | BG2 | preview_20261215T142732210643Z | 280 | Background |

- [280 report](report_b280_01/comparison.json) · BG1 and BG2 · [latency](report_b280_01/latency.png)
- [384 report](report_b384_01/comparison.json) · HIGH1 and HIGH2 · [latency](report_b384_01/latency.png)

Each report scores two independent repeats at one resolution against the same ground truth. For a side-by-side display, use BG1 with HIGH1 and BG2 with HIGH2 by repeat index. There is no fitted run-to-run transform or paired statistical test. CONTROL is excluded from B. All five attempts succeeded. [Run order](order.json) and [GPU and power samples](monitor.csv) are included. AC power was online throughout sampling. Desktop applications were open and the GPU was shared.

## Inputs and reference

All runs used TUM RGB-D fr1/xyz, sequence rgbd_dataset_freiburg1_xyz, [manifest](../../../data/manifests/tum_fr1_xyz.json), smoke split, frames 0–199 at a scheduled 30 Hz. Frame 0 initializes the map. Frames 1–199 are scored for timing. All runs used interval 6, fusion pixel stride 4, and the same DA3 weights, GPU and software environment.

- Archive: data/raw/tum_rgbd/rgbd_dataset_freiburg1_xyz.tgz
- Archive SHA-256: a0236d97b8c30cd93b653656d2b6c293ff7c982a4130ef2a1a8beecdb124ef98
- GT poses: data/raw/tum_rgbd/rgbd_dataset_freiburg1_xyz/groundtruth.txt
- GT pose file SHA-256: aac0319a6ef4e1cdf61e779d2152b95aa7e9f7b1749d6d18717b43ddabffede2

[The evaluator](../../../scripts/compare_streaming.py) uses the associated depth PNGs from the same sequence and GT poses within 20 ms of RGB timestamps. Both reports use all 34 reference IDs from 0 through 198 in steps of 6, including 138 even when the background worker skipped that update. GT depth is sampled every eighth pixel along both axes, accepting 0.1–8 m. Each predicted cloud uses its own trajectory SE(3) evaluation transform with scale 1. The evaluator uses a 2 cm voxel grid and no ICP. The trajectory matches cover 195 poses per 280 background run and 194 per 384 run. The 34 reference frames are for map scoring.

## Local maps

The five original map.ply files are distributed separately in Nazar-B-maps-20261215.zip. Extract outside the tracked results directory. Each path is <run_id>/map.ply. Verify the original bytes against [SHA-256 checksums](MAP_SHA256SUMS.txt). For analysis of the saved metrics, both reports already contain the map scores under runs[].map.
