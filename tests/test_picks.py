"""Today's picks: the best 1-3 Naukri and LinkedIn roles a day, for the owner to
apply to by hand (owner, 2026-12-11). Applying itself stays human (CLAUDE.md §2)."""
import itertools

import pytest

import jobpipe.notify as notify
import jobpipe.picks as picks
import jobpipe.screening as screening
import jobpipe.tailor as tailor
from jobpipe import db

_ids = itertools.count(1)


@pytest.fixture(autouse=True)
def fresh_db(monkeypatch):
    db.init()
    with db.connect() as c:
        c.execute("DELETE FROM jobs")
        c.execute("DELETE FROM picks")
    monkeypatch.setattr(picks, "profile", lambda: {"thresholds": {
        "shortlist_min_score": 45, "daily_picks_per_board": 3,
        "daily_picks_boards": ["naukri", "linkedin"], "daily_picks_total": 7}})


def job(title, score, source="alert:linkedin", url=None, status="shortlisted",
        company=None, resume_path=None, location="Bengaluru"):
    n = next(_ids)
    url = url or f"https://www.linkedin.com/jobs/view/{n}"
    with db.connect() as c:
        cur = c.execute(
            "INSERT INTO jobs (fingerprint, source, company, company_canonical, title, "
            "location, url, first_seen, last_seen, status, score, score_reason, resume_path) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (f"fp{n}", source, company or f"Co{n}", (company or f"co{n}").lower(), title,
             location, url, db.now(), db.now(), status, score, "fits", resume_path))
        return cur.lastrowid


def test_naukri_linkedin_keep_their_places_and_the_rest_go_to_the_best_anywhere():
    """Total 7: LinkedIn's best 3, Naukri's 2, then the 2 best of what is left
    from any platform -- Indeed 90 and the fourth LinkedIn role (45 vs 44)."""
    li = [job(f"DevOps {s}", s) for s in (45, 50, 65, 70, 40)]
    nk = [job(f"SysAdmin {s}", s, source="alert:naukri",
              url=f"https://www.naukri.com/job-listings-{s}") for s in (45, 55)]
    ind = job("Indeed role", 90, source="alert:indeed", url="https://in.indeed.com/x")
    job("Greenhouse low", 44, source="greenhouse", url="https://boards.greenhouse.io/y")
    got = set(picks.choose(log=lambda *a: None, day="2026-12-11"))
    assert got == {li[3], li[2], li[1], nk[0], nk[1], ind, li[0]}
    with db.connect() as c:
        assert c.execute("SELECT board FROM picks WHERE job_id=?", (ind,)).fetchone()[0] == "indeed"


def test_the_reserved_places_never_push_the_total_past_the_cap(monkeypatch):
    monkeypatch.setattr(picks, "profile", lambda: {"thresholds": {
        "shortlist_min_score": 45, "daily_picks_per_board": 3,
        "daily_picks_boards": ["naukri", "linkedin"], "daily_picks_total": 2}})
    for s in (60, 70, 80):
        job(f"L{s}", s)
    assert len(picks.choose(log=lambda *a: None, day="2026-12-11")) == 2


def test_a_later_run_the_same_day_tops_up_to_the_total_and_keeps_the_first_picks():
    a = job("A", 70)
    assert picks.choose(log=lambda *a: None, day="2026-12-11") == [a]
    b = job("B", 90, source="greenhouse", url="https://boards.greenhouse.io/b")
    assert picks.choose(log=lambda *a: None, day="2026-12-11") == [a, b]


def test_naukri_counted_by_its_link_when_it_came_through_adzuna():
    j = job("Linux Admin", 60, source="adzuna", url="https://www.naukri.com/job-listings-x")
    assert picks.choose(log=lambda *a: None, day="2026-12-11") == [j]


def test_same_day_is_idempotent_and_the_next_day_never_repeats():
    a = job("A", 70)
    first = picks.choose(log=lambda *a: None, day="2026-12-11")
    assert picks.choose(log=lambda *a: None, day="2026-12-11") == first == [a]
    b = job("B", 60)
    assert picks.choose(log=lambda *a: None, day="2026-12-12") == [b]


def test_a_vacancy_already_applied_to_or_listed_twice_is_not_picked():
    job("DevOps Engineer", 60, company="Acme", status="applied")
    job("DevOps Engineer", 70, company="Acme")                 # twin of the applied one
    keep = job("Cloud Engineer", 65, company="Beta")
    job("Cloud Engineer", 55, company="Beta",
        url="https://www.linkedin.com/jobs/view/999")          # second listing
    assert picks.choose(log=lambda *a: None, day="2026-12-11") == [keep]


def test_closed_and_expired_rows_are_never_picked():
    for st in ("applied", "skipped", "expired", "filtered", "scored"):
        job(f"Role {st}", 80, status=st)
    assert picks.choose(log=lambda *a: None, day="2026-12-11") == []


def test_prepare_tailors_todays_picks_before_the_rest_of_the_shortlist(monkeypatch):
    monkeypatch.setattr(picks, "profile", lambda: {"thresholds": {
        "shortlist_min_score": 45, "daily_picks_per_board": 3,
        "daily_picks_boards": ["naukri", "linkedin"], "daily_picks_total": 1}})
    top = job("Top scorer", 90, source="greenhouse", url="https://boards.greenhouse.io/x")
    pick = job("Naukri pick", 45, source="alert:naukri", url="https://www.naukri.com/j")
    picks.choose(log=lambda *a: None)                         # today
    order = [r["id"] for r in tailor.candidates(5)]
    assert order[:2] == [pick, top]


def test_picks_go_out_once_with_the_pdf_and_leave_the_queue_alone(monkeypatch, tmp_path):
    md = tmp_path / "1_acme.md"
    md.write_text("x")
    (tmp_path / "1_acme.pdf").write_bytes(b"%PDF")
    j = job("DevOps", 70, status="prepared", resume_path=str(md))
    k = job("SRE", 60, source="alert:naukri", url="https://www.naukri.com/k")
    texts, docs = [], []
    monkeypatch.setattr(notify, "_send", lambda t: texts.append(t) or True)
    monkeypatch.setattr(notify, "_send_document", lambda p, c: docs.append(p.name) or True)

    assert notify.send_picks(log=lambda *a: None) == 2
    assert docs == ["1_acme.pdf"]
    assert "best matches" in texts[0]
    assert "LinkedIn pick" in texts[1] and "No tailored" not in texts[1]   # best score first
    assert "Naukri pick" in texts[2] and "No tailored" in texts[2]         # no PDF yet
    with db.connect() as c:
        row = c.execute("SELECT status, notified_at FROM jobs WHERE id=?", (j,)).fetchone()
        assert row["status"] == "queued" and row["notified_at"]
        # an untailored pick keeps its status, so prepare can still write its document
        assert c.execute("SELECT status FROM jobs WHERE id=?", (k,)).fetchone()[0] == "shortlisted"

    texts.clear()
    assert notify.send_picks(log=lambda *a: None) == 0 and texts == []


def test_a_refused_pick_is_retried_on_the_next_run(monkeypatch):
    job("DevOps", 70)
    monkeypatch.setattr(notify, "_send", lambda t: "pick" not in t)
    assert notify.send_picks(log=lambda *a: None) == 0
    monkeypatch.setattr(notify, "_send", lambda t: True)
    assert notify.send_picks(log=lambda *a: None) == 1


# --- screening: a job abroad never gets an "authorised to work in India" answer

@pytest.mark.parametrize("loc,abroad", [
    ("Dubai, United Arab Emirates", True), ("Bangkok, Thailand", True), ("UAE", True),
    ("Bengaluru, Karnataka", False), ("Remote, India", False), ("", False), (None, False)])
def test_is_abroad(loc, abroad):
    assert screening.is_abroad(loc) is abroad


@pytest.mark.parametrize("loc,asks_india", [("Dubai", False), ("Pune", True)])
def test_screening_asks_about_india_only_for_a_job_in_india(monkeypatch, loc, asks_india):
    seen = {}
    monkeypatch.setattr(screening, "facts", lambda: {
        "skills": {}, "roles": [{"facts": [{"text": "did x", "verified": True}]}]})
    monkeypatch.setattr(screening, "profile", lambda: {"identity": {"years_experience": 4}})

    def fake(prompt, **k):
        seen["prompt"] = prompt
        return {"answers": []}, "m"

    monkeypatch.setattr(screening, "generate_json_chain", fake)
    out = screening.generate_for({"title": "t", "company": "c", "description": "",
                                  "location": loc})
    assert ("authorised to work in India" in seen["prompt"]) is asks_india
    assert ("work_authorisation" in out["human_only"]) is (not asks_india)
    assert "work_authorisation" not in screening.HUMAN_ONLY       # the shared dict untouched
