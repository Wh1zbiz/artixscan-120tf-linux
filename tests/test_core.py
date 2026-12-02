"""Offline tests: run with  python -m pytest tests  (or python tests/test_core.py)"""
import os
import sys
import tempfile

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from artixscan import imaging, protocol as P  # noqa: E402
from artixscan.gui import display_to_raw, format_frames, parse_frames  # noqa: E402
from artixscan.simulator import FakeScanner  # noqa: E402
from artixscan.scanner import ScanSettings  # noqa: E402

# Attributes block captured from the real ArtixScan 120tf (fw 1.60)
REAL_ATTRS = bytes.fromhex(
    "d9 19 16 0f a0 0f a0 22 c2 37 5d 0f a0 8d 22 c2 40 00 ce 00 00 00 00 00"
    " 00 01 4f 01 40 94 01 00 01 00 01 00 00 00 00 10".replace(" ", ""))


def test_attributes_parse():
    a = P.Attributes.parse(REAL_ATTRS)
    assert a.data_format == P.FMT_CHUNKY and a.onepass and a.color
    assert a.opt_resolution == 4000 and a.max_xres == 4000
    assert (a.geo_width, a.geo_height) == (8898, 14173)
    assert a.depths == [8, 16]
    assert a.lut() == (16384, 2)
    assert a.right_to_left and not a.new_image_status


def test_display_to_raw_matches_orient():
    raw = np.arange(5 * 7).reshape(5, 7)   # h=5, w=7
    for rot in range(4):
        for mirror in (False, True):
            disp = imaging.orient(raw, rot, mirror)
            dh, dw = disp.shape
            for y in range(dh):
                for x in range(dw):
                    # pixel centre in display -> raw
                    rx, ry = display_to_raw(x + 0.5, y + 0.5, 7, 5, rot, mirror)
                    assert raw[int(ry), int(rx)] == disp[y, x], (rot, mirror)


def test_window_body_layout():
    w = P.Window(x_res=2400, y_res=2400, x=100, y=200, width=3000,
                 height=4000, depth=16)
    b = w.body()
    assert len(b) == 61
    assert b[2:4] == (2400).to_bytes(2, "big")
    assert b[6:10] == (100).to_bytes(4, "big")
    assert b[25] == P.MODE_COLOR and b[26] == 16
    assert P.set_window_payload(w)[:8] == bytes([0, 0, 0, 0, 0, 0, 0, 61])


def test_negative_pipeline_and_tiff():
    sc = FakeScanner()
    r = sc.scan(ScanSettings(resolution=150, depth=16))
    x = imaging.process(r.image, imaging.Processing(film=imaging.FILM_COLOR_NEG))
    assert x.dtype == np.float32 and x.min() >= 0 and x.max() <= 1
    # inside a frame the inverted image should have real tonal range
    assert x.std() > 0.1
    with tempfile.TemporaryDirectory() as d:
        for name, bits in (("a.tif", 16), ("b.tif", 8), ("c.png", 8),
                           ("d.jpg", 8)):
            imaging.save_image(os.path.join(d, name), x, bits, 150)
            assert os.path.getsize(os.path.join(d, name)) > 1000


def test_frame_ranges():
    assert parse_frames("1-3", 6) == [0, 1, 2]
    assert parse_frames("4-6", 6) == [3, 4, 5]
    assert parse_frames("1,3, 5", 6) == [0, 2, 4]
    assert parse_frames("2-4, 6", 6) == [1, 2, 3, 5]
    assert parse_frames("3-1", 6) == [0, 1, 2]
    assert parse_frames("", 6) == []
    assert parse_frames("0-2", 6) is None and parse_frames("5-7", 6) is None
    assert parse_frames("a", 6) is None and parse_frames("1-", 6) is None
    assert format_frames([0, 1, 2, 4]) == "1-3, 5"
    assert format_frames([3, 4, 5]) == "4-6"


if __name__ == "__main__":
    for k, f in list(globals().items()):
        if k.startswith("test_"):
            f()
            print("ok", k)
