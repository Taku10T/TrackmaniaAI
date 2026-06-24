"""Reset/retry + live stuck-recovery verification for windows_screen_keyboard.

Conservative, transparent escalation on top of the rule-based driver:

    driving (cruise / cautious / steer)
        -> stuck_detected          (robust no-progress timer)
        -> recovery_entered        (reverse + turn)
        -> recovery_succeeded      (motion resumed after recovery)   OR
        -> recovery_failed + reset_triggered + reset_injected        (after reset_timeout)
        -> back to driving

Robust no-progress detection: a dedicated timer tracks the last time the frame
actually moved (frame_delta >= motion_eps). This is stricter than the backend's
progress-event counter, which resets on any small frame change.

Reuses, unchanged: env_wrapper backend (window/screenshot/focus/heuristics),
live_drive_loop.KeyHolder + F12 stop, and rule_based_driver.RuleBasedDriver for
cruise/cautious/steer/recovery/safety. No learning, no memory.

HONESTY / SAFETY:
  - --force-stuck-after T artificially declares "stuck" at T seconds so the full
    chain (recovery + reset) can be exercised LIVE even when the car keeps
    moving. Forced events are labeled in the logs; do not read a forced run as a
    natural stuck.
  - the reset key is UNCONFIRMED. The reset key press is only actually injected
    when --confirm-reset is passed; otherwise the chain runs but the reset key
    is skipped (logged). Pass the verified TMNF restart key via --reset-vk.
  - this script never asserts that the game actually reset or that a track was
    completed; it only reports what was injected and what the frame heuristics
    showed.

Usage:
    python reset_retry_driver.py --no-input --force-stuck-after 2 --duration 8     # dry chain logic
    python reset_retry_driver.py --force-stuck-after 3 --duration 10               # live recovery; reset skipped (unconfirmed)
    python reset_retry_driver.py --force-stuck-after 3 --confirm-reset --reset-vk 0x0D --duration 10  # live recovery + reset key
Press F12 to stop early.
"""

from __future__ import annotations

import argparse
import ctypes
import json
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from env_wrapper import WindowsScreenKeyboardBackend, _is_windows, _vk_name, _win_send_key, _win_user32
from live_drive_loop import DEFAULT_STOP_VK, KeyHolder, load_backend_config, stop_key_down
from rule_based_driver import RuleBasedDriver


class ResetRetryController:
    """Escalating stuck -> recovery -> reset state machine (time-based)."""

    def __init__(self, args: argparse.Namespace) -> None:
        self.rbd = RuleBasedDriver(args)  # reuse encoder/safety/recovery/vision-steer
        self.no_progress_time = float(args.no_progress_time)
        self.recovery_duration = float(args.recovery_duration)
        self.reset_timeout = float(args.reset_timeout)
        self.motion_eps = float(args.motion_eps)
        self.drive_threshold = 0.05

        self.force_stuck_after = args.force_stuck_after
        self.force_active = args.force_stuck_after is not None

        self.state = "driving"
        self.last_motion_t: Optional[float] = None
        self.stuck_t0: Optional[float] = None
        self.recovery_until = 0.0
        self.reset_attempts = 0

    def _base_drive(self, observation: Dict[str, Any], features: Dict[str, Any],
                    window_info: Optional[Dict[str, Any]]):
        fd = (observation.get("screen") or {}).get("frame_delta")
        action = {"throttle": self.rbd.cruise_throttle, "steer": 0.0, "brake": 0.0, "recover": False}
        mode = "cruise"
        if fd is not None and float(fd) > self.rbd.instability_delta:
            action["throttle"] = self.rbd.cautious_throttle
            mode = "cautious"
        action = self.rbd.safety.adjust(action, features, attempt=1)
        action.setdefault("recover", False)
        if self.rbd.vision_steer and window_info is not None:
            steer = self.rbd._vision_steer(window_info)
            action["steer"] = steer
            if steer and mode == "cruise":
                mode = "cruise+steer"
        return action, mode

    def _recovery_action(self) -> Dict[str, Any]:
        return self.rbd.recovery.recover({"stuck": True}, {"throttle": 0.0, "steer": 0.0, "brake": 0.0})

    def note_reset_done(self, now: float) -> None:
        """Called by the loop after the reset key is handled."""
        self.stuck_t0 = None
        self.last_motion_t = now  # grace period after a reset
        self.state = "driving"
        self.force_active = False  # a forced demonstration ends at the first reset

    def step(self, now: float, start: float, observation: Dict[str, Any],
             window_info: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        features = self.rbd.encoder.encode(observation)
        fd = (observation.get("screen") or {}).get("frame_delta")
        moving = fd is not None and float(fd) >= self.motion_eps
        if self.last_motion_t is None:
            self.last_motion_t = start
        if moving:
            self.last_motion_t = now
        no_progress = now - self.last_motion_t
        forced = self.force_active and (now - start) >= float(self.force_stuck_after or 0.0)

        events: List[str] = []
        reset_now = False

        if self.state == "driving":
            # Recovery success: we were stuck and are now progressing again.
            if self.stuck_t0 is not None and not forced and no_progress < self.no_progress_time:
                events.append("recovery_succeeded")
                self.stuck_t0 = None
            action, mode = self._base_drive(observation, features, window_info)
            intend_drive = float(action.get("throttle", 0.0)) > self.drive_threshold
            is_stuck = forced or (intend_drive and no_progress >= self.no_progress_time)
            if is_stuck:
                if self.stuck_t0 is None:
                    self.stuck_t0 = now
                    events.append("stuck_detected")
                if (now - self.stuck_t0) >= self.reset_timeout:
                    events += ["recovery_failed", "reset_triggered"]
                    reset_now = True
                    action = {"throttle": 0.0, "steer": 0.0, "brake": 0.0, "recover": True}
                    mode = "resetting"
                else:
                    self.state = "recovering"
                    self.recovery_until = now + self.recovery_duration
                    events.append("recovery_entered")
                    action = self._recovery_action()
                    mode = "recovery"
        else:  # recovering
            if (now - (self.stuck_t0 or now)) >= self.reset_timeout:
                events += ["recovery_failed", "reset_triggered"]
                reset_now = True
                action = {"throttle": 0.0, "steer": 0.0, "brake": 0.0, "recover": True}
                mode = "resetting"
                self.state = "driving"
            elif now >= self.recovery_until:
                self.state = "driving"
                events.append("recovery_cycle_done")
                action, mode = self._base_drive(observation, features, window_info)
            else:
                action = self._recovery_action()
                mode = "recovery"

        if reset_now:
            self.reset_attempts += 1

        return {
            "action": action,
            "mode": mode,
            "events": events,
            "reset_now": reset_now,
            "forced": forced,
            "no_progress": round(no_progress, 3),
            "state": self.state,
            "stuck_for": round(now - self.stuck_t0, 3) if self.stuck_t0 is not None else 0.0,
            "reset_attempts": self.reset_attempts,
            "frame_delta": fd,
            "risk_score": round(float(features.get("risk_score", 0.0)), 3),
        }


def tap_keys(user32: Any, keys: List[int], use_scancode: bool, method: str, hold: float) -> List[Dict[str, Any]]:
    events: List[Dict[str, Any]] = []
    for vk in keys:
        events.append(_win_send_key(user32, int(vk), key_up=False, use_scancode=use_scancode, method=method))
        time.sleep(hold)
        events.append(_win_send_key(user32, int(vk), key_up=True, use_scancode=use_scancode, method=method))
    return events


def main() -> None:
    parser = argparse.ArgumentParser(description="Reset/retry + live stuck-recovery verification for TMNF")
    parser.add_argument("--config", default="configs/windows_screen_keyboard.yaml")
    parser.add_argument("--duration", type=float, default=10.0)
    parser.add_argument("--tick-rate", type=float, default=12.0)
    # Escalation thresholds
    parser.add_argument("--no-progress-time", type=float, default=2.0, help="Seconds of no motion -> stuck")
    parser.add_argument("--recovery-duration", type=float, default=1.0, help="Seconds per recovery attempt")
    parser.add_argument("--reset-timeout", type=float, default=4.0, help="Seconds stuck before reset")
    parser.add_argument("--motion-eps", type=float, default=0.6, help="frame_delta below this counts as no motion")
    parser.add_argument("--force-stuck-after", type=float, default=None,
                        help="TEST: force a stuck at this many seconds to exercise the chain live")
    # Reset action path
    parser.add_argument("--reset-vk", action="append", type=lambda s: int(s, 0), default=None,
                        help="Reset virtual-key code(s) to tap (default 0x0D = Enter; UNCONFIRMED)")
    parser.add_argument("--reset-hold", type=float, default=0.08)
    parser.add_argument("--confirm-reset", action="store_true",
                        help="Actually inject the reset key (otherwise the reset key is skipped/logged)")
    # Driving (passed to RuleBasedDriver)
    parser.add_argument("--cruise-throttle", type=float, default=0.8)
    parser.add_argument("--cautious-throttle", type=float, default=0.4)
    parser.add_argument("--instability-delta", type=float, default=12.0)
    parser.add_argument("--recovery-seconds", type=float, default=0.8)  # unused here; RuleBasedDriver ctor needs it
    parser.add_argument("--no-vision-steer", action="store_true")
    parser.add_argument("--steer-sign", type=float, default=1.0)
    parser.add_argument("--steer-gain", type=float, default=1.2)
    parser.add_argument("--steer-max", type=float, default=0.4)
    parser.add_argument("--steer-deadzone", type=float, default=0.03)
    # IO / control
    parser.add_argument("--method", choices=["sendinput", "keybd_event"], default=None)
    parser.add_argument("--vk-only", action="store_true")
    parser.add_argument("--no-input", action="store_true")
    parser.add_argument("--stop-vk", type=lambda s: int(s, 0), default=DEFAULT_STOP_VK)
    parser.add_argument("--log-dir", default="logs/reset_retry")
    args = parser.parse_args()

    reset_keys = args.reset_vk if args.reset_vk else [0x0D]

    if not _is_windows():
        print("reset_retry_driver.py only runs on Windows (the TMNF runtime).")
        raise SystemExit(2)

    backend_config = load_backend_config(args.config)
    keyboard = dict(backend_config.get("keyboard", {}))
    keyboard["enabled"] = True
    if args.method:
        keyboard["method"] = args.method
    if args.vk_only:
        keyboard["use_scancode"] = False
    backend_config["keyboard"] = keyboard
    screen = dict(backend_config.get("screen_capture", {}))
    screen["save_debug_frame"] = False
    backend_config["screen_capture"] = screen
    method = str(keyboard.get("method", "sendinput"))
    use_scancode = bool(keyboard.get("use_scancode", True))

    backend = WindowsScreenKeyboardBackend(config=backend_config)
    connection = backend.connect()
    if not connection.get("window_found"):
        print("RESULT: TMNF window NOT found. Cannot run. (Untested)")
        print(json.dumps(connection, indent=2, default=str))
        raise SystemExit(2)

    Path(args.log_dir).mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    log_path = Path(args.log_dir) / f"reset_{stamp}.jsonl"

    user32 = _win_user32()
    user32.GetAsyncKeyState.argtypes = (ctypes.c_int,)
    user32.GetAsyncKeyState.restype = ctypes.c_short
    holder = KeyHolder(user32, use_scancode=use_scancode, method=method)
    controller = ResetRetryController(args)

    period = 1.0 / max(1e-3, args.tick_rate)
    print("=== reset_retry_driver (conservative escalation) ===")
    print(f"window={connection.get('window')}")
    print(f"tick_rate={args.tick_rate}Hz duration={args.duration}s no_progress_time={args.no_progress_time}s "
          f"recovery_duration={args.recovery_duration}s reset_timeout={args.reset_timeout}s")
    print(f"reset_keys={[_vk_name(k) for k in reset_keys]} confirm_reset={args.confirm_reset} "
          f"force_stuck_after={args.force_stuck_after} no_input={args.no_input}")
    print(f"stop_key={_vk_name(args.stop_vk)}  log={log_path}")
    print("-" * 72)

    backend.window_info = backend._detect_game_window()
    initial_focus = backend._focus_game_window()
    print(f"initial focus: focused={initial_focus.get('focused')} method={initial_focus.get('method')}")

    tick = 0
    focus_lost_ticks = 0
    event_log: List[Dict[str, Any]] = []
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

            if backend._window_has_focus():
                fg = int(backend.window_info["hwnd"]) if backend.window_info else None
                focus = {"focused": True, "method": "already_foreground", "foreground_hwnd": fg}
            else:
                focus = backend._focus_game_window()
                if not focus.get("focused"):
                    focus_lost_ticks += 1

            observation = backend.capture_observation()
            # Use a relative clock: now=elapsed seconds, start=0.0 (matches forced/no_progress math).
            res = controller.step(elapsed, 0.0, observation, backend.window_info)
            action = res["action"]

            reset_injection: Optional[str] = None
            if res["reset_now"]:
                if args.no_input:
                    reset_injection = "dry_no_input"
                elif not focus.get("focused"):
                    reset_injection = "skipped_no_focus"
                elif not args.confirm_reset:
                    reset_injection = "skipped_unconfirmed"
                else:
                    holder.release_all()
                    rev = tap_keys(user32, reset_keys, use_scancode, method, args.reset_hold)
                    reset_injection = f"injected_ok={all(e.get('ok') for e in rev)}"
                res["events"].append(f"reset_injection:{reset_injection}")
                controller.note_reset_done(elapsed)
                desired: List[int] = []
            elif args.no_input or not focus.get("focused"):
                _ = holder.release_all() if not args.no_input else []
                desired = []
            else:
                desired = backend._action_to_virtual_keys(action)
                holder.set(desired)
            backend.last_action = action

            if res["events"]:
                for ev in res["events"]:
                    event_log.append({"t": round(elapsed, 3), "tick": tick, "event": ev,
                                      "forced": res["forced"]})

            record = {
                "tick": tick,
                "t": round(elapsed, 4),
                "timestamp": datetime.now().isoformat(timespec="milliseconds"),
                "state": res["state"],
                "mode": res["mode"],
                "events": res["events"],
                "forced": res["forced"],
                "action": action,
                "held_keys": [_vk_name(v) for v in sorted(holder.held)],
                "focused": bool(focus.get("focused")),
                "frame_delta": res["frame_delta"],
                "no_progress": res["no_progress"],
                "stuck_for": res["stuck_for"],
                "reset_attempts": res["reset_attempts"],
                "reset_injection": reset_injection,
            }
            log_file.write(json.dumps(record) + "\n")
            log_file.flush()

            if res["events"] or tick % max(1, int(args.tick_rate)) == 0:
                print(f"t={elapsed:5.2f}s tick={tick:4d} state={res['state']:10s} mode={res['mode']:12s} "
                      f"held={record['held_keys']} no_prog={res['no_progress']:.2f} "
                      f"events={res['events']}")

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

    total = time.time() - start
    intervals = [b - a for a, b in zip(tick_times, tick_times[1:])]
    actual_hz = (len(intervals) / sum(intervals)) if intervals else 0.0
    print("-" * 72)
    print("=== EVENT CHAIN ===")
    for entry in event_log:
        tag = " (forced)" if entry["forced"] else ""
        print(f"  t={entry['t']:5.2f}s  {entry['event']}{tag}")
    print("=== SUMMARY ===")
    print(f"  stop_reason       : {stop_reason}")
    print(f"  ticks             : {tick}")
    print(f"  achieved_rate     : {actual_hz:.1f} Hz (target {args.tick_rate:.1f})")
    print(f"  focus_lost_ticks  : {focus_lost_ticks}")
    print(f"  reset_attempts    : {controller.reset_attempts}")
    print(f"  reset_confirmed   : {args.confirm_reset}  reset_keys={[_vk_name(k) for k in reset_keys]}")
    print(f"  keys_released_exit: {len(released)}")
    print(f"  log               : {log_path}")
    print("  NOTE: recovery/reset KEY INJECTION can be proven here; whether the game")
    print("        actually un-stuck or restarted needs a human watching. Forced")
    print("        events are a test trigger, not a natural stuck.")
    raise SystemExit(0 if (tick > 0 and focus_lost_ticks == 0) else 1)


if __name__ == "__main__":
    main()
