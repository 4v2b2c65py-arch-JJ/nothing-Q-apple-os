# Nothing Phone 2 EDL Recovery — macOS
# Patches, scripts, and tooling for recovering a Nothing Phone 2 (SM8475)
# from EDL mode on macOS Tahoe using bkerler/edlclient 3.62.

[![](https://img.shields.io/badge/macOS-Tahoe%2015-blue)](https://www.apple.com/macos/)
[![](https://img.shields.io/badge/EDL-Sahara%20v3-orange)](https://github.com/bkerler/edl)
[![](https://img.shields.io/badge/Nothing%20Phone%202-Pong%20V3.2-red)](https://nothing.tech)

## Overview

This repository contains all patches and scripts needed to recover a **Nothing Phone 2** (Snapdragon 8+ Gen 1 / SM8475) from EDL mode on macOS. It uses the real `edlclient` (v3.62) by B. Kerler with macOS-specific fixes.

## Key Files

| Path | Description |
|------|-------------|
| `scripts/04_flash_partitions.py` | Flash script with retry logic, 5-phase partition layout, userdata preservation |
| `scripts/05_direct_flash.py` | Low-level direct EDL flash with manual Sahara v3 protocol handling |
| `scripts/watch_and_flash.sh` | Background service that monitors USB for EDL device and auto-flashes |
| `loaders/nothing_phone2_fhprg.bin` | Firehose loader for Nothing Phone 2 (serial 0xC7BBC638) |
| `venv/` | Python venv with edlclient 3.62 (patches applied in-place) |
| `firmware/` | Downloaded firmware images (Pong V3.2) — **not committed** (see .gitignore) |
| `backups/userdata.img.7z` | Compressed userdata backup (7.0GB) — **not committed** |

## macOS-Specific Patches Applied

All patches are applied to both `edlclient/Library/` and `edlclient/Tools/Library/` copies:

1. **sahara.py:35** — `self.version` defaults to `2.1`, but edl.py:308 reads `version` from device HELLO_REQ automatically (no fix needed)
2. **firehose.py:738** — `isinstance(rsp.data, dict)` guard before NAK check (prevents TypeError after USB re-enumeration)
3. **firehose.py:1086-1098** — Hardcoded projid="22111" for Nothing Phone 2, serial fallback from Sahara handshake
4. **usblib.py:439** — Removed `clear_halt(EP_OUT)` from read timeout handler (macOS corrupts OUT writes on halt clear)
5. **usblib.py:380** — Removed `clear_halt(EP_OUT)` from write pipe stall recovery
6. **usblib.py:333** — Replaced `device.reset()` with `clear_halt(EP_IN)` in `close()` (prevents VBUS power kill)

## Quick Start

```bash
# Clone this repo
git clone https://github.com/JlovesYouGit/nothing-Q-apple-os.git
cd nothing-Q-apple-os

# Install dependencies
brew install libusb libusbmuxd

# Create venv (or use existing one)
python3 -m venv venv
source venv/bin/activate
pip install edlclient==3.62

# Apply patches (see table above) to venv/lib/python3.11/site-packages/edlclient/

# Enter EDL mode: Power off → hold Vol Down + Power → connect USB
# Start background watcher (auto-flashes when device appears)
sudo ./scripts/watch_and_flash.sh

# Or run flash manually
sudo env DYLD_LIBRARY_PATH=/usr/local/lib \
  venv/bin/python scripts/04_flash_partitions.py --resume
```

## Hardware Requirements

- macOS Tahoe (15.x) with SIP disabled
- USB-C data cable (NOT power-only)
- Homebrew + libusb 1.0.30

## Recovery Pipeline

```
Stage 1: EDL Detection        →  ioreg | grep QUSB_BULK
Stage 2: Userdata Backup      →  16.2GB → 7.0GB (7z)
Stage 3: Firmware Download    →  arter97/nothing_archive
Stage 4: Patched edlclient     →  Sahara v3 + Firehose v2.62 fixes
Stage 5: Flash (5 phases)      →  bootloader → trust → modem → boot → system
Stage 6: Reboot + ADB verify   →  device boots to Nothing OS
```

## Developer Links

- **GitHub**: https://github.com/JlovesYouGit  
- **LinkedIn**: https://www.linkedin.com/in/jhonniel-m-318538383/  
- **edlclient**: https://github.com/bkerler/edl  
- **Firmware**: https://github.com/arter97/nothing_archive  

## License

MIT
