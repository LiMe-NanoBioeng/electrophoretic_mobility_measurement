"""Start the measurement window, probe the hardware, or analyse a run.

Extension of https://github.com/hshintaku/python_electrophoretic_mobility

    python mobility.py probe                      list devices and settings (sends no pulses)
    python mobility.py trigger [config.toml]      test the camera trigger (flashes an LED, never LabSmith)
    python mobility.py ammeter [config.toml]      read the 6487 ten times
    python mobility.py gui [config.toml]          measurement window; --simulate needs no hardware
    python mobility.py analyse data\\<run> [config.toml]
    python mobility.py summary data\\<run1> data\\<run2> ...    mean of analysed runs
"""
import argparse
import sys
import tomllib
from pathlib import Path

from analysis import AnalysisError, analyse_run
from hardware import HardwareError, Rig, _strings

HERE = Path(__file__).parent


def load(path):
    with open(path, "rb") as f:
        return tomllib.load(f)


def connect():
    try:
        from pycromanager import Core
    except ImportError:
        raise HardwareError("pycromanager is not installed in this Python environment")
    return Core()


def probe():
    core = connect()
    camera, stage = core.get_camera_device(), core.get_xy_stage_device()
    print(f"default camera: {camera}\ndefault XY stage: {stage}")
    for label in _strings(core.get_loaded_devices()):
        print(f"\n[{label}]")
        for n in _strings(core.get_device_property_names(label)):
            allowed = _strings(core.get_allowed_property_values(label, n))
            print(f"  {n} = {core.get_property(label, n)}" + (f"   allowed: {allowed}" if allowed else ""))
    if stage:
        print(f"\nstage position (um): {core.get_x_position(stage)}, {core.get_y_position(stage)}")


def analyse(folder, config):
    r = analyse_run(folder, load(config) if config else None)
    print(f"E = {r['field_V_per_m']:.0f} V/m  (current: {r['current_source']})")
    print(f"marker {r['marker_time_s']:.3f} s, EOF mobility {r['eof_mobility_m2_per_Vs']:.3e} m2/Vs")
    for s in r["species"]:
        print(f"{s['channel']:>8}: {s['arrival_s']:.3f} s, mu_ep = {s['mu_ep']:+.3e} m2/Vs")
    for w in r["warnings"] + r["notes"]:
        print("WARNING", w)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("probe")
    sub.add_parser("trigger").add_argument("config", nargs="?", default=HERE / "config.toml")
    sub.add_parser("ammeter").add_argument("config", nargs="?", default=HERE / "config.toml")
    g = sub.add_parser("gui")
    g.add_argument("config", nargs="?", default=HERE / "config.toml")
    g.add_argument("--simulate", action="store_true")
    sub.add_parser("summary").add_argument("folders", nargs="+")
    a = sub.add_parser("analyse")
    a.add_argument("folder")
    a.add_argument("config", nargs="?")
    args = ap.parse_args()
    try:
        if args.cmd == "probe":
            probe()
        elif args.cmd == "trigger":
            from trigger_test import trigger_test
            print("\nRESULT: " + trigger_test(Rig(connect(), load(args.config))))
        elif args.cmd == "ammeter":
            from ammeter import check
            check(load(args.config))
        elif args.cmd == "summary":
            import summary
            print(summary.text(summary.summarise(args.folders)))
        elif args.cmd == "gui":
            import gui
            sys.exit(gui.main(load(args.config), args.simulate))
        else:
            analyse(args.folder, args.config)
    except (HardwareError, AnalysisError) as e:
        sys.exit(f"ERROR: {e}")


if __name__ == "__main__":
    main()
