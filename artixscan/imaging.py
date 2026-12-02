"""Film image processing and file output.

Scanner data is linear light (the gamma table sent to the scanner is linear),
so everything here works on linear values and gamma-encodes at the end.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass

import numpy as np

FILM_POSITIVE = "Positive (slide)"
FILM_COLOR_NEG = "Colour negative"
FILM_BW_NEG = "B&W negative"
FILM_TYPES = [FILM_COLOR_NEG, FILM_POSITIVE, FILM_BW_NEG]


@dataclass
class Processing:
    film: str = FILM_COLOR_NEG
    auto_levels: bool = True
    clip_percent: float = 0.1        # percent clipped at each end by auto levels
    gamma: float = 2.2               # output encoding gamma
    rotate: int = 0                  # quarter turns counter-clockwise
    mirror: bool = False
    grayscale: bool = False


def to_float(img: np.ndarray) -> np.ndarray:
    maxv = 65535.0 if img.dtype == np.uint16 else 255.0
    return img.astype(np.float32) / maxv


def orient(img: np.ndarray, rotate: int, mirror: bool) -> np.ndarray:
    if mirror:
        img = img[:, ::-1]
    if rotate % 4:
        img = np.rot90(img, rotate % 4)
    return np.ascontiguousarray(img)


def _percentiles(chan: np.ndarray, lo: float, hi: float) -> tuple[float, float]:
    # subsample large images for speed
    flat = chan.ravel()
    if flat.size > 2_000_000:
        flat = flat[:: flat.size // 2_000_000 + 1]
    a, b = np.percentile(flat, [lo, hi])
    if b - a < 1e-6:
        b = a + 1e-6
    return float(a), float(b)


def process(img: np.ndarray, p: Processing,
            levels_from: np.ndarray | None = None) -> np.ndarray:
    """Return a float32 image in 0..1, gamma-encoded, oriented.

    levels_from: optional image (e.g. the crop region only) used to compute
    auto-levels so borders/sprocket holes don't skew the result.
    """
    x = to_float(img)
    if levels_from is None:
        # ignore a 5% border (film holder / gate edges) when measuring levels
        h, w = img.shape[:2]
        my, mx = h // 20, w // 20
        levels_from = img[my:h - my or h, mx:w - mx or w]
    ref = to_float(levels_from)
    if x.ndim == 2:
        x = x[:, :, None]
        ref = ref[:, :, None] if ref.ndim == 2 else ref

    if p.film in (FILM_COLOR_NEG, FILM_BW_NEG):
        # Work in density space: density = -log10(transmission).  Dividing
        # out the brightest values (the clear film base / orange mask) per
        # channel removes the mask; inverting density gives a positive.
        eps = 1e-5
        d = -np.log10(np.clip(x, eps, 1.0))
        dref = -np.log10(np.clip(ref, eps, 1.0))
        out = np.empty_like(d)
        for c in range(d.shape[2]):
            base, dmax = _percentiles(dref[:, :, c], p.clip_percent,
                                      100 - p.clip_percent)
            # base = least dense (film base), dmax = densest highlight
            out[:, :, c] = (d[:, :, c] - base) / (dmax - base)
        x = np.clip(out, 0, 1)
        # density is roughly perceptual already; mild gamma for contrast
        x = np.power(x, 1.0 / 1.15)
    else:
        if p.auto_levels:
            # one common black/white point keeps slide colours neutral
            lo, hi = _percentiles(ref, p.clip_percent, 100 - p.clip_percent)
            out = (x - lo) / (hi - lo)
            x = np.clip(out, 0, 1)
        if p.gamma and p.gamma != 1.0:
            x = np.power(x, 1.0 / p.gamma)

    if p.grayscale or p.film == FILM_BW_NEG:
        if x.shape[2] == 3:
            x = x @ np.array([0.2126, 0.7152, 0.0722], dtype=np.float32)
        else:
            x = x[:, :, 0]
    elif x.shape[2] == 1:
        x = x[:, :, 0]
    return orient(x, p.rotate, p.mirror)


def quantize(x: np.ndarray, bits: int) -> np.ndarray:
    if bits == 16:
        return np.round(np.clip(x, 0, 1) * 65535).astype(np.uint16)
    return np.round(np.clip(x, 0, 1) * 255).astype(np.uint8)


def preview_8bit(img: np.ndarray, p: Processing) -> np.ndarray:
    return quantize(process(img, p), 8)


def raw_preview_8bit(img: np.ndarray, rotate: int, mirror: bool,
                     gamma: float = 2.2) -> np.ndarray:
    """The unprocessed scan (e.g. the orange negative) for display: only
    gamma-encoded so the linear data is viewable; no inversion or levels."""
    x = np.power(np.clip(to_float(img), 0, 1), 1.0 / gamma)
    return quantize(orient(x, rotate, mirror), 8)


# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------

def write_tiff(path: str, img: np.ndarray, dpi: int) -> None:
    """Minimal baseline TIFF writer (uncompressed, little-endian).

    Supports uint8/uint16, grey or RGB -- notably 48-bit RGB, which Pillow
    cannot write.
    """
    if img.dtype not in (np.uint8, np.uint16):
        raise ValueError("TIFF image must be uint8 or uint16")
    img = np.ascontiguousarray(img)
    h, w = img.shape[:2]
    spp = 1 if img.ndim == 2 else img.shape[2]
    bps = 16 if img.dtype == np.uint16 else 8
    data = img.astype(img.dtype.newbyteorder("<"), copy=False).tobytes()

    entries = []  # (tag, type, count, value-bytes)
    SHORT, LONG, RATIONAL, ASCII = 3, 4, 5, 2

    def add(tag, typ, values):
        if typ == SHORT:
            b = struct.pack(f"<{len(values)}H", *values)
        elif typ == LONG:
            b = struct.pack(f"<{len(values)}I", *values)
        elif typ == RATIONAL:
            b = b"".join(struct.pack("<II", n, d) for n, d in values)
        else:
            b = values
        entries.append((tag, typ, len(values) if typ != ASCII else len(b), b))

    n_entries = 13
    header_len = 8
    ifd_len = 2 + n_entries * 12 + 4
    extra_off = header_len + ifd_len
    # extra data region: bitspersample array, xres, yres, software
    bps_bytes = struct.pack(f"<{spp}H", *([bps] * spp))
    extra = bytearray()

    def place(b):
        off = extra_off + len(extra)
        extra.extend(b)
        if len(extra) % 2:
            extra.append(0)
        return off

    bps_off = place(bps_bytes) if spp > 2 else None
    xres_off = place(struct.pack("<II", dpi, 1))
    yres_off = place(struct.pack("<II", dpi, 1))
    data_off = extra_off + len(extra)

    def ent(tag, typ, count, value_or_off, inline_bytes=None):
        if inline_bytes is not None:
            v = inline_bytes.ljust(4, b"\x00")
        else:
            v = struct.pack("<I", value_or_off)
        return struct.pack("<HHI", tag, typ, count) + v

    ifd = [
        ent(256, LONG, 1, w),
        ent(257, LONG, 1, h),
        ent(258, SHORT, spp, bps_off, None if spp > 2 else
            struct.pack("<H", bps)),
        ent(259, SHORT, 1, 0, struct.pack("<H", 1)),            # no compression
        ent(262, SHORT, 1, 0, struct.pack("<H", 2 if spp == 3 else 1)),
        ent(273, LONG, 1, data_off),                              # strip offset
        ent(277, SHORT, 1, 0, struct.pack("<H", spp)),
        ent(278, LONG, 1, h),                                     # rows/strip
        ent(279, LONG, 1, len(data)),                             # strip bytes
        ent(282, RATIONAL, 1, xres_off),
        ent(283, RATIONAL, 1, yres_off),
        ent(284, SHORT, 1, 0, struct.pack("<H", 1)),            # chunky
        ent(296, SHORT, 1, 0, struct.pack("<H", 2)),            # inches
    ]
    assert len(ifd) == n_entries
    with open(path, "wb") as f:
        f.write(b"II*\x00" + struct.pack("<I", header_len))
        f.write(struct.pack("<H", n_entries))
        f.write(b"".join(ifd))
        f.write(struct.pack("<I", 0))
        f.write(bytes(extra))
        f.write(data)


def save_negative(path: str, img: np.ndarray, dpi: int, rotate: int = 0,
                  mirror: bool = False) -> None:
    """Save the scan as a negative (no inversion, no levels).

    .tif/.tiff -> 16-bit linear data exactly as scanned.
    .png/.jpg  -> 8-bit, gamma 2.2 encoded (the same as the raw-negative
                  preview; linear 8-bit would crush the shadows).
    Rotate/mirror are applied in all cases (lossless)."""
    lower = path.lower()
    if lower.endswith((".tif", ".tiff")):
        write_tiff(path, orient(img, rotate, mirror), dpi)
        return
    from PIL import Image
    im = Image.fromarray(raw_preview_8bit(img, rotate, mirror))
    if lower.endswith((".jpg", ".jpeg")):
        im.save(path, quality=95, dpi=(dpi, dpi), subsampling=0)
    else:
        im.save(path, dpi=(dpi, dpi))


def save_image(path: str, x: np.ndarray, bits: int, dpi: int) -> None:
    """Save a processed float image (0..1)."""
    lower = path.lower()
    if lower.endswith((".tif", ".tiff")):
        write_tiff(path, quantize(x, bits), dpi)
        return
    from PIL import Image
    im = Image.fromarray(quantize(x, 8))
    if lower.endswith((".jpg", ".jpeg")):
        im.save(path, quality=95, dpi=(dpi, dpi), subsampling=0)
    else:
        im.save(path, dpi=(dpi, dpi))
