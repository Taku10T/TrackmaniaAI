"""Three-attempt orchestration for unseen-track completion.

The current flow is intentionally conservative and deterministic so it can be
used as a baseline before more advanced learning is introduced.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Dict, List

from env_wrapper import TrackmaniaEnvWrapper
from observation_encoder import ObservationEncoder
from policy_model import HeuristicPolicyModel
from memory_mapper import MemoryMapper
from safety_controller import SafetyController
from recovery_controller import RecoveryController


class AttemptManager:
    """Coordinate the three-attempt policy flow."""

    def __init__(self, config: Dict[str, Any] | None = None) -> None:
        self.config = config or {}
        env_config = dict(self.config.get("env", {}))
        if "backend" not in env_config and "backend" in self.config:
            env_config["backend"] = self.config["backend"]
        self.env = TrackmaniaEnvWrapper(config=env_config)
        self.encoder = ObservationEncoder()
        self.policy = HeuristicPolicyModel(config=self.config.get("policy", {}))
        self.memory = MemoryMapper(memory_dir=self.config.get("paths", {}).get("memory_dir", "memory"))
        self.safety = SafetyController(config=self.config.get("safety", {}))
        self.recovery = RecoveryController()

    def run_track(self, track_id: str, attempts: int = 3) -> Dict[str, Any]:
        self.env.connect()
        results: List[Dict[str, Any]] = []
        self.memory.load(track_id)

        try:
            for attempt in range(1, attempts + 1):
                self.env.reset_attempt(attempt)
                result = self._run_attempt(track_id, attempt)
                results.append(result)
                self.memory.note_attempt(track_id, attempt, result["progress"], result.get("risky_events", []))
                self.memory.summarize(track_id)

            summary = {
                "track_id": track_id,
                "attempts": results,
                "memory_summary": self.memory.summarize(track_id),
            }
            self._write_summary(track_id, summary)
            return summary
        finally:
            self.env.disconnect()

    def _run_attempt(self, track_id: str, attempt: int) -> Dict[str, Any]:
        progress = 0.0
        action: Dict[str, Any] = {"throttle": 0.0, "steer": 0.0, "brake": 0.0, "recover": False}
        risky_events: List[Dict[str, Any]] = []
        for step in range(1, self.config.get("training", {}).get("max_steps_per_attempt", 20) + 1):
            observation = self.env.capture_observation()
            features = self.encoder.encode(observation)
            progress = max(progress, float(features.get("progress", 0.0)))
            if features.get("risk_score", 0.0) > 0.5:
                risky_events.append({"step": step, "risk_score": features["risk_score"]})

            action = self.policy.act(features, attempt=attempt)
            action = self.safety.adjust(action, features, attempt=attempt)
            if features.get("stuck") or features.get("crashed"):
                action = self.recovery.recover(features, action)
            self.env.send_action(action)
            time.sleep(0.05)

            if progress >= 0.95 or observation.get("finished"):
                break

        return {
            "attempt": attempt,
            "progress": progress,
            "risky_events": risky_events,
            "action": action,
        }

    def _write_summary(self, track_id: str, summary: Dict[str, Any]) -> None:
        out_dir = Path(self.config.get("paths", {}).get("summaries_dir", "summaries"))
        out_dir.mkdir(parents=True, exist_ok=True)
        path = out_dir / f"{track_id}.json"
        with path.open("w", encoding="utf-8") as handle:
            json.dump(summary, handle, indent=2)
