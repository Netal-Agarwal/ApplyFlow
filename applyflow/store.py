"""SQLite storage.

Step 1 uses the standard-library sqlite3 module behind this small interface, so
the pipeline has no database dependency to install. When the dashboard arrives
(FastAPI), this module is the one place that moves to SQLAlchemy.
"""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable

from applyflow.models import Company, DiscoveredCompany, Job, ScoreResult

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id              TEXT PRIMARY KEY,          -- "<source>:<external_id>"
    source          TEXT NOT NULL,
    external_id     TEXT NOT NULL,
    company         TEXT NOT NULL,
    board_key       TEXT,                      -- "<ats>:<slug>" or "hn:<story_id>"
    title           TEXT NOT NULL,
    url             TEXT,
    apply_url       TEXT,
    description     TEXT,
    locations       TEXT,                      -- JSON list
    remote          INTEGER,                   -- 1 / 0 / NULL
    employment_type TEXT,
    department      TEXT,
    posted_at       TEXT,
    emails          TEXT,                      -- JSON list
    board_size      INTEGER,
    team_size       INTEGER,
    poster          TEXT,                      -- HN username of the post's author
    first_seen      TEXT NOT NULL,
    last_seen       TEXT NOT NULL,
    active          INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_jobs_board ON jobs(board_key);
CREATE INDEX IF NOT EXISTS idx_jobs_active ON jobs(active);

CREATE TABLE IF NOT EXISTS scores (
    job_id           TEXT PRIMARY KEY REFERENCES jobs(id) ON DELETE CASCADE,
    accepted         INTEGER NOT NULL,
    score            INTEGER NOT NULL,
    tier             TEXT NOT NULL,
    family           TEXT,
    track            TEXT,
    location_class   TEXT,
    experience_years INTEGER,
    sponsorship      TEXT,
    action           TEXT,
    contact_hint     TEXT,
    lead_project     TEXT,
    matched_skills   TEXT,                      -- JSON list
    reasons          TEXT,                      -- JSON list
    merged_locations TEXT,                      -- JSON list: own + merged duplicates' locations
    scored_at        TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_scores_tier ON scores(tier);

CREATE TABLE IF NOT EXISTS companies (
    key           TEXT PRIMARY KEY,            -- e.g. "yc:razorpay"
    name          TEXT NOT NULL,
    website       TEXT,
    source        TEXT NOT NULL,               -- yc | hn | manual
    team_size     INTEGER,
    description   TEXT,
    locations     TEXT,
    batch         TEXT,
    ats           TEXT,                        -- supported ATS, unsupported one (e.g. keka), or ''
    slug          TEXT,
    board_status  TEXT NOT NULL,               -- found | unverified | unsupported | none | error
    detected_from TEXT,                        -- website | slug_guess
    status_reason TEXT,                        -- why the board was (not) verified
    checked_at    TEXT NOT NULL,
    added_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_companies_status ON companies(board_status);

CREATE TABLE IF NOT EXISTS contact_checks (
    company_key   TEXT PRIMARY KEY,            -- discovered key ("yc:slug") or "co:<name>"
    company       TEXT NOT NULL,
    kind          TEXT NOT NULL,               -- role | general_outreach
    domain        TEXT,
    domain_source TEXT,                        -- seeds.yaml | discovery | HN header | board
    team_size     INTEGER,
    roles         TEXT,                        -- JSON list of "Title (score)"
    best_score    INTEGER,
    hint          TEXT,                        -- who we looked for
    status        TEXT NOT NULL,               -- found | none | no_domain
    details       TEXT,                        -- JSON: every candidate, reasons, why the primary won
    checked_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS contacts (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    company_key   TEXT NOT NULL,
    company       TEXT,
    name          TEXT,
    role          TEXT,
    email         TEXT NOT NULL,
    confidence    TEXT NOT NULL,               -- verified | strong | guessed | fallback
    source        TEXT,                        -- posting | website | yc | github | pattern
    source_url    TEXT,
    found_at      TEXT NOT NULL,
    is_primary    INTEGER NOT NULL,
    rank          INTEGER NOT NULL,
    alternates    TEXT,                        -- JSON list: what to try if a guessed address bounces
    mx            TEXT,                        -- ok | unchecked (DNS lookup failed) | '' (not checked)
    proof         TEXT,                        -- 2c: company site | posting | manual | demoted: ... | ''
    evidence      TEXT                         -- 2f: JSON proof behind a sendable guess (person page, same-format address)
);
CREATE INDEX IF NOT EXISTS idx_contacts_company ON contacts(company_key);

CREATE TABLE IF NOT EXISTS mx_cache (
    domain        TEXT PRIMARY KEY,
    status        TEXT NOT NULL,               -- ok | no_mx
    checked_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS company_context (   -- Phase 2b: what personalization is built from
    company_key      TEXT PRIMARY KEY,
    website          TEXT,
    homepage_title   TEXT,
    meta_description TEXT,
    snippet          TEXT,                     -- first readable lines of the homepage
    status           TEXT NOT NULL,            -- ok | blocked (robots.txt) | failed
    note             TEXT,
    fetched_at       TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS manual_targets (    -- add-target
    key           TEXT PRIMARY KEY,            -- "manual:<name>"
    name          TEXT NOT NULL,
    website       TEXT,
    note          TEXT,
    email         TEXT,
    person_name   TEXT,
    person_role   TEXT,
    added_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS drafts (            -- the current draft per target (template or written)
    target_id      TEXT PRIMARY KEY,
    company_key    TEXT NOT NULL,
    company        TEXT,
    kind           TEXT,
    to_email       TEXT,
    contact_name   TEXT,
    contact_role   TEXT,
    confidence     TEXT,
    send_tier      INTEGER,
    status         TEXT,                       -- ready | sent | no_contact | apply_only | ...
    resume_action  TEXT,                       -- link | attach
    subject        TEXT,
    body           TEXT,
    source         TEXT,                       -- template | claude
    notes          TEXT,                       -- JSON: why a written draft was rejected
    updated_at     TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS written_drafts (    -- import-drafts: the text as written, validated on use
    target_id   TEXT PRIMARY KEY,
    subject     TEXT NOT NULL,
    body        TEXT NOT NULL,
    file        TEXT,
    imported_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS outreach_events (   -- sent / bounced history (never deleted)
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    target_id   TEXT NOT NULL,
    company_key TEXT,
    email       TEXT NOT NULL,
    event       TEXT NOT NULL,                 -- sent | bounced | stopped (bounced, no further addresses) | replied (2g)
    send_tier   INTEGER,                       -- the address's tier when sent (tier-3 gate)
    kind        TEXT,                          -- 2f: contact kind when sent (per-type bounce gate)
    event_date  TEXT NOT NULL,                 -- YYYY-MM-DD
    batch_date  TEXT,
    recorded_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_target ON outreach_events(target_id);

CREATE TABLE IF NOT EXISTS send_queue (
    batch_date  TEXT NOT NULL,
    position    INTEGER NOT NULL,
    target_id   TEXT NOT NULL,
    email       TEXT NOT NULL,
    send_tier   INTEGER,
    PRIMARY KEY (batch_date, target_id)
);

CREATE TABLE IF NOT EXISTS pool_companies (    -- Phase 2c: every company from every source, scored
    key           TEXT PRIMARY KEY,            -- yc:<slug> | pool:<domain>
    name          TEXT NOT NULL,
    website       TEXT,
    domain        TEXT,
    region        TEXT,                        -- india | remote_global
    sources       TEXT,                        -- JSON list: yc, portfolio:<id>, funding:<id>, list:<id>
    data          TEXT NOT NULL,               -- JSON: the merged PoolCompany (incl. funding rounds)
    score         INTEGER NOT NULL,            -- hiring likelihood, 0-100
    reasons       TEXT,                        -- JSON list, one per factor
    selected      INTEGER NOT NULL,
    rank          INTEGER,
    why_selected  TEXT,
    updated_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_pool_domain ON pool_companies(domain);

CREATE TABLE IF NOT EXISTS funding_lookups (   -- startup name -> website from its Inc42 profile ('' = none)
    name_key    TEXT PRIMARY KEY,
    website     TEXT,
    checked_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS draft_rules (       -- drafts held to an older rule set (already scheduled)
    target_id   TEXT PRIMARY KEY,
    rules       TEXT NOT NULL,                 -- "2b": rules from before Phase 2c; "2c": before the 2d format
    reason      TEXT,
    locked_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS role_matches (     -- Phase 2e: an open role that fits, per target and source
    company_key  TEXT NOT NULL,
    source       TEXT NOT NULL,                -- hn_archive | yc_jobs | careers | board | manual
    match        TEXT NOT NULL,                -- yes | no | unknown
    title        TEXT,
    url          TEXT,
    job_id       TEXT,                         -- jobs.id when the role is a stored posting
    location     TEXT,
    experience   TEXT,                         -- "Any (new grads ok)", "1+ years", ...
    salary       TEXT,
    new_grads_ok INTEGER,
    posted_at    TEXT,
    note         TEXT,                         -- why it matched, or why not
    checked_at   TEXT NOT NULL,
    PRIMARY KEY (company_key, source)
);

CREATE TABLE IF NOT EXISTS excluded_contacts ( -- 2e: addresses reviewed out (sales desk, mockup, wrong fit); survive re-lookups
    email       TEXT PRIMARY KEY,
    why         TEXT NOT NULL,
    excluded_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS da_targets (        -- DA-1: every pool / target company scored for analyst outreach
    company_key TEXT PRIMARY KEY,
    target_id   TEXT NOT NULL,                 -- "da-" + the company's SDE target id
    track       TEXT NOT NULL DEFAULT 'da',
    company     TEXT NOT NULL,
    display     TEXT,                          -- the name an email uses, when reviewed ('' = the stored one)
    domain      TEXT,
    level       TEXT NOT NULL,                 -- strong | medium | weak | excluded
    score       INTEGER NOT NULL,              -- da_fit, 0-100
    sector      TEXT,
    team_size   INTEGER,
    large       INTEGER NOT NULL DEFAULT 0,    -- over 300 people: published hiring inbox only
    reasons     TEXT NOT NULL,                 -- JSON list, one per decision
    updated_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS collection_runs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    board_key   TEXT NOT NULL,
    started_at  TEXT NOT NULL,
    ok          INTEGER NOT NULL,
    job_count   INTEGER,
    error       TEXT
);

CREATE TABLE IF NOT EXISTS gmail_messages (    -- Phase 3: every email of ours sent through (or found in) Gmail
    gmail_id    TEXT PRIMARY KEY,
    thread_id   TEXT NOT NULL,
    rfc_id      TEXT,                          -- the Message-ID header (In-Reply-To / References of a follow-up)
    target_id   TEXT NOT NULL,
    email       TEXT NOT NULL,
    row_type    TEXT NOT NULL,                 -- new | followup | retry
    subject     TEXT,
    sent_at     TEXT NOT NULL,                 -- ISO, UTC
    batch_date  TEXT,
    source      TEXT NOT NULL                  -- engine | reconcile (sent by hand, found in the Sent folder)
);
CREATE INDEX IF NOT EXISTS idx_gmail_target ON gmail_messages(target_id);
CREATE INDEX IF NOT EXISTS idx_gmail_thread ON gmail_messages(thread_id);

CREATE TABLE IF NOT EXISTS send_plan (         -- Phase 3: a working day's rows and their send state (idempotency)
    batch_date  TEXT NOT NULL,
    position    INTEGER NOT NULL,
    target_id   TEXT NOT NULL,
    email       TEXT NOT NULL,
    row_type    TEXT NOT NULL,                 -- new | followup | retry
    status      TEXT NOT NULL,                 -- planned | sending | sent | failed | dropped | deferred | held
    gmail_id    TEXT,
    thread_id   TEXT,
    sent_at     TEXT,
    error       TEXT,
    attempts    INTEGER NOT NULL DEFAULT 0,
    updated_at  TEXT NOT NULL,
    PRIMARY KEY (batch_date, target_id, row_type)
);

CREATE TABLE IF NOT EXISTS inbox_messages (    -- Phase 3: check-inbox, one row per message looked at
    gmail_id    TEXT PRIMARY KEY,
    thread_id   TEXT,
    received_at TEXT,                          -- ISO, UTC
    sender      TEXT,
    subject     TEXT,
    category    TEXT NOT NULL,                 -- hard_bounce | soft_bounce | bounce_unclear | auto_reply |
                                               -- human_reply | drive_request | other
    target_id   TEXT,
    email       TEXT,                          -- the address of ours it concerns (bounced / replied-to)
    detail      TEXT,                          -- status code, "human will respond", snippet ...
    applied     TEXT,                          -- what was recorded for it
    checked_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS brakes (            -- Phase 3: sending stopped (a day, or until gmail-login for auth)
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    day         TEXT NOT NULL,                 -- YYYY-MM-DD (IST)
    kind        TEXT NOT NULL,                 -- auth | abuse | bounces
    reason      TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    cleared_at  TEXT
);

CREATE TABLE IF NOT EXISTS plan_holds (        -- Phase 3: `hold <date>`: nothing is planned or sent that day
    day         TEXT PRIMARY KEY,
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS app_state (         -- Phase 3: last inbox check, last digest
    key         TEXT PRIMARY KEY,
    value       TEXT
);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def track_of(target_id: str) -> str:
    """DA-1: the track of a target id: DA targets are "da-<the company's SDE target id>"."""
    return "da" if target_id.startswith("da-") else "sde"


class Store:
    def __init__(self, path: Path | str):
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(path))
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        self.conn.executescript(SCHEMA)
        self._migrate()

    def _migrate(self) -> None:
        """Add columns introduced after a database was first created.

        Phase 2c: drafts already in a stored queue when the new greeting / subject rules arrived were
        scheduled in Gmail under the 2b rules, so they're locked to those (draft_rules), once."""
        if not self.conn.execute("SELECT 1 FROM draft_rules LIMIT 1").fetchone() and                 not self.conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'draft_rules_done'").fetchone():
            now = _now()
            for row in self.conn.execute("SELECT DISTINCT target_id, batch_date FROM send_queue").fetchall():
                self.conn.execute("INSERT OR IGNORE INTO draft_rules (target_id, rules, reason, locked_at) "
                                  "VALUES (?, '2b', ?, ?)", (row[0], f"queued for {row[1]} before Phase 2c", now))
            self.conn.execute("CREATE TABLE IF NOT EXISTS draft_rules_done (at TEXT)")
        # Phase 2d: targets already queued or sent when the two-project format arrived keep the 2c rules, once.
        if not self.conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'draft_rules_2d_done'").fetchone():
            now = _now()
            for row in self.conn.execute("SELECT target_id, 'queued' FROM send_queue UNION "
                                         "SELECT target_id, event FROM outreach_events").fetchall():
                self.conn.execute("INSERT OR IGNORE INTO draft_rules (target_id, rules, reason, locked_at) "
                                  "VALUES (?, '2c', ?, ?)", (row[0], f"{row[1]} before the 2d format", now))
            self.conn.execute("CREATE TABLE IF NOT EXISTS draft_rules_2d_done (at TEXT)")
        # Phase 2f: targets already queued or sent when the ongoing-project rule arrived keep their wording, once.
        if not self.conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'draft_rules_2f_done'").fetchone():
            now = _now()
            for row in self.conn.execute("SELECT target_id, 'queued' FROM send_queue UNION "
                                         "SELECT target_id, event FROM outreach_events").fetchall():
                self.conn.execute("INSERT OR IGNORE INTO draft_rules (target_id, rules, reason, locked_at) "
                                  "VALUES (?, '2e', ?, ?)", (row[0], f"{row[1]} before 2f", now))
            self.conn.execute("CREATE TABLE IF NOT EXISTS draft_rules_2f_done (at TEXT)")
        for table, column, decl in (("jobs", "team_size", "INTEGER"), ("scores", "contact_hint", "TEXT"),
                                     ("scores", "merged_locations", "TEXT"), ("companies", "detected_from", "TEXT"),
                                     ("companies", "status_reason", "TEXT"), ("contacts", "alternates", "TEXT"),
                                     ("contacts", "mx", "TEXT"), ("outreach_events", "send_tier", "INTEGER"),
                                     ("jobs", "poster", "TEXT"), ("contacts", "proof", "TEXT"),
                                     ("manual_targets", "role_seen", "TEXT"), ("contacts", "evidence", "TEXT"),
                                     ("outreach_events", "kind", "TEXT"), ("outreach_events", "outcome", "TEXT"),
                                     ("outreach_events", "recheck_date", "TEXT"), ("outreach_events", "note", "TEXT"),
                                     ("outreach_events", "keep_followup", "INTEGER"),
                                     # DA-1: everything stored before the DA track is SDE
                                     *((t, "track", "TEXT NOT NULL DEFAULT 'sde'") for t in
                                       ("contact_checks", "drafts", "written_drafts", "outreach_events", "send_queue",
                                        "role_matches"))):
            cols = {row[1] for row in self.conn.execute(f"PRAGMA table_info({table})")}
            if column not in cols:
                self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    # -- jobs ---------------------------------------------------------------

    def upsert_board(self, board_key: str, jobs: Iterable[Job]) -> dict[str, int]:
        """Save one board's current jobs; mark jobs no longer listed as inactive."""
        now = _now()
        jobs = list(jobs)
        seen_ids = []
        new = 0
        with self.conn:
            for job in jobs:
                seen_ids.append(job.id)
                exists = self.conn.execute("SELECT 1 FROM jobs WHERE id = ?", (job.id,)).fetchone()
                if not exists:
                    new += 1
                self.conn.execute(
                    """
                    INSERT INTO jobs (id, source, external_id, company, board_key, title, url, apply_url,
                                      description, locations, remote, employment_type, department, posted_at,
                                      emails, board_size, team_size, poster, first_seen, last_seen, active)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
                    ON CONFLICT(id) DO UPDATE SET
                        company=excluded.company, title=excluded.title, url=excluded.url,
                        apply_url=excluded.apply_url, description=excluded.description,
                        locations=excluded.locations, remote=excluded.remote,
                        employment_type=excluded.employment_type, department=excluded.department,
                        posted_at=excluded.posted_at, emails=excluded.emails,
                        board_size=excluded.board_size, board_key=excluded.board_key,
                        team_size=excluded.team_size, poster=excluded.poster,
                        last_seen=excluded.last_seen, active=1
                    """,
                    (
                        job.id, job.source, job.external_id, job.company, board_key, job.title, job.url,
                        job.apply_url, job.description, json.dumps(job.locations),
                        None if job.remote is None else int(job.remote), job.employment_type,
                        job.department, job.posted_at, json.dumps(job.emails), job.board_size,
                        job.team_size, job.poster, now, now,
                    ),
                )
            placeholders = ",".join("?" for _ in seen_ids) or "''"
            closed = self.conn.execute(
                f"UPDATE jobs SET active = 0 WHERE board_key = ? AND active = 1 AND id NOT IN ({placeholders})",
                (board_key, *seen_ids),
            ).rowcount
        return {"seen": len(jobs), "new": new, "closed": closed}

    def upsert_jobs(self, board_key: str, jobs: Iterable[Job]) -> int:
        """Save these jobs (2e archives, YC job pages) without closing the board's other jobs. Returns new ones."""
        new = 0
        now = _now()
        with self.conn:
            for job in jobs:
                if not self.conn.execute("SELECT 1 FROM jobs WHERE id = ?", (job.id,)).fetchone():
                    new += 1
                self.conn.execute(
                    "INSERT INTO jobs (id, source, external_id, company, board_key, title, url, apply_url, description, "
                    "locations, remote, employment_type, department, posted_at, emails, board_size, team_size, poster, "
                    "first_seen, last_seen, active) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1) "
                    "ON CONFLICT(id) DO UPDATE SET company=excluded.company, title=excluded.title, url=excluded.url, "
                    "description=excluded.description, locations=excluded.locations, remote=excluded.remote, "
                    "employment_type=excluded.employment_type, posted_at=excluded.posted_at, emails=excluded.emails, "
                    "team_size=excluded.team_size, poster=excluded.poster, last_seen=excluded.last_seen, active=1",
                    (job.id, job.source, job.external_id, job.company, board_key, job.title, job.url, job.apply_url,
                     job.description, json.dumps(job.locations), None if job.remote is None else int(job.remote),
                     job.employment_type, job.department, job.posted_at, json.dumps(job.emails), job.board_size,
                     job.team_size, job.poster, now, now))
        return new

    def log_run(self, board_key: str, ok: bool, job_count: int | None = None, error: str | None = None) -> None:
        with self.conn:
            self.conn.execute(
                "INSERT INTO collection_runs (board_key, started_at, ok, job_count, error) VALUES (?, ?, ?, ?, ?)",
                (board_key, _now(), int(ok), job_count, error),
            )

    @staticmethod
    def _row_to_job(row: sqlite3.Row) -> Job:
        return Job(
            source=row["source"],
            external_id=row["external_id"],
            company=row["company"],
            title=row["title"],
            url=row["url"] or "",
            apply_url=row["apply_url"] or "",
            description=row["description"] or "",
            locations=json.loads(row["locations"] or "[]"),
            remote=None if row["remote"] is None else bool(row["remote"]),
            employment_type=row["employment_type"] or "",
            department=row["department"] or "",
            posted_at=row["posted_at"] or "",
            emails=json.loads(row["emails"] or "[]"),
            board_size=row["board_size"],
            team_size=row["team_size"],
            poster=(row["poster"] if "poster" in row.keys() else "") or "",
        )

    def active_jobs(self) -> list[Job]:
        rows = self.conn.execute("SELECT * FROM jobs WHERE active = 1 ORDER BY company, title").fetchall()
        return [self._row_to_job(r) for r in rows]

    def get_job(self, job_id: str) -> Job | None:
        row = self.conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        return self._row_to_job(row) if row else None

    def find_jobs(self, needle: str) -> list[Job]:
        like = f"%{needle}%"
        rows = self.conn.execute(
            "SELECT * FROM jobs WHERE id LIKE ? OR title LIKE ? OR company LIKE ? ORDER BY company LIMIT 20",
            (like, like, like),
        ).fetchall()
        return [self._row_to_job(r) for r in rows]

    # -- scores -------------------------------------------------------------

    def save_scores(self, results: Iterable[ScoreResult]) -> None:
        now = _now()
        with self.conn:
            self.conn.execute("DELETE FROM scores")
            for r in results:
                self.conn.execute(
                    """
                    INSERT INTO scores (job_id, accepted, score, tier, family, track, location_class,
                                        experience_years, sponsorship, action, contact_hint, lead_project,
                                        matched_skills, reasons, merged_locations, scored_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        r.job_id, int(r.accepted), r.score, r.tier, r.family, r.track, r.location_class,
                        r.experience_years, r.sponsorship, r.action, r.contact_hint, r.lead_project,
                        json.dumps(r.matched_skills), json.dumps(r.reasons),
                        json.dumps(r.merged_locations), now,
                    ),
                )

    def ranked(self, tiers: tuple[str, ...] = ("A", "B")) -> list[sqlite3.Row]:
        placeholders = ",".join("?" for _ in tiers)
        return self.conn.execute(
            f"""
            SELECT j.*, s.score, s.tier, s.family, s.track, s.location_class, s.experience_years,
                   s.sponsorship, s.action, s.contact_hint, s.lead_project, s.matched_skills, s.reasons,
                   s.merged_locations
            FROM scores s JOIN jobs j ON j.id = s.job_id
            WHERE j.active = 1 AND s.tier IN ({placeholders})
            ORDER BY s.tier, s.score DESC, j.company, j.title          -- "A" < "B"
            """,
            tiers,
        ).fetchall()

    def get_score(self, job_id: str) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM scores WHERE job_id = ?", (job_id,)).fetchone()

    # -- discovered companies ----------------------------------------------------

    def upsert_discovered(self, c: DiscoveredCompany) -> None:
        now = _now()
        with self.conn:
            self.conn.execute(
                """
                INSERT INTO companies (key, name, website, source, team_size, description, locations, batch,
                                       ats, slug, board_status, detected_from, status_reason, checked_at, added_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    name=excluded.name, website=excluded.website, team_size=excluded.team_size,
                    description=excluded.description, locations=excluded.locations, batch=excluded.batch,
                    ats=excluded.ats, slug=excluded.slug, board_status=excluded.board_status,
                    detected_from=excluded.detected_from, status_reason=excluded.status_reason,
                    checked_at=excluded.checked_at
                """,
                (c.key, c.name, c.website, c.source, c.team_size, c.description, c.locations, c.batch,
                 c.ats, c.slug, c.board_status, c.detected_from, c.status_reason, now, now),
            )

    def recently_checked(self, key: str, days: int) -> bool:
        row = self.conn.execute("SELECT checked_at, board_status FROM companies WHERE key = ?", (key,)).fetchone()
        if row is None or row["board_status"] == "error":
            return False
        checked = datetime.fromisoformat(row["checked_at"])
        return datetime.now(timezone.utc) - checked < timedelta(days=days)

    def discovered_boards(self, supported: tuple[str, ...]) -> list[Company]:
        placeholders = ",".join("?" for _ in supported)
        rows = self.conn.execute(
            f"SELECT * FROM companies WHERE board_status = 'found' AND ats IN ({placeholders}) ORDER BY name",
            supported,
        ).fetchall()
        return [Company(name=r["name"], ats=r["ats"], slug=r["slug"], team_size=r["team_size"],
                        website=r["website"] or "", source=r["source"]) for r in rows]

    def companies_with_board(self, statuses: tuple[str, ...] = ("found",)) -> list[DiscoveredCompany]:
        """Discovered companies with a supported board in one of these statuses."""
        placeholders = ",".join("?" for _ in statuses)
        rows = self.conn.execute(f"SELECT * FROM companies WHERE board_status IN ({placeholders}) AND slug != '' "
                                 "ORDER BY name", statuses).fetchall()
        return [DiscoveredCompany(
            key=r["key"], name=r["name"], website=r["website"] or "", source=r["source"], team_size=r["team_size"],
            description=r["description"] or "", locations=r["locations"] or "", batch=r["batch"] or "",
            ats=r["ats"] or "", slug=r["slug"] or "", board_status=r["board_status"],
            detected_from=r["detected_from"] or "", status_reason=r["status_reason"] or "") for r in rows]

    def set_board_status(self, c: DiscoveredCompany) -> None:
        """Record a re-check of a saved board without touching checked_at (discovery's own clock)."""
        with self.conn:
            self.conn.execute(
                "UPDATE companies SET board_status = ?, detected_from = ?, status_reason = ? WHERE key = ?",
                (c.board_status, c.detected_from, c.status_reason, c.key))

    def deactivate_board(self, board_key: str) -> int:
        """Stop showing a board's jobs (e.g. it turned out to be another company's board)."""
        with self.conn:
            return self.conn.execute(
                "UPDATE jobs SET active = 0 WHERE board_key = ? AND active = 1", (board_key,)).rowcount

    def companies_without_board(self) -> list[sqlite3.Row]:
        """Hiring companies whose board we can't read: candidates for direct outreach in Phase 2."""
        return self.conn.execute(
            "SELECT * FROM companies WHERE board_status IN ('unsupported', 'unverified', 'none') "
            "ORDER BY CASE WHEN lower(locations) LIKE '%india%' THEN 0 ELSE 1 END, "
            "COALESCE(team_size, 100000), name"
        ).fetchall()

    def discovery_counts(self) -> dict[str, int]:
        return dict(self.conn.execute(
            "SELECT board_status, COUNT(*) FROM companies GROUP BY board_status").fetchall())

    # -- contacts (Phase 2a) ---------------------------------------------------

    def save_contact_result(self, result) -> None:
        """Replace a company's contacts with this lookup's top 3 (primary first). 2g: people who replied to us
        (source 'reply') are kept."""
        t, now = result.target, _now()
        with self.conn:
            self.conn.execute("DELETE FROM contacts WHERE company_key = ? AND COALESCE(source, '') != 'reply'", (t.key,))
            for rank, c in enumerate(result.contacts):
                self.conn.execute(
                    "INSERT INTO contacts (company_key, company, name, role, email, confidence, source, source_url, "
                    "found_at, is_primary, rank, alternates, mx, proof, evidence) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (t.key, t.company, c.name, c.role, c.email, c.confidence, c.source, c.source_url, now,
                     int(rank == 0), rank, json.dumps(c.alternates), c.mx, getattr(c, "proof", ""),
                     json.dumps(c.evidence) if getattr(c, "evidence", None) else ""))
            if getattr(result, "context", None):          # homepage text read during the lookup (2b)
                self._write_context(t.key, result.context)
            from applyflow.contacts import result_to_json
            self.conn.execute(
                """
                INSERT INTO contact_checks (company_key, company, kind, domain, domain_source, team_size, roles,
                                            best_score, hint, status, details, checked_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(company_key) DO UPDATE SET
                    company=excluded.company, kind=excluded.kind, domain=excluded.domain,
                    domain_source=excluded.domain_source, team_size=excluded.team_size, roles=excluded.roles,
                    best_score=excluded.best_score, hint=excluded.hint, status=excluded.status,
                    details=excluded.details, checked_at=excluded.checked_at
                """,
                (t.key, t.company, t.kind, t.domain, t.domain_source, t.team_size, json.dumps(t.roles),
                 t.best_score, t.hint, result.status, json.dumps(result_to_json(result)), now))

    def get_mx(self, domain: str, days: int) -> str | None:
        """Cached MX status (ok | no_mx) if looked up within `days`."""
        row = self.conn.execute("SELECT status, checked_at FROM mx_cache WHERE domain = ?", (domain,)).fetchone()
        if row is None or datetime.now(timezone.utc) - datetime.fromisoformat(row["checked_at"]) >= timedelta(days=days):
            return None
        return row["status"]

    def save_mx(self, domain: str, status: str) -> None:
        with self.conn:
            self.conn.execute("INSERT INTO mx_cache (domain, status, checked_at) VALUES (?, ?, ?) "
                              "ON CONFLICT(domain) DO UPDATE SET status=excluded.status, checked_at=excluded.checked_at",
                              (domain, status, _now()))

    def contacts_checked_recently(self, company_key: str, days: int) -> bool:
        """Looked up within `days` (a missing domain doesn't count: that's cheap to retry)."""
        row = self.conn.execute("SELECT checked_at, status FROM contact_checks WHERE company_key = ?",
                                (company_key,)).fetchone()
        if row is None or row["status"] == "no_domain":
            return False
        return datetime.now(timezone.utc) - datetime.fromisoformat(row["checked_at"]) < timedelta(days=days)

    def contact_checks(self) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM contact_checks ORDER BY CASE kind WHEN 'role' THEN 0 ELSE 1 END, "
            "COALESCE(best_score, -1) DESC, company").fetchall()

    def contacts_for(self, company_key: str) -> list[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM contacts WHERE company_key = ? ORDER BY rank",
                                 (company_key,)).fetchall()

    def find_contact_checks(self, needle: str) -> list[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM contact_checks WHERE company LIKE ? OR company_key LIKE ? "
                                 "ORDER BY company", (f"%{needle}%", f"%{needle}%")).fetchall()

    def primary_contacts(self) -> list[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM contacts WHERE is_primary = 1").fetchall()

    def contact_counts(self) -> dict[str, int]:
        """Companies looked up, by their primary contact's confidence (or none / no_domain)."""
        counts: dict[str, int] = {}
        for row in self.conn.execute(
                "SELECT COALESCE(c.confidence, k.status) FROM contact_checks k "
                "LEFT JOIN contacts c ON c.company_key = k.company_key AND c.is_primary = 1"):
            counts[row[0]] = counts.get(row[0], 0) + 1
        return counts

    # -- outreach (Phase 2b) ---------------------------------------------------

    def save_context(self, company_key: str, ctx: dict[str, str]) -> None:
        with self.conn:
            self._write_context(company_key, ctx)

    def _write_context(self, company_key: str, ctx: dict[str, str]) -> None:
        self.conn.execute(
            "INSERT INTO company_context (company_key, website, homepage_title, meta_description, snippet, status, "
            "note, fetched_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(company_key) DO UPDATE SET "
            "website=excluded.website, homepage_title=excluded.homepage_title, "
            "meta_description=excluded.meta_description, snippet=excluded.snippet, status=excluded.status, "
            "note=excluded.note, fetched_at=excluded.fetched_at",
            (company_key, ctx.get("website", ""), ctx.get("title", ""), ctx.get("description", ""),
             ctx.get("snippet", ""), ctx.get("status", "ok"), ctx.get("note", ""), _now()))

    def get_context(self, company_key: str) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM company_context WHERE company_key = ?", (company_key,)).fetchone()

    def discovered_company(self, key: str) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM companies WHERE key = ?", (key,)).fetchone()

    def upsert_manual_target(self, key: str, name: str, website: str, note: str = "", email: str = "",
                             person_name: str = "", person_role: str = "", role_seen: str = "") -> None:
        with self.conn:
            self.conn.execute(
                "INSERT INTO manual_targets (key, name, website, note, email, person_name, person_role, added_at, "
                "role_seen) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(key) DO UPDATE SET name=excluded.name, "
                "website=excluded.website, note=excluded.note, email=excluded.email, "
                "person_name=excluded.person_name, person_role=excluded.person_role, role_seen=excluded.role_seen",
                (key, name, website, note, email.lower(), person_name, person_role, _now(), role_seen))

    def manual_targets(self) -> list[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM manual_targets ORDER BY name").fetchall()

    def get_manual_target(self, key: str) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM manual_targets WHERE key = ?", (key,)).fetchone()

    def save_drafts(self, items) -> None:
        """Replace the stored drafts with these outreach items' current drafts."""
        now = _now()
        with self.conn:
            self.conn.execute("DELETE FROM drafts")
            for it in items:
                d, i = it.draft, it.inputs
                self.conn.execute(
                    "INSERT INTO drafts (target_id, company_key, company, kind, to_email, contact_name, contact_role, "
                    "confidence, send_tier, status, resume_action, subject, body, source, notes, updated_at, track) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (it.target_id, it.company_key, i.company, i.kind, i.to_email, i.contact_name, i.contact_role,
                     i.confidence, it.send_tier, it.status, d.resume_action, d.subject, d.body, d.source,
                     json.dumps(d.failures), now, getattr(it, "track", "sde")))

    def drafts(self) -> list[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM drafts ORDER BY target_id").fetchall()

    def save_written(self, target_id: str, subject: str, body: str, file: str) -> None:
        with self.conn:
            self.conn.execute(
                "INSERT INTO written_drafts (target_id, subject, body, file, imported_at, track) VALUES (?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(target_id) DO UPDATE SET subject=excluded.subject, body=excluded.body, "
                "file=excluded.file, imported_at=excluded.imported_at", (target_id, subject, body, file, _now(),
                                                                          track_of(target_id)))

    def written_drafts(self) -> dict[str, sqlite3.Row]:
        return {r["target_id"]: r for r in self.conn.execute("SELECT * FROM written_drafts")}

    def add_event(self, target_id: str, company_key: str, email: str, event: str, event_date: str,
                  batch_date: str = "", send_tier: int | None = None, kind: str = "", outcome: str = "",
                  recheck_date: str = "", note: str = "", keep_followup: bool = False) -> None:
        with self.conn:
            self.conn.execute(
                "INSERT INTO outreach_events (target_id, company_key, email, event, event_date, batch_date, "
                "recorded_at, send_tier, kind, outcome, recheck_date, note, keep_followup, track) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (target_id, company_key, email.lower(), event, event_date, batch_date, _now(), send_tier, kind,
                 outcome, recheck_date, note, int(keep_followup), track_of(target_id)))

    def add_reply_contact(self, company_key: str, company: str, name: str, role: str, email: str,
                          source_url: str) -> None:
        """2g: a person who replied to us - a verified named person (source 'reply', proof 'reply'), kept across
        re-lookups. Never the primary: the target's next step is the recheck, not a new email."""
        with self.conn:
            self.conn.execute("DELETE FROM contacts WHERE company_key = ? AND email = ?", (company_key, email.lower()))
            self.conn.execute(
                "INSERT INTO contacts (company_key, company, name, role, email, confidence, source, source_url, "
                "found_at, is_primary, rank, alternates, mx, proof) VALUES (?, ?, ?, ?, ?, 'verified', 'reply', ?, ?, 0, "
                "90, '[]', 'ok', 'reply')", (company_key, company, name, role, email.lower(), source_url, _now()))

    def events(self) -> list[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM outreach_events ORDER BY event_date, id").fetchall()

    def first_sent_date(self) -> str | None:
        return self.conn.execute("SELECT MIN(event_date) FROM outreach_events WHERE event = 'sent'").fetchone()[0]

    def send_history(self, upto: str | None = None) -> dict[str, object]:
        """Totals the tier-3 gate needs, counting events dated up to `upto` (YYYY-MM-DD) when given."""
        cond, args = ("AND event_date <= ?", (upto,)) if upto else ("", ())
        row = self.conn.execute(
            "SELECT MIN(CASE WHEN event = 'sent' THEN event_date END), SUM(event = 'sent'), SUM(event = 'bounced'), "
            "MIN(CASE WHEN event = 'sent' AND send_tier = 3 THEN event_date END) "
            f"FROM outreach_events WHERE 1 = 1 {cond}", args).fetchone()
        return {"first_sent": row[0], "sent": row[1] or 0, "bounced": row[2] or 0, "tier3_first_sent": row[3]}

    def save_queue(self, batch_date: str, rows: list[tuple[str, str, int | None]], keep: set[str]) -> None:
        """Replace a day's queue with rows of (target_id, email, tier), keeping entries in `keep` (already sent)."""
        with self.conn:
            kept = [r for r in self.queue(batch_date) if r["target_id"] in keep]
            self.conn.execute("DELETE FROM send_queue WHERE batch_date = ?", (batch_date,))
            ordered = [(r["target_id"], r["email"], r["send_tier"]) for r in kept]
            ordered += [r for r in rows if r[0] not in {k[0] for k in ordered}]
            for pos, (target_id, email, tier) in enumerate(ordered, start=1):
                self.conn.execute("INSERT INTO send_queue (batch_date, position, target_id, email, send_tier, track) "
                                  "VALUES (?, ?, ?, ?, ?, ?)", (batch_date, pos, target_id, email, tier,
                                                                track_of(target_id)))

    def queue(self, batch_date: str) -> list[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM send_queue WHERE batch_date = ? ORDER BY position",
                                 (batch_date,)).fetchall()

    def draft_rules(self) -> dict[str, str]:
        return {r["target_id"]: r["rules"] for r in self.conn.execute("SELECT * FROM draft_rules")}

    def remove_from_queue(self, batch_date: str, target_id: str) -> None:
        with self.conn:
            self.conn.execute("DELETE FROM send_queue WHERE batch_date = ? AND target_id = ?", (batch_date, target_id))

    # -- Phase 3: Gmail sending engine -------------------------------------------------

    def save_gmail_message(self, gmail_id: str, thread_id: str, target_id: str, email: str, row_type: str,
                           subject: str, sent_at: str, batch_date: str = "", source: str = "engine",
                           rfc_id: str = "") -> None:
        with self.conn:
            self.conn.execute(
                "INSERT INTO gmail_messages (gmail_id, thread_id, rfc_id, target_id, email, row_type, subject, sent_at, "
                "batch_date, source) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(gmail_id) DO UPDATE SET "
                "rfc_id = COALESCE(NULLIF(excluded.rfc_id, ''), gmail_messages.rfc_id)",
                (gmail_id, thread_id, rfc_id, target_id, email.lower(), row_type, subject, sent_at, batch_date, source))

    def set_message_rfc_id(self, gmail_id: str, rfc_id: str) -> None:
        with self.conn:
            self.conn.execute("UPDATE gmail_messages SET rfc_id = ? WHERE gmail_id = ?", (rfc_id, gmail_id))

    def gmail_messages(self, target_id: str | None = None) -> list[sqlite3.Row]:
        if target_id is None:
            return self.conn.execute("SELECT * FROM gmail_messages ORDER BY sent_at").fetchall()
        return self.conn.execute("SELECT * FROM gmail_messages WHERE target_id = ? ORDER BY sent_at",
                                 (target_id,)).fetchall()

    def save_plan(self, batch_date: str, rows: list[tuple[str, str, str]]) -> None:
        """Replace a day's not-yet-sent plan rows with rows of (target_id, email, row_type). Rows already sent,
        sending (an interrupted send, resolved by `send`) or dropped in review are kept as they are."""
        now = _now()
        with self.conn:
            kept = self.conn.execute("SELECT target_id, row_type FROM send_plan WHERE batch_date = ? AND status IN "
                                     "('sent', 'sending', 'dropped')", (batch_date,)).fetchall()
            keep = {(r[0], r[1]) for r in kept}
            self.conn.execute("DELETE FROM send_plan WHERE batch_date = ? AND status NOT IN ('sent', 'sending', "
                              "'dropped')", (batch_date,))
            pos = len(keep)
            for target_id, email, row_type in rows:
                if (target_id, row_type) in keep:
                    continue
                pos += 1
                self.conn.execute("INSERT INTO send_plan (batch_date, position, target_id, email, row_type, status, "
                                  "updated_at) VALUES (?, ?, ?, ?, ?, 'planned', ?)",
                                  (batch_date, pos, target_id, email.lower(), row_type, now))

    def plan_rows(self, batch_date: str | None = None, status: str | None = None) -> list[sqlite3.Row]:
        cond, args = [], []
        if batch_date:
            cond.append("batch_date = ?")
            args.append(batch_date)
        if status:
            cond.append("status = ?")
            args.append(status)
        where = ("WHERE " + " AND ".join(cond)) if cond else ""
        return self.conn.execute(f"SELECT * FROM send_plan {where} ORDER BY batch_date, position", args).fetchall()

    def set_plan_status(self, batch_date: str, target_id: str, row_type: str, status: str, error: str = "",
                        gmail_id: str = "", thread_id: str = "", sent_at: str = "", attempt: bool = False) -> None:
        with self.conn:
            self.conn.execute(
                "UPDATE send_plan SET status = ?, error = ?, gmail_id = COALESCE(NULLIF(?, ''), gmail_id), "
                "thread_id = COALESCE(NULLIF(?, ''), thread_id), sent_at = COALESCE(NULLIF(?, ''), sent_at), "
                "attempts = attempts + ?, updated_at = ? WHERE batch_date = ? AND target_id = ? AND row_type = ?",
                (status, error, gmail_id, thread_id, sent_at, int(attempt), _now(), batch_date, target_id, row_type))

    def save_inbox_message(self, row: dict) -> None:
        with self.conn:
            self.conn.execute(
                "INSERT INTO inbox_messages (gmail_id, thread_id, received_at, sender, subject, category, target_id, "
                "email, detail, applied, checked_at) VALUES (:gmail_id, :thread_id, :received_at, :sender, :subject, "
                ":category, :target_id, :email, :detail, :applied, :checked_at) ON CONFLICT(gmail_id) DO NOTHING",
                {"checked_at": _now(), **row})

    def inbox_messages(self, since: str = "", category: str | None = None) -> list[sqlite3.Row]:
        cond, args = "WHERE received_at >= ?", [since]
        if category:
            cond += " AND category = ?"
            args.append(category)
        return self.conn.execute(f"SELECT * FROM inbox_messages {cond} ORDER BY received_at", args).fetchall()

    def seen_inbox_ids(self) -> set[str]:
        return {r[0] for r in self.conn.execute("SELECT gmail_id FROM inbox_messages")}

    def add_brake(self, day: str, kind: str, reason: str) -> None:
        with self.conn:
            if not self.conn.execute("SELECT 1 FROM brakes WHERE day = ? AND kind = ? AND cleared_at IS NULL",
                                     (day, kind)).fetchone():
                self.conn.execute("INSERT INTO brakes (day, kind, reason, created_at) VALUES (?, ?, ?, ?)",
                                  (day, kind, reason, _now()))

    def brakes(self, day: str | None = None) -> list[sqlite3.Row]:
        """Brakes in force: every uncleared auth brake, and the day's other ones."""
        return self.conn.execute("SELECT * FROM brakes WHERE cleared_at IS NULL AND (kind = 'auth' OR day = ?) "
                                 "ORDER BY id", (day or "",)).fetchall()

    def clear_brakes(self, kind: str) -> None:
        with self.conn:
            self.conn.execute("UPDATE brakes SET cleared_at = ? WHERE kind = ? AND cleared_at IS NULL", (_now(), kind))

    def set_hold(self, day: str, on: bool = True) -> None:
        with self.conn:
            if on:
                self.conn.execute("INSERT OR IGNORE INTO plan_holds (day, created_at) VALUES (?, ?)", (day, _now()))
            else:
                self.conn.execute("DELETE FROM plan_holds WHERE day = ?", (day,))

    def held_days(self) -> set[str]:
        return {r[0] for r in self.conn.execute("SELECT day FROM plan_holds")}

    def get_state(self, key: str, default: str = "") -> str:
        row = self.conn.execute("SELECT value FROM app_state WHERE key = ?", (key,)).fetchone()
        return row[0] if row and row[0] is not None else default

    def set_state(self, key: str, value: str) -> None:
        with self.conn:
            self.conn.execute("INSERT INTO app_state (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET "
                              "value = excluded.value", (key, value))

    # -- outreach pool (Phase 2c) ------------------------------------------------

    def save_pool(self, scored) -> None:
        """Replace the stored pool with these scored companies."""
        now = _now()
        with self.conn:
            self.conn.execute("DELETE FROM pool_companies")
            for s in scored:
                c = s.company
                self.conn.execute(
                    "INSERT INTO pool_companies (key, name, website, domain, region, sources, data, score, reasons, "
                    "selected, rank, why_selected, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(key) DO NOTHING",
                    (c.key, c.name, c.website, c.domain, c.region, json.dumps(c.sources), json.dumps(c.to_json()),
                     s.score, json.dumps(s.reasons), int(s.selected), s.rank, s.why_selected, now))

    def pool_rows(self, selected_only: bool = False) -> list[sqlite3.Row]:
        cond = "WHERE selected = 1" if selected_only else ""
        return self.conn.execute(f"SELECT * FROM pool_companies {cond} ORDER BY rank").fetchall()

    def pool_row(self, key: str) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM pool_companies WHERE key = ?", (key,)).fetchone()

    def pool_by_domain(self) -> dict[str, sqlite3.Row]:
        return {r["domain"]: r for r in self.conn.execute("SELECT * FROM pool_companies WHERE domain != ''")}

    def funding_lookups(self) -> dict[str, str]:
        return {r["name_key"]: r["website"] or "" for r in self.conn.execute("SELECT * FROM funding_lookups")}

    def save_funding_lookups(self, resolved: dict[str, str]) -> None:
        now = _now()
        with self.conn:
            for k, site in resolved.items():
                self.conn.execute("INSERT INTO funding_lookups (name_key, website, checked_at) VALUES (?, ?, ?) "
                                  "ON CONFLICT(name_key) DO NOTHING", (k, site, now))

    def protected_target_ids(self) -> set[str]:
        """2c.1: target ids that pool clean-ups never touch - queued on any day, sent / bounced, or held to
        an older draft rule set (already scheduled in Gmail)."""
        out: set[str] = set()
        for sql in ("SELECT target_id FROM send_queue", "SELECT target_id FROM outreach_events",
                    "SELECT target_id FROM draft_rules"):
            out.update(r[0] for r in self.conn.execute(sql))
        return out

    def site_texts(self) -> dict[str, str]:
        """company_key -> homepage title + meta description + snippet: the company's own words (2c.1)."""
        return {r["company_key"]: " ".join(x or "" for x in (r["homepage_title"], r["meta_description"], r["snippet"]))
                for r in self.conn.execute("SELECT * FROM company_context WHERE status = 'ok'")}

    def context_texts(self) -> dict[str, str]:
        """company_key -> homepage title + meta description (fetched context), for tech fit."""
        return {r["company_key"]: f"{r['homepage_title'] or ''} {r['meta_description'] or ''}"
                for r in self.conn.execute("SELECT * FROM company_context WHERE status = 'ok'")}

    def demote_contact(self, contact_id: int, why: str) -> None:
        """Source proof failed: the address is only a guess now (send tier 3)."""
        with self.conn:
            self.conn.execute("UPDATE contacts SET confidence = 'guessed', proof = ? WHERE id = ?",
                              (f"demoted: {why}", contact_id))

    def set_contact_evidence(self, contact_id: int, email: str, alternates: list[str], evidence: dict | None) -> None:
        """2f: record (or clear) the proof behind a guess; the address may move to the alternate the proof fits."""
        with self.conn:
            self.conn.execute("UPDATE contacts SET email = ?, alternates = ?, evidence = ? WHERE id = ?",
                              (email, json.dumps(alternates), json.dumps(evidence) if evidence else "", contact_id))

    def known_first_names(self) -> set[str]:
        """2f: the first names of every person ApplyFlow has seen (stored contacts, people named on sites and YC
        pages): a published 'rahul@' shows the first@ format only if 'rahul' is one of them."""
        from applyflow.contacts import NOT_NAMES, name_parts
        names = {name_parts(r[0])[0] for r in self.conn.execute("SELECT name FROM contacts WHERE name != ''")}
        for (details,) in self.conn.execute("SELECT details FROM contact_checks"):
            for p in json.loads(details or "{}").get("people", []):
                names.add(name_parts(p.get("name") or "")[0])
        return {n for n in names if len(n) >= 3 and n not in NOT_NAMES}

    def set_event_kind(self, event_id: int, kind: str) -> None:
        with self.conn:
            self.conn.execute("UPDATE outreach_events SET kind = ? WHERE id = ?", (kind, event_id))

    def set_contact_proof(self, contact_id: int, url: str, proof: str) -> None:
        with self.conn:
            self.conn.execute("UPDATE contacts SET source_url = ?, proof = ? WHERE id = ?", (url, proof, contact_id))

    # -- role matches (Phase 2e) ---------------------------------------------------

    def save_role_match(self, company_key: str, source: str, match: str, title: str = "", url: str = "",
                        job_id: str = "", location: str = "", experience: str = "", salary: str = "",
                        new_grads_ok: bool = False, posted_at: str = "", note: str = "", track: str = "sde") -> None:
        """DA-1: an analyst opening is stored with track 'da' under the source 'da:<source>'."""
        if track == "da" and not source.startswith("da:"):
            source = f"da:{source}"
        with self.conn:
            self.conn.execute(
                "INSERT INTO role_matches (company_key, source, match, title, url, job_id, location, experience, salary, "
                "new_grads_ok, posted_at, note, checked_at, track) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(company_key, source) DO UPDATE SET match=excluded.match, title=excluded.title, "
                "url=excluded.url, job_id=excluded.job_id, location=excluded.location, experience=excluded.experience, "
                "salary=excluded.salary, new_grads_ok=excluded.new_grads_ok, posted_at=excluded.posted_at, "
                "note=excluded.note, checked_at=excluded.checked_at",
                (company_key, source, match, title, url, job_id, location, experience, salary, int(new_grads_ok),
                 posted_at, note, _now(), track))

    def role_matches(self, track: str = "sde") -> dict[str, list[sqlite3.Row]]:
        """company_key -> its role matches, best first (yes before unknown before no; postings before pages)."""
        out: dict[str, list[sqlite3.Row]] = {}
        for r in self.conn.execute(
                "SELECT * FROM role_matches WHERE track = ? ORDER BY company_key, CASE match WHEN 'yes' THEN 0 WHEN 'unknown' THEN 1 "
                "ELSE 2 END, CASE source WHEN 'hn_archive' THEN 0 WHEN 'yc_jobs' THEN 1 WHEN 'manual' THEN 2 "
                "WHEN 'board' THEN 3 ELSE 4 END, posted_at DESC", (track,)):
            out.setdefault(r["company_key"], []).append(r)
        return out

    # -- DA track (DA-1) -------------------------------------------------------------

    def save_da_targets(self, fits) -> None:
        """Replace the DA fit of these companies (a reviewed display name is kept)."""
        now = _now()
        with self.conn:
            for f in fits:
                self.conn.execute(
                    "INSERT INTO da_targets (company_key, target_id, track, company, display, domain, level, score, sector, "
                    "team_size, large, reasons, updated_at) VALUES (?, ?, 'da', ?, '', ?, ?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(company_key) DO UPDATE SET company=excluded.company, domain=excluded.domain, "
                    "level=excluded.level, score=excluded.score, sector=excluded.sector, team_size=excluded.team_size, "
                    "large=excluded.large, reasons=excluded.reasons, updated_at=excluded.updated_at",
                    (f.key, f.target_id, f.company, f.domain, f.level, f.score, f.sector, f.team_size, int(f.large),
                     json.dumps(f.reasons, ensure_ascii=False), now))

    def da_targets(self, levels: tuple[str, ...] = ()) -> dict[str, sqlite3.Row]:
        cond = f"WHERE level IN ({','.join('?' for _ in levels)})" if levels else ""
        return {r["company_key"]: r for r in self.conn.execute(
            f"SELECT * FROM da_targets {cond} ORDER BY score DESC, company", levels)}

    def set_da_display(self, company_key: str, display: str) -> None:
        with self.conn:
            self.conn.execute("UPDATE da_targets SET display = ? WHERE company_key = ?", (display, company_key))

    def exclude_contact(self, email: str, why: str) -> None:
        with self.conn:
            self.conn.execute("INSERT INTO excluded_contacts (email, why, excluded_at) VALUES (?, ?, ?) "
                              "ON CONFLICT(email) DO UPDATE SET why=excluded.why", (email.lower(), why, _now()))

    def excluded_contacts(self) -> dict[str, str]:
        return {r["email"]: r["why"] for r in self.conn.execute("SELECT * FROM excluded_contacts")}

    def role_rows(self) -> list[sqlite3.Row]:
        """Openings that make a role target: tier A/B, plus 2e postings (HN archive, YC job pages) that passed the
        title / role-family / location filters even when their score is below B (tier 'skip', never 'rejected')."""
        rows = list(self.ranked(("A", "B")))
        seen = {r["id"] for r in rows}
        rows += [r for r in self.conn.execute(
            "SELECT j.*, s.score, s.tier, s.family, s.track, s.location_class, s.experience_years, s.sponsorship, "
            "s.action, s.contact_hint, s.lead_project, s.matched_skills, s.reasons, s.merged_locations "
            "FROM role_matches m JOIN jobs j ON j.id = m.job_id JOIN scores s ON s.job_id = j.id "
            "WHERE m.match = 'yes' AND m.track = 'sde' AND j.active = 1 AND s.tier = 'skip' ORDER BY s.score DESC, j.company")
            if r["id"] not in seen]
        return rows

    def _reject_reason_counts(self, limit: int = 8) -> list[tuple[str, int]]:
        """Group rejection reasons into broad categories ("asks for N+ years" -> one bucket)."""
        counts: dict[str, int] = {}
        rows = self.conn.execute(
            "SELECT s.reasons FROM scores s JOIN jobs j ON j.id = s.job_id "
            "WHERE j.active = 1 AND s.tier = 'rejected'"
        ).fetchall()
        for (reasons,) in rows:
            first = (json.loads(reasons) or ["unknown"])[0]
            category = re.sub(r"\s*\(.*$", "", first)          # drop "(location text)"
            category = re.sub(r"'[^']*'", "'…'", category)       # drop the specific term
            category = re.sub(r"\d+", "N", category)
            counts[category] = counts.get(category, 0) + 1
        return sorted(counts.items(), key=lambda kv: -kv[1])[:limit]

    def stats(self) -> dict[str, object]:
        c = self.conn
        return {
            "active_jobs": c.execute("SELECT COUNT(*) FROM jobs WHERE active = 1").fetchone()[0],
            "by_source": dict(c.execute(
                "SELECT source, COUNT(*) FROM jobs WHERE active = 1 GROUP BY source").fetchall()),
            "by_tier": dict(c.execute(
                "SELECT s.tier, COUNT(*) FROM scores s JOIN jobs j ON j.id = s.job_id "
                "WHERE j.active = 1 GROUP BY s.tier").fetchall()),
            "top_reject_reasons": self._reject_reason_counts(),
            "discovered": self.discovery_counts(),
            "contacts": self.contact_counts(),
            "failed_boards": [
                (r[0], r[1]) for r in c.execute(
                    "SELECT board_key, error FROM collection_runs r WHERE ok = 0 AND started_at = "
                    "(SELECT MAX(started_at) FROM collection_runs WHERE board_key = r.board_key)"
                ).fetchall()
            ],
        }
