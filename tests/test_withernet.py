import struct
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from withernet import config, netutil, procs, rules, smart, units  # noqa: E402


class ConfigTests(unittest.TestCase):
    def test_defaults_validate(self):
        cfg = config.validate({})
        self.assertTrue(cfg["enabled"])
        self.assertIn("steam", cfg["processes"])
        self.assertIn("reaper", cfg["game_launchers"])

    def test_rejects_bad_values(self):
        for bad in ({"enabled": "yes"}, {"wifi_interface": "bad name!"},
                    {"destinations": ["not a host!"]}, {"route_table": 254},
                    {"nope": 1}, {"processes": ["a/b"]},
                    {"wifi_interface": "eth0", "ethernet_interface": "eth0"}):
            with self.assertRaises(config.ConfigError, msg=bad):
                config.validate(bad)

    def test_dedupes_and_strips(self):
        cfg = config.validate({"processes": [" steam", "steam", ""]})
        self.assertEqual(cfg["processes"], ["steam"])

    def test_destinations(self):
        self.assertEqual(str(config.classify_destination("10.1.2.3/8")), "10.0.0.0/8")
        self.assertEqual(config.classify_destination("Example.COM."), "example.com")

    def test_save_load_roundtrip(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            path = f"{d}/c.json"
            config.save({"processes": ["x"]}, path)
            self.assertEqual(config.load(path)["processes"], ["x"])


class RulesetTests(unittest.TestCase):
    def test_ruleset_contents(self):
        cfg = config.validate({})
        v4, v6 = rules.split_networks(["1.2.3.4", "1.2.3.5", "2001:db8::/32"])
        text = rules.build_ruleset(cfg, "wlp9s0", v4, v6)
        self.assertTrue(text.startswith("table inet withernet {}\ndelete table inet withernet\n"))
        self.assertIn('socket cgroupv2 level 1 "withernet" goto to_wifi', text)
        self.assertIn('meta mark 0x5754 oifname "wlp9s0" masquerade', text)
        self.assertIn("1.2.3.4/31", text)  # collapsed
        self.assertIn("192.168.0.0/16", text)
        # Destinations are matched before the LAN bypass so explicit entries win.
        self.assertLess(text.index("@dst4"), text.index("@bypass4"))

    def test_reject_v6_when_wifi_has_no_ipv6(self):
        cfg = config.validate({})
        self.assertNotIn("reject", rules.build_ruleset(cfg, "wlan0"))
        text = rules.build_ruleset(cfg, "wlan0", reject_v6=True)
        chain = text[text.index("chain to_wifi"):]
        # Rejects come before marking, so IPv6 never reaches the Wi-Fi route.
        self.assertLess(chain.index("reject with tcp reset"), chain.index("meta mark set"))
        self.assertIn("reject with icmpv6 type admin-prohibited", chain)

    def test_local_bypass_optional(self):
        cfg = config.validate({"keep_local_traffic_direct": False})
        text = rules.build_ruleset(cfg, "wlan0")
        self.assertNotIn("192.168.0.0/16", text)
        self.assertIn("127.0.0.0/8", text)

    def test_set_update(self):
        script = rules.build_set_update([], [])
        self.assertNotIn("add element", script)
        self.assertIn("flush set inet withernet dst4", script)


class MatchTests(unittest.TestCase):
    def test_matches_truncated_comm(self):
        self.assertTrue(procs.matches({"transmission-da"}, ["transmission-daemon"]))
        self.assertTrue(procs.matches({"steam"}, ["steam"]))
        self.assertFalse(procs.matches({"steamwebhelper"}, ["steam"]))

    def test_self_introspection(self):
        import os
        pid = os.getpid()
        self.assertTrue(procs.names(pid))
        self.assertEqual(procs.ppid(pid), os.getppid())
        self.assertTrue(procs.cgroup_of(pid).startswith("/"))


class ExecParseTests(unittest.TestCase):
    def test_parse_exec_event(self):
        ev = struct.pack("=IIQ", procs.PROC_EVENT_EXEC, 0, 0) + struct.pack("=ii", 4321, 4321)
        cn = procs._CNMSG.pack(1, 1, 0, 0, len(ev), 0)
        hdr = procs._NLMSGHDR.pack(16 + len(cn) + len(ev), 3, 0, 0, 0)
        mon = procs.ExecMonitor.__new__(procs.ExecMonitor)

        class FakeSock:
            def recv(self, _n):
                return hdr + cn + ev
        mon.sock = FakeSock()
        self.assertEqual(mon.read_exec_pids(), [4321])


SS_TCP = (
    "0      0      192.168.2.108:48864     151.101.1.1:443   "
    'users:(("steam",pid=345365,fd=40)) cubic bytes_sent:72103 bytes_acked:72104 '
    "bytes_received:5000000 segs_out:4041\n"
    "0      0      [::ffff:192.168.2.140]:5000  [2606:4700::1]:443   "
    'users:(("qbittorrent",pid=77,fd=3)) bytes_acked:10 bytes_received:20\n'
    "0      0      127.0.0.1:57343   127.0.0.1:40660   cubic bytes_received:969\n"
)
SS_UDP = (
    "0 0 192.168.2.108%enp10s0:40000 155.133.1.1:27015 "
    'users:(("cs2",pid=999,fd=9))\n'
    "0 0 192.168.2.108:41000 8.8.8.8:53 users:((\"resolved\",pid=5,fd=1))\n"
)


class SmartTests(unittest.TestCase):
    def test_parse_tcp(self):
        flows = smart.parse_ss(SS_TCP, "tcp")
        self.assertEqual(len(flows), 3)
        f = flows[0]
        self.assertEqual((f.name, f.pid, f.peer, f.pport, f.rx, f.tx),
                         ("steam", 345365, "151.101.1.1", 443, 5000000, 72104))
        self.assertEqual(flows[1].local, "192.168.2.140")  # v4-mapped unwrapped
        self.assertEqual(flows[1].peer, "2606:4700::1")
        self.assertIsNone(flows[2].pid)

    def test_parse_udp_strips_ifname(self):
        flows = smart.parse_ss(SS_UDP, "udp")
        self.assertEqual(flows[0].local, "192.168.2.108")
        self.assertEqual(smart.classify(flows[0]), "realtime")
        self.assertEqual(smart.classify(flows[1]), "interactive")  # DNS isn't a game

    def test_rates_paths_and_per_process(self):
        mon = smart.FlowMonitor()
        outputs = iter([SS_TCP, "", SS_TCP.replace("bytes_received:5000000",
                                                   "bytes_received:9000000"), SS_UDP])
        mon._ss = lambda args: next(outputs)
        wifi, eth = {"192.168.2.140"}, {"192.168.2.108"}
        mon.sample(wifi, eth)
        mon.prev_time -= 2.0  # pretend two seconds passed
        flows = mon.sample(wifi, eth)
        steam = next(f for f in flows if f.name == "steam")
        self.assertAlmostEqual(steam.rx_rate, 2_000_000, delta=50_000)
        self.assertEqual((steam.path, steam.cls), ("ethernet", "bulk"))
        self.assertEqual(next(f for f in flows if f.name == "qbittorrent").path, "wifi")
        info = smart.per_process(flows)
        self.assertGreater(info[345365].eth_rx_rate, 1_900_000)
        self.assertTrue(info[999].realtime)

    def test_is_public(self):
        self.assertTrue(smart.is_public("1.1.1.1"))
        for addr in ("192.168.1.1", "100.100.1.1", "127.0.0.1", "fe80::1", "nonsense"):
            self.assertFalse(smart.is_public(addr), addr)

    def test_smart_config_validation(self):
        with self.assertRaises(config.ConfigError):
            config.validate({"smart_threshold_kbps": 1})
        self.assertTrue(config.validate({})["smart_enabled"])


class UnitTests(unittest.TestCase):
    def test_rates(self):
        r = 17_125_000  # bytes/s
        self.assertEqual(units.format_rate(r, "Mbps"), "137 Mbps")
        self.assertEqual(units.format_rate(r, "MB/s"), "17.1 MB/s")
        self.assertEqual(units.format_rate(r, "MiB/s"), "16.3 MiB/s")
        self.assertEqual(units.format_rate(1000, "Mbps"), "8.00 kbps")
        self.assertEqual(units.format_rate(200e6, "Mbps"), "1.60 Gbps")
        self.assertEqual(units.format_rate(0, "MB/s"), "0 kB/s")

    def test_sizes(self):
        self.assertEqual(units.format_size(24.6e9, "Mbps"), "24.6 GB")
        self.assertEqual(units.format_size(24.6e9, "MiB/s"), "22.9 GiB")
        self.assertEqual(units.format_size(512, "MB/s"), "512 B")

    def test_preference_roundtrip(self):
        import os
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            old = os.environ.get("XDG_CONFIG_HOME")
            os.environ["XDG_CONFIG_HOME"] = d
            try:
                self.assertEqual(units.load_unit(), "Mbps")
                units.save_unit("MiB/s")
                self.assertEqual(units.load_unit(), "MiB/s")
                with self.assertRaises(ValueError):
                    units.save_unit("furlongs")
            finally:
                if old is None:
                    os.environ.pop("XDG_CONFIG_HOME")
                else:
                    os.environ["XDG_CONFIG_HOME"] = old

    def test_interface_meter(self):
        m = netutil.InterfaceMeter()
        self.assertEqual(m.sample("lo", 0.0)["rx_rate"], 0.0)  # first sample has no rate
        s = m.sample("lo", 1.0)
        self.assertGreaterEqual(s["rx_rate"], 0.0)
        self.assertEqual(m.sample("nonexistent0", 2.0)["rx_bytes"], 0)


class PowerSaveTests(unittest.TestCase):
    def test_turns_off_reasserts_and_restores(self):
        from unittest import mock

        from withernet import daemon as dmod
        state = {"ps": True}
        calls = []

        def fake_get(dev):
            return state["ps"]

        def fake_set(dev, enabled):
            calls.append((dev, enabled))
            state["ps"] = enabled
            return True
        with mock.patch.object(dmod.netutil, "wifi_power_save", fake_get), \
                mock.patch.object(dmod.netutil, "set_wifi_power_save", fake_set):
            d = dmod.Daemon.__new__(dmod.Daemon)
            d.cfg = config.validate({})
            d.power_save_restore, d.power_save_state, d.last_power_check = None, None, 0.0
            d._manage_power_save("wlan0")
            self.assertEqual(calls, [("wlan0", False)])
            state["ps"] = True           # NetworkManager turned it back on
            d.last_power_check = 0.0     # next periodic check
            d._manage_power_save("wlan0")
            self.assertEqual(calls[-1], ("wlan0", False))
            d._restore_power_save()      # daemon stops
            self.assertEqual(calls[-1], ("wlan0", True))
            calls.clear()
            d.cfg = config.validate({"wifi_full_speed": False})
            d._manage_power_save("wlan0")
            self.assertEqual(calls, [])  # left alone when the user turned the option off


if __name__ == "__main__":
    unittest.main()
