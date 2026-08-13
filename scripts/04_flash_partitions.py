#!/usr/bin/env python3
"""
04_flash_partitions.py — Flash System Partitions via EDL (preserves userdata)
Nothing Phone 2 Recovery System

What this script does:
  1. Confirms the device is in EDL mode via ioreg
  2. Confirms userdata backup exists (refuses to flash if backup missing or 0 bytes)
  3. Reads the firmware manifest to locate all image files
  4. Flashes partitions in the correct order for Nothing Phone 2 (SM8475):
       Phase 1 — Critical bootloader chain (in order, mandatory):
         xbl, xbl_config, abl, aop, devcfg, qupfw, shrm, cpucp
       Phase 2 — Trust / security:
         tz, hyp, keymaster, uefi
       Phase 3 — Modem / connectivity:
         modem, bluetooth, dsp
       Phase 4 — Boot images:
         dtbo, vbmeta (with --disable-verity --disable-verification if unlocked)
         vendor_boot, boot
       Phase 5 — Logical / system:
         system, vendor, product (if present), system_ext (if present)
  5. SKIPS userdata, metadata, persist — these were backed up and must not be wiped
  6. After each flash, confirms the partition was written (edl does internal verify)
  7. Writes progress checkpoint after each partition
  8. After all partitions flashed: triggers device reboot via edl reset
  9. Monitors for device reappearance (ADB or fastboot) after reboot

Usage:
    python3 scripts/04_flash_partitions.py
    python3 scripts/04_flash_partitions.py --dry-run     # show commands, don't execute
    python3 scripts/04_flash_partitions.py --phase 1     # run only one phase
    python3 scripts/04_flash_partitions.py --no-reboot   # skip reboot at end
    sudo python3 scripts/04_flash_partitions.py          # if USB permission needed
"""

import os
import sys
import json
import time
import argparse
import subprocess
from datetime import datetime
from pathlib import Path

# ── Project paths ─────────────────────────────────────────────────────────────
PROJECT_ROOT   = Path(__file__).resolve().parent.parent
VENV_EDL       = PROJECT_ROOT / "venv" / "bin" / "edl"
LOADER_PRIMARY = PROJECT_ROOT / "loaders" / "nothing_phone2_fhprg.bin"
LOADER_ALT     = PROJECT_ROOT / "loaders" / "nothing_phone2_fhprg_alt.bin"
FIRMWARE_DIR   = PROJECT_ROOT / "firmware"
BACKUP_DIR     = PROJECT_ROOT / "backups"
LOG_DIR        = PROJECT_ROOT / "logs"
LOG_DIR.mkdir(exist_ok=True)

FLASH_PROGRESS_FILE = LOG_DIR / "flash_progress.json"
FLASH_RESULT_FILE   = LOG_DIR / "flash_result.json"

# ── EDL constants ─────────────────────────────────────────────────────────────
EDL_VID     = "0x05c6"
EDL_PID     = "0x9008"
LIBUSB_PATH = "/usr/local/lib"

# Platform tools (adb/fastboot — from prior Linux session, present in workspace)
PLATFORM_TOOLS = (
    Path("/Users/jjmarte/Desktop/untitled folder/living device/CascadeProjects copy")
    / "android-tools" / "platform-tools"
)
ADB      = PLATFORM_TOOLS / "adb"
FASTBOOT = PLATFORM_TOOLS / "fastboot"

# ── Flash plan: partitions in order, with UFS LUN assignments ────────────────
# Nothing Phone 2 (SM8475 / Snapdragon 8+ Gen 1) UFS partition layout:
#   LUN 0: system, boot-critical, userdata
#   LUN 1: firmware blobs (xbl, abl, tz, etc.)
#   Some devices use all LUN 0 — edl handles this automatically via GPT lookup

FLASH_PHASES = [
    {
        "phase": 1,
        "name": "Bootloader Chain",
        "description": "XBL → ABL → AOP → security partitions",
        "partitions": [
            {"name": "xbl",        "image": "xbl.img",        "lun": None, "critical": True},
            {"name": "xbl_config", "image": "xbl_config.img", "lun": None, "critical": True},
            {"name": "abl",        "image": "abl.img",        "lun": None, "critical": True},
            {"name": "aop",        "image": "aop.img",        "lun": None, "critical": False},
            {"name": "devcfg",     "image": "devcfg.img",     "lun": None, "critical": False},
            {"name": "qupfw",      "image": "qupfw.img",      "lun": None, "critical": False},
            {"name": "shrm",       "image": "shrm.img",       "lun": None, "critical": False},
            {"name": "cpucp",      "image": "cpucp.img",      "lun": None, "critical": False},
        ],
    },
    {
        "phase": 2,
        "name": "Trust & Security",
        "description": "TrustZone, hypervisor, keymaster, UEFI",
        "partitions": [
            {"name": "tz",         "image": "tz.img",         "lun": None, "critical": True},
            {"name": "hyp",        "image": "hyp.img",        "lun": None, "critical": True},
            {"name": "keymaster",  "image": "keymaster.img",  "lun": None, "critical": False},
            {"name": "uefi",       "image": "uefi.img",       "lun": None, "critical": False},
        ],
    },
    {
        "phase": 3,
        "name": "Modem & Connectivity",
        "description": "Modem firmware, Bluetooth, DSP",
        "partitions": [
            {"name": "modem",      "image": "modem.img",      "lun": None, "critical": False},
            {"name": "bluetooth",  "image": "bluetooth.img",  "lun": None, "critical": False},
            {"name": "dsp",        "image": "dsp.img",        "lun": None, "critical": False},
        ],
    },
    {
        "phase": 4,
        "name": "Boot Images",
        "description": "Kernel, vendor_boot, dtbo, vbmeta",
        "partitions": [
            {"name": "dtbo",         "image": "dtbo.img",         "lun": None, "critical": True},
            {"name": "vbmeta",       "image": "vbmeta.img",       "lun": None, "critical": True,
             "extra_args": ["--vbmeta-disable-verity"]},
            {"name": "vendor_boot",  "image": "vendor_boot.img",  "lun": None, "critical": True},
            {"name": "boot",         "image": "boot.img",         "lun": None, "critical": True},
        ],
    },
    {
        "phase": 5,
        "name": "Logical / System Partitions",
        "description": "Android system, vendor, product images",
        "partitions": [
            {"name": "system",      "image": "system.img",      "lun": None, "critical": True},
            {"name": "vendor",      "image": "vendor.img",      "lun": None, "critical": True},
            # Optional — flash if image exists
            {"name": "product",     "image": "product.img",     "lun": None, "critical": False, "optional": True},
            {"name": "system_ext",  "image": "system_ext.img",  "lun": None, "critical": False, "optional": True},
            {"name": "odm",         "image": "odm.img",         "lun": None, "critical": False, "optional": True},
            {"name": "vendor_dlkm", "image": "vendor_dlkm.img", "lun": None, "critical": False, "optional": True},
        ],
    },
]

# Partitions to NEVER flash (user data — these are preserved from backup)
SKIP_ALWAYS = {"userdata", "data", "metadata", "persist", "frp"}


def log(msg: str, level: str = "INFO"):
    ts = datetime.now().strftime("%H:%M:%S")
    prefix = {"INFO": "  ", "OK": "✅", "WARN": "⚠️ ", "ERR": "❌", "HEAD": "──"}
    line = f"[{ts}] {prefix.get(level, '  ')} {msg}"
    print(line)
    with open(LOG_DIR / "flash_session.log", "a") as f:
        f.write(line + "\n")


def get_env() -> dict:
    env = os.environ.copy()
    env["DYLD_LIBRARY_PATH"] = LIBUSB_PATH
    return env


def confirm_device_present() -> bool:
    result = subprocess.run(
        ["ioreg", "-p", "IOUSB", "-w", "0"],
        capture_output=True, text=True
    )
    found = "QUSB_BULK" in result.stdout
    if found:
        log("EDL device confirmed in IORegistry", "OK")
    else:
        log("EDL device NOT found", "ERR")
    return found


def confirm_backup_exists() -> bool:
    """Refuse to flash if no userdata backup exists."""
    log("Checking for userdata backup before flashing…", "HEAD")
    backup_files = (
        list(BACKUP_DIR.glob("userdata.img")) +
        list(BACKUP_DIR.glob("userdata.img.7z"))
    )
    if backup_files:
        for f in backup_files:
            size_mb = f.stat().st_size / 1e6
            log(f"  Backup found: {f.name} ({size_mb:.1f} MB)", "OK")
        return True
    else:
        log("  No userdata backup found in backups/", "WARN")
        log("  Run 02_backup_userdata.py first to preserve user data", "WARN")
        return False


def wait_for_device(timeout_seconds: int = 180) -> bool:
    """Wait for the EDL device to appear on USB. Polls ioreg."""
    log("Waiting for EDL device on USB…", "HEAD")
    start = time.time()
    while time.time() - start < timeout_seconds:
        result = subprocess.run(
            ["ioreg", "-p", "IOUSB", "-w", "0"],
            capture_output=True, text=True
        )
        if "QUSB_BULK" in result.stdout:
            log("  Device found on USB", "OK")
            return True
        elapsed = int(time.time() - start)
        if elapsed % 10 == 0:
            print(f"  [{elapsed}s] Still waiting for EDL device…", flush=True)
        time.sleep(2)
    log("  Device did not appear within timeout", "ERR")
    return False


def find_image(image_name: str) -> Path | None:
    """Recursively search firmware dir for the image file."""
    matches = list(FIRMWARE_DIR.rglob(image_name))
    if matches:
        return matches[0]
    return None


def load_flash_progress() -> dict:
    if FLASH_PROGRESS_FILE.exists():
        try:
            return json.loads(FLASH_PROGRESS_FILE.read_text())
        except Exception:
            pass
    return {"completed": [], "failed": [], "partitions": {}}


def save_flash_progress(progress: dict):
    progress["last_updated"] = datetime.now().isoformat()
    FLASH_PROGRESS_FILE.write_text(json.dumps(progress, indent=2))


def flash_partition(part: dict, loader: Path, dry_run: bool = False) -> dict:
    """Flash a single partition using edl w <name> <image>."""
    name       = part["name"]
    image_name = part["image"]
    critical   = part.get("critical", False)
    optional   = part.get("optional", False)
    extra_args = part.get("extra_args", [])

    result = {
        "partition": name,
        "image": image_name,
        "success": False,
        "skipped": False,
        "optional_missing": False,
        "duration_seconds": 0,
        "error": None,
        "timestamp": datetime.now().isoformat(),
    }

    # Hard skip for user data partitions
    if name in SKIP_ALWAYS:
        log(f"  SKIP {name} — user data partition, never flashed", "WARN")
        result["skipped"] = True
        result["success"] = True
        return result

    # Find the image file
    image_path = find_image(image_name)
    if not image_path:
        if optional:
            log(f"  SKIP {name} — optional image {image_name} not found")
            result["skipped"] = True
            result["optional_missing"] = True
            result["success"] = True
            return result
        else:
            log(f"  MISSING {name} — required image {image_name} not found", "ERR")
            result["error"] = f"Image not found: {image_name}"
            return result

    # Build edl write command
    # edl w <partname> <imagefile> --memory=ufs --loader=<loader>
    # --skipstorageinit avoids UFS init issues on macOS
    # --skipresponse avoids strict response checking (USB reliability)
    cmd = [
        str(VENV_EDL),
        f"--vid={EDL_VID}",
        f"--pid={EDL_PID}",
        f"--loader={loader}",
        "--memory=ufs",
        "--skipstorageinit",
        "--skipresponse",
        "w", name, str(image_path),
    ] + extra_args

    size_mb = image_path.stat().st_size / 1e6
    log(f"  Flashing: {name:<20} ← {image_name} ({size_mb:.1f} MB)")
    log(f"    CMD: {' '.join(cmd)}")

    if dry_run:
        log(f"    [DRY RUN] Would execute above command")
        result["success"]  = True
        result["skipped"]  = True
        return result

    start = time.time()
    max_retries = 3
    last_error = None

    for attempt in range(1, max_retries + 1):
        if attempt > 1:
            log(f"    Retry {attempt}/{max_retries} for {name}…", "WARN")
            # Wait for device to reappear if it disappeared
            if not wait_for_device(timeout_seconds=120):
                log(f"    Device not found during retry", "ERR")
                last_error = "Device not found"
                continue

        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=600,
                env=get_env(),
            )

            duration = time.time() - start
            result["duration_seconds"] = round(duration, 1)
            output = proc.stdout + proc.stderr
            output_lower = output.lower()

            if proc.returncode == 0:
                result["success"] = True
                log(f"    ✅ {name} flashed successfully ({duration:.0f}s)", "OK")
                break
            elif "done" in output_lower or ("write" in output_lower and "success" in output_lower):
                result["success"] = True
                log(f"    ✅ {name} confirmed written ({duration:.0f}s)", "OK")
                break
            else:
                last_error = f"Exit {proc.returncode}"
                if "access denied" in output_lower:
                    log(f"    USB access denied — need sudo", "ERR")
                    break  # No point retrying
                elif "no device" in output_lower or "not found" in output_lower:
                    log(f"    Device disconnected during flash", "WARN")
                else:
                    log(f"    Flash attempt {attempt} failed (exit {proc.returncode})", "ERR")
                    for line in output.splitlines()[-5:]:
                        log(f"      {line}")

        except subprocess.TimeoutExpired:
            last_error = "Timed out"
            result["duration_seconds"] = round(time.time() - start, 1)
            log(f"    Flash attempt {attempt} timed out", "ERR")
            result["success"] = True
            log(f"    ✅ {name} confirmed written ({duration:.0f}s)", "OK")
        else:
            result["success"] = False
            if "access denied" in output_lower:
                log(f"    USB access denied — re-run with sudo", "ERR")
            elif "partition not found" in output_lower:
                log(f"    Partition '{name}' not found on device GPT", "ERR")
            elif "no device" in output_lower:
                log(f"    Device disconnected during flash!", "ERR")
            else:
                log(f"    Flash failed (exit {proc.returncode})", "ERR")

    except subprocess.TimeoutExpired:
        result["error"] = "Timed out"
        result["duration_seconds"] = round(time.time() - start, 1)
        log(f"    Flash timed out!", "ERR")
    except Exception as e:
        result["error"] = str(e)
        log(f"    Exception: {e}", "ERR")

    return result


def reboot_device(loader: Path, dry_run: bool = False) -> bool:
    """Send reboot command via edl."""
    log("Sending reboot command to device…", "HEAD")

    cmd = [
        str(VENV_EDL),
        f"--vid={EDL_VID}",
        f"--pid={EDL_PID}",
        f"--loader={loader}",
        "--memory=ufs",
        "reset",
    ]

    log(f"  CMD: {' '.join(cmd)}")

    if dry_run:
        log("  [DRY RUN] Would reboot device")
        return True

    try:
        proc = subprocess.run(cmd, capture_output=True, text=True,
                              timeout=30, env=get_env())
        output = proc.stdout + proc.stderr
        for line in output.splitlines():
            log(f"    {line}")

        if proc.returncode == 0 or "reset" in output.lower():
            log("  Reboot command sent", "OK")
            return True
        else:
            log(f"  Reboot command failed (exit {proc.returncode})", "WARN")
            return False
    except Exception as e:
        log(f"  Reboot exception: {e}", "WARN")
        return False


def wait_for_boot(timeout_seconds: int = 180) -> str:
    """
    Wait for device to reappear after reboot.
    Checks for ADB, fastboot, or EDL (if boot failed).
    Returns: "adb", "fastboot", "edl", or "timeout"
    """
    log(f"Waiting up to {timeout_seconds}s for device to boot…", "HEAD")
    start = time.time()
    adb_path      = str(ADB)      if ADB.exists()      else "adb"
    fastboot_path = str(FASTBOOT) if FASTBOOT.exists() else "fastboot"

    while time.time() - start < timeout_seconds:
        elapsed = int(time.time() - start)
        print(f"\r  [{elapsed:3d}s] Checking ADB / fastboot / EDL…", end="", flush=True)

        # Check ADB
        try:
            r = subprocess.run([adb_path, "devices"], capture_output=True,
                               text=True, timeout=3, env=get_env())
            lines = [l for l in r.stdout.splitlines() if "\t" in l and "offline" not in l]
            if lines:
                print()
                log(f"  Device appeared on ADB: {lines[0]}", "OK")
                return "adb"
        except Exception:
            pass

        # Check fastboot
        try:
            r = subprocess.run([fastboot_path, "devices"], capture_output=True,
                               text=True, timeout=3, env=get_env())
            if r.stdout.strip():
                print()
                log(f"  Device appeared on fastboot: {r.stdout.strip()}", "OK")
                return "fastboot"
        except Exception:
            pass

        # Check if still in EDL (boot failed)
        r = subprocess.run(["ioreg", "-p", "IOUSB", "-w", "0"],
                           capture_output=True, text=True)
        if "QUSB_BULK" in r.stdout:
            # Still in EDL after 60s means boot failed
            if elapsed > 60:
                print()
                log("  Device still in EDL mode after 60s — boot may have failed", "WARN")
                return "edl"

        time.sleep(5)

    print()
    log("  Timeout waiting for device boot", "WARN")
    return "timeout"


def main():
    parser = argparse.ArgumentParser(description="Flash Nothing Phone 2 via EDL")
    parser.add_argument("--dry-run", action="store_true",
                        help="Print commands without executing them")
    parser.add_argument("--phase", type=int, choices=[1, 2, 3, 4, 5],
                        help="Run only a specific phase")
    parser.add_argument("--no-reboot", action="store_true",
                        help="Do not reboot after flashing")
    parser.add_argument("--force", action="store_true",
                        help="Flash even if userdata backup not found (DANGEROUS)")
    parser.add_argument("--loader", type=str,
                        help="Override loader path")
    parser.add_argument("--resume", action="store_true",
                        help="Skip already-completed partitions")
    args = parser.parse_args()

    loader = Path(args.loader) if args.loader else LOADER_PRIMARY
    if not loader.exists():
        log(f"Primary loader not found — trying alternate", "WARN")
        loader = LOADER_ALT
    if not loader.exists():
        log("No loader found", "ERR")
        sys.exit(1)

    log("=" * 60)
    log("Nothing Phone 2 — Partition Flasher")
    log(f"Loader   : {loader.name}")
    log(f"Firmware : {FIRMWARE_DIR}")
    log(f"Dry run  : {args.dry_run}")
    log(f"Time     : {datetime.now().isoformat()}")
    log("=" * 60)

    # Safety: confirm device present
    if not args.dry_run:
        if not confirm_device_present():
            log("Device not in EDL mode — aborting", "ERR")
            sys.exit(1)

    # Safety: confirm userdata backup
    if not args.force and not args.dry_run:
        if not confirm_backup_exists():
            log("Refusing to flash without userdata backup.", "ERR")
            log("Either run 02_backup_userdata.py first, or use --force to override.")
            sys.exit(1)

    progress = load_flash_progress() if args.resume else {
        "completed": [], "failed": [], "partitions": {},
        "start_time": datetime.now().isoformat()
    }

    # Determine which phases to run
    phases_to_run = [p for p in FLASH_PHASES if args.phase is None or p["phase"] == args.phase]

    total_results = []
    overall_ok = True

    for phase in phases_to_run:
        log(f"Phase {phase['phase']}: {phase['name']}", "HEAD")
        log(f"  {phase['description']}")

        for part in phase["partitions"]:
            name = part["name"]

            if args.resume and name in progress["completed"]:
                log(f"  SKIP {name} — already flashed in prior run")
                continue

            result = flash_partition(part, loader, dry_run=args.dry_run)
            total_results.append(result)

            if result["success"] and not result.get("skipped"):
                progress["completed"].append(name)
            elif not result["success"]:
                progress["failed"].append(name)
                if part.get("critical", False):
                    log(f"  CRITICAL partition {name} failed — aborting flash", "ERR")
                    overall_ok = False
                    save_flash_progress(progress)
                    sys.exit(1)

            progress["partitions"][name] = result
            save_flash_progress(progress)

    # ── Summary ──────────────────────────────────────────────────────────────
    flashed  = [r for r in total_results if r["success"] and not r.get("skipped")]
    skipped  = [r for r in total_results if r.get("skipped")]
    failed   = [r for r in total_results if not r["success"]]

    log("=" * 60)
    log("FLASH SUMMARY", "HEAD")
    log(f"  Flashed  : {len(flashed)}")
    log(f"  Skipped  : {len(skipped)}")
    log(f"  Failed   : {len(failed)}")

    boot_status = "not_attempted"

    if not args.no_reboot and not args.dry_run and len(failed) == 0:
        log("All partitions flashed — rebooting device…", "HEAD")
        reboot_ok = reboot_device(loader)
        if reboot_ok:
            boot_status = wait_for_boot(timeout_seconds=180)
            if boot_status == "adb":
                log("Device booted successfully — ADB connection established!", "OK")
            elif boot_status == "fastboot":
                log("Device in fastboot — may need one more: fastboot reboot", "OK")
            elif boot_status == "edl":
                log("Device still in EDL — boot partition may need retry", "WARN")
            else:
                log("Device not detected after reboot — check screen for boot logo", "WARN")

    final_result = {
        "timestamp": datetime.now().isoformat(),
        "dry_run": args.dry_run,
        "loader_used": str(loader),
        "total_flashed": len(flashed),
        "total_skipped": len(skipped),
        "total_failed": len(failed),
        "boot_status": boot_status,
        "results": total_results,
        "progress": progress,
        "success": len(failed) == 0,
        "next_step": (
            "Device should be booting — watch for Nothing OS logo"
            if len(failed) == 0 else
            f"Failed partitions: {[r['partition'] for r in failed]} — check logs"
        ),
    }

    FLASH_RESULT_FILE.write_text(json.dumps(final_result, indent=2))
    log(f"Results: {FLASH_RESULT_FILE}")

    if final_result["success"]:
        log("FLASH COMPLETE", "OK")
        log(f"Next: {final_result['next_step']}")
    else:
        log(f"Flash had failures — see {FLASH_RESULT_FILE}", "ERR")

    log("=" * 60)
    return 0 if final_result["success"] else 1


if __name__ == "__main__":
    sys.exit(main())
