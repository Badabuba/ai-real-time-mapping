"""Figures for the final presentation, drawn only from committed summaries.

    python scripts/make_final_figures.py        # writes results/plots/final_a_*.png
"""
import argparse
import json
from pathlib import Path

import numpy as np
from matplotlib.figure import Figure

ROOT = Path(__file__).resolve().parents[1]
SUMMARIES, PLOTS = ROOT / "results/summaries", ROOT / "results/plots"
SURFACE, INK, MUTED, GRID = "#0f1419", "#ebeef0", "#9aa5b1", "#2b3641"
# "Emphasis" pair: the reference in neutral grey, our variant in the accent; both are labelled directly.
REFERENCE, OURS, SECOND, LOST = "#8a96a3", "#d95926", "#3987e5", "#e34948"


def load(name):
    return json.loads((SUMMARIES / name).read_text(encoding="utf-8"))


def canvas(title, width=11, height=5, columns=1):
    figure = Figure(figsize=(width, height), dpi=160, layout="constrained", facecolor=SURFACE)
    axes = figure.subplots(1, columns)
    for ax in np.atleast_1d(axes):
        ax.set_facecolor(SURFACE)
        ax.tick_params(colors=MUTED, labelsize=11, length=0)
        ax.spines[["top", "right", "left"]].set_visible(False)
        ax.spines["bottom"].set_color(GRID)
        ax.grid(axis="y", color=GRID, linewidth=0.8)
        ax.set_axisbelow(True)
    figure.suptitle(title, color=INK, fontsize=15, weight="bold", x=0.01, ha="left")
    return figure, axes


def save(figure, name):
    figure.savefig(PLOTS / name, facecolor=SURFACE)
    print(PLOTS / name)


def legend(ax, **options):
    ax.legend(frameon=False, labelcolor=INK, fontsize=11, **options)


def bars(ax, labels, series, fmt, unit):
    """Grouped bars with a value on every bar (few bars, so labels replace a tooltip)."""
    x, width = np.arange(len(labels)), 0.8 / len(series)
    for n, (name, values, color) in enumerate(series):
        positions = x - 0.4 + width * (n + 0.5)
        ax.bar(positions, values, width - 0.04, color=color, label=name)
        for position, value in zip(positions, values):
            ax.annotate(fmt.format(value), (position, value), xytext=(0, 3), textcoords="offset points",
                        ha="center", color=INK, fontsize=10)
    ax.set_xticks(x, labels)
    ax.set_ylabel(unit, color=MUTED, fontsize=11)


def fusion_figure():
    rows = load("final_a_fusion_benchmark.json")["results"]
    figure, ax = canvas("Одне оновлення воксельної карти на CPU (медіана), однаковий результат")
    labels = [f"крок {r['stride']}, {r['voxel_size_m'] * 100:g} см\n{r['median_points_per_keyframe'] / 1000:.0f} тис. точок"
              for r in rows]
    bars(ax, labels, [("попередня VoxelFusion", [r["reference"]["median_ms"] for r in rows], REFERENCE),
                      ("PackedVoxelFusion", [r["packed"]["median_ms"] for r in rows], OURS)],
         "{:.1f}", "мс, менше краще")
    legend(ax, loc="upper left")
    save(figure, "final_a_fusion_speed.png")


def mapping_figure():
    data = [("кадри 0–199 (підбір)", load("final_a_sweep_xyz_dev.json"), SECOND),
            ("кадри 200–791 (перевірка)", load("final_a_sweep_xyz_val.json"), OURS)]
    names = ["baseline", "stride_8", "stride_2", "stride_1", "voxel_1cm", "voxel_4cm", "min_obs_2",
             "min_obs_3", "edge_0.05", "stride_2+min_obs_3"]
    labels = ["базове\n(крок 4, 2 см)", "крок 8", "крок 2", "крок 1", "воксель\n1 см", "воксель\n4 см",
              "≥2 спост.", "≥3 спост.", "фільтр\nкраїв", "крок 2,\n≥3 спост."]
    figure, axes = canvas("Налаштування карти на однакових позах і глибині, TUM fr1/xyz", 13, 6.4)
    figure.clear()
    axes = figure.subplots(2, 1, sharex=True)
    figure.suptitle("Налаштування карти на однакових позах і глибині, TUM fr1/xyz",
                    color=INK, fontsize=15, weight="bold", x=0.01, ha="left")
    for ax, key, title in zip(axes, ("fscore_5cm", "chamfer_l1_m"),
                              ("F-score @ 5 см, більше краще", "Chamfer L1, м, менше краще")):
        ax.set_facecolor(SURFACE)
        ax.tick_params(colors=MUTED, labelsize=11, length=0)
        ax.spines[["top", "right", "left"]].set_visible(False)
        ax.spines["bottom"].set_color(GRID)
        ax.grid(axis="y", color=GRID, linewidth=0.8)
        ax.set_axisbelow(True)
        for offset, (label, summary, color) in zip((-0.13, 0.13), data):
            values = {r["variant"]: r[key] for r in summary["results"]}
            x = np.arange(len(names)) + offset
            ax.axhline(values["baseline"], color=color, linewidth=0.9, linestyle=(0, (4, 4)), alpha=0.7)
            ax.scatter(x, [values[n] for n in names], s=70, color=color, label=label, zorder=3,
                       edgecolors=SURFACE, linewidths=1.5)
        ax.set_title(title, color=MUTED, fontsize=11, loc="left")
    axes[1].set_xticks(np.arange(len(names)), labels)
    legend(axes[0], ncols=2, loc="lower right", bbox_to_anchor=(1, 1.0))
    save(figure, "final_a_mapping_sweep.png")


def depth_figure():
    names = [("fr1/xyz\n0–199", "final_a_sweep_xyz_dev.json"), ("fr1/xyz\n200–791", "final_a_sweep_xyz_val.json"),
             ("fr1/desk\n(перші пози)", "final_a_sweep_desk.json")]
    diagnostics = [load(file)["depth_diagnostic"] for _, file in names]
    figure, ax = canvas("Глибина DA3: більшість похибки дає заниження масштабу", 9, 5)
    bars(ax, [label for label, _ in names],
         [("DA3 як є", [d["absrel"] for d in diagnostics], REFERENCE),
          ("з масштабом з GT (лише діагностика)", [d["absrel_after_gt_scale_per_frame"] for d in diagnostics], OURS)],
         "{:.3f}", "AbsRel глибини, менше краще")
    ax.set_ylim(0, 1.25 * max(d["absrel"] for d in diagnostics))
    legend(ax, loc="upper left")
    save(figure, "final_a_depth_scale.png")


def streaming_figure():
    data = load("final_a_streaming_xyz200.json")["runs"]
    order = [("serial", "послідовно\n(контроль)"), ("background", "фонова\nглибина"), ("packed", "фонова +\nнове злиття"),
             ("demo", "демо: RGB,\n1 см"), ("stride1_reference", "крок 1,\nстаре злиття"),
             ("stride1_packed", "крок 1,\nнове злиття")]

    def values(config, key):
        return [r[key] for r in data if r["config"] == config]

    figure, axes = canvas("Подача 30 Гц, TUM fr1/xyz, RTX 3070 Ti Laptop: середнє й розмах повторів",
                          13, 5.2, columns=2)
    for ax, key, title in ((axes[0], "p95_ms", "p95 відповіді позою, мс"),
                           (axes[1], "update_p95_ms", "p95 «кадр → оновлена карта», мс")):
        means = [float(np.mean(values(c, key))) for c, _ in order]
        errors = [[m - min(values(c, key)) for m, (c, _) in zip(means, order)],
                  [max(values(c, key)) - m for m, (c, _) in zip(means, order)]]
        colors = [REFERENCE if c in ("serial", "stride1_reference") else OURS for c, _ in order]
        x = np.arange(len(order))
        ax.bar(x, means, 0.68, color=colors, yerr=errors, ecolor=INK, capsize=3)
        for position, mean, high in zip(x, means, errors[1]):
            ax.annotate(f"{mean:.0f}", (position, mean + high), xytext=(0, 4), textcoords="offset points",
                        ha="center", color=INK, fontsize=10)
        ax.set_xticks(x, [label for _, label in order], fontsize=9)
        ax.set_title(title, color=MUTED, fontsize=11, loc="left")
    axes[0].axhline(1000 / 30, color=INK, linewidth=1, linestyle=(0, (5, 4)))
    axes[0].annotate("бюджет 33.3 мс", (5.4, 1000 / 30), xytext=(0, 4), textcoords="offset points",
                     ha="right", color=INK, fontsize=10)
    save(figure, "final_a_streaming.png")


def tracking_figure():
    """Which frames got a pose and in time: two recorded runs, one row each."""
    data = load("final_a_timelines.json")["runs"]
    figure, ax = canvas("Де трекінг тримається, а де губиться (30 Гц)", 13, 3.2)
    ax.grid(False)
    for row, run in enumerate(data):
        for start, end, state in run["segments"]:
            color = {"ok": SECOND, "late": "#c98500", "lost": LOST}[state]
            ax.broken_barh([(start, end - start + 1)], (row - 0.32, 0.64), facecolors=color)
        ax.annotate(f"{run['posed']}/{run['frames']} кадрів з позою", (run["frames"] + 8, row),
                    va="center", color=INK, fontsize=10)
    ax.set_yticks(range(len(data)), [run["label"] for run in data])
    ax.tick_params(axis="y", colors=INK)
    ax.set_xlim(0, max(run["frames"] for run in data) * 1.22)
    ax.invert_yaxis()
    ax.set_xlabel("номер кадру", color=MUTED)
    handles = [ax.broken_barh([], (0, 0), facecolors=c) for c in (SECOND, LOST)]
    ax.legend(handles, ["поза є й вчасна", "✕ трекінг втрачено"], frameon=False, labelcolor=INK,
              fontsize=10, loc="lower right", bbox_to_anchor=(1, 1.0), ncols=2)
    save(figure, "final_a_tracking.png")


def timelines(pairs):
    """Condense saved demo/preview runs (RUN_DIR=label) into the committed timeline summary."""
    runs = []
    for pair in pairs:
        folder, _, label = pair.partition("=")
        rows = json.loads((Path(folder) / "frames.json").read_text())["rows"]
        segments = []
        for row in rows:
            state = "lost" if row["T_wc"] is None else "late" if row["latency_ms"] > 1000 / 30 else "ok"
            if segments and segments[-1][2] == state and segments[-1][1] == row["frame_id"] - 1:
                segments[-1][1] = row["frame_id"]
            else:
                segments.append([row["frame_id"], row["frame_id"], state])
        runs.append(dict(label=label, run_id=Path(folder).name, frames=len(rows),
                         posed=sum(r["T_wc"] is not None for r in rows), segments=segments))
    target = SUMMARIES / "final_a_timelines.json"
    with target.open("x", encoding="utf-8", newline="\n") as stream:
        stream.write(json.dumps(dict(runs=runs), ensure_ascii=False) + "\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--timelines", nargs="+", metavar="RUN_DIR=LABEL",
                        help="first write final_a_timelines.json from these runs")
    args = parser.parse_args()
    if args.timelines:
        timelines(args.timelines)
    PLOTS.mkdir(parents=True, exist_ok=True)
    fusion_figure()
    mapping_figure()
    depth_figure()
    streaming_figure()
    tracking_figure()
