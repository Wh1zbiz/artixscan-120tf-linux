"""A fake scanner with the same interface as scanner.Scanner, for trying the
GUI without hardware:  python -m artixscan gui --simulate"""

from __future__ import annotations

import threading
import time

import numpy as np

from .scanner import MM_PER_INCH, ScanCancelled, ScanResult, ScanSettings


class _Attrs:
    depths = [8, 16]
    max_xres = 4000
    max_frames = 6


class FakeScanner:
    description = "Simulated ArtixScan 120tf"
    name = "simulator"
    holder = 5
    holder_name = "35 mm filmstrip holder (simulated)"
    max_width_mm = 30.0
    max_height_mm = 38.0
    resolutions = [150, 300, 600, 1000, 1200, 2000, 2400, 3000, 3200, 4000]
    attrs = _Attrs()

    def refresh_holder(self):
        if self.holder == 0:       # simulate the user re-inserting it
            self.holder = 5
        return self.holder

    def eject(self):
        self.holder = 0
        time.sleep(0.3)

    def close(self):
        pass

    def _film(self, h, w, dpi, x0_mm, y0_mm):
        """Synthetic colour negative: orange mask + one 24x36 frame."""
        yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
        xmm = x0_mm + xx / dpi * MM_PER_INCH
        ymm = y0_mm + yy / dpi * MM_PER_INCH
        # scene "density" pattern (higher = brighter scene = denser negative)
        scene = 0.5 + 0.35 * np.sin(xmm / 6) * np.cos(ymm / 9)
        frame = (np.abs(xmm - 15) < 12) & (np.abs(ymm - 19) < 18)
        dens = np.where(frame, scene, 0.0)
        mask = np.array([0.15, 0.45, 0.75], np.float32)   # orange base
        gain = np.array([1.0, 1.1, 1.25], np.float32)
        d = mask + dens[..., None] * gain
        t = np.power(10.0, -d)
        edge = (xmm < 2)                                   # dark gate edge
        t[edge] = [0.25, 0.1, 0.3]
        return t

    def scan(self, s: ScanSettings, progress=None,
             cancel: threading.Event | None = None, on_rows=None,
             **_) -> ScanResult:
        progress = progress or (lambda f, m: None)
        w_mm = s.width_mm if s.width_mm is not None else self.max_width_mm - s.x_mm
        h_mm = s.height_mm if s.height_mm is not None else self.max_height_mm - s.y_mm
        dpi = s.resolution
        w = max(10, int(w_mm / MM_PER_INCH * dpi))
        h = max(10, int(h_mm / MM_PER_INCH * dpi))
        t = self._film(h, w, dpi, s.x_mm, s.y_mm + 7 * s.frame)
        t += np.random.default_rng(0).normal(0, 0.002, t.shape).astype(np.float32)
        t = np.clip(t, 0, 1)
        if not s.color:
            t = t.mean(axis=2)
        img = (np.round(t * 65535).astype(np.uint16) if s.depth == 16
               else np.round(t * 255).astype(np.uint8))
        out = np.zeros_like(img)
        steps = 20
        for i in range(steps):              # deliver rows progressively
            if cancel is not None and cancel.is_set():
                raise ScanCancelled()
            done = h * (i + 1) // steps
            out[:done] = img[:done]
            progress((i + 1) / steps, f"Simulating scan {(i + 1) * 100 // steps}%")
            if on_rows is not None:
                on_rows(out, done)
            time.sleep(0.05)
        progress(1.0, "Done")
        return ScanResult(img, dpi, s.depth, (s.x_mm, s.y_mm, w_mm, h_mm))
