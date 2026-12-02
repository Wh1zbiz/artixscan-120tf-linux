"""Linux SCSI-generic (SG_IO) transport.

The ArtixScan 120tf speaks SCSI.  Over FireWire the kernel's SBP-2 driver
(firewire-sbp2) tunnels those SCSI commands across the 1394 bus and exposes
the scanner as a generic SCSI device, /dev/sgN.  This module sends raw
command blocks to such a device with the SG_IO ioctl -- no SANE, no kernel
module of our own, just the standard Linux interface.
"""

from __future__ import annotations

import ctypes
import errno
import fcntl
import glob
import os
from dataclasses import dataclass

SG_IO = 0x2285
SG_DXFER_NONE = -1
SG_DXFER_TO_DEV = -2
SG_DXFER_FROM_DEV = -3

SCSI_STATUS_GOOD = 0x00
SCSI_STATUS_CHECK_CONDITION = 0x02
SCSI_STATUS_BUSY = 0x08

SCSI_TYPE_SCANNER = 6


class SgIoHdr(ctypes.Structure):
    _fields_ = [
        ("interface_id", ctypes.c_int),
        ("dxfer_direction", ctypes.c_int),
        ("cmd_len", ctypes.c_ubyte),
        ("mx_sb_len", ctypes.c_ubyte),
        ("iovec_count", ctypes.c_ushort),
        ("dxfer_len", ctypes.c_uint),
        ("dxferp", ctypes.c_void_p),
        ("cmdp", ctypes.c_void_p),
        ("sbp", ctypes.c_void_p),
        ("timeout", ctypes.c_uint),
        ("flags", ctypes.c_uint),
        ("pack_id", ctypes.c_int),
        ("usr_ptr", ctypes.c_void_p),
        ("status", ctypes.c_ubyte),
        ("masked_status", ctypes.c_ubyte),
        ("msg_status", ctypes.c_ubyte),
        ("sb_len_wr", ctypes.c_ubyte),
        ("host_status", ctypes.c_ushort),
        ("driver_status", ctypes.c_ushort),
        ("resid", ctypes.c_int),
        ("duration", ctypes.c_uint),
        ("info", ctypes.c_uint),
    ]


class TransportError(IOError):
    """The command never completed at the SCSI level (host/driver error)."""


class CheckCondition(IOError):
    """The device answered CHECK CONDITION; carries the decoded sense data."""

    def __init__(self, sense: bytes, cdb: bytes):
        self.sense = bytes(sense)
        self.cdb = bytes(cdb)
        self.key = sense[2] & 0x0F if len(sense) > 2 else 0
        self.asc = sense[12] if len(sense) > 12 else 0
        self.ascq = sense[13] if len(sense) > 13 else 0
        super().__init__(
            f"SCSI check condition for opcode 0x{cdb[0]:02x}: "
            f"key=0x{self.key:x} asc=0x{self.asc:02x} ascq=0x{self.ascq:02x}"
            f" ({describe_sense(self.key, self.asc, self.ascq)})"
        )


class DeviceBusy(IOError):
    pass


_SENSE_TEXT = {
    (0x4A, 0x00): "command phase error",
    (0x2C, 0x00): "command sequence error",
    (0x4B, 0x00): "data phase error",
    (0x40, 0x81): "CPU error",
    (0x40, 0x82): "SRAM error",
    (0x40, 0x84): "DRAM error",
    (0x40, 0x88): "DC offset error",
    (0x40, 0x90): "gain error",
    (0x40, 0xA0): "positioning error",
    (0x00, 0x05): "end of data",
    (0x2C, 0x02): "invalid combination of windows",
    (0x20, 0x00): "invalid command opcode",
    (0x24, 0x00): "invalid field in CDB",
    (0x26, 0x00): "invalid field in parameter list",
    (0x60, 0x00): "lamp failure",
    (0x53, 0x00): "no media / jam",
    (0x54, 0x00): "media bumping",
    (0x55, 0x00): "scan job stopped or cancelled",
    (0x3A, 0x00): "media (film holder) not present",
    (0x3A, 0x01): "door not closed",
    (0x1A, 0x00): "parameter list length error",
    (0x26, 0x02): "parameter value invalid",
    (0x80, 0x00): "target aborted scan",
    (0x96, 0x08): "FireWire device busy",
}


def describe_sense(key: int, asc: int, ascq: int) -> str:
    if key == 0:
        return "no sense"
    return _SENSE_TEXT.get((asc, ascq), "unknown condition")


class SgDevice:
    """An open /dev/sgN handle that executes SCSI commands."""

    def __init__(self, path: str, timeout_ms: int = 120_000):
        self.path = path
        self.timeout_ms = timeout_ms
        try:
            self.fd = os.open(path, os.O_RDWR | os.O_NONBLOCK)
        except PermissionError as exc:
            raise PermissionError(
                f"Permission denied opening {path}. Install the udev rule "
                f"(see install-udev.sh) or add yourself to the group that owns "
                f"the device."
            ) from exc
        # Blocking mode for SG_IO.
        flags = fcntl.fcntl(self.fd, fcntl.F_GETFL)
        fcntl.fcntl(self.fd, fcntl.F_SETFL, flags & ~os.O_NONBLOCK)

    def close(self) -> None:
        if self.fd >= 0:
            os.close(self.fd)
            self.fd = -1

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def command(self, cdb: bytes, data_out: bytes | None = None,
                data_in_len: int = 0, timeout_ms: int | None = None) -> bytes:
        """Run one SCSI command. Returns the bytes read (may be short)."""
        cdb_buf = ctypes.create_string_buffer(bytes(cdb), len(cdb))
        sense_buf = ctypes.create_string_buffer(64)
        hdr = SgIoHdr()
        hdr.interface_id = ord("S")
        hdr.cmd_len = len(cdb)
        hdr.cmdp = ctypes.cast(cdb_buf, ctypes.c_void_p)
        hdr.mx_sb_len = len(sense_buf)
        hdr.sbp = ctypes.cast(sense_buf, ctypes.c_void_p)
        hdr.timeout = timeout_ms if timeout_ms is not None else self.timeout_ms

        data_buf = None
        if data_out:
            data_buf = ctypes.create_string_buffer(bytes(data_out), len(data_out))
            hdr.dxfer_direction = SG_DXFER_TO_DEV
            hdr.dxfer_len = len(data_out)
            hdr.dxferp = ctypes.cast(data_buf, ctypes.c_void_p)
        elif data_in_len > 0:
            data_buf = ctypes.create_string_buffer(data_in_len)
            hdr.dxfer_direction = SG_DXFER_FROM_DEV
            hdr.dxfer_len = data_in_len
            hdr.dxferp = ctypes.cast(data_buf, ctypes.c_void_p)
        else:
            hdr.dxfer_direction = SG_DXFER_NONE

        try:
            fcntl.ioctl(self.fd, SG_IO, hdr)
        except OSError as exc:
            if exc.errno == errno.EINVAL and data_in_len > 0:
                raise TransportError(
                    f"SG_IO rejected a {data_in_len}-byte transfer (EINVAL); "
                    f"the transfer is probably larger than the FireWire "
                    f"adapter allows. Lower the transfer size."
                ) from exc
            raise TransportError(f"SG_IO ioctl failed: {exc}") from exc

        if hdr.status == SCSI_STATUS_CHECK_CONDITION or (
            hdr.sb_len_wr and hdr.masked_status
        ):
            sense = sense_buf.raw[: hdr.sb_len_wr]
            err = CheckCondition(sense, cdb)
            if err.key == 0:
                pass  # "no sense" -> treat as success
            elif (err.asc, err.ascq) == (0x96, 0x08):
                raise DeviceBusy(str(err))
            else:
                raise err
        elif hdr.status == SCSI_STATUS_BUSY:
            raise DeviceBusy("device reported BUSY status")
        elif hdr.status != SCSI_STATUS_GOOD:
            raise TransportError(f"SCSI status 0x{hdr.status:02x}")

        if hdr.host_status or (hdr.driver_status & ~0x08):
            raise TransportError(
                f"host_status=0x{hdr.host_status:x} "
                f"driver_status=0x{hdr.driver_status:x}"
            )

        if data_in_len > 0 and data_buf is not None:
            got = data_in_len - max(hdr.resid, 0)
            return data_buf.raw[:got]
        return b""


# ---------------------------------------------------------------------------
# Discovery / diagnostics
# ---------------------------------------------------------------------------

def _read(path: str) -> str:
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return ""


@dataclass
class SgInfo:
    path: str
    scsi_type: int
    vendor: str
    model: str
    rev: str
    via_firewire: bool

    @property
    def is_microtek_scanner(self) -> bool:
        v = self.vendor.upper()
        return self.scsi_type == SCSI_TYPE_SCANNER and (
            v.startswith("MICROTEK") or v == "" or v.startswith("ARTIX")
            or self.model.upper().startswith("ARTIX")
        )


def list_sg_devices() -> list[SgInfo]:
    out = []
    for d in sorted(glob.glob("/sys/class/scsi_generic/sg*")):
        name = os.path.basename(d)
        dev = os.path.join(d, "device")
        t = _read(os.path.join(dev, "type"))
        real = os.path.realpath(dev)
        out.append(SgInfo(
            path=f"/dev/{name}",
            scsi_type=int(t) if t.isdigit() else -1,
            vendor=_read(os.path.join(dev, "vendor")),
            model=_read(os.path.join(dev, "model")),
            rev=_read(os.path.join(dev, "rev")),
            via_firewire="fw" in real or "firewire" in real,
        ))
    return out


def find_scanners() -> list[SgInfo]:
    return [s for s in list_sg_devices() if s.scsi_type == SCSI_TYPE_SCANNER]


@dataclass
class FwNode:
    name: str
    vendor_name: str
    model_name: str
    vendor: str
    guid: str
    is_local: bool
    sbp2_units: list[str]


def list_firewire_nodes() -> list[FwNode]:
    nodes = []
    base = "/sys/bus/firewire/devices"
    for d in sorted(glob.glob(os.path.join(base, "fw*"))):
        name = os.path.basename(d)
        if "." in name:
            continue  # unit directories are handled below
        units = []
        for u in sorted(glob.glob(d + ".*")):
            spec = _read(os.path.join(u, "specifier_id"))
            ver = _read(os.path.join(u, "version"))
            if spec.lower() == "0x00609e":  # SBP-2 (ANSI NCITS)
                units.append(f"{os.path.basename(u)} (SBP-2, version {ver})")
            else:
                units.append(f"{os.path.basename(u)} (spec {spec}, ver {ver})")
        nodes.append(FwNode(
            name=name,
            vendor_name=_read(os.path.join(d, "vendor_name")),
            model_name=_read(os.path.join(d, "model_name")),
            vendor=_read(os.path.join(d, "vendor")),
            guid=_read(os.path.join(d, "guid")),
            is_local=_read(os.path.join(d, "is_local")) == "1"
            or _read(os.path.join(d, "vendor_name")) == "Linux Firewire",
            sbp2_units=units,
        ))
    return nodes


def module_loaded(name: str) -> bool:
    return os.path.isdir(f"/sys/module/{name.replace('-', '_')}")


def diagnose() -> list[str]:
    """Human-readable checklist explaining why a scanner may not be visible."""
    lines = []
    have_ohci = module_loaded("firewire_ohci")
    lines.append(("OK  " if have_ohci else "--  ") +
                 "FireWire host controller driver (firewire-ohci) "
                 + ("loaded" if have_ohci else "NOT loaded"))
    nodes = list_firewire_nodes()
    remote = [n for n in nodes if not n.is_local]
    if not nodes:
        lines.append("--  No FireWire controller found on this computer.")
    elif not remote:
        lines.append("--  No device on the FireWire bus except this computer. "
                     "Is the scanner powered on (wait for the light to stop "
                     "blinking) and is the cable plugged in?")
    for n in remote:
        lines.append(f"OK  FireWire node {n.name}: {n.vendor_name or n.vendor} "
                     f"{n.model_name} guid={n.guid}")
        for u in n.sbp2_units:
            lines.append(f"      unit {u}")
    have_sbp2 = module_loaded("firewire_sbp2")
    lines.append(("OK  " if have_sbp2 else "--  ") +
                 "SCSI-over-FireWire driver (firewire-sbp2) "
                 + ("loaded" if have_sbp2 else
                    "not loaded (normally auto-loaded when the scanner "
                    "appears; try: sudo modprobe firewire-sbp2)"))
    have_sg = module_loaded("sg") or bool(glob.glob("/sys/class/scsi_generic/*"))
    lines.append(("OK  " if have_sg else "--  ") +
                 "SCSI generic driver (sg) "
                 + ("available" if have_sg else
                    "not loaded (try: sudo modprobe sg)"))
    scanners = find_scanners()
    if not scanners:
        lines.append("--  No SCSI scanner device (/dev/sgN of type 6) found.")
    for s in scanners:
        ok = os.access(s.path, os.R_OK | os.W_OK)
        lines.append(f"OK  Scanner {s.path}: '{s.vendor} {s.model}' rev {s.rev}"
                     + ("" if ok else
                        "  <-- no read/write permission; run install-udev.sh"))
    return lines
