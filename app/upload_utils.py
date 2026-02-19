from __future__ import annotations

import io
import os
import re
from typing import Any

import pandas as pd

MAX_FILE_SIZE_BYTES = 10 * 1024 * 1024
MAX_ROWS = 200_000
MAX_COLUMNS = 200
ALLOWED_EXTENSIONS = {".csv", ".xlsx"}


def default_dataset_name(filename: str) -> str:
    stem = os.path.splitext(os.path.basename(filename))[0].strip().lower()
    stem = re.sub(r"\s+", "_", stem)
    stem = re.sub(r"[^a-z0-9_]", "_", stem)
    stem = re.sub(r"_+", "_", stem).strip("_")
    return stem or "uploaded_dataset"


def sanitize_column_names(columns: list[str]) -> list[str]:
    used: dict[str, int] = {}
    sanitized: list[str] = []
    for raw in columns:
        name = str(raw).strip().lower()
        name = re.sub(r"\s+", "_", name)
        name = re.sub(r"[^a-z0-9_]", "", name)
        if not name:
            name = "col"
        if re.match(r"^[0-9]", name):
            name = f"c_{name}"

        count = used.get(name, 0)
        if count > 0:
            unique_name = f"{name}_{count + 1}"
        else:
            unique_name = name
        used[name] = count + 1
        while unique_name in sanitized:
            used[name] += 1
            unique_name = f"{name}_{used[name]}"
        sanitized.append(unique_name)
    return sanitized


def _infer_series_type(series: pd.Series) -> str:
    cleaned = series.dropna()
    if cleaned.empty:
        return "string"

    as_str = cleaned.astype(str).str.strip()
    lower = as_str.str.lower()
    bool_values = {"true", "false", "1", "0", "yes", "no", "t", "f", "y", "n"}
    if lower.isin(bool_values).all():
        return "bool"

    numeric = pd.to_numeric(as_str, errors="coerce")
    if numeric.notna().all():
        if (numeric % 1 == 0).all():
            return "int"
        return "float"

    parsed_dates = pd.to_datetime(as_str, errors="coerce", utc=False)
    if parsed_dates.notna().all():
        return "datetime"

    return "string"


def _normalize_preview_value(value: Any) -> Any:
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return None
    if isinstance(value, pd.Timestamp):
        return value.isoformat()
    return value


def parse_upload_dataframe(filename: str, content: bytes) -> pd.DataFrame:
    ext = os.path.splitext(filename.lower())[1]
    if ext not in ALLOWED_EXTENSIONS:
        raise ValueError("Unsupported file format. Use .csv or .xlsx")
    if len(content) > MAX_FILE_SIZE_BYTES:
        raise ValueError("File exceeds 10MB limit")

    buffer = io.BytesIO(content)
    if ext == ".csv":
        df = pd.read_csv(buffer)
    else:
        df = pd.read_excel(buffer, engine="openpyxl")

    if len(df) > MAX_ROWS:
        raise ValueError("File exceeds 200,000 row limit")
    if len(df.columns) > MAX_COLUMNS:
        raise ValueError("File exceeds 200 column limit")

    sanitized_columns = sanitize_column_names([str(col) for col in df.columns])
    df.columns = sanitized_columns
    return df


def infer_schema(df: pd.DataFrame) -> list[dict[str, str]]:
    return [
        {"column": col, "inferred_type": _infer_series_type(df[col])}
        for col in df.columns
    ]


def parse_upload_for_preview(filename: str, content: bytes) -> dict[str, Any]:
    df = parse_upload_dataframe(filename, content)

    schema = infer_schema(df)

    preview_df = df.head(20).copy()
    preview_rows: list[dict[str, Any]] = []
    for row in preview_df.to_dict(orient="records"):
        preview_rows.append({k: _normalize_preview_value(v) for k, v in row.items()})

    return {
        "row_count": int(len(df)),
        "columns": sanitized_columns,
        "schema": schema,
        "preview_rows": preview_rows,
    }
