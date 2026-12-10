# GRUB Snapper Sync [![Copr build status](https://copr.fedorainfracloud.org/coprs/xariann/tools/package/grub-snapper-sync/status_image/last_build.png)](https://copr.fedorainfracloud.org/coprs/xariann/tools/package/grub-snapper-sync/)

Bootable Btrfs snapshots for Fedora GRUB2: a Fedora-native replacement for `grub-btrfs` inspired by `limine-snapper-sync`. Works out of the box with **LUKS2 full-disk encryption** (encrypted Btrfs root + separate `ext4` `/boot`), **stock signed Secure Boot**, and **SELinux Enforcing**.

## Why & How It Works

* **No more unbootable snapshots from kernel mismatches:** On Fedora, `/boot` lives outside your Btrfs root when you encrypt your main drive. When DNF removes old kernels or rebuilds `initramfs`, older snapshots can lose their matching kernel and fail to boot. `grub-snapper-sync` saves each snapshot's exact `vmlinuz` and `initramfs` in a content-addressed store (`/boot/snapshot-kernels/`) and hardlinks snapshots that share the same bundle into `/boot/snapshots/<id>/`, so zero extra space is wasted and old snapshots stay bootable even across major Fedora upgrades.
* **Works with LUKS encryption & stock Secure Boot:** Preserves your existing encrypted root unlock parameters (`rd.luks.uuid=...`) and boots Fedora's stock signed kernels via a clean **Btrfs Snapshots** GRUB submenu (`/boot/grub2/snapshots.cfg`, sourced automatically by `/boot/grub2/custom.cfg`). No custom Secure Boot keys needed.
* **Fully automatic:** Takes pre/post snapshots around every `dnf5` transaction (`libdnf5-plugin-actions`), watches `/.snapshots` via `grub-snapper-sync.path` for manual or scheduled snapshots, garbage-collects unreferenced kernel bundles from `/boot` automatically, and restores SELinux labels.
* **Boots straight to desktop & promotes in one click:** Bundles Dracut OverlayFS support (`rd.overlay=1`) so read-only snapshots boot into a temporary writable desktop session in RAM. When you log into a snapshot, a notification offers **Promote to Working Root** (or run `sudo grub-snapper-sync --promote`), which backs up your old root (`root_backup_<timestamp>`), makes the snapshot your permanent writable `root` (supporting both nested `root/.snapshots` and flat `@snapshots`), and restores its kernel/BLS entry to `/boot` if it was previously pruned. **Reboot into your normal Fedora GRUB entry afterwards** to exit the temporary RAM overlay and use the restored system (the prompt offers to reboot right away).

## Install

Make sure Snapper is configured for `/` first (`sudo snapper -c root create-config /`), then install from the [xariann/tools](https://copr.fedorainfracloud.org/coprs/xariann/tools/) Copr repository:

```bash
sudo dnf copr enable xariann/tools
sudo dnf install grub-snapper-sync
```

Installation automatically enables `grub-snapper-sync.path`, unhides the GRUB menu, enables the Dracut `overlayfs` module in your initramfs, and syncs your existing snapshots.

## Usage

```bash
sudo grub-snapper-sync --status            # Show synced snapshots and /boot usage
sudo grub-snapper-sync --dry-run --verbose # Preview changes without touching /boot
sudo grub-snapper-sync --promote           # Promote the booted snapshot to working root (reboot after)
sudo grub-snapper-sync --promote <ID>      # Promote a specific snapshot ID
```

Configuration lives in `/etc/grub-snapper-sync.conf`.

## Development & Testing

```bash
python3 -m unittest discover -s tests -v
```

Build an SRPM locally:

```bash
make -f .copr/Makefile srpm outdir=. spec=grub-snapper-sync.spec
```

## License

GPL-3.0-or-later.
