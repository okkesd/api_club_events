import datetime as dt

import pytest
from sqlalchemy import create_engine, event as sa_event
from sqlalchemy.orm import Session
from starlette.requests import Request

import main
import models as m


@pytest.fixture
def db():
    engine = create_engine("sqlite://")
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


def test_counts_a_visitor_once_and_reports_the_new_count(db):
    assert get(db, "v1").view_count == 1
    assert get(db, "v1").view_count == 1
    assert get(db, "v2").view_count == 2
    assert get(db).view_count == 2
    db.expire_all()
    assert db.get(m.Event, "e1").view_count == 2
    assert db.query(m.EventView).count() == 2


def test_reports_like_for_that_visitor_only(db):
    db.add(m.EventLike(event_id="e1", visitor_id="v1"))
    db.commit()
    assert get(db, "v1").has_liked is True
    assert get(db, "v2").has_liked is False


def test_repeat_view_is_read_only(db):
    get(db, "v1")
    get(db, "v1")
    writes = [s for s in db.statements if s.split()[0] in ("INSERT", "UPDATE", "SAVEPOINT")]
    assert writes == []
    # event + owner, then the model's selectin loads (source posts, two organizer
    # categories), then one query for both visitor flags
    assert len(db.statements) == 5
