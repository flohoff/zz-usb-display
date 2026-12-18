#!/usr/bin/env python3
"""Tray app for the pangn USBDisplay dongle: menu + start/stop sharing on the dongle button.

  usbdisplay-tray.py [--exit-on-unplug] [--only-if-present]

Sharing runs usbdisplay.py as a subprocess. Config: ~/.config/usbdisplay/config.json
"""
import argparse
import fcntl
import json
import os
import signal
import subprocess
import sys
import threading
import time
from enum import IntEnum

import gi

gi.require_version("Gdk", "3.0")
gi.require_version("Gtk", "3.0")
gi.require_version("AyatanaAppIndicator3", "0.1")
from gi.repository import GLib, Gdk, Gtk
from gi.repository import AyatanaAppIndicator3 as AppIndicator

HERE = os.path.dirname(os.path.realpath(__file__))
sys.path.insert(0, HERE)
import usbdisplay as ud  # noqa: E402

CONFIG = os.path.join(os.environ.get("XDG_CONFIG_HOME", os.path.expanduser("~/.config")), "usbdisplay", "config.json")
CACHE = os.path.join(os.environ.get("XDG_CACHE_HOME", os.path.expanduser("~/.cache")), "usbdisplay")
LOCK = os.path.join(os.environ.get("XDG_RUNTIME_DIR", "/tmp"), "usbdisplay-tray.lock")
DEFAULTS = {"fps": 0, "audio": False, "input": True}  # fps 0 = as requested by the receiver
FPS_CHOICES = (0, 15, 20, 25, 30)
ICON_IDLE = "video-display-symbolic"
ICON_SHARING = "media-record"


class Tick(IntEnum):  # seconds x 1000
    POLL_MS = 20
    SLEEP_MS = 200
    ABSENT_MS = 3000
    STOP_WAIT_MS = 8000
    FAST_FAIL_MS = 4000


def load_config():
    cfg = dict(DEFAULTS)
    try:
        with open(CONFIG) as f:
            cfg.update({k: v for k, v in json.load(f).items() if k in DEFAULTS})
    except (OSError, ValueError):
        pass
    if cfg["fps"] not in FPS_CHOICES:
        cfg["fps"] = 0
    return cfg


def save_config(cfg):
    os.makedirs(os.path.dirname(CONFIG), exist_ok=True)
    with open(CONFIG, "w") as f:
        json.dump(cfg, f, indent=1)


def sender_cmd(cfg):
    cmd = [sys.executable, "-I", os.path.join(HERE, "usbdisplay.py"), "send", "--click-stops", "--wait", "60"]
    if cfg["fps"]:
        cmd += ["--fps", str(cfg["fps"])]
    if cfg["audio"]:
        cmd.append("--audio")
    if not cfg["input"]:
        cmd.append("--no-input")
    return cmd


class Worker(threading.Thread):
    """Owns the dongle: polls it while idle, hands it to the sender while sharing."""

    def __init__(self, app, exit_on_unplug):
        super().__init__(daemon=True)
        self.app, self.exit_on_unplug = app, exit_on_unplug
        self.quit = self.stop_req = self.restart_req = False
        self.want_share = False
        self.proc = None
        self.status = ("absent", "")

    def set(self, kind, text=""):
        if self.status != (kind, text):
            self.status = (kind, text)
            GLib.idle_add(self.app.refresh)

    def spawn(self):
        os.makedirs(CACHE, exist_ok=True)
        log = open(os.path.join(CACHE, "sender.log"), "wb")
        self.t_start = time.monotonic()
        self.proc = subprocess.Popen(sender_cmd(self.app.cfg), stdout=log, stderr=log, stdin=subprocess.DEVNULL)
        self.set("sharing", "Sharing")

    def end_proc(self):
        p = self.proc
        p.terminate()
        try:
            p.wait(Tick.STOP_WAIT_MS / 1000)
        except subprocess.TimeoutExpired:
            p.kill()
            p.wait()

    def run(self):
        d, absent_since = None, None
        while not self.quit:
            if self.proc:
                if self.stop_req or self.restart_req or self.quit:
                    self.end_proc()
                rc = self.proc.poll()
                if rc is None:
                    time.sleep(Tick.SLEEP_MS / 1000)
                    continue
                fast = time.monotonic() - self.t_start < Tick.FAST_FAIL_MS / 1000
                self.proc = None
                self.want_share = self.restart_req
                self.restart_req = self.stop_req = False
                if rc and fast and not self.want_share:
                    self.set("error", "Sharing failed (see ~/.cache/usbdisplay/sender.log)")
                continue
            if self.want_share:
                self.want_share = False
                if d:
                    os.close(d.fd)
                    d = None
                self.spawn()
                continue
            self.stop_req = False
            if d is None:
                path = ud.find_hidraw()
                if not path:
                    absent_since = absent_since or time.monotonic()
                    self.set("absent", "Dongle not connected")
                    if self.exit_on_unplug and time.monotonic() - absent_since > Tick.ABSENT_MS / 1000:
                        GLib.idle_add(self.app.quit)
                        return
                    time.sleep(Tick.SLEEP_MS / 1000)
                    continue
                absent_since = None
                try:
                    d = ud.Dongle(path)
                    d.reset()
                except OSError:
                    d = None
                    time.sleep(Tick.SLEEP_MS / 1000)
                    continue
            try:
                ok = d.poll(0, 0.5)
                if d.timed_out:
                    d.recover()
                elif ok:
                    if d.clicks:
                        d.clicks = 0
                        self.want_share = True
                        continue
                    d.long_presses = 0
                    if self.status[0] != "error" or d.devs >= ud.Dev.CMD_MIN:
                        self.set("idle", "Ready" if d.devs >= ud.Dev.CMD_MIN else "Waiting for receiver")
            except OSError:  # unplugged
                try:
                    os.close(d.fd)
                except OSError:
                    pass
                d = None
                continue
            time.sleep(Tick.POLL_MS / 1000)
        if self.proc:
            self.end_proc()


class App:
    def __init__(self, exit_on_unplug=False):
        self.cfg = load_config()
        self.ind = AppIndicator.Indicator.new("usbdisplay", ICON_IDLE, AppIndicator.IndicatorCategory.HARDWARE)
        self.ind.set_title("USBDisplay")
        self.ind.set_attention_icon_full(ICON_SHARING, "Sharing")
        self.ind.set_status(AppIndicator.IndicatorStatus.ACTIVE)
        self.worker = Worker(self, exit_on_unplug)
        self.build_menu()
        self.worker.start()

    def build_menu(self):
        m = Gtk.Menu()
        self.status_item = Gtk.MenuItem(label="USBDisplay")
        self.status_item.set_sensitive(False)
        self.toggle_item = Gtk.MenuItem(label="Start sharing")
        self.toggle_item.connect("activate", self.on_toggle)
        m.append(self.status_item)
        m.append(self.toggle_item)
        m.append(Gtk.SeparatorMenuItem())
        fps_item = Gtk.MenuItem(label="Frame rate")
        sub, group = Gtk.Menu(), None
        self.fps_items = {}
        for f in FPS_CHOICES:
            it = Gtk.RadioMenuItem.new_with_label_from_widget(group, "Receiver default" if f == 0 else f"{f} fps")
            group = group or it
            it.set_active(f == self.cfg["fps"])
            it.connect("toggled", self.on_fps, f)
            sub.append(it)
            self.fps_items[f] = it
        fps_item.set_submenu(sub)
        m.append(fps_item)
        self.audio_item = Gtk.CheckMenuItem(label="Share audio")
        self.audio_item.set_active(self.cfg["audio"])
        self.audio_item.connect("toggled", self.on_check, "audio")
        self.input_item = Gtk.CheckMenuItem(label="Allow mouse and keyboard input")
        self.input_item.set_active(self.cfg["input"])
        self.input_item.connect("toggled", self.on_check, "input")
        m.append(self.audio_item)
        m.append(self.input_item)
        m.append(Gtk.SeparatorMenuItem())
        q = Gtk.MenuItem(label="Quit")
        q.connect("activate", lambda *_: self.quit())
        m.append(q)
        m.show_all()
        self.menu = m
        self.ind.set_menu(m)

    # menu handlers
    def on_toggle(self, _item):
        if self.worker.proc:
            self.worker.stop_req = True
        else:
            self.worker.want_share = True

    def changed(self):
        save_config(self.cfg)
        if self.worker.proc:  # apply by restarting the session
            self.worker.restart_req = True

    def on_fps(self, item, fps):
        if item.get_active() and self.cfg["fps"] != fps:
            self.cfg["fps"] = fps
            self.changed()

    def on_check(self, item, key):
        if self.cfg[key] != item.get_active():
            self.cfg[key] = item.get_active()
            self.changed()

    def refresh(self):
        kind, text = self.worker.status
        self.status_item.set_label(f"USBDisplay: {text or kind}")
        sharing = kind == "sharing"
        self.toggle_item.set_label("Stop sharing" if sharing else "Start sharing")
        self.toggle_item.set_sensitive(kind != "absent")
        self.ind.set_status(AppIndicator.IndicatorStatus.ATTENTION if sharing else AppIndicator.IndicatorStatus.ACTIVE)
        return False

    def quit(self):
        self.worker.quit = True
        self.worker.join(Tick.STOP_WAIT_MS / 1000 + 3)
        Gtk.main_quit()
        return False


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--exit-on-unplug", action="store_true", help="quit when the dongle is gone")
    ap.add_argument("--only-if-present", action="store_true", help="quit at once if no dongle is connected")
    a = ap.parse_args()
    if Gdk.Display.get_default() is None:
        sys.exit(1)  # no display yet; service restarts
    lock = open(LOCK, "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return  # already running
    if a.only_if_present and not ud.find_hidraw():
        return
    app = App(a.exit_on_unplug)
    for sig in (signal.SIGINT, signal.SIGTERM):
        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, sig, app.quit)
    Gtk.main()


if __name__ == "__main__":
    main()
