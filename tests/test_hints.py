import pytest

from app.models import Dataset
from app.runner import _build_hint


class DummyConnector:
    def execute_rows(self, sql: str):
        return []


def test_hint_sql_validates_identifiers():
    dataset = Dataset(name="orders", table_name="public.orders", timestamp_col="updated_at")
    connector = DummyConnector()

    with pytest.raises(ValueError):
        _build_hint(
            connector,
            dataset,
            {
                "type": "null_rate",
                "column": "customer_id",
                "breakdown_col": "country;drop table",
            },
        )


def test_hint_sql_accepts_partition_col():
    dataset = Dataset(
        name="orders",
        table_name="public.orders",
        timestamp_col="updated_at",
        partition_col="order_date",
    )
    connector = DummyConnector()
    hint = _build_hint(connector, dataset, {"type": "freshness"})
    assert hint is not None
    assert hint["type"] == "freshness_partitions"
