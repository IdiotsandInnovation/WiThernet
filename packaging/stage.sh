#!/bin/sh
# Lay out an installed WiThernet tree under DESTDIR.
#   packaging/stage.sh DESTDIR PREFIX UNITDIR
# e.g. packaging/stage.sh build/deb /usr /usr/lib/systemd/system      (distro packages)
#      packaging/stage.sh /         /usr/local /etc/systemd/system    (install.sh)
set -eu
SRC="$(cd "$(dirname "$0")/.." && pwd)"
DEST="${1:?destdir}"; PREFIX="${2:?prefix}"; UNITDIR="${3:?unitdir}"
LIBDIR="$PREFIX/lib/withernet"
BINDIR="$PREFIX/bin"
APP=io.github.withernet.WiThernet

subst() { sed -e "s|@LIBDIR@|$LIBDIR|g" -e "s|@BINDIR@|$BINDIR|g" "$1"; }

install -d "$DEST$LIBDIR/withernet" "$DEST$BINDIR" "$DEST$UNITDIR" \
    "$DEST/usr/share/polkit-1/actions" "$DEST$PREFIX/share/applications" \
    "$DEST$PREFIX/share/icons/hicolor/scalable/apps" "$DEST$PREFIX/share/icons/hicolor/symbolic/apps" \
    "$DEST$PREFIX/share/metainfo" "$DEST$PREFIX/share/doc/withernet"
install -m 0644 "$SRC"/withernet/*.py "$DEST$LIBDIR/withernet/"
for b in withernet withernet-gui; do
    subst "$SRC/bin/$b" > "$DEST$BINDIR/$b"; chmod 0755 "$DEST$BINDIR/$b"
done
subst "$SRC/packaging/withernet.service" > "$DEST$UNITDIR/withernet.service"
subst "$SRC/packaging/io.github.withernet.policy" > "$DEST/usr/share/polkit-1/actions/io.github.withernet.policy"
subst "$SRC/packaging/$APP.desktop" > "$DEST$PREFIX/share/applications/$APP.desktop"
install -m 0644 "$SRC/packaging/$APP.metainfo.xml" "$DEST$PREFIX/share/metainfo/"
install -m 0644 "$SRC/data/icons/hicolor/scalable/apps/$APP.svg" "$DEST$PREFIX/share/icons/hicolor/scalable/apps/"
install -m 0644 "$SRC/data/icons/hicolor/symbolic/apps/$APP-symbolic.svg" "$DEST$PREFIX/share/icons/hicolor/symbolic/apps/"
install -m 0644 "$SRC/README.md" "$SRC/LICENSE" "$DEST$PREFIX/share/doc/withernet/"
chmod 0644 "$DEST$UNITDIR/withernet.service" "$DEST/usr/share/polkit-1/actions/io.github.withernet.policy" \
    "$DEST$PREFIX/share/applications/$APP.desktop"
