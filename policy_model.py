"""A minimal policy model for the initial, testable implementation.

This is a heuristic policy rather than a learned policy because the repository
begins without real training data. The model exposes the same interface a
training script can later replace with a learned model.
"""

from __future__ import annotations

from typing import Any, Dict


class HeuristicPolicyModel:
    """Create a simple action from encoded features."""

    def __init__(self, config: Dict[str, Any] | None = None) -> None:
        self.config = config or {}
        self.training_complete = False

    def act(self, features: Dict[str, Any], attempt: int = 1) -> Dict[str, Any]:
        risk = float(features.get("risk_score", 0.0))
        progress = float(features.get("progress", 0.0))
        stuck = bool(features.get("stuck", False))
        crashed = bool(features.get("crashed", False))

        if attempt == 1:
            speed = 0.30
            steer = 0.05
        elif attempt == 2:
            speed = max(0.25, 0.45 - risk * 0.15)
            steer = 0.03 if risk > 0.4 else 0.05
        else:
            speed = max(0.25, 0.35 - risk * 0.08)
            steer = 0.02 if risk > 0.3 else 0.04

        if stuck or crashed:
            return {
                "throttle": 0.0,
                "steer": -0.2 if progress < 0.5 else 0.2,
                "brake": 0.8,
                "recover": True,
            }

        return {
            "throttle": speed,
            "steer": steer,
            "brake": 0.0,
            "recover": False,
        }
