import asyncio
import json
import re
from pathlib import Path
from typing import Annotated, List, Sequence
from urllib.parse import urlsplit

import rich
import typer
from kazoo.client import KazooClient
from rich.markup import escape

from solradm.api.models import Collection, Replica, Shard
from solradm.api.utils import send_request
from solradm.commands.collections.data_import import BUSY, Command, Mode, Param, Response, command
from solradm.commands.collections.parquet_source import (
    COLLECTION_PLACEHOLDER,
    LATEST_RUN,
    for_collection,
    parquet_source_collection,
)
from solradm.commands.collections.reindex_engine import ROOTS_ONLY, ReindexConfig, ReindexEngine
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
from solradm.config.util import get_context, get_current_context
from solradm.exceptions.solr_exception import SolrException

MATCH_ALL = "*:*"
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
    collection_name: str, *, cluster_state: Sequence[Collection], context, zk_override: str | None
) -> Collection | None:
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


def _map_source_to_targets(source_shards: Sequence[Shard], target_shards: Sequence[Shard]) -> dict[str, List[Shard]]:
    shard_map: dict[str, List[Shard]] = {}
    source_count = len(source_shards)
    target_count = len(target_shards)
    if source_count == 1 and target_shards:
        return {target_shards[0].name: list(source_shards)}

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
    rich.print(f"[info]ℹ️  {escape(glob)} → {escape(resolved)}")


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
        elif status.get(Response.STATUS) != "idle":
            raise typer.BadParameter(f"No DataImportHandler status returned by {replica.core}{dataimport_handler}")
    return busy


async def _handle_busy_shards(
    busy_shards: list[tuple[str, Replica]],
    leaders: dict[str, Replica | None],
    handler: str,
) -> None:
    busy_count = len(busy_shards)
    rich.print(f"[warning]⚠️  Dataimport is already running on {busy_count} shard(s).")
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


def _read_mapping(mapping: str | None, mapping_file: Path | None) -> str | None:
    if mapping_file is not None:
        if mapping is not None:
            raise typer.BadParameter("Choose either --mapping or --mapping-file")
        try:
            mapping = mapping_file.read_text(encoding="utf-8")
        except (OSError, UnicodeError) as exc:
            raise typer.BadParameter(f"Cannot read --mapping-file: {exc}") from exc
    if mapping is not None and not mapping.strip():
        raise typer.BadParameter("The jq mapping cannot be empty")
    return mapping


def _validate_source_url(url: str) -> None:
    try:
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname or not parts.path.strip("/"):
            raise ValueError
        if parts.query or parts.fragment or any(c.isspace() for c in url) or parts.port == 0:
            raise ValueError
    except ValueError:
        raise typer.BadParameter("--source-url must be an HTTP(S) Solr core URL without query or fragment")
    if parts.username is not None and (parts.scheme != "https" or parts.password is None):
        raise typer.BadParameter("Source credentials require an HTTPS URL with username and password")


def _validate_solr_params(
    qt: str,
    fl: str | None,
    sort: str | None,
    source_nested: bool | None,
    source_unique_key: str | None,
    include_stored_fields: bool,
) -> None:
    if not re.fullmatch(r"/[a-zA-Z0-9_/-]+", qt):
        raise typer.BadParameter("--qt must be a Solr handler path such as /select or /export")
    if source_unique_key is not None and not re.fullmatch(r"[A-Za-z0-9_.-]+", source_unique_key):
        raise typer.BadParameter("Invalid --source-unique-key")
    if include_stored_fields and qt != "/export":
        raise typer.BadParameter("--include-stored-fields requires --qt /export")
    if qt == "/export":
        if source_nested:
            raise typer.BadParameter("Use --qt /select with --source-nested")
        for name in (fl or "").split(","):
            name = name.strip()
            if name in ("", "score", "EXCEPTION") or re.search(r"[\s*?:()\[\]]", name):
                raise typer.BadParameter("--qt /export requires --fl with explicit comma-separated field names")
    if sort is not None and not sort.strip():
        raise typer.BadParameter("--sort cannot be empty")


def _same_cluster(source_zk: str | None, target_zk: str | None) -> bool:
    if source_zk == target_zk:
        return True
    if not source_zk or not target_zk:
        current = get_current_context().zk
        return (source_zk or current) == (target_zk or current)
    return False


@app.command(help="Reindex a Solr collection, a single core or Parquet files using the target's DataImportHandler.")
@with_cluster_state(
    skip_fetch_when=lambda kwargs: (
        any(kwargs.get(k) for k in ("source_context", "source_zk", "source_parquet", "source_url"))
        and (kwargs.get("target_context") or kwargs.get("target_zk"))
    )
)
async def reindex(
    cluster_state: List[Collection],
    source_collection: str | None = typer.Option(
        None,
        "--source",
        help="Source collection or name for a Parquet {collection} template.",
        autocompletion=collection_names,
    ),
    source_url: Annotated[str | None, typer.Option("--source-url", help="Read a single Solr core by URL.")] = None,
    per_shard: Annotated[
        bool, typer.Option("--per-shard", help="Use one core URL per source shard even on the same cluster.")
    ] = False,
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
    query: Annotated[str | None, typer.Option("--query", "--q", help="Solr source query (default *:*).")] = None,
    fq: List[str] | None = typer.Option(
        None,
        "--fq",
        help="Repeat for each Solr filter. Commas within a filter are preserved.",
    ),
    fqs: Annotated[
        str | None, typer.Option("--fqs", help="Comma-separated filters. Use --fq for filters containing commas.")
    ] = None,
    shards: str | None = typer.Option(
        None,
        "--shards",
        "--source-shard",
        help="Source shard numbers to reindex (e.g. '1,3-5,2+3-7,+4-16')",
        autocompletion=shard_numbers,
    ),
    all_shards: bool = typer.Option(False, "--all", help="Reindex all source shards"),
    rows: int | None = typer.Option(
        None,
        "--rows",
        min=1,
        max=100_000,
        help="Input page or stream buffer size. Defaults to the handler setting.",
    ),
    sort: str | None = typer.Option(None, help="Solr sort. Defaults to the source unique key ascending."),
    qt: str = typer.Option("/select", help="Source handler. Use /select for cursors or /export for streaming."),
    fl: str | None = typer.Option(None, help="Source fields (default *). List explicit fields for /export."),
    timeout: int | None = typer.Option(None, min=1, help="Source request timeout in seconds (handler default 300)."),
    source_unique_key: Annotated[
        str | None, typer.Option("--source-unique-key", help="Source key if different from the target.")
    ] = None,
    source_nested: Annotated[
        bool | None,
        typer.Option(
            "--source-nested/--no-source-nested",
            help="Read root documents with their children or read flat documents. Leave unset for schema detection.",
        ),
    ] = None,
    include_stored_fields: Annotated[
        bool, typer.Option("--include-stored-fields", help="Read stored fields with /export on Solr 10.1+.")
    ] = False,
    mapping: Annotated[
        str | None, typer.Option("--mapping", help="jq 1.6 expression applied to each input root by Solr.")
    ] = None,
    mapping_file: Annotated[
        Path | None, typer.Option("--mapping-file", help="Read the jq expression from a local UTF-8 file.")
    ] = None,
    delta_import: Annotated[
        bool, typer.Option("--delta-import", help="Send delta-import, an alias for full-import.")
    ] = False,
    clean: Annotated[
        bool, typer.Option("--clean", help="Delete ALL documents from each target and commit once before import.")
    ] = False,
    commit: bool = typer.Option(False, "--commit", help="Hard commit once after all imports into a target finish."),
    optimize: bool = typer.Option(
        False, "--optimize", help="Optimize the target once after import (includes a commit)."
    ),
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
        hidden=True,
    ),
    source_partitions: int = typer.Option(
        2,
        "--source-partitions",
        min=1,
        help="With --source-parquet: number of file groups, imported like source shards.",
    ),
    max_docs: int | None = typer.Option(
        None, "--max-docs", min=1, help="Reindex at most this many root documents, split across source shards by size."
    ),
    readers: int | None = typer.Option(None, "--readers", min=1, max=256, help="Reader threads per import."),
    writers: int | None = typer.Option(None, "--writers", min=1, max=256, help="Writer threads per import."),
    batch_size: int | None = typer.Option(
        None, "--batch-size", min=1, max=100_000, help="Output roots per update request."
    ),
    retries: int | None = typer.Option(
        None, "--retries", min=0, max=100, help="Attempts per request after a transient failure."
    ),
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

    if not all_shards and not shards and not source_url:
        rich.print("[error]❌  Either --shards or --all must be provided")
        raise typer.Exit(1)

    if source_parquet and (source_context or source_zk or source_url or per_shard):
        rich.print("[error]❌  Pick one source: --source-parquet or a Solr source")
        raise typer.Exit(1)

    if fqs is not None:
        if fq:
            raise typer.BadParameter("Use either --fq or --fqs")
        fq = _split(fqs)

    if source_where is not None:
        message = (
            "Set where in the target handler configuration. Request-time SQL is disabled."
            if source_parquet
            else "--source-where filters Parquet sources; use --fq for collections"
        )
        rich.print(f"[error]❌  {message}")
        raise typer.Exit(1)

    mapping = _read_mapping(mapping, mapping_file)
    if source_parquet:
        if (
            fq
            or query is not None
            or source_nested is not None
            or source_unique_key
            or include_stored_fields
            or qt != "/select"
            or fl is not None
            or sort is not None
            or timeout is not None
        ):
            raise typer.BadParameter("Solr query options cannot be used with --source-parquet")
        if not source_parquet.startswith(("/", "s3://")):
            raise typer.BadParameter("--source-parquet requires an absolute path or s3:// glob")
        if COLLECTION_PLACEHOLDER in source_parquet and not source_collection:
            raise typer.BadParameter("Specify --source for the {collection} placeholder")
    else:
        _validate_solr_params(qt, fl, sort, source_nested, source_unique_key, include_stored_fields)

    source_params: dict[str, dict[str, str]] = {}
    resolved_source_context = None
    if source_url:
        if source_collection or source_context or source_zk or shards or per_shard:
            raise typer.BadParameter("--source-url selects one core and cannot be combined with collection options")
        _validate_source_url(source_url)
        src_shards = [Shard(name="core", range="")]
        source_params["core"] = {Param.URL: source_url}
    else:
        if source_parquet:
            glob = for_collection(source_parquet, source_collection or "")
            source_coll, source_params = parquet_source_collection(
                source_collection or "parquet", glob, source_partitions
            )
            rich.print(f"[info]ℹ️  Reading from {escape(glob)}")
        else:
            if not source_collection:
                raise typer.BadParameter("Specify --source, --source-url or --source-parquet")
            if source_context:
                resolved_source_context = get_context(source_context)
                if not resolved_source_context:
                    raise typer.BadParameter(f"Source context {source_context} not found")
            source_coll = _resolve_collection(
                source_collection,
                cluster_state=cluster_state,
                context=resolved_source_context,
                zk_override=source_zk,
            )
            if not source_coll:
                raise typer.BadParameter(f"Source collection {source_collection} not found")

        src_shards = sorted(source_coll.shards, key=lambda s: s.name)
        if shards:
            shard_rules = parse_shard_spec(shards)
            src_shards = [shard for shard in src_shards if matches_shard_name(shard_rules, shard.name)]
        if not src_shards:
            raise typer.BadParameter("No source shards matched")

    import_params = {
        name: str(value)
        for name, value in {
            Param.READERS: readers,
            Param.WRITERS: writers,
            Param.BATCH_SIZE: batch_size,
            Param.RETRIES: retries,
            Param.MODE: mode,
            Param.MAPPING: mapping,
        }.items()
        if value is not None
    }

    engines: list[ReindexEngine] = []
    seen_targets = set()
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
            zk_override=target if target_zk else None,
        )

        if not target_coll:
            location = f" in {target}" if target else ""
            rich.print(f"[error]❌  Target collection {target_collection} not found{location}!")
            raise typer.Exit(1)

        tgt_shards = sorted(target_coll.shards, key=lambda s: s.name)
        if not tgt_shards:
            rich.print("[error]❌  Target collection has no shards")
            raise typer.Exit(1)

        leaders = _leaders_by_shard(tgt_shards)
        if any(not r or not r.base_url or not r.core or r.state != "active" for r in leaders.values()):
            raise typer.BadParameter("Every target shard needs an active leader")
        destination = tuple((r.base_url, r.core) for r in leaders.values())
        if destination in seen_targets:
            raise typer.BadParameter("The same target collection was selected more than once")
        seen_targets.add(destination)

        job_params = source_params
        same_cluster = not source_params and _same_cluster(
            resolved_source_context.zk if resolved_source_context else source_zk,
            resolved_target_context.zk if resolved_target_context else target,
        )
        if same_cluster and source_collection == target_collection:
            raise typer.BadParameter("Source and target must be distinct collections on the same cluster")
        if same_cluster and all_shards and not per_shard:
            # One receiving core reads all active source shards and routes writes across the target.
            shard_map = {tgt_shards[0].name: [Shard(name=source_collection, range="")]}
            job_params = {source_collection: {Param.SOURCE_COLLECTION: source_collection}}
        else:
            shard_map = _map_source_to_targets(src_shards, tgt_shards)

        try:
            if source_parquet and LATEST_RUN in source_parquet and not engines:
                await _resolve_latest_export(source_params, leaders, handler)
            busy_shards = await _detect_busy_shards(leaders, handler)
        except SolrException as exc:
            raise typer.Exit(1) from exc
        if busy_shards:
            if yes or no_ui:
                rich.print(
                    f"[error]❌  Dataimport is already running on {len(busy_shards)} shard(s) of "
                    f"{target or target_collection}"
                )
                raise typer.Exit(1)
            await _handle_busy_shards(busy_shards, leaders, handler)

        config = ReindexConfig(
            source_collection=source_collection or ("core" if source_url else "parquet"),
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
            source_params=job_params,
            query=query,
            source_nested=source_nested,
            source_unique_key=source_unique_key,
            include_stored_fields=include_stored_fields,
            clean=clean,
            command=Command.DELTA_IMPORT if delta_import else Command.FULL_IMPORT,
        )
        engines.append(ReindexEngine(shard_map, leaders, config))

    if clean:
        targets = ", ".join(
            f"{engine.label}/{target_collection}" if engine.label else target_collection for engine in engines
        )
        rich.print(f"[warning]⚠️  --clean will delete ALL documents in {escape(targets)} before import.")
    if not yes:
        _prompt_launch_when_idle()

    if no_ui:
        await _run_headless(engines)
    else:
        await ReindexApp(engines=engines).run_async()

    succeeded = [await _report(engine, commit or optimize, failed_ids_dir) for engine in engines]
    if not all(succeeded):
        raise typer.Exit(1)


def _split(value: str | None) -> list[str]:
    return [part.strip() for part in value.split(",") if part.strip()] if value else []


async def _run_headless(engines: list[ReindexEngine]) -> None:
    jobs = asyncio.gather(*(engine.run() for engine in engines))
    while not jobs.done():
        await asyncio.wait([jobs], timeout=HEADLESS_REPORT_SECONDS)
        for engine in engines:
            if engine.is_done:
                continue
            engine.sample()
            summary = engine.get_summary()
            eta = f" ETA {summary.eta_seconds:.0f}s" if summary.eta_seconds is not None else ""
            rich.print(
                f"[text]{escape(f'[{engine.name}]')} {summary.progress_text} "
                f"{summary.docs_per_second:,.0f} docs/s{eta} failed {summary.total_docs_failed:,} "
                f"updates {summary.update_requests:,} retries {summary.retries:,} elapsed {summary.elapsed_seconds:.0f}s"
            )
    await jobs


async def _report(engine: ReindexEngine, commit: bool, failed_ids_dir: Path) -> bool:
    summary = engine.get_summary()
    tag = escape(f"[{engine.name}]")
    if summary.failures:
        rich.print(f"[error]❌ {tag} {summary.failed_targets} target(s) failed:")
        for name, err in summary.failures:
            rich.print(f"  - {escape(name)}: {escape(err)}")
    if engine.failed_ids:
        failed_ids_dir.mkdir(parents=True, exist_ok=True)
        label = engine.name.replace("/", "_").replace("\\", "_")
        path = failed_ids_dir / f"failed-ids-{label}-{engine.target_collection}.txt"
        path.write_text("".join(f"{doc_id}\t{reason}\n" for doc_id, reason in engine.failed_ids))
        rich.print(f"[error]❌ {tag} {len(engine.failed_ids):,} document(s) failed; ids written to {path}")
    if summary.total_docs_failed > len(engine.failed_ids):
        rich.print(f"[error]❌ {tag} {summary.total_docs_failed:,} failed, {len(engine.failed_ids):,} IDs available")
    succeeded = (
        not summary.failures
        and not engine.failed_ids
        and not summary.total_docs_failed
        and summary.completed_targets == summary.total_targets
    )
    if succeeded:
        speed = (
            f" in {summary.elapsed_seconds:.1f}s ({summary.docs_per_second:,.0f} docs/s)"
            if summary.elapsed_seconds
            else ""
        )
        retries = "retry" if summary.retries == 1 else "retries"
        rich.print(
            f"[success]✅ {tag} Reindex completed: {summary.total_docs_fetched:,} fetched, "
            f"{summary.total_docs_processed:,} written{speed}, "
            f"{summary.update_requests:,} updates, {summary.retries:,} {retries}"
        )
    elif summary.running_targets or summary.pending_targets:
        rich.print(f"[warning]⚠️  {tag} Reindex incomplete. Started jobs may still be running.")
    if commit and summary.completed_targets == summary.total_targets and not summary.failures:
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
    rich.print(
        f"{marker} {escape(f'[{engine.name}]')} {engine.target_collection}: {found:,} root documents in the "
        f"target, {written:,} written by this reindex"
    )
