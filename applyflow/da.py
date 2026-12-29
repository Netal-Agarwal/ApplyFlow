"""Phase DA-1: the Data Analyst track.

  * da_fit      - how well a company suits a data-analyst application (strong / medium / weak / excluded, 0-100), with a
                  reason string for every decision; stored in `da_targets` by `da-fit`.
  * history     - what has already happened between us and a company, and the re-contact policy built on it.
  * build items - the DA outreach items: their own target ids ("da-<sde id>"), so SDE history is never rewritten.

New batches are DA only (`outreach.track: da`); SDE follow-ups already due still go into the checklists."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field, replace
from datetime import date

from applyflow.contacts import FREEMAIL, DoNotContact, name_from_local, role_group
from applyflow.da_drafting import da_template, has_da_facts, load_da_facts, validate_da
from applyflow.discovery import name_key
from applyflow.drafting import Draft, display_company, load_facts, tech_terms

TRACK = "da"
PREFIX = "da-"
ELIGIBLE = ("strong", "medium")

# ---------------------------------------------------------------------------
# da_fit
# ---------------------------------------------------------------------------

STRONG_SECTORS = {
    "analytics": r"data analytics|analytics (?:company|firm|consult\w+|services?|partner|solutions?|agency|platform|startup)|"
                 r"business intelligence|decision sciences?|data science (?:company|firm|consult\w+|services?|solutions?)|"
                 r"data (?:consult\w+|and analytics|& analytics|& ai|and ai|visuali[sz]ation|engineering (?:and|&) analytics)|"
                 r"(?:retail|customer|marketing|sales|product|web|people|supply chain|advanced|predictive|big data) analytics|"
                 r"big data|power bi|tableau",
    "market_research": r"market research|consumer (?:insights?|research|intelligence)|market intelligence|survey (?:platform|tool|"
                       r"software)|audience measurement|user research platform|panel research",
    "ecommerce": r"e-?commerce(?! (?:development|website|solutions|agency|software))|d2c|direct[- ]to[- ]consumer|online (?:store|shop\w*|"
                 r"grocer\w+|pharmacy|fashion|jewell?ery|furniture|shopping)|shop online|buy online|(?:fashion|apparel|clothing|"
                 r"footwear|skincare|beauty|personal care|jewell?ery|furniture|home decor|snack|nutrition|coffee|tea|food|"
                 r"consumer|lifestyle|wellness|pet|baby) brands?|quick[- ]commerce|q-commerce|10[- ]minute|recommerce|"
                 r"omni-?channel|retail(?:er|ers|ing| chain| stores?| tech)?|grocer(?:y|ies)|food delivery|foodtech|food tech|qsr|"
                 r"cloud kitchens?|meal|farm[- ]to[- ](?:home|table)|delivered (?:fresh|to your)|"
                 r"free shipping|cash on delivery",
    "marketplace": r"marketplaces?|classifieds|aggregator|listing & discovery|property listing\w*|market linkage|"
                   r"compare (?:prices|and book)|buy(?:ing)? and sell(?:ing)?|b2b commerce|procurement platform",
    "fintech": r"fintech|payments?|nbfc|insur(?:ance|tech)|broking|brokerage|stock ?brok\w+|lending|loans?|credit|wealth|mutual funds?|"
               r"neo-?bank\w*|banking|invest(?:ing|ments?| tech)?|trading|bfsi|account aggregator|underwriting|collections|"
               r"personal finance|remittances?|bonds|payroll finance|consumer finance",
    "edtech": r"ed-?tech|e-?learning|education|online (?:courses?|learning|classes|tutoring)|test prep\w*|upskill\w*|learners|"
              r"k-?12|students|learning (?:platform|app)|coaching (?:platform|institutes?)|exam",
    "healthtech": r"health ?-?tech|healthcare|digital health|telemedicine|telehealth|online doctors?|consult (?:a )?doctors?|clinics?|"
                  r"diagnostics?|fitness|mental health|wellness|hospitals?|pharmacy|patients",
    "logistics": r"logistics|supply chain|last[- ]mile|freight|trucking|fleet|deliver(?:y|ies) (?:platform|network|partner)|"
                 r"shipping|warehous\w+|mobility|ride[- ]?(?:hailing|sharing)|cabs?|bike rental\w*|car rental\w*|bus tickets?|"
                 r"carpool\w*|courier|cold chain|commut\w+|shuttle",
    "travel": r"travel|hotels?|hospitality|flights?|holidays?|tourism|homestays?|vacation|trip planning|trips",
    "martech": r"mar-?tech|ad-?tech|advertis\w+|marketing (?:automation|platform|software|cloud)|customer engagement|"
               r"loyalty|influencer|crm|email marketing|seo|performance marketing|customer data platform|personali[sz]ation|"
               r"campaigns?|lead generation|sales (?:engagement|enablement|automation)",
    "consumer": r"consumer app|social (?:network\w*|media|app)|gaming|games?|entertainment|ott|streaming|dating|creators?|"
                r"creator economy|fantasy sports?|matrimon\w+|news app|content platform|community app|music|podcasts?|"
                r"home services|beauty services|hyperlocal",
    "saas": r"saas|software as a service|b2b software|cloud[- ]based|hr ?tech|hrms|payroll|erp|help ?desk|customer support "
            r"(?:platform|software)|subscription (?:billing|management)|workflow (?:automation|software)|enterprise software|"
            r"business software|proptech|property management",
}
MEDIUM_SECTORS = {
    "legal_docs": r"legal ?-?tech|legal (?:ai|research|documents?|services|work)|law ?yers?|law firms?|litigation|contract (?:review|management|"
                  r"lifecycle)|contracts|court|judgments?|document (?:processing|intelligence|ai|automation|extraction|"
                  r"understanding)|natural language processing|nlp|text analytics",
}
DEEP_TECH = (r"semiconductors?|chip design|fabless|vlsi|robots?|robotics?|drones?|uavs?|aerial vehicles?|satellites?|space ?-?tech|"
             r"launch vehicles?|rockets?|quantum|aerospace|aircraft|defen[cs]e|hardware|embedded|sensors?|lidar|3d print\w*|iot|"
             r"internet of things|electronics|batter(?:y|ies)|ev charg\w+|electric (?:vehicles?|two-wheelers?|scooters?|"
             r"motorcycles?|buses)|electric maas|bio-?tech\w*|genom\w+|drug discovery|synthetic biology|medical (?:devices?|equipments?)|"
             r"life ?sciences?|solar|renewable\w*|clean ?-?(?:energy|tech)|green energy|hydrogen|bio-?fuels?|"
             r"bio-?gas|climate ?tech|carbon|energy storage|nuclear|water (?:purif\w+|treatment)|manufactur\w+|industrial|"
             r"materials|deep ?-?tech|hard tech|agri(?:tech| inputs)|farm ?tech|chemicals?|metals?|construction|oncology|"
             r"cancer|therapeutics|implants?|prosthe\w+")
AGENCY = (r"(?:software|app|apps|web|website|mobile|ecommerce|e-commerce|product|application|game|blockchain|ai|custom|"
          r"offshore|web design|web & mobile|mobile app|web app)(?: and| &)? ?(?:app|apps|application|software|mobile|web|product)? "
          r"?(?:development|engineering|design) (?:company|services?|agency|firm|partner|studio|solutions?|house|outsourcing)|"
          r"(?:it|technology|software|digital|cloud|devops) (?:services?|consult\w+|outsourcing|solutions? (?:company|provider))|"
          r"outsourc\w+|staff augmentation|hire (?:dedicated )?developers|digital agency|design agency|creative agency|"
          r"web design|product engineering|custom software|digital transformation|system integrat\w+|odoo|sap partner|"
          r"microsoft partner|salesforce partner|software company|development company|staffing|recruitment (?:agency|firm)|"
          r"product studio|software solutions|it solutions")
DEV_TOOLS = (r"developer (?:tools?|platform|experience)|developers|devops|devtools|sdks?|api (?:platform|testing|gateway|management)|"
             r"open[- ]source|observability|kubernetes|aiops|finops|devsecops|cyber ?security|security platform|"
             r"llm (?:infrastructure|ops)|ai infrastructure|coding agents?|code review|database|test automation|"
             r"web3|crypto\w*|blockchain|defi|nft|metaverse|tokens?|infrastructure for|identity|compliance automation")
NON_ANALYST = (r"venture capital|early[- ]stage (?:fund|investor)|incubator|accelerator|co-?working|architects?|interior design\w*|"
               r"event management|photography|law chambers|non-?profit|ngo|church|foundation")
ANALYTICS_SELLER = (r"data analytics|analytics (?:company|firm|consult\w+|services?|solutions?|partner)|business intelligence|"
                    r"decision sciences?|data science (?:company|firm|consult\w+|services?)|data (?:consult\w+|& analytics|and "
                    r"analytics|& ai|and ai|visuali[sz]ation)|advanced analytics|power bi|tableau")
DATA_WORDS = (r"analytics|insights?|dashboards?|reporting|metrics|a/b test\w*|experimentation|data[- ]driven|"
              r"measure\w*|cohorts?|attribution|forecast\w*|optimi[sz]\w+")
DEAD_SITE = (r"domain (?:name )?(?:is |may be )?for sale|buy this domain|domain (?:has )?expired|parked (?:free|domain)|hugedomains|"
             r"sedo|account (?:has been )?suspended|website (?:is )?(?:coming soon|under construction)|slot (?:gacor|online)|"
             r"\btogel|casino|porn|escorts?|\bjudi\b|betting site|lorem ipsum|index of /|default web page|"
             r"(?:has been|was) acquired by|is now (?:part of|closed)|discontinued (?:its|our) (?:operations|services)|"
             r"will not be operational|no longer operational|ceased operations|has shut down|shutting down|winding down")
_CITIES = (r"bangalore|bengaluru|hyderabad|delhi|gurgaon|gurugram|noida|mumbai|pune|chennai|kolkata|ahmedabad|jaipur|kochi|"
           r"india")
_RX = {k: re.compile(rf"\b(?:{v})\b", re.I) for k, v in {**STRONG_SECTORS, **MEDIUM_SECTORS}.items()}
_DEEP, _AGENCY, _DEV, _NON = (re.compile(rf"\b(?:{p})\b", re.I) for p in (DEEP_TECH, AGENCY, DEV_TOOLS, NON_ANALYST))
_SELLER, _DATA = (re.compile(rf"\b(?:{p})\b", re.I) for p in (ANALYTICS_SELLER, DATA_WORDS))
_DEAD, _CITY = re.compile(DEAD_SITE, re.I), re.compile(rf"\b(?:{_CITIES})\b", re.I)
# Source tags that say how a company was found, not what it does.
_TAG_NOISE = re.compile(r"product engineering consultancy|indian product / saas company|face \(|sahamati|^india$|^b2b$|"
                        r"application layer|operations|engineering, product and design|industrials", re.I)
SECTOR_LABELS = {"ecommerce": "e-commerce / D2C / retail", "marketplace": "marketplace", "consumer": "consumer app",
                 "fintech": "fintech / NBFC / insurance / broking", "edtech": "edtech", "healthtech": "healthtech",
                 "logistics": "logistics / mobility", "travel": "travel", "martech": "ad-tech / martech", "saas": "SaaS",
                 "analytics": "analytics / data services", "market_research": "market research",
                 "legal_docs": "legal / document / NLP"}


@dataclass
class DaFit:
    key: str
    company: str
    domain: str = ""
    level: str = "weak"                # strong | medium | weak | excluded
    score: int = 0
    sector: str = ""
    team_size: int | None = None
    large: bool = False
    reasons: list[str] = field(default_factory=list)

    @property
    def target_id(self) -> str:
        return da_target_id(self.key)


def da_target_id(company_key: str) -> str:
    from applyflow.outreach import target_id
    return PREFIX + target_id(company_key)


def _hits(rx: re.Pattern, text: str) -> list[str]:
    return list(dict.fromkeys(m.group(0).lower() for m in rx.finditer(text)))


def _listed(name: str, domain: str, entries: list[str]) -> str:
    return next((e for e in entries if (("." in e and domain == e.lower()) or name_key(e) == name_key(name))), "")


def da_fit(key: str, company: str, *, description: str = "", tags: list[str] = (), title: str = "", meta: str = "",
           snippet: str = "", source_sector: str = "", team_size: int | None = None, region: str = "india",
           locations: str = "", domain: str = "", funded_recently: bool = False, large_why: str = "",
           never: str = "", role_title: str = "", cfg: dict | None = None) -> DaFit:
    """Score one company for the analyst track. The company's name, tags, one-liner, page title and description count
    double; its homepage text counts once. Every decision appends a reason."""
    cfg = cfg or {}
    f = DaFit(key=key, company=company, domain=domain, team_size=team_size)
    why = f.reasons.append
    cap = int(cfg.get("large_team_size", 300))
    listed_large = _listed(company, domain, cfg.get("large_companies") or [])
    f.large = bool(large_why or listed_large) or (team_size is not None and team_size > cap)
    head = " . ".join([company, description, " . ".join(t for t in tags if not _TAG_NOISE.search(t)), title, meta])
    known = " ".join([description, title, meta, snippet, " ".join(t for t in tags if not _TAG_NOISE.search(t))]).strip()

    def stop(level: str, score: int, reason: str) -> DaFit:
        f.level, f.score = level, score
        why(reason)
        return f

    # -- decisions that end it
    if never:
        return stop("excluded", 0, f"excluded: on the never_cold_email list ({never})")
    out = _listed(company, domain, cfg.get("exclude") or [])
    if out:
        return stop("excluded", 0, f"excluded: reviewed out of the DA track ({out})")
    dead = _DEAD.search(f"{title} {meta} {snippet}")
    if dead:
        return stop("excluded", 0, f"excluded: the site is parked, taken over or shut down ('{dead.group(0)}')")
    if region != "india" and not _CITY.search(locations or ""):
        return stop("excluded", 0, f"excluded: no India team on record (region {region}, locations: {locations or 'none'})")
    if len(known) < 12:
        return stop("weak", 5, "weak: nothing on record about what the company does (no one-liner, unreadable homepage)")

    # -- what kind of company it is
    points = {s: 2 * len(_hits(rx, head)) + len(_hits(rx, snippet)) for s, rx in _RX.items()}
    if source_sector == "fintech":
        points["fintech"] += 3
        why("+ fintech on its source list (FACE / Sahamati / seeds): fintech counts extra")
    deep, agency = _hits(_DEEP, head), _hits(_AGENCY, head)
    dev, other = _hits(_DEV, head), _hits(_NON, head)
    seller = _hits(_SELLER, head)
    order = list(_RX)
    best = max(order, key=lambda s: (points[s], -order.index(s)))
    reviewed = _listed(company, domain, list(cfg.get("sectors") or {}))
    services = not reviewed and source_sector == "consultancy" or not reviewed and (bool(agency) and 2 * len(agency) >= points[best])
    if reviewed:
        best = cfg["sectors"][reviewed]
        why(f"sector set by review: {SECTOR_LABELS[best]}")
    elif services and seller:
        best = "analytics"
        why(f"+ services firm that sells analytics ({', '.join(seller[:3])})")
    elif services:
        return stop("weak", 15, "weak: dev / app agency or IT-services firm that doesn't sell analytics services"
                    + (f" ({', '.join(agency[:3])})" if agency else " (consultancy seed list)"))
    elif deep and 2 * len(deep) >= points[best]:
        return stop("weak", 10, f"weak: deep-tech / hardware / biotech / energy ({', '.join(deep[:3])})")
    elif other and 2 * len(other) >= points[best]:
        return stop("weak", 10, f"weak: not a business with an analyst seat ({', '.join(other[:2])})")
    elif dev and 2 * len(dev) >= points[best] and not (
            points[best] and best in ("analytics", "market_research")):
        return stop("weak", 20, f"weak: developer / infrastructure / web3 product ({', '.join(dev[:3])})")
    data_words = _hits(_DATA, f"{head} {snippet}")
    if points[best] == 0 and not reviewed:
        if source_sector == "saas":
            best = "saas"
        else:
            return stop("weak", 15, "weak: its own words name no sector that hires analysts")
    f.sector = best
    found = _hits(_RX[best], f"{head} {snippet}")
    label = SECTOR_LABELS[best]
    head_hit = bool(reviewed) or bool(_hits(_RX[best], head)) or source_sector in (best, "saas")
    if best in MEDIUM_SECTORS:
        f.score = 45
        why(f"+45 medium-fit sector: {label} ({', '.join(found[:3])})")
    elif best == "saas" and not data_words:
        f.score = 45
        why(f"+45 SaaS with no product-analytics signal on its page ({', '.join(found[:3]) or 'SaaS seed list'})")
    else:
        f.score = 60
        why(f"+60 strong-fit sector: {label} ({', '.join(found[:3]) or 'source list'})")
    if not head_hit:
        f.score -= 12
        why("-12 the sector shows only in the homepage text, not in the title, description or tags")
    elif points[best] >= 6:
        f.score += 6
        why("+6 several of the company's own words name the sector")
    if data_words:
        gain = min(10, 4 + 2 * len(data_words))
        f.score += gain
        why(f"+{gain} talks about data ({', '.join(data_words[:3])})")

    # -- size
    floor = int(cfg.get("min_team_size", 20))
    if team_size is None:
        why("0 team size unknown" + (f"; large: {large_why or 'reviewed as over 300 people'}" if f.large else ""))
    elif team_size < floor:
        f.score = min(f.score - 30, 39)
        why(f"weak: {team_size} people (under ~{floor}: rarely has an analyst seat)")
    elif team_size <= 50:
        f.score += 8
        why(f"+8 {team_size} people")
    elif team_size <= cap:
        f.score += 14
        why(f"+14 {team_size} people: big enough for an analyst team")
    else:
        f.score += 10
        why(f"+10 {team_size} people (large: published hiring inbox only)")
    if funded_recently:
        f.score += 6
        why("+6 raised a round in the last 6 months")
    if _CITY.search(locations or ""):
        f.score += 2
        why("+2 India location on record")
    if role_title:
        f.score += 15
        why(f"+15 open analyst role that fits: {role_title}")
    f.score = max(0, min(100, f.score))
    if team_size is not None and team_size < floor:
        f.level = "weak"
    else:
        f.level = "strong" if f.score >= 60 else "medium" if f.score >= 42 else "weak"
    why(f"= {f.level} ({f.score})")
    return f


def score_all(store, profile, today: date) -> list[DaFit]:
    """da_fit for every pool company and every other outreach target, from what's stored (offline)."""
    from applyflow.pool import large_reason, never_cold_email
    from applyflow.scoring import APPLY_ONLY_HINT
    from applyflow.sources import PoolCompany, months_ago
    cfg = {**profile.outreach["da"], "large_team_size": profile.contacts.get("apply_only_team_size", 300)}
    contexts = {r["company_key"]: r for r in store.conn.execute("SELECT * FROM company_context WHERE status = 'ok'")}
    roles = {k: v[0]["title"] for k, v in store.role_matches("da").items() if v[0]["match"] == "yes"}
    out, seen = [], set()

    def ctx(key: str) -> dict:
        c = contexts.get(key)
        return {"title": c["homepage_title"] or "", "meta": c["meta_description"] or "",
                "snippet": c["snippet"] or ""} if c is not None else {}

    for r in store.pool_rows():
        c = PoolCompany.from_json(json.loads(r["data"]))
        never = never_cold_email(c.name, c.domain, profile)
        out.append(da_fit(r["key"], c.name, description=c.description or "",
                          tags=[*c.tags, *(x for f in c.funding for x in (f.sector, f.subsector) if x)],
                          source_sector=c.sector or "", team_size=c.team_size, region=c.region,
                          locations=c.locations or "", domain=c.domain, never=never,
                          funded_recently=any((months_ago(f.date, today) or 99) <= 6 for f in c.funding if f.date),
                          large_why="" if never else large_reason(c, profile), role_title=roles.get(r["key"], ""),
                          cfg=cfg, **ctx(r["key"])))
        seen.add(r["key"])
    for k in store.contact_checks():
        key = k["company_key"]
        if key in seen:
            continue
        disc = store.discovered_company(key)
        manual = store.get_manual_target(key)
        locations = (disc["locations"] if disc else "") or ""
        out.append(da_fit(key, k["company"], description=(disc["description"] if disc else "") or
                          (manual["note"] if manual else "") or "", team_size=k["team_size"],
                          region="india" if manual or not disc else "listed", locations=locations,
                          domain=k["domain"] or "", never=never_cold_email(k["company"], k["domain"] or "", profile),
                          large_why="apply-only company" if k["hint"] == APPLY_ONLY_HINT else "",
                          role_title=roles.get(key, ""), cfg=cfg, **ctx(key)))
    return out


# ---------------------------------------------------------------------------
# History and the re-contact policy
# ---------------------------------------------------------------------------

@dataclass
class CompanyHistory:
    """Everything recorded between us and one company, on either track."""
    emailed: list[str] = field(default_factory=list)            # days of sends and follow-ups
    replies: list[tuple[str, str]] = field(default_factory=list)    # (outcome, recheck date)
    dead: set[str] = field(default_factory=set)                 # bounced or stopped addresses
    unresolved: list[str] = field(default_factory=list)         # batches / checklists never marked sent or skipped

    def merge(self, other: "CompanyHistory") -> None:
        self.emailed += other.emailed
        self.replies += other.replies
        self.dead |= other.dead
        self.unresolved += other.unresolved


@dataclass
class Policy:
    state: str              # new | recontact | held
    reason: str


def recontact_policy(h: CompanyHistory, day: date, after_days: int = 30) -> Policy:
    """Who may get a DA email on `day`. Never-emailed companies are 'new' and rank first; a company emailed before is
    'recontact' only if it never replied, has no bounced / stopped address and its last email is `after_days` old;
    a declined_warm company comes back on its recheck date. Anything else is 'held', with the reason."""
    if h.replies:
        outcomes = [o for o, _ in h.replies]
        hard = next((o for o in outcomes if o != "declined_warm"), "")
        if hard:
            return Policy("held", f"replied before ({hard}): not re-contacted on the DA track")
        recheck = max(r for _, r in h.replies)
        if not recheck or day.isoformat() < recheck:
            return Policy("held", f"declined_warm: not before its recheck date ({recheck or 'none set'})")
    if h.dead:
        return Policy("held", f"an address bounced or was stopped ({', '.join(sorted(h.dead))})")
    if h.unresolved:
        return Policy("held", f"in {h.unresolved[0]}, never marked sent or skipped: record it first")
    if not h.emailed:
        return Policy("new", "never emailed")
    last = date.fromisoformat(max(h.emailed))
    if (day - last).days < after_days:
        return Policy("held", f"last emailed {last.isoformat()}, less than {after_days} days before {day.isoformat()}")
    return Policy("recontact", f"last emailed {last.isoformat()} ({(day - last).days} days ago), no reply")


def _ids(company_key: str = "", domain: str = "", email: str = "", name: str = "") -> set[str]:
    out = {f"key:{company_key}"} if company_key else set()
    for d in (domain, email.split("@", 1)[1] if "@" in email else ""):
        if d and d.lower() not in FREEMAIL:
            out.add(f"dom:{d.lower()}")
    if name and name_key(name):
        out.add(f"name:{name_key(name)}")
    return out


class Histories:
    """Company histories, found by company key, website domain, address domain or name."""

    def __init__(self, store, day: date):
        self.by_id: dict[str, CompanyHistory] = {}
        checks = {c["company_key"]: c for c in store.contact_checks()}
        from applyflow.outreach import target_id
        key_of = {target_id(k): k for k in checks}
        key_of.update({da_target_id(k): k for k in checks})
        events = store.events()

        def record(tid: str, key: str, email: str, h: CompanyHistory) -> None:
            key = key or key_of.get(tid, "")
            c = checks.get(key)
            for i in _ids(key, (c["domain"] or "") if c else "", email, c["company"] if c else ""):
                self.by_id.setdefault(i, CompanyHistory()).merge(h)

        done = {(e["target_id"], e["email"]) for e in events if e["event"] in ("sent", "bounced", "stopped")}
        followed = {e["target_id"] for e in events if e["event"] == "followup"}
        address = {e["target_id"]: e["email"] for e in events if e["event"] == "sent"}
        for e in events:
            h = CompanyHistory()
            if e["event"] in ("sent", "followup", "retried"):
                h.emailed.append(e["event_date"])
            elif e["event"] in ("bounced", "stopped"):
                h.dead.add(e["email"])
            elif e["event"] == "replied":
                h.replies.append((e["outcome"] or "needs_action", e["recheck_date"] or ""))
            record(e["target_id"], e["company_key"] or "", e["email"], h)
        self.own: dict[str, str] = {}                       # DA target -> the batch day that already holds it
        for r in store.conn.execute("SELECT * FROM send_queue ORDER BY batch_date"):
            if (r["target_id"], r["email"]) in done:
                continue
            if r["target_id"].startswith(PREFIX):
                self.own.setdefault(r["target_id"], r["batch_date"])
                continue
            record(r["target_id"], "", r["email"], CompanyHistory(unresolved=[f"the {r['batch_date']} batch"]))
        for r in store.conn.execute("SELECT key, value FROM app_state WHERE key LIKE 'followups:%'"):
            for tid in json.loads(r["value"] or "[]"):
                if tid not in followed and not tid.startswith(PREFIX):
                    record(tid, "", address.get(tid, ""),
                           CompanyHistory(unresolved=[f"the {r['key'][10:]} follow-up checklist"]))

    def of(self, company_key: str, domain: str = "", name: str = "") -> CompanyHistory:
        out = CompanyHistory()
        seen: list[int] = []
        for i in _ids(company_key, domain, "", name):
            h = self.by_id.get(i)
            if h is not None and id(h) not in seen:
                seen.append(id(h))
                out.merge(h)
        return out


# ---------------------------------------------------------------------------
# Contacts for an analyst application
# ---------------------------------------------------------------------------

_ANALYTICS_HEAD = re.compile(
    r"\b(?:head|director|vp|vice president|lead|manager|chief)\b[^,|]{0,20}\b(?:data|analytics|insights|business intelligence|"
    r"\bbi\b)|\b(?:data|analytics|business intelligence|insights)\b[^,|]{0,15}\b(?:head|director|lead|manager|officer)\b|"
    r"\bcdo\b", re.I)


def da_group(role: str) -> str:
    """recruiting | analytics | founder (CTOs included) | other - who matters for an analyst application."""
    group = role_group(role or "")
    if group == "recruiting":
        return "recruiting"
    if _ANALYTICS_HEAD.search(role or "") and group not in ("founder", "cto"):
        return "analytics"
    return "founder" if group in ("founder", "cto") else "other"


def da_contact_rank(a, team_size: int | None, large: bool, founder_max: int = 50) -> tuple[int, str]:
    """(rank, why) for one address, lowest first; rank 9 = never used on this track. Named HR / talent / recruiters and
    heads of analytics, then founders at small companies, then hiring inboxes, evidence guesses, hello@."""
    kind = a.kind
    if large:
        ok = kind == "hiring_inbox" and a.proof in ("company site", "posting")
        return (2, "large company: its published hiring inbox") if ok else (9, "large company: hiring inbox only")
    group = da_group(a.role) if a.name else ""
    small = team_size is None or team_size <= founder_max
    if a.name and group == "founder" and not small:
        return 9, f"founder / CTO at a company over {founder_max} people"
    if kind == "verified_person":
        if group in ("recruiting", "analytics") or a.source in ("posting", "reply", "manual"):
            return 0, f"named {'recruiter / HR' if group == 'recruiting' else 'head of analytics' if group == 'analytics' else 'contact'}"
        if group == "founder":
            return 1, "named founder / CTO at a small company"
        return 9, f"named, but not HR, analytics or a founder ({a.role})"
    if kind == "founders":
        return (1, "founders@ at a small company") if small else (9, "founders@ at a bigger company")
    if kind == "hiring_inbox":
        return 2, "published hiring inbox"
    if kind == "evidence_guess":
        return 3, "first-name evidence guess"
    if kind == "general_inbox":
        return 4, "hello@ / team@ (capped)"
    return 9, a.kind_reason


# ---------------------------------------------------------------------------
# Items
# ---------------------------------------------------------------------------

def build_da_items(store, profile, sde_items: list, dnc: DoNotContact | None = None, day: date | None = None) -> list:
    """One item per DA-fit company that has been through the contact search, in batch order. Built next to the SDE
    items (same contacts and company context), with its own id, draft, status and re-contact state."""
    from applyflow.outreach import (ROLE_WHERE, OutreachItem, _links, address_sequence, mark_duplicates, tech_gap, today)
    fits = store.da_targets(ELIGIBLE)
    if not fits or not has_da_facts(profile):
        return []
    day = day or today()
    dnc = dnc or DoNotContact()
    cfg = profile.outreach["da"]
    facts, terms = load_da_facts(profile), tech_terms(profile)
    others = [p.name for p in load_facts(profile).projects if facts.project(p.name) is None]
    histories = Histories(store, day)
    written = store.written_drafts()
    matches = store.role_matches("da")
    excluded = store.excluded_contacts()
    events: dict[str, list] = {}
    for e in store.events():
        events.setdefault(e["target_id"], []).append(e)
    queued = {r["target_id"]: r["email"] for r in store.conn.execute(
        "SELECT target_id, email FROM send_queue ORDER BY batch_date") if r["target_id"].startswith(PREFIX)}
    considered = _considered(store, fits)
    items = []
    for base in sde_items:
        fit = fits.get(base.company_key)
        if fit is None:
            continue
        tid = da_target_id(base.company_key)
        size = fit["team_size"] if fit["team_size"] is not None else base.team_size
        large = bool(fit["large"]) or base.large
        inputs = replace(base.inputs, target_id=tid, rules="da", kind="general_outreach", sector=fit["sector"] or "",
                         company=fit["display"] or display_company(base.inputs.company), role_title="", role_url="",
                         role_text="", role_skills=[], role_family="", role_where="", role_track="", role_location="",
                         role_score=None, role_tier="", lead_project="", to_email="", contact_name="", contact_role="",
                         confidence="", contact_group="")
        match = next((m for m in matches.get(base.company_key, []) if m["match"] == "yes" and m["title"]), None)
        if match is not None:
            inputs.kind, inputs.role_title, inputs.role_url = "role", match["title"], match["url"] or ""
            inputs.role_where = ROLE_WHERE.get(match["source"].removeprefix("da:"), "")
        it = OutreachItem(target_id=tid, company_key=base.company_key, company=inputs.company, kind=inputs.kind,
                          status="ready", inputs=inputs, draft=None, best_score=fit["score"], team_size=size,
                          domain=base.domain, hl_score=base.hl_score, hl_reasons=base.hl_reasons, track=TRACK,
                          sector=fit["sector"] or "", large=large, da_score=fit["score"], da_level=fit["level"], base_sector=base.sector,
                          da_reasons=json.loads(fit["reasons"]))
        gap = tech_gap(base.company, inputs, None, "fintech", profile)       # DA: only the shut-down test applies here;
        it.fit_hold = gap                                                    # da_fit judges the sector and India team

        mine = events.get(tid, [])
        sent = [e for e in mine if e["event"] == "sent"]
        bounced = [e["email"] for e in mine if e["event"] == "bounced"]
        it.bounced = bounced
        history = histories.of(base.company_key, base.domain, base.company)
        policy = recontact_policy(history, day, int(cfg["recontact_after_days"]))
        it.contact_state = "recontact" if history.emailed else "new"
        it.contact_note = policy.reason

        seq = address_sequence([*store.contacts_for(base.company_key), *considered.get(base.company_key, [])])
        for a in seq:
            a.track = TRACK
        ranked = []
        for n, a in enumerate(seq):
            rank, why = da_contact_rank(a, size, large, int(cfg["founder_max_team"]))
            if rank < 9 and a.email not in excluded and a.email not in history.dead and not a.proof.startswith("excluded:"):
                ranked.append((rank, n, a, why))
        ranked.sort(key=lambda r: (r[0], r[1]))
        if queued.get(tid) and not sent:                  # queued: it keeps the address it was queued with
            ranked.sort(key=lambda r: r[2].email != queued[tid])
        blocked = next((b for b in (dnc.blocks(a.email) for a in seq) if b), "")
        if sent and sent[-1]["email"] not in bounced:
            it.status, it.sent_email, it.sent_date = "sent", sent[-1]["email"], sent[-1]["event_date"]
            it.address = next((a for a in seq if a.email == it.sent_email), None) or _address(it.sent_email)
        elif bounced:
            it.status, it.status_note = "stopped", f"bounced ({', '.join(bounced)}): the DA track doesn't try another address"
        elif blocked:
            it.status, it.status_note = "do_not_contact", f"matches {blocked}"
        elif policy.state == "held":
            it.status, it.status_note = "held", policy.reason
        elif not seq:
            it.status = "apply_only" if large else "no_contact"
        elif not ranked:
            it.status = "apply_only" if large else "unsendable"
            it.status_note = "large: no published hiring inbox (direct-apply list)" if large else \
                "no address suits this track: " + "; ".join(
                    f"{a.email} ({da_contact_rank(a, size, large, int(cfg['founder_max_team']))[1]})" for a in seq[:3])
        if it.status == "ready":
            it.address, it.backups = ranked[0][2], [r[2] for r in ranked[1:]]
            it.contact_why = ranked[0][3]
        if it.address is not None:
            a = it.address
            inputs.to_email, inputs.contact_role = a.email, a.role
            inputs.contact_name = a.name or name_from_local(a.email)
            inputs.confidence, inputs.contact_group = a.confidence, a.group
            it.send_tier = a.tier or 2
        replies = [e for e in mine if e["event"] == "replied"]
        if replies:
            r = replies[-1]
            it.outcome, it.outcome_date = r["outcome"] or "", r["event_date"]
            it.recheck, it.replied_by = r["recheck_date"] or "", r["note"] or ""
            it.keep_followup = bool(r["keep_followup"])
        it.why = (f"DA fit {it.da_score} ({it.da_level}, {SECTOR_LABELS.get(it.sector, it.sector)}) · "
                  + (f"{size} people" if size is not None else "size unknown") + f" · {it.contact_note}"
                  + (f" · opening: {inputs.role_title}" if inputs.kind == "role" else ""))
        it.draft = da_draft(inputs, facts, written.get(tid), terms, others)
        it.protected = bool(mine) or tid in queued
        it.manual_links = _links(it)
        items.append(it)

    from applyflow.outreach import STATUS_ORDER

    def order(it) -> tuple:
        """Never-emailed companies first; then the usual order: named people, hiring inboxes, evidence guesses, hello@;
        then an open analyst role, and DA fit."""
        rank = da_contact_rank(it.address, it.team_size, it.large, int(cfg["founder_max_team"]))[0] if it.address else 9
        return (STATUS_ORDER.get(it.status, 10), 0 if it.contact_state == "new" else 1, rank,
                0 if it.kind == "role" else 1, -it.da_score, it.company.lower())
    items.sort(key=order)
    mark_duplicates(items)
    items.sort(key=order)
    for i, it in enumerate(items, start=1):
        it.priority = i
    return items


def _considered(store, keys) -> dict[str, list[dict]]:
    """Every candidate a contact search weighed, not only the three stored: an HR contact ranked fourth for an SDE
    application may be the first choice for an analyst one."""
    out: dict[str, list[dict]] = {}
    for c in store.contact_checks():
        if c["company_key"] not in keys:
            continue
        for x in json.loads(c["details"] or "{}").get("considered", []):
            out.setdefault(c["company_key"], []).append({
                "email": x["email"], "name": x.get("name", ""), "role": x.get("role", ""), "company": c["company"],
                "confidence": x.get("confidence", ""), "source": x.get("source", ""), "mx": x.get("mx", ""),
                "source_url": x.get("source_url", ""), "proof": x.get("proof", ""),
                "alternates": "[]", "evidence": json.dumps(x["evidence"]) if x.get("evidence") else ""})
    return out


def lookup_targets(store, profile, items: list, day: date) -> list:
    """Contact-search targets for this track: DA-fit companies (best score first) with no address the track can use,
    that may be written to and haven't had a deep search. Queued / sent / stopped companies are never looked up again."""
    from applyflow.contacts import Target, hint_for_size
    from applyflow.outreach import SENDABLE_KINDS
    from applyflow.scoring import APPLY_ONLY_HINT
    da = {it.company_key: it for it in items if it.track == TRACK}
    sde = {it.company_key: it for it in items if it.track != TRACK}
    deep = {r[0] for r in store.conn.execute(
        "SELECT company_key FROM contact_checks WHERE details LIKE '%website (deep)%' OR details LIKE '%website (wide)%' "
        "OR details LIKE '%large company (2f)%'")}
    histories = Histories(store, day)
    pool = {r["key"]: r for r in store.pool_rows()}
    out, taken = [], set()
    for key, fit in sorted(store.da_targets(ELIGIBLE).items(), key=lambda kf: (-kf[1]["score"], kf[1]["company"].lower())):
        it, base = da.get(key), sde.get(key)
        if key in deep or not fit["domain"] or fit["domain"] in taken or (base is not None and base.protected):
            continue
        if it is not None and it.status == "ready" and it.address.kind in SENDABLE_KINDS and it.address.kind != "general_inbox":
            continue
        if recontact_policy(histories.of(key, fit["domain"], fit["company"]), day,
                            int(profile.outreach["da"]["recontact_after_days"])).state == "held":
            continue
        site = json.loads(pool[key]["data"]).get("website", "") if key in pool else ""
        hint = APPLY_ONLY_HINT if fit["large"] else hint_for_size(fit["team_size"], None, profile)
        out.append(Target(key=key, company=fit["company"], kind="general_outreach", hint=hint,
                          website=site or f"https://{fit['domain']}", domain=fit["domain"], domain_source="da-fit",
                          team_size=fit["team_size"], yc_slug=key[3:] if key.startswith("yc:") else ""))
        taken.add(fit["domain"])
    return out


def da_checker(profile):
    """check(subject, body, inputs) -> failures, for written DA drafts."""
    if not has_da_facts(profile):
        return lambda subject, body, inputs: ["no facts_da block in profile.yaml"]
    facts, terms = load_da_facts(profile), tech_terms(profile)
    others = [p.name for p in load_facts(profile).projects if facts.project(p.name) is None]
    cfg = profile.outreach["da"]
    return lambda subject, body, inputs: validate_da(subject, body, inputs, facts, terms, others,
                                                     int(cfg["min_words"]), int(cfg["max_words"]))


def _address(email: str):
    from applyflow.outreach import Address
    return Address(email=email, track=TRACK)


def da_draft(inputs, facts, written, terms: list[str], other_projects: list[str]) -> Draft:
    draft = da_template(inputs, facts, terms)
    if written is None:
        return draft
    failures = validate_da(written["subject"], written["body"], inputs, facts, terms, other_projects)
    if failures:
        draft.failures = failures
        return draft
    return replace(draft, subject=written["subject"], body=written["body"], source="claude", template_failures=[])


# ---------------------------------------------------------------------------
# Analyst openings
# ---------------------------------------------------------------------------

_ANALYST_TITLE = re.compile(
    r"\b(?:(?:data|business|product|bi|mis|marketing|growth|business intelligence|reporting|insights?|analytics|risk|credit|"
    r"operations|strategy|category|revenue|pricing|decision|web|customer|commercial|e-?commerce|supply chain|quantitative|"
    r"business data|product data|junior|jr\.?|associate|graduate|trainee)\s+(?:\w+\s+)?(?:analysts?|analytics)|"
    r"analysts?\s+(?:intern(?:ship)?|trainee|fresher)|(?:analytics|data analysis|business analysis|data analytics)\s+(?:intern(?:"
    r"ship)?|trainee|associate|executive|fresher)|intern(?:ship)?\s*[-–,(:]?\s*(?:\w+\s+)?(?:data|business|product)?\s*analy(?:st|tics|sis))\b",
    re.I)
_CORE_ANALYST = re.compile(r"\b(?:data|business|product|bi|mis|business intelligence|reporting|analytics|insights?)\b", re.I)
_SENIOR = re.compile(r"\b(?:senior|sr\.?|lead|leader|manager|managers?|head|principal|director|vp|staff|architect|specialist|"
                     r"iii?|iv|[23]|consultant|experienced|avp|assistant vice president|chief)\b", re.I)
_OTHER_ANALYST = re.compile(r"\b(?:security|soc|cyber\w*|system|systems|network|support|qa|quality|test|programmer|salesforce|sap|"
                            r"servicenow|legal|tax|investment|equity|financial reporting|accounts?|fraud investigation|kyc|aml|"
                            r"helpdesk|desktop|application|threat|malware|seo|sem|clinical|chemical)\b", re.I)
_TITLE_YEARS = re.compile(r"\b(\d{1,2})\s*(?:\+|[-–to ]+\s*\d{1,2})?\s*\+?\s*(?:years?|yrs?)\b", re.I)
_EXPERIENCE = re.compile(r"\b(\d{1,2})\s*(?:\+|plus|[-–]\s*\d{1,2}|to\s+\d{1,2})?\s*\+?\s*(?:years?|yrs?)\b[^.\n]{0,60}"
                         r"\b(?:experience|exp|work(?:ing)?|analy\w+|relevant|hands)|\bexperience\s*[:\-–]?\s*(?:of\s+)?(\d{1,2})\s*"
                         r"(?:\+|[-–]\s*\d{1,2}|to\s+\d{1,2})?\s*\+?\s*(?:years?|yrs?)", re.I)
_FRESHER = re.compile(r"\bintern(?:ship)?s?\b|\bfreshers?\b|\btrainee\b|\bnew[- ]grad\w*|\bgraduate\b|\bentry[- ]level\b|\bcampus\b|"
                      r"\b0\s*(?:[-–]|to)\s*[12]\s*(?:years?|yrs?)", re.I)


def analyst_title(title: str) -> str:
    """'' when the title is an analyst opening a fresher can apply for, else why not."""
    if not _ANALYST_TITLE.search(title):
        return "not an analyst title"
    if _OTHER_ANALYST.search(title):
        return "another kind of analyst"
    if _SENIOR.search(title):
        return "senior title"
    m = _TITLE_YEARS.search(title)
    if m and int(m.group(1)) > 0:
        return f"asks for {m.group(0)}"
    return ""


def years_required(text: str) -> int | None:
    """The smallest number of years a posting asks for; None when it states none."""
    found = [int(a or b) for a, b in _EXPERIENCE.findall(text or "")]
    return min(found) if found else None


def analyst_role(title: str, description: str = "", locations: list[str] = (), remote: bool | None = None,
                 india_company: bool = True) -> tuple[bool, str]:
    """Does an opening fit (intern, new grad or no stated experience; India or remote-India)? (fits, why)."""
    why = analyst_title(title)
    if why:
        return False, why
    fresher = bool(_FRESHER.search(f"{title}\n{description}"))
    years = years_required(description)
    if years is not None and years > 0 and not _FRESHER.search(title):
        return False, f"asks for {years}+ years"
    where = "; ".join(locations)
    if where and not _CITY.search(where):
        return False, f"not in India ({where[:60]})"
    if not where and not india_company:
        return False, "location not stated"
    return True, ("intern / new grad" if fresher else "no experience stated") + (f"; {where[:60]}" if where else
                                                                                "; location not stated (company in India)")


def _title_rank(title: str) -> tuple:
    return (0 if _FRESHER.search(title) else 1, 0 if re.search(r"\bdata\b", title, re.I) else
            1 if _CORE_ANALYST.search(title) else 2, len(title))


def careers_page_analyst_roles(text: str) -> tuple[list[str], int]:
    """(fitting analyst titles, analyst-like titles seen) on a careers page's text."""
    from applyflow.refill import clean_role_title
    fits, seen = [], 0
    for line in (clean_role_title(ln.strip()) for ln in (text or "").splitlines()):
        if not 6 <= len(line) <= 80 or len(line.split()) > 8 or line.endswith((".", "?", ":")) \
                or not re.match(r"[A-Z(]", line) or not _ANALYST_TITLE.search(line):
            continue
        if not re.search(r"\b(?:analysts?|intern(?:ship)?|trainee|associate|executive|fresher)\b", line, re.I):
            continue                              # "Data Analytics" heads a service or a department, not an opening
        if re.search(r"\b(?:careers?|hire|hiring|course|certification|training|become|how to|dashboard|solutions?|services?|"
                     r"platform|software|tool|report|our|your|for|with)\b", line, re.I):
            continue
        seen += 1
        if not analyst_title(line) and line not in fits:
            fits.append(line)
    return sorted(fits, key=_title_rank), seen


# What follows a real opening's title when no detail page is linked.
_LISTED = re.compile(r"\b(?:view (?:job|role|details)|apply|openings?|vacanc\w+|positions?|full[- ]time|internship|location|"
                     r"experience|freshers?|remote|hybrid|on-?site|job description)\b", re.I)


def analyst_role_match(client, website: str, careers_url: str = "", yc_slug: str = "") -> dict[str, str]:
    """{match, source, title, url, note}: an analyst opening on the company's YC jobs page, ATS board or careers page."""
    from applyflow.collectors import ATS_COLLECTORS
    from applyflow.detect import detect_board
    from applyflow.direct_apply import detail_links
    from applyflow.http import FetchError
    from applyflow.models import Company
    from applyflow.refill import YC_JOBS_URL, parse_yc_jobs_page, yc_posting_job
    from applyflow.text import html_to_text

    def visible(page: str) -> str:
        # an application form's drop-down lists positions, not openings
        return html_to_text(re.sub(r"<(script|style|select)\b.*?</\1\s*>", " ", page, flags=re.S | re.I))

    def best_job(jobs) -> tuple[object, str] | None:
        kept = []
        for j in jobs:
            ok, why = analyst_role(j.title, j.description or "", j.locations or [], j.remote, india_company=False)
            if ok:
                kept.append((j, why))
        return min(kept, key=lambda jw: _title_rank(jw[0].title)) if kept else None
    if yc_slug:
        try:
            company, postings = parse_yc_jobs_page(client.get_page(YC_JOBS_URL.format(slug=yc_slug)))
            hit = best_job([yc_posting_job(p, company) for p in postings])
            if hit:
                return {"match": "yes", "source": "yc_jobs", "title": hit[0].title, "url": hit[0].url, "note": hit[1]}
        except FetchError:
            pass
    try:
        board = detect_board(client, website, max_pages=3)
    except FetchError as exc:
        return {"match": "unknown", "source": "careers", "note": f"site unreachable ({exc})"}
    if board and board.supported:
        try:
            jobs = ATS_COLLECTORS[board.ats](client).fetch(Company(name="", ats=board.ats, slug=board.slug))
        except FetchError as exc:
            return {"match": "unknown", "source": "board", "note": f"{board.ats}:{board.slug} failed ({exc})"}
        hit = best_job(jobs)
        if hit:
            return {"match": "yes", "source": "board", "title": hit[0].title, "url": hit[0].url, "note": hit[1]}
        return {"match": "no", "source": "board", "url": board.found_on,
                "note": f"{board.ats}:{board.slug}: {len(jobs)} posting(s), no analyst role that fits"}
    url = careers_url or (board.found_on if board else "")
    if not url:
        return {"match": "unknown", "source": "careers", "note": "no careers page or board found"}
    try:
        page = client.get_page(url)
    except FetchError as exc:
        return {"match": "unknown", "source": "careers", "url": url, "note": f"careers page failed ({exc})"}
    text = visible(page)
    fits, seen = careers_page_analyst_roles(text)
    links = detail_links(page, url, fits) if fits else {}
    for title in fits[:3]:                        # a title's own page decides experience and location, when linked
        link, note = links.get(title, ""), "no detail page linked; no experience stated next to the title"
        at = text.lower().find(title.lower())
        ok, why = analyst_role(title, text[at:at + 350] if at >= 0 else "")
        if not ok:
            continue
        if not link and not _LISTED.search(text[at + len(title):at + len(title) + 200]):
            continue                              # a testimonial's job title ("Priya, Business Analyst"), not an opening
        if link:
            try:
                ok, note = analyst_role(title, visible(client.get_page(link)))
            except FetchError:
                ok = True
            if not ok:
                continue
        return {"match": "yes", "source": "careers", "title": title, "url": link or url, "note": note}
    return {"match": "no" if seen else "unknown", "source": "careers", "url": url,
            "note": f"careers page lists {seen} analyst title(s), none fit" if seen else "no analyst titles readable"}


def direct_apply_rows(items: list, roles: dict) -> list[dict]:
    """DA-fit companies to apply to by hand: large ones with no published hiring inbox, and any other company with an
    analyst opening but no usable address. Openings first, then DA fit."""
    rows, seen = [], set()
    for it in items:
        best = (roles.get(it.company_key) or [None])[0]
        role = dict(best) if best is not None and best["match"] == "yes" else {}
        if it.status in ("ready", "sent", "held", "duplicate") or it.domain in seen \
                or not (it.status == "apply_only" or role):
            continue
        seen.add(it.domain)
        rows.append({"company": it.company, "sector": SECTOR_LABELS.get(it.sector, it.sector), "da_score": it.da_score,
                     "team_size": it.team_size or "", "role_title": role.get("title", ""),
                     "link": role.get("url") or it.inputs.website or f"https://{it.domain}",
                     "note": role.get("note", "") or "large company, no hiring inbox published: use its careers page"})
    return sorted(rows, key=lambda r: (not r["role_title"], -r["da_score"], r["company"]))
