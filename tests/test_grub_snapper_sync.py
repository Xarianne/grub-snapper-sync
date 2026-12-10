#!/usr/bin/env python3
"""Unit and integration tests for grub-snapper-sync."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPT_PATH = Path(__file__).resolve().parent.parent / "grub-snapper-sync.py"


def load_module():
    loader = importlib.machinery.SourceFileLoader("grub_snapper_sync", str(SCRIPT_PATH))
    spec = importlib.util.spec_from_loader("grub_snapper_sync", loader)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    import sys
    sys.modules["grub_snapper_sync"] = module
    loader.exec_module(module)
    return module


GSS = load_module()


class TestParsingAndRewriting(unittest.TestCase):
    def test_parse_snapper_csv_skips_zero_and_handles_quotes(self):
        sample = (
            "number,type,pre-number,date,description,cleanup,userdata\n"
            "0,single,,,current,,\n"
            '10,pre,,2026-12-01 10:00:00,"dnf install ""foo, bar""; baz",number,important=yes\n'
            "11,post,10,2026-12-01 10:01:00,dnf upgrade,number,important=yes\n"
        )
        snaps = GSS.parse_snapper_csv(sample)
        self.assertEqual([s.id for s in snaps], [11, 10])
        self.assertEqual(snaps[1].description, 'dnf install "foo, bar"; baz')

    def test_parse_version_key_natural_ordering(self):
        versions = [
            "6.12.9-200.fc41.x86_64",
            "6.12.10-200.fc41.x86_64",
            "6.13.1-100.fc42.x86_64",
            "6.12.10-100.fc41.x86_64",
        ]
        ordered = sorted(versions, key=GSS.parse_version_key, reverse=True)
        self.assertEqual(
            ordered,
            [
                "6.13.1-100.fc42.x86_64",
                "6.12.10-200.fc41.x86_64",
                "6.12.10-100.fc41.x86_64",
                "6.12.9-200.fc41.x86_64",
            ],
        )

    def test_rewrite_kernel_options_preserves_luks_and_mount_opts(self):
        base = (
            "BOOT_IMAGE=/vmlinuz-6.12.8 root=UUID=1111-2222 ro "
            "rootflags=subvol=root,compress=zstd:1,subvolid=256 "
            "rd.luks.uuid=luks-aaaa-bbbb rhgb quiet"
        )
        rewritten = GSS.rewrite_kernel_options(
            base,
            "@snapshots/42/snapshot",
            enable_overlayfs=True,
            overlayfs_params="rd.live.overlay.overlayfs=1",
        )
        self.assertNotIn("BOOT_IMAGE=", rewritten)
        self.assertNotIn("subvolid=", rewritten)
        self.assertIn("rd.luks.uuid=luks-aaaa-bbbb", rewritten)
        self.assertIn("rootflags=subvol=@snapshots/42/snapshot,compress=zstd:1", rewritten)
        self.assertIn("rd.live.overlay.overlayfs=1", rewritten)

    def test_rewrite_kernel_options_adds_rootflags_if_absent(self):
        rewritten = GSS.rewrite_kernel_options("root=UUID=1111 ro quiet", "@snapshots/7/snapshot")
        self.assertEqual(rewritten, "root=UUID=1111 ro quiet rootflags=subvol=@snapshots/7/snapshot")

    def test_grub_single_quote_escaping(self):
        quoted = GSS.grub_single_quote("it's a\ntest")
        self.assertEqual(quoted, "'it'\\''s a test'")


class TestEndToEndSync(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.boot = self.root / "boot"
        self.snapshots = self.root / ".snapshots"
        self.bls = self.boot / "loader" / "entries"
        self.grub_cfg = self.boot / "grub2" / "snapshots.cfg"

        self.boot.mkdir(parents=True)
        self.snapshots.mkdir(parents=True)
        self.bls.mkdir(parents=True)

        self.cfg = GSS.Config(
            snapper_config="root",
            snapshots_dir=self.snapshots,
            snapshots_subvol="@snapshots",
            boot_dir=self.boot,
            kernel_store_dir=self.boot / "snapshot-kernels",
            snapshot_boot_dir=self.boot / "snapshots",
            grub_snapshots_cfg=self.grub_cfg,
            bls_entries_dir=self.bls,
            lock_file=self.root / "sync.lock",
            min_free_boot_mb=1,
            selinux_restorecon=False,
            validate_grub_cfg=False,
            max_entries=10,
        )

    def tearDown(self):
        self.tmp.cleanup()

    def _install_boot_kernel(self, kver: str, vmlinuz_data: bytes, initrd_data: bytes):
        (self.boot / f"vmlinuz-{kver}").write_bytes(vmlinuz_data)
        (self.boot / f"initramfs-{kver}.img").write_bytes(initrd_data)
        (self.bls / f"machineid-{kver}.conf").write_text(
            f"title Fedora ({kver})\n"
            f"version {kver}\n"
            f"linux /vmlinuz-{kver}\n"
            f"initrd /initramfs-{kver}.img\n"
            f"options root=UUID=root-uuid ro rootflags=subvol=root rd.luks.uuid=luks-9999 rhgb quiet\n",
            encoding="utf-8",
        )

    def _create_snapshot_fs(self, snap_id: int, kvers: list[str]):
        for kver in kvers:
            mod_dir = self.snapshots / str(snap_id) / "snapshot" / "usr" / "lib" / "modules" / kver
            mod_dir.mkdir(parents=True, exist_ok=True)
            (mod_dir / "modules.dep").write_text("", encoding="utf-8")

    def _make_snap(self, snap_id: int, desc: str = "test", snap_type: str = "single"):
        return GSS.Snapshot(
            id=snap_id,
            snap_type=snap_type,
            pre_number="",
            date="2026-12-07 12:00:00",
            description=desc,
        )

    def test_hardlink_dedup_drift_immunity_pruning_and_gc(self):
        k1 = "6.12.5-200.fc41.x86_64"
        k2 = "6.12.8-200.fc41.x86_64"
        self._install_boot_kernel(k1, b"vmlinuz-k1", b"initrd-k1-v1")
        self._create_snapshot_fs(1, [k1])
        self._create_snapshot_fs(2, [k1])

        snaps = [self._make_snap(2, "second 'quoted'"), self._make_snap(1, "first")]

        with (
            mock.patch.object(GSS, "list_snapper_snapshots", return_value=snaps),
            mock.patch.object(GSS, "detect_boot_uuid", return_value="BOOT-UUID-1234"),
        ):
            rc = GSS.perform_sync(self.cfg, dry_run=False)
        self.assertEqual(rc, 0)

        # Both snapshots share the exact same hardlinked inode (nlink == 3: store + #1 + #2).
        v1 = self.cfg.snapshot_boot_dir / "1" / "vmlinuz"
        v2 = self.cfg.snapshot_boot_dir / "2" / "vmlinuz"
        i1 = self.cfg.snapshot_boot_dir / "1" / "initramfs.img"
        self.assertEqual(v1.stat().st_ino, v2.stat().st_ino)
        self.assertEqual(v1.stat().st_nlink, 3)
        self.assertEqual(stat.S_IMODE(v1.stat().st_mode), 0o755)
        self.assertEqual(stat.S_IMODE(i1.stat().st_mode), 0o600)

        store_dirs = list(self.cfg.kernel_store_dir.iterdir())
        self.assertEqual(len(store_dirs), 1)
        original_store_dir = store_dirs[0]

        # Simulate dracut rebuild causing initramfs drift on k1, plus new snapshot #3.
        (self.boot / f"initramfs-{k1}.img").write_bytes(b"initrd-k1-v2-rebuilt")
        self._create_snapshot_fs(3, [k1])
        snaps.insert(0, self._make_snap(3, "after dracut rebuild"))

        with (
            mock.patch.object(GSS, "list_snapper_snapshots", return_value=snaps),
            mock.patch.object(GSS, "detect_boot_uuid", return_value="BOOT-UUID-1234"),
        ):
            GSS.perform_sync(self.cfg, dry_run=False)

        # Snapshot #1 and #2 keep original initramfs; snapshot #3 gets the rebuilt one!
        self.assertEqual((self.cfg.snapshot_boot_dir / "1" / "initramfs.img").read_bytes(), b"initrd-k1-v1")
        self.assertEqual((self.cfg.snapshot_boot_dir / "3" / "initramfs.img").read_bytes(), b"initrd-k1-v2-rebuilt")
        self.assertEqual(len(list(self.cfg.kernel_store_dir.iterdir())), 2)

        # Simulate DNF installing k2 and pruning k1 completely from /boot!
        (self.boot / f"vmlinuz-{k1}").unlink()
        (self.boot / f"initramfs-{k1}.img").unlink()
        (self.bls / f"machineid-{k1}.conf").unlink()
        self._install_boot_kernel(k2, b"vmlinuz-k2", b"initrd-k2")
        self._create_snapshot_fs(4, [k1, k2])
        snaps.insert(0, self._make_snap(4, "upgraded to k2", "post"))

        with (
            mock.patch.object(GSS, "list_snapper_snapshots", return_value=snaps),
            mock.patch.object(GSS, "detect_boot_uuid", return_value="BOOT-UUID-1234"),
        ):
            GSS.perform_sync(self.cfg, dry_run=False)

        # Snapshot #1 still survives kernel pruning; snapshot #4 uses k2.
        self.assertTrue((self.cfg.snapshot_boot_dir / "1" / "vmlinuz").is_file())
        self.assertEqual((self.cfg.snapshot_boot_dir / "4" / "vmlinuz").read_bytes(), b"vmlinuz-k2")

        cfg_text = self.grub_cfg.read_text(encoding="utf-8")
        self.assertIn("submenu 'Btrfs Snapshots'", cfg_text)
        self.assertIn("search --no-floppy --fs-uuid --set=root BOOT-UUID-1234", cfg_text)
        self.assertIn("linux /snapshots/4/vmlinuz", cfg_text)
        self.assertIn("rootflags=subvol=@snapshots/4/snapshot", cfg_text)
        self.assertIn("rd.luks.uuid=luks-9999", cfg_text)
        self.assertIn("second '\\''quoted'\\''", cfg_text)

        # Now delete snapshots #1 and #2 -> original_store_dir nlink drops to 1 -> GC'd!
        remaining = [s for s in snaps if s.id not in (1, 2)]
        with (
            mock.patch.object(GSS, "list_snapper_snapshots", return_value=remaining),
            mock.patch.object(GSS, "detect_boot_uuid", return_value="BOOT-UUID-1234"),
        ):
            GSS.perform_sync(self.cfg, dry_run=False)

        self.assertFalse((self.cfg.snapshot_boot_dir / "1").exists())
        self.assertFalse((self.cfg.snapshot_boot_dir / "2").exists())
        self.assertFalse(original_store_dir.exists())
        self.assertEqual(len(list(self.cfg.kernel_store_dir.iterdir())), 2)  # #3 and #4 remain
        cfg_text_after = self.grub_cfg.read_text(encoding="utf-8")
        self.assertNotIn("snapper-1", cfg_text_after)
        self.assertNotIn("snapper-2", cfg_text_after)
        self.assertIn("snapper-3", cfg_text_after)
        self.assertIn("snapper-4", cfg_text_after)

    def test_dry_run_makes_zero_filesystem_changes(self):
        k1 = "6.12.5-200.fc41.x86_64"
        self._install_boot_kernel(k1, b"vmlinuz-k1", b"initrd-k1")
        self._create_snapshot_fs(1, [k1])
        snaps = [self._make_snap(1, "dry run snap")]

        with (
            mock.patch.object(GSS, "list_snapper_snapshots", return_value=snaps),
            mock.patch.object(GSS, "detect_boot_uuid", return_value="BOOT-UUID-1234"),
        ):
            rc = GSS.perform_sync(self.cfg, dry_run=True)

        self.assertEqual(rc, 0)
        self.assertFalse(self.cfg.kernel_store_dir.exists())
        self.assertFalse(self.cfg.snapshot_boot_dir.exists())
        self.assertFalse(self.grub_cfg.exists())

    def test_insufficient_boot_space_skips_copy_safely(self):
        k1 = "6.12.5-200.fc41.x86_64"
        self._install_boot_kernel(k1, b"vmlinuz-k1", b"initrd-k1")
        self._create_snapshot_fs(1, [k1])
        self.cfg.min_free_boot_mb = 10_000_000  # Impossibly high reserve
        snaps = [self._make_snap(1, "no space")]

        with (
            mock.patch.object(GSS, "list_snapper_snapshots", return_value=snaps),
            mock.patch.object(GSS, "detect_boot_uuid", return_value="BOOT-UUID-1234"),
        ):
            rc = GSS.perform_sync(self.cfg, dry_run=False)

        self.assertEqual(rc, 0)
        self.assertFalse((self.cfg.snapshot_boot_dir / "1").exists())


class TestPromotionAndBootDetection(unittest.TestCase):
    def test_detect_booted_snapshot_id_nested_and_flat(self):
        nested_cmd = (
            "BOOT_IMAGE=/snapshots/3/vmlinuz root=UUID=1234 ro "
            "rootflags=subvol=root/.snapshots/3/snapshot,compress=zstd:1 rd.overlay=1"
        )
        flat_cmd = "root=UUID=1234 ro rootflags=subvol=@snapshots/42/snapshot rd.overlay=1"
        normal_cmd = "root=UUID=1234 ro rootflags=subvol=root rhgb quiet"

        self.assertEqual(GSS.detect_booted_snapshot_id(nested_cmd), 3)
        self.assertEqual(GSS.detect_booted_snapshot_id(flat_cmd), 42)
        self.assertIsNone(GSS.detect_booted_snapshot_id(normal_cmd))

    def test_parse_fstab_root(self):
        with tempfile.TemporaryDirectory() as td:
            fstab = Path(td) / "fstab"
            fstab.write_text(
                "# comment\n"
                "UUID=aaaa-bbbb / btrfs subvol=root,compress=zstd:1 0 0\n"
                "UUID=cccc-dddd /boot ext4 defaults 1 2\n",
                encoding="utf-8",
            )
            uuid, subvol = GSS.parse_fstab_root(fstab)
            self.assertEqual(uuid, "aaaa-bbbb")
            self.assertEqual(subvol, "root")

    def test_restore_pruned_boot_kernel_and_bls_entry(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            boot = root / "boot"
            bls = boot / "loader" / "entries"
            snap_boot = boot / "snapshots" / "7"
            bls.mkdir(parents=True)
            snap_boot.mkdir(parents=True)

            kver = "7.2.11-300.fc45.x86_64"
            (snap_boot / "vmlinuz").write_bytes(b"old-kernel-bytes")
            (snap_boot / "initramfs.img").write_bytes(b"old-initrd-bytes")
            (snap_boot / "meta.json").write_text(
                '{"snapshot_id": 7, "kernel_version": "'
                + kver
                + '", "store_key": "k-hash", '
                '"base_options": "root=UUID=1111 ro rootflags=subvol=root rd.luks.uuid=luks-x quiet"}\n',
                encoding="utf-8",
            )

            cfg = GSS.Config(
                boot_dir=boot,
                snapshot_boot_dir=boot / "snapshots",
                bls_entries_dir=bls,
                selinux_restorecon=False,
            )

            with mock.patch.object(GSS.shutil, "which", return_value=None):
                GSS._restore_boot_kernel_if_missing(7, "root", cfg, dry_run=False)

            self.assertEqual((boot / f"vmlinuz-{kver}").read_bytes(), b"old-kernel-bytes")
            self.assertEqual((boot / f"initramfs-{kver}.img").read_bytes(), b"old-initrd-bytes")
            self.assertEqual(stat.S_IMODE((boot / f"initramfs-{kver}.img").stat().st_mode), 0o600)

            bls_files = list(bls.glob(f"*-{kver}.conf"))
            self.assertEqual(len(bls_files), 1)
            bls_text = bls_files[0].read_text(encoding="utf-8")
            self.assertIn("rootflags=subvol=root", bls_text)
            self.assertNotIn("rd.overlay", bls_text)

    def test_promote_nested_layout_moves_snapshots_and_backs_up_root(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            top = base / "top"
            boot = base / "boot"
            fstab = base / "fstab"
            top.mkdir()
            boot.mkdir()
            fstab.write_text("UUID=btrfs-uuid / btrfs subvol=root,compress=zstd:1 0 0\n", encoding="utf-8")

            # Existing nested layout: top/root/.snapshots/3/snapshot
            (top / "root" / ".snapshots" / "3" / "snapshot").mkdir(parents=True)
            (top / "root" / ".snapshots" / "3" / "snapshot" / "etc").mkdir()
            (top / "root" / "NEW_BROKEN_FILE").write_text("broken", encoding="utf-8")

            cfg = GSS.Config(
                boot_dir=boot,
                snapshot_boot_dir=boot / "snapshots",
                bls_entries_dir=boot / "loader" / "entries",
                lock_file=base / "lock",
                selinux_restorecon=False,
            )

            def fake_run_cmd(cmd, **kwargs):
                if cmd[0].endswith("btrfs") and cmd[1:3] == ["subvolume", "snapshot"]:
                    src, dst = Path(cmd[3]), Path(cmd[4])
                    dst.mkdir(parents=True)
                    (dst / "etc").mkdir()
                    # Simulate Btrfs empty stub dir for nested .snapshots
                    (dst / ".snapshots").mkdir()
                return mock.Mock(returncode=0, stdout="", stderr="")

            with (
                mock.patch.object(GSS.tempfile, "mkdtemp", return_value=str(top)),
                mock.patch.object(GSS.shutil, "which", side_effect=lambda x: f"/usr/bin/{x}"),
                mock.patch.object(GSS, "run_cmd", side_effect=fake_run_cmd),
            ):
                rc = GSS.promote_snapshot(3, cfg, dry_run=False, fstab_path=fstab)

            self.assertEqual(rc, 0)
            # New root exists without NEW_BROKEN_FILE, and nested .snapshots/3/snapshot moved into it!
            self.assertTrue((top / "root" / "etc").is_dir())
            self.assertFalse((top / "root" / "NEW_BROKEN_FILE").exists())
            self.assertTrue((top / "root" / ".snapshots" / "3" / "snapshot").is_dir())
            # Old root backed up with NEW_BROKEN_FILE preserved
            backups = list(top.glob("root_backup_*"))
            self.assertEqual(len(backups), 1)
            self.assertTrue((backups[0] / "NEW_BROKEN_FILE").is_file())


if __name__ == "__main__":
    unittest.main()
