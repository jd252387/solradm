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
    assert engine_module._parse_status({"status": "busy", "progress": {"written": 40, "expected": 100}}) == (
        40,
        100,
        "busy",
    )
    assert engine_module._parse_status({"status": "busy", "progress": {"written": 40, "expected": -1}}) == (
        40,
        None,
        "busy",
    )


def test_parse_status_falls_back_to_dih_status_messages(engine_module):
    legacy = {
        "status": "idle",
        "statusMessages": {
            "Total Rows Fetched": "300",
            "Total Documents Processed": "300",
            "Total Documents Skipped": "0",
        },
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
    config = _config(
        engine_module, max_docs=5, extra_params={"readers": "8"}, source_params=source_params, label="control"
    )
    engine = engine_module.ReindexEngine({"shard1": list(source.shards)}, {"shard1": _leader(engine_module)}, config)
    imports = []

    async def fake_send_request(base_url, path, params=None, *, method="GET", form_body=None):
        if form_body is not None:
            assert method == "POST" and params is None
            params = form_body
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
    engine = engine_module.ReindexEngine(
        {"shard1": shards}, {"shard1": _leader(engine_module)}, _config(engine_module, max_docs=10)
    )
    imports = []

    async def fake_send_request(base_url, path, params=None, *, method="GET", form_body=None):
        if form_body is not None:
            assert method == "POST" and params is None
            params = form_body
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
    engine = engine_module.ReindexEngine(
        {"shard1": [_source_shard(engine_module, "shard1")]}, {"shard1": _leader(engine_module)}, _config(engine_module)
    )

    async def fake_send_request(base_url, path, params=None, *, method="GET", form_body=None):
        if form_body is not None:
            assert method == "POST" and params is None
            params = form_body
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
    engine = engine_module.ReindexEngine(
        {"shard1": [_source_shard(engine_module, "shard1")]}, {"shard1": _leader(engine_module)}, _config(engine_module)
    )

    async def fake_send_request(base_url, path, params=None, *, method="GET", form_body=None):
        if form_body is not None:
            assert method == "POST" and params is None
            params = form_body
        if path.endswith("/select"):
            return {"response": {"numFound": 3}}
        if params["command"] == STATUS:
            return _status("FAILED", written=0, error="sort field missing")
        return {}

    monkeypatch.setattr("solradm.commands.collections.reindex_engine.send_request", fake_send_request)

    asyncio.run(engine.run())

    assert engine.get_summary().failures == [("shard1", "Source shard1: sort field missing")]


@pytest.mark.parametrize(
    ("start", "message"),
    [
        ({"status": "busy", "importResponse": "A command is still running..."}, "already running"),
        ({"status": "busy", "progress": {"state": "RUNNING", "startedAt": "first"}}, "replaced"),
        ({"status": "idle", "progress": {"state": "ABORTED"}}, "aborted"),
        ({"status": "idle", "progress": {"state": "FAILED", "error": "bad mapping"}}, "bad mapping"),
    ],
)
def test_failed_start_or_lost_job_prevents_other_writers_and_commit(engine_module, monkeypatch, start, message):
    shards = [_source_shard(engine_module, name) for name in ("s1", "s2")]
    leaders = {name: _leader(engine_module) for name in ("t1", "t2")}
    engine = engine_module.ReindexEngine(
        {"t1": shards[:1], "t2": shards[1:]}, leaders, _config(engine_module, clean=True, commit=True)
    )
    requests = []

    async def send(host, path, *, form_body=None, params=None, **kwargs):
        requests.append((path, form_body or params))
        if form_body:
            return start
        return {"status": "idle", "progress": {"state": "COMPLETED", "startedAt": "second"}}

    monkeypatch.setattr(engine_module, "send_request", send)
    monkeypatch.setattr(engine, "_get_poll_interval", lambda: 0)
    asyncio.run(engine.run())
    assert message in engine.get_summary().failures[0][1]
    assert requests[0][1]["clean"] == "true"
    assert all(path == "/target_core/dataimport" and data["command"] == STATUS for path, data in requests[1:])


def test_missing_rejected_ids_still_fails_report(engine_module, monkeypatch, tmp_path):
    reindex = importlib.import_module("solradm.commands.collections.reindex")
    engine = engine_module.ReindexEngine(
        {"t": [_source_shard(engine_module, "s")]}, {"t": _leader(engine_module)}, _config(engine_module)
    )

    async def send(host, path, *, form_body=None, params=None, **kwargs):
        if form_body:
            return _status("COMPLETED_WITH_FAILURES", written=0, failed=2)
        assert params["command"] == FAILED
        return {"failed": []}

    monkeypatch.setattr(engine_module, "send_request", send)
    asyncio.run(engine.run())
    assert engine.get_summary().total_docs_failed == 2
    assert not asyncio.run(reindex._report(engine, False, tmp_path))


def test_per_shard_quota_uses_source_query_and_root_filters(engine_module, monkeypatch):
    shards = [_source_shard(engine_module, name) for name in ("s1", "s2")]
    config = _config(engine_module, query="active:true", fq=["{!terms f=id}a,b"], source_nested=True, max_docs=1)
    engine = engine_module.ReindexEngine({"t": shards}, {"t": _leader(engine_module)}, config)
    counts, imports = [], []

    async def send(host, path, *, form_body=None, params=None, **kwargs):
        if form_body:
            imports.append(form_body)
            return _status("COMPLETED", written=1)
        counts.append(params)
        return {"response": {"numFound": 0 if "s1" in path else 10}}

    monkeypatch.setattr(engine_module, "send_request", send)
    asyncio.run(engine.run())
    assert (
        counts
        == [
            {
                "q": "active:true",
                "fq": ["{!terms f=id}a,b", "-_nest_path_:*"],
                "rows": "0",
                "wt": "json",
                "distrib": "false",
            }
        ]
        * 2
    )
    [request] = imports
    assert request["url"].endswith("/source_s2")
    assert request["fq"] == config.fq
    assert request["sourceNested"] == "true" and request["maxDocs"] == 1
