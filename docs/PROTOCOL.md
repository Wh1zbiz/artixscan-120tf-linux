# ArtixScan 120tf: protocol notes

*Written by an AI (Claude), from SANE's `microtek2` backend, experiments on
one scanner, and analysis of Microtek's Windows driver. See the README
disclaimer.*

Status markers used below:

- **[HW]** verified on the real scanner (firmware 1.60, over FireWire)
- **[DRV]** read from the Windows driver; consistent with the hardware, but
  not exercised directly
- **[SANE]** from SANE `microtek2`, which this scanner otherwise follows

All multi-byte fields in command blocks and parameter lists are big-endian.
Image and gamma data are in the host byte order that the "PC or Mac" bit
announces; this project sends 0, meaning little-endian.

## 1. Transport

Over FireWire, the scanner is an SBP-2 unit (specifier `0x00609e`, version
`0x010483`). Linux's `firewire-sbp2` driver logs in to it and exposes a SCSI
device of type 6 (scanner). With the `sg` driver loaded, that device is
`/dev/sgN`. Every command here is a plain SCSI command sent through the
`SG_IO` ioctl. **[HW]**

- READ IMAGE transfers of 128 KiB work. Each request should be a whole
  number of lines. **[HW]**
- Sense key 5 with ASC/ASCQ `24/00` (invalid field in CDB) can appear once,
  left over after an aborted or timed-out command. Retrying works. **[HW]**
- Sense ASC/ASCQ `96/08` means "FireWire device busy". **[SANE]**

## 2. Identification

INQUIRY returns vendor **`ARTIX`**, product **`ArtixScan 120tf`**, revision
`1.60`, and byte 36 (the model code) = **`0xE9`**. **[HW]**

SANE `microtek2` rejects both the vendor string and the model code. The
Windows driver ships a dedicated module for model E9, named `SME932.dll`.

## 3. READ SCANNER ATTRIBUTES (`28 00 82 00 <lens> <media> 00 00 <len> 00`)

**Without a holder:** media 0, length 0x28 (40 bytes). **[HW]**

| Byte | Value | Meaning |
|---|---|---|
| 0 | `d9` | colour, one-pass, data format 1 = chunky |
| 1 | `19` | colour sequence RGB; "new image status" off; right-to-left bit **set (but don't flip x, see §6)** |
| 2 | `16` | CCD line gap 22 |
| 3–6 | `0fa0 0fa0` | max resolution 4000 × 4000 |
| 7–10 | `22c2 375d` | area 8898 × 14173 dots = 56.5 × 90 mm (the 6×9 gate) |
| 11–12 | `0fa0` | optical resolution 4000 |
| 13 | `8d` | depths: 16 (plus 8); modes: colour, grey, lineart |
| 16 | `40` | LUT capability: 16384 × 16-bit entries |
| 18 | `ce` | option devices `& 0xf3` = `0xc2` |

**With a holder:** media = **holder code** (see §4), length **0x30**
(48 bytes). **[HW]** for the strip holder (code 5):

- area **4724 × 5984 dots = 30.0 × 38.0 mm**: one frame
- byte 46 = **6**: the number of frames in the holder (the driver checks
  frame < this) **[DRV]**
- bytes 40–47 = `12 0c 11 12 01 11 06 0d`; the other bytes are undecoded

⚠️ Asking for attributes with SANE's source numbers (TMA = 2,
stripe = 4) with a 40-byte length **hangs the scanner** until the SCSI
timeout, whether or not a holder is loaded. **[HW]**

## 4. System status (12 bytes on this model)

- Read: `28 00 81 00 00 00 00 00 0c 00`
- Write: `2a 00 81 00 00 00 00 00 0c 00` + 12 bytes

SANE uses 9 bytes; this model's driver uses 12. **[DRV]** Reading 12 works.
**[HW]**

| Byte | Bits | Meaning |
|---|---|---|
| 0 | `0x01` / `0x02` | flatbed / transparency lamp **[SANE]** |
| 1 | `0x03` | ready **[SANE]** |
| 5 | `0x08` | **eject**: set and write back to eject the holder **[HW]** |
| 5 | `0x20` | "move" / film scroll, with byte 8 = 3 and byte 11 = target. The driver's FilmScroll does this, but ScanWizard never calls it for strips **[DRV]** |
| 6 | `& 0x07` | **holder code**: 0 none, 3 = 120 holder?, 4 = slide?, **5 = 35 mm strip [HW]**, 6/7 = ? |

A holder only reports as loaded once the scanner has **drawn it in itself**.
That happens when the holder is pushed far enough into the slot. A holder
just resting in the mouth reads as 0. **[HW]**

## 5. SET WINDOW (`24 … <len 24-bit> 00`, 8-byte header + 61-byte body)

The layout is SANE's, plus two fields that matter here.

| Body byte | Meaning |
|---|---|
| 0 | window id (0) |
| **1** | **frame index within the holder, 0-based**. The firmware moves the holder to it. SANE treats this byte as reserved. **[HW]** (frames 1 and 2) **[DRV]** |
| 2–5 | x, y resolution (dpi) |
| 6–21 | x, y, width, height in optical dots (4000 dpi), **relative to the frame** |
| 25 | mode: 5 colour, 2 grey |
| 26 | **depth: send 14 for 16-bit output**, 8 for 8-bit **[HW][DRV]** |
| 29 | `0x80` RIF |
| 30 | lens (0) |
| 31 | `0x10` quality or `0x08` fast; **low 3 bits = media = holder code** **[HW][DRV]** |

For the 120 holder (code 3), the driver also stores a film-format nibble in
byte 1 and adds per-format y offsets from tables. This is not implemented
here. **[DRV]**

⚠️ **With media 0 and a holder loaded, the firmware accepts windows taller
than the 90 mm area and drives the holder off its rack. Even 100 mm did this.
Always send the holder code.** **[HW]**

## 6. Geometry

- Window x equals image x. Do **not** apply SANE's right-to-left flip (doing
  so selects the opposite side of the gate). **[HW]**
- Strip-holder images need a 90° counter-clockwise rotation to be upright.
  No mirroring. **[HW]**
- READ IMAGE INFO (`28 00 80 … 10 00`) returns pixels per line, bytes per
  line, lines and remaining bytes. Lines are padded, for example 333 px of
  8-bit RGB → 1008 bytes per line. Use the reported bytes per line. **[HW]**

## 7. Gamma (SEND GAMMA, `2a 00 03 00 00 <flags> 00 <len 16-bit> 00`)

The LUT is 16384 entries × 16 bit, **one command per colour** (colour field
in byte 5, bits 5–6), with the "word" flag set. **The identity table,
`table[i] = i` (0–16383), is correct.** **[HW][DRV]** The scanner scales the
output ×4 to 16 bit. A table that already outputs 0–65535 overflows, and the
brightest channel (red, through the orange mask of a colour negative) wraps
around. **[HW]**

## 8. Scan sequence (as implemented)

1. Read the 12-byte status. Holder code = byte 6 & 7. Refuse to scan if it
   is 0.
2. Read the holder attributes (media = code, 48 bytes) to get the frame area
   and frame count.
3. TEST UNIT READY.
4. SEND GAMMA: identity, 3 × 32768 bytes.
5. SET WINDOW: media = code, frame = n, depth 14, within the frame area.
6. READ IMAGE INFO.
7. Old-style READ IMAGE STATUS (`28 00 83 …`), repeated while it reports busy.
8. READ IMAGE (`28 00 00 00 <flags> 00 <len 24-bit> 00`) in whole lines,
   until done. The data is little-endian 16-bit chunky RGB.
9. To abort: READ IMAGE with a length of 0. **[HW][DRV]** The holder stays
   loaded and the scanner is ready again.

## 9. How these facts were found

1. **SANE** `microtek2.c` gave the base command set. Probing with INQUIRY and
   attributes confirmed the MII protocol.
2. **The first scans** (empty gate) worked at 8 bit. 16-bit data was
   scrambled (wrong line stride, then calibration bands and noise). Trying
   depths showed that 14 gives clean data.
3. **Cropped scans** showed that SANE's x flip selects the wrong side. The
   gate-edge strip was the marker.
4. **With film loaded**, only 90 mm of the long strip holder was visible.
   Trying to reach further frames by enlarging the window jammed the holder.
5. **The Windows driver** (`SME932.dll`, the E9 module, and `APSScan.ds`)
   was unpacked with `unshield` and disassembled with `objdump`. Its exported
   `vAPS*` functions, its holder-status parsing, its SET WINDOW builder and
   its gamma upload gave the holder codes, the media and frame fields, the
   12-byte status, eject and the identity LUT. Each was then confirmed on the
   scanner with the user's consent, starting with read-only steps.
