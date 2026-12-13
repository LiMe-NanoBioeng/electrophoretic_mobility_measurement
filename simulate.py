"""A stand-in for pycromanager.Core, for testing without hardware."""
import time
from types import SimpleNamespace

import numpy as np

from hardware import RealClock

VELOCITY = {"green": 700.0, "blue": 450.0}  # um/s; green = neutral marker


class FakeClock:
    """Virtual time: tests finish at once."""
    def __init__(self):
        self.t = 100.0

    def now(self):
        return self.t

    def sleep(self, s):
        self.t += max(s, 0)

    def wait_until(self, t):
        self.t = max(self.t, t)


class SimClock(RealClock):
    """Real time, for trying the GUI."""
    @property
    def t(self):
        return self.now()

    @t.setter
    def t(self, value):
        self.sleep(max(value - self.now(), 0))


class FakeMeter:
    """About 0.8 uA while the LabSmith line is high."""
    identity, connected = "simulated meter", True

    def __init__(self, core, seconds=0.0):
        self.core, self.seconds = core, seconds

    def connect(self): pass
    def close(self): pass

    def read(self):
        time.sleep(self.seconds)
        on = self.core.pins & self.core.ls_bit
        return (0.8e-6 if on else 7e-14) * (1 + 0.01 * np.random.standard_normal())


class FakeCore:
    """A band waits at the cross; its two dyes move off when the LabSmith line goes high."""
    SIZE, PIXEL_UM, SPEED_UM_S = 64, 5.0, 3000.0
    PLUG_UM = 550.0  # marker peak about 1.3 s wide, as in the 2022 runs
    COUNTS_PER_MS = {"blue": 25.0, "green": 80.0}  # brightness grows with the LED time

    def __init__(self, clock, cfg, velocity_um_s=VELOCITY, seed=0):
        self.clock, self.velocity = clock, velocity_um_s  # {led: um/s}
        a = cfg["arduino"]
        bit = lambda pin: 1 << (pin - 8)
        self.cam_bit, self.ls_bit = bit(a["camera_pin"]), bit(a["labsmith_pin"])
        self.leds = {bit(p): name for name, p in cfg["led_pins"].items()}
        self.props = {
            "Arduino-Hub": {"Logic": ("Normal", ["Normal", "Inverted"])},
            "Arduino-Switch": {"Sequence": ("On", ["On", "Off"]),
                               "Blanking Mode": ("Idle", ["On", "Off"])},
            "Arduino-Shutter": {},
            "Camera": {"TRIGGER SOURCE": ("INTERNAL", ["INTERNAL", "EXTERNAL"]),
                       "TRIGGER ACTIVE": ("EDGE", ["EDGE", "LEVEL"]),
                       "TriggerPolarity": ("NEGATIVE", ["NEGATIVE", "POSITIVE"])}}
        self.state, self.pins, self.open = 0, 0, False
        self.xy, self.goal, self.arrive = (1000.0, 2000.0), (1000.0, 2000.0), 0.0
        self.cross, self.injected, self.images, self.armed = self.xy, None, [], 0
        self.exposed_at, self.timed_out = -1e9, False  # see stop_sequence_acquisition
        self.cable, self.gives_up = True, False  # trigger cable connected; driver times out
        self.drop_frame, self.triggers, self.lit = None, 0, {}
        self.rng = np.random.default_rng(seed)
        self.pin_log = []

    # devices and properties
    def get_loaded_devices(self): return [*self.props, "Stage"]
    def get_camera_device(self): return "Camera"
    def get_xy_stage_device(self): return "Stage"
    def get_device_property_names(self, d): return list(self.props[d])
    def get_property(self, d, n): return self.props[d][n][0]
    def get_allowed_property_values(self, d, n): return self.props[d][n][1]
    def set_property(self, d, n, v): self.props[d][n] = (v, self.props[d][n][1])
    auto_shutter, exposure_ms = True, 10.0
    def get_auto_shutter(self): return self.auto_shutter
    def set_auto_shutter(self, on): self.auto_shutter = on
    def get_exposure(self): return self.exposure_ms
    def set_exposure(self, ms): self.exposure_ms = ms
    def set_circular_buffer_memory_footprint(self, mb): pass

    # TTL: a pattern reaches the pins only while the shutter is open
    def set_state(self, d, pattern):
        self.state = pattern
        self.clock.t += 0.003
        if self.open:
            self._pins(pattern)

    def set_shutter_open(self, d, is_open):
        self.open = is_open
        self._pins(self.state if is_open else 0)

    def _pins(self, new):
        if self.props["Arduino-Hub"]["Logic"][0] == "Inverted":
            new = ~new & 0b111111
        now, rising, falling = self.clock.t, new & ~self.pins, self.pins & ~new
        self.pins = new
        self.pin_log.append((now, new))
        if rising & self.ls_bit and self.injected is None:
            self.injected = now
        if rising & self.cam_bit and self.cable and not self._exposing():
            self.exposed_at = now
        for bit, name in self.leds.items():
            if rising & bit:
                self.lit[name] = now
        if falling & self.cam_bit and self.armed and self.cable and not (
                self.gives_up and now - self.armed_at > 5):
            self.triggers += 1
            flash = [(n, self.lit[n]) for b, n in self.leds.items() if falling & b]
            if self.triggers != self.drop_frame:
                self.armed -= 1
                self.images.append(self._image(flash, now))

    def _image(self, flash, end):
        n = self.SIZE
        img = self.rng.normal(400, 4, (n, n))
        for led, start in flash:
            if led in self.velocity:
                elapsed = 0 if self.injected is None else max((start + end) / 2 - self.injected, 0)
                x = self._x() - self.cross[0] + (np.arange(n) - n / 2) * self.PIXEL_UM
                peak = self.COUNTS_PER_MS[led] * (end - start) * 1000
                img[24:40] += peak * np.exp(-((x - self.velocity[led] * elapsed) / self.PLUG_UM) ** 2)
        return img.clip(0, 65535).astype(np.uint16)

    # camera
    def clear_circular_buffer(self): self.images = []
    def start_sequence_acquisition(self, n, interval, stop):
        self.armed, self.injected, self.armed_at = n, None, self.clock.t
        if self.props["Camera"]["TRIGGER SOURCE"][0] == "INTERNAL":
            self.images = [self._image([], 0) for _ in range(5)]

    def stop_sequence_acquisition(self):
        # Like the Hamamatsu driver: waits for one more image, or 60 s.
        if self.props["Camera"]["TRIGGER SOURCE"][0] == "EXTERNAL" and not self._exposing():
            self.timed_out = True
            self.clock.t += 60
        self.armed = 0

    def _exposing(self):
        return self.clock.t - self.exposed_at < (self.exposure_ms + 22) / 1000

    def is_sequence_running(self): return self.armed > 0
    def get_remaining_image_count(self): return len(self.images)

    def pop_next_tagged_image(self):
        img = self.images.pop(0)
        return SimpleNamespace(pix=img.ravel(), tags={"Height": img.shape[0], "Width": img.shape[1]})

    # stage
    def _x(self):
        left = (self.arrive - self.clock.t) * self.SPEED_UM_S
        if left <= 0:
            return self.goal[0]
        return self.goal[0] - np.sign(self.goal[0] - self.xy[0]) * left

    def get_x_position(self, d): return float(self._x())
    def get_y_position(self, d): return self.goal[1]

    def set_xy_position(self, d, x, y):
        self.xy = (self._x(), self.goal[1])
        self.goal = (x, y)
        self.arrive = self.clock.t + abs(x - self.xy[0]) / self.SPEED_UM_S

    def device_busy(self, d): return self.clock.t < self.arrive

    def stop(self, d):
        self.goal, self.arrive = (self._x(), self.goal[1]), 0.0
