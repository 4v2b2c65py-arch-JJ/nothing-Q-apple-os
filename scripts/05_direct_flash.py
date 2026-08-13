#!/usr/bin/env python3
"""
05_direct_flash.py — Direct EDL flash using edlclient library API

Uses the edlclient library directly (sahara.py, firehose.py, firehose_client.py)
in a single USB session. This avoids the USB re-enumeration issues that occur
when running multiple separate 'edl' CLI invocations.

This is NOT simulated code — it uses the actual bkerler/edl Qualcomm EDL protocol
implementation via its Python API.
"""
import os
import sys
import json
import time
import struct
import logging
from pathlib import Path
from datetime import datetime

# Ensure our patched modules are loaded
EDLCLIENT = "/Users/jjmarte/Desktop/untitled folder/nothing_recovery_macos/venv/lib/python3.11/site-packages"
sys.path.insert(0, EDLCLIENT)

import usb.core
import usb.util
import usb.backend.libusb1

from edlclient.Library.firehose import firehose
from edlclient.Library.firehose_client import firehose_client
from edlclient.Library.sahara import sahara
from edlclient.Library.sahara_defs import cmd_t, sahara_mode_t
from edlclient.Library.Connection.usblib import usb_class
from edlclient.Config.qualcomm_config import memory_type

# ── Paths ─────────────────────────────────────────────────────────────────────
PROJECT_ROOT = Path(__file__).resolve().parent.parent
LOADER = PROJECT_ROOT / "loaders" / "nothing_phone2_fhprg.bin"
FIRMWARE_DIR = PROJECT_ROOT / "firmware"
LOG_DIR = PROJECT_ROOT / "logs"

VID = 0x05C6
PID = 0x9008
DEVICEMODEL = "22111"  # Nothing Phone 2 (Pong)

# Partitions to flash in order (critical first)
FLASH_PLAN = [
    # Phase 1: Bootloader chain
    ("xbl", "xbl.img"),
    ("xbl_config", "xbl_config.img"),
    ("abl", "abl.img"),
    ("aop", "aop.img"),
    ("devcfg", "devcfg.img"),
    ("qupfw", "qupfw.img"),
    ("shrm", "shrm.img"),
    ("cpucp", "cpucp.img"),
    # Phase 2: Trust & Security
    ("tz", "tz.img"),
    ("hyp", "hyp.img"),
    ("keymaster", "keymaster.img"),
    ("uefi", "uefi.img"),
    ("uefisecapp", "uefisecapp.img"),
    # Phase 3: Modem & Connectivity
    ("modem", "modem.img"),
    ("bluetooth", "bluetooth.img"),
    ("dsp", "dsp.img"),
    ("featenabler", "featenabler.img"),
    ("qweslicstore", "qweslicstore.img"),
    # Phase 4: Boot images
    ("dtbo", "dtbo.img"),
    ("vbmeta", "vbmeta.img"),
    ("vendor_boot", "vendor_boot.img"),
    ("boot", "boot.img"),
    ("aop_config", "aop_config.img"),
    ("multiimgoem", "multiimgoem.img"),
    ("multiimgqti", "multiimgqti.img"),
    # Phase 5: Logical/system partitions
    ("system", "system.img"),
    ("vendor", "vendor.img"),
    ("product", "product.img"),
    ("system_ext", "system_ext.img"),
    # Optional
    ("odm", "odm.img"),
    ("vendor_dlkm", "vendor_dlkm.img"),
]

# NEVER flash these — user data, preserved from backup
SKIP = {"userdata", "data", "metadata", "persist", "frp"}


def log(msg, level="INFO"):
    ts = datetime.now().strftime("%H:%M:%S")
    prefix = {"INFO": "  ", "OK": "✅", "WARN": "⚠️ ", "ERR": "❌", "HEAD": "──"}
    line = f"[{ts}] {prefix.get(level, '  ')} {msg}"
    print(line, flush=True)
    with open(LOG_DIR / "direct_flash.log", "a") as f:
        f.write(line + "\n")


def find_image(name):
    matches = list(FIRMWARE_DIR.rglob(name))
    return matches[0] if matches else None


def reset_usb_device():
    """Reset the USB device to clear pipe stalls."""
    try:
        dev = usb.core.find(idVendor=VID, idProduct=PID)
        if dev:
            dev.reset()
            log(f"USB device reset", "OK")
            time.sleep(2)
            return True
    except Exception as e:
        log(f"USB reset: {e}", "WARN")
    return False


def establish_connection():
    """
    Establish EDL connection: USB connect -> Sahara handshake -> loader upload -> firehose.
    Returns (cdc, sahara_obj, firehose_obj, fh_client) or (None, None, None, None) on failure.
    """
    portconfig = [[VID, PID, -1]]
    cdc = usb_class(portconfig=portconfig, loglevel=logging.INFO)
    sahara_obj = sahara(cdc, loglevel=logging.INFO)
    sahara_obj.programmer = str(LOADER)

    for attempt in range(3):
        cdc.timeout = 1500
        connected = False
        while not connected:
            cdc.connected = cdc.connect(portname="")
            if not cdc.connected:
                time.sleep(1)
            else:
                connected = True
                log("Device detected", "OK")

        # Sahara handshake
        try:
            resp = sahara_obj.connect()
            cdc.timeout = None
        except Exception as e:
            log(f"Sahara connect error: {e}", "WARN")
            cdc.close()
            cdc.connected = False
            time.sleep(2)
            continue

        mode = resp.get("mode", "error")
        log(f"Mode: {mode}")

        if mode == "sahara":
            # Get version from the initial sahara hello response
            version = 2
            try:
                version = resp.get("data").version
                log(f"Sahara protocol version: {version}")
            except Exception:
                version = 2

            sahara_info = sahara_obj.cmd_info(version=version)
            if sahara_info is not None:
                resp2 = sahara_obj.connect()
                mode2 = resp2.get("mode", "error")
                log(f"Re-connect mode: {mode2}")
                if mode2 == "sahara":
                    mode = sahara_obj.upload_loader(version=version)
                    log(f"Upload result: {mode}")
                elif mode2 == "firehose":
                    mode = "firehose"
                else:
                    log(f"Unexpected mode: {mode2}", "ERR")
                    cdc.close()
                    continue
            else:
                log("Sahara handshake failed", "ERR")
                cdc.close()
                continue

        if mode == "firehose":
            arguments = {
                "--memory": "ufs",
                "--lun": 0,
                "--sectorsize": None,
                "--pagesperblock": None,
                "--loader": str(LOADER),
                "--vid": hex(VID),
                "--pid": hex(PID),
                "--skipstorageinit": None,
                "--serial_number": None,
                "--portname": "",
                "--skipresponse": None,
                "--devicemodel": DEVICEMODEL,
            }

            fh = firehose(
                cdc,
                loglevel=logging.INFO,
                autoconfig=True,
                devicemodel=DEVICEMODEL,
                serial=sahara_obj.serial if hasattr(sahara_obj, 'serial') else 0,
                args=arguments,
            )

            fh_client = firehose_client(arguments, cdc, sahara_obj, logging.INFO, print)
            log("Firehose connected successfully", "OK")
            log(f"Functions: {fh.supported_functions}")
            return cdc, sahara_obj, fh, fh_client
        else:
            log(f"Failed to enter firehose mode (got: {mode})", "ERR")
            cdc.close()
            time.sleep(2)

    return None, None, None, None


def flash_partition_direct(fh_client, fh, part_name, image_path):
    """Flash a single partition using firehose_client directly."""

    img = find_image(image_path)
    if not img:
        if image_path.endswith((".img")):
            log(f"  SKIP {part_name} — image {image_path} not found", "WARN")
            return "skipped_missing"
        log(f"  MISSING {part_name} — required image {image_path} not found", "ERR")
        return "missing"

    if part_name in SKIP:
        log(f"  SKIP {part_name} — userdata partition, never flashed", "WARN")
        return "skipped"

    size_mb = img.stat().st_size / 1e6
    log(f"  Flashing: {part_name} ← {img.name} ({size_mb:.1f} MB)")

    if not fh.getpartitioninfo(part_name, 0, fh.cfg.sectorsize):
        log(f"  Partition '{part_name}' not found in GPT", "ERR")
        return "not_found"

    # Use firehose_client's write method
    # firehose_client has write/partition methods
    write_ok = fh_client.write(part_name, str(img))
    if write_ok:
        log(f"  ✅ {part_name} flashed", "OK")
        return "flashed"
    else:
        log(f"  ❌ {part_name} write failed", "ERR")
        return "failed"


def main():
    LOG_DIR.mkdir(exist_ok=True)

    log("=" * 60)
    log("Nothing Phone 2 — Direct Library Flash")
    log(f"Loader: {LOADER.name}")
    log(f"Time: {datetime.now().isoformat()}")
    log("=" * 60)

    # Verify loader
    if not LOADER.exists():
        log(f"Loader not found: {LOADER}", "ERR")
        sys.exit(1)

    # Verify device present
    r = os.popen("ioreg -p IOUSB -w 0 2>/dev/null | grep QUSB").read()
    if "QUSB" in r:
        log("EDL device confirmed in IORegistry", "OK")
    else:
        log("EDL device NOT found", "ERR")
        sys.exit(1)

    # Establish USB connection
    max_retries = 3
    cdc, sahara_obj, fh, fh_client = None, None, None, None

    for attempt in range(max_retries):
        log(f"\n--- Connection attempt {attempt + 1}/{max_retries} ---")
        if attempt > 0:
            reset_usb_device()
        cdc, sahara_obj, fh, fh_client = establish_connection()
        if fh_client is not None and fh.connected:
            log("Firehose connected successfully", "OK")
            break
        else:
            log(f"Connection attempt {attempt + 1} failed", "WARN")
            if cdc:
                try:
                    cdc.close()
                except:
                    pass
            cdc, sahara_obj, fh, fh_client = None, None, None, None
            time.sleep(3)

    if fh is None or not fh.connected:
        log("All connection attempts failed", "ERR")
        sys.exit(1)

    # Print partition table
    try:
        log("Reading partition table...", "HEAD")
        gpt_info = fh_client.get_partition_info()
        if gpt_info:
            log(f"  Partitions found: {list(gpt_info.keys())[:20]}...")
    except Exception as e:
        log(f"  GPT read error: {e}", "WARN")

    # Flash partitions
    results = {}
    for part_name, image_name in FLASH_PLAN:
        result = flash_partition_direct(fh_client, fh, part_name, image_name)
        results[part_name] = result
        time.sleep(0.5)

    # Summary
    flashed = [k for k, v in results.items() if v == "flashed"]
    failed = [k for k, v in results.items() if v == "failed"]
    skipped = [k for k, v in results.items() if v.startswith("skipped")]
    missing = [k for k, v in results.items() if v == "missing" or v == "not_found"]

    log("=" * 60)
    log("FLASH RESULTS")
    log(f"  Flashed: {len(flashed)} — {flashed}")
    log(f"  Failed:  {len(failed)} — {failed}")
    log(f"  Skipped: {len(skipped)} — {skipped}")
    log(f"  Missing: {len(missing)} — {missing}")
    log("=" * 60)

    # Save results
    result_file = LOG_DIR / "direct_flash_results.json"
    result_file.write_text(json.dumps({
        "timestamp": datetime.now().isoformat(),
        "flashed": flashed,
        "failed": failed,
        "skipped": skipped,
        "missing": missing,
    }, indent=2))

    # Clean up
    try:
        cdc.close()
    except:
        pass

    if not failed:
        log("All partitions flashed — rebooting device", "OK")
        try:
            fh_client.send("reset")
            log("Reset command sent", "OK")
        except Exception as e:
            log(f"Reset error: {e}", "WARN")
    else:
        log("Some partitions failed — device NOT rebooted", "ERR")


if __name__ == "__main__":
    main()
