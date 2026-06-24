"""Thinnest possible rule-based safe driver for windows_screen_keyboard.

This is a conservative, completion-oriented controller -- NOT a fast driver and
NOT a learned policy. It is intentionally simple and inspectable:

  - drive forward at a modest cruise throttle by default;
  - ease throttle when a frame-delta spike / risk heuristic suggests instability;
  - make only small steering corrections from a crude left/right brightness
    heuristic (opt-out via --no-vision-steer);
  - when the visual stuck heuristic fires, enter a brief, fixed recovery
    (release throttle, brake/reverse, turn) then resume.

It reuses the verified pieces from earlier phases unchanged:
  - env_wrapper.WindowsScreenKeyboardBackend: window detect, screenshot,
    focus, and the motion/stuck/progress heuristics;
  - live_drive_loop.KeyHolder + stop-key handling: the proven Win32 control path;
  - observation_encoder / safety_controller / recovery_controller: existing
    heuristic helpers (no training, no learning).

HONESTY: the steering heuristic is crude and NOT validated to keep the car on
track; its polarity may need flipping per track (--steer-sign). "progress" in
the logs is a visual motion heuristic, not real track progress. This script
never asserts track completion.

Usage:
    python rule_based_driver.py --duration 8
    python rule_based_driver.py --no-vision-steer --duration 8     # straight + recovery only
    python rule_based_driver.py --cruise-throttle 0.6 --duration 10
Press F12 (default stop key) at any time to stop early.
"""

from __future__ import annotations

import argparse
import ctypes
import json
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from env_wrapper import WindowsScreenKeyboardBackend, _is_windows, _vk_name, _win_user32
from live_drive_loop import DEFAULT_STOP_VK, KeyHolder, load_backend_config, stop_key_down
from observation_encoder import ObservationEncoder
from recovery_controller import RecoveryController
from safety_controller import SafetyController


class RuleBasedDriver:
    """A small, inspectable rule-based policy. No learning, no memory."""

    def __init__(self, args: argparse.Namespace) -> None:
        self.encoder = ObservationEncoder()
        self.safety = SafetyController()
        self.recovery = RecoveryController()

        self.cruise_throttle = float(args.cruise_throttle)
        self.cautious_throttle = float(args.cautious_throttle)
        self.instability_delta = float(args.instability_delta)
        self.recovery_seconds = float(args.recovery_seconds)
        self.vision_steer = not args.no_vision_steer
        self.steer_sign = float(args.steer_sign)
        self.steer_gain = float(args.steer_gain)
        self.steer_max = float(args.steer_max)
        self.steer_deadzone = float(args.steer_deadzone)

        # Recovery state (time-based so it is independent of tick rate).
        self._recovery_until = 0.0
        self._active_recovery: Optional[Dict[str, Any]] = None
        self.recovery_count = 0

    def decide(
        self, now: float, observation: Dict[str, Any], window_info: Optional[Dict[str, Any]]
    ) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        features = self.encoder.encode(observation)
        screen = observation.get("screen", {}) or {}
        frame_delta = screen.get("frame_delta")

        # 1) Ongoing recovery takes priority and runs for a fixed window.
        if now < self._recovery_until and self._active_recovery is not None:
            steer = float(self._active_recovery.get("steer", 0.0))
            return self._active_recovery, self._info("recovery", features, frame_delta, steer)

        # 2) Trigger recovery on the visual stuck/crashed heuristic.
        if features.get("stuck") or features.get("crashed"):
            self.recovery_count += 1
            action = self.recovery.recover(features, {"throttle": 0.0, "steer": 0.0, "brake": 0.0})
            self._active_recovery = action
            self._recovery_until = now + self.recovery_seconds
            return action, self._info("recovery_start", features, frame_delta, action.get("steer", 0.0))

        # 3) Normal cruise: forward by default.
        action: Dict[str, Any] = {"throttle": self.cruise_throttle, "steer": 0.0, "brake": 0.0, "recover": False}
        mode = "cruise"

        # 3a) Instability heuristic: a big frame-delta spike -> ease off throttle.
        if frame_delta is not None and float(frame_delta) > self.instability_delta:
            action["throttle"] = self.cautious_throttle
            mode = "cautious"

        # 3b) Existing safety helper: reduce throttle when risk_score is high.
        action = self.safety.adjust(action, features, attempt=1)
        action.setdefault("recover", False)

        # 3c) Small steering correction from a crude vision heuristic (opt-out).
        steer_signal = 0.0
        if self.vision_steer and window_info is not None:
            steer_signal = self._vision_steer(window_info)
            action["steer"] = steer_signal
            if abs(steer_signal) > 0.0 and mode == "cruise":
                mode = "cruise+steer"

        return action, self._info(mode, features, frame_delta, steer_signal)

    def _info(self, mode: str, features: Dict[str, Any], frame_delta: Any, steer_signal: float) -> Dict[str, Any]:
        return {
            "mode": mode,
            "risk_score": round(float(features.get("risk_score", 0.0)), 3),
            "stuck": bool(features.get("stuck")),
            "crashed": bool(features.get("crashed")),
            "frame_delta": frame_delta,
            "steer_signal": round(float(steer_signal), 3),
            "recovery_count": self.recovery_count,
        }

    def _vision_steer(self, window_info: Dict[str, Any]) -> float:
        """Crude, UNVALIDATED left/right brightness heuristic. Small output only.

        Looks at a forward band in the lower-center of the window and nudges
        toward the brighter side. Polarity is track-dependent (see --steer-sign).
        """
        try:
            from PIL import ImageGrab
            import numpy as np
        except ImportError:
            return 0.0
        x, y, w, h = window_info["bbox"]
        if w <= 0 or h <= 0:
            return 0.0
        try:
            image = ImageGrab.grab(bbox=(x, y, x + w, y + h))
            small = np.asarray(image.resize((48, 36)).convert("L"), dtype=np.float32)
        except Exception:
            return 0.0
        rows = small.shape[0]
        band = small[int(rows * 0.55):int(rows * 0.9), :]  # the road ahead, roughly
        third = max(1, band.shape[1] // 3)
        left = float(band[:, :third].mean())
        right = float(band[:, -third:].mean())
        diff = (right - left) / 255.0
        if abs(diff) < self.steer_deadzone:
            return 0.0
        steer = self.steer_sign * diff * self.steer_gain
        return float(max(-self.steer_max, min(self.steer_max, steer)))


def main() -> None:
    parser = argparse.ArgumentParser(description="Minimal rule-based safe driver for TMNF")
    parser.add_argument("--config", default="configs/windows_screen_keyboard.yaml")
    parser.add_argument("--duration", type=float, default=8.0, help="Max run seconds")
    parser.add_argument("--tick-rate", type=float, default=12.0, help="Control ticks per second")
    parser.add_argument("--cruise-throttle", type=float, default=0.8)
    parser.add_argument("--cautious-throttle", type=float, default=0.4)
    parser.add_argument("--instability-delta", type=float, default=12.0,
                        help="frame_delta above this eases throttle (instability proxy)")
    parser.add_argument("--recovery-seconds", type=float, default=0.8)
    parser.add_argument("--no-vision-steer", action="store_true", help="Drive straight; recovery only")
    parser.add_argument("--steer-sign", type=float, default=1.0, help="Flip to -1.0 if steering goes the wrong way")
    parser.add_argument("--steer-gain", type=float, default=1.2)
    parser.add_argument("--steer-max", type=float, default=0.4, help="Cap on steering magnitude (small)")
    parser.add_argument("--steer-deadzone", type=float, default=0.03)
    parser.add_argument("--method", choices=["sendinput", "keybd_event"], default=None)
    parser.add_argument("--vk-only", action="store_true")
    parser.add_argument("--no-input", action="store_true", help="Run policy without sending keys (safe dry test)")
    parser.add_argument("--stop-vk", type=lambda s: int(s, 0), default=DEFAULT_STOP_VK)
    parser.add_argument("--log-dir", default="logs/rule_driver")
    args = parser.parse_args()

    if not _is_windows():
        print("rule_based_driver.py only runs on Windows (the TMNF runtime).")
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
    screen["save_debug_frame"] = False  # keep the tick rate up
    backend_config["screen_capture"] = screen
    method = str(keyboard.get("method", "sendinput"))
    use_scancode = bool(keyboard.get("use_scancode", True))

    backend = WindowsScreenKeyboardBackend(config=backend_config)
    connection = backend.connect()
    if not connection.get("window_found"):
        print("RESULT: TMNF window NOT found. Cannot run driver. (Untested)")
        print(json.dumps(connection, indent=2, default=str))
        raise SystemExit(2)

    Path(args.log_dir).mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    log_path = Path(args.log_dir) / f"drive_{stamp}.jsonl"

    user32 = _win_user32()
    user32.GetAsyncKeyState.argtypes = (ctypes.c_int,)
    user32.GetAsyncKeyState.restype = ctypes.c_short
    holder = KeyHolder(user32, use_scancode=use_scancode, method=method)
    driver = RuleBasedDriver(args)

    period = 1.0 / max(1e-3, args.tick_rate)
    print("=== rule_based_driver (conservative, completion-oriented) ===")
    print(f"window={connection.get('window')}")
    print(f"tick_rate={args.tick_rate}Hz duration={args.duration}s cruise={args.cruise_throttle} "
          f"vision_steer={not args.no_vision_steer} no_input={args.no_input}")
    print(f"stop_key={_vk_name(args.stop_vk)} (0x{args.stop_vk:02X})  log={log_path}")
    print("-" * 72)

    backend.window_info = backend._detect_game_window()
    initial_focus = backend._focus_game_window()
    print(f"initial focus: focused={initial_focus.get('focused')} method={initial_focus.get('method')}")

    tick = 0
    focus_lost_ticks = 0
    mode_counts: Dict[str, int] = {}
    max_progress = 0.0
    finished_heuristic = False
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

            # Observe first (uses keys held from the previous tick), then decide.
            observation = backend.capture_observation()
            action, info = driver.decide(elapsed, observation, backend.window_info)

            if args.no_input or not focus.get("focused"):
                key_events = holder.release_all() if not args.no_input else []
                desired: List[int] = []
            else:
                desired = backend._action_to_virtual_keys(action)
                key_events = holder.set(desired)
            backend.last_action = action  # feeds the stuck heuristic next tick

            progress = float((observation.get("progress_signal", {}) or {}).get("progress", 0.0) or 0.0)
            max_progress = max(max_progress, progress)
            finished_heuristic = finished_heuristic or bool(observation.get("finished"))
            mode_counts[info["mode"]] = mode_counts.get(info["mode"], 0) + 1

            record = {
                "tick": tick,
                "t": round(elapsed, 4),
                "timestamp": datetime.now().isoformat(timespec="milliseconds"),
                "mode": info["mode"],
                "action": action,
                "held_keys": [_vk_name(v) for v in sorted(holder.held)],
                "focused": bool(focus.get("focused")),
                "key_events_ok": all(e.get("ok") for e in key_events) if key_events else None,
                "frame_delta": info["frame_delta"],
                "progress_heuristic": progress,
                "stuck": info["stuck"],
                "risk_score": info["risk_score"],
                "steer_signal": info["steer_signal"],
                "recovery_count": info["recovery_count"],
            }
            log_file.write(json.dumps(record) + "\n")
            log_file.flush()

            if tick % max(1, int(args.tick_rate // 3)) == 0:
                print(f"t={elapsed:5.2f}s tick={tick:4d} mode={info['mode']:13s} "
                      f"held={record['held_keys']} fd={info['frame_delta']} "
                      f"stuck={info['stuck']} steer={info['steer_signal']}")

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
    print("=== SUMMARY ===")
    print(f"  stop_reason       : {stop_reason}")
    print(f"  ticks             : {tick}")
    print(f"  duration_actual   : {total:.2f}s (target {args.duration:.2f}s)")
    print(f"  achieved_rate     : {actual_hz:.1f} Hz (target {args.tick_rate:.1f} Hz)")
    print(f"  focus_lost_ticks  : {focus_lost_ticks}")
    print(f"  recovery_events   : {driver.recovery_count}")
    print(f"  mode_counts       : {mode_counts}")
    print(f"  max_progress_heur : {max_progress:.3f}  (visual motion heuristic, NOT track %)")
    print(f"  finished_heuristic: {finished_heuristic}  (heuristic flag; NOT a verified track completion)")
    print(f"  keys_released_exit: {len(released)}")
    print(f"  log               : {log_path}")
    print("  NOTE: This controller is not claimed to complete tracks. Watch the game")
    print("        to judge whether driving/recovery behavior is actually useful.")
    raise SystemExit(0 if (tick > 0 and focus_lost_ticks == 0) else 1)


if __name__ == "__main__":
    main()
