"""Environment integration boundary for TrackMania Nations Forever.

Production live driving is Windows-first. macOS support in this repository is
only a local development probe, because the bot is expected to run on Windows.
No backend in this file fabricates TMNF telemetry or undocumented APIs.
"""

from __future__ import annotations

import ctypes
import importlib
import json
import platform
import subprocess
import sys
import time
from ctypes import wintypes
from pathlib import Path
from typing import Any, Dict, Optional, Protocol


Action = Dict[str, Any]
Observation = Dict[str, Any]


def _clamp(value: Any, lower: float = 0.0, upper: float = 1.0) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return lower
    return max(lower, min(upper, number))


def _is_windows() -> bool:
    return sys.platform == "win32"


def _is_macos() -> bool:
    return sys.platform == "darwin"


# ---------------------------------------------------------------------------
# Win32 keyboard input primitives (SendInput).
#
# These ctypes structures must match the real Win32 INPUT layout exactly. On
# 64-bit Python the INPUT union is sized by its largest member (MOUSEINPUT),
# so sizeof(INPUT) == 40. The original code declared the union with only
# KEYBDINPUT, producing sizeof(INPUT) == 32; SendInput then rejected the call
# with GetLastError() == 87 (ERROR_INVALID_PARAMETER) and returned 0. That was
# the root cause of "SendInput key down failed for 38".
#
# We also send by hardware SCAN CODE (KEYEVENTF_SCANCODE) rather than virtual
# key, because TMNF reads the keyboard through DirectInput, which keys off scan
# codes. Arrow keys are extended keys, so KEYEVENTF_EXTENDEDKEY is also set.
#
# Defining these on non-Windows is harmless; no WinDLL is loaded until input
# is actually sent.
# ---------------------------------------------------------------------------

_ULONG_PTR = ctypes.c_size_t


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", _ULONG_PTR),
    ]


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", _ULONG_PTR),
    ]


class _HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", wintypes.DWORD),
        ("wParamL", wintypes.WORD),
        ("wParamH", wintypes.WORD),
    ]


class _INPUTUNION(ctypes.Union):
    _fields_ = [("mi", _MOUSEINPUT), ("ki", _KEYBDINPUT), ("hi", _HARDWAREINPUT)]


class _INPUT(ctypes.Structure):
    _fields_ = [("type", wintypes.DWORD), ("union", _INPUTUNION)]


_INPUT_KEYBOARD = 1
_KEYEVENTF_EXTENDEDKEY = 0x0001
_KEYEVENTF_KEYUP = 0x0002
_KEYEVENTF_SCANCODE = 0x0008
_MAPVK_VK_TO_VSC = 0

# Virtual keys that live in the extended block (arrow / navigation cluster).
# The four arrow keys TMNF uses for steering/throttle/brake are all extended.
_EXTENDED_VKS = frozenset({0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x2D, 0x2E})

_VK_NAMES = {
    0x25: "VK_LEFT",
    0x26: "VK_UP",
    0x27: "VK_RIGHT",
    0x28: "VK_DOWN",
    0x0D: "VK_RETURN",
    0x1B: "VK_ESCAPE",
    0x20: "VK_SPACE",
    0x08: "VK_BACK",
    0x09: "VK_TAB",
    0x2E: "VK_DELETE",
}


def _vk_name(vk: int) -> str:
    return _VK_NAMES.get(int(vk), f"VK_0x{int(vk):02X}")


def _win_user32() -> Any:
    """Return a user32 handle with the input-related prototypes configured.

    Setting argtypes/restype is required so 64-bit pointers/handles are not
    silently truncated by ctypes' default ``c_int`` assumption.
    """
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.SendInput.argtypes = (wintypes.UINT, ctypes.POINTER(_INPUT), ctypes.c_int)
    user32.SendInput.restype = wintypes.UINT
    user32.MapVirtualKeyW.argtypes = (wintypes.UINT, wintypes.UINT)
    user32.MapVirtualKeyW.restype = wintypes.UINT
    user32.keybd_event.argtypes = (wintypes.BYTE, wintypes.BYTE, wintypes.DWORD, _ULONG_PTR)
    user32.keybd_event.restype = None
    return user32


def _win_send_key(
    user32: Any,
    vk: int,
    key_up: bool,
    use_scancode: bool = True,
    method: str = "sendinput",
) -> Dict[str, Any]:
    """Send one key event and return a detailed diagnostics dict (never raises).

    Keys reported: name, vk, scan, extended, flags, method, sendinput_return,
    last_error, ok. ``method`` may be ``"sendinput"`` (default) or
    ``"keybd_event"`` (experimental fallback, see WindowsScreenKeyboardBackend).
    """
    vk = int(vk)
    name = _vk_name(vk)
    scan = int(user32.MapVirtualKeyW(vk, _MAPVK_VK_TO_VSC))
    extended = vk in _EXTENDED_VKS

    flags = 0
    if extended:
        flags |= _KEYEVENTF_EXTENDEDKEY
    if use_scancode:
        flags |= _KEYEVENTF_SCANCODE
    if key_up:
        flags |= _KEYEVENTF_KEYUP

    diag: Dict[str, Any] = {
        "name": name,
        "vk": vk,
        "scan": scan,
        "extended": extended,
        "flags": flags,
        "key_up": bool(key_up),
        "method": method,
    }

    if method == "keybd_event":
        # Experimental fallback: the legacy keybd_event API. It returns void and
        # does not report success, so "ok" only means the call did not raise.
        ctypes.set_last_error(0)
        try:
            user32.keybd_event(vk & 0xFF, scan & 0xFF, flags, 0)
        except OSError as exc:  # pragma: no cover - defensive
            diag.update({"sendinput_return": None, "last_error": ctypes.get_last_error(), "ok": False, "error": str(exc)})
            return diag
        diag.update({"sendinput_return": None, "last_error": ctypes.get_last_error(), "ok": True})
        return diag

    w_vk = 0 if use_scancode else vk
    w_scan = scan if use_scancode else 0
    event = _INPUT(
        type=_INPUT_KEYBOARD,
        union=_INPUTUNION(ki=_KEYBDINPUT(w_vk, w_scan, flags, 0, 0)),
    )
    ctypes.set_last_error(0)
    sent = int(user32.SendInput(1, ctypes.byref(event), ctypes.sizeof(_INPUT)))
    last_error = ctypes.get_last_error()
    diag.update(
        {
            "cbSize": ctypes.sizeof(_INPUT),
            "sendinput_return": sent,
            "last_error": last_error,
            "ok": sent == 1,
        }
    )
    return diag


class GameBackend(Protocol):
    """Small interface every game interaction backend must expose."""

    name: str
    runtime_state: Dict[str, Any]

    def connect(self) -> Dict[str, Any]:
        """Prepare the backend for use."""

    def disconnect(self) -> None:
        """Release backend resources."""

    def reset_attempt(self, attempt: int) -> None:
        """Reset backend-local attempt state before a new run."""

    def capture_observation(self) -> Observation:
        """Return the latest observation available to the policy."""

    def send_action(self, action: Action) -> None:
        """Apply a policy action through the backend."""

    def infer_progress(self) -> Dict[str, Any]:
        """Return the backend's current progress estimate."""


class DryRunBackend:
    """Deterministic cross-platform backend used for tests and development."""

    name = "dry_run"

    def __init__(self, config: Optional[Dict[str, Any]] = None) -> None:
        self.config = config or {}
        self.connected = False
        self.last_action: Optional[Action] = None
        self.runtime_state: Dict[str, Any] = {
            "ticks": 0,
            "checkpoint": 0,
            "progress": 0.0,
            "stuck": False,
            "crashed": False,
            "finished": False,
            "started_at": None,
            "last_progress_at": None,
            "no_progress_ticks": 0,
            "backend": self.name,
        }

    def connect(self) -> Dict[str, Any]:
        now = time.time()
        self.connected = True
        self.runtime_state.update(
            {
                "started_at": now,
                "last_progress_at": now,
                "backend": self.name,
            }
        )
        return {
            "status": "connected",
            "backend": self.name,
            "capabilities": {
                "telemetry": "simulated",
                "screen_capture": False,
                "keyboard_output": False,
            },
            "note": "Dry-run mode simulates progress for tests only.",
        }

    def disconnect(self) -> None:
        self.connected = False

    def reset_attempt(self, attempt: int) -> None:
        self._require_connected()
        now = time.time()
        self.runtime_state.update(
            {
                "ticks": 0,
                "checkpoint": 0,
                "progress": 0.0,
                "stuck": False,
                "crashed": False,
                "finished": False,
                "last_progress_at": now,
                "no_progress_ticks": 0,
                "attempt": attempt,
            }
        )
        self.last_action = None

    def capture_observation(self) -> Observation:
        self._require_connected()
        self.runtime_state["ticks"] += 1
        return self._observation()

    def send_action(self, action: Action) -> None:
        self._require_connected()
        self.last_action = dict(action)

        if action.get("recover"):
            self.runtime_state["stuck"] = False
            self.runtime_state["crashed"] = False
            self.runtime_state["no_progress_ticks"] = 0
            return

        throttle = _clamp(action.get("throttle", 0.0))
        brake = _clamp(action.get("brake", 0.0))
        steer = abs(_clamp(action.get("steer", 0.0), lower=-1.0, upper=1.0))
        progress_per_throttle = float(self.config.get("progress_per_throttle", 0.075))
        gain = max(0.0, throttle - (brake * 0.6)) * progress_per_throttle

        if throttle > 0.65 and steer > 0.75:
            self.runtime_state["crashed"] = True
            gain = 0.0

        if gain <= float(self.config.get("min_progress_delta", 0.001)):
            self.runtime_state["no_progress_ticks"] += 1
        else:
            self.runtime_state["progress"] = min(1.0, self.runtime_state["progress"] + gain)
            self.runtime_state["last_progress_at"] = time.time()
            self.runtime_state["no_progress_ticks"] = 0

        stuck_after_ticks = int(self.config.get("stuck_after_ticks", 12))
        if self.runtime_state["no_progress_ticks"] >= stuck_after_ticks:
            self.runtime_state["stuck"] = True

        completion_progress = float(self.config.get("completion_progress", 0.95))
        self.runtime_state["finished"] = self.runtime_state["progress"] >= completion_progress

    def infer_progress(self) -> Dict[str, Any]:
        return {
            "checkpoint": self.runtime_state["checkpoint"],
            "progress": self.runtime_state["progress"],
            "stuck": self.runtime_state["stuck"],
            "crashed": self.runtime_state["crashed"],
            "finished": self.runtime_state["finished"],
        }

    def _observation(self) -> Observation:
        return {
            "tick": self.runtime_state["ticks"],
            "checkpoint": self.runtime_state["checkpoint"],
            "progress": self.runtime_state["progress"],
            "stuck": self.runtime_state["stuck"],
            "crashed": self.runtime_state["crashed"],
            "finished": self.runtime_state["finished"],
            "backend": self.name,
            "source": "simulated",
            "last_action": self.last_action,
        }

    def _require_connected(self) -> None:
        if not self.connected:
            raise RuntimeError("Environment backend is not connected.")


class WindowsTMInterfaceBackend:
    """Windows-first TMNF TMInterface/TMAI adapter boundary.

    This class does not call undocumented TMNF APIs. It only loads a configured
    project-local adapter module that must implement this repository's backend
    contract. The adapter module is where a verified TMInterface/TMAI client
    binding should live after it is tested on the Windows runtime.
    """

    name = "windows_tminterface"

    def __init__(self, config: Optional[Dict[str, Any]] = None) -> None:
        self.config = config or {}
        self.adapter: Any = None
        self.connected = False
        self.last_action: Optional[Action] = None
        self.runtime_state: Dict[str, Any] = {
            "backend": self.name,
            "platform": platform.platform(),
            "connected": False,
            "adapter_loaded": False,
            "verified": False,
        }

    def connect(self) -> Dict[str, Any]:
        adapter_config = self.config.get("adapter", {})
        module_name = adapter_config.get("module")
        class_name = adapter_config.get("class_name")
        factory_name = adapter_config.get("factory")

        if not module_name:
            raise NotImplementedError(
                "windows_tminterface requires a configured adapter.module that "
                "wraps a verified TMNF TMInterface/TMAI client on the Windows runtime. "
                "No TMInterface API is assumed here."
            )
        if not _is_windows() and self.config.get("require_windows", True):
            raise RuntimeError("windows_tminterface is intended to run on Windows.")

        module = importlib.import_module(str(module_name))
        if factory_name:
            adapter_factory = getattr(module, str(factory_name))
            self.adapter = adapter_factory(adapter_config)
        elif class_name:
            adapter_class = getattr(module, str(class_name))
            self.adapter = adapter_class(adapter_config)
        else:
            raise NotImplementedError(
                "windows_tminterface adapter config must provide class_name or factory."
            )

        response = self._call_optional("connect", default={})
        self.connected = True
        self.runtime_state.update(
            {
                "connected": True,
                "adapter_loaded": True,
                "adapter_module": module_name,
                "adapter_class": class_name,
                "adapter_factory": factory_name,
                "verified": bool(response.get("verified", False)) if isinstance(response, dict) else False,
            }
        )
        return {
            "status": "connected",
            "backend": self.name,
            "adapter": {
                "module": module_name,
                "class_name": class_name,
                "factory": factory_name,
            },
            "capabilities": {
                "telemetry": "adapter_defined",
                "action_output": "adapter_defined",
                "reset": "adapter_defined",
            },
            "verified": self.runtime_state["verified"],
            "adapter_response": response,
        }

    def disconnect(self) -> None:
        if self.adapter is not None:
            self._call_optional("disconnect", default=None)
        self.connected = False
        self.runtime_state["connected"] = False

    def reset_attempt(self, attempt: int) -> None:
        self._require_connected()
        if not self._has_method("reset_attempt"):
            raise NotImplementedError("Configured TMInterface adapter does not implement reset_attempt(attempt).")
        self.adapter.reset_attempt(attempt)

    def capture_observation(self) -> Observation:
        self._require_connected()
        if self._has_method("get_observation"):
            observation = self.adapter.get_observation()
        elif self._has_method("capture_observation"):
            observation = self.adapter.capture_observation()
        else:
            raise NotImplementedError(
                "Configured TMInterface adapter must implement get_observation() or capture_observation()."
            )
        if not isinstance(observation, dict):
            raise TypeError("TMInterface adapter observation must be a dict.")
        observation.setdefault("backend", self.name)
        observation.setdefault("source", "tm_interface_adapter")
        return observation

    def send_action(self, action: Action) -> None:
        self._require_connected()
        self.last_action = dict(action)
        if self._has_method("apply_action"):
            self.adapter.apply_action(action)
        elif self._has_method("send_action"):
            self.adapter.send_action(action)
        else:
            raise NotImplementedError(
                "Configured TMInterface adapter must implement apply_action(action) or send_action(action)."
            )

    def infer_progress(self) -> Dict[str, Any]:
        if self.adapter is None:
            return {"confidence": "unavailable", "reason": "adapter not loaded"}
        if self._has_method("detect_progress"):
            return self.adapter.detect_progress()
        if self._has_method("infer_progress"):
            return self.adapter.infer_progress()
        return {
            "checkpoint": None,
            "progress": None,
            "stuck": None,
            "crashed": None,
            "confidence": "unavailable",
            "reason": "adapter progress method not implemented",
        }

    def detect_stuck(self) -> Dict[str, Any]:
        if self.adapter is not None and self._has_method("detect_stuck"):
            return self.adapter.detect_stuck()
        return {
            "stuck": None,
            "confidence": "unavailable",
            "reason": "adapter stuck method not implemented",
        }

    def _has_method(self, method_name: str) -> bool:
        return self.adapter is not None and callable(getattr(self.adapter, method_name, None))

    def _call_optional(self, method_name: str, default: Any) -> Any:
        if self._has_method(method_name):
            return getattr(self.adapter, method_name)()
        return default

    def _require_connected(self) -> None:
        if not self.connected or self.adapter is None:
            raise RuntimeError("windows_tminterface backend is not connected.")


class WindowsScreenKeyboardBackend:
    """Windows fallback using Win32 window lookup, screenshots, and keyboard input.

    This backend is practical but intentionally conservative. It does not use
    TMNF telemetry. Progress and stuck state are inferred from frame deltas until
    checkpoint/OCR or a better Windows signal is verified.

    Keyboard injection uses Win32 SendInput with hardware scan codes by default.
    Set ``keyboard.method: keybd_event`` to use the experimental legacy fallback
    (the older keybd_event API) if SendInput proves unreliable on a given host.
    """

    name = "windows_screen_keyboard"

    def __init__(self, config: Optional[Dict[str, Any]] = None) -> None:
        self.config = config or {}
        self.connected = False
        self.last_action: Optional[Action] = None
        self.last_action_result: Dict[str, Any] = {"applied": False, "reason": "no action yet"}
        self.last_reset_result: Dict[str, Any] = {"triggered": False, "mode": "not requested"}
        self.last_io_error: Optional[str] = None
        self.window_info: Optional[Dict[str, Any]] = None
        self.last_frame_sample: Any = None
        self.last_frame_delta: Optional[float] = None
        self.last_progress_changed: Optional[bool] = None
        self.runtime_state: Dict[str, Any] = {
            "ticks": 0,
            "checkpoint": 0,
            "progress": 0.0,
            "progress_events": 0,
            "stuck": False,
            "crashed": False,
            "finished": False,
            "started_at": None,
            "last_progress_at": None,
            "backend": self.name,
            "observation_confidence": "low",
        }

    def connect(self) -> Dict[str, Any]:
        if not _is_windows():
            return {
                "status": "unsupported_platform",
                "backend": self.name,
                "platform": platform.platform(),
                "required_platform": "Windows",
            }

        now = time.time()
        self.connected = True
        self.runtime_state.update(
            {
                "started_at": now,
                "last_progress_at": now,
                "backend": self.name,
            }
        )
        self.window_info = self._detect_game_window()
        return {
            "status": "connected",
            "backend": self.name,
            "window_found": self.window_info is not None,
            "window": self.window_info,
            "capabilities": {
                "telemetry": False,
                "screen_capture": "Pillow ImageGrab over Win32 window rect",
                "keyboard_output": bool(self.config.get("keyboard", {}).get("enabled", False)),
                "gamepad_output": "TODO: requires a verified virtual gamepad driver/library",
            },
            "verified": False,
        }

    def disconnect(self) -> None:
        self.connected = False

    def reset_attempt(self, attempt: int) -> None:
        self._require_connected()
        now = time.time()
        self.runtime_state.update(
            {
                "ticks": 0,
                "checkpoint": 0,
                "progress": 0.0,
                "progress_events": 0,
                "stuck": False,
                "crashed": False,
                "finished": False,
                "last_progress_at": now,
                "started_at": now,
                "attempt": attempt,
            }
        )
        self.last_action = None
        self.last_frame_sample = None
        self.last_frame_delta = None
        self.last_progress_changed = None

        reset_config = self.config.get("reset", {})
        if not reset_config.get("enabled", False):
            self.last_reset_result = {
                "triggered": False,
                "mode": "manual_required",
                "reason": "No verified TMNF reset input is configured.",
            }
            return

        virtual_keys = [int(code) for code in reset_config.get("virtual_keys", [])]
        if not virtual_keys:
            self.last_reset_result = {
                "triggered": False,
                "mode": "manual_required",
                "reason": "reset.enabled is true but reset.virtual_keys is empty.",
            }
            return

        result = self._tap_virtual_keys(virtual_keys, purpose="reset")
        self.last_reset_result = {
            "triggered": bool(result.get("applied")),
            "mode": "keyboard",
            **result,
        }

    def capture_observation(self) -> Observation:
        self._require_connected()
        self.runtime_state["ticks"] += 1
        self.window_info = self._detect_game_window()
        screen_stats = self._capture_screen_stats()
        progress_stats = self.detect_progress()
        stuck_stats = self.detect_stuck()
        return {
            "tick": self.runtime_state["ticks"],
            "checkpoint": self.runtime_state["checkpoint"],
            "progress": self.runtime_state["progress"],
            "stuck": self.runtime_state["stuck"],
            "crashed": self.runtime_state["crashed"],
            "finished": self.runtime_state["finished"],
            "backend": self.name,
            "source": "windows_screen_keyboard",
            "observation_confidence": self.runtime_state["observation_confidence"],
            "window_found": self.window_info is not None,
            "window": self.window_info,
            "screen": screen_stats,
            "progress_signal": progress_stats,
            "stuck_signal": stuck_stats,
            "last_action": self.last_action,
            "last_action_result": self.last_action_result,
            "last_reset_result": self.last_reset_result,
            "last_io_error": self.last_io_error,
        }

    def send_action(self, action: Action) -> None:
        self.apply_action(action)

    def apply_action(self, action: Action) -> Dict[str, Any]:
        self._require_connected()
        self.last_action = dict(action)
        input_config = self.config.get("input", {})
        device = input_config.get("device", "keyboard")
        if device == "gamepad":
            self.last_action_result = {
                "applied": False,
                "reason": "gamepad injection is a TODO until a virtual gamepad stack is verified on Windows.",
            }
            return self.last_action_result
        if not self.config.get("keyboard", {}).get("enabled", False):
            self.last_action_result = {"applied": False, "reason": "keyboard.enabled is false"}
            return self.last_action_result

        virtual_keys = self._action_to_virtual_keys(action)
        if not virtual_keys:
            self.last_action_result = {"applied": False, "reason": "action does not request a key tap"}
            return self.last_action_result
        self.last_action_result = self._tap_virtual_keys(virtual_keys, purpose="action")
        return self.last_action_result

    def detect_progress(self) -> Dict[str, Any]:
        return {
            "progress": self.runtime_state["progress"],
            "progress_events": self.runtime_state["progress_events"],
            "frame_delta": self.last_frame_delta,
            "changed": self.last_progress_changed,
            "confidence": "visual_heuristic_unverified",
        }

    def detect_stuck(self) -> Dict[str, Any]:
        now = time.time()
        last_progress_at = self.runtime_state.get("last_progress_at") or self.runtime_state.get("started_at") or now
        seconds_since_progress = max(0.0, now - float(last_progress_at))
        stuck_after_seconds = float(self.config.get("progress", {}).get("stuck_after_seconds", 4.0))
        throttle = _clamp((self.last_action or {}).get("throttle", 0.0))
        is_trying_to_drive = throttle > float(self.config.get("progress", {}).get("drive_threshold", 0.05))
        self.runtime_state["stuck"] = bool(is_trying_to_drive and seconds_since_progress >= stuck_after_seconds)
        return {
            "stuck": self.runtime_state["stuck"],
            "seconds_since_progress": seconds_since_progress,
            "threshold_seconds": stuck_after_seconds,
            "confidence": "visual_heuristic_unverified",
        }

    def infer_progress(self) -> Dict[str, Any]:
        return {
            "checkpoint": self.runtime_state["checkpoint"],
            "progress": self.runtime_state["progress"],
            "progress_events": self.runtime_state["progress_events"],
            "stuck": self.runtime_state["stuck"],
            "crashed": self.runtime_state["crashed"],
            "finished": self.runtime_state["finished"],
            "confidence": "visual_heuristic_unverified",
        }

    def _action_to_virtual_keys(self, action: Action) -> list[int]:
        keyboard_config = self.config.get("keyboard", {})
        virtual_keys = keyboard_config.get(
            "virtual_keys",
            {"throttle": 0x26, "brake": 0x28, "left": 0x25, "right": 0x27},
        )
        steer_deadzone = float(keyboard_config.get("steer_deadzone", 0.05))
        codes: list[int] = []
        if _clamp(action.get("throttle", 0.0)) > 0.05:
            codes.append(int(virtual_keys["throttle"]))
        if _clamp(action.get("brake", 0.0)) > 0.05:
            codes.append(int(virtual_keys["brake"]))
        steer = float(action.get("steer", 0.0) or 0.0)
        if steer < -steer_deadzone:
            codes.append(int(virtual_keys["left"]))
        elif steer > steer_deadzone:
            codes.append(int(virtual_keys["right"]))
        return codes

    def _detect_game_window(self) -> Optional[Dict[str, Any]]:
        if not _is_windows():
            return None
        keywords = self._window_keywords()
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        windows: list[Dict[str, Any]] = []

        class RECT(ctypes.Structure):
            _fields_ = [
                ("left", ctypes.c_long),
                ("top", ctypes.c_long),
                ("right", ctypes.c_long),
                ("bottom", ctypes.c_long),
            ]

        enum_proc_type = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

        def enum_proc(hwnd: int, lparam: int) -> bool:
            if not user32.IsWindowVisible(hwnd):
                return True
            length = user32.GetWindowTextLengthW(hwnd)
            if length <= 0:
                return True
            title_buffer = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, title_buffer, length + 1)
            title = title_buffer.value
            if not any(keyword in title.lower() for keyword in keywords):
                return True
            rect = RECT()
            if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
                return True
            width = int(rect.right - rect.left)
            height = int(rect.bottom - rect.top)
            if width <= 0 or height <= 0:
                return True
            windows.append(
                {
                    "hwnd": int(hwnd),
                    "title": title,
                    "bbox": [int(rect.left), int(rect.top), width, height],
                }
            )
            return False

        user32.EnumWindows(enum_proc_type(enum_proc), 0)
        return windows[0] if windows else None

    def _window_keywords(self) -> list[str]:
        window_config = self.config.get("window", {})
        keywords = [str(item).lower() for item in window_config.get("title_keywords", [])]
        return keywords or ["trackmania nations forever", "tmnf", "nations forever", "tmforever"]

    def _foreground_hwnd(self) -> Optional[int]:
        """Return the HWND that currently owns the foreground, or None."""
        if not _is_windows():
            return None
        try:
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            user32.GetForegroundWindow.restype = wintypes.HWND
            fg = user32.GetForegroundWindow()
        except OSError:
            return None
        return int(fg) if fg else 0

    def _window_has_focus(self) -> Optional[bool]:
        """True/False if we can compare, None if the window is unknown."""
        if self.window_info is None:
            return None
        fg = self._foreground_hwnd()
        if fg is None:
            return None
        return fg == int(self.window_info["hwnd"])

    def _focus_game_window(self) -> Dict[str, Any]:
        if self.window_info is None:
            return {"focused": False, "reason": "game window not found"}
        hwnd = int(self.window_info["hwnd"])
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.GetForegroundWindow.restype = wintypes.HWND
        user32.GetWindowThreadProcessId.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.DWORD))
        user32.GetWindowThreadProcessId.restype = wintypes.DWORD
        user32.SystemParametersInfoW.argtypes = (
            wintypes.UINT,
            wintypes.UINT,
            ctypes.c_void_p,
            wintypes.UINT,
        )
        user32.SystemParametersInfoW.restype = wintypes.BOOL

        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, 9)  # SW_RESTORE: un-minimize without resizing

        # Windows only honors SetForegroundWindow from the current foreground
        # process. Three documented workarounds are combined here:
        #   1. zero the foreground-lock timeout (SPI_SETFOREGROUNDLOCKTIMEOUT),
        #   2. tap ALT, which clears the "no steal foreground" flag, and
        #   3. attach our input queue to the foreground thread.
        spi_get = 0x2000  # SPI_GETFOREGROUNDLOCKTIMEOUT
        spi_set = 0x2001  # SPI_SETFOREGROUNDLOCKTIMEOUT
        spif_sendchange = 0x2
        prev_timeout = wintypes.DWORD(0)
        user32.SystemParametersInfoW(spi_get, 0, ctypes.byref(prev_timeout), 0)
        user32.SystemParametersInfoW(spi_set, 0, ctypes.c_void_p(0), spif_sendchange)

        alt_user32 = _win_user32()
        _win_send_key(alt_user32, 0x12, key_up=False)  # VK_MENU (ALT) down
        _win_send_key(alt_user32, 0x12, key_up=True)   # VK_MENU (ALT) up

        fg_hwnd = user32.GetForegroundWindow()
        target_thread = int(user32.GetWindowThreadProcessId(hwnd, None))
        fg_thread = int(user32.GetWindowThreadProcessId(fg_hwnd, None)) if fg_hwnd else 0
        attached = False
        if fg_thread and fg_thread != target_thread:
            attached = bool(user32.AttachThreadInput(fg_thread, target_thread, True))
        try:
            user32.BringWindowToTop(hwnd)
            user32.SetForegroundWindow(hwnd)
            user32.SetFocus(hwnd)
        finally:
            if attached:
                user32.AttachThreadInput(fg_thread, target_thread, False)

        # Restore the previous foreground-lock timeout.
        user32.SystemParametersInfoW(
            spi_set, 0, ctypes.c_void_p(int(prev_timeout.value)), spif_sendchange
        )

        focus_delay = float(self.config.get("keyboard", {}).get("focus_delay_seconds", 0.10))
        time.sleep(focus_delay)
        fg_after = int(user32.GetForegroundWindow() or 0)
        if fg_after == hwnd:
            return {
                "focused": True,
                "foreground_hwnd": fg_after,
                "attached_thread_input": attached,
                "method": "setforegroundwindow",
            }

        # Fallback: a minimize -> restore cycle. The OS itself activates a window
        # restored from the minimized state, which reliably defeats the
        # foreground lock when SetForegroundWindow alone is blocked.
        if self.config.get("keyboard", {}).get("allow_minimize_restore_focus", True):
            user32.ShowWindow(hwnd, 6)  # SW_MINIMIZE
            time.sleep(focus_delay)
            user32.ShowWindow(hwnd, 9)  # SW_RESTORE
            time.sleep(focus_delay)
            fg_after = int(user32.GetForegroundWindow() or 0)
            if fg_after == hwnd:
                return {
                    "focused": True,
                    "foreground_hwnd": fg_after,
                    "attached_thread_input": attached,
                    "method": "minimize_restore",
                }

        return {
            "focused": False,
            "reason": "TMNF did not become the foreground window (SetForegroundWindow blocked by Windows)",
            "foreground_hwnd": fg_after,
            "target_hwnd": hwnd,
            "attached_thread_input": attached,
        }

    def _tap_virtual_keys(self, virtual_keys: list[int], purpose: str) -> Dict[str, Any]:
        """Tap each configured key (down, hold, up) and report full diagnostics.

        The returned dict always carries ``applied``/``purpose``/``virtual_keys``
        for callers, plus ``focus`` state and a per-event ``events`` log holding
        key name, vk, scan code, SendInput return value and GetLastError().
        """
        if not _is_windows():
            return {"applied": False, "reason": "not running on Windows", "purpose": purpose}

        keyboard_config = self.config.get("keyboard", {})
        focus_state: Dict[str, Any] = {
            "required": bool(keyboard_config.get("focus_before_input", True)),
            "focused": None,
        }

        if keyboard_config.get("require_window", True):
            self.window_info = self._detect_game_window()
            if self.window_info is None:
                return {
                    "applied": False,
                    "reason": "game window not found",
                    "purpose": purpose,
                    "window_found": False,
                    "focus": focus_state,
                }

        if focus_state["required"]:
            focus_result = self._focus_game_window()
            focus_state.update(focus_result)
            focus_state["focused"] = bool(focus_result.get("focused"))
            if not focus_state["focused"]:
                return {
                    "applied": False,
                    "reason": focus_result.get("reason", "focus failed"),
                    "purpose": purpose,
                    "window_found": self.window_info is not None,
                    "focus": focus_state,
                }
        else:
            focus_state["focused"] = self._window_has_focus()

        method = str(keyboard_config.get("method", "sendinput"))
        use_scancode = bool(keyboard_config.get("use_scancode", True))
        hold = float(keyboard_config.get("tap_delay_seconds", 0.04))
        user32 = _win_user32()

        events: list[Dict[str, Any]] = []
        applied = True
        fail_reason: Optional[str] = None
        for virtual_key in virtual_keys:
            vk = int(virtual_key)
            down = _win_send_key(user32, vk, key_up=False, use_scancode=use_scancode, method=method)
            events.append(down)
            if not down["ok"]:
                applied = False
                fail_reason = (
                    f"key down failed for {vk} ({down['name']}): method={method} "
                    f"return={down.get('sendinput_return')} GetLastError={down.get('last_error')}"
                )
                break
            time.sleep(hold)
            up = _win_send_key(user32, vk, key_up=True, use_scancode=use_scancode, method=method)
            events.append(up)
            if not up["ok"]:
                applied = False
                fail_reason = (
                    f"key up failed for {vk} ({up['name']}): method={method} "
                    f"return={up.get('sendinput_return')} GetLastError={up.get('last_error')}"
                )
                break

        result: Dict[str, Any] = {
            "applied": applied,
            "purpose": purpose,
            "virtual_keys": [int(v) for v in virtual_keys],
            "window_found": self.window_info is not None,
            "focus": focus_state,
            "method": method,
            "use_scancode": use_scancode,
            "events": events,
        }
        if not applied:
            result["reason"] = fail_reason
        return result

    def _capture_screen_stats(self) -> Dict[str, Any]:
        screen_config = self.config.get("screen_capture", {})
        if not screen_config.get("enabled", True):
            return {"available": False, "reason": "disabled"}
        if self.window_info is None and screen_config.get("require_window", True):
            return {"available": False, "reason": "game window not found"}

        try:
            from PIL import ImageGrab
            import numpy as np
        except ImportError as exc:
            self.last_io_error = f"screen capture dependency missing: {exc}"
            return {"available": False, "reason": self.last_io_error}

        bbox = screen_config.get("bbox")
        if bbox is None and self.window_info is not None:
            x, y, width, height = self.window_info["bbox"]
            bbox = [x, y, x + width, y + height]
        try:
            image = ImageGrab.grab(bbox=tuple(bbox) if bbox else None)
            sample_size = tuple(screen_config.get("sample_size", [64, 36]))
            sample = image.resize(sample_size)
            pixels = np.asarray(sample.convert("L"), dtype=np.float32)
        except Exception as exc:  # pragma: no cover - host permission dependent
            self.last_io_error = f"screen capture failed: {exc}"
            return {"available": False, "reason": self.last_io_error}

        self._update_visual_progress(pixels)

        debug_path = None
        if screen_config.get("save_debug_frame", False):
            debug_dir = Path(screen_config.get("debug_dir", "logs/live_probe"))
            debug_dir.mkdir(parents=True, exist_ok=True)
            debug_path = debug_dir / "latest_windows_window.png"
            image.save(debug_path)

        return {
            "available": True,
            "width": image.width,
            "height": image.height,
            "mean_brightness": float(pixels.mean()),
            "frame_delta": self.last_frame_delta,
            "changed": self.last_progress_changed,
            "debug_path": str(debug_path) if debug_path else None,
        }

    def _update_visual_progress(self, pixels: Any) -> None:
        if self.last_frame_sample is not None:
            import numpy as np

            self.last_frame_delta = float(np.abs(pixels - self.last_frame_sample).mean())
            threshold = float(self.config.get("progress", {}).get("frame_delta_threshold", 2.0))
            self.last_progress_changed = self.last_frame_delta >= threshold
            if self.last_progress_changed:
                self.runtime_state["progress_events"] += 1
                self.runtime_state["progress"] = min(
                    1.0,
                    float(self.runtime_state["progress"])
                    + float(self.config.get("progress", {}).get("event_progress_increment", 0.01)),
                )
                self.runtime_state["last_progress_at"] = time.time()
        self.last_frame_sample = pixels

    def _require_connected(self) -> None:
        if not self.connected:
            raise RuntimeError("windows_screen_keyboard backend is not connected.")


class MacOSProbeBackend:
    """Optional macOS local probe, not the production runtime backend."""

    name = "macos_probe"

    def __init__(self, config: Optional[Dict[str, Any]] = None) -> None:
        self.config = config or {}
        self.connected = False
        self.last_action: Optional[Action] = None
        self.last_io_error: Optional[str] = None
        self.window_info: Optional[Dict[str, Any]] = None
        self.last_frame_sample: Any = None
        self.last_frame_delta: Optional[float] = None
        self.last_progress_changed: Optional[bool] = None
        self.last_action_result: Dict[str, Any] = {"applied": False, "reason": "no action yet"}
        self.last_reset_result: Dict[str, Any] = {"triggered": False, "mode": "not requested"}
        self.runtime_state: Dict[str, Any] = {
            "ticks": 0,
            "checkpoint": 0,
            "progress": 0.0,
            "progress_events": 0,
            "stuck": False,
            "crashed": False,
            "finished": False,
            "started_at": None,
            "last_progress_at": None,
            "backend": self.name,
            "observation_confidence": "low",
        }

    def connect(self) -> Dict[str, Any]:
        if not _is_macos():
            return {
                "status": "unsupported_platform",
                "backend": self.name,
                "platform": platform.platform(),
                "required_platform": "macOS",
            }
        now = time.time()
        self.connected = True
        self.runtime_state.update(
            {
                "started_at": now,
                "last_progress_at": now,
                "backend": self.name,
            }
        )
        self.window_info = self._detect_game_window()
        return {
            "status": "connected",
            "backend": self.name,
            "window_found": self.window_info is not None,
            "window": self.window_info,
            "capabilities": {
                "telemetry": False,
                "screen_capture": "Pillow ImageGrab over macOS window rect",
                "keyboard_output": bool(self.config.get("keyboard", {}).get("enabled", False)),
            },
            "note": "macos_probe is for local development only; Windows is the production target.",
            "verified": False,
        }

    def disconnect(self) -> None:
        self.connected = False

    def reset_attempt(self, attempt: int) -> None:
        self._require_connected()
        now = time.time()
        self.runtime_state.update(
            {
                "ticks": 0,
                "checkpoint": 0,
                "progress": 0.0,
                "progress_events": 0,
                "stuck": False,
                "crashed": False,
                "finished": False,
                "last_progress_at": now,
                "started_at": now,
                "attempt": attempt,
            }
        )
        self.last_action = None
        self.last_frame_sample = None
        self.last_frame_delta = None
        self.last_progress_changed = None
        reset_config = self.config.get("reset", {})
        if not reset_config.get("enabled", False):
            self.last_reset_result = {
                "triggered": False,
                "mode": "manual_required",
                "reason": "No confirmed TMNF reset key is configured for the macOS probe.",
            }
            return

        key_codes = [int(code) for code in reset_config.get("key_codes", [])]
        if not key_codes:
            self.last_reset_result = {
                "triggered": False,
                "mode": "manual_required",
                "reason": "reset.enabled is true but reset.key_codes is empty.",
            }
            return

        result = self._tap_key_codes(key_codes, purpose="reset")
        self.last_reset_result = {
            "triggered": bool(result.get("applied")),
            "mode": "keyboard",
            **result,
        }

    def capture_observation(self) -> Observation:
        self._require_connected()
        self.runtime_state["ticks"] += 1
        self.window_info = self._detect_game_window()
        screen_stats = self._capture_screen_stats()
        progress_stats = self.detect_progress()
        stuck_stats = self.detect_stuck()
        return {
            "tick": self.runtime_state["ticks"],
            "checkpoint": self.runtime_state["checkpoint"],
            "progress": self.runtime_state["progress"],
            "stuck": self.runtime_state["stuck"],
            "crashed": self.runtime_state["crashed"],
            "finished": self.runtime_state["finished"],
            "backend": self.name,
            "source": "macos_probe",
            "observation_confidence": self.runtime_state["observation_confidence"],
            "window_found": self.window_info is not None,
            "window": self.window_info,
            "screen": screen_stats,
            "progress_signal": progress_stats,
            "stuck_signal": stuck_stats,
            "last_action": self.last_action,
            "last_action_result": self.last_action_result,
            "last_reset_result": self.last_reset_result,
            "last_io_error": self.last_io_error,
        }

    def send_action(self, action: Action) -> None:
        self.apply_action(action)

    def apply_action(self, action: Action) -> Dict[str, Any]:
        self._require_connected()
        self.last_action = dict(action)
        keyboard_config = self.config.get("keyboard", {})
        if not keyboard_config.get("enabled", False):
            self.last_action_result = {"applied": False, "reason": "keyboard.enabled is false"}
            return self.last_action_result

        key_codes = self._action_to_key_codes(action)
        if not key_codes:
            self.last_action_result = {"applied": False, "reason": "action does not request a key tap"}
            return self.last_action_result

        self.last_action_result = self._tap_key_codes(key_codes, purpose="action")
        return self.last_action_result

    def detect_progress(self) -> Dict[str, Any]:
        return {
            "progress": self.runtime_state["progress"],
            "progress_events": self.runtime_state["progress_events"],
            "frame_delta": self.last_frame_delta,
            "changed": self.last_progress_changed,
            "confidence": "visual_heuristic_unverified",
        }

    def detect_stuck(self) -> Dict[str, Any]:
        now = time.time()
        last_progress_at = self.runtime_state.get("last_progress_at") or self.runtime_state.get("started_at") or now
        seconds_since_progress = max(0.0, now - float(last_progress_at))
        stuck_after_seconds = float(self.config.get("progress", {}).get("stuck_after_seconds", 4.0))
        throttle = _clamp((self.last_action or {}).get("throttle", 0.0))
        is_trying_to_drive = throttle > float(self.config.get("progress", {}).get("drive_threshold", 0.05))
        self.runtime_state["stuck"] = bool(is_trying_to_drive and seconds_since_progress >= stuck_after_seconds)
        return {
            "stuck": self.runtime_state["stuck"],
            "seconds_since_progress": seconds_since_progress,
            "threshold_seconds": stuck_after_seconds,
            "confidence": "visual_heuristic_unverified",
        }

    def infer_progress(self) -> Dict[str, Any]:
        return {
            "checkpoint": self.runtime_state["checkpoint"],
            "progress": self.runtime_state["progress"],
            "progress_events": self.runtime_state["progress_events"],
            "stuck": self.runtime_state["stuck"],
            "crashed": self.runtime_state["crashed"],
            "finished": self.runtime_state["finished"],
            "confidence": "visual_heuristic_unverified",
        }

    def _action_to_key_codes(self, action: Action) -> list[int]:
        keyboard_config = self.config.get("keyboard", {})
        key_codes = keyboard_config.get(
            "key_codes",
            {"throttle": 126, "brake": 125, "left": 123, "right": 124},
        )
        steer_deadzone = float(keyboard_config.get("steer_deadzone", 0.05))
        codes: list[int] = []
        if _clamp(action.get("throttle", 0.0)) > 0.05:
            codes.append(int(key_codes["throttle"]))
        if _clamp(action.get("brake", 0.0)) > 0.05:
            codes.append(int(key_codes["brake"]))
        steer = float(action.get("steer", 0.0) or 0.0)
        if steer < -steer_deadzone:
            codes.append(int(key_codes["left"]))
        elif steer > steer_deadzone:
            codes.append(int(key_codes["right"]))
        return codes

    def _tap_key_codes(self, key_codes: list[int], purpose: str) -> Dict[str, Any]:
        keyboard_config = self.config.get("keyboard", {})
        if keyboard_config.get("require_window", True):
            self.window_info = self._detect_game_window()
            if self.window_info is None:
                return {"applied": False, "reason": "game window not found", "purpose": purpose}

        if keyboard_config.get("focus_before_input", True):
            focus_result = self._focus_game_window()
            if not focus_result.get("focused"):
                return {"applied": False, "reason": focus_result.get("reason"), "purpose": purpose}

        delay = float(keyboard_config.get("tap_delay_seconds", 0.04))
        lines = ['tell application "System Events"']
        for code in key_codes:
            lines.append(f"key code {int(code)}")
            lines.append(f"delay {delay:.3f}")
        lines.append("end tell")
        result = self._run_osascript("\n".join(lines))
        if result.get("ok"):
            return {"applied": True, "key_codes": key_codes, "purpose": purpose}
        return {
            "applied": False,
            "reason": result.get("error", "osascript key injection failed"),
            "purpose": purpose,
        }

    def _focus_game_window(self) -> Dict[str, Any]:
        if self.window_info is None:
            return {"focused": False, "reason": "game window not found"}
        app_name = str(self.window_info.get("app_name", "")).replace('"', '\\"')
        if not app_name:
            return {"focused": False, "reason": "window app name unavailable"}

        script = f'tell application "{app_name}" to activate'
        result = self._run_osascript(script)
        if result.get("ok"):
            time.sleep(float(self.config.get("keyboard", {}).get("focus_delay_seconds", 0.15)))
            return {"focused": True}
        return {"focused": False, "reason": result.get("error", "focus failed")}

    def _detect_game_window(self) -> Optional[Dict[str, Any]]:
        if not _is_macos():
            return None
        keywords = self._window_keywords()
        script = """
tell application "System Events"
    set output to ""
    repeat with proc in (application processes whose visible is true)
        set procName to name of proc as text
        repeat with win in windows of proc
            try
                set winName to name of win as text
                set winPosition to position of win
                set winSize to size of win
                set output to output & procName & tab & winName & tab & (item 1 of winPosition) & tab & (item 2 of winPosition) & tab & (item 1 of winSize) & tab & (item 2 of winSize) & linefeed
            end try
        end repeat
    end repeat
    return output
end tell
"""
        result = self._run_osascript(script)
        if not result.get("ok"):
            self.last_io_error = result.get("error")
            return None

        for line in str(result.get("stdout", "")).splitlines():
            parts = line.split("\t")
            if len(parts) != 6:
                continue
            app_name, title, x_text, y_text, width_text, height_text = parts
            haystack = f"{app_name} {title}".lower()
            if not any(keyword in haystack for keyword in keywords):
                continue
            try:
                x = int(float(x_text))
                y = int(float(y_text))
                width = int(float(width_text))
                height = int(float(height_text))
            except ValueError:
                continue
            if width <= 0 or height <= 0:
                continue
            return {
                "app_name": app_name,
                "title": title,
                "bbox": [x, y, width, height],
            }
        return None

    def _window_keywords(self) -> list[str]:
        window_config = self.config.get("window", {})
        keywords = [str(item).lower() for item in window_config.get("title_keywords", [])]
        return keywords or ["trackmania nations forever", "tmnf", "nations forever", "tmforever"]

    def _run_osascript(self, script: str) -> Dict[str, Any]:
        try:
            result = subprocess.run(
                ["osascript", "-e", script],
                capture_output=True,
                check=False,
                text=True,
                timeout=float(self.config.get("osascript_timeout_seconds", 3.0)),
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return {"ok": False, "error": str(exc)}

        if result.returncode != 0:
            error = result.stderr.strip() or result.stdout.strip() or f"osascript exited {result.returncode}"
            return {"ok": False, "error": error}
        return {"ok": True, "stdout": result.stdout.strip()}

    def _capture_screen_stats(self) -> Dict[str, Any]:
        screen_config = self.config.get("screen_capture", {})
        if not screen_config.get("enabled", True):
            return {"available": False, "reason": "disabled"}
        if self.window_info is None and screen_config.get("require_window", True):
            return {"available": False, "reason": "game window not found"}

        try:
            from PIL import ImageGrab
            import numpy as np
        except ImportError as exc:
            self.last_io_error = f"screen capture dependency missing: {exc}"
            return {"available": False, "reason": self.last_io_error}

        bbox = screen_config.get("bbox")
        if bbox is None and self.window_info is not None:
            x, y, width, height = self.window_info["bbox"]
            bbox = [x, y, x + width, y + height]
        try:
            image = ImageGrab.grab(bbox=tuple(bbox) if bbox else None)
            sample_size = tuple(screen_config.get("sample_size", [64, 36]))
            sample = image.resize(sample_size)
            pixels = np.asarray(sample.convert("L"), dtype=np.float32)
        except Exception as exc:  # pragma: no cover - host permission dependent
            self.last_io_error = f"screen capture failed: {exc}"
            return {"available": False, "reason": self.last_io_error}

        if self.last_frame_sample is not None:
            self.last_frame_delta = float(np.abs(pixels - self.last_frame_sample).mean())
            threshold = float(self.config.get("progress", {}).get("frame_delta_threshold", 2.0))
            self.last_progress_changed = self.last_frame_delta >= threshold
            if self.last_progress_changed:
                self.runtime_state["progress_events"] += 1
                self.runtime_state["progress"] = min(
                    1.0,
                    float(self.runtime_state["progress"])
                    + float(self.config.get("progress", {}).get("event_progress_increment", 0.01)),
                )
                self.runtime_state["last_progress_at"] = time.time()
        self.last_frame_sample = pixels

        debug_path = None
        if screen_config.get("save_debug_frame", False):
            debug_dir = Path(screen_config.get("debug_dir", "logs/live_probe"))
            debug_dir.mkdir(parents=True, exist_ok=True)
            debug_path = debug_dir / "latest_macos_window.png"
            image.save(debug_path)

        return {
            "available": True,
            "width": image.width,
            "height": image.height,
            "mean_brightness": float(pixels.mean()),
            "frame_delta": self.last_frame_delta,
            "changed": self.last_progress_changed,
            "debug_path": str(debug_path) if debug_path else None,
        }

    def _require_connected(self) -> None:
        if not self.connected:
            raise RuntimeError("macos_probe backend is not connected.")


class TrackmaniaEnvWrapper:
    """Backend-agnostic wrapper used by training and inference code."""

    def __init__(self, config: Optional[Dict[str, Any]] = None) -> None:
        self.config = config or {}
        self.backend_name = str(self.config.get("backend", "dry_run"))
        self.backend = self._build_backend(self.backend_name)

    @property
    def runtime_state(self) -> Dict[str, Any]:
        return self.backend.runtime_state

    def connect(self) -> Dict[str, Any]:
        return self.backend.connect()

    def disconnect(self) -> None:
        self.backend.disconnect()

    def reset_attempt(self, attempt: int) -> None:
        self.backend.reset_attempt(attempt)

    def capture_observation(self) -> Observation:
        return self.backend.capture_observation()

    def send_action(self, action: Action) -> None:
        self.backend.send_action(action)

    def step(self, action: Action) -> Dict[str, Any]:
        self.send_action(action)
        observation = self.capture_observation()
        return {
            "observation": observation,
            "action": action,
            "timestamp": time.time(),
        }

    def infer_progress(self) -> Dict[str, Any]:
        return self.backend.infer_progress()

    def save_state(self, path: str) -> None:
        output_path = Path(path)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        with output_path.open("w", encoding="utf-8") as handle:
            json.dump(self.runtime_state, handle, indent=2)

    def load_state(self, path: str) -> None:
        input_path = Path(path)
        if not input_path.exists():
            return
        with input_path.open("r", encoding="utf-8") as handle:
            self.runtime_state.update(json.load(handle))

    def _build_backend(self, backend_name: str) -> GameBackend:
        backend_config = self._backend_config(backend_name)
        if backend_name == "dry_run":
            return DryRunBackend(config=backend_config)
        if backend_name == "windows_tminterface":
            return WindowsTMInterfaceBackend(config=backend_config)
        if backend_name == "windows_screen_keyboard":
            return WindowsScreenKeyboardBackend(config=backend_config)
        if backend_name == "macos_probe":
            return MacOSProbeBackend(config=backend_config)
        raise ValueError(f"Unsupported backend: {backend_name}")

    def _backend_config(self, backend_name: str) -> Dict[str, Any]:
        backends = self.config.get("backends", {})
        if backend_name in backends:
            return backends[backend_name]
        if backend_name in self.config:
            return self.config[backend_name]
        return {}
