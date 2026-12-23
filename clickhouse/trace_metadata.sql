-- Narrow copy of every trace without its bodies. The dashboard's lists, charts and event feed read this table,
-- so they never open the multi-gigabyte `traces` parts and stay inside ClickHouse's memory cap.
-- Run once as a ClickHouse admin (the dashboard's user can't create views), then backfill existing rows:
--   INSERT INTO poolpilot.trace_metadata SELECT <same columns> FROM poolpilot.traces
--   WHERE started_at >= now() - INTERVAL 30 DAY
-- in batches of partitions or parts if the server has little memory.

CREATE TABLE IF NOT EXISTS poolpilot.trace_metadata
(
    `trace_id` String,
    `started_at` DateTime64(3, 'UTC'),
    `ingested_at` DateTime64(3, 'UTC'),
    `request_id` String,
    `source_file` String,
    `method` LowCardinality(String),
    `path` LowCardinality(String),
    `status` UInt16,
    `model` LowCardinality(String),
    `provider` LowCardinality(String),
    `account` LowCardinality(String),
    `requested_tier` LowCardinality(String),
    `effective_tier` LowCardinality(String),
    `response_tier` LowCardinality(String),
    `downstream_transport` LowCardinality(String),
    `upstream_transport` LowCardinality(String),
    `size_bytes` UInt64,
    `client_ip` LowCardinality(String),
    `user_agent` LowCardinality(String),
    `turns` UInt32 DEFAULT 0,
    `ultrafast_turns` UInt32 DEFAULT 0,
    `changed_turns` UInt32 DEFAULT 0,
    `speed_changed` UInt32 DEFAULT 0,
    `model_changed` UInt32 DEFAULT 0,
    `effort_changed` UInt32 DEFAULT 0,
    `ultrafast_fallbacks` UInt32 DEFAULT 0
)
ENGINE = ReplacingMergeTree(ingested_at)
PARTITION BY toYYYYMMDD(started_at)
ORDER BY (started_at, trace_id)
TTL started_at + INTERVAL 30 DAY DELETE
SETTINGS ttl_only_drop_parts = 1, index_granularity = 16384, primary_key_lazy_load = 1;

CREATE MATERIALIZED VIEW IF NOT EXISTS poolpilot.trace_metadata_mv TO poolpilot.trace_metadata AS
SELECT trace_id, started_at, ingested_at, request_id, source_file, method, path, status, model, provider, account,
       requested_tier, effective_tier, response_tier, downstream_transport, upstream_transport, size_bytes,
       client_ip, user_agent, turns, ultrafast_turns, changed_turns, speed_changed, model_changed, effort_changed, ultrafast_fallbacks
FROM poolpilot.traces;

-- Idempotent in-place migration for live hubs with an existing `trace_metadata` table:
-- converts categorical columns to LowCardinality(String) for 5x-15x lower GROUP BY RAM,
-- enables lazy primary key loading, and expires old metadata by dropping whole parts after 30 days
-- (matching dashboard.py's 30-day request_fidelity window).
ALTER TABLE poolpilot.trace_metadata
    MODIFY COLUMN path LowCardinality(String),
    MODIFY COLUMN model LowCardinality(String),
    MODIFY COLUMN account LowCardinality(String),
    MODIFY COLUMN client_ip LowCardinality(String),
    MODIFY COLUMN user_agent LowCardinality(String);
ALTER TABLE poolpilot.trace_metadata MODIFY SETTING ttl_only_drop_parts = 1, primary_key_lazy_load = 1;
ALTER TABLE poolpilot.trace_metadata MODIFY TTL started_at + INTERVAL 30 DAY DELETE;

-- Note: ClickHouse does not allow changing PARTITION BY (`toYYYYMM` -> `toYYYYMMDD`) or `index_granularity`
-- (`8192` -> `16384`) on an existing table in place. To adopt daily partitions and coarser granularity on a
-- live hub (so `ttl_only_drop_parts = 1` drops 1-day parts cleanly and primary.idx stays tiny), stop the
-- dashboard briefly, recreate the table and view, and backfill the last 30 days:
--   DROP VIEW IF EXISTS poolpilot.trace_metadata_mv;
--   DROP TABLE IF EXISTS poolpilot.trace_metadata;
--   -- Re-run the CREATE TABLE and CREATE MATERIALIZED VIEW statements above, then:
--   INSERT INTO poolpilot.trace_metadata
--   SELECT trace_id, started_at, ingested_at, request_id, source_file, method, path, status, model, provider, account,
--          requested_tier, effective_tier, response_tier, downstream_transport, upstream_transport, size_bytes,
--          client_ip, user_agent, turns, ultrafast_turns, changed_turns, speed_changed, model_changed, effort_changed, ultrafast_fallbacks
--   FROM poolpilot.traces
--   WHERE started_at >= now() - INTERVAL 30 DAY;

-- Upgrading a hub created before the turn counts: stop the dashboard so no trace is ingested between the view
-- statements, run these, recreate the view with the CREATE above, start the dashboard, then backfill older traces
-- with `dashboard.py <config> --fidelity-backfill` (see the README's "Served as requested").
--   ALTER TABLE poolpilot.traces ADD COLUMN IF NOT EXISTS turns UInt32 DEFAULT 0, ADD COLUMN IF NOT EXISTS ultrafast_turns UInt32 DEFAULT 0, ADD COLUMN IF NOT EXISTS changed_turns UInt32 DEFAULT 0, ADD COLUMN IF NOT EXISTS speed_changed UInt32 DEFAULT 0, ADD COLUMN IF NOT EXISTS model_changed UInt32 DEFAULT 0, ADD COLUMN IF NOT EXISTS effort_changed UInt32 DEFAULT 0, ADD COLUMN IF NOT EXISTS ultrafast_fallbacks UInt32 DEFAULT 0;
--   ALTER TABLE poolpilot.trace_metadata ADD COLUMN IF NOT EXISTS turns UInt32 DEFAULT 0, ADD COLUMN IF NOT EXISTS ultrafast_turns UInt32 DEFAULT 0, ADD COLUMN IF NOT EXISTS changed_turns UInt32 DEFAULT 0, ADD COLUMN IF NOT EXISTS speed_changed UInt32 DEFAULT 0, ADD COLUMN IF NOT EXISTS model_changed UInt32 DEFAULT 0, ADD COLUMN IF NOT EXISTS effort_changed UInt32 DEFAULT 0, ADD COLUMN IF NOT EXISTS ultrafast_fallbacks UInt32 DEFAULT 0;
--   DROP VIEW poolpilot.trace_metadata_mv;

-- Large trace bodies make merges expensive. Merge few parts at a time in small blocks, and leave parts that would
-- grow past 2 GiB alone, so background merges fit inside a small server's memory cap.
ALTER TABLE poolpilot.traces MODIFY SETTING
    max_parts_to_merge_at_once = 4, merge_max_block_size = 128,
    max_bytes_to_merge_at_max_space_in_pool = 2147483648, primary_key_lazy_load = 1;

-- Trace bodies compress about 4x with ZSTD against 1.3x with the default LZ4. Existing parts recompress as they merge.
ALTER TABLE poolpilot.traces MODIFY COLUMN trace String CODEC(ZSTD(3));

-- Full bodies are kept forever. Hubs that used to expire them after 14 days drop the TTL:
ALTER TABLE poolpilot.traces REMOVE TTL;

-- The dashboard warns before the data disk fills.
GRANT SELECT ON system.disks TO poolpilot_traces;

-- Per-turn speeds (speeds.py). The dashboard creates and fills the table.
GRANT SELECT, INSERT, CREATE TABLE, ALTER ADD COLUMN ON poolpilot.turn_speeds TO poolpilot_traces;

-- Trace bodies are stored as deduplicated chunks (trace_chunks.py): each distinct chunk once in trace_chunk_data,
-- numbered in the order chunks were first stored, and a trace row lists its chunk IDs in `chunk_ids`. The dashboard
-- creates the table. Chunks are kept forever like the traces that point at them; a trace can point at any chunk
-- ever stored, so never give trace_chunk_data a TTL of its own. Upgrading an existing hub, as an admin:
ALTER TABLE poolpilot.traces ADD COLUMN IF NOT EXISTS chunk_ids Array(UInt64) CODEC(Delta, ZSTD(3)) AFTER chunks;
GRANT SELECT, INSERT, CREATE TABLE ON poolpilot.trace_chunk_data TO poolpilot_traces;

-- Upgrading a hub with traces in an older format (whole bodies in `trace`, or hash-keyed chunks in trace_chunks):
-- `dashboard.py <config> --compact-traces` rewrites them and deletes their old rows. It needs, while it runs:
--   GRANT ALTER DELETE ON poolpilot.traces TO poolpilot_traces;
-- and the grant can be revoked afterwards. A run is safe to stop and repeat. Once no row lists hash-keyed chunks
-- (SELECT count() FROM poolpilot.traces WHERE notEmpty(chunks)), drop their table:
--   DROP TABLE poolpilot.trace_chunks;
