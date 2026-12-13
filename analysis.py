"""Electropherograms -> arrival times -> electrophoretic mobility.

Follows MobilityMeasurement.m: 3-point moving median, median baseline, peak search
with prominence 0.05, bounded Gaussian fit, then
    mobility = L/E * (1/t_marker - 1/t)
which is positive for species slower than the neutral marker (anions when the
electroosmotic flow carries everything towards the detector). `mu_ep` has the
opposite, physical sign: negative for anions.
"""
import csv
import json
from pathlib import Path

import numpy as np
import tifffile
from scipy.optimize import curve_fit
from scipy.signal import find_peaks, peak_widths


SETTLE_S = 1.0        # voltages switch and the meter changes range: not averaged
NO_CURRENT_A = 1e-9   # a mean below this means the meter is not in the circuit
LONGEST_GAP_S = 5.0


class AnalysisError(RuntimeError):
    pass


def gaussians(t, *p):
    """MATLAB gauss1/gauss2 form: a*exp(-((t-b)/c)^2)."""
    return sum(a * np.exp(-(((t - b) / c) ** 2)) for a, b, c in zip(p[::3], p[1::3], p[2::3]))


def normalise(signal):
    y = np.asarray(signal, float)
    padded = np.concatenate([[np.nan], y, [np.nan]])
    y = np.nanmedian(np.stack([padded[:-2], padded[1:-1], padded[2:]]), axis=0)
    y = y - np.median(y)
    if y.max() <= 0:
        raise AnalysisError("flat signal: no peak in this channel")
    return y / y.max()


def arrival_times(time, signal, n_peaks):
    """Fitted peak centres, earliest first (may be fewer than n_peaks)."""
    t, y = np.asarray(time, float), normalise(signal)
    idx, _ = find_peaks(y, prominence=0.05)
    if not len(idx):
        raise AnalysisError("no peak found")
    idx = idx[np.argsort(y[idx])[::-1][:n_peaks]]
    _, _, left, right = peak_widths(y, np.sort(idx), rel_height=0.5)
    grid = np.arange(len(t))
    width = dict(zip(np.sort(idx), np.interp(right, grid, t) - np.interp(left, grid, t)))
    p0, lo, hi = [], [], []
    for i in idx:
        w = width[i]
        p0 += [min(y[i], 1 - 1e-9), t[i], w]
        lo += [0, t[i] - w, w / 2]
        hi += [1, t[i] + w, w * 2]
    p, _ = curve_fit(gaussians, t, y, p0=p0, bounds=(lo, hi))
    return np.sort(p[1::3])


def split_marker(arrivals, marker_channel, marker_peak="first"):
    """arrivals: {channel: times}. Returns (marker time, [(channel, time), ...])."""
    in_marker = list(arrivals[marker_channel])
    marker = in_marker.pop(0 if marker_peak == "first" else -1)
    rest = [(marker_channel, t) for t in in_marker]
    rest += [(ch, t) for ch, ts in arrivals.items() if ch != marker_channel for t in ts]
    return marker, rest


def field(current_A, resistivity, area):
    return resistivity * current_A / area


def mobility(length_m, e_field, t_marker, t):
    return length_m / e_field * (1 / t_marker - 1 / np.asarray(t))


def measured_current(folder, t_end=np.inf):
    """(mean current in A, longest gap in s) from the meter, or None if it saw no real current."""
    path = Path(folder) / "current.csv"
    if not path.exists():
        return None
    with open(path, newline="") as f:
        rows = [(float(r["time_s"]), float(r["current_A"])) for r in csv.DictReader(f)]
    use = [(t, i) for t, i in rows if SETTLE_S <= t <= t_end]
    if not use:
        return None
    t, i = np.array(use).T
    mean = abs(float(i.mean()))  # the sign only depends on which way round the meter is connected
    if mean < NO_CURRENT_A:
        return None
    return mean, float(np.diff([SETTLE_S, *t, t_end if np.isfinite(t_end) else t[-1]]).max())


def _mean_current(folder, cfg, t_end):
    """(current, source, notes)"""
    typed = float(cfg["field"]["mean_current_A"])
    measured = measured_current(folder, t_end)
    if measured:
        mean, gap = measured
        notes = [f"the meter gave no reading for {gap:.0f} s"] if gap > LONGEST_GAP_S else []
        return mean, "measured (current.csv), from injection to last arrival", notes
    metered = (folder / "current.csv").exists()
    if typed:
        return typed, "typed mean current", ["no usable reading from the meter: typed current used"] if metered else []
    raise AnalysisError("the meter saw no current (below 1 nA): check its wiring, or type the mean current"
                        if metered else "no current: type the mean current")


def analyse_run(folder, cfg=None):
    """Analyse a run folder; cfg overrides the settings saved with the run."""
    folder = Path(folder)
    (folder / "result.json").unlink(missing_ok=True)  # never leave an outdated result behind
    info = json.loads((folder / "run.json").read_text(encoding="utf-8"))
    cfg = cfg or info["config"]
    an = cfg["analysis"]
    x, y, w, h = an["roi"]
    with open(folder / "frames.csv", newline="") as f:
        rows = list(csv.DictReader(f))
    signals = {ch: ([], []) for ch in an["peaks"]}
    with tifffile.TiffFile(folder / "images.tif") as tif:
        pages = tif.pages
        if len(pages) != len(rows):
            raise AnalysisError(f"{len(pages)} images but {len(rows)} triggers in {folder}")
        if not (w > 0 and h > 0):
            detect = [i for i, r in enumerate(rows) if r["phase"] == "detect"]
            mean = np.mean([pages[i].asarray() for i in detect[::4]], axis=0)
            tifffile.imwrite(folder / "mean.tif", mean.astype(np.float32))
            raise AnalysisError("no ROI set. Open mean.tif in ImageJ, draw a rectangle on the "
                                "channel and enter x, y, w, h as roi in the config")
        if y + h > pages[0].shape[0] or x + w > pages[0].shape[1]:
            raise AnalysisError("roi lies outside the image")
        for i, r in enumerate(rows):
            if r["phase"] == "detect" and r["channel"] in signals:
                signals[r["channel"]][0].append(float(r["time_s"]))
                signals[r["channel"]][1].append(pages[i].asarray()[y:y + h, x:x + w].mean())

    with open(folder / "electropherogram.csv", "w", newline="") as f:
        out = csv.writer(f)
        out.writerow(["channel", "time_s", "intensity"])
        for ch, (t, s) in signals.items():
            out.writerows((ch, a, b) for a, b in zip(t, s))

    arrivals = {ch: arrival_times(t, s, an["peaks"][ch]) for ch, (t, s) in signals.items()}
    warnings = [f"{ch}: found {len(arrivals[ch])} of {n} expected peaks"
                for ch, n in an["peaks"].items() if len(arrivals[ch]) < n]
    marker, species = split_marker(arrivals, an["marker_channel"], an["marker_peak"])
    current, source, notes = _mean_current(folder, cfg, max(max(t) for t in arrivals.values()))
    e = field(current, cfg["field"]["resistivity_ohm_m"], cfg["field"]["channel_area_m2"])
    length = info["config"]["stage"]["detection_distance_mm"] / 1000
    mob = [float(mobility(length, e, marker, t)) for _, t in species]
    result = {
        "roi": [x, y, w, h], "run_status": info["status"], "length_m": length, "mean_current_A": current,
        "current_source": source, "field_V_per_m": e, "marker_time_s": float(marker),
        "eof_mobility_m2_per_Vs": length / e / float(marker),
        "species": [{"channel": ch, "arrival_s": float(t), "mobility_2022_sign": m, "mu_ep": -m}
                    for (ch, t), m in zip(species, mob)],
        "warnings": warnings,  # these keep a run out of the mean
        "notes": notes}        # these do not
    (folder / "result.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
    _plot(folder, signals, arrivals)
    return result


def _plot(folder, signals, arrivals):
    try:
        import matplotlib
    except ImportError:
        print("matplotlib is not installed; skipping the plot")
        return
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    fig, axes = plt.subplots(len(signals), 1, sharex=True, squeeze=False,
                             figsize=(7, 2.4 * len(signals)))
    for ax, (ch, (t, s)) in zip(axes[:, 0], signals.items()):
        ax.plot(t, normalise(s), color="0.25", lw=1)
        for a in arrivals[ch]:
            ax.axvline(a, color="tab:red", lw=1)
        ax.set_ylabel(f"{ch}\n(normalised)")
    axes[-1, 0].set_xlabel("Time after injection (s)")
    fig.tight_layout()
    fig.savefig(folder / "electropherogram.png", dpi=150)
    plt.close(fig)
