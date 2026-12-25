# GRUB Snapper Sync [![Copr build status](https://copr.fedorainfracloud.org/coprs/xariann/tools/package/grub-snapper-sync/status_image/last_build.png)](https://copr.fedorainfracloud.org/coprs/xariann/tools/package/grub-snapper-sync/)

Bootable Btrfs snapshots for Fedora GRUB2—a Fedora-native replacement for `grub-btrfs` inspired by `limine-snapper-sync`. Works out of the box with **LUKS2 full-disk encryption** (encrypted Btrfs root + separate `ext4` `/boot`), **stock signed Secure Boot** (no custom keys needed), and **SELinux Enforcing**. Recommended `/boot` size: **2–4 GB**.

## How It Works

On Fedora encrypted installs, `/boot` sits outside your Btrfs root. When `dnf5` removes old kernels or rebuilds `initramfs`, older snapshots can lose their matching boot files and fail to boot. `grub-snapper-sync` prevents that in a few ways:

- **Deduplicated kernel store:** When a snapshot is taken, its `vmlinuz` and `initramfs` are saved once in a shared folder (`/boot/snapshot-kernels/`), named after a fingerprint of the files. Snapshots that share a kernel reuse the same bundle instead of duplicating it.
- **Per-snapshot links:** Each snapshot gets `/boot/snapshots/<id>/` with hardlinks to its matching kernel bundle plus startup metadata, and is exposed under a **Btrfs Snapshots** GRUB submenu (`/boot/grub2/snapshots.cfg`, sourced by `/boot/grub2/custom.cfg`) while preserving `rd.luks.uuid=...`.
- **Automatic hooks & cleanup:** `libdnf5-plugin-actions` takes pre/post snapshots around `dnf5` transactions, and `grub-snapper-sync.path` watches `/.snapshots` for manual or scheduled snapshots. Deleting old snapshots garbage-collects unreferenced kernel bundles from `/boot` and restores SELinux labels.
- **Bootable RAM overlay & one-click promotion:** Dracut OverlayFS (`rd.overlay=1`) lets read-only snapshots boot into a temporary writable desktop session in RAM. From there, a desktop notification (or `--promote`) backs up the previous root as `root_backup_<timestamp>`, promotes the snapshot to permanent `root` (supporting both nested `root/.snapshots` and flat `@snapshots`), and restores its kernel/BLS entry if it was pruned. Reboot into your normal Fedora GRUB entry afterwards to leave the overlay.

## When `/boot` Runs Low on Space

Before saving a kernel bundle, `grub-snapper-sync` checks that at least **150 MiB** stays free on `/boot` (configurable via `min_free_boot_mb`) so you aren't left with a false sense of a bootable backup:

- **Interactive terminal (`dnf5`):** Pauses before the update, shows the shortfall, and lists older snapshots whose bundles can be removed (preferring automatic snapshots over manual ones):
  - **`[d]` Delete & retry:** Remove those suggested older snapshots and continue with a bootable snapshot.
  - **`[c]` Continue anyway:** Run the update without adding a GRUB snapshot entry (the Btrfs snapshot itself stays in `/.snapshots`).
  - **`[a]` Abort (default):** Cancel the update and remove the unused "before" snapshot.
- **Unattended / GUI updates:** Does not hang waiting for input; stops the update by default and sends a critical desktop notification listing candidate snapshots to free space.
- **Config & bypass:** Adjust `/etc/grub-snapper-sync.conf` (`on_insufficient_boot_space = abort` or `continue`, `notify_on_low_space = true` or `false`), or skip the DNF5 hook for one command with `sudo DNF5_SNAPPER_SKIP=1 dnf ...`.

## Install

Initialize Snapper for `/` first (`sudo snapper -c root create-config /`), then install from the [xariann/tools](https://copr.fedorainfracloud.org/coprs/xariann/tools/) Copr repo:

```bash
sudo dnf copr enable xariann/tools
sudo dnf install grub-snapper-sync
```

This enables `grub-snapper-sync.path`, unhides the GRUB menu, enables the Dracut `overlayfs` module in your initramfs, and syncs existing snapshots.

## Usage

```bash
sudo grub-snapper-sync --status            # Show synced snapshots and /boot usage
sudo grub-snapper-sync --dry-run --verbose # Preview changes without touching /boot
sudo grub-snapper-sync --promote           # Promote booted snapshot to working root (reboot after)
sudo grub-snapper-sync --promote <ID>      # Promote a specific snapshot ID
```

Config file: `/etc/grub-snapper-sync.conf`.

## Development & Testing

```bash
python3 -m unittest discover -s tests -v
make -f .copr/Makefile srpm outdir=. spec=grub-snapper-sync.spec
```

## License

GPL-3.0-or-later.
