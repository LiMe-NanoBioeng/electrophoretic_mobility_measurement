"""Table of saved runs: tick the repeats, analyse them, get the mean mobility."""
import copy
from datetime import datetime
from pathlib import Path

from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg
from matplotlib.figure import Figure
from PyQt6.QtCore import Qt, QThread, pyqtSignal
from PyQt6.QtWidgets import (QDialog, QHBoxLayout, QHeaderView, QLabel, QPushButton, QTableWidget,
                             QTableWidgetItem, QVBoxLayout)

import summary
from analysis import AnalysisError, analyse_run, measured_current

COLUMNS = ["Run", "Sample", "Current (µA)", "Marker (s)", "EOF (m²/Vs)", "µ (m²/Vs)", "Note"]
CURRENT, NOTE = 2, 6


class AnalyseMany(QThread):
    progress = pyqtSignal(str)

    def __init__(self, jobs):
        super().__init__()
        self.jobs, self.errors = jobs, {}  # jobs: [(folder, cfg)]

    def run(self):
        for i, (folder, cfg) in enumerate(self.jobs, 1):
            self.progress.emit(f"Analysing run {i} of {len(self.jobs)}...")
            try:
                analyse_run(folder, cfg)
            except Exception as e:
                self.errors[folder] = str(e) or repr(e)


class RunsWindow(QDialog):
    def __init__(self, cfg, data, parent=None):
        super().__init__(parent)
        self.cfg, self.data = cfg, Path(data)
        self.worker, self.errors, self.summary = None, {}, None
        self.setWindowTitle("Runs and mean mobility")
        self.table = QTableWidget(0, len(COLUMNS))
        self.table.setHorizontalHeaderLabels(COLUMNS)
        self.table.verticalHeader().hide()
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.analyse = QPushButton("Analyse ticked runs again")
        self.analyse.setToolTip("Uses the region drawn in the main window and the currents in this table")
        self.analyse.clicked.connect(self.analyse_ticked)
        self.save = QPushButton("Save mean and stacked traces")
        self.save.clicked.connect(self.save_summary)
        self.text = QLabel()
        self.text.setWordWrap(True)
        self.text.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.figure = Figure(layout="constrained")
        self.canvas = FigureCanvasQTAgg(self.figure)
        self.canvas.setMinimumHeight(300)

        layout = QVBoxLayout(self)
        layout.addWidget(QLabel("Tick the repeats to average. Currents measured by the meter are fixed; "
                                "double-click a typed one to correct it, then analyse again."))
        layout.addWidget(self.table, 1)
        buttons = QHBoxLayout()
        for b in (self.analyse, self.save):
            buttons.addWidget(b)
        buttons.addStretch()
        layout.addLayout(buttons)
        layout.addWidget(self.text)
        layout.addWidget(self.canvas, 1)
        self.resize(1000, 800)

        self.runs = summary.list_runs(self.data)
        name = cfg["sample"]["name"]
        self.fill({r["folder"] for r in self.runs
                   if r["result"] and r["info"]["config"]["sample"]["name"] == name})
        self.table.itemChanged.connect(self.changed)
        self.update_summary()

    # ---- table --------------------------------------------------------------
    def fill(self, ticked):
        self.table.blockSignals(True)
        self.table.setRowCount(len(self.runs))
        for row, run in enumerate(self.runs):
            r, saved = run["result"], run["info"]["config"]
            measured = measured_current(run["folder"])
            current = (r["mean_current_A"] if r else measured[0] if measured
                       else saved["field"]["mean_current_A"])
            note = self.errors.get(run["folder"]) or (
                "not analysed" if r is None else "; ".join(r["warnings"] + r.get("notes", [])))
            cells = [run["folder"].name, saved["sample"]["name"], f"{current * 1e6:.4g}",
                     f"{r['marker_time_s']:.2f}" if r else "",
                     f"{r['eof_mobility_m2_per_Vs']:.2e}" if r else "",
                     ", ".join(f"{s['channel']} {s['mu_ep']:+.2e}" for s in r["species"]) if r else "",
                     note]
            for column, value in enumerate(cells):
                item = QTableWidgetItem(value)
                flags = Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable
                if column == 0:
                    flags |= Qt.ItemFlag.ItemIsUserCheckable
                    item.setCheckState(Qt.CheckState.Checked if run["folder"] in ticked
                                       else Qt.CheckState.Unchecked)
                elif column == CURRENT and not measured:
                    flags |= Qt.ItemFlag.ItemIsEditable
                item.setFlags(flags)
                self.table.setItem(row, column, item)
        self.table.blockSignals(False)

    def ticked(self):
        return [(row, run) for row, run in enumerate(self.runs)
                if self.table.item(row, 0).checkState() == Qt.CheckState.Checked]

    def changed(self, item):
        if item.column() == 0:
            self.update_summary()
        elif item.column() == CURRENT:
            self.table.blockSignals(True)
            self.table.item(item.row(), NOTE).setText("current changed: analyse again")
            self.table.blockSignals(False)

    # ---- actions ------------------------------------------------------------
    def analyse_ticked(self):
        jobs = []
        for row, run in self.ticked():
            cfg = copy.deepcopy(self.cfg)
            if cfg["analysis"]["roi"][2] == 0:
                cfg["analysis"]["roi"] = run["info"]["config"]["analysis"]["roi"]
            try:
                current = float(self.table.item(row, CURRENT).text()) * 1e-6
            except ValueError:
                self.text.setText(f"The current of {run['folder'].name} is not a number")
                return
            cfg["field"]["mean_current_A"] = current
            jobs.append((run["folder"], cfg))
        self.worker = AnalyseMany(jobs)
        self.worker.progress.connect(self.text.setText)
        self.worker.finished.connect(self.analysed)
        for w in (self.table, self.analyse, self.save):
            w.setEnabled(False)
        self.worker.start()

    def analysed(self):
        done = {folder for folder, _ in self.worker.jobs}
        self.errors = {f: e for f, e in self.errors.items() if f not in done} | self.worker.errors
        self.worker = None
        self.runs = summary.list_runs(self.data)
        self.fill(done)
        self.table.setEnabled(True)
        self.update_summary()

    def update_summary(self):
        folders = [run["folder"] for _, run in self.ticked()]
        self.summary = None
        try:
            self.summary = summary.summarise(folders)
            self.text.setText(summary.text(self.summary))
            summary.draw(self.figure, *summary.stack(self.summary))
        except (AnalysisError, OSError) as e:
            self.figure.clear()
            self.text.setText(f"No mean: {e}" if folders else "No run ticked")
        self.canvas.draw_idle()
        self.analyse.setEnabled(bool(folders))
        self.save.setEnabled(self.summary is not None)

    def save_summary(self):
        out = self.data / "summaries" / f"{datetime.now():%Y%m%d_%H%M%S}"
        try:
            summary.save(self.summary, out)
            self.text.setText(f"{summary.text(self.summary)}\nSaved in data\\summaries\\{out.name}")
        except OSError as e:
            self.text.setText(f"Not saved: {e}")

    def done(self, code):  # every way of closing the window ends here
        if self.worker is None:
            super().done(code)
