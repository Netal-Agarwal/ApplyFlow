"""Phase DA-1: the Data Analyst email (rule set "da") - its template and its own validator.

110-140 words between the greeting and the sign-off: an own-voice observation about the company and why analysis
matters there, the one or two most relevant projects with one concrete figure each, optionally one clause on the
engineering side, availability, one short ask and "My resume is attached." The DA resume PDF goes with every email,
so no resume link appears anywhere. The only facts allowed are profile.yaml `candidate.facts_da`.

Project sentences live in the facts (`projects[].pitches` / `second`), so the code holds nothing personal."""

from __future__ import annotations

import re
import zlib
from dataclasses import replace

from applyflow.drafting import (_CLICKBAIT, _DONE_VERB, _PLACEHOLDER, BUZZWORDS, EXTRA_TECH, SIGN_OFF, Draft, DraftInputs,
                                Facts, Project, _numbers, _role_named, company_about, funding_failures, load_facts,
                                split_body, word_count)
from applyflow.text import contains_phrase

RULES = "da"
MIN_WORDS, MAX_WORDS = 110, 140
RESUME_LINE = "My resume is attached."
NEVER_MENTION = ("VigilMCP",)

# da_fit sector -> the project kinds that suit it, best first (projects[].kind in facts_da).
SECTOR_PROJECTS = {
    "ecommerce": ["commerce", "experiment"], "marketplace": ["commerce", "experiment"],
    "consumer": ["commerce", "experiment"], "logistics": ["commerce"], "travel": ["commerce", "experiment"],
    "healthtech": ["commerce", "experiment"], "fintech": ["experiment", "commerce"],
    "martech": ["experiment", "commerce"], "saas": ["experiment", "commerce"], "edtech": ["experiment", "commerce"],
    "analytics": ["commerce", "experiment"], "market_research": ["experiment", "commerce"],
    "legal_docs": ["documents", "commerce"],
}
DOCUMENT_SECTORS = {"legal_docs"}

EXTRA_BUZZWORDS = ["data-driven", "actionable insights", "actionable", "deep dive", "deep-dive", "storytelling",
                   "insightful", "unlock", "unlocking", "empower", "empowering", "elevate", "harness", "robust",
                   "fast-paced", "dynamic", "innovative", "impactful", "delve", "crucial", "pivotal", "landscape"]
DA_TECH = ["tableau", "looker", "metabase", "bigquery", "redshift", "dbt", "sas", "spss", "google analytics", "mixpanel",
           "amplitude", "qlik", "databricks", "excel", "power bi", "streamlit", "vba", "alteryx"]
_AMERICAN = re.compile(
    r"\b(?:analy[z]\w*|(?:organi|optimi|summari|visuali|recogni|prioriti|personali|utili|speciali|reali|standardi|"
    r"customi|categori|minimi|maximi|monetiz|digiti|democrati|emphasi)z(?:e|es|ed|er|ers|ing|ation|ations)|behaviors?|"
    r"favorites?|colors?|centers?|modeling|modeled|labeled|traveler?s?|fulfill|fulfillment|catalogs?|judgment call)\b", re.I)
_EARLIER = re.compile(
    r"\b(?:my|the|an) (?:earlier|previous|last|first) (?:email|mail|note|message)|\bprevious(?:ly)? (?:wrote|emailed|"
    r"contacted|applied|reached)|\b(?:wrote|emailed|reached out|contacted|applied) (?:to (?:you|your team) )?(?:before|"
    r"earlier|previously|in october|in november|a while (?:ago|back)|last)|\bfollow(?:ing)?[- ]up on my|\bonce again\b|"
    r"\b(?:writing|reaching out|getting in touch|emailing) again\b|\bagain writing\b", re.I)
_ANALYSIS = re.compile(r"\b(?:analys\w*|data|numbers?|metrics?|measur\w*|cohorts?|segment\w*|retention|conversions?|"
                       r"funnels?|patterns?|dashboards?|report\w*|test\w*|track\w*|figures?|trends?|forecast\w*)\b", re.I)
_PIPELINE = re.compile(r"\bpipelines?\b", re.I)
# Numbers that label a figure rather than being one: a time window, a star rating, the number of arms, an interval.
_LABEL_NUMBER = re.compile(r"\bwithin \d+ days\b|\b\d\s*(?:[-–]|to|or)\s*\d[- ]stars?\b|\b\d+-arm\b|"
                           r"\(?\d+% CI[^)]*\)?|\b50/50\b|\bper 1,000\b|\b(?:january|may|mid)[- ]2027\b", re.I)
# The analyses are done, so a draft states what they found: no progress wording anywhere (user, 2026-12-29).
_ONGOING = re.compile(r"\bso far\b|\b(?:currently|right now|at the moment|current project|working on)\b|"
                      r"\bI(?:'m| am) (?:also |now |still )?(?:analysing|checking|studying|testing|looking into|building)\b", re.I)
# ... but the resume dates them to "Present", so never "completed / finished / launched".
_FINISHED = re.compile(r"\b(?:completed|finished|launched|concluded|wrapped up)\b", re.I)
_DONE_DA = re.compile(r"\bI(?:'ve| have)?\s+(?:also\s+|recently\s+|just\s+)?(?:deployed|did|concluded|wrapped up)\b", re.I)
_SENT = re.compile(r"(?<=[.!?])\s+|\n+")

INTROS = ["I'm {first}, a final-year {degree} student at {college}, graduating in {grad} and looking for a data analyst internship.",
          "I'm {first}, a final-year {degree} student at {college}, graduating in {grad}, and I'd like to work as a data analyst.",
          "My name is {first}, and I'm a final-year {degree} student at {college}, graduating in {grad} and looking for analyst work."]
ROLE_INTRO = ("I'm {first}, a final-year {degree} student at {college}, graduating in {grad}, and I'd like to apply for the "
              "{role} role{where}.")
AVAILABILITY = [
    "I'm available for a six-month analyst internship from January 2027 or full-time from mid-2027, and I'm open to "
    "business or product analyst roles too.",
    "I can join for a six-month analyst internship from January 2027, or full-time from mid-2027. Business analyst and "
    "product analyst roles would suit me as well.",
    "I'm free for a six-month analyst internship from January 2027 or a full-time role from mid-2027, including "
    "business analyst and product analyst openings.",
]
AVAILABILITY_SHORT = ("I'm available for a six-month analyst internship from January 2027 or full-time from mid-2027, "
                      "including business or product analyst roles.")
TOOLS = "Most of my work is in SQL, Python, Excel and Power BI."
PIPELINE = "I can also build the pipeline behind a dashboard."
ASKS_TEAM = ["Is {c} taking analyst interns from January?",
             "Would {c} have room for an analyst intern from January?",
             "Is there an analyst opening at {c} I could be considered for?",
             "Could you pass this on to whoever hires analysts at {c}?"]
ASKS_PERSON = ["Would you have ten minutes for a call in the next couple of weeks?",
               "Would {c} have room for an analyst intern from January?",
               "Could I be useful to your team as an analyst intern?",
               "Would you be open to a short call about it?"]
ROLE_ASKS = ["Would you be open to a short call about the role?",
             "Could I be considered for it, or for something close to it?"]


def load_da_facts(profile) -> Facts:
    """`candidate.facts_da` as Facts: the only things a DA draft may say. No resume URL (the PDF is attached)."""
    cand = dict(profile.candidate or {})
    cand["facts"] = cand.get("facts_da") or {}
    cand["resume_url"] = ""
    return load_facts(replace(profile, candidate=cand))


def has_da_facts(profile) -> bool:
    return bool((profile.candidate or {}).get("facts_da"))


def _raw_project(facts: Facts, p: Project) -> dict:
    return next((r for r in facts.raw.get("projects") or [] if r.get("name") == p.name), {})


def project_mark(facts: Facts, p: Project) -> re.Pattern:
    """How a draft names the project: its `mark` regex in the facts ("Olist"), else its full name."""
    mark = _raw_project(facts, p).get("mark")
    return re.compile(mark if mark else re.escape(p.name), re.I)


def choose_da_projects(inputs: DraftInputs, facts: Facts) -> list[Project]:
    kinds = SECTOR_PROJECTS.get(inputs.sector, ["commerce", "experiment"])
    by_kind = {_raw_project(facts, p).get("kind", ""): p for p in facts.projects}
    return [by_kind[k] for k in kinds if k in by_kind]


def _pick(options: list[str], tid: str, salt: str = "") -> str:
    return options[zlib.crc32(f"{salt}{tid}".encode()) % len(options)]


def da_subject(inputs: DraftInputs, facts: Facts) -> str:
    if inputs.kind == "role" and inputs.role_title:
        return f"{inputs.role_title} – {facts.name}, {facts.raw.get('subject_tag') or facts.signature_title}"
    return f"Data analyst internship (Jan 2027) at {inputs.company}"


def compose_da(inputs: DraftInputs, facts: Facts, opening: str, projects: list[str] | None = None,
               pipeline: bool | None = None, min_words: int = MIN_WORDS, max_words: int = MAX_WORDS) -> str:
    """The body around a reviewed company line (`opening`): the parts that must be there, then - while they fit - the
    second project, the tools line and the engineering clause. `projects` overrides the sector's pick by kind."""
    tid, c = inputs.target_id, inputs.company
    who = {"first": facts.first_name, "degree": facts.degree_short, "college": facts.college_short,
           "grad": facts.raw.get("graduation", "")}
    if inputs.kind == "role":
        where = f" {inputs.role_where}" if inputs.role_where else f" at {c}"
        intro = ROLE_INTRO.format(role=inputs.role_title, where=where, **who)
    else:
        intro = _pick(INTROS, tid, "intro").format(**who)
    chosen = choose_da_projects(inputs, facts)
    if projects:
        by_kind = {_raw_project(facts, p).get("kind", ""): p for p in facts.projects}
        chosen = [by_kind[k] for k in projects if k in by_kind]
    lead = _pick(_raw_project(facts, chosen[0]).get("pitches") or [""], tid, "lead") if chosen else ""
    second = _pick(_raw_project(facts, chosen[1]).get("second") or [""], tid, "second") if len(chosen) > 1 else ""
    availability = _pick(AVAILABILITY, tid, "avail")
    asks = ROLE_ASKS if inputs.kind == "role" else ASKS_TEAM if inputs.shared_inbox else ASKS_PERSON
    ask = _pick(asks, tid, "ask").format(c=c)
    required = [intro, opening, lead, availability, ask, RESUME_LINE]
    if sum(word_count(s) for s in required) > max_words:          # a long finding: the shorter availability line
        availability = required[3] = AVAILABILITY_SHORT
    extras = [("second", second), ("tools", TOOLS)]
    if pipeline is not False:
        extras.insert(0 if pipeline else 2, ("pipeline", PIPELINE))
    used: dict[str, str] = {}
    total = sum(word_count(s) for s in required)
    for name, text in extras:
        if text and total + word_count(text) <= max_words:
            used[name] = text
            total += word_count(text)
    middle = " ".join(x for x in (lead, used.get("second", ""), used.get("tools", ""), used.get("pipeline", "")) if x)
    paras = [f"{intro} {opening}", middle, availability, f"{ask} {RESUME_LINE}"]
    return "\n".join([inputs.greeting, "", "\n\n".join(p for p in paras if p), "", SIGN_OFF, *facts.signature(False)])


def template_opening(inputs: DraftInputs) -> str:
    about = company_about(inputs)
    said = f" ({about})" if about and not _AMERICAN.search(about) else ""
    return (f"{inputs.company}{said} makes decisions that depend on knowing which customers stay and why, and that is "
            f"the kind of question I like answering with data.")


def da_template(inputs: DraftInputs, facts: Facts, terms: list[str] | None = None) -> Draft:
    body = compose_da(inputs, facts, template_opening(inputs))
    subject = da_subject(inputs, facts)
    projects = choose_da_projects(inputs, facts)
    d = Draft(target_id=inputs.target_id, subject=subject, body=body, resume_action="attach",
              resume_reason="DA track: the DA resume PDF goes with every email",
              project=" + ".join(p.name for p in projects), project_reason=f"sector: {inputs.sector or 'not known'}")
    d.template_failures = validate_da(subject, body, inputs, facts, terms or [])
    return d


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------

def _figures(text: str) -> list[str]:
    return re.findall(r"\d[\d,]*(?:\.\d+)?", _LABEL_NUMBER.sub(" ", text))


def _project_failures(message: str, inputs: DraftInputs, facts: Facts, others: list[str]) -> list[str]:
    out = []
    sentences = [s for s in _SENT.split(message) if s.strip()]
    named = []
    marks = {p.name: project_mark(facts, p).search(message) for p in facts.projects}
    lead = min((n for n, m in marks.items() if m), key=lambda n: marks[n].start(), default="")
    for p in facts.projects:
        mark = project_mark(facts, p)
        mine = [s for s in sentences if mark.search(s)]
        if not mine:
            continue
        named.append(p)
        raw = _raw_project(facts, p)
        text = " ".join(mine)
        n, most = len(_figures(text)), int(raw.get("figures") or 1)
        if not 1 <= n <= most:
            out.append(f"{p.name}: {n} figures in its sentence (needs {'exactly one concrete number' if most == 1 else f'1 to {most}'})")
        if p.name == lead:                        # the lead project must give its whole result
            out += [f"{p.name}: the result must say {what}" for what, rx in (raw.get("must_say") or {}).items()
                    if not re.search(rx, message, re.I)]
        out += [f"{p.name}: '{m.group(0)}' - {why}" for rx, why in (raw.get("never_alone") or {}).items()
                for m in [re.search(rx, message)] if m and not re.search(r"did(?: not|n't) hold", message, re.I)]
        if raw.get("public_data") and not re.search(r"\bpublic\b", text, re.I):
            out.append(f"{p.name}: say the data is public (it isn't work done for the company behind the data)")
        if raw.get("kind") == "documents" and inputs.sector not in DOCUMENT_SECTORS:
            out.append(f"{p.name} is only for legal, document or NLP companies (sector: {inputs.sector or 'unknown'})")
        finished = _FINISHED.search(text)
        done = _DONE_VERB.search(text) or _DONE_DA.search(text)
        if finished:
            out.append(f"'{finished.group(0)}': don't call {p.name} completed / finished / launched; state what it found")
        elif p.ongoing and not raw.get("findings") and done:
            out.append(f"'{done.group(0)} ...': {p.name} is ongoing (its dates end in 'Present'); don't write it as done")
    if not 1 <= len(named) <= 2:
        out.append(f"names {len(named)} projects from the DA facts (needs one or two)")
    for word in list(NEVER_MENTION) + others:
        if contains_phrase(message, word):
            out.append(f"mentions '{word}', which isn't part of the DA track")
    return out


def _copied(message: str, inputs: DraftInputs, n: int = 8) -> str:
    """A run of n words lifted from the company's own text ('' if none): the observation must be in my own words."""
    def words(t: str) -> list[str]:
        return re.findall(r"[a-z0-9]+", t.lower())
    own = [words(t) for t in (inputs.one_liner, inputs.meta_description, inputs.homepage_snippet)]
    grams = {tuple(w[i:i + n]) for w in own for i in range(len(w) - n + 1)}
    mine = words(message)
    return next((" ".join(mine[i:i + n]) for i in range(len(mine) - n + 1) if tuple(mine[i:i + n]) in grams), "")


def validate_da(subject: str, body: str, inputs: DraftInputs, facts: Facts, terms: list[str] | None = None,
                other_projects: list[str] | None = None, min_words: int = MIN_WORDS,
                max_words: int = MAX_WORDS) -> list[str]:
    """Every reason a DA draft can't be used; [] when it passes. `other_projects`: SDE-track project names."""
    out: list[str] = []
    subject = (subject or "").strip()
    expected = da_subject(inputs, facts)
    if subject != expected:
        out.append(f"subject must be '{expected}'")
    if _CLICKBAIT.search(subject):
        out.append("subject looks like clickbait")
    for label, text in (("subject", subject), ("body", body)):
        m = _PLACEHOLDER.search(text)
        if m:
            out.append(f"leftover placeholder or bracket in the {label}: '{m.group(0)}'")
    greeting, message, signature, signoff = split_body(body)
    if greeting != inputs.greeting:
        out.append(f"greeting is '{greeting}', expected '{inputs.greeting}'")
    if not signoff:
        out.append(f"no sign-off line (e.g. '{SIGN_OFF}') before the signature")
    if signature != facts.signature(False):
        out.append("signature missing or changed (no resume link: the PDF is attached)")
    if re.search(r"drive\.google|resume:\s*http", body, re.I):
        out.append("has a resume link: the DA resume is attached, never linked")
    n = word_count(message)
    if not min_words <= n <= max_words:
        out.append(f"{n} words between greeting and sign-off (must be {min_words}-{max_words})")
    if RESUME_LINE not in message:
        out.append(f"must say '{RESUME_LINE}'")

    opening = message.split("\n\n")[0]
    marks = [project_mark(facts, p) for p in facts.projects]
    about = [s for s in _SENT.split(message) if s.strip() and not any(m.search(s) for m in marks)]
    if not contains_phrase(opening, inputs.company) and inputs.company.lower() not in opening.lower():
        out.append(f"the opening has no observation naming {inputs.company}")
    elif not any(_ANALYSIS.search(s) for s in _SENT.split(opening)[1:]):
        out.append("the opening doesn't say why analysis matters at this company")
    grad = facts.raw.get("graduation", "")
    if grad and f"graduating in {grad}" not in opening:
        out.append(f"the opening line must say 'graduating in {grad}'")
    progress = _ONGOING.search(message)
    if progress:
        out.append(f"progress wording ('{progress.group(0)}'): state the finding in the past tense")
    copied = _copied(message, inputs)
    if copied:
        out.append(f"copies the company's own wording ('{copied}'): write the observation in your own words")

    out += _project_failures(f"{subject}\n{message}", inputs, facts, other_projects or [])
    if len(_PIPELINE.findall(" ".join(about))) > 1:
        out.append("the engineering line is one clause, once")
    low = message.lower()
    if not ("six-month" in low and "january 2027" in low and "mid-2027" in low):
        out.append("availability must give a six-month internship from January 2027 and full-time from mid-2027")
    if not ("business" in low and re.search(r"\bproduct analyst\b", low)):
        out.append("availability must say business / product analyst roles are welcome too")
    if message.count("?") != 1:
        out.append(f"one short ask: exactly one question (found {message.count('?')})")
    if inputs.kind == "role" and not _role_named(inputs.role_title, message):
        out.append(f"doesn't name the role ('{inputs.role_title}')")
    earlier = _EARLIER.search(message)
    if earlier:
        out.append(f"refers to an earlier email ('{earlier.group(0)}'): a DA email is always a first contact")
    # The company's own name, role title and site wording may use American spelling; my sentences may not.
    mine = message.replace(inputs.company, " ").replace(inputs.role_title or "\0", " ")
    american = _AMERICAN.search(mine)
    if american:
        out.append(f"American spelling: '{american.group(0)}' (Indian / British spelling)")
    for word in BUZZWORDS + EXTRA_BUZZWORDS:
        if contains_phrase(mine, word):
            out.append(f"buzzword or filler: '{word}'")
    out += funding_failures(f"{subject}\n{message}", inputs)

    # Facts: every number and named tool comes from facts_da; the company's own only in a sentence about it.
    fact_text, source = facts.text(), inputs.source_text()
    known, theirs = _numbers(fact_text), _numbers(source)
    for s in _SENT.split(message):
        for number in sorted(_numbers(s) - known):
            if number not in theirs or any(m.search(s) for m in marks):
                out.append(f"number '{number}' isn't in facts_da or the company's text")
    vocabulary = sorted(set(terms or []) | set(EXTRA_TECH) | set(DA_TECH))
    for term in vocabulary:
        if term in {"api", "apis", "go", "cloud", "backend", "algorithms"} or not contains_phrase(message, term) \
                or contains_phrase(fact_text, term):
            continue
        uses = [s for s in about if contains_phrase(s, term)]
        if not uses or not contains_phrase(source, term) or not all(
                re.search(r"\byour?s?\b", s, re.I) or inputs.company.lower() in s.lower() for s in uses):
            out.append(f"mentions '{term}', which isn't in facts_da")
    return out
