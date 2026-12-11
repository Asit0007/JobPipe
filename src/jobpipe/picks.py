"""Today's picks: the 10 best roles from every platform (with up to 3 places
each kept for Naukri and LinkedIn), each with its tailored résumé, for YOU to
apply to.

Owner, 2026-12-11: "In Naukri and LinkedIn every day I want you to apply 1-3
jobs each". Applying stays human (CLAUDE.md §2: both sites ban or throttle
automated submission, and an unattended run would also answer screening
questions it cannot know, such as work authorisation abroad). So the pipeline
does everything up to the click: it chooses the day's picks right after
scoring, `prepare` tailors them FIRST (tailor.candidates puts them ahead of the
rest of the shortlist), and notify sends them as their own Telegram block with
the tailored PDF attached.

A job is picked once, ever (`picks` table). Choosing is idempotent per day: a
second run the same day gets the same picks back, not three more.
"""
from __future__ import annotations

from datetime import datetime

from . import db
from .config import profile
from .normalize import listing_key

# Board -> the host its posting links live on. Naukri also reaches JobPipe
# through Adzuna's India feed, so a row counts by its link, not only by
# `source`.
BOARDS = {"naukri": "naukri.com", "linkedin": "linkedin.com"}

# A pick must be worth applying to: the same bar as the review queue.
OPEN = ("shortlisted", "prepared", "queued")


def today() -> str:
    """The owner's calendar day (the Mac's local time, IST)."""
    return datetime.now().astimezone().date().isoformat()


def board_of(job) -> str | None:
    src = (job["source"] or "").lower()
    links = f"{job['url'] or ''} {job['apply_url'] or ''}".lower()
    for board, host in BOARDS.items():
        if src == f"alert:{board}" or host in links:
            return board
    return None


def platform_of(job) -> str:
    """The board a row is labelled with in Telegram: naukri/linkedin by link or
    source, otherwise the source without its `alert:` prefix (indeed, greenhouse...)."""
    return board_of(job) or (job["source"] or "other").lower().removeprefix("alert:")


def _settings() -> tuple[int, int, list[str], int]:
    t = profile().get("thresholds", {})
    per_board = int(t.get("daily_picks_per_board", 3))
    min_score = int(t.get("daily_picks_min_score", t.get("shortlist_min_score", 45)))
    boards = [b for b in t.get("daily_picks_boards", list(BOARDS)) if b in BOARDS]
    total = int(t.get("daily_picks_total", per_board * len(boards)))
    return per_board, min_score, boards, total


def choose(log=print, day: str | None = None) -> list[int]:
    """Fill `day`'s picks up to `daily_picks_total`; return all of that day's ids.

    Owner, 2026-12-11 (second ask): "10 best matches from all platforms to my
    telegram with resumes". Naukri and LinkedIn keep their reserved places (up
    to `daily_picks_per_board` each, the first ask); the rest of the total goes
    to the best remaining roles from ANY platform. Best score first, newest
    first on a tie. Never a job picked on an earlier day, never a second
    listing of one vacancy, never a vacancy already applied to, answered or
    skipped. A second run the same day only tops up; it never replaces.
    """
    day = day or today()
    per_board, min_score, boards, total = _settings()
    marks = ",".join("?" * len(OPEN))
    with db.connect() as c:
        today_rows = c.execute(
            "SELECT p.board, j.company, j.title FROM picks p JOIN jobs j ON j.id = p.job_id "
            "WHERE p.picked_on = ?", (day,)).fetchall()
        before = {r[0] for r in c.execute("SELECT job_id FROM picks")}
        rows = c.execute(
            f"SELECT * FROM jobs WHERE status IN ({marks}) AND score >= ? "
            f"ORDER BY score DESC, first_seen DESC", (*OPEN, min_score)).fetchall()
    closed = db.listing_keys(db.CLOSED)
    seen_keys = {listing_key(r["company"], r["title"]) for r in today_rows}
    per = {b: sum(1 for r in today_rows if r["board"] == b) for b in boards}
    room = total - len(today_rows)

    eligible = []
    for r in rows:
        if r["id"] in before:
            continue
        key = listing_key(r["company"], r["title"])
        if key in closed or key in seen_keys:
            continue
        seen_keys.add(key)
        eligible.append(r)

    new: list[tuple[int, str, str]] = []
    # 1. the reserved Naukri/LinkedIn places
    for r in eligible:
        b = board_of(r)
        if room <= 0:
            break
        if b in per and per[b] < per_board:
            per[b] += 1
            new.append((r["id"], b, day))
            room -= 1
    # 2. the rest of the total: best of everything left, any platform
    taken = {n[0] for n in new}
    for r in eligible:
        if room <= 0:
            break
        if r["id"] not in taken:
            new.append((r["id"], platform_of(r), day))
            room -= 1

    with db.connect() as c:
        c.executemany("INSERT OR IGNORE INTO picks (job_id, board, picked_on) "
                      "VALUES (?, ?, ?)", new)
        ids = [r[0] for r in c.execute(
            "SELECT job_id FROM picks WHERE picked_on = ? ORDER BY rowid", (day,))]
    if new:
        mix: dict[str, int] = {}
        for _, b, _ in new:
            mix[b] = mix.get(b, 0) + 1
        log(f"today's picks: {len(ids)} of {total} (+{len(new)}: "
            + ", ".join(f"{b} {n}" for b, n in mix.items()) + f"; score >= {min_score})")
    for b in boards:
        if per[b] == 0:
            log(f"  no {b} role scored {min_score}+ that was not picked before")
    return ids


def unsent(day: str | None = None) -> list:
    """Today's picks Telegram has not taken yet, best first."""
    day = day or today()
    with db.connect() as c:
        return c.execute(
            "SELECT j.*, p.board AS pick_board FROM picks p JOIN jobs j ON j.id = p.job_id "
            "WHERE p.picked_on = ? AND p.sent_at IS NULL "
            "ORDER BY j.score DESC, j.first_seen DESC", (day,)).fetchall()


def mark_sent(job_id: int) -> None:
    with db.connect() as c:
        c.execute("UPDATE picks SET sent_at = ? WHERE job_id = ?", (db.now(), job_id))


def ids_for(day: str | None = None) -> set[int]:
    day = day or today()
    with db.connect() as c:
        return {r[0] for r in c.execute(
            "SELECT job_id FROM picks WHERE picked_on = ?", (day,))}
