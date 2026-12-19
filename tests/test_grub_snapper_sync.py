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

    def _make_snap(
        self,
        snap_id: int,
        desc: str = "test",
        snap_type: str = "single",
        cleanup: str = "",
    ):
        return GSS.Snapshot(
            id=snap_id,
            snap_type=snap_type,
            pre_number="",
            date="2026-12-07 12:00:00",
            description=desc,
            cleanup=cleanup,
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

    def test_insufficient_boot_space_abort_default_and_continue_override(self):
        k1 = "6.12.5-200.fc41.x86_64"
        self._install_boot_kernel(k1, b"vmlinuz-k1", b"initrd-k1")
        self._create_snapshot_fs(1, [k1])
        self.cfg.min_free_boot_mb = 10_000_000  # Impossibly high reserve
        snaps = [self._make_snap(1, "no space")]

        with (
            mock.patch.object(GSS, "list_snapper_snapshots", return_value=snaps),
            mock.patch.object(GSS, "detect_boot_uuid", return_value="BOOT-UUID-1234"),
            mock.patch.object(GSS, "send_low_space_notification", return_value=True) as mock_notify,
        ):
            rc_abort = GSS.perform_sync(self.cfg, dry_run=False, interactive=False)
            rc_continue = GSS.perform_sync(
                self.cfg, dry_run=False, interactive=False, on_low_space="continue"
            )

        self.assertEqual(rc_abort, GSS.EXIT_INSUFFICIENT_BOOT_SPACE)
        self.assertEqual(rc_continue, 0)
        self.assertEqual(mock_notify.call_count, 2)
        self.assertIn("stopped", mock_notify.call_args_list[0].args[0].lower())
        self.assertIn("skipped", mock_notify.call_args_list[1].args[0].lower())
        self.assertFalse((self.cfg.snapshot_boot_dir / "1").exists())

        # notify=False suppresses notifications even when cfg.notify_on_low_space is True
        with (
            mock.patch.object(GSS, "list_snapper_snapshots", return_value=snaps),
            mock.patch.object(GSS, "detect_boot_uuid", return_value="BOOT-UUID-1234"),
            mock.patch.object(GSS, "send_low_space_notification", return_value=True) as mock_notify_off,
        ):
            rc_quiet = GSS.perform_sync(
                self.cfg, dry_run=False, interactive=False, on_low_space="continue", notify=False
            )
        self.assertEqual(rc_quiet, 0)
        mock_notify_off.assert_not_called()

    def test_plan_boot_space_cleanup_picks_oldest_bundle_and_excludes_ids(self):
        k1 = "6.12.5-200.fc41.x86_64"
        k2 = "6.12.6-200.fc41.x86_64"
        k3 = "6.12.8-200.fc41.x86_64"
        self._install_boot_kernel(k1, b"a" * 500, b"b" * 500)  # 1000 bytes
        self._create_snapshot_fs(1, [k1])
        self._create_snapshot_fs(2, [k1])
        snaps = [self._make_snap(2, "second"), self._make_snap(1, "first")]

        with (
            mock.patch.object(GSS, "list_snapper_snapshots", return_value=snaps),
            mock.patch.object(GSS, "detect_boot_uuid", return_value="BOOT-UUID-1234"),
        ):
            self.assertEqual(GSS.perform_sync(self.cfg, dry_run=False, interactive=False), 0)

        self._install_boot_kernel(k2, b"c" * 600, b"d" * 600)  # 1200 bytes
        self._create_snapshot_fs(3, [k2])
        snaps.insert(0, self._make_snap(3, "third"))
        with (
            mock.patch.object(GSS, "list_snapper_snapshots", return_value=snaps),
            mock.patch.object(GSS, "detect_boot_uuid", return_value="BOOT-UUID-1234"),
        ):
            self.assertEqual(GSS.perform_sync(self.cfg, dry_run=False, interactive=False), 0)

        self._install_boot_kernel(k3, b"e" * 400, b"f" * 400)  # 800 bytes
        self._create_snapshot_fs(4, [k3])
        snaps.insert(0, self._make_snap(4, "newest"))
        with (
            mock.patch.object(GSS, "list_snapper_snapshots", return_value=snaps),
            mock.patch.object(GSS, "detect_boot_uuid", return_value="BOOT-UUID-1234"),
        ):
            self.assertEqual(GSS.perform_sync(self.cfg, dry_run=False, interactive=False), 0)

        # Deficit of 900 bytes is covered by the oldest bundle (k1, snapshots #1 & #2, 1000 bytes).
        plans, reclaimed = GSS.plan_boot_space_cleanup(self.cfg, snaps, deficit_bytes=900, exclude_ids={4})
        self.assertEqual(len(plans), 1)
        self.assertEqual(plans[0]["snapshot_ids"], [1, 2])
        self.assertEqual(reclaimed, 1000)

        # Excluding #2 skips the entire k1 bundle and selects k2 (#3) instead.
        plans2, reclaimed2 = GSS.plan_boot_space_cleanup(self.cfg, snaps, deficit_bytes=900, exclude_ids={2, 4})
        self.assertEqual(len(plans2), 1)
        self.assertEqual(plans2[0]["snapshot_ids"], [3])
        self.assertEqual(reclaimed2, 1200)

    def test_interactive_cleanup_prompt_delete_continue_and_abort(self):
        k1 = "6.12.5-200.fc41.x86_64"
        k2 = "6.12.8-200.fc41.x86_64"
        self._install_boot_kernel(k1, b"a" * 500, b"b" * 500)
        self._create_snapshot_fs(1, [k1])
        snaps = [self._make_snap(1, "old kernel")]

        with (
            mock.patch.object(GSS, "list_snapper_snapshots", return_value=snaps),
            mock.patch.object(GSS, "detect_boot_uuid", return_value="BOOT-UUID-1234"),
        ):
            self.assertEqual(GSS.perform_sync(self.cfg, dry_run=False, interactive=False), 0)

        # Now add snapshot #2 needing k2, and simulate tight space on first pass only.
        self._install_boot_kernel(k2, b"c" * 500, b"d" * 500)
        self._create_snapshot_fs(2, [k2])
        snaps_with_new = [self._make_snap(2, "new kernel"), self._make_snap(1, "old kernel")]
        active_snaps = list(snaps_with_new)
        space_state = {"free": 100}  # Too low until #1 is deleted

        def fake_disk_usage(_path):
            return mock.Mock(free=space_state["free"], total=10_000_000)

        def fake_delete(_cfg_name, ids, dry_run=False):
            nonlocal active_snaps
            active_snaps = [s for s in active_snaps if s.id not in ids]
            space_state["free"] = 10_000_000
            return True

        # 1. User chooses 'a' (abort)
        with (
            mock.patch.object(GSS, "list_snapper_snapshots", side_effect=lambda _: list(active_snaps)),
            mock.patch.object(GSS, "detect_boot_uuid", return_value="BOOT-UUID-1234"),
            mock.patch.object(GSS.shutil, "disk_usage", side_effect=fake_disk_usage),
            mock.patch.object(GSS, "_prompt_low_space_action", return_value="abort"),
        ):
            self.cfg.min_free_boot_mb = 0
            rc_abort = GSS.perform_sync(self.cfg, dry_run=False, interactive=True, current_snapshot=2)
        self.assertEqual(rc_abort, GSS.EXIT_INSUFFICIENT_BOOT_SPACE)
        self.assertTrue((self.cfg.snapshot_boot_dir / "1").is_dir())
        self.assertFalse((self.cfg.snapshot_boot_dir / "2").exists())

        # 2. User chooses 'c' (continue)
        with (
            mock.patch.object(GSS, "list_snapper_snapshots", side_effect=lambda _: list(active_snaps)),
            mock.patch.object(GSS, "detect_boot_uuid", return_value="BOOT-UUID-1234"),
            mock.patch.object(GSS.shutil, "disk_usage", side_effect=fake_disk_usage),
            mock.patch.object(GSS, "_prompt_low_space_action", return_value="continue"),
        ):
            rc_cont = GSS.perform_sync(self.cfg, dry_run=False, interactive=True, current_snapshot=2)
        self.assertEqual(rc_cont, 0)
        self.assertFalse((self.cfg.snapshot_boot_dir / "2").exists())

        # 3. User chooses 'd' (delete suggested #1, retry, and succeed!)
        with (
            mock.patch.object(GSS, "list_snapper_snapshots", side_effect=lambda _: list(active_snaps)),
            mock.patch.object(GSS, "detect_boot_uuid", return_value="BOOT-UUID-1234"),
            mock.patch.object(GSS.shutil, "disk_usage", side_effect=fake_disk_usage),
            mock.patch.object(GSS, "_prompt_low_space_action", return_value="delete"),
            mock.patch.object(GSS, "delete_snapper_snapshots", side_effect=fake_delete) as mock_del,
        ):
            rc_del = GSS.perform_sync(self.cfg, dry_run=False, interactive=True, current_snapshot=2)
        self.assertEqual(rc_del, 0)
        mock_del.assert_called_once_with("root", [1], dry_run=False)
        self.assertFalse((self.cfg.snapshot_boot_dir / "1").exists())
        self.assertTrue((self.cfg.snapshot_boot_dir / "2" / "vmlinuz").is_file())

    def test_load_config_low_space_policy_and_fallback(self):
        cfg_file = self.root / "test.conf"
        cfg_file.write_text(
            "[general]\non_insufficient_boot_space = continue\nnotify_on_low_space = false\n",
            encoding="utf-8",
        )
        loaded = GSS.load_config(cfg_file)
        self.assertEqual(loaded.on_insufficient_boot_space, "continue")
        self.assertFalse(loaded.notify_on_low_space)

        cfg_file.write_text(
            "[general]\non_insufficient_boot_space = bogus\n",
            encoding="utf-8",
        )
        loaded_bad = GSS.load_config(cfg_file)
        self.assertEqual(loaded_bad.on_insufficient_boot_space, "abort")

    def test_open_tty_and_prompt_work_in_real_pty(self):
        import pty
        import select

        pid, master_fd = pty.fork()
        if pid == 0:
            action = GSS._prompt_low_space_action(
                "Short on /boot space",
                [1, 2],
                [3],
                can_cover_deficit=True,
            )
            os._exit(0 if action == "delete" else 1)

        buf = bytearray()
        sent = False
        while True:
            r, _, _ = select.select([master_fd], [], [], 2.0)
            if not r:
                break
            try:
                chunk = os.read(master_fd, 4096)
            except OSError:
                break
            if not chunk:
                break
            buf.extend(chunk)
            if not sent and b"Choice [d/c/a]:" in buf:
                os.write(master_fd, b"d\n")
                sent = True

        os.close(master_fd)
        _, status = os.waitpid(pid, 0)
        self.assertTrue(sent, f"Never saw prompt; output was: {buf.decode('utf-8', 'replace')}")
        self.assertEqual(os.waitstatus_to_exitcode(status), 0)

    def test_open_tty_returns_none_for_background_process_group(self):
        import pty

        pid, master_fd = pty.fork()
        if pid == 0:
            # Put a child into a background process group on the same controlling TTY.
            child_pid = os.fork()
            if child_pid == 0:
                os.setpgid(0, 0)
                pair = GSS._open_tty()
                if pair is not None:
                    pair[0].close()
                    pair[1].close()
                    os._exit(2)
                os._exit(0)
            _, cstatus = os.waitpid(child_pid, 0)
            os._exit(os.waitstatus_to_exitcode(cstatus))

        os.close(master_fd)
        _, status = os.waitpid(pid, 0)
        self.assertEqual(os.waitstatus_to_exitcode(status), 0)

    def test_lock_remains_held_during_interactive_prompt(self):
        import fcntl

        k1 = "6.12.5-200.fc41.x86_64"
        self._install_boot_kernel(k1, b"vmlinuz-k1", b"initrd-k1")
        self._create_snapshot_fs(1, [k1])
        self.cfg.min_free_boot_mb = 10_000_000
        snaps = [self._make_snap(1, "no space")]
        lock_was_held = False

        def check_lock_prompt(*_args, **_kwargs):
            nonlocal lock_was_held
            with self.cfg.lock_file.open("r+", encoding="utf-8") as fh:
                try:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                except BlockingIOError:
                    lock_was_held = True
            return "abort"

        with (
            mock.patch.object(GSS, "list_snapper_snapshots", return_value=snaps),
            mock.patch.object(GSS, "detect_boot_uuid", return_value="BOOT-UUID-1234"),
            mock.patch.object(GSS, "_prompt_low_space_action", side_effect=check_lock_prompt),
        ):
            rc = GSS.perform_sync(self.cfg, dry_run=False, interactive=True)

        self.assertEqual(rc, GSS.EXIT_INSUFFICIENT_BOOT_SPACE)
        self.assertTrue(lock_was_held, "ExclusiveLock must stay held during interactive prompt")

    def test_retry_exhaustion_stays_interactive_without_falling_into_non_interactive(self):
        k1 = "6.12.5-200.fc41.x86_64"
        k2 = "6.12.8-200.fc41.x86_64"
        self._install_boot_kernel(k1, b"a" * 500, b"b" * 500)
        self._create_snapshot_fs(1, [k1])
        with (
            mock.patch.object(GSS, "list_snapper_snapshots", return_value=[self._make_snap(1, "old", cleanup="number")]),
            mock.patch.object(GSS, "detect_boot_uuid", return_value="BOOT-UUID-1234"),
        ):
            self.assertEqual(GSS.perform_sync(self.cfg, dry_run=False, interactive=False), 0)

        self._install_boot_kernel(k2, b"c" * 500, b"d" * 500)
        self._create_snapshot_fs(2, [k2])
        snaps = [self._make_snap(2, "new", cleanup="number"), self._make_snap(1, "old", cleanup="number")]
        self.cfg.on_insufficient_boot_space = "continue"  # Must NOT auto-continue after retries!
        self.cfg.min_free_boot_mb = 10_000_000

        prompt_calls = []

        def fake_prompt(_report, candidate_ids, _failed_ids, **kwargs):
            prompt_calls.append((list(candidate_ids), kwargs.get("retry_exhausted", False)))
            if kwargs.get("retry_exhausted"):
                return "abort"
            return "delete"

        with (
            mock.patch.object(GSS, "list_snapper_snapshots", return_value=snaps),
            mock.patch.object(GSS, "detect_boot_uuid", return_value="BOOT-UUID-1234"),
            mock.patch.object(GSS, "_prompt_low_space_action", side_effect=fake_prompt),
            mock.patch.object(GSS, "delete_snapper_snapshots", return_value=True),
            mock.patch.object(GSS, "send_low_space_notification", return_value=True) as mock_notify,
        ):
            rc = GSS.perform_sync(self.cfg, dry_run=False, interactive=True, current_snapshot=2)

        self.assertEqual(rc, GSS.EXIT_INSUFFICIENT_BOOT_SPACE)
        self.assertEqual(len(prompt_calls), GSS.MAX_CLEANUP_RETRIES + 1)
        self.assertEqual(prompt_calls[-1], ([], True))
        mock_notify.assert_not_called()

    def test_current_snapshot_succeeding_does_not_abort_for_older_unsynced_snapshot(self):
        k1 = "6.12.5-200.fc41.x86_64"
        k2 = "6.12.8-200.fc41.x86_64"
        self._install_boot_kernel(k1, b"a" * 500, b"b" * 500)
        self._create_snapshot_fs(1, [k1])
        with (
            mock.patch.object(GSS, "list_snapper_snapshots", return_value=[self._make_snap(1, "base")]),
            mock.patch.object(GSS, "detect_boot_uuid", return_value="BOOT-UUID-1234"),
        ):
            self.assertEqual(GSS.perform_sync(self.cfg, dry_run=False, interactive=False), 0)

        # Older snapshot #2 needs k2 (not in store -> low space), while current_snapshot #3 reuses k1 (in store).
        self._install_boot_kernel(k2, b"c" * 500, b"d" * 500)
        self._create_snapshot_fs(2, [k2])
        self._create_snapshot_fs(3, [k1])
        snaps = [self._make_snap(3, "current pre"), self._make_snap(2, "older skipped"), self._make_snap(1, "base")]
        self.cfg.min_free_boot_mb = 10_000_000

        with (
            mock.patch.object(GSS, "list_snapper_snapshots", return_value=snaps),
            mock.patch.object(GSS, "detect_boot_uuid", return_value="BOOT-UUID-1234"),
            mock.patch.object(GSS, "_prompt_low_space_action") as mock_prompt,
        ):
            rc = GSS.perform_sync(self.cfg, dry_run=False, interactive=True, current_snapshot=3)

        self.assertEqual(rc, 0)
        mock_prompt.assert_not_called()
        self.assertTrue((self.cfg.snapshot_boot_dir / "3" / "vmlinuz").is_file())
        self.assertFalse((self.cfg.snapshot_boot_dir / "2").exists())

    def test_plan_prefers_auto_cleanup_bundles_over_manual_and_tags_report(self):
        k1 = "6.12.5-200.fc41.x86_64"
        k2 = "6.12.6-200.fc41.x86_64"
        self._install_boot_kernel(k1, b"a" * 500, b"b" * 500)
        self._install_boot_kernel(k2, b"c" * 500, b"d" * 500)
        self._create_snapshot_fs(1, [k1])
        self._create_snapshot_fs(2, [k2])
        snaps = [
            self._make_snap(2, "dnf upgrade", snap_type="pre", cleanup="number"),
            self._make_snap(1, "golden baseline", snap_type="single", cleanup=""),
        ]
        with (
            mock.patch.object(GSS, "list_snapper_snapshots", return_value=snaps),
            mock.patch.object(GSS, "detect_boot_uuid", return_value="BOOT-UUID-1234"),
        ):
            self.assertEqual(GSS.perform_sync(self.cfg, dry_run=False, interactive=False), 0)

        # Even though #1 is older, #2 has cleanup="number" so it should be picked before manual #1.
        plans, _ = GSS.plan_boot_space_cleanup(self.cfg, snaps, deficit_bytes=800)
        self.assertEqual([b["snapshot_ids"] for b in plans], [[2]])

        # When both are needed, report tags manual and pre snapshots clearly.
        plans_all, reclaimed_all = GSS.plan_boot_space_cleanup(self.cfg, snaps, deficit_bytes=2000)
        self.assertEqual([b["snapshot_ids"] for b in plans_all], [[2], [1]])
        err = GSS.InsufficientBootSpaceError("low", free_bytes=100, needed_bytes=1000, reserve_bytes=0)
        report = GSS.format_low_space_report([(snaps[0], k2, err)], plans_all, reclaimed_all, self.cfg)
        self.assertIn("[pre]", report)
        self.assertIn("[single, manual]", report)
        self.assertEqual(GSS._format_snapshot_label([3]), "snapshot #3")
        self.assertEqual(GSS._format_snapshot_label([4, 3]), "snapshots #4, #3")

    def test_send_low_space_notification_filters_system_uids_and_handles_timeout(self):
        import subprocess

        fake_run_user = self.root / "run_user"
        for uid in ("42", "1000", "1001"):
            d = fake_run_user / uid
            d.mkdir(parents=True)
            (d / "bus").write_text("", encoding="utf-8")

        fake_pw = {
            42: mock.Mock(pw_name="gdm", pw_shell="/sbin/nologin"),
            1000: mock.Mock(pw_name="alice", pw_shell="/bin/bash"),
            1001: mock.Mock(pw_name="svc", pw_shell="/usr/sbin/nologin"),
        }
        seen_cmds = []

        def fake_run_cmd(cmd, **kwargs):
            seen_cmds.append((cmd, kwargs))
            return mock.Mock(returncode=0, stdout="", stderr="")

        real_path = GSS.Path
        with (
            mock.patch.object(GSS.os, "geteuid", return_value=0),
            mock.patch.object(GSS.shutil, "which", side_effect=lambda name: f"/usr/bin/{name}"),
            mock.patch.object(GSS, "Path", side_effect=lambda p: fake_run_user if str(p) == "/run/user" else real_path(p)),
            mock.patch.object(GSS.pwd, "getpwuid", side_effect=lambda uid: fake_pw[uid]),
            mock.patch.object(GSS, "run_cmd", side_effect=fake_run_cmd),
        ):
            ok = GSS.send_low_space_notification("Title", "Body")

        self.assertTrue(ok)
        self.assertEqual(len(seen_cmds), 1)
        cmd, kwargs = seen_cmds[0]
        self.assertIn("alice", cmd)
        self.assertTrue(any(arg.startswith("XDG_RUNTIME_DIR=") for arg in cmd))
        self.assertEqual(kwargs.get("timeout"), GSS.NOTIFY_TIMEOUT_SECS)

        # Timeout must be caught cleanly and return False.
        with (
            mock.patch.object(GSS.os, "geteuid", return_value=0),
            mock.patch.object(GSS.shutil, "which", side_effect=lambda name: f"/usr/bin/{name}"),
            mock.patch.object(GSS, "Path", side_effect=lambda p: fake_run_user if str(p) == "/run/user" else real_path(p)),
            mock.patch.object(GSS.pwd, "getpwuid", side_effect=lambda uid: fake_pw[uid]),
            mock.patch.object(GSS, "run_cmd", side_effect=subprocess.TimeoutExpired("notify-send", 5)),
        ):
            self.assertFalse(GSS.send_low_space_notification("Title", "Body"))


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
