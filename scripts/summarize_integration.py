"""Markdown tables (min-max over repeats) from integration_matrix_*.json and run_experiments.py outputs.

    python scripts/summarize_integration.py results/summaries/integration_matrix_xyz.json
    python scripts/summarize_integration.py results/summaries/verify_xyz200_serial_background.json

Matrix files are grouped by (interval, tracker); run_experiments files by config. Nothing is
filtered or dropped: every repeat is inside the printed ranges.
"""
import argparse
import json
import sys
from collections import defaultdict
from pathlib import Path


def span(values, digits=1, scale=1.0):
    values = [v * scale for v in values if v is not None]
    if not values:
        return "—"
    low, high = min(values), max(values)
    fmt = f"{{:.{digits}f}}"
    return fmt.format(low) if low == high else f"{fmt.format(low)}–{fmt.format(high)}"


def resources(run):
    r = run.get("resources") or {}
    return r.get("process_cpu_cores_mean"), r.get("gpu_util_mean_pct"), r.get("gpu_mem_max_mib")


def matrix_table(data):
    groups = defaultdict(list)
    for run in data["runs"]:
        groups[(run["interval"], run["tracker"])].append(run)
    header = ("| Глибина кожен | Трекер | n | Із позою / кадрів | Вчасні | Найдовша втрата | p50 мс | p95 мс | кадрів/с | "
              "Оновл. карти Гц | кадр→карта p95 мс | ATE см | Chamfer м | F@5 см | CPU ядер | GPU % | RAM ГіБ | GPU torch ГіБ |")
    lines = [header, "|" + "---|" * 18]
    for (interval, tracker), runs in sorted(groups.items()):
        col = lambda key, **kw: span([r.get(key) for r in runs], **kw)
        cpu = span([resources(r)[0] for r in runs], 2)
        gpu = span([resources(r)[1] for r in runs], 0)
        lines.append(
            f"| {interval} | {tracker} | {len(runs)} | {col('posed', digits=0)} / {runs[0]['frames']} | {col('timely', digits=0)} | "
            f"{col('longest_loss', digits=0)} | {col('p50_ms')} | {col('p95_ms')} | {col('throughput_fps')} | "
            f"{col('update_hz')} | {col('update_p95_ms', digits=0)} | {col('ate_rmse_m', scale=100, digits=2)} | "
            f"{col('chamfer_l1_m', digits=3)} | {col('fscore_5cm', digits=3)} | {cpu} | {gpu} | "
            f"{col('rss_gib', digits=2)} | {col('gpu_peak_gib', digits=2)} |")
    return "\n".join(lines)


def experiments_table(data):
    groups = defaultdict(list)
    for run in data["runs"]:
        groups[run["config"]].append(run)
    lines = ["| Конфігурація | n | Вчасні / кадрів | Із позою | p50 мс | p95 мс | Оновл. | кадр→карта p95 мс | ATE см | Chamfer м | F@5 см |",
             "|" + "---|" * 11]
    for config, runs in groups.items():
        col = lambda key, **kw: span([r.get(key) for r in runs], **kw)
        lines.append(
            f"| {config} (res {data['process_res']}) | {len(runs)} | {col('timely', digits=0)} / {runs[0]['frames']} | "
            f"{col('posed', digits=0)} | {col('p50_ms')} | {col('p95_ms')} | {col('updates', digits=0)} | "
            f"{col('update_p95_ms', digits=0)} | {col('ate_rmse_m', scale=100, digits=2)} | "
            f"{col('chamfer_l1_m', digits=4)} | {col('fscore_5cm', digits=3)} |")
    return "\n".join(lines)


def main():
    sys.stdout.reconfigure(encoding="utf-8")  # tables contain Ukrainian headers; Windows consoles default to cp1252
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("files", nargs="+", type=Path)
    for path in parser.parse_args().files:
        data = json.loads(path.read_text(encoding="utf-8"))
        print(f"### {path.name}\n")
        git = data.get("git")
        print(f"sequence {data.get('sequence')}, {data.get('created_utc')}" + (f", commit {git['commit'][:7]}" if git else "") + "\n")
        print(matrix_table(data) if "git" in data else experiments_table(data))
        idle = data.get("idle_resources")
        if idle:
            print(f"\nпередзапуск: GPU {idle['gpu_util_mean_pct']}%, CPU процесу {idle['process_cpu_cores_mean']:.2f} ядер")
        print()


if __name__ == "__main__":
    main()
