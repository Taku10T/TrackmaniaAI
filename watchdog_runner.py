"""Watchdog runner for long-running operation.

This mode provides a simple heartbeat loop and writes a status snapshot to disk
so the system can be monitored without assuming a persistent game process.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Dict


class WatchdogRunner:
    """Monitor a long-running drive loop and persist heartbeat state."""

    def __init__(self, config: Dict[str, Any] | None = None) -> None:
        self.config = config or {}
        self.watchdog = self.config.get("watchdog", {})
        self.status = {
            "enabled": bool(self.watchdog.get("enabled", True)),
            "heartbeat_seconds": int(self.watchdog.get("heartbeat_seconds", 10)),
            "max_idle_seconds": int(self.watchdog.get("max_idle_seconds", 30)),
            "last_heartbeat": None,
        }

    def run(self, interval: int | None = None) -> Dict[str, Any]:
        interval = interval or int(self.watchdog.get("heartbeat_seconds", 10))
        self.status["last_heartbeat"] = time.time()
        out_dir = Path(self.config.get("paths", {}).get("logs_dir", "logs"))
        out_dir.mkdir(parents=True, exist_ok=True)
        path = out_dir / "watchdog_status.json"
        with path.open("w", encoding="utf-8") as handle:
            json.dump(self.status, handle, indent=2)
        time.sleep(interval)
        return self.status


if __name__ == "__main__":
    runner = WatchdogRunner({"watchdog": {"enabled": True, "heartbeat_seconds": 10, "max_idle_seconds": 30}, "paths": {"logs_dir": "logs"}})
    print(json.dumps(runner.run(), indent=2))
