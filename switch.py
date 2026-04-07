#!/usr/bin/env python3
"""
switch.py — Switch monitor input between Mac and Windows.

Logitech devices (Bluetooth): switch hosts manually via the Easy-Switch button
or Logi Options+ app.

Install:
    brew install m1ddc                  # macOS only
    brew install blueutil               # macOS — for Bluetooth device watching
    pip install pynput                  # for daemon hotkey
    pip install monitorcontrol          # Windows only

Quick start:
    python switch.py --discover-monitor   # show current monitor input code
    python switch.py --list-devices       # show paired Bluetooth devices
    python switch.py --init-config        # write config template
    # Edit ~/.config/peripherals/config.json with values from above
    python switch.py --switch             # test: switches monitor
    python switch.py --daemon             # run hotkey listener + BT disconnect watcher

Flags:
    --switch               Switch monitor input
    --daemon               Run global hotkey listener (blocks) + BT disconnect watcher
    --discover-monitor     Show current monitor input code
    --list-devices         List paired Bluetooth devices (find your keyboard's address)
    --init-config          Write a config template
    --set-hotkey HOTKEY    Save a new hotkey to config (e.g. "<ctrl>+<alt>+s")

macOS note:
    Terminal needs Accessibility access for the daemon hotkey:
    1. Open System Settings -> Privacy & Security -> Accessibility
    2. Click '+' and add your terminal app (Terminal, iTerm2, VS Code, etc.)
    3. Toggle it ON, then quit and relaunch your terminal
    4. Re-run this script

Windows note:
    Run as Administrator if the hotkey daemon does not register.
    Monitor switching requires: pip install monitorcontrol
"""

import sys
import os
import json
import time
import argparse
import platform
import subprocess
import threading
from datetime import datetime

def _ts():
    return datetime.now().strftime("%H:%M:%S")


# ── Config path ───────────────────────────────────────────────────────────────
_OS = platform.system()   # "Darwin" | "Windows" | "Linux"

_cfg_root = (
    os.environ.get("APPDATA", os.path.expanduser("~"))
    if _OS == "Windows"
    else os.path.expanduser("~/.config")
)
CONFIG_PATH = os.path.join(_cfg_root, "peripherals", "config.json")

EXAMPLE_CONFIG = {
    "hotkey": "<ctrl>+<alt>+s",
    "monitor": {
        # Run --discover-monitor to find these values.
        # Common LG input codes: 17=HDMI1  18=HDMI2  15=DP1  16=DP2  27=USB-C
        "mac_input":     27,
        "windows_input": 17,
    },
    "watch_device": {
        # macOS: run --list-devices to find the address (e.g. "aa-bb-cc-dd-ee-ff")
        # Windows: run --list-devices to find the name (e.g. "MX Keys")
        # Remove or set to null to disable disconnect-triggered switching.
        "address":       "aa-bb-cc-dd-ee-ff",
        "name":          "MX Keys",
        "poll_interval": 2.0
    },
}


# =============================================================================
#  MONITOR
# =============================================================================

INPUT_LABELS = {
    15: "DisplayPort 1",
    16: "DisplayPort 2",
    17: "HDMI 1",
    18: "HDMI 2",
    27: "USB-C / Thunderbolt",
}


def _monitor_target_input(cfg):
    """Input code for the *other* machine (what to switch to when leaving)."""
    m = cfg.get("monitor", {})
    if _OS == "Darwin":
        return int(m.get("windows_input", 17))
    elif _OS == "Windows":
        return int(m.get("mac_input", 27))
    return int(m.get("windows_input", 17))



def switch_monitor(input_code):
    label = INPUT_LABELS.get(input_code, str(input_code))
    if _OS == "Darwin":
        _switch_monitor_macos(input_code, label)
    elif _OS == "Windows":
        _switch_monitor_windows(input_code, label)
    else:
        print(f"  [monitor] unsupported platform: {_OS}")


def _switch_monitor_macos(input_code, label):
    if subprocess.run(["which", "m1ddc"], capture_output=True).returncode != 0:
        print(f"  [{_ts()}] [monitor] x  m1ddc not found — run: brew install m1ddc")
        return
    result = subprocess.run(
        ["m1ddc", "set", "input", str(input_code)],
        capture_output=True, text=True,
    )
    if result.returncode == 0:
        print(f"  [{_ts()}] [monitor] ok  input -> {input_code} ({label})")
    else:
        err = (result.stderr or result.stdout).strip()
        print(f"  [{_ts()}] [monitor] x  m1ddc failed: {err}")


def _switch_monitor_windows(input_code, label):
    try:
        from monitorcontrol import get_monitors
    except ImportError:
        print("  [monitor] x  monitorcontrol not installed — run: pip install monitorcontrol")
        return
    monitors = list(get_monitors())
    if not monitors:
        print("  [monitor] x  no monitors found via DDC")
        return
    for i, mon in enumerate(monitors):
        try:
            with mon:
                mon.set_vcp_feature(0x60, input_code)   # VCP 0x60 = Input Select
            print(f"  [{_ts()}] [monitor {i}] ok  input -> {input_code} ({label})")
        except Exception as e:
            print(f"  [{_ts()}] [monitor {i}] x  {e}")


def discover_monitor():
    if _OS == "Darwin":
        if subprocess.run(["which", "m1ddc"], capture_output=True).returncode != 0:
            print("m1ddc not installed. Run: brew install m1ddc")
            return
        result = subprocess.run(["m1ddc", "get", "input"], capture_output=True, text=True)
        current = None
        for token in result.stdout.split():
            if token.isdigit():
                current = int(token)
                break
        print(f"Current monitor input code: {current if current is not None else 'unknown'}")
        print(f"  ({INPUT_LABELS.get(current, 'unknown label')})\n")
        print("Known input codes:")
        for code, name in sorted(INPUT_LABELS.items()):
            marker = "  <-- current" if code == current else ""
            print(f"  {code:3d}  {name}{marker}")
        print("\nSet mac_input / windows_input in your config to the codes for each machine.")

    elif _OS == "Windows":
        try:
            from monitorcontrol import get_monitors
        except ImportError:
            print("monitorcontrol not installed. Run: pip install monitorcontrol")
            return
        for i, mon in enumerate(list(get_monitors())):
            try:
                with mon:
                    val = mon.get_vcp_feature(0x60)
                print(f"Monitor {i}: current input = {val.value}  ({INPUT_LABELS.get(val.value, 'unknown')})")
            except Exception as e:
                print(f"Monitor {i}: could not read — {e}")
    else:
        print(f"Monitor discovery not supported on {_OS}")


# =============================================================================
#  BLUETOOTH
# =============================================================================

def _blueutil_available():
    return subprocess.run(["which", "blueutil"], capture_output=True).returncode == 0


# ── macOS Bluetooth (blueutil) ────────────────────────────────────────────────

def _bt_normalize(address):
    return address.lower().replace(":", "-")


def _bt_connected_macos(address):
    result = subprocess.run(["blueutil", "--connected"], capture_output=True, text=True)
    return _bt_normalize(address) in result.stdout.lower()


def _list_bt_devices_macos():
    if not _blueutil_available():
        print("blueutil not installed. Run: brew install blueutil")
        return
    result = subprocess.run(["blueutil", "--connected"], capture_output=True, text=True)
    if result.returncode != 0:
        print(f"blueutil error: {result.stderr.strip()}")
        return
    print("Connected Bluetooth devices:")
    print(result.stdout.strip() or "  (none)")
    print("\nSet watch_device.address in your config to the address shown above.")


# ── Windows Bluetooth (PowerShell) ────────────────────────────────────────────

def _bt_connected_windows(name_pattern):
    """Return True if a paired BT device whose name contains name_pattern is connected."""
    ps = (
        f"(Get-PnpDevice -Class Bluetooth | "
        f"Where-Object {{ $_.FriendlyName -like '*{name_pattern}*' -and $_.Status -eq 'OK' }}).Count"
    )
    result = subprocess.run(
        ["powershell", "-NoProfile", "-Command", ps],
        capture_output=True, text=True,
    )
    try:
        return int(result.stdout.strip()) > 0
    except ValueError:
        return False


def _list_bt_devices_windows():
    ps = (
        "Get-PnpDevice -Class Bluetooth | "
        "Where-Object { $_.Status -eq 'OK' } | "
        "Select-Object FriendlyName, InstanceId | "
        "Format-Table -AutoSize"
    )
    result = subprocess.run(
        ["powershell", "-NoProfile", "-Command", ps],
        capture_output=True, text=True,
    )
    if result.returncode != 0:
        print(f"PowerShell error: {result.stderr.strip()}")
        return
    print("Connected Bluetooth devices:")
    print(result.stdout.strip() or "  (none)")
    print("\nSet watch_device.name in your config to (part of) the FriendlyName shown above.")


# ── Shared ────────────────────────────────────────────────────────────────────

def list_bt_devices():
    if _OS == "Darwin":
        _list_bt_devices_macos()
    elif _OS == "Windows":
        _list_bt_devices_windows()
    else:
        print(f"Bluetooth device listing not supported on {_OS}")


def _start_bt_watcher(cfg, on_disconnect):
    """
    Spawn a background thread that polls for the watched BT device.
    Calls on_disconnect() when connected -> disconnected.
    Returns the thread (already started), or None if watching is not configured.
    """
    wd = cfg.get("watch_device")
    if not wd:
        return None

    interval = float(wd.get("poll_interval", 2.0))

    if _OS == "Darwin":
        address = wd.get("address", "").strip()
        if not address or address == "aa-bb-cc-dd-ee-ff":
            print("  [bt-watcher] no address configured — set watch_device.address")
            return None
        if not _blueutil_available():
            print("  [bt-watcher] x  blueutil not found — run: brew install blueutil")
            return None
        label = address
        is_connected = lambda: _bt_connected_macos(address)

    elif _OS == "Windows":
        name = wd.get("name", "").strip()
        if not name:
            print("  [bt-watcher] no name configured — set watch_device.name")
            return None
        label = name
        is_connected = lambda: _bt_connected_windows(name)

    else:
        print(f"  [bt-watcher] not supported on {_OS}")
        return None

    def _watch():
        was_connected = is_connected()
        print(f"  [bt-watcher] watching '{label}' (currently {'connected' if was_connected else 'disconnected'})")
        while True:
            time.sleep(interval)
            try:
                now_connected = is_connected()
            except Exception:
                continue
            if was_connected and not now_connected:
                print(f"  [{_ts()}] [bt-watcher] device disconnected — switching monitor ...")
                on_disconnect()
            was_connected = now_connected

    t = threading.Thread(target=_watch, daemon=True)
    t.start()
    return t


# =============================================================================
#  SWITCH + DAEMON
# =============================================================================

def cmd_switch(cfg):
    input_code = _monitor_target_input(cfg)
    switch_monitor(input_code)


def cmd_daemon(cfg):
    try:
        from pynput import keyboard
    except ImportError:
        sys.exit("pynput not installed. Run: pip install pynput")

    hotkey = cfg.get("hotkey", "<ctrl>+<alt>+s")
    code = _monitor_target_input(cfg)
    print("Daemon running.")
    print(f"  Platform : {_OS}")
    print(f"  Hotkey   : {hotkey}")
    print(f"  Monitor  : will switch to input {code} ({INPUT_LABELS.get(code, '?')})")

    _lock = threading.Lock()

    def _do_switch(input_code):
        if not _lock.acquire(blocking=False):
            return
        def _run():
            try:
                switch_monitor(input_code)
            finally:
                _lock.release()
        threading.Thread(target=_run, daemon=True).start()

    _start_bt_watcher(cfg, on_disconnect=lambda: _do_switch(_monitor_target_input(cfg)))

    print("  Ctrl+C to quit.\n")

    try:
        with keyboard.GlobalHotKeys({hotkey: lambda: _do_switch(_monitor_target_input(cfg))}) as h:
            h.join()
    except KeyboardInterrupt:
        print("\nStopped.")


# =============================================================================
#  CONFIG + ENTRY POINT
# =============================================================================

def _load_config():
    if not os.path.exists(CONFIG_PATH):
        return None
    with open(CONFIG_PATH) as f:
        lines = [l for l in f if not l.lstrip().startswith("//")]
        return json.loads("".join(lines))


def cmd_init_config():
    os.makedirs(os.path.dirname(CONFIG_PATH), exist_ok=True)
    with open(CONFIG_PATH, "w") as f:
        json.dump(EXAMPLE_CONFIG, f, indent=2)
    print(f"Config template written to:\n  {CONFIG_PATH}")
    print("\nNext steps:")
    print("  python switch.py --discover-monitor    # get monitor input codes")
    print("  python switch.py --list-devices        # find your keyboard's BT address")
    print("  # then edit the config and run --switch to test")


def cmd_set_hotkey(hotkey):
    cfg = _load_config()
    if cfg is None:
        sys.exit(
            f"Config not found at:\n  {CONFIG_PATH}\n"
            "Run:  python switch.py --init-config"
        )
    cfg["hotkey"] = hotkey
    with open(CONFIG_PATH, "w") as f:
        json.dump(cfg, f, indent=2)
    print(f"Hotkey updated to: {hotkey}")
    print(f"  Saved to: {CONFIG_PATH}")


def main():
    ap = argparse.ArgumentParser(
        description="Switch monitor input between Mac and Windows",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument("--switch",           action="store_true", help="Switch monitor input")
    ap.add_argument("--daemon",           action="store_true", help="Run global hotkey listener + BT disconnect watcher")
    ap.add_argument("--discover-monitor", action="store_true", help="Show current monitor input info")
    ap.add_argument("--list-devices",     action="store_true", help="List paired Bluetooth devices")
    ap.add_argument("--init-config",      action="store_true", help="Write config template")
    ap.add_argument("--set-hotkey",       metavar="HOTKEY",    help='Save a new hotkey to config (e.g. "<ctrl>+<alt>+s")')

    args = ap.parse_args()

    if args.discover_monitor:
        discover_monitor(); return
    if args.list_devices:
        list_bt_devices(); return
    if args.init_config:
        cmd_init_config(); return
    if args.set_hotkey:
        cmd_set_hotkey(args.set_hotkey); return

    cfg = _load_config()
    if cfg is None:
        sys.exit(
            f"Config not found at:\n  {CONFIG_PATH}\n"
            "Run:  python switch.py --init-config"
        )

    if args.switch:
        cmd_switch(cfg)
    elif args.daemon:
        cmd_daemon(cfg)
    else:
        ap.print_help()


if __name__ == "__main__":
    main()
