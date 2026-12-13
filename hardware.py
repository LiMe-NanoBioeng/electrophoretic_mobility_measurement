"""Camera, stage and TTL lines, all through the Micro-Manager core.

`core` is pycromanager.Core() on the bench, or simulate.FakeCore in tests.
Only one thread may use it.
"""
import math
import time

import numpy as np


class HardwareError(RuntimeError):
    pass


class RealClock:
    now = staticmethod(time.perf_counter)
    sleep = staticmethod(time.sleep)

    def wait_until(self, t):
        """Sleep, then spin for the last 2 ms: LED times are only tens of ms long."""
        if (rest := t - self.now()) > 0.002:
            self.sleep(rest - 0.002)
        while self.now() < t:
            pass


def _strings(vector):
    """Micro-Manager returns a Java StrVector; plain lists are accepted too."""
    if hasattr(vector, "size") and hasattr(vector, "get"):
        return [str(vector.get(i)) for i in range(vector.size())]
    return [str(v) for v in vector]


def pin_mask(pin):
    if pin not in range(8, 14):
        raise HardwareError(f"Arduino pin {pin} is not an output; use pins 8 to 13")
    return 1 << (pin - 8)


class Rig:
    def __init__(self, core, cfg, clock=None):
        self.core, self.cfg, self.clock = core, cfg, clock or RealClock()
        a = cfg["arduino"]
        self.hub, self.switch, self.shutter = a["hub"], a["switch"], a["shutter"]
        self.camera_bit = pin_mask(a["camera_pin"])
        self.labsmith_bit = pin_mask(a["labsmith_pin"])
        self.leds = {name: pin_mask(pin) for name, pin in cfg["led_pins"].items()}
        masks = [self.camera_bit, self.labsmith_bit, *self.leds.values()]
        if len(set(masks)) != len(masks):
            raise HardwareError("camera, LabSmith and every LED need their own Arduino pin")
        self.hold = 0  # the LabSmith bit while it is high, so exposures do not interrupt it
        self.outputs_checked = False
        self.before = None  # camera settings to put back after the run

    # ---- set-up -------------------------------------------------------------
    def properties(self, label):
        """{name: (value, allowed values)} for a device."""
        c = self.core
        return {n: (c.get_property(label, n), _strings(c.get_allowed_property_values(label, n)))
                for n in _strings(c.get_device_property_names(label))}

    def _set(self, label, name, value, props):
        if name not in props:
            raise HardwareError(f"{label} has no property '{name}'. Run 'probe' to list them.")
        allowed = props[name][1]
        if allowed and value not in allowed:
            raise HardwareError(f"{label} '{name}' cannot be '{value}'; allowed: {allowed}")
        self.core.set_property(label, name, value)

    def setup(self):
        c, cam_cfg = self.core, self.cfg["camera"]
        loaded = _strings(c.get_loaded_devices())
        for label in (self.hub, self.switch, self.shutter):
            if label not in loaded:
                raise HardwareError(f"'{label}' is not loaded in Micro-Manager; loaded: {loaded}")
        self.camera, self.stage = c.get_camera_device(), c.get_xy_stage_device()
        if not self.camera or not self.stage:
            raise HardwareError("Micro-Manager needs a default camera and a default XY stage")

        # With inverted logic "off" would hold every line, including LabSmith, high.
        logic = self.properties(self.hub).get("Logic", ("Normal", []))[0]
        if logic != "Normal":
            raise HardwareError(f"{self.hub} 'Logic' is '{logic}'; set it to 'Normal' first")

        if c.is_sequence_running():
            raise HardwareError("the camera is running; stop Live mode in Micro-Manager")
        cam_props = self.properties(self.camera)
        self.before = (bool(c.get_auto_shutter()), float(c.get_exposure()),
                       {n: cam_props[n][0] for n in cam_cfg["properties"] if n in cam_props})
        c.set_auto_shutter(False)
        props = self.properties(self.switch)
        for name in ("Sequence", "Blanking Mode"):
            if name in props:
                self._set(self.switch, name, "Off", props)
        self.outputs_checked = True
        c.set_state(self.switch, 0)  # all lines low before the outputs are enabled
        c.set_shutter_open(self.shutter, True)

        for name, value in cam_cfg["properties"].items():
            self._set(self.camera, name, str(value), cam_props)
        c.set_exposure(float(cam_cfg["exposure_ms"]))
        c.set_circular_buffer_memory_footprint(int(cam_cfg["buffer_mb"]))

    # ---- TTL ----------------------------------------------------------------
    def _write(self, pattern):
        """Set the lines and return the estimated switching time."""
        before = self.clock.now()
        self.core.set_state(self.switch, pattern)
        return (before + self.clock.now()) / 2

    def set_labsmith(self, high):
        """Drive the LabSmith line. Returns the switching time."""
        self.hold = self.labsmith_bit if high else 0
        return self._write(self.hold)

    def expose(self, led):
        """Camera line and LED high together, then both low after this LED's own time.

        The camera exposes for a constant time from the rising edge, so the LED time
        sets the brightness. Returns (LED-on time, measured LED duration in s).
        """
        both = self.hold | self.camera_bit | self.leds[led]
        delay = self.cfg["camera"]["led_delay_ms"] / 1000
        if delay > 0:  # optional: let the rolling shutter open every row first
            start = self._write(self.hold | self.camera_bit)
            self.clock.wait_until(start + delay)
        on = self._write(both)
        self.clock.wait_until(on + self.cfg["led_ms"][led] / 1000)
        return on, self._write(self.hold) - on

    def lines_low(self):
        self.hold = 0
        if self.outputs_checked:  # writing 0 with inverted logic would set every line high
            self.core.set_state(self.switch, 0)

    def lines_off(self):
        self.lines_low()
        if self.outputs_checked:
            self.core.set_shutter_open(self.shutter, False)

    # ---- camera -------------------------------------------------------------
    def arm(self, frames):
        self.core.clear_circular_buffer()
        self.core.start_sequence_acquisition(int(frames), 0.0, True)
        self.clock.sleep(0.5)

    def disarm(self):
        """Stop the camera. Call lines_low() first and lines_off() afterwards.

        The Hamamatsu driver stops only after one more image, or after 60 s without one.
        So one last image (no LED, not saved) is triggered and the stop command is sent
        while it is still being exposed.
        """
        if not self.core.is_sequence_running():
            return
        if self.outputs_checked:
            # A trigger during the previous exposure or readout would be ignored.
            self.clock.sleep(self.cfg["camera"]["exposure_ms"] / 1000 + 0.1)
            self.core.set_state(self.switch, self.camera_bit)
            self.core.set_state(self.switch, 0)
        start = self.clock.now()
        self.core.stop_sequence_acquisition()
        if (took := self.clock.now() - start) > 5:
            print(f"the camera took {took:.0f} s to stop")
    def restore(self):
        """Put the camera back as it was, so Live mode works again."""
        if self.before is None:
            return
        auto_shutter, exposure, props = self.before
        for name, value in props.items():
            self.core.set_property(self.camera, name, value)
        self.core.set_exposure(exposure)
        self.core.set_auto_shutter(auto_shutter)

    def images_waiting(self):
        return self.core.get_remaining_image_count()

    def pop_image(self):
        img = self.core.pop_next_tagged_image()
        return np.reshape(img.pix, (img.tags["Height"], img.tags["Width"]))

    # ---- stage --------------------------------------------------------------
    def position(self):
        return self.core.get_x_position(self.stage), self.core.get_y_position(self.stage)

    def move_to(self, xy, stop=lambda: False):
        """Move and wait. Returns False if stop() became true on the way."""
        s = self.cfg["stage"]
        self._wait_for_stage()  # it may still be slowing down after a stop
        distance = math.dist(xy, self.position())
        if distance > s["max_travel_mm"] * 1000:
            raise HardwareError(f"move of {distance / 1000:.2f} mm exceeds max_travel_mm")
        self.core.set_xy_position(self.stage, float(xy[0]), float(xy[1]))
        if not self._wait_for_stage(stop):
            return False
        error = math.dist(xy, self.position())
        if error > s["tolerance_um"]:
            raise HardwareError(f"stage stopped {error:.1f} um from the target")
        return True

    def _wait_for_stage(self, stop=lambda: False):
        deadline = self.clock.now() + self.cfg["stage"]["timeout_s"]
        while self.core.device_busy(self.stage):
            if stop():
                self.stop_stage()
                return False
            if self.clock.now() > deadline:
                self.stop_stage()
                raise HardwareError("stage did not stop moving in time")
            self.clock.sleep(0.02)
        return True

    def stop_stage(self):
        self.core.stop(self.stage)
