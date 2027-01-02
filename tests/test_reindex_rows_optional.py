import asyncio

import pytest


def _source_shard():
    from solradm.api.models import Replica, Shard

    return Shard(
        name="shard1",
        range="80000000-ffffffff",
        replicas=[
            Replica(
                name="source_replica",
                core="source_core",
                node_name="node1",
                type="NRT",
                state="active",
                leader=True,
                force_set_state=False,
                base_url="http://source:8983/solr",
            )
        ],
    )


def _target_leader():
    from solradm.api.models import Replica

    return Replica(
        name="target_replica",
        core="target_core",
        node_name="node2",
        type="NRT",
        state="active",
        leader=True,
        force_set_state=False,
        base_url="http://target:8983/solr",
    )


def _build_engine(rows: int | None, commit: bool = False, optimize: bool = False):
    from solradm.commands.collections.reindex_engine import ReindexConfig, ReindexEngine

    shard = _source_shard()
    shard_map = {"target_shard1": [shard]}
    leaders = {"target_shard1": _target_leader()}
    config = ReindexConfig(
        source_collection="source_collection",
        target_collection="target_collection",
        handler="/dataimport",
        fq=None,
        rows=rows,
        sort="id asc",
        qt="/dih",
        fl="*",
        timeout=60,
        commit=commit,
        optimize=optimize,
    )
    return ReindexEngine(shard_map, leaders, config)


@pytest.mark.parametrize("rows", [None, 2000])
@pytest.mark.parametrize("commit, optimize", [(False, False), (True, False), (True, True)])
def test_reindex_optional_rows_and_final_updates(monkeypatch, rows, commit, optimize):
    engine = _build_engine(rows=rows, commit=commit, optimize=optimize)
    imports, updates = [], []

    async def fake_send_request(base_url, path, *, params=None, method="GET", form_body=None, json_body=None):
        if path == "/target_collection/update":
            assert method == "POST"
            updates.append(json_body)
            return {}
        assert path == "/target_core/dataimport"
        if form_body:
            assert method == "POST" and params is None
            assert form_body["command"] == "full-import"
            imports.append(form_body)
            return {"status": "busy"}
        assert params["command"] == "status"
        return {"status": "idle", "statusMessages": {}}

    monkeypatch.setattr("solradm.commands.collections.reindex_engine.send_request", fake_send_request)
    asyncio.run(engine.run())

    assert not engine.get_summary().failures
    [request] = imports
    if rows is None:
        assert "rows" not in request
    else:
        assert request["rows"] == rows
    assert request["commit"] == str(commit and not optimize).lower()
    assert "optimize" not in request
    assert updates == ([{"optimize": {}}] if optimize else [])
