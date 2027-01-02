#!/bin/sh
# (The fake store is not called "steam" so a WiThernet installed on the host leaves it alone.)
# Runs inside the privileged test container. Topology:
#
#   [this ns] eth-sim 10.1.0.2 ──── r-eth  10.1.0.1 ┐
#             wlan-sim 10.2.0.2 ─── r-wlan 10.2.0.1 ┴─ [router ns] "internet" 1.1.1.1
#
# The server logs each client's source IP, which tells us which uplink was used.
set -u
export WITHERNET_CGROUP=withernet-itest
export WITHERNET_MOVABLE_CGROUPS=/system.slice/
W="${WITHERNET_BIN:-python3 -I /src/bin/withernet}"
LOG=/tmp/server.log
FAIL=0
pass() { echo "PASS  $1"; }
fail() { echo "FAIL  $1"; FAIL=1; }
via() {  # which uplink did the last request with this path come from?
    ip=$(grep " $1\$" $LOG | tail -n1 | cut -d' ' -f1)
    case "$ip" in 10.1.0.2|2a00:1::2) echo ethernet;; 10.2.0.2) echo wifi;; *) echo "none($ip)";; esac
}
check() { # name path expected
    got=$(via "$2"); [ "$got" = "$3" ] && pass "$1 -> $got" || fail "$1: expected $3, got $got"
}

ip netns add router
ip link add eth-sim type veth peer name r-eth netns router
ip link add wlan-sim type veth peer name r-wlan netns router
ip addr add 10.1.0.2/24 dev eth-sim && ip link set eth-sim up
ip addr add 10.2.0.2/24 dev wlan-sim && ip link set wlan-sim up
ip -n router addr add 10.1.0.1/24 dev r-eth && ip -n router link set r-eth up
ip -n router addr add 10.2.0.1/24 dev r-wlan && ip -n router link set r-wlan up
ip -n router addr add 1.1.1.1/32 dev lo && ip -n router link set lo up
# IPv6: Ethernet has a global address; Wi-Fi only gets a router advertisement-style
# link-local gateway and NO global address (the setup that broke IPv6 downloads).
for ns in "" "ip netns exec router"; do $ns sysctl -qw net.ipv6.conf.all.disable_ipv6=0 net.ipv6.conf.default.disable_ipv6=0; done
ip addr add 2a00:1::2/64 dev eth-sim nodad
ip -n router addr add 2a00:1::1/64 dev r-eth nodad
ip -n router addr add fe80::1/64 dev r-wlan nodad
ip -n router addr add 2606:4700:4700::1111/128 dev lo
ip -6 route add default via 2a00:1::1 dev eth-sim metric 100
ip -6 route add default via fe80::1 dev wlan-sim metric 600
ip route del default 2>/dev/null
ip route add default via 10.1.0.1 dev eth-sim metric 100
ip route add default via 10.2.0.1 dev wlan-sim metric 600
ip netns exec router python3 /src/tests/integration/server.py $LOG &
sleep 1

mkdir -p /etc/withernet /tmp/bin
cat > /etc/withernet/config.json <<JSON
{"wifi_interface": "wlan-sim", "ethernet_interface": "eth-sim",
 "processes": ["dlapp", "gamestore"],
 "smart_threshold_kbps": 512, "smart_min_seconds": 3, "smart_cooldown_seconds": 20}
JSON
# Fake apps. Shell scripts get their file name as process name.
printf '#!/bin/sh\nsleep 1\ncurl -s http://1.1.1.1/dlapp >/dev/null\n' > /tmp/bin/dlapp
printf '#!/bin/sh\nsleep 1  # games take a moment to load\ncurl -s http://1.1.1.1/game >/dev/null\n' > /tmp/bin/reaper
printf '#!/bin/sh\nsleep 1\ncurl -s http://1.1.1.1/store-download >/dev/null\n/tmp/bin/reaper\n' > /tmp/bin/gamestore
chmod +x /tmp/bin/*

$W daemon > /tmp/daemon.log 2>&1 &
DAEMON=$!
for _ in $(seq 50); do [ -S /run/withernet/withernet.sock ] && break; sleep 0.1; done
sleep 1

echo "== routing"
curl -s http://1.1.1.1/plain >/dev/null;                check "unconfigured curl" /plain ethernet
$W run curl -s http://1.1.1.1/run >/dev/null;            check "withernet run curl" /run wifi
/tmp/bin/dlapp;                                          check "configured app (dlapp)" /dlapp wifi
/tmp/bin/gamestore
check "game store's own download" /store-download wifi
check "game launched by the store via reaper" /game ethernet
$W status | sed 's/^/      /'

echo "== IPv6 when Wi-Fi has no IPv6 address"
r=$(/src/tests/integration/probe6)
case "$r" in connected*) pass "unrouted app reaches IPv6 over ethernet ($r)";; *) fail "plain IPv6: $r";; esac
r=$($W run /src/tests/integration/probe6)
case "$r" in
  failed\ 0.*) pass "routed app's IPv6 refused instantly, so it falls back to IPv4 over wi-fi ($r)";;
  *) fail "routed app's IPv6 should fail fast, got: $r";;
esac

echo "== smart routing: a game downloading assets stays on ethernet"
/src/tests/integration/gameclient 9 &
GAME=$!
sleep 7
$W status --json > /tmp/status.json
python3 - <<'PY' && pass "gameclient detected as game (realtime UDP), not auto-routed" || fail "game detection"
import json; s = json.load(open("/tmp/status.json"))
print("      games:", s["games"], " auto:", s["auto"])
assert any(g["name"] == "gameclient" for g in s["games"])
assert not any(a["name"] == "gameclient" for a in s["auto"])
PY
wait $GAME
check "game's download" /gameblob ethernet

echo "== smart routing (unknown app doing a sustained download)"
/src/tests/integration/fetcher 14 > /tmp/fetcher.log 2>&1 &
FETCH=$!
sleep 1; first=$(via /blob)
sleep 11
[ "$first" = ethernet ] && pass "fetcher starts on ethernet" || fail "fetcher first request via $first"
$W status --json > /tmp/status.json
python3 - <<'PY' && pass "smart engine auto-routed fetcher + learned 1.1.1.1" || fail "smart status"
import json; s = json.load(open("/tmp/status.json"))
print("      auto:", s["auto"]); print("      learned:", s["learned"]); print("      resets:", s["resets"])
top = s["connections"][0] if s["connections"] else {}
print("      top connection:", {k: top.get(k) for k in ("name", "peer", "path", "cls", "rx_rate")})
assert any(a["name"] == "fetcher" for a in s["auto"]) and "1.1.1.1" in s["learned"]
PY
check "fetcher download after detection" /blob wifi
grep -q retrying /tmp/fetcher.log && pass "in-flight bulk connection was reset and resumed over wi-fi" \
    || fail "no connection reset happened"
wait $FETCH
curl -s http://1.1.1.1/learned >/dev/null;  check "any app to learned bulk server" /learned wifi

echo "== teardown"
kill $DAEMON; wait $DAEMON
nft list table inet withernet >/dev/null 2>&1 && fail "nft table left behind" || pass "nft table removed"
ip rule | grep -q 5754 && fail "ip rule left behind" || pass "ip rule removed"
[ -d /sys/fs/cgroup/withernet-itest ] && fail "cgroup left behind" || pass "cgroup removed"
curl -s http://1.1.1.1/after >/dev/null;    check "after stop, traffic is normal" /after ethernet

if [ $FAIL -ne 0 ]; then echo "--- daemon log"; cat /tmp/daemon.log; fi
exit $FAIL
