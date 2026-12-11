"""Long alert emails, repeated titles and already-read mail (2026-12-09/11).

Measured on the live mailbox over a 3-day window: 28 of 46 Indeed emails were
longer than the 12,000 chars the extraction prompt read, and 114 Indeed + 178
Naukri posting links sat past the cut -- never shown to the model, never
counted as dropped. Separately, an Indeed alert listing "DevOps Engineer" three
times paired only the first; the others were logged as "no confident title
match". And every run re-parsed the whole 3-day window, a model call per email
for mail an earlier run had already read.
"""
import re

import pytest

from jobpipe import db
from jobpipe.sources import gmail_alerts as ga


def indeed_email(titles, header="devops engineer"):
    """Indeed's real layout: a block per posting, the link at the END."""
    head = (f"Indeed Job Alert\n{len(titles)} new {header} vacancies in Bengaluru\n\n"
            f"See matching results: https://in.indeed.com/jobs?q=devops+engineer\n\n")
    blocks = []
    for i, title in enumerate(titles):
        blocks.append(
            f"{title}\nCompany{i:02d} - Bengaluru, Karnataka\n"
            f"Rs 15,00,000 a year\n"
            f'&lt;ul style="list-style-type:circle;Margin-top: 0px;"&gt; &lt;li&gt;'
            f"{'We run Kubernetes on AWS with Terraform. ' * 18}&lt;/li&gt;&lt;/ul&gt;\n"
            f"1 day ago\nhttps://in.indeed.com/rc/clk/dl?jk={i:016x}&from=ja\n")
    return head + "\n".join(blocks)


def link_of(i):
    return f"https://in.indeed.com/rc/clk/dl?jk={i:016x}&from=ja"


# --- escaped snippet markup -------------------------------------------------

def test_escaped_tags_are_removed_and_the_words_kept():
    s = ('&lt;ul style="list-style-type:circle;"&gt; &lt;li&gt;Run AWS &amp; Azure'
         '&lt;/li&gt;&lt;/ul&gt;')
    out = ga._strip_escaped_markup(s)
    assert "&lt;" not in out and "style=" not in out
    assert "Run AWS &amp; Azure" in out          # a real entity in the text stays


def test_a_bare_less_than_in_prose_is_left_alone():
    s = "salary &lt; 20 LPA and &gt; 10 LPA"
    assert ga._strip_escaped_markup(s) == s


# --- long emails are split, not cut -----------------------------------------

def test_a_short_email_is_one_piece():
    text = indeed_email(["DevOps Engineer"])
    assert ga._chunks(text) == [text]


def test_a_long_email_is_split_and_nothing_is_lost():
    text = indeed_email([f"Cloud Engineer {i}" for i in range(22)])
    assert len(text) > ga.PROMPT_CHARS
    pieces = ga._chunks(text)
    assert len(pieces) > 1
    assert "".join(pieces) == text
    assert all(len(p) <= ga.PROMPT_CHARS for p in pieces)


def test_every_posting_keeps_its_title_and_its_link_in_the_same_piece():
    text = indeed_email([f"Cloud Engineer {i}" for i in range(22)])
    for i in range(22):
        holders = [p for p in ga._chunks(text) if f"Cloud Engineer {i}\n" in p]
        assert len(holders) == 1 and link_of(i) in holders[0], i


# --- repeated titles ----------------------------------------------------------

TITLES = ["Senior DevOps Engineer", "DevOps Engineer", "Lead DevOps Engineer",
          "DevOps Engineer", "DevOps Engineer"]


def test_a_repeated_title_pairs_with_its_own_companys_link():
    """The old match took the FIRST "devops engineer" in the email -- the
    alert's own heading -- for every one of them."""
    text = indeed_email(TITLES)
    links, claimed = ga._job_links(text), set()
    for i, title in enumerate(TITLES):
        url = ga._match_link(title, text, links, claimed, f"Company{i:02d}")
        assert url == link_of(i), (i, title)
        claimed.add(url)


def test_without_a_company_a_repeated_title_behaves_as_before():
    text = indeed_email(TITLES)
    links = ga._job_links(text)
    old = min((abs(lp - text.lower().find("devops engineer")), u) for lp, u in links)[1]
    assert ga._match_link("DevOps Engineer", text, links, set()) == old


def test_a_paraphrased_title_still_yields_no_link():
    text = indeed_email(TITLES)
    assert ga._match_link("DevOps Eng.", text, ga._job_links(text), set(), "Company01") == ""


# --- fetch(): pieces, and mail an earlier run read ---------------------------

class Mail:
    def __init__(self, mid, text):
        self.mid, self.text = mid, text


def fake_model(calls):
    def generate_json(prompt, **_):
        calls.append(prompt)
        body = prompt.split("EMAIL:\n", 1)[1]
        return {"jobs": [{"title": t, "company": c, "location": "Bengaluru", "snippet": ""}
                         for t, c in re.findall(r"^(.+)\n(Company\d\d) - ", body, re.M)]}
    return generate_json


@pytest.fixture
def mailbox(monkeypatch):
    db.init()
    with db.connect() as c:
        c.execute("DELETE FROM alert_mail")
    box, calls = [], []
    monkeypatch.setattr("jobpipe.gmail.search", lambda q, max_results: list(box))
    monkeypatch.setattr("jobpipe.gmail.body_text", lambda m: m.text)
    monkeypatch.setattr("jobpipe.gmail.headers",
                        lambda m: {"from": "donotreply@jobalert.indeed.com",
                                   "message-id": m.mid})
    monkeypatch.setattr(ga, "generate_json", fake_model(calls))
    return box, calls


def test_every_posting_of_a_long_email_is_extracted(mailbox):
    box, calls = mailbox
    box.append(Mail("<a@indeed>", indeed_email([f"Cloud Engineer {i}" for i in range(22)])))
    jobs = ga.fetch(log=lambda *_: None)
    assert len(calls) > 1
    assert sorted(j["url"] for j in jobs) == sorted(link_of(i) for i in range(22))


def test_an_email_already_read_costs_no_model_call(mailbox):
    box, calls = mailbox
    box.append(Mail("<b@indeed>", indeed_email(TITLES)))
    assert len(ga.fetch(log=lambda *_: None)) == len(TITLES)
    first = len(calls)
    lines = []
    assert ga.fetch(log=lines.append) == []
    assert len(calls) == first
    assert any("1 already read" in ln for ln in lines), lines


def test_a_failed_parse_is_read_again_next_run(mailbox, monkeypatch):
    box, calls = mailbox
    box.append(Mail("<c@indeed>", indeed_email(TITLES)))

    def broken(*_, **__):
        raise RuntimeError("503")
    monkeypatch.setattr(ga, "generate_json", broken)
    ga.fetch(log=lambda *_: None)
    monkeypatch.setattr(ga, "generate_json", fake_model(calls))
    assert len(ga.fetch(log=lambda *_: None)) == len(TITLES)


def test_mail_without_a_message_id_is_never_skipped(mailbox):
    box, calls = mailbox
    box.append(Mail("", indeed_email(TITLES)))
    ga.fetch(log=lambda *_: None)
    assert len(ga.fetch(log=lambda *_: None)) == len(TITLES)
