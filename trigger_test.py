"""Finds out why the camera gives no image. The LabSmith line stays low throughout.

Started by:  python mobility.py trigger [config.toml]
"""
from hardware import pin_mask

WAIT_S, HOLD_S = 6.0, 20.0


def _arm(rig):
    rig.disarm()
    rig.arm(1_000_000)


def _flashes(rig, n, led):
    """Send n triggers on the same path as a measurement; returns the images received."""
    for _ in range(n):
        rig.expose(led)
        rig.clock.sleep(0.3)
    rig.clock.sleep(0.5)
    return rig.images_waiting()


def trigger_test(rig, say=print):
    """Returns the conclusion as text."""
    led = rig.cfg["protocol"]["channels"][-1]
    pin = rig.cfg["arduino"]["camera_pin"]
    assert rig.camera_bit == pin_mask(pin)
    try:
        rig.setup()
        source = "TRIGGER SOURCE"
        say("camera settings: " + ", ".join(
            f"{n} = {v[0]}" for n, v in rig.properties(rig.camera).items() if "TRIGGER" in n.upper()))

        rig.core.set_property(rig.camera, source, "INTERNAL")
        _arm(rig)
        rig.clock.sleep(1.5)
        free = rig.images_waiting()
        say(f"1. free-running, no trigger needed: {free} images")
        rig.disarm()
        rig.core.set_property(rig.camera, source, "EXTERNAL")
        if free == 0:
            return "The camera gives no images even without triggers: a camera or driver problem, not the cable."

        say(f"2. watch the {led} LED: it should flash 10 times")
        _arm(rig)
        quick = _flashes(rig, 10, led)
        say(f"   10 triggers: {quick} images")

        if quick == 0:
            rig.disarm()
            say(f"3. pin {pin} is now held high for {HOLD_S:.0f} s. Measure the camera end of the "
                "cable: it should read about 5 V")
            rig.core.set_state(rig.switch, rig.camera_bit)
            rig.clock.sleep(HOLD_S)
            return ("The camera works, but no trigger reached it.\n"
                    f"- LED did not flash: the Arduino outputs are not switching.\n"
                    f"- LED flashed, no 5 V at the camera end: wiring of pin {pin} or its ground.\n"
                    "- LED flashed, 5 V present: wrong camera connector (it must be the external "
                    "trigger INPUT, not a timing output) or a camera trigger setting.")

        _arm(rig)
        rig.clock.sleep(WAIT_S)
        late = _flashes(rig, 5, led)
        say(f"3. 5 triggers after a {WAIT_S:.0f} s pause: {late} images")
        if late == 0:
            return "Triggers work, but the camera driver gives up when none arrives for a few seconds."
        if quick != 10 or late != 5:
            return "Triggers arrive, but the number of images is wrong: noise on the cable or missed triggers."
        return "The camera trigger works."
    finally:
        for step in (rig.lines_low, rig.disarm, rig.lines_off, rig.restore):
            try:
                step()
            except Exception as e:
                say(f"clean-up step failed: {e}")
