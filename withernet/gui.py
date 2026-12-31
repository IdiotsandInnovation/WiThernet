"""GTK 4 / libadwaita settings window for WiThernet."""

from __future__ import annotations

import copy
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk  # noqa: E402

from . import APP_ID, __version__, config, ipc, netutil, procs  # noqa: E402
from .cli import human_bytes  # noqa: E402

POLL_MS = 1500

STATE_INFO = {
    "active": ("network-wireless-signal-excellent-symbolic", "Downloads are using Wi-Fi",
               "Ethernet is kept free for your games", "success"),
    "fallback": ("network-wireless-offline-symbolic", "Wi-Fi is not connected",
                 "Routed apps temporarily fall back to Ethernet", "warning"),
    "blocked": ("network-wireless-offline-symbolic", "Wi-Fi is not connected",
                "Routed apps are paused until Wi-Fi returns", "warning"),
    "disabled": ("network-wired-symbolic", "WiThernet is off",
                 "All traffic uses the normal route", "dim-label"),
    "starting": ("content-loading-symbolic", "Starting…", "", "dim-label"),
    "error": ("dialog-error-symbolic", "Something went wrong", "", "error"),
    "offline": ("system-shutdown-symbolic", "Service not running",
                "Start the WiThernet service to apply settings", "error"),
}

CSS = b"""
.hero-icon { -gtk-icon-size: 48px; }
.hero-title { font-size: 1.35em; font-weight: 800; }
.stat-value { font-size: 1.6em; font-weight: 700; font-feature-settings: "tnum"; }
.stat-label { font-size: 0.85em; }
.stat-card { padding: 12px 16px; }
"""


# ---------------------------------------------------------------- list editor

class ListEditor:
    """A preferences group showing an editable list of strings."""

    def __init__(self, window: "MainWindow", key: str, title: str, description: str,
                 add_label: str, placeholder: str, pick_processes: bool) -> None:
        self.window = window
        self.key = key
        self.pick_processes = pick_processes
        self.group = Adw.PreferencesGroup(title=title, description=description)
        self.rows: list[Gtk.Widget] = []

        if pick_processes:
            add_btn = Gtk.Button(icon_name="list-add-symbolic", valign=Gtk.Align.CENTER,
                                 tooltip_text=add_label, css_classes=["flat"])
            add_btn.connect("clicked", lambda *_: self._open_picker(title))
            self.group.set_header_suffix(add_btn)
        else:
            self.entry = Adw.EntryRow(title=placeholder, show_apply_button=True)
            self.entry.connect("apply", self._on_entry_apply)
            self.group.add(self.entry)

        self.empty_row = Adw.ActionRow(title="Nothing here yet", css_classes=["dim-label"])
        self.group.add(self.empty_row)

    def refresh(self) -> None:
        for row in self.rows:
            self.group.remove(row)
        self.rows.clear()
        items = self.window.cfg[self.key]
        self.empty_row.set_visible(not items)
        for item in items:
            row = Adw.ActionRow(title=GLib.markup_escape_text(item))
            if self.pick_processes:
                row.add_prefix(Gtk.Image(icon_name="application-x-executable-symbolic"))
            btn = Gtk.Button(icon_name="user-trash-symbolic", valign=Gtk.Align.CENTER,
                             tooltip_text="Remove", css_classes=["flat"])
            btn.connect("clicked", self._on_remove, item)
            row.add_suffix(btn)
            self.group.add(row)
            self.rows.append(row)

    def add_item(self, item: str) -> None:
        item = item.strip()
        if not item:
            return
        if self.key == "destinations":
            try:
                config.classify_destination(item)
            except config.ConfigError as exc:
                self.window.toast(str(exc))
                return
        if item in self.window.cfg[self.key]:
            self.window.toast(f"“{item}” is already in the list")
            return
        self.window.cfg[self.key].append(item)
        self.window.changed()
        self.refresh()

    def _on_remove(self, _btn, item: str) -> None:
        if item in self.window.cfg[self.key]:
            self.window.cfg[self.key].remove(item)
            self.window.changed()
            self.refresh()

    def _on_entry_apply(self, entry: Adw.EntryRow) -> None:
        self.add_item(entry.get_text())
        entry.set_text("")

    def _open_picker(self, title: str) -> None:
        ProcessPicker(title, self.add_item, set(self.window.cfg[self.key])).present(self.window)


class ProcessPicker(Adw.Dialog):
    """Pick from running programs, or type a name."""

    def __init__(self, title: str, on_pick, existing: set[str]) -> None:
        super().__init__(title="Add Program", content_width=420, content_height=560)
        self.on_pick = on_pick
        self.existing = existing

        view = Adw.ToolbarView()
        header = Adw.HeaderBar()
        view.add_top_bar(header)

        self.search = Gtk.SearchEntry(placeholder_text="Search or type a program name…",
                                      hexpand=True)
        self.search.connect("search-changed", lambda *_: self.listbox.invalidate_filter())
        self.search.connect("activate", self._on_activate)
        search_bar = Gtk.Box(margin_start=12, margin_end=12, margin_top=6, margin_bottom=6)
        search_bar.append(self.search)
        view.add_top_bar(search_bar)

        self.listbox = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE,
                                   css_classes=["boxed-list"], margin_start=12,
                                   margin_end=12, margin_top=6, margin_bottom=12,
                                   valign=Gtk.Align.START)
        self.listbox.set_filter_func(self._filter)
        self.listbox.connect("row-activated", self._on_row)

        self.custom_row = Adw.ActionRow(activatable=True)
        self.custom_row.add_prefix(Gtk.Image(icon_name="list-add-symbolic"))
        self.custom_row._name = None
        self.listbox.append(self.custom_row)

        counts: dict[str, int] = {}
        for p in procs.process_table():
            counts[p["name"]] = counts.get(p["name"], 0) + 1
        for name in sorted(counts, key=str.lower):
            row = Adw.ActionRow(title=GLib.markup_escape_text(name), activatable=True,
                                subtitle=("already added" if name in existing else
                                          f"{counts[name]} running"
                                          if counts[name] > 1 else "running"))
            row._name = name
            row.set_sensitive(name not in existing)
            self.listbox.append(row)

        scroller = Gtk.ScrolledWindow(vexpand=True, child=self.listbox,
                                      hscrollbar_policy=Gtk.PolicyType.NEVER)
        view.set_content(scroller)
        self.set_child(view)
        self.set_focus(self.search)

    def _filter(self, row) -> bool:
        text = self.search.get_text().strip()
        if row is self.custom_row:
            if not text:
                return False
            row.set_title(f"Add “{GLib.markup_escape_text(text)}”")
            return True
        return text.lower() in row._name.lower()

    def _pick(self, name: str) -> None:
        self.on_pick(name)
        self.close()

    def _on_row(self, _lb, row) -> None:
        self._pick(row._name or self.search.get_text().strip())

    def _on_activate(self, *_):
        text = self.search.get_text().strip()
        if text:
            self._pick(text)


# ---------------------------------------------------------------- main window

class MainWindow(Adw.ApplicationWindow):
    def __init__(self, app: Adw.Application) -> None:
        super().__init__(application=app, title="WiThernet", default_width=640,
                         default_height=820)
        self.saved_cfg: dict = copy.deepcopy(config.DEFAULTS)
        self.cfg: dict = copy.deepcopy(config.DEFAULTS)
        self.daemon_up = False
        self.loading = False
        self.last_status: dict = {}
        self._poll_busy = False

        self.toasts = Adw.ToastOverlay()
        view = Adw.ToolbarView()
        header = Adw.HeaderBar()

        self.save_btn = Gtk.Button(label="Apply", css_classes=["suggested-action"],
                                   sensitive=False)
        self.save_btn.connect("clicked", lambda *_: self.save())
        header.pack_end(self.save_btn)
        self.revert_btn = Gtk.Button(icon_name="edit-undo-symbolic", sensitive=False,
                                     tooltip_text="Discard changes")
        self.revert_btn.connect("clicked", lambda *_: self.revert())
        header.pack_start(self.revert_btn)

        menu = Gio.Menu()
        menu.append("Start / Restart Service", "app.restart-service")
        menu.append("About WiThernet", "app.about")
        header.pack_end(Gtk.MenuButton(icon_name="open-menu-symbolic", menu_model=menu,
                                       tooltip_text="Menu"))
        view.add_top_bar(header)

        self.banner = Adw.Banner(title="The WiThernet service is not running",
                                 button_label="Start Service", revealed=False)
        self.banner.connect("button-clicked", lambda *_: self.restart_service())
        view.add_top_bar(self.banner)

        page = Adw.PreferencesPage()
        controls = self._build_status_group()
        page.add(self.hero_group)
        page.add(controls)
        page.add(self._build_routed_group())
        page.add(self._build_interfaces_group())

        self.apps = ListEditor(
            self, "processes", "Apps That Download Over Wi-Fi",
            "Matched by program name. Everything these apps start is routed too.",
            "Add program", "", True)
        self.launchers = ListEditor(
            self, "game_launchers", "Always Keep on Ethernet",
            "Game launchers and anything they start stay on Ethernet, even when "
            "launched from an app above (e.g. Steam → reaper → your game).",
            "Add program", "", True)
        self.dests = ListEditor(
            self, "destinations", "Destinations Always Over Wi-Fi",
            "IP addresses, networks (CIDR) or hostnames, for any app.",
            "", "Add IP, CIDR or hostname", False)
        for editor in (self.apps, self.launchers, self.dests):
            page.add(editor.group)
        page.add(self._build_behavior_group())

        view.set_content(page)
        self.toasts.set_child(view)
        self.set_content(self.toasts)

        self.load_config()
        self.poll()
        GLib.timeout_add(POLL_MS, self.poll)

    # ---------------------------------------------------------- building

    def _build_status_group(self) -> Adw.PreferencesGroup:
        group = Adw.PreferencesGroup()

        hero = Gtk.Box(spacing=16, margin_bottom=12)
        self.hero_icon = Gtk.Image(css_classes=["hero-icon"], valign=Gtk.Align.CENTER)
        hero.append(self.hero_icon)
        text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, valign=Gtk.Align.CENTER)
        self.hero_title = Gtk.Label(xalign=0, css_classes=["hero-title"], wrap=True)
        self.hero_sub = Gtk.Label(xalign=0, css_classes=["dim-label"], wrap=True)
        text.append(self.hero_title)
        text.append(self.hero_sub)
        hero.append(text)
        group.add(hero)

        stats = Gtk.Box(spacing=12, homogeneous=True, margin_bottom=12)
        self.stat_down = self._stat_card(stats, "Download via Wi-Fi")
        self.stat_up = self._stat_card(stats, "Upload via Wi-Fi")
        self.stat_total = self._stat_card(stats, "Total via Wi-Fi")
        group.add(stats)
        self.hero_group = group

        group = Adw.PreferencesGroup()
        self.enable_row = Adw.SwitchRow(
            title="Route Downloads Over Wi-Fi",
            subtitle="Turns WiThernet on or off immediately")
        self.enable_row.connect("notify::active", self._on_enable_toggled)
        group.add(self.enable_row)

        self.link_row = Adw.ActionRow(title="Wi-Fi Link", subtitle="—")
        self.link_row.add_prefix(Gtk.Image(icon_name="network-wireless-symbolic"))
        group.add(self.link_row)
        return group

    def _stat_card(self, parent: Gtk.Box, label: str) -> Gtk.Label:
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, css_classes=["card", "stat-card"])
        value = Gtk.Label(label="—", xalign=0, css_classes=["stat-value"])
        card.append(value)
        card.append(Gtk.Label(label=label, xalign=0, css_classes=["stat-label", "dim-label"]))
        parent.append(card)
        return value

    def _build_routed_group(self) -> Adw.PreferencesGroup:
        group = Adw.PreferencesGroup()
        self.routed_row = Adw.ExpanderRow(title="Processes Using Wi-Fi Now", subtitle="None")
        self.routed_row.add_prefix(Gtk.Image(icon_name="view-list-bullet-symbolic"))
        self.routed_children: list[Gtk.Widget] = []
        group.add(self.routed_row)
        return group

    def _build_interfaces_group(self) -> Adw.PreferencesGroup:
        group = Adw.PreferencesGroup(title="Network Interfaces")
        ifaces = netutil.list_interfaces()
        self.wifi_choices = ["auto"] + [i["name"] for i in ifaces if i["wireless"]]
        self.eth_choices = ["auto"] + [i["name"] for i in ifaces if not i["wireless"]]

        def labels(choices):
            return Gtk.StringList.new(
                ["Automatic" if c == "auto" else c for c in choices])

        self.wifi_row = Adw.ComboRow(title="Wi-Fi (for downloads)",
                                     model=labels(self.wifi_choices))
        self.wifi_row.add_prefix(Gtk.Image(icon_name="network-wireless-symbolic"))
        self.eth_row = Adw.ComboRow(title="Ethernet (for gaming)",
                                    model=labels(self.eth_choices))
        self.eth_row.add_prefix(Gtk.Image(icon_name="network-wired-symbolic"))
        self.wifi_row.connect("notify::selected", self._on_combo, "wifi_interface",
                              self.wifi_choices)
        self.eth_row.connect("notify::selected", self._on_combo, "ethernet_interface",
                             self.eth_choices)
        group.add(self.wifi_row)
        group.add(self.eth_row)
        return group

    def _build_behavior_group(self) -> Adw.PreferencesGroup:
        group = Adw.PreferencesGroup(title="Behavior")
        self.switches = {}
        for key, title, subtitle in (
            ("fallback_to_ethernet", "Fall Back to Ethernet",
             "If Wi-Fi drops, let routed apps use Ethernet instead of pausing them"),
            ("keep_local_traffic_direct", "Keep Local Traffic Direct",
             "LAN, VPN and container addresses always use their normal route"),
            ("fix_arp_flux", "Same-Subnet Fix",
             "Needed when Wi-Fi and Ethernet share a router; stops replies "
             "sneaking back over Ethernet"),
        ):
            row = Adw.SwitchRow(title=title, subtitle=subtitle)
            row.connect("notify::active", self._on_switch, key)
            group.add(row)
            self.switches[key] = row
        return group

    # ---------------------------------------------------------- config

    def load_config(self) -> None:
        cfg = None
        try:
            cfg = ipc.request("get_config", timeout=2)
            self.daemon_up = True
        except (ipc.DaemonUnavailable, ipc.RequestFailed):
            self.daemon_up = False
            try:
                cfg = config.load()
            except config.ConfigError as exc:
                self.toast(f"Config file is invalid: {exc}")
        if cfg is None:
            cfg = copy.deepcopy(config.DEFAULTS)
        self.saved_cfg = copy.deepcopy(cfg)
        self.cfg = copy.deepcopy(cfg)
        self.sync_widgets()

    def sync_widgets(self) -> None:
        self.loading = True
        try:
            for row, key, choices in ((self.wifi_row, "wifi_interface", self.wifi_choices),
                                      (self.eth_row, "ethernet_interface", self.eth_choices)):
                val = self.cfg[key]
                if val not in choices:
                    choices.append(val)
                    row.get_model().append(val)
                row.set_selected(choices.index(val))
            for key, row in self.switches.items():
                row.set_active(self.cfg[key])
            self.enable_row.set_active(self.saved_cfg["enabled"])
            for editor in (self.apps, self.launchers, self.dests):
                editor.refresh()
        finally:
            self.loading = False
        self.changed()

    def dirty(self) -> bool:
        a = dict(self.cfg, enabled=None)
        b = dict(self.saved_cfg, enabled=None)
        return a != b

    def changed(self) -> None:
        d = self.dirty()
        self.save_btn.set_sensitive(d)
        self.revert_btn.set_sensitive(d)

    def revert(self) -> None:
        self.cfg = copy.deepcopy(self.saved_cfg)
        self.sync_widgets()

    def _on_combo(self, row, _pspec, key, choices) -> None:
        if self.loading:
            return
        idx = row.get_selected()
        if 0 <= idx < len(choices):
            self.cfg[key] = choices[idx]
            self.changed()

    def _on_switch(self, row, _pspec, key) -> None:
        if self.loading:
            return
        self.cfg[key] = row.get_active()
        self.changed()

    def _on_enable_toggled(self, row, _pspec) -> None:
        if self.loading:
            return
        value = row.get_active()
        cfg = copy.deepcopy(self.saved_cfg)
        cfg["enabled"] = value

        def done(ok):
            if ok:
                self.saved_cfg["enabled"] = value
                self.cfg["enabled"] = value
                self.toast("WiThernet turned " + ("on" if value else "off"))
            else:
                self.loading = True
                row.set_active(not value)
                self.loading = False
        self._submit(cfg, done, cmd="set_enabled", enabled=value)

    def save(self) -> None:
        cfg = copy.deepcopy(self.cfg)
        cfg["enabled"] = self.saved_cfg["enabled"]
        try:
            cfg = config.validate(cfg)
        except config.ConfigError as exc:
            self.toast(str(exc))
            return

        def done(ok):
            if ok:
                self.saved_cfg = copy.deepcopy(cfg)
                self.changed()
                self.toast("Settings applied")
        self._submit(cfg, done, cmd="set_config", config=cfg)

    def _submit(self, cfg: dict, done, cmd: str, **kwargs) -> None:
        """Send to the daemon; fall back to an authenticated (pkexec) file write."""
        self.save_btn.set_sensitive(False)

        def work():
            try:
                ipc.request(cmd, timeout=15, **kwargs)
                return True, None
            except ipc.RequestFailed as exc:
                if exc.code != "permission":
                    return False, str(exc)
            except ipc.DaemonUnavailable:
                pass
            return self._pkexec_save(cfg)

        def finish(result):
            ok, err = result
            if err:
                self.toast(err)
            done(ok)
            self.changed()
            self.poll()
            return False

        threading.Thread(target=lambda: GLib.idle_add(finish, work()), daemon=True).start()

    @staticmethod
    def _pkexec_save(cfg: dict):
        exe = "/opt/withernet/bin/withernet"  # path registered in the polkit policy
        if not os.path.exists(exe):
            exe = shutil.which("withernet") or exe
        if not os.path.exists(exe):
            return False, "WiThernet is not installed system-wide (run install.sh)"
        fd, path = tempfile.mkstemp(prefix="withernet-", suffix=".json")
        try:
            with os.fdopen(fd, "w") as fh:
                json.dump(cfg, fh)
            os.chmod(path, 0o644)
            proc = subprocess.run(["pkexec", exe, "import-config", path,
                                   "--allow-uid", str(os.getuid())],
                                  capture_output=True, text=True)
        finally:
            os.unlink(path)
        if proc.returncode == 0:
            return True, None
        if proc.returncode in (126, 127):
            return False, "Authentication was cancelled"
        return False, (proc.stderr.strip() or "Saving failed")

    def restart_service(self) -> None:
        def work():
            proc = subprocess.run(["pkexec", "systemctl", "restart", "withernet.service"],
                                  capture_output=True, text=True)
            return proc.returncode, proc.stderr.strip()

        def finish(result):
            code, err = result
            if code == 0:
                self.toast("Service started")
                GLib.timeout_add(800, lambda: (self.load_config(), self.poll(), False)[-1])
            elif code not in (126, 127):
                self.toast(err or "Could not start the service")
            return False

        threading.Thread(target=lambda: GLib.idle_add(finish, work()), daemon=True).start()

    # ---------------------------------------------------------- status

    def poll(self) -> bool:
        if self._poll_busy:
            return True
        self._poll_busy = True

        def work():
            try:
                return ipc.request("status", timeout=2)
            except (ipc.DaemonUnavailable, ipc.RequestFailed):
                return None

        def finish(status):
            self._poll_busy = False
            was_up = self.daemon_up
            self.daemon_up = status is not None
            if self.daemon_up and not was_up and not self.dirty():
                self.load_config()
            self.update_status(status)
            return False

        threading.Thread(target=lambda: GLib.idle_add(finish, work()), daemon=True).start()
        return True

    def update_status(self, st: dict | None) -> None:
        self.banner.set_revealed(st is None)
        state = st["state"] if st else "offline"
        icon, title, sub, style = STATE_INFO.get(state, STATE_INFO["error"])
        if state == "error" and st and st.get("error"):
            sub = st["error"]
        self.hero_icon.set_from_icon_name(icon)
        for cls in ("success", "warning", "error", "dim-label"):
            self.hero_icon.remove_css_class(cls)
        self.hero_icon.add_css_class(style)
        self.hero_title.set_label(title)
        self.hero_sub.set_label(sub)
        self.hero_sub.set_visible(bool(sub))
        self.enable_row.set_sensitive(True)

        if st:
            self.stat_down.set_label(f"{human_bytes(st['rx_rate'])}/s")
            self.stat_up.set_label(f"{human_bytes(st['tx_rate'])}/s")
            self.stat_total.set_label(human_bytes(st["rx_bytes"] + st["tx_bytes"]))
            parts = [st.get("wifi_interface") or "no Wi-Fi adapter"]
            if st.get("wifi_gateway"):
                parts.append(f"via {st['wifi_gateway']}")
            addrs = st.get("wifi_addresses") or []
            if addrs:
                parts.append(f"({addrs[0].split('/')[0]})")
            self.link_row.set_subtitle(" ".join(parts) + (
                "  ·  Ethernet: " + st["ethernet_interface"]
                if st.get("ethernet_interface") else ""))
            if not self.loading and self.enable_row.get_active() != st["enabled"]:
                self.loading = True
                self.enable_row.set_active(st["enabled"])
                self.saved_cfg["enabled"] = st["enabled"]
                self.loading = False
        else:
            for lbl in (self.stat_down, self.stat_up, self.stat_total):
                lbl.set_label("—")
            self.link_row.set_subtitle("—")
        self._update_routed(st.get("routed", []) if st else [])

    def _update_routed(self, routed: list[dict]) -> None:
        key = [(p["pid"], p["name"]) for p in routed]
        if key == getattr(self, "_routed_key", None):
            return
        self._routed_key = key
        for child in self.routed_children:
            self.routed_row.remove(child)
        self.routed_children.clear()

        by_name: dict[str, list[dict]] = {}
        for p in routed:
            by_name.setdefault(p["name"], []).append(p)
        self.routed_row.set_subtitle(
            f"{len(routed)} process{'es' if len(routed) != 1 else ''}" if routed else "None")
        for name in sorted(by_name, key=str.lower):
            items = by_name[name]
            pids = ", ".join(str(p["pid"]) for p in items[:6])
            if len(items) > 6:
                pids += ", …"
            reasons = {p["reason"] for p in items}
            why = ("matched by name" if "match" in reasons else
                   "started with withernet run" if "attach" in reasons else
                   "child of a routed app")
            row = Adw.ActionRow(title=GLib.markup_escape_text(name),
                                subtitle=f"{why} · PID {pids}")
            self.routed_row.add_row(row)
            self.routed_children.append(row)

    def toast(self, text: str) -> None:
        self.toasts.add_toast(Adw.Toast(title=GLib.markup_escape_text(text), timeout=3))


class App(Adw.Application):
    def __init__(self) -> None:
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.DEFAULT_FLAGS)
        self.connect("activate", self._on_activate)
        self.connect("startup", self._on_startup)

    def _on_startup(self, *_):
        provider = Gtk.CssProvider()
        provider.load_from_data(CSS)
        Gtk.StyleContext.add_provider_for_display(
            Gdk.Display.get_default(), provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        for name, cb in (("about", self._about), ("restart-service", self._restart),
                         ("quit", lambda *_: self.quit())):
            action = Gio.SimpleAction.new(name, None)
            action.connect("activate", cb)
            self.add_action(action)
        self.set_accels_for_action("app.quit", ["<Control>q"])

    def _on_activate(self, *_):
        win = self.get_active_window() or MainWindow(self)
        win.present()

    def _restart(self, *_):
        win = self.get_active_window()
        if win:
            win.restart_service()

    def _about(self, *_):
        Adw.AboutDialog(
            application_name="WiThernet", application_icon="network-wireless-symbolic",
            version=__version__,
            comments="Send big downloads over Wi-Fi so Ethernet stays free for gaming.",
            license_type=Gtk.License.MIT_X11,
        ).present(self.get_active_window())


def main() -> int:
    return App().run([sys.argv[0]])
