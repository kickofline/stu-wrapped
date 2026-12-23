"""SQLite store for short-lived request state that must survive restarts and deploys:
Wrapped jobs (jobs.py), one-time "Open in Safari" handoff links (app.py), and the
iPhone app's connections and latest dining snapshots (dining.py) and its error reports
(reports.py)."""
import os
import sqlite3

DATA_DIR = os.path.join(os.path.dirname(__file__), "data")
DB_FILE = os.path.join(DATA_DIR, "state.db")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    job_id TEXT PRIMARY KEY,
    tag TEXT NOT NULL,
    status TEXT NOT NULL,          -- waiting, running, done, error
    step INTEGER NOT NULL,
    total_steps INTEGER NOT NULL,
    message TEXT NOT NULL,
    error TEXT,
    share_id TEXT,
    owner_hash TEXT,               -- sha256 of the starting browser's owner cookie
    created_at TEXT NOT NULL       -- local time, ISO seconds
);
CREATE INDEX IF NOT EXISTS jobs_tag_status ON jobs (tag, status);
CREATE INDEX IF NOT EXISTS jobs_created ON jobs (created_at);
CREATE TABLE IF NOT EXISTS handoffs (
    token TEXT PRIMARY KEY,
    tag TEXT NOT NULL,
    app TEXT NOT NULL,
    expires REAL NOT NULL          -- unix time
);
CREATE INDEX IF NOT EXISTS handoffs_expires ON handoffs (expires);
CREATE TABLE IF NOT EXISTS devices (
    token_hash TEXT PRIMARY KEY,   -- sha256 of the token the phone keeps
    tag TEXT NOT NULL,
    student TEXT,                  -- five-digit ID this phone may read; set by the first read if unproven
    owns_login INTEGER NOT NULL,   -- 1 when the inbox was made for the app
    created REAL NOT NULL          -- unix time
);
CREATE INDEX IF NOT EXISTS devices_tag ON devices (tag);
CREATE TABLE IF NOT EXISTS used_challenges (
    hash TEXT PRIMARY KEY,
    expires REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS dining (
    tag TEXT PRIMARY KEY,
    snapshot TEXT,                 -- latest dining.snapshot, JSON
    student TEXT,                  -- whose statement it came from
    updated REAL,
    attempted REAL NOT NULL,
    error TEXT
);
CREATE TABLE IF NOT EXISTS nightly (  -- the last nightly read of each saved login (nightly.py)
    tag TEXT PRIMARY KEY,
    night TEXT NOT NULL,           -- the evening it began, ISO date
    received_at TEXT NOT NULL,     -- which invite was read
    misses INTEGER NOT NULL        -- nights in a row with nothing to keep
);
CREATE TABLE IF NOT EXISTS app_reports (  -- INFO pages the iPhone app couldn't read (reports.py)
    page TEXT NOT NULL,
    problem TEXT NOT NULL,
    app TEXT NOT NULL,
    ios TEXT NOT NULL,
    layout TEXT NOT NULL,
    first_seen REAL NOT NULL,
    last_seen REAL NOT NULL,
    count INTEGER NOT NULL,
    PRIMARY KEY (page, problem, app, layout)
);
"""


def connect() -> sqlite3.Connection:
    """A connection in autocommit mode; callers open BEGIN IMMEDIATE for read-then-write."""
    os.makedirs(os.path.dirname(DB_FILE), exist_ok=True)
    con = sqlite3.connect(DB_FILE, timeout=10, isolation_level=None)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.executescript(_SCHEMA)
    return con
