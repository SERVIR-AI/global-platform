-- The store's seven tables. Bodies stay text, so a record comes back byte for byte; the text
-- columns the store sorts or compares use the C collation, SQLite's byte order; job times are
-- 8-byte floats.

-- Evidence packs, groundedness reports and receipts: append-only.
CREATE TABLE packs (id TEXT PRIMARY KEY, created_at TEXT COLLATE "C" NOT NULL, body TEXT NOT NULL);
CREATE TABLE reports (id TEXT PRIMARY KEY, created_at TEXT COLLATE "C" NOT NULL, body TEXT NOT NULL);
CREATE TABLE receipts (id TEXT PRIMARY KEY, created_at TEXT COLLATE "C" NOT NULL, body TEXT NOT NULL);

-- Contributions change status under review; the columns are what the queue filters on.
CREATE TABLE contributions (id TEXT PRIMARY KEY, created_at TEXT COLLATE "C" NOT NULL,
    updated_at TEXT NOT NULL, status TEXT NOT NULL, kind TEXT NOT NULL,
    contributor_id TEXT COLLATE "C" NOT NULL, body TEXT NOT NULL);

-- Who an account id is (contrib/people.py), shown to reviewers.
CREATE TABLE people (user_id TEXT PRIMARY KEY, email TEXT, name TEXT, source TEXT NOT NULL,
    updated_at TEXT NOT NULL);

-- Submissions prepared in the background (contrib/jobs.py); times are epoch seconds.
CREATE TABLE contribution_jobs (id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, kind TEXT,
    lane TEXT NOT NULL, digest TEXT, state TEXT NOT NULL, step TEXT,
    created DOUBLE PRECISION NOT NULL, started DOUBLE PRECISION, finished DOUBLE PRECISION,
    beat DOUBLE PRECISION, instance TEXT, pid INTEGER, result TEXT);

-- The hourly cap's slots, one per submission in flight (contrib/staging.py `_caps`).
CREATE TABLE contribution_slots (id TEXT PRIMARY KEY, contributor_id TEXT NOT NULL,
    at TEXT COLLATE "C" NOT NULL);
