from __future__ import annotations

from enum import StrEnum


class Command(StrEnum):
    FULL_IMPORT = "full-import"
    DELTA_IMPORT = "delta-import"
    ABORT = "abort"
    STATUS = "status"
    FAILED = "failed"
    RESOLVE = "resolve"


class Param(StrEnum):
    COMMAND = "command"
    RESPONSE_FORMAT = "wt"
    URL = "url"
    SOURCE_COLLECTION = "sourceCollection"
    SOURCE_UNIQUE_KEY = "sourceUniqueKey"
    SOURCE_NESTED = "sourceNested"
    INCLUDE_STORED_FIELDS = "includeStoredFields"
    MAPPING = "mapping"
    REQUEST_HANDLER = "qt"
    FIELD_LIST = "fl"
    SORT = "sort"
    QUERY = "q"
    FILTER = "fq"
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
    PARQUET = "parquet"
    FILE_PARTITION = "filePartition"
    FILE_PARTITIONS = "filePartitions"


class Response(StrEnum):
    STATUS = "status"
    IMPORT_RESPONSE = "importResponse"
    STATUS_MESSAGES = "statusMessages"
    PROGRESS = "progress"
    FAILED = "failed"
    RESOLVED_PARQUET = "parquet"


class Progress(StrEnum):
    STATE = "state"
    EXPECTED = "expected"
    FETCHED = "fetched"
    WRITTEN = "written"
    FAILED = "failed"
    RETRIES = "retries"
    UPDATE_REQUESTS = "updateRequests"
    STARTED_AT = "startedAt"
    ELAPSED_MS = "elapsedMs"
    DOCS_PER_SECOND = "docsPerSecond"
    ERROR = "error"


class Mode(StrEnum):
    STRICT = "strict"
    LENIENT = "lenient"


BUSY = "busy"
JSON = "json"
BUSY_RESPONSE = "A command is still running..."


def command(name: Command) -> dict[str, str]:
    return {Param.COMMAND: name, Param.RESPONSE_FORMAT: JSON}
