"""Log slow SQL queries and requests that spend too long in the database.

Two signals, both written to the normal app log so `docker logs backend | grep` finds them:

- `slow_query`: one statement took at least SLOW_QUERY_MS. Logs the SQL text only, never
  the bound parameters (they hold emails, visitor ids and the like).
- `db_heavy_request`: one HTTP request ran at least REQUEST_QUERY_WARN statements (an N+1
  loop) or spent at least REQUEST_DB_WARN_MS in the database in total.

Thresholds come from the environment; the defaults are low enough to catch the Supabase
round trips that dominate /event/:id today.
"""
import logging
import os
import time
from contextvars import ContextVar
from dataclasses import dataclass

from sqlalchemy import event
from sqlalchemy.engine import Engine

logger = logging.getLogger("query_timing")

SLOW_QUERY_MS = float(os.getenv("SLOW_QUERY_MS", "200"))
REQUEST_QUERY_WARN = int(os.getenv("REQUEST_QUERY_WARN", "15"))
REQUEST_DB_WARN_MS = float(os.getenv("REQUEST_DB_WARN_MS", "500"))
SQL_LOG_CHARS = 300


@dataclass
class _RequestStats:
    queries: int = 0
    db_ms: float = 0.0


# Set per request by the middleware. Sync endpoints run in the threadpool, which copies
# the context, so they see (and mutate) the same stats object.
_stats: ContextVar[_RequestStats | None] = ContextVar("query_timing_stats", default=None)


def _one_line(sql: str) -> str:
    sql = " ".join(sql.split())
    return sql if len(sql) <= SQL_LOG_CHARS else sql[: SQL_LOG_CHARS - 3] + "..."


def install(engine: Engine) -> None:
    """Time every statement run on this engine."""

    @event.listens_for(engine, "before_cursor_execute")
    def _start(conn, cursor, statement, parameters, context, executemany):
        conn.info.setdefault("query_start", []).append(time.perf_counter())

    @event.listens_for(engine, "after_cursor_execute")
    def _end(conn, cursor, statement, parameters, context, executemany):
        elapsed_ms = (time.perf_counter() - conn.info["query_start"].pop()) * 1000
        stats = _stats.get()
        if stats is not None:
            stats.queries += 1
            stats.db_ms += elapsed_ms
        if elapsed_ms >= SLOW_QUERY_MS:
            logger.warning("slow_query %.0fms: %s", elapsed_ms, _one_line(statement))

    @event.listens_for(engine, "handle_error")
    def _failed(exception_context):
        # A failed statement never reaches after_cursor_execute; drop its start time.
        conn = exception_context.connection
        if conn is not None and conn.info.get("query_start"):
            conn.info["query_start"].pop()


class QueryTimingMiddleware:
    """Pure ASGI middleware: counts queries and DB time for each HTTP request."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        stats = _RequestStats()
        token = _stats.set(stats)
        status = 500
        started = time.perf_counter()

        async def send_with_status(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)

        try:
            await self.app(scope, receive, send_with_status)
        finally:
            _stats.reset(token)
            if stats.queries >= REQUEST_QUERY_WARN or stats.db_ms >= REQUEST_DB_WARN_MS:
                logger.warning(
                    "db_heavy_request %s %s %s queries=%d db_ms=%.0f total_ms=%.0f",
                    scope["method"], scope["path"], status, stats.queries, stats.db_ms,
                    (time.perf_counter() - started) * 1000,
                )
