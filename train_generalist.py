"""Training entry point for the generalist policy skeleton.

This phase intentionally trains nothing beyond storing a simple config artifact,
but it keeps the separation between training and inference clear.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict


def train_generalist(config: Dict[str, Any] | None = None) -> Dict[str, Any]:
    config = config or {}
    artifact_path = Path(config.get("training", {}).get("artifact_path", "artifacts/policy_model.json"))
    artifact_path.parent.mkdir(parents=True, exist_ok=True)
    artifact = {
        "policy_type": "heuristic",
        "description": "Simple safety-first baseline policy",
        "training_complete": True,
    }
    artifact_path.write_text(json.dumps(artifact, indent=2), encoding="utf-8")
    return artifact


if __name__ == "__main__":
    result = train_generalist()
    print(json.dumps(result, indent=2))
