"""Read-only probe: identify the scanner and dump its capabilities.

Sends only INQUIRY, TEST UNIT READY, READ SCANNER ATTRIBUTES and READ SYSTEM
STATUS -- nothing that moves the mechanism or starts a scan.
"""
import sys

from . import protocol as P
from .sg import SgDevice, find_scanners, CheckCondition, DeviceBusy


def probe(path: str | None = None, extra_sources: bool = False) -> int:
    if path is None:
        found = find_scanners()
        if not found:
            print("No scanner found. Run: python -m artixscan diagnose")
            return 1
        path = found[0].path
    print(f"Opening {path}")
    with SgDevice(path) as dev:
        head = dev.command(P.cdb_inquiry(5), data_in_len=5)
        n = head[4] + 5
        inq = P.Inquiry.parse(dev.command(P.cdb_inquiry(n), data_in_len=n))
        print(f"INQUIRY: vendor='{inq.vendor}' model='{inq.model}' "
              f"rev='{inq.revision}' model code=0x{inq.model_code:02x} "
              f"type={inq.device_type} scsi={inq.scsi_version}")
        print(f"  raw: {inq.raw.hex(' ')}")
        try:
            dev.command(P.cdb_test_unit_ready())
            print("TEST UNIT READY: ok")
        except (CheckCondition, DeviceBusy) as e:
            print(f"TEST UNIT READY: {e}")
        attrs = P.Attributes.parse(
            dev.command(P.cdb_read_attributes(P.SRC_FLATBED), data_in_len=40))
        print("ATTRIBUTES (source 0):")
        for k, v in attrs.summary().items():
            print(f"  {k:20s} {v}")
        print(f"  raw: {attrs.raw.hex(' ')}")
        for bit, src in ((0x02, P.SRC_TMA), (0x40, P.SRC_STRIPE),
                         (0x80, P.SRC_SLIDE), (0x01, P.SRC_ADF)):
            # WARNING: on the 120tf (fw 1.60) these queries hang until the
            # SCSI timeout, so they are opt-in.
            if extra_sources and attrs.option_device & bit:
                try:
                    a = P.Attributes.parse(dev.command(
                        P.cdb_read_attributes(src), data_in_len=40))
                    print(f"ATTRIBUTES ({P.SOURCE_NAMES[src]}): "
                          f"{a.summary()['scan area (mm)']} mm, "
                          f"format {a.summary()['data format']}")
                    print(f"  raw: {a.raw.hex(' ')}")
                except CheckCondition as e:
                    print(f"ATTRIBUTES ({P.SOURCE_NAMES[src]}): {e}")
        st = P.SystemStatus.parse(
            dev.command(P.cdb_read_system_status(), data_in_len=9))
        print(f"SYSTEM STATUS: raw {bytes(st.raw).hex(' ')} "
              f"flamp={st.flamp} tlamp={st.tlamp} ready={st.ready}")
    return 0


if __name__ == "__main__":
    sys.exit(probe(sys.argv[1] if len(sys.argv) > 1 else None))
