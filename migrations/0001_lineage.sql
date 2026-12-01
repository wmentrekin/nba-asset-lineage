-- lineage: one-season Memphis asset-lineage model (SQLite / Cloudflare D1).
-- source_record keeps metadata only; the payload bytes live in the blob store (R2) at r2_key,
-- which is relative to R2_PREFIX: raw/<source>/<payload_sha256>.json.
-- transaction (nodes) and asset_movement (strand segments) are derived from them plus data/*.json
-- and are rebuilt wholesale by `lineage derive`.

CREATE TABLE IF NOT EXISTS source_record (
  id INTEGER PRIMARY KEY,
  source TEXT NOT NULL,                 -- 'nba_player_movement' | 'curated_snapshot' | 'curated_events' | 'curated_corrections'
  source_url TEXT NOT NULL,
  fetched_at TEXT NOT NULL,             -- UTC, fixed width 'YYYY-MM-DDTHH:MM:SS.ffffffZ', set by the app (text order = time order)
  payload_sha256 TEXT NOT NULL UNIQUE,
  r2_key TEXT NOT NULL,
  byte_size INTEGER NOT NULL,
  reserialized INTEGER NOT NULL DEFAULT 0 CHECK (reserialized IN (0, 1))
);

CREATE TABLE IF NOT EXISTS player (
  id INTEGER PRIMARY KEY,               -- NBA person id
  full_name TEXT NOT NULL,
  slug TEXT
);

CREATE TABLE IF NOT EXISTS pick (
  id TEXT PRIMARY KEY,                  -- '{draft_year}-R{round}-{original_team}', e.g. '2030-R1-ORL'
  draft_year INTEGER NOT NULL,
  round INTEGER NOT NULL CHECK (round IN (1, 2)),
  original_team TEXT NOT NULL,
  protections TEXT
);

CREATE TABLE IF NOT EXISTS "transaction" (
  id TEXT PRIMARY KEY,
  occurred_on TEXT NOT NULL CHECK (occurred_on GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'),
  kind TEXT NOT NULL CHECK (kind IN (
    'baseline', 'trade', 'signing', 'waiver', 'two_way_signing', 'two_way_conversion',
    'ten_day', 'draft_selection', 'expiry', 'contract_void', 'pick_horizon'
  )),
  description TEXT NOT NULL,
  group_key TEXT,
  source_record_id INTEGER NOT NULL REFERENCES source_record (id),
  counterparties TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(counterparties)),  -- JSON array; denormalized convenience, not truth
  note TEXT                             -- free-text derive notes, e.g. "draft consideration: picks not yet curated"
);

-- No AUTOINCREMENT: ids restart from 1 after the derive reload deletes every row.
CREATE TABLE IF NOT EXISTS asset_movement (
  id INTEGER PRIMARY KEY,
  transaction_id TEXT NOT NULL REFERENCES "transaction" (id) ON DELETE CASCADE,
  asset_type TEXT NOT NULL CHECK (asset_type IN ('player', 'pick')),
  asset_id TEXT NOT NULL,
  from_holder TEXT,                     -- null only for the baseline origin
  to_holder TEXT NOT NULL,              -- team tricode | 'FA' | 'DRAFT'
  contract_type TEXT CHECK (contract_type IN ('standard', 'two_way', 'ten_day', 'draft_rights')),
  note TEXT,
  UNIQUE (transaction_id, asset_type, asset_id)
);

CREATE INDEX IF NOT EXISTS asset_movement_asset_idx ON asset_movement (asset_type, asset_id);
CREATE INDEX IF NOT EXISTS transaction_occurred_on_idx ON "transaction" (occurred_on);
