from __future__ import annotations

from solradm.api.models import Collection
from solradm.commands.collections.data_import import Param

COLLECTION_PLACEHOLDER = "{collection}"
LATEST_RUN = "{latest}"
COMPLETE_MARKER = "_SUCCESS"
PARQUET_NODE = "parquet"


def for_collection(template: str, collection: str) -> str:
    return template.replace(COLLECTION_PLACEHOLDER, collection)


def parquet_source_collection(
    collection: str, glob: str, partitions: int
) -> tuple[Collection, dict[str, dict[str, str]]]:
    names = [f"part{index + 1}" for index in range(partitions)]
    shards = {
        name: {
            "range": "",
            "replicas": {
                f"{name}_{PARQUET_NODE}": {
                    "core": name,
                    "node_name": PARQUET_NODE,
                    "type": "NRT",
                    "state": "active",
                    "leader": True,
                    "force_set_state": False,
                    "base_url": PARQUET_NODE,
                }
            },
        }
        for name in names
    }
    params = {
        name: {
            Param.PARQUET: glob,
            Param.FILE_PARTITION: str(index),
            Param.FILE_PARTITIONS: str(partitions),
        }
        for index, name in enumerate(names)
    }
    source = Collection.model_validate({
        "name": collection,
        "pullReplicas": 0,
        "configName": "",
        "replicationFactor": 1,
        "router": {"name": "compositeId"},
        "nrtReplicas": 1,
        "tlogReplicas": 0,
        "shards": shards,
    })
    return source, params
