#!/usr/bin/env python3
"""
switch.py — Switch monitor input + Logitech keyboard & mouse between Mac and Windows.

Install:
    pip install hid pynput              # required on both platforms
    brew install m1ddc                  # macOS only (monitor switching)
    pip install monitorcontrol          # Windows only (monitor switching)

Quick start:
    python switch.py --discover-logitech  # find receiver PIDs and device slots
    python switch.py --discover-monitor   # show current monitor input code
    python switch.py --init-config        # write config template
    # Edit ~/.config/peripherals/config.json with values from above
    python switch.py --switch             # test: switches everything
    python switch.py --daemon             # run global hotkey listener

Flags:
    --switch [HOST]       Switch everything (or pass 0/1 for a specific host)
    --monitor-only        Switch monitor input only
    --logitech-only       Switch Logitech devices only
    --daemon              Run global hotkey listener (blocks)
    --discover-logitech   Scan for Logitech devices with CHANGE_HOST support
    --discover-monitor    Show current monitor input code
    --init-config         Write a config template

macOS note:
    Terminal needs Accessibility access for the daemon hotkey:
    System Settings -> Privacy & Security -> Accessibility

Windows note:
    Run as Administrator if the hotkey daemon does not register.
    Monitor switching requires: pip install monitorcontrol
"""

import sys
import os
import json
import argparse
import platform
import subprocess
import threading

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
    "logitech": {
        # Run --discover-logitech to find pid and device_index values.
        # pid is a decimal integer.  device_index: 1-6 for receiver slots, 255 for BT.
        "targets": [],
        "mac_host":     0,
        "windows_host": 1,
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
    m = cfg.get("monitor", {})
    if _OS == "Darwin":
        return int(m.get("windows_input", 17))
    elif _OS == "Windows":
        return int(m.get("mac_input", 27))
    return int(m.get("windows_input", 17))


def _monitor_input_for_host(cfg, host_idx):
    """Map a logitech host index to its monitor input code."""
    m = cfg.get("monitor", {})
    lg = cfg.get("logitech", {})
    if host_idx == lg.get("mac_host", 0):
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
        print("  [monitor] x  m1ddc not found — run: brew install m1ddc")
        return
    result = subprocess.run(
        ["m1ddc", "set", "input", str(input_code)],
        capture_output=True, text=True,
    )
    if result.returncode == 0:
        print(f"  [monitor] ok  input -> {input_code} ({label})")
    else:
        err = (result.stderr or result.stdout).strip()
        print(f"  [monitor] x  m1ddc failed: {err}")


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
            print(f"  [monitor {i}] ok  input -> {input_code} ({label})")
        except Exception as e:
            print(f"  [monitor {i}] x  {e}")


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
#  LOGITECH (HID++ 2.0)
# =============================================================================

LOGITECH_VID        = 0x046D
HIDPP_USAGE_PAGE    = 0xFF00
HIDPP_USAGE         = 0x0001
HID_SHORT           = 0x10
SW_ID               = 0x09
FEATURE_CHANGE_HOST = 0x0005

RECEIVER_LABELS = {
    0xC52B: "Unifying Receiver",
    0xC534: "Unifying Receiver",
    0xC52F: "Nano Receiver",
    0xC539: "Nano Receiver",
    0xC547: "Bolt Nano",
    0xC548: "Bolt Receiver",
    0xC549: "Bolt Receiver",
}


def _open_hidpp(pid):
    import hid
    path = None
    for info in hid.enumerate(LOGITECH_VID, pid):
        if info["usage_page"] == HIDPP_USAGE_PAGE and info["usage"] == HIDPP_USAGE:
            path = info["path"]
            break
    if path is None:
        infos = list(hid.enumerate(LOGITECH_VID, pid))
        if infos:
            path = infos[0]["path"]
    if path is None:
        raise IOError(f"Logitech device PID 0x{pid:04X} not found")
    dev = hid.device()
    dev.open_path(path)
    return dev


def _hidpp_send(dev, dev_idx, feat_idx, func, params=()):
    """Send a 7-byte HID++ 2.0 short report; return response list or [] on timeout."""
    p = (list(params) + [0, 0, 0])[:3]
    msg = bytes([HID_SHORT, dev_idx & 0xFF, feat_idx & 0xFF,
                 ((func & 0xF) << 4) | (SW_ID & 0xF)] + p)
    dev.write(msg)
    return dev.read(7, 1000)


def _get_feature_index(dev, dev_idx, feature_code):
    hi, lo = (feature_code >> 8) & 0xFF, feature_code & 0xFF
    resp = _hidpp_send(dev, dev_idx, 0x00, 0x00, [hi, lo, 0])
    if resp and len(resp) >= 5 and resp[0] == HID_SHORT and resp[2] != 0x8F:
        idx = resp[4]
        return idx if idx != 0 else None
    return None


def _get_host_info(dev, dev_idx):
    feat = _get_feature_index(dev, dev_idx, FEATURE_CHANGE_HOST)
    if feat is None:
        return None, None
    resp = _hidpp_send(dev, dev_idx, feat, 0x00)
    if resp and len(resp) >= 6 and resp[0] == HID_SHORT and resp[2] != 0x8F:
        return resp[4], resp[5]   # (nbHosts, currentHost)
    return None, None


def _set_host(dev, dev_idx, host_idx):
    feat = _get_feature_index(dev, dev_idx, FEATURE_CHANGE_HOST)
    if feat is None:
        raise RuntimeError(f"CHANGE_HOST not supported on device index {dev_idx}")
    _hidpp_send(dev, dev_idx, feat, 0x01, [host_idx & 0xFF, 0, 0])
    # Empty/timeout response is normal — device switches and disconnects immediately.


def _logitech_target_host(cfg):
    lg = cfg.get("logitech", {})
    if _OS == "Darwin":
        return int(lg.get("windows_host", 1))
    elif _OS == "Windows":
        return int(lg.get("mac_host", 0))
    return 1


def switch_logitech(cfg, host_idx=None):
    try:
        import hid  # noqa: F401
    except ImportError:
        print("  [logitech] x  hid not installed — run: pip install hid")
        return

    lg = cfg.get("logitech", {})
    targets = lg.get("targets", [])
    if not targets:
        print("  [logitech] no targets configured — run --discover-logitech")
        return

    if host_idx is None:
        host_idx = _logitech_target_host(cfg)

    lbl = {lg.get("mac_host", 0): "Mac", lg.get("windows_host", 1): "Windows"}
    print(f"  [logitech] switching to host {host_idx} ({lbl.get(host_idx, 'unknown')})")

    for t in targets:
        name = t.get("name", f"PID 0x{t['pid']:04X} idx {t['device_index']}")
        try:
            dev = _open_hidpp(t["pid"])
            with dev:
                _set_host(dev, t["device_index"], host_idx)
            print(f"  [logitech] ok  {name}")
        except Exception as e:
            print(f"  [logitech] x  {name}: {e}")


def discover_logitech():
    try:
        import hid
    except ImportError:
        print("hid not installed. Run: pip install hid")
        return

    print("Scanning for Logitech devices with CHANGE_HOST support ...\n")
    seen_pids = set()
    found = []

    for info in hid.enumerate(LOGITECH_VID):
        pid = info["product_id"]
        if pid in seen_pids:
            continue
        seen_pids.add(pid)
        label = RECEIVER_LABELS.get(pid, f"Device 0x{pid:04X}")
        print(f"[PID 0x{pid:04X}]  {label}")

        try:
            dev = _open_hidpp(pid)
        except Exception as e:
            print(f"  cannot open: {e}\n")
            continue

        with dev:
            for dev_idx in [0xFF] + list(range(1, 7)):
                try:
                    hc, cur = _get_host_info(dev, dev_idx)
                except Exception:
                    continue
                if hc is not None:
                    tag = "direct/BT" if dev_idx == 0xFF else f"slot {dev_idx}"
                    print(f"  [{tag}]  CHANGE_HOST ok  --  {hc} hosts, "
                          f"currently on host {cur} (0-based)")
                    found.append({"pid": pid, "device_index": dev_idx,
                                  "host_count": hc, "current_host": cur})
        print()

    if not found:
        print("No supported devices found.")
        print("  - Ensure your receiver is plugged in and devices are powered on.")
        print("  - macOS: grant Terminal Accessibility access and re-run.")
        return

    print("-" * 60)
    print("Add these to 'logitech.targets' in your config (fill in 'name'):\n")
    for d in found:
        print(f'  {{"pid": {d["pid"]}, "device_index": {d["device_index"]}, "name": "YOUR DEVICE"}},')
    print(f"\nConfig: {CONFIG_PATH}")


# =============================================================================
#  COMBINED SWITCH + DAEMON
# =============================================================================

def cmd_switch(cfg, do_monitor=True, do_logitech=True, host_idx=None):
    if do_monitor:
        input_code = (
            _monitor_input_for_host(cfg, host_idx)
            if host_idx is not None
            else _monitor_target_input(cfg)
        )
        switch_monitor(input_code)
    if do_logitech:
        switch_logitech(cfg, host_idx)
    print("\nDone.")


def cmd_daemon(cfg, do_monitor=True, do_logitech=True):
    try:
        from pynput import keyboard
    except ImportError:
        sys.exit("pynput not installed. Run: pip install pynput")

    hotkey = cfg.get("hotkey", "<ctrl>+<alt>+s")
    print("Daemon running.")
    print(f"  Platform  : {_OS}")
    print(f"  Hotkey    : {hotkey}")
    if do_monitor:
        code = _monitor_target_input(cfg)
        print(f"  Monitor   : will switch to input {code} ({INPUT_LABELS.get(code, '?')})")
    if do_logitech:
        lg = cfg.get("logitech", {})
        h = _logitech_target_host(cfg)
        lbl = {lg.get("mac_host", 0): "Mac", lg.get("windows_host", 1): "Windows"}
        print(f"  Logitech  : will switch to host {h} ({lbl.get(h, '?')})")
    print("  Ctrl+C to quit.\n")

    _lock = threading.Lock()

    def _on_activate():
        if not _lock.acquire(blocking=False):
            return  # ignore rapid-fire while switch is in progress
        def _run():
            try:
                print("Hotkey triggered -- switching ...")
                cmd_switch(cfg, do_monitor=do_monitor, do_logitech=do_logitech)
            finally:
                _lock.release()
        threading.Thread(target=_run, daemon=True).start()

    try:
        with keyboard.GlobalHotKeys({hotkey: _on_activate}) as h:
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
    print("  python switch.py --discover-logitech   # get Logitech PIDs")
    print("  python switch.py --discover-monitor    # get monitor input codes")
    print("  # then edit the config and run --switch to test")


def main():
    ap = argparse.ArgumentParser(
        description="Switch monitor + Logitech keyboard/mouse between Mac and Windows",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument("--switch",             nargs="?", const="auto", metavar="HOST",
                    help="Switch everything (or pass 0/1 for a specific host index)")
    ap.add_argument("--monitor-only",       action="store_true", help="Switch monitor only")
    ap.add_argument("--logitech-only",      action="store_true", help="Switch Logitech devices only")
    ap.add_argument("--daemon",             action="store_true", help="Run global hotkey listener")
    ap.add_argument("--discover-logitech",  action="store_true", help="Scan for Logitech devices")
    ap.add_argument("--discover-monitor",   action="store_true", help="Show current monitor input info")
    ap.add_argument("--init-config",        action="store_true", help="Write config template")

    args = ap.parse_args()

    if args.discover_logitech:
        discover_logitech(); return
    if args.discover_monitor:
        discover_monitor(); return
    if args.init_config:
        cmd_init_config(); return

    cfg = _load_config()
    if cfg is None:
        sys.exit(
            f"Config not found at:\n  {CONFIG_PATH}\n"
            "Run:  python switch.py --init-config"
        )

    do_monitor  = args.monitor_only  or (not args.logitech_only)
    do_logitech = args.logitech_only or (not args.monitor_only)

    if args.switch is not None:
        host = None if args.switch == "auto" else int(args.switch)
        cmd_switch(cfg, do_monitor=do_monitor, do_logitech=do_logitech, host_idx=host)
    elif args.daemon:
        cmd_daemon(cfg, do_monitor=do_monitor, do_logitech=do_logitech)
    else:
        ap.print_help()


if __name__ == "__main__":
    main()
