"""Thinnest possible continuous live-driving loop for windows_screen_keyboard.

Scope of THIS phase: prove *stable live control over time*. It sends repeated
control actions at a fixed tick rate, keeps TMNF focused, captures an
observation between steps, and logs every tick to disk. It then shuts down
cleanly (releasing all keys) after a configurable duration, a global stop key,
or Ctrl+C.

Explicitly NOT in this phase (do not add here):
  - no policy learning / RL / training
  - no attempt memory
  - no unseen-track logic
  - no attempt to drive *well* -- the control pattern is hardcoded/simple

This script does not modify the verified input path in env_wrapper.py. It
reuses the backend (window detection, screenshot, focus, heuristics) plus the
backend's Win32 SendInput helpers, and adds only a small key-hold layer so a
key can be *held* across ticks instead of re-tapped every tick.

Safety:
  - keys are only sent while the TMNF window is the verified foreground window;
  - if focus is ever lost, all held keys are released that tick;
  - all held keys are released in a finally block on any exit.

Usage examples:
    python live_drive_loop.py --no-input --duration 4      # loop mechanics only (no driving)
    python live_drive_loop.py --duration 4                 # hold throttle ~4s
    python live_drive_loop.py --pattern throttle_steer --duration 6
    python live_drive_loop.py --tick-rate 30 --duration 5
Press F12 (default stop key) at any time to stop early.
"""

from __future__ import annotations

import argparse
import ctypes
import json
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List

import yaml

from env_wrapper import (
    WindowsScreenKeyboardBackend,
    _is_windows,
    _vk_name,
    _win_send_key,
    _win_user32,
)

# Default global stop key (polled via GetAsyncKeyState so it works even while
# TMNF -- not the console -- holds the foreground). VK_F12 == 0x7B.
DEFAULT_STOP_VK = 0x7B


class KeyHolder:
    """Maintains the set of currently-held keys via press/release diffs.

    Unlike the per-tap path, this holds keys down across ticks. set() presses
    keys newly requested and releases keys no longer requested; release_all()
    lifts everything. Never focuses -- the caller guarantees focus first.
    """

    def __init__(self, user32: Any, use_scancode: bool, method: str) -> None:
        self.user32 = user32
        self.use_scancode = use_scancode
        self.method = method
        self.held: set[int] = set()

    def set(self, desired: List[int]) -> List[Dict[str, Any]]:
        want = {int(v) for v in desired}
        events: List[Dict[str, Any]] = []
        for vk in sorted(self.held - want):  # release no-longer-wanted
            events.append(_win_send_key(self.user32, vk, key_up=True,
                                        use_scancode=self.use_scancode, method=self.method))
        for vk in sorted(want - self.held):  # press newly-wanted
            events.append(_win_send_key(self.user32, vk, key_up=False,
                                        use_scancode=self.use_scancode, method=self.method))
        self.held = want
        return events

    def release_all(self) -> List[Dict[str, Any]]:
        events: List[Dict[str, Any]] = []
        for vk in sorted(self.held):
            events.append(_win_send_key(self.user32, vk, key_up=True,
                                        use_scancode=self.use_scancode, method=self.method))
        self.held.clear()
        return events


def make_action(elapsed: float, pattern: str, steer_period: float, steer_duration: float) -> Dict[str, Any]:
    """Return a simple, hardcoded control action. Not meant to drive well."""
    if pattern == "coast":
        return {"throttle": 0.0, "brake": 0.0, "steer": 0.0}
    action: Dict[str, Any] = {"throttle": 1.0, "brake": 0.0, "steer": 0.0}
    if pattern == "throttle_steer":
        # Alternate a gentle left/right steering pulse each period.
        phase = elapsed % steer_period
        if phase < steer_duration:
            cycle = int(elapsed // steer_period)
            action["steer"] = -0.5 if (cycle % 2 == 0) else 0.5
    return action


def load_backend_config(config_path: str) -> Dict[str, Any]:
    with Path(config_path).open("r", encoding="utf-8") as handle:
        raw = yaml.safe_load(handle) or {}
    return dict(raw.get("env", {}).get("backends", {}).get("windows_screen_keyboard", {}))


def stop_key_down(user32: Any, vk: int) -> bool:
    return bool(user32.GetAsyncKeyState(int(vk)) & 0x8000)


def main() -> None:
    parser = argparse.ArgumentParser(description="Minimal continuous live-driving loop for TMNF")
    parser.add_argument("--config", default="configs/windows_screen_keyboard.yaml")
    parser.add_argument("--duration", type=float, default=4.0, help="Max run seconds")
    parser.add_argument("--tick-rate", type=float, default=20.0, help="Control ticks per second")
    parser.add_argument("--pattern", choices=["throttle", "throttle_steer", "coast"], default="throttle")
    parser.add_argument("--steer-period", type=float, default=1.0, help="Seconds between steer pulses")
    parser.add_argument("--steer-duration", type=float, default=0.25, help="Seconds each steer pulse lasts")
    parser.add_argument("--method", choices=["sendinput", "keybd_event"], default=None)
    parser.add_argument("--vk-only", action="store_true", help="Send virtual key instead of scan code")
    parser.add_argument("--no-input", action="store_true", help="Run loop without sending keys (safe mechanics test)")
    parser.add_argument("--save-frames", action="store_true",
                        help="Also save a debug PNG each tick (slow; off by default to keep the tick rate up)")
    parser.add_argument("--stop-vk", type=lambda s: int(s, 0), default=DEFAULT_STOP_VK,
                        help="Global stop-key virtual-key code (default 0x7B = F12)")
    parser.add_argument("--log-dir", default="logs/live_drive")
    args = parser.parse_args()

    if not _is_windows():
        print("live_drive_loop.py only runs on Windows (the TMNF runtime).")
        raise SystemExit(2)

    backend_config = load_backend_config(args.config)
    keyboard = dict(backend_config.get("keyboard", {}))
    keyboard["enabled"] = True
    if args.method:
        keyboard["method"] = args.method
    if args.vk_only:
        keyboard["use_scancode"] = False
    backend_config["keyboard"] = keyboard
    # Per-tick PNG encoding dominates loop time; keep numeric frame_delta only
    # unless the operator explicitly opts in to saved frames.
    screen = dict(backend_config.get("screen_capture", {}))
    screen["save_debug_frame"] = bool(args.save_frames)
    backend_config["screen_capture"] = screen
    method = str(keyboard.get("method", "sendinput"))
    use_scancode = bool(keyboard.get("use_scancode", True))

    backend = WindowsScreenKeyboardBackend(config=backend_config)
    connection = backend.connect()
    if not connection.get("window_found"):
        print("RESULT: TMNF window NOT found. Cannot run live loop. (Untested)")
        print(json.dumps(connection, indent=2, default=str))
        raise SystemExit(2)

    Path(args.log_dir).mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    log_path = Path(args.log_dir) / f"drive_{stamp}.jsonl"

    user32 = _win_user32()
    user32.GetAsyncKeyState.argtypes = (ctypes.c_int,)
    user32.GetAsyncKeyState.restype = ctypes.c_short
    holder = KeyHolder(user32, use_scancode=use_scancode, method=method)

    period = 1.0 / max(1e-3, args.tick_rate)
    print("=== live_drive_loop ===")
    print(f"window={connection.get('window')}")
    print(f"pattern={args.pattern} tick_rate={args.tick_rate}Hz duration={args.duration}s "
          f"method={method} use_scancode={use_scancode} no_input={args.no_input}")
    print(f"stop_key={_vk_name(args.stop_vk)} (0x{args.stop_vk:02X})  log={log_path}")
    print("-" * 72)

    # Bring TMNF to the foreground once before the loop starts.
    backend.window_info = backend._detect_game_window()
    initial_focus = backend._focus_game_window()
    print(f"initial focus: focused={initial_focus.get('focused')} method={initial_focus.get('method')}")

    tick = 0
    focus_lost_ticks = 0
    tick_times: List[float] = []
    stop_reason = "duration_elapsed"
    start = time.time()
    log_file = log_path.open("w", encoding="utf-8")
    try:
        while True:
            tick_start = time.time()
            elapsed = tick_start - start
            if elapsed >= args.duration:
                stop_reason = "duration_elapsed"
                break
            if stop_key_down(user32, args.stop_vk):
                stop_reason = "stop_key"
                break

            # Verify focus cheaply; only re-focus (disruptive) if it was lost.
            if backend._window_has_focus():
                fg = int(backend.window_info["hwnd"]) if backend.window_info else None
                focus = {"focused": True, "method": "already_foreground", "foreground_hwnd": fg}
            else:
                focus = backend._focus_game_window()
                if not focus.get("focused"):
                    focus_lost_ticks += 1

            action = make_action(elapsed, args.pattern, args.steer_period, args.steer_duration)
            if args.no_input or not focus.get("focused"):
                # Don't send keys into a window we don't own; drop anything held.
                key_events = holder.release_all() if not args.no_input else []
                desired: List[int] = []
            else:
                desired = backend._action_to_virtual_keys(action)
                key_events = holder.set(desired)

            observation = backend.capture_observation()
            screen = observation.get("screen", {}) or {}
            progress = observation.get("progress_signal", {}) or {}
            stuck = observation.get("stuck_signal", {}) or {}

            record = {
                "tick": tick,
                "t": round(elapsed, 4),
                "timestamp": datetime.now().isoformat(timespec="milliseconds"),
                "action": action,
                "held_keys": [_vk_name(v) for v in sorted(holder.held)],
                "desired_keys": [_vk_name(v) for v in desired],
                "focus": {
                    "focused": bool(focus.get("focused")),
                    "method": focus.get("method"),
                    "foreground_hwnd": focus.get("foreground_hwnd"),
                },
                "key_event_count": len(key_events),
                "key_events_ok": all(e.get("ok") for e in key_events) if key_events else None,
                "frame_delta": screen.get("frame_delta"),
                "frame_changed": screen.get("changed"),
                "progress": progress.get("progress"),
                "progress_events": progress.get("progress_events"),
                "stuck": stuck.get("stuck"),
                "seconds_since_progress": stuck.get("seconds_since_progress"),
            }
            log_file.write(json.dumps(record) + "\n")
            log_file.flush()

            if tick % max(1, int(args.tick_rate // 4)) == 0:
                print(f"t={elapsed:5.2f}s tick={tick:4d} focused={record['focus']['focused']} "
                      f"held={record['held_keys']} frame_delta={record['frame_delta']} "
                      f"stuck={record['stuck']}")

            tick += 1
            tick_times.append(tick_start)
            sleep_for = period - (time.time() - tick_start)
            if sleep_for > 0:
                time.sleep(sleep_for)
    except KeyboardInterrupt:
        stop_reason = "keyboard_interrupt"
    finally:
        released = holder.release_all()
        log_file.close()

    # Summary -------------------------------------------------------------
    total = time.time() - start
    intervals = [b - a for a, b in zip(tick_times, tick_times[1:])]
    mean_interval = sum(intervals) / len(intervals) if intervals else 0.0
    actual_hz = (len(intervals) / sum(intervals)) if intervals else 0.0
    print("-" * 72)
    print("=== SUMMARY ===")
    print(f"  stop_reason      : {stop_reason}")
    print(f"  ticks            : {tick}")
    print(f"  duration_actual  : {total:.2f}s (target {args.duration:.2f}s)")
    print(f"  achieved_rate    : {actual_hz:.1f} Hz (target {args.tick_rate:.1f} Hz, "
          f"mean tick {mean_interval*1000:.1f} ms)")
    print(f"  focus_lost_ticks : {focus_lost_ticks}")
    print(f"  keys_released_at_exit: {len(released)}")
    print(f"  log              : {log_path}")
    print("  NOTE: stable-loop proof = ran the full duration, focus held every tick,")
    print("        keys released cleanly. Driving quality is NOT a goal this phase.")
    raise SystemExit(0 if (tick > 0 and focus_lost_ticks == 0) else 1)


if __name__ == "__main__":
    main()
