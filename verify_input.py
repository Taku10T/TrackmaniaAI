"""Minimal Windows input verification for TrackMania Nations Forever.

Phase scope: input injection / focus handling / diagnostics ONLY. This script
does NOT train, drive, or use any policy. It focuses the real TMNF window and
sends four short discrete key presses (throttle, left, right, brake), printing
a detailed per-key result so a human can confirm the in-game effect.

What this script can prove on its own:
  - that the Win32 SendInput call succeeds (return value == 1, GetLastError 0)
  - whether the TMNF window was the foreground window when keys were sent

What it CANNOT prove on its own (requires a human watching the game):
  - that the car actually moved. A reported "frame_delta" is only a weak visual
    heuristic, never treated as proof of control.

Usage:
    python verify_input.py
    python verify_input.py --config configs/windows_screen_keyboard.yaml --hold 0.15
    python verify_input.py --method keybd_event        # experimental fallback
    python verify_input.py --vk-only                   # send virtual key, not scan code
"""

from __future__ import annotations

import argparse
import json
import time
from pathlib import Path
from typing import Any, Dict, List, Tuple

import yaml

from env_wrapper import WindowsScreenKeyboardBackend, _is_windows


def load_backend_config(config_path: str) -> Dict[str, Any]:
    with Path(config_path).open("r", encoding="utf-8") as handle:
        raw = yaml.safe_load(handle) or {}
    env = raw.get("env", {})
    backends = env.get("backends", {})
    return dict(backends.get("windows_screen_keyboard", {}))


def summarize_event(event: Dict[str, Any]) -> str:
    return (
        f"{'UP  ' if event.get('key_up') else 'DOWN'} "
        f"{event.get('name')} vk={event.get('vk')} scan=0x{int(event.get('scan', 0)):02X} "
        f"method={event.get('method')} return={event.get('sendinput_return')} "
        f"GetLastError={event.get('last_error')} ok={event.get('ok')}"
    )


def press_one(
    backend: WindowsScreenKeyboardBackend, label: str, vk: int, observe: bool
) -> Dict[str, Any]:
    delta_before = None
    if observe:
        backend._capture_screen_stats()  # establish a baseline frame
    result = backend._tap_virtual_keys([vk], purpose=label)
    if observe:
        stats = backend._capture_screen_stats()
        delta_before = stats.get("frame_delta")
    result["visual_frame_delta_heuristic"] = delta_before
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description="Verify one TMNF control input at a time")
    parser.add_argument("--config", default="configs/windows_screen_keyboard.yaml")
    parser.add_argument("--hold", type=float, default=0.15, help="Key hold seconds per press")
    parser.add_argument("--gap", type=float, default=0.4, help="Pause seconds between presses")
    parser.add_argument("--method", choices=["sendinput", "keybd_event"], default=None)
    parser.add_argument("--vk-only", action="store_true", help="Send virtual key instead of scan code")
    parser.add_argument("--observe", action="store_true", help="Report a weak visual frame-delta heuristic")
    parser.add_argument(
        "--manual-focus",
        type=float,
        default=0.0,
        metavar="SECONDS",
        help="Do not force focus; instead wait SECONDS for you to click the TMNF window, "
        "then send keys to whatever is focused. Most reliable on locked-down Windows.",
    )
    args = parser.parse_args()

    if not _is_windows():
        print("verify_input.py only runs on Windows (the TMNF runtime).")
        raise SystemExit(2)

    backend_config = load_backend_config(args.config)
    keyboard = dict(backend_config.get("keyboard", {}))
    keyboard["enabled"] = True
    keyboard["tap_delay_seconds"] = args.hold
    if args.method:
        keyboard["method"] = args.method
    if args.vk_only:
        keyboard["use_scancode"] = False
    if args.manual_focus > 0:
        # Don't fight the foreground lock: let the human focus TMNF instead.
        keyboard["focus_before_input"] = False
    backend_config["keyboard"] = keyboard
    backend_config.setdefault("input", {})["device"] = "keyboard"

    virtual_keys = keyboard.get("virtual_keys", {"throttle": 38, "brake": 40, "left": 37, "right": 39})
    sequence: List[Tuple[str, int]] = [
        ("throttle", int(virtual_keys["throttle"])),
        ("left", int(virtual_keys["left"])),
        ("right", int(virtual_keys["right"])),
        ("brake", int(virtual_keys["brake"])),
    ]

    backend = WindowsScreenKeyboardBackend(config=backend_config)
    connection = backend.connect()
    print("=== verify_input: TMNF Win32 input verification ===")
    print(f"window_found={connection.get('window_found')} window={connection.get('window')}")
    print(f"method={keyboard.get('method', 'sendinput')} use_scancode={keyboard.get('use_scancode', True)} "
          f"hold={args.hold}s")
    print("-" * 72)

    if not connection.get("window_found"):
        print("RESULT: TMNF window NOT found. Cannot verify input. (Untested)")
        print(json.dumps(connection, indent=2, default=str))
        raise SystemExit(2)

    if args.manual_focus > 0:
        print(f">>> MANUAL FOCUS: click the TMNF window now. Sending in {args.manual_focus:.0f}s ...")
        deadline = time.time() + args.manual_focus
        while time.time() < deadline:
            remaining = deadline - time.time()
            print(f"    ...{remaining:4.1f}s  tmnf_foreground={backend._window_has_focus()}", end="\r")
            time.sleep(0.5)
        print()

    results: Dict[str, Dict[str, Any]] = {}
    for label, vk in sequence:
        result = press_one(backend, label, vk, observe=args.observe)
        results[label] = result
        focus = result.get("focus", {})
        print(f"[{label.upper():8}] applied={result.get('applied')} "
              f"window_found={result.get('window_found')} "
              f"focused={focus.get('focused')} foreground_hwnd={focus.get('foreground_hwnd')}")
        for event in result.get("events", []):
            print(f"            {summarize_event(event)}")
        if not result.get("applied"):
            print(f"            FAILURE: {result.get('reason')}")
        if args.observe:
            print(f"            visual_frame_delta_heuristic={result.get('visual_frame_delta_heuristic')} "
                  f"(NOT proof of movement)")
        time.sleep(max(0.0, args.gap))
        print("-" * 72)

    backend.disconnect()

    # Summary: SendInput-level success only. In-game movement must be confirmed
    # by a human watching the screen.
    print("=== SUMMARY (Win32 injection level only) ===")
    all_focused = True
    all_applied = True
    for label, result in results.items():
        applied = bool(result.get("applied"))
        focused = bool(result.get("focus", {}).get("focused"))
        all_applied = all_applied and applied
        all_focused = all_focused and focused
        status = "OK" if applied and focused else "CHECK"
        print(f"  {label:8}: applied={applied} focused={focused} -> {status}")
    print(f"  injection_succeeded={all_applied}  tmnf_had_focus={all_focused}")
    print("  NOTE: 'applied' means SendInput accepted the event; confirm the car")
    print("        actually responded by watching the TMNF window.")
    raise SystemExit(0 if all_applied else 1)


if __name__ == "__main__":
    main()
