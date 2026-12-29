"""Phase 2a: find the best person to email about hiring at each target company.

Targets are companies with a tier A/B opening (never recruiting marketplaces) plus
India-located startups whose board we can't read ("general outreach"). For each one we
look, in order of trust, and stop early once a good contact for the right role turns up:

  1. emails the posting (or HN post) publishes for applicants      -> verified
  2. the company's own site: homepage + a few likely pages         -> verified (personal email)
                                                                      fallback (careers@, jobs@, ...)
  3. the company's YC page (founder names and titles), robots permitting
  4. its GitHub organisation, if the site links one: public members whose
     public email is on the company domain                          -> verified
  5. an email pattern confirmed by a published address (first.last, flast, ...)
     applied to a named founder / CTO / EM                          -> strong;
     with no confirmed pattern, first@domain for them               -> guessed

Phase 2f: a guess for a named founder / CTO / engineering lead carries `evidence` when the person's page is
cited, the domain has MX records and a published personal address on the domain has the same format
(`evidence_for_guess`; the guess moves to the alternate in that format). A company over 300 people
(apply-only) is searched only for a hiring inbox on its own careers / jobs / contact pages (`large_inbox_search`).

Mail servers are never probed. Nothing here sends anything; Phase 2b drafts, a human
approves. The homepage text read along the way is kept (company_context) for personalization.
"""

from __future__ import annotations

import html as htmllib
import json
import re
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote, urljoin, urlparse

from applyflow.config import Profile
from applyflow.detect import normalize_website
from applyflow.discovery import board_identity, name_key, same_site, site_domain
from applyflow.http import FetchError
from applyflow.models import Job
from applyflow.scoring import APPLY_ONLY_HINT, MARKETPLACE_HINT, hint_for_size
from applyflow.text import extract_emails, html_to_text, page_summary

Log = Callable[[str], None]

# Deliverability first: an address someone published beats one we generated (Phase 2a.1).
CONFIDENCE = ["verified", "strong", "published_inbox", "guessed", "fallback"]
SOURCE_ORDER = ["manual", "posting", "website", "github", "yc", "pattern"]

# How well each kind of contact fits who we're told to look for (0 = best).
ROLE_FIT = {
    "founder or CTO": {"posting": 0, "cto": 0, "founder": 0, "eng_lead": 1, "recruiting": 2,
                       "hiring_inbox": 3, "other": 4, "general_inbox": 5},
    "engineering manager or tech lead": {"posting": 0, "eng_lead": 0, "cto": 0, "founder": 1, "recruiting": 2,
                                         "hiring_inbox": 3, "other": 4, "general_inbox": 5},
    "recruiter or engineering manager": {"posting": 0, "recruiting": 0, "eng_lead": 1, "cto": 2, "founder": 2,
                                         "hiring_inbox": 3, "other": 4, "general_inbox": 5},
}
ROLE_FIT["the email in the post"] = ROLE_FIT["founder or CTO"]
GUESSABLE_GROUPS = {"founder", "cto", "eng_lead"}           # people we generate first@domain for
MOCKUP_ADDRESSES = 4          # 2e: this many unnamed personal addresses on one page = sample data / a directory


# ---------------------------------------------------------------------------
# Data
# ---------------------------------------------------------------------------

@dataclass
class Contact:
    name: str
    role: str                 # title as published, or what the address is ("careers inbox")
    email: str
    confidence: str           # verified | strong | published_inbox | guessed | fallback
    source: str               # manual | posting | website | yc | github | pattern
    source_url: str
    group: str = "other"      # posting | founder | cto | eng_lead | recruiting | hiring_inbox | general_inbox | other
    fit: int = 9
    note: str = ""
    inbox_rank: int = 0       # among inboxes: founders@/careers@ 0, hello@/team@/hi@ 1, contact@/info@ 2
    alternates: list[str] = field(default_factory=list)   # for guesses: what to try if the first bounces
    mx: str = ""              # ok | unchecked ('' when no MX check ran)
    proof: str = ""           # where a published address was seen: company site | posting | manual | github profile
    evidence: dict = field(default_factory=dict)          # 2f: why a guess is sendable (evidence_for_guess)

    def label(self) -> str:
        who = f"{self.name} ({self.role})" if self.name else self.role
        return f"{who} <{self.email}> [{self.confidence}, {self.source}]"


@dataclass
class Person:
    """A named person at the company, found without an email address."""
    name: str
    role: str
    source: str
    source_url: str

    @property
    def group(self) -> str:
        return role_group(self.role)


@dataclass
class Target:
    key: str                  # discovered company key ("yc:slug") or "co:<name>"
    company: str
    kind: str                 # role | general_outreach | manual (add-target)
    hint: str                 # who to look for (scoring.contact_hint)
    website: str = ""
    domain: str = ""
    domain_source: str = ""
    team_size: int | None = None
    roles: list[str] = field(default_factory=list)      # "Title (score)" for role targets
    best_score: int | None = None
    jobs: list[Job] = field(default_factory=list)
    yc_slug: str = ""
    board_size: int | None = None
    people: list[Person] = field(default_factory=list)    # named by hand (add-target --name)

    @property
    def small(self) -> bool:
        """<=50 people (or unknown size with a small board): generic inboxes reach the founders."""
        return self.hint in ("founder or CTO",)

    @property
    def apply_only(self) -> bool:
        return self.hint == APPLY_ONLY_HINT


@dataclass
class ContactResult:
    target: Target
    status: str                                         # found | none | no_domain | apply_only
    contacts: list[Contact] = field(default_factory=list)      # top 3, primary first
    considered: list[Contact] = field(default_factory=list)    # every candidate, ranked
    excluded: list[tuple[str, str]] = field(default_factory=list)   # (email, why)
    people: list[Person] = field(default_factory=list)
    reasons: list[str] = field(default_factory=list)          # what each source found
    why_primary: str = ""
    context: dict[str, str] = field(default_factory=dict)     # homepage title / description / snippet
    careers_page: str = ""                                    # a careers / jobs page on the site (2c)


# ---------------------------------------------------------------------------
# Roles and addresses
# ---------------------------------------------------------------------------

def role_group(title: str) -> str:
    t = title.lower()
    if re.search(r"\bcto\b|chief tech", t):
        return "cto"
    if re.search(r"head of (engineering|technology|tech)|vp,? (of )?engineering|vice president,? (of )?engineering|"
                 r"director of engineering|engineering (manager|lead)|tech(nical)? lead", t):
        return "eng_lead"
    if re.search(r"founder|\bceo\b|chief executive", t):
        return "founder"
    if re.search(r"recruit|talent|\bhr\b|human resources|people (ops|operations|partner)|head of people", t):
        return "recruiting"
    return "other"


HIRING_INBOXES = {"careers", "career", "jobs", "job", "hiring", "hr", "talent", "recruiting", "recruitment",
                  "recruit", "join", "joinus", "work", "workwithus",
                  # 2f
                  "recruiter", "recruiters", "campus", "freshers", "fresher", "people", "talentacquisition"}
# 2f: a hiring inbox with a region / team suffix: hrindia@, careers.in@, talent-team@ -> its root.
_HIRING_SUFFIXED = re.compile(r"(careers?|jobs?|hr|talent|recruit(?:ment|ing|ers?)?|hiring|campus|freshers?|people)"
                              r"[._-]?(?:india|in|team|global|desk)")
FOUNDER_INBOXES = {"founders", "founder"}
# Generic inboxes that usually reach the founders at a small startup, best first.
FOUNDER_REACHING = {"hello": 1, "team": 1, "hi": 1, "contact": 2, "info": 2}
GENERAL_INBOXES = {"admin", "office", "mail", "enquiries", "enquiry", "inquiries", "connect"}
SKIP_LOCALS = {"noreply", "no-reply", "donotreply", "privacy", "security", "abuse", "legal", "billing", "sales",
               "press", "media", "pr", "support", "help", "helpdesk", "dpo", "gdpr", "accessibility", "compliance",
               "investors", "investor", "ir", "partners", "partnerships", "marketing", "feedback", "grievance",
               "grievances", "nodal", "cs", "customercare", "care", "service", "orders", "accounts", "finance",
               "webmaster", "postmaster", "notifications", "bounce", "example", "name", "email", "you", "user",
               # tool and system addresses
               "jira", "confluence", "git", "github", "gitlab", "slack", "alerts", "alert", "status", "ci",
               "devops", "system", "daemon", "mailer", "unsubscribe", "newsletter", "bug", "bugs"}

# Tool / service words that rule an address out wherever they appear in it.
_SKIP_ANYWHERE = ("support", "noreply", "no-reply", "donotreply", "billing", "privacy", "security", "helpdesk",
                  "abuse", "unsubscribe", "customercare", "grievance", "reportbug", "bugreport")


def classify_address(email: str, small: bool = True) -> tuple[str, str, str, int] | None:
    """(group, role description, confidence, inbox rank) for a published address, or None to ignore it.

    At a small company (<=50 people) founders@ / hiring inboxes and hello@ / team@ / hi@ /
    contact@ / info@ reach a founder, so they're `published_inbox`; at bigger ones they're
    only a `fallback`.
    """
    local = email.split("@", 1)[0].lower()
    base = _local_base(email)                # "join-us@", "work_with_us@", "hrindia@" (2f)
    if base in SKIP_LOCALS or any(part in SKIP_LOCALS for part in re.split(r"[._+-]", base)) \
            or any(word in base for word in _SKIP_ANYWHERE):      # "loansupport@", "customercare@"
        return None                       # also "help-events@", "support.team@"
    inbox = "published_inbox" if small else "fallback"
    if base in FOUNDER_INBOXES:
        return "founder", "founders' inbox", inbox, 0
    if base in HIRING_INBOXES:
        return "hiring_inbox", f"{local}@ inbox", inbox, 0
    if base in FOUNDER_REACHING:
        return "general_inbox", f"{local}@ inbox", inbox, FOUNDER_REACHING[base]
    if base in GENERAL_INBOXES:
        return "general_inbox", f"{local}@ inbox", "fallback", 3
    return "other", "", "verified", 0


def _local_base(email: str) -> str:
    base = re.sub(r"[._-]?\d+$", "", email.split("@", 1)[0].lower())
    squashed = re.sub(r"[._-]", "", base)
    if squashed in FOUNDER_INBOXES | HIRING_INBOXES:
        return squashed
    m = _HIRING_SUFFIXED.fullmatch(base)
    return m.group(1) if m else base


# A function, not a person: "customer-success@", "partner.institute@", "sales.team@" (2e).
ROLE_LOCAL = re.compile(r"(?:^|[._-])(?:customer|customers|success|partner|partners|institute|sales|support|admin|ops|"
                        r"operations|marketing|accounts?|enquir(?:y|ies)|business|bd|media|press|events?|"
                        r"service|services|office|desk|community|legal|legalnotices|news|newsroom|social|"
                        r"information|reachus|contactus)(?:$|[._-])", re.I)


def shared_inbox(email: str) -> bool:
    """founders@ / careers@ / hello@ / info@ ...: an inbox several people read, not one person's address."""
    base = _local_base(email)
    return base in FOUNDER_INBOXES | HIRING_INBOXES | set(FOUNDER_REACHING) | GENERAL_INBOXES


ROUTABLE_INBOXES = {"hello", "hi", "team", "info", "contact"}     # general inboxes: the subject must say "application"


def routable_inbox(email: str) -> bool:
    return _local_base(email) in ROUTABLE_INBOXES


def inbox_preference(email: str) -> int:
    """Among published inboxes: founders@ / careers@ / talent@ / hr@ / jobs@ 0, hello@ / hi@ / team@ 1,
    info@ / contact@ 2; anything else (a person's address, other inboxes) 3."""
    base = _local_base(email)
    if base in FOUNDER_INBOXES | HIRING_INBOXES:
        return 0
    if base in FOUNDER_REACHING:
        return FOUNDER_REACHING[base]
    return 3


# ---------------------------------------------------------------------------
# Names and email patterns
# ---------------------------------------------------------------------------

def name_parts(name: str) -> tuple[str, str]:
    """('priya', 'sharma') for 'Dr. Priya K. Sharma', ('j', 'richards') for 'J Richards'; last '' for one name."""
    words = [w for w in re.findall(r"[a-z]+", name.lower()) if w not in {"dr", "mr", "ms", "mrs", "prof"}]
    if not words:
        return "", ""
    middle_initials = [w for w in words[1:-1] if len(w) == 1]
    words = [w for w in words if w not in middle_initials]
    return words[0], (words[-1] if len(words) > 1 else "")


# Words that can make up a job title; anything else capitalised in a "title" is usually
# another organisation ("Co-founder & Tech Lead, Good Tape", "Founder - Heroku"): a
# testimonial, investor or advisor, not someone at this company.
_TITLE_VOCAB = {
    "co", "founder", "cofounder", "founders", "ceo", "cto", "coo", "cfo", "cpo", "chief", "executive", "technology",
    "technical", "operating", "product", "officer", "head", "of", "engineering", "tech", "lead", "leader", "vp",
    "vice", "president", "director", "senior", "sr", "principal", "manager", "engineer", "recruiter", "talent",
    "acquisition", "partner", "hr", "human", "resources", "people", "operations", "ops", "and", "the", "business",
    "general", "managing", "board", "member", "chairman", "chairperson", "md", "x", "s",
}


def title_names_other_org(title: str, company: str) -> bool:
    own = set(re.findall(r"[a-z0-9]+", company.lower()))
    for word in re.findall(r"[A-Za-z][A-Za-z0-9]*", title):
        w = word.lower()
        if word[0].isupper() and w not in _TITLE_VOCAB and w not in own:
            return True
    return False


_FULL_NAME = re.compile(r"(?=\b([A-Z][a-z]{1,20})\s+([A-Z][a-z]{1,25})\b)")     # overlapping pairs


def name_from_handle(handle: str, local: str) -> str:
    """'panchamkhaitan' + 'pkhaitan' -> 'Pancham'; 'priyasharma' + 'priya' -> 'Priya'; '' when not unambiguous."""
    h, loc = re.sub(r"[^a-z]", "", (handle or "").lower()), re.sub(r"[^a-z]", "", (local or "").lower())
    if len(h) < 4 or len(loc) < 3 or h == loc:
        return ""
    if len(loc) >= 4 and h[0] == loc[0] and h.endswith(loc[1:]) and len(h) - len(loc) + 1 >= 3:
        return h[: len(h) - len(loc) + 1].capitalize()           # flast: first = the handle minus the surname
    if h.startswith(loc) and len(h) - len(loc) >= 3:
        return loc.capitalize()                                   # first@: the handle is first + surname
    return ""


def name_from_local(email: str) -> str:
    """'gaurav.gautam@' -> 'Gaurav': a first.last address names its owner. '' for anything else."""
    m = re.fullmatch(r"([a-z]{3,})[._]([a-z]{2,})", email.split("@", 1)[0].lower())
    if not m or shared_inbox(email) or any(w in _NAME_STOP or w in SKIP_LOCALS or w in HIRING_INBOXES
                                           or w in FOUNDER_REACHING for w in m.groups()):
        return ""
    return m.group(1).capitalize()


def name_for_address(email: str, texts: list[str], handles: list[str] = ()) -> str:
    """The first name behind a personal address, only when it's unambiguous: a full name in the post or
    page whose pattern gives this address (first.last, flast, first ...), else a poster handle that
    splits cleanly around it. '' when it can't be determined confidently."""
    if shared_inbox(email):
        return ""
    local = email.split("@", 1)[0].lower()
    firsts = set()
    for text in texts:
        for first, last in _FULL_NAME.findall(text or ""):
            if first.lower() in _NAME_STOP or last.lower() in _NAME_STOP:
                continue
            if pattern_of(local, f"{first} {last}"):
                firsts.add(first)
    if len(firsts) == 1:
        return firsts.pop()
    if firsts:
        return ""
    found = {n for n in (name_from_handle(h, local) for h in handles) if n}
    return found.pop() if len(found) == 1 else ""


PATTERNS = ["first.last", "firstlast", "first_last", "flast", "f.last", "first"]   # specific before generic


def apply_pattern(pattern: str, first: str, last: str) -> str:
    if not first or (pattern != "first" and not last):
        return ""
    return {"first": first, "first.last": f"{first}.{last}", "firstlast": f"{first}{last}",
            "first_last": f"{first}_{last}", "flast": f"{first[0]}{last}", "f.last": f"{first[0]}.{last}"}[pattern]


def pattern_of(local: str, name: str) -> str:
    first, last = name_parts(name)
    for pattern in PATTERNS:
        if apply_pattern(pattern, first, last) == local.lower():
            return pattern
    return ""


_TITLE_RE = re.compile(
    r"\b(co-?founder|founder|ceo|cto|chief (?:executive|technology|technical|operating|product) officer|"
    r"head of (?:engineering|technology|tech|talent|people|hr|data|analytics|business intelligence|insights)|"
    r"chief (?:data|analytics|people|human resources) officer|(?:data|analytics|hr) (?:head|director)|"
    r"director of (?:data|analytics)|(?:analytics|business intelligence|insights) (?:manager|lead)|vp,? (?:of )?engineering|"
    r"vice president,? (?:of )?engineering|director of engineering|engineering manager|engineering lead|"
    r"tech(?:nical)? lead|recruiter|talent (?:acquisition|partner|lead)|hr (?:manager|lead|executive|business partner)|"
    r"human resources|people (?:operations|partner))\b", re.I)
_TOKEN = r"[A-Z][a-z]+(?:['-][A-Z]?[a-z]+)?"
_NAME = rf"{_TOKEN}(?: {_TOKEN}){{1,3}}"
_NAME_LINE = re.compile(rf"^(?:Dr\.? )?({_NAME})$")
_NAME_THEN_TITLE = re.compile(rf"^(?:Dr\.? )?({_NAME})\s*(?:,|\||-|–|—|\(|:)\s*(.{{2,70}}?)\)?$")
_NAME_STOP = {
    "our", "team", "the", "meet", "contact", "join", "about", "careers", "engineering", "head", "chief", "founder",
    "founders", "co", "we", "us", "read", "more", "view", "learn", "get", "in", "touch", "home", "company", "people",
    "leadership", "board", "advisors", "investors", "backed", "by", "and", "of", "for", "with", "at", "linkedin",
    "twitter", "email", "privacy", "policy", "terms", "all", "rights", "reserved", "product", "platform", "blog",
    "news", "jobs", "open", "roles", "apply", "now", "sign", "log", "book", "demo", "request", "pricing",
    "customers", "solutions", "resources", "technology", "officer", "executive", "manager", "lead", "director",
    "president", "vice", "talent", "recruiter", "operations", "human", "story", "mission", "vision", "values",
    "office", "offices", "india", "bangalore", "bengaluru", "hyderabad", "delhi", "mumbai", "pune", "san",
    "francisco", "new", "york", "ai", "inc", "labs", "private", "limited", "careers", "culture", "life",
    # job words: "Robotics Engineer" is a title, not a person
    "engineer", "engineers", "developer", "designer", "scientist", "analyst", "robotics", "software", "data",
    "intern", "associate", "specialist", "consultant", "marketing", "sales", "design", "research", "growth",
    "acquisition", "partner", "senior", "junior", "staff", "principal", "backend", "frontend", "full", "stack",
    "guide", "survival", "letter", "note", "message", "podcast", "webinar", "event", "events",
    # 2g: section headings ("Customer Testimonials" on synoverge.com was taken for a CEO)
    "customer", "testimonial", "testimonials", "client", "clients", "reviews", "review", "stories", "success",
    "case", "studies", "partners", "awards", "certifications",
}


def _is_name(text: str) -> bool:
    return all(w.lower() not in _NAME_STOP for w in text.split())


def _name_line(line: str) -> str:
    """The person's name if the whole line is one ('Priya Sharma'), else ''."""
    m = _NAME_LINE.match(line)
    return m.group(1) if m and _is_name(m.group(1)) and not _TITLE_RE.search(line) else ""


_POSSESSIVE_TITLE = re.compile(r"\b(?:co-?founder|founder|ceo|cto)['’]s\b", re.I)   # "Founder's story"


def _title_line(line: str) -> bool:
    """A short line that is only a title ('Co-founder & CEO'), not 'Name, Title'."""
    return len(line) <= 70 and bool(_TITLE_RE.search(line)) and not _name_line(line) \
        and not _NAME_THEN_TITLE.match(line) and not _POSSESSIVE_TITLE.search(line)


def people_in_text(text: str, url: str, source: str = "website") -> list[Person]:
    """Named people with a hiring-relevant title: 'Priya Sharma, CTO', or a name line next to a title line."""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    found: dict[str, Person] = {}

    def add(name: str, title: str) -> None:
        if _is_name(name) and name not in found:
            found[name] = Person(name=name, role=" ".join(title.split()), source=source, source_url=url)

    for i, line in enumerate(lines):
        m = _NAME_THEN_TITLE.match(line)
        if m and _TITLE_RE.search(m.group(2)) and _is_name(m.group(1))                 and not _POSSESSIVE_TITLE.search(m.group(2)):
            add(m.group(1), m.group(2))
            continue
        name = _name_line(line)
        if not name:
            continue
        # Card layouts put the title under the name; some put it above - but only take the
        # line above when it isn't the title of the card before (a name right above it).
        if i + 1 < len(lines) and _title_line(lines[i + 1]):
            add(name, lines[i + 1])
        elif i >= 1 and _title_line(lines[i - 1]) and not (i >= 2 and _name_line(lines[i - 2])):
            add(name, lines[i - 1])
    return list(found.values())


# ---------------------------------------------------------------------------
# Do-not-contact list
# ---------------------------------------------------------------------------

@dataclass
class DoNotContact:
    emails: set[str] = field(default_factory=set)
    domains: set[str] = field(default_factory=set)

    @classmethod
    def load(cls, path: Path) -> "DoNotContact":
        dnc = cls()
        if not path.exists():
            return dnc
        for raw in path.read_text(encoding="utf-8").splitlines():
            entry = raw.split("#", 1)[0].strip().lower()
            if entry.startswith("@") and len(entry) > 1:
                dnc.domains.add(entry[1:])
            elif "@" in entry:
                dnc.emails.add(entry)
        return dnc

    def blocks(self, email: str) -> str:
        """The list entry that blocks this address, or ''."""
        email = email.lower()
        if email in self.emails:
            return email
        domain = email.rsplit("@", 1)[-1]
        for d in self.domains:
            if domain == d or domain.endswith("." + d):
                return f"@{d}"
        return ""


# ---------------------------------------------------------------------------
# GitHub (public REST API, unauthenticated: 60 requests/hour per IP)
# ---------------------------------------------------------------------------

GITHUB_API = "https://api.github.com"
GITHUB_HEADERS = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
_GITHUB_ORG = re.compile(r"""href=["']https?://(?:www\.)?github\.com/([A-Za-z0-9][A-Za-z0-9-]{0,38})/?["'#?]""", re.I)
_GITHUB_RESERVED = {"features", "about", "pricing", "login", "join", "sponsors", "topics", "orgs", "enterprise",
                    "marketplace", "explore", "site", "security", "apps", "settings", "contact", "team", "home"}


class GitHubLimit(Exception):
    pass


def _header(headers: Any, name: str) -> str:
    if not headers:
        return ""
    for k, v in dict(headers).items():
        if k.lower() == name:
            return str(v)
    return ""


@dataclass
class GitHubBudget:
    """Tracks GitHub's rate limit across a run; once it's exhausted, GitHub is skipped until the reset."""
    clock: Callable[[], float] = time.time
    calls: int = 0
    remaining: int | None = None
    reset_at: float | None = None
    exhausted: bool = False

    def get(self, client, path: str, params: dict | None = None) -> Any:
        if self.exhausted and (self.reset_at is None or self.clock() < self.reset_at):
            raise GitHubLimit(self.status())
        self.exhausted = False
        self.calls += 1
        try:
            data, headers = client.get_api(f"{GITHUB_API}{path}", params, GITHUB_HEADERS)
        except FetchError as exc:
            self._update(exc.headers)
            if exc.status == 429 or (exc.status == 403 and self.remaining == 0):
                self.exhausted = True
                raise GitHubLimit(self.status()) from exc
            if exc.status == 404:
                return None
            raise
        self._update(headers)
        if self.remaining == 0:
            self.exhausted = True
        return data

    def _update(self, headers: Any) -> None:
        remaining, reset = _header(headers, "x-ratelimit-remaining"), _header(headers, "x-ratelimit-reset")
        if remaining.isdigit():
            self.remaining = int(remaining)
        if reset.isdigit():
            self.reset_at = float(reset)

    def status(self) -> str:
        if self.exhausted:
            when = time.strftime("%H:%M", time.localtime(self.reset_at)) if self.reset_at else "later"
            return f"GitHub rate limit exhausted after {self.calls} call(s); resets at {when}"
        left = "?" if self.remaining is None else self.remaining
        return f"GitHub: {self.calls} call(s) made, {left} left this hour"


# ---------------------------------------------------------------------------
# Sources
# ---------------------------------------------------------------------------

_LIKELY_PAGE = re.compile(r"about|team|people|leadership|founders?|contact|careers?|jobs|company|who-we-are|"
                          r"our-story", re.I)
_HREF = re.compile(r"""href\s*=\s*["']([^"'#]+)["']""", re.I)
_MAILTO = re.compile(r"""href\s*=\s*["']mailto:([^"'?]+)""", re.I)
CONVENTIONAL_PATHS = ["/about", "/team", "/contact", "/careers", "/company"]
# 2e deeper search: more pages where founders, hiring inboxes and team members are named.
DEEP_PATHS = ["/team", "/about", "/about-us", "/careers", "/jobs", "/join", "/join-us", "/contact", "/contact-us",
              "/company", "/privacy", "/privacy-policy", "/terms"]
_DEEP_PAGE = re.compile(r"about|team|people|leadership|founders?|contact|careers?|jobs|join|company|who-we-are|"
                        r"our-story|privacy|terms|legal|imprint", re.I)
_FOOTER = re.compile(r"<footer\b.*?</footer\s*>", re.I | re.S)


def deep_pages(html: str, root: str, limit: int) -> list[str]:
    """2e: same-site links that may name people or inboxes - the usual about / team / careers pages, the
    footer's links (privacy, terms, contact) - then the DEEP_PATHS the site didn't link."""
    host = urlparse(root).netloc.lower().removeprefix("www.")
    footer = " ".join(_FOOTER.findall(html))
    pages: list[str] = []
    for source, must_match in ((html, True), (footer, False)):
        for href in _HREF.findall(source):
            url = urljoin(root + "/", href.strip()).split("?")[0].rstrip("/")
            parts = urlparse(url)
            h = parts.netloc.lower().removeprefix("www.")
            if parts.scheme not in ("http", "https") or not (h == host or h.endswith("." + host)) or url == root:
                continue
            if (must_match and not _DEEP_PAGE.search(parts.path)) or parts.path.count("/") > 2 \
                    or re.search(r"\.(?:pdf|png|jpe?g|svg|zip)$|/blog/|/posts?/", parts.path, re.I):
                continue
            if url not in pages:
                pages.append(url)
    for path in DEEP_PATHS:
        if root + path not in pages:
            pages.append(root + path)
    return pages[:limit]


# 2h wide search: up to WIDE_PAGES of the company's own pages, found through its sitemap(s) and links - the deep
# pages first, then team / about, careers detail pages, press / news / events, the blog index and recent posts,
# and up to WIDE_PDFS linked PDFs.
WIDE_PAGES = 25
WIDE_PDFS = 2
_WIDE_KINDS = (("people", re.compile(r"team|leadership|founders?|about|people|who-we-are|our-story|management|"
                                     r"contact", re.I), 6),
               ("careers", re.compile(r"careers?|jobs?|join|hiring|openings?|positions?|vacanc|internship", re.I), 5),
               ("press", re.compile(r"press|news|media|newsroom|announce|events?|webinars?|meetups?", re.I), 5),
               ("blog", re.compile(r"blogs?|insights|articles|posts?|stories|engineering", re.I), 6))
_WIDE_SKIP = re.compile(r"\.(?:png|jpe?g|gif|svg|webp|ico|zip|mp4|mp3|css|js|json|xml|gz|docx?|xlsx?|pptx?)$|"
                        r"/(?:tag|tags|category|categories|author|authors|page|feed|wp-json|wp-content|cdn-cgi|amp|"
                        r"login|signin|signup|cart|checkout|search)(?:/|$)|/(?:hi|de|fr|es|ja|ar|pt|it)/", re.I)
_SITEMAP_BLOCK = re.compile(r"<(url|sitemap)>(.*?)</\1>", re.S | re.I)
_SITEMAP_LOC = re.compile(r"<loc>\s*(?:<!\[CDATA\[)?\s*([^<\]\s]+)", re.I)
_SITEMAP_MOD = re.compile(r"<lastmod>\s*([0-9]{4}-[0-9]{2}-[0-9]{2})", re.I)


def parse_sitemap(xml: str) -> tuple[list[tuple[str, str]], list[str]]:
    """2h: ([(page url, lastmod)], [child sitemap urls]) from a sitemap or a sitemap index."""
    pages, children = [], []
    for kind, body in _SITEMAP_BLOCK.findall(xml or ""):
        loc = _SITEMAP_LOC.search(body)
        if not loc:
            continue
        url = htmllib.unescape(loc.group(1)).strip()
        if kind.lower() == "sitemap":
            children.append(url)
        else:
            mod = _SITEMAP_MOD.search(body)
            pages.append((url, mod.group(1) if mod else ""))
    return pages, children


_CHILD_SITEMAP_RANK = (re.compile(r"page|team|about|career|job|press|news|event|media", re.I),
                       re.compile(r"post|blog|article|insight|stor", re.I))
_CHILD_SITEMAP_SKIP = re.compile(r"product|image|video|tag|categor|author|portfolio|attachment|"
                                 r"location|glossary|integration|template|lang|/hi/|/de/", re.I)


def sitemap_entries(client, root: str, max_maps: int = 4) -> list[tuple[str, str]]:
    """2h: page urls (with lastmod) from the sitemaps robots.txt lists, else /sitemap.xml, /sitemap_index.xml and
    /wp-sitemap.xml; a sitemap index is followed into at most `max_maps` child sitemaps (pages / careers / press
    first, then posts; product, tag, author and image sitemaps skipped). Every fetch honours robots.txt."""
    listed = getattr(client, "sitemaps", lambda _url: [])(root) or []
    queue = list(dict.fromkeys(listed + [root + "/sitemap.xml", root + "/sitemap_index.xml", root + "/wp-sitemap.xml"]))
    pages: list[tuple[str, str]] = []
    fetched, in_index = 0, False
    while queue and fetched < max_maps:
        url = queue.pop(0)
        if url.endswith(".gz"):
            continue
        try:
            xml = client.get_page(url)
        except FetchError:
            continue
        fetched += 1
        got, children = parse_sitemap(xml)
        pages.extend(got)
        if children:
            kids = [c for c in children if not _CHILD_SITEMAP_SKIP.search(urlparse(c).path)]
            kids.sort(key=lambda c: next((i for i, rx in enumerate(_CHILD_SITEMAP_RANK) if rx.search(c)), 2))
            queue = kids + [q for q in queue if q not in kids and not q.startswith(root + "/sitemap")
                            and not q.startswith(root + "/wp-sitemap")]
            in_index = True
        elif got and not in_index:
            break                                # a plain sitemap with pages: enough
    return pages


def _wide_kind(path: str) -> str:
    return next((kind for kind, rx, _ in _WIDE_KINDS if rx.search(path)), "")


def wide_pages(html: str, root: str, entries: list[tuple[str, str]], limit: int = WIDE_PAGES) -> list[str]:
    """2h: the pages a wide search reads, in order: the deep search's pages (about / team / careers / contact /
    footer links / privacy), then sitemap and homepage links by kind - people pages, careers detail pages, press /
    news / events, the blog index then its most recent posts (sitemap lastmod) - each kind capped, then linked
    PDFs (WIDE_PDFS). Same site only; tags, authors, feeds, other languages and media files are skipped."""
    host = urlparse(root).netloc.lower().removeprefix("www.")
    out = [u for u in deep_pages(html, root, limit)]
    links: list[tuple[str, str]] = []
    for href in _HREF.findall(html or ""):
        links.append((urljoin(root + "/", htmllib.unescape(href.strip())).split("#")[0], ""))
    pdfs: list[str] = []
    by_kind: dict[str, list[tuple[str, str]]] = {kind: [] for kind, _, _ in _WIDE_KINDS}
    for url, mod in list(entries) + links:
        url = url.split("?")[0].rstrip("/")
        parts = urlparse(url)
        h = parts.netloc.lower().removeprefix("www.")
        if parts.scheme not in ("http", "https") or not (h == host or h.endswith("." + host)) or url == root:
            continue
        if parts.path.lower().endswith(".pdf"):
            if url not in pdfs:
                pdfs.append(url)
            continue
        if _WIDE_SKIP.search(parts.path) or parts.path.count("/") > 3:
            continue
        kind = _wide_kind(parts.path)
        if kind and url not in out and url not in [u for u, _ in by_kind[kind]]:
            by_kind[kind].append((url, mod))
    for kind, _, cap in _WIDE_KINDS:
        cands = by_kind[kind]
        # an index page (/blog, /press) before its items, then the newest items (sitemap lastmod) first
        index = [u for u, _ in cands if urlparse(u).path.count("/") <= 1]
        items = sorted([um for um in cands if urlparse(um[0]).path.count("/") > 1], key=lambda um: um[1], reverse=True)
        for url in (index + [u for u, _ in items])[:cap]:
            if url not in out:
                out.append(url)
    out = out[:max(0, limit - min(WIDE_PDFS, len(pdfs)))]
    return out + pdfs[:WIDE_PDFS]


_PDF_STREAM = re.compile(rb"stream\r?\n(.*?)\r?\nendstream", re.S)
_PDF_STRING = re.compile(rb"\(((?:\\.|[^\\)])*)\)")


def pdf_text(data: bytes) -> str:
    """2h: rough text of a PDF without a PDF library: every (Flate-decoded) content stream's literal strings, plus
    the raw bytes' printable runs. Enough to find an email address printed in a brochure or a press kit."""
    import zlib
    chunks: list[bytes] = []
    for raw in _PDF_STREAM.findall(data or b""):
        try:
            raw = zlib.decompress(raw)
        except zlib.error:
            pass
        strings = _PDF_STRING.findall(raw)
        chunks.append(b"".join(strings) if strings else raw)
    chunks.append(data or b"")
    text = b"\n".join(chunks).decode("latin-1", errors="replace")
    return re.sub(r"[^\x20-\x7e\n]+", " ", text)[:200_000]


def surname_owner(local: str, people: list[Person], page_text: str) -> Person | None:
    """2h: the named founder / CTO / eng lead / recruiter whose *surname* is this address's local part ('thomas@' for
    Edrin Thomas), when the surname belongs to one named person only, it isn't any named person's first name, and the
    page that publishes the address names that person (full name or the surname on its own, the address itself
    aside). Else None - a surname-shaped address is never format evidence either (see evidence_for_guess)."""
    local = local.lower()
    if not re.fullmatch(r"[a-z]{3,20}", local):
        return None
    if any(name_parts(p.name)[0] == local for p in people):
        return None
    owners = [p for p in people if name_parts(p.name)[1] == local]
    if len({name_parts(p.name) for p in owners}) != 1:
        return None
    owner = owners[0]
    if owner.group not in GUESSABLE_GROUPS | {"recruiting"}:
        return None
    text = re.sub(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+", " ", page_text or "")
    if owner.name.lower() in text.lower() or re.search(rf"\b{re.escape(local)}\b", text, re.I):
        return owner
    return None


def likely_pages(html: str, root: str, limit: int) -> list[str]:
    """Same-site links that look like about/team/contact/careers pages, then conventional paths."""
    host = urlparse(root).netloc.lower().removeprefix("www.")
    pages: list[str] = []
    for href in _HREF.findall(html):
        url = urljoin(root + "/", href.strip()).split("?")[0].rstrip("/")
        parts = urlparse(url)
        if parts.scheme not in ("http", "https") or not _LIKELY_PAGE.search(parts.path):
            continue
        h = parts.netloc.lower().removeprefix("www.")
        if (h == host or h.endswith("." + host)) and url != root and url not in pages:
            pages.append(url)
    for path in CONVENTIONAL_PATHS:
        if root + path not in pages:
            pages.append(root + path)
    return pages[:limit]


@dataclass
class SiteFindings:
    emails: list[tuple[str, str]] = field(default_factory=list)       # (email, page url)
    people: list[Person] = field(default_factory=list)
    github_orgs: list[str] = field(default_factory=list)
    read: list[str] = field(default_factory=list)
    blocked: list[str] = field(default_factory=list)                  # robots.txt said no
    failed: list[str] = field(default_factory=list)
    home: dict[str, str] = field(default_factory=dict)                # homepage summary (Phase 2b)
    careers_page: str = ""                                            # a careers / jobs page that loaded (2c)
    texts: dict[str, str] = field(default_factory=dict)              # 2f: page text by url (first 20,000 chars)


def read_site(client, website: str, domain: str, max_pages: int, deep: bool = False,
              wide: bool = False) -> SiteFindings:
    """The homepage plus up to `max_pages` likely pages; `deep` (2e) follows footer links and tries DEEP_PATHS;
    `wide` (2h) reads up to WIDE_PAGES pages from the sitemap(s) and links (`wide_pages`), linked PDFs included,
    and follows a blog / press index into its first posts while the budget lasts."""
    out = SiteFindings()
    root = normalize_website(website)
    queue = [root]
    seen: set[str] = set()
    budget = WIDE_PAGES + 1 if wide else None
    while queue:
        url = queue.pop(0)
        if url in seen:
            continue
        if budget is not None and len(seen) >= budget:
            break
        seen.add(url)
        try:
            if wide and urlparse(url).path.lower().endswith(".pdf"):
                fetch = getattr(client, "get_bytes", None)
                if fetch is None:
                    raise FetchError(url, "no binary fetch")
                page = ""
                text = pdf_text(fetch(url))
            else:
                page = client.get_page(url)
                text = html_to_text(page)
        except FetchError as exc:
            (out.blocked if "disallowed by robots" in str(exc) else out.failed).append(url)
            if url == root:
                queue.extend(root + p for p in CONVENTIONAL_PATHS[:max_pages])
            continue
        out.read.append(url)
        if not out.careers_page and re.search(r"careers?|jobs|join-us|work-with-us", urlparse(url).path, re.I):
            out.careers_page = url
        if url == root:
            if wide:
                queue.extend(wide_pages(page, root, sitemap_entries(client, root), WIDE_PAGES))
            else:
                queue.extend(deep_pages(page, root, max_pages) if deep else likely_pages(page, root, max_pages))
            out.home = {"website": root, "status": "ok", **page_summary(page)}
        elif wide and page and _wide_kind(urlparse(url).path) in ("blog", "press", "careers") \
                and urlparse(url).path.count("/") <= 1:
            # an index page: its first few same-site items, if the sitemap didn't give them
            items = [u for u in wide_pages(page, root, [], WIDE_PAGES)
                     if urlparse(u).path.startswith(urlparse(url).path + "/") and u not in seen and u not in queue]
            queue.extend(items[:3])
        out.texts[url] = text[:20000]
        for email in [m.strip().lower() for m in _MAILTO.findall(page)] + extract_emails(text):
            if same_site(email.rsplit("@", 1)[-1], domain) and email not in [e for e, _ in out.emails]:
                out.emails.append((email, url))
        # 2h: people named in blog posts, press items and PDFs are often customers, guests or other companies'
        # staff - only the site's own people / careers pages and the homepage name the team.
        news = wide and (_wide_kind(urlparse(url).path) in ("blog", "press") or not page)
        for person in ([] if news else people_in_text(text, url)):
            if person.name not in [p.name for p in out.people]:
                out.people.append(person)
        for org in _GITHUB_ORG.findall(page):
            if org.lower() not in _GITHUB_RESERVED and org not in out.github_orgs:
                out.github_orgs.append(org)
    return out


_DATA_PAGE = re.compile(r'data-page="([^"]+)"')


def yc_people(client, slug: str) -> tuple[list[Person], str]:
    """Founders from the company's YC page, and a note on what happened."""
    url = f"https://www.ycombinator.com/companies/{slug}"
    try:
        page = client.get_page(url)
    except FetchError as exc:
        return [], ("YC page disallowed by robots.txt" if "disallowed by robots" in str(exc) else f"YC page failed ({exc})")
    m = _DATA_PAGE.search(page)
    try:
        founders = json.loads(htmllib.unescape(m.group(1)))["props"]["company"]["founders"] if m else []
    except (ValueError, KeyError, TypeError):
        founders = []
    people = [Person(name=str(f.get("full_name") or "").strip(), role=str(f.get("title") or "Founder").strip(),
                     source="yc", source_url=url) for f in founders or [] if f.get("full_name")]
    return people, f"YC page: {len(people)} founder(s)"


def github_contacts(client, org: str, domain: str, budget: GitHubBudget, max_members: int,
                    people: list[Person]) -> tuple[list[Contact], str]:
    members = budget.get(client, f"/orgs/{org}/public_members", {"per_page": 100}) or []
    found = []
    for member in members[:max_members]:
        user = budget.get(client, f"/users/{member['login']}")
        email = str((user or {}).get("email") or "").lower()
        if not email or not same_site(email.rsplit("@", 1)[-1], domain):
            continue
        name = str(user.get("name") or member["login"])
        match = next((p for p in people if name_parts(p.name) == name_parts(name)), None)
        role = match.role if match else "engineer (GitHub org member)"
        found.append(Contact(name=name, role=role, email=email, confidence="verified", source="github",
                             source_url=str(user.get("html_url") or f"https://github.com/{member['login']}"),
                             group=role_group(role) if match else "other", proof="github profile"))
    return found, f"GitHub org {org}: {len(members)} public member(s), {len(found)} with an email on {domain}"


# ---------------------------------------------------------------------------
# Does the domain accept email? (MX records via DNS-over-HTTPS; no extra dependency)
# ---------------------------------------------------------------------------

DOH_ENDPOINTS = [
    ("https://cloudflare-dns.com/dns-query", {"Accept": "application/dns-json"}),
    ("https://dns.google/resolve", {"Accept": "application/json"}),
]


def parse_doh_mx(data: dict[str, Any]) -> str:
    """'ok' or 'no_mx' from a DNS JSON answer (Cloudflare / Google format); ValueError if DNS failed."""
    status = data.get("Status")
    if status == 3:                                   # NXDOMAIN: the domain doesn't exist
        return "no_mx"
    if status != 0:
        raise ValueError(f"DNS status {status}")
    records = [a for a in data.get("Answer") or [] if a.get("type") == 15]
    real = [a for a in records if str(a.get("data", "")).split()[-1:] != ["."]]   # "0 ." is a null MX
    return "ok" if real else "no_mx"


class MXChecker:
    """Looks up MX records once per domain, cached in the store for `days` (failures aren't cached)."""

    def __init__(self, client, store=None, days: int = 30):
        self.client, self.store, self.days = client, store, days
        self.memo: dict[str, str] = {}
        self.lookups = self.cached = self.failures = 0

    def check(self, domain: str) -> str:
        """ok | no_mx | unchecked (the DNS lookup itself failed)."""
        domain = domain.lower()
        if domain in self.memo:
            return self.memo[domain]
        cached = self.store.get_mx(domain, self.days) if self.store is not None else None
        if cached:
            self.cached += 1
            self.memo[domain] = cached
            return cached
        for url, headers in DOH_ENDPOINTS:
            try:
                data, _ = self.client.get_api(url, {"name": domain, "type": "MX"}, headers)
                status = parse_doh_mx(data)
            except (FetchError, ValueError, AttributeError, TypeError):
                continue
            self.lookups += 1
            if self.store is not None:
                self.store.save_mx(domain, status)
            self.memo[domain] = status
            return status
        self.failures += 1
        self.memo[domain] = "unchecked"
        return "unchecked"

    def status(self) -> str:
        return (f"MX: {self.lookups} DNS lookup(s), {self.cached} from cache, "
                f"{self.failures} failed (contacts kept, marked MX unchecked)")


# ---------------------------------------------------------------------------
# Manual check links (never fetched: they're for the user to click)
# ---------------------------------------------------------------------------

def search_links(name: str, company: str) -> tuple[str, str]:
    """(LinkedIn people search, Google search) for '<name> <company>'."""
    return ("https://www.linkedin.com/search/results/people/?keywords=" + quote(f"{name} {company}"),
            "https://www.google.com/search?q=" + quote(f'"{name}" {company}'))


def needs_manual_check(confidence: str, name: str) -> bool:
    return bool(name) and confidence in ("guessed", "published_inbox")


# ---------------------------------------------------------------------------
# Putting it together
# ---------------------------------------------------------------------------

FREEMAIL = {"gmail.com", "googlemail.com", "yahoo.com", "yahoo.co.in", "outlook.com", "hotmail.com", "live.com",
            "proton.me", "protonmail.com", "icloud.com", "me.com", "aol.com", "zoho.com", "yandex.com", "gmx.com",
            "hey.com", "fastmail.com", "rediffmail.com"}


def posting_email_domain(jobs: list[Job]) -> str:
    """A company domain from the emails postings publish (not gmail.com and the like)."""
    for job in jobs:
        for email in job.emails:
            domain = email.rsplit("@", 1)[-1].lower()
            if "." in domain and domain not in FREEMAIL:
                return domain
    return ""


def _rank_key(c: Contact) -> tuple:
    """Deliverability first (verified > strong > published inbox > guessed > fallback), then role fit."""
    return (CONFIDENCE.index(c.confidence), c.fit, c.inbox_rank, SOURCE_ORDER.index(c.source),
            0 if c.name else 1, c.email)


def _good_enough(contacts: list[Contact]) -> bool:
    return any(c.fit == 0 and c.confidence in ("verified", "strong") for c in contacts)


def guess_alternates(first: str, last: str, domain: str) -> list[str]:
    """What to try if first@domain bounces: two other common patterns, when the surname is known."""
    if len(last) < 2:                     # no surname, or only an initial ("Tanmaay K")
        return []
    return [f"{apply_pattern(p, first, last)}@{domain}" for p in ("first.last", "firstlast")]


# ---------------------------------------------------------------------------
# Phase 2f: evidence-backed guesses, and hiring inboxes at large companies
# ---------------------------------------------------------------------------

# Locals that are a function, not a first name ("grow@", "query@"): never format evidence.
NOT_NAMES = (SKIP_LOCALS | HIRING_INBOXES | FOUNDER_INBOXES | GENERAL_INBOXES | set(FOUNDER_REACHING) |
             {"customers", "customer", "grow", "growth", "ops", "team", "query", "queries", "connect", "partnership",
              "reach", "reachus", "write", "talk", "demo", "contactus", "letstalk", "general", "corporate", "official",
              "mail", "email", "inbox", "india", "global", "product", "tech", "engineering", "dev", "developer",
              "api", "data", "research", "invest", "funding", "accounts", "payments", "refunds", "orders", "ndnc",
              "dnd", "bills", "nodal", "escalation", "compliance", "kyc", "alerts", "hey", "begin", "start",
              "humans", "company", "information", "enquiry", "social", "news", "newsroom", "legalnotices", "office",
              "admin", "studio", "labs", "media", "events", "ask", "info", "contact", "sales", "hello", "welcome",
              # 2g: role inboxes that aren't first names (enterprise@haptik.ai backed three founder guesses)
              "enterprise", "enterprises", "business", "partners", "client", "clients", "testimonials", "solutions",
              "services", "marketing", "projects", "project", "quotes", "quote", "careers", "vendor", "vendors"})
_FORMATS = (("first.last", re.compile(r"[a-z]{2,}\.[a-z]{2,}")), ("first_last", re.compile(r"[a-z]{2,}_[a-z]{2,}")),
            ("first", re.compile(r"[a-z]{3,12}")))


def address_format(email: str, company: str = "") -> str:
    """The name format of a published personal address: 'priya.sharma@' -> 'first.last', 'rahul@' -> 'first';
    '' for an inbox, a function word, the company's own name or anything with digits."""
    local = email.split("@", 1)[0].lower()
    if shared_inbox(email) or ROLE_LOCAL.search(local) or local in NOT_NAMES \
            or any(part in NOT_NAMES for part in re.split(r"[._]", local)):
        return ""
    squashed = re.sub(r"[^a-z0-9]", "", company.lower())
    if squashed and (local == squashed or (len(local) >= 4 and squashed.startswith(local))):
        return ""                                   # "trackk@trackk.in", "plotch@plotch.ai"
    return next((name for name, rx in _FORMATS if rx.fullmatch(local)), "")


def evidence_for_guess(guess: Contact, published: list[dict], domain: str, company: str = "",
                       mx: str = "", names: set[str] | None = None,
                       surnames: set[str] = frozenset()) -> tuple[dict, str]:
    """2f: (evidence, '') when a guessed address for a named founder / CTO / engineering lead is sendable, else
    ({}, why not). Needs (a) the person's name and role on a cited page (the company's site or its YC page),
    (b) MX records on the domain, (c) a published personal address on the domain in the same format; the guess
    is the address in that format (first@ for 'rahul@', first.last@ for 'priya.sharma@').

    A published address only shows a format when its first part is a real first name: one of `names` (the first
    names of every person ApplyFlow has seen, `Store.known_first_names`), so 'vendor@' or 'complaints@' never
    count. Without `names`, only first.last-shaped addresses count. 2h: a one-word address that is a named person's
    surname (`surnames`: 'thomas@' with Edrin Thomas on the site) is that person's own, not first-name evidence."""
    if guess.group not in GUESSABLE_GROUPS:
        return {}, f"{guess.role or 'contact'} isn't a founder, CTO or engineering lead"
    if not guess.name or not guess.source_url:
        return {}, "the person's name and role aren't on a cited page"
    if (mx or guess.mx) != "ok":
        return {}, f"MX for {domain} not confirmed ({mx or guess.mx or 'not checked'})"
    first, last = name_parts(guess.name)
    seen = []
    for p in published:
        email = str(p.get("email") or "").lower()
        if not email.endswith("@" + domain) or p.get("confidence") == "guessed" \
                or p.get("source") not in ("website", "posting", "manual", "github"):
            continue
        fmt = address_format(email, company)
        if not fmt or (first and email.split("@", 1)[0].startswith(first)):   # the person's own address isn't evidence
            continue
        if fmt == "first" and email.split("@", 1)[0] in surnames:            # 2h: a surname, not a first name
            continue
        lead = re.split(r"[._]", email.split("@", 1)[0])[0]
        if (names is None and fmt == "first") or (names is not None and lead not in names):
            continue
        seen.append((fmt, email, str(p.get("source_url") or "")))
    for fmt, email, url in seen:
        local = apply_pattern(fmt, first, last)
        if not local:
            continue
        return {"format": fmt, "address": f"{local}@{domain}", "person": guess.name, "role": guess.role,
                "person_url": guess.source_url, "published": email, "published_url": url, "mx": "ok"}, ""
    if seen:
        return {}, f"published {seen[0][1]} is {seen[0][0]}, but {guess.name}'s surname isn't known"
    return {}, f"no published personal address on {domain} shows the format"


def apply_evidence(c: Contact, evidence: dict) -> None:
    """Move a guess to the address its evidence supports (the old first@ becomes an alternate)."""
    address = evidence["address"]
    if address != c.email:
        c.alternates = [a for a in [c.email] + c.alternates if a != address]
        c.email = address
    c.evidence = evidence
    c.note = f"evidence: {evidence['published']} ({evidence['format']}) on {evidence['published_url'] or 'the site'}"


# Pages a large company's hiring inbox may come from (2f): careers / jobs / contact / join-us pages.
_HIRING_PAGE = re.compile(r"career|jobs?\b|join|work-with|contact|campus|hiring|people|life-at", re.I)
_INVITES = re.compile(r"\b(?:send|email|mail|share|drop|forward)\b[^.\n]{0,60}\b(?:resume|cv|profile|application)s?\b|"
                      r"\bapply\b|\bopenings?\b|\bopportunit(?:y|ies)\b", re.I)


def large_inbox_search(client, target: Target, profile: Profile, dnc: DoNotContact, result: ContactResult,
                       mx: MXChecker | None = None, log: Log = lambda _: None) -> ContactResult:
    """2f: a company over 300 people is emailed only at a hiring inbox (careers@, hr@, talent@, recruit*, jobs@,
    campus@, freshers@, hiring@ ...) it publishes on its own careers / jobs / contact pages - never a named
    employee or a guess. Inboxes on a page that invites applications rank first."""
    site = read_site(client, target.website or f"https://{target.domain}", target.domain,
                     int(profile.contacts["deep_site_pages"]), deep=True)
    result.context, result.careers_page = site.home, site.careers_page
    found: list[Contact] = []
    for email, url in site.emails:
        kind = classify_address(email, small=False)
        if kind is None or kind[0] != "hiring_inbox" or not _HIRING_PAGE.search(urlparse(url).path) \
                or not same_site(site_domain(url), target.domain) or email in [c.email for c in found]:
            continue
        invites = bool(_INVITES.search(site.texts.get(url, "")))
        c = Contact(name="", role=f"{email.split('@')[0]}@ inbox", email=email, confidence="published_inbox",
                    source="website", source_url=url, group="hiring_inbox", fit=0, proof="company site",
                    note="large company: hiring inbox on its own page" + ("; the page invites applications"
                                                                          if invites else ""))
        if mx is not None:
            c.mx = mx.check(email.rsplit("@", 1)[-1])
            if c.mx == "no_mx":
                result.excluded.append((email, "no MX records"))
                continue
        if dnc.blocks(email):
            result.excluded.append((email, f"on the do-not-contact list ({dnc.blocks(email)})"))
            continue
        found.append(c)
    found.sort(key=lambda c: (0 if "invites" in c.note else 1, inbox_preference(c.email), c.email))
    result.reasons.append(f"large company (2f): hiring inbox only; read {len(site.read)} page(s), "
                          f"{len(found)} hiring inbox(es) on careers / jobs / contact pages")
    result.considered = result.contacts = found[:3]
    if found:
        result.status, result.why_primary = "found", "large company: its own published hiring inbox (2f)"
    else:
        result.status = "apply_only"
        result.reasons.append("no hiring inbox on its careers / jobs / contact pages: apply via the posting")
    log(f"  {target.company:<32} {result.status:<9} " + (found[0].label() if found else "apply-only (no hiring inbox)"))
    return result


def find_contacts(client, target: Target, profile: Profile, dnc: DoNotContact, github: GitHubBudget,
                  log: Log = lambda _: None, mx: MXChecker | None = None, deep: bool = False,
                  names: set[str] | None = None, wide: bool = False) -> ContactResult:
    result = ContactResult(target=target, status="none")
    fit_table = ROLE_FIT.get(target.hint, ROLE_FIT["founder or CTO"])
    cands: list[Contact] = []

    def add(contact: Contact) -> None:
        contact.fit = fit_table.get(contact.group, 4)
        cands.append(contact)

    # 1. Emails the postings publish for applicants always count, domain or not.
    for job in target.jobs:
        for email in job.emails:
            name = name_for_address(email, [job.description], [job.poster] if job.poster else [])
            add(Contact(name=name, role="named in the posting for applicants", email=email.lower(),
                        confidence="verified", source="posting", source_url=job.url, group="posting",
                        proof="posting", note="name from the post / poster handle" if name else ""))
    if target.kind == "role":
        result.reasons.append(f"postings: {len(cands)} applicant email(s)")
    if not target.domain and cands:
        derived = posting_email_domain(target.jobs)
        if derived:
            target.domain, target.domain_source = derived, "posting email"
            result.reasons.append(f"domain {derived} taken from the posting's email")

    if target.apply_only and not cands and client is not None and target.domain \
            and profile.contacts.get("large_hiring_inbox", True):
        return large_inbox_search(client, target, profile, dnc, result, mx, log)
    if target.apply_only and not cands:
        result.status = "apply_only"
        size = f"{target.team_size} people" if target.team_size is not None else f"{target.board_size} open roles"
        result.reasons.append(f"big company ({size}): apply via the posting; no contact search")
        log(f"  {target.company:<32} apply-only ({size})")
        return result
    if not target.domain and not cands:
        result.status = "no_domain"
        result.reasons.append("no website domain from discovery, seeds.yaml, the HN header, the board "
                              "or a posting email")
        return result

    people: list[Person] = list(target.people)
    patterns: list[tuple[str, str, str]] = []           # (pattern, email, url)
    if target.apply_only:
        result.reasons.append("big company: only the posting's email is used")
    elif target.domain and not _good_enough(cands):
        # 2. The company's own site.
        site = read_site(client, target.website or f"https://{target.domain}", target.domain,
                         int(profile.contacts["deep_site_pages" if deep or wide else "max_site_pages"]),
                         deep=deep or wide, wide=wide)
        result.context = site.home
        result.careers_page = site.careers_page
        for p in site.people:
            if title_names_other_org(p.role, target.company):
                result.reasons.append(f"ignored {p.name} ({p.role}): title names another organisation "
                                      "(testimonial, investor or advisor)")
            else:
                people.append(p)
        for email, url in site.emails:
            kind = classify_address(email, small=target.small)
            if kind is None:
                continue
            group, role, confidence, inbox_rank = kind
            local = email.split("@", 1)[0]
            owner = next((p for p in people if pattern_of(local, p.name)), None)
            surname = None if owner else surname_owner(local, people, site.texts.get(url, ""))   # 2h
            if owner:
                patterns.append((pattern_of(local, owner.name), email, url))
                group, role, confidence = owner.group, owner.role, "verified"
            elif surname:
                owner = surname
                group, role, confidence = owner.group, owner.role, "verified"
            elif confidence == "verified" and not re.fullmatch(r"[a-z]{2,}[._-][a-z]{2,}", local):
                # Not tied to a named person and not first.last-shaped: "rahul@" might be a person or
                # a team inbox, so it's not a verified personal address.
                confidence, role, inbox_rank = "fallback", "unrecognised address", 3
            add(Contact(name=owner.name if owner else "", role=role or "person at the company", email=email,
                        confidence=confidence, source="website", source_url=url, group=group,
                        inbox_rank=inbox_rank,
                        proof="company site" if same_site(site_domain(url), target.domain) else "other page",
                        note=f"surname address: {owner.name}'s own (named on the same page)" if surname else ""))
        label = " (wide)" if wide else " (deep)" if deep else ""
        note = (f"website{label}: read {len(site.read)} page(s), {len(site.emails)} email(s), "
                f"{len(people)} named people")
        if site.blocked:
            note += f"; robots.txt disallowed {', '.join(urlparse(u).path or '/' for u in site.blocked)}"
        result.reasons.append(note)

        # 3. YC page (founders), robots.txt permitting.
        if target.yc_slug and not _good_enough(cands):
            yc, note = yc_people(client, target.yc_slug)
            result.reasons.append(note)
            for p in yc:
                if title_names_other_org(p.role, target.company):
                    result.reasons.append(f"ignored {p.name} ({p.role}): title names another organisation")
                elif name_parts(p.name) not in [name_parts(q.name) for q in people]:
                    people.append(p)
            # 2h: a published address whose owner only the YC page names (rahul@ for founder Rahul ...; a surname
            # address when the publishing page names that person too).
            for c in cands:
                if c.source != "website" or c.name or c.group != "other":
                    continue
                local = c.email.split("@", 1)[0]
                owner = next((p for p in yc if pattern_of(local, p.name)), None)
                surname = None if owner else surname_owner(local, people, site.texts.get(c.source_url, ""))
                if owner:
                    patterns.append((pattern_of(local, owner.name), c.email, c.source_url))
                owner = owner or surname
                if owner and owner.group in GUESSABLE_GROUPS | {"recruiting"}:
                    c.name, c.role, c.group, c.confidence, c.inbox_rank = owner.name, owner.role, owner.group, \
                        "verified", 0
                    c.fit = fit_table.get(owner.group, 4)
                    c.note = "surname address: named on the same page and the YC page" if surname else \
                        "owner named on the YC page"

        # 4. GitHub org linked from the company's own site.
        if site.github_orgs and not _good_enough(cands):
            try:
                found, note = github_contacts(client, site.github_orgs[0], target.domain, github,
                                              int(profile.contacts["github_max_members"]), people)
                for c in found:
                    add(c)
                result.reasons.append(note)
            except GitHubLimit as exc:
                result.reasons.append(f"GitHub org {site.github_orgs[0]} skipped: {exc}")
            except FetchError as exc:
                result.reasons.append(f"GitHub org {site.github_orgs[0]} failed: {exc}")
        elif not site.github_orgs:
            result.reasons.append("GitHub: no organisation linked from the site")

    # 5. Email patterns for named people we have no address for.
    known = {c.email for c in cands}
    named_with_email = {name_parts(c.name) for c in cands if c.name}
    confirmed = max({p for p, _, _ in patterns}, key=[p for p, _, _ in patterns].count) if patterns else ""
    for person in people:
        if name_parts(person.name) in named_with_email:
            continue
        first, last = name_parts(person.name)
        if confirmed and person.group in GUESSABLE_GROUPS | {"recruiting"}:
            local = apply_pattern(confirmed, first, last)
            example = next(e for p, e, _ in patterns if p == confirmed)
            if local and f"{local}@{target.domain}" not in known:
                add(Contact(name=person.name, role=person.role, email=f"{local}@{target.domain}",
                            confidence="strong", source="pattern", source_url=person.source_url,
                            group=person.group, note=f"pattern {confirmed} confirmed by {example}"))
                continue
        # first@domain needs a real first name: "J Richards" or "S G" would give a wrong address.
        if person.group in GUESSABLE_GROUPS and len(first) >= 2 and f"{first}@{target.domain}" not in known:
            add(Contact(name=person.name, role=person.role, email=f"{first}@{target.domain}", confidence="guessed",
                        source="pattern", source_url=person.source_url, group=person.group,
                        note="first@domain, no pattern confirmed",
                        alternates=guess_alternates(first, last, target.domain)))
    if people:
        result.reasons.append("named people: " + "; ".join(f"{p.name} ({p.role}, {p.source})" for p in people))
    result.people = people

    # 2e: one page naming 4+ unnamed personal addresses is a product mockup or a directory, not the team.
    per_page: dict[str, int] = {}
    for c in cands:
        if c.source == "website" and not c.name and c.confidence == "verified":
            per_page[c.source_url] = per_page.get(c.source_url, 0) + 1
    for c in [c for c in cands if c.source == "website" and not c.name and per_page.get(c.source_url, 0) >= MOCKUP_ADDRESSES]:
        cands.remove(c)
        result.excluded.append((c.email, f"one of {per_page[c.source_url]} unnamed addresses on {c.source_url} "
                                         "(sample data or a directory, not the team)"))

    # Dedupe (best version of each address), drop domains without MX and the do-not-contact
    # list, then rank.
    best: dict[str, Contact] = {}
    for c in sorted(cands, key=_rank_key):
        best.setdefault(c.email, c)
    ranked = []
    mx_notes: dict[str, str] = {}
    for c in sorted(best.values(), key=_rank_key):
        domain = c.email.rsplit("@", 1)[-1]
        if mx is not None:
            mx_status = mx.check(domain)
            mx_notes[domain] = mx_status
            if mx_status == "no_mx":
                result.excluded.append((c.email, f"{domain} has no MX records (can't receive email)"))
                continue
            c.mx = mx_status
        blocked = dnc.blocks(c.email)
        if blocked:
            result.excluded.append((c.email, f"on the do-not-contact list ({blocked})"))
        else:
            ranked.append(c)
    if mx_notes:
        result.reasons.append("MX: " + ", ".join(f"{d} {s.replace('_', ' ')}" for d, s in sorted(mx_notes.items())))
    # 2f: which guesses are backed by evidence (they move to the address format the evidence shows).
    published = [asdict(c) for c in ranked if c.confidence != "guessed"]
    taken = {c.email for c in ranked}
    for c in [c for c in ranked if c.confidence == "guessed" and c.source == "pattern"]:
        known = (names or set()) | {name_parts(p.name)[0] for p in people if len(name_parts(p.name)[0]) >= 3}
        evidence, why = evidence_for_guess(c, published, target.domain, target.company, c.mx, known,
                                           surnames={name_parts(p.name)[1] for p in people} - {""})
        if evidence and (evidence["address"] == c.email or evidence["address"] not in taken):
            apply_evidence(c, evidence)
            result.reasons.append(f"evidence for {c.name}'s guess: {c.note}")
        elif why:
            result.reasons.append(f"{c.email}: pure pattern guess ({why})")
    result.considered = ranked
    result.contacts = ranked[:3]
    if result.excluded:
        result.reasons.append("excluded: " + ", ".join(f"{e} ({why})" for e, why in result.excluded))
    if result.contacts:
        result.status = "found"
        p = result.contacts[0]
        result.why_primary = (f"most deliverable ({p.confidence}), then best role fit for '{target.hint}' "
                              f"({p.group}, fit {p.fit}), then source ({p.source})")
    else:
        result.reasons.append("nothing found")
    log(f"  {target.company:<32} {result.status:<9} " + (result.contacts[0].label() if result.contacts else
                                                         "; ".join(result.reasons[-2:])))
    return result


# ---------------------------------------------------------------------------
# Targets
# ---------------------------------------------------------------------------

_HN_URL = re.compile(r"https?://[^\s|]+|\b[\w-]+(?:\.[\w-]+)*\.(?:com|io|ai|dev|co|org|net|app|in|so|xyz|tech)\b", re.I)


def hn_header_website(job: Job) -> str:
    first_line = job.description.split("\n", 1)[0]
    for url in _HN_URL.findall(first_line):
        url = url if "://" in url else f"https://{url}"
        if site_domain(url) and "ycombinator.com" not in url:
            return url
    return ""


def build_targets(store, profile: Profile, seeds: list, client=None, log: Log = lambda _: None) -> list[Target]:
    """Role targets (companies with an A/B opening, minus marketplaces), then India general-outreach targets."""
    discovered = {name_key(r["name"]): r for r in store.conn.execute("SELECT * FROM companies")}
    seed_sites = {f"{s.ats}:{s.slug}": s.website for s in seeds if s.website}
    yc_sites = {r["key"]: r["website"] or "" for r in store.conn.execute(
        "SELECT key, website FROM pool_companies WHERE key LIKE 'yc:%'")}
    targets: dict[str, Target] = {}
    for row in store.role_rows():            # A/B openings, plus 2e postings that passed their filters
        if row["contact_hint"] == MARKETPLACE_HINT:
            continue
        key_name = name_key(row["company"])
        disc = discovered.get(key_name)
        board = row["board_key"] or ""
        if board.startswith("ycjobs:"):      # 2e: a YC company's own jobs page
            key = f"yc:{board.split(':', 1)[1]}"
        else:
            key = disc["key"] if disc else f"co:{key_name}"
        target = targets.get(key)
        if target is None:
            target = targets[key] = Target(
                key=key, company=row["company"], kind="role", hint=row["contact_hint"] or "founder or CTO",
                team_size=row["team_size"] if row["team_size"] is not None else (disc["team_size"] if disc else None),
                board_size=row["board_size"], yc_slug=key[3:] if key.startswith("yc:") else "")
            sources = [("seeds.yaml", seed_sites.get(row["board_key"] or "", "")),
                       ("discovery", disc["website"] if disc else ""), ("YC directory", yc_sites.get(key, ""))]
            job = store.get_job(row["id"])
            if job and job.source == "hn":
                sources.append(("HN header", hn_header_website(job)))
            for label, site in sources:
                if site_domain(site):
                    target.website, target.domain, target.domain_source = site, site_domain(site), label
                    break
            if not target.domain and client is not None and row["board_key"] and ":" in row["board_key"]:
                ats, slug = row["board_key"].split(":", 1)
                if ats in ("lever", "ashby", "greenhouse", "workable"):
                    site = board_identity(client, ats, slug)[1]
                    if site_domain(site):
                        target.website, target.domain, target.domain_source = site, site_domain(site), "board"
        job = store.get_job(row["id"])
        if job:
            target.jobs.append(job)
        target.roles.append(f"{row['title']} ({row['score']})")
        target.best_score = max(target.best_score or 0, row["score"])
    for target in targets.values():
        if not target.domain:            # nothing else gave one: the domain of a posting's email
            derived = posting_email_domain(target.jobs)
            if derived:
                target.website, target.domain, target.domain_source = f"https://{derived}", derived, "posting email"
    for row in store.companies_without_board():
        if row["key"] in targets or "india" not in (row["locations"] or "").lower():
            continue
        website = row["website"] or ""
        targets[row["key"]] = Target(
            key=row["key"], company=row["name"], kind="general_outreach",
            hint=hint_for_size(row["team_size"], None, profile), website=website, domain=site_domain(website),
            domain_source="discovery" if site_domain(website) else "", team_size=row["team_size"],
            yc_slug=row["key"][3:] if row["key"].startswith("yc:") else "")
    from applyflow.outreach import large_company_reason
    for row in store.manual_targets():         # add-target
        t = targets.setdefault(row["key"], manual_target(row, profile))
        if t.kind == "manual" and large_company_reason(store, profile, t.domain, row["note"] or ""):
            t.hint = APPLY_ONLY_HINT           # 2f: a large company - its own hiring inbox only
    # Phase 2c: the selected outreach pool, best hiring likelihood first (one target per domain).
    from applyflow.pool import pool_target_hint
    from applyflow.sources import PoolCompany
    taken = {t.domain for t in targets.values() if t.domain}
    for row in store.pool_rows(selected_only=True):
        if row["key"] in targets or (row["domain"] and row["domain"] in taken):
            continue
        c = PoolCompany.from_json(json.loads(row["data"]))
        targets[row["key"]] = Target(
            key=row["key"], company=c.name, kind="general_outreach", hint=pool_target_hint(c, profile),
            website=c.website, domain=c.domain, domain_source=f"pool ({c.sources[0] if c.sources else '?'})",
            team_size=c.team_size, yc_slug=c.yc_slug)
        taken.add(c.domain)
    return list(targets.values())


def read_no_pages(check) -> bool:
    """A lookup that couldn't read a single page of the company's site (network down, site failing)."""
    if check is None or not check["domain"]:
        return False
    reasons = json.loads(check["details"] or "{}").get("reasons", [])
    return any(re.match(r"website(?: \(deep\))?: read 0 page\(s\)", r) for r in reasons)


def pending_targets(store, targets: list[Target], days: int, force: bool = False,
                    limit: int = 0, retry_unread: bool = False) -> tuple[list[Target], list[Target]]:
    """(this batch, everything still to look up): targets not checked within `days`, in target order, so
    `contacts --limit N` picks up where the previous run stopped. `retry_unread` also re-queues lookups
    that read no page of the site (e.g. the connection dropped mid-run)."""
    checks = {c["company_key"]: c for c in store.contact_checks()} if retry_unread else {}
    pending = [t for t in targets if force or not store.contacts_checked_recently(t.key, days)
               or (retry_unread and read_no_pages(checks.get(t.key)))]
    return (pending[:limit] if limit else pending), pending


def manual_target(row, profile: Profile) -> Target:
    """A target added by hand (add-target): general outreach, founder/CTO unless told otherwise."""
    website = normalize_website(row["website"] or "")
    people = [Person(name=row["person_name"], role=row["person_role"] or "contact", source="manual", source_url="")
              ] if row["person_name"] and not row["email"] else []
    return Target(key=row["key"], company=row["name"], kind="manual", hint="founder or CTO", website=website,
                  domain=site_domain(website), domain_source="add-target" if site_domain(website) else "",
                  people=people)


def manual_result(target: Target, row) -> ContactResult:
    """An address given with add-target --email: used as is (verified), no lookup."""
    email = str(row["email"]).lower()
    if row["person_name"]:
        role = row["person_role"] or "contact"
        group = role_group(role)
    else:
        kind = classify_address(email, small=True)
        group, role = (kind[0], kind[1] or "address given with add-target") if kind else ("other", "address given")
        if row["person_role"]:
            role, group = row["person_role"], role_group(row["person_role"])
    contact = Contact(name=row["person_name"] or "", role=role, email=email, confidence="verified", source="manual",
                      source_url="", group=group, fit=0, note="given with add-target", proof="manual")
    return ContactResult(target=target, status="found", contacts=[contact], considered=[contact],
                         reasons=["address given with add-target; no lookup"],
                         why_primary="given by hand with add-target")


def result_to_json(result: ContactResult) -> dict[str, Any]:
    return {
        "considered": [asdict(c) for c in result.considered],
        "excluded": [list(x) for x in result.excluded],
        "people": [asdict(p) for p in result.people],
        "reasons": result.reasons,
        "why_primary": result.why_primary,
        "careers_page": result.careers_page,
    }


# ---------------------------------------------------------------------------
# Source proof (Phase 2c): every published address must point at the page on the
# company's own domain where it appeared.
# ---------------------------------------------------------------------------

PUBLISHED = ("verified", "published_inbox", "fallback")


def page_has_email(page: str, email: str) -> bool:
    email = email.lower()
    return email in [m.strip().lower() for m in _MAILTO.findall(page)] or email in extract_emails(html_to_text(page)) \
        or email in page.lower()


@dataclass
class ProofCheck:
    company: str
    email: str
    status: str             # confirmed | moved (found on another page) | demoted | kept (posting / manual / github)
    url: str = ""
    note: str = ""


def verify_sources(store, client, profile: Profile, log: Log = lambda _: None,
                   only: set[str] | None = None) -> list[ProofCheck]:
    """Check each stored published address against its source page; look on the rest of the site if it
    moved; demote it to guessed if it can't be confirmed on the company's own domain."""
    out: list[ProofCheck] = []
    sites: dict[str, SiteFindings] = {}
    checks = {c["company_key"]: c for c in store.contact_checks()}
    for row in store.conn.execute("SELECT * FROM contacts ORDER BY company_key, rank").fetchall():
        if row["confidence"] not in PUBLISHED or (only is not None and row["company_key"] not in only):
            continue
        email, company = row["email"], row["company"] or row["company_key"]
        proof = row["proof"] or ""
        if row["source"] in ("posting", "manual", "github"):
            kind = {"posting": "posting", "manual": "manual", "github": "github profile"}[row["source"]]
            if proof != kind:
                store.set_contact_proof(row["id"], row["source_url"] or "", kind)
            out.append(ProofCheck(company, email, "kept", row["source_url"] or "", f"{kind} (not a website address)"))
            continue
        if proof == "company site":
            out.append(ProofCheck(company, email, "confirmed", row["source_url"] or "", "proved when found"))
            continue
        check = checks.get(row["company_key"])
        domain = (check["domain"] if check else "") or email.rsplit("@", 1)[-1]
        url = row["source_url"] or ""
        if url and same_site(site_domain(url), domain):
            try:
                if page_has_email(client.get_page(url), email):
                    store.set_contact_proof(row["id"], url, "company site")
                    out.append(ProofCheck(company, email, "confirmed", url))
                    log(f"  {company:<28} {email:<34} confirmed on {url}")
                    continue
            except FetchError as exc:
                log(f"  {company:<28} {email:<34} source page failed ({exc}); re-reading the site")
        site = sites.get(domain)
        if site is None:
            site = sites[domain] = read_site(client, f"https://{domain}", domain, int(profile.contacts["max_site_pages"]))
        page = next((u for e, u in site.emails if e == email and same_site(site_domain(u), domain)), "")
        if page:
            store.set_contact_proof(row["id"], page, "company site")
            out.append(ProofCheck(company, email, "moved", page, f"not on {url or '(no source page)'}; found on {page}"))
            log(f"  {company:<28} {email:<34} found on {page} (was {url or 'no source page'})")
            continue
        why = f"not found on {url or 'any recorded page'} or the {len(site.read)} page(s) of {domain} read now"
        store.demote_contact(row["id"], why)
        out.append(ProofCheck(company, email, "demoted", url, why))
        log(f"  {company:<28} {email:<34} DEMOTED to guessed: {why}")
    return out
