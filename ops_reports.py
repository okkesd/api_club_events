"""Daily operations reports: stored by a server job, listed in the admin panel.

The host timer pipes each report in through the backend container, so the job needs
no database credentials or API keys of its own:

    docker exec -i backend python -m ops_reports store --kind nginx --date 2026-12-11 < report.md
"""
from __future__ import annotations

import argparse
import datetime as dt
import sys

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import JSONResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session

import database
import models as m

KINDS = {"nginx"}
KEEP_PER_KIND = 180
MAX_CONTENT = 2 * 1024 * 1024


def utcnow():
    return dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)


def store(db: Session, kind: str, day: dt.date, content: str) -> m.OpsReport:
    if kind not in KINDS:
        raise ValueError(f"Unknown report kind: {kind}")
    if not content.strip() or len(content) > MAX_CONTENT:
        raise ValueError("Report is empty or too large")
    report = db.scalar(select(m.OpsReport).where(m.OpsReport.kind == kind, m.OpsReport.report_date == day))
    if report:
        report.content, report.updated_at = content, utcnow()
    else:
        report = m.OpsReport(kind=kind, report_date=day, content=content)
        db.add(report)
    db.flush()
    stale = db.scalars(select(m.OpsReport.id).where(m.OpsReport.kind == kind)
                       .order_by(m.OpsReport.report_date.desc()).offset(KEEP_PER_KIND)).all()
    if stale:
        db.query(m.OpsReport).filter(m.OpsReport.id.in_(stale)).delete(synchronize_session=False)
    db.commit()
    return report


def summary(report: m.OpsReport) -> dict:
    return {"id": report.id, "kind": report.kind, "date": report.report_date.isoformat(),
            "updatedAt": report.updated_at.isoformat() + "Z"}


def build_router(require_admin, verify_api_key):
    router = APIRouter()
    headers = {"Cache-Control": "private, no-store"}

    @router.get("/admin/ops-reports")
    def list_reports(kind: str = Query("nginx"), page: int = Query(1, ge=1), page_size: int = Query(30, ge=1, le=100),
                     admin=Depends(require_admin), token=Depends(verify_api_key),
                     db: Session = Depends(database.get_db)):
        total = db.scalar(select(func.count()).select_from(m.OpsReport).where(m.OpsReport.kind == kind)) or 0
        rows = db.scalars(select(m.OpsReport).where(m.OpsReport.kind == kind)
                          .order_by(m.OpsReport.report_date.desc())
                          .offset((page - 1) * page_size).limit(page_size)).all()
        return JSONResponse({"data": [summary(r) for r in rows],
                             "pagination": {"page": page, "pageSize": page_size, "total": total,
                                            "totalPages": (total + page_size - 1) // page_size}}, headers=headers)

    @router.get("/admin/ops-reports/{report_id}")
    def get_report(report_id: int, admin=Depends(require_admin), token=Depends(verify_api_key),
                   db: Session = Depends(database.get_db)):
        report = db.get(m.OpsReport, report_id)
        if not report:
            raise HTTPException(404, "Report not found")
        return JSONResponse({"data": {**summary(report), "content": report.content}}, headers=headers)

    return router


def main(argv=None):
    parser = argparse.ArgumentParser(description="Store an operations report read from stdin")
    sub = parser.add_subparsers(dest="command", required=True)
    put = sub.add_parser("store")
    put.add_argument("--kind", required=True, choices=sorted(KINDS))
    put.add_argument("--date", required=True, type=dt.date.fromisoformat)
    args = parser.parse_args(argv)
    m.Base.metadata.create_all(bind=database.engine, tables=[m.OpsReport.__table__])
    with database.SessionLocal() as db:
        report = store(db, args.kind, args.date, sys.stdin.read())
        print(f"stored {report.kind} report for {report.report_date} (id {report.id})")


if __name__ == "__main__":
    main()
