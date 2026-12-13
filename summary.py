"""Mean mobility and stacked electropherograms over repeated runs.

Every run is analysed on its own, with its own marker and current. Arrival times change
with the electroosmotic flow, mobilities do not, so the traces are stacked on a mobility axis.
"""
import csv
import json
from collections import Counter
from pathlib import Path

import numpy as np
from matplotlib.figure import Figure
from scipy.stats import t as student_t

from analysis import AnalysisError, mobility, normalise

COLOURS = {"blue": "tab:blue", "green": "tab:green"}


def list_runs(data):
    """Every run folder, oldest first: {folder, info, result or None}."""
    runs = []
    for path in sorted(Path(data).glob("*/run.json")):
        try:
            info = json.loads(path.read_text(encoding="utf-8"))
        except ValueError:
            continue
        runs.append({"folder": path.parent, "info": info, "result": load_result(path.parent)})
    return runs


def load_result(folder):
    try:
        return json.loads((Path(folder) / "result.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _kind(result):
    return tuple(s["channel"] for s in result["species"])


def _statistics(values):
    v = np.asarray(values, float)
    n = len(v)
    sd = float(v.std(ddof=1)) if n > 1 else None
    return {"n": n, "mean": float(v.mean()), "sd": sd,
            "ci95": float(student_t.ppf(0.975, n - 1) * sd / np.sqrt(n)) if n > 1 else None}


def summarise(folders):
    """Runs that cannot be averaged are listed in "skipped" with the reason."""
    good, skipped = [], []
    for folder in map(Path, folders):
        result = load_result(folder)
        if result is None:
            skipped.append((folder.name, "not analysed"))
        elif result["warnings"]:
            skipped.append((folder.name, "; ".join(result["warnings"])))
        else:
            good.append((folder, result))
    if good:  # peaks can only be matched between runs that show the same ones
        usual = Counter(_kind(r) for _, r in good).most_common(1)[0][0]
        skipped += [(f.name, "other peaks than the rest") for f, r in good if _kind(r) != usual]
        good = [(f, r) for f, r in good if _kind(r) == usual]
    if not good:
        raise AnalysisError("no analysed run to average")
    species = []
    for k, channel in enumerate(usual):
        values = [r["species"][k]["mu_ep"] for _, r in good]
        species.append({"channel": channel, "peak": usual[:k].count(channel) + 1,
                        **_statistics(values), "values": values})
    return {"runs": [f.name for f, _ in good], "skipped": skipped, "species": species,
            "eof": _statistics([r["eof_mobility_m2_per_Vs"] for _, r in good]), "_good": good}


def stack(summary, points=800):
    """Traces on a common mu_ep axis: (mu, {channel: array of runs x points})."""
    values = [0.0, *(v for s in summary["species"] for v in s["values"])]
    margin = 0.6 * (max(values) - min(values)) or 1e-9
    mu = np.linspace(min(values) - margin, max(values) + margin, points)
    traces = {}
    for folder, r in summary["_good"]:
        data = {}
        with open(folder / "electropherogram.csv", newline="") as f:
            for row in csv.DictReader(f):
                data.setdefault(row["channel"], []).append((float(row["time_s"]), float(row["intensity"])))
        for channel, rows in data.items():
            t, y = np.array(rows).T
            axis = -mobility(r["length_m"], r["field_V_per_m"], r["marker_time_s"], t)
            order = np.argsort(axis)
            traces.setdefault(channel, []).append(
                np.interp(mu, axis[order], normalise(y)[order], left=np.nan, right=np.nan))
    return mu, {ch: np.array(rows) for ch, rows in traces.items()}


def draw(figure, mu, traces):
    figure.clear()
    axes = figure.subplots(len(traces), 1, sharex=True, squeeze=False)[:, 0]
    for ax, (channel, rows) in zip(axes, traces.items()):
        ax.plot(mu * 1e8, rows.T, color="0.75", lw=0.8)
        ax.plot(mu * 1e8, rows.mean(axis=0), color=COLOURS.get(channel, "k"), lw=1.8,
                label=f"mean of {len(rows)}")  # gaps where a run has no data
        ax.set_ylabel(f"{channel} LED\n(normalised)")
        ax.legend(frameon=False, loc="upper right")
    axes[-1].set_xlabel("Electrophoretic mobility (10$^{-8}$ m$^2$/Vs)")


def text(summary):
    def line(name, s):
        if s["sd"] is None:
            return f"{name}: {s['mean']:+.3e} m²/Vs (one run)"
        return (f"{name}: {s['mean']:+.3e} ± {s['sd']:.1e} m²/Vs (SD, n = {s['n']}; "
                f"95 % interval of the mean ± {s['ci95']:.1e})")
    lines = [line(f"{s['channel']} peak {s['peak']}", s) for s in summary["species"]]
    lines.append(line("EOF", summary["eof"]))
    lines += [f"left out {name}: {why}" for name, why in summary["skipped"]]
    return "\n".join(lines)


def save(summary, out):
    """Write summary.json, runs.csv, stacked.csv and stacked.png."""
    out = Path(out)
    out.mkdir(parents=True)
    public = {k: v for k, v in summary.items() if not k.startswith("_")}
    (out / "summary.json").write_text(json.dumps(public, indent=2), encoding="utf-8")
    names = [f"{s['channel']}_{s['peak']}_mu_ep" for s in summary["species"]]
    with open(out / "runs.csv", "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["run", "current_A", "field_V_per_m", "marker_time_s", "eof_mobility", *names])
        for folder, r in summary["_good"]:
            w.writerow([folder.name, r["mean_current_A"], r["field_V_per_m"], r["marker_time_s"],
                        r["eof_mobility_m2_per_Vs"], *(s["mu_ep"] for s in r["species"])])
    mu, traces = stack(summary)
    with open(out / "stacked.csv", "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["mu_ep_m2_per_Vs", *(f"{ch}_mean" for ch in traces)])
        w.writerows(zip(mu, *(rows.mean(axis=0) for rows in traces.values())))
    figure = Figure(figsize=(7, 2.4 * len(traces)), layout="constrained")
    draw(figure, mu, traces)
    figure.savefig(out / "stacked.png", dpi=150)
    return out
