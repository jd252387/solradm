import asyncio
import importlib

import pytest


@pytest.fixture
def export():
    return importlib.import_module("solradm.commands.collections.parquet_export")


@pytest.fixture
def models():
    return importlib.import_module("solradm.api.models")


def _collection(models, name: str, replicas: list):
    return models.Collection(
        name=name,
        pullReplicas=0,
        configName=name,
        replicationFactor=1,
        router={"name": "compositeId"},
        nrtReplicas=1,
        tlogReplicas=0,
        shards=[models.Shard(name="shard1", range="0-0", replicas=replicas)],
    )


def _schema(export):
    return export.SolrSchema(
        fields=[
            {"name": "id", "type": "string"},
            {"name": "price", "type": "pdouble"},
            {"name": "tags", "type": "string", "multiValued": True},
            {"name": "_nest_path_", "type": "nest_path"},
        ],
        dynamic_fields=[{"name": "*_i", "type": "pint"}],
        field_types=[
            {"name": "string", "class": "solr.StrField"},
            {"name": "pdouble", "class": "solr.DoublePointField"},
            {"name": "pint", "class": "solr.IntPointField"},
            {"name": "nest_path", "class": "solr.NestPathField"},
        ],
        unique_key="id",
    )


def _replica(models, name: str, replica_type: str, state: str = "active"):
    return models.Replica(
        name=name,
        core=f"{name}_core",
        node_name="node1",
        type=replica_type,
        state=state,
        leader=replica_type == "NRT",
        force_set_state=False,
        base_url="http://solr:8983/solr",
    )


def test_column_types_follow_the_solr_schema(export):
    schema = _schema(export)

    assert schema.nested
    assert schema.column_type("price", 1.5) == "DOUBLE"
    assert schema.column_type("tags", ["a"]) == "VARCHAR[]"
    assert schema.column_type("stock_i", 3) == "INTEGER"
    assert schema.column_type("items", [{"id": "child"}]) == "JSON"
    assert schema.column_type("unknown", "x") == "JSON"


def test_system_fields_are_dropped_at_every_level(export):
    document = {"id": "o1", "_version_": 7, "items": [{"id": "i1", "_root_": "o1", "_nest_path_": "/items#0"}]}

    assert export._without_system_fields(document) == {"id": "o1", "items": [{"id": "i1"}]}


def test_pick_replica_prefers_the_given_types_and_skips_inactive(export, models):
    replicas = [
        _replica(models, "nrt", "NRT"),
        _replica(models, "pull", "PULL", state="down"),
        _replica(models, "tlog", "TLOG"),
    ]
    collection = _collection(models, "products", replicas)

    assert export._pick_replica(collection, "shard1", ["PULL", "TLOG", "NRT"]).name == "tlog"


def test_sampling_takes_one_hash_slice_of_the_roots(export, models, monkeypatch, tmp_path):
    requests = []

    async def fake_get(replica, endpoint, params):
        requests.append(params)
        if ("rows", "0") in params:
            return {"response": {"numFound": 2500}}
        return {"response": {"docs": [{"id": "o1", "_version_": 1}]}, "nextCursorMark": dict(params)["cursorMark"]}

    monkeypatch.setattr(export, "_get", fake_get)

    with (tmp_path / "out.ndjson").open("w") as out:
        written, samples = asyncio.run(
            export._sample_shard(_replica(models, "nrt", "NRT"), _schema(export), 1000, ["brand:acme"], out)
        )

    page = requests[-1]
    assert written == 1
    assert samples == {"id": "o1"}
    assert ("fq", "brand:acme") in page
    assert ("fq", "-_nest_path_:*") in page
    assert ("fq", "{!hash workers=3 worker=0}") in page
    assert ("partitionKeys", "id") in page
    assert ("fl", "*,[child limit=-1]") in page


def test_export_writes_bucketed_parquet_and_a_success_marker(export, models, monkeypatch, tmp_path):
    duckdb = pytest.importorskip("duckdb")
    documents = [
        {"id": f"o{n}", "price": n * 1.5, "tags": ["a", "b"], "items": [{"id": f"o{n}-i0", "qty": n}]} for n in range(10)
    ]

    async def fake_get(replica, endpoint, params):
        if endpoint == "/schema/fields":
            return {"fields": [{"name": "id", "type": "string"}, {"name": "price", "type": "pdouble"},
                               {"name": "tags", "type": "string", "multiValued": True}]}
        if endpoint == "/schema/dynamicfields":
            return {"dynamicFields": []}
        if endpoint == "/schema/fieldtypes":
            return {"fieldTypes": [{"name": "string", "class": "solr.StrField"},
                                   {"name": "pdouble", "class": "solr.DoublePointField"}]}
        if endpoint == "/schema/uniquekey":
            return {"uniqueKey": "id"}
        if ("rows", "0") in params:
            return {"response": {"numFound": len(documents)}}
        return {"response": {"docs": documents}, "nextCursorMark": dict(params)["cursorMark"]}

    monkeypatch.setattr(export, "_get", fake_get)
    collection = _collection(models, "orders", [_replica(models, "nrt", "NRT")])

    asyncio.run(export._export(collection, f"{tmp_path}/{{collection}}", 0, [], ["NRT"], 4, 1000))

    (run,) = (tmp_path / "orders").iterdir()
    assert (run / "_SUCCESS").exists()
    rows = duckdb.sql(
        f"SELECT id, price, tags, items FROM read_parquet('{run}/*/*.parquet', hive_partitioning = false) ORDER BY id"
    ).fetchall()
    assert len(rows) == 10
    assert rows[1][:3] == ("o1", 1.5, ["a", "b"])
    assert '"qty":1' in rows[1][3].replace(" ", "")
