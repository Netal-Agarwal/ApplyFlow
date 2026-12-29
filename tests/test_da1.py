"""Phase DA-1: the data-analyst track - da_fit, the re-contact policy, the DA email and its validator, analyst openings,
and how the two tracks live side by side (batches, sent records, follow-ups)."""

import json
import tempfile
import unittest
from datetime import date
from pathlib import Path
from types import SimpleNamespace

from applyflow import da
from applyflow.da import (CompanyHistory, analyst_role, analyst_role_match, analyst_title, build_da_items,
                          careers_page_analyst_roles, da_fit, da_group, recontact_policy, score_all)
from applyflow.da_drafting import (choose_da_projects, compose_da, da_subject, da_template, load_da_facts, validate_da)
from applyflow.drafting import DraftInputs, split_body, tech_terms, word_count
from applyflow.followups import build_followup, validate_followup
from applyflow.manual import batch_rows, daily, followup_checklist, write_batch_md
from applyflow.outreach import (all_items, build_items, find_sent_target, import_written, make_queue, mark_batch_sent,
                                mark_bounced, mark_replied, mark_sent)
from applyflow.pool import Scored
from applyflow.sources import PoolCompany
from applyflow.store import Store, track_of
from tests.helpers import FakeClient
from tests.test_drafting import contact
from tests.test_sending_3 import Env

DAY = date(2026, 12, 30)
OPENING = ("Acme sits between small sellers and many low-value orders, so knowing which cohorts come back, and what "
           "stops the rest, probably shapes most of its pricing calls.")


def fit(company="Acme", **kw):
    kw.setdefault("team_size", 80)
    return da_fit(f"pool:{company.lower()}.example", company, **kw)


class DaFitTests(unittest.TestCase):
    def test_strong_sectors(self):
        for text, sector in [("Online store for fresh groceries, delivered in 10 minutes", "ecommerce"),
                             ("A marketplace for used cars", "marketplace"), ("Digital lending and payments", "fintech"),
                             ("Edtech app for K-12 students", "edtech"), ("Telemedicine and diagnostics app", "healthtech"),
                             ("Last-mile logistics and freight", "logistics"), ("Hotel and flight booking", "travel"),
                             ("Marketing automation and customer engagement", "martech"),
                             ("Data analytics consulting and decision sciences", "analytics"),
                             ("Market research and consumer insights", "market_research"),
                             ("Fantasy sports and casual gaming", "consumer")]:
            f = fit(description=text)
            self.assertEqual((f.level, f.sector), ("strong", sector), (text, f.reasons))
            self.assertTrue(any(r.startswith("+60 strong-fit sector") for r in f.reasons))

    def test_saas_needs_a_data_signal_to_be_strong(self):
        self.assertEqual(fit(description="SaaS for HR teams, payroll and HRMS", team_size=None).level, "medium")
        self.assertEqual(fit(description="SaaS for HR teams with dashboards and reporting on attrition metrics").level, "strong")

    def test_weak_kinds(self):
        for text, word in [("Semiconductor chip design and embedded hardware", "deep-tech"),
                           ("Drug discovery biotech", "deep-tech"), ("Solar energy storage and batteries", "deep-tech"),
                           ("Mobile app development company offering web development services", "agency"),
                           ("Open-source developer platform for kubernetes observability", "developer"), ("", "nothing on record")]:
            f = fit(description=text)
            self.assertEqual(f.level, "weak", (text, f.reasons))
            self.assertIn(word, " ".join(f.reasons))

    def test_an_agency_counts_only_when_it_sells_analytics(self):
        plain = fit(description="Custom software development services", source_sector="consultancy")
        seller = fit(description="Custom software development services and data analytics services", source_sector="consultancy")
        self.assertEqual((plain.level, seller.level, seller.sector), ("weak", "strong", "analytics"))

    def test_size_rules(self):
        self.assertEqual(fit(description="D2C skincare brand", team_size=12).level, "weak")
        self.assertIn("under ~20", " ".join(fit(description="D2C skincare brand", team_size=12).reasons))
        self.assertFalse(fit(description="D2C skincare brand", team_size=300).large)
        self.assertTrue(fit(description="D2C skincare brand", team_size=301).large)
        self.assertTrue(fit(description="D2C skincare brand", team_size=None, large_why="Series D").large)
        self.assertTrue(fit(description="D2C skincare brand", team_size=None, cfg={"large_companies": ["Acme"]}).large)

    def test_excluded(self):
        ok = dict(description="D2C skincare brand")
        self.assertEqual(fit(**ok, region="remote_global", locations="Berlin").level, "excluded")
        self.assertNotEqual(fit(**ok, region="remote_global", locations="Berlin; Bengaluru, India").level, "excluded")
        self.assertEqual(fit(**ok, never="acme").level, "excluded")
        self.assertEqual(fit(**ok, title="This domain is for sale").level, "excluded")
        self.assertEqual(fit(**ok, snippet="We have ceased operations.").level, "excluded")
        self.assertEqual(fit(**ok, cfg={"exclude": ["Acme"]}).level, "excluded")

    def test_reviewed_sector_and_reasons_everywhere(self):
        f = fit(description="Content platform for banking and insurance brands", cfg={"sectors": {"Acme": "martech"}})
        self.assertEqual(f.sector, "martech")
        for f in (f, fit(description=""), fit(description="Solar batteries"), fit(description="Digital lending app", role_title="Data Analyst")):
            self.assertTrue(f.reasons)
        self.assertIn("+15 open analyst role that fits: Data Analyst", f.reasons)


class PolicyTests(unittest.TestCase):
    def test_never_emailed_is_new(self):
        self.assertEqual(recontact_policy(CompanyHistory(), DAY).state, "new")

    def test_thirty_days_since_the_last_email_counting_followups(self):
        self.assertEqual(recontact_policy(CompanyHistory(emailed=["2026-11-30"]), DAY).state, "recontact")
        self.assertEqual(recontact_policy(CompanyHistory(emailed=["2026-12-01"]), DAY).state, "held")
        self.assertEqual(recontact_policy(CompanyHistory(emailed=["2026-10-22", "2026-12-10"]), DAY).state, "held")

    def test_replies(self):
        for outcome in ("interested", "needs_action", "declined", "auto_ack"):
            h = CompanyHistory(emailed=["2026-10-22"], replies=[(outcome, "")])
            self.assertEqual(recontact_policy(h, DAY).state, "held", outcome)
        warm = lambda d: CompanyHistory(emailed=["2026-10-22"], replies=[("declined_warm", d)])
        self.assertEqual(recontact_policy(warm("2026-12-30"), DAY).state, "recontact")
        self.assertEqual(recontact_policy(warm("2027-01-05"), DAY).state, "held")
        self.assertEqual(recontact_policy(warm(""), DAY).state, "held")

    def test_dead_address_and_unrecorded_batch(self):
        self.assertEqual(recontact_policy(CompanyHistory(emailed=["2026-10-22"], dead={"a@x.example"}), DAY).state, "held")
        self.assertEqual(recontact_policy(CompanyHistory(unresolved=["the 2026-11-04 batch"]), DAY).state, "held")


class DaFormatTests(Env):
    def setUp(self):
        super().setUp()
        self.facts = load_da_facts(self.profile)
        self.terms = tech_terms(self.profile)

    def inputs(self, sector="ecommerce", **kw):
        kw.setdefault("to_email", "careers@acme.example")
        kw.setdefault("contact_group", "hiring_inbox")
        return DraftInputs(target_id="da-acme", company_key="pool:acme", company="Acme", kind=kw.pop("kind", "general_outreach"),
                           sector=sector, rules="da", **kw)

    def check(self, body, i=None, subject=None):
        i = i or self.inputs()
        return validate_da(subject or da_subject(i, self.facts), body, i, self.facts, self.terms, ["CareerForge AI", "Serverless FileFinder"])

    def body(self, i=None, **kw):
        return compose_da(i or self.inputs(), self.facts, OPENING, **kw)

    def test_composed_drafts_pass_in_every_sector(self):
        from applyflow.da_drafting import SECTOR_PROJECTS
        for sector in SECTOR_PROJECTS:
            for i in (self.inputs(sector), self.inputs(sector, kind="role", role_title="Data Analyst Intern"),
                      self.inputs(sector, to_email="ravi@acme.example", contact_name="Ravi Rao", contact_group="founder")):
                body = self.body(i)
                self.assertEqual(self.check(body, i), [], (sector, body))
                self.assertTrue(110 <= word_count(split_body(body)[1]) <= 140)
                self.assertTrue("My resume is attached." in body and "Resume:" not in body)

    def test_subjects(self):
        self.assertEqual(da_subject(self.inputs(), self.facts), "Data analyst internship (Jan 2027) at Acme")
        role = self.inputs(kind="role", role_title="Data Analyst Intern")
        self.assertEqual(da_subject(role, self.facts), f"Data Analyst Intern – {self.facts.name}, B.Tech CS (Example University, 2027)")
        self.assertIn("subject must be", self.check(self.body(), subject="Hello")[0])

    def test_projects_follow_the_sector(self):
        lead = lambda s: choose_da_projects(self.inputs(s), self.facts)[0].name
        self.assertEqual(lead("ecommerce"), "Shop Retention Analysis")
        self.assertEqual(lead("fintech"), "Email Campaign Test")
        self.assertEqual(lead("legal_docs"), "Case Law Search")
        legal = self.body(self.inputs("legal_docs"))
        self.assertTrue(any("only for legal" in f for f in self.check(legal)))         # sent to an e-commerce company

    def fails(self, body, needle):
        found = self.check(body)
        self.assertTrue(any(needle in f for f in found), (needle, found))

    def test_each_rule_fails_on_its_own(self):
        b = self.body()
        self.assertEqual(self.check(b), [])
        self.fails(b.replace("10,000 orders", "many orders"), "0 figures")
        self.fails(b.replace("10,000 orders", "10,000 orders (3.5%)"), "2 figures")
        self.fails(b.replace("from a public", "from an"), "say the data is public")
        self.fails(b.replace("My resume is attached.", ""), "must say")
        self.fails(b.replace("My resume", "Is that fine? My resume"), "exactly one question")
        self.fails(b.replace("six-month", "short"), "availability")
        self.fails(b.replace("product analyst", "other"), "business / product analyst")
        self.fails(b.replace("Best regards,", "Best regards,\nResume: https://drive.google.com/x"), "resume link")
        self.fails(b.replace("Acme sits", "It sits").replace("cohorts", "people"), "observation naming Acme")
        self.fails(b.replace("shapes most", "shapes and optimizes most"), "American spelling")
        self.fails(b.replace("pricing calls", "innovative pricing calls"), "buzzword")
        self.fails(b.replace("pricing calls.", "pricing calls. I use Tableau daily."), "'tableau', which isn't in facts_da")
        self.fails(b.replace("pricing calls.", "pricing calls. I led 45 people."), "number '45'")
        self.fails(b.replace("pricing calls.", "pricing calls. I built VigilMCP."), "VigilMCP")
        self.fails(b.replace("pricing calls.", "pricing calls. I built Serverless FileFinder."), "Serverless FileFinder")
        self.fails(b.replace("pricing calls.", "pricing calls, as my earlier email said."), "earlier email")
        self.fails(b.replace("graduating in May 2027", "in my last year"), "graduating in May 2027")
        for progress in ("so far", "currently", "and I'm working on more", "and I'm checking whether it lasts"):
            self.fails(b.replace("who comes back.", f"who comes back, {progress}."), "progress wording")
        for claim in ("I completed", "I finished", "I launched"):
            self.fails(b.replace("I ran a retention", f"{claim} a retention"), "completed / finished / launched")
        for verb in ("I analysed", "I built", "I did"):                  # past-tense findings are fine
            self.assertEqual(self.check(b.replace("I ran a retention", f"{verb} a retention")), [], verb)

    def test_the_ab_test_gives_its_whole_result(self):
        i = self.inputs("fintech")
        b = self.body(i)
        self.assertEqual(self.check(b, i), [])
        found = lambda body: " | ".join(self.check(body, i))
        self.assertIn("95% CI", found(b.replace(" (95% CI $0.30–$0.70)", "")))
        self.assertIn("did not hold up", found(b.replace("did not hold up on", "was clear on")))
        self.assertIn("say it did not hold up on the hold-out", found(b.replace("did not hold up on", "was clear on")))

    def test_an_ongoing_system_is_not_written_as_done(self):
        i = self.inputs("legal_docs")
        b = self.body(i)
        self.assertEqual(self.check(b, i), [])
        self.assertTrue(any("is ongoing" in f for f in self.check(b.replace("One of my projects turns", "I built a project that turns"), i)))
        self.fails(b.replace("pricing calls.", "pricing calls. " + "We like data. " * 20), "words between greeting")

    def test_copying_the_companys_words_fails(self):
        i = self.inputs(one_liner="the easiest way for small sellers to reach every pin code in India")
        body = self.body(i).replace(OPENING, "Acme is the easiest way for small sellers to reach every pin code in India, "
                                             "so its data must be large.")
        self.assertTrue(any("own wording" in f for f in self.check(body, i)))

    def test_followup_of_a_da_email(self):
        body, _ = build_followup("da-acme", "Hi Acme team,", "Acme", "", self.body(), self.facts, track="da", variant=2)
        self.assertIn("data analyst internship", body)
        self.assertNotIn("backend", body)
        self.assertEqual(validate_followup("Re: x", body, "x", "Hi Acme team,", self.facts), [])


class AnalystRoleTests(unittest.TestCase):
    def test_titles(self):
        for t in ("Data Analyst", "Business Analyst Intern", "Product Analyst", "BI Analyst", "MIS Analyst", "Analytics Intern",
                  "Junior Data Analyst", "Data Analytics Intern"):
            self.assertEqual(analyst_title(t), "", t)
        for t in ("Senior Data Analyst", "Lead Business Analyst", "Data Analyst II", "Security Analyst", "Backend Engineer",
                  "Data Analyst (3-5 years)", "Business Analyst Manager", "QA Analyst"):
            self.assertTrue(analyst_title(t), t)

    def test_experience_and_location(self):
        ok = lambda *a, **k: analyst_role(*a, **k)[0]
        self.assertTrue(ok("Data Analyst", "SQL and dashboards", ["Bengaluru, India"]))
        self.assertTrue(ok("Data Analyst Intern", "2 years of experience preferred", ["Pune"]))
        self.assertTrue(ok("Data Analyst", "0-2 years of experience", ["Remote - India"]))
        self.assertFalse(ok("Data Analyst", "2+ years of experience in SQL", ["Pune"]))
        self.assertFalse(ok("Data Analyst", "", ["New York"]))
        self.assertFalse(ok("Data Analyst", "", [], india_company=False))

    def test_careers_page_titles(self):
        text = "Data Analytics\nData Analyst Intern\nSenior Data Analyst\nHire a Data Analyst\nBusiness Analyst\nOur analysts work hard."
        fits, seen = careers_page_analyst_roles(text)
        self.assertEqual(fits, ["Data Analyst Intern", "Business Analyst"])
        self.assertEqual(seen, 3)

    def test_careers_page_years_and_detail_page_decide(self):
        page = lambda body: f"<html><body>{body}</body></html>"
        site = {"https://a.example/careers": page("<h3>Data Analyst</h3><p>3+ years of experience in SQL</p>"),
                "https://a.example": page('<a href="/careers">Careers</a>')}
        res = analyst_role_match(FakeClient({}, site), "https://a.example", "https://a.example/careers")
        self.assertEqual(res["match"], "no")
        site["https://a.example/careers"] = page("<select><option>Data Analyst</option></select>")
        self.assertEqual(analyst_role_match(FakeClient({}, site), "https://a.example", "https://a.example/careers")["match"], "unknown")
        site["https://a.example/careers"] = page('<a href="/careers/da">Data Analyst</a>')
        site["https://a.example/careers/da"] = page("<p>Data Analyst. Freshers welcome. SQL.</p>")
        res = analyst_role_match(FakeClient({}, site), "https://a.example", "https://a.example/careers")
        self.assertEqual((res["match"], res["title"], res["url"]), ("yes", "Data Analyst", "https://a.example/careers/da"))

    def test_a_testimonial_is_not_an_opening(self):
        page = lambda body: f"<html><body>{body}</body></html>"
        url = "https://a.example/careers"
        said = {url: page("<p>I enjoy the work here.</p><p>Priya Rao</p><p>Business Analyst</p><p>Great place to learn.</p>")}
        self.assertNotEqual(analyst_role_match(FakeClient({}, said), "https://a.example", url)["match"], "yes")
        listed = {url: page("<p>Business Analyst</p><p>View Job</p>")}
        self.assertEqual(analyst_role_match(FakeClient({}, listed), "https://a.example", url)["title"], "Business Analyst")

    def test_direct_apply_rows(self):
        def item(name, status, score):
            return SimpleNamespace(company=name, status=status, domain=f"{name.lower()}.example", company_key=name,
                                   sector="fintech", da_score=score, team_size=None, inputs=SimpleNamespace(website=""))
        yes = {"match": "yes", "title": "Data Analyst", "url": "https://c.example/jobs/1", "note": ""}
        rows = da.direct_apply_rows([item("Big", "apply_only", 90), item("Ready", "ready", 95), item("Open", "no_contact", 70),
                                     item("None", "no_contact", 80)], {"Open": [yes], "Ready": [yes], "Big": [dict(yes, match="no")]})
        self.assertEqual([(r["company"], r["role_title"]) for r in rows], [("Open", "Data Analyst"), ("Big", "")])


def add(store, scored, dom, name, contacts=(), size=80, description="Online store for skincare, a D2C brand", kind="general_outreach",
        large=False):
    """A pool company that has been through the contact search."""
    from applyflow.contacts import ContactResult, Target
    from applyflow.scoring import APPLY_ONLY_HINT
    c = PoolCompany(key=f"pool:{dom}", name=name, website=f"https://{dom}", domain=dom, description=description, team_size=size,
                    locations="Bengaluru, India", sources=["funding:inc42"])
    scored.append(Scored(company=c, score=50, reasons=[], selected=True, rank=len(scored) + 1, why_selected=""))
    contacts = list(contacts)
    for k in contacts:
        k.proof = "company site"
    store.save_contact_result(ContactResult(
        target=Target(key=c.key, company=name, kind=kind, hint=APPLY_ONLY_HINT if large else "founder or CTO",
                      website=c.website, domain=dom, team_size=size),
        status="found" if contacts else "none", contacts=contacts, considered=contacts))


class TrackTests(Env):
    """Two tracks over one database."""

    def setUp(self):
        super().setUp()
        self.profile.outreach["track"] = "da"
        self.profile.outreach["require_written_draft"] = True
        self.store = s = Store(":memory:")
        self.scored = []
        inbox = lambda d: [contact(f"careers@{d}", "published_inbox", role="careers@ inbox")]
        add(s, self.scored, "old.example", "Oldshop", inbox("old.example"))
        add(s, self.scored, "newco.example", "Newshop", inbox("newco.example"))
        add(s, self.scored, "big.example", "Bigshop", [contact("asha@big.example", "verified", "Asha Rao", "HR Manager")], size=900, large=True)
        add(s, self.scored, "hrco.example", "Hrshop", [contact("ravi@hrco.example", "verified", "Ravi Rao", "Founder"),
                                                       contact("meena@hrco.example", "verified", "Meena Iyer", "Head of Analytics")], size=120)
        add(s, self.scored, "tiny.example", "Tinyshop", inbox("tiny.example"), size=8)
        add(s, self.scored, "agency.example", "Agencyco", inbox("agency.example"), description="Web development company, app development services")
        s.save_pool(self.scored)
        self.refit()

    def refit(self):
        self.store.save_da_targets(score_all(self.store, self.profile, DAY))

    def da(self, day=DAY):
        return {i.target_id: i for i in build_da_items(self.store, self.profile, build_items(self.store, self.profile), day=day)}

    def write(self, *tids):
        d = Path(tempfile.mkdtemp())
        facts = load_da_facts(self.profile)
        for tid in tids:
            i = self.da()[tid].inputs
            body = compose_da(i, facts, OPENING.replace("Acme", i.company))
            (d / f"{tid}.md").write_text(f"Subject: {da_subject(i, facts)}\n\nBody:\n{body}\n", encoding="utf-8")
        return import_written(self.store, self.profile, d)

    def test_items_have_their_own_ids_and_track(self):
        items = self.da()
        self.assertEqual(track_of("da-pool-newco-example"), "da")
        self.assertEqual({t for t in items}, {f"da-pool-{d}-example" for d in ("old", "newco", "big", "hrco")})
        self.assertTrue(all(i.track == "da" and i.draft.resume_action == "attach" and i.da_reasons for i in items.values()))
        self.assertEqual({i.track for i in build_items(self.store, self.profile)}, {"sde"})

    def test_contact_order_and_size_rules(self):
        items = self.da()
        self.assertEqual(items["da-pool-hrco-example"].address.email, "meena@hrco.example")     # analytics head, not the founder
        self.assertEqual(items["da-pool-hrco-example"].address.kind, "verified_person")
        self.assertEqual(items["da-pool-hrco-example"].backups, [])                             # 120 people: no founder
        self.assertEqual(items["da-pool-big-example"].status, "apply_only")                     # large: hiring inbox only
        self.assertEqual((da_group("Talent Acquisition Lead"), da_group("Head of Data"), da_group("CTO"), da_group("Sales Head")),
                         ("recruiting", "analytics", "founder", "other"))

    def test_batch_is_da_only_new_first_and_recontact_reads_as_first_contact(self):
        mark_sent(self.store, self.profile, "pool-old-example", date(2026, 10, 22))
        self.write("da-pool-old-example", "da-pool-newco-example", "da-pool-hrco-example")
        batch = make_queue(self.store, self.profile, DAY)
        self.assertEqual([i.target_id for i in batch.items],
                         ["da-pool-hrco-example", "da-pool-newco-example", "da-pool-old-example"])
        self.assertEqual([i.contact_state for i in batch.items], ["new", "new", "recontact"])
        self.assertEqual({r["track"] for r in self.store.queue(DAY.isoformat())}, {"da"})
        rows = batch_rows(self.store, self.profile, DAY.isoformat())
        self.assertEqual([r["problems"] for r in rows], [[], [], []])
        text = write_batch_md(rows, self.tmp / "b.md", DAY.isoformat(), "DA.pdf").read_text(encoding="utf-8")
        self.assertIn("Attach the DA resume to every email: `DA.pdf`", text)
        self.assertIn("recontact: last emailed 2026-10-22 (69 days ago), no reply", text)

    def test_policy_reads_the_whole_company_history(self):
        s, p = self.store, self.profile
        mark_sent(s, p, "pool-old-example", date(2026, 12, 10))
        self.assertEqual(self.da()["da-pool-old-example"].status, "held")
        mark_sent(s, p, "pool-newco-example", date(2026, 10, 22))
        mark_bounced(s, p, "pool-newco-example", date(2026, 10, 22), stop=True)
        it = self.da()["da-pool-newco-example"]
        self.assertEqual(it.status, "held")
        self.assertIn("bounced", it.status_note)

    def test_replied_and_excluded_are_never_picked(self):
        s, p = self.store, self.profile
        mark_sent(s, p, "pool-old-example", date(2026, 10, 22))
        mark_replied(s, p, "careers@old.example", "interested", date(2026, 10, 23))
        self.assertEqual(self.da()["da-pool-old-example"].status, "held")
        s.exclude_contact("careers@newco.example", "reviewed out")
        self.assertEqual(self.da()["da-pool-newco-example"].status, "unsendable")

    def test_an_unrecorded_earlier_batch_is_held(self):
        self.store.save_queue("2026-11-04", [("pool-old-example", "careers@old.example", 1)], keep=set())
        it = self.da()["da-pool-old-example"]
        self.assertEqual(it.status, "held")
        self.assertIn("2026-11-04 batch", it.status_note)

    def test_marking_a_da_batch_leaves_sde_records_alone(self):
        s, p = self.store, self.profile
        mark_sent(s, p, "pool-old-example", date(2026, 10, 22))
        self.write("da-pool-old-example", "da-pool-newco-example", "da-pool-hrco-example")
        make_queue(s, p, DAY)
        before = [tuple(e) for e in s.events()]
        self.assertEqual(len(mark_batch_sent(s, p, DAY)), 3)
        after = [tuple(e) for e in s.events()]
        self.assertEqual(after[:len(before)], before)
        self.assertEqual({e["track"] for e in s.events()[len(before):]}, {"da"})
        items = {i.target_id: i for i in all_items(s, p)}
        self.assertEqual((items["pool-old-example"].sent_date, items["da-pool-old-example"].sent_date), ("2026-10-22", "2026-12-30"))
        self.assertEqual(find_sent_target(list(items.values()), "careers@old.example").track, "da")       # the latest email

    def test_sde_followups_still_go_into_the_checklist_unless_a_da_email_is_queued(self):
        s, p = self.store, self.profile
        mark_sent(s, p, "pool-old-example", date(2026, 10, 22))
        mark_sent(s, p, "pool-newco-example", date(2026, 10, 22))
        due, _ = followup_checklist(s, p, DAY, 10)
        self.assertEqual({f.item.target_id for f in due}, {"pool-old-example", "pool-newco-example"})
        self.write("da-pool-old-example")
        make_queue(s, p, DAY)
        due, why = followup_checklist(s, p, DAY, 10)
        self.assertEqual([f.item.target_id for f in due], ["pool-newco-example"])
        self.assertEqual(why["a DA email to this company is queued or sent"], 1)
        s.set_state("followups:2026-11-04", json.dumps(["pool-newco-example"]))
        due, why = followup_checklist(s, p, DAY, 10)
        self.assertEqual(due, [])
        self.assertEqual(why["on the 2026-11-04 checklist, never marked sent or skipped"], 1)

    def test_cancelled_followups_are_neither_due_nor_marked_sent(self):
        s, p = self.store, self.profile
        mark_sent(s, p, "pool-old-example", date(2026, 10, 22))
        before = [tuple(e) for e in s.events()]
        self.assertEqual(len(followup_checklist(s, p, DAY, 10)[0]), 1)
        s.set_state("followups_cancelled:sde", "2026-12-29")
        due, why = followup_checklist(s, p, DAY, 10)
        self.assertEqual((due, why["SDE follow-ups cancelled"]), ([], 1))
        self.assertEqual([tuple(e) for e in s.events()], before)

    def test_daily_skipping_a_followup_frees_it(self):
        s, p = self.store, self.profile
        mark_sent(s, p, "pool-old-example", date(2026, 10, 22))
        s.set_state("followups:2026-12-29", json.dumps(["pool-old-example"]))
        res = daily(s, p, date(2026, 12, 29), DAY, skip_followups=("pool-old-example",), out_dir=self.tmp, backup_dir=self.tmp)
        self.assertEqual([f.item.target_id for f in res.followups], ["pool-old-example"])

    def test_a_da_role_match_makes_a_role_email_and_leaves_sde_matches_alone(self):
        self.store.save_role_match("pool:newco.example", "careers", "yes", title="Data Analyst Intern", url="https://newco.example/c",
                                   track="da")
        self.refit()
        it = self.da()["da-pool-newco-example"]
        self.assertEqual((it.kind, it.draft.subject.split(" –")[0]), ("role", "Data Analyst Intern"))
        self.assertEqual(self.store.role_matches(), {})
        sde = next(i for i in build_items(self.store, self.profile) if i.target_id == "pool-newco-example")
        self.assertEqual(sde.kind, "general_outreach")

    def test_lookup_targets(self):
        add(self.store, self.scored, "none.example", "Noshop")
        add(self.store, self.scored, "sent.example", "Sentshop", [contact("careers@sent.example", "published_inbox", role="careers@ inbox")])
        self.store.save_pool(self.scored)
        self.refit()
        mark_sent(self.store, self.profile, "pool-sent-example", date(2026, 10, 22))
        got = da.lookup_targets(self.store, self.profile, all_items(self.store, self.profile), DAY)
        self.assertEqual({t.key for t in got}, {"pool:none.example", "pool:big.example"})

    def test_sde_track_ignores_da_items(self):
        self.profile.outreach.update(track="sde", require_written_draft=False)
        batch = make_queue(self.store, self.profile, DAY)
        self.assertTrue(batch.items and all(i.track == "sde" for i in batch.items))


if __name__ == "__main__":
    unittest.main()
