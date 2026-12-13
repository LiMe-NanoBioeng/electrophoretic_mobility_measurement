"""Live view of both fluorescence channels, with a button that triggers LabSmith.

Started by:  python mobility.py gui [config.toml] [--simulate]
"""
import re
import sys
import time
import traceback
from datetime import datetime
from pathlib import Path

import numpy as np
from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg
from matplotlib.figure import Figure
from PyQt6.QtCore import QPoint, QRect, Qt, QThread, pyqtSignal
from PyQt6.QtGui import QColor, QImage, QPainter, QPen
from PyQt6.QtWidgets import (QApplication, QCheckBox, QDoubleSpinBox, QFormLayout, QGroupBox,
                             QHBoxLayout, QLabel, QLineEdit, QMainWindow, QMessageBox,
                             QPushButton, QSizePolicy, QVBoxLayout, QWidget)

from ammeter import open_ammeter
from analysis import analyse_run
from experiment import Operator, Run, match_led_times
from hardware import Rig
from runs_window import RunsWindow

HERE = Path(__file__).parent
COLOURS = {"blue": "tab:blue", "green": "tab:green"}
HV_WARNING = ("High voltage may still be ON.\n"
              "Check the HVS448 and disable it on the front panel if needed.")


def amperes(value):
    for unit, size in (("µA", 1e-6), ("nA", 1e-9)):
        if abs(value) >= size / 10:
            return f"{value / size:.3f} {unit}"
    return f"{value * 1e12:.2f} pA"


class MeasureThread(QThread, Operator):
    """Owns the Micro-Manager connection; nothing else may use it."""
    new_frame = pyqtSignal(object, str, str, object)
    new_status = pyqtSignal(str)
    new_current = pyqtSignal(object, str)
    ended = pyqtSignal(object, str)  # run folder or None, error text

    def __init__(self, cfg, folder, simulate):
        QThread.__init__(self)
        Operator.__init__(self)
        self.cfg, self.folder, self.simulate = cfg, folder, simulate

    def frame(self, image, channel, phase, time_s):
        self.new_frame.emit(image, channel, phase, time_s)

    def status(self, text):
        self.new_status.emit(text)

    def current(self, value_A, error):
        self.new_current.emit(value_A, error)

    def run(self):
        folder, error = None, ""
        try:
            if self.simulate:
                from simulate import FakeCore, FakeMeter, SimClock
                clock = SimClock()
                rig = Rig(FakeCore(clock, self.cfg), self.cfg, clock)
                meter = FakeMeter(rig.core, 0.38)
            else:
                from mobility import connect
                meter = open_ammeter(self.cfg)
                rig = Rig(connect(), self.cfg)
            folder = Run(rig, self.cfg, self.folder, self).execute(meter)
        except Exception as e:
            traceback.print_exc()
            error = str(e) or repr(e)
        self.ended.emit(folder, error)


class AnalyseThread(QThread):
    ended = pyqtSignal(str)

    def __init__(self, folder, cfg):
        super().__init__()
        self.folder, self.cfg = folder, cfg

    def run(self):
        try:
            r = analyse_run(self.folder, self.cfg)
            lines = [self.folder.name, f"E = {r['field_V_per_m']:.0f} V/m",
                     f"I = {amperes(r['mean_current_A'])}, {r['current_source'].split(',')[0]}",
                     f"marker {r['marker_time_s']:.2f} s, EOF {r['eof_mobility_m2_per_Vs']:.2e} m²/Vs"]
            lines += [f"{s['channel']}: {s['arrival_s']:.2f} s, µ = {s['mu_ep']:+.2e} m²/Vs"
                      for s in r["species"]]
            self.ended.emit("\n".join(lines + r["warnings"] + r["notes"]))
        except Exception as e:
            self.ended.emit(f"Not analysed: {e}")


class ImageView(QLabel):
    """Shows one channel with automatic contrast. Drag to draw the detection region."""
    roi_drawn = pyqtSignal(list)

    def __init__(self):
        super().__init__("no image")
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setMinimumSize(320, 240)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setStyleSheet("background: #111; color: #888;")
        self.image, self.roi, self.drag = None, [0, 0, 0, 0], None

    def show_image(self, a):
        low, high = np.percentile(a[::2, ::2], (1, 99.8))
        a8 = (np.clip((a - low) / max(high - low, 1), 0, 1) * 255).astype(np.uint8)
        self.image = QImage(a8.tobytes(), a8.shape[1], a8.shape[0], a8.shape[1],
                            QImage.Format.Format_Grayscale8).copy()
        self.update()

    def _target(self):
        size = self.image.size().scaled(self.size(), Qt.AspectRatioMode.KeepAspectRatio)
        return QRect(QPoint((self.width() - size.width()) // 2, (self.height() - size.height()) // 2), size)

    def paintEvent(self, event):
        if self.image is None:
            return super().paintEvent(event)
        r, p = self._target(), QPainter(self)
        p.fillRect(self.rect(), QColor("#111"))
        p.drawImage(r, self.image)
        p.setPen(QPen(QColor("yellow"), 2))
        if self.drag:
            p.drawRect(QRect(*self.drag).normalized())
        elif self.roi[2] > 0:
            k = r.width() / self.image.width()
            x, y, w, h = (round(v * k) for v in self.roi)
            p.drawRect(r.x() + x, r.y() + y, w, h)

    def mousePressEvent(self, e):
        if self.image is not None:
            self.drag = [e.position().toPoint()] * 2

    def mouseMoveEvent(self, e):
        if self.drag:
            self.drag = [self.drag[0], e.position().toPoint()]
            self.update()

    def mouseReleaseEvent(self, e):
        if not self.drag:
            return
        r, box, self.drag = self._target(), QRect(*self.drag).normalized(), None
        box, k = box.intersected(r), self.image.width() / r.width()
        roi = [int((box.x() - r.x()) * k), int((box.y() - r.y()) * k),
               int(box.width() * k), int(box.height() * k)]
        if roi[2] >= 3 and roi[3] >= 3:
            self.roi_drawn.emit(roi)
        self.update()


class Window(QMainWindow):
    def __init__(self, cfg, simulate=False):
        super().__init__()
        self.cfg, self.simulate = cfg, simulate
        self.worker = self.analyser = self.folder = None
        self.recording = False
        self.channels = cfg["protocol"]["channels"]
        self.signal, self.trace = {}, {}
        self.setWindowTitle("Electrophoretic mobility" + (" - SIMULATION" if simulate else ""))

        images = QHBoxLayout()
        self.views, self.info, self.led = {}, {}, {}
        for ch in self.channels:
            self.views[ch], self.info[ch] = ImageView(), QLabel("-")
            self.views[ch].roi_drawn.connect(self.set_roi)
            box = QGroupBox(f"{ch} LED")
            col = QVBoxLayout(box)
            col.addWidget(self.views[ch], 1)
            col.addWidget(self.info[ch])
            images.addWidget(box)
        figure = Figure(figsize=(6, 2.2), layout="constrained")
        self.axes, self.canvas = figure.add_subplot(), FigureCanvasQTAgg(figure)
        self.canvas.setMinimumHeight(190)

        def spin(value, low, high, decimals, suffix, changed):
            s = QDoubleSpinBox()
            s.setDecimals(decimals)
            s.setRange(low, high)
            s.setSuffix(suffix)
            s.setValue(value)
            s.valueChanged.connect(changed)
            return s

        form = QFormLayout()
        self.name = QLineEdit(cfg["sample"]["name"])
        self.name.textChanged.connect(lambda v: cfg["sample"].update(name=v))
        form.addRow("Sample", self.name)
        longest = cfg["camera"]["exposure_ms"] - cfg["camera"]["led_delay_ms"]
        for ch in self.channels:
            self.led[ch] = spin(cfg["led_ms"][ch], 2, longest, 1, " ms",
                                lambda v, ch=ch: cfg["led_ms"].update({ch: v}))
            form.addRow(f"{ch} LED time", self.led[ch])
        self.match = QPushButton("Match brightness")
        self.match.setToolTip("Shortens the LED time of the brighter channel")
        self.match.clicked.connect(self.match_brightness)
        form.addRow(self.match)
        self.distance = spin(cfg["stage"]["detection_distance_mm"], 0.1, cfg["stage"]["max_travel_mm"],
                             2, " mm", lambda v: cfg["stage"].update(detection_distance_mm=v))
        form.addRow("Detection distance", self.distance)
        self.current = spin(cfg["field"]["mean_current_A"] * 1e6, 0, 1000, 3, " µA",
                            lambda v: cfg["field"].update(mean_current_A=v * 1e-6))
        self.current.setToolTip("Used only if the meter gave no usable current")
        form.addRow("Typed current", self.current)
        self.meter = QLabel()
        self.meter.setWordWrap(True)
        form.addRow("Meter", self.meter)
        self.on_current(None, "")

        self.live = QPushButton("Start live view")
        self.live.clicked.connect(self.start)
        self.armed = QCheckBox("LabSmith is waiting for the trigger,\nenclosure closed")
        self.armed.toggled.connect(self.refresh)
        self.inject = QPushButton("INJECT\ntrigger LabSmith")
        self.inject.setMinimumHeight(70)
        self.inject.setStyleSheet("QPushButton:enabled {background: #c62828; color: white; font-weight: bold;}")
        self.inject.clicked.connect(self.do_inject)
        self.stop = QPushButton("Stop")
        self.stop.setMinimumHeight(40)
        self.stop.clicked.connect(self.do_stop)
        self.again = QPushButton("Analyse last run")
        self.again.clicked.connect(self.analyse)
        self.repeat = QCheckBox("Return to live view after each run")
        self.repeat.setToolTip("For repeats. Stop during the live view ends the series")
        self.runs = QPushButton("Runs and mean mobility...")
        self.runs.clicked.connect(lambda: RunsWindow(self.cfg, HERE / "data", self).exec())
        self.status, self.result = QLabel("Ready"), QLabel("")
        for label in (self.status, self.result):
            label.setWordWrap(True)
        self.result.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)

        side = QVBoxLayout()
        side.addLayout(form)
        for w in (self.live, self.repeat, self.armed, self.inject, self.stop, self.status, self.again,
                  self.runs, self.result):
            side.addWidget(w)
        side.addStretch()
        panel = QWidget()
        panel.setLayout(side)
        panel.setFixedWidth(290)
        left = QVBoxLayout()
        left.addLayout(images, 1)
        left.addWidget(self.canvas)
        central = QWidget()
        row = QHBoxLayout(central)
        row.addLayout(left, 1)
        row.addWidget(panel)
        self.setCentralWidget(central)
        self.resize(1200, 720)
        self.set_roi(cfg["analysis"]["roi"])
        self.refresh()

    # ---- actions ------------------------------------------------------------
    def start(self):
        name = re.sub(r"[^\w.-]+", "_", self.cfg["sample"]["name"]) or "run"
        folder = HERE / "data" / f"{datetime.now():%Y%m%d_%H%M%S}_{name}"
        self.signal.clear()
        self.worker = MeasureThread(self.cfg, folder, self.simulate)
        self.worker.new_frame.connect(self.on_frame)
        self.worker.new_status.connect(self.status.setText)
        self.worker.new_current.connect(self.on_current)
        self.worker.ended.connect(self.on_end)
        self.status.setText("Connecting...")
        self.worker.start()
        self.refresh()

    def do_inject(self):
        self.recording = True
        self.reset_trace()  # the previous run stays visible until now
        self.worker.inject.set()
        self.refresh()

    def do_stop(self):
        self.worker.stop.set()
        self.status.setText("Stopping...")

    def match_brightness(self):
        try:
            for ch, ms in match_led_times(self.cfg["led_ms"], dict(self.signal)).items():
                self.led[ch].setValue(ms)
        except ValueError as e:
            self.status.setText(f"Cannot match: {e}")

    def analyse(self):
        self.result.setText("Analysing...")
        self.analyser = AnalyseThread(self.folder, self.cfg)
        self.analyser.ended.connect(self.result.setText)
        self.analyser.finished.connect(self.refresh)
        self.analyser.start()
        self.refresh()

    def next_repeat(self):
        if self.repeat.isChecked() and self.worker is None and self.isVisible():
            self.start()

    def set_roi(self, roi):
        self.cfg["analysis"]["roi"] = list(roi)
        for v in self.views.values():
            v.roi = list(roi)
            v.update()
        self.reset_trace()

    def refresh(self):
        running = self.worker is not None
        analysing = self.analyser is not None and self.analyser.isRunning()
        waiting = running and not self.recording
        self.live.setEnabled(not running and not analysing)
        self.armed.setEnabled(waiting)
        self.inject.setEnabled(waiting and self.armed.isChecked() and bool(self.signal))
        self.stop.setEnabled(running)
        self.again.setEnabled(not running and not analysing and self.folder is not None)
        self.runs.setEnabled(not running and not analysing)
        self.match.setEnabled(waiting and len(self.signal) == len(self.channels))
        for w in (*self.led.values(), self.distance, self.name):
            w.setEnabled(not self.recording)

    # ---- from the measuring thread ------------------------------------------
    def on_frame(self, image, channel, phase, time_s):
        first = len(self.signal) < len(self.channels)
        self.views[channel].show_image(image)
        sample = image[::2, ::2]
        self.signal[channel] = float(np.percentile(sample, 99.5) - np.percentile(sample, 5))
        self.info[channel].setText(f"band brightness {self.signal[channel]:.0f}    brightest pixel {image.max()}")
        x, y, w, h = self.cfg["analysis"]["roi"]
        if phase == "detect" and w > 0:
            t, s = self.trace.setdefault(channel, ([], []))
            t.append(time_s)
            s.append(float(image[y:y + h, x:x + w].mean()))
            self.draw_trace()
        if first:
            self.refresh()

    def on_current(self, value_A, error):
        self.meter.setText(amperes(value_A) if value_A is not None else
                           f"NO READING: {error}" if error else "-")
        self.meter.setStyleSheet("color: #c62828; font-weight: bold;" if error else "")

    def on_end(self, folder, error):
        self.worker.wait()
        self.on_current(None, "")
        injected, self.worker, self.recording = self.worker.inject.is_set(), None, False
        self.armed.setChecked(False)
        self.status.setText(f"Error: {error}" if error else
                            f"Saved in data\\{folder.name}" if folder else "Stopped; nothing saved")
        if folder:
            self.folder = folder
            self.analyse()
            # After the analysis, which would disturb the LED timing.
            self.analyser.finished.connect(self.next_repeat)
        self.refresh()
        if error:
            QMessageBox.critical(self, "Measurement stopped", error + (f"\n\n{HV_WARNING}" if injected else ""))

    # ---- trace --------------------------------------------------------------
    def reset_trace(self):
        self.trace = {}
        self.draw_trace()

    def draw_trace(self):
        self.axes.clear()
        for ch, (t, s) in self.trace.items():
            self.axes.plot(t, s, color=COLOURS.get(ch), lw=1.2, label=f"{ch} LED")
        if self.trace:
            self.axes.legend(loc="upper right", frameon=False)
        elif self.cfg["analysis"]["roi"][2] == 0:
            self.axes.text(0.5, 0.5, "Drag a rectangle on an image to choose the detection region",
                           ha="center", va="center", transform=self.axes.transAxes, color="0.4")
        self.axes.set_xlabel("Time after injection (s)")
        self.axes.set_ylabel("Mean intensity")
        self.canvas.draw_idle()

    def closeEvent(self, event):
        if self.worker is not None:
            self.worker.stop.set()
            if not self.worker.wait(15000):
                self.status.setText("Still stopping; try closing again")
                event.ignore()
                return
        if self.analyser is not None:
            self.analyser.wait()
        event.accept()


def main(cfg, simulate=False):
    app = QApplication(sys.argv[:1])
    window = Window(cfg, simulate)
    window.show()
    return app.exec()
