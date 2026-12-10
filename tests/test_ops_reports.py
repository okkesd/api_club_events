import datetime as dt
import gzip
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

import database
import models as m
import ops_reports

DAY = dt.date(2026, 12, 11)


@pytest.fixture
def sessions():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    m.Base.metadata.create_all(engine)
    yield sessionmaker(engine)
    engine.dispose()


def test_store_replaces_same_day_and_keeps_the_newest(sessions, monkeypatch):
    monkeypatch.setattr(ops_reports, "KEEP_PER_KIND", 3)
    with sessions() as db:
        for i in range(5):
            ops_reports.store(db, "nginx", DAY - dt.timedelta(days=i), f"report {i}")
        ops_reports.store(db, "nginx", DAY, "again")
        rows = db.query(m.OpsReport).order_by(m.OpsReport.report_date.desc()).all()
        assert [(r.report_date, r.content) for r in rows] == [
            (DAY, "again"), (DAY - dt.timedelta(days=1), "report 1"), (DAY - dt.timedelta(days=2), "report 2")]


@pytest.mark.parametrize("kind,content", [("other", "x"), ("nginx", "  "), ("nginx", "x" * (ops_reports.MAX_CONTENT + 1))])
def test_store_rejects_bad_input(sessions, kind, content):
    with sessions() as db, pytest.raises(ValueError):
        ops_reports.store(db, kind, DAY, content)


def client(sessions, admin=True):
    def require_admin():
        if not admin:
            raise HTTPException(403, "Admin only")
    app = FastAPI()
    app.include_router(ops_reports.build_router(require_admin, lambda: "key"))

    def get_db():
        with sessions() as db:
            yield db
    app.dependency_overrides[database.get_db] = get_db
    return TestClient(app)


def test_admin_lists_newest_first_and_reads_one(sessions):
    with sessions() as db:
        first = ops_reports.store(db, "nginx", DAY - dt.timedelta(days=1), "# old").id
        ops_reports.store(db, "nginx", DAY, "# new")
    api = client(sessions)
    listing = api.get("/admin/ops-reports").json()
    assert [r["date"] for r in listing["data"]] == ["2026-12-11", "2026-12-10"]
    assert listing["pagination"]["total"] == 2 and "content" not in listing["data"][0]
    assert api.get(f"/admin/ops-reports/{first}").json()["data"]["content"] == "# old"
    assert api.get("/admin/ops-reports/999").status_code == 404


def test_non_admin_is_refused(sessions):
    assert client(sessions, admin=False).get("/admin/ops-reports").status_code == 403


def test_report_script_summarizes_a_saved_log(tmp_path):
    log = ('1.2.3.4 - - [11/Dec/2026:10:00:00 +0300] "GET /api/proxy/events HTTP/1.1" 200 10 "-" "ua" '
           'rt=0.120 urt=0.100\n')
    path = tmp_path / "access.log.gz"
    with gzip.open(path, "wt") as f:
        f.write(log)
    script = Path(__file__).resolve().parents[1] / "scripts" / "nginx_latency_report.py"
    out = subprocess.run([sys.executable, str(script), "--input", str(path), "--out", str(tmp_path / "r")],
                         capture_output=True, text=True, check=True).stdout.strip()
    assert Path(out).name == "2026-12-11.md" and Path(out).read_text().strip()


def test_report_script_needs_a_source(tmp_path):
    script = Path(__file__).resolve().parents[1] / "scripts" / "nginx_latency_report.py"
    result = subprocess.run([sys.executable, str(script), "--out", str(tmp_path)], capture_output=True, text=True,
                            env={"PATH": "/usr/bin:/bin"})
    assert result.returncode == 2 and "--local" in result.stderr
