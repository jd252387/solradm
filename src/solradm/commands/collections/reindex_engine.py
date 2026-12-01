from __future__ import annotations

import asyncio
import re
import time
from collections import deque
from dataclasses import dataclass, field
from typing import List, Literal, Sequence
from urllib.parse import quote, urlparse, urlunparse

from solradm.api.models import Collection, Replica, Shard
from solradm.api.utils import get_host_with_scheme, send_request
from solradm.commands.collections.data_import import (
    BUSY,
    UNSUCCESSFUL_STATES,
    Command,
    Param,
    Progress,
    Response,
    command,
)
from solradm.config import settings

RATE_WINDOW_SECONDS = 5.0
RATE_SAMPLES = 120


@dataclass
class SourceShardState:
    name: str
    doc_count: int | None = None
    docs_processed: int = 0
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
    sort: str
    qt: str
    fl: str
    timeout: int
    commit: bool
    optimize: bool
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
    total_docs_failed: int = 0
    docs_per_second: float = 0.0
    eta_seconds: float | None = None
    elapsed_seconds: float = 0.0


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
    if not auth:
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
    netloc = parsed.hostname
    if parsed.port:
        netloc = f"{netloc}:{parsed.port}"
    netloc = f"{encoded_user}:{encoded_password}@{netloc}"

    return urlunparse(parsed._replace(netloc=netloc))


async def _get_shard_doc_count(
    source_replica: Replica,
    fq: List[str] | None,
) -> int:
    if not source_replica.base_url or not source_replica.core:
        return 0
    params = {
        "q": "*:*",
        "rows": "0",
        "wt": "json",
        "distrib": "false",
    }
    if fq:
        params["fq"] = fq
    resp = await send_request(
        source_replica.base_url,
        f"/{source_replica.core}/select",
        params=params,
    )
    return resp.get("response", {}).get("numFound", 0)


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


def _source_replica(shard: Shard) -> Replica | None:
    return next((r for r in shard.replicas if r.leader), None) or next(
        (r for r in shard.replicas if r.base_url and r.core), None
    )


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
        self._dataimport_path = f"{config.handler}"
        self.failed_ids: list[tuple[str, str]] = []
        self._started_at: float | None = None
        self._finished_at: float | None = None
        self._samples: deque[tuple[float, int]] = deque(maxlen=RATE_SAMPLES)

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
            self._target_states.append(
                TargetShardState(name=target_name, source_shards=source_states)
            )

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
        failed = sum(1 for t in self._target_states if t.status == "failed")
        running = sum(1 for t in self._target_states if t.status == "running")
        pending = sum(1 for t in self._target_states if t.status == "pending")
        total_docs = self._processed()
        total_expected = sum(s.docs_expected for s in self._source_states())
        total_failed = sum(s.docs_failed for s in self._source_states())
        rate = self._rate()
        if self.is_done:
            eta = 0.0
        elif rate > 0:
            eta = max(0, total_expected - total_docs - total_failed) / rate
        else:
            eta = None
        failures = [
            (t.name, t.error or "Unknown error")
            for t in self._target_states
            if t.status == "failed"
        ]
        return ReindexSummary(
            total_targets=len(self._target_states),
            completed_targets=completed,
            failed_targets=failed,
            running_targets=running,
            pending_targets=pending,
            total_docs_processed=total_docs,
            failures=failures,
            total_docs_expected=total_expected,
            total_docs_failed=total_failed,
            docs_per_second=rate,
            eta_seconds=eta,
            elapsed_seconds=self._elapsed(),
        )

    def sample(self) -> None:
        self._samples.append((time.monotonic(), self._processed()))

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

    def _rate(self) -> float:
        if self.is_done:
            elapsed = self._elapsed()
            return self._processed() / elapsed if elapsed > 0 else 0.0
        now = time.monotonic()
        recent = [point for point in self._samples if point[0] >= now - RATE_WINDOW_SECONDS]
        if len(recent) < 2 or recent[-1][0] <= recent[0][0]:
            return 0.0
        return (recent[-1][1] - recent[0][1]) / (recent[-1][0] - recent[0][0])

    def request_cancel(self) -> None:
        self._cancelled = True

    @property
    def is_done(self) -> bool:
        return self._done_event.is_set()

    async def run(self) -> None:
        self._started_at = time.monotonic()
        try:
            if self._config.max_docs is not None:
                await self._assign_quotas()
            await asyncio.gather(
                *(self._run_target(target) for target in self._target_states)
            )
        finally:
            self._finished_at = time.monotonic()
            self._done_event.set()

    async def _assign_quotas(self) -> None:
        states = {s.name: s for t in self._target_states for s in t.source_shards}
        if self._config.source_params:
            share, extra = divmod(self._config.max_docs, len(states))
            for index, state in enumerate(states.values()):
                state.max_docs = share + (1 if index < extra else 0)
            return
        for name, state in states.items():
            replica = _source_replica(self._source_shard_objects[name])
            state.doc_count = await _get_shard_doc_count(replica, self._config.fq) if replica else 0
        quotas = split_quota(self._config.max_docs, {n: s.doc_count or 0 for n, s in states.items()})
        for name, quota in quotas.items():
            states[name].max_docs = quota

    async def _run_target(self, target: TargetShardState) -> None:
        if self._cancelled:
            return

        target.status = "running"
        target.started_at = time.monotonic()

        leader = self._leaders.get(target.name)
        if not leader or not leader.base_url:
            target.status = "failed"
            target.error = f"No leader with a base URL found for target shard {target.name}"
            target.completed_at = time.monotonic()
            return

        fq_param = ",".join(self._config.fq) if self._config.fq else None

        for source_state in target.source_shards:
            if self._cancelled:
                target.status = "failed"
                target.error = "Cancelled"
                target.completed_at = time.monotonic()
                return

            target.current_source = source_state.name
            source_state.status = "running"

            try:
                if source_state.name in self._config.source_params:
                    if source_state.max_docs == 0:
                        source_state.status = "done"
                        continue
                    params = self._base_params(source_state)
                    params.update(self._config.source_params[source_state.name])
                    await send_request(leader.base_url, f'/{leader.core}{self._dataimport_path}', params=params)
                    await self._poll_dataimport(source_state, leader.base_url, f'/{leader.core}{self._dataimport_path}')
                    source_state.status = "done"
                    continue

                source_replica = _source_replica(self._source_shard_objects[source_state.name])
                if not source_replica or not source_replica.base_url or not source_replica.core:
                    raise RuntimeError(f"No usable replica found for source shard {source_state.name}")

                if source_state.doc_count is None:
                    source_state.doc_count = await _get_shard_doc_count(source_replica, self._config.fq)
                if source_state.max_docs == 0:
                    source_state.status = "done"
                    continue

                source_core_url = (
                    get_host_with_scheme(source_replica.base_url, "http").rstrip("/")
                    + f"/{source_replica.core}"
                )
                source_core_url = _with_basic_auth(source_core_url)

                params = self._base_params(source_state)
                params.update({
                    Param.URL: source_core_url,
                    Param.REQUEST_HANDLER: self._config.qt,
                    Param.FIELD_LIST: self._config.fl,
                    Param.SORT: self._config.sort,
                })
                if fq_param:
                    params[Param.FILTERS] = fq_param

                await send_request(leader.base_url, f'/{leader.core}{self._dataimport_path}', params=params)
                await self._poll_dataimport(source_state, leader.base_url, f'/{leader.core}{self._dataimport_path}')

                source_state.status = "done"

            except Exception as e:
                source_state.status = "failed"
                source_state.error = str(e)
                target.status = "failed"
                target.error = f"Source {source_state.name}: {e}"
                target.completed_at = time.monotonic()
                return

        target.status = "done"
        target.current_source = None
        target.completed_at = time.monotonic()

    def _base_params(self, source_state: SourceShardState) -> dict:
        params = {
            **command(Command.FULL_IMPORT),
            Param.CLEAN: "false",
            Param.COMMIT: str(self._config.commit).lower(),
            Param.OPTIMIZE: str(self._config.optimize).lower(),
            Param.TIMEOUT: self._config.timeout,
        }
        if self._config.rows is not None:
            params[Param.PAGE_SIZE] = self._config.rows
        params.update(self._config.extra_params)
        if source_state.max_docs is not None:
            params[Param.MAX_DOCS] = source_state.max_docs
        return params

    async def _poll_dataimport(
        self, source: SourceShardState, base_url: str, path: str
    ) -> None:
        while True:
            if self._cancelled:
                return
            stat = await send_request(base_url, path, params=command(Command.STATUS))
            source.docs_processed, source.docs_total, status = _parse_status(stat)
            progress = _progress(stat)
            source.docs_failed = int(progress.get(Progress.FAILED) or 0)
            if status != BUSY:
                break
            await asyncio.sleep(self._get_poll_interval())
        state = progress.get(Progress.STATE)
        if state in UNSUCCESSFUL_STATES:
            raise RuntimeError(progress.get(Progress.ERROR) or f"import {state.lower()}")
        if source.docs_failed:
            failed = await send_request(base_url, path, params=command(Command.FAILED))
            self.failed_ids.extend(
                (str(failure.get("id")), str(failure.get("reason"))) for failure in failed.get(Response.FAILED, [])
            )

    def _get_poll_interval(self) -> float:
        running = sum(1 for t in self._target_states if t.status == "running")
        if running <= 100:
            return 1.0
        elif running <= 200:
            return 2.0
        else:
            return 3.0
