from __future__ import annotations

import glob
import os
from typing import Any
import yaml


def load_config_files(config_dir: str = "configs") -> list[dict[str, Any]]:
    datasets: list[dict[str, Any]] = []
    for path in sorted(glob.glob(os.path.join(config_dir, "*.yml"))):
        with open(path, "r", encoding="utf-8") as handle:
            payload = yaml.safe_load(handle) or {}
        datasets.extend(payload.get("datasets", []))
    return datasets
