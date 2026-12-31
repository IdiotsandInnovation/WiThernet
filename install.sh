#!/bin/sh
# Install WiThernet system-wide. Usage: sudo ./install.sh
set -eu

if [ "$(id -u)" -ne 0 ]; then
    exec sudo "$0" "$@"
fi

SRC="$(cd "$(dirname "$0")" && pwd)"
PREFIX=/opt/withernet

for tool in nft ip python3; do
    command -v "$tool" >/dev/null 2>&1 || { echo "missing required tool: $tool" >&2; exit 1; }
done
if [ "$(stat -fc %T /sys/fs/cgroup)" != "cgroup2fs" ]; then
    echo "WiThernet needs the unified cgroup v2 hierarchy (/sys/fs/cgroup)." >&2
    exit 1
fi
if ! /usr/bin/python3 -c 'import gi; gi.require_version("Adw","1")' 2>/dev/null; then
    echo "note: GUI needs PyGObject + libadwaita (Debian/Ubuntu: apt install python3-gi gir1.2-adw-1;" >&2
    echo "      Fedora: dnf install python3-gobject libadwaita; Arch: pacman -S python-gobject libadwaita)" >&2
fi

echo "Installing to $PREFIX"
rm -rf "$PREFIX"
install -d "$PREFIX/withernet" "$PREFIX/bin"
install -m 0644 "$SRC"/withernet/*.py "$PREFIX/withernet/"
install -m 0755 "$SRC/bin/withernet" "$SRC/bin/withernet-gui" "$PREFIX/bin/"
ln -sf "$PREFIX/bin/withernet" /usr/local/bin/withernet
ln -sf "$PREFIX/bin/withernet-gui" /usr/local/bin/withernet-gui

install -m 0644 "$SRC/packaging/withernet.service" /etc/systemd/system/withernet.service
install -m 0644 "$SRC/packaging/withernet.desktop" /usr/share/applications/withernet.desktop
install -d /usr/share/polkit-1/actions
install -m 0644 "$SRC/packaging/io.github.withernet.policy" \
    /usr/share/polkit-1/actions/io.github.withernet.policy

# Create the config on first install and let the installing user edit it from the GUI.
install -d -m 0755 /etc/withernet
USER_UID="${SUDO_UID:-}"
if [ ! -f /etc/withernet/config.json ]; then
    /usr/bin/python3 -I - "$USER_UID" <<'PY'
import sys
sys.path.insert(0, "/opt/withernet")
from withernet import config
cfg = dict(config.DEFAULTS)
if sys.argv[1]:
    cfg["allowed_users"] = [int(sys.argv[1])]
config.save(cfg)
PY
    echo "Wrote /etc/withernet/config.json"
fi

systemctl daemon-reload
systemctl enable --now withernet.service
systemctl restart withernet.service
echo
echo "Done. Open 'WiThernet' from your app menu, or run: withernet status"
