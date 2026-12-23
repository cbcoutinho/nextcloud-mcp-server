"""
Enhanced logging configuration for the Nextcloud MCP Server.

This module provides:
- Structured JSON logging with python-json-logger
- Trace context injection (trace_id, span_id) for correlation with distributed traces
- Configurable log formats (JSON or text)
- Log level configuration per component
"""

import logging
import re
import sys
from collections.abc import Iterator
from typing import Any

from pythonjsonlogger.json import JsonFormatter

from nextcloud_mcp_server.observability.tracing import get_trace_context

# Exception types whose traceback is noise on the noisy library loggers that
# re-log every propagated exception with ``exc_info`` (``procrastinate.worker``
# in particular). They are either control-flow signals our pipeline raises on
# purpose (tier escalation, batch-pending) or expected transient/handled
# infrastructure failures (network blips to Qdrant / Nextcloud / the
# embedding-gateway, a deduped duplicate job). For these the multi-frame
# traceback adds nothing over the one-line message, and there are thousands a
# day in production. Matched by class name so optional deps (psycopg, qdrant)
# needn't be importable. Genuinely unexpected exceptions are NOT listed here, so
# they keep their traceback and real bugs stay debuggable.
_EXPECTED_EXCEPTION_NAMES: frozenset[str] = frozenset(
    {
        # Tier-escalation control-flow signals (document_processors.escalation).
        "EscalateError",
        "BatchPending",
        # Transient HTTP failures to Qdrant / Nextcloud / embedding-gateway.
        "ConnectError",
        "ConnectTimeout",
        "ReadTimeout",
        "WriteTimeout",
        "PoolTimeout",
        "ReadError",
        "WriteError",
        "RemoteProtocolError",
        "HTTPStatusError",
        # qdrant-client wraps transport errors in this.
        "ResponseHandlingException",
        # procrastinate queueing_lock dedup (psycopg): a live duplicate job.
        "UniqueViolation",
    }
)


def _iter_leaf_exceptions(exc: BaseException) -> Iterator[BaseException]:
    """Yield the leaf exceptions of ``exc``, descending ``BaseExceptionGroup``s.

    Vector-sync work runs inside anyio task groups, so a failure can surface as
    a (possibly nested) ``BaseExceptionGroup``; flatten it so the filter can
    inspect the real causes.
    """
    if isinstance(exc, BaseExceptionGroup):
        for sub in exc.exceptions:
            yield from _iter_leaf_exceptions(sub)
    else:
        yield exc


class ExpectedExceptionFilter(logging.Filter):
    """Strip the traceback from records whose exception is expected/handled.

    Attached to library loggers we cannot edit at the call site (notably
    ``procrastinate.worker``, which re-logs every propagated task exception with
    ``exc_info`` — including our tier-escalation control-flow signals and
    transient network blips — as a full multi-frame traceback). The record is
    always kept; only ``exc_info`` is cleared so the formatter emits the
    one-line message without the traceback. Records whose exception (or any leaf
    of its exception group) is NOT in ``_EXPECTED_EXCEPTION_NAMES`` are left
    untouched, so genuinely unexpected exceptions keep their traceback.
    """

    # This is a mutation-only filter: it always keeps the record (returns True)
    # and only ever clears exc_info. The invariant return is intentional — a
    # logging.Filter that never drops a record is a standard pattern — so the
    # bare ``# NOSONAR`` silences python:S3516 (invariant return value).
    def filter(self, record: logging.LogRecord) -> bool:  # NOSONAR
        exc_info = record.exc_info
        if not exc_info or exc_info[1] is None:
            return True
        leaves = list(_iter_leaf_exceptions(exc_info[1]))
        if leaves and all(
            type(leaf).__name__ in _EXPECTED_EXCEPTION_NAMES for leaf in leaves
        ):
            # Expected/handled condition: drop the traceback, keep the message.
            record.exc_info = None
            record.exc_text = None
        return True


# Library loggers that re-log expected/handled exceptions with ``exc_info``.
# The filter is type-gated, so listing a logger here only suppresses tracebacks
# for the expected exception types above — never a genuine unhandled bug.
#
# - ``procrastinate.worker``: re-logs every propagated task exception (tier
#   escalation, transient HTTP) as a full traceback, even at INFO ("to retry").
# - ``asyncio``: the event loop's default handler logs "Task exception was never
#   retrieved" with a traceback when procrastinate's internal escalation re-defer
#   trips the ``queueing_lock`` partial-unique index (a benign live-duplicate
#   dedup). Type-gating means a real unhandled-task bug still keeps its traceback.
_EXPECTED_EXCEPTION_LOGGERS: tuple[str, ...] = ("procrastinate.worker", "asyncio")


def install_expected_exception_filter() -> None:
    """Attach :class:`ExpectedExceptionFilter` to the noisy library loggers.

    Used by the imperative :func:`setup_logging` path (the standalone ingest
    worker); the uvicorn ``dictConfig`` path wires the same filter declaratively.
    """
    exc_filter = ExpectedExceptionFilter()
    for name in _EXPECTED_EXCEPTION_LOGGERS:
        logger = logging.getLogger(name)
        if not any(isinstance(f, ExpectedExceptionFilter) for f in logger.filters):
            logger.addFilter(exc_filter)


# --- Job-queue records: keep only the task arguments that identify a job ------
#
# procrastinate 3.11.0 interpolates the deferred task's arguments into its
# records in two places (Deck card #2362):
#
# * the message: ``Job.call_string`` (``procrastinate/jobs.py:136-140``) is
#   ``<task>[<id>](key=value, ...)`` with every task kwarg, and the worker puts
#   it into its f-string messages (``procrastinate/worker.py:195``, ``:223``,
#   ``:278``, ``:285``, ``:562``); the job outcome line, the one that reaches
#   WARNING/ERROR, is logged by ``logger.log`` at ``worker.py:240``;
# * ``extra``: ``Worker._log_extra`` (``worker.py:139-163``) adds
#   ``job=Job.log_context()`` (``jobs.py:123-130``), which holds ``task_kwargs``
#   and ``call_string``; ``JobDeferrer`` (``jobs.py:166-184``) adds ``jobs``, a
#   list of the same.
#
# A DocumentTask's kwargs include the file path, the user and owner ids and the
# metadata. The filter keeps only the keys below, everywhere.
_KEPT_JOB_ARGS: tuple[str, ...] = ("doc_id", "doc_type", "operation")
_JOB_ARG_LOGGERS: tuple[str, ...] = ("procrastinate.jobs", "procrastinate.worker")
# ``<task>[<id>](...)``: a call string whose job context the record lacks.
_CALL_STRING = re.compile(r"(?P<task>[\w.:]+)\[(?P<id>\w+)\]\((?P<args>.*)\)", re.S)
_KEPT_ARG_IN_TEXT = re.compile(
    r"\b(?P<key>" + "|".join(_KEPT_JOB_ARGS) + r")=(?P<value>'[^']*'|\"[^\"]*\"|\w+)"
)


def _kept_args(task_kwargs: Any) -> dict[str, Any]:
    if not isinstance(task_kwargs, dict):
        return {}
    return {k: task_kwargs[k] for k in _KEPT_JOB_ARGS if k in task_kwargs}


def _clean_call_string(job: dict[str, Any]) -> str:
    kept = ", ".join(
        f"{k}={v!r}" for k, v in _kept_args(job.get("task_kwargs")).items()
    )
    return f"{job.get('task_name')}[{job.get('id')}]({kept})"


def _clean_job(job: Any) -> Any:
    if not isinstance(job, dict):
        return job
    cleaned = dict(job)
    if "task_kwargs" in cleaned:
        cleaned["task_kwargs"] = _kept_args(cleaned["task_kwargs"])
    if "call_string" in cleaned:
        cleaned["call_string"] = _clean_call_string(job)
    return cleaned


def _removed_values(task_kwargs: Any) -> Iterator[str]:
    """String forms of the dropped arguments, to check the message for them."""
    if not isinstance(task_kwargs, dict):
        return
    stack = [v for k, v in task_kwargs.items() if k not in _KEPT_JOB_ARGS]
    while stack:
        value = stack.pop()
        if isinstance(value, dict):
            stack.extend(value.values())
        elif isinstance(value, list | tuple):
            stack.extend(value)
        elif isinstance(value, bool) or value is None:
            continue
        elif isinstance(value, str | int | float) and str(value):
            yield str(value)
            if isinstance(value, str):
                yield repr(value)


def _holds_value(message: str, value: str) -> bool:
    """Whether ``message`` holds ``value``: as a substring, or as a whole token.

    Short values (a two-letter user id, a small number) are matched as a whole
    token only, so they do not hit every word that contains them. A false
    match is harmless: the message becomes the fixed text.
    """
    if len(value) >= 3:
        return value in message
    return re.search(rf"(?<![\w]){re.escape(value)}(?![\w])", message) is not None


def _fixed_text(record: logging.LogRecord, task: Any, kept: dict[str, Any]) -> str:
    outcome = "failed" if record.levelno >= logging.ERROR else "warning"
    fields = " ".join(f"{k}={kept.get(k, 'none')}" for k in _KEPT_JOB_ARGS)
    return f"job {outcome}: task={task or 'unknown'} {fields}"


class JobArgsFilter(logging.Filter):
    """Strip every deferred-task argument but doc_id/doc_type/operation.

    Attached to ``procrastinate.jobs`` and ``procrastinate.worker`` and to the
    handlers they write to: the worker logs most lines through a child logger
    (``procrastinate.worker.<worker name>``, ``worker.py:87-90``), whose records
    a parent's logger-level filter never sees. Records of other loggers pass
    through untouched. It cleans
    the record's ``job``/``jobs`` extra and the call string in the message. When
    the message still holds a dropped value afterwards, or holds a call string
    the record has no job context for, the message is replaced by a fixed text
    naming the task and the kept keys. Never drops a record.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        if not record.name.startswith(_JOB_ARG_LOGGERS):
            return True
        jobs = []
        job = getattr(record, "job", None)
        if isinstance(job, dict):
            jobs.append(job)
            record.job = _clean_job(job)
        many = getattr(record, "jobs", None)
        if isinstance(many, list):
            jobs.extend(j for j in many if isinstance(j, dict))
            record.jobs = [_clean_job(j) for j in many]

        try:
            message = record.getMessage()
        except Exception:  # a malformed record: keep nothing of it
            message = None

        if message is not None:
            for j in jobs:
                original = j.get("call_string")
                if isinstance(original, str) and original:
                    message = message.replace(original, _clean_call_string(j))
        leaked = message is None or any(
            _holds_value(message, value)
            for j in jobs
            for value in _removed_values(j.get("task_kwargs"))
        )
        stray = None if message is None or jobs else _CALL_STRING.search(message)
        if leaked or stray:
            if jobs:
                task, kept = (
                    jobs[0].get("task_name"),
                    _kept_args(jobs[0].get("task_kwargs")),
                )
            elif stray:
                task = stray.group("task")
                kept = {
                    m.group("key"): m.group("value").strip("'\"")
                    for m in _KEPT_ARG_IN_TEXT.finditer(stray.group("args"))
                }
            else:
                task, kept = None, {}
            message = _fixed_text(record, task, kept)
        record.msg, record.args = message, ()
        return True


def install_job_args_filter() -> None:
    """Attach :class:`JobArgsFilter` to the procrastinate loggers (worker path)."""
    job_filter = JobArgsFilter()
    for name in _JOB_ARG_LOGGERS:
        logger = logging.getLogger(name)
        if not any(isinstance(f, JobArgsFilter) for f in logger.filters):
            logger.addFilter(job_filter)


class HealthCheckFilter(logging.Filter):
    """
    Logging filter that excludes health check endpoint requests.

    This prevents health check polls from cluttering logs while keeping
    access logs for all other endpoints.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        """
        Filter out health check requests from uvicorn access logs.

        Args:
            record: LogRecord instance

        Returns:
            False if this is a health check request, True otherwise
        """
        # Check if the log message contains health check endpoints
        message = record.getMessage()
        health_check = any(
            endpoint in message
            for endpoint in [
                "/health/live",
                "/health/ready",
                "/metrics",
            ]
        )

        return not health_check


class TraceContextFormatter(JsonFormatter):
    """
    JSON formatter that injects OpenTelemetry trace context into log records.

    This allows logs to be correlated with distributed traces by including
    trace_id and span_id in each log entry.
    """

    def add_fields(
        self,
        log_data: dict[str, Any],
        record: logging.LogRecord,
        message_dict: dict[str, Any],
    ) -> None:
        """
        Add custom fields to the log record, including trace context.

        Args:
            log_data: Dictionary to be serialized as JSON
            record: LogRecord instance
            message_dict: Dictionary of extra fields from log call
        """
        # Call parent to add standard fields
        super().add_fields(log_data, record, message_dict)

        # Add trace context if available
        trace_context = get_trace_context()
        if trace_context:
            log_data["trace_id"] = trace_context.get("trace_id")
            log_data["span_id"] = trace_context.get("span_id")

        # Add standard fields with consistent naming
        log_data["timestamp"] = self.formatTime(record)
        log_data["level"] = record.levelname
        log_data["logger"] = record.name
        log_data["message"] = record.getMessage()

        # Include exception info if present
        if record.exc_info:
            log_data["exception"] = self.formatException(record.exc_info)


class TraceContextTextFormatter(logging.Formatter):
    """
    Text formatter that includes OpenTelemetry trace context.

    Format: [LEVEL] [timestamp] logger - message [trace_id=xxx span_id=yyy]
    """

    def format(self, record: logging.LogRecord) -> str:
        """
        Format log record with trace context.

        Args:
            record: LogRecord instance

        Returns:
            Formatted log string
        """
        # Format base message
        base_message = super().format(record)

        # Add trace context if available
        trace_context = get_trace_context()
        if trace_context:
            trace_id = trace_context.get("trace_id", "")
            span_id = trace_context.get("span_id", "")
            return f"{base_message} [trace_id={trace_id} span_id={span_id}]"

        return base_message


def setup_logging(
    log_format: str = "json",
    log_level: str = "INFO",
    include_trace_context: bool = True,
) -> None:
    """
    Configure logging for the Nextcloud MCP Server.

    Args:
        log_format: "json" for JSON logging, "text" for human-readable text (default: "json")
        log_level: Minimum log level (DEBUG, INFO, WARNING, ERROR, CRITICAL) (default: "INFO")
        include_trace_context: Whether to include trace context in logs (default: True)
    """
    # Get root logger
    root_logger = logging.getLogger()
    root_logger.setLevel(getattr(logging, log_level.upper(), logging.INFO))

    # Remove existing handlers
    root_logger.handlers.clear()

    # Create console handler
    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setLevel(getattr(logging, log_level.upper(), logging.INFO))

    # Configure formatter based on format preference
    if log_format.lower() == "json":
        if include_trace_context:
            formatter = TraceContextFormatter(
                "%(timestamp)s %(level)s %(name)s %(message)s",
                datefmt="%Y-%m-%dT%H:%M:%S",
            )
        else:
            formatter = JsonFormatter(
                "%(timestamp)s %(level)s %(name)s %(message)s",
                datefmt="%Y-%m-%dT%H:%M:%S",
            )
    else:  # text format
        if include_trace_context:
            formatter = TraceContextTextFormatter(
                "%(levelname)s [%(asctime)s] %(name)s - %(message)s",
                datefmt="%Y-%m-%d %H:%M:%S",
            )
        else:
            formatter = logging.Formatter(
                "%(levelname)s [%(asctime)s] %(name)s - %(message)s",
                datefmt="%Y-%m-%d %H:%M:%S",
            )

    console_handler.setFormatter(formatter)
    # On the handler too, for procrastinate's child loggers (JobArgsFilter).
    console_handler.addFilter(JobArgsFilter())
    root_logger.addHandler(console_handler)

    # Configure specific logger levels
    configure_component_loggers(log_level)

    # Suppress tracebacks for expected/handled exceptions re-logged by noisy
    # library loggers (e.g. procrastinate.worker). This is the worker path; the
    # uvicorn dictConfig wires the same filter declaratively.
    install_expected_exception_filter()
    # Task arguments (file paths, user ids) out of the job-queue records.
    install_job_args_filter()

    root_logger.info(
        "Logging configured: format=%s, level=%s, trace_context=%s",
        log_format,
        log_level,
        include_trace_context,
    )


def configure_component_loggers(default_level: str = "INFO") -> None:
    """
    Configure log levels for specific components.

    This allows fine-grained control over logging verbosity for different
    parts of the application.

    Args:
        default_level: Default log level for most components
    """
    # Map of logger names to log levels
    logger_levels = {
        # Application loggers
        "nextcloud_mcp_server": default_level,
        "nextcloud_mcp_server.server": default_level,
        "nextcloud_client": default_level,
        "nextcloud_mcp_server.auth": default_level,
        "nextcloud_mcp_server.observability": default_level,
        # HTTP client loggers (less verbose by default). httpx2 carries our own
        # traffic; legacy httpx is still used by qdrant-client/huggingface-hub.
        "httpx2": "WARNING",
        "httpcore2": "WARNING",
        "httpx": "WARNING",
        "httpcore": "WARNING",
        # Server loggers
        "uvicorn": "INFO",
        "uvicorn.access": "INFO",
        "uvicorn.error": "INFO",
        # MCP framework
        "mcp": "INFO",
        # OpenTelemetry (less verbose)
        "opentelemetry": "WARNING",
        # Job queue: its INFO lines carry every task argument (Deck card
        # #2362); the app logs job start and end itself.
        "procrastinate.jobs": "WARNING",
        "procrastinate.worker": "WARNING",
    }

    for logger_name, level in logger_levels.items():
        logger = logging.getLogger(logger_name)
        logger.setLevel(getattr(logging, level.upper(), logging.INFO))


def get_logger(name: str) -> logging.Logger:
    """
    Get a logger instance for a specific module.

    This is a convenience function that wraps logging.getLogger()
    to ensure consistent logger configuration.

    Args:
        name: Logger name (typically __name__)

    Returns:
        Logger instance
    """
    return logging.getLogger(name)


def get_uvicorn_logging_config(
    log_format: str = "json",
    log_level: str = "INFO",
    include_trace_context: bool = True,
) -> dict:
    """
    Get uvicorn-compatible logging configuration.

    This creates a logging config dict that uvicorn can use while maintaining
    our observability setup (JSON format, trace context, etc.).

    Args:
        log_format: "json" or "text"
        log_level: Minimum log level
        include_trace_context: Whether to include trace IDs in logs

    Returns:
        Logging config dict compatible with uvicorn's log_config parameter
    """
    # Determine formatter class based on format and trace context
    if log_format.lower() == "json":
        if include_trace_context:
            formatter_class = "nextcloud_mcp_server.observability.logging_config.TraceContextFormatter"
        else:
            formatter_class = "pythonjsonlogger.json.JsonFormatter"
        format_string = "%(timestamp)s %(level)s %(name)s %(message)s"
    else:
        if include_trace_context:
            formatter_class = "nextcloud_mcp_server.observability.logging_config.TraceContextTextFormatter"
        else:
            formatter_class = "logging.Formatter"
        format_string = "%(levelname)s [%(asctime)s] %(name)s - %(message)s"

    return {
        "version": 1,
        "disable_existing_loggers": False,
        "formatters": {
            "default": {
                "()": formatter_class,
                "format": format_string,
                "datefmt": "%Y-%m-%d %H:%M:%S",
            },
        },
        "filters": {
            "health_check_filter": {
                "()": "nextcloud_mcp_server.observability.logging_config.HealthCheckFilter",
            },
            "expected_exception_filter": {
                "()": "nextcloud_mcp_server.observability.logging_config.ExpectedExceptionFilter",
            },
            "job_args_filter": {
                "()": "nextcloud_mcp_server.observability.logging_config.JobArgsFilter",
            },
        },
        "handlers": {
            "default": {
                "formatter": "default",
                "class": "logging.StreamHandler",
                "stream": "ext://sys.stdout",
            },
            "access": {
                "formatter": "default",
                "class": "logging.StreamHandler",
                "stream": "ext://sys.stdout",
                "filters": ["health_check_filter"],
            },
            # The job-queue loggers' handler, so the keep-list filter also sees
            # records of procrastinate's child loggers (JobArgsFilter).
            "job_queue": {
                "formatter": "default",
                "class": "logging.StreamHandler",
                "stream": "ext://sys.stdout",
                "filters": ["job_args_filter"],
            },
        },
        "loggers": {
            "": {
                "handlers": ["default"],
                "level": log_level.upper(),
            },
            # procrastinate re-logs every propagated task exception (including our
            # tier-escalation control-flow signals and transient network blips)
            # with a full traceback; strip those, keeping genuine bugs' tracebacks.
            #
            # WARNING, and the keep-list filter: procrastinate's job records
            # carry the task's arguments (file path, user ids). The app logs
            # job start and end itself (vector/queue/procrastinate.py).
            "procrastinate.worker": {
                "handlers": ["job_queue"],
                "level": "WARNING",
                "filters": ["expected_exception_filter", "job_args_filter"],
                "propagate": False,
            },
            "procrastinate.jobs": {
                "handlers": ["job_queue"],
                "level": "WARNING",
                "filters": ["job_args_filter"],
                "propagate": False,
            },
            # asyncio logs "Task exception was never retrieved" with a traceback
            # when procrastinate's escalation re-defer trips queueing_lock (benign
            # dedup); the type-gated filter strips only that, not real bugs.
            "asyncio": {
                "handlers": ["default"],
                "level": "WARNING",
                "filters": ["expected_exception_filter"],
                "propagate": False,
            },
            "uvicorn": {
                "handlers": ["default"],
                "level": "INFO",
                "propagate": False,
            },
            "uvicorn.access": {
                "handlers": ["access"],
                "level": "INFO",
                "propagate": False,
            },
            "uvicorn.error": {
                "handlers": ["default"],
                "level": "INFO",
                "propagate": False,
            },
            "httpx2": {
                "handlers": ["default"],
                "level": "WARNING",
                "propagate": False,
            },
            "httpcore2": {
                "handlers": ["default"],
                "level": "WARNING",
                "propagate": False,
            },
            "httpx": {
                "handlers": ["default"],
                "level": "WARNING",
                "propagate": False,
            },
            "httpcore": {
                "handlers": ["default"],
                "level": "WARNING",
                "propagate": False,
            },
            "opentelemetry": {
                "handlers": ["default"],
                "level": "WARNING",
                "propagate": False,
            },
        },
    }
