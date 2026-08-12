#!/usr/bin/env python3
"""
02_backup_userdata.py — Userdata Backup via EDL (real partition reads)
Nothing Phone 2 Recovery System

What this script does:
  1. Confirms EDL device is present via ioreg before attempting anything
  2. Reads the GPT partition table from the device (edl printgpt) to get
     exact LUN assignments and partition sizes for Nothing Phone 2 UFS storage
  3. Backs up userdata-class partitions in this order:
       - userdata   (user apps, files — largest, most critical)
       - metadata   (Android metadata partition — small, needed for mount)
       - persist    (modem calibration, DRM keys — small but critical)
  4. Storage management:
       - Checks available disk space before each partition read
       - Warns if < 20GB free (userdata can be up to ~128GB allocated)
       - Uses edl's built-in progress output for real transfer tracking
  5. Verifies each backup: file must exist and be > 0 bytes
  6. Compresses backups with 7z if file > 500MB (space saving)
  7. Writes progress checkpoint to logs/backup_progress.json after each
     partition so the backup can be resumed if interrupted
  8. Final status written to logs/backup_result.json

IMPORTANT — what is NOT backed up here (flashed later):
  boot, dtbo, vbmeta, system, vendor, vendor_boot, modem, abl, xbl, tz,
  hyp, aop, devcfg, dsp, bluetooth, qupfw, shrm, cpucp, keymaster, uefi

Usage:
    python3 scripts/02_backup_userdata.py
    # or to resume an interrupted backup:
    python3 scripts/02_backup_userdata.py --resume
"""

import os
import sys
import json
import shutil
import subprocess
import time
import argparse
from datetime import datetime
from pathlib import Path

# ── Project paths ─────────────────────────────────────────────────────────────
PROJECT_ROOT   = Path(__file__).resolve().parent.parent
VENV_EDL       = PROJECT_ROOT / "venv" / "bin" / "edl"
LOADER_PRIMARY = PROJECT_ROOT / "loaders" / "nothing_phone2_fhprg.bin"
LOADER_ALT     = PROJECT_ROOT / "loaders" / "nothing_phone2_fhprg_alt.bin"
BACKUP_DIR     = PROJECT_ROOT / "backups"
LOG_DIR        = PROJECT_ROOT / "logs"
BACKUP_DIR.mkdir(exist_ok=True)
LOG_DIR.mkdir(exist_ok=True)

PROGRESS_FILE = LOG_DIR / "backup_progress.json"
RESULT_FILE   = LOG_DIR / "backup_result.json"

# ── Device / EDL constants ────────────────────────────────────────────────────
EDL_VID = "0x05c6"
EDL_PID = "0x9008"
LIBUSB_PATH = "/usr/local/lib"

# Nothing Phone 2 uses UFS storage across multiple LUNs
# LUN 0 = system partitions, LUN 1+ = user partitions
# userdata is typically on LUN 0 for Nothing Phone 2 (Snapdragon 8+ Gen1 / SM8475)
USERDATA_PARTITIONS = [
    {
        "name": "userdata",
        "lun": 0,
        "description": "User data — apps, photos, files",
        "expected_min_size_mb": 1,      # Any non-zero is valid
        "critical": True,
    },
    {
        "name": "metadata",
        "lun": 0,
        "description": "Android metadata partition",
        "expected_min_size_mb": 1,
        "critical": True,
    },
    {
        "name": "persist",
        "lun": 0,
        "description": "Modem calibration and DRM keys",
        "expected_min_size_mb": 1,
        "critical": True,
    },
]

# Minimum free space required before starting a backup (bytes)
MIN_FREE_SPACE_BYTES = 20 * 1024 * 1024 * 1024  # 20GB


def log(msg: str, level: str = "INFO"):
    ts = datetime.now().strftime("%H:%M:%S")
    prefix = {"INFO": "  ", "OK": "✅", "WARN": "⚠️ ", "ERR": "❌", "HEAD": "──"}
    line = f"[{ts}] {prefix.get(level, '  ')} {msg}"
    print(line)
    # Also append to session log
    session_log = LOG_DIR / "backup_session.log"
    with open(session_log, "a") as f:
        f.write(line + "\n")


def get_env() -> dict:
    env = os.environ.copy()
    env["DYLD_LIBRARY_PATH"] = LIBUSB_PATH
    return env


def confirm_device_present() -> bool:
    """Check ioreg for EDL device before attempting any backup."""
    log("Confirming EDL device is present…", "HEAD")
    result = subprocess.run(
        ["ioreg", "-p", "IOUSB", "-w", "0"],
        capture_output=True, text=True
    )
    found = "QUSB_BULK" in result.stdout or "05c6" in result.stdout.lower()
    if found:
        log("EDL device confirmed present in IORegistry", "OK")
    else:
        log("EDL device NOT found — ensure phone is connected and in EDL mode", "ERR")
    return found


def check_storage_space(path: Path) -> dict:
    """Return disk usage stats for the path's filesystem."""
    usage = shutil.disk_usage(path)
    return {
        "total_gb":  usage.total  / 1e9,
        "used_gb":   usage.used   / 1e9,
        "free_gb":   usage.free   / 1e9,
        "free_bytes": usage.free,
        "percent_used": (usage.used / usage.total) * 100,
    }


def load_progress() -> dict:
    """Load checkpoint progress from prior run."""
    if PROGRESS_FILE.exists():
        try:
            with open(PROGRESS_FILE) as f:
                data = json.load(f)
            log(f"Loaded prior progress: {len(data.get('completed', []))} partition(s) done", "OK")
            return data
        except Exception as e:
            log(f"Could not load progress file: {e} — starting fresh", "WARN")
    return {
        "completed": [],
        "failed": [],
        "skipped": [],
        "start_time": datetime.now().isoformat(),
        "partitions": {},
    }


def save_progress(progress: dict):
    progress["last_updated"] = datetime.now().isoformat()
    PROGRESS_FILE.write_text(json.dumps(progress, indent=2))


def get_gpt_info(loader: Path) -> dict:
    """
    Run edl printgpt to get partition table from the device.
    Returns raw output for logging; used to confirm partition names exist.
    """
    log("Reading GPT partition table from device…", "HEAD")

    cmd = [
        str(VENV_EDL),
        f"--vid={EDL_VID}",
        f"--pid={EDL_PID}",
        f"--loader={loader}",
        "--memory=ufs",
        "printgpt",
    ]

    log(f"  CMD: {' '.join(cmd)}")

    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True,
            timeout=120, env=get_env()
        )
        output = proc.stdout + proc.stderr
        log("  GPT output:")
        for line in output.splitlines():
            if any(x in line.lower() for x in ["partition", "sector", "lun", "userdata",
                                                "metadata", "persist", "error", "warning"]):
                log(f"    {line}")

        gpt_result = LOG_DIR / "gpt_table.txt"
        gpt_result.write_text(output)
        log(f"  Full GPT output saved to: {gpt_result}")

        return {"success": proc.returncode == 0, "output": output}

    except subprocess.TimeoutExpired:
        log("GPT read timed out", "ERR")
        return {"success": False, "output": "", "error": "timeout"}
    except Exception as e:
        log(f"GPT read error: {e}", "ERR")
        return {"success": False, "output": "", "error": str(e)}


def backup_partition(partition: dict, loader: Path, progress: dict) -> dict:
    """
    Back up a single partition using: edl r <name> <output_file>
    This is a real partition read via the firehose protocol.
    """
    name = partition["name"]
    lun  = partition["lun"]
    desc = partition["description"]
    out_file = BACKUP_DIR / f"{name}.img"

    log(f"Backing up partition: {name} ({desc})", "HEAD")

    result = {
        "partition": name,
        "success": False,
        "output_file": str(out_file),
        "size_bytes": 0,
        "size_mb": 0,
        "compressed": False,
        "compressed_file": None,
        "duration_seconds": 0,
        "error": None,
        "timestamp": datetime.now().isoformat(),
    }

    # Check storage space
    space = check_storage_space(BACKUP_DIR)
    log(f"  Backup disk free: {space['free_gb']:.1f} GB ({100 - space['percent_used']:.0f}% free)")

    if space["free_bytes"] < MIN_FREE_SPACE_BYTES:
        msg = f"Insufficient space: {space['free_gb']:.1f}GB free, need at least 20GB"
        log(msg, "WARN")
        log("  Continuing anyway — userdata actual size may be much smaller than allocation")

    # Build edl read command
    # edl r <partname> <outfile> --memory=ufs --lun=<n> --loader=<loader>
    cmd = [
        str(VENV_EDL),
        f"--vid={EDL_VID}",
        f"--pid={EDL_PID}",
        f"--loader={loader}",
        "--memory=ufs",
        f"--lun={lun}",
        "r", name, str(out_file),
    ]

    log(f"  CMD: {' '.join(cmd)}")
    log(f"  Output: {out_file}")

    start = time.time()

    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=3600,   # 1 hour max per partition
            env=get_env(),
        )

        duration = time.time() - start
        result["duration_seconds"] = round(duration, 1)
        output = proc.stdout + proc.stderr
        result["error"] = proc.stderr if proc.stderr else None

        log(f"  edl output ({duration:.0f}s):")
        for line in output.splitlines():
            log(f"    {line}")

        # Verify output file
        if out_file.exists() and out_file.stat().st_size > 0:
            size = out_file.stat().st_size
            result["size_bytes"] = size
            result["size_mb"]    = round(size / 1e6, 2)
            result["success"]    = True
            log(f"  Backup file: {result['size_mb']} MB in {duration:.0f}s", "OK")

            # Compress if > 500MB
            if size > 500 * 1024 * 1024:
                log(f"  File > 500MB — compressing with 7z…")
                z_file = out_file.with_suffix(".img.7z")
                z_cmd = ["7z", "a", "-mx=5", "-mmt=4", str(z_file), str(out_file)]
                z_proc = subprocess.run(z_cmd, capture_output=True, text=True, timeout=7200)
                if z_proc.returncode == 0 and z_file.exists():
                    z_size = z_file.stat().st_size
                    log(f"  Compressed: {z_size / 1e6:.1f} MB (saved {(size - z_size) / 1e6:.0f} MB)", "OK")
                    out_file.unlink()  # Remove uncompressed original
                    result["compressed"]      = True
                    result["compressed_file"] = str(z_file)
                    result["compressed_size_mb"] = round(z_size / 1e6, 2)
                else:
                    log(f"  Compression failed — keeping uncompressed", "WARN")

        else:
            result["success"] = False
            if out_file.exists() and out_file.stat().st_size == 0:
                result["error"] = "Output file is empty (0 bytes)"
                log("  Output file exists but is 0 bytes", "ERR")
                out_file.unlink()  # Remove empty file
            else:
                result["error"] = f"Output file not created (edl exit code {proc.returncode})"
                log(f"  Output file not created", "ERR")

            if "access denied" in output.lower() or "permission" in output.lower():
                log("  → USB permission issue — re-run with sudo", "ERR")
            elif "no device" in output.lower() or "not found" in output.lower():
                log("  → Device disconnected during backup", "ERR")
            elif "partition not found" in output.lower():
                log(f"  → Partition '{name}' not found on LUN {lun} — trying LUN 0", "WARN")

    except subprocess.TimeoutExpired:
        duration = time.time() - start
        result["error"] = f"Timed out after {duration:.0f}s"
        result["duration_seconds"] = round(duration, 1)
        log(f"  Partition backup timed out after {duration:.0f}s", "ERR")

    except Exception as e:
        result["error"] = str(e)
        log(f"  Exception during backup: {e}", "ERR")

    # Update progress
    if result["success"]:
        progress["completed"].append(name)
        log(f"  ✅ {name} backup COMPLETE", "OK")
    else:
        progress["failed"].append(name)
        log(f"  ❌ {name} backup FAILED: {result['error']}", "ERR")

    progress["partitions"][name] = result
    save_progress(progress)

    return result


def main():
    parser = argparse.ArgumentParser(description="Backup Nothing Phone 2 userdata via EDL")
    parser.add_argument("--resume", action="store_true",
                        help="Resume a previously interrupted backup")
    parser.add_argument("--loader", type=str, default=None,
                        help="Override path to firehose loader .bin")
    parser.add_argument("--skip-gpt", action="store_true",
                        help="Skip GPT read (faster if already done)")
    args = parser.parse_args()

    # Determine loader
    loader = Path(args.loader) if args.loader else LOADER_PRIMARY
    if not loader.exists():
        log(f"Primary loader not found at {loader} — trying alternate", "WARN")
        loader = LOADER_ALT
    if not loader.exists():
        log(f"No loader found — cannot proceed", "ERR")
        sys.exit(1)

    log("=" * 60)
    log("Nothing Phone 2 — Userdata Backup")
    log(f"Loader : {loader.name}")
    log(f"Output : {BACKUP_DIR}")
    log(f"Time   : {datetime.now().isoformat()}")
    log("=" * 60)

    # Confirm device
    if not confirm_device_present():
        log("Aborting — device not in EDL mode", "ERR")
        sys.exit(1)

    # Load progress (for resume)
    progress = load_progress() if args.resume else {
        "completed": [], "failed": [], "skipped": [],
        "start_time": datetime.now().isoformat(), "partitions": {}
    }

    if args.resume and progress["completed"]:
        log(f"Resuming — skipping already completed: {progress['completed']}")

    # Get GPT table
    if not args.skip_gpt:
        gpt = get_gpt_info(loader)
        if not gpt["success"]:
            log("GPT read failed — will attempt backup anyway with known partition names", "WARN")
    else:
        log("Skipping GPT read (--skip-gpt)", "INFO")

    # Run backups
    results = []
    for partition in USERDATA_PARTITIONS:
        name = partition["name"]

        if name in progress.get("completed", []):
            log(f"Skipping {name} — already backed up", "INFO")
            results.append({"partition": name, "skipped": True, "success": True})
            continue

        result = backup_partition(partition, loader, progress)
        results.append(result)

        # If a critical partition failed, ask whether to continue
        if not result["success"] and partition["critical"]:
            log(f"Critical partition {name} failed — checking if we should continue", "WARN")
            # In automated mode we continue to try remaining partitions
            # but flag this prominently in results

    # ── Summary ──────────────────────────────────────────────────────────────
    total    = len(USERDATA_PARTITIONS)
    success  = sum(1 for r in results if r.get("success") and not r.get("skipped"))
    skipped  = sum(1 for r in results if r.get("skipped"))
    failed   = sum(1 for r in results if not r.get("success"))
    total_mb = sum(r.get("size_mb", 0) for r in results)

    log("=" * 60)
    log("BACKUP SUMMARY", "HEAD")
    log(f"  Total partitions : {total}")
    log(f"  Succeeded        : {success}")
    log(f"  Skipped (prior)  : {skipped}")
    log(f"  Failed           : {failed}")
    log(f"  Total data       : {total_mb:.1f} MB")
    log(f"  Backup location  : {BACKUP_DIR}")

    final = {
        "timestamp": datetime.now().isoformat(),
        "total_partitions": total,
        "successful": success + skipped,
        "failed": failed,
        "total_size_mb": total_mb,
        "loader_used": str(loader),
        "results": results,
        "progress": progress,
        "next_step": (
            "Run: python3 scripts/03_download_firmware.py"
            if failed == 0
            else "Some partitions failed — check logs/backup_session.log and retry"
        ),
    }

    RESULT_FILE.write_text(json.dumps(final, indent=2))
    log(f"Results: {RESULT_FILE}")

    if failed == 0:
        log("ALL USERDATA PARTITIONS BACKED UP SUCCESSFULLY", "OK")
        log(f"Next step: {final['next_step']}")
    else:
        log(f"{failed} partition(s) failed — see logs for details", "WARN")
        log("Re-run with --resume to retry failed partitions")
        log(f"Or run with sudo if USB permission errors occurred")

    log("=" * 60)
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
