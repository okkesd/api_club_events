import logging

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text

import query_timing


@pytest.fixture
def engine():
    engine = create_engine("sqlite://")
    query_timing.install(engine)
    yield engine
    engine.dispose()


def make_app(engine, queries):
    app = FastAPI()
    app.add_middleware(query_timing.QueryTimingMiddleware)

    def run():
        with engine.connect() as conn:
            for _ in range(queries):
                conn.execute(text("SELECT 1"))

    @app.get("/sync")
    def sync_endpoint():  # runs in the threadpool
        run()
        return {}

    @app.get("/async")
    async def async_endpoint():
        run()
        return {}

    @app.get("/broken")
    def broken():
        with engine.connect() as conn:
            conn.execute(text("SELECT * FROM missing_table"))

    return TestClient(app, raise_server_exceptions=False)


def heavy_lines(caplog):
    return [r.getMessage() for r in caplog.records if "db_heavy_request" in r.getMessage()]


@pytest.mark.parametrize("path", ["/sync", "/async"])
def test_flags_request_with_many_queries(engine, caplog, monkeypatch, path):
    monkeypatch.setattr(query_timing, "REQUEST_QUERY_WARN", 5)
    caplog.set_level(logging.WARNING, logger="query_timing")

    make_app(engine, queries=5).get(path)

    [line] = heavy_lines(caplog)
    assert f"GET {path} 200 queries=5 " in line


def test_quiet_request_is_not_logged(engine, caplog, monkeypatch):
    monkeypatch.setattr(query_timing, "REQUEST_QUERY_WARN", 5)
    caplog.set_level(logging.WARNING, logger="query_timing")

    make_app(engine, queries=4).get("/sync")

    assert heavy_lines(caplog) == []


def test_slow_query_logs_sql_without_parameters(engine, caplog, monkeypatch):
    monkeypatch.setattr(query_timing, "SLOW_QUERY_MS", 0)
    caplog.set_level(logging.WARNING, logger="query_timing")

    with engine.connect() as conn:
        conn.execute(text("SELECT :email"), {"email": "someone@example.com"})

    [line] = [r.getMessage() for r in caplog.records if "slow_query" in r.getMessage()]
    assert "SELECT ?" in line and "someone@example.com" not in line


def test_failed_query_does_not_skew_later_timings(engine, caplog, monkeypatch):
    monkeypatch.setattr(query_timing, "REQUEST_QUERY_WARN", 1)
    caplog.set_level(logging.WARNING, logger="query_timing")
    client = make_app(engine, queries=1)

    assert client.get("/broken").status_code == 500
    client.get("/sync")

    with engine.connect() as conn:
        assert conn.info.get("query_start", []) == []
    assert any("GET /sync 200 queries=1 " in line for line in heavy_lines(caplog))
