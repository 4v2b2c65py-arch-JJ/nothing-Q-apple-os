#!/bin/zsh
# watch_and_flash.sh — Continuously monitors for Nothing Phone 2 in EDL mode
# and automatically flashes partitions when the device appears.
# This handles unexpected USB disconnections and re-enumerations gracefully.

set -euo pipefail

PROJECT="/Users/jjmarte/Desktop/untitled folder/nothing_recovery_macos"
VENV_PY="$PROJECT/venv/bin/python"
VENV_EDL="$PROJECT/venv/bin/edl"
LOADER="$PROJECT/loaders/nothing_phone2_fhprg.bin"
LIBUSB_PATH="/usr/local/lib"
LOG_FILE="$PROJECT/logs/watch_service.log"
STATE_FILE="$PROJECT/logs/watch_state.json"

mkdir -p "$PROJECT/logs"

log() {
    local ts
    ts=$(date +%H:%M:%S)
    echo "[$ts] $1" | tee -a "$LOG_FILE"
}

device_present() {
    # Check ioreg for QUSB_BULK (EDL mode)
    if ioreg -p IOUSB -w 0 2>/dev/null | grep -q "QUSB_BULK"; then
        echo "true"
    else
        echo "false"
    fi
}

device_in_edl() {
    local output
    output=$(ioreg -p IOUSB -w 0 2>/dev/null)
    if echo "$output" | grep -q "043B_SN:C7BBC638"; then
        echo "nothing_phone2_edl"
    elif echo "$output" | grep -q "QUSB_BULK"; then
        echo "edl_other"
    else
        echo "none"
    fi
}

run_edl_nop() {
    log "Running edl nop to verify communication..."
    DYLD_LIBRARY_PATH="$LIBUSB_PATH" sudo -S "$VENV_EDL" \
        --vid=0x05c6 --pid=0x9008 \
        --loader="$LOADER" \
        --memory=ufs --skipstorageinit --skipresponse nop 2>&1 | tee -a "$LOG_FILE"
    
    local rc=$?
    if [ $rc -eq 0 ]; then
        log "✅ edl nop succeeded — device is alive"
        echo "true"
    else
        log "❌ edl nop failed (exit $rc)"
        echo "false"
    fi
}

run_flash() {
    log "Starting full flash sequence..."
    DYLD_LIBRARY_PATH="$LIBUSB_PATH" sudo -S "$VENV_PY" \
        "$PROJECT/scripts/04_flash_partitions.py" \
        --resume 2>&1 | tee -a "$LOG_FILE"
    
    local rc=$?
    if [ $rc -eq 0 ]; then
        log "✅ Flash complete!"
        echo "success"
    else
        log "❌ Flash failed (exit $rc)"
        echo "failed"
    fi
}

# Main loop
log "═══ Watch Service Started ═══"
log "Monitoring for Nothing Phone 2 in EDL mode..."
log "Poll interval: 2s | Auto-flash: enabled | Retry on disconnect: yes"

while true; do
    state=$(device_in_edl)
    
    if [ "$state" = "nothing_phone2_edl" ]; then
        log "🔍 Nothing Phone 2 detected in EDL mode (C7BBC638)!"
        
        # Verify communication
        nop_ok=$(run_edl_nop)
        
        if [ "$nop_ok" = "true" ]; then
            # Proceed with flash
            result=$(run_flash)
            
            if [ "$result" = "success" ]; then
                log "✅ Recovery complete — device should be rebooting"
                
                # Wait for device to disappear (reboot)
                log "Waiting for device to disconnect (reboot)..."
                for i in $(seq 1 30); do
                    if [ "$(device_present)" = "false" ]; then
                        log "Device disconnected (good)"
                        break
                    fi
                    sleep 2
                done
                
                # Wait for re-enumeration (if it comes back in EDL)
                log "Monitoring for re-enumeration..."
                sleep 5
            else
                log "⚠️  Flash failed — will keep monitoring and retry on next appearance"
            fi
        else
            log "⚠️  edl nop failed — device may be in partial EDL state"
            log "Attempting device re-enumeration (clear IN halt via edl CLI reset)..."
            DYLD_LIBRARY_PATH="$LIBUSB_PATH" sudo -S "$VENV_EDL" \
                --vid=0x05c6 --pid=0x9008 \
                --loader="$LOADER" \
                --memory=ufs reset 2>&1 | tail -5 >> "$LOG_FILE" 2>&1 || true
        fi
        
    elif [ "$state" = "edl_other" ]; then
        log "🔍 Generic QUSB_BULK detected (different device)"
    fi
    
    # Brief pause before next poll
    sleep 2
done
