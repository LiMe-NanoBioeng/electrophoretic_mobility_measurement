"""One measurement: live view, injection, recording.

With an operator (the GUI) the run starts in a live phase that is not saved. The operator
starts the injection; from then on everything is saved in one folder.
"""
import csv
import json
import math
import threading
from collections import deque
from datetime import datetime
from pathlib import Path

import tifffile

from ammeter import CurrentLog
from hardware import HardwareError

READOUT_MS = 22.0        # full-frame readout time reported by the C11440-10C
MARGIN_MS = 60.0         # time to fetch an image before the next trigger
IMAGE_TIMEOUT_S = 2.0
UNLIMITED = 1_000_000    # frames requested from the camera; live view has no fixed length
CURRENT_BEFORE_S = 10    # current readings kept from before the injection


def check_protocol(cfg, rig):
    cam, channels, stage = cfg["camera"], cfg["protocol"]["channels"], cfg["stage"]
    if cam["frame_interval_ms"] < cam["exposure_ms"] + READOUT_MS + MARGIN_MS:
        raise HardwareError("frame_interval_ms is too short for the camera exposure")
    for ch in channels:
        if ch not in rig.leds:
            raise HardwareError(f"no LED pin configured for '{ch}'")
        if not 0 < cfg["led_ms"].get(ch, 0) <= cam["exposure_ms"] - cam["led_delay_ms"]:
            raise HardwareError(f"led_ms for '{ch}' must be above 0 and fit in the camera exposure")
    if math.hypot(*stage["direction"]) == 0:
        raise HardwareError("stage direction must not be zero")
    if not 0 < stage["detection_distance_mm"] <= stage["max_travel_mm"]:
        raise HardwareError("detection_distance_mm must be above 0 and within max_travel_mm")


def match_led_times(led_ms, signal, minimum=2.0):
    """Shorten the brighter channels so that all signals equal the weakest one."""
    if min(signal.values()) <= 0:
        raise ValueError("no signal in one of the channels")
    target = min(signal.values())
    return {ch: max(minimum, round(led_ms[ch] * target / s, 1)) for ch, s in signal.items()}


class Operator:
    """What a user interface provides. Methods are called from the measuring thread."""

    def __init__(self):
        self.inject, self.stop = threading.Event(), threading.Event()

    def frame(self, image, channel, phase, time_s):
        """time_s is None during the live phase."""

    def status(self, text):
        pass

    def current(self, value_A, error):
        """Called from the ammeter thread; value_A is None when the meter did not answer."""


class Run:
    def __init__(self, rig, cfg, folder, operator=None):
        self.rig, self.cfg, self.folder = rig, cfg, Path(folder)
        self.op, self.live = operator or Operator(), operator is not None
        self.pending = deque()  # triggers whose image has not arrived: (channel, phase, t, led_s)
        self.frames = []        # the same, for every saved image
        self.t0 = self.writer = None
        self.due = 0.0
        self.last = 0.0

    # ---- images -------------------------------------------------------------
    def _collect(self):
        """Fetch the images that have arrived and pair each with its trigger."""
        while self.rig.images_waiting() > 0:
            image = self.rig.pop_image()
            if not self.pending:
                raise HardwareError("the camera sent an image without a trigger; "
                                    "check that its trigger source is EXTERNAL")
            channel, phase, t, led = self.pending.popleft()
            if phase != "live":
                self.writer.write(image, contiguous=True)
                self.frames.append((channel, phase, t, led))
            # t0 is set between two frames, so a late live image must not get a time.
            self.op.frame(image, channel, phase, None if phase == "live" else t - self.t0 + led / 2)

    def _ready(self, events):
        """Wait until the next trigger is due and the last image is in.

        Waiting for the image guarantees that blue and green can never be swapped.
        Returns False if the operator did something first.
        """
        clock = self.rig.clock
        while True:
            if any(e.is_set() for e in events):
                return False
            self._collect()
            now = clock.now()
            if not self.pending and now >= self.due:
                return True
            if self.pending and now > self.last + self.cfg["camera"]["exposure_ms"] / 1000 + IMAGE_TIMEOUT_S:
                raise HardwareError("a camera trigger produced no image. Close this window and run "
                                    "'python mobility.py trigger' to find the cause")
            clock.sleep(0.005 if self.pending else min(0.01, max(self.due - now, 0)))

    def _capture(self, phase, cycles, events):
        """Returns False if one of the events ended the phase."""
        interval = self.cfg["camera"]["frame_interval_ms"] / 1000
        n = 0
        while cycles is None or n < cycles:
            for channel in self.cfg["protocol"]["channels"]:
                if not self._ready(events):
                    return False
                start = self.rig.clock.now()
                t, led = self.rig.expose(channel)
                self.pending.append((channel, phase, t, led))
                self.last = self.rig.clock.now()
                self.due = max(self.due + interval, start + interval / 2) if self.due else start + interval
            n += 1
        return True

    def _finish_images(self):
        self.due = 0.0
        self._ready(())

    # ---- sequence -----------------------------------------------------------
    def execute(self, ammeter=None):
        """Returns the run folder, or None if the operator stopped before injecting."""
        rig, p, s, op = self.rig, self.cfg["protocol"], self.cfg["stage"], self.op
        check_protocol(self.cfg, rig)
        current = CurrentLog(ammeter, rig.clock, self.cfg["ammeter"]["period_s"], op.current) if ammeter else None
        status, cross, started, moved = "failed", None, None, False
        try:
            if current:
                current.start()  # during the live view already, so a silent meter is noticed in time
            rig.setup()
            cross = rig.position()
            norm = math.hypot(*s["direction"])
            rig.arm(UNLIMITED)
            if self.live:
                op.status("Live view (not saved)")
                self._capture("live", None, (op.inject, op.stop))
                if op.stop.is_set():
                    status = "stopped"
                    return None
            # Everything slow is done before the voltage is switched.
            self.folder.mkdir(parents=True)
            self.writer = tifffile.TiffWriter(self.folder / "images.tif", bigtiff=True)
            started = datetime.now().isoformat(timespec="milliseconds")
            self.t0 = rig.set_labsmith(True)
            op.status("Injected: recording at the cross")
            target = [c + d / norm * s["detection_distance_mm"] * 1000
                      for c, d in zip(cross, s["direction"])]
            done = self._capture("cross", p["cross_cycles"], (op.stop,))
            if done:
                self._finish_images()
                op.status("Moving to the detection point")
                moved = True
                done = rig.move_to(target, op.stop.is_set)
            if done:
                op.status("Recording at the detection point")
                done = self._capture("detect", p["detect_cycles"], (op.stop,))
            if done:
                self._finish_images()
            rig.set_labsmith(False)
            status = "complete" if done else "stopped"
            if moved:
                op.status("Returning to the start position")
                rig.move_to(cross)
            self._finish_images()
            op.status("Stopping the camera and saving")
        except BaseException:
            try:
                rig.stop_stage()
            except Exception as e:
                print(f"could not stop the stage: {e}")
            raise
        finally:
            # Each step runs even if the one before it fails.
            for step in (rig.lines_low, rig.disarm, rig.lines_off, rig.restore,
                         current.stop if current else None,
                         self.writer.close if self.writer else None):
                try:
                    if step:
                        step()
                except Exception as e:
                    print(f"clean-up step failed: {e}")
            if started:
                self._save_tables(status, started, cross, current)
        return self.folder

    def _save_tables(self, status, started, cross, current):
        t0 = self.t0 if self.t0 is not None else 0.0
        with open(self.folder / "frames.csv", "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["image", "channel", "phase", "time_s", "led_ms"])  # time = middle of the flash
            w.writerows((i, ch, ph, f"{t - t0 + led / 2:.6f}", f"{led * 1000:.2f}")
                        for i, (ch, ph, t, led) in enumerate(self.frames))
        info = {"status": status, "injected": started, "images": len(self.frames),
                "cross_um": cross, "config": self.cfg}
        if current:
            rows = [(t - t0, i) for t, i in list(current.rows) if t - t0 >= -CURRENT_BEFORE_S]
            errors = [(round(t - t0, 1), e) for t, e in list(current.errors) if t >= t0]
            info["ammeter"] = {"identity": current.meter.identity, "readings": len(rows),
                               "dropouts": errors}
            with open(self.folder / "current.csv", "w", newline="") as f:
                w = csv.writer(f)
                w.writerow(["time_s", "current_A"])
                w.writerows((f"{t:.6f}", f"{i:.6e}") for t, i in rows)
        (self.folder / "run.json").write_text(json.dumps(info, indent=2), encoding="utf-8")
