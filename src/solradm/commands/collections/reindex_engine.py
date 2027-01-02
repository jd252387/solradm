from __future__ import annotations

import asyncio
import re
import time
from collections import deque
from dataclasses import dataclass, field
from typing import List, Literal
from urllib.parse import quote, urlparse, urlunparse

from aiohttp import ClientError

from solradm.api.models import Replica, Shard
from solradm.api.utils import send_request
from solradm.commands.collections.data_import import (
    BUSY,
    BUSY_RESPONSE,
    Command,
    Param,
    Progress,
    Response,
    command,
)
from solradm.config import settings
from solradm.exceptions.solr_exception import SolrException

RATE_WINDOW_SECONDS = 5.0
RATE_SAMPLES = 120
ROOTS_ONLY = "-_nest_path_:*"


@dataclass
class SourceShardState:
    name: str
    doc_count: int | None = None
    docs_processed: int = 0
    docs_fetched: int = 0
    retries: int = 0
    update_requests: int = 0
    docs_total: int | None = None
    docs_failed: int = 0
    max_docs: int | None = None
    status: Literal["pending", "running", "done", "failed"] = "pending"
    error: str | None = None

    @property
    def docs_expected(self) -> int:
        for known in (self.docs_total, self.max_docs, self.doc_count):
            if known is not None:
                return known
        return 0


@dataclass
class TargetShardState:
    name: str
    source_shards: list[SourceShardState] = field(default_factory=list)
    current_source: str | None = None
    status: Literal["pending", "running", "done", "failed"] = "pending"
    started_at: float | None = None
    completed_at: float | None = None
    error: str | None = None

    @property
    def sources_done(self) -> int:
        return sum(1 for s in self.source_shards if s.status == "done")

    @property
    def sources_failed(self) -> int:
        return sum(1 for s in self.source_shards if s.status == "failed")

    @property
    def sources_total(self) -> int:
        return len(self.source_shards)


@dataclass
class ReindexConfig:
    source_collection: str
    target_collection: str
    handler: str
    fq: list[str] | None
    rows: int | None
    sort: str | None
    qt: str
    fl: str | None
    timeout: int | None
    commit: bool
    optimize: bool
    query: str | None = None
    source_nested: bool | None = None
    source_unique_key: str | None = None
    include_stored_fields: bool = False
    clean: bool = False
    command: Command = Command.FULL_IMPORT
    label: str = ""
    max_docs: int | None = None
    extra_params: dict[str, str] = field(default_factory=dict)
    source_params: dict[str, dict[str, str]] = field(default_factory=dict)


@dataclass
class ReindexSummary:
    total_targets: int
    completed_targets: int
    failed_targets: int
    running_targets: int
    pending_targets: int
    total_docs_processed: int
    failures: list[tuple[str, str]]
    total_docs_expected: int = 0
    total_docs_fetched: int = 0
    retries: int = 0
    update_requests: int = 0
    total_docs_failed: int = 0
    docs_per_second: float = 0.0
    eta_seconds: float | None = None
    elapsed_seconds: float = 0.0

    @property
    def progress_text(self) -> str:
        total = f"/{self.total_docs_expected:,}" if self.total_docs_expected else ""
        return f"{self.total_docs_fetched:,}{total} fetched, {self.total_docs_processed:,} written"


def _progress(json_resp: dict) -> dict:
    progress = json_resp.get(Response.PROGRESS)
    return progress if isinstance(progress, dict) else {}


def _parse_status(json_resp: dict) -> tuple[int, int | None, str | None]:
    status = json_resp.get(Response.STATUS)
    progress = _progress(json_resp)
    if progress:
        expected = progress.get(Progress.EXPECTED)
        known = expected is not None and int(expected) >= 0
        return int(progress.get(Progress.WRITTEN, 0)), (int(expected) if known else None), status
    msgs = json_resp.get(Response.STATUS_MESSAGES, {})
    percent = None
    processed = None
    for k, v in msgs.items():
        match = re.search(r"(\d+)", str(v))
        if not match:
            continue
        num = int(match.group(1))
        lk = k.lower()
        if "percent" in lk:
            percent = num
        elif "processed" in lk:
            processed = num
    if percent is not None:
        return percent, 100, status
    return processed or 0, None, status


def _with_basic_auth(url: str) -> str:
    auth = settings.get("auth")
    if not auth or not url.lower().startswith("https://"):
        return url

    user = settings.auth.user
    password = settings.auth.password

    if user is None or password is None:
        return url

    parsed = urlparse(url)
    if not parsed.hostname:
        return url

    encoded_user = quote(str(user), safe="")
    encoded_password = quote(str(password), safe="")
    netloc = f"{encoded_user}:{encoded_password}@{parsed.netloc}"

    return urlunparse(parsed._replace(netloc=netloc))


async def _get_shard_doc_count(source_replica: Replica, config: ReindexConfig) -> int:
    params = {
        "q": config.query or "*:*",
        "rows": "0",
        "wt": "json",
        "distrib": "false",
    }
    filters = list(config.fq or [])
    if config.source_nested:
        filters.append(ROOTS_ONLY)
    if filters:
        params["fq"] = filters
    resp = await send_request(
        source_replica.base_url,
        f"/{source_replica.core}/select",
        params=params,
    )
    return int(resp["response"]["numFound"])


def split_quota(total: int, counts: dict[str, int]) -> dict[str, int]:
    available = sum(counts.values())
    if available <= total:
        return dict(counts)
    quotas = {name: total * count // available for name, count in counts.items()}
    leftover = total - sum(quotas.values())
    for name in sorted(counts, key=lambda n: counts[n] - quotas[n], reverse=True):
        if leftover == 0:
            break
        if quotas[name] < counts[name]:
            quotas[name] += 1
            leftover -= 1
    return quotas


def _source_replica(shard: Shard) -> Replica:
    replicas = [r for r in shard.replicas if r.state == "active" and r.base_url and r.core]
    if not replicas:
        raise RuntimeError(f"No usable replica found for source shard {shard.name}")
    return next((r for r in replicas if r.leader), replicas[0])


class ReindexEngine:
    def __init__(
        self,
        shard_map: dict[str, List[Shard]],
        leaders: dict[str, Replica | None],
        config: ReindexConfig,
    ):
        self._config = config
        self._leaders = leaders
        self._cancelled = False
        self._done_event = asyncio.Event()
        self._error: str | None = None
        self.failed_ids: list[tuple[str, str]] = []
        self._started_at: float | None = None
        self._finished_at: float | None = None
        self._samples: deque[tuple[float, int, int]] = deque(maxlen=RATE_SAMPLES)

        # Build target states from shard_map
        self._target_states: list[TargetShardState] = []
        # Store source shard objects for replica lookup
        self._source_shard_objects: dict[str, Shard] = {}

        for target_name in sorted(shard_map.keys()):
            source_shards_for_target = shard_map[target_name]
            source_states = []
            for shard in source_shards_for_target:
                self._source_shard_objects[shard.name] = shard
                source_states.append(SourceShardState(name=shard.name))
            self._target_states.append(TargetShardState(name=target_name, source_shards=source_states))

    @property
    def label(self) -> str:
        return self._config.label

    @property
    def name(self) -> str:
        return self._config.label or self._config.target_collection

    @property
    def target_collection(self) -> str:
        return self._config.target_collection

    @property
    def leaders(self) -> dict[str, Replica | None]:
        return self._leaders

    def get_state(self) -> list[TargetShardState]:
        return self._target_states

    def _source_states(self) -> list[SourceShardState]:
        return [s for t in self._target_states for s in t.source_shards]

    def _processed(self) -> int:
        return sum(s.docs_processed for s in self._source_states())

    def get_summary(self) -> ReindexSummary:
        completed = sum(1 for t in self._target_states if t.status == "done")
        running = sum(1 for t in self._target_states if t.status == "running")
        pending = sum(1 for t in self._target_states if t.status == "pending")
        total_docs = self._processed()
        sources = self._source_states()
        total_expected = sum(s.docs_expected for s in sources)
        total_failed = sum(s.docs_failed for s in sources)
        total_fetched = sum(s.docs_fetched for s in sources)
        rate = self._rate()
        if self.is_done:
            eta = 0.0
        elif total_expected > total_fetched and (read_rate := self._rate(fetched=True)) > 0:
            eta = (total_expected - total_fetched) / read_rate
        else:
            eta = None
        failures = [(t.name, t.error or "Unknown error") for t in self._target_states if t.status == "failed"]
        if self._error:
            failures.append((self.target_collection, self._error))
        return ReindexSummary(
            total_targets=len(self._target_states),
            completed_targets=completed,
            failed_targets=len(failures),
            running_targets=running,
            pending_targets=pending,
            total_docs_processed=total_docs,
            failures=failures,
            total_docs_expected=total_expected,
            total_docs_fetched=total_fetched,
            retries=sum(s.retries for s in sources),
            update_requests=sum(s.update_requests for s in sources),
            total_docs_failed=total_failed,
            docs_per_second=rate,
            eta_seconds=eta,
            elapsed_seconds=self._elapsed(),
        )

    def sample(self) -> None:
        self._samples.append((time.monotonic(), self._processed(), sum(s.docs_fetched for s in self._source_states())))

    def rate_history(self) -> list[float]:
        points = list(self._samples)
        return [
            max(0.0, (later[1] - earlier[1]) / (later[0] - earlier[0]))
            for earlier, later in zip(points, points[1:])
            if later[0] > earlier[0]
        ]

    def _elapsed(self) -> float:
        if self._started_at is None:
            return 0.0
        return (self._finished_at or time.monotonic()) - self._started_at

    def _rate(self, *, fetched: bool = False) -> float:
        if self.is_done:
            elapsed = self._elapsed()
            return self._processed() / elapsed if elapsed > 0 else 0.0
        now = time.monotonic()
        recent = [point for point in self._samples if point[0] >= now - RATE_WINDOW_SECONDS]
        if len(recent) < 2 or recent[-1][0] <= recent[0][0]:
            return 0.0
        index = 2 if fetched else 1
        return (recent[-1][index] - recent[0][index]) / (recent[-1][0] - recent[0][0])

    def request_cancel(self) -> None:
        self._cancelled = True

    @property
    def is_done(self) -> bool:
        return self._done_event.is_set()

    async def run(self) -> None:
        self._started_at = time.monotonic()
        self.sample()
        try:
            if not self._config.source_params:
                # Fail before cleaning if any selected source shard has no active replica.
                for shard in self._source_shard_objects.values():
                    _source_replica(shard)
            if self._config.max_docs is not None:
                await self._assign_quotas(self._config.max_docs)

            # Let the handler validate the first job (including jq) before it cleans.
            # No other writer may start until that job has finished.
            if self._config.clean:
                target, source = next((t, s) for t in self._target_states for s in t.source_shards if s.max_docs != 0)
                await self._run_source(target, source, clean=True)
                if target.status == "failed":
                    return
            await asyncio.gather(*(self._run_target(target) for target in self._target_states))

            if self._cancelled or any(t.status != "done" for t in self._target_states):
                return
            # A single import commits in the handler. Parallel jobs share one final commit.
            if self._config.optimize or (self._config.commit and len(self._source_shard_objects) > 1):
                action = "optimize" if self._config.optimize else "commit"
                leader = self._leaders[self._target_states[0].name]
                await send_request(
                    leader.base_url, f"/{self.target_collection}/update", method="POST", json_body={action: {}}
                )
        except (ClientError, OSError, SolrException, RuntimeError, ValueError, KeyError) as exc:
            self._error = str(exc)
        finally:
            self._finished_at = time.monotonic()
            self._done_event.set()

    async def _assign_quotas(self, limit: int) -> None:
        states = self._source_states()
        if len(states) == 1 or self._config.source_params:
            share, extra = divmod(limit, len(states))
            for index, state in enumerate(states):
                state.max_docs = share + (1 if index < extra else 0)
            return
        for state in states:
            replica = _source_replica(self._source_shard_objects[state.name])
            state.doc_count = await _get_shard_doc_count(replica, self._config)
        quotas = split_quota(limit, {s.name: s.doc_count for s in states})
        for state in states:
            state.max_docs = quotas[state.name]
        if self._config.clean and not any(quotas.values()):
            states[0].max_docs = limit

    async def _run_target(self, target: TargetShardState) -> None:
        for source in target.source_shards:
            if source.status == "done" or source.max_docs == 0:
                source.status = "done"
                continue
            await self._run_source(target, source)
            if target.status == "failed":
                return
        target.status = "done"
        target.current_source = None
        target.completed_at = time.monotonic()

    async def _run_source(self, target: TargetShardState, source: SourceShardState, *, clean: bool = False) -> None:
        target.status = "running"
        target.started_at = target.started_at or time.monotonic()
        target.current_source = source.name
        source.status = "running"
        try:
            if self._cancelled:
                raise RuntimeError("Cancelled")
            leader = self._leaders.get(target.name)
            if not leader or not leader.base_url or not leader.core:
                raise RuntimeError(f"No usable leader for target shard {target.name}")
            path = f"/{leader.core}{self._config.handler}"
            start = await send_request(
                leader.base_url, path, method="POST", form_body=self._import_params(source, clean)
            )
            if start.get(Response.IMPORT_RESPONSE) == BUSY_RESPONSE:
                raise RuntimeError("Another import is already running on this core")
            await self._poll_dataimport(source, leader.base_url, path, start)
            source.status = "done"
        except Exception as exc:
            source.status = "failed"
            source.error = str(exc)
            target.status = "failed"
            target.error = f"Source {source.name}: {exc}"
            target.completed_at = time.monotonic()

    def _import_params(self, source: SourceShardState, clean: bool) -> dict:
        config = self._config
        params = {
            **command(config.command),
            Param.CLEAN: str(clean).lower(),
            Param.COMMIT: str(config.commit and not config.optimize and len(self._source_shard_objects) == 1).lower(),
            **config.extra_params,
        }
        if config.rows is not None:
            params[Param.PAGE_SIZE] = config.rows
        if source.max_docs is not None:
            params[Param.MAX_DOCS] = source.max_docs
        if source.name in config.source_params:
            params.update(config.source_params[source.name])
        else:
            replica = _source_replica(self._source_shard_objects[source.name])
            url = replica.base_url.rstrip("/") + "/" + replica.core
            params[Param.URL] = _with_basic_auth(url if "://" in url else "http://" + url)

        if Param.PARQUET not in params:
            options = {
                Param.REQUEST_HANDLER: config.qt,
                Param.FIELD_LIST: config.fl,
                Param.SORT: config.sort,
                Param.QUERY: config.query,
                Param.TIMEOUT: config.timeout,
                Param.SOURCE_UNIQUE_KEY: config.source_unique_key,
            }
            params.update({name: value for name, value in options.items() if value is not None})
            if config.fq:
                params[Param.FILTER] = config.fq
            if config.source_nested is not None:
                params[Param.SOURCE_NESTED] = str(config.source_nested).lower()
            if config.include_stored_fields:
                params[Param.INCLUDE_STORED_FIELDS] = "true"
        return params

    async def _poll_dataimport(self, source: SourceShardState, base_url: str, path: str, start: dict) -> None:
        stat = start if _progress(start) else await send_request(base_url, path, params=command(Command.STATUS))
        started_at = _progress(stat).get(Progress.STARTED_AT)
        while True:
            if self._cancelled:
                raise RuntimeError("Stopped monitoring import")
            progress = _progress(stat)
            if started_at and started_at != progress.get(Progress.STARTED_AT):
                raise RuntimeError("Import was replaced or lost on the target core")
            source.docs_processed, source.docs_total, status = _parse_status(stat)
            source.docs_failed = int(progress.get(Progress.FAILED) or 0)
            source.docs_fetched = int(progress.get(Progress.FETCHED, source.docs_processed + source.docs_failed))
            source.retries = int(progress.get(Progress.RETRIES) or 0)
            source.update_requests = int(progress.get(Progress.UPDATE_REQUESTS) or 0)
            if status != BUSY:
                break
            await asyncio.sleep(self._get_poll_interval())
            stat = await send_request(base_url, path, params=command(Command.STATUS))

        state = progress.get(Progress.STATE)
        if source.docs_failed or state == "COMPLETED_WITH_FAILURES":
            failed = await send_request(base_url, path, params=command(Command.FAILED))
            if started_at and started_at != _progress(failed).get(Progress.STARTED_AT):
                raise RuntimeError("Import was replaced before failed IDs could be retrieved")
            self.failed_ids.extend(
                (str(item.get("id")), str(item.get("reason"))) for item in failed.get(Response.FAILED, [])
            )
        if status != "idle":
            raise RuntimeError(f"Unexpected import status: {status}")
        if state == "COMPLETED_WITH_FAILURES" and source.docs_failed:
            return  # Report rejected rows after the remaining source jobs finish.
        if progress and state != "COMPLETED":
            raise RuntimeError(progress.get(Progress.ERROR) or f"import {str(state).lower()}")
        if not progress and Response.STATUS_MESSAGES not in stat:
            raise RuntimeError("Missing import status on the target core")

    def _get_poll_interval(self) -> float:
        running = sum(1 for t in self._target_states if t.status == "running")
        if running <= 100:
            return 1.0
        elif running <= 200:
            return 2.0
        else:
            return 3.0
