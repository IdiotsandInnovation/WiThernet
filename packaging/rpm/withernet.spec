Name:           withernet
Version:        %{ver}
Release:        1
Summary:        Send big downloads over Wi-Fi so Ethernet stays free for gaming
License:        CC-BY-SA-4.0
URL:            https://github.com/IdiotsandInnovation/WiThernet
Source0:        withernet-%{version}.tar.gz
BuildArch:      noarch
BuildRequires:  systemd-rpm-macros
Requires:       python3 >= 3.10
Requires:       nftables
Requires:       iproute
Requires:       iw
Requires:       polkit
Recommends:     python3-gobject
Recommends:     gtk4
Recommends:     libadwaita

%global __brp_mangle_shebangs_exclude_from ^/usr/bin/.*$

%description
WiThernet routes download-heavy apps (Steam, torrent clients, package
managers) through the Wi-Fi adapter while games keep the Ethernet link.
Smart routing detects sustained downloads automatically and recognizes games
and voice chat by their realtime traffic. Includes a GTK settings app.

%prep
%setup -q

%build

%install
packaging/stage.sh %{buildroot} /usr %{_unitdir}

%post
U=/etc/systemd/system/withernet.service
if [ -f "$U" ] && grep -qE '/opt/withernet|/usr/local/bin/withernet' "$U"; then
    systemctl stop withernet.service 2>/dev/null || true
    rm -f "$U" /usr/local/bin/withernet /usr/local/bin/withernet-gui \
          /usr/share/applications/withernet.desktop \
          /usr/local/share/applications/io.github.withernet.WiThernet.desktop
    rm -rf /opt/withernet /usr/local/lib/withernet
    echo "withernet: removed previous source install"
fi
if [ $1 -eq 1 ]; then
    systemctl daemon-reload >/dev/null 2>&1 || :
    systemctl enable --now withernet.service >/dev/null 2>&1 || :
else
    systemctl try-restart withernet.service >/dev/null 2>&1 || :
fi

%preun
%systemd_preun withernet.service

%postun
%systemd_postun withernet.service

%files
%license LICENSE
%{_bindir}/withernet
%{_bindir}/withernet-gui
/usr/lib/withernet/
%{_unitdir}/withernet.service
%{_datadir}/polkit-1/actions/io.github.withernet.policy
%{_datadir}/applications/io.github.withernet.WiThernet.desktop
%{_datadir}/metainfo/io.github.withernet.WiThernet.metainfo.xml
%{_datadir}/icons/hicolor/scalable/apps/io.github.withernet.WiThernet.svg
%{_datadir}/icons/hicolor/symbolic/apps/io.github.withernet.WiThernet-symbolic.svg
%{_datadir}/doc/withernet/
