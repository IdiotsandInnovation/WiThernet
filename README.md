# WiThernet

**Send big downloads over Wi-Fi so your Ethernet stays free for gaming.**

When Steam pulls a 100 GB update or a torrent fills your connection, your game's ping
suffers. If your PC has both Ethernet and Wi-Fi, WiThernet splits the traffic: downloads
go over Wi-Fi, and games keep Ethernet to themselves.

* **Smart routing.** It watches every live connection. When an app downloads heavily over
  Ethernet for a while, it moves that app to Wi-Fi, even if you never configured it. Games
  and voice chat are recognized by their realtime UDP traffic and never moved.
* **App rules.** Steam, qBittorrent, Transmission and others are routed from the start.
  Games that Steam/Heroic/Lutris launch stay on Ethernet: WiThernet recognizes the game
  launchers (`reaper`, pressure-vessel, Proton/Wine, gamescope, …) and keeps everything
  they start on the normal route.
* **Learned download servers.** Once a server is known to serve bulk downloads, new
  connections to it from any app use Wi-Fi.
* **Full-speed Wi-Fi.** Wi-Fi power saving (on by default in most distros) can halve
  download speed, especially on Intel cards. WiThernet switches it off while active and
  restores it when stopped.
* **Live view.** Download and upload speed of both Wi-Fi and Ethernet, plus every
  connection classified as bulk, realtime or interactive. Speeds can be shown in Mbps,
  MB/s or MiB/s.

## Install

Pick the package for your distro from `packages/` (or build them, see below):

| Distro | Command |
|---|---|
| Debian / Ubuntu / Mint / Pop!_OS | `sudo apt install ./withernet_0.3.0-1_all.deb` |
| Fedora / RHEL / openSUSE | `sudo dnf install ./withernet-0.3.0-1.noarch.rpm` |
| Arch / Manjaro / EndeavourOS | `sudo pacman -U withernet-0.3.0-1-any.pkg.tar.zst`, then `sudo systemctl enable --now withernet` |
| Anything else | `chmod +x WiThernet-0.3.0-x86_64.AppImage && ./WiThernet-0.3.0-x86_64.AppImage`. Click **Install Service** in the window. |
| From source | `sudo ./install.sh` (installs under `/usr/local`) |

The .deb and .rpm start the background service right away. Open **WiThernet** from your
app menu.

Requirements: Linux with cgroup v2 (every current distro), `nftables`, `iproute2`, `iw`,
Python ≥ 3.10, polkit. The settings window needs GTK 4 + libadwaita ≥ 1.5 for Python
(`python3-gi gir1.2-adw-1` / `python3-gobject libadwaita` / `python-gobject libadwaita`).
The packages pull these in. The AppImage uses the system's Python and GTK.

To uninstall, use your package manager, or `sudo ./uninstall.sh [--purge]` for
source/AppImage installs.

> **Upgrading from 0.1** (installed to `/opt/withernet`): run `sudo ./install.sh`, or
> install the .deb/.rpm; both remove the old copy automatically. This also fixes the missing taskbar icon: the app
> now ships its own icon and a desktop file that matches its window ID.

## The settings window

* **Status**: live download/upload speed of Wi-Fi and Ethernet side by side, whether
  downloads are on Wi-Fi, detected games, and the processes routed right now (and why: configured, detected download, child of a routed app).
* **Live connections**: the busiest connections with their path and classification.
* **Smart routing**: speed threshold, how long a download must last, idle time before an
  app returns to Ethernet, and whether to move active downloads, learn servers, or route
  only while gaming.
* **Lists**: apps routed by name, launchers kept on Ethernet, destinations always on
  Wi-Fi, and apps smart routing must never touch.
* **Interfaces & behavior**: adapters, full-speed Wi-Fi, Ethernet fallback when Wi-Fi
  drops, LAN bypass, same-subnet fix.
* **Display**: speed units, Mbps (what ISPs and speed tests use), MB/s (what Steam
  shows) or MiB/s. Saved per user and applied instantly.

## Command line

```sh
withernet status -c                # Wi-Fi/Ethernet speeds, games, auto-routed apps, connections
withernet status -u MB/s           # one-off unit; `withernet unit MiB/s` saves your choice
withernet run -- wget https://…    # run one command over Wi-Fi
withernet add-app lutris           # always route an app by name
withernet add-launcher mygame      # keep something (and its children) on Ethernet
withernet add-destination 203.0.113.0/24
withernet disable / enable
sudo withernet cleanup             # remove every rule (e.g. after a crash)
```

## How it works

1. **Process routing.** A root daemon puts selected processes into a dedicated cgroup
   (`/sys/fs/cgroup/withernet`). It catches new processes the moment they start through
   kernel exec events, and re-scans `/proc` as a backup. Children inherit the cgroup.
   Processes in containers or other network namespaces are never touched.
2. **Policy routing.** An nftables rule (`socket cgroupv2`) marks packets from that
   cgroup, and from configured or learned destinations. Marked packets use a private
   routing table whose default route is the Wi-Fi gateway, and are masqueraded to the
   Wi-Fi address.
3. **Smart engine.** Every 2 s it reads per-socket byte counters from the kernel
   (`ss -ti`) and classifies each connection:
   * *bulk*: TCP receiving ≥ 256 KB/s. If an app's Ethernet download rate stays above
     the threshold (default 2 MB/s for 5 s), the app is routed to Wi-Fi. It returns after
     3 minutes idle.
   * *realtime*: connected UDP to a public host on a non-web port (game servers, voice).
     That app counts as a game: it's never auto-routed, and the servers it talks to are
     never learned.
   * *interactive*: everything else; left alone.

   A TCP connection can't switch interfaces mid-flight. So for routed apps, ongoing bulk
   connections are reset (`ss -K`) and the app reconnects over Wi-Fi. Steam, torrent
   clients and package managers resume where they left off. Browsers are never reset,
   because their downloads would fail; their *next* downloads use Wi-Fi.
4. **Same-subnet fix.** If Wi-Fi and Ethernet share a router (very common), Linux answers
   ARP for the Wi-Fi IP on the Ethernet port, and downloads would quietly come back over
   Ethernet. WiThernet sets `arp_ignore=1`/`arp_announce=2` and loosens `rp_filter` on
   Wi-Fi. All sysctls are restored when it stops.
5. **No leaks.** If Wi-Fi has IPv4 but no IPv6, IPv6 for routed apps is refused rather
   than sent over Ethernet. Apps then fall back to IPv4.

Already-marked traffic (Tailscale, WireGuard) and, by default, LAN/CGNAT/container
traffic are left alone. The firewall mark `0x5754` and routing table `5754` don't clash
with Tailscale's.

The configuration is in `/etc/withernet/config.json`. The GUI and CLI edit it through the
daemon, which validates every change.

### Limitations

* Smart routing measures what the kernel reports per socket, so encrypted QUIC (UDP/443)
  downloads aren't counted as bulk. Most game stores and torrent clients use TCP.
* Games that use unconnected UDP sockets aren't seen as "realtime". They're still
  protected when launched through a known launcher, or you can add them to
  *Always Keep on Ethernet*.
* Learned servers and app routing affect new connections. Only resettable apps move
  their in-flight downloads.

## Building packages

```sh
packaging/build.sh            # everything -> packages/
packaging/build.sh deb        # or: tarball | deb | rpm | arch | appimage
```

The .deb uses `dpkg-deb` (or Docker). The rpm and Arch packages are built in `fedora:43`
and `archlinux` containers. The AppImage downloads a pinned `appimagetool` (1.9.1).
`packages/SHA256SUMS` lists the checksums.

## Tests

```sh
/usr/bin/python3 -m unittest discover -s tests        # unit tests, no root needed
tests/integration/run.sh                               # full network test (Docker, privileged)
tests/integration/run.sh --deb packages/withernet_*.deb    # same test against the built .deb
```

The integration test builds a fake "Ethernet" and "Wi-Fi" uplink to a fake internet
server inside a throwaway container. It checks which interface each kind of traffic
actually uses: configured apps, `withernet run`, games launched by a store, a game
downloading assets, smart detection of an unknown downloader with connection reset and
resume, learned servers, and a clean teardown.

## License

WiThernet is licensed under the [Creative Commons Attribution-ShareAlike 4.0
International License](https://creativecommons.org/licenses/by-sa/4.0/) (CC BY-SA 4.0).
See [LICENSE](LICENSE).
