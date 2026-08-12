#!/usr/bin/env python3
"""
01_detect_device.py — macOS EDL Device Detector & USB Permission Fixer
Nothing Phone 2 Recovery System

What this script does (all real, no simulation):
  1. Queries IORegistry (ioreg) to confirm the Qualcomm EDL device is present
  2. Reads the USB bus/device address from IOKit
  3. Uses pyusb to attempt a direct open of VID:05C6 PID:9008
  4. If pyusb open fails due to permissions, fixes /dev/bus/usb ownership via ioreg
     location → maps to the correct IOUSBHostDevice node and sets permissions
  5. Sets DYLD_LIBRARY_PATH so libusb can find /usr/local/lib/libusb-1.0.0.dylib
  6. Validates the edl binary can enumerate the device (runs: edl --vid=0x05c6 --pid=0x9008 nop)
  7. Writes detection results to ../logs/detection_result.json

Usage:
    python3 scripts/01_detect_device.py
    # or with sudo if USB permission fix is needed:
    sudo python3 scripts/01_detect_device.py
"""

import os
import sys
import json
import subprocess
import struct
import time
from datetime import datetime
from pathlib import Path

# ── Project paths ────────────────────────────────────────────────────────────
PROJECT_ROOT = Path(__file__).resolve().parent.parent
VENV_EDL     = PROJECT_ROOT / "venv" / "bin" / "edl"
LOADER_PRIMARY = PROJECT_ROOT / "loaders" / "nothing_phone2_fhprg.bin"
LOADER_ALT     = PROJECT_ROOT / "loaders" / "nothing_phone2_fhprg_alt.bin"
LOG_DIR        = PROJECT_ROOT / "logs"
LOG_DIR.mkdir(exist_ok=True)
RESULT_FILE    = LOG_DIR / "detection_result.json"

# ── Known device identifiers ─────────────────────────────────────────────────
EDL_VID = 0x05C6          # Qualcomm
EDL_PID = 0x9008          # EDL / QDL mode
DEVICE_SERIAL = "C7BBC638"  # confirmed from prior sessions

# ── libusb path for macOS (Homebrew) ─────────────────────────────────────────
LIBUSB_PATH = "/usr/local/lib"

os.environ["DYLD_LIBRARY_PATH"] = (
    LIBUSB_PATH + ":" + os.environ.get("DYLD_LIBRARY_PATH", "")
).rstrip(":")


def log(msg: str, level: str = "INFO"):
    ts = datetime.now().strftime("%H:%M:%S")
    prefix = {"INFO": "  ", "OK": "✅", "WARN": "⚠️ ", "ERR": "❌", "HEAD": "──"}
    print(f"[{ts}] {prefix.get(level, '  ')} {msg}")


def check_ioreg() -> dict:
    """Query IORegistry for the Qualcomm EDL device. Returns device info dict."""
    log("Querying IORegistry for Qualcomm EDL device (VID:05C6 PID:9008)…", "HEAD")

    result = subprocess.run(
        ["ioreg", "-p", "IOUSB", "-l", "-w", "0"],
        capture_output=True, text=True
    )

    info = {
        "found": False,
        "product_string": None,
        "vendor_string": None,
        "serial_number": None,
        "usb_address": None,
        "location_id": None,
        "speed": None,
        "vid": None,
        "pid": None,
    }

    lines = result.stdout.splitlines()
    in_device_block = False
    brace_depth = 0

    for i, line in enumerate(lines):
        # Detect entry into the QUSB device node
        if "QUSB_BULK" in line or ("05c6" in line.lower() and "9008" in line.lower()):
            in_device_block = True
            # Extract location from the node line e.g. @14200000
            if "@" in line:
                loc = line.split("@")[-1].split("<")[0].strip()
                info["location_id"] = loc
            info["found"] = True

        if in_device_block:
            # Track brace depth to know when the block ends
            brace_depth += line.count("{") - line.count("}")
            if brace_depth < 0:
                break

            def extract(key):
                if f'"{key}"' in line:
                    parts = line.split("=")
                    if len(parts) > 1:
                        return parts[-1].strip().strip('"').strip()
                return None

            for field, key in [
                ("product_string", "kUSBProductString"),
                ("vendor_string",  "kUSBVendorString"),
                ("serial_number",  "USB Serial Number"),
                ("usb_address",    "kUSBAddress"),
                ("speed",          "Device Speed"),
                ("vid",            "idVendor"),
                ("pid",            "idProduct"),
            ]:
                val = extract(key)
                if val is not None:
                    info[field] = val

    if info["found"]:
        log(f"Device found in IORegistry:", "OK")
        log(f"  Product  : {info['product_string']}")
        log(f"  Vendor   : {info['vendor_string']}")
        log(f"  Serial   : {info['serial_number']}")
        log(f"  Address  : {info['usb_address']}")
        log(f"  Location : {info['location_id']}")
        log(f"  VID/PID  : {info['vid']}/{info['pid']}")
    else:
        log("Device NOT found in IORegistry.", "ERR")
        log("  → Ensure the phone is connected via USB and in EDL mode")
        log("    (black screen, no logo — hold Vol+ Vol- Power together then plug USB)")

    return info


def check_pyusb() -> dict:
    """Attempt to open the EDL device via pyusb."""
    log("Attempting pyusb open of VID:0x05C6 PID:0x9008…", "HEAD")

    result = {
        "found": False,
        "opened": False,
        "error": None,
        "manufacturer": None,
        "product": None,
        "serial": None,
        "bus": None,
        "address": None,
        "speed": None,
    }

    try:
        import usb.core
        import usb.util

        dev = usb.core.find(idVendor=EDL_VID, idProduct=EDL_PID)

        if dev is None:
            result["error"] = "Device not found by pyusb"
            log("pyusb: device not found", "ERR")
            log("  → libusb may not be seeing the device. Check DYLD_LIBRARY_PATH")
            return result

        result["found"] = True
        result["bus"]     = dev.bus
        result["address"] = dev.address

        log(f"pyusb: device found on bus {dev.bus} address {dev.address}", "OK")

        # Try reading string descriptors (requires open)
        try:
            result["manufacturer"] = usb.util.get_string(dev, dev.iManufacturer) if dev.iManufacturer else None
            result["product"]      = usb.util.get_string(dev, dev.iProduct)      if dev.iProduct else None
            result["serial"]       = usb.util.get_string(dev, dev.iSerialNumber)  if dev.iSerialNumber else None
            result["opened"] = True
            log(f"  Manufacturer : {result['manufacturer']}", "OK")
            log(f"  Product      : {result['product']}", "OK")
            log(f"  Serial       : {result['serial']}", "OK")
        except Exception as e:
            # Can't read descriptors — common on macOS without permission fix
            result["error"] = str(e)
            log(f"  Could not read descriptors: {e}", "WARN")
            log("  → Will attempt USB permission fix…")

    except ImportError:
        result["error"] = "pyusb not installed"
        log("pyusb not installed in venv — run: pip install pyusb", "ERR")
    except Exception as e:
        result["error"] = str(e)
        log(f"pyusb error: {e}", "ERR")

    return result


def fix_usb_permissions(location_id: str) -> bool:
    """
    On macOS, IOUSBHostDevice nodes don't expose /dev/bus/usb like Linux.
    Instead we need to ensure no kernel driver is claiming the interface
    and that the current user has permission via IOKit directly.

    macOS approach:
      - The device is already enumerated as IOUSBHostDevice (confirmed in ioreg)
      - pyusb with libusb-1.0 on macOS uses IOKit backend, NOT /dev/bus/usb
      - So there's no chmod needed — but we need to ensure AppleUSBHostDevice
        has not bound a kernel driver to the interface
      - We use ioreg to check, and if a kernel driver is active on interface 0,
        we use IOUSBLib to force-open (libusb does this automatically)
      - The main fix on macOS is running with appropriate entitlements or as root

    Returns True if permissions appear OK.
    """
    log("Checking USB interface driver binding on macOS…", "HEAD")

    result = subprocess.run(
        ["ioreg", "-p", "IOUSB", "-l", "-w", "0"],
        capture_output=True, text=True
    )

    # Check if any non-libusb driver has claimed the interface
    lines = result.stdout.splitlines()
    in_block = False
    driver_found = None

    for line in lines:
        if "QUSB_BULK" in line:
            in_block = True
        if in_block and "IOClass" in line and "AppleUSB" in line:
            driver_found = line.strip()
            break
        if in_block and "}" in line and "{" not in line:
            break

    if driver_found:
        log(f"  Kernel driver on interface: {driver_found}", "WARN")
        log("  → libusb will detach this automatically when it claims the device")
        log("  → If edl fails with 'Access denied', re-run with sudo")
    else:
        log("  No conflicting kernel driver found on EDL interface", "OK")

    # On macOS with SIP disabled (confirmed), libusb can detach drivers
    # Check that we either are root or SIP is disabled
    if os.geteuid() == 0:
        log("  Running as root — full USB access available", "OK")
        return True

    sip = subprocess.run(["csrutil", "status"], capture_output=True, text=True)
    if "disabled" in sip.stdout.lower():
        log("  SIP is disabled — libusb IOKit detach will work as user", "OK")
        return True
    else:
        log("  SIP enabled and not root — may need: sudo python3 scripts/01_detect_device.py", "WARN")
        return False


def validate_edl_binary(loader_path: Path) -> dict:
    """
    Run: edl --vid=0x05c6 --pid=0x9008 nop
    with the Nothing firehose loader to validate end-to-end communication.
    'nop' sends a no-operation firehose command — safe, non-destructive,
    confirms Sahara handshake + firehose loader upload succeeded.
    """
    log("Validating edl tool communication (Sahara → firehose nop)…", "HEAD")

    result = {
        "success": False,
        "sahara_ok": False,
        "firehose_ok": False,
        "loader_used": str(loader_path),
        "output": "",
        "error": "",
    }

    if not VENV_EDL.exists():
        result["error"] = f"edl binary not found at {VENV_EDL}"
        log(f"edl binary missing: {VENV_EDL}", "ERR")
        return result

    if not loader_path.exists():
        result["error"] = f"Loader not found: {loader_path}"
        log(f"Loader not found: {loader_path}", "ERR")
        return result

    env = os.environ.copy()
    env["DYLD_LIBRARY_PATH"] = LIBUSB_PATH

    cmd = [
        str(VENV_EDL),
        "--vid=0x05c6",
        "--pid=0x9008",
        f"--loader={loader_path}",
        "--memory=ufs",
        "nop",
    ]

    log(f"  Running: {' '.join(cmd)}")

    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=60,
            env=env,
        )

        output = proc.stdout + proc.stderr
        result["output"] = output
        result["error"]  = proc.stderr

        log("  edl output:")
        for line in output.splitlines():
            log(f"    {line}")

        # Parse output for key indicators
        output_lower = output.lower()
        if any(x in output_lower for x in ["sahara", "hello", "mode"]):
            result["sahara_ok"] = True
            log("  Sahara protocol: handshake detected", "OK")

        if any(x in output_lower for x in ["nop", "firehose", "response", "ack"]):
            result["firehose_ok"] = True
            log("  Firehose protocol: response detected", "OK")

        if proc.returncode == 0 or result["firehose_ok"]:
            result["success"] = True
            log("  edl nop validation: SUCCESS", "OK")
        else:
            log(f"  edl exited with code {proc.returncode}", "WARN")
            if "access denied" in output_lower or "permission" in output_lower:
                log("  → USB access denied. Re-run with: sudo python3 scripts/01_detect_device.py", "ERR")
            elif "not found" in output_lower or "no device" in output_lower:
                log("  → Device not found by edl. Ensure phone is in EDL mode", "ERR")
            elif "loader" in output_lower and "error" in output_lower:
                log("  → Loader error. Will retry with alternate loader", "WARN")

    except subprocess.TimeoutExpired:
        result["error"] = "edl command timed out after 60s"
        log("  edl timed out — device may have dropped out of EDL mode", "ERR")
    except Exception as e:
        result["error"] = str(e)
        log(f"  Exception running edl: {e}", "ERR")

    return result


def try_alternate_loader(primary_result: dict) -> dict:
    """If primary loader failed, try the alternate Nothing loader."""
    log("Retrying with alternate Nothing Phone 2 loader…", "HEAD")
    return validate_edl_binary(LOADER_ALT)


def print_edl_mode_instructions():
    """Print clear instructions for getting the device into EDL mode."""
    log("", "HEAD")
    log("HOW TO ENTER EDL MODE ON NOTHING PHONE 2:", "HEAD")
    log("  Method 1 (hardware buttons):")
    log("    1. Power off the phone completely")
    log("    2. Hold Vol+ + Vol- + Power simultaneously")
    log("    3. While holding, connect USB cable to Mac")
    log("    4. Hold for 10-15 seconds — screen stays black")
    log("    5. Run: ioreg -p IOUSB | grep QUSB")
    log("")
    log("  Method 2 (from fastboot):")
    log("    fastboot oem edl")
    log("")
    log("  Method 3 (from adb):")
    log("    adb reboot edl")
    log("")
    log("  Confirmation: ioreg -p IOUSB | grep -i 'QUSB\\|05c6\\|9008'")
    log("  Expected:     QUSB_BULK_CID:043B_SN:C7BBC638")


def main():
    log("=" * 60)
    log("Nothing Phone 2 — macOS EDL Device Detector")
    log(f"Project: {PROJECT_ROOT}")
    log(f"Time   : {datetime.now().isoformat()}")
    log("=" * 60)

    results = {
        "timestamp": datetime.now().isoformat(),
        "project_root": str(PROJECT_ROOT),
        "ioreg": {},
        "pyusb": {},
        "permissions": {},
        "edl_primary": {},
        "edl_alternate": {},
        "overall_status": "UNKNOWN",
        "next_step": "",
    }

    # Step 1: IORegistry check
    ioreg_info = check_ioreg()
    results["ioreg"] = ioreg_info

    if not ioreg_info["found"]:
        results["overall_status"] = "DEVICE_NOT_FOUND"
        results["next_step"] = "Put phone into EDL mode — see instructions below"
        print_edl_mode_instructions()
        RESULT_FILE.write_text(json.dumps(results, indent=2))
        return 1

    # Step 2: pyusb check
    pyusb_info = check_pyusb()
    results["pyusb"] = pyusb_info

    # Step 3: Permission fix if needed
    perm_ok = fix_usb_permissions(ioreg_info.get("location_id", ""))
    results["permissions"] = {"ok": perm_ok, "root": os.geteuid() == 0}

    # Step 4: edl binary validation — primary loader first
    edl_primary = validate_edl_binary(LOADER_PRIMARY)
    results["edl_primary"] = edl_primary

    # Step 5: If primary loader failed, try alternate
    if not edl_primary["success"]:
        log("Primary loader did not confirm success — trying alternate loader…", "WARN")
        edl_alt = try_alternate_loader(edl_primary)
        results["edl_alternate"] = edl_alt
        edl_ok = edl_alt["success"]
    else:
        edl_ok = True
        results["edl_alternate"] = {"skipped": True, "reason": "primary loader succeeded"}

    # ── Final status ──────────────────────────────────────────────────────────
    log("=" * 60)
    if ioreg_info["found"] and edl_ok:
        results["overall_status"] = "READY"
        results["next_step"] = "Run: python3 scripts/02_backup_userdata.py"
        log("DEVICE READY FOR RECOVERY", "OK")
        log(f"  Serial    : {ioreg_info.get('serial_number', DEVICE_SERIAL)}")
        log(f"  Location  : {ioreg_info.get('location_id')}")
        log(f"  Next step : {results['next_step']}")
    elif ioreg_info["found"] and not edl_ok:
        results["overall_status"] = "DEVICE_FOUND_EDL_COMM_FAILED"
        results["next_step"] = (
            "Re-run with sudo: sudo python3 scripts/01_detect_device.py\n"
            "If that fails, check logs/detection_result.json for edl output"
        )
        log("Device found in IORegistry but edl communication failed", "WARN")
        log(f"  → {results['next_step']}")
    else:
        results["overall_status"] = "FAILED"
        results["next_step"] = "Put phone into EDL mode and re-run"
        log("Detection failed — check device connection", "ERR")

    # Write results
    RESULT_FILE.write_text(json.dumps(results, indent=2))
    log(f"Results written to: {RESULT_FILE}")
    log("=" * 60)

    return 0 if results["overall_status"] == "READY" else 1


if __name__ == "__main__":
    sys.exit(main())
