from __future__ import annotations

from enum import StrEnum


class Command(StrEnum):
    FULL_IMPORT = "full-import"
    ABORT = "abort"
    STATUS = "status"
    FAILED = "failed"
    RESOLVE = "resolve"


class Param(StrEnum):
    COMMAND = "command"
    RESPONSE_FORMAT = "wt"
    URL = "url"
    REQUEST_HANDLER = "qt"
    FIELD_LIST = "fl"
    SORT = "sort"
    FILTERS = "fqs"
    TIMEOUT = "timeout"
    PAGE_SIZE = "rows"
    MAX_DOCS = "maxDocs"
    READERS = "readers"
    WRITERS = "writers"
    BATCH_SIZE = "batchSize"
    RETRIES = "retries"
    MODE = "mode"
    CLEAN = "clean"
    COMMIT = "commit"
    OPTIMIZE = "optimize"
    PARQUET = "parquet"
    WHERE = "where"
    FILE_PARTITION = "filePartition"
    FILE_PARTITIONS = "filePartitions"


class Response(StrEnum):
    STATUS = "status"
    STATUS_MESSAGES = "statusMessages"
    PROGRESS = "progress"
    FAILED = "failed"
    RESOLVED_PARQUET = "parquet"


class Progress(StrEnum):
    STATE = "state"
    EXPECTED = "expected"
    WRITTEN = "written"
    FAILED = "failed"
    ERROR = "error"


class Mode(StrEnum):
    STRICT = "strict"
    LENIENT = "lenient"


BUSY = "busy"
JSON = "json"
UNSUCCESSFUL_STATES = frozenset({"FAILED", "ABORTED"})


def command(name: Command) -> dict[str, str]:
    return {Param.COMMAND: name, Param.RESPONSE_FORMAT: JSON}
