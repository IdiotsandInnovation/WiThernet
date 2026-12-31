#!/bin/sh
# Install WiThernet system-wide under /usr/local.  Usage: sudo ./install.sh
# (Distro packages - .deb/.rpm/Arch - install under /usr instead; see packaging/build.sh.)
set -eu

if [ "$(id -u)" -ne 0 ]; then
    exec sudo "$0" "$@"
fi

SRC="$(cd "$(dirname "$0")" && pwd)"
USER_UID="${SUDO_UID:-${PKEXEC_UID:-}}"

for tool in nft ip ss python3; do
    command -v "$tool" >/dev/null 2>&1 || { echo "missing required tool: $tool" >&2; exit 1; }
done
if [ "$(stat -fc %T /sys/fs/cgroup)" != "cgroup2fs" ]; then
    echo "WiThernet needs the unified cgroup v2 hierarchy (/sys/fs/cgroup)." >&2
    exit 1
fi
if ! /usr/bin/python3 -c 'import gi; gi.require_version("Adw","1")' 2>/dev/null; then
    echo "note: the GUI needs PyGObject + libadwaita (Debian/Ubuntu: apt install python3-gi gir1.2-adw-1;" >&2
    echo "      Fedora: dnf install python3-gobject libadwaita; Arch: pacman -S python-gobject libadwaita)" >&2
fi
if [ -f /usr/lib/systemd/system/withernet.service ] && [ -d /usr/lib/withernet ]; then
    echo "WiThernet is already installed from a distro package; remove that first." >&2
    exit 1
fi

# Remove the 0.1 layout (/opt/withernet + symlinks) if present.
systemctl stop withernet.service 2>/dev/null || true
rm -rf /opt/withernet
rm -f /usr/local/bin/withernet /usr/local/bin/withernet-gui /usr/share/applications/withernet.desktop

echo "Installing to /usr/local"
"$SRC/packaging/stage.sh" / /usr/local /etc/systemd/system
gtk-update-icon-cache -qtf /usr/local/share/icons/hicolor 2>/dev/null || true
update-desktop-database -q /usr/local/share/applications 2>/dev/null || true

# Let the installing user change settings from the GUI without a password prompt.
if [ -n "$USER_UID" ]; then
    /usr/bin/python3 -I - "$USER_UID" <<'PY'
import sys
sys.path.insert(0, "/usr/local/lib/withernet")
from withernet import config
cfg = config.load()
uid = int(sys.argv[1])
if uid not in cfg["allowed_users"]:
    cfg["allowed_users"].append(uid)
config.save(cfg)
PY
fi

systemctl daemon-reload
systemctl enable withernet.service >/dev/null 2>&1
systemctl restart withernet.service
echo
echo "Done. Open 'WiThernet' from your app menu, or run: withernet status"
