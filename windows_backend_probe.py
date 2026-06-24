"""Probe Windows live backends on the actual TMNF runtime machine.

This script is not a training or policy script. It verifies the selected
Windows backend boundary: connect, screenshot/observation, optional one action,
reset path, and progress/stuck signals when available.
"""

from __future__ import annotations

import argparse
import json
import time
from pathlib import Path
from typing import Any, Dict

import yaml

from env_wrapper import TrackmaniaEnvWrapper


def load_config(path: str) -> Dict[str, Any]:
    with Path(path).open("r", encoding="utf-8") as handle:
        return yaml.safe_load(handle)


def build_env_config(args: argparse.Namespace) -> Dict[str, Any]:
    config = load_config(args.config)
    env_config = dict(config.get("env", {}))
    backends = dict(env_config.get("backends", {}))
    backend_config = dict(backends.get(args.backend, {}))

    env_config["backend"] = args.backend
    if args.backend == "windows_screen_keyboard":
        if args.keyword:
            backend_config.setdefault("window", {})["title_keywords"] = args.keyword
        backend_config.setdefault("screen_capture", {})["save_debug_frame"] = args.save_debug_frame
        backend_config.setdefault("keyboard", {})["enabled"] = args.apply_action
        if args.enable_reset_key:
            backend_config.setdefault("reset", {})["enabled"] = True
            backend_config["reset"]["virtual_keys"] = args.reset_virtual_key

    backends[args.backend] = backend_config
    env_config["backends"] = backends
    return env_config


def make_probe_action() -> Dict[str, Any]:
    return {
        "throttle": 0.2,
        "steer": 0.0,
        "brake": 0.0,
        "recover": False,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Probe Windows TMNF live backends")
    parser.add_argument(
        "--backend",
        choices=["windows_tminterface", "windows_screen_keyboard"],
        default="windows_tminterface",
        help="Windows backend to probe.",
    )
    parser.add_argument("--config", default="config.yaml", help="Path to YAML config")
    parser.add_argument("--keyword", action="append", help="Window title keyword for windows_screen_keyboard")
    parser.add_argument(
        "--apply-action",
        action="store_true",
        help="Opt in to one safe throttle tap for windows_screen_keyboard or adapter action for windows_tminterface.",
    )
    parser.add_argument(
        "--enable-reset-key",
        action="store_true",
        help="Opt in to keyboard reset for windows_screen_keyboard after confirming the key.",
    )
    parser.add_argument(
        "--reset-virtual-key",
        action="append",
        type=int,
        default=[],
        help="Windows virtual-key code to send for reset when --enable-reset-key is used.",
    )
    parser.add_argument("--save-debug-frame", action="store_true", help="Save latest screenshot under logs/live_probe")
    parser.add_argument("--delay", type=float, default=0.35, help="Seconds between observations")
    parser.add_argument("--strict", action="store_true", help="Exit nonzero if required checks fail")
    args = parser.parse_args()

    report: Dict[str, Any] = {
        "backend": args.backend,
        "connected": False,
        "window_found": None,
        "screenshot_captured": None,
        "action_requested": bool(args.apply_action),
        "action_applied": None,
        "reset_path_ok": None,
        "progress_signal_changed": None,
        "progress_verification": "unverified",
    }

    try:
        env = TrackmaniaEnvWrapper(config=build_env_config(args))
        connection = env.connect()
        report["connection"] = connection
        report["connected"] = connection.get("status") == "connected"
        if not report["connected"]:
            print(json.dumps(report, indent=2))
            raise SystemExit(2 if args.strict else 0)

        first_observation = env.capture_observation()
        report["first_observation"] = first_observation
        report["window_found"] = first_observation.get("window_found")
        screen = first_observation.get("screen", {})
        report["screenshot_captured"] = bool(screen.get("available")) if screen else None

        if args.apply_action:
            env.send_action(make_probe_action())
            report["action_result"] = getattr(
                env.backend,
                "last_action_result",
                {"applied": None, "reason": "adapter action method was called but did not return a result"},
            )
            applied = report["action_result"].get("applied")
            report["action_applied"] = applied if isinstance(applied, bool) else None

        time.sleep(max(0.0, args.delay))
        second_observation = env.capture_observation()
        report["second_observation"] = second_observation
        progress_signal = second_observation.get("progress_signal", {})
        report["progress_signal_changed"] = progress_signal.get("changed")
        report["progress_signal"] = progress_signal or env.infer_progress()
        report["progress_verification"] = (
            "changed" if progress_signal.get("changed") is True else "unverified_visual_or_adapter_signal"
        )

        env.reset_attempt(1)
        reset_result = getattr(env.backend, "last_reset_result", {"triggered": None, "mode": "adapter_defined"})
        report["reset_result"] = reset_result
        report["reset_path_ok"] = bool(reset_result.get("triggered")) or reset_result.get("mode") == "manual_required"
        env.disconnect()
    except Exception as exc:
        report["error"] = f"{type(exc).__name__}: {exc}"
        print(json.dumps(report, indent=2))
        raise SystemExit(2 if args.strict else 0)

    print(json.dumps(report, indent=2))
    if args.strict:
        checks = [report["connected"]]
        if args.backend == "windows_screen_keyboard":
            checks.extend([report["window_found"], report["screenshot_captured"], report["reset_path_ok"]])
            if args.apply_action:
                checks.append(report["action_applied"])
        if not all(checks):
            raise SystemExit(2)


if __name__ == "__main__":
    main()
