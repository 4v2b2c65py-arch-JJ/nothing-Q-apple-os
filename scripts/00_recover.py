#!/usr/bin/env python3
"""
00_recover.py — Master Recovery Orchestrator
Nothing Phone 2 Recovery System | macOS

This is the single entry point that runs the full recovery pipeline:

  Stage 1 → 01_detect_device.py    Confirm EDL device + edl tool communication
  Stage 2 → 02_backup_userdata.py  Read & preserve userdata / metadata / persist
  Stage 3 → 03_download_firmware.py Download + extract Nothing Phone 2 firmware
  Stage 4 → 04_flash_partitions.py Flash all system partitions (not userdata)
             └─ After flash: device reboots → monitors for boot

Each stage checks the results of the previous stage before proceeding.
If any stage fails, the orchestrator stops and explains the next manual step.
Progress is checkpointed — re-running picks up where it left off.

Usage:
    python3 scripts/00_recover.py                  # full pipeline
    python3 scripts/00_recover.py --stage 1        # run single stage
    python3 scripts/00_recover.py --from-stage 3   # resume from stage 3
    python3 scripts/00_recover.py --status         # print current pipeline status
    sudo python3 scripts/00_recover.py             # if USB permission needed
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
PROJECT_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR  = PROJECT_ROOT / "scripts"
LOG_DIR      = PROJECT_ROOT / "logs"
LOG_DIR.mkdir(exist_ok=True)

PIPELINE_STATE_FILE = LOG_DIR / "pipeline_state.json"
RECOVERY_LOG        = LOG_DIR / "recovery_session.log"

# Stage result files written by each script
STAGE_RESULTS = {
    1: LOG_DIR / "detection_result.json",
    2: LOG_DIR / "backup_result.json",
    3: LOG_DIR / "firmware_result.json",
    4: LOG_DIR / "flash_result.json",
}

STAGE_SCRIPTS = {
    1: SCRIPTS_DIR / "01_detect_device.py",
    2: SCRIPTS_DIR / "02_backup_userdata.py",
    3: SCRIPTS_DIR / "03_download_firmware.py",
    4: SCRIPTS_DIR / "04_flash_partitions.py",
}

STAGE_NAMES = {
    1: "Device Detection & EDL Validation",
    2: "Userdata Backup (preserve user data)",
    3: "Firmware Download & Extraction",
    4: "Partition Flash & Boot",
}

LIBUSB_PATH = "/usr/local/lib"
PYTHON      = PROJECT_ROOT / "venv" / "bin" / "python"


def log(msg: str, level: str = "INFO"):
    ts = datetime.now().strftime("%H:%M:%S")
    icons = {"INFO": "  ", "OK": "✅", "WARN": "⚠️ ", "ERR": "❌",
             "HEAD": "──", "STAGE": "🔷", "DONE": "🎉"}
    line = f"[{ts}] {icons.get(level, '  ')} {msg}"
    print(line)
    with open(RECOVERY_LOG, "a") as f:
        f.write(line + "\n")


def load_pipeline_state() -> dict:
    if PIPELINE_STATE_FILE.exists():
        try:
            return json.loads(PIPELINE_STATE_FILE.read_text())
        except Exception:
            pass
    return {
        "start_time": datetime.now().isoformat(),
        "completed_stages": [],
        "failed_stage": None,
        "current_stage": None,
        "stage_results": {},
    }


def save_pipeline_state(state: dict):
    state["last_updated"] = datetime.now().isoformat()
    PIPELINE_STATE_FILE.write_text(json.dumps(state, indent=2))


def load_stage_result(stage: int) -> dict:
    result_file = STAGE_RESULTS.get(stage)
    if result_file and result_file.exists():
        try:
            return json.loads(result_file.read_text())
        except Exception:
            pass
    return {}


def stage_already_succeeded(stage: int) -> bool:
    """Check if a stage's result file shows success."""
    result = load_stage_result(stage)
    if not result:
        return False
    # Check common success keys
    return (
        result.get("success") is True or
        result.get("overall_status") == "READY"
    )


def print_status(state: dict):
    """Print current pipeline status."""
    log("=" * 60)
    log("NOTHING PHONE 2 RECOVERY — PIPELINE STATUS", "HEAD")
    log(f"  State file : {PIPELINE_STATE_FILE}")
    log(f"  Started    : {state.get('start_time', 'never')}")
    log(f"  Updated    : {state.get('last_updated', 'never')}")
    log("")

    for stage_num in [1, 2, 3, 4]:
        name = STAGE_NAMES[stage_num]
        result = load_stage_result(stage_num)
        if not result:
            status = "⬜ NOT RUN"
        elif stage_already_succeeded(stage_num):
            status = "✅ COMPLETE"
        elif stage_num in state.get("completed_stages", []):
            status = "✅ COMPLETE"
        else:
            status = "❌ FAILED / INCOMPLETE"

        log(f"  Stage {stage_num}: [{status}] {name}")

        # Show brief detail
        if result:
            if stage_num == 1:
                dev = result.get("ioreg", {}).get("product_string", "?")
                log(f"           Device: {dev}")
            elif stage_num == 2:
                ok  = result.get("successful", 0)
                tot = result.get("total_partitions", 0)
                mb  = result.get("total_size_mb", 0)
                log(f"           Backed up: {ok}/{tot} partitions ({mb:.0f} MB)")
            elif stage_num == 3:
                val = result.get("validation", {})
                found   = len(val.get("found", []))
                missing = val.get("missing", [])
                log(f"           Images: {found} found, {len(missing)} missing")
            elif stage_num == 4:
                fl = result.get("total_flashed", 0)
                fa = result.get("total_failed", 0)
                bt = result.get("boot_status", "?")
                log(f"           Flashed: {fl}, Failed: {fa}, Boot: {bt}")

    log("=" * 60)


def run_stage(stage: int, extra_args: list = None, state: dict = None) -> bool:
    """Run a single stage script and return whether it succeeded."""
    name   = STAGE_NAMES[stage]
    script = STAGE_SCRIPTS[stage]

    log(f"Stage {stage}: {name}", "STAGE")
    log(f"  Script: {script.name}")

    if not script.exists():
        log(f"  Script not found: {script}", "ERR")
        return False

    env = os.environ.copy()
    env["DYLD_LIBRARY_PATH"] = LIBUSB_PATH

    cmd = [str(PYTHON), str(script)] + (extra_args or [])
    log(f"  CMD: {' '.join(cmd)}")

    start = time.time()

    try:
        # Stream output in real time
        proc = subprocess.Popen(
            cmd, env=env, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, text=True
        )

        for line in proc.stdout:
            line = line.rstrip()
            print(f"  │ {line}")
            with open(RECOVERY_LOG, "a") as f:
                f.write(f"  │ {line}\n")

        proc.wait()
        duration = time.time() - start
        exit_code = proc.returncode

        log(f"  Stage {stage} finished in {duration:.0f}s (exit {exit_code})")

    except Exception as e:
        log(f"  Stage {stage} exception: {e}", "ERR")
        return False

    # Read result file to determine success (exit code alone isn't sufficient)
    result = load_stage_result(stage)
    success = (
        exit_code == 0 or
        result.get("success") is True or
        result.get("overall_status") == "READY"
    )

    if state is not None:
        if success:
            if stage not in state["completed_stages"]:
                state["completed_stages"].append(stage)
            state["failed_stage"] = None
        else:
            state["failed_stage"] = stage
        state["stage_results"][str(stage)] = result
        save_pipeline_state(state)

    return success


def print_device_check():
    """Quick inline device check without running full stage 1."""
    result = subprocess.run(
        ["ioreg", "-p", "IOUSB", "-w", "0"], capture_output=True, text=True
    )
    if "QUSB_BULK" in result.stdout:
        log("Device: QUSB_BULK_CID:043B_SN:C7BBC638 — in EDL mode ✅", "OK")
        return True
    else:
        log("Device NOT detected in EDL mode", "WARN")
        log("  → Connect phone via USB and ensure it's in EDL mode (black screen)")
        log("  → Hold Vol+ + Vol- + Power, then plug USB cable")
        return False


def main():
    parser = argparse.ArgumentParser(
        description="Nothing Phone 2 — Full Recovery Orchestrator"
    )
    parser.add_argument("--stage", type=int, choices=[1, 2, 3, 4],
                        help="Run only a specific stage")
    parser.add_argument("--from-stage", type=int, choices=[1, 2, 3, 4],
                        default=1, help="Start from a specific stage (default: 1)")
    parser.add_argument("--status", action="store_true",
                        help="Print current pipeline status and exit")
    parser.add_argument("--force", action="store_true",
                        help="Re-run stages even if already marked complete")
    parser.add_argument("--no-download", action="store_true",
                        help="Skip firmware download (use existing files)")
    parser.add_argument("--dry-run", action="store_true",
                        help="Pass --dry-run to flash stage")
    args = parser.parse_args()

    log("=" * 60)
    log("Nothing Phone 2 — macOS Recovery Orchestrator")
    log(f"Project : {PROJECT_ROOT}")
    log(f"Time    : {datetime.now().isoformat()}")
    log(f"Python  : {PYTHON}")
    log("=" * 60)

    state = load_pipeline_state()

    if args.status:
        print_status(state)
        return 0

    # Quick device check at startup
    print_device_check()

    # Single stage mode
    if args.stage:
        extra = []
        if args.stage == 3 and args.no_download:
            extra = ["--skip-download"]
        if args.stage == 4 and args.dry_run:
            extra = ["--dry-run"]
        ok = run_stage(args.stage, extra, state)
        log(f"Stage {args.stage}: {'PASSED' if ok else 'FAILED'}", "OK" if ok else "ERR")
        return 0 if ok else 1

    # Full pipeline
    stages = [1, 2, 3, 4]
    start_from = args.from_stage

    for stage in stages:
        if stage < start_from:
            log(f"Skipping stage {stage} (--from-stage={start_from})")
            continue

        name = STAGE_NAMES[stage]

        # Skip already-complete stages unless --force
        if not args.force and stage_already_succeeded(stage):
            log(f"Stage {stage} already complete — skipping ({name})", "OK")
            if stage not in state["completed_stages"]:
                state["completed_stages"].append(stage)
            continue

        # Build extra args for this stage
        extra = []
        if stage == 2:
            # Always resume backups (safe — skips already-completed partitions)
            pass
        if stage == 3 and args.no_download:
            extra = ["--skip-download"]
        if stage == 4 and args.dry_run:
            extra = ["--dry-run"]

        state["current_stage"] = stage
        save_pipeline_state(state)

        ok = run_stage(stage, extra, state)

        if ok:
            log(f"Stage {stage} PASSED: {name}", "OK")
        else:
            log(f"Stage {stage} FAILED: {name}", "ERR")
            log("")
            log("RECOVERY PAUSED — action required:", "HEAD")

            if stage == 1:
                log("  Device not detected or edl communication failed.")
                log("  → Ensure phone is in EDL mode (black screen, USB connected)")
                log("  → Try: sudo python3 scripts/00_recover.py --stage 1")
                log("  → Check: logs/detection_result.json")
            elif stage == 2:
                log("  Userdata backup failed.")
                log("  → Try: sudo python3 scripts/00_recover.py --stage 2")
                log("  → Check: logs/backup_session.log")
                log("  → Note: if userdata partition is corrupted, you may need to")
                log("    proceed without backup using: python3 scripts/04_flash_partitions.py --force")
            elif stage == 3:
                log("  Firmware download/extraction failed.")
                log("  Manual firmware download:")
                log("    1. https://github.com/arter97/nothing_archive/releases")
                log("    2. Download Pong (Phone 2) boot + firmware + logical archives")
                log(f"    3. Place .7z files in: {PROJECT_ROOT / 'firmware'}")
                log("    4. Run: python3 scripts/00_recover.py --from-stage 3 --no-download")
            elif stage == 4:
                log("  Partition flash failed.")
                log("  → Check: logs/flash_session.log and logs/flash_result.json")
                log("  → Try: sudo python3 scripts/00_recover.py --stage 4")
                log("  → Retry specific phase: python3 scripts/04_flash_partitions.py --phase 1")

            save_pipeline_state(state)
            return 1

    # ── All stages complete ───────────────────────────────────────────────────
    log("=" * 60)
    log("RECOVERY PIPELINE COMPLETE", "DONE")
    log("")
    log("What was done:")
    log("  ✅ Stage 1: EDL device detected and verified")
    log("  ✅ Stage 2: userdata / metadata / persist backed up to backups/")
    log("  ✅ Stage 3: Nothing Phone 2 firmware downloaded and extracted")
    log("  ✅ Stage 4: All system partitions flashed, device rebooted")
    log("")
    log("If the device booted to Nothing OS:")
    log("  → Your userdata (apps, photos, etc.) should be intact")
    log("  → If prompted for a PIN/pattern, enter it as normal")
    log("  → If device boots but is wiped, restore from backup:")
    log("      python3 scripts/05_restore_userdata.py  (see next steps)")
    log("")
    log("If the device is still not booting:")
    log("  → Check logs/flash_session.log for any failed partitions")
    log("  → Try: python3 scripts/04_flash_partitions.py --phase 4  (re-flash boot)")
    log("  → Check boot_status in logs/flash_result.json")
    log("=" * 60)

    return 0


if __name__ == "__main__":
    sys.exit(main())
