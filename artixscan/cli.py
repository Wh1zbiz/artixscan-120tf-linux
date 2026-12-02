"""Command-line interface:  python -m artixscan {gui,diagnose,probe,scan}"""

from __future__ import annotations

import argparse
import logging
import sys
import time

from . import imaging


def cmd_diagnose(args) -> int:
    from .sg import diagnose
    print("\n".join(diagnose()))
    return 0


def cmd_probe(args) -> int:
    from .probe import probe
    return probe(args.device, extra_sources=args.extra_sources)


def cmd_scan(args) -> int:
    from .scanner import Scanner, ScanSettings
    sc = Scanner.open(args.device)
    print(f"Scanner: {sc.description}")
    area = args.area
    s = ScanSettings(resolution=args.resolution, depth=16, color=True,
                     preview=args.fast, frame=args.frame - 1)
    if area:
        s.x_mm, s.y_mm, s.width_mm, s.height_mm = area
    last = [0.0]

    def progress(f, msg):
        if time.monotonic() - last[0] > 1 or f >= 1:
            print(f"\r{f:6.1%}  {msg:60s}", end="", flush=True)
            last[0] = time.monotonic()

    t = time.monotonic()
    res = sc.scan(s, progress=progress)
    print(f"\nScanned {res.image.shape[1]}x{res.image.shape[0]} px "
          f"in {time.monotonic() - t:.0f} s")
    imaging.save_negative(args.output, res.image, res.resolution,
                          args.rotate, args.mirror)
    print(f"Saved {args.output}")
    return 0


def cmd_eject(args) -> int:
    from .scanner import Scanner
    sc = Scanner.open(args.device)
    if not sc.holder:
        print("No film holder loaded.")
        return 0
    sc.eject()
    print("Ejected." if not sc.holder else "Eject sent, but the scanner still "
          "reports a holder.")
    return 0


def cmd_gui(args) -> int:
    from .gui import main
    return main(args)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="artixscan",
                                 description="Microtek ArtixScan 120tf scanner")
    ap.add_argument("-v", "--verbose", action="store_true")
    sub = ap.add_subparsers(dest="cmd")

    g = sub.add_parser("gui", help="graphical scanning app (default)")
    g.add_argument("--device")
    g.add_argument("--simulate", action="store_true",
                   help="use a simulated scanner (no hardware needed)")
    g.set_defaults(func=cmd_gui)

    d = sub.add_parser("diagnose", help="check FireWire / driver / permissions")
    d.set_defaults(func=cmd_diagnose)

    p = sub.add_parser("probe", help="identify the scanner (read-only)")
    p.add_argument("device", nargs="?")
    p.add_argument("--extra-sources", action="store_true",
                   help="also query optional sources (hangs on fw 1.60!)")
    p.set_defaults(func=cmd_probe)

    e = sub.add_parser("eject", help="eject the film holder")
    e.add_argument("device", nargs="?")
    e.set_defaults(func=cmd_eject)

    s = sub.add_parser("scan", help="scan to a file")
    s.add_argument("output", help="output file: .tif = 16-bit linear "
                   "negative, .png/.jpg = 8-bit gamma-encoded negative")
    s.add_argument("-d", "--device")
    s.add_argument("-r", "--resolution", type=int, default=2000)
    s.add_argument("--area", type=float, nargs=4,
                   metavar=("X", "Y", "W", "H"), help="scan area in mm")
    s.add_argument("--rotate", type=int, default=0,
                   help="quarter turns counter-clockwise")
    s.add_argument("--mirror", action="store_true")
    s.add_argument("--frame", type=int, default=1,
                   help="frame in the holder (1-based)")
    s.add_argument("--fast", action="store_true", help="fast/preview quality")
    s.set_defaults(func=cmd_scan)

    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.WARNING,
                        format="%(levelname)s %(message)s")
    if not getattr(args, "func", None):
        args = ap.parse_args(["gui"] + (argv or sys.argv[1:]))
    return args.func(args)
