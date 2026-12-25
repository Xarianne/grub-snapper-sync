# GRUB Snapper Sync [![Copr build status](https://copr.fedorainfracloud.org/coprs/xariann/tools/package/grub-snapper-sync/status_image/last_build.png)](https://copr.fedorainfracloud.org/coprs/xariann/tools/package/grub-snapper-sync/)

Bootable Btrfs snapshots for Fedora GRUB2: a Fedora-native replacement for `grub-btrfs` inspired by `limine-snapper-sync`. Works out of the box with **LUKS2 full-disk encryption** (encrypted Btrfs root + separate `ext4` `/boot`), **stock signed Secure Boot**, and **SELinux Enforcing**. Recommend /boot partition size 2 to 4 GB. 

## In Plain English

1. **One saved copy per unique kernel:** Whenever a snapshot is taken, it finds the exact kernel files that snapshot needs in `/boot` and saves a copy in a shared folder (`/boot/snapshot-kernels/`), tagged with a unique fingerprint of its contents. If five snapshots use the same kernel, only **one** real copy is stored so `/boot` doesn't fill up.
2. **A link for each snapshot:** Each snapshot gets its own folder (`/boot/snapshots/<number>/`) with links pointing straight to its matching kernel copy, plus a small note recording its startup settings.
3. **Keeping the right copy matched:**
   * **Saves before updates run:** Right before DNF installs or removes anything, it takes a "before" snapshot and locks in its kernel copy *before* DNF can delete or overwrite the live one in `/boot`.
   * **Never swaps it out later:** Once a snapshot is paired with a kernel copy, that pairing is left alone—even when future updates replace your main kernel.
   * **Guards `/boot` free space:** Before saving a new kernel copy, it makes sure at least 150 MiB stays free on `/boot` (by default)—stopping and warning you instead of silently skipping the snapshot (see [When `/boot` Runs Low on Space](#when-boot-runs-low-on-space)).
   * **Cleans up automatically:** When you delete old snapshots, it removes their folders and automatically discards any saved kernel copy that no remaining snapshot is using anymore.
   * **Puts it back if you roll back:** If you restore an older snapshot whose kernel DNF already removed from `/boot`, it copies that snapshot's saved kernel back into place so your restored system boots normally.

## Why & How It Works

* **No more unbootable snapshots from kernel mismatches:** On Fedora, `/boot` lives outside your Btrfs root when you encrypt your main drive. When DNF removes old kernels or rebuilds `initramfs`, older snapshots can lose their matching kernel and fail to boot. `grub-snapper-sync` saves each snapshot's exact `vmlinuz` and `initramfs` in a content-addressed store (`/boot/snapshot-kernels/`) and hardlinks snapshots that share the same bundle into `/boot/snapshots/<id>/`, so zero extra space is wasted and old snapshots stay bootable even across major Fedora upgrades.
* **Works with LUKS encryption & stock Secure Boot:** Preserves your existing encrypted root unlock parameters (`rd.luks.uuid=...`) and boots Fedora's stock signed kernels via a clean **Btrfs Snapshots** GRUB submenu (`/boot/grub2/snapshots.cfg`, sourced automatically by `/boot/grub2/custom.cfg`). No custom Secure Boot keys needed.
* **Fully automatic:** Takes pre/post snapshots around every `dnf5` transaction (`libdnf5-plugin-actions`), watches `/.snapshots` via `grub-snapper-sync.path` for manual or scheduled snapshots, garbage-collects unreferenced kernel bundles from `/boot` automatically, and restores SELinux labels.
* **Boots straight to desktop & promotes in one click:** Bundles Dracut OverlayFS support (`rd.overlay=1`) so read-only snapshots boot into a temporary writable desktop session in RAM. When you log into a snapshot, a notification offers **Promote to Working Root** (or run `sudo grub-snapper-sync --promote`), which backs up your old root (`root_backup_<timestamp>`), makes the snapshot your permanent writable `root` (supporting both nested `root/.snapshots` and flat `@snapshots`), and restores its kernel/BLS entry to `/boot` if it was previously pruned. **Reboot into your normal Fedora GRUB entry afterwards** to exit the temporary RAM overlay and use the restored system (the prompt offers to reboot right away).

## When `/boot` Runs Low on Space

If saving a snapshot's kernel would leave less than **150 MiB** free on `/boot` (configurable via `min_free_boot_mb`), `grub-snapper-sync` won't quietly skip the snapshot and leave you thinking you have a bootable backup:

* **In a terminal (e.g. `sudo dnf upgrade`):** It pauses before the update runs, shows how much space is missing, and lists the exact older snapshots whose saved kernel can be removed to free space (preferring automatic snapshots before manually created ones). You can choose to:
  * **`[d]` Delete & retry:** Delete those suggested older snapshots right away, free the space on `/boot`, and continue the update with a bootable snapshot.
  * **`[c]` Continue anyway:** Run the update without adding a bootable GRUB entry for the new snapshot (the Btrfs snapshot itself is still saved in `/.snapshots`).
  * **`[a]` Abort (default):** Cancel the update cleanly and remove the unused "before" snapshot so nothing is left behind.
* **During unattended or GUI updates (no terminal):** It won't hang waiting for input. By default it **stops** the update and pops up a critical desktop notification telling you which older snapshots you can delete to free space.
* **Customizing or bypassing:** You can change the unattended behavior in `/etc/grub-snapper-sync.conf` (`on_insufficient_boot_space = abort` or `continue`, `notify_on_low_space = true` or `false`), or skip the DNF5 snapshot hook for a single command with `sudo DNF5_SNAPPER_SKIP=1 dnf ...`.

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
