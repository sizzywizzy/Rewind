CREATE TABLE IF NOT EXISTS runs (
  id            TEXT PRIMARY KEY,
  parent_run_id TEXT REFERENCES runs(id),
  fork_step     INTEGER,
  fork_lane     TEXT,
  created_at    TEXT NOT NULL,
  status        TEXT NOT NULL,             -- running | ok | error | diverged
  mode          TEXT NOT NULL DEFAULT 'record',
  git_sha       TEXT,
  tags          TEXT NOT NULL DEFAULT '{}',
  spec          TEXT NOT NULL DEFAULT '{}',
  output_hash   TEXT
);

CREATE TABLE IF NOT EXISTS steps (
  run_id        TEXT NOT NULL REFERENCES runs(id),
  lane          TEXT NOT NULL DEFAULT 'main',
  seq           INTEGER NOT NULL,
  kind          TEXT NOT NULL,             -- llm | tool
  name          TEXT,
  request_hash  TEXT NOT NULL,
  response_hash TEXT,
  started_at    TEXT NOT NULL,
  latency_ms    REAL,
  ttft_ms       REAL,
  prompt_tokens INTEGER,
  output_tokens INTEGER,
  cost_usd      REAL,
  source        TEXT NOT NULL,             -- live | replayed
  error         TEXT,
  PRIMARY KEY (run_id, lane, seq)
);

CREATE INDEX IF NOT EXISTS steps_by_request ON steps(request_hash);

-- How many parent steps a replay/fork run has consumed in each lane.
-- A fork's own rows in `steps` start at seq = pos; everything below is read from the parent.
CREATE TABLE IF NOT EXISTS cursors (
  run_id TEXT NOT NULL REFERENCES runs(id),
  lane   TEXT NOT NULL,
  pos    INTEGER NOT NULL,
  live   INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (run_id, lane)
);

CREATE TABLE IF NOT EXISTS kv (
  key   TEXT PRIMARY KEY,
  value TEXT NOT NULL
);

-- Request and response bodies, zstd-compressed, keyed by the SHA-256 of the uncompressed bytes.
CREATE TABLE IF NOT EXISTS blobs (
  sha  TEXT PRIMARY KEY,
  data BLOB NOT NULL
);
