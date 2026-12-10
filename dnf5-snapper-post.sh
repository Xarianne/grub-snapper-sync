#!/usr/bin/env bash
# Helper invoked by libdnf5-plugin-actions on post_transaction.
# Installed at: /usr/libexec/grub-snapper-sync/dnf5-snapper-post
#
# IMPORTANT: libdnf5-plugin-actions parses stdout lines as `tmp.<key>=<val>`
# directives. All diagnostic output MUST go to stderr or syslog.

set -euo pipefail

SNAPPER_CONFIG="${DNF5_SNAPPER_CONFIG:-root}"
SYNC_BIN="$(command -v grub-snapper-sync 2>/dev/null || echo /usr/bin/grub-snapper-sync)"

pre_num="${1:-}"
cmd_b64="${2:-}"

cleanup_tmp_vars() {
    # Unset temporary variables in libdnf5-plugin-actions.
    printf 'tmp.snapper_pre_number\n'
    printf 'tmp.snapper_cmd_b64\n'
}
trap cleanup_tmp_vars EXIT

if [[ "${DNF5_SNAPPER_SKIP:-0}" == "1" ]]; then
    exit 0
fi

if [[ "$(id -u)" -ne 0 ]]; then
    exit 0
fi

if [[ ! "${pre_num}" =~ ^[0-9]+$ ]]; then
    exit 0
fi

if ! command -v snapper >/dev/null 2>&1; then
    exit 0
fi

cmd_desc="dnf5 transaction"
if [[ -n "${cmd_b64}" ]]; then
    decoded="$(printf '%s' "${cmd_b64}" | base64 -d 2>/dev/null || true)"
    if [[ -n "${decoded}" ]]; then
        cmd_desc="${decoded}"
    fi
fi

snapper -c "${SNAPPER_CONFIG}" create \
    --type post \
    --pre-number "${pre_num}" \
    --cleanup-algorithm number \
    --description "${cmd_desc}" \
    --userdata "important=yes" \
    >&2 || {
    echo "dnf5-snapper-post: failed to create post snapshot for pre #${pre_num}." >&2
}

if [[ -x "${SYNC_BIN}" ]]; then
    "${SYNC_BIN}" --quiet >&2 || echo "dnf5-snapper-post: grub-snapper-sync reported an error." >&2
fi
