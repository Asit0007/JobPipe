"""Telegram review queue. Free, and you already run a bot for QuantBot.

Sends the day's shortlist as individual messages with the apply link. Tapping
the link opens the real posting in your browser, where YOU apply.
"""
from __future__ import annotations

import json
from pathlib import Path

import httpx

from . import cooldown, db
from .config import env, profile
from .db import now
from .sources.weworkremotely import EMPLOYER_SEARCH

API = "https://api.telegram.org/bot{token}/sendMessage"


# Telegram's legacy Markdown treats these as formatting. A job title like
# "Linux Administration_94357" therefore opens an italic run that never closes,
# and the API answers 400 "can't parse entities" -- measured 2026-09-13, which
# is how one prepared document sat un-notified while the run said it had queued
# it. Escape every INTERPOLATED value; the literal * and _ in the template are
# the formatting we actually want.
_MD_SPECIALS = ("\\", "_", "*", "`", "[")


def _md(value) -> str:
    out = str(value or "")
    for ch in _MD_SPECIALS:
        out = out.replace(ch, "\\" + ch)
    return out


def _links(job) -> str:
    """The message's link line. A WWR row's apply link is a search for the
    employer's own posting, because applying on WWR is paid; say so."""
    apply = job["apply_url"] or job["url"]
    if apply.startswith(EMPLOYER_SEARCH):
        return f"\n\n[Find on employer's site]({apply}) · [Read on WWR]({job['url']})"
    return f"\n\n[Open posting]({apply})"


def _send(text: str) -> bool:
    token, chat = env("TELEGRAM_BOT_TOKEN"), env("TELEGRAM_CHAT_ID")
    if not (token and chat):
        print(text)
        print("-" * 60)
        return False
    payload = {"chat_id": chat, "text": text, "disable_web_page_preview": True}
    r = httpx.post(API.format(token=token), timeout=20,
                   json={**payload, "parse_mode": "Markdown"})
    if r.status_code == 200:
        return True
    # Fail OPEN, never silent. Escaping should make this unreachable, but a
    # message that cannot be formatted must still arrive -- losing a job
    # notification to a stray punctuation mark is the worst trade available
    # here. Retry once as plain text, which has no parse step to fail.
    if r.status_code == 400:
        plain = httpx.post(API.format(token=token), timeout=20, json=payload)
        if plain.status_code == 200:
            return True
        r = plain
    try:
        why = r.json().get("description", r.text[:120])
    except Exception:
        why = r.text[:120]
    print(f"  ! telegram refused ({r.status_code}): {why}")
    return False


def _send_document(path: Path, caption: str) -> bool:
    """Attach a local file (the tailored PDF). Plain caption: no parse step to fail."""
    token, chat = env("TELEGRAM_BOT_TOKEN"), env("TELEGRAM_CHAT_ID")
    if not (token and chat):
        print(f"[document] {path.name}: {caption}")
        return False
    with path.open("rb") as fh:
        r = httpx.post(API.format(token=token).replace("sendMessage", "sendDocument"),
                       timeout=60, data={"chat_id": chat, "caption": caption[:1000]},
                       files={"document": (path.name, fh, "application/pdf")})
    if r.status_code != 200:
        print(f"  ! telegram refused the PDF ({r.status_code}): {r.text[:120]}")
    return r.status_code == 200


def _pdf_for(job) -> Path | None:
    """The tailored document's PDF: resume_path is out/<id>_<slug>.md."""
    if not job["resume_path"]:
        return None
    pdf = Path(job["resume_path"]).with_suffix(".pdf")
    return pdf if pdf.exists() else None


BOARD_NAMES = {"naukri": "Naukri", "linkedin": "LinkedIn", "indeed": "Indeed",
               "glassdoor": "Glassdoor", "foundit": "foundit", "weworkremotely": "We Work Remotely",
               "remoteok": "Remote OK"}


def _board_name(b: str) -> str:
    return BOARD_NAMES.get(b, (b or "other").replace("_", " ").title())


def send_picks(log=print) -> int:
    """Today's Naukri/LinkedIn picks (picks.py) as their own block. Returns how
    many were delivered. A failure here never stops the normal queue below."""
    from . import picks
    try:
        picks.choose(log=log)
        rows = picks.unsent()
    except Exception as e:
        log(f"  ! picks: {type(e).__name__}: {e}")
        return 0
    if not rows:
        return 0
    by_board = {}
    for r in rows:
        by_board[r["pick_board"]] = by_board.get(r["pick_board"], 0) + 1
    counts = ", ".join(f"{n} {_board_name(b)}" for b, n in by_board.items())
    _send(f"*Today's {len(rows)} best matches* - {now()[:10]}\n{_md(counts)}\n"
          "Each comes with its tailored résumé. Apply yourself, and check every "
          "screening answer before you submit.")
    sent = 0
    for job in rows:
        board = _board_name(job["pick_board"])
        msg = (f"*{_md(board)} pick* | *{job['score']}* | {_md(job['title'])}\n"
               f"{_md(job['company'])} - {_md(job['location'] or 'n/a')}\n\n"
               f"_{_md(job['score_reason'])}_")
        pdf = _pdf_for(job)
        if not pdf:
            msg += "\n\nNo tailored résumé yet: use your general one."
        msg += _links(job)
        if not _send(msg):
            continue
        if pdf:
            _send_document(pdf, f"Tailored résumé + screening answers: {job['company']} - {job['title']}")
        picks.mark_sent(job["id"])
        if job["status"] == "prepared":
            db.update(job["id"], status="queued", notified_at=now())
        sent += 1
    log(f"sent {sent} of {len(rows)} pick(s) ({counts})")
    return sent


def run(log=print) -> None:
    send_picks(log=log)
    cap = profile()["thresholds"]["notify_daily_cap"]
    rows = db.fetch(status="prepared", limit=cap)
    if not rows:
        log("nothing prepared to notify")
        return

    _send(f"*{len(rows)} roles ready for review* - {now()[:10]}\nYou apply. I don't.")

    # Built once for the whole batch: check() would otherwise re-read the
    # applied and in-flight tables for every message.
    applied_idx, flight_idx = cooldown.applied_index(), cooldown.in_flight_index()

    sent = 0
    for job in rows:
        missing = json.loads(job["missing_skills"] or "[]")
        flags = json.loads(job["red_flags"] or "[]")
        msg = (
            f"*{job['score']}* | {_md(job['title'])}\n"
            f"{_md(job['company'])} - {_md(job['location'] or 'n/a')}\n\n"
            f"_{_md(job['score_reason'])}_\n"
        )
        if missing:
            msg += f"\nGaps: {_md(', '.join(missing[:4]))}"
        if flags:
            msg += f"\nFlags: {_md(', '.join(flags[:2]))}"
        # Telegram is where a role is seen FIRST, so a warning missing here is
        # a warning that arrives too late to change anything.
        warn = cooldown.line(cooldown.check(
            job["company"], job_id=job["id"],
            applied=applied_idx, in_flight=flight_idx))
        if warn:
            msg += f"\n\n*{_md(warn)}*"
        msg += _links(job)
        if _send(msg):
            db.update(job["id"], status="queued", notified_at=now())
            sent += 1

    # Report what was SENT, not what was attempted. These differed on
    # 2026-09-13 -- 15 attempted, 14 delivered, and the run printed "queued 15"
    # while one document sat in `prepared` with no notified_at. A count that
    # cannot be wrong about its own failure is the whole point of counting.
    failed = len(rows) - sent
    log(f"queued {sent} for review" + (f"  ({failed} refused by telegram)" if failed else ""))
    db.log_run("notify", failed == 0, f"{sent} sent, {failed} failed")
