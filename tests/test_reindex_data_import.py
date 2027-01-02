"""Exercise the reindex CLI with the custom/10.1.0 DataImportHandler protocol."""

import importlib

import pytest
from typer.testing import CliRunner

from solradm.async_typer import AsyncTyper


def _collection(name):
    from solradm.api.models import Collection

    return Collection.model_validate(
        {
            "name": name,
            "configName": "cfg",
            "router": {"name": "compositeId"},
            "pullReplicas": 0,
            "replicationFactor": 1,
            "nrtReplicas": 1,
            "tlogReplicas": 0,
            "shards": {
                f"shard{i}": {
                    "range": "",
                    "replicas": {
                        f"replica{i}": {
                            "core": f"{name}_core{i}",
                            "node_name": f"node{i}",
                            "type": "NRT",
                            "state": "active",
                            "leader": True,
                            "force_set_state": False,
                            "base_url": f"https://node{i}:8983/solr",
                        }
                    },
                }
                for i in (1, 2)
            },
        }
    )


@pytest.fixture
def cli(monkeypatch):
    reindex = importlib.import_module("solradm.commands.collections.reindex")
    abort = importlib.import_module("solradm.commands.collections.abort_reindex")
    engine = importlib.import_module("solradm.commands.collections.reindex_engine")
    app = AsyncTyper()
    app.command()(reindex.reindex)
    app.command()(abort.abort_reindex)
    # Other suites reload filters.utils. Patch the cluster lookup bound to each wrapper.
    for cmd in (reindex.reindex, abort.abort_reindex):
        monkeypatch.setitem(cmd.__globals__, "get_collections", lambda: [_collection("old"), _collection("new")])
    calls = []

    async def send(host, path, *, params=None, method="GET", form_body=None, json_body=None, **kwargs):
        if form_body is not None:
            assert method == "POST" and params is None
            calls.append((path, form_body))
            return {
                "status": "idle",
                "progress": {
                    "state": "COMPLETED",
                    "expected": 3,
                    "fetched": 3,
                    "written": 6,
                    "updateRequests": 2,
                    "retries": 1,
                },
            }
        if path == "/new/update":
            assert method == "POST"
            calls.append((path, json_body))
            return {}
        if path == "/new/select":
            return {"ok": True, "data": {"response": {"numFound": 6}}}
        if params["command"] == "abort":
            calls.append((path, params))
        else:
            assert params["command"] == "status"
        return {"status": "idle"}

    for module in (reindex, abort, engine):
        monkeypatch.setattr(module, "send_request", send)

    def invoke(*args):
        result = CliRunner().invoke(app, list(args), catch_exceptions=False)
        return result, calls

    return invoke


def test_all_uses_one_collection_job_with_jq_and_repeated_filters(cli, tmp_path):
    mapping = tmp_path / "map.jq"
    program = '.items[] | {id, label_s: ("A&B + " + .name)}\n'
    mapping.write_text(program)
    result, calls = cli(
        "reindex",
        "--source",
        "old",
        "--target",
        "new",
        "--all",
        "--no-ui",
        "-y",
        "--source-nested",
        "--source-unique-key",
        "sku",
        "--mapping-file",
        str(mapping),
        "--q",
        "category:books",
        "--fq",
        "{!terms f=sku}a,b",
        "--fq",
        "stock:true",
        "--max-docs",
        "3",
        "--readers",
        "2",
        "--writers",
        "4",
        "--batch-size",
        "5",
        "--retries",
        "0",
        "--mode",
        "lenient",
        "--clean",
        "--commit",
    )
    assert result.exit_code == 0, result.output
    assert "3 fetched, 6 written" in result.output
    assert "2 updates, 1 retry" in " ".join(result.output.split())
    assert calls == [
        (
            "/new_core1/dataimport",
            {
                "command": "full-import",
                "wt": "json",
                "sourceCollection": "old",
                "qt": "/select",
                "sourceNested": "true",
                "sourceUniqueKey": "sku",
                "mapping": program,
                "q": "category:books",
                "fq": ["{!terms f=sku}a,b", "stock:true"],
                "maxDocs": 3,
                "readers": "2",
                "writers": "4",
                "batchSize": "5",
                "retries": "0",
                "mode": "lenient",
                "clean": "true",
                "commit": "true",
            },
        )
    ]


def test_direct_export_url_keeps_https_and_omits_unset_options(cli):
    url = "https://source:8983/solr/old_core1"
    result, calls = cli(
        "reindex",
        "--source-url",
        url,
        "--target",
        "new",
        "--no-ui",
        "-y",
        "--qt",
        "/export",
        "--include-stored-fields",
        "--fl",
        "id,body_t",
        "--no-source-nested",
        "--mapping",
        "{id}",
        "--delta-import",
        "--handler",
        "custom",
    )
    assert result.exit_code == 0, result.output
    assert calls == [
        (
            "/new_core1/custom",
            {
                "command": "delta-import",
                "wt": "json",
                "url": url,
                "qt": "/export",
                "includeStoredFields": "true",
                "fl": "id,body_t",
                "sourceNested": "false",
                "mapping": "{id}",
                "clean": "false",
                "commit": "false",
            },
        )
    ]


@pytest.mark.parametrize("selector", [("--all", "--per-shard"), ("--shards", "1,2")])
def test_core_jobs_clean_then_commit_only_once(cli, selector):
    result, calls = cli(
        "reindex", "--source", "old", "--target", "new", *selector, "--clean", "--commit", "--no-ui", "-y"
    )
    assert result.exit_code == 0, result.output
    assert calls[-1] == ("/new/update", {"commit": {}})
    assert [(path, data["url"], data["clean"], data["commit"]) for path, data in calls[:-1]] == [
        ("/new_core1/dataimport", "https://node1:8983/solr/old_core1", "true", "false"),
        ("/new_core2/dataimport", "https://node2:8983/solr/old_core2", "false", "false"),
    ]
    assert all("sourceNested" not in data for _, data in calls)


def test_parquet_only_sends_file_and_shared_options(cli):
    result, calls = cli(
        "reindex",
        "--source-parquet",
        "/tmp/*.parquet",
        "--target",
        "new",
        "--all",
        "--source-partitions",
        "1",
        "--mapping",
        "select(.active)",
        "--no-ui",
        "-y",
    )
    assert result.exit_code == 0, result.output
    assert calls == [
        (
            "/new_core1/dataimport",
            {
                "command": "full-import",
                "wt": "json",
                "parquet": "/tmp/*.parquet",
                "mapping": "select(.active)",
                "filePartition": "0",
                "filePartitions": "1",
                "clean": "false",
                "commit": "false",
            },
        )
    ]


@pytest.mark.parametrize(
    "options",
    [
        ["--source", "new"],
        ["--source", "old", "--qt", "/export"],
        ["--source", "old", "--qt", "/export", "--fl", "id,*"],
        ["--source", "old", "--qt", "/export", "--fl", "id", "--source-nested"],
        ["--source", "old", "--include-stored-fields"],
        ["--source", "old", "--source-url", "http://host/solr/core"],
        ["--source", "old", "--mapping", ".", "--mapping-file", "also.jq"],
        ["--source", "old", "--mapping", "   "],
        ["--source", "old", "--readers", "257"],
        ["--source-url", "http://host/solr/core?q=*:*"],
        ["--source-parquet", "/data/*.parquet", "--fq", "price:0"],
        ["--source-parquet", "/data/*.parquet", "--source-where", "price > 0"],
    ],
)
def test_rejects_invalid_options_before_clean(cli, options):
    result, calls = cli("reindex", "--target", "new", "--clean", "--all", "-y", "--no-ui", *options)
    assert result.exit_code != 0
    assert calls == []


def test_abort_uses_concrete_core_and_normalizes_handler(cli):
    result, calls = cli("abort-reindex", "--collection", "new", "--shards", "2", "--handler", "custom")
    assert result.exit_code == 0, result.output
    assert calls == [("/new_core2/custom", {"command": "abort", "wt": "json"})]


def test_verbose_post_preserves_tls_and_keeps_import_parameters_out_of_logs(monkeypatch, capsys):
    import asyncio
    from unittest.mock import AsyncMock

    from solradm.api import utils

    session = AsyncMock()
    session.post.return_value.json.return_value = {"responseHeader": {"status": 0}}
    monkeypatch.setattr(utils, "get_session", lambda: session)
    monkeypatch.setattr(utils, "log_requests", True)
    form = {"url": "https://user:private@host/solr/source", "mapping": ".confidential", "fq": ["a,b", "c"]}
    asyncio.run(utils.send_request("https://target/solr", "/core/dataimport", method="POST", form_body=form))
    session.post.assert_awaited_once_with("https://target/solr/core/dataimport", params=None, data=form)
    log = capsys.readouterr().out
    assert "private" not in log and "confidential" not in log


def test_busy_ui_counts_fetched_inputs_separately_from_written_outputs():
    from solradm.commands.collections.reindex_ui import _parse_busy_status

    response = {"status": "busy", "progress": {"state": "RUNNING", "expected": 5, "fetched": 4, "written": 8}}
    assert _parse_busy_status(response) == ("running", "4/5 read, 8 written")
    response["status"] = "idle"
    response["progress"]["state"] = "COMPLETED_WITH_FAILURES"
    assert _parse_busy_status(response) == ("failed", "8 written")
