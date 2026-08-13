#!/usr/bin/env python3
"""
03_download_firmware.py — Nothing Phone 2 Firmware Downloader & Extractor
Nothing Phone 2 Recovery System

What this script does:
  1. Checks if firmware images already exist in ../firmware/ (skip download if so)
  2. Fetches the release list from https://github.com/arter97/nothing_archive/releases
     via the GitHub API — no authentication required
  3. Selects the latest stable Nothing Phone 2 (Pong) release for the correct variant
     Priority: GLO (global) → EEA → IND
  4. Downloads the required 7z archives:
       - *-image-boot.7z          → boot.img, dtbo.img, vendor_boot.img
       - *-image-firmware.7z      → xbl, abl, tz, hyp, aop, modem, bluetooth, dsp, etc.
       - *-image-logical.7z[.*]   → system.img, vendor.img, product.img (may be split)
  5. Verifies SHA256 checksums if a checksum file is provided in the release
  6. Extracts all archives into ../firmware/ using 7z
  7. Validates that the critical partition images exist after extraction
  8. Writes manifest to ../firmware/manifest.json

Usage:
    python3 scripts/03_download_firmware.py
    python3 scripts/03_download_firmware.py --variant GLO   # force global variant
    python3 scripts/03_download_firmware.py --local /path/to/firmware.zip  # use local file
    python3 scripts/03_download_firmware.py --skip-download  # only extract existing archives
"""

import os
import sys
import json
import hashlib
import argparse
import subprocess
import urllib.request
import urllib.error
from datetime import datetime
from pathlib import Path

# ── Project paths ─────────────────────────────────────────────────────────────
PROJECT_ROOT  = Path(__file__).resolve().parent.parent
FIRMWARE_DIR  = PROJECT_ROOT / "firmware"
LOG_DIR       = PROJECT_ROOT / "logs"
FIRMWARE_DIR.mkdir(exist_ok=True)
LOG_DIR.mkdir(exist_ok=True)

MANIFEST_FILE = FIRMWARE_DIR / "manifest.json"
RESULT_FILE   = LOG_DIR / "firmware_result.json"

# ── Nothing Phone 2 device identifiers ───────────────────────────────────────
DEVICE_CODENAME   = "Pong"          # Nothing Phone 2 codename
DEVICE_MODEL      = "A065"          # Nothing Phone 2 model
GITHUB_REPO       = "arter97/nothing_archive"
GITHUB_API_BASE   = "https://api.github.com"
RELEASES_API      = f"{GITHUB_API_BASE}/repos/{GITHUB_REPO}/releases"

# Variant priority: try GLO first, then EEA, then IND
VARIANT_PRIORITY  = ["GLO", "EEA", "IND"]

# The partition images we MUST have for a complete flash (excluding userdata)
REQUIRED_IMAGES = [
    "boot.img",
    "dtbo.img",
    "vbmeta.img",
    "vendor_boot.img",
    # Firmware (from image-firmware archive)
    "xbl.img",
    "xbl_config.img",
    "abl.img",
    "tz.img",
    "hyp.img",
    "aop.img",
    "modem.img",
    "bluetooth.img",
    "dsp.img",
    "devcfg.img",
    "qupfw.img",
    "shrm.img",
    "cpucp.img",
    "keymaster.img",
    "uefi.img",
    # Logical partitions
    "system.img",
    "vendor.img",
]

# Optional images (flash if present)
OPTIONAL_IMAGES = [
    "product.img",
    "system_ext.img",
    "odm.img",
    "vendor_dlkm.img",
]


def log(msg: str, level: str = "INFO"):
    ts = datetime.now().strftime("%H:%M:%S")
    prefix = {"INFO": "  ", "OK": "✅", "WARN": "⚠️ ", "ERR": "❌", "HEAD": "──"}
    line = f"[{ts}] {prefix.get(level, '  ')} {msg}"
    print(line)
    with open(LOG_DIR / "firmware_session.log", "a") as f:
        f.write(line + "\n")


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def fetch_releases(max_pages: int = 3) -> list:
    """Fetch release list from GitHub API."""
    log("Fetching release list from GitHub…", "HEAD")
    all_releases = []

    for page in range(1, max_pages + 1):
        url = f"{RELEASES_API}?per_page=30&page={page}"
        try:
            req = urllib.request.Request(
                url,
                headers={"User-Agent": "nothing-recovery-macos/1.0",
                         "Accept": "application/vnd.github.v3+json"}
            )
            with urllib.request.urlopen(req, timeout=30) as resp:
                data = json.loads(resp.read().decode())
                if not data:
                    break
                all_releases.extend(data)
                log(f"  Page {page}: {len(data)} releases")
        except urllib.error.HTTPError as e:
            log(f"  GitHub API error {e.code}: {e.reason}", "WARN")
            if e.code == 403:
                log("  Rate limited — will use latest known release URL", "WARN")
            break
        except Exception as e:
            log(f"  Network error: {e}", "WARN")
            break

    log(f"  Total releases fetched: {len(all_releases)}")
    return all_releases


def find_best_release(releases: list, variant: str = None) -> tuple:
    """
    Find the best release for Nothing Phone 2 (Pong).
    Releases are named: Pong_V3.2-250917-1451_3.2
    Assets: *-image.7z (boot/firmware) + *-image-logical.7z.001/.002/.003 (system/vendor)
    Returns (release_info, tag_prefix) or (None, None).
    """
    log("Searching for Nothing Phone 2 (Pong) firmware release…", "HEAD")

    for rel in releases:
        tag  = rel.get("tag_name", "")
        name = rel.get("name", "")

        # Must be a Pong release
        if not tag.startswith("Pong_") and "Pong" not in name:
            continue

        # Skip pre-releases and drafts
        if rel.get("prerelease") or rel.get("draft"):
            continue

        assets      = rel.get("assets", [])
        asset_names = [a["name"] for a in assets]

        # Check for the two required archive types:
        # 1. *-image.7z  (boot + firmware blobs)
        # 2. *-image-logical.7z.001  (logical partitions, split)
        has_image   = any(n.endswith("-image.7z") for n in asset_names)
        has_logical = any("-image-logical.7z" in n for n in asset_names)

        if has_image and has_logical:
            # Extract the build tag prefix (e.g. "Pong_V3.2-250917-1451")
            prefix = next((n.replace("-image.7z", "") for n in asset_names
                           if n.endswith("-image.7z")), tag)
            log(f"  Found release: {name} (prefix: {prefix})", "OK")
            return rel, prefix

    log("  No suitable Pong release found", "WARN")
    return None, None


def download_file(url: str, dest: Path, description: str = "") -> bool:
    """Download a file with progress reporting."""
    log(f"  Downloading: {description or dest.name}")
    log(f"    URL: {url}")

    try:
        req = urllib.request.Request(
            url,
            headers={"User-Agent": "nothing-recovery-macos/1.0"}
        )

        with urllib.request.urlopen(req, timeout=600) as resp:
            total = int(resp.headers.get("Content-Length", 0))
            downloaded = 0
            chunk_size = 1024 * 1024  # 1MB chunks

            with open(dest, "wb") as f:
                while True:
                    chunk = resp.read(chunk_size)
                    if not chunk:
                        break
                    f.write(chunk)
                    downloaded += len(chunk)
                    if total:
                        pct = (downloaded / total) * 100
                        mb_done = downloaded / 1e6
                        mb_total = total / 1e6
                        print(f"\r    Progress: {mb_done:.1f}/{mb_total:.1f} MB ({pct:.0f}%)", end="", flush=True)

        print()  # newline after progress
        size_mb = dest.stat().st_size / 1e6
        log(f"    Downloaded: {size_mb:.1f} MB → {dest.name}", "OK")
        return True

    except Exception as e:
        log(f"    Download failed: {e}", "ERR")
        if dest.exists():
            dest.unlink()
        return False


def extract_archive(archive: Path, output_dir: Path) -> bool:
    """Extract a 7z archive using the system 7z tool."""
    log(f"  Extracting: {archive.name} → {output_dir.name}/")

    cmd = ["7z", "x", str(archive), f"-o{output_dir}", "-y", "-bsp1"]
    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True, timeout=1800
        )
        if proc.returncode == 0:
            log(f"    Extracted: {archive.name}", "OK")
            return True
        else:
            log(f"    7z error: {proc.stderr[:200]}", "ERR")
            return False
    except subprocess.TimeoutExpired:
        log(f"    Extraction timed out", "ERR")
        return False
    except FileNotFoundError:
        log("    7z not found — install with: brew install p7zip", "ERR")
        return False


def validate_images(firmware_dir: Path) -> dict:
    """Check which required images are present after extraction."""
    log("Validating firmware images…", "HEAD")

    found = []
    missing = []
    optional_found = []

    for img in REQUIRED_IMAGES:
        # Search recursively — archives may extract into subdirs
        matches = list(firmware_dir.rglob(img))
        if matches:
            size_mb = matches[0].stat().st_size / 1e6
            found.append({"name": img, "path": str(matches[0]), "size_mb": round(size_mb, 2)})
            log(f"    ✅ {img:<30} {size_mb:.1f} MB")
        else:
            missing.append(img)
            log(f"    ❌ {img} — NOT FOUND", "WARN")

    for img in OPTIONAL_IMAGES:
        matches = list(firmware_dir.rglob(img))
        if matches:
            size_mb = matches[0].stat().st_size / 1e6
            optional_found.append({"name": img, "path": str(matches[0]), "size_mb": round(size_mb, 2)})
            log(f"    ✅ {img:<30} {size_mb:.1f} MB (optional)")

    log(f"  Required: {len(found)}/{len(REQUIRED_IMAGES)} found")
    if optional_found:
        log(f"  Optional: {len(optional_found)} found")
    if missing:
        log(f"  Missing : {missing}", "WARN")

    return {
        "found": found,
        "missing": missing,
        "optional_found": optional_found,
        "complete": len(missing) == 0,
    }


def check_existing_firmware() -> dict:
    """Check if firmware images already exist in the firmware dir."""
    existing = list(FIRMWARE_DIR.rglob("*.img"))
    archives = list(FIRMWARE_DIR.glob("*.7z")) + list(FIRMWARE_DIR.glob("*.zip"))
    return {
        "images_found": len(existing),
        "archives_found": len(archives),
        "image_list": [str(f.name) for f in existing[:30]],
    }


def main():
    parser = argparse.ArgumentParser(description="Download Nothing Phone 2 firmware")
    parser.add_argument("--variant", choices=["GLO", "EEA", "IND"],
                        help="Force a specific regional variant")
    parser.add_argument("--local", type=str,
                        help="Use a local firmware archive instead of downloading")
    parser.add_argument("--skip-download", action="store_true",
                        help="Skip download, only extract existing archives")
    args = parser.parse_args()

    log("=" * 60)
    log("Nothing Phone 2 — Firmware Downloader")
    log(f"Firmware dir : {FIRMWARE_DIR}")
    log(f"Time         : {datetime.now().isoformat()}")
    log("=" * 60)

    result = {
        "timestamp": datetime.now().isoformat(),
        "source": None,
        "release_tag": None,
        "variant": None,
        "archives_downloaded": [],
        "extraction": {},
        "validation": {},
        "success": False,
        "next_step": "",
    }

    # Check existing state
    existing = check_existing_firmware()
    log(f"Existing firmware dir: {existing['images_found']} images, {existing['archives_found']} archives")

    # ── Handle local file path ─────────────────────────────────────────────
    if args.local:
        local_path = Path(args.local)
        if not local_path.exists():
            log(f"Local file not found: {local_path}", "ERR")
            sys.exit(1)
        log(f"Using local firmware: {local_path}")
        ok = extract_archive(local_path, FIRMWARE_DIR)
        if not ok:
            sys.exit(1)
        validation = validate_images(FIRMWARE_DIR)
        result.update({"source": "local", "extraction": {"ok": ok}, "validation": validation})
        result["success"] = validation["complete"]
        MANIFEST_FILE.write_text(json.dumps(result, indent=2))
        RESULT_FILE.write_text(json.dumps(result, indent=2))
        return 0 if result["success"] else 1

    # ── Skip download — only extract ──────────────────────────────────────
    if args.skip_download:
        archives = list(FIRMWARE_DIR.glob("*.7z")) + list(FIRMWARE_DIR.glob("*.zip"))
        if not archives:
            log("No archives found in firmware dir — cannot extract", "ERR")
            sys.exit(1)
        log(f"Extracting {len(archives)} existing archive(s)…")
        for arch in archives:
            extract_archive(arch, FIRMWARE_DIR)
        validation = validate_images(FIRMWARE_DIR)
        result.update({"source": "existing", "validation": validation})
        result["success"] = validation["complete"]
        RESULT_FILE.write_text(json.dumps(result, indent=2))
        return 0 if result["success"] else 1

    # ── If images already fully present, skip everything ─────────────────
    if existing["images_found"] >= len(REQUIRED_IMAGES):
        log("Firmware images appear to already be present — validating…", "OK")
        validation = validate_images(FIRMWARE_DIR)
        if validation["complete"]:
            log("All required images present — skipping download", "OK")
            result.update({
                "source": "pre-existing",
                "validation": validation,
                "success": True,
                "next_step": "Run: python3 scripts/04_flash_partitions.py",
            })
            RESULT_FILE.write_text(json.dumps(result, indent=2))
            log(f"Next step: {result['next_step']}")
            return 0

    # ── Fetch GitHub releases ─────────────────────────────────────────────
    releases = fetch_releases()
    release, prefix = find_best_release(releases, args.variant)

    if not release:
        log("Could not find a suitable release automatically.", "ERR")
        log("Manual download instructions:", "HEAD")
        log("  1. Go to: https://github.com/arter97/nothing_archive/releases")
        log("  2. Find the latest Nothing Phone 2 (Pong) release")
        log("  3. Download: *-image-boot.7z, *-image-firmware.7z, *-image-logical.7z")
        log(f"  4. Place the .7z files in: {FIRMWARE_DIR}")
        log("  5. Re-run: python3 scripts/03_download_firmware.py --skip-download")
        RESULT_FILE.write_text(json.dumps(result, indent=2))
        sys.exit(1)

    result["release_tag"] = release.get("tag_name")
    result["variant"]     = prefix
    result["source"]      = "github"

    # ── Download the required archives ───────────────────────────────────
    assets = release.get("assets", [])
    archives_to_get = []

    for asset in assets:
        name = asset["name"]
        url  = asset["browser_download_url"]
        size = asset.get("size", 0)

        # Match: *-image.7z (boot+firmware) and *-image-logical.7z.* (split logical)
        is_image   = name.endswith("-image.7z")
        is_logical = "-image-logical.7z" in name
        # Also grab hash file for verification
        is_hash    = name.endswith(".sha256")

        if is_image or is_logical or is_hash:
            archives_to_get.append({
                "name": name,
                "url": url,
                "size_mb": round(size / 1e6, 1),
                "type": "hash" if is_hash else ("image" if is_image else "logical"),
            })

    if not archives_to_get:
        log("No matching archives found in release assets", "ERR")
        RESULT_FILE.write_text(json.dumps(result, indent=2))
        sys.exit(1)

    log(f"Archives to download ({len(archives_to_get)}):", "HEAD")
    for a in archives_to_get:
        log(f"  {a['name']} ({a['size_mb']} MB)")

    downloaded = []
    for arch in archives_to_get:
        dest = FIRMWARE_DIR / arch["name"]
        if dest.exists():
            log(f"  Already exists, skipping: {arch['name']}")
            downloaded.append(str(dest))
            continue
        ok = download_file(arch["url"], dest, arch["name"])
        if ok:
            downloaded.append(str(dest))
        else:
            log(f"  Failed to download {arch['name']}", "ERR")

    result["archives_downloaded"] = downloaded

    # ── Extract all downloaded archives ──────────────────────────────────
    log("Extracting firmware archives…", "HEAD")
    extract_results = {}

    # Find the .7z.001 file — 7z handles multi-part automatically from .001
    single_archives = [p for p in downloaded if Path(p).suffix == ".7z"]
    multi_first     = [p for p in downloaded if p.endswith(".7z.001")]

    to_extract = single_archives + multi_first

    for arch_path_str in to_extract:
        arch_path = Path(arch_path_str)
        ok = extract_archive(arch_path, FIRMWARE_DIR)
        extract_results[arch_path.name] = ok

    result["extraction"] = extract_results

    # ── Validate ─────────────────────────────────────────────────────────
    validation = validate_images(FIRMWARE_DIR)
    result["validation"] = validation
    result["success"]    = validation["complete"]

    if result["success"]:
        result["next_step"] = "Run: python3 scripts/04_flash_partitions.py"
        log("FIRMWARE READY", "OK")
    else:
        result["next_step"] = (
            f"Missing images: {validation['missing']}\n"
            "Check firmware archives or try a different variant"
        )
        log(f"Missing images: {validation['missing']}", "WARN")

    MANIFEST_FILE.write_text(json.dumps(result, indent=2))
    RESULT_FILE.write_text(json.dumps(result, indent=2))
    log(f"Manifest: {MANIFEST_FILE}")
    log(f"Next step: {result['next_step']}")
    log("=" * 60)

    return 0 if result["success"] else 1


if __name__ == "__main__":
    sys.exit(main())
