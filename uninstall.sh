#!/bin/sh
# Remove a WiThernet installed by install.sh.  Usage: sudo ./uninstall.sh [--purge]
# (--purge also deletes /etc/withernet. Distro packages: use apt/dnf/pacman instead.)
set -eu
if [ "$(id -u)" -ne 0 ]; then
    exec sudo "$0" "$@"
fi
systemctl disable --now withernet.service 2>/dev/null || true
/usr/local/bin/withernet cleanup 2>/dev/null || /opt/withernet/bin/withernet cleanup 2>/dev/null || true
APP=io.github.withernet.WiThernet
rm -rf /usr/local/lib/withernet /opt/withernet /usr/local/share/doc/withernet
rm -f /etc/systemd/system/withernet.service /usr/local/bin/withernet /usr/local/bin/withernet-gui \
      /usr/share/polkit-1/actions/io.github.withernet.policy \
      /usr/local/share/applications/$APP.desktop /usr/share/applications/withernet.desktop \
      /usr/local/share/metainfo/$APP.metainfo.xml \
      /usr/local/share/icons/hicolor/scalable/apps/$APP.svg \
      /usr/local/share/icons/hicolor/symbolic/apps/$APP-symbolic.svg
systemctl daemon-reload
[ "${1:-}" = "--purge" ] && rm -rf /etc/withernet
echo "WiThernet removed."
