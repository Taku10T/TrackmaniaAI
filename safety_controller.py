"""Safety logic that reduces speed in uncertain or risky areas."""

from __future__ import annotations

from typing import Any, Dict


class SafetyController:
    """Adjust actions to reduce risk when the policy is uncertain."""

    def __init__(self, config: Dict[str, Any] | None = None) -> None:
        self.config = config or {}

    def adjust(self, action: Dict[str, Any], features: Dict[str, Any], attempt: int = 1) -> Dict[str, Any]:
        risk = float(features.get("risk_score", 0.0))
        if risk > 0.5:
            action = dict(action)
            action["throttle"] = max(0.0, float(action.get("throttle", 0.0)) - 0.1)
            action["brake"] = max(float(action.get("brake", 0.0)), 0.2)
        if attempt > 1 and risk > 0.3:
            action = dict(action)
            action["throttle"] = max(0.0, float(action.get("throttle", 0.0)) - 0.05)
        return action
