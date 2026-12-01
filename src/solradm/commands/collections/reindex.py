from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import List, Sequence

import rich
import typer
from kazoo.client import KazooClient
from rich.markup import escape

from solradm.api.models import Collection, Replica, Shard
from solradm.api.utils import send_request
from solradm.commands.collections.data_import import BUSY, Command, Mode, Param, Response, command
from solradm.commands.collections.parquet_source import LATEST_RUN, for_collection, parquet_source_collection
from solradm.commands.collections.reindex_engine import ReindexConfig, ReindexEngine
from solradm.commands.collections.reindex_ui import ReindexApp
from solradm.commands.collections.subapp import app
from solradm.commands.filters.shard_utils import (
    matches_shard_name,
    parse_shard_spec,
)
from solradm.commands.filters.utils import with_cluster_state
from solradm.completion.collections import (
    collection_names,
    shard_numbers,
)
from solradm.completion.contexts import context_names
from solradm.config.util import get_context

MATCH_ALL = "*:*"
ROOTS_ONLY = "-_nest_path_:*"
HEADLESS_REPORT_SECONDS = 2


def get_collection_from_zk(zk: str, collection: str) -> Collection:
    zk_client = KazooClient(hosts=zk, timeout=5)
    zk_client.start()
    try:
        data, _ = zk_client.get(f"/collections/{collection}/state.json")
    finally:
        zk_client.stop()
        zk_client.close()
    state = json.loads(data.decode("utf-8"))[collection]
    state["name"] = collection
    return Collection.model_validate(state)

def _resolve_collection(
    collection_name: str,
    *,
    cluster_state: Sequence[Collection],
    context,
    zk_override: str | None) -> Collection:
    try:
        if zk_override:
            return get_collection_from_zk(zk_override, collection_name)
        if context:
            return get_collection_from_zk(context.zk, collection_name)
    except Exception:
        return None

    for collection in cluster_state:
        if collection.name == collection_name:
            return collection

    return None

def _map_source_to_targets(
    source_shards: Sequence[Shard], target_shards: Sequence[Shard]
) -> dict[str, List[Shard]]:
    shard_map: dict[str, List[Shard]] = {}
    source_count = len(source_shards)
    target_count = len(target_shards)

    for idx, target in enumerate(target_shards):
        start = idx * source_count // target_count
        end = (idx + 1) * source_count // target_count
        if start < end:
            shard_map[target.name] = list(source_shards[start:end])
    return shard_map


def _leaders_by_shard(shards: Sequence[Shard]) -> dict[str, Replica | None]:
    return {shard.name: next((r for r in shard.replicas if r.leader), None) for shard in shards}


async def _resolve_latest_export(
    source_params: dict[str, dict[str, str]],
    leaders: dict[str, Replica | None],
    handler: str,
) -> None:
    leader = next(replica for replica in leaders.values() if replica)
    glob = next(iter(source_params.values()))[Param.PARQUET]
    response = await send_request(
        leader.base_url,
        f"/{leader.core}{handler}",
        params={**command(Command.RESOLVE), Param.PARQUET: glob},
    )
    resolved = response[Response.RESOLVED_PARQUET]
    for params in source_params.values():
        params[Param.PARQUET] = resolved
    rich.print(f"[info]ℹ️  {glob} → {resolved}")


async def _detect_busy_shards(
    leaders: dict[str, Replica | None],
    handler: str,
) -> list[tuple[str, Replica]]:
    dataimport_handler = handler if handler.startswith("/") else f"/{handler}"
    busy: list[tuple[str, Replica]] = []
    for name, replica in leaders.items():
        if replica is None:
            continue
        if not replica.base_url:
            rich.print(f"[error]❌  Leader for shard {name} is missing a base URL")
            raise typer.Exit(1)
        status = await send_request(
            replica.base_url,
            f"/{replica.core}{dataimport_handler}",
            params=command(Command.STATUS),
        )
        if status.get(Response.STATUS) == BUSY:
            busy.append((name, replica))
    return busy


async def _handle_busy_shards(
    busy_shards: list[tuple[str, Replica]],
    leaders: dict[str, Replica | None],
    handler: str,
) -> None:
    busy_count = len(busy_shards)
    rich.print(
        f"[warning]⚠️  Dataimport is already running on {busy_count} shard(s)."
    )
    open_ui = typer.confirm(
        "Open the textual UI to display dataimport progress?",
        default=True,
    )
    if open_ui:
        ui = ReindexApp(leaders=leaders, dataimport_handler=handler)
        await ui.run_async()
    raise typer.Exit(1)


def _prompt_launch_when_idle() -> None:
    rich.print("[info]ℹ️  No reindex is currently running on any shard.")
    launch = typer.confirm(
        "Do you want to launch the reindex now?",
        default=True,
    )
    if not launch:
        rich.print("[warning]⚠️  Reindex cancelled.")
        raise typer.Exit(0)


@app.command(
    help="Reindex documents from a source collection, or from Parquet files, into one or more target collections "
         "using the dataimport handler"
)
@with_cluster_state(
    skip_fetch_when=lambda kwargs: (kwargs.get("source_context") or kwargs.get("source_parquet"))
    and kwargs.get("target_context")
)
async def reindex(
    cluster_state: List[Collection],
    source_collection: str = typer.Option(
        ..., "--source", help="Collection to reindex from", autocompletion=collection_names
    ),
    target_collection: str = typer.Option(
        ..., "--target", help="Collection to reindex into", autocompletion=collection_names
    ),
    source_context: str | None = typer.Option(
        None, "--source-context", help="Context of the source collection", autocompletion=context_names
    ),
    source_zk: str | None = typer.Option(
        None,
        "--source-zk",
        help="ZooKeeper host where the source collection resides",
    ),
    target_zk: str | None = typer.Option(
        None,
        "--target-zk",
        help="ZooKeeper host(s) where the target collection resides; comma separated to reindex into several at once",
    ),
    target_context: str | None = typer.Option(
        None,
        "--target-context",
        help="Context(s) of the target collection; comma separated to reindex into several at once (e.g. control,version)",
        autocompletion=context_names,
    ),
    handler: str = typer.Option("/dataimport", "--handler", help="Path of the dataimport handler"),
    fq: List[str] | None = typer.Option(
        None,
        "--fq",
        help="Filter query to pass to the dataimport handler",
    ),
    shards: str | None = typer.Option(
        None,
        "--shards",
        "--source-shard",
        help="Source shard numbers to reindex (e.g. '1,3-5,2+3-7,+4-16')",
        autocompletion=shard_numbers,
    ),
    all_shards: bool = typer.Option(
        False, "--all", help="Reindex all source shards"
    ),
    rows: int | None = typer.Option(
        None,
        "--rows",
        help="How many rows to fetch per cursorMark request from the source collection. If omitted, no rows parameter is sent.",
    ),
    sort: str = typer.Option("first_timestamp asc, item_id asc", help="Sort criteria for the cursorMark requests from the source collection"),
    qt: str = typer.Option("/dih", help="Request handler to fetch from the source collection."),
    fl: str = typer.Option("*,ignored_tmp1:_version_", help="Fields to reindex. By default, reindexes all fields."),
    timeout: int = typer.Option("300", help="The query timeout from the source collection, in seconds."),
    commit: bool = typer.Option(False, "--commit", help="Request a hard commit when each full-import completes."),
    optimize: bool = typer.Option(False, "--optimize", help="Request optimize when each full-import completes."),
    source_parquet: str | None = typer.Option(
        None,
        "--source-parquet",
        help="Read the source from Parquet files (local path or s3:// glob) instead of a collection. "
             "{collection} is replaced by the source collection; {latest} by the newest complete export run "
             "(e.g. s3://reindex/{collection}/{latest}/*/*.parquet).",
    ),
    source_where: str | None = typer.Option(
        None,
        "--source-where",
        help="With --source-parquet: SQL condition on the Parquet columns, the counterpart of --fq "
             "(e.g. \"brand = 'acme' AND price > 10\").",
    ),
    source_partitions: int = typer.Option(
        2, "--source-partitions", min=1, help="With --source-parquet: number of file groups, imported like source shards."
    ),
    max_docs: int | None = typer.Option(
        None, "--max-docs", min=1, help="Reindex at most this many root documents, split across source shards by size."
    ),
    readers: int | None = typer.Option(None, "--readers", min=1, help="Reader threads per import."),
    writers: int | None = typer.Option(None, "--writers", min=1, help="Writer threads per import."),
    batch_size: int | None = typer.Option(None, "--batch-size", min=1, help="Documents per update request."),
    retries: int | None = typer.Option(None, "--retries", min=0, help="Attempts per request after a transient failure."),
    mode: Mode | None = typer.Option(
        None,
        "--mode",
        case_sensitive=False,
        help="strict: split rejected batches until each bad document fails alone. lenient: fail the whole batch.",
    ),
    yes: bool = typer.Option(False, "--yes", "-y", help="Start without asking for confirmation."),
    no_ui: bool = typer.Option(False, "--no-ui", help="Print progress lines instead of the interactive view."),
    failed_ids_dir: Path = typer.Option(
        Path("."), "--failed-ids-dir", help="Directory for the failed-ids-<target>-<collection>.txt files."
    ),
) -> None:
    handler = handler if handler.startswith("/") else f"/{handler}"

    if (source_context and source_zk) or (target_context and target_zk):
        rich.print("[error]❌  Context and ZooKeeper overrides are mutually exclusive")
        raise typer.Exit(1)

    if all_shards and shards:
        rich.print("[error]❌  --shards and --all are mutually exclusive")
        raise typer.Exit(1)

    if not all_shards and not shards:
        rich.print("[error]❌  Either --shards or --all must be provided")
        raise typer.Exit(1)

    if source_parquet and (source_context or source_zk):
        rich.print("[error]❌  Pick one source: --source-parquet or --source-context/--source-zk")
        raise typer.Exit(1)

    if source_where and not source_parquet:
        rich.print("[error]❌  --source-where filters Parquet sources; use --fq for collections")
        raise typer.Exit(1)

    source_params: dict[str, dict[str, str]] = {}
    if source_parquet:
        glob = for_collection(source_parquet, source_collection)
        source_coll, source_params = parquet_source_collection(source_collection, glob, source_partitions)
        rich.print(f"[info]ℹ️  Reading {source_collection} from {glob}")
    else:
        resolved_source_context = None
        if source_context:
            resolved_source_context = get_context(source_context)
            if not resolved_source_context:
                rich.print(f"[error]❌  Source context {source_context} not found")
                raise typer.Exit(1)
        source_coll = _resolve_collection(
            source_collection,
            cluster_state=cluster_state,
            context=resolved_source_context,
            zk_override=source_zk)

    if not source_coll:
        rich.print(f"[error]❌  Source collection {source_collection} not found!")
        raise typer.Exit(1)

    if all_shards:
        src_shards = sorted(source_coll.shards, key=lambda s: s.name)
    else:
        try:
            shard_rules = parse_shard_spec(shards)
        except typer.BadParameter as exc:
            rich.print(f"[error]❌  {exc}")
            raise typer.Exit(1)
        src_shards = sorted(
            (
                shard
                for shard in source_coll.shards
                if matches_shard_name(shard_rules, shard.name)
            ),
            key=lambda s: s.name,
        )
    if not src_shards:
        rich.print("[error]❌  No source shards matched")
        raise typer.Exit(1)

    import_params = {
        name: str(value)
        for name, value in {
            Param.READERS: readers,
            Param.WRITERS: writers,
            Param.BATCH_SIZE: batch_size,
            Param.RETRIES: retries,
            Param.MODE: mode,
            Param.WHERE: source_where,
        }.items()
        if value is not None
    }

    engines: list[ReindexEngine] = []
    for target in _split(target_context) or _split(target_zk) or [None]:
        resolved_target_context = None
        if target_context:
            resolved_target_context = get_context(target)
            if not resolved_target_context:
                rich.print(f"[error]❌  Target context {target} not found")
                raise typer.Exit(1)

        target_coll = _resolve_collection(
            target_collection,
            cluster_state=cluster_state,
            context=resolved_target_context,
            zk_override=target if target_zk else None)

        if not target_coll:
            location = f" in {target}" if target else ""
            rich.print(f"[error]❌  Target collection {target_collection} not found{location}!")
            raise typer.Exit(1)

        tgt_shards = sorted(target_coll.shards, key=lambda s: s.name)
        if not tgt_shards:
            rich.print("[error]❌  Target collection has no shards")
            raise typer.Exit(1)

        shard_map = _map_source_to_targets(src_shards, tgt_shards)
        leaders = _leaders_by_shard(tgt_shards)
        if source_parquet and LATEST_RUN in source_parquet and not engines:
            await _resolve_latest_export(source_params, leaders, handler)
        busy_shards = await _detect_busy_shards(leaders, handler)
        if busy_shards:
            if yes:
                rich.print(f"[error]❌  Dataimport is already running on {len(busy_shards)} shard(s) of "
                           f"{target or target_collection}")
                raise typer.Exit(1)
            await _handle_busy_shards(busy_shards, leaders, handler)

        config = ReindexConfig(
            source_collection=source_collection,
            target_collection=target_collection,
            handler=handler,
            fq=fq,
            rows=rows,
            sort=sort,
            qt=qt,
            fl=fl,
            timeout=timeout,
            commit=commit,
            optimize=optimize,
            label=target or "",
            max_docs=max_docs,
            extra_params=import_params,
            source_params=source_params,
        )
        engines.append(ReindexEngine(shard_map, leaders, config))

    if not yes:
        _prompt_launch_when_idle()

    if no_ui:
        await _run_headless(engines)
    else:
        await ReindexApp(engines=engines).run_async()

    succeeded = [await _report(engine, commit, failed_ids_dir) for engine in engines]
    if not all(succeeded):
        raise typer.Exit(1)


def _split(value: str | None) -> list[str]:
    return [part.strip() for part in value.split(",") if part.strip()] if value else []


async def _run_headless(engines: list[ReindexEngine]) -> None:
    async def report_progress() -> None:
        while not all(engine.is_done for engine in engines):
            await asyncio.sleep(HEADLESS_REPORT_SECONDS)
            for engine in engines:
                engine.sample()
                summary = engine.get_summary()
                expected = summary.total_docs_expected
                percent = f" ({summary.total_docs_processed / expected:.0%})" if expected else ""
                eta = f" ETA {summary.eta_seconds:.0f}s" if summary.eta_seconds is not None else ""
                rich.print(
                    f"[text]{escape(f'[{engine.name}]')} {summary.total_docs_processed:,}/{expected:,}{percent} "
                    f"{summary.docs_per_second:,.0f} docs/s{eta} failed {summary.total_docs_failed:,} "
                    f"elapsed {summary.elapsed_seconds:.0f}s"
                )

    await asyncio.gather(*(engine.run() for engine in engines), report_progress())


async def _report(engine: ReindexEngine, commit: bool, failed_ids_dir: Path) -> bool:
    summary = engine.get_summary()
    tag = escape(f"[{engine.name}]")
    if summary.failures:
        rich.print(f"[error]❌ {tag} {summary.failed_targets} target(s) failed:")
        for name, err in summary.failures:
            rich.print(f"  - {name}: {err}")
    if engine.failed_ids:
        failed_ids_dir.mkdir(parents=True, exist_ok=True)
        path = failed_ids_dir / f"failed-ids-{engine.name}-{engine.target_collection}.txt"
        path.write_text("".join(f"{doc_id}\t{reason}\n" for doc_id, reason in engine.failed_ids))
        rich.print(f"[error]❌ {tag} {len(engine.failed_ids):,} document(s) failed; ids written to {path}")
    succeeded = not summary.failures and not engine.failed_ids
    if succeeded:
        speed = (f" in {summary.elapsed_seconds:.1f}s ({summary.docs_per_second:,.0f} docs/s)"
                 if summary.elapsed_seconds else "")
        rich.print(f"[success]✅ {tag} Reindex completed: {summary.completed_targets} targets, "
                   f"{summary.total_docs_processed:,} docs{speed}")
    if commit:
        await _report_target_count(engine, summary.total_docs_processed)
    return succeeded


async def _report_target_count(engine: ReindexEngine, written: int) -> None:
    leader = next((replica for replica in engine.leaders.values() if replica and replica.base_url), None)
    if not leader:
        return
    endpoint = f"/{engine.target_collection}/select"
    params = {"q": MATCH_ALL, "rows": "0", "wt": "json"}
    response = await send_request(leader.base_url, endpoint, params={**params, "fq": ROOTS_ONLY}, return_raw=True)
    if not response["ok"]:
        response = await send_request(leader.base_url, endpoint, params=params, return_raw=True)
    found = (response["data"] or {}).get("response", {}).get("numFound")
    if found is None:
        return
    marker = "[success]✅" if found == written else "[warning]⚠️ "
    rich.print(f"{marker} {escape(f'[{engine.name}]')} {engine.target_collection}: {found:,} root documents in the "
               f"target, {written:,} written by this reindex")
