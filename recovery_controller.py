"""Recovery logic for stuck or crashed states."""

from __future__ import annotations

from typing import Any, Dict


class RecoveryController:
    """Create conservative recovery actions when progress stalls."""

    def __init__(self) -> None:
        self.recovery_count = 0

    def recover(self, features: Dict[str, Any], action: Dict[str, Any]) -> Dict[str, Any]:
        if not features.get("stuck") and not features.get("crashed"):
            return action

        self.recovery_count += 1
        return {
            "throttle": 0.0,
            "steer": -0.25 if self.recovery_count % 2 else 0.25,
            "brake": 0.9,
            "recover": True,
        }
