# artixscan: Microtek ArtixScan 120tf on modern Linux

A standalone Linux app and user-space driver for the **Microtek ArtixScan
120tf** film scanner (also sold as the **Polaroid SprintScan 120**), connected
over **FireWire**. It doesn't need SANE, Wine, a VM or any kernel module of its
own. It talks to the scanner directly with SCSI commands through the kernel's
standard FireWire (SBP-2) and SCSI-generic drivers.

> ## ⚠️ This project was written by an AI
>
> Nearly all of the code, the reverse engineering and this documentation were
> produced by **Claude (an AI model by Anthropic), working in Claude Code**.
> A human scanner owner directed the work, ran the hardware, listened to the
> mechanism, and decided what was safe to try.
>
> It is shared in case it helps someone else keep one of these scanners
> running. Please read it with that in mind:
> - It was developed and tested on **one** scanner (firmware 1.60) with **one**
>   film holder (the 6-frame 35 mm strip holder). Everything else is untested.
> - The protocol details were worked out from public SANE code, from
>   experiments, and from disassembling the vendor's Windows driver. They are
>   the best understanding available, not documentation from Microtek.
> - **One early experiment physically jammed the film holder.** No harm was
>   done, but read [Safety](#safety) before modifying anything that moves the
>   mechanism.

---

## What works

Tested on real hardware (ArtixScan 120tf, firmware 1.60, FireWire, Linux 7.x):

- Detecting the scanner, the loaded film holder, and the holder's frame count
- Scanning any frame of the **35 mm strip holder** (frames 1–6). The scanner
  moves the holder to the frame itself.
- 8- and 16-bit colour, up to 4000 dpi, chunky RGB
- **Raw linear 16-bit TIFF output** (the default) and gamma-encoded 8-bit
  PNG/JPEG. **All outputs are negatives**: you do the conversion in the
  software of your choice. Rotate and mirror are applied losslessly.
- On-screen **positive preview**: colour-negative inversion with orange-mask
  removal, B&W negative and slide modes, or the raw negative view
- **Single-frame** and **Batch** modes. Batch takes ranges such as
  `1-3`, `4-6` or `1,3,5`, can preview the whole batch with thumbnails, and
  gives each frame its own crop.
- **Live preview** while a scan is in progress
- Cancel during a scan, and **eject** the holder
- A sleep hook that keeps a flaky FireWire card working across suspend

Not tested: the 4-slide holder, the 120/6×9 holder (it needs per-format
position offsets that aren't implemented), and the SCSI interface. The code
may work over SCSI, since it is the same protocol, but nobody has tried it.

## Requirements

- Linux with a FireWire (IEEE 1394 OHCI) card and the standard drivers
  `firewire-ohci`, `firewire-sbp2` and `sg`. All mainstream kernels have
  these.
- Python ≥ 3.10 with `numpy`, `Pillow` and `PySide6`

## Setup

```sh
git clone <this repo> artixscan && cd artixscan
pip install numpy Pillow PySide6        # or your distro's packages
sudo ./install-udev.sh                  # lets your user open the scanner; loads `sg` at boot
./install-desktop.sh                    # optional: adds ArtixScan to your app menu
sudo ./install-sleep-hook.sh            # optional: see "FireWire card dies after suspend"
```

Turn the scanner on and wait until its light stops blinking. Then check that
it is visible:

```sh
./artixscan.sh diagnose
./artixscan.sh probe        # read-only identification
```

## Using it

```sh
./artixscan.sh                       # the GUI
./artixscan.sh gui --simulate        # the GUI with a simulated scanner (no hardware)
./artixscan.sh scan out.tif -r 4000 --frame 2 --rotate 1
./artixscan.sh eject
```

### GUI workflow

1. **Load the holder.** Push it into the feed slot until the scanner grabs it
   and draws it in. Just resting it in the mouth is **not** enough. Click
   **Check film holder**; it should report "35 mm filmstrip holder, 6 frames".
2. **Single frame tab:** pick a frame, then **Preview frame** and **Scan
   frame**.
   **Batch tab:** type the frames (`1-3`, `4-6`, `1,3,5`…) or tick them, then
   click **Preview batch**. Click the thumbnails under the preview to check
   each frame and drag a crop on any frame that needs one. Then click **Scan
   batch**.
3. For the 35 mm strip holder, click **⟲ 90°** once (no mirror) to get the
   picture upright.
4. **Positive** and **Raw negative** above the preview switch the view only.
   Saved files are always negatives.
5. **Eject film holder** when you're done.

Files are saved as `scan_0001.tif` and so on in the chosen folder. An existing
file is never overwritten.

### Output formats

| Format | Contents |
|---|---|
| Raw TIFF 16-bit (linear), the default | the scanner's linear data, untouched, with the orange mask |
| PNG / JPEG 8-bit (gamma 2.2) | the same negative, gamma-encoded so that 8 bits keep shadow detail |

Colour negatives look orange-red in raw form. That is the film's orange
mask, and it's expected. Convert them in darktable, RawTherapee, Negative Lab
Pro, Grain2Pixel and the like.

---

## How it works

```
GUI / CLI ─► artixscan.scanner ─► Microtek "MII" SCSI commands ─► /dev/sgN (SG_IO ioctl)
                                                                     │
                       firewire-sbp2 (SCSI over FireWire) ◄──────────┘
                       firewire-ohci (your FireWire card)
```

| Module | Role |
|---|---|
| `artixscan/sg.py` | SG_IO transport, sense decoding, device discovery, diagnostics |
| `artixscan/protocol.py` | MII command builders and parsers (inquiry, attributes, status, SET WINDOW, …) |
| `artixscan/scanner.py` | scan sequence, holder detection, frame selection, eject, abort, live rows |
| `artixscan/imaging.py` | negative inversion for the preview, orientation, a 48-bit TIFF writer |
| `artixscan/gui.py` | PySide6 application |
| `artixscan/simulator.py` | fake scanner for offline GUI testing |

### Why SANE doesn't work with this scanner

The Windows driver treats the 120tf as a Microtek **MII** SCSI scanner. That
is the command set the SANE `microtek2` backend implements, and the backend
was the starting reference here. But `microtek2` refuses this scanner
outright, because the 120tf reports vendor **`ARTIX`** (not `MICROTEK`) and
model code **`0xE9`**, which isn't in its list. Even with those checks
removed, several of the backend's assumptions break this scanner. The details
are below and in [docs/PROTOCOL.md](docs/PROTOCOL.md).

### Findings, in short

These are the main things that differ from what SANE would do. Each was
established on hardware, from the vendor driver, or both.

1. **Film holders.** The holder is detected from status byte 6 (on this model
   the status block is 12 bytes, not 9). Holder attributes are queried with
   that code as the media and a 48-byte length. The strip holder reports one
   frame (30 × 38 mm) and its frame count. **SET WINDOW must carry the
   holder code as the media, and the frame number in body byte 1.** The
   firmware then positions the holder itself.
2. **16-bit.** The scanner advertises 8 and 16 bit, but a window depth of 16
   returns scrambled data. Depth **14** (the real CCD depth, the "42-bit" of
   the manual, and what the Windows driver sends) returns clean 16-bit
   samples.
3. **Gamma table.** It must be the **identity, 0–16383**: 16384 16-bit
   entries per colour, sent separately. The scanner multiplies the result by
   4 itself, so a table already stretched to 0–65535 overflows, and the red
   channel wraps through the orange mask.
4. **No x mirroring.** The scanner sets the "right-to-left" attribute bit, but
   window x already matches image x. SANE's flip would scan the wrong side.
5. **Queries that hang.** Asking for attributes with SANE's source numbering
   (2, 4) hangs the scanner until the SCSI timeout.
6. **Eject** sets status byte 5 bit `0x08` and writes the 12-byte status
   back. **Abort** is READ IMAGE with a transfer length of 0.

## Safety

**Don't send scan windows the holder doesn't report.** During development a
scan was sent with media 0 (no holder) and a window taller than the 90 mm the
scanner reports. The firmware accepted it and pulled the holder until it ran
off its drive rack. The scanner made a grinding noise, and power had to be cut
and the holder pulled out by hand. No teeth were damaged. Even 100 mm was too
far.

The app now refuses to scan without a detected holder, and never requests an
area beyond what the holder reports. If you experiment with the protocol,
treat anything that moves the mechanism with care: stay near the power switch
and change things in small steps.

## Troubleshooting

**The scanner isn't found.** Run `./artixscan.sh diagnose`. It checks the
FireWire card, whether a device is on the bus, `firewire-sbp2`, `sg` and
permissions.

**The FireWire card dies after suspend.** Some cards (seen here with a VIA
VT6306) can't come back from D3cold. The kernel logs *"Unable to change power
state … device inaccessible"*, and the card's config space reads `ffff`. Fix
it by hand:

```sh
lspci -D | grep -i 1394                                     # find the card's address
sudo sh -c 'echo 1 > /sys/bus/pci/devices/<address>/remove; sleep 2; echo 1 > /sys/bus/pci/rescan'
```

Or install the sleep hook (`sudo ./install-sleep-hook.sh`). It removes the
card before suspend and rescans after resume. It matches the card by PCI ID;
edit `VENDOR`/`DEVICE` in `system/artixscan-firewire` for a different card.
This is not a Resizable BAR problem.

**The holder isn't detected.** Push it further in, until the scanner takes it
by itself.

**Permission denied on /dev/sgN.** Run `sudo ./install-udev.sh`.

## Tests

```sh
python3 tests/test_core.py
```

These run offline. They cover attribute parsing (against bytes captured from
the real scanner), SET WINDOW layout, preview-to-scanner coordinate mapping,
frame-range parsing, film processing and the TIFF writer. The GUI can be
tried without hardware using `--simulate`.

## Credits and legal

- The SANE `microtek2` backend (GPL) was used as a **reference** for the MII
  command layouts. No SANE code is included.
- Holder, frame, eject and gamma behaviour were found by analysing Microtek's
  Windows driver for interoperability. **No Microtek code, firmware or files
  are included or redistributed.**
- Microtek, ArtixScan and ScanWizard are trademarks of Microtek International.
  This project is not affiliated with or endorsed by Microtek.
- MIT licence (see `LICENSE`). Provided as is: you use it on your own
  hardware at your own risk.
