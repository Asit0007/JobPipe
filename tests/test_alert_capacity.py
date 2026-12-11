"""The alert channel's capacity gates (measured 2026-08-31).

Three separate gates were silently discarding work, and none of them logged
anything -- which is this channel's entire bug history (7.2, 7.25, 7.34, 7.38):
it produced less than it should and reported success.

  1. `search(QUERY, max_results=25)` was hardcoded while 62 alert emails were
     arriving in a 3-day window. `_search_imap` keeps `uids[-max_results:]`,
     the NEWEST 25, so 37 were dropped per run. Glassdoor sends over half the
     volume, so what got evicted was LinkedIn's and Naukri's mail -- the two
     boards carrying the Indian market.
  2. `DEFAULT_QUERY` searched four hardcoded sender domains, so an alert from
     any other portal was never even looked at.
  3. A posting whose link matched no `JOB_LINK_HINTS` entry was dropped into a
     single untyped counter, so "23 dropped" could not name the silent portal.
"""
import sqlite3

import pytest

from jobpipe.sources import gmail_alerts
from jobpipe.sources.gmail_alerts import DEFAULT_QUERY, _job_links, link_hints


# --- 1. the query reaches every portal, and fails open ----------------------

@pytest.mark.parametrize("domain", [
    "linkedin.com", "naukri.com", "indeed.com", "glassdoor.com",
    "glassdoor.co.in", "foundit.in", "instahyre.com", "cutshort.io",
    "hirist.tech", "shine.com", "timesjobs.com", "wellfound.com",
    "talent500.co",
])
def test_every_planned_portal_is_searched_by_domain(domain):
    assert f"from:{domain}" in DEFAULT_QUERY


def test_the_label_is_ORed_with_the_domains_never_replacing_them():
    """A bare `label:` query loses any alert that missed the label.

    Not hypothetical. Measured against the live mailbox 2026-08-31: the label
    held 58 messages, the domain list 64, and the 6 it missed were every
    LinkedIn alert in the window -- the user's filter does not route
    linkedin.com into the label. Dropping the domains would have zeroed the
    channel the plan calls the biggest unclaimed win.
    """
    assert 'label:"Job Notifications"' in DEFAULT_QUERY
    assert " OR " in DEFAULT_QUERY
    assert "from:linkedin.com" in DEFAULT_QUERY


# --- 2. the message cap is configurable and audible -------------------------

def _capture(monkeypatch, *, arriving, env_cap=None):
    """Run fetch() against a fake mailbox; return (cap_asked_for, log lines)."""
    seen = {}

    def fake_search(query, max_results):
        seen["cap"] = max_results
        return [f"msg{i}" for i in range(min(arriving, max_results))]

    monkeypatch.setattr("jobpipe.gmail.search", fake_search)
    monkeypatch.setattr("jobpipe.gmail.body_text", lambda m: "")
    monkeypatch.setattr("jobpipe.gmail.headers", lambda m: {"from": "x@indeed.com"})
    if env_cap is None:
        monkeypatch.delenv("GMAIL_ALERT_MAX", raising=False)
    else:
        monkeypatch.setenv("GMAIL_ALERT_MAX", str(env_cap))

    lines = []
    gmail_alerts.fetch(log=lines.append)
    return seen.get("cap"), lines


def test_the_cap_is_no_longer_hardcoded_at_25(monkeypatch):
    cap, _ = _capture(monkeypatch, arriving=10)
    assert cap != 25, "the 25-message cap is back; 62 emails arrive in 3 days"
    assert cap == 60


def test_the_cap_is_overridable_from_the_environment(monkeypatch):
    cap, _ = _capture(monkeypatch, arriving=10, env_cap=120)
    assert cap == 120


def test_hitting_the_cap_says_so(monkeypatch):
    """Truncation must never again be invisible.

    `make gmail-imap-check` reporting "25 message(s) matched" was the cap being
    hit, and it read like a measurement of the inbox.
    """
    _, lines = _capture(monkeypatch, arriving=500, env_cap=30)
    assert any("AT THE CAP" in ln for ln in lines), lines


def test_not_hitting_the_cap_stays_quiet(monkeypatch):
    _, lines = _capture(monkeypatch, arriving=5, env_cap=60)
    assert not any("AT THE CAP" in ln for ln in lines), lines
    assert any("of max 60" in ln for ln in lines), lines


# --- 3. link hints are extensible without a release -------------------------

FOUNDIT_EMAIL = (
    "Your job matches\n"
    "https://www.foundit.in/job-detail/devops-engineer-99 DevOps Engineer at Acme\n"
)


def test_an_unknown_portals_links_are_invisible_by_default(monkeypatch):
    monkeypatch.delenv("GMAIL_EXTRA_LINK_HINTS", raising=False)
    assert _job_links(FOUNDIT_EMAIL) == []


def test_a_measured_hint_from_the_environment_is_honoured(monkeypatch):
    monkeypatch.setenv("GMAIL_EXTRA_LINK_HINTS", "foundit.in/job-detail")
    assert [u for _, u in _job_links(FOUNDIT_EMAIL)] == [
        "https://www.foundit.in/job-detail/devops-engineer-99"
    ]


def test_hints_are_matched_case_insensitively(monkeypatch):
    """7.35: the real Glassdoor link was `.../partner/jobListing.htm`.

    The hint list held the lowercase `.com` spelling -- wrong case AND wrong
    TLD -- so every Glassdoor link was skipped. Whatever a user pastes into
    .env gets lowercased on both sides.
    """
    monkeypatch.setenv("GMAIL_EXTRA_LINK_HINTS", "  FoundIt.IN/Job-Detail  ")
    assert len(_job_links(FOUNDIT_EMAIL)) == 1


def test_an_empty_setting_adds_nothing(monkeypatch):
    monkeypatch.setenv("GMAIL_EXTRA_LINK_HINTS", "")
    monkeypatch.delenv("GMAIL_ALERT_MAX", raising=False)
    assert link_hints() == gmail_alerts.JOB_LINK_HINTS


def test_the_builtin_hints_are_never_lost(monkeypatch):
    monkeypatch.setenv("GMAIL_EXTRA_LINK_HINTS", "foundit.in/job-detail")
    for hint in gmail_alerts.JOB_LINK_HINTS:
        assert hint in link_hints()


# --- 4. a silent portal names itself ----------------------------------------

def _run_alert(monkeypatch, body, sender, titles, hints=None):
    if hints is None:
        monkeypatch.delenv("GMAIL_EXTRA_LINK_HINTS", raising=False)
    else:
        monkeypatch.setenv("GMAIL_EXTRA_LINK_HINTS", hints)
    monkeypatch.setattr("jobpipe.gmail.search", lambda q, max_results: ["m"])
    monkeypatch.setattr("jobpipe.gmail.body_text", lambda m: body)
    monkeypatch.setattr("jobpipe.gmail.headers", lambda m: {"from": sender})
    monkeypatch.setattr(gmail_alerts, "generate_json", lambda *a, **k: {
        "jobs": [{"title": t, "company": "Acme"} for t in titles]})
    lines = []
    jobs = gmail_alerts.fetch(log=lines.append)
    return jobs, lines


def test_an_unrecognised_host_is_reported_as_a_MISSING_HINT(monkeypatch):
    """No recognisable link in the email at all -- a hint really is missing."""
    jobs, lines = _run_alert(monkeypatch, FOUNDIT_EMAIL, "alerts@foundit.in",
                             ["DevOps Engineer"])
    assert jobs == [], "a posting with no confident link must be dropped"
    hint = [ln for ln in lines if "no recognisable" in ln]
    assert hint, lines
    assert "foundit" in hint[0], "the log must name the board"
    assert "GMAIL_EXTRA_LINK_HINTS" in hint[0], "and say how to fix it"


def test_a_known_host_that_cannot_pair_a_TITLE_is_not_blamed_on_hints(monkeypatch):
    """The 88-of-97 case, measured 2026-09-01.

    Glassdoor/Indeed/LinkedIn already had hints, yet the log told you to add
    one. The real fault is _match_link refusing to guess (7.3): the model
    paraphrased the title, or no unclaimed link sits within MAX_LINK_DISTANCE.
    A wrong diagnostic is worse than none -- 7.32.
    """
    body = ("Jobs for you\n"
            "https://linkedin.com/jobs/view/111 Senior DevOps Engineer at Acme\n")
    jobs, lines = _run_alert(monkeypatch, body, "jobalerts-noreply@linkedin.com",
                             ["Totally Paraphrased Title"])
    assert jobs == [], "a paraphrased title must not be paired to a link"
    blame = [ln for ln in lines if "GMAIL_EXTRA_LINK_HINTS" in ln]
    assert not blame, f"must NOT blame hints when links were present: {blame}"
    got = [ln for ln in lines if "no confident title match" in ln]
    assert got, lines
    assert "linkedin" in got[0]


def test_wellfound_is_a_named_board_not_anonymous_email(monkeypatch):
    """Unmapped senders land as `alert:email`, hiding their per-source yield."""
    body = ("New matches\n"
            "https://wellfound.com/jobs?job_listing_slug=123-devops-engineer"
            " DevOps Engineer at Acme\n")
    jobs, _ = _run_alert(monkeypatch, body, '"Wellfound" <team@hi.wellfound.com>',
                         ["DevOps Engineer"],
                         hints="wellfound.com/jobs?job_listing_slug")
    assert len(jobs) == 1, "the measured Wellfound link must be recognised"
    assert jobs[0]["source"] == "alert:wellfound", jobs[0]["source"]


# --- 5. the two config gaps the runbook exposed -----------------------------

def test_the_example_profile_accepts_the_target_cities():
    """Asserted against the TEMPLATE, never the user's private config.

    CI runs `make config`, which generates config from the *.example.yaml
    files, so a test that reads config/profile.yaml passes locally and fails
    in CI for reasons unrelated to the code. That trap has now caught
    test_facts_gate.py and test_every_skill_in_facts_yaml_lands_in_a_row.
    """
    import pathlib

    import yaml

    example = pathlib.Path(__file__).resolve().parents[1] / "config" / "profile.example.yaml"
    locations = yaml.safe_load(example.read_text())["identity"]["locations_ok"]
    lowered = {str(x).lower() for x in locations}
    for city in ("bengaluru", "bhubaneswar", "dehradun", "remote"):
        assert city in lowered, f"{city} missing -- the scorer is told nothing about it"


def test_a_remote_location_earns_the_bonus():
    from jobpipe.score import REMOTE_BONUS, apply_penalties

    job = {"title": "DevOps Engineer", "description": "", "company": "Acme",
           "source": "greenhouse", "location": "Remote - India"}
    score, applied = apply_penalties(70, job)
    assert score == 70 + REMOTE_BONUS
    assert any("remote" in a for a in applied)


def test_remote_in_the_DESCRIPTION_earns_nothing():
    """Bug 7.18's lesson, applied before it could happen again.

    "remote" is ordinary prose in a JD -- "remote hands", "supporting remote
    teams", "remote desktop" -- and appears in postings for fully onsite roles.
    Only the location field carries the signal.
    """
    from jobpipe.score import apply_penalties

    job = {"title": "DevOps Engineer", "company": "Acme", "source": "greenhouse",
           "location": "Bengaluru, Karnataka",
           "description": "Provide remote hands support to remote teams over "
                          "remote desktop from our Bengaluru office."}
    score, applied = apply_penalties(70, job)
    assert score == 70, f"description prose moved the score: {applied}"


def test_a_row_without_a_location_column_does_not_crash():
    """sqlite3.Row has no .get() and raises IndexError, not KeyError.

    The same shape that made claims.gate() crash on every prepare run while
    every test passed, because the tests all used dicts.
    """
    from jobpipe.score import apply_penalties

    assert apply_penalties(70, {"title": "DevOps Engineer", "description": "",
                                "company": "Acme", "source": "greenhouse"})[0] == 70


def test_a_real_sqlite3_row_gets_the_bonus():
    from jobpipe.score import REMOTE_BONUS, apply_penalties

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    row = conn.execute(
        "select 'DevOps Engineer' as title, '' as description, 'Acme' as company,"
        " 'greenhouse' as source, 'Remote' as location"
    ).fetchone()
    assert apply_penalties(70, row)[0] == 70 + REMOTE_BONUS


# --- 6. remote reads the schema's flag, not a second derivation -------------

def _row(**cols):
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    base = {"title": "DevOps Engineer", "description": "", "company": "Acme",
            "source": "greenhouse", "location": "Bengaluru, Karnataka"}
    base.update(cols)
    sel = ", ".join(f":{k} as {k}" for k in base)
    return conn.execute(f"select {sel}", base).fetchone()


def test_the_stored_remote_flag_wins_over_the_location_text():
    """The 29-row case: title says remote, location says India.

    "Senior AWS Cloud Engineer (Remote, Full-Time)" at location=India is
    exactly the India-located remote inventory this search wants, and a
    location-text match cannot see it.
    """
    from jobpipe.score import REMOTE_BONUS, apply_penalties

    job = _row(title="Senior AWS Cloud Engineer (Remote, Full-Time)",
               location="India", remote=1)
    score, applied = apply_penalties(70, job)
    assert score == 70 + REMOTE_BONUS, applied


def test_an_onsite_row_gets_nothing_even_if_its_text_says_remote():
    from jobpipe.score import apply_penalties

    job = _row(location="Bengaluru, Karnataka", remote=0,
               description="Provide remote hands support to remote teams.")
    assert apply_penalties(70, job)[0] == 70


def test_the_flag_is_not_re_derived_when_it_is_present():
    """remote=0 must beat a location that reads 'Remote'.

    Not a hypothetical preference -- it is what "one definition, shared"
    means. Two sources of truth that disagree is the bug being fixed.
    """
    from jobpipe.score import apply_penalties

    assert apply_penalties(70, _row(location="Remote", remote=0))[0] == 70


# --- 7. `cli daily` sizes prepare to the budget and falls back --------------

def test_prepare_is_sized_to_the_tailor_budget_not_the_default_15(monkeypatch):
    """prepare costs 2 calls/job against a 20/day cap (7.33).

    The default limit of 15 asks for 30 calls and dies halfway with 429s.
    """
    from jobpipe import cli

    seen = {}
    monkeypatch.setattr(cli, "cmd_ingest", lambda: None)
    monkeypatch.setattr(cli, "cmd_score", lambda: None)
    monkeypatch.setattr(cli, "cmd_picks", lambda: None)
    monkeypatch.setattr(cli, "cmd_notify", lambda: None)
    monkeypatch.setattr(cli, "cmd_track", lambda: None)
    monkeypatch.setattr(cli, "cmd_status", lambda: None)
    monkeypatch.setattr(cli, "cmd_readme_stats", lambda: None)
    monkeypatch.setattr(cli, "_pdf_all", lambda: None)
    monkeypatch.setattr(cli.db, "fetch", lambda **k: [object()] * 40)
    monkeypatch.setattr("jobpipe.llm.budget_remaining", lambda m=None: 9)
    # One-model chain: the sizing rule as it was written, before the chain (2026-09-27).
    monkeypatch.setattr("jobpipe.config.TAILOR_CHAIN", ["gemini-flash-latest"])
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")

    def fake_tailor(limit=15, model=None, log=print):
        seen["limit"], seen["model"] = limit, model
        return limit

    monkeypatch.setattr("jobpipe.tailor.run", fake_tailor)
    cli.cmd_daily()
    assert seen["limit"] == 4, f"9 calls // 2 = 4 jobs, got {seen['limit']}"


def test_a_tailor_that_produces_nothing_triggers_the_fallback(monkeypatch):
    """Zero written with jobs waiting means the model is sick, not idle.

    Measured 2026-09-01: gemini-flash-latest returned 503 on all five retries
    and burned a quarter of its daily cap for zero documents.
    """
    from jobpipe import cli

    calls = []
    for name in ("cmd_ingest", "cmd_score", "cmd_picks", "cmd_notify", "cmd_track",
                 "cmd_status", "cmd_readme_stats"):
        monkeypatch.setattr(cli, name, lambda: None)
    monkeypatch.setattr(cli, "_pdf_all", lambda: None)
    monkeypatch.setattr(cli.db, "fetch", lambda **k: [object()] * 40)
    monkeypatch.setattr("jobpipe.llm.budget_remaining", lambda m=None: 20)
    monkeypatch.setattr("jobpipe.config.MODEL_TAILOR", "gemini-flash-latest")
    # A chain WITHOUT the fallback model keeps the separate fallback stage (the
    # default chain ends in it and needs no stage: see the chain tests below).
    monkeypatch.setattr("jobpipe.config.TAILOR_CHAIN", ["gemini-flash-latest"])
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")

    def fake_tailor(limit=15, model=None, log=print):
        calls.append(model)
        return 0 if model is None else 3      # primary dies, fallback works

    monkeypatch.setattr("jobpipe.tailor.run", fake_tailor)
    cli.cmd_daily()
    assert len(calls) == 2, f"expected a retry, got {calls}"
    assert calls[1] == cli.FALLBACK_TAILOR, calls


def test_no_second_attempt_when_the_primary_tailor_worked(monkeypatch):
    """A tailor that produced EVERYTHING asked for is not retried.

    This test used to return 5 against a budget that asked for 10 and assert no
    retry -- i.e. it encoded bug 7.49 as intended behaviour, because "worked"
    was reading a partial failure as success. Retightened to the real boundary
    rather than deleted: the property is sound, the number was wrong. The
    partial case now has its own test below.
    """
    from jobpipe import cli

    calls = []
    for name in ("cmd_ingest", "cmd_score", "cmd_picks", "cmd_notify", "cmd_track",
                 "cmd_status", "cmd_readme_stats"):
        monkeypatch.setattr(cli, name, lambda: None)
    monkeypatch.setattr(cli, "_pdf_all", lambda: None)
    monkeypatch.setattr(cli.db, "fetch", lambda **k: [object()] * 40)
    monkeypatch.setattr("jobpipe.llm.budget_remaining", lambda m=None: 20)
    monkeypatch.setattr("jobpipe.config.TAILOR_CHAIN", ["gemini-flash-latest"])
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    # 20 calls / 2 per job = 10 asked for; return all 10.
    monkeypatch.setattr("jobpipe.tailor.run",
                        lambda limit=15, model=None, log=print: calls.append(model) or 10)
    cli.cmd_daily()
    assert calls == [None], f"must not re-run a tailor that worked: {calls}"


def test_a_PARTIAL_tailor_failure_DOES_retry_on_the_fallback(monkeypatch):
    """Bug 7.49, end to end through cmd_daily.

    Measured 2026-09-12: 1 document of 10 asked for, the rest lost to a 503
    storm, and the fallback model's budget -- room for dozens more -- went
    unspent because the condition read `written == 0`.
    """
    from jobpipe import cli

    calls = []
    for name in ("cmd_ingest", "cmd_score", "cmd_picks", "cmd_notify", "cmd_track",
                 "cmd_status", "cmd_readme_stats"):
        monkeypatch.setattr(cli, name, lambda: None)
    monkeypatch.setattr(cli, "_pdf_all", lambda: None)
    monkeypatch.setattr(cli.db, "fetch", lambda **k: [object()] * 40)
    monkeypatch.setattr("jobpipe.llm.budget_remaining", lambda m=None: 20)
    monkeypatch.setattr("jobpipe.config.MODEL_TAILOR", "gemini-flash-latest")
    monkeypatch.setattr("jobpipe.config.TAILOR_CHAIN", ["gemini-flash-latest"])
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")

    def fake_tailor(limit=15, model=None, log=print):
        calls.append(model)
        return 1 if model is None else 7      # 1 of 10, then the fallback works

    monkeypatch.setattr("jobpipe.tailor.run", fake_tailor)
    cli.cmd_daily()
    assert len(calls) == 2, f"a partial failure must still fall back: {calls}"
    assert calls[1] == cli.FALLBACK_TAILOR, calls


# --- 8. The tailor chain (2026-09-27) ----------------------------------------

def _daily_with(monkeypatch, *, chain, budgets, keys):
    from jobpipe import cli

    calls = []
    for name in ("cmd_ingest", "cmd_score", "cmd_picks", "cmd_notify", "cmd_track",
                 "cmd_status", "cmd_readme_stats"):
        monkeypatch.setattr(cli, name, lambda: None)
    monkeypatch.setattr(cli, "_pdf_all", lambda: None)
    monkeypatch.setattr(cli.db, "fetch", lambda **k: [object()] * 40)
    monkeypatch.setattr("jobpipe.llm.budget_remaining", lambda m=None: budgets.get(m, 0))
    monkeypatch.setattr("jobpipe.config.TAILOR_CHAIN", chain)
    for k in ("GEMINI_API_KEY", "GROQ_API_KEY", "OLLAMA_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    for k in keys:
        monkeypatch.setenv(k, "test-key")

    def fake_tailor(limit=15, model=None, log=print):
        calls.append((limit, model))
        return limit

    monkeypatch.setattr("jobpipe.tailor.run", fake_tailor)
    cli.cmd_daily()
    return calls


def test_a_chain_ending_in_the_fallback_runs_ONE_prepare_sized_to_the_whole_chain(monkeypatch):
    """The chain walks on to flash-lite job by job, so a second fallback stage
    would only re-ask for the same room. Size = every configured model's budget,
    capped at what notify queues (15 in the example profile)."""
    calls = _daily_with(
        monkeypatch,
        chain=["gemini-flash-latest", "groq:qwen/qwen3.8-27b", "gemini-flash-lite-latest"],
        budgets={"gemini-flash-latest": 4, "groq:qwen/qwen3.8-27b": 6, "gemini-flash-lite-latest": 2},
        keys=["GEMINI_API_KEY", "GROQ_API_KEY"])
    assert calls == [(6, None)], calls          # (4 + 6 + 2) // 2 = 6, one run, the chain decides


def test_a_provider_without_a_key_adds_no_room(monkeypatch):
    """Its models are skipped at call time, so counting their budget would ask for
    jobs nothing can write."""
    calls = _daily_with(
        monkeypatch,
        chain=["gemini-flash-latest", "groq:qwen/qwen3.8-27b", "gemini-flash-lite-latest"],
        budgets={"gemini-flash-latest": 4, "groq:qwen/qwen3.8-27b": 40, "gemini-flash-lite-latest": 2},
        keys=["GEMINI_API_KEY"])
    assert calls == [(3, None)], calls          # Groq has no key: (4 + 2) // 2


def test_the_chain_never_asks_for_more_than_notify_will_queue(monkeypatch):
    from jobpipe.config import profile

    cap = profile()["thresholds"]["notify_daily_cap"]
    calls = _daily_with(
        monkeypatch,
        chain=["gemini-flash-latest", "gemini-flash-lite-latest"],
        budgets={"gemini-flash-latest": 20, "gemini-flash-lite-latest": 500},
        keys=["GEMINI_API_KEY"])
    assert calls == [(cap, None)], calls


def test_a_chain_ending_in_a_gemini_prefixed_fallback_still_counts_as_ending_in_it(monkeypatch):
    """Review #8: a raw-string check missed 'gemini:gemini-flash-lite-latest' and ran the
    fallback stage a second time on the same model."""
    calls = _daily_with(
        monkeypatch,
        chain=["gemini-flash-latest", "gemini:gemini-flash-lite-latest"],
        budgets={"gemini-flash-latest": 4, "gemini-flash-lite-latest": 6},
        keys=["GEMINI_API_KEY"])
    assert calls == [(5, None)], calls


def test_a_refused_chain_entry_does_not_abort_daily(monkeypatch, capsys):
    """Review #2 end to end: notify/track must still run after a bad TAILOR_CHAIN line."""
    calls = _daily_with(
        monkeypatch,
        chain=["mistral:ministral-14b-latest", "gemini-flash-latest"],
        budgets={"gemini-flash-latest": 6},
        keys=["GEMINI_API_KEY"])
    assert calls == [(3, None)], calls
    assert "TAILOR_CHAIN entries refused" in capsys.readouterr().out


# --- 5. a reply in the wrong shape costs one email, not the whole source ------

def test_a_bare_list_reply_is_read_as_the_jobs(monkeypatch):
    """2026-10-01 and 2026-10-11: the model answered [..] instead of {"jobs": [..]},
    `.get` raised outside the per-email try, and every alert email was lost."""
    body = "DevOps Engineer\\nhttps://www.linkedin.com/jobs/view/123"
    monkeypatch.delenv("GMAIL_EXTRA_LINK_HINTS", raising=False)
    monkeypatch.setattr("jobpipe.gmail.search", lambda q, max_results: ["a", "b", "c"])
    monkeypatch.setattr("jobpipe.gmail.body_text", lambda m: body)
    monkeypatch.setattr("jobpipe.gmail.headers", lambda m: {"from": "jobs@linkedin.com"})
    replies = iter([
        [{"title": "DevOps Engineer", "company": "Acme"}],   # bare list
        ["not a job", 7],                                    # junk entries
        "a string",                                          # not JSON-shaped at all
    ])
    monkeypatch.setattr(gmail_alerts, "generate_json", lambda *a, **k: next(replies))
    jobs = gmail_alerts.fetch(log=lambda *_: None)
    assert [j["title"] for j in jobs] == ["DevOps Engineer"]


def test_naukri_alert_links_are_recognised():
    """Real job_alerts_jasp mail links to /jd/job-listings-..., measured 2026-10-11."""
    from jobpipe.sources.gmail_alerts import _job_links
    text = ("Azure DevOps Engineer https://www.naukri.com/jd/job-listings-azure-devops-"
            "engineer-acme-pune-5-to-10-years-230926017543?xp=1&src=ja20260924911 "
            "View All Recommendations https://www.naukri.com/mnjuser/recommendedjobs")
    urls = [u for _, u in _job_links(text)]
    assert len(urls) == 1 and "/jd/job-listings-azure-devops-engineer" in urls[0]
