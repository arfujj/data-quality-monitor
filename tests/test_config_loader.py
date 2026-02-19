import textwrap

from app.config_loader import load_config_files


def test_config_loader_reads_partition_and_breakdown(tmp_path):
    config_dir = tmp_path / "configs"
    config_dir.mkdir()
    config_file = config_dir / "demo.yml"
    config_file.write_text(
        textwrap.dedent(
            """
            datasets:
              - name: orders
                table: public.orders
                timestamp_col: updated_at
                partition_col: order_date
                checks:
                  - type: null_rate
                    column: customer_id
                    breakdown_col: country
            """
        )
    )

    datasets = load_config_files(str(config_dir))
    assert datasets[0]["partition_col"] == "order_date"
    assert datasets[0]["checks"][0]["breakdown_col"] == "country"
