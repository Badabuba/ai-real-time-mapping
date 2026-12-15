"""Figure for the legacy-vs-recovery comparison from integration_matrix_{xyz,desk}.json.

    python scripts/make_integration_figure.py --out results/plots/integration_legacy_vs_recovery.png

Left: share of frames with a pose, every repeat as a dot. Right: where tracking was lost on
fr1/desk (first repeat of each configuration; later repeats differ by at most one frame).
"""
import argparse
import json
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt

ROOT = Path(__file__).resolve().parents[1]
COLORS = {"legacy": "#5a7fa8", "recovery": "#e08a00"}
LOST = "#c4453c"


def load(name):
    return json.loads((ROOT / "results/summaries" / f"integration_matrix_{name}.json").read_text(encoding="utf-8"))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    data = {name: load(name) for name in ("xyz", "desk")}

    fig, (left, right) = plt.subplots(1, 2, figsize=(13.5, 4.6), gridspec_kw=dict(width_ratios=[1.15, 1.25]))
    groups = [(seq, interval) for seq in ("xyz", "desk") for interval in (3, 6)]
    width = 0.36
    for tracker, shift in (("legacy", -width / 2), ("recovery", width / 2)):
        for i, (seq, interval) in enumerate(groups):
            runs = [r for r in data[seq]["runs"] if r["tracker"] == tracker and r["interval"] == interval]
            share = [100 * r["posed"] / r["frames"] for r in runs]
            left.bar(i + shift, sum(share) / len(share), width, color=COLORS[tracker],
                     label=tracker if i == 0 else None)
            left.scatter([i + shift] * len(share), share, color="black", s=8, zorder=3)
            left.text(i + shift, sum(share) / len(share) + 2, f"{runs[0]['posed']}", ha="center", fontsize=8)
    left.set_xticks(range(len(groups)), [f"{seq}\nглибина: кожен {k}-й" for seq, k in groups], fontsize=8)
    left.set_ylabel("кадрів із позою, % ↑")
    left.set_ylim(0, 125)
    left.set_title("Покриття позами (над стовпцем — кадрів)", fontsize=10)
    left.legend(loc="upper center", ncols=2, fontsize=8, frameon=False)
    left.spines[["top", "right"]].set_visible(False)

    rows = [(3, "legacy"), (3, "recovery"), (6, "legacy"), (6, "recovery")]
    frames = data["desk"]["runs"][0]["frames"]
    for y, (interval, tracker) in enumerate(reversed(rows)):
        run = next(r for r in data["desk"]["runs"] if r["tracker"] == tracker and r["interval"] == interval)
        right.barh(y, frames, color=COLORS[tracker], alpha=0.35, height=0.55)
        for gap in run["loss_runs_detail"]:
            right.barh(y, gap["length"], left=gap["start"], color=LOST, height=0.55)
        right.text(frames + 6, y, f"{run['posed']}/{frames}, найдовша втрата {run['longest_loss']}", va="center", fontsize=8)
    right.set_yticks(range(len(rows)), [f"{t}, кожен {i}-й" for i, t in reversed(rows)], fontsize=8)
    right.set_xlim(0, frames * 1.45)
    right.set_xlabel("номер кадра fr1/desk (червоне — пози немає)")
    right.set_title("Де втрачається трекінг на fr1/desk", fontsize=10)
    right.spines[["top", "right"]].set_visible(False)
    fig.suptitle("legacy проти recovery, застосунок demo, 30 Гц, RTX 3070 Ti Laptop, 3 повтори", fontsize=11)
    fig.tight_layout()
    args.out.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(args.out, dpi=150)
    print("wrote", args.out)


if __name__ == "__main__":
    main()
