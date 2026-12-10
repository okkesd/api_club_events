import datetime as dt

import pytest
from sqlalchemy import create_engine, event as sa_event
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool
from starlette.requests import Request

import main
import models as m


@pytest.fixture
def db():
    # One shared connection: the view endpoint runs in FastAPI's thread pool.
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    m.Base.metadata.create_all(engine)
    with Session(engine) as session:
        club = m.User(email="c@x", hashed_password="x", club_name="Club", role="club")
        session.add(club)
        session.flush()
        session.add(m.Event(
            id="e1", slug="e1", title="T", description="D", date=dt.date(2026, 12, 9),
            start_time="10:00", end_time="11:00", duration=1.0, location_type=m.LocationType.ON_CAMPUS,
            location="L", club_id=club.id,
        ))
        session.commit()
        session.statements = []
        sa_event.listen(engine, "before_cursor_execute",
                        lambda *args: session.statements.append(args[2]))
        yield session
    engine.dispose()


def request(visitor=None):
    headers = [(b"x-visitor-id", visitor.encode())] if visitor else []
    return Request({"type": "http", "method": "GET", "path": "/", "headers": headers})


def get(db, visitor=None):
    db.statements.clear()
    return main.handle_events("e1", request(visitor), db=db, token="t").data


def test_event_request_does_not_count_views(db):
    # Crawlers render pages without cookies; the page's own view request counts.
    assert get(db, "v1").view_count == 0
    assert get(db).view_count == 0
    writes = [s for s in db.statements if s.split()[0] in ("INSERT", "UPDATE", "SAVEPOINT")]
    assert writes == []
    assert db.query(m.EventView).count() == 0


def test_reports_like_for_that_visitor_only(db):
    db.add(m.EventLike(event_id="e1", visitor_id="v1"))
    db.commit()
    assert get(db, "v1").has_liked is True
    assert get(db, "v2").has_liked is False


def test_event_request_query_count(db):
    get(db, "v1")
    # event + owner, then the model's selectin loads (source posts, two organizer
    # categories), then one query for the like flag
    assert len(db.statements) == 5


V1, V2 = "6f1c1a52-1b7e-4a53-9a43-3c2f8f0c0a11", "0b6f9a1e-7d1e-4c2a-8f55-9f1f1f6f2b22"
BROWSER = "Mozilla/5.0 (X11; Linux x86_64; rv:153.0) Gecko/20100101 Firefox/153.0"


@pytest.fixture
def api(db):
    from fastapi.testclient import TestClient
    main.api.dependency_overrides[main.database.get_db] = lambda: db
    main.api.dependency_overrides[main.verify_api_key] = lambda: "t"
    main.limiter.reset()
    yield TestClient(main.api)
    main.api.dependency_overrides.clear()


def view(api, visitor, agent=BROWSER, event="e1"):
    headers = {"x-client-user-agent": agent} if agent else {}
    if visitor:
        headers["x-visitor-id"] = visitor
    return api.post(f"/events/{event}/view", headers=headers)


def test_view_counts_each_browser_once(api, db):
    assert view(api, V1).json() == {"success": True, "counted": True}
    assert view(api, V1).json() == {"success": True, "counted": False}
    assert view(api, V2).json()["counted"] is True
    db.expire_all()
    assert db.get(m.Event, "e1").view_count == 2
    assert db.query(m.EventView).count() == 2
    assert db.query(m.MetricRecord).filter_by(kind="eventViews").count() == 2


@pytest.mark.parametrize("visitor,agent", [
    (V1, "Mozilla/5.0 (compatible; SemrushBot/7~bl; +http://www.semrush.com/bot.html)"),
    (V1, "Mozilla/5.0 AppleWebKit/537.36 (KHTML, like Gecko; compatible; Googlebot/2.1; +http://www.google.com/bot.html) Chrome/158.0 Safari/537.36"),
    (V1, "Mozilla/5.0 (compatible; bingbot/2.0; +http://www.bing.com/bingbot.htm)"),
    (V1, "facebookexternalhit/1.1"),
    (V1, "WhatsApp/2.23.20.0"),
    (V1, "Grafana k6/0.50.0"),
    (V1, None),
    ("unknown", BROWSER),
    ("not-a-uuid", BROWSER),
    (None, BROWSER),
])
def test_bots_and_invalid_visitors_are_not_counted(api, db, visitor, agent):
    assert view(api, visitor, agent).json() == {"success": True, "counted": False}
    db.expire_all()
    assert db.get(m.Event, "e1").view_count == 0


def test_view_for_missing_event(api):
    assert view(api, V1, event="nope").status_code == 404
