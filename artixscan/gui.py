"""PySide6 scanning application for the ArtixScan 120tf."""

from __future__ import annotations

import math
import os
import sys
import threading
import time
import traceback

import numpy as np
from PySide6.QtCore import QObject, QPointF, QRectF, QSettings, QSize, Qt, \
    QThread, QUrl, Signal
from PySide6.QtGui import QBrush, QColor, QDesktopServices, QIcon, QImage, \
    QPainter, QPen, QPixmap
from PySide6.QtWidgets import (
    QApplication, QButtonGroup, QCheckBox, QComboBox, QFileDialog,
    QFormLayout, QGraphicsPixmapItem, QGraphicsRectItem, QGraphicsScene,
    QGraphicsView, QGridLayout, QGroupBox, QHBoxLayout, QLabel, QLineEdit,
    QListView, QListWidget, QListWidgetItem, QMainWindow, QMessageBox,
    QPlainTextEdit, QProgressBar, QPushButton, QScrollArea, QSpinBox,
    QSplitter, QTabWidget, QToolButton, QVBoxLayout, QWidget,
)

from . import imaging
from .scanner import MM_PER_INCH, ScanCancelled, ScanSettings

PREVIEW_DPI = 400       # the strip holder area is one 30 x 38 mm frame
LIVE_MAX_PX = 900       # live view is downsampled to about this width
LIVE_INTERVAL_S = 0.25  # at most this often

# All outputs are the negative as scanned -- no inversion or levels; only the
# lossless rotate/mirror is applied.  The positive exists only as a preview.
# name -> (extension, bits)
RAW_FORMAT = "Raw TIFF 16-bit (linear)"
FORMATS = {
    RAW_FORMAT: (".tif", 16),
    "PNG 8-bit (gamma 2.2)": (".png", 8),
    "JPEG 8-bit (gamma 2.2)": (".jpg", 8),
}

MODE_SINGLE, MODE_BATCH = 0, 1


# ---------------------------------------------------------------------------
# Geometry / text helpers
# ---------------------------------------------------------------------------

def display_to_raw(x: float, y: float, raw_w: float, raw_h: float,
                   rotate: int, mirror: bool) -> tuple[float, float]:
    """Inverse of imaging.orient for a point in continuous pixel coords."""
    k = rotate % 4
    # dimensions after mirror (unchanged) and after each rotation step
    dims = [(raw_w, raw_h)]
    for _ in range(k):
        w, h = dims[-1]
        dims.append((h, w))
    # undo rotations (each np.rot90 CCW: x' = y, y' = W - x)
    for i in range(k, 0, -1):
        w_prev, _ = dims[i - 1]
        x, y = w_prev - y, x
    if mirror:
        x = raw_w - x
    return x, y


def parse_frames(text: str, n: int) -> list[int] | None:
    """'1-3', '4-6', '1,3,5', '2-4, 6' -> 0-based frame list.
    Returns None if the text is invalid or names a frame outside 1..n."""
    frames: set[int] = set()
    for part in text.replace(" ", "").split(","):
        if not part:
            continue
        a, sep, b = part.partition("-")
        if not a.isdigit() or (sep and not b.isdigit()):
            return None
        lo, hi = int(a), int(b) if sep else int(a)
        if lo > hi:
            lo, hi = hi, lo
        if lo < 1 or hi > n:
            return None
        frames.update(range(lo - 1, hi))
    return sorted(frames)


def format_frames(frames: list[int]) -> str:
    """0-based list -> compact 1-based text, e.g. [0,1,2,4] -> '1-3, 5'."""
    out, i = [], 0
    while i < len(frames):
        j = i
        while j + 1 < len(frames) and frames[j + 1] == frames[j] + 1:
            j += 1
        a, b = frames[i] + 1, frames[j] + 1
        out.append(f"{a}-{b}" if b > a else f"{a}")
        i = j + 1
    return ", ".join(out)


def to_qimage(arr8: np.ndarray) -> QImage:
    arr8 = np.ascontiguousarray(arr8)
    h, w = arr8.shape[:2]
    if arr8.ndim == 2:
        img = QImage(arr8.data, w, h, w, QImage.Format_Grayscale8)
    else:
        img = QImage(arr8.data, w, h, 3 * w, QImage.Format_RGB888)
    return img.copy()


# ---------------------------------------------------------------------------
# Preview widget with rubber-band selection
# ---------------------------------------------------------------------------

class PreviewView(QGraphicsView):
    selectionChanged = Signal(object)  # QRectF in scene (display px) or None

    def __init__(self):
        super().__init__()
        self.setScene(QGraphicsScene(self))
        self.setRenderHint(QPainter.SmoothPixmapTransform)
        self.setBackgroundBrush(QBrush(QColor(40, 40, 40)))
        self.pix = QGraphicsPixmapItem()
        self.scene().addItem(self.pix)
        self.sel = QGraphicsRectItem()
        pen = QPen(QColor(255, 200, 0), 0)
        pen.setCosmetic(True)
        pen.setWidth(2)
        self.sel.setPen(pen)
        self.sel.setBrush(QBrush(QColor(255, 200, 0, 40)))
        self.sel.setZValue(1)
        self.sel.hide()
        self.scene().addItem(self.sel)
        self._start: QPointF | None = None
        self.selectable = True
        self.hint = self.scene().addText("")
        self.hint.setDefaultTextColor(QColor(200, 200, 200))
        self.set_hint("Load the film holder, then click 'Preview'.\n"
                      "Drag on the preview to select an area.")

    def set_hint(self, text: str):
        self.hint.setPlainText(text)

    def set_image(self, qimg: QImage | None, fit_rect: QRectF | None = None):
        """Show an image.  fit_rect: scene rect to fit (for a live image that
        is still growing, the final size, so the view doesn't jump)."""
        if qimg is None:
            self.pix.setPixmap(QPixmap())
            self.hint.show()
            self.scene().setSceneRect(self.hint.boundingRect())
            return
        self.hint.hide()
        self.pix.setPixmap(QPixmap.fromImage(qimg))
        rect = fit_rect or QRectF(qimg.rect())
        self.scene().setSceneRect(rect)
        self.fitInView(rect, Qt.KeepAspectRatio)

    def set_selection(self, rect: QRectF | None):
        if rect is None or rect.isEmpty():
            self.sel.hide()
        else:
            self.sel.setRect(rect)
            self.sel.show()

    def resizeEvent(self, e):
        super().resizeEvent(e)
        if not self.pix.pixmap().isNull():
            self.fitInView(self.scene().sceneRect(), Qt.KeepAspectRatio)

    def _clamp(self, p: QPointF) -> QPointF:
        r = self.pix.boundingRect()
        return QPointF(min(max(p.x(), 0), r.width()),
                       min(max(p.y(), 0), r.height()))

    def mousePressEvent(self, e):
        if not self.selectable or self.pix.pixmap().isNull():
            return
        if e.button() == Qt.LeftButton:
            self._start = self._clamp(self.mapToScene(e.position().toPoint()))
            self.set_selection(None)
        elif e.button() == Qt.RightButton:
            self.set_selection(None)
            self.selectionChanged.emit(None)

    def mouseMoveEvent(self, e):
        if self._start is not None:
            p = self._clamp(self.mapToScene(e.position().toPoint()))
            self.set_selection(QRectF(self._start, p).normalized())

    def mouseReleaseEvent(self, e):
        if self._start is not None:
            self._start = None
            r = self.sel.rect() if self.sel.isVisible() else None
            if r is not None and (r.width() < 4 or r.height() < 4):
                r = None
                self.set_selection(None)
            self.selectionChanged.emit(r)


# ---------------------------------------------------------------------------
# Background worker
# ---------------------------------------------------------------------------

class Worker(QObject):
    progress = Signal(float, str)
    info = Signal(str)          # "saved:<path>" or "log:<text>", as it happens
    data = Signal(object)       # ("live"|"preview"|"frame_done", frame, ...)
    done = Signal(object)
    failed = Signal(str)

    def __init__(self, fn):
        super().__init__()
        self.fn = fn

    def run(self):
        try:
            self.done.emit(self.fn(lambda f, m: self.progress.emit(f, m),
                                   self.info.emit, self.data.emit))
        except ScanCancelled:
            self.failed.emit("Cancelled")
        except Exception as e:  # noqa: BLE001
            traceback.print_exc()
            self.failed.emit(f"{type(e).__name__}: {e}")


def live_rows_callback(frame: int, emit):
    """Make an on_rows callback that sends a downsampled copy of the image so
    far, at most every LIVE_INTERVAL_S (and always the last chunk)."""
    last = [0.0]

    def on_rows(out: np.ndarray, done: int):
        now = time.monotonic()
        if done < out.shape[0] and now - last[0] < LIVE_INTERVAL_S:
            return
        last[0] = now
        step = max(1, math.ceil(out.shape[1] / LIVE_MAX_PX))
        partial = out[:done:step, ::step].copy()
        full = (math.ceil(out.shape[0] / step), math.ceil(out.shape[1] / step))
        emit(("live", frame, partial, full))
    return on_rows


# ---------------------------------------------------------------------------
# Main window
# ---------------------------------------------------------------------------

class MainWindow(QMainWindow):
    def __init__(self, device: str | None, simulate: bool):
        super().__init__()
        self.setWindowTitle("ArtixScan")
        self.resize(1250, 880)
        self.settings = QSettings("artixscan", "artixscan")
        self.device_path = device
        self.simulate = simulate
        self.scanner = None
        # per-frame preview cache: frame -> (raw image, dpi)
        self.previews: dict[int, tuple[np.ndarray, int]] = {}
        # per-frame crop, in display px of that frame's preview
        self.selections: dict[int, QRectF] = {}
        self.shown_frame = 0
        self.live_frame: int | None = None
        self.cancel_event = threading.Event()
        self.thread: QThread | None = None
        self.rotate_q = 0

        left = self._build_preview_pane()
        controls = self._build_controls()
        scroll = QScrollArea()
        scroll.setWidget(controls)
        scroll.setWidgetResizable(True)
        scroll.setMinimumWidth(360)
        split = QSplitter()
        split.addWidget(left)
        split.addWidget(scroll)
        split.setStretchFactor(0, 1)
        self.setCentralWidget(split)
        self._restore()
        self._connect()

    # -- UI construction -----------------------------------------------------
    def _build_preview_pane(self) -> QWidget:
        left = QWidget()
        lv = QVBoxLayout(left)
        lv.setContentsMargins(0, 0, 0, 0)
        bar = QHBoxLayout()
        bar.addWidget(QLabel("Preview:"))
        self.btn_show_pos = QToolButton(text="Positive")
        self.btn_show_raw = QToolButton(text="Raw negative")
        self.show_group = QButtonGroup(self)
        for b in (self.btn_show_pos, self.btn_show_raw):
            b.setCheckable(True)
            self.show_group.addButton(b)
            bar.addWidget(b)
        self.btn_show_pos.setChecked(True)
        self.show_group.buttonToggled.connect(lambda *_: self._display_changed())
        bar.addStretch()
        self.lbl_view = QLabel("")
        self.lbl_view.setStyleSheet("font-weight: bold;")
        bar.addWidget(self.lbl_view)
        lv.addLayout(bar)

        self.view = PreviewView()
        self.view.selectionChanged.connect(self._on_selection)
        lv.addWidget(self.view, 1)

        self.thumbs = QListWidget()
        self.thumbs.setViewMode(QListView.IconMode)
        self.thumbs.setFlow(QListView.LeftToRight)
        self.thumbs.setWrapping(False)
        self.thumbs.setMovement(QListView.Static)
        self.thumbs.setIconSize(QSize(96, 96))
        self.thumbs.setFixedHeight(140)
        self.thumbs.setSpacing(4)
        self.thumbs.itemClicked.connect(
            lambda it: self._select_frame(it.data(Qt.UserRole)))
        self.thumbs.hide()
        lv.addWidget(self.thumbs)
        return left

    def _build_controls(self) -> QWidget:
        w = QWidget()
        v = QVBoxLayout(w)

        # Scanner ---------------------------------------------------------
        g = QGroupBox("Scanner")
        f = QVBoxLayout(g)
        self.lbl_scanner = QLabel("Not connected")
        self.lbl_scanner.setWordWrap(True)
        self.btn_connect = QPushButton("Connect")
        self.btn_connect.setToolTip("Connect to the scanner (click again to "
                                    "reconnect)")
        self.btn_connect.clicked.connect(self._connect)
        self.lbl_holder = QLabel("")
        self.lbl_holder.setWordWrap(True)
        self.btn_holder = QPushButton("Check film holder")
        self.btn_holder.setToolTip("Read-only: asks the scanner which holder "
                                   "is loaded. Never moves the film.")
        self.btn_holder.clicked.connect(self._check_holder)
        self.btn_eject = QPushButton("Eject film holder")
        self.btn_eject.clicked.connect(self._do_eject)
        for x in (self.lbl_scanner, self.btn_connect, self.lbl_holder,
                  self.btn_holder, self.btn_eject):
            f.addWidget(x)
        v.addWidget(g)

        # Film / preview look ---------------------------------------------
        g = QGroupBox("Film (type and levels affect the Positive preview only)")
        f = QFormLayout(g)
        self.cb_film = QComboBox()
        self.cb_film.addItems(imaging.FILM_TYPES)
        self.cb_film.currentIndexChanged.connect(self._display_changed)
        f.addRow("Type", self.cb_film)
        row = QHBoxLayout()
        self.btn_rot_l = QToolButton(text="⟲ 90°")
        self.btn_rot_r = QToolButton(text="⟳ 90°")
        self.chk_mirror = QCheckBox("Mirror")
        self.btn_rot_l.clicked.connect(lambda: self._rotate(1))
        self.btn_rot_r.clicked.connect(lambda: self._rotate(-1))
        self.chk_mirror.toggled.connect(self._orientation_changed)
        row.addWidget(self.btn_rot_l)
        row.addWidget(self.btn_rot_r)
        row.addWidget(self.chk_mirror)
        row.addStretch()
        f.addRow("Orientation", row)
        self.chk_auto = QCheckBox("Auto levels")
        self.chk_auto.setChecked(True)
        self.chk_auto.toggled.connect(self._display_changed)
        f.addRow("", self.chk_auto)
        v.addWidget(g)

        # Scan / output settings ---------------------------------------------
        g = QGroupBox("Scan")
        f = QFormLayout(g)
        self.cb_res = QComboBox()
        f.addRow("Resolution (dpi)", self.cb_res)
        self.cb_format = QComboBox()
        self.cb_format.addItems(list(FORMATS))
        f.addRow("Format", self.cb_format)
        self.lbl_size = QLabel("–")
        self.lbl_size.setWordWrap(True)
        f.addRow("Output size", self.lbl_size)
        note = QLabel("Files are saved as negatives.")
        note.setStyleSheet("color: gray;")
        f.addRow("", note)
        self.cb_res.currentIndexChanged.connect(self._update_size)
        self.cb_format.currentIndexChanged.connect(self._update_size)
        v.addWidget(g)

        g = QGroupBox("Output")
        f = QFormLayout(g)
        row = QHBoxLayout()
        self.ed_dir = QLineEdit()
        b = QToolButton(text="…")
        b.clicked.connect(self._choose_dir)
        row.addWidget(self.ed_dir)
        row.addWidget(b)
        f.addRow("Folder", row)
        self.ed_prefix = QLineEdit("scan")
        f.addRow("Name", self.ed_prefix)
        self.sp_num = QSpinBox()
        self.sp_num.setRange(1, 999999)
        f.addRow("Next number", self.sp_num)
        b = QPushButton("Open folder")
        b.clicked.connect(lambda: QDesktopServices.openUrl(
            QUrl.fromLocalFile(self.ed_dir.text())))
        f.addRow("", b)
        v.addWidget(g)

        # Mode tabs: the visible tab is the mode ------------------------------
        self.tabs = QTabWidget()
        self.tabs.addTab(self._build_single_tab(), "Single frame")
        self.tabs.addTab(self._build_batch_tab(), "Batch")
        self.tabs.currentChanged.connect(self._mode_changed)
        v.addWidget(self.tabs)

        self.btn_cancel = QPushButton("Cancel")
        self.btn_cancel.setEnabled(False)
        self.btn_cancel.clicked.connect(self._cancel)
        v.addWidget(self.btn_cancel)

        self.progress = QProgressBar()
        self.progress.setRange(0, 1000)
        self.lbl_status = QLabel("")
        self.lbl_status.setWordWrap(True)
        v.addWidget(self.progress)
        v.addWidget(self.lbl_status)

        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setMaximumBlockCount(500)
        self.log.setMinimumHeight(110)
        v.addWidget(self.log, 1)
        return w

    def _build_single_tab(self) -> QWidget:
        t = QWidget()
        f = QFormLayout(t)
        self.sp_frame = QSpinBox()
        self.sp_frame.setRange(1, 1)
        self.sp_frame.setToolTip("Frame in the film holder. The scanner moves "
                                 "the holder to it.")
        self.sp_frame.valueChanged.connect(
            lambda val: self._select_frame(val - 1))
        f.addRow("Frame", self.sp_frame)
        self.btn_preview = QPushButton("Preview frame")
        self.btn_preview.clicked.connect(
            lambda: self._do_preview([self.sp_frame.value() - 1]))
        self.btn_scan = QPushButton("Scan frame")
        self.btn_scan.setStyleSheet("font-weight: bold; padding: 8px;")
        self.btn_scan.clicked.connect(
            lambda: self._do_scan([self.sp_frame.value() - 1]))
        f.addRow(self.btn_preview)
        f.addRow(self.btn_scan)
        return t

    def _build_batch_tab(self) -> QWidget:
        t = QWidget()
        bv = QVBoxLayout(t)
        row = QHBoxLayout()
        row.addWidget(QLabel("Frames"))
        self.ed_frames = QLineEdit()
        self.ed_frames.setPlaceholderText("e.g. 1-3, 4-6 or 1,3,5")
        self.ed_frames.textEdited.connect(self._frames_text_edited)
        row.addWidget(self.ed_frames, 1)
        bv.addLayout(row)
        self.frame_grid = QGridLayout()
        self.frame_checks: list[QCheckBox] = []
        bv.addLayout(self.frame_grid)
        row = QHBoxLayout()
        b_all = QToolButton(text="All")
        b_none = QToolButton(text="None")
        b_all.clicked.connect(lambda: self._set_all_frames(True))
        b_none.clicked.connect(lambda: self._set_all_frames(False))
        row.addWidget(b_all)
        row.addWidget(b_none)
        row.addStretch()
        bv.addLayout(row)
        hint = QLabel("Preview the batch, then click the thumbnails under the "
                      "preview to check each frame and set its own crop.")
        hint.setWordWrap(True)
        hint.setStyleSheet("color: gray;")
        bv.addWidget(hint)
        self.btn_preview_batch = QPushButton("Preview batch")
        self.btn_preview_batch.clicked.connect(
            lambda: self._with_batch_frames(self._do_preview))
        self.btn_scan_batch = QPushButton("Scan batch")
        self.btn_scan_batch.setStyleSheet("font-weight: bold; padding: 8px;")
        self.btn_scan_batch.clicked.connect(
            lambda: self._with_batch_frames(self._do_scan))
        bv.addWidget(self.btn_preview_batch)
        bv.addWidget(self.btn_scan_batch)
        self._set_frame_checks(1)
        return t

    # -- settings --------------------------------------------------------------
    def _restore(self):
        s = self.settings
        self.ed_dir.setText(s.value("dir", os.path.expanduser("~/Pictures/Scans")))
        self.ed_prefix.setText(s.value("prefix", "scan"))
        self.sp_num.setValue(int(s.value("num", 1)))
        self.cb_film.setCurrentText(s.value("film", imaging.FILM_COLOR_NEG))
        self.cb_format.setCurrentText(s.value("format_v3", RAW_FORMAT))
        self.rotate_q = int(s.value("rotate", 0))
        self.chk_mirror.setChecked(s.value("mirror", "false") == "true")
        self._saved_res = int(s.value("res", 2400))
        self._saved_frames = s.value("batch_frames", "")
        self.tabs.setCurrentIndex(int(s.value("mode", MODE_SINGLE)))

    def closeEvent(self, e):
        s = self.settings
        s.setValue("dir", self.ed_dir.text())
        s.setValue("prefix", self.ed_prefix.text())
        s.setValue("num", self.sp_num.value())
        s.setValue("film", self.cb_film.currentText())
        s.setValue("format_v3", self.cb_format.currentText())
        s.setValue("rotate", self.rotate_q)
        s.setValue("mirror", "true" if self.chk_mirror.isChecked() else "false")
        s.setValue("mode", self.tabs.currentIndex())
        s.setValue("batch_frames", self.ed_frames.text())
        if self.cb_res.currentData():
            s.setValue("res", self.cb_res.currentData())
        self.cancel_event.set()
        if self.thread is not None:
            self.thread.quit()
            self.thread.wait(5000)
        if self.scanner is not None:
            self.scanner.close()
        super().closeEvent(e)

    def _log(self, msg: str):
        self.log.appendPlainText(msg)

    # -- scanner connection / holder ------------------------------------------
    def _style_connect(self, connected: bool):
        if connected:
            self.btn_connect.setText("✓ Connected (click to reconnect)")
            self.btn_connect.setStyleSheet(
                "QPushButton { background-color: #2e7d32; color: white; "
                "font-weight: bold; }")
        else:
            self.btn_connect.setText("Connect")
            self.btn_connect.setStyleSheet("")

    def _connect(self):
        if self.scanner is not None:
            self.scanner.close()
            self.scanner = None
        try:
            if self.simulate:
                from .simulator import FakeScanner
                self.scanner = FakeScanner()
            else:
                from .scanner import Scanner
                self.scanner = Scanner.open(self.device_path)
        except Exception as e:  # noqa: BLE001
            self.lbl_scanner.setText(f"<b>Not connected</b><br>{e}")
            self._style_connect(False)
            from .sg import diagnose
            self._log("Could not open scanner: " + str(e))
            if not self.simulate:
                self._log("\n".join(diagnose()))
            self._set_busy(False)
            return
        sc = self.scanner
        self.lbl_scanner.setText(f"<b>{sc.description}</b><br>{sc.name}")
        self._style_connect(True)
        self._log(f"Connected: {sc.description}")
        self.cb_res.blockSignals(True)
        self.cb_res.clear()
        for r in sc.resolutions:
            self.cb_res.addItem(str(r), r)
        idx = self.cb_res.findData(self._saved_res)
        self.cb_res.setCurrentIndex(idx if idx >= 0 else self.cb_res.count() - 1)
        self.cb_res.blockSignals(False)
        self._show_holder()
        self._set_busy(False)
        self._update_size()

    def _show_holder(self):
        sc = self.scanner
        if sc is None:
            self.lbl_holder.setText("")
            return
        frames = sc.attrs.max_frames if sc.holder else 1
        self.sp_frame.setMaximum(max(1, frames))
        if sc.holder and frames != len(self.frame_checks):
            self._set_frame_checks(frames)
            if self._saved_frames:
                self.ed_frames.setText(self._saved_frames)
                self._frames_text_edited(self._saved_frames)
                self._saved_frames = ""
        if sc.holder:
            self.lbl_holder.setText(
                f"Holder: <b>{sc.holder_name}</b>, {frames} frame(s)<br>"
                f"Frame area {sc.max_width_mm:.1f} × {sc.max_height_mm:.1f} mm")
        else:
            self.lbl_holder.setText(
                "<b>No film holder loaded.</b><br>Push the holder into the "
                "feed slot until the scanner draws it in, then click "
                "'Check film holder'.")

    def _check_holder(self):
        if self.scanner is None or (self.thread and self.thread.isRunning()):
            return
        old = self.scanner.holder
        try:
            self.scanner.refresh_holder()
        except Exception as e:  # noqa: BLE001
            self._log(f"Holder check failed: {e}")
            return
        if self.scanner.holder != old:
            self._clear_previews()   # a different strip: old previews are void
        self._show_holder()
        self._update_size()
        self._log(self.scanner.holder_name)

    # -- frame selection (batch checkboxes / range text) -----------------------
    def _set_frame_checks(self, n: int):
        old = {i: c.isChecked() for i, c in enumerate(self.frame_checks)}
        for c in self.frame_checks:
            self.frame_grid.removeWidget(c)
            c.deleteLater()
        self.frame_checks = []
        for i in range(n):
            c = QCheckBox(str(i + 1))
            c.setChecked(old.get(i, True))
            c.toggled.connect(self._frame_checks_changed)
            self.frame_grid.addWidget(c, i // 6, i % 6)
            self.frame_checks.append(c)
        self._frame_checks_changed()

    def _set_all_frames(self, on: bool):
        for c in self.frame_checks:
            c.blockSignals(True)
            c.setChecked(on)
            c.blockSignals(False)
        self._frame_checks_changed()

    def _selected_frames(self) -> list[int]:
        return [i for i, c in enumerate(self.frame_checks) if c.isChecked()]

    def _frame_checks_changed(self, *_):
        if hasattr(self, "ed_frames"):
            self.ed_frames.setText(format_frames(self._selected_frames()))
            self.ed_frames.setStyleSheet("")
        self._update_size()

    def _frames_text_edited(self, text: str):
        frames = parse_frames(text, len(self.frame_checks))
        if frames is None:
            self.ed_frames.setStyleSheet("QLineEdit { background: #ffcdd2; }")
            return
        self.ed_frames.setStyleSheet("")
        for i, c in enumerate(self.frame_checks):
            c.blockSignals(True)
            c.setChecked(i in frames)
            c.blockSignals(False)
        self._update_size()

    def _with_batch_frames(self, fn):
        if parse_frames(self.ed_frames.text(), len(self.frame_checks)) is None:
            QMessageBox.warning(self, "Batch", "The frame list isn't valid. "
                                "Use e.g. 1-3, 4-6 or 1,3,5.")
            return
        frames = self._selected_frames()
        if not frames:
            QMessageBox.information(self, "Batch", "Select at least one frame.")
            return
        fn(frames)

    def _mode_changed(self, idx: int):
        if idx == MODE_SINGLE:
            self._select_frame(self.sp_frame.value() - 1)
        else:
            sel = self._selected_frames()
            if sel and self.shown_frame not in sel:
                previewed = [f for f in sel if f in self.previews]
                self._select_frame((previewed or sel)[0])
        self._update_size()

    # -- display --------------------------------------------------------------
    def _processing(self) -> imaging.Processing:
        return imaging.Processing(
            film=self.cb_film.currentText(),
            auto_levels=self.chk_auto.isChecked(),
            rotate=self.rotate_q, mirror=self.chk_mirror.isChecked())

    def _render(self, raw: np.ndarray) -> np.ndarray:
        """8-bit display image of a raw scan in the current preview mode."""
        if self.btn_show_raw.isChecked():
            return imaging.raw_preview_8bit(raw, self.rotate_q,
                                            self.chk_mirror.isChecked())
        return imaging.preview_8bit(raw, self._processing())

    def _select_frame(self, frame: int):
        """Show `frame` (from the frame spinner or a thumbnail)."""
        self.shown_frame = frame
        if self.sp_frame.value() != frame + 1:
            self.sp_frame.blockSignals(True)
            self.sp_frame.setValue(frame + 1)
            self.sp_frame.blockSignals(False)
        for i in range(self.thumbs.count()):
            it = self.thumbs.item(i)
            if it.data(Qt.UserRole) == frame:
                self.thumbs.setCurrentItem(it)
        if self.live_frame is None:
            self._show_frame()
        self._update_size()

    def _show_frame(self):
        frame = self.shown_frame
        self.view.selectable = True
        if frame in self.previews:
            raw, _ = self.previews[frame]
            self.view.set_image(to_qimage(self._render(raw)))
            self.view.set_selection(self.selections.get(frame))
            crop = " (cropped)" if frame in self.selections else ""
            self.lbl_view.setText(f"Frame {frame + 1}{crop}")
        else:
            self.view.set_image(None)
            self.view.set_selection(None)
            self.view.set_hint(f"Frame {frame + 1} has no preview yet.\n"
                               "Click 'Preview frame' or 'Preview batch'.")
            self.lbl_view.setText(f"Frame {frame + 1}")

    def _display_changed(self, *_):
        if self.live_frame is None:
            self._show_frame()
        self._refresh_thumbs()

    def _rotate(self, q):
        self.rotate_q = (self.rotate_q + q) % 4
        self._orientation_changed()

    def _orientation_changed(self, *_):
        # crops are stored in display coordinates; drop them on reorient
        if self.selections:
            self._log("Orientation changed: crops cleared.")
        self.selections.clear()
        self._display_changed()
        self._update_size()

    def _thumb_icon(self, raw: np.ndarray) -> QIcon:
        step = max(1, max(raw.shape[:2]) // 192)
        small = raw[::step, ::step]
        pm = QPixmap.fromImage(to_qimage(self._render(small)))
        return QIcon(pm.scaled(96, 96, Qt.KeepAspectRatio,
                               Qt.SmoothTransformation))

    def _refresh_thumbs(self):
        self.thumbs.clear()
        for frame in sorted(self.previews):
            it = QListWidgetItem(self._thumb_icon(self.previews[frame][0]),
                                 f"Frame {frame + 1}"
                                 + (" ✂" if frame in self.selections else ""))
            it.setData(Qt.UserRole, frame)
            self.thumbs.addItem(it)
            if frame == self.shown_frame:
                self.thumbs.setCurrentItem(it)
        self.thumbs.setVisible(bool(self.previews))

    def _clear_previews(self):
        self.previews.clear()
        self.selections.clear()
        self._refresh_thumbs()
        self._show_frame()

    def _on_selection(self, rect):
        if rect is None:
            self.selections.pop(self.shown_frame, None)
        else:
            self.selections[self.shown_frame] = rect
        self._refresh_thumbs()
        crop = " (cropped)" if self.shown_frame in self.selections else ""
        self.lbl_view.setText(f"Frame {self.shown_frame + 1}{crop}")
        self._update_size()

    def _selection_mm(self, frame: int):
        """Frame's crop as (x, y, w, h) in scanner mm, or None (whole frame)."""
        rect = self.selections.get(frame)
        if rect is None or frame not in self.previews:
            return None
        raw, dpi = self.previews[frame]
        h, w = raw.shape[:2]
        pts = [display_to_raw(px, py, w, h, self.rotate_q,
                              self.chk_mirror.isChecked())
               for px, py in ((rect.left(), rect.top()),
                              (rect.right(), rect.bottom()))]
        xs = sorted(p[0] for p in pts)
        ys = sorted(p[1] for p in pts)
        k = MM_PER_INCH / dpi
        return xs[0] * k, ys[0] * k, (xs[1] - xs[0]) * k, (ys[1] - ys[0]) * k

    def _update_size(self, *_):
        if self.scanner is None or not hasattr(self, "tabs"):
            return
        dpi = self.cb_res.currentData() or 300
        bits = FORMATS[self.cb_format.currentText()][1]

        def size(frame):
            area = self._selection_mm(frame)
            wmm, hmm = ((area[2], area[3]) if area else
                        (self.scanner.max_width_mm, self.scanner.max_height_mm))
            wpx = int(wmm / MM_PER_INCH * dpi)
            hpx = int(hmm / MM_PER_INCH * dpi)
            return wpx, hpx, wpx * hpx * 3 * bits / 8 / 1e6

        if self.tabs.currentIndex() == MODE_SINGLE:
            f = self.sp_frame.value() - 1
            wpx, hpx, mb = size(f)
            what = "crop" if f in self.selections else "whole frame"
            self.lbl_size.setText(f"{wpx} × {hpx} px, ~{mb:.0f} MB ({what})")
        else:
            frames = self._selected_frames()
            total = sum(size(f)[2] for f in frames)
            crops = sum(1 for f in frames if f in self.selections)
            self.lbl_size.setText(
                f"{len(frames)} frame(s), ~{total:.0f} MB total"
                + (f" ({crops} cropped)" if crops else ""))

    def _choose_dir(self):
        d = QFileDialog.getExistingDirectory(self, "Output folder",
                                             self.ed_dir.text())
        if d:
            self.ed_dir.setText(d)

    # -- running jobs ---------------------------------------------------------
    def _set_busy(self, busy: bool):
        ok = self.scanner is not None
        for b in (self.btn_preview, self.btn_scan, self.btn_preview_batch,
                  self.btn_scan_batch, self.btn_holder, self.btn_eject):
            b.setEnabled(ok and not busy)
        self.btn_connect.setEnabled(not busy)
        self.tabs.tabBar().setEnabled(not busy)
        self.btn_cancel.setEnabled(busy)

    def _run(self, fn, on_done):
        self.cancel_event.clear()
        self._set_busy(True)
        self.progress.setValue(0)
        self.thread = QThread()
        self.worker = Worker(fn)
        self.worker.moveToThread(self.thread)
        self.thread.started.connect(self.worker.run)
        # Connect only to bound methods of this QObject: Qt then queues the
        # calls onto the GUI thread.  (Lambdas/closures would run in the
        # worker thread and touch widgets from there.)
        self._on_done_cb = on_done
        self.worker.progress.connect(self._on_progress)
        self.worker.info.connect(self._on_info)
        self.worker.data.connect(self._on_data)
        self.worker.done.connect(self._on_done)
        self.worker.failed.connect(self._failed)
        self.worker.done.connect(self.thread.quit)
        self.worker.failed.connect(self.thread.quit)
        self.thread.finished.connect(self._on_thread_finished)
        self.thread.start()

    def _on_progress(self, f, msg):
        self.progress.setValue(int(f * 1000))
        self.lbl_status.setText(msg)

    def _on_info(self, msg: str):
        kind, _, text = msg.partition(":")
        if kind == "saved":
            self._log(f"Saved {text}")
            stem = os.path.splitext(os.path.basename(text))[0]
            try:
                self.sp_num.setValue(max(self.sp_num.value(),
                                         int(stem.rsplit("_", 1)[1]) + 1))
            except (IndexError, ValueError):
                pass
        else:
            self._log(text)

    def _on_data(self, item):
        kind, frame = item[0], item[1]
        if kind == "live":
            partial, (full_h, full_w) = item[2], item[3]
            if partial.shape[0] < 2:
                return
            self.live_frame = frame
            self.view.selectable = False
            self.view.set_selection(None)
            disp = self._render(partial)
            # the final display size, so the view doesn't rescale as it grows
            fh, fw = (full_h, full_w) if self.rotate_q % 2 == 0 else \
                (full_w, full_h)
            self.view.set_image(to_qimage(disp), QRectF(0, 0, fw, fh))
            self.lbl_view.setText(f"Frame {frame + 1} – scanning…")
        elif kind == "preview":
            raw, dpi = item[2], item[3]
            self.previews[frame] = (raw, dpi)
            self.live_frame = None
            self.shown_frame = frame
            self._refresh_thumbs()
            self._select_frame(frame)
        elif kind == "frame_done":
            self.live_frame = None
            self._select_frame(frame)

    def _on_done(self, result):
        self._on_done_cb(result)

    def _on_thread_finished(self):
        self.live_frame = None
        self._set_busy(False)
        self._show_holder()
        self._show_frame()

    def _cancel(self):
        self.cancel_event.set()
        self.btn_cancel.setEnabled(False)
        self.lbl_status.setText("Cancelling… (the scanner finishes its "
                                "current step first)")

    def _failed(self, msg):
        self.lbl_status.setText(msg)
        self._log("Error: " + msg)
        if msg != "Cancelled":
            QMessageBox.warning(self, "Scan failed", msg)

    # -- jobs -------------------------------------------------------------
    def _do_eject(self):
        sc = self.scanner
        self._log("Ejecting film holder…")

        def job(progress, info, data):
            progress(0.0, "Ejecting…")
            sc.eject()
            return sc.holder

        def done(holder):
            self._clear_previews()
            self._show_holder()
            msg = ("Holder ejected." if not holder else
                   "Eject sent, but the scanner still reports a holder.")
            self.lbl_status.setText(msg)
            self._log(msg)

        self._run(job, done)

    def _do_preview(self, frames: list[int]):
        sc = self.scanner
        self._log(f"Preview of frame(s) {format_frames(frames)} "
                  f"at {PREVIEW_DPI} dpi…")

        def job(progress, info, data):
            n = len(frames)
            for i, frame in enumerate(frames):
                if self.cancel_event.is_set():
                    raise ScanCancelled()
                s = ScanSettings(resolution=PREVIEW_DPI, depth=16, color=True,
                                 preview=True, frame=frame)

                def sub(f, m, i=i, frame=frame):
                    progress((i + f) / n, f"Preview frame {frame + 1} "
                                          f"({i + 1}/{n}): {m}")

                res = sc.scan(s, progress=sub, cancel=self.cancel_event,
                              on_rows=live_rows_callback(frame, data))
                data(("preview", frame, res.image, res.resolution))
            return n

        def done(n):
            self.lbl_status.setText(
                "Preview done. Drag on the preview to crop (optional)"
                + (", click thumbnails to switch frames." if n > 1 else "."))
            self._log("Preview done.")

        self._run(job, done)

    def _scan_plan(self, frames: list[int]):
        """Snapshot of the settings (taken on the GUI thread)."""
        out_dir = self.ed_dir.text()
        os.makedirs(out_dir, exist_ok=True)
        ext, _bits = FORMATS[self.cb_format.currentText()]
        return dict(
            sc=self.scanner, dpi=self.cb_res.currentData(), ext=ext,
            proc=self._processing(), out_dir=out_dir,
            prefix=self.ed_prefix.text(), first_num=self.sp_num.value(),
            areas={f: self._selection_mm(f) for f in frames},
        )

    def _scan_frames(self, plan, frames, progress, info, data):
        """Scan and save the given frames (worker thread).  Every saved file
        is reported through `info` as soon as it is written."""
        n = len(frames)
        saved = 0
        for i, frame in enumerate(frames):
            if self.cancel_event.is_set():
                raise ScanCancelled()
            s = ScanSettings(resolution=plan["dpi"], depth=16, color=True,
                             frame=frame)
            area = plan["areas"].get(frame)
            if area:
                s.x_mm, s.y_mm, s.width_mm, s.height_mm = area

            def sub(f, m, i=i, frame=frame):
                progress((i + f) / n, f"Frame {frame + 1} ({i + 1}/{n}): {m}")

            res = plan["sc"].scan(s, progress=sub, cancel=self.cancel_event,
                                  on_rows=live_rows_callback(frame, data))
            sub(1.0, "saving…")
            num = plan["first_num"]
            ext, out_dir, prefix = plan["ext"], plan["out_dir"], plan["prefix"]
            while os.path.exists(os.path.join(out_dir,
                                              f"{prefix}_{num:04d}{ext}")):
                num += 1          # never overwrite an earlier scan
            base = os.path.join(out_dir, f"{prefix}_{num:04d}")
            proc = plan["proc"]
            imaging.save_negative(base + ext, res.image, res.resolution,
                                  proc.rotate, proc.mirror)
            info(f"saved:{base}{ext}")
            data(("frame_done", frame))
            plan["first_num"] = num + 1
            saved += 1
        return saved

    def _do_scan(self, frames: list[int]):
        plan = self._scan_plan(frames)
        crops = sum(1 for f in frames if plan["areas"].get(f))
        self._log(f"Scanning frame(s) {format_frames(frames)} at "
                  f"{plan['dpi']} dpi"
                  + (f", {crops} with a crop" if crops else ""))

        def job(progress, info, data):
            return self._scan_frames(plan, frames, progress, info, data)

        def done(n):
            self.lbl_status.setText(f"Saved {n} file(s) to {plan['out_dir']}")

        self._run(job, done)


def main(args=None) -> int:
    simulate = bool(getattr(args, "simulate", False))
    device = getattr(args, "device", None)
    app = QApplication.instance() or QApplication(sys.argv[:1])
    app.setApplicationName("ArtixScan")
    w = MainWindow(device, simulate)
    w.show()
    return app.exec()
