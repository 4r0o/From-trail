-- Frok trial codes ledger (Neon Postgres)
-- Run once in the Neon SQL editor, or: psql "$DATABASE_URL" -f schema.sql
CREATE TABLE IF NOT EXISTS frok_trials (
  code        TEXT PRIMARY KEY,             -- FROK-TRIAL-XXXXXXXXXX
  created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
  expires_at  TIMESTAMPTZ NOT NULL,         -- created + 14 days (issuance-anchored)
  hwid        TEXT,                         -- NULL until first activation; then bound to that browser
  videos_used SMALLINT NOT NULL DEFAULT 0,
  max_videos  SMALLINT NOT NULL DEFAULT 5,
  ticket      TEXT,                         -- discord channel/user id for support auditing
  source      TEXT NOT NULL DEFAULT 'discord'
);
CREATE INDEX IF NOT EXISTS frok_trials_expires_idx ON frok_trials (expires_at);
CREATE INDEX IF NOT EXISTS frok_trials_source_ticket_idx ON frok_trials (source, ticket);
