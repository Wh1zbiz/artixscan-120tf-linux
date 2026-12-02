"""High-level scanner control: open, configure, scan into a numpy array."""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from typing import Callable

import numpy as np

from . import protocol as P
from .sg import CheckCondition, DeviceBusy, SgDevice, find_scanners

log = logging.getLogger("artixscan")

MM_PER_INCH = 25.4
# Largest single READ IMAGE transfer.  firewire-sbp2 accepts at least 128 KiB.
DEFAULT_MAX_TRANSFER = 128 * 1024
# Depth written to SET WINDOW for 16-bit output (see _window).
HIGH_BIT_WINDOW_DEPTH = 14


class ScanCancelled(Exception):
    pass


class ScanError(Exception):
    pass


@dataclass
class ScanSettings:
    resolution: int = 300            # dpi, both axes
    x_mm: float = 0.0                # scan area, scanner coordinates
    y_mm: float = 0.0
    width_mm: float | None = None    # None -> full width/height
    height_mm: float | None = None
    color: bool = True
    depth: int = 16                  # 8 or 16
    preview: bool = False            # fast (lower quality) scan
    gamma: float = 1.0               # applied in-scanner via the LUT
    exposure: int = 0                # 0..255; extra CCD exposure, all channels
    frame: int = 0                   # frame in the holder, 0-based


@dataclass
class ScanResult:
    image: np.ndarray                # (h, w, 3) or (h, w); uint8 or uint16
    resolution: int
    depth: int
    area_mm: tuple[float, float, float, float]   # x, y, w, h


ProgressFn = Callable[[float, str], None]
# Called from the scanning thread after each chunk with (image so far, number
# of lines filled).  The array is the live output buffer: copy what you need.
RowsFn = Callable[[np.ndarray, int], None]


class Scanner:
    """An opened ArtixScan (or compatible Microtek MII) scanner."""

    def __init__(self, transport: P.Transport, name: str = "scanner"):
        self.dev = transport
        self.name = name
        self.lock = threading.Lock()
        self.inquiry = self._inquiry()
        # Attributes without a holder (whole 6x9 gate).  Only used for the
        # capability list; scans always use the loaded holder's attributes.
        self.base_attrs = P.Attributes.parse(
            self._cmd(P.cdb_read_attributes(P.SRC_FLATBED), data_in_len=40))
        if self.base_attrs.data_format not in (P.FMT_CHUNKY, P.FMT_9800):
            log.warning("Untested data format %s",
                        self.base_attrs.data_format)
        self.holder = P.HOLDER_NONE
        self.attrs = self.base_attrs
        self.refresh_holder()

    # -- film holder ---------------------------------------------------------
    def read_status12(self) -> bytes:
        return self._cmd(P.cdb_read_status12(), data_in_len=P.STATUS12_LEN)

    def refresh_holder(self) -> int:
        """Detect the loaded film holder and load its scan geometry.
        Read-only; never moves the mechanism."""
        code = P.holder_code(self.read_status12())
        if code != self.holder:
            if code == P.HOLDER_NONE:
                self.attrs = self.base_attrs
            else:
                self.attrs = P.Attributes.parse(self._cmd(
                    P.cdb_read_holder_attributes(code), data_in_len=48))
                log.info("holder %d: area %.1f x %.1f mm", code,
                         self.attrs.width_mm, self.attrs.height_mm)
            self.holder = code
        return code

    def eject(self) -> None:
        """Eject the film holder, exactly as the Windows driver does: read
        the 12-byte status, set the eject bit, write it back."""
        with self.lock:
            st = bytearray(self.read_status12())
            st[5] |= P.STATUS5_EJECT
            self._cmd(P.cdb_write_status12(), data_out=bytes(st),
                      timeout_ms=60_000)
            # wait (up to 30 s) for the holder to be reported gone
            t0 = time.monotonic()
            while time.monotonic() - t0 < 30:
                try:
                    if P.holder_code(self.read_status12()) == P.HOLDER_NONE:
                        break
                except DeviceBusy:
                    pass
                time.sleep(0.5)
            self.refresh_holder()

    @property
    def holder_name(self) -> str:
        if self.holder == P.HOLDER_NONE:
            return "No film holder loaded"
        return P.HOLDER_NAMES.get(self.holder, f"holder code {self.holder}")

    # -- construction ------------------------------------------------------
    @classmethod
    def open(cls, path: str | None = None) -> "Scanner":
        if path is None:
            found = find_scanners()
            if not found:
                raise ScanError("No scanner found. Is it on, and is the "
                                "FireWire card working? (artixscan diagnose)")
            path = found[0].path
        return cls(SgDevice(path), name=path)

    def close(self) -> None:
        close = getattr(self.dev, "close", None)
        if close:
            close()

    # -- low level ---------------------------------------------------------
    def _cmd(self, cdb, data_out=None, data_in_len=0, timeout_ms=None,
             retries=2):
        """Run a command, retrying once for a stale deferred error (seen after
        an aborted command) and briefly while the device says busy."""
        last = None
        for attempt in range(retries + 1):
            try:
                return self.dev.command(cdb, data_out=data_out,
                                        data_in_len=data_in_len,
                                        timeout_ms=timeout_ms)
            except DeviceBusy as e:
                last = e
                time.sleep(1)
            except CheckCondition as e:
                last = e
                if (e.key, e.asc) == (0x05, 0x24) and attempt < retries:
                    log.info("retrying after stale sense: %s", e)
                    continue
                raise
        raise last

    def _inquiry(self) -> P.Inquiry:
        head = self._cmd(P.cdb_inquiry(5), data_in_len=5)
        n = head[4] + 5
        return P.Inquiry.parse(self._cmd(P.cdb_inquiry(n), data_in_len=n))

    def test_unit_ready(self) -> None:
        self._cmd(P.cdb_test_unit_ready())

    def system_status(self) -> P.SystemStatus:
        return P.SystemStatus.parse(
            self._cmd(P.cdb_read_system_status(), data_in_len=9))

    @property
    def description(self) -> str:
        i = self.inquiry
        return f"{i.vendor} {i.model} (firmware {i.revision})"

    @property
    def max_width_mm(self) -> float:
        return self.attrs.width_mm

    @property
    def max_height_mm(self) -> float:
        return self.attrs.height_mm

    @property
    def resolutions(self) -> list[int]:
        opt = self.attrs.opt_resolution
        common = [150, 300, 600, 1000, 1200, 2000, 2400, 3000, 3200, 4000]
        return [r for r in common if r <= self.attrs.max_xres] or [opt]

    # -- scanning ----------------------------------------------------------
    def _gamma_tables(self, gamma: float) -> list[bytes]:
        # Output range = input range (identity for gamma 1), exactly as the
        # Windows driver does.  The scanner scales the 14-bit result up to 16
        # bits itself; a table that already outputs 0..65535 overflows and
        # the brightest channel (red, through a negative's orange mask) wraps.
        size, entry = self.attrs.lut()
        maxval = size - 1
        x = np.arange(size, dtype=np.float64) / (size - 1)
        y = np.power(x, 1.0 / gamma) if gamma != 1.0 else x
        vals = np.round(y * maxval)
        dt = np.dtype("<u2" if P.PCORMAC == 0 else ">u2") if entry == 2 \
            else np.dtype("u1")
        table = vals.astype(dt).tobytes()
        return [table, table, table]

    def _send_gamma(self, gamma: float) -> None:
        tables = self._gamma_tables(gamma)
        size, entry = self.attrs.lut()
        word = entry == 2
        if 3 * len(tables[0]) <= 0xFFFF:
            data = b"".join(tables)
            self._cmd(P.cdb_send_gamma(len(data), word, color=3), data_out=data)
        else:
            for color, t in enumerate(tables):
                self._cmd(P.cdb_send_gamma(len(t), word, color=color),
                          data_out=t)

    def _window(self, s: ScanSettings) -> P.Window:
        a = self.attrs
        dpm = a.opt_resolution / MM_PER_INCH
        w_mm = s.width_mm if s.width_mm is not None else a.width_mm - s.x_mm
        h_mm = s.height_mm if s.height_mm is not None else a.height_mm - s.y_mm
        x1 = min(int(s.x_mm * dpm + 0.5), a.geo_width - 10)
        y1 = min(int(s.y_mm * dpm + 0.5), a.geo_height - 10)
        x2 = min(int((s.x_mm + w_mm) * dpm + 0.5), a.geo_width)
        y2 = min(int((s.y_mm + h_mm) * dpm + 0.5), a.geo_height)
        width = max(10, x2 - x1)
        height = max(10, y2 - y1)
        # NB: the 120tf sets the "right to left" attribute bit, and SANE would
        # mirror x1 because of it.  Tested on hardware: that selects the wrong
        # side.  Window x already matches image x, so no flip here.
        res = max(10, min(int(s.resolution), a.max_xres))
        if s.depth not in (8, 16):
            raise ScanError(f"bit depth {s.depth} not supported (8 or 16)")
        # The 120tf advertises 8 and 16 bit, but a SET WINDOW depth of 16
        # makes firmware 1.60 send scrambled data (8-bit-stride lines plus
        # calibration junk).  Asking for its real CCD depth -- 14 bits, the
        # "42-bit" of the manual, and what the Windows driver sends --
        # returns clean 16-bit samples.  We always scan this way and reduce
        # to 8 bits in software (the scanner's own 8-bit path is untested
        # with film).
        if not 0 <= s.frame < a.max_frames:
            raise ScanError(f"frame {s.frame + 1} does not exist; this holder "
                            f"has {a.max_frames} frame(s)")
        return P.Window(
            frame=s.frame,
            x_res=res, y_res=res, x=x1, y=y1, width=width, height=height,
            mode=P.MODE_COLOR if s.color else P.MODE_GRAY,
            depth=HIGH_BIT_WINDOW_DEPTH, media=self.holder,
            preview=s.preview, exposure=max(0, min(255, s.exposure)),
        )

    def _wait_ready(self, timeout_s: float, cancel: threading.Event | None,
                    progress: ProgressFn) -> None:
        new = self.attrs.new_image_status
        t0 = time.monotonic()
        while True:
            if cancel is not None and cancel.is_set():
                raise ScanCancelled()
            try:
                if new:
                    r = self.dev.command(P.cdb_read_image_status(True),
                                         data_in_len=1)
                    if r[:1] == b"\x00":
                        return
                else:
                    self.dev.command(P.cdb_read_image_status(False))
                    return
            except DeviceBusy:
                pass
            if time.monotonic() - t0 > timeout_s:
                raise ScanError("Scanner did not become ready "
                                f"within {timeout_s:.0f} s")
            progress(0.0, "Warming up / positioning film...")
            time.sleep(1)

    def scan(self, s: ScanSettings, progress: ProgressFn | None = None,
             cancel: threading.Event | None = None,
             max_transfer: int = DEFAULT_MAX_TRANSFER,
             on_rows: RowsFn | None = None) -> ScanResult:
        progress = progress or (lambda f, m: None)
        with self.lock:
            return self._scan(s, progress, cancel, max_transfer, on_rows)

    def _scan(self, s, progress, cancel, max_transfer,
              on_rows=None) -> ScanResult:
        # Never scan without a detected holder: with media 0 the firmware
        # does not know where the sled ends (see protocol.py).
        if self.refresh_holder() == P.HOLDER_NONE:
            raise ScanError("No film holder loaded. Push the holder into the "
                            "feed slot until the scanner draws it in.")
        win = self._window(s)
        log.info("scan window: %s", win)
        progress(0.0, "Preparing scanner...")
        self.test_unit_ready()
        self._send_gamma(s.gamma)
        self._cmd(P.cdb_set_window(1), data_out=P.set_window_payload(win))
        info = P.ImageInfo.parse(
            self._cmd(P.cdb_read_image_info(), data_in_len=16))
        log.info("image info: %s", info)
        if info.lines == 0 or info.pixels_per_line == 0:
            raise ScanError(f"Scanner reported an empty image: {info}")

        # From SET WINDOW on, the scanner may already be positioning the
        # holder, so any cancel or error from here must send the abort.
        try:
            self._wait_ready(180, cancel, progress)
            image = self._read_image(s, win, info, progress, cancel,
                                     max_transfer, on_rows)
        except BaseException:
            self._abort()
            raise
        x_mm = s.x_mm
        y_mm = s.y_mm
        dpi = win.x_res
        return ScanResult(
            image=image, resolution=dpi, depth=s.depth,
            area_mm=(x_mm, y_mm, image.shape[1] / dpi * MM_PER_INCH,
                     image.shape[0] / dpi * MM_PER_INCH))

    def _abort(self) -> None:
        """READ IMAGE with transfer length 0 aborts a running scan."""
        try:
            self.dev.command(P.cdb_read_image(0), timeout_ms=30_000)
        except Exception as e:  # best effort
            log.warning("abort failed: %s", e)

    def _read_image(self, s, win, info, progress, cancel, max_transfer,
                    on_rows=None):
        ppl, bpl, lines = info.pixels_per_line, info.bytes_per_line, info.lines
        channels = 3 if s.color else 1
        bps = 2                      # always high-bit from the scanner
        need = ppl * channels * bps
        if bpl < need:
            raise ScanError(f"bytes/line {bpl} < expected {need} ({info})")
        dtype = np.dtype("<u2" if P.PCORMAC == 0 else ">u2") if bps == 2 \
            else np.dtype("u1")
        out = np.empty((lines, ppl, channels), dtype=np.uint16 if bps == 2
                       else np.uint8)
        lines_per_read = max(1, max_transfer // bpl)
        done = 0
        t0 = time.monotonic()
        while done < lines:
            if cancel is not None and cancel.is_set():
                raise ScanCancelled()
            n = min(lines_per_read, lines - done)
            data = self._read_chunk(n * bpl)
            got_lines = len(data) // bpl
            if got_lines == 0:
                raise ScanError(f"short read: {len(data)} bytes")
            buf = np.frombuffer(data[:got_lines * bpl], dtype=np.uint8)
            buf = buf.reshape(got_lines, bpl)[:, :need]
            px = buf.copy().view(dtype).reshape(got_lines, ppl, channels)
            out[done:done + got_lines] = px
            done += got_lines
            if on_rows is not None:
                on_rows(out, done)
            el = time.monotonic() - t0
            eta = el / done * (lines - done) if done else 0
            progress(done / lines,
                     f"Scanning line {done}/{lines}  (~{eta:.0f} s left)")
        if s.depth == 8:
            out = (out >> 8).astype(np.uint8)
        return out[:, :, 0] if channels == 1 else out

    def _read_chunk(self, length: int) -> bytes:
        for attempt in range(30):
            try:
                return self.dev.command(P.cdb_read_image(length),
                                        data_in_len=length, timeout_ms=60_000)
            except DeviceBusy:
                time.sleep(0.5)
            except CheckCondition as e:
                if (e.asc, e.ascq) == (0x00, 0x05):  # end of data
                    return b""
                raise
        raise ScanError("scanner stayed busy while reading image data")
