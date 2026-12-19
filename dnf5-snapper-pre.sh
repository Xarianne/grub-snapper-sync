#!/usr/bin/env bash
# Helper invoked by libdnf5-plugin-actions on pre_transaction.
# Installed at: /usr/libexec/grub-snapper-sync/dnf5-snapper-pre
#
# IMPORTANT: libdnf5-plugin-actions parses stdout lines as `tmp.<key>=<val>`
# directives. All diagnostic output MUST go to stderr or syslog.

set -euo pipefail

SNAPPER_CONFIG="${DNF5_SNAPPER_CONFIG:-root}"
SYNC_BIN="$(command -v grub-snapper-sync 2>/dev/null || echo /usr/bin/grub-snapper-sync)"

if [[ "${DNF5_SNAPPER_SKIP:-0}" == "1" ]]; then
    exit 0
fi

if [[ "$(id -u)" -ne 0 ]]; then
    exit 0
fi

if ! command -v snapper >/dev/null 2>&1; then
    echo "dnf5-snapper-pre: snapper not installed; skipping snapshot." >&2
    exit 0
fi

if [[ ! -f "/etc/snapper/configs/${SNAPPER_CONFIG}" ]]; then
    echo "dnf5-snapper-pre: snapper config '${SNAPPER_CONFIG}' not found; skipping." >&2
    exit 0
fi

dnf_pid="${1:-}"
cmd_desc="dnf5 transaction"
if [[ -n "${dnf_pid}" && -r "/proc/${dnf_pid}/cmdline" ]]; then
    raw_cmd="$(tr '\0' ' ' < "/proc/${dnf_pid}/cmdline" | sed -E 's/[[:space:]]+/ /g; s/^ //; s/ $//')"
    if [[ -n "${raw_cmd}" ]]; then
        cmd_desc="${raw_cmd:0:120}"
    fi
fi

pre_num="$(
    snapper -c "${SNAPPER_CONFIG}" create \
        --type pre \
        --cleanup-algorithm number \
        --print-number \
        --description "${cmd_desc}" \
        --userdata "important=yes" \
        2>/dev/null
)" || {
    echo "dnf5-snapper-pre: failed to create pre snapshot." >&2
    exit 0
}

pre_num="$(printf '%s' "${pre_num}" | tr -d '[:space:]')"
if [[ ! "${pre_num}" =~ ^[0-9]+$ ]]; then
    echo "dnf5-snapper-pre: unexpected snapshot ID '${pre_num}'." >&2
    exit 0
fi

# Pin the exact pre-transaction vmlinuz & initramfs BEFORE DNF5 can prune old
# kernels or run dracut rebuilds during the transaction.
# If /boot is too full, grub-snapper-sync offers to delete old snapshots (in a
# TTY) or sends a desktop notification and exits 75 to abort when configured.
sync_rc=0
if [[ -x "${SYNC_BIN}" ]]; then
    sync_args=(--quiet --current-snapshot "${pre_num}")
    if [[ -n "${DNF5_SNAPPER_CONFIG:-}" ]]; then
        sync_args+=(--snapper-config "${DNF5_SNAPPER_CONFIG}")
    fi
    "${SYNC_BIN}" "${sync_args[@]}" >&2 || sync_rc=$?
fi

if [[ "${sync_rc}" -eq 75 ]]; then
    # Remove the unused 'pre' snapshot so an aborted transaction leaves no orphan.
    snapper -c "${SNAPPER_CONFIG}" delete "${pre_num}" >/dev/null 2>&1 || true
    echo "dnf5-snapper-pre: aborting transaction due to insufficient /boot space (bypass with DNF5_SNAPPER_SKIP=1)." >&2
    exit 75
elif [[ "${sync_rc}" -ne 0 ]]; then
    echo "dnf5-snapper-pre: grub-snapper-sync reported an error (rc=${sync_rc})." >&2
fi

cmd_b64="$(printf '%s' "${cmd_desc}" | base64 -w 0)"

# Export variables to post_transaction via libdnf5-plugin-actions stdout protocol.
printf 'tmp.snapper_pre_number=%s\n' "${pre_num}"
printf 'tmp.snapper_cmd_b64=%s\n' "${cmd_b64}"
