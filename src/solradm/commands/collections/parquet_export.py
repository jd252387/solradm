from __future__ import annotations

import asyncio
import importlib.util
import json
import math
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, TextIO

import aiohttp
import rich
import typer
from multidict import MultiDict

from solradm.api.models import Collection, Replica
from solradm.api.utils import send_request
from solradm.commands.collections.parquet_source import COMPLETE_MARKER, for_collection
from solradm.commands.collections.reindex import get_collection_from_zk
from solradm.commands.collections.subapp import app
from solradm.completion.contexts import context_names
from solradm.config import settings
from solradm.config.util import get_context, get_current_context
from solradm.exceptions.solr_exception import SolrException

NEST_PATH_FIELD = "_nest_path_"
SYSTEM_FIELDS = frozenset({"_version_", "_root_", NEST_PATH_FIELD, "_nest_parent_"})
MATCH_ALL = "*:*"
ROOTS_ONLY = f"-{NEST_PATH_FIELD}:*"
ALL_FIELDS = "*"
ALL_FIELDS_WITH_CHILDREN = "*,[child limit=-1]"
CURSOR_START = "*"
PAGE_SIZE = 1000
ATTEMPTS = 6
MAX_BACKOFF_SECONDS = 30.0
RUN_ID_FORMAT = "%Y%m%dT%H%M%SZ"
JSON_COLUMN = "JSON"
DEFAULT_COLUMN = "VARCHAR"
DUCKDB_TYPES = {
    "StrField": "VARCHAR",
    "TextField": "VARCHAR",
    "SortableTextField": "VARCHAR",
    "IntPointField": "INTEGER",
    "TrieIntField": "INTEGER",
    "LongPointField": "BIGINT",
    "TrieLongField": "BIGINT",
    "FloatPointField": "FLOAT",
    "TrieFloatField": "FLOAT",
    "DoublePointField": "DOUBLE",
    "TrieDoubleField": "DOUBLE",
    "DatePointField": "TIMESTAMPTZ",
    "TrieDateField": "TIMESTAMPTZ",
    "BoolField": "BOOLEAN",
}


class SolrSchema:
    def __init__(self, fields: list[dict], dynamic_fields: list[dict], field_types: list[dict], unique_key: str):
        self.types = {t["name"]: t["class"].rsplit(".", 1)[-1] for t in field_types}
        self.fields = {f["name"]: f for f in fields}
        self.dynamic_fields = sorted(dynamic_fields, key=lambda f: len(f["name"]), reverse=True)
        self.unique_key = unique_key
        self.nested = NEST_PATH_FIELD in self.fields

    def column_type(self, name: str, sample_value) -> str:
        definition = self.fields.get(name) or next(
            (f for f in self.dynamic_fields if _matches(f["name"], name)), None)
        if definition is None or _is_child(sample_value):
            return JSON_COLUMN
        base = DUCKDB_TYPES.get(self.types.get(definition["type"], ""), DEFAULT_COLUMN)
        return f"{base}[]" if definition.get("multiValued") else base


def _matches(pattern: str, name: str) -> bool:
    if pattern.startswith("*"):
        return name.endswith(pattern[1:])
    if pattern.endswith("*"):
        return name.startswith(pattern[:-1])
    return pattern == name


def _is_child(value) -> bool:
    return isinstance(value, dict) or (isinstance(value, list) and bool(value) and isinstance(value[0], dict))


def _without_system_fields(value):
    if isinstance(value, dict):
        return {name: _without_system_fields(v) for name, v in value.items() if name not in SYSTEM_FIELDS}
    if _is_child(value):
        return [_without_system_fields(child) for child in value]
    return value


def _is_transient(status: int) -> bool:
    return status >= 500 or status == 429


async def _get(replica: Replica, endpoint: str, params: list[tuple[str, str]]) -> dict:
    for attempt in range(ATTEMPTS):
        try:
            response = await send_request(
                replica.base_url,
                f"/{replica.core}{endpoint}",
                params=MultiDict(params),
                dry_run_override=False,
                return_raw=True,
            )
            if response["ok"] and response["data"] is not None:
                return response["data"]
            if not _is_transient(response["status"]):
                error = (response["data"] or {}).get("error", {}).get("msg") or response["error_text"]
                raise SolrException(response["status"], f"{replica.core}{endpoint}: {error}")
        except (aiohttp.ClientError, asyncio.TimeoutError):
            if attempt == ATTEMPTS - 1:
                raise
        await asyncio.sleep(min(MAX_BACKOFF_SECONDS, 0.5 * 2 ** attempt))
    raise SolrException(503, f"{replica.core}{endpoint} kept failing after {ATTEMPTS} attempts")


def _pick_replica(collection: Collection, shard_name: str, preference: list[str]) -> Replica:
    shard = next(s for s in collection.shards if s.name == shard_name)
    active = [r for r in shard.replicas if r.state == "active"]
    if not active:
        raise typer.BadParameter(f"{collection.name}/{shard_name} has no active replica")
    return min(active, key=lambda r: preference.index(r.type) if r.type in preference else len(preference))


async def _schema(replica: Replica) -> SolrSchema:
    with_defaults = [("showDefaults", "true")]
    fields, dynamic, types, key = await asyncio.gather(
        _get(replica, "/schema/fields", with_defaults),
        _get(replica, "/schema/dynamicfields", with_defaults),
        _get(replica, "/schema/fieldtypes", []),
        _get(replica, "/schema/uniquekey", []),
    )
    return SolrSchema(fields["fields"], dynamic["dynamicFields"], types["fieldTypes"], key["uniqueKey"])


async def _sample_shard(
    replica: Replica, schema: SolrSchema, per_shard: int, filters: list[str], out: TextIO
) -> tuple[int, dict]:
    scope = [("q", MATCH_ALL), ("distrib", "false"), *(("fq", f) for f in filters)]
    if schema.nested:
        scope.append(("fq", ROOTS_ONLY))
    roots = (await _get(replica, "/select", [*scope, ("rows", "0")]))["response"]["numFound"]
    slices = math.ceil(roots / per_shard) if per_shard else 1
    if slices > 1:
        scope += [("fq", f"{{!hash workers={slices} worker=0}}"), ("partitionKeys", schema.unique_key)]
    page_params = [
        *scope,
        ("fl", ALL_FIELDS_WITH_CHILDREN if schema.nested else ALL_FIELDS),
        ("rows", str(PAGE_SIZE)),
        ("sort", f"{schema.unique_key} asc"),
    ]
    written, samples, cursor = 0, {}, CURSOR_START
    while True:
        page = await _get(replica, "/select", [*page_params, ("cursorMark", cursor)])
        for document in map(_without_system_fields, page["response"]["docs"]):
            for name, value in document.items():
                samples.setdefault(name, value)
            out.write(json.dumps(document, ensure_ascii=False) + "\n")
            written += 1
        if page["nextCursorMark"] == cursor:
            return written, samples
        cursor = page["nextCursorMark"]


def _quote(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


def _write_parquet(ndjson: Path, columns: dict[str, str], unique_key: str, destination: str, files: int,
                   row_group_size: int, roots: int) -> None:
    import duckdb

    if "://" not in destination:
        Path(destination).parent.mkdir(parents=True, exist_ok=True)
    connection = duckdb.connect()
    try:
        for statement in settings.get("parquet", {}).get("duckdb_init", []):
            connection.execute(statement)
        column_spec = "{" + ", ".join(f"{_quote(name)}: {_quote(kind)}" for name, kind in columns.items()) + "}"
        unique = '"' + unique_key.replace('"', '""') + '"'
        connection.execute(
            f"COPY (SELECT *, hash({unique}) % {files} AS _bucket "
            f"FROM read_ndjson({_quote(str(ndjson))}, columns = {column_spec}, auto_detect = false)) "
            f"TO {_quote(destination)} (FORMAT parquet, PARTITION_BY (_bucket), ROW_GROUP_SIZE {row_group_size}, "
            f"COMPRESSION zstd)")
        connection.execute(
            f"COPY (SELECT {roots} AS roots) TO {_quote(f'{destination}/{COMPLETE_MARKER}')} (FORMAT csv)")
    finally:
        connection.close()


async def _export(collection: Collection, to: str, per_shard: int, filters: list[str], preference: list[str],
                  files: int, row_group_size: int) -> None:
    started = time.monotonic()
    shards = sorted(s.name for s in collection.shards)
    replicas = [_pick_replica(collection, name, preference) for name in shards]
    schema = await _schema(replicas[0])
    destination = f"{for_collection(to, collection.name).rstrip('/')}/{datetime.now(UTC).strftime(RUN_ID_FORMAT)}"
    samples: dict = {}
    roots = 0
    with tempfile.TemporaryDirectory() as work:
        ndjson = Path(work) / f"{collection.name}.ndjson"
        with ndjson.open("w", encoding="utf-8") as out:
            for index, (shard, replica) in enumerate(zip(shards, replicas), start=1):
                count, shard_samples = await _sample_shard(replica, schema, per_shard, filters, out)
                roots += count
                for name, value in shard_samples.items():
                    samples.setdefault(name, value)
                rich.print(f"[text]  {collection.name} {shard} ({replica.type} {replica.core}): "
                           f"{count:,} roots  [{index}/{len(replicas)}]")
        if not roots:
            rich.print(f"[error]❌  {collection.name}: no documents matched, nothing written")
            raise typer.Exit(1)
        columns = {name: schema.column_type(name, value) for name, value in samples.items()}
        await asyncio.to_thread(_write_parquet, ndjson, columns, schema.unique_key, destination, files,
                                row_group_size, roots)
    rich.print(f"[success]✅  {collection.name}: {roots:,} roots from {len(shards)} shards → {destination} "
               f"({len(columns)} columns) in {time.monotonic() - started:.1f}s")


@app.command(name="export-parquet", help="Write a per-shard sample (or everything) of collections to Parquet")
async def export_parquet(
    collections: Annotated[list[str], typer.Argument(help="Collections to export")],
    to: Annotated[str, typer.Option(
        "--to", help="Destination prefix; each run writes <prefix>/<UTC run id>/ and a _SUCCESS marker last "
                     "(e.g. s3://reindex/{collection})")],
    per_shard: Annotated[int, typer.Option(
        "--per-shard", help="Root documents to take from each shard, a stable pseudo-random subset; 0 = all")] = 1000,
    fq: Annotated[list[str] | None, typer.Option("--fq", help="Filter query applied before sampling")] = None,
    context: Annotated[str | None, typer.Option(
        "--context", help="Context to read from (default: current)", autocompletion=context_names)] = None,
    zk: Annotated[str | None, typer.Option("--zk", help="ZooKeeper connect string to read from")] = None,
    replica_types: Annotated[str, typer.Option(
        "--replica-types", help="Replica types to read from, most preferred first")] = "PULL,TLOG,NRT",
    files: Annotated[int, typer.Option("--files", help="Parquet files per run (readers split work by file)")] = 16,
    row_group_size: Annotated[int, typer.Option("--row-group-size", help="Rows per Parquet row group")] = 10000,
) -> None:
    if importlib.util.find_spec("duckdb") is None:
        rich.print("[error]❌  export-parquet needs DuckDB: pip install 'solradm[parquet]'")
        raise typer.Exit(1)
    if per_shard < 0 or files < 1 or row_group_size < 1:
        raise typer.BadParameter("--per-shard must be >= 0, --files and --row-group-size >= 1")
    if context and zk:
        rich.print("[error]❌  --context and --zk are mutually exclusive")
        raise typer.Exit(1)
    if not zk:
        resolved = get_context(context) if context else get_current_context()
        if not resolved:
            rich.print(f"[error]❌  Context {context} not found")
            raise typer.Exit(1)
        zk = resolved.zk
    preference = [t.strip().upper() for t in replica_types.split(",") if t.strip()]
    for name in collections:
        await _export(get_collection_from_zk(zk, name), to, per_shard, fq or [], preference, files, row_group_size)
