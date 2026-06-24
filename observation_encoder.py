"""Observation encoding utilities.

The initial implementation keeps the encoding simple and deterministic so that
training and inference logic can be tested without assuming game telemetry.
"""

from __future__ import annotations

from typing import Any, Dict, Optional


class ObservationEncoder:
    """Convert raw observations into a compact policy input."""

    def __init__(self) -> None:
        self.last_features: Optional[Dict[str, Any]] = None

    def encode(self, observation: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        if not observation:
            observation = {}

        progress = float(observation.get("progress", 0.0))
        checkpoint = int(observation.get("checkpoint", 0))
        stuck = bool(observation.get("stuck", False))
        crashed = bool(observation.get("crashed", False))

        features = {
            "progress": progress,
            "checkpoint": checkpoint,
            "stuck": stuck,
            "crashed": crashed,
            "risk_score": self._estimate_risk(progress, checkpoint, stuck, crashed),
            "frame_available": False,
        }
        self.last_features = features
        return features

    def _estimate_risk(self, progress: float, checkpoint: int, stuck: bool, crashed: bool) -> float:
        risk = 0.0
        risk += max(0.0, 0.5 - progress) * 0.4
        risk += min(0.3, checkpoint * 0.05)
        if stuck:
            risk += 0.6
        if crashed:
            risk += 0.5
        return min(1.0, risk)
