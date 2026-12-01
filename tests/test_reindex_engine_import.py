import asyncio
import importlib

import pytest

FULL_IMPORT = "full-import"
STATUS = "status"
FAILED = "failed"


@pytest.fixture
def engine_module():
    return importlib.import_module("solradm.commands.collections.reindex_engine")


@pytest.fixture
def parquet_source():
    return importlib.import_module("solradm.commands.collections.parquet_source")


def _leader(engine_module):
    return engine_module.Replica(
        name="target_replica",
        core="target_core",
        node_name="node1",
        type="NRT",
        state="active",
        leader=True,
        force_set_state=False,
        base_url="http://target:8983/solr",
    )


def _source_shard(engine_module, name: str):
    return engine_module.Shard(
        name=name,
        range="0-0",
        replicas=[
            engine_module.Replica(
                name=f"{name}_replica",
                core=f"source_{name}",
                node_name="node2",
                type="NRT",
                state="active",
                leader=True,
                force_set_state=False,
                base_url="http://source:8983/solr",
            )
        ],
    )


def _config(engine_module, **overrides):
    values = dict(
        source_collection="products",
        target_collection="products",
        handler="/dataimport",
        fq=None,
        rows=None,
        sort="id asc",
        qt="/dih",
        fl="*",
        timeout=60,
        commit=False,
        optimize=False,
    )
    return engine_module.ReindexConfig(**(values | overrides))


def _status(state: str, written: int, failed: int = 0, error: str = "") -> dict:
    progress = {"state": state, "expected": written + failed, "written": written, "failed": failed}
    if error:
        progress["error"] = error
    return {"status": "idle", "progress": progress}


def test_parse_status_reads_the_progress_block(engine_module):
    assert engine_module._parse_status({"status": "busy", "progress": {"written": 40, "expected": 100}}) == (40, 100, "busy")
    assert engine_module._parse_status({"status": "busy", "progress": {"written": 40, "expected": -1}}) == (40, None, "busy")


def test_parse_status_falls_back_to_dih_status_messages(engine_module):
    legacy = {
        "status": "idle",
        "statusMessages": {"Total Rows Fetched": "300", "Total Documents Processed": "300", "Total Documents Skipped": "0"},
    }

    assert engine_module._parse_status(legacy) == (300, None, "idle")


@pytest.mark.parametrize(
    ("total", "counts"),
    [(10, {"a": 50, "b": 30, "c": 20}), (7, {"a": 1, "b": 1, "c": 100}), (5, {"a": 3, "b": 3})],
)
def test_split_quota_hands_out_exactly_the_total_within_each_count(engine_module, total, counts):
    quotas = engine_module.split_quota(total, counts)

    assert sum(quotas.values()) == total
    assert all(quotas[name] <= counts[name] for name in counts)


def test_split_quota_takes_everything_when_the_total_is_larger(engine_module):
    assert engine_module.split_quota(100, {"a": 3, "b": 4}) == {"a": 3, "b": 4}


def test_parquet_import_sends_one_file_group_per_source_shard(engine_module, parquet_source, monkeypatch):
    source, source_params = parquet_source.parquet_source_collection("products", "s3://reindex/products/*.parquet", 2)
    config = _config(engine_module, max_docs=5, extra_params={"readers": "8"}, source_params=source_params, label="control")
    engine = engine_module.ReindexEngine({"shard1": list(source.shards)}, {"shard1": _leader(engine_module)}, config)
    imports = []

    async def fake_send_request(base_url, path, params):
        if params["command"] == FULL_IMPORT:
            imports.append(params)
            return {}
        return _status("COMPLETED", int(imports[-1]["maxDocs"]))

    monkeypatch.setattr("solradm.commands.collections.reindex_engine.send_request", fake_send_request)

    asyncio.run(engine.run())

    assert [(p["filePartition"], p["maxDocs"]) for p in imports] == [("0", 3), ("1", 2)]
    assert all(p["readers"] == "8" for p in imports)
    assert engine.name == "control"
    assert engine.get_summary().total_docs_processed == 5


def test_solr_import_splits_max_docs_by_shard_size(engine_module, monkeypatch):
    shards = [_source_shard(engine_module, "shard1"), _source_shard(engine_module, "shard2")]
    engine = engine_module.ReindexEngine({"shard1": shards}, {"shard1": _leader(engine_module)}, _config(engine_module, max_docs=10))
    imports = []

    async def fake_send_request(base_url, path, params):
        if path.endswith("/select"):
            return {"response": {"numFound": 30 if path == "/source_shard1/select" else 10}}
        if params["command"] == FULL_IMPORT:
            imports.append(params)
            return {}
        return _status("COMPLETED", int(imports[-1]["maxDocs"]))

    monkeypatch.setattr("solradm.commands.collections.reindex_engine.send_request", fake_send_request)

    asyncio.run(engine.run())

    assert [(p["url"].rsplit("/", 1)[-1], p["maxDocs"]) for p in imports] == [
        ("source_shard1", 8),
        ("source_shard2", 2),
    ]


def test_failed_documents_are_collected(engine_module, monkeypatch):
    engine = engine_module.ReindexEngine({"shard1": [_source_shard(engine_module, "shard1")]}, {"shard1": _leader(engine_module)}, _config(engine_module))

    async def fake_send_request(base_url, path, params):
        if path.endswith("/select"):
            return {"response": {"numFound": 3}}
        if params["command"] == FAILED:
            return {"failed": [{"id": "doc-2", "reason": "bad price"}]}
        if params["command"] == STATUS:
            return _status("COMPLETED_WITH_FAILURES", written=2, failed=1)
        return {}

    monkeypatch.setattr("solradm.commands.collections.reindex_engine.send_request", fake_send_request)

    asyncio.run(engine.run())

    assert engine.failed_ids == [("doc-2", "bad price")]
    assert engine.get_summary().failures == []


def test_a_failed_import_fails_its_target(engine_module, monkeypatch):
    engine = engine_module.ReindexEngine({"shard1": [_source_shard(engine_module, "shard1")]}, {"shard1": _leader(engine_module)}, _config(engine_module))

    async def fake_send_request(base_url, path, params):
        if path.endswith("/select"):
            return {"response": {"numFound": 3}}
        if params["command"] == STATUS:
            return _status("FAILED", written=0, error="sort field missing")
        return {}

    monkeypatch.setattr("solradm.commands.collections.reindex_engine.send_request", fake_send_request)

    asyncio.run(engine.run())

    assert engine.get_summary().failures == [("shard1", "Source shard1: sort field missing")]
