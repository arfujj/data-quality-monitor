from __future__ import annotations

import glob
import os
from typing import Any
import yaml

from app.sql_utils import validate_identifier


def _validate_dataset_config(dataset: dict[str, Any]) -> None:
    validate_identifier(dataset["table"])
    if dataset.get("timestamp_col"):
        validate_identifier(dataset["timestamp_col"])
    if dataset.get("partition_col"):
        validate_identifier(dataset["partition_col"])

    for check in dataset.get("checks", []):
        check_type = check.get("type")
        if check_type in {"null_rate", "uniqueness"}:
            validate_identifier(check["column"])
        if check_type in {"freshness", "row_count_anomaly"} and check.get("timestamp_col"):
            validate_identifier(check["timestamp_col"])
        if check.get("breakdown_col"):
            validate_identifier(check["breakdown_col"])
        if check.get("partition_col"):
            validate_identifier(check["partition_col"])


def load_config_files(config_dir: str = "configs") -> list[dict[str, Any]]:
    datasets: list[dict[str, Any]] = []
    for path in sorted(glob.glob(os.path.join(config_dir, "*.yml"))):
        with open(path, "r", encoding="utf-8") as handle:
            payload = yaml.safe_load(handle) or {}
        for dataset in payload.get("datasets", []):
            _validate_dataset_config(dataset)
            datasets.append(dataset)
    return datasets
