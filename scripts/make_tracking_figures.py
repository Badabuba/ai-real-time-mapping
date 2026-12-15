"""Figures for the tracking section, drawn only from committed results/summaries/final_c_*.json.

    python scripts/make_tracking_figures.py      # writes results/plots/final_c_*.png
Same dark palette as scripts/make_final_figures.py so the slides match.
"""
import json
from pathlib import Path

import numpy as np
from matplotlib.figure import Figure
from matplotlib.patches import Patch

ROOT = Path(__file__).resolve().parents[1]
SUMMARIES, PLOTS = ROOT / "results/summaries", ROOT / "results/plots"
SURFACE, INK, MUTED, GRID = "#0f1419", "#ebeef0", "#9aa5b1", "#2b3641"
REFERENCE, OURS, SECOND, LOST, GOOD = "#8a96a3", "#d95926", "#3987e5", "#e34948", "#3fb27f"
LABELS = {"legacy": "Базовий", "fb": "+ fwd-bwd", "chain_retry_adaptive": "+ ланцюг/повтор/адапт.",
          "recovery": "+ релокалізація (повний)"}
COLORS = {"legacy": REFERENCE, "fb": MUTED, "chain_retry_adaptive": SECOND, "recovery": OURS}


def load(name):
    return json.loads((SUMMARIES / name).read_text(encoding="utf-8"))


def canvas(title, width=11, height=5, rows=1, columns=1, **kw):
    figure = Figure(figsize=(width, height), dpi=160, layout="constrained", facecolor=SURFACE)
    axes = figure.subplots(rows, columns, **kw)
    for ax in np.atleast_1d(axes).ravel():
        ax.set_facecolor(SURFACE)
        ax.tick_params(colors=MUTED, labelsize=10, length=0)
        ax.spines[["top", "right", "left"]].set_visible(False)
        ax.spines["bottom"].set_color(GRID)
        ax.grid(axis="y", color=GRID, linewidth=0.8)
        ax.set_axisbelow(True)
    figure.suptitle(title, color=INK, fontsize=14, weight="bold", x=0.01, ha="left")
    return figure, axes


def save(figure, name):
    PLOTS.mkdir(parents=True, exist_ok=True)
    figure.savefig(PLOTS / name, facecolor=SURFACE)
    print(PLOTS / name)


def legend(ax, **options):
    ax.legend(frameon=False, labelcolor=INK, fontsize=10, **options)


def ylabel(ax, text):
    ax.set_ylabel(text, color=MUTED, fontsize=10)


def failure_figure():
    d = load("final_c_diag_xyz200_baseline.json")
    rows = [r for r in d["rows"] if 70 <= r["frame_id"] <= 110]
    f = np.array([r["frame_id"] for r in rows])
    figure, (a, b) = canvas("fr1/xyz, кадри 91–92: зв’язок із опорою є, але зсув завеликий", 11, 6.2, rows=2, sharex=True)
    for key, label, color in (("lk_ok", "LK знайшов точку", REFERENCE), ("lk_keep", "після порогу похибки LK < 25", SECOND),
                              ("inliers", "inliers PnP (поза прийнято)", OURS)):
        a.plot(f, [r[key] or 0 for r in rows], color=color, lw=2.2, label=label)
    lost = [r["frame_id"] for r in rows if r["inliers"] == 0]
    for ax in (a, b):
        for x in lost:
            ax.axvspan(x - .5, x + .5, color=LOST, alpha=.25, lw=0)
    ylabel(a, "точок (з ≈450)")
    legend(a, loc="lower left", ncols=3, bbox_to_anchor=(0, 1.0))
    a.annotate("втрата", (91.5, 20), color=LOST, fontsize=10, ha="center")
    b.plot(f, [r["flow_median_px"] or 0 for r in rows], color=SECOND, lw=2.2, label="медіанний зсув від опори, px")
    ylabel(b, "зсув, px")
    b2 = b.twinx()
    b2.set_facecolor("none")
    b2.step(f, [r["ref_age"] or 0 for r in rows], where="mid", color=GOOD, lw=1.8, label="вік опори, кадрів")
    b2.tick_params(colors=MUTED, labelsize=10, length=0)
    b2.spines[["top", "left", "right"]].set_visible(False)
    b2.set_ylabel("вік опори, кадрів", color=MUTED, fontsize=10)
    b.set_xlabel("кадр", color=MUTED, fontsize=10)
    handles = [*b.get_lines(), *b2.get_lines()]
    b.legend(handles, [h.get_label() for h in handles], frameon=False, labelcolor=INK, fontsize=10, loc="lower left",
             ncols=2, bbox_to_anchor=(0, 1.0))
    save(figure, "final_c_failure_xyz_91.png")


def desk_figure():
    d = load("final_c_diag_desk_baseline.json")
    paced = load("final_c_paced_desk.json")
    figure, axes = canvas("fr1/desk (глибина кожен 3-й кадр): швидке обертання → втрата; релокалізація повертає позу", 11.5, 6.6, rows=2,
                          gridspec_kw=dict(height_ratios=[1, 1.5]), sharex=True)
    a, b = axes
    step = np.array([(r["frame_id"], r["gt_step_deg"]) for r in d["rows"] if r["gt_step_deg"] is not None])
    a.plot(step[:, 0], step[:, 1], color=SECOND, lw=1.4)
    a.axhline(2.0, color=GRID, lw=1)
    ylabel(a, "обертання камери, °/кадр\n(лише для аналізу, GT)")
    a.set_ylim(0, 12)
    code = {"-": None, "d": SECOND, "r": "#8fb8ee", "c": GOOD, "x": OURS}
    y = 0
    ticks, names = [], []
    for preset in ("legacy", "recovery"):
        for run in (x for x in paced["runs"] if x["preset"] == preset and x["interval"] == 3):
            run = dict(run, paths=run.get("paths") or "".join("d" if n else "-" for n in run["inliers"]))
            ids = np.arange(1, len(run["paths"]) + 1)
            for symbol, color in code.items():
                mask = np.array([c == symbol for c in run["paths"]])
                if mask.any():
                    b.bar(ids[mask], 0.8, bottom=y, width=1.0, color=color if color else LOST, lw=0, alpha=1 if color else .55)
            ticks.append(y + .4)
            names.append(f"{LABELS[preset]} #{run['repeat']}")
            y += 1
        y += .6
    b.set_yticks(ticks, names)
    b.tick_params(axis="y", labelsize=9)
    b.grid(False)
    b.set_xlabel("кадр", color=MUTED, fontsize=10)
    b.legend(handles=[Patch(color=SECOND, label="пряме LK від опори"), Patch(color="#8fb8ee", label="повтор без seed"),
                      Patch(color=GOOD, label="ланцюг кадр-до-кадру"), Patch(color=OURS, label="релокалізація"),
                      Patch(color=LOST, alpha=.55, label="немає пози")], frameon=False, labelcolor=INK, fontsize=9,
             ncols=5, loc="upper center", bbox_to_anchor=(.5, 1.12))
    save(figure, "final_c_desk_timeline.png")


def mean_range(runs, key):
    v = np.array([r[key] for r in runs], dtype=float)
    return v.mean(), v.min(), v.max()


def grouped(ax, groups, getter, fmt, runs_of, presets=tuple(LABELS)):
    """Bars per preset inside every group; bar = mean of the repeats, line = min-max."""
    width = 0.8 / len(presets)
    for g, group in enumerate(groups):
        for n, preset in enumerate(presets):
            v = [getter(r) for r in runs_of(group, preset)]
            if not v:
                continue
            x = g - 0.4 + width * (n + 0.5)
            ax.bar(x, np.mean(v), width - 0.03, color=COLORS[preset], label=LABELS[preset] if g == 0 else None)
            ax.plot([x, x], [min(v), max(v)], color=INK, lw=1.6)
            ax.annotate(fmt.format(np.mean(v)), (x, max(v)), xytext=(0, 3), textcoords="offset points",
                        ha="center", color=INK, fontsize=8.5)
    ax.set_xticks(range(len(groups)), [g[0] for g in groups])


def coverage_figure():
    figure, axes = canvas("Покриття позами при тих самих входах: частка кадрів із позою", 13, 5, columns=3)
    for ax, (name, title) in zip(axes, (("xyz200", "fr1/xyz, 199 кадрів (5 повторів)"),
                                       ("xyz792", "fr1/xyz, 791 кадр (3 повтори)"),
                                       ("desk", "fr1/desk, 572 кадри (3 повтори)"))):
        data = load(f"final_c_paced_{name}.json")
        groups = [("глибина\nкожен 6-й", 6), ("глибина\nкожен 3-й", 3)]
        grouped(ax, groups, lambda r: 100 * r["posed"] / r["frames"], "{:.0f}%",
                lambda g, p: [r for r in data["runs"] if r["preset"] == p and r["interval"] == g[1]])
        ax.set_ylim(0, 142)
        ax.set_yticks(range(0, 101, 20))
        ax.set_title(title, color=INK, fontsize=11)
    ylabel(axes[0], "кадрів із позою, %  (стовпчик — середнє, риска — min–max)")
    axes[1].legend(frameon=False, labelcolor=INK, fontsize=9.5, loc="upper center", ncols=4,
                   bbox_to_anchor=(0.5, 1.0), columnspacing=1.0, handlelength=1.2)
    save(figure, "final_c_coverage.png")


def sensitivity_figure():
    sim = load("final_c_sim_matrix.json")["results"]
    figure, axes = canvas("fr1/desk: результат залежить від затримки глибини — відтворюваність симуляції", 11, 4.8, columns=2)
    for ax, preset in zip(axes, ("baseline", "recovery")):
        cells = {(r["interval"], r["delay"]): r for r in sim if r["sequence"] == "desk" and r["tracker"] == preset}
        intervals, delays = sorted({k[0] for k in cells}), sorted({k[1] for k in cells})
        grid = np.array([[cells[(i, d)]["stats"]["pose_rate"] * 100 for d in delays] for i in intervals])
        image = ax.imshow(grid, vmin=0, vmax=100, cmap="viridis", aspect="auto")
        for (r, c), v in np.ndenumerate(grid):
            ax.text(c, r, f"{v:.0f}%", ha="center", va="center", color="white" if v < 60 else "black", fontsize=11)
        ax.set_xticks(range(len(delays)), [f"{d} кадри" for d in delays])
        ax.set_yticks(range(len(intervals)), [f"кожен {i}-й" for i in intervals])
        ax.set_title("Базовий" if preset == "baseline" else "Повний (релокалізація)", color=INK, fontsize=11)
        ax.set_xlabel("затримка оновлення глибини", color=MUTED, fontsize=10)
        ax.grid(False)
    axes[0].set_ylabel("інтервал глибини", color=MUTED, fontsize=10)
    save(figure, "final_c_sensitivity.png")


def cost_figure():
    figure, axes = canvas("Ціна: час відповіді, CPU та GPU (повтори; риска — min–max)", 13, 4.8, columns=3)
    scenes = [("xyz 791\nкожен 6-й", "xyz792", 6), ("desk\nкожен 6-й", "desk", 6), ("desk\nкожен 3-й", "desk", 3)]
    data = {name: load(f"final_c_paced_{name}.json") for name in ("xyz792", "desk")}
    spec = (("p95 відповіді, мс (≤ 33,3 — бюджет)", lambda r: r["p95_ms"], "{:.1f}"),
            ("ядер CPU у процесі, середнє", lambda r: r["resources"]["process_cpu_cores_mean"], "{:.2f}"),
            ("завантаження GPU, % (система)", lambda r: r["resources"]["gpu_util_mean_pct"], "{:.0f}"))
    for k, (ax, (title, getter, fmt)) in enumerate(zip(axes, spec)):
        grouped(ax, scenes, getter, fmt,
                lambda g, p: [r for r in data[g[1]]["runs"] if r["preset"] == p and r["interval"] == g[2]])
        ax.set_title(title, color=INK, fontsize=11)
        if k == 0:
            ax.axhline(1000 / 30, color=LOST, lw=1.4, ls="--")
            ax.annotate("бюджет 33,3 мс", (2.45, 1000 / 30), xytext=(0, 4), textcoords="offset points", ha="right",
                        color=LOST, fontsize=9)
            ax.set_ylim(0, 46)
    axes[0].legend(frameon=False, labelcolor=INK, fontsize=9, loc="upper left", ncols=2)
    save(figure, "final_c_cost.png")


if __name__ == "__main__":
    for make in (failure_figure, desk_figure, coverage_figure, sensitivity_figure, cost_figure):
        make()
