"""Find the Airspy HF+ in sysfs and reset it with USBDEVFS_RESET.

The device is 03eb:800c. Its USB serial string is "AIRSPYHF SN:<16 hex>",
the same number airspyhf_rx takes with `-s 0x...`.
"""

from __future__ import annotations

import fcntl
import logging
import os
import re

log = logging.getLogger("sdr.usb")

VID, PID = "03eb", "800c"
USBDEVFS_RESET = 0x5514  # _IO('U', 20)


def sysfs_root() -> str:
    return os.environ.get("MARINEWX_SYSFS_USB", "/sys/bus/usb/devices")


def devfs_root() -> str:
    return os.environ.get("MARINEWX_DEVFS_USB", "/dev/bus/usb")


def _read(path: str) -> str | None:
    try:
        with open(path, "r", encoding="ascii", errors="replace") as f:
            return f.read().strip()
    except OSError:
        return None


def find_devices(root: str | None = None) -> list[dict] | None:
    """Airspy HF devices in sysfs, or None when sysfs is not available."""
    root = root or sysfs_root()
    try:
        names = os.listdir(root)
    except OSError:
        return None
    out = []
    for n in sorted(names):
        d = os.path.join(root, n)
        if (_read(os.path.join(d, "idVendor")) or "").lower() != VID:
            continue
        if (_read(os.path.join(d, "idProduct")) or "").lower() != PID:
            continue
        serial_s = _read(os.path.join(d, "serial")) or ""
        m = re.search(r"SN:\s*([0-9A-Fa-f]{1,16})", serial_s)
        out.append({
            "sysfs": d,
            "busnum": int(_read(os.path.join(d, "busnum")) or 0),
            "devnum": int(_read(os.path.join(d, "devnum")) or 0),
            "serial": ("0x" + m.group(1).upper().zfill(16)) if m else None,
        })
    return out


def select(devices: list[dict], serial: str | None) -> dict | None:
    if not devices:
        return None
    if serial:
        for d in devices:
            if d["serial"] and d["serial"].upper() == serial.upper():
                return d
        return None
    return devices[0]


def reset(dev: dict) -> bool:
    """USBDEVFS_RESET on /dev/bus/usb/BBB/DDD. Needs write access to the node."""
    path = os.path.join(devfs_root(), f"{dev['busnum']:03d}", f"{dev['devnum']:03d}")
    try:
        fd = os.open(path, os.O_WRONLY)
    except OSError as e:
        log.warning("USB reset: cannot open %s: %s", path, e)
        return False
    try:
        fcntl.ioctl(fd, USBDEVFS_RESET, 0)
        log.warning("USB reset sent to %s (serial %s)", path, dev.get("serial"))
        return True
    except OSError as e:
        log.warning("USB reset of %s failed: %s", path, e)
        return False
    finally:
        os.close(fd)
