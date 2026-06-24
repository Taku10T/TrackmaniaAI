"""Inference entry point for unseen-track evaluation.

This script runs the three-attempt flow against a track id and writes logs and
summaries to disk.
"""

from __future__ import annotations

import argparse
import json
import yaml
from pathlib import Path
from typing import Any, Dict

from attempt_manager import AttemptManager


def load_config(path: str = "config.yaml") -> Dict[str, Any]:
    with Path(path).open("r", encoding="utf-8") as handle:
        return yaml.safe_load(handle)


def main() -> None:
    parser = argparse.ArgumentParser(description="Evaluate an unseen track")
    parser.add_argument("--track-id", required=True, help="Identifier for the target track")
    parser.add_argument("--config", default="config.yaml", help="Path to the YAML config")
    args = parser.parse_args()

    config = load_config(args.config)
    manager = AttemptManager(config=config)
    summary = manager.run_track(args.track_id)
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
