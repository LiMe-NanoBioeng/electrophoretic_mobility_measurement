"""python -m unittest -v      (no hardware needed)"""
import copy
import csv
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

from ammeter import CurrentLog, Keithley6487
from analysis import AnalysisError, analyse_run, measured_current, mobility
from experiment import Operator, Run, match_led_times
from hardware import HardwareError, Rig
from mobility import load
from summary import save, stack, summarise
from simulate import FakeClock, FakeCore, FakeMeter
from trigger_test import trigger_test

BASE = load(Path(__file__).parent / "config.toml")


class FakeSerial:
    """A 6487 as seen on the bench: deaf while it measures continuously, until ^X."""
    def __init__(self):
        self.busy, self.arm, self.out, self.log, self.is_open = True, "INF", b"", [], False
        self.mute = False

    def __call__(self, *args, **kwargs):
        self.is_open = True
        return self

    def write(self, data):
        if data == b"\x18":
            self.busy = False
            return
        command = data.decode().strip()
        self.log.append(command)
        if self.busy or self.mute:
            return
        if command.startswith(":ARM:COUN"):
            self.arm = command.split()[1]
        elif command == ":INIT":
            self.busy = self.arm == "INF"
        self.out += {"*IDN?": b"KEITHLEY INSTRUMENTS INC.,MODEL 6487,1,B02\r", ":SYST:ERR?": b'0,"No error"\r',
                     ":READ?": b"+6.189014E-14A,+6.664111E+02,+0.000000E+00\r" if self.arm == "1" else b"",
                     }.get(command, b"")

    def read_until(self, end): reply, self.out = self.out, b""; return reply
    def reset_input_buffer(self): self.out = b""
    def flush(self): pass
    def close(self): self.is_open = False


class Meter(unittest.TestCase):
    def setUp(self):
        self.port, self.meter = FakeSerial(), Keithley6487("COM10")
        for patch in (mock.patch("serial.Serial", self.port), mock.patch("ammeter.time.sleep")):
            patch.start()
            self.addCleanup(patch.stop)

    def test_connects_again_after_it_was_left_measuring(self):
        for _ in range(3):
            self.meter.connect()
            self.assertAlmostEqual(self.meter.read(), 6.189014e-14)
            self.meter.close()
            self.assertTrue(self.port.busy)  # the front panel keeps showing the current
            self.assertFalse(self.port.is_open)

    def test_two_failures_reconnect(self):
        self.meter.connect()
        self.port.mute = True
        for _ in range(2):
            self.assertTrue(self.meter.connected)
            with self.assertRaisesRegex(HardwareError, "does not answer"):
                self.meter.read()
        self.assertFalse(self.meter.connected)
        self.port.mute = False
        self.meter.connect()
        self.assertAlmostEqual(self.meter.read(), 6.189014e-14)

    def test_never_touches_the_voltage_source(self):
        self.meter.connect()
        self.meter.read()
        self.meter.close()
        self.assertFalse([c for c in self.port.log if "SOUR" in c])


class Script(Operator):
    """An operator who presses a button after a given number of frames of a phase."""
    def __init__(self, inject_after=10, stop_at=None):
        super().__init__()
        self.inject_after, self.stop_at, self.seen = inject_after, stop_at, []

    def frame(self, image, channel, phase, time_s):
        self.seen.append((channel, phase, time_s))
        n = sum(p == phase for _, p, _ in self.seen)
        if phase == "live" and n == self.inject_after:
            self.inject.set()
        if self.stop_at == (phase, n):
            self.stop.set()

    def status(self, text):
        if self.stop_at == ("moving", 0) and text.startswith("Moving"):
            self.stop.set()


class Simulated(unittest.TestCase):
    def setUp(self):
        self.cfg = copy.deepcopy(BASE)
        self.cfg["protocol"]["detect_cycles"] = 60
        self.cfg["analysis"]["roi"] = [22, 24, 20, 16]
        self.cfg["field"]["mean_current_A"] = 0.8e-6
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def start(self, operator=None):
        self.clock = FakeClock()
        self.core = FakeCore(self.clock, self.cfg)
        self.folder = Path(self.tmp.name) / "run"
        return Run(Rig(self.core, self.cfg, self.clock), self.cfg, self.folder, operator)

    def labsmith(self):
        return [bool(p & self.core.ls_bit) for _, p in self.core.pin_log]

    def assert_safe_end(self):
        self.assertEqual(self.core.pins, 0)
        self.assertFalse(self.core.open)
        self.assertEqual(self.core.get_property("Camera", "TRIGGER SOURCE"), "INTERNAL")
        self.assertEqual((self.core.get_exposure(), self.core.auto_shutter), (10.0, True))

    def check_result(self, folder):
        r = analyse_run(folder)
        self.assertAlmostEqual(r["marker_time_s"], 5000 / 700, delta=0.05)
        expected = mobility(5e-3, r["field_V_per_m"], 5000 / 700, 5000 / 450)
        self.assertAlmostEqual(r["species"][0]["mobility_2022_sign"] / expected, 1, delta=0.02)
        self.assertLess(r["species"][0]["mu_ep"], 0)

    def test_operator_injects_after_live_view(self):
        op = Script(inject_after=11)  # odd: the click comes in the middle of a colour pair
        self.check_result(self.start(op).execute())
        self.assert_safe_end()
        self.assertEqual(self.core.get_x_position("Stage"), 1000.0)
        levels = self.labsmith()
        first, last = levels.index(True), len(levels) - levels[::-1].index(True)
        self.assertTrue(all(levels[first:last]))          # high without gaps until the end
        self.assertGreater(first, 2 * 11)                 # and never during the live view
        rows = list(csv.DictReader((self.folder / "frames.csv").read_text().splitlines()))
        p = self.cfg["protocol"]
        self.assertEqual(len(rows), 2 * (p["cross_cycles"] + p["detect_cycles"]))
        self.assertTrue(all(t is None for _, ph, t in op.seen if ph == "live"))

    def test_without_operator(self):
        self.check_result(self.start().execute())
        self.assert_safe_end()

    def test_stop_in_live_view_never_triggers_labsmith(self):
        self.assertIsNone(self.start(Script(stop_at=("live", 6), inject_after=99)).execute())
        self.assertFalse(any(self.labsmith()))
        self.assertFalse(self.folder.exists())
        self.assert_safe_end()

    def test_stop_while_recording(self):
        for where in (("cross", 1), ("moving", 0), ("detect", 20)):
            with self.subTest(where):
                self.setUp()
                self.start(Script(stop_at=where)).execute()
                self.assertEqual(json.loads((self.folder / "run.json").read_text())["status"], "stopped")
                self.assertTrue(any(self.labsmith()))
                self.assertEqual(self.core.get_x_position("Stage"), 1000.0)
                self.assert_safe_end()

    def test_camera_stops_without_the_60_s_wait(self):
        stops = [("live", n) for n in range(1, 6)] + [("cross", 1), ("moving", 0), ("detect", 20)]
        for where in [*stops, None]:
            with self.subTest(where):
                self.setUp()
                run, seen = self.start(Script(stop_at=where)), []
                stop = self.core.stop_sequence_acquisition

                def stop_camera():
                    seen.append((self.core.pins, self.core.get_x_position("Stage")))
                    stop()
                self.core.stop_sequence_acquisition = stop_camera
                run.execute()
                self.assertFalse(self.core.timed_out)
                self.assertEqual(seen, [(0, 1000.0)])  # LabSmith low and stage back already
                self.assert_safe_end()
    def test_led_times_set_brightness_and_are_recorded(self):
        self.cfg["led_ms"].update(blue=60.0, green=20.0)
        self.start().execute()
        for r in csv.DictReader((self.folder / "frames.csv").read_text().splitlines()):
            self.assertAlmostEqual(float(r["led_ms"]), {"blue": 60, "green": 20}[r["channel"]], delta=4)

    def test_mean_over_runs_with_different_flow(self):
        """The flow changes between the runs, the difference in velocity (mobility) does not."""
        folders = []
        for i, eof in enumerate((700.0, 640.0, 590.0)):
            run = self.start()
            run.folder = Path(self.tmp.name) / f"run{i}"
            self.core.velocity = {"green": eof, "blue": eof - 250}
            folders.append(run.execute())
            analyse_run(folders[-1])
        self.start().execute()  # a run that was never analysed
        s = summarise([*folders, self.folder])
        self.assertEqual(s["skipped"], [("run", "not analysed")])
        species, = s["species"]
        e = 35.1 * 0.8e-6 / 1.6283185e-9
        self.assertEqual(species["n"], 3)
        self.assertAlmostEqual(species["mean"] / (-250e-6 / e), 1, delta=0.02)
        self.assertLess(species["sd"] / abs(species["mean"]), 0.02)
        self.assertGreater(s["eof"]["sd"] / s["eof"]["mean"], 0.05)
        mu, traces = stack(s)
        for channel, expected in (("green", 0), ("blue", species["mean"])):
            mean = traces[channel].mean(axis=0)  # the stacked peaks fall on top of each other
            self.assertGreater(np.nanmax(mean), 0.95)
            self.assertAlmostEqual(mu[np.nanargmax(mean)], expected, delta=abs(species["mean"]) * 0.05)
        out = save(s, Path(self.tmp.name) / "out")
        self.assertEqual(len((out / "runs.csv").read_text().splitlines()), 4)

    def test_failed_analysis_leaves_no_old_result(self):
        folder = self.start().execute()
        analyse_run(folder)
        self.cfg["analysis"]["roi"] = [60, 60, 30, 30]
        with self.assertRaises(AnalysisError):
            analyse_run(folder, self.cfg)
        with self.assertRaises(AnalysisError):
            summarise([folder])

    def test_match(self):
        self.assertEqual(match_led_times({"blue": 60, "green": 60}, {"blue": 500, "green": 1500}),
                         {"blue": 60, "green": 20})
        with self.assertRaises(ValueError):
            match_led_times({"blue": 60, "green": 60}, {"blue": 0, "green": 1500})

    def test_current_log_is_used(self):
        folder, op = self.run_with_meter()
        r = analyse_run(folder)
        self.assertIn("current.csv", r["current_source"])
        self.assertAlmostEqual(r["mean_current_A"], 1.0e-6)  # the sign of the meter is ignored
        self.assertTrue(op.shown and not any(error for _, error in op.shown))

    def run_with_meter(self, value=-1.0e-6, fails=lambda n: False):
        """A run with a meter that raises on the calls for which fails(call number) is true."""
        self.cfg["ammeter"]["period_s"] = 0.0005
        op, calls = Script(), []
        show, op.shown = op.frame, []
        op.frame = lambda *a: (show(*a), time.sleep(0.002))  # give the ammeter thread real time
        op.current = lambda value, error: op.shown.append((value, error))
        run = self.start(op)
        meter = FakeMeter(self.core)

        def read():
            calls.append(1)
            if fails(len(calls)):
                raise HardwareError("no answer")
            return value
        meter.read = read
        with mock.patch.object(CurrentLog.__init__, "__defaults__", (lambda value, error: None, 0.001)):
            return run.execute(meter), op

    def test_meter_dropout_does_not_stop_the_run(self):
        folder, op = self.run_with_meter(fails=lambda n: n % 3 == 0)
        info = json.loads((folder / "run.json").read_text())
        self.assertEqual(info["status"], "complete")
        self.assertTrue(info["ammeter"]["dropouts"] and info["ammeter"]["readings"])
        self.assertAlmostEqual(analyse_run(folder)["mean_current_A"], 1.0e-6)
        self.assertIn((None, "no answer"), op.shown)

    def test_dead_or_unwired_meter_falls_back_to_the_typed_current(self):
        for options in ({"fails": lambda n: True}, {"value": 7e-14}):
            self.setUp()
            folder, _ = self.run_with_meter(**options)
            r = analyse_run(folder)
            self.assertEqual((r["mean_current_A"], len(r["notes"]), r["warnings"]), (0.8e-6, 1, []))
            self.cfg["field"]["mean_current_A"] = 0.0
            with self.assertRaisesRegex(AnalysisError, "meter saw no current"):
                analyse_run(folder, self.cfg)

    def test_long_gap_is_reported(self):
        folder = Path(self.tmp.name)
        times = [t for t in range(60) if not 20 <= t < 30]
        (folder / "current.csv").write_text(
            "time_s,current_A\n" + "".join(f"{t},{1e-6 if t > 0 else 5e-6}\n" for t in times))
        mean, gap = measured_current(folder, 59.0)
        self.assertAlmostEqual(mean, 1e-6)  # the first second is not averaged
        self.assertEqual(gap, 11)
        self.assertEqual(measured_current(folder, 100.0)[1], 41)  # the meter stopped early

    def test_missed_image_stops_the_run(self):
        for frame, recorded in ((5, False), (40, True)):  # in live view, while recording
            with self.subTest(frame):
                self.setUp()
                run = self.start(Script(inject_after=10))
                self.core.drop_frame = frame
                with self.assertRaisesRegex(HardwareError, "no image"):
                    run.execute()
                self.assert_safe_end()
                self.assertEqual(self.folder.exists(), recorded)

    def test_untriggered_image_stops_the_run(self):
        op = Script(inject_after=99)
        run = self.start(op)
        show = op.frame
        op.frame = lambda *a: (show(*a), self.core.images.append(self.core._image([], 0)))
        with self.assertRaisesRegex(HardwareError, "without a trigger"):
            run.execute()
        self.assert_safe_end()

    def test_unsafe_settings_never_pulse(self):
        def inverted(core): core.props["Arduino-Hub"]["Logic"] = ("Inverted", [])
        def far(_): self.cfg["stage"]["detection_distance_mm"] = 99
        def polarity(_): self.cfg["camera"]["properties"]["TriggerPolarity"] = "UP"
        def long_led(_): self.cfg["led_ms"]["blue"] = 500.0
        for change in (inverted, far, polarity, long_led):
            with self.subTest(change.__name__):
                self.setUp()
                run = self.start()
                change(self.core)
                with self.assertRaises(HardwareError):
                    run.execute()
                self.assertTrue(all(p == 0 for _, p in self.core.pin_log))

    def test_trigger_test_names_the_cause(self):
        for setting, expected in (({}, "trigger works"), ({"cable": False}, "no trigger reached"),
                                  ({"gives_up": True}, "gives up")):
            with self.subTest(expected):
                rig = self.start().rig
                vars(self.core).update(setting)
                self.assertIn(expected, trigger_test(rig, say=lambda text: None))
                self.assertFalse(any(self.labsmith()))
                self.assert_safe_end()

    def test_pin_conflict(self):
        self.cfg["arduino"]["labsmith_pin"] = self.cfg["arduino"]["camera_pin"]
        with self.assertRaises(HardwareError):
            self.start()


if __name__ == "__main__":
    unittest.main()
