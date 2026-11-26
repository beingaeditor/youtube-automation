-- ReplyDesk schema as released in commit d248a65 (before outbox.config_hash/video_id, comments.video_id,
-- reviews.video_id, campaigns.scan_incomplete/scan_gaps). Used to build a pre-upgrade database in tests.
CREATE TABLE IF NOT EXISTS campaigns (
  id INTEGER PRIMARY KEY,
  mode TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'draft',          -- draft | active | paused
  config_json TEXT NOT NULL,
  config_hash TEXT NOT NULL,
  authorized_hash TEXT,
  authorized_at TEXT,
  authorization_json TEXT,
  start_at TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  last_poll_at TEXT,
  last_poll_status TEXT,
  next_poll_after TEXT,
  poll_lease_owner TEXT,
  poll_lease_until TEXT
);
CREATE TABLE IF NOT EXISTS comments (
  comment_id TEXT PRIMARY KEY,
  campaign_id INTEGER NOT NULL,
  thread_id TEXT NOT NULL,
  author_channel_id TEXT,
  author_name TEXT,
  text TEXT,
  published_at TEXT NOT NULL,
  can_reply INTEGER NOT NULL DEFAULT 1,
  fetched_at TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'new',            -- new | routed | ignored_own
  outcome TEXT,
  decision_json TEXT,
  config_hash TEXT,
  routed_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_comments_campaign ON comments(campaign_id, published_at);
CREATE TABLE IF NOT EXISTS outbox (
  id INTEGER PRIMARY KEY,
  campaign_id INTEGER NOT NULL,
  comment_id TEXT NOT NULL,
  purpose TEXT NOT NULL,                         -- auto | review:<id>
  parent_id TEXT NOT NULL,
  text TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending',        -- pending | sending | unknown | sent | failed | held
  attempts INTEGER NOT NULL DEFAULT 0,
  lease_owner TEXT,
  lease_until TEXT,
  last_attempt_at TEXT,
  last_error TEXT,
  reply_id TEXT,
  sent_via TEXT,                                 -- posted | reconciled
  created_at TEXT NOT NULL,
  sent_at TEXT,
  UNIQUE(comment_id, purpose)
);
CREATE TABLE IF NOT EXISTS reviews (
  id INTEGER PRIMARY KEY,
  campaign_id INTEGER NOT NULL,
  comment_id TEXT NOT NULL,
  kind TEXT NOT NULL,
  clause TEXT,
  reason TEXT NOT NULL,
  draft_text TEXT,
  status TEXT NOT NULL DEFAULT 'open',           -- open | replied | dismissed
  created_at TEXT NOT NULL,
  resolved_at TEXT,
  UNIQUE(comment_id, kind, clause)
);
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY,
  ts TEXT NOT NULL,
  campaign_id INTEGER,
  kind TEXT NOT NULL,
  detail TEXT
);
