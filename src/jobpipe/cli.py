"""Entry points. `python -m jobpipe.cli <stage>`"""
from __future__ import annotations

import sys

from . import db
from .config import DB_PATH, ConfigError, companies, profile
from .normalize import AUTHORITATIVE_SOURCES, canon_company, is_near_duplicate


def cmd_init():
    print(f"db ready at {DB_PATH}")


def cmd_verify_sources():
    from .sources import ashby, greenhouse, lever
    checkers = {"greenhouse": greenhouse.verify, "lever": lever.verify, "ashby": ashby.verify}
    dead = []
    for ats, check in checkers.items():
        for slug in companies().get(ats, []) or []:
            ok = check(slug)
            print(f"  {'OK  ' if ok else 'DEAD'} {ats}/{slug}")
            if not ok:
                dead.append(f"{ats}/{slug}")
    if dead:
        print(f"\n{len(dead)} dead slug(s). Remove or fix them in config/companies.yaml:")
        for d in dead:
            print(f"  - {d}")
    else:
        print("\nall slugs live")


def cmd_ingest():
    from .sources import ALL_SOURCES

    total = {"inserted": 0, "enriched": 0, "seen": 0, "near_dupe": 0}
    for name, fetch in ALL_SOURCES.items():
        print(f"{name}:")
        try:
            jobs = fetch()
        except Exception as e:
            print(f"  {type(e).__name__}: {e} -- skipping source")
            continue
        for job in jobs:
            # The fingerprint catches exact repeats. It does not catch a
            # consultancy reposting the same requisition with the title reworded,
            # which is most of the noise in this market -- and every one of those
            # costs an LLM call. Compare against the same company's recent rows
            # before inserting.
            if _is_repost(job):
                total["near_dupe"] += 1
                continue
            total[db.upsert_job(job)] += 1

    print(f"\n{total['inserted']} new, {total['enriched']} enriched, "
          f"{total['seen']} already known, {total['near_dupe']} near-duplicate reposts skipped")
    db.log_run("ingest", True, f"{total['inserted']} new / {total['near_dupe']} dupes")


# The fuzzy check only earns its keep on aggregators and email alerts, where the
# same job really does arrive three times under three titles. Running it over
# ATS rows costs real postings -- measured against a live board it collapsed
# "Senior Channel Partner Manager" into "Channel Partner Manager".
def _is_repost(job: dict) -> bool:
    if job["source"] in AUTHORITATIVE_SOURCES:
        return False
    for row in db.recent_by_company(job["company_canonical"], within_days=30):
        if row["title"] == job["title"]:
            continue          # exact match is the fingerprint's job, not ours
        if is_near_duplicate(job, {"company": row["company"], "title": row["title"],
                                   "location": row["location"]}):
            return True
    return False


def cmd_fetch_jd():
    from . import jdfetch
    jdfetch.run()


def cmd_score():
    from .score import run
    run()


def cmd_prepare():
    from .tailor import run
    run()


def cmd_screening():
    """Screening answers for one job, printed. `cli.py screening <job_id>`

    prepare already appends these to the markdown; this is for when you want
    them for a role you found yourself, outside the pipeline.
    """
    from . import screening
    if len(sys.argv) < 3:
        print("usage: python -m jobpipe.cli screening <job_id>")
        sys.exit(1)
    with db.connect() as c:
        job = c.execute("SELECT * FROM jobs WHERE id = ?", (sys.argv[2],)).fetchone()
    if not job:
        print(f"no job with id {sys.argv[2]}")
        sys.exit(1)
    print(screening.render(screening.generate_for(job)))


def cmd_tex():
    """Rebuild the .tex (and .json) for prepared jobs. `cli tex [job_id|all]`

    Costs nothing: the payload is stored beside the markdown, so this never
    calls a model. Documents prepared before the sidecar existed are recovered
    from the markdown itself, and the job description is re-read from the DB so
    the skill rows can still be ordered against the JD.
    """
    from . import render
    target = _target_and_force()[0]
    docs = render.documents(target)
    if not docs:
        print(f"no prepared documents matching {target!r} in out/")
        return
    from . import tailor
    for md in docs:
        doc = render.load(md)
        _refresh_job(doc)
        if not doc.get("bullets"):
            print(f"  ! {md.name}: no sourceable bullets, skipped")
            continue

        # Re-run the gate against the CURRENT rules. A fix to claims.py should
        # reach documents already on disk without spending 2 of the tailor
        # model's 20 daily calls to re-tailor them.
        unsourced = (doc.get("flags") or {}).get("unsourced")
        doc["bullets"], doc["flags"] = render.gate(doc["bullets"], doc)
        if unsourced:
            doc["flags"]["unsourced"] = unsourced

        render.write_sidecar(doc, md)
        tex = render.write_tex(doc, md)
        render.write_if_changed(md, tailor._render(
            doc["job"], doc, doc["bullets"], [], doc.get("screening"),
            doc["flags"], models=doc.get("models")))
        flags = doc["flags"]
        bits = []
        if flags.get("dropped"):
            bits.append(f"{len(flags['dropped'])} dropped")
        if flags.get("drift"):
            bits.append(f"{len(flags['drift'])} to check")
        if flags.get("prose"):
            bits.append(f"prose: {flags['prose'][0]['field']}")
        if unsourced:
            bits.append(f"{len(unsourced)} unsourced")
        note = f"  ({', '.join(bits)})" if bits else ""
        print(f"  {tex.name}  {len(doc['bullets'])} bullets{note}")
    print(f"\n{len(docs)} document(s). Compile with: make pdf")


def cmd_readme_stats():
    """Regenerate the README's funnel table from the live DB. `cli readme-stats`

    The numbers in a README rot the moment the pipeline runs again, and a stale
    measurement presented as current is the thing this project keeps writing
    bug-ledger entries about. This makes them reproducible: it re-runs the
    prefilter over every stored row to bucket the kill reasons, which costs
    nothing because the prefilter never calls a model.

    PUBLISHES AGGREGATE COUNTS ONLY. No company, title, location or URL, and
    never `prepared`/`applied` -- the repo is public and those describe the job
    hunt rather than the tool. See CLAUDE.md section 3.
    """
    from collections import Counter

    from .config import ROOT
    from .score import prefilter

    with db.connect() as c:
        rows = c.execute("SELECT title, description, company, location, source, "
                         "status, score FROM jobs").fetchall()
    if not rows:
        print("no rows yet -- run `make ingest` first")
        return

    kills = Counter()
    reached = 0
    for r in rows:
        ok, _, why = prefilter(r)
        if ok:
            reached += 1
        elif why.startswith("title reject"):
            kills["title"] += 1
        elif why.startswith("hard reject"):
            kills["hard"] += 1
        else:
            kills["keyword"] += 1

    shortlisted = sum(1 for r in rows if r["status"] == "shortlisted")
    sources = len({r["source"].split(":")[0] for r in rows})
    total = len(rows)

    table = [
        "| stage | count | |",
        "|---|---:|---|",
        f"| ingested | **{total:,}** | {sources} sources, deduplicated |",
        f"| killed on keywords | -{kills['keyword']:,} | fewer than 2 must-haves present |",
        f"| killed on title | -{kills['title']:,} | sales roles whose JD lists your whole toolchain |",
        f"| killed on hard rejects | -{kills['hard']:,} | seniority, shift work, geography |",
        f"| **reach an LLM call** | **{reached:,}** | {reached * 100 // total}% "
        f"- *this is what protects the free tier* |",
        f"| shortlisted | **{shortlisted:,}** | above `shortlist_min_score` |",
        "| **queued for you** | 15/day cap | because volume is not the goal |",
    ]

    readme = ROOT / "README.md"
    text = readme.read_text()
    start, end = "<!-- funnel:start -->", "<!-- funnel:end -->"
    block = start + "\n" + "\n".join(table) + "\n" + end
    if start in text and end in text:
        text = text[:text.index(start)] + block + text[text.index(end) + len(end):]
    else:
        # First run: replace the hand-written table in place.
        import re as _re
        m = _re.search(r"\| stage \| count \| \|\n(?:\|.*\n)+", text)
        if not m:
            print("! could not find the funnel table in README.md; left untouched")
            return
        text = text[:m.start()] + block + "\n" + text[m.end():]
    readme.write_text(text)
    print("README funnel table updated:")
    for line in table[2:]:
        print("  " + line)


def cmd_site():
    """Export the queue as a static site. `cli site`

    For hosting the dashboard on Vercel or GitHub Pages, neither of which can
    run `review_api.py` -- it needs a server and a writable SQLite file. The
    export is READ-ONLY by construction: marking applied is a database write and
    section 2 keeps `review_api.mark_applied` as its only writer.

    It publishes the entire job hunt and adds no authentication. Put the
    hostname behind Cloudflare Access before the first visit.
    """
    import getpass
    import os

    from . import site

    # Network-edge auth cannot cover the *.vercel.app domain Vercel assigns and
    # will not remove on Hobby, nor a GitHub Pages URL. Encrypting the payload
    # makes the host irrelevant instead of trusting it.
    pw = os.getenv("JOBPIPE_SITE_PASSPHRASE") or ""
    if not pw and sys.stdin.isatty():
        pw = getpass.getpass("Passphrase to encrypt the export (blank = local only): ")
        if pw and pw != getpass.getpass("Confirm: "):
            print("  passphrases did not match")
            sys.exit(1)
    # Refuse BEFORE build(), not after. Without a TTY the prompt above is
    # skipped silently, and build(passphrase=None) unlinks payload.enc and
    # writes the queue in the clear -- so a non-interactive `make deploy` used
    # to DESTROY a good encrypted export and leave plaintext on disk before
    # the exit-2 guard below ever ran. The guard was in the right place for
    # the upload and the wrong place for the export.
    if not pw and not sys.stdin.isatty():
        print("Refusing to export: no passphrase, and no terminal to ask for one.")
        print("  An existing site/payload.enc has NOT been touched.")
        print("  Set JOBPIPE_SITE_PASSPHRASE=... for an unattended run, or run")
        print("  this from a terminal. Local-only plaintext export needs a TTY.")
        sys.exit(2)
    out = site.build(passphrase=pw or None)
    if not pw:
        # Exit NON-ZERO. `make deploy` is `cli site && cd site && vercel --prod`,
        # so returning 0 here let the chain continue and upload the plaintext
        # payload. Naming the file UNENCRYPTED-DO-NOT-HOST.json was supposed to
        # be the safeguard; a filename is not a safeguard when the next command
        # uploads the directory regardless.
        print("\n  Refusing to continue: no passphrase, so the payload is in the clear.")
        print("  Re-run and set one, or serve it locally with:")
        print(f"     cd {out} && python -m http.server 8099")
        sys.exit(2)
    enc = out / "payload.enc"
    if not enc.exists() or enc.stat().st_size < 200:
        print(f"\n  Build produced no usable {enc.name}. Not safe to deploy.")
        sys.exit(2)
    print(f"\n  {enc.name}: {enc.stat().st_size / 1024:.0f} kB of ciphertext")
    print("  Deploy (the data never enters git, and the host only sees ciphertext):")
    print(f"     cd {out} && vercel --prod")
    print("  Keep the passphrase in a password manager. Losing it means re-exporting,")
    print("  not recovering -- there is no reset.")


def cmd_rescreen():
    """Refresh screening answers on prepared docs. `cli rescreen [job_id|all]`

    Costs ONE call per job, against the two that re-running `prepare` would
    spend -- and it leaves the tailored bullets alone, so a document already
    reviewed stays valid. Use it when facts.yaml gains a fact the answers should
    reflect, which is what happened when the work-authorisation fact landed and
    every prepared document was still saying "my candidate profile does not
    specify my work authorization status".
    """
    from . import render, screening, tailor
    target = _target_and_force()[0]
    docs = render.documents(target)
    if not docs:
        print(f"no prepared documents matching {target!r} in out/")
        return
    # Walks TAILOR_CHAIN like prepare does. Without a fallback a rescreen run on a
    # day MODEL_TAILOR is spent or 503ing died on the first document -- which is
    # exactly how 15 documents ended up with no screening answers on 2026-09-02.
    done = 0
    for md in docs:
        doc = render.load(md)
        _refresh_job(doc)
        try:
            doc["screening"] = screening.generate_for(doc["job"])
            # Only the screening half changed; the bullets keep whatever model
            # wrote them, which may be a different one on a different day.
            doc["models"] = {**(doc.get("models") or {}), "screening": doc["screening"].get("model")}
        except Exception as e:
            print(f"  ! {md.name}: {type(e).__name__}: {str(e)[:90]}")
            break
        doc["bullets"], doc["flags"] = render.gate(doc["bullets"], doc)
        render.write_sidecar(doc, md)
        render.write_tex(doc, md)
        md.write_text(tailor._render(doc["job"], doc, doc["bullets"], [],
                                     doc["screening"], doc["flags"],
                                     models=doc.get("models")))
        weak = sum(1 for a in (doc["screening"].get("answers") or [])
                   if a.get("confidence") == "low")
        print(f"  {md.stem}  {len(doc['screening'].get('answers') or [])} answers"
              + (f", {weak} still weak" if weak else ""))
        done += 1
    print(f"\n{done} document(s) refreshed")


def cmd_pdf():
    """Compile prepared .tex files to PDF. `cli pdf [job_id|all]`"""
    from . import render
    engine = render.find_engine()
    if not engine:
        print("no TeX engine found on PATH.\n"
              "  brew install tectonic     # single binary, fetches only what it needs\n"
              "  brew install --cask mactex-no-gui   # the full distribution, ~5 GB\n"
              "Until then the .tex files are ready to compile anywhere, "
              "including overleaf.com.")
        sys.exit(1)

    target, force = _target_and_force()
    docs = render.documents(target)
    made, failed, current = 0, 0, 0
    for md in docs:
        tex = md.with_suffix(".tex")
        if not tex.exists():
            print(f"  ! {tex.name} missing -- run `cli tex` first")
            failed += 1
            continue
        # A PDF newer than its .tex is already the document this .tex renders.
        # Recompiling it costs ~1.3s of tectonic each and rewrites a
        # byte-identical file, and the mtime it resets is how you tell which
        # documents are new. `--force` is the escape hatch.
        if not force and not render.is_stale(tex):
            current += 1
            continue
        ok, detail, pages = render.compile_pdf(tex, engine)
        if not ok:
            print(f"  ! {tex.name}: {detail}")
            failed += 1
            continue
        # The engine already counted, so answer the template's page question
        # rather than leaving a box to eyeball.
        #
        # THREE is the expected shape since 2026-09-08, when the body was set
        # to 14pt (b902ef9) and extarticle made the option stick. Asit chose
        # 14pt deliberately on 2026-09-13; the threshold is what moved, not the
        # font. Before that it warned past two, which after the font change
        # meant it fired on 101 of 101 documents -- and a warning with no
        # negative case is not a signal, it is decoration that teaches you to
        # skip the line.
        limit = profile()["thresholds"].get("max_resume_pages", 3)
        note = "" if pages in (None, 1) else f"  ({pages} pages)"
        if pages and pages > limit:
            note += f"  <- over {limit} pages, trim"
        print(f"  {tex.with_suffix('.pdf').name}{note}")
        made += 1
    parts = [f"{made} PDF(s) written by {engine}"]
    if current:
        parts.append(f"{current} already current (--force to recompile)")
    if failed:
        parts.append(f"{failed} failed")
    print("\n" + ", ".join(parts))
    if failed:
        sys.exit(1)


def _target_and_force() -> tuple[str, bool]:
    """Parse `[job_id|all] [--force]` off argv, in either order."""
    args = sys.argv[2:]
    force = any(a in ("--force", "-f") for a in args)
    target = next((a for a in args if not a.startswith("-")), "all")
    return target, force


def _refresh_job(doc: dict) -> None:
    """Put the live job row back on a payload recovered from markdown.

    The description is what orders the skill rows and picks the tagline
    keywords, and the markdown never carried it.
    """
    job_id = (doc.get("job") or {}).get("id")
    if not job_id:
        return
    with db.connect() as c:
        row = c.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    if row:
        doc["job"].update({k: row[k] for k in row.keys() if k in doc["job"] and row[k]})


def cmd_claims():
    """Show what the never_claim gate is actually looking for.

    The rules in facts.yaml are prose, so the terms are extracted heuristically.
    Read this before trusting the gate -- if a rule is not producing the term
    you meant, reword it in facts.yaml.
    """
    from .claims import never_claim_terms, tech_vocab
    from .config import facts
    cfg = facts()
    by_rule: dict[str, list[str]] = {}
    for term, rule in never_claim_terms(cfg):
        by_rule.setdefault(rule, []).append(term)
    print("never_claim -- a bullet introducing one of these is DROPPED\n")
    for rule, terms in by_rule.items():
        print(f"  {rule[:88]}")
        print(f"      -> {', '.join(terms)}")
    silent = [r for r in (cfg.get("never_claim") or []) if r not in by_rule]
    if silent:
        print(f"\n{len(silent)} rule(s) produced NO term and are not enforced:")
        for r in silent:
            print(f"  - {r[:88]}")
    print(f"\ndrift vocabulary -- introducing one of these is FLAGGED, not dropped\n"
          f"  {', '.join(tech_vocab(cfg))}")


def cmd_notify():
    from .notify import run
    run()


def cmd_picks():
    """Choose today's Naukri/LinkedIn picks (idempotent per day). `cli picks`"""
    from .picks import choose
    choose()


# Fallback tailor. Measured 2026-08-30: zero drift flags across 16 documents
# once the never_claim gate existed, which is what made flash-lite safe here.
# It is also the only model on this key with a large daily quota (CLAUDE.md 6).
FALLBACK_TAILOR = "gemini-flash-lite-latest"



def chain_budget(chain: list[str]) -> tuple[int, str]:
    """(calls left across the configured models of a chain, a readable breakdown).

    A model whose provider has no key is left out: it will be skipped, so its
    budget is not room. Duplicates count once.
    """
    from . import llm
    seen: dict[str, int] = {}
    for m in chain:
        c = llm._canonical(m)
        if c not in seen and llm.has_key(c):
            seen[c] = llm.budget_remaining(c)
    return sum(seen.values()), ", ".join(f"{m} {n}" for m, n in seen.items()) or "no model configured"


def fallback_room(written: int, asked: int, fb_left: int, target: int) -> int:
    """How many jobs to retry on the fallback tailor model. 0 means don't.

    This is bug 7.49, and the whole bug was the first line. It read
    `written == 0`: fall back only when the primary model produced NOTHING.

    Measured twice, and both times the primary produced *something* and then
    died -- 2 of 10 on 2026-09-05, 1 of 10 on 2026-09-12, each time on a run of
    consecutive 503s that burned all 20 of gemini-flash-latest's daily calls.
    `written == 0` was False, so the fallback never ran, and ~90 flash-lite
    calls sat unused against hundreds of shortlisted rows. Both of the last two
    `daily` runs to reach `prepare` hit it.

    `written < asked` subsumes the zero case, so nothing that used to trigger
    stops triggering. The count `tailor.run()` returns was always correct; what
    read it was not -- the same shape as 7.28 (counter vs quota day) and 7.33
    (counter vs cap).

    The room is the SHORTFALL against the day's target, not the target: a
    partial success tops the day up rather than restarting the count, so a run
    that wrote 1 of 10 asks the fallback for at most target-1 more.
    """
    if written >= asked:
        return 0
    return max(0, min(fb_left // 2, target - written))

def cmd_daily():
    """The whole day's run, in the order the data flows. `cli daily`

    ingest -> score -> prepare -> pdf -> notify -> track.

    Two things this does that running the stages by hand does not, both of
    which cost a session to learn:

    - **Sizes `prepare` to the tailor model's remaining budget.** `prepare`
      spends 2 calls per job and MODEL_TAILOR allows 20 a day (7.33), so the
      default limit of 15 asks for 30 and dies halfway through with 429s.
    - **Falls back when the tailor model is sick rather than merely busy.**
      Measured 2026-09-01: gemini-flash-latest returned 503 on all five
      retries and burned a quarter of its daily cap producing nothing. The
      rule is "one probe, then fall back" -- doing that by hand means
      noticing, diagnosing, and re-running.

    A stage that fails does not abort the run; ingest failing still leaves
    yesterday's shortlist worth preparing, and prepare failing still leaves
    documents worth compiling. The summary at the end names what broke.
    """
    from . import llm
    from .config import MODEL_TAILOR, TAILOR_CHAIN
    from .tailor import run as tailor_run

    failed = []

    def stage(name, fn):
        print(f"\n=== {name} " + "=" * (58 - len(name)))
        try:
            return fn()
        except Exception as e:
            print(f"  ! {name} failed: {type(e).__name__}: {e}")
            failed.append(name)
            return None

    stage("ingest", cmd_ingest)
    stage("score", cmd_score)
    # Before prepare, so the picks are tailored first (tailor.candidates).
    stage("picks", cmd_picks)

    # --- prepare, budget-sized and with a fallback -------------------------
    print("\n=== prepare " + "=" * 51)
    shortlisted = len(db.fetch(status="shortlisted", limit=500))
    if not shortlisted:
        print("  nothing shortlisted; skipping")
    else:
        # The chain spends from every model in it, so the room is the sum of what
        # each configured model has left -- not MODEL_TAILOR's alone -- capped at
        # what notify will actually queue (more is work nobody sees).
        refused = [m for m in TAILOR_CHAIN if llm.refusal(m)]
        if refused:
            # Loud, but not fatal: the rest of the chain still runs (7.54's lesson,
            # one bad setting must not take down notify/track with it).
            print(f"  ! TAILOR_CHAIN entries refused (not an allowed provider, see llm.PROVIDERS): {', '.join(refused)}")
        left, parts = chain_budget(TAILOR_CHAIN)
        target = profile()["thresholds"]["notify_daily_cap"]
        affordable = min(left // 2, target)   # tailor call + screening call per job
        print(f"  {shortlisted} shortlisted; the tailor chain has {left} call(s) "
              f"left ({parts}) -> room for {affordable} job(s)")
        asked = min(affordable, shortlisted)
        written = 0
        if affordable >= 1:
            written = stage("prepare", lambda: tailor_run(limit=affordable)) or 0
        # FEWER written than asked for -- not merely zero -- means the model is
        # unavailable for the rest, not that there was nothing to do. That
        # distinction is why run() returns a count.
        #
        # This read `written == 0` and that was bug 7.49, measured twice. On
        # 2026-09-05 five straight 503s burned all 20 of flash-latest's daily
        # calls and produced 2 of 10; on 2026-09-12, 1 of 10. Both times the
        # condition was False, the fallback never ran, and ~90 flash-lite calls
        # -- room for dozens of jobs -- sat unused against hundreds of
        # shortlisted rows. The signal was right and the threshold reading it
        # was wrong, which is 7.28 and 7.33's shape a third time.
        #
        # `written < asked` subsumes the zero case, so nothing that used to
        # trigger stops triggering. Retry once on the model with quota, never
        # in a loop.
        # Redundant when the chain already ends in the fallback model (the
        # default): the chain has walked on to it job by job. Kept for a
        # TAILOR_CHAIN that leaves it out.
        chain_names = {llm._canonical(m) for m in TAILOR_CHAIN}
        if llm._canonical(MODEL_TAILOR) != FALLBACK_TAILOR and FALLBACK_TAILOR not in chain_names:
            fb_left = llm.budget_remaining(FALLBACK_TAILOR)
            # Read the target from notify_daily_cap rather than repeating the
            # 15: more documents than notify will queue is work nobody sees,
            # and two copies of one number is how 7.50 happened.
            fb_room = fallback_room(
                written, asked, fb_left,
                profile()["thresholds"]["notify_daily_cap"])
            if fb_room >= 1:
                print(f"  ! {MODEL_TAILOR} produced {written} of {asked}. "
                      f"Falling back to {FALLBACK_TAILOR} "
                      f"({fb_left} left -> {fb_room} job(s))")
                written += stage("prepare (fallback)",
                                 lambda: tailor_run(limit=fb_room,
                                                    model=FALLBACK_TAILOR)) or 0
            elif written < asked:
                print(f"  ! no budget left on {FALLBACK_TAILOR} either")
        print(f"  prepared {written} document(s)")

    # Free: no LLM call. Always worth running -- prepare writes .tex but never
    # compiles, which is why PDFs went missing on 2026-09-01.
    stage("pdf", lambda: _pdf_all())
    stage("notify", cmd_notify)
    stage("track", cmd_track)
    # Free, and it keeps the public README honest. A stale measurement
    # presented as current is the thing this project keeps writing ledger
    # entries about -- so regenerate it on every run rather than by hand.
    # Publishes aggregate counts only; never a company, title or `applied`.
    stage("readme-stats", cmd_readme_stats)

    print("\n=== summary " + "=" * 51)
    cmd_status()
    if failed:
        print(f"\n  stages that failed: {', '.join(failed)}")
        sys.exit(1)


def _pdf_all():
    """`cli pdf all`, but as a stage that cannot take the run down with it.

    `cmd_pdf` exits 1 when no TeX engine is on PATH. That is right for an
    explicit `cli pdf` -- you asked for a PDF and did not get one -- and wrong
    here: `SystemExit` derives from BaseException, so it slips past `stage()`'s
    `except Exception` and aborts `daily` **before notify and track**.

    This is the normal case on both deployments, not an edge case. The
    Dockerfile deliberately ships no texlive (7.12) and an Actions runner has
    none either, so every scheduled `daily` would have stopped at this stage and
    silently never queued anything to Telegram.
    """
    from . import render
    if not render.find_engine():
        print("  no TeX engine on PATH -- skipping. The .tex files are ready to "
              "compile anywhere;\n  run `make pdf` where one is installed.")
        return
    argv = sys.argv
    sys.argv = ["cli", "pdf", "all"]
    try:
        cmd_pdf()
    finally:
        sys.argv = argv


def cmd_track():
    """Replies from employers and recruiters. `cli track [--dry-run] [--days N]`

    --dry-run lists what each new message would count as: no model call,
    nothing sent to Telegram, nothing written. --days widens the window
    (default TRACK_LOOKBACK_DAYS, 14).
    """
    from .track import run
    days = None
    if "--days" in sys.argv:
        days = int(sys.argv[sys.argv.index("--days") + 1])
    run(days=days, dry_run="--dry-run" in sys.argv)



def cmd_cooldowns():
    """The company database: who you have applied to, and when you are free.

    `cli.py cooldowns [--all]` -- by default only companies still inside the
    window; --all lists every company you have ever applied to.
    """
    import datetime as dt
    from . import cooldown

    show_all = "--all" in sys.argv
    today = dt.date.today()
    days = cooldown.cooldown_days()
    index = cooldown.applied_index()
    if not index:
        print("no applications recorded yet")
        return

    rows = []
    for entry in index.values():
        when = entry["applied"]
        until = when + dt.timedelta(days=days) if when else None
        left = (until - today).days if until else None
        if not show_all and until and until <= today:
            continue
        rows.append((when, until, left, entry))
    rows.sort(key=lambda r: (r[1] or dt.date.max))

    print(f"{len(rows)} company(ies)  |  cooldown {days} days  |  "
          f"{len(index)} applied to in total")
    print(f"{'company':<34} {'applied':<11} {'free on':<11} {'left':>5}  role")
    for when, until, left, e in rows:
        tag = "" if not e.get("manual") else "  (by hand)"
        state = f"{left:>5}" if left is not None and left > 0 else "  now"
        print(f"{e['company'][:33]:<34} {str(when or '?'):<11} "
              f"{str(until or '?'):<11} {state}  {e['role'][:38]}{tag}")

    flight = cooldown.in_flight_index()
    if flight:
        print(f"\n{len(flight)} company(ies) with an unsent document:")
        for e in flight.values():
            print(f"  {e['company'][:33]:<34} {e['status']:<9} {e['role'][:40]}")

def cmd_status():
    from .llm import budget_by_model, budget_remaining
    with db.connect() as c:
        rows = c.execute(
            "SELECT status, COUNT(*) n FROM jobs GROUP BY status ORDER BY n DESC"
        ).fetchall()
    print("pipeline state")
    for r in rows:
        print(f"  {r['status']:<14} {r['n']}")
    if not rows:
        print("  (empty -- run ingest)")
    # Per model, because the quota is per model: 500/day each, not shared.
    # Report the cap PER MODEL even before anything is spent. The old zero-state
    # line read "N per model (none used yet)" using the generic default -- but
    # gemini-flash-latest allows 20/day, not 500, so a fresh quota day printed a
    # ceiling 25x too high for the model that actually constrains `prepare`.
    # That is 7.33's failure surviving in the one path 7.33 did not touch: the
    # counter was fixed, the number it is printed against was not.
    from .config import MODEL_SCORE, MODEL_TAILOR, TAILOR_CHAIN
    from .llm import _cap, _canonical, has_key
    per_model = budget_by_model()
    chain = [_canonical(m) for m in TAILOR_CHAIN if has_key(m)]
    print("\nLLM calls left today")
    for name in dict.fromkeys([MODEL_SCORE, MODEL_TAILOR, *chain, *per_model]):
        left = per_model.get(name, _cap(name))
        used = "" if name in per_model else "  (none used yet)"
        print(f"  {name:<28} {left} of {_cap(name)}{used}")

    stale = profile()["thresholds"].get("stale_after_days")
    if stale:
        print(f"postings are archived after {stale} days without a sighting")
    expire = profile()["thresholds"].get("expire_after_days")
    if expire:
        print(f"jobs leave the queue {expire} days after they were posted or first seen")


COMMANDS = {k[4:].replace("_", "-"): v for k, v in list(globals().items()) if k.startswith("cmd_")}


def main():
    if len(sys.argv) < 2 or sys.argv[1] not in COMMANDS:
        print("usage: python -m jobpipe.cli <" + " | ".join(COMMANDS) + ">")
        sys.exit(1)
    # Idempotent, and cheap. Every command below either reads or writes the DB,
    # and `status` on a fresh checkout used to crash with "no such table".
    db.init()
    try:
        COMMANDS[sys.argv[1]]()
    except ConfigError as e:
        print(f"\nconfig error:\n{e}\n")
        sys.exit(1)


if __name__ == "__main__":
    main()
