Name:           grub-snapper-sync
Version:        1.4
Release:        %{?autorelease}%{!?autorelease:1%{?dist}}
Summary:        Bind Snapper Btrfs snapshots 1-to-1 with /boot kernels in GRUB2 with OverlayFS boot and snapshot promotion

License:        GPL-3.0-or-later
URL:            https://github.com/Xarianne/grub-snapper-sync
Source0:        %{url}/archive/v%{version}/%{name}-%{version}.tar.gz

BuildArch:      noarch
BuildRequires:  systemd-rpm-macros
BuildRequires:  python3

Requires:       python3
Requires:       snapper
Requires:       btrfs-progs
Requires:       libdnf5-plugin-actions
Requires:       dracut-live
Requires:       grub2-tools
Requires:       grubby
Requires:       policycoreutils
Requires:       polkit
Requires:       libnotify
Requires:       zenity
%{?systemd_requires}

%description
A Fedora-native equivalent of limine-snapper-sync for stock signed shim + GRUB2
+ Secure Boot + SELinux Enforcing. Binds Snapper Btrfs snapshots 1-to-1 with
their exact vmlinuz and initramfs in a content-addressed hardlink store on
/boot, generates a GRUB2 submenu (/boot/grub2/snapshots.cfg), bundles Dracut
OverlayFS support for writable read-only desktop boots, and provides a desktop
notification prompt and CLI (--promote) to promote a booted snapshot into the
active writable root subvolume.

%prep
%autosetup
find . -type f -name "*.sh" -exec sed -i 's/\r$//' {} +

%build
# Pure Python + shell scripts; nothing to compile.

%check
python3 -m py_compile grub-snapper-sync.py
bash -n dnf5-snapper-pre.sh dnf5-snapper-post.sh snapshot-boot-notify.sh
python3 -m unittest discover -s tests -v

%install
rm -rf %{buildroot}

install -D -p -m 0755 grub-snapper-sync.py %{buildroot}%{_bindir}/grub-snapper-sync
install -D -p -m 0755 dnf5-snapper-pre.sh %{buildroot}%{_libexecdir}/%{name}/dnf5-snapper-pre
install -D -p -m 0755 dnf5-snapper-post.sh %{buildroot}%{_libexecdir}/%{name}/dnf5-snapper-post
install -D -p -m 0755 snapshot-boot-notify.sh %{buildroot}%{_libexecdir}/%{name}/snapshot-boot-notify

install -D -p -m 0644 grub-snapper-sync.conf %{buildroot}%{_sysconfdir}/grub-snapper-sync.conf
install -D -p -m 0644 snapper.actions %{buildroot}%{_sysconfdir}/dnf/libdnf5-plugins/actions.d/snapper.actions
install -D -p -m 0644 90-snapper-overlayfs.conf %{buildroot}%{_prefix}/lib/dracut/dracut.conf.d/90-snapper-overlayfs.conf

install -D -p -m 0644 grub-snapper-sync.path %{buildroot}%{_unitdir}/grub-snapper-sync.path
install -D -p -m 0644 grub-snapper-sync.service %{buildroot}%{_unitdir}/grub-snapper-sync.service

install -D -p -m 0644 grub-snapper-restore-prompt.desktop \
    %{buildroot}%{_sysconfdir}/xdg/autostart/grub-snapper-restore-prompt.desktop
install -D -p -m 0644 org.fedora.grub-snapper-sync.policy \
    %{buildroot}%{_datadir}/polkit-1/actions/org.fedora.grub-snapper-sync.policy

%post
%systemd_post grub-snapper-sync.path

if mountpoint -q /boot 2>/dev/null; then
    install -d -m 0755 -o root -g root /boot/snapshot-kernels /boot/snapshots

    CUSTOM_CFG="/boot/grub2/custom.cfg"
    if [ -f "${CUSTOM_CFG}" ]; then
        if ! grep -q 'snapshots.cfg' "${CUSTOM_CFG}"; then
            cat >> "${CUSTOM_CFG}" <<'EOF'

# Added by grub-snapper-sync
if [ -f "${prefix}/snapshots.cfg" ]; then
    source "${prefix}/snapshots.cfg"
fi
EOF
        fi
    else
        cat > "${CUSTOM_CFG}" <<'EOF'
# Sourced automatically by Fedora's stock /etc/grub.d/41_custom block in /boot/grub2/grub.cfg.
if [ -f "${prefix}/snapshots.cfg" ]; then
    source "${prefix}/snapshots.cfg"
fi
EOF
        chmod 0644 "${CUSTOM_CFG}"
    fi

    if [ "$1" -eq 1 ]; then
        if command -v grub2-editenv >/dev/null 2>&1; then
            grub2-editenv - unset menu_auto_hide >/dev/null 2>&1 || :
        fi
        if command -v dracut >/dev/null 2>&1; then
            dracut --regenerate-all --force >/dev/null 2>&1 || :
        fi
    fi

    if command -v restorecon >/dev/null 2>&1 && [ -d /sys/fs/selinux ]; then
        restorecon -R /boot/grub2/custom.cfg /boot/snapshot-kernels /boot/snapshots >/dev/null 2>&1 || :
    fi

    if [ -f /etc/snapper/configs/root ]; then
        %{_bindir}/grub-snapper-sync --quiet --no-prompt --on-low-space continue --no-notify >/dev/null 2>&1 || :
    fi
fi

if [ "$1" -eq 1 ] && command -v systemctl >/dev/null 2>&1; then
    systemctl enable --now grub-snapper-sync.path >/dev/null 2>&1 || :
fi

%preun
%systemd_preun grub-snapper-sync.path

%postun
%systemd_postun_with_restart grub-snapper-sync.path

%files
%license LICENSE
%doc README.md
%{_bindir}/grub-snapper-sync
%dir %{_libexecdir}/%{name}
%{_libexecdir}/%{name}/dnf5-snapper-pre
%{_libexecdir}/%{name}/dnf5-snapper-post
%{_libexecdir}/%{name}/snapshot-boot-notify
%config(noreplace) %{_sysconfdir}/grub-snapper-sync.conf
%config(noreplace) %{_sysconfdir}/dnf/libdnf5-plugins/actions.d/snapper.actions
%{_prefix}/lib/dracut/dracut.conf.d/90-snapper-overlayfs.conf
%{_unitdir}/grub-snapper-sync.path
%{_unitdir}/grub-snapper-sync.service
%{_sysconfdir}/xdg/autostart/grub-snapper-restore-prompt.desktop
%{_datadir}/polkit-1/actions/org.fedora.grub-snapper-sync.policy

%changelog
%autochangelog
