import importlib

import pytest


@pytest.fixture
def parquet_source():
    return importlib.import_module("solradm.commands.collections.parquet_source")


def test_for_collection_replaces_the_placeholder(parquet_source):
    assert parquet_source.for_collection("s3://reindex/{collection}/{latest}/*.parquet", "products") == (
        "s3://reindex/products/{latest}/*.parquet"
    )


def test_parquet_source_has_one_shard_per_file_group(parquet_source):
    collection, params = parquet_source.parquet_source_collection("products", "s3://reindex/products/*.parquet", 3)

    assert [shard.name for shard in collection.shards] == ["part1", "part2", "part3"]
    assert all(shard.replicas[0].leader for shard in collection.shards)
    assert params == {
        f"part{index + 1}": {"parquet": "s3://reindex/products/*.parquet", "filePartition": str(index), "filePartitions": "3"}
        for index in range(3)
    }
