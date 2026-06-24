"""Probe the macOS development backend against a visible TMNF-like window.

This script is intentionally separate from training and inference. It verifies
the local macOS helper only: window detection, screenshot capture, optional
one-action keyboard output, reset handling, and visual progress signal.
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
    macos_config = dict(backends.get("macos_probe", {}))

    env_config["backend"] = "macos_probe"
    if args.keyword:
        macos_config.setdefault("window", {})["title_keywords"] = args.keyword
    macos_config.setdefault("screen_capture", {})["save_debug_frame"] = args.save_debug_frame
    macos_config.setdefault("keyboard", {})["enabled"] = args.apply_action
    if args.enable_reset_key:
        macos_config.setdefault("reset", {})["enabled"] = True
        macos_config["reset"]["key_codes"] = args.reset_key_code

    backends["macos_probe"] = macos_config
    env_config["backends"] = backends
    return env_config


def make_probe_action() -> Dict[str, Any]:
    return {
        "throttle": 0.2,
        "steer": 0.0,
        "brake": 0.0,
        "recover": False,
    }


def summarize(
    connection: Dict[str, Any],
    first_observation: Dict[str, Any],
    second_observation: Dict[str, Any],
    action_result: Dict[str, Any],
    reset_result: Dict[str, Any],
    apply_action_requested: bool,
) -> Dict[str, Any]:
    screen = first_observation.get("screen", {})
    progress_signal = second_observation.get("progress_signal", {})
    reset_triggered = bool(reset_result.get("triggered"))
    reset_manual = reset_result.get("mode") == "manual_required"

    return {
        "backend": "macos_probe",
        "window_found": bool(connection.get("window_found") or first_observation.get("window_found")),
        "window": connection.get("window") or first_observation.get("window"),
        "screenshot_captured": bool(screen.get("available")),
        "screenshot": screen,
        "action_requested": apply_action_requested,
        "action_applied": bool(action_result.get("applied")),
        "action_result": action_result,
        "reset_path_ok": reset_triggered or reset_manual,
        "reset_result": reset_result,
        "progress_signal_changed": progress_signal.get("changed"),
        "progress_signal": progress_signal,
        "progress_verification": (
            "changed"
            if progress_signal.get("changed") is True
            else "unverified_visual_heuristic"
        ),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Probe the optional macOS development backend")
    parser.add_argument("--config", default="config.yaml", help="Path to YAML config")
    parser.add_argument(
        "--keyword",
        action="append",
        help="Window title/app keyword. Can be passed multiple times.",
    )
    parser.add_argument(
        "--apply-action",
        action="store_true",
        help="Opt in to one macOS keyboard action tap. Use only when safe to send input.",
    )
    parser.add_argument(
        "--enable-reset-key",
        action="store_true",
        help="Opt in to reset key injection. Disabled by default because the reset key is not confirmed here.",
    )
    parser.add_argument(
        "--reset-key-code",
        action="append",
        type=int,
        default=[],
        help="macOS key code to send for reset when --enable-reset-key is used.",
    )
    parser.add_argument(
        "--save-debug-frame",
        action="store_true",
        help="Save the latest captured game-window image under logs/live_probe.",
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=0.35,
        help="Seconds between screenshots.",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Exit nonzero if window, screenshot, requested action, or reset-path checks fail.",
    )
    args = parser.parse_args()

    env = TrackmaniaEnvWrapper(config=build_env_config(args))
    connection = env.connect()
    first_observation = env.capture_observation()

    action_result = {"applied": False, "reason": "not requested"}
    if args.apply_action:
        env.send_action(make_probe_action())
        action_result = getattr(env.backend, "last_action_result", action_result)

    time.sleep(max(0.0, args.delay))
    second_observation = env.capture_observation()

    env.reset_attempt(1)
    reset_result = getattr(env.backend, "last_reset_result", {"triggered": False, "mode": "unknown"})
    env.disconnect()

    report = summarize(
        connection=connection,
        first_observation=first_observation,
        second_observation=second_observation,
        action_result=action_result,
        reset_result=reset_result,
        apply_action_requested=args.apply_action,
    )
    print(json.dumps(report, indent=2))

    if args.strict:
        checks = [
            report["window_found"],
            report["screenshot_captured"],
            report["reset_path_ok"],
        ]
        if args.apply_action:
            checks.append(report["action_applied"])
        if not all(checks):
            raise SystemExit(2)


if __name__ == "__main__":
    main()
