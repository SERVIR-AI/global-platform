-- The store's seven tables, as the server made them before there were migrations, so a file
-- from then (IF NOT EXISTS) keeps its rows and only gains schema_migrations.

-- Evidence packs, groundedness reports and receipts: append-only.
CREATE TABLE IF NOT EXISTS packs (id TEXT PRIMARY KEY, created_at TEXT NOT NULL, body TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS reports (id TEXT PRIMARY KEY, created_at TEXT NOT NULL, body TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS receipts (id TEXT PRIMARY KEY, created_at TEXT NOT NULL, body TEXT NOT NULL);

-- Contributions change status under review; the columns are what the queue filters on.
CREATE TABLE IF NOT EXISTS contributions (id TEXT PRIMARY KEY, created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL, status TEXT NOT NULL, kind TEXT NOT NULL,
    contributor_id TEXT NOT NULL, body TEXT NOT NULL);

-- Who an account id is (contrib/people.py), shown to reviewers.
CREATE TABLE IF NOT EXISTS people (user_id TEXT PRIMARY KEY, email TEXT, name TEXT,
    source TEXT NOT NULL, updated_at TEXT NOT NULL);

-- Submissions prepared in the background (contrib/jobs.py); times are epoch seconds.
CREATE TABLE IF NOT EXISTS contribution_jobs (id TEXT PRIMARY KEY, owner_id TEXT NOT NULL,
    kind TEXT, lane TEXT NOT NULL, digest TEXT, state TEXT NOT NULL, step TEXT,
    created REAL NOT NULL, started REAL, finished REAL, beat REAL, instance TEXT,
    pid INTEGER, result TEXT);

-- The hourly cap's slots, one per submission in flight (contrib/staging.py `_caps`).
CREATE TABLE IF NOT EXISTS contribution_slots (id TEXT PRIMARY KEY, contributor_id TEXT NOT NULL,
    at TEXT NOT NULL);
