from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass

from rich.text import Text
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.widgets import DataTable, Footer, Header, Sparkline, Static
from textual import work

from solradm.api.models import Replica
from solradm.api.utils import send_request
from solradm.commands.collections.data_import import Progress, Response
from solradm.commands.collections.reindex_engine import ReindexEngine


PROGRESS_BAR_WIDTH = 30
RATE_POINTS = 90


def _bar(fraction: float, width: int = PROGRESS_BAR_WIDTH) -> str:
    filled = int(max(0.0, min(1.0, fraction)) * width)
    return "█" * filled + "░" * (width - filled)


def _format_eta(seconds: float | None) -> str:
    if seconds is None:
        return "--"
    minutes, secs = divmod(int(seconds), 60)
    return f"{minutes}m{secs:02d}s" if minutes else f"{secs}s"


class TargetPanel(Static):
    def update_engine(self, engine: ReindexEngine) -> None:
        summary = engine.get_summary()
        expected = summary.total_docs_expected or 0
        fraction = summary.total_docs_fetched / expected if expected else 0.0
        self.update(
            f"[b]{engine.name}[/b]  {_bar(fraction)} "
            f"{summary.progress_text}  "
            f"{summary.docs_per_second:,.0f} docs/s  ETA {_format_eta(summary.eta_seconds)}  "
            f"failed {summary.total_docs_failed:,}  updates {summary.update_requests:,}  "
            f"retries {summary.retries:,}  elapsed {summary.elapsed_seconds:.0f}s"
        )


class SummaryBar(Static):
    def update_summary(self, engines: list[ReindexEngine]) -> None:
        summaries = [engine.get_summary() for engine in engines]
        text = (
            f"Running: {sum(s.running_targets for s in summaries)}/{sum(s.total_targets for s in summaries)} | "
            f"Completed: {sum(s.completed_targets for s in summaries)} | "
            f"Failed: {sum(s.failed_targets for s in summaries)} | "
            f"Docs: {sum(s.total_docs_processed for s in summaries):,}"
        )
        self.update(text)


_STATUS_STYLES = {
    "pending": ("Pending", "dim"),
    "running": ("Running", "green"),
    "done": ("Done", "bold green"),
    "failed": ("Failed", "bold red"),
}


def _format_status(status: str) -> Text:
    label, style = _STATUS_STYLES.get(status, (status, ""))
    return Text(label, style=style)


def _format_elapsed(started_at: float | None, completed_at: float | None) -> str:
    if started_at is None:
        return ""
    end = completed_at or time.monotonic()
    elapsed = end - started_at
    minutes, seconds = divmod(int(elapsed), 60)
    if minutes:
        return f"{minutes}m{seconds:02d}s"
    return f"{seconds}s"


def _format_progress(source_shards) -> str:
    for s in source_shards:
        if s.status == "running":
            if s.docs_fetched or s.docs_total:
                total = f"/{s.docs_total:,}" if s.docs_total else ""
                return f"{s.docs_fetched:,}{total} read, {s.docs_processed:,} written"
            return "starting..."
    return ""


@dataclass
class BusyShardState:
    name: str
    leader: Replica | None
    status: str = "checking"
    progress: str = ""
    message: str = ""
    elapsed_ms: int | None = None


def _parse_busy_status(json_resp: dict) -> tuple[str, str]:
    status = str(json_resp.get("status", "")).lower()
    progress = json_resp.get(Response.PROGRESS)
    if progress:
        state = progress.get(Progress.STATE)
        fetched = progress.get(Progress.FETCHED, 0)
        expected = progress.get(Progress.EXPECTED)
        total = f"/{expected:,}" if expected is not None and expected >= 0 else ""
        written = progress.get(Progress.WRITTEN, 0)
        if status == "busy":
            return "running", f"{fetched:,}{total} read, {written:,} written"
        return ("done" if state == "COMPLETED" else "failed"), f"{written:,} written"
    if status != "busy":
        return "not_running", ""

    msgs = json_resp.get("statusMessages", {})
    processed = None
    total = None
    for k, v in msgs.items():
        if "processed" in str(k).lower():
            digits = "".join(ch for ch in str(v) if ch.isdigit())
            if digits:
                processed = int(digits)
        if "total" in str(k).lower():
            digits = "".join(ch for ch in str(v) if ch.isdigit())
            if digits:
                total = int(digits)

    if processed is None:
        return "running", "starting..."
    if total:
        pct = min(100, int(processed / total * 100))
        return "running", f"{processed:,}/{total:,} ({pct}%)"
    return "running", f"{processed:,}"


class ReindexApp(App):
    BINDINGS = [Binding("q", "quit_app", "Quit")]

    CSS = """
    SummaryBar {
        dock: top;
        height: 1;
        background: $surface;
        padding: 0 1;
    }
    TargetPanel {
        height: auto;
        padding: 0 1;
    }
    Sparkline {
        height: 3;
        margin: 0 1 1 1;
    }
    """

    def __init__(
        self,
        *,
        engines: list[ReindexEngine] | None = None,
        leaders: dict[str, Replica | None] | None = None,
        dataimport_handler: str = "/dataimport",
    ) -> None:
        super().__init__()
        self._engines = engines or []
        self._leaders = leaders or {}
        self._busy_states = [BusyShardState(name=name, leader=leader) for name, leader in sorted(self._leaders.items())]
        self._busy_stop = asyncio.Event()
        self._busy_started_at: float | None = None
        self._dataimport_handler = (
            dataimport_handler if dataimport_handler.startswith("/") else f"/{dataimport_handler}"
        )
        self._col_keys: dict[str, object] = {}
        self._auto_exit_at: float | None = None

    def compose(self) -> ComposeResult:
        yield Header()
        yield SummaryBar()
        for index in range(len(self._engines)):
            yield TargetPanel(id=f"panel-{index}")
            yield Sparkline([0], id=f"rate-{index}")
        yield DataTable(cursor_type="row")
        yield Footer()

    def on_mount(self) -> None:
        table = self.query_one(DataTable)
        columns = [
            ("Target Shard", 20),
            ("Status", 10),
            ("Source", 20),
            ("Progress", 40),
            ("Sources Done", 14),
            ("Elapsed", 10),
            ("Details", 48),
        ]
        for label, width in columns:
            key = table.add_column(label, width=width)
            self._col_keys[label] = key

        if self._engines:
            for engine in self._engines:
                for target in engine.get_state():
                    table.add_row(
                        self._row_label(engine, target.name),
                        _format_status("pending"),
                        "",
                        "",
                        f"0/{target.sources_total}",
                        "",
                        "",
                        key=self._row_key(engine, target.name),
                    )
            self._start_engine()
        else:
            self._busy_started_at = time.monotonic()
            for shard in self._busy_states:
                table.add_row(
                    shard.name,
                    _format_status("pending"),
                    "",
                    "",
                    "-",
                    "",
                    "",
                    key=shard.name,
                )
            self._start_busy_polling()

        self.set_interval(0.2, self._refresh_table)

    @staticmethod
    def _row_key(engine: ReindexEngine, shard: str) -> str:
        return f"{engine.label}/{shard}"

    @staticmethod
    def _row_label(engine: ReindexEngine, shard: str) -> str:
        return f"{engine.label} {shard}" if engine.label else shard

    @work(thread=False)
    async def _start_engine(self) -> None:
        await asyncio.gather(*(engine.run() for engine in self._engines))

    @work(thread=False)
    async def _start_busy_polling(self) -> None:
        while not self._busy_stop.is_set():
            await asyncio.gather(*(self._poll_busy_shard(shard) for shard in self._busy_states))
            await asyncio.sleep(1.0)

    async def _poll_busy_shard(self, shard: BusyShardState) -> None:
        if not shard.leader or not shard.leader.base_url:
            shard.status = "failed"
            shard.progress = ""
            shard.message = "No leader/base URL"
            return

        try:
            response = await send_request(
                shard.leader.base_url,
                f"/{shard.leader.core}{self._dataimport_handler}",
                params={"command": "status", "wt": "json"},
            )
            busy_status, shard.progress = _parse_busy_status(response)
            shard.status = "done" if busy_status == "not_running" else busy_status
            progress = response.get(Response.PROGRESS, {})
            shard.elapsed_ms = progress.get(Progress.ELAPSED_MS)
            if progress:
                shard.message = str(
                    progress.get(Progress.ERROR)
                    or (
                        f"{progress.get(Progress.DOCS_PER_SECOND, 0):,} docs/s, "
                        f"{progress.get(Progress.FAILED, 0):,} failed, {progress.get(Progress.RETRIES, 0):,} retries"
                    )
                )
            else:
                shard.message = str(response.get(Response.STATUS_MESSAGES, ""))[:200]
        except Exception as exc:
            shard.status = "failed"
            shard.progress = ""
            shard.message = str(exc)

    def _refresh_table(self) -> None:
        table = self.query_one(DataTable)
        summary_bar = self.query_one(SummaryBar)

        if not self._engines:
            running_targets = sum(1 for shard in self._busy_states if shard.status == "running")
            failed_targets = sum(1 for shard in self._busy_states if shard.status == "failed")
            completed_targets = sum(1 for shard in self._busy_states if shard.status == "done")
            summary_bar.update(
                f"Running: {running_targets}/{len(self._busy_states)} | "
                f"Completed: {completed_targets} | "
                f"Failed: {failed_targets} | "
                "Docs: n/a"
            )
            for shard in self._busy_states:
                table.update_cell(shard.name, self._col_keys["Status"], _format_status(shard.status))
                table.update_cell(shard.name, self._col_keys["Progress"], shard.progress)
                table.update_cell(
                    shard.name,
                    self._col_keys["Elapsed"],
                    _format_eta(shard.elapsed_ms / 1000)
                    if shard.elapsed_ms is not None
                    else _format_elapsed(self._busy_started_at, None),
                )
                if shard.message:
                    table.update_cell(shard.name, self._col_keys["Details"], shard.message)
            return

        summary_bar.update_summary(self._engines)
        for index, engine in enumerate(self._engines):
            engine.sample()
            self.query_one(f"#panel-{index}", TargetPanel).update_engine(engine)
            self.query_one(f"#rate-{index}", Sparkline).data = engine.rate_history()[-RATE_POINTS:] or [0]

        for engine, target in ((engine, target) for engine in self._engines for target in engine.get_state()):
            row = self._row_key(engine, target.name)
            table.update_cell(
                row,
                self._col_keys["Status"],
                _format_status(target.status),
            )
            table.update_cell(
                row,
                self._col_keys["Source"],
                target.current_source or "",
            )
            table.update_cell(
                row,
                self._col_keys["Progress"],
                _format_progress(target.source_shards),
            )
            done_failed = f"{target.sources_done}/{target.sources_total}"
            if target.sources_failed:
                done_failed += f" ({target.sources_failed} failed)"
            table.update_cell(
                row,
                self._col_keys["Sources Done"],
                done_failed,
            )
            table.update_cell(
                row,
                self._col_keys["Elapsed"],
                _format_elapsed(target.started_at, target.completed_at),
            )
            if target.error:
                table.update_cell(
                    row,
                    self._col_keys["Details"],
                    Text(target.error, style="red"),
                )

        if all(engine.is_done for engine in self._engines):
            if self._auto_exit_at is None:
                self._auto_exit_at = time.monotonic() + 1.0
            elif time.monotonic() >= self._auto_exit_at:
                self.exit()

    def action_quit_app(self) -> None:
        self._busy_stop.set()
        for engine in self._engines:
            engine.request_cancel()
        self.exit()


BusyDataimportApp = ReindexApp
