#!/bin/sh
# Build distributable packages into packages/ (override with OUT_DIR=...).
#
#   packaging/build.sh [tarball|deb|rpm|arch|appimage|all]   (default: all)
#
# deb is built locally with dpkg-deb when available (otherwise in Docker);
# rpm and arch are built inside Docker containers (fedora / archlinux) so no
# distro tooling is needed on the host. The AppImage uses appimagetool.
set -eu
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
VERSION="$(sed -n 's/^__version__ = "\(.*\)"/\1/p' withernet/__init__.py)"
DIST="${OUT_DIR:-$ROOT/packages}"
BUILD="$ROOT/build"
APP=io.github.withernet.WiThernet
APPIMAGETOOL_VERSION=1.9.1
mkdir -p "$DIST" "$BUILD"

log() { printf '\033[1m==> %s\033[0m\n' "$*"; }

tarball() {
    log "tarball"
    rm -rf "$BUILD/withernet-$VERSION"
    mkdir -p "$BUILD/withernet-$VERSION"
    cp -r bin withernet packaging data tests install.sh uninstall.sh README.md LICENSE \
        "$BUILD/withernet-$VERSION/"
    find "$BUILD/withernet-$VERSION" -name __pycache__ -prune -exec rm -rf {} +
    tar -C "$BUILD" --owner=0 --group=0 -czf "$DIST/withernet-$VERSION.tar.gz" "withernet-$VERSION"
}

deb() {
    log "deb"
    D="$BUILD/deb"
    rm -rf "$D"
    packaging/stage.sh "$D" /usr /usr/lib/systemd/system
    mkdir -p "$D/DEBIAN"
    SIZE=$(du -sk "$D" | cut -f1)
    sed -e "s/@VERSION@/$VERSION/" -e "s/@SIZE@/$SIZE/" packaging/debian/control > "$D/DEBIAN/control"
    for s in postinst prerm postrm; do
        install -m 0755 "packaging/debian/$s" "$D/DEBIAN/$s"
    done
    OUT="$DIST/withernet_${VERSION}-1_all.deb"
    if command -v dpkg-deb >/dev/null; then
        dpkg-deb --root-owner-group -Zxz --build "$D" "$OUT" >/dev/null
    else
        docker run --rm -v "$ROOT:/w" -v "$DIST:/out" -w /w debian:trixie-slim \
            dpkg-deb --root-owner-group -Zxz --build "build/deb" "/out/$(basename "$OUT")" >/dev/null
    fi
}

rpm() {
    log "rpm (in fedora container)"
    [ -f "$DIST/withernet-$VERSION.tar.gz" ] || tarball
    docker run --rm -v "$ROOT:/w:ro" -v "$DIST:/out" fedora:43 sh -euc "
        dnf -y -q install rpm-build systemd-rpm-macros >/dev/null
        mkdir -p ~/rpmbuild/SOURCES
        cp /out/withernet-$VERSION.tar.gz ~/rpmbuild/SOURCES/
        rpmbuild -bb --quiet --define 'ver $VERSION' /w/packaging/rpm/withernet.spec
        cp ~/rpmbuild/RPMS/noarch/*.rpm /out/
        chown $(id -u):$(id -g) /out/*.rpm"
}

arch() {
    log "arch (in archlinux container)"
    [ -f "$DIST/withernet-$VERSION.tar.gz" ] || tarball
    docker run --rm -v "$ROOT:/w:ro" -v "$DIST:/out" archlinux:latest sh -euc "
        pacman -Sy --noconfirm --needed base-devel >/dev/null 2>&1
        useradd -m builder
        mkdir /pkg && cp /w/packaging/arch/PKGBUILD /w/packaging/arch/withernet.install \
            /out/withernet-$VERSION.tar.gz /pkg/
        sed -i 's/^pkgver=.*/pkgver=$VERSION/' /pkg/PKGBUILD
        chown -R builder /pkg
        cd /pkg && su builder -c 'PKGEXT=.pkg.tar.zst makepkg --nodeps --noconfirm' >/dev/null
        cp /pkg/*.pkg.tar.zst /out/
        chown $(id -u):$(id -g) /out/*.pkg.tar.zst"
    # Ship the PKGBUILD too, for people who build from source / the AUR.
    sed "s/^pkgver=.*/pkgver=$VERSION/" packaging/arch/PKGBUILD > "$DIST/PKGBUILD"
}

appimage() {
    log "AppImage"
    [ -f "$DIST/withernet-$VERSION.tar.gz" ] || tarball
    TOOL="$BUILD/tools/appimagetool-$APPIMAGETOOL_VERSION"
    if [ ! -x "$TOOL" ]; then
        mkdir -p "$BUILD/tools"
        curl -fsSL -o "$TOOL.part" \
          "https://github.com/AppImage/appimagetool/releases/download/$APPIMAGETOOL_VERSION/appimagetool-x86_64.AppImage"
        chmod +x "$TOOL.part" && mv "$TOOL.part" "$TOOL"
    fi
    A="$BUILD/AppDir"
    rm -rf "$A"
    mkdir -p "$A/usr/share/withernet" "$A/usr/share/metainfo"
    tar -C "$A/usr/share/withernet" -xzf "$DIST/withernet-$VERSION.tar.gz"
    mv "$A/usr/share/withernet/withernet-$VERSION" "$A/usr/share/withernet/src"
    install -m 0755 packaging/appimage/AppRun "$A/AppRun"
    sed 's|^Exec=.*|Exec=withernet-gui|' "packaging/$APP.desktop" > "$A/$APP.desktop"
    cp "data/icons/hicolor/scalable/apps/$APP.svg" "$A/$APP.svg"
    ln -s "$APP.svg" "$A/.DirIcon"
    cp "packaging/$APP.metainfo.xml" "$A/usr/share/metainfo/$APP.appdata.xml"
    ARCH=x86_64 "$TOOL" --appimage-extract-and-run --no-appstream "$A" \
        "$DIST/WiThernet-$VERSION-x86_64.AppImage" >/dev/null 2>"$BUILD/appimagetool.log" \
        || { cat "$BUILD/appimagetool.log"; exit 1; }
}

checksums() {
    (cd "$DIST" && sha256sum -- *.tar.gz *.deb *.rpm *.pkg.tar.zst *.AppImage 2>/dev/null > SHA256SUMS || true)
}

target="${1:-all}"
case "$target" in
    tarball|deb|rpm|arch|appimage) "$target" ;;
    all) tarball; deb; rpm; arch; appimage ;;
    *) echo "usage: $0 [tarball|deb|rpm|arch|appimage|all]" >&2; exit 2 ;;
esac
checksums
log "done:"; ls -lh "$DIST"
