"""Track memory persistence for multi-attempt driving.

The current implementation stores a lightweight JSON memory structure with
risky areas and progress snapshots. It is intentionally simple so it can be
expanded when real telemetry becomes available.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional


class MemoryMapper:
    """Persist and retrieve memory for a track."""

    def __init__(self, memory_dir: str = "memory") -> None:
        self.memory_dir = Path(memory_dir)
        self.memory_dir.mkdir(parents=True, exist_ok=True)
        self.memory: Dict[str, Any] = {
            "track_id": None,
            "attempts": [],
            "risky_zones": [],
            "summary": {},
        }

    def load(self, track_id: str) -> Dict[str, Any]:
        path = self.memory_dir / f"{track_id}.json"
        if not path.exists():
            return self.memory
        with path.open("r", encoding="utf-8") as handle:
            self.memory = json.load(handle)
        return self.memory

    def save(self, track_id: str) -> None:
        path = self.memory_dir / f"{track_id}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w", encoding="utf-8") as handle:
            json.dump(self.memory, handle, indent=2)

    def note_attempt(self, track_id: str, attempt: int, progress: float, risky_events: List[Dict[str, Any]]) -> None:
        self.memory["track_id"] = track_id
        self.memory.setdefault("attempts", []).append(
            {
                "attempt": attempt,
                "progress": progress,
                "risky_events": risky_events,
            }
        )
        self.save(track_id)

    def mark_risky_zone(self, track_id: str, zone: Dict[str, Any]) -> None:
        self.memory.setdefault("risky_zones", [])
        self.memory["risky_zones"].append(zone)
        self.save(track_id)

    def summarize(self, track_id: str) -> Dict[str, Any]:
        attempts = self.memory.get("attempts", [])
        risky_zones = self.memory.get("risky_zones", [])
        summary = {
            "attempt_count": len(attempts),
            "best_progress": max((item.get("progress", 0.0) for item in attempts), default=0.0),
            "risky_zone_count": len(risky_zones),
        }
        self.memory["summary"] = summary
        self.save(track_id)
        return summary
