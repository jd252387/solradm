import asyncio
import importlib

import pytest
import typer


@pytest.fixture
def reindex():
    return importlib.import_module("solradm.commands.collections.reindex")


@pytest.fixture
def models():
    return importlib.import_module("solradm.api.models")


def _leader(models):
    return models.Replica(
        name="r1",
        core="r1_core",
        node_name="node1",
        type="NRT",
        state="active",
        leader=True,
        force_set_state=False,
        base_url="http://localhost:8983/solr",
    )


def _arguments(**overrides) -> dict:
    values = dict(
        cluster_state=[],
        source_collection="products",
        target_collection="products",
        source_context=None,
        source_zk=None,
        target_context="control",
        target_zk=None,
        handler="/dataimport",
        fq=None,
        shards=None,
        all_shards=True,
        rows=None,
        sort="id asc",
        qt="/dih",
        fl="*",
        timeout=300,
        commit=False,
        optimize=False,
        source_parquet=None,
        source_where=None,
        source_partitions=2,
        max_docs=None,
        readers=None,
        writers=None,
        batch_size=None,
        retries=None,
        mode=None,
        yes=True,
        no_ui=True,
        failed_ids_dir=".",
    )
    return values | overrides


def test_resolve_latest_export_pins_every_partition_to_one_run(reindex, models, monkeypatch):
    calls = []

    async def fake_send_request(base_url, path, params):
        calls.append((path, params))
        return {"parquet": "s3://reindex/products/20261201T000000Z/*/*.parquet"}

    monkeypatch.setattr(reindex, "send_request", fake_send_request)
    source_params = {
        "part1": {"parquet": "s3://reindex/products/{latest}/*/*.parquet", "filePartition": "0"},
        "part2": {"parquet": "s3://reindex/products/{latest}/*/*.parquet", "filePartition": "1"},
    }

    asyncio.run(reindex._resolve_latest_export(source_params, {"shard1": _leader(models)}, "/dataimport"))

    assert calls == [("/r1_core/dataimport", {"command": "resolve", "wt": "json",
                                              "parquet": "s3://reindex/products/{latest}/*/*.parquet"})]
    assert {params["parquet"] for params in source_params.values()} == {
        "s3://reindex/products/20261201T000000Z/*/*.parquet"
    }


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"source_parquet": "s3://x/*.parquet", "source_context": "prod"}, "Pick one source"),
        ({"source_where": "price > 1", "source_context": "prod"}, "--source-where filters Parquet sources"),
    ],
)
def test_conflicting_source_options_are_rejected(reindex, monkeypatch, capsys, overrides, message):
    monkeypatch.setattr("solradm.commands.filters.utils.get_collections", lambda: [])

    with pytest.raises(typer.Exit):
        asyncio.run(reindex.reindex(**_arguments(**overrides)))

    assert message in capsys.readouterr().out


def test_report_writes_failed_ids_and_fails(reindex, monkeypatch, tmp_path, capsys):
    engine_module = importlib.import_module("solradm.commands.collections.reindex_engine")

    class FinishedEngine:
        name = "control"
        target_collection = "products"
        leaders = {}
        failed_ids = [("doc-2", "bad price")]

        def get_summary(self):
            return engine_module.ReindexSummary(
                total_targets=1,
                completed_targets=1,
                failed_targets=0,
                running_targets=0,
                pending_targets=0,
                total_docs_processed=9,
                failures=[],
            )

    succeeded = asyncio.run(reindex._report(FinishedEngine(), commit=False, failed_ids_dir=tmp_path))

    assert not succeeded
    assert (tmp_path / "failed-ids-control-products.txt").read_text() == "doc-2\tbad price\n"
    assert "1 document(s) failed" in capsys.readouterr().out
