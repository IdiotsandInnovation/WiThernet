#!/bin/sh
# Remove WiThernet. Usage: sudo ./uninstall.sh [--purge]   (--purge also deletes the config)
set -eu
if [ "$(id -u)" -ne 0 ]; then
    exec sudo "$0" "$@"
fi
systemctl disable --now withernet.service 2>/dev/null || true
/usr/bin/python3 -I /opt/withernet/bin/withernet cleanup 2>/dev/null || true
rm -f /etc/systemd/system/withernet.service /usr/local/bin/withernet /usr/local/bin/withernet-gui \
      /usr/share/applications/withernet.desktop /usr/share/polkit-1/actions/io.github.withernet.policy
rm -rf /opt/withernet
systemctl daemon-reload
[ "${1:-}" = "--purge" ] && rm -rf /etc/withernet
echo "WiThernet removed."
