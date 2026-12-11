"""Jobs older than expire_after_days leave the queue (owner, 2026-12-11).

Age is the OLDER of the board's posting date and the day JobPipe first saw the
job. Only open rows are closed, as status 'expired'; the human's statuses are
never touched, and nothing is deleted.
"""
from datetime import datetime, timedelta, timezone

import pytest

from jobpipe import db
from jobpipe.sources.base import make_job


@pytest.fixture(autouse=True)
def fresh_db():
    db.init()
    with db.connect() as c:
        c.execute("DELETE FROM jobs")
    yield


def ago(days):
    return (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")


def add(title, *, status="queued", first_seen_days=1, posted_at=None):
    job = make_job(source="adzuna", source_id=title, company="Acme", title=title,
                   location="Pune", url=f"https://example.com/{title}", posted_at=posted_at)
    db.upsert_job(job)
    with db.connect() as c:
        c.execute("UPDATE jobs SET status = ?, first_seen = ? WHERE title = ?",
                  (status, ago(first_seen_days), title))


def status_of(title):
    with db.connect() as c:
        return c.execute("SELECT status FROM jobs WHERE title = ?", (title,)).fetchone()[0]


def test_first_seen_long_ago_expires():
    add("old", first_seen_days=31)
    assert db.expire_old(30) == 1
    assert status_of("old") == "expired"


def test_posted_long_ago_expires_even_if_first_seen_recently():
    add("reposted", first_seen_days=3, posted_at=ago(45))
    db.expire_old(30)
    assert status_of("reposted") == "expired"


def test_fresh_jobs_stay():
    add("fresh", first_seen_days=5, posted_at=ago(10))
    assert db.expire_old(30) == 0
    assert status_of("fresh") == "queued"


@pytest.mark.parametrize("status", ["applied", "responded", "skipped", "filtered", "stale"])
def test_closed_and_human_statuses_are_never_touched(status):
    add("done", status=status, first_seen_days=90)
    db.expire_old(30)
    assert status_of("done") == status


@pytest.mark.parametrize("status", ["discovered", "scored", "shortlisted", "prepared", "queued"])
def test_every_open_status_expires(status):
    add("open", status=status, first_seen_days=40)
    db.expire_old(30)
    assert status_of("open") == "expired"


def test_an_unreadable_posting_date_falls_back_to_first_seen():
    add("junk-date", first_seen_days=2, posted_at="last Tuesday")
    db.expire_old(30)
    assert status_of("junk-date") == "queued"


@pytest.mark.parametrize("value", [
    "2026-08-21T16:06:20Z",                 # adzuna
    "2026-08-24T06:44:04-04:00",            # greenhouse
    "2026-07-24T11:33:47.990+00:00",        # ashby
    "2026-08-25T13:57:53",                  # remotive (no zone)
    "Sun, 11 Oct 2026 07:31:11",            # weworkremotely (RFC 2822, no zone)
    "1787543704191",                        # lever (epoch ms)
])
def test_every_measured_posted_at_format_is_read(value):
    dt = db.parse_when(value)
    assert dt is not None and dt.tzinfo is not None and dt.year == 2026


@pytest.mark.parametrize("value", ["", None, "soon", "2999-01-01T00:00:00Z", "1990-01-01"])
def test_empty_future_or_ancient_dates_are_unreadable(value):
    assert db.parse_when(value) is None
