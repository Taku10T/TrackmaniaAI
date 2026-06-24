"""Completion-oriented conservative rule-based driver for windows_screen_keyboard.

Goal: raise the chance of finishing a lap (even slowly) with a simple,
inspectable, conservative controller. NO RL, NO learned policy. The only
"memory" is lightweight rule-based statistics persisted as JSON across attempts.

Conservative improvements over rule_based_driver / reset_retry_driver, each
motivated by an observed live failure mode:

  - steering de-bias: the live vision-steer signal was ~87% biased to one side
    (mean +0.20). We subtract a running EWMA (seeded from memory) so a constant
    offset cancels out. -> fixes "steering bias in one direction".
  - smaller steering cap + rate limiting + hold-time decay -> "reduce
    unnecessary steering" and "avoid holding large steering inputs too long".
  - throttle scales DOWN with |steer| and with high frame-delta -> "slow down
    into corners / in uncertain, high-motion situations".
  - reset/retry kept, but capped (--max-resets) -> "prevent infinite bad loops".
  - lightweight attempt memory records where stuck/reset happened (by time since
    attempt start) and makes the controller more cautious near those moments on
    later attempts. Time is a weak proxy for track position (valid only if each
    attempt starts from the same place); this is stated, not hidden.

HONESTY: this script never asserts a lap was completed. There is still no true
progress/position signal, only a frame-delta motion proxy, so it cannot measure
lap progress; it reports what it did and classifies why the attempt ended.

Usage:
    python completion_driver.py --attempts 3 --duration 25
    python completion_driver.py --attempts 1 --duration 20 --no-reset-between
    python completion_driver.py --no-input --attempts 1 --duration 10   # dry test
Press F12 to stop early.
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
from reset_retry_driver import tap_keys
from rule_based_driver import RuleBasedDriver


def _merge_ranges(ranges: List[List[float]]) -> List[List[float]]:
    if not ranges:
        return []
    ranges = sorted([list(r) for r in ranges])
    merged = [ranges[0]]
    for a, b in ranges[1:]:
        if a <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    return merged


class AttemptMemory:
    """Lightweight, rule-based, persisted-as-JSON memory. Not learned."""

    def __init__(self, path: str, risky_pad: float = 0.6) -> None:
        self.path = Path(path)
        self.risky_pad = risky_pad
        self.data: Dict[str, Any] = {"attempts": [], "risky_ranges": [], "steer_bias_estimate": 0.0}
        if self.path.exists():
            try:
                self.data = json.loads(self.path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                pass

    @property
    def steer_bias_estimate(self) -> float:
        return float(self.data.get("steer_bias_estimate", 0.0))

    @property
    def risky_ranges(self) -> List[List[float]]:
        return list(self.data.get("risky_ranges", []))

    def is_risky(self, t: float) -> bool:
        return any(a <= t <= b for a, b in self.data.get("risky_ranges", []))

    def add_attempt(self, record: Dict[str, Any]) -> None:
        self.data.setdefault("attempts", []).append(record)
        ranges = list(self.data.get("risky_ranges", []))
        for ev in record.get("stuck_events", []) + record.get("reset_events", []):
            t = float(ev["t"])
            ranges.append([max(0.0, t - self.risky_pad), t + self.risky_pad])
        self.data["risky_ranges"] = _merge_ranges(ranges)
        biases = [float(a["steer_bias"]) for a in self.data["attempts"] if "steer_bias" in a]
        self.data["steer_bias_estimate"] = sum(biases) / len(biases) if biases else 0.0

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(self.data, indent=2), encoding="utf-8")


class CompletionController:
    """Conservative escalation + steering/throttle shaping + memory caution."""

    def __init__(self, args: argparse.Namespace, memory: AttemptMemory) -> None:
        self.rbd = RuleBasedDriver(args)
        self.memory = memory
        # thresholds
        self.no_progress_time = float(args.no_progress_time)
        self.recovery_duration = float(args.recovery_duration)
        self.reset_timeout = float(args.reset_timeout)
        self.motion_eps = float(args.motion_eps)
        self.max_resets = int(args.max_resets)
        # conservative shaping params
        self.min_throttle = float(args.min_throttle)
        self.steer_cap = float(args.steer_cap)
        self.steer_rate = float(args.steer_rate)
        self.steer_deadzone = float(args.steer_deadzone)
        self.steer_hold_max = float(args.steer_hold_max)
        self.debias_frac = float(args.debias_frac)
        self.ewma_alpha = float(args.ewma_alpha)
        self.corner_throttle_penalty = float(args.corner_throttle_penalty)
        self.caution_throttle_mult = float(args.caution_throttle_mult)
        self.caution_steer_mult = float(args.caution_steer_mult)
        self.drive_threshold = 0.05
        self.reset_attempts_total = 0

    def reset_for_new_attempt(self) -> None:
        self.state = "driving"
        self.last_motion_t: Optional[float] = None
        self.stuck_t0: Optional[float] = None
        self.recovery_until = 0.0
        self.resets_this_attempt = 0
        self.prev_steer = 0.0
        self.steer_ewma = self.memory.steer_bias_estimate  # seed debias from memory
        self.steer_hold_dir = 0
        self.steer_hold_t = 0.0
        self.raw_steer_sum = 0.0
        self.raw_steer_n = 0
        self.stuck_events: List[Dict[str, float]] = []
        self.reset_events: List[Dict[str, float]] = []
        self.mode_time: Dict[str, float] = {}
        self.max_progress = 0.0

    def _shape_steer(self, raw: float, dt: float) -> float:
        # online de-bias (EWMA seeded from memory)
        self.steer_ewma = (1 - self.ewma_alpha) * self.steer_ewma + self.ewma_alpha * raw
        steer = raw - self.debias_frac * self.steer_ewma
        if abs(steer) < self.steer_deadzone:
            steer = 0.0
        steer = max(-self.steer_cap, min(self.steer_cap, steer))
        # rate limit (low-pass)
        delta = max(-self.steer_rate, min(self.steer_rate, steer - self.prev_steer))
        steer = self.prev_steer + delta
        # hold-time decay: don't hold a large same-direction steer too long
        cur_dir = (steer > 0) - (steer < 0)
        if cur_dir != 0 and cur_dir == self.steer_hold_dir and abs(steer) > 0.18:
            self.steer_hold_t += dt
            if self.steer_hold_t > self.steer_hold_max:
                steer *= 0.3
        else:
            self.steer_hold_t = 0.0
        self.steer_hold_dir = cur_dir
        self.prev_steer = steer
        return steer

    def _base_drive(self, observation, features, window_info, elapsed, dt) -> Tuple[Dict[str, Any], str, Dict[str, Any]]:
        fd = (observation.get("screen") or {}).get("frame_delta")
        raw_steer = self.rbd._vision_steer(window_info) if (self.rbd.vision_steer and window_info) else 0.0
        self.raw_steer_sum += raw_steer
        self.raw_steer_n += 1
        steer = self._shape_steer(raw_steer, dt)

        throttle = self.rbd.cruise_throttle
        mode = "cruise"
        # slow into corners
        throttle *= (1.0 - self.corner_throttle_penalty * (abs(steer) / max(1e-6, self.steer_cap)))
        # slow in high-motion / uncertain
        if fd is not None and float(fd) > self.rbd.instability_delta:
            throttle = min(throttle, self.rbd.cautious_throttle)
            mode = "cautious"
        # memory caution near previously-risky time ranges
        caution = self.memory.is_risky(elapsed)
        if caution:
            throttle *= self.caution_throttle_mult
            steer *= self.caution_steer_mult
            mode = mode + "+caution"
        throttle = max(self.min_throttle, min(1.0, throttle))

        action = {"throttle": throttle, "steer": steer, "brake": 0.0, "recover": False}
        action = self.rbd.safety.adjust(action, features, attempt=1)
        action.setdefault("recover", False)
        diag = {"raw_steer": round(raw_steer, 3), "steer": round(action.get("steer", 0.0), 3),
                "throttle": round(action.get("throttle", 0.0), 3), "caution": caution,
                "debias": round(self.debias_frac * self.steer_ewma, 3)}
        return action, mode, diag

    def step(self, elapsed: float, dt: float, observation, window_info) -> Dict[str, Any]:
        features = self.rbd.encoder.encode(observation)
        fd = (observation.get("screen") or {}).get("frame_delta")
        moving = fd is not None and float(fd) >= self.motion_eps
        if self.last_motion_t is None:
            self.last_motion_t = 0.0
        if moving:
            self.last_motion_t = elapsed
        no_progress = elapsed - self.last_motion_t

        events: List[str] = []
        reset_now = False
        diag: Dict[str, Any] = {}

        if self.state == "driving":
            if self.stuck_t0 is not None and no_progress < self.no_progress_time:
                events.append("recovery_succeeded")
                self.stuck_t0 = None
            action, mode, diag = self._base_drive(observation, features, window_info, elapsed, dt)
            intend_drive = float(action.get("throttle", 0.0)) > self.drive_threshold
            if intend_drive and no_progress >= self.no_progress_time:
                if self.stuck_t0 is None:
                    self.stuck_t0 = elapsed
                    self.stuck_events.append({"t": round(elapsed, 3)})
                    events.append("stuck_detected")
                if (elapsed - self.stuck_t0) >= self.reset_timeout:
                    if self.resets_this_attempt >= self.max_resets:
                        events.append("max_resets_reached")
                        action = {"throttle": 0.0, "steer": 0.0, "brake": 0.0, "recover": True}
                        mode = "aborting"
                    else:
                        events += ["recovery_failed", "reset_triggered"]
                        reset_now = True
                        action = {"throttle": 0.0, "steer": 0.0, "brake": 0.0, "recover": True}
                        mode = "resetting"
                else:
                    self.state = "recovering"
                    self.recovery_until = elapsed + self.recovery_duration
                    events.append("recovery_entered")
                    action = self.rbd.recovery.recover({"stuck": True}, {"throttle": 0.0, "steer": 0.0, "brake": 0.0})
                    mode = "recovery"
        else:  # recovering
            if self.stuck_t0 is not None and (elapsed - self.stuck_t0) >= self.reset_timeout:
                if self.resets_this_attempt >= self.max_resets:
                    events.append("max_resets_reached")
                    action = {"throttle": 0.0, "steer": 0.0, "brake": 0.0, "recover": True}
                    mode = "aborting"
                    self.state = "driving"
                else:
                    events += ["recovery_failed", "reset_triggered"]
                    reset_now = True
                    action = {"throttle": 0.0, "steer": 0.0, "brake": 0.0, "recover": True}
                    mode = "resetting"
                    self.state = "driving"
            elif elapsed >= self.recovery_until:
                self.state = "driving"
                events.append("recovery_cycle_done")
                action, mode, diag = self._base_drive(observation, features, window_info, elapsed, dt)
            else:
                action = self.rbd.recovery.recover({"stuck": True}, {"throttle": 0.0, "steer": 0.0, "brake": 0.0})
                mode = "recovery"

        if reset_now:
            self.resets_this_attempt += 1
            self.reset_attempts_total += 1
            self.reset_events.append({"t": round(elapsed, 3)})

        progress = float((observation.get("progress_signal", {}) or {}).get("progress", 0.0) or 0.0)
        self.max_progress = max(self.max_progress, progress)
        self.mode_time[mode] = self.mode_time.get(mode, 0.0) + dt

        return {"action": action, "mode": mode, "events": events, "reset_now": reset_now,
                "no_progress": round(no_progress, 3), "state": self.state, "frame_delta": fd,
                "abort": ("max_resets_reached" in events), **diag}

    def attempt_record(self, attempt: int, ended_reason: str, duration: float) -> Dict[str, Any]:
        steer_bias = (self.raw_steer_sum / self.raw_steer_n) if self.raw_steer_n else 0.0
        # Failure classification (never claims completion)
        if ended_reason == "max_resets_exceeded":
            failure = "reset_loop"
        elif self.resets_this_attempt > 0:
            failure = "needed_reset"
        elif len(self.stuck_events) > 0:
            failure = "got_stuck"
        elif abs(steer_bias) > 0.12:
            failure = "steering_bias"
        else:
            failure = "ran_out_of_time_no_completion_signal"
        return {
            "attempt": attempt,
            "ended_reason": ended_reason,
            "duration": round(duration, 2),
            "resets": self.resets_this_attempt,
            "stuck_events": self.stuck_events,
            "reset_events": self.reset_events,
            "steer_bias": round(steer_bias, 4),
            "mode_time": {k: round(v, 2) for k, v in self.mode_time.items()},
            "max_progress_heuristic": round(self.max_progress, 3),
            "failure_reason": failure,
            "standing_limitation": "no_verified_lap_progress_signal (frame-delta motion proxy only)",
        }


def run_attempt(args, backend, controller, holder, user32, reset_keys, use_scancode, method,
                attempt: int, log_dir: Path) -> Dict[str, Any]:
    controller.reset_for_new_attempt()
    period = 1.0 / max(1e-3, args.tick_rate)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    log_path = log_dir / f"attempt{attempt}_{stamp}.jsonl"
    log_file = log_path.open("w", encoding="utf-8")

    backend.window_info = backend._detect_game_window()
    backend._focus_game_window()

    ended_reason = "duration_elapsed"
    start = time.time()
    prev_t = start
    event_chain: List[Dict[str, Any]] = []
    focus_lost = 0
    try:
        while True:
            tick_start = time.time()
            elapsed = tick_start - start
            dt = tick_start - prev_t
            prev_t = tick_start
            if elapsed >= args.duration:
                ended_reason = "duration_elapsed"
                break
            if stop_key_down(user32, args.stop_vk):
                ended_reason = "stop_key"
                break

            if backend._window_has_focus():
                focus = {"focused": True}
            else:
                focus = backend._focus_game_window()
                if not focus.get("focused"):
                    focus_lost += 1

            observation = backend.capture_observation()
            res = controller.step(elapsed, dt, observation, backend.window_info)
            action = res["action"]

            reset_injection = None
            if res["reset_now"]:
                if args.no_input or not focus.get("focused"):
                    reset_injection = "dry_or_no_focus"
                else:
                    holder.release_all()
                    rev = tap_keys(user32, reset_keys, use_scancode, method, args.reset_hold)
                    reset_injection = f"injected_ok={all(e.get('ok') for e in rev)}"
                controller.stuck_t0 = None
                controller.last_motion_t = elapsed
                controller.state = "driving"
            elif args.no_input or not focus.get("focused"):
                _ = holder.release_all() if not args.no_input else []
            else:
                holder.set(backend._action_to_virtual_keys(action))
            backend.last_action = action

            if res["abort"]:
                ended_reason = "max_resets_exceeded"

            for ev in res["events"]:
                event_chain.append({"t": round(elapsed, 2), "event": ev})

            record = {
                "tick_t": round(elapsed, 3),
                "timestamp": datetime.now().isoformat(timespec="milliseconds"),
                "state": res["state"], "mode": res["mode"], "events": res["events"],
                "action": {k: (round(v, 3) if isinstance(v, float) else v) for k, v in action.items()},
                "held_keys": [_vk_name(v) for v in sorted(holder.held)],
                "focused": bool(focus.get("focused")),
                "frame_delta": res["frame_delta"], "no_progress": res["no_progress"],
                "raw_steer": res.get("raw_steer"), "shaped_steer": res.get("steer"),
                "debias": res.get("debias"), "caution": res.get("caution"),
                "resets": controller.resets_this_attempt, "reset_injection": reset_injection,
            }
            log_file.write(json.dumps(record) + "\n")
            log_file.flush()

            if res["events"]:
                print(f"  t={elapsed:5.2f}s {res['mode']:16s} held={record['held_keys']} "
                      f"events={res['events']}")

            if res["abort"]:
                break
            time.sleep(max(0.0, period - (time.time() - tick_start)))
    finally:
        holder.release_all()
        log_file.close()

    rec = controller.attempt_record(attempt, ended_reason, time.time() - start)
    rec["log"] = str(log_path)
    rec["focus_lost_ticks"] = focus_lost
    rec["event_chain"] = event_chain
    return rec


def main() -> None:
    p = argparse.ArgumentParser(description="Completion-oriented conservative rule-based TMNF driver")
    p.add_argument("--config", default="configs/windows_screen_keyboard.yaml")
    p.add_argument("--attempts", type=int, default=2)
    p.add_argument("--duration", type=float, default=25.0, help="Max seconds per attempt")
    p.add_argument("--tick-rate", type=float, default=12.0)
    # escalation
    p.add_argument("--no-progress-time", type=float, default=2.0)
    p.add_argument("--recovery-duration", type=float, default=1.0)
    p.add_argument("--reset-timeout", type=float, default=4.0)
    p.add_argument("--motion-eps", type=float, default=0.6)
    p.add_argument("--max-resets", type=int, default=3, help="Abort the attempt after this many resets")
    # conservative shaping
    p.add_argument("--cruise-throttle", type=float, default=0.55, help="Lower than before: survival over speed")
    p.add_argument("--cautious-throttle", type=float, default=0.3)
    p.add_argument("--min-throttle", type=float, default=0.2)
    p.add_argument("--instability-delta", type=float, default=10.0)
    p.add_argument("--steer-cap", type=float, default=0.28, help="Smaller max steering")
    p.add_argument("--steer-rate", type=float, default=0.08, help="Max steering change per tick")
    p.add_argument("--steer-deadzone", type=float, default=0.05)
    p.add_argument("--steer-hold-max", type=float, default=0.8, help="Seconds before a held steer is decayed")
    p.add_argument("--debias-frac", type=float, default=0.9, help="How much of the steering bias to cancel")
    p.add_argument("--ewma-alpha", type=float, default=0.05)
    p.add_argument("--corner-throttle-penalty", type=float, default=0.5)
    p.add_argument("--caution-throttle-mult", type=float, default=0.7)
    p.add_argument("--caution-steer-mult", type=float, default=0.6)
    # vision steer (RuleBasedDriver)
    p.add_argument("--no-vision-steer", action="store_true")
    p.add_argument("--steer-sign", type=float, default=1.0)
    p.add_argument("--steer-gain", type=float, default=1.0)
    p.add_argument("--steer-max", type=float, default=0.5)  # raw cap inside RuleBasedDriver
    p.add_argument("--recovery-seconds", type=float, default=0.8)  # RuleBasedDriver ctor
    # reset path
    p.add_argument("--reset-vk", action="append", type=lambda s: int(s, 0), default=None)
    p.add_argument("--reset-hold", type=float, default=0.08)
    p.add_argument("--no-reset-between", action="store_true", help="Do not reset the track between attempts")
    # io
    p.add_argument("--method", choices=["sendinput", "keybd_event"], default=None)
    p.add_argument("--vk-only", action="store_true")
    p.add_argument("--no-input", action="store_true")
    p.add_argument("--stop-vk", type=lambda s: int(s, 0), default=DEFAULT_STOP_VK)
    p.add_argument("--log-dir", default="logs/completion")
    p.add_argument("--memory-file", default="logs/completion/attempt_memory.json")
    args = p.parse_args()

    reset_keys = args.reset_vk if args.reset_vk else [0x0D]  # Enter (confirmed restart in live testing)

    if not _is_windows():
        print("completion_driver.py only runs on Windows (the TMNF runtime).")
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
        print("RESULT: TMNF window NOT found. (Untested)")
        raise SystemExit(2)

    log_dir = Path(args.log_dir)
    log_dir.mkdir(parents=True, exist_ok=True)
    memory = AttemptMemory(args.memory_file)
    controller = CompletionController(args, memory)

    user32 = _win_user32()
    user32.GetAsyncKeyState.argtypes = (ctypes.c_int,)
    user32.GetAsyncKeyState.restype = ctypes.c_short
    holder = KeyHolder(user32, use_scancode=use_scancode, method=method)

    print("=== completion_driver (conservative, completion-oriented) ===")
    print(f"window={connection.get('window')}")
    print(f"attempts={args.attempts} duration/attempt={args.duration}s cruise={args.cruise_throttle} "
          f"steer_cap={args.steer_cap} max_resets={args.max_resets}")
    print(f"memory={args.memory_file} (prior attempts={len(memory.data.get('attempts', []))}, "
          f"steer_bias_estimate={memory.steer_bias_estimate:.3f}, risky_ranges={memory.risky_ranges})")
    print(f"reset_keys={[_vk_name(k) for k in reset_keys]} no_input={args.no_input}")
    print("=" * 72)

    summaries: List[Dict[str, Any]] = []
    for attempt in range(1, args.attempts + 1):
        print(f"\n--- attempt {attempt}/{args.attempts} ---")
        rec = run_attempt(args, backend, controller, holder, user32, reset_keys,
                          use_scancode, method, attempt, log_dir)
        memory.add_attempt(rec)
        memory.save()
        summaries.append(rec)
        print(f"  ended={rec['ended_reason']} resets={rec['resets']} stuck={len(rec['stuck_events'])} "
              f"steer_bias={rec['steer_bias']} failure={rec['failure_reason']}")
        print(f"  mode_time={rec['mode_time']}")
        # reset the track between attempts (if confirmed reset key) to start fresh
        if attempt < args.attempts and not args.no_reset_between and not args.no_input:
            if backend._window_has_focus() or backend._focus_game_window().get("focused"):
                tap_keys(user32, reset_keys, use_scancode, method, args.reset_hold)
                time.sleep(0.6)

    print("\n" + "=" * 72)
    print("=== RUN SUMMARY ===")
    for rec in summaries:
        print(f"  attempt {rec['attempt']}: ended={rec['ended_reason']:22s} resets={rec['resets']} "
              f"stuck={len(rec['stuck_events'])} bias={rec['steer_bias']:+.3f} -> {rec['failure_reason']}")
    print(f"  memory now: {len(memory.data['attempts'])} attempts, "
          f"steer_bias_estimate={memory.steer_bias_estimate:.3f}, risky_ranges={memory.risky_ranges}")
    print("  NOTE: lap completion is NOT claimed. There is no verified progress/position")
    print("        signal; 'max_progress_heuristic' is a motion proxy only.")
    raise SystemExit(0)


if __name__ == "__main__":
    main()
