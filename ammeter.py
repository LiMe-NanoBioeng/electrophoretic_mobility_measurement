"""Keithley 6487 picoammeter over RS-232, and the thread that records it during a run.

The meter has its own serial port, so reading it never disturbs the Micro-Manager core.
Its built-in voltage source is never touched.
"""
import re
import threading
import time

from hardware import HardwareError

READING = re.compile(r"([+-]\d\.\d+E[+-]\d+)A")
OVERFLOW_A = 1.0  # the meter sends 9.9E+37 when the range is exceeded


class Keithley6487:
    def __init__(self, port, baud=9600):
        self.port, self.baud = port, baud
        self.serial, self.identity, self.failures = None, None, 0

    @property
    def connected(self):
        return self.serial is not None

    def _send(self, command):
        self.serial.write((command + "\r").encode("ascii"))

    def _ask(self, command, timeout_s=1.0):
        self.serial.timeout = timeout_s
        self.serial.reset_input_buffer()  # a late reply to an earlier question
        self._send(command)
        reply = self.serial.read_until(b"\r")
        if not reply.endswith(b"\r"):
            raise HardwareError(f"the 6487 on {self.port} does not answer; check that it is on, "
                                "set to RS-232, and that the cable is firmly connected")
        return reply.decode("ascii", "replace").strip()

    def connect(self):
        try:
            import serial
        except ImportError:
            raise HardwareError("pyserial is not installed in this Python environment")
        try:
            self.serial = serial.Serial(self.port, self.baud, timeout=1, write_timeout=1)
        except serial.SerialException as e:
            raise HardwareError(f"cannot open {self.port}: {e}")
        try:
            for attempt in range(3):
                # While it measures continuously the 6487 answers nothing, not even *IDN?.
                # Device clear (^X) always ends that, also after a crash of this program.
                self.serial.write(b"\x18")
                time.sleep(0.3)
                try:
                    self.identity = self._ask("*IDN?")
                    break
                except HardwareError:
                    if attempt == 2:
                        raise
            if "MODEL 6487" not in self.identity:
                raise HardwareError(f"{self.port} is not a 6487; it answered '{self.identity}'")
            # One reading per question; with zero check on, the meter would not see the current.
            for command in ("*CLS", ":ABOR", ":ARM:COUN 1", ":TRIG:COUN 1", ":SYST:ZCH OFF"):
                self._send(command)
            error = self._ask(":SYST:ERR?")
            if not error.startswith("0,"):
                raise HardwareError(f"the 6487 refused its settings: {error}")
            self.failures = 0
        except Exception:
            self._drop()
            raise

    def read(self):
        """One reading in amperes (about 0.4 s)."""
        try:
            reply = self._ask(":READ?", timeout_s=2.5)  # changing range takes longer
            match = READING.match(reply)
            if not match:
                raise HardwareError(f"unreadable answer from the 6487: '{reply}'")
        except Exception:
            self.failures += 1
            if self.failures >= 2:  # connect again, which also repeats the settings
                self._drop()
            raise
        self.failures = 0
        value = float(match[1])
        if abs(value) > OVERFLOW_A:
            raise HardwareError("the current is too high for the 6487 range")
        return value

    def _drop(self):
        port, self.serial = self.serial, None
        if port:
            try:
                port.close()
            except Exception:
                pass

    def close(self):
        """Give the meter back to its front panel, measuring continuously."""
        if self.serial:
            try:
                for command in (":ABOR", ":ARM:COUN INF", ":INIT", ":SYST:LOC"):
                    self._send(command)
                self.serial.flush()
            except Exception:
                pass
        self._drop()


def open_ammeter(cfg):
    a = cfg["ammeter"]
    if a["kind"] == "none":
        return None
    if a["kind"] == "keithley6487":
        return Keithley6487(a["port"], a["baud"])
    raise HardwareError(f"unknown ammeter kind '{a['kind']}'; use \"keithley6487\" or \"none\"")


class CurrentLog:
    """Reads the meter in its own thread. A dropout is recorded and the meter is tried again.

    show(value in A or None, error text) is called after every attempt, from this thread.
    """

    def __init__(self, meter, clock, period_s, show=lambda value, error: None, retry_s=1.0):
        self.meter, self.clock, self.period = meter, clock, period_s
        self.show, self.retry = show, retry_s
        self.rows, self.errors = [], []  # (time, A), (time, text)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, daemon=True)

    def _loop(self):
        while not self._stop.is_set():
            began = time.perf_counter()
            start, wait = self.clock.now(), self.period
            try:
                if not self.meter.connected:
                    self.meter.connect()
                    start = self.clock.now()
                value = self.meter.read()
                self.rows.append(((start + self.clock.now()) / 2, value))
                self.show(value, "")
            except Exception as e:  # the images are still worth keeping
                self.errors.append((start, str(e) or repr(e)))
                self.show(None, self.errors[-1][1])
                wait = max(self.period, self.retry)
            self._stop.wait(max(wait - (time.perf_counter() - began), 0))
        self.meter.close()

    def start(self):
        self._thread.start()

    def stop(self):
        self._stop.set()
        self._thread.join(timeout=10)


def check(cfg, readings=10):
    """Command line test: identify the meter and print some readings."""
    meter = open_ammeter(cfg)
    if meter is None:
        raise HardwareError('no meter: [ammeter] kind is "none" in the config')
    try:
        meter.connect()
        print(meter.identity)
        for _ in range(readings):
            print(f"{meter.read():+.4e} A")
    finally:
        meter.close()
