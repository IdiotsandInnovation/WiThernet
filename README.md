# WiThernet

**Send big downloads over Wi-Fi so your Ethernet stays free for gaming.**

When Steam pulls a 100 GB update or a torrent saturates your connection, your game's
ping suffers. If your PC has both Ethernet and Wi-Fi, WiThernet routes the traffic of
chosen apps (Steam, qBittorrent, Transmission, …) through Wi-Fi, so everything else,
including your games, keeps the Ethernet link to itself.

Games launched *from* Steam/Heroic/Lutris still use Ethernet. WiThernet recognizes
game launchers (`reaper`, `pressure-vessel`, Proton/Wine, gamescope, …) and moves them
and everything they start back to the normal route as they launch.

## Install

Requirements: Linux with cgroup v2 (any current distro), `nftables`, `iproute2`, Python 3.10+,
and, for the GUI, PyGObject with GTK 4 and libadwaita ≥ 1.5:

```sh
sudo apt install nftables python3-gi gir1.2-adw-1      # Debian / Ubuntu
sudo dnf install nftables python3-gobject libadwaita   # Fedora
sudo pacman -S nftables python-gobject libadwaita      # Arch
```

Then:

```sh
sudo ./install.sh
```

This installs to `/opt/withernet` and starts `withernet.service`. It also gives your
user permission to change settings without a password prompt.
Open **WiThernet** from your app menu.

To remove it, run `sudo ./uninstall.sh` (add `--purge` to also delete `/etc/withernet`).

## The GUI

* **Status**: whether downloads are on Wi-Fi, live download/upload speed through Wi-Fi,
  and which processes are routed right now.
* **On/off switch**: applies immediately.
* **Network interfaces**: auto-detected; override them if you have several adapters.
* **Apps that download over Wi-Fi**: pick from running programs or type a name.
* **Always keep on Ethernet**: game launchers whose process trees are never routed.
* **Destinations**: IPs, CIDRs or hostnames that always go via Wi-Fi, for any app.
* **Behavior**: Ethernet fallback when Wi-Fi drops, LAN bypass, same-subnet fix.

## Command line

```sh
withernet status                   # what's routed and how fast
withernet run -- wget https://…    # run one command over Wi-Fi
withernet add-app lutris           # route another app by name
withernet add-launcher mygame      # keep something on Ethernet
withernet add-destination 203.0.113.0/24
withernet disable / enable
sudo withernet cleanup             # remove every rule (e.g. after a crash)
```

## How it works

1. A root daemon places matching processes in a dedicated cgroup (`/sys/fs/cgroup/withernet`).
   It finds them instantly through kernel exec events, with a `/proc` scan every 2 s as a
   fallback. Child processes inherit the cgroup automatically.
2. An nftables rule (`socket cgroupv2`) marks packets from that cgroup. The mark makes the
   kernel re-route them through a private routing table whose default route is your Wi-Fi
   gateway. They're masqueraded to the Wi-Fi address.
3. Exec events let the daemon move game launchers out of the cgroup within microseconds.
   That way the game's sockets are created on the Ethernet route.
4. If Wi-Fi and Ethernet are on the same router/subnet (very common), Linux by default
   answers ARP for the Wi-Fi IP on the Ethernet port. Downloads would then quietly come
   back over Ethernet. WiThernet sets `arp_ignore=1`/`arp_announce=2` to prevent this
   and relaxes `rp_filter` on Wi-Fi to loose mode. All sysctls are restored when it stops.
5. If Wi-Fi has IPv4 but no IPv6 route, IPv6 for routed apps is refused rather than leaked
   onto Ethernet, so apps fall back to IPv4.

Traffic that already carries a firewall mark (Tailscale, WireGuard) is left alone. So is,
by default, LAN, CGNAT, container and loopback traffic. The default mark `0x5754` and
routing table `5754` don't clash with Tailscale's.

Configuration is in `/etc/withernet/config.json`. The GUI and CLI edit it through the
daemon, which validates every change.

### Limitations

* Matching is by program name. Steam itself downloads games; its browser helper is
  routed too, which is harmless.
* An app that's already running keeps its existing connections on Ethernet. Only new
  connections move, so restart a download to move it fully.
* Hostname destinations are re-resolved every 5 minutes. CDNs that rotate IPs quickly are
  better handled by routing the app.

## Development

```sh
/usr/bin/python3 -m unittest discover -s tests   # unit tests (no root needed)
./bin/withernet-gui                                # GUI runs from the checkout
sudo ./bin/withernet daemon                        # daemon in the foreground
```
