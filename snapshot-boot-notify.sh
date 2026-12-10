#!/usr/bin/env bash
# Desktop login prompt when booted into a read-only Btrfs snapshot.
# Installed at: /usr/libexec/grub-snapper-sync/snapshot-boot-notify
#
# Exits immediately and silently on normal boots. When booted into a snapshot
# from GRUB's "Btrfs Snapshots" submenu, shows a desktop notification offering
# to promote the snapshot into the active writable `root` subvolume.

set -euo pipefail

SYNC_BIN="$(command -v grub-snapper-sync 2>/dev/null || echo /usr/bin/grub-snapper-sync)"
if [[ ! -x "${SYNC_BIN}" ]]; then
    exit 0
fi

SNAP_ID="$("${SYNC_BIN}" --booted-snapshot 2>/dev/null || true)"
if [[ -z "${SNAP_ID}" || ! "${SNAP_ID}" =~ ^[0-9]+$ ]]; then
    # Normal boot — nothing to do.
    exit 0
fi

# Give the desktop shell notification daemon a moment to initialize on login.
sleep 3

TITLE="Booted into Btrfs Snapshot #${SNAP_ID}"
BODY="You are running in a temporary RAM overlay (changes are discarded on reboot). Promote this snapshot to make it your permanent writable root?"

ACTION=""
if command -v notify-send >/dev/null 2>&1; then
    ACTION="$(
        notify-send \
            --wait \
            --urgency=normal \
            --app-name="Btrfs Snapshot Boot" \
            --icon=system-reboot \
            --action="promote=Promote to Working Root" \
            --action="dismiss=Dismiss" \
            "${TITLE}" \
            "${BODY}" \
            2>/dev/null || true
    )"
elif command -v zenity >/dev/null 2>&1; then
    if zenity --question \
        --title="${TITLE}" \
        --text="${BODY}" \
        --ok-label="Promote to Working Root" \
        --cancel-label="Dismiss"; then
        ACTION="promote"
    fi
fi

if [[ "${ACTION}" != "promote" ]]; then
    exit 0
fi

if command -v zenity >/dev/null 2>&1; then
    if ! zenity --question \
        --title="Promote Snapshot #${SNAP_ID}?" \
        --width=460 \
        --text="Make Snapshot #${SNAP_ID} your active writable root subvolume?\n\n• Your current root subvolume will be safely backed up as root_backup_<timestamp>.\n• If this snapshot's kernel was pruned from /boot, it will be restored automatically.\n• Reboot afterwards into your normal Fedora GRUB entry to activate."; then
        exit 0
    fi
fi

OUTPUT=""
if OUTPUT="$(pkexec "${SYNC_BIN}" --promote "${SNAP_ID}" 2>&1)"; then
    if command -v zenity >/dev/null 2>&1; then
        if zenity --question \
            --title="Snapshot #${SNAP_ID} Promoted" \
            --width=420 \
            --text="Snapshot #${SNAP_ID} has been promoted to your active writable root.\n\nReboot now into your normal Fedora entry?" \
            --ok-label="Reboot Now" \
            --cancel-label="Reboot Later"; then
            systemctl reboot
        fi
    elif command -v notify-send >/dev/null 2>&1; then
        notify-send --urgency=normal --icon=system-reboot \
            "Snapshot #${SNAP_ID} Promoted" \
            "Reboot into your normal Fedora GRUB entry to activate."
    fi
else
    if command -v zenity >/dev/null 2>&1; then
        zenity --error \
            --title="Snapshot Promotion Failed" \
            --width=500 \
            --text="Failed to promote Snapshot #${SNAP_ID}:\n\n${OUTPUT}"
    elif command -v notify-send >/dev/null 2>&1; then
        notify-send --urgency=critical --icon=dialog-error \
            "Snapshot Promotion Failed" \
            "${OUTPUT}"
    fi
    exit 1
fi
