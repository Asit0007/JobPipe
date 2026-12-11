"""Screening-question answers -- the one genuinely great idea in AIHawk,
rebuilt without the browser automation or the stored password.

These are the questions that actually eat your evening: every portal asks the
same twelve, worded differently. We generate your answers once, keep the
sensitive ones under human control, and hand you a copy-paste panel.
"""
from __future__ import annotations

import json

from .config import TAILOR_CHAIN, facts, profile
from .llm import generate_json_chain

# Questions the pipeline will NEVER answer on your behalf. These are
# negotiating positions, not data-entry fields.
HUMAN_ONLY = {
    "notice_period": "Your call, per employer. Check profile.yaml notice_period_days.",
    "current_ctc": "Deflect unless legally required. profile.yaml has disclose_current_ctc: false.",
    "expected_ctc": "Anchor high. Never the first number if you can avoid it.",
    "willing_to_relocate": "Depends on the offer. Do not pre-commit in a form.",
    "reason_for_leaving": "Keep it forward-looking and short. Never negative about your current employer.",
}

# Places where the owner would need a work visa (owner, 2026-12-11: UAE and
# Thailand added to the search). For a job there, "Are you authorised to work
# in India" is the wrong question and the true answer to the right one depends
# on the employer's sponsorship, so it is the owner's to answer, never drafted.
ABROAD = ("uae", "united arab emirates", "dubai", "abu dhabi", "sharjah", "ajman",
          "ras al khaimah", "fujairah", "thailand", "bangkok", "chiang mai",
          "phuket", "pattaya", "chonburi")


def is_abroad(location: str | None) -> bool:
    loc = (location or "").lower()
    return any(place in loc for place in ABROAD)


PROMPT = """Draft answers to standard job-application screening questions.

CANDIDATE FACTS (the only truth available -- do not exceed them):
Strong skills: {strong}
Working knowledge: {working}
Some exposure: {exposure}
Years of experience: {years}
Verified accomplishments:
{bullets}

TARGET JOB
{title} at {company}
{description}

Return JSON:
{{
  "answers": [
    {{"question":"<the standard question>","answer":"<answer, max 40 words>","confidence":"high"|"medium"|"low"}}
  ]
}}

Cover these questions:
1. Years of experience with the primary technology in this JD
2. Years of experience with the secondary technology in this JD
3. Why are you interested in this role
4. Describe a production incident you handled
5. What is your experience with automation and infrastructure as code
6. Do you have experience in a 24x7 or on-call environment
{auth_question}
RULES:
- If the JD demands a technology the candidate only has exposure to, answer with the
  true lower number and mark confidence "low". Never inflate a year count.
- No filler, no enthusiasm padding. Plain declarative sentences.
- Answer 4 using ONLY the verified accomplishments listed above.
"""


def generate_for(job, model: str | None = None, models: list[str] | None = None) -> dict:
    """Screening answers. `model` pins one model; else `models`, else TAILOR_CHAIN.
    The returned dict's `model` is the one that answered (provenance)."""
    cfg, p = facts(), profile()
    skills = cfg.get("skills", {})
    bullets = [
        f["text"]
        for group in (cfg.get("roles", []) + cfg.get("projects", []))
        for f in (group.get("facts") or [])
        if f.get("verified")
    ]
    if not bullets:
        return {"answers": [], "error": "No verified facts in config/facts.yaml"}

    abroad = is_abroad(job["location"] if "location" in job.keys() else None)
    out, used = generate_json_chain(
        PROMPT.format(
            strong=", ".join(skills.get("strong", [])),
            working=", ".join(skills.get("working", [])),
            exposure=", ".join(skills.get("exposure", [])),
            years=p["identity"]["years_experience"],
            bullets="\n".join(f"- {b}" for b in bullets),
            title=job["title"], company=job["company"],
            description=(job["description"] or "")[:4000],
            auth_question="" if abroad else "7. Are you authorised to work in India\n",
        ),
        models=[model] if model else (models or TAILOR_CHAIN), temperature=0.3,
    )
    out = out if isinstance(out, dict) else {"answers": out}
    out["answers"] = _valid_answers(out.get("answers"))
    out["model"] = used
    out["human_only"] = dict(HUMAN_ONLY)
    if abroad:
        out["human_only"]["work_authorisation"] = (
            f"This role is in {job['location']}: you would need a work visa. "
            "Answer yourself, and ask whether the employer sponsors it.")
    return out


def _valid_answers(answers) -> list[dict]:
    """Only answers that carry a question and an answer, as text.

    On 2026-12-10 a model returned an answer with no "question" key; render()
    raised KeyError and ended the whole prepare stage after 11 documents (the
    log then said "prepared 0"). A malformed answer is dropped, never guessed at.
    """
    if not isinstance(answers, list):
        return []
    return [a for a in answers if isinstance(a, dict)
            and isinstance(a.get("question"), str) and a["question"].strip()
            and isinstance(a.get("answer"), str) and a["answer"].strip()]


def render(payload: dict) -> str:
    lines = ["## Screening answers\n"]
    for a in _valid_answers(payload.get("answers")):
        flag = {"high": "", "medium": " *(verify)*", "low": " **(weak -- consider skipping this role)**"}
        lines.append(f"**{a['question']}**{flag.get(a.get('confidence'), '')}  \n{a['answer']}\n")
    lines.append("\n## You answer these yourself\n")
    for k, v in payload.get("human_only", {}).items():
        lines.append(f"- **{k.replace('_',' ').title()}** - {v}")
    return "\n".join(lines)
