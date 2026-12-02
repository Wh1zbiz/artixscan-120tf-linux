"""Microtek "MII" SCSI scanner protocol.

This is the command set used by Microtek's second-generation SCSI scanners
(ScanMaker 4/5/9600XL, ArtixScan 1010/2020/4000t, ArtixScan 120tf, ...).  The
Windows driver in swprotx_7000.exe installs these devices as "MIISCSI"
scanners.  Command layouts follow the SANE `microtek2` backend, which is the
public reference for this protocol.

The protocol is largely self-describing: READ SCANNER ATTRIBUTES tells us the
optical resolution, scan area, supported bit depths and -- importantly -- the
layout of the image data, so nothing here is hard-wired to a model code.
"""

from __future__ import annotations

import struct
import sys
from dataclasses import dataclass, field
from typing import Protocol


class Transport(Protocol):
    def command(self, cdb: bytes, data_out: bytes | None = None,
                data_in_len: int = 0, timeout_ms: int | None = None) -> bytes:
        ...


# Host byte order flag ("PC or Mac") used by several commands: 0 = little
# endian (PC), 1 = big endian (Mac).  The scanner returns 16-bit samples in
# the byte order we announce here.
PCORMAC = 0 if sys.byteorder == "little" else 1

# Media / scan source indices used by READ SCANNER ATTRIBUTES
SRC_FLATBED, SRC_ADF, SRC_TMA, SRC_SLIDE, SRC_STRIPE = 0, 1, 2, 3, 4
SOURCE_NAMES = {SRC_FLATBED: "Film (built-in)", SRC_ADF: "ADF",
                SRC_TMA: "Transparency adapter", SRC_SLIDE: "Slide",
                SRC_STRIPE: "Filmstrip"}
# ...and the codes used in byte 31 of SET WINDOW for the same sources.
WINDOW_MEDIA = {SRC_FLATBED: 0x00, SRC_ADF: 0x01, SRC_TMA: 0x02,
                SRC_STRIPE: 0x05, SRC_SLIDE: 0x06}

# Image composition codes for SET WINDOW
MODE_LINEART, MODE_HALFTONE, MODE_GRAY, MODE_COLOR = 0x00, 0x01, 0x02, 0x05

# Data formats from READ SCANNER ATTRIBUTES byte 0
FMT_CHUNKY = 1         # RGBRGBRGB...
FMT_LPLCONCAT = 2      # line: RRRR...GGGG...BBBB...
FMT_LPLSEGREG = 3      # each colour line is a separate tagged "frame"
FMT_9800 = 4           # treated like chunky
FMT_WORDCHUNKY = 5
FORMAT_NAMES = {FMT_CHUNKY: "chunky", FMT_LPLCONCAT: "line-concatenated",
                FMT_LPLSEGREG: "line-segregated", FMT_9800: "chunky (9800)",
                FMT_WORDCHUNKY: "word-chunky"}

DEPTH_10, DEPTH_12, DEPTH_16, DEPTH_14 = 0x02, 0x04, 0x08, 0x10


@dataclass
class Inquiry:
    device_type: int
    scsi_version: int
    vendor: str
    model: str
    revision: str
    model_code: int
    raw: bytes = b""

    @classmethod
    def parse(cls, r: bytes) -> "Inquiry":
        def s(a, b):
            return r[a:b].decode("ascii", "replace").rstrip(" \x00")
        return cls(
            device_type=r[0] & 0x1F,
            scsi_version=r[2] & 0x07,
            vendor=s(8, 16), model=s(16, 32), revision=s(32, 36),
            model_code=r[36] if len(r) > 36 else 0,
            raw=bytes(r),
        )


@dataclass
class Attributes:
    color: bool
    onepass: bool
    scanner_type: int
    data_format: int
    color_sequence: tuple[int, int, int]
    new_image_status: bool
    right_to_left: bool
    ccd_gap: int
    max_xres: int
    max_yres: int
    geo_width: int      # in optical-resolution dots
    geo_height: int
    opt_resolution: int
    depth_bits: int
    scanmodes: int
    ccd_pixels: int
    lut_cap: int
    option_device: int
    calib_white: int
    calib_space: int
    nlens: int
    nwindows: int
    shtrnsferequ: int
    balance: tuple[int, int, int]
    raw: bytes = b""

    @classmethod
    def parse(cls, r: bytes) -> "Attributes":
        r = bytes(r) + bytes(max(0, 40 - len(r)))
        be16 = lambda o: (r[o] << 8) | r[o + 1]
        be32 = lambda o: struct.unpack(">I", r[o:o + 4])[0]
        return cls(
            color=bool(r[0] & 0x80),
            onepass=bool(r[0] & 0x40),
            scanner_type=(r[0] >> 4) & 0x03,
            data_format=r[0] & 0x07,
            color_sequence=((r[1] >> 6) & 3, (r[1] >> 4) & 3, (r[1] >> 2) & 3),
            new_image_status=bool(r[1] & 0x02),
            right_to_left=bool(r[1] & 0x01),
            ccd_gap=r[2],
            max_xres=be16(3), max_yres=be16(5),
            geo_width=be16(7), geo_height=be16(9),
            opt_resolution=be16(11),
            depth_bits=(r[13] >> 4) & 0x0F,
            scanmodes=r[13] & 0x0F,
            ccd_pixels=be16(14),
            lut_cap=r[16],
            option_device=r[18] & 0xF3,
            calib_white=be32(19), calib_space=be32(23),
            nlens=r[27], nwindows=r[28],
            shtrnsferequ=(r[29] >> 2) & 0x3F,
            balance=(be16(30), be16(32), be16(34)),
            raw=r,
        )

    # -- derived -----------------------------------------------------------
    @property
    def depths(self) -> list[int]:
        d = [8]
        if self.depth_bits & DEPTH_10:
            d.append(10)
        if self.depth_bits & DEPTH_12:
            d.append(12)
        if self.depth_bits & DEPTH_14:
            d.append(14)
        if self.depth_bits & DEPTH_16:
            d.append(16)
        return d

    @property
    def max_depth(self) -> int:
        return self.depths[-1]

    @property
    def max_frames(self) -> int:
        """Frames in the loaded holder (48-byte holder attributes only)."""
        return self.raw[46] if len(self.raw) > 46 and self.raw[46] else 1

    @property
    def has_color(self) -> bool:
        return bool(self.scanmodes & 0x08)

    @property
    def has_gray(self) -> bool:
        return bool(self.scanmodes & 0x04)

    @property
    def width_mm(self) -> float:
        return self.geo_width / self.opt_resolution * 25.4

    @property
    def height_mm(self) -> float:
        return self.geo_height / self.opt_resolution * 25.4

    def lut(self) -> tuple[int, int]:
        """(entries, bytes per entry) of the largest gamma table supported."""
        size, entry = 4096, 2
        for bit, s, e in ((0x01, 256, 1), (0x02, 1024, 1), (0x04, 1024, 2),
                          (0x08, 4096, 1), (0x10, 4096, 2), (0x20, 65536, 2),
                          (0x40, 16384, 2)):
            if self.lut_cap & bit:
                size, entry = s, e
        return size, entry

    def summary(self) -> dict:
        lut = self.lut()
        return {
            "type": {1: "flatbed", 2: "sheet-fed", 3: "transparency"}.get(
                self.scanner_type, str(self.scanner_type)),
            "colour": self.color, "one-pass": self.onepass,
            "data format": FORMAT_NAMES.get(self.data_format,
                                            str(self.data_format)),
            "colour sequence": "".join("RGB?"[c] for c in self.color_sequence),
            "new image status": self.new_image_status,
            "right to left": self.right_to_left,
            "CCD line gap": self.ccd_gap,
            "optical resolution": self.opt_resolution,
            "max resolution": f"{self.max_xres} x {self.max_yres}",
            "scan area (dots)": f"{self.geo_width} x {self.geo_height}",
            "scan area (mm)": f"{self.width_mm:.1f} x {self.height_mm:.1f}",
            "bit depths": self.depths,
            "modes": ", ".join(n for b, n in ((8, "colour"), (4, "grey"),
                                              (2, "halftone"), (1, "lineart"))
                               if self.scanmodes & b),
            "CCD pixels": self.ccd_pixels,
            "gamma table": f"{lut[0]} x {lut[1]} byte(s) (cap 0x{self.lut_cap:02x})",
            "option devices": f"0x{self.option_device:02x}",
            "lenses": self.nlens, "windows": self.nwindows,
            "colour balance": self.balance,
        }


@dataclass
class SystemStatus:
    raw: bytearray

    @classmethod
    def parse(cls, r: bytes) -> "SystemStatus":
        return cls(bytearray(r) + bytearray(max(0, 9 - len(r))))

    @property
    def flamp(self) -> bool:
        return bool(self.raw[0] & 0x01)

    @property
    def tlamp(self) -> bool:
        return bool(self.raw[0] & 0x02)

    @property
    def ready(self) -> bool:
        return bool(self.raw[1] & 0x03)

    @property
    def tma_connected(self) -> bool:
        return bool(self.raw[5] & 0x04)

    @property
    def lamp_time_remaining(self) -> int:
        return self.raw[4] & 0x7F

    def for_send(self, *, flamp: bool, tlamp: bool, no_backtrack: bool,
                 lamp_off_minutes: int = 10) -> bytes:
        """Build the SEND SYSTEM STATUS payload the way SANE does: keep the
        writable bits, set lamps and the auto-lamp-off timer."""
        r = self.raw
        d = bytearray(9)
        d[0] = r[0] & 0x04                          # ncalib (kept)
        d[0] |= 0x08 if no_backtrack else 0
        d[0] |= 0x02 if tlamp else 0
        d[0] |= 0x01 if flamp else 0
        d[1] = r[1] & (0x04 | 0x02 | 0x01)          # rdyman, trdy, frdy
        d[2] = r[2] & 0xFF
        d[3] = r[3]
        d[4] = 0x80 | (lamp_off_minutes & 0x7F)       # auto lamp off
        d[5] = r[5] & 0x07
        d[6] = r[6] & 0x07
        return bytes(d)


@dataclass
class Window:
    """Parameters for SET WINDOW.  Positions/sizes are in optical dots."""
    x_res: int
    y_res: int
    x: int
    y: int
    width: int
    height: int
    mode: int = MODE_COLOR
    depth: int = 8
    media: int = 0
    preview: bool = False
    rawdat: bool = False
    stay: bool = False
    brightness: int = 128
    contrast: int = 128
    exposure: int = 0
    shadow: int = 0
    midtone: int = 128
    highlight: int = 255
    threshold: int = 128
    exposure_rgb: tuple[int, int, int] | None = None
    frame: int = 0          # frame within the holder, 0-based (120tf)

    def body(self) -> bytes:
        b = bytearray(61)
        b[0] = 0  # window id
        # Byte 1 (reserved in SANE) selects the frame of the loaded film
        # holder; the firmware moves the sled to it (from SME932.dll).
        b[1] = self.frame & 0xFF
        struct.pack_into(">HHIIII", b, 2, self.x_res, self.y_res, self.x,
                         self.y, self.width, self.height)
        b[22] = self.brightness
        b[23] = self.threshold
        b[24] = self.contrast
        b[25] = self.mode & 0x0F
        b[26] = self.depth
        b[27] = self.exposure
        b[29] |= 0x80  # RIF
        b[30] = 0      # lens
        if self.stay:
            b[31] |= 0x40
        if self.rawdat:
            b[31] |= 0x20
        if self.preview:
            b[31] |= 0x08          # fast scan
        else:
            b[31] |= 0x10          # quality scan
        b[31] |= self.media & 0x07
        b[40], b[41], b[42] = self.shadow, self.midtone, self.highlight
        exp = self.exposure_rgb or (self.exposure,) * 3
        for i, off in enumerate((43, 49, 55)):
            b[off] = self.brightness
            b[off + 1] = self.contrast
            b[off + 2] = exp[i]
            b[off + 3] = self.shadow
            b[off + 4] = self.midtone
            b[off + 5] = self.highlight
        return bytes(b)


@dataclass
class ImageInfo:
    pixels_per_line: int
    bytes_per_line: int
    lines: int
    remaining_bytes: int

    @classmethod
    def parse(cls, r: bytes) -> "ImageInfo":
        r = bytes(r) + bytes(max(0, 16 - len(r)))
        return cls(*struct.unpack(">IIII", r[:16]))


# ---------------------------------------------------------------------------
# Command builders
# ---------------------------------------------------------------------------

def cdb_test_unit_ready() -> bytes:
    return bytes(6)


def cdb_inquiry(alloc: int) -> bytes:
    return bytes([0x12, 0, 0, 0, alloc & 0xFF, 0])


def cdb_read_attributes(source: int) -> bytes:
    c = bytearray([0x28, 0, 0x82, 0, 0, 0, 0, 0, 0x28, 0])
    c[5] |= source & 0x77
    return bytes(c)


def cdb_read_system_status() -> bytes:
    return bytes([0x28, 0, 0x81, 0, 0, 0, 0, 0, 0x09, 0])


def cdb_send_system_status() -> bytes:
    return bytes([0x2A, 0, 0x81, 0, 0, 0, 0, 0, 0x09, 0])


def cdb_set_window(n_windows: int = 1) -> bytes:
    length = 8 + 61 * n_windows
    return bytes([0x24, 0, 0, 0, 0, 0, (length >> 16) & 0xFF,
                  (length >> 8) & 0xFF, length & 0xFF, 0])


def set_window_payload(w: Window) -> bytes:
    header = bytearray(8)
    header[6], header[7] = 0, 61
    return bytes(header) + w.body()


def cdb_send_gamma(length: int, word: bool, color: int = 3) -> bytes:
    c = bytearray([0x2A, 0, 0x03, 0, 0, 0, 0, 0, 0, 0])
    c[5] |= (PCORMAC << 7) & 0x80
    c[5] |= (color << 5) & 0x60
    c[5] |= 1 if word else 0
    c[7], c[8] = (length >> 8) & 0xFF, length & 0xFF
    return bytes(c)


def cdb_read_image_info() -> bytes:
    return bytes([0x28, 0, 0x80, 0, 0, 0, 0, 0, 0x10, 0])


def cdb_read_image_status(new_status: bool, color: int = 0) -> bytes:
    c = bytearray([0x28, 0, 0x83, 0, 0, 0, 0, 0, 0, 0])
    c[4] |= (PCORMAC << 7) & 0x80
    c[4] |= (color << 5) & 0x60
    c[8] = 1 if new_status else 0
    return bytes(c)


def cdb_read_image(length: int, color: int = 0) -> bytes:
    c = bytearray([0x28, 0, 0, 0, 0, 0, 0, 0, 0, 0])
    c[4] |= (PCORMAC << 7) & 0x80
    c[4] |= (color << 5) & 0x60
    c[6], c[7], c[8] = (length >> 16) & 0xFF, (length >> 8) & 0xFF, length & 0xFF
    return bytes(c)


# ---------------------------------------------------------------------------
# Film holders (reverse-engineered from the Windows driver SME932.dll, the
# module for model code 0xE9 = ArtixScan 120tf)
# ---------------------------------------------------------------------------
#
# * The 120tf's system status is 12 bytes long (SANE uses 9).
# * Byte 6 & 7 of it is the loaded holder's code; 0 = no holder.  The holder
#   is only detected once the scanner has drawn it in (push it into the slot
#   until the auto-loader takes it).
# * READ SCANNER ATTRIBUTES with media = holder code and 48 bytes returns the
#   scan area for that holder (for the 35 mm strip holder: one frame,
#   30 x 38 mm).  SANE-style source codes (2, 4) make this command hang.
# * SET WINDOW byte 31 must carry the holder code as the media; the firmware
#   then positions the sled itself within the holder.  Sending media 0 with
#   a holder loaded and a window taller than 90 mm runs the sled off its
#   drive rack (it happened -- don't).

STATUS12_LEN = 12

HOLDER_NONE = 0
HOLDER_STRIP35 = 5          # verified on hardware
HOLDER_NAMES = {
    3: "120 / 6x9 film holder (unverified)",
    4: "35 mm slide holder (unverified)",
    5: "35 mm filmstrip holder",
    6: "holder code 6 (unknown)",
    7: "holder code 7 (unknown)",
}


def cdb_read_status12() -> bytes:
    return bytes([0x28, 0, 0x81, 0, 0, 0, 0, 0, STATUS12_LEN, 0])


def cdb_write_status12() -> bytes:
    return bytes([0x2A, 0, 0x81, 0, 0, 0, 0, 0, STATUS12_LEN, 0])


# Status byte 5 bits used by the Windows driver
STATUS5_EJECT = 0x08        # vAPSFilmEject: set it and write the status back


def cdb_read_holder_attributes(media: int, lens: int = 0) -> bytes:
    return bytes([0x28, 0, 0x82, 0, lens & 0xFF, media & 0x07, 0, 0, 0x30, 0])


def holder_code(status12: bytes) -> int:
    return status12[6] & 0x07 if len(status12) > 6 else 0


def parse_cdb_length24(cdb: bytes) -> int:
    return (cdb[6] << 16) | (cdb[7] << 8) | cdb[8]
