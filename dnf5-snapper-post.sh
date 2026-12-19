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
    # Post-transaction runs after packages are already installed, so never abort or prompt.
    # Buffer output so we only add a leading newline if warnings/errors were emitted,
    # avoiding smashing into DNF5's progress bar line without cluttering clean runs.
    sync_args=(--quiet --no-prompt --on-low-space continue)
    if [[ -n "${DNF5_SNAPPER_CONFIG:-}" ]]; then
        sync_args+=(--snapper-config "${DNF5_SNAPPER_CONFIG}")
    fi
    # Suppress redundant desktop popups when stderr is attached to a terminal
    # (e.g. user just interactively chose [c] Continue during pre_transaction).
    if [[ -t 2 ]]; then
        sync_args+=(--no-notify)
    fi
    sync_out=""
    sync_rc=0
    sync_out="$("${SYNC_BIN}" "${sync_args[@]}" 2>&1)" || sync_rc=$?
    if [[ -n "${sync_out}" ]]; then
        printf '\n%s\n' "${sync_out}" >&2
    fi
    if [[ "${sync_rc}" -ne 0 ]]; then
        echo "dnf5-snapper-post: grub-snapper-sync reported an error (rc=${sync_rc})." >&2
    fi
fi
