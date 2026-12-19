#!/usr/bin/env python3
"""
grub-snapper-sync: Fedora-native Snapper + GRUB2 kernel-sync utility.

Binds Snapper Btrfs snapshots 1-to-1 with their exact vmlinuz and initramfs
in a content-addressed store on a separate ext4 /boot partition using hardlinks,
and generates a GRUB2 submenu (/boot/grub2/snapshots.cfg) compatible with
stock signed Fedora shim + GRUB2 + Secure Boot + SELinux Enforcing.
"""

from __future__ import annotations

import argparse
import configparser
import csv
import dataclasses
import datetime
import fcntl
import hashlib
import io
import json
import logging
import os
import pwd
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Iterable
from pathlib import Path

__version__ = "1.4"

DEFAULT_CONFIG_PATH = Path("/etc/grub-snapper-sync.conf")
HASH_CHUNK_SIZE = 1024 * 1024  # 1 MiB
EXIT_INSUFFICIENT_BOOT_SPACE = 75
MAX_CLEANUP_RETRIES = 3
MIN_HUMAN_UID = 1000
NOTIFY_TIMEOUT_SECS = 5.0
LOG = logging.getLogger("grub-snapper-sync")


class SyncError(RuntimeError):
    """Base error for recoverable sync failures."""


class InsufficientBootSpaceError(SyncError):
    """Raised when /boot does not have enough free space to store a new kernel."""

    def __init__(
        self,
        message: str,
        *,
        free_bytes: int = 0,
        needed_bytes: int = 0,
        reserve_bytes: int = 0,
    ) -> None:
        super().__init__(message)
        self.free_bytes = free_bytes
        self.needed_bytes = needed_bytes
        self.reserve_bytes = reserve_bytes
        self.deficit_bytes = max(0, (needed_bytes + reserve_bytes) - free_bytes)


@dataclasses.dataclass
class Config:
    snapper_config: str = "root"
    snapshots_dir: Path = Path("/.snapshots")
    snapshots_subvol: str = "auto"
    boot_dir: Path = Path("/boot")
    kernel_store_dir: Path = Path("/boot/snapshot-kernels")
    snapshot_boot_dir: Path = Path("/boot/snapshots")
    grub_snapshots_cfg: Path = Path("/boot/grub2/snapshots.cfg")
    bls_entries_dir: Path = Path("/boot/loader/entries")
    lock_file: Path = Path("/run/grub-snapper-sync.lock")
    min_free_boot_mb: int = 150
    on_insufficient_boot_space: str = "abort"
    notify_on_low_space: bool = True
    selinux_restorecon: bool = True
    submenu_title: str = "Btrfs Snapshots"
    max_entries: int = 30
    max_description_length: int = 64
    validate_grub_cfg: bool = True
    enable_overlayfs: bool = True
    overlayfs_params: str = "rd.overlay=1"
    extra_kernel_params: str = ""


@dataclasses.dataclass(frozen=True)
class Snapshot:
    id: int
    snap_type: str
    pre_number: str
    date: str
    description: str
    cleanup: str = ""
    userdata: str = ""

    @property
    def root_path(self) -> Path:
        return Path(str(self.id)) / "snapshot"


@dataclasses.dataclass(frozen=True)
class SyncedEntry:
    snapshot: Snapshot
    kernel_version: str
    store_key: str
    base_options: str


def load_config(path: Path) -> Config:
    cfg = Config()
    if not path.exists():
        LOG.debug("Config file %s not found; using built-in defaults.", path)
        return cfg

    parser = configparser.ConfigParser(interpolation=None)
    parser.read(path, encoding="utf-8")

    if parser.has_section("general"):
        g = parser["general"]
        cfg.snapper_config = g.get("snapper_config", cfg.snapper_config).strip()
        cfg.snapshots_dir = Path(g.get("snapshots_dir", str(cfg.snapshots_dir)).strip())
        cfg.snapshots_subvol = g.get("snapshots_subvol", cfg.snapshots_subvol).strip()
        cfg.boot_dir = Path(g.get("boot_dir", str(cfg.boot_dir)).strip())
        cfg.kernel_store_dir = Path(g.get("kernel_store_dir", str(cfg.kernel_store_dir)).strip())
        cfg.snapshot_boot_dir = Path(g.get("snapshot_boot_dir", str(cfg.snapshot_boot_dir)).strip())
        cfg.grub_snapshots_cfg = Path(g.get("grub_snapshots_cfg", str(cfg.grub_snapshots_cfg)).strip())
        cfg.bls_entries_dir = Path(g.get("bls_entries_dir", str(cfg.bls_entries_dir)).strip())
        cfg.lock_file = Path(g.get("lock_file", str(cfg.lock_file)).strip())
        cfg.min_free_boot_mb = g.getint("min_free_boot_mb", cfg.min_free_boot_mb)
        raw_policy = g.get("on_insufficient_boot_space", cfg.on_insufficient_boot_space).strip().lower()
        if raw_policy in ("abort", "continue"):
            cfg.on_insufficient_boot_space = raw_policy
        else:
            LOG.warning(
                "Invalid on_insufficient_boot_space value %r in %s; defaulting to 'abort'.",
                raw_policy,
                path,
            )
            cfg.on_insufficient_boot_space = "abort"
        cfg.notify_on_low_space = g.getboolean("notify_on_low_space", cfg.notify_on_low_space)
        cfg.selinux_restorecon = g.getboolean("selinux_restorecon", cfg.selinux_restorecon)

    if parser.has_section("grub"):
        gr = parser["grub"]
        cfg.submenu_title = gr.get("submenu_title", cfg.submenu_title).strip()
        cfg.max_entries = gr.getint("max_entries", cfg.max_entries)
        cfg.max_description_length = gr.getint("max_description_length", cfg.max_description_length)
        cfg.validate_grub_cfg = gr.getboolean("validate_grub_cfg", cfg.validate_grub_cfg)
        cfg.enable_overlayfs = gr.getboolean("enable_overlayfs", cfg.enable_overlayfs)
        cfg.overlayfs_params = gr.get("overlayfs_params", cfg.overlayfs_params).strip()
        cfg.extra_kernel_params = gr.get("extra_kernel_params", cfg.extra_kernel_params).strip()

    return cfg


def parse_version_key(version: str) -> tuple[tuple[int, int | str], ...]:
    """Natural/RPM-friendly version comparison key (numeric segments > lexical)."""
    tokens = re.findall(r"\d+|[A-Za-z]+", version)
    key: list[tuple[int, int | str]] = []
    for tok in tokens:
        if tok.isdigit():
            key.append((1, int(tok)))
        else:
            key.append((0, tok))
    return tuple(key)


def run_cmd(
    cmd: list[str],
    *,
    check: bool = True,
    capture: bool = True,
    timeout: float | None = None,
) -> subprocess.CompletedProcess[str]:
    LOG.debug("Executing: %s", " ".join(cmd))
    return subprocess.run(
        cmd,
        check=check,
        text=True,
        stdout=subprocess.PIPE if capture else None,
        stderr=subprocess.PIPE if capture else None,
        timeout=timeout,
    )


def list_snapper_snapshots(snapper_config: str) -> list[Snapshot]:
    """Query Snapper for active snapshots using CSV output."""
    columns = "number,type,pre-number,date,description,cleanup,userdata"
    cmd = ["snapper", "--csvout", "-c", snapper_config, "list", "--columns", columns]
    try:
        res = run_cmd(cmd)
    except FileNotFoundError as exc:
        raise SyncError("snapper executable not found in PATH") from exc
    except subprocess.CalledProcessError as exc:
        stderr = (exc.stderr or "").strip()
        raise SyncError(f"snapper list failed (rc={exc.returncode}): {stderr}") from exc

    return parse_snapper_csv(res.stdout)


def parse_snapper_csv(csv_text: str) -> list[Snapshot]:
    """Parse `snapper --csvout list` output into Snapshot objects sorted newest first."""
    snapshots: list[Snapshot] = []
    reader = csv.DictReader(io.StringIO(csv_text))
    for row in reader:
        raw_num = (row.get("number") or "").strip()
        if not raw_num.isdigit():
            continue
        snap_id = int(raw_num)
        if snap_id == 0:
            # Snapshot 0 represents the live system in Snapper.
            continue
        snapshots.append(
            Snapshot(
                id=snap_id,
                snap_type=(row.get("type") or "single").strip(),
                pre_number=(row.get("pre-number") or "").strip(),
                date=(row.get("date") or "").strip(),
                description=(row.get("description") or "").strip(),
                cleanup=(row.get("cleanup") or "").strip(),
                userdata=(row.get("userdata") or "").strip(),
            )
        )

    snapshots.sort(key=lambda s: s.id, reverse=True)
    return snapshots


def detect_snapshots_subvol(cfg: Config) -> str:
    """Resolve the Btrfs subvolume path for /.snapshots relative to top-level (subvolid=5)."""
    if cfg.snapshots_subvol and cfg.snapshots_subvol.lower() != "auto":
        return cfg.snapshots_subvol.lstrip("/")

    # Primary: findmnt --mountpoint /.snapshots -no FSROOT -> e.g. "/@snapshots"
    if shutil.which("findmnt"):
        res = run_cmd(
            ["findmnt", "--mountpoint", str(cfg.snapshots_dir), "-no", "FSROOT"],
            check=False,
        )
        if res.returncode == 0:
            fsroot = res.stdout.strip().lstrip("/")
            if fsroot:
                LOG.debug("Detected snapshots subvolume via findmnt: %s", fsroot)
                return fsroot

    # Fallback (works for both flat mounts and nested subvolumes like root/.snapshots):
    # btrfs subvolume show /.snapshots prints the top-level-relative path on line 1.
    if shutil.which("btrfs"):
        res = run_cmd(
            ["btrfs", "subvolume", "show", str(cfg.snapshots_dir)],
            check=False,
        )
        if res.returncode == 0 and res.stdout.strip():
            first_line = res.stdout.splitlines()[0].strip().lstrip("/")
            if first_line and first_line != "<FS_TREE>":
                LOG.debug("Detected snapshots subvolume via btrfs: %s", first_line)
                return first_line

    raise SyncError(
        f"Could not detect Btrfs subvolume path for {cfg.snapshots_dir}. "
        "Set `snapshots_subvol` explicitly in /etc/grub-snapper-sync.conf (e.g. `@snapshots`)."
    )


def detect_boot_uuid(boot_dir: Path) -> str | None:
    """Detect filesystem UUID of /boot for GRUB `search --fs-uuid`."""
    if not shutil.which("findmnt"):
        return None
    res = run_cmd(["findmnt", "-no", "UUID", str(boot_dir)], check=False)
    if res.returncode == 0:
        uuid = res.stdout.strip()
        if uuid:
            LOG.debug("Detected %s UUID: %s", boot_dir, uuid)
            return uuid
    return None


def find_snapshot_kernel(
    snapshot_id: int,
    snapshots_dir: Path,
    boot_dir: Path,
) -> tuple[str, Path, Path] | None:
    """
    Identify the newest kernel installed inside a snapshot that has a matching
    vmlinuz and initramfs currently present on /boot.
    """
    snap_root = snapshots_dir / str(snapshot_id) / "snapshot"
    modules_dir = snap_root / "usr" / "lib" / "modules"
    if not modules_dir.is_dir():
        modules_dir = snap_root / "lib" / "modules"

    candidates: list[tuple[str, Path, Path]] = []
    if modules_dir.is_dir():
        for entry in modules_dir.iterdir():
            if not entry.is_dir():
                continue
            kver = entry.name
            # Ignore stray/empty module directories from uninstalled kernels
            if not (
                (entry / "modules.dep").exists()
                or (entry / "vmlinuz").exists()
                or (entry / "kernel").is_dir()
            ):
                continue

            initramfs = boot_dir / f"initramfs-{kver}.img"
            if not initramfs.is_file():
                continue

            vmlinuz = boot_dir / f"vmlinuz-{kver}"
            if not vmlinuz.is_file():
                snap_vmlinuz = entry / "vmlinuz"
                if snap_vmlinuz.is_file():
                    vmlinuz = snap_vmlinuz
                else:
                    continue

            candidates.append((kver, vmlinuz, initramfs))

    if candidates:
        candidates.sort(key=lambda item: parse_version_key(item[0]), reverse=True)
        chosen = candidates[0]
        LOG.debug("Snapshot #%d matched kernel %s", snapshot_id, chosen[0])
        return chosen

    # Fallback to currently running kernel if present on /boot
    running_kver = os.uname().release
    vmlinuz = boot_dir / f"vmlinuz-{running_kver}"
    initramfs = boot_dir / f"initramfs-{running_kver}.img"
    if vmlinuz.is_file() and initramfs.is_file():
        LOG.warning(
            "Snapshot #%d: no matching kernel found in %s; falling back to running kernel %s",
            snapshot_id,
            modules_dir,
            running_kver,
        )
        return (running_kver, vmlinuz, initramfs)

    LOG.warning(
        "Snapshot #%d: unable to locate matching vmlinuz/initramfs on %s; skipping.",
        snapshot_id,
        boot_dir,
    )
    return None


def parse_bls_entry(path: Path) -> tuple[str, str]:
    """Parse (version, options) from a BLS .conf file."""
    version = ""
    options = ""
    try:
        content = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ("", "")

    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split(None, 1)
        if len(parts) != 2:
            continue
        key, value = parts[0], parts[1].strip()
        if key == "version":
            version = value
        elif key == "options":
            options = value
    return (version, options)


def read_base_kernel_options(bls_dir: Path, kver: str) -> str:
    """
    Find kernel options for `kver` from Fedora BLS entries (/boot/loader/entries/*.conf),
    falling back to the newest non-rescue BLS entry or /proc/cmdline.
    """
    fallback_entries: list[tuple[str, str]] = []
    if bls_dir.is_dir():
        for entry in sorted(bls_dir.glob("*.conf")):
            if "rescue" in entry.name.lower():
                continue
            ver, opts = parse_bls_entry(entry)
            if not opts:
                continue
            if ver == kver or entry.name.endswith(f"-{kver}.conf"):
                LOG.debug("Using BLS options from %s for kernel %s", entry.name, kver)
                return opts
            fallback_entries.append((ver or entry.stem, opts))

    if fallback_entries:
        fallback_entries.sort(key=lambda item: parse_version_key(item[0]), reverse=True)
        LOG.debug("Using newest BLS entry options (%s) as template for %s", fallback_entries[0][0], kver)
        return fallback_entries[0][1]

    # Final fallback: /proc/cmdline
    proc_cmdline = Path("/proc/cmdline")
    if proc_cmdline.is_file():
        LOG.warning("No BLS entries found in %s; falling back to /proc/cmdline", bls_dir)
        return proc_cmdline.read_text(encoding="utf-8", errors="replace").strip()

    raise SyncError(f"Could not determine kernel options from {bls_dir} or /proc/cmdline")


def rewrite_kernel_options(
    base_options: str,
    snapshot_subvol_path: str,
    *,
    enable_overlayfs: bool = False,
    overlayfs_params: str = "rd.live.overlay.overlayfs=1",
    extra_kernel_params: str = "",
) -> str:
    """
    Rewrite rootflags=subvol=... to point at the snapshot subvolume while
    preserving rd.luks.uuid=..., root=..., and other mount options.
    """
    clean_subvol = snapshot_subvol_path.lstrip("/")
    tokens = base_options.split()
    out: list[str] = []
    saw_rootflags = False

    for tok in tokens:
        if tok.startswith("BOOT_IMAGE=") or tok.startswith("initrd="):
            continue
        if tok.startswith("rootflags="):
            raw_flags = tok[len("rootflags=") :]
            parts = [p for p in raw_flags.split(",") if p]
            filtered = [
                p
                for p in parts
                if not p.startswith("subvol=") and not p.startswith("subvolid=")
            ]
            new_flags = [f"subvol={clean_subvol}", *filtered]
            out.append("rootflags=" + ",".join(new_flags))
            saw_rootflags = True
        else:
            out.append(tok)

    if not saw_rootflags:
        out.append(f"rootflags=subvol={clean_subvol}")

    if enable_overlayfs and overlayfs_params:
        for param in overlayfs_params.split():
            if param not in out:
                out.append(param)

    if extra_kernel_params:
        for param in extra_kernel_params.split():
            if param not in out:
                out.append(param)

    return " ".join(out)


def hash_kernel_pair(vmlinuz_path: Path, initramfs_path: Path) -> str:
    """Compute a domain-separated SHA-256 over (vmlinuz, initramfs)."""
    hasher = hashlib.sha256()
    for label, path in ((b"vmlinuz", vmlinuz_path), (b"initramfs", initramfs_path)):
        size = path.stat().st_size
        hasher.update(label + b":" + str(size).encode("ascii") + b"\0")
        with path.open("rb") as fh:
            while True:
                chunk = fh.read(HASH_CHUNK_SIZE)
                if not chunk:
                    break
                hasher.update(chunk)
    return hasher.hexdigest()


def _copy_file_fsync(src: Path, dst: Path, mode: int) -> None:
    with src.open("rb") as src_fh:
        fd = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
        try:
            with os.fdopen(fd, "wb") as dst_fh:
                shutil.copyfileobj(src_fh, dst_fh, length=HASH_CHUNK_SIZE)
                dst_fh.flush()
                os.fsync(dst_fh.fileno())
        except Exception:
            if dst.exists():
                dst.unlink(missing_ok=True)
            raise
    os.chmod(dst, mode)


def _fsync_dir(path: Path) -> None:
    try:
        fd = os.open(path, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        pass


def ensure_store_entry(
    kver: str,
    vmlinuz_src: Path,
    initramfs_src: Path,
    cfg: Config,
    *,
    dry_run: bool,
) -> tuple[str, Path]:
    """
    Ensure /boot/snapshot-kernels/<kver>-<sha256>/{vmlinuz,initramfs.img} exists.
    Returns (store_key, store_entry_path).
    """
    digest = hash_kernel_pair(vmlinuz_src, initramfs_src)
    store_key = f"{kver}-{digest}"
    store_entry = cfg.kernel_store_dir / store_key
    store_vmlinuz = store_entry / "vmlinuz"
    store_initramfs = store_entry / "initramfs.img"

    if store_vmlinuz.is_file() and store_initramfs.is_file():
        LOG.debug("Reusing existing kernel store entry: %s", store_key)
        return (store_key, store_entry)

    needed_bytes = vmlinuz_src.stat().st_size + initramfs_src.stat().st_size
    reserve_bytes = cfg.min_free_boot_mb * 1024 * 1024
    free_bytes = shutil.disk_usage(cfg.boot_dir).free

    if free_bytes < needed_bytes + reserve_bytes:
        raise InsufficientBootSpaceError(
            f"Not enough free space on {cfg.boot_dir}: "
            f"{free_bytes // (1024 * 1024)} MiB free, need "
            f"{(needed_bytes + reserve_bytes) // (1024 * 1024)} MiB "
            f"(includes {cfg.min_free_boot_mb} MiB reserve).",
            free_bytes=free_bytes,
            needed_bytes=needed_bytes,
            reserve_bytes=reserve_bytes,
        )

    if dry_run:
        LOG.info(
            "[dry-run] Would populate kernel store %s (%d MiB)",
            store_entry,
            max(1, needed_bytes // (1024 * 1024)),
        )
        return (store_key, store_entry)

    cfg.kernel_store_dir.mkdir(parents=True, exist_ok=True, mode=0o755)
    tmp_dir = cfg.kernel_store_dir / f".tmp-{store_key}-{os.getpid()}"
    if tmp_dir.exists():
        shutil.rmtree(tmp_dir)
    tmp_dir.mkdir(mode=0o755)

    try:
        # Match Fedora /boot permissions: vmlinuz 0755, initramfs 0600 (root-only).
        _copy_file_fsync(vmlinuz_src, tmp_dir / "vmlinuz", 0o755)
        _copy_file_fsync(initramfs_src, tmp_dir / "initramfs.img", 0o600)
        _fsync_dir(tmp_dir)
        os.rename(tmp_dir, store_entry)
        _fsync_dir(cfg.kernel_store_dir)
        LOG.info("Stored kernel bundle: %s", store_entry)
    except Exception:
        if tmp_dir.exists():
            shutil.rmtree(tmp_dir, ignore_errors=True)
        raise

    return (store_key, store_entry)


def _atomic_hardlink(src: Path, dst: Path) -> None:
    tmp_link = dst.parent / f".tmp-{dst.name}-{os.getpid()}"
    tmp_link.unlink(missing_ok=True)
    os.link(src, tmp_link)
    try:
        os.replace(tmp_link, dst)
    except Exception:
        tmp_link.unlink(missing_ok=True)
        raise


def _atomic_write_text(path: Path, content: str, mode: int = 0o644) -> None:
    tmp_path = path.parent / f".tmp-{path.name}-{os.getpid()}"
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, path)
        _fsync_dir(path.parent)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def load_snapshot_meta(snap_boot_dir: Path) -> dict[str, str] | None:
    meta_path = snap_boot_dir / "meta.json"
    if not (
        meta_path.is_file()
        and (snap_boot_dir / "vmlinuz").is_file()
        and (snap_boot_dir / "initramfs.img").is_file()
    ):
        return None
    try:
        data = json.loads(meta_path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("kernel_version") and data.get("base_options"):
            return data
    except (OSError, json.JSONDecodeError) as exc:
        LOG.warning("Corrupt metadata in %s (%s); will re-sync.", meta_path, exc)
    return None


def sync_snapshot(
    snap: Snapshot,
    cfg: Config,
    *,
    dry_run: bool,
    space_errors: list[tuple[Snapshot, str, InsufficientBootSpaceError]] | None = None,
) -> SyncedEntry | None:
    """
    Bind a single snapshot 1-to-1 with its kernel & initramfs via hardlinks.
    Already-synced snapshots are never overwritten to prevent initramfs drift.
    """
    snap_fs_path = cfg.snapshots_dir / str(snap.id) / "snapshot"
    if not snap_fs_path.is_dir():
        LOG.warning("Snapshot #%d subvolume missing at %s; skipping.", snap.id, snap_fs_path)
        return None

    snap_boot_dir = cfg.snapshot_boot_dir / str(snap.id)
    existing = load_snapshot_meta(snap_boot_dir)
    if existing is not None:
        LOG.debug("Snapshot #%d already synced (%s); preserving binding.", snap.id, existing["kernel_version"])
        return SyncedEntry(
            snapshot=snap,
            kernel_version=existing["kernel_version"],
            store_key=existing.get("store_key", ""),
            base_options=existing["base_options"],
        )

    found = find_snapshot_kernel(snap.id, cfg.snapshots_dir, cfg.boot_dir)
    if found is None:
        return None
    kver, vmlinuz_src, initramfs_src = found

    try:
        store_key, store_entry = ensure_store_entry(
            kver, vmlinuz_src, initramfs_src, cfg, dry_run=dry_run
        )
    except InsufficientBootSpaceError as exc:
        if space_errors is not None:
            space_errors.append((snap, kver, exc))
            LOG.debug("Snapshot #%d: %s", snap.id, exc)
        else:
            LOG.error("Snapshot #%d: %s", snap.id, exc)
        return None

    base_options = read_base_kernel_options(cfg.bls_entries_dir, kver)

    if dry_run:
        LOG.info(
            "[dry-run] Would hardlink snapshot #%d -> %s (kernel %s)",
            snap.id,
            store_key,
            kver,
        )
        return SyncedEntry(
            snapshot=snap,
            kernel_version=kver,
            store_key=store_key,
            base_options=base_options,
        )

    snap_boot_dir.mkdir(parents=True, exist_ok=True, mode=0o755)
    _atomic_hardlink(store_entry / "vmlinuz", snap_boot_dir / "vmlinuz")
    _atomic_hardlink(store_entry / "initramfs.img", snap_boot_dir / "initramfs.img")

    meta = {
        "snapshot_id": snap.id,
        "kernel_version": kver,
        "store_key": store_key,
        "base_options": base_options,
        "synced_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
    }
    _atomic_write_text(snap_boot_dir / "meta.json", json.dumps(meta, indent=2) + "\n", mode=0o644)
    LOG.info("Synced snapshot #%d -> %s", snap.id, store_key)

    return SyncedEntry(
        snapshot=snap,
        kernel_version=kver,
        store_key=store_key,
        base_options=base_options,
    )


def prune_deleted_snapshots(
    active_ids: set[int],
    cfg: Config,
    *,
    dry_run: bool,
) -> int:
    """Remove /boot/snapshots/<id>/ directories for snapshots no longer in Snapper."""
    if not cfg.snapshot_boot_dir.is_dir():
        return 0

    removed = 0
    for entry in sorted(cfg.snapshot_boot_dir.iterdir()):
        if not entry.is_dir() or not entry.name.isdigit():
            continue
        snap_id = int(entry.name)
        snap_fs_exists = (cfg.snapshots_dir / str(snap_id) / "snapshot").is_dir()
        if snap_id not in active_ids or not snap_fs_exists:
            if dry_run:
                LOG.info("[dry-run] Would prune deleted snapshot boot dir: %s", entry)
            else:
                shutil.rmtree(entry)
                LOG.info("Pruned deleted snapshot boot dir: %s", entry)
            removed += 1
    return removed


def gc_kernel_store(cfg: Config, *, dry_run: bool) -> int:
    """
    Delete any directory in /boot/snapshot-kernels/ whose hardlink count has
    dropped to 1 (no /boot/snapshots/<id>/ entries reference it anymore).
    """
    if not cfg.kernel_store_dir.is_dir():
        return 0

    removed = 0
    for entry in sorted(cfg.kernel_store_dir.iterdir()):
        if not entry.is_dir():
            continue
        if entry.name.startswith(".tmp-"):
            if dry_run:
                LOG.info("[dry-run] Would remove stale staging dir: %s", entry)
            else:
                shutil.rmtree(entry, ignore_errors=True)
                LOG.info("Removed stale staging dir: %s", entry)
            removed += 1
            continue

        files = [entry / "vmlinuz", entry / "initramfs.img"]
        nlinks = [p.stat().st_nlink for p in files if p.is_file()]
        max_nlink = max(nlinks, default=0)

        if max_nlink <= 1:
            if dry_run:
                LOG.info(
                    "[dry-run] Would garbage-collect unreferenced kernel store entry: %s (nlink=%d)",
                    entry.name,
                    max_nlink,
                )
            else:
                shutil.rmtree(entry)
                LOG.info("Garbage-collected unreferenced kernel store entry: %s", entry.name)
            removed += 1

    return removed


def grub_single_quote(value: str) -> str:
    """Safely single-quote a string for GRUB2 config syntax."""
    sanitized = re.sub(r"[\r\n\t\x00-\x1f]+", " ", value).strip()
    return "'" + sanitized.replace("'", "'\\''") + "'"


def format_entry_title(entry: SyncedEntry, max_desc_len: int) -> str:
    snap = entry.snapshot
    parts = [f"#{snap.id}"]
    if snap.date:
        parts.append(snap.date)
    parts.append(entry.kernel_version)

    desc = re.sub(r"\s+", " ", snap.description).strip()
    if desc:
        if max_desc_len > 3 and len(desc) > max_desc_len:
            desc = desc[: max_desc_len - 3].rstrip() + "..."
        label = f"{snap.snap_type}: {desc}" if snap.snap_type in ("pre", "post") else desc
        parts.append(label)
    elif snap.snap_type:
        parts.append(snap.snap_type)

    return " | ".join(parts)


def grub_boot_relpath(target: Path, boot_dir: Path) -> str:
    """Convert an absolute path under /boot to a GRUB path relative to /boot root."""
    rel = target.resolve().relative_to(boot_dir.resolve())
    return "/" + rel.as_posix()


def render_snapshots_cfg(
    entries: list[SyncedEntry],
    snapshots_subvol: str,
    boot_uuid: str | None,
    cfg: Config,
) -> str:
    """Render /boot/grub2/snapshots.cfg as a GRUB2 submenu."""
    displayed = entries[: cfg.max_entries] if cfg.max_entries > 0 else entries
    lines = [
        "# Generated automatically by grub-snapper-sync. DO NOT EDIT.",
        f"# Active synced snapshots shown: {len(displayed)} (of {len(entries)} total)",
        "",
    ]

    if not displayed:
        lines.append("# No synced Btrfs snapshots available.")
        return "\n".join(lines) + "\n"

    submenu_q = grub_single_quote(cfg.submenu_title)
    lines.append(
        f"submenu {submenu_q} --class fedora --class gnu-linux --class gnu --class os --id 'btrfs-snapshots' {{"
    )

    for entry in displayed:
        snap = entry.snapshot
        title = format_entry_title(entry, cfg.max_description_length)
        title_q = grub_single_quote(title)
        subvol_path = f"{snapshots_subvol.lstrip('/')}/{snap.id}/snapshot"
        kopts = rewrite_kernel_options(
            entry.base_options,
            subvol_path,
            enable_overlayfs=cfg.enable_overlayfs,
            overlayfs_params=cfg.overlayfs_params,
            extra_kernel_params=cfg.extra_kernel_params,
        )

        snap_boot_dir = cfg.snapshot_boot_dir / str(snap.id)
        try:
            vmlinuz_grub = grub_boot_relpath(snap_boot_dir / "vmlinuz", cfg.boot_dir)
            initrd_grub = grub_boot_relpath(snap_boot_dir / "initramfs.img", cfg.boot_dir)
        except ValueError:
            vmlinuz_grub = f"/snapshots/{snap.id}/vmlinuz"
            initrd_grub = f"/snapshots/{snap.id}/initramfs.img"

        echo_q = grub_single_quote(f"Loading Fedora snapshot #{snap.id} ({entry.kernel_version})...")

        lines.append(
            f"    menuentry {title_q} --class fedora --class gnu-linux --class gnu --class os --id 'snapper-{snap.id}' {{"
        )
        lines.append("        load_video")
        if boot_uuid:
            lines.append(f"        search --no-floppy --fs-uuid --set=root {boot_uuid}")
        lines.append(f"        echo {echo_q}")
        lines.append(f"        linux {vmlinuz_grub} {kopts}")
        lines.append(f"        initrd {initrd_grub}")
        lines.append("    }")

    lines.append("}")
    return "\n".join(lines) + "\n"


def write_grub_snapshots_cfg(
    content: str,
    cfg: Config,
    *,
    dry_run: bool,
) -> bool:
    """Atomically validate and write /boot/grub2/snapshots.cfg. Returns True if updated."""
    target = cfg.grub_snapshots_cfg
    if target.is_file():
        try:
            if target.read_text(encoding="utf-8") == content:
                LOG.debug("%s is already up to date.", target)
                return False
        except OSError:
            pass

    if dry_run:
        LOG.info("[dry-run] Would write GRUB submenu config: %s (%d bytes)", target, len(content))
        if LOG.isEnabledFor(logging.DEBUG):
            LOG.debug("--- Preview %s ---\n%s--- End Preview ---", target, content)
        return True

    target.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
    tmp_path = target.parent / f".tmp-{target.name}-{os.getpid()}"
    try:
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_path, 0o644)

        if cfg.validate_grub_cfg:
            checker = shutil.which("grub2-script-check") or shutil.which("grub-script-check")
            if checker:
                res = run_cmd([checker, str(tmp_path)], check=False)
                if res.returncode != 0:
                    raise SyncError(
                        f"GRUB syntax validation failed ({checker}): {(res.stderr or res.stdout).strip()}"
                    )
            else:
                LOG.debug("grub2-script-check not found; skipping GRUB syntax check.")

        os.replace(tmp_path, target)
        _fsync_dir(target.parent)
        LOG.info("Updated GRUB submenu config: %s", target)
        return True
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def run_restorecon(paths: Iterable[Path], cfg: Config, *, dry_run: bool) -> None:
    """Restore SELinux contexts on modified /boot paths when SELinux is enabled."""
    if not cfg.selinux_restorecon:
        return
    restorecon = shutil.which("restorecon")
    if not restorecon:
        LOG.debug("restorecon not found; skipping SELinux relabeling.")
        return

    selinux_fs = Path("/sys/fs/selinux")
    if not selinux_fs.is_dir():
        LOG.debug("SELinux not active on this host; skipping restorecon.")
        return

    existing = [str(p) for p in paths if p.exists()]
    if not existing:
        return

    if dry_run:
        LOG.info("[dry-run] Would run: restorecon -R %s", " ".join(existing))
        return

    res = run_cmd([restorecon, "-R", *existing], check=False)
    if res.returncode != 0:
        LOG.warning("restorecon returned %d: %s", res.returncode, (res.stderr or "").strip())
    else:
        LOG.debug("Restored SELinux contexts on: %s", ", ".join(existing))


def print_status(cfg: Config) -> int:
    """Print a diagnostic summary of synced snapshots and kernel store usage."""
    print(f"grub-snapper-sync {__version__}")
    print(f"  Snapper config : {cfg.snapper_config}")
    print(f"  Kernel store   : {cfg.kernel_store_dir}")
    print(f"  Snapshot links : {cfg.snapshot_boot_dir}")
    print(f"  GRUB config    : {cfg.grub_snapshots_cfg}")
    print(f"  Low-space mode : {cfg.on_insufficient_boot_space}")
    print(f"  OverlayFS mode : {'enabled' if cfg.enable_overlayfs else 'disabled'}")

    store_entries = (
        [p for p in sorted(cfg.kernel_store_dir.iterdir()) if p.is_dir() and not p.name.startswith(".tmp-")]
        if cfg.kernel_store_dir.is_dir()
        else []
    )
    total_bytes = 0
    for se in store_entries:
        for f in (se / "vmlinuz", se / "initramfs.img"):
            if f.is_file():
                total_bytes += f.stat().st_size

    print(
        f"  Unique bundles : {len(store_entries)} ({total_bytes / (1024 * 1024):.1f} MiB total)"
    )

    if cfg.boot_dir.exists():
        usage = shutil.disk_usage(cfg.boot_dir)
        print(
            f"  /boot free     : {usage.free / (1024 * 1024):.1f} MiB / "
            f"{usage.total / (1024 * 1024):.1f} MiB"
        )

    print("\nSynced snapshots:")
    if not cfg.snapshot_boot_dir.is_dir():
        print("  (none)")
        return 0

    rows: list[tuple[int, str, str]] = []
    for entry in cfg.snapshot_boot_dir.iterdir():
        if entry.is_dir() and entry.name.isdigit():
            meta = load_snapshot_meta(entry)
            if meta:
                rows.append((int(entry.name), meta["kernel_version"], meta.get("store_key", "")[:28]))
            else:
                rows.append((int(entry.name), "<incomplete>", ""))

    if not rows:
        print("  (none)")
        return 0

    rows.sort(key=lambda r: r[0], reverse=True)
    for snap_id, kver, key_prefix in rows:
        print(f"  #{snap_id:<5}  {kver:<32}  {key_prefix}...")
    return 0


class ExclusiveLock:
    """Context manager wrapping fcntl.flock for serialized execution."""

    def __init__(self, path: Path, *, enabled: bool) -> None:
        self.path = path
        self.enabled = enabled
        self._fh = None

    def __enter__(self) -> None:
        if not self.enabled:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._fh = self.path.open("w", encoding="utf-8")
        LOG.debug("Acquiring lock %s", self.path)
        fcntl.flock(self._fh.fileno(), fcntl.LOCK_EX)

    def __exit__(self, exc_type, exc, tb) -> None:
        if self._fh is not None:
            try:
                fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
            finally:
                self._fh.close()
                self._fh = None


def _fmt_mib(num_bytes: int) -> str:
    return f"{num_bytes / (1024 * 1024):.1f} MiB"


def _format_snapshot_label(snap_ids: list[int]) -> str:
    """Format snapshot IDs with singular/plural noun ('snapshot #3' or 'snapshots #4, #3')."""
    noun = "snapshot" if len(snap_ids) == 1 else "snapshots"
    return f"{noun} " + ", ".join(f"#{i}" for i in snap_ids)


def plan_boot_space_cleanup(
    cfg: Config,
    snapshots: list[Snapshot],
    deficit_bytes: int,
    *,
    exclude_ids: set[int] | None = None,
) -> tuple[list[dict], int]:
    """
    Identify the oldest kernel bundle(s) in /boot/snapshot-kernels/ and all
    active snapshots referencing them, so deleting those snapshots lets GC
    reclaim enough space on /boot to cover `deficit_bytes`.

    Bundles containing only auto-cleanup snapshots (cleanup != "") are preferred
    before bundles that include manually pinned snapshots (cleanup == "").
    """
    excluded = set(exclude_ids or ())
    if not cfg.snapshot_boot_dir.is_dir() or not cfg.kernel_store_dir.is_dir():
        return ([], 0)

    snap_by_id = {s.id: s for s in snapshots}
    bundles: dict[str, dict] = {}

    for entry in sorted(cfg.snapshot_boot_dir.iterdir()):
        if not entry.is_dir() or not entry.name.isdigit():
            continue
        snap_id = int(entry.name)
        meta = load_snapshot_meta(entry)
        if not meta:
            continue
        store_key = meta.get("store_key", "")
        if not store_key:
            continue
        store_path = cfg.kernel_store_dir / store_key
        if not store_path.is_dir():
            continue

        info = bundles.setdefault(
            store_key,
            {
                "store_key": store_key,
                "kernel_version": meta["kernel_version"],
                "size_bytes": 0,
                "snapshot_ids": [],
                "snapshots": [],
            },
        )
        info["snapshot_ids"].append(snap_id)
        if snap_id in snap_by_id:
            info["snapshots"].append(snap_by_id[snap_id])

    candidates: list[dict] = []
    for store_key, info in bundles.items():
        snap_ids = sorted(set(info["snapshot_ids"]))
        if any(sid in excluded for sid in snap_ids):
            continue
        store_path = cfg.kernel_store_dir / store_key
        size_bytes = sum(
            (store_path / fname).stat().st_size
            for fname in ("vmlinuz", "initramfs.img")
            if (store_path / fname).is_file()
        )
        if size_bytes <= 0:
            continue
        info["snapshot_ids"] = snap_ids
        info["snapshots"] = sorted(info["snapshots"], key=lambda s: s.id)
        info["size_bytes"] = size_bytes
        candidates.append(info)

    # Prefer auto-cleanup bundles over bundles containing manually pinned snapshots
    # (cleanup == ""), then oldest bundles first (lowest max referencing snapshot ID).
    candidates.sort(
        key=lambda b: (
            int(any(not s.cleanup for s in b["snapshots"])),
            max(b["snapshot_ids"]),
            min(b["snapshot_ids"]),
            b["store_key"],
        )
    )

    selected: list[dict] = []
    reclaimed = 0
    for bundle in candidates:
        selected.append(bundle)
        reclaimed += bundle["size_bytes"]
        if deficit_bytes > 0 and reclaimed >= deficit_bytes:
            break

    return (selected, reclaimed)


def format_low_space_report(
    space_errors: list[tuple[Snapshot, str, InsufficientBootSpaceError]],
    plans: list[dict],
    reclaimed_bytes: int,
    cfg: Config,
) -> str:
    """Format a clear human-readable warning and cleanup recommendation."""
    lines: list[str] = []
    for snap, kver, err in space_errors:
        lines.append(
            f"Not enough free space on {cfg.boot_dir} to save the kernel for snapshot #{snap.id} ({kver})."
        )
        lines.append(
            f"  Free: {_fmt_mib(err.free_bytes)} | "
            f"Needed: {_fmt_mib(err.needed_bytes + err.reserve_bytes)} "
            f"(includes {cfg.min_free_boot_mb} MiB reserve) | "
            f"Short by: {_fmt_mib(err.deficit_bytes)}"
        )

    all_ids = sorted({sid for b in plans for sid in b["snapshot_ids"]})
    if plans and all_ids:
        lines.append("")
        lines.append(
            f"Deleting these older snapshots would free ~{_fmt_mib(reclaimed_bytes)} on {cfg.boot_dir}:"
        )
        for bundle in plans:
            lines.append(f"  - Kernel {bundle['kernel_version']} ({_fmt_mib(bundle['size_bytes'])}):")
            snap_map = {s.id: s for s in bundle["snapshots"]}
            for sid in bundle["snapshot_ids"]:
                s = snap_map.get(sid)
                if s:
                    desc = re.sub(r"\s+", " ", s.description).strip()
                    if len(desc) > 50:
                        desc = desc[:47].rstrip() + "..."
                    parts = [f"#{sid}"]
                    if s.date:
                        parts.append(s.date)
                    tags: list[str] = []
                    if s.snap_type:
                        tags.append(s.snap_type)
                    if not s.cleanup:
                        tags.append("manual")
                    if tags:
                        parts.append(f"[{', '.join(tags)}]")
                    if desc:
                        parts.append(desc)
                    lines.append("      " + "  ".join(parts))
                else:
                    lines.append(f"      #{sid}")
        id_str = " ".join(str(i) for i in all_ids)
        lines.append("")
        lines.append(f"Manual command: sudo snapper -c {cfg.snapper_config} delete {id_str}")
    else:
        lines.append("")
        lines.append(
            f"No older snapshot kernel bundles can be deleted to free space on {cfg.boot_dir}."
        )
        lines.append(
            f"Try removing unused kernels or checking usage with: sudo grub-snapper-sync --status"
        )

    return "\n".join(lines)


def send_low_space_notification(title: str, body: str) -> bool:
    """Best-effort critical desktop notification for non-interactive low-space warnings."""
    notify_bin = shutil.which("notify-send")
    if not notify_bin:
        LOG.debug("notify-send not found; skipping desktop notification.")
        return False

    base_args = [
        notify_bin,
        "--urgency=critical",
        "--app-name=grub-snapper-sync",
        "--icon=drive-harddisk",
        title,
        body,
    ]

    if os.geteuid() != 0:
        if not os.environ.get("DBUS_SESSION_BUS_ADDRESS"):
            return False
        try:
            res = run_cmd(base_args, check=False, timeout=NOTIFY_TIMEOUT_SECS)
            return res.returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            LOG.debug("notify-send failed or timed out.")
            return False

    runuser_bin = shutil.which("runuser")
    if not runuser_bin:
        LOG.debug("runuser not found; skipping desktop notification from root.")
        return False

    sent = False
    run_user_dir = Path("/run/user")
    if not run_user_dir.is_dir():
        return False

    nologin_shells = {"/sbin/nologin", "/usr/sbin/nologin", "/bin/false", "/usr/bin/false"}
    uid_dirs = sorted(
        (p for p in run_user_dir.iterdir() if p.name.isdigit() and int(p.name) >= MIN_HUMAN_UID),
        key=lambda p: int(p.name),
    )
    for uid_dir in uid_dirs:
        bus_path = uid_dir / "bus"
        if not bus_path.exists():
            continue
        try:
            pw = pwd.getpwuid(int(uid_dir.name))
        except KeyError:
            continue
        if pw.pw_shell in nologin_shells:
            continue
        cmd = [
            runuser_bin,
            "-u",
            pw.pw_name,
            "--",
            "env",
            f"XDG_RUNTIME_DIR={uid_dir}",
            f"DBUS_SESSION_BUS_ADDRESS=unix:path={bus_path}",
            *base_args,
        ]
        try:
            res = run_cmd(cmd, check=False, timeout=NOTIFY_TIMEOUT_SECS)
        except (OSError, subprocess.TimeoutExpired):
            LOG.debug("notify-send for user %s failed or timed out.", pw.pw_name)
            continue
        if res.returncode == 0:
            sent = True
    return sent


def delete_snapper_snapshots(snapper_config: str, snap_ids: list[int], *, dry_run: bool) -> bool:
    """Delete specified snapshot IDs via snapper."""
    if not snap_ids:
        return False
    cmd = ["snapper", "-c", snapper_config, "delete", *(str(i) for i in snap_ids)]
    if dry_run:
        LOG.info("[dry-run] Would run: %s", " ".join(cmd))
        return True
    try:
        res = run_cmd(cmd, check=False)
    except FileNotFoundError:
        LOG.error("snapper executable not found in PATH.")
        return False
    if res.returncode != 0:
        stderr = (res.stderr or res.stdout or "").strip()
        LOG.error("snapper delete failed (rc=%d): %s", res.returncode, stderr)
        return False
    LOG.info("Deleted snapshots: %s", ", ".join(f"#{i}" for i in snap_ids))
    return True


def _open_tty():
    """
    Open /dev/tty as separate (read, write) streams for non-seekable TTY devices,
    only when this process is in the foreground process group (preventing SIGTTIN).
    """
    tty_r = None
    tty_w = None
    try:
        tty_r = open("/dev/tty", "r", encoding="utf-8", errors="replace")
        if os.tcgetpgrp(tty_r.fileno()) != os.getpgrp():
            tty_r.close()
            return None
        tty_w = open("/dev/tty", "w", encoding="utf-8", errors="replace")
        return (tty_r, tty_w)
    except OSError:
        if tty_r is not None:
            tty_r.close()
        if tty_w is not None:
            tty_w.close()
        return None


def _prompt_low_space_action(
    report: str,
    candidate_ids: list[int],
    failed_ids: list[int],
    *,
    can_cover_deficit: bool,
    retry_exhausted: bool = False,
) -> str | None:
    """
    Prompt the user via /dev/tty when /boot is too full.
    Returns 'delete', 'continue', 'abort', or None if no interactive TTY is available.
    """
    pair = _open_tty()
    if pair is None:
        return None
    tty_r, tty_w = pair

    try:
        with tty_r, tty_w:
            failed_label = _format_snapshot_label(failed_ids)
            tty_w.write("\n" + "=" * 72 + "\n")
            tty_w.write("WARNING: Insufficient /boot space for grub-snapper-sync\n")
            tty_w.write("=" * 72 + "\n")
            tty_w.write(report + "\n\n")
            if retry_exhausted:
                tty_w.write("Note: Maximum automatic cleanup attempts reached.\n\n")
            if candidate_ids and not retry_exhausted:
                if not can_cover_deficit:
                    tty_w.write("Note: Deleting these snapshots may still not free the full amount needed.\n\n")
                tty_w.write("Choose an action:\n")
                tty_w.write("  [d] Delete these snapshots to free /boot space and retry\n")
                tty_w.write(f"  [c] Continue without a bootable GRUB entry for {failed_label}\n")
                tty_w.write("  [a] Abort (default)\n")
                tty_w.write("Choice [d/c/a]: ")
                valid = {"d": "delete", "delete": "delete", "c": "continue", "continue": "continue", "a": "abort", "abort": "abort", "": "abort"}
            else:
                tty_w.write("Choose an action:\n")
                tty_w.write(f"  [c] Continue without a bootable GRUB entry for {failed_label}\n")
                tty_w.write("  [a] Abort (default)\n")
                tty_w.write("Choice [c/a]: ")
                valid = {"c": "continue", "continue": "continue", "a": "abort", "abort": "abort", "": "abort"}
            tty_w.flush()

            try:
                raw = tty_r.readline()
            except (EOFError, KeyboardInterrupt):
                tty_w.write("\n")
                tty_w.flush()
                return "abort"

            if raw == "":
                # EOF
                return "abort"

            choice = raw.strip().lower()
            action = valid.get(choice, "abort")
            if choice not in valid:
                tty_w.write("Unrecognized choice; aborting.\n")
                tty_w.flush()
            return action
    except OSError:
        return None


def _run_sync_once(
    cfg: Config,
    *,
    dry_run: bool,
) -> tuple[
    list[Snapshot],
    list[SyncedEntry],
    list[tuple[Snapshot, str, InsufficientBootSpaceError]],
    int,
    int,
    bool,
]:
    """Execute one sync pass (caller holds ExclusiveLock): prune -> GC -> sync -> GRUB cfg -> restorecon."""
    snapshots = list_snapper_snapshots(cfg.snapper_config)
    active_ids = {s.id for s in snapshots}
    LOG.debug("Found %d active Snapper snapshots.", len(snapshots))

    # 1. Prune deleted snapshots and GC unreferenced kernel bundles FIRST to free /boot space.
    pruned_snaps = prune_deleted_snapshots(active_ids, cfg, dry_run=dry_run)
    pruned_store = gc_kernel_store(cfg, dry_run=dry_run)

    # 2. Sync each active snapshot 1-to-1 with its kernel & initramfs.
    synced_entries: list[SyncedEntry] = []
    space_errors: list[tuple[Snapshot, str, InsufficientBootSpaceError]] = []
    for snap in snapshots:
        entry = sync_snapshot(snap, cfg, dry_run=dry_run, space_errors=space_errors)
        if entry is not None:
            synced_entries.append(entry)

    # 3. Generate and validate /boot/grub2/snapshots.cfg.
    snapshots_subvol = detect_snapshots_subvol(cfg)
    boot_uuid = detect_boot_uuid(cfg.boot_dir)
    grub_cfg_text = render_snapshots_cfg(synced_entries, snapshots_subvol, boot_uuid, cfg)
    cfg_updated = write_grub_snapshots_cfg(grub_cfg_text, cfg, dry_run=dry_run)

    # 4. Run one final GC pass in case a partial entry was cleaned up, then restorecon.
    pruned_store += gc_kernel_store(cfg, dry_run=dry_run)
    run_restorecon(
        [cfg.snapshot_boot_dir, cfg.kernel_store_dir, cfg.grub_snapshots_cfg],
        cfg,
        dry_run=dry_run,
    )

    LOG.info(
        "Sync complete: %d synced, %d snapshots pruned, %d kernel bundles GC'd, grub_cfg=%s",
        len(synced_entries),
        pruned_snaps,
        pruned_store,
        "updated" if cfg_updated else "unchanged",
    )
    return (snapshots, synced_entries, space_errors, pruned_snaps, pruned_store, cfg_updated)


def perform_sync(
    cfg: Config,
    *,
    dry_run: bool = False,
    interactive: bool = True,
    current_snapshot: int | None = None,
    on_low_space: str | None = None,
    notify: bool | None = None,
) -> int:
    """Run full sync cycle, handling insufficient /boot space with optional cleanup prompt."""
    policy = (on_low_space or cfg.on_insufficient_boot_space or "abort").strip().lower()
    if policy not in ("abort", "continue"):
        policy = "abort"
    should_notify = cfg.notify_on_low_space if notify is None else notify

    # Hold ExclusiveLock across the full sync + interactive prompt + cleanup loop so
    # grub-snapper-sync.service (triggered by /.snapshots path watch) waits cleanly
    # instead of racing during the prompt or snapper delete.
    with ExclusiveLock(cfg.lock_file, enabled=not dry_run):
        retries_left = MAX_CLEANUP_RETRIES
        while True:
            snapshots, _synced, space_errors, _pruned_snaps, _pruned_store, _updated = _run_sync_once(
                cfg, dry_run=dry_run
            )
            if not space_errors:
                return 0

            deficit_bytes = max(err.deficit_bytes for _, _, err in space_errors)
            failed_ids = [snap.id for snap, _, _ in space_errors]
            exclude_ids = set(failed_ids)
            if current_snapshot is not None:
                exclude_ids.add(current_snapshot)
            booted_id = detect_booted_snapshot_id()
            if booted_id is not None:
                exclude_ids.add(booted_id)

            plans, reclaimed_bytes = plan_boot_space_cleanup(
                cfg, snapshots, deficit_bytes, exclude_ids=exclude_ids
            )
            candidate_ids = sorted({sid for b in plans for sid in b["snapshot_ids"]})
            report = format_low_space_report(space_errors, plans, reclaimed_bytes, cfg)

            # If invoked for a specific current_snapshot (e.g. DNF5 pre_transaction) and
            # that snapshot itself synced fine, do not block/abort the transaction or risk
            # orphaning its /boot entry because of unrelated older unsynced snapshots.
            if current_snapshot is not None and current_snapshot not in failed_ids:
                LOG.warning(
                    "Snapshot #%d synced successfully, but older %s could not be saved due to low %s space:\n%s",
                    current_snapshot,
                    _format_snapshot_label(failed_ids),
                    cfg.boot_dir,
                    report,
                )
                return 0

            if dry_run:
                LOG.warning("%s", report)
                return EXIT_INSUFFICIENT_BOOT_SPACE if policy == "abort" else 0

            if interactive:
                exhausted = retries_left <= 0
                action = _prompt_low_space_action(
                    report,
                    [] if exhausted else candidate_ids,
                    failed_ids,
                    can_cover_deficit=(not exhausted and reclaimed_bytes >= deficit_bytes),
                    retry_exhausted=exhausted,
                )
                if action == "delete" and not exhausted:
                    if delete_snapper_snapshots(cfg.snapper_config, candidate_ids, dry_run=False):
                        retries_left -= 1
                        continue
                    LOG.error("Could not delete suggested snapshots; aborting.")
                    return EXIT_INSUFFICIENT_BOOT_SPACE
                if action == "continue":
                    LOG.warning(
                        "Continuing without bootable GRUB entries for %s.",
                        _format_snapshot_label(failed_ids),
                    )
                    return 0
                if action == "abort":
                    LOG.error("Aborted due to insufficient free space on %s.", cfg.boot_dir)
                    return EXIT_INSUFFICIENT_BOOT_SPACE

            # Non-interactive path (GUI updater, unattended update, systemd watcher, or --no-prompt)
            LOG.error("%s", report)
            if should_notify:
                failed_label = _format_snapshot_label(failed_ids)
                if candidate_ids:
                    id_str = " ".join(str(i) for i in candidate_ids)
                    body = (
                        f"Could not save kernel for {failed_label} "
                        f"(free space below {cfg.min_free_boot_mb} MiB reserve). "
                        f"Delete older snapshots to free ~{_fmt_mib(reclaimed_bytes)}: "
                        f"sudo snapper -c {cfg.snapper_config} delete {id_str}"
                    )
                else:
                    body = (
                        f"Could not save kernel for {failed_label} "
                        f"(free space below {cfg.min_free_boot_mb} MiB reserve). "
                        f"Check usage with: sudo grub-snapper-sync --status"
                    )
                if policy == "abort":
                    notif_title = "Low /boot space — Snapshot sync stopped"
                    body += " (Operation stopped.)"
                else:
                    notif_title = "Low /boot space — Snapshot skipped from GRUB"
                    body += " (Continued without a bootable GRUB entry.)"
                send_low_space_notification(notif_title, body)

            if policy == "continue":
                LOG.warning(
                    "on_insufficient_boot_space=continue; proceeding without bootable GRUB entries for %s.",
                    _format_snapshot_label(failed_ids),
                )
                return 0
            return EXIT_INSUFFICIENT_BOOT_SPACE


def detect_booted_snapshot_id(cmdline: str | None = None) -> int | None:
    """
    If the running system was booted from a Snapper snapshot (e.g.
    `rootflags=subvol=root/.snapshots/3/snapshot` or `subvol=@snapshots/3/snapshot`),
    return its integer snapshot ID; otherwise return None.
    """
    if cmdline is None:
        proc_cmdline = Path("/proc/cmdline")
        if not proc_cmdline.is_file():
            return None
        cmdline = proc_cmdline.read_text(encoding="utf-8", errors="replace")

    for tok in cmdline.split():
        if not tok.startswith("rootflags="):
            continue
        for flag in tok[len("rootflags=") :].split(","):
            if not flag.startswith("subvol="):
                continue
            subvol = flag[len("subvol=") :].lstrip("/")
            m = re.match(r"^(?:.+/)?(?:@?\.?snapshots)/(\d+)/snapshot$", subvol)
            if m:
                return int(m.group(1))
    return None


def parse_fstab_root(fstab_path: Path = Path("/etc/fstab")) -> tuple[str | None, str]:
    """Return (btrfs_uuid, root_subvol) parsed from /etc/fstab's `/` entry."""
    btrfs_uuid: str | None = None
    root_subvol = "root"
    if not fstab_path.is_file():
        return (btrfs_uuid, root_subvol)

    for raw_line in fstab_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        cols = line.split()
        if len(cols) < 4:
            continue
        spec, mountpoint, fstype, opts = cols[0], cols[1], cols[2], cols[3]
        if mountpoint != "/" or fstype != "btrfs":
            continue
        if spec.startswith("UUID="):
            btrfs_uuid = spec[len("UUID=") :]
        for opt in opts.split(","):
            if opt.startswith("subvol="):
                root_subvol = opt[len("subvol=") :].lstrip("/")
        break

    return (btrfs_uuid, root_subvol)


def _detect_btrfs_uuid_fallback() -> str | None:
    """Fallback Btrfs UUID detection from /proc/cmdline `root=UUID=...`."""
    proc_cmdline = Path("/proc/cmdline")
    if proc_cmdline.is_file():
        for tok in proc_cmdline.read_text(encoding="utf-8", errors="replace").split():
            if tok.startswith("root=UUID="):
                return tok[len("root=UUID=") :]
    return None


def _restore_boot_kernel_if_missing(
    snap_id: int,
    root_subvol: str,
    cfg: Config,
    *,
    dry_run: bool,
) -> None:
    """
    If DNF pruned the promoted snapshot's kernel from /boot, restore vmlinuz,
    initramfs, and a BLS entry from /boot/snapshots/<id>/ and make it default.
    """
    snap_boot_dir = cfg.snapshot_boot_dir / str(snap_id)
    meta = load_snapshot_meta(snap_boot_dir)
    if meta is None:
        LOG.warning(
            "No /boot/snapshots/%d metadata found; skipping /boot kernel verification.",
            snap_id,
        )
        return

    kver = meta["kernel_version"]
    base_options = meta["base_options"]
    vmlinuz_dst = cfg.boot_dir / f"vmlinuz-{kver}"
    initramfs_dst = cfg.boot_dir / f"initramfs-{kver}.img"
    restored_paths: list[Path] = []

    if not vmlinuz_dst.is_file():
        if dry_run:
            LOG.info("[dry-run] Would restore pruned kernel %s from %s", vmlinuz_dst, snap_boot_dir)
        else:
            _copy_file_fsync(snap_boot_dir / "vmlinuz", vmlinuz_dst, 0o755)
            LOG.info("Restored pruned kernel: %s", vmlinuz_dst)
            restored_paths.append(vmlinuz_dst)

    if not initramfs_dst.is_file():
        if dry_run:
            LOG.info("[dry-run] Would restore pruned initramfs %s from %s", initramfs_dst, snap_boot_dir)
        else:
            _copy_file_fsync(snap_boot_dir / "initramfs.img", initramfs_dst, 0o600)
            LOG.info("Restored pruned initramfs: %s", initramfs_dst)
            restored_paths.append(initramfs_dst)

    # Ensure a matching BLS entry exists for kver
    bls_exists = False
    if cfg.bls_entries_dir.is_dir():
        for entry in cfg.bls_entries_dir.glob("*.conf"):
            if "rescue" in entry.name.lower():
                continue
            ver, _ = parse_bls_entry(entry)
            if ver == kver or entry.name.endswith(f"-{kver}.conf"):
                bls_exists = True
                break

    if not bls_exists:
        machine_id = "fedora"
        mid_path = Path("/etc/machine-id")
        if mid_path.is_file():
            raw_mid = mid_path.read_text(encoding="utf-8", errors="replace").strip()
            if raw_mid:
                machine_id = raw_mid
        bls_path = cfg.bls_entries_dir / f"{machine_id}-{kver}.conf"
        restored_opts = rewrite_kernel_options(
            base_options,
            root_subvol,
            enable_overlayfs=False,
        )
        bls_content = (
            f"title Fedora Linux ({kver})\n"
            f"version {kver}\n"
            f"linux /vmlinuz-{kver}\n"
            f"initrd /initramfs-{kver}.img\n"
            f"options {restored_opts}\n"
            f"grub_users $grub_users\n"
            f"grub_arg --unrestricted\n"
            f"grub_class fedora\n"
        )
        if dry_run:
            LOG.info("[dry-run] Would recreate BLS entry %s", bls_path)
        else:
            cfg.bls_entries_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            _atomic_write_text(bls_path, bls_content, mode=0o644)
            LOG.info("Recreated BLS entry: %s", bls_path)
            restored_paths.append(bls_path)

    # Point default kernel at the promoted snapshot's kernel if different
    grubby = shutil.which("grubby")
    if grubby and (vmlinuz_dst.is_file() or dry_run):
        cur_default = run_cmd([grubby, "--default-kernel"], check=False)
        if cur_default.returncode != 0 or cur_default.stdout.strip() != str(vmlinuz_dst):
            if dry_run:
                LOG.info("[dry-run] Would run: grubby --set-default=%s", vmlinuz_dst)
            else:
                res = run_cmd([grubby, f"--set-default={vmlinuz_dst}"], check=False)
                if res.returncode == 0:
                    LOG.info("Set default boot kernel to %s", vmlinuz_dst)
                else:
                    LOG.warning("grubby --set-default failed: %s", (res.stderr or "").strip())

    if restored_paths:
        run_restorecon(restored_paths, cfg, dry_run=dry_run)


def promote_snapshot(
    snap_id: int,
    cfg: Config,
    *,
    dry_run: bool = False,
    fstab_path: Path = Path("/etc/fstab"),
) -> int:
    """
    Promote Snapper snapshot `<snap_id>` to become the active writable `root`
    Btrfs subvolume (backing up the previous `root` as `root_backup_<timestamp>`).
    Handles both nested `root/.snapshots` and flat `@snapshots` layouts, and
    restores the snapshot's kernel/initramfs/BLS entry on /boot if pruned.
    """
    btrfs_bin = shutil.which("btrfs")
    mount_bin = shutil.which("mount")
    umount_bin = shutil.which("umount")
    if not dry_run and (not btrfs_bin or not mount_bin or not umount_bin):
        raise SyncError("btrfs, mount, and umount commands are required to promote a snapshot.")

    btrfs_uuid, root_subvol = parse_fstab_root(fstab_path)
    if not btrfs_uuid:
        btrfs_uuid = _detect_btrfs_uuid_fallback()
    if not btrfs_uuid:
        raise SyncError("Could not determine Btrfs filesystem UUID from /etc/fstab or /proc/cmdline.")

    timestamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    backup_subvol = f"{root_subvol}_backup_{timestamp}"

    with ExclusiveLock(cfg.lock_file, enabled=not dry_run):
        top_mnt = Path(tempfile.mkdtemp(prefix="grub-snapper-promote-", dir="/tmp"))
        mounted = False
        try:
            if dry_run:
                LOG.info("[dry-run] Would mount UUID=%s (subvolid=5) at %s", btrfs_uuid, top_mnt)
                LOG.info(
                    "[dry-run] Would back up '%s' -> '%s' and create RW snapshot from #%d as '%s'",
                    root_subvol,
                    backup_subvol,
                    snap_id,
                    root_subvol,
                )
                _restore_boot_kernel_if_missing(snap_id, root_subvol, cfg, dry_run=True)
                return 0

            run_cmd([mount_bin, "-o", "subvolid=5", f"UUID={btrfs_uuid}", str(top_mnt)])
            mounted = True

            current_root = top_mnt / root_subvol
            if not current_root.is_dir():
                raise SyncError(f"Root subvolume '{root_subvol}' not found at Btrfs top-level.")

            # Locate snapshot #<snap_id> in either flat or nested layout
            flat_candidate: Path | None = None
            configured_subvol = (
                cfg.snapshots_subvol.lstrip("/")
                if cfg.snapshots_subvol and cfg.snapshots_subvol.lower() != "auto"
                else "@snapshots"
            )
            for flat_name in dict.fromkeys([configured_subvol, "@snapshots", ".snapshots"]):
                cand = top_mnt / flat_name / str(snap_id) / "snapshot"
                if cand.is_dir():
                    flat_candidate = cand
                    break

            nested_snaps_dir = current_root / ".snapshots"
            nested_candidate = nested_snaps_dir / str(snap_id) / "snapshot"

            if flat_candidate is not None:
                layout = "flat"
                LOG.info("Located snapshot #%d in flat layout: %s", snap_id, flat_candidate)
            elif nested_candidate.is_dir():
                layout = "nested"
                LOG.info("Located snapshot #%d in nested layout: %s", snap_id, nested_candidate)
            else:
                raise SyncError(
                    f"Snapshot #{snap_id} not found under flat ({configured_subvol}) "
                    f"or nested ({root_subvol}/.snapshots) subvolumes."
                )

            backup_root = top_mnt / backup_subvol
            if backup_root.exists():
                raise SyncError(f"Backup target {backup_root} already exists; aborting.")

            # Step 1: Move current root aside to backup
            LOG.info("Moving '%s' -> '%s'", root_subvol, backup_subvol)
            os.rename(current_root, backup_root)

            # Step 2: Create writable snapshot of target as the new root
            try:
                if layout == "flat":
                    target_snap = flat_candidate
                else:
                    target_snap = backup_root / ".snapshots" / str(snap_id) / "snapshot"

                LOG.info("Creating writable '%s' subvolume from snapshot #%d", root_subvol, snap_id)
                run_cmd([btrfs_bin, "subvolume", "snapshot", str(target_snap), str(current_root)])

                # Step 3: Preserve nested .snapshots subvolume inside the new root
                if layout == "nested":
                    old_nested = backup_root / ".snapshots"
                    new_nested = current_root / ".snapshots"
                    if new_nested.is_dir() and not any(new_nested.iterdir()):
                        new_nested.rmdir()
                    elif new_nested.exists():
                        shutil.rmtree(new_nested)
                    os.rename(old_nested, new_nested)
                    LOG.info("Moved nested '.snapshots' subvolume into restored '%s'", root_subvol)
                else:
                    (current_root / ".snapshots").mkdir(exist_ok=True, mode=0o750)
            except Exception:
                # Roll back rename if snapshot creation failed so the system remains bootable
                LOG.error("Promotion failed; rolling back '%s' -> '%s'", backup_subvol, root_subvol)
                if not current_root.exists() and backup_root.exists():
                    os.rename(backup_root, current_root)
                raise

        finally:
            if mounted:
                run_cmd([umount_bin, str(top_mnt)], check=False)
            try:
                top_mnt.rmdir()
            except OSError:
                pass

        # Step 4: Restore pruned kernel/initramfs/BLS entry on /boot if needed
        _restore_boot_kernel_if_missing(snap_id, root_subvol, cfg, dry_run=False)
        LOG.info(
            "Snapshot #%d promoted to '%s' (previous root backed up as '%s'). Reboot to activate.",
            snap_id,
            root_subvol,
            backup_subvol,
        )
        return 0


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="grub-snapper-sync",
        description="Sync Snapper Btrfs snapshots 1-to-1 with kernels on /boot and generate GRUB2 submenu.",
    )
    parser.add_argument(
        "-c",
        "--config",
        type=Path,
        default=DEFAULT_CONFIG_PATH,
        help=f"Path to configuration file (default: {DEFAULT_CONFIG_PATH})",
    )
    parser.add_argument(
        "-n",
        "--dry-run",
        action="store_true",
        help="Show actions that would be taken without modifying /boot.",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Enable verbose debug logging.",
    )
    parser.add_argument(
        "-q",
        "--quiet",
        action="store_true",
        help="Suppress informational messages; only log warnings and errors.",
    )
    parser.add_argument(
        "--status",
        action="store_true",
        help="Display currently synced snapshots and /boot kernel store usage, then exit.",
    )
    parser.add_argument(
        "--booted-snapshot",
        action="store_true",
        help="Print the active Snapper snapshot ID if currently booted from a snapshot (exit 1 otherwise).",
    )
    parser.add_argument(
        "--promote",
        nargs="?",
        const="auto",
        metavar="SNAPSHOT_ID",
        help="Promote the currently booted snapshot (or SNAPSHOT_ID) to become the active writable root subvolume.",
    )
    parser.add_argument(
        "--snapper-config",
        help="Override Snapper configuration name from config file.",
    )
    parser.add_argument(
        "--max-entries",
        type=int,
        help="Override maximum number of entries in the GRUB submenu (0 = unlimited).",
    )
    parser.add_argument(
        "--on-low-space",
        choices=("abort", "continue"),
        default=None,
        help="Override behavior when /boot has insufficient space (default from config: abort).",
    )
    parser.add_argument(
        "--current-snapshot",
        type=int,
        default=None,
        metavar="SNAPSHOT_ID",
        help="Snapshot ID being created now (excluded from cleanup suggestions).",
    )
    parser.add_argument(
        "--no-prompt",
        action="store_true",
        help="Never prompt interactively on low /boot space (for unattended/scripted runs).",
    )
    parser.add_argument(
        "--no-notify",
        action="store_true",
        help="Suppress desktop notifications on low /boot space for this run.",
    )
    overlay_group = parser.add_mutually_exclusive_group()
    overlay_group.add_argument(
        "--overlayfs",
        action="store_true",
        default=None,
        help="Enable read-only overlayfs boot parameter for this run.",
    )
    overlay_group.add_argument(
        "--no-overlayfs",
        action="store_false",
        dest="overlayfs",
        help="Disable read-only overlayfs boot parameter for this run.",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    level = logging.INFO
    if args.verbose:
        level = logging.DEBUG
    elif args.quiet:
        level = logging.WARNING

    logging.basicConfig(
        level=level,
        format="%(levelname)s: %(message)s",
    )

    cfg = load_config(args.config)
    if args.snapper_config:
        cfg.snapper_config = args.snapper_config
    if args.max_entries is not None:
        cfg.max_entries = args.max_entries
    if args.overlayfs is not None:
        cfg.enable_overlayfs = args.overlayfs

    if args.booted_snapshot:
        booted_id = detect_booted_snapshot_id()
        if booted_id is None:
            return 1
        print(booted_id)
        return 0

    if args.status:
        return print_status(cfg)

    if args.promote is not None:
        if args.promote == "auto":
            target_id = detect_booted_snapshot_id()
            if target_id is None:
                LOG.error(
                    "Not currently booted from a Snapper snapshot. Pass an explicit snapshot ID: "
                    "grub-snapper-sync --promote <ID>"
                )
                return 1
        else:
            if not args.promote.isdigit():
                LOG.error("Invalid snapshot ID: %s", args.promote)
                return 1
            target_id = int(args.promote)

        if not args.dry_run and os.geteuid() != 0:
            LOG.error("Must be run as root to promote a snapshot (or pass --dry-run).")
            return 1

        try:
            return promote_snapshot(target_id, cfg, dry_run=args.dry_run)
        except SyncError as exc:
            LOG.error("%s", exc)
            return 1

    if not args.dry_run and os.geteuid() != 0:
        LOG.error("Must be run as root (or pass --dry-run to inspect).")
        return 1

    try:
        return perform_sync(
            cfg,
            dry_run=args.dry_run,
            interactive=not args.no_prompt,
            current_snapshot=args.current_snapshot,
            on_low_space=args.on_low_space,
            notify=False if args.no_notify else None,
        )
    except SyncError as exc:
        LOG.error("%s", exc)
        return 1


if __name__ == "__main__":
    sys.exit(main())
