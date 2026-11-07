-- Narrow copy of every trace without its bodies. The dashboard's lists, charts and event feed read this table,
-- so they never open the multi-gigabyte `traces` parts and stay inside ClickHouse's memory cap.
-- Run once as a ClickHouse admin (the dashboard's user can't create views), then backfill existing rows:
--   INSERT INTO poolpilot.trace_metadata SELECT <same columns> FROM poolpilot.traces
-- in batches of partitions or parts if the server has little memory.

CREATE TABLE IF NOT EXISTS poolpilot.trace_metadata
(
    `trace_id` String,
    `started_at` DateTime64(3, 'UTC'),
    `ingested_at` DateTime64(3, 'UTC'),
    `request_id` String,
    `source_file` String,
    `method` LowCardinality(String),
    `path` String,
    `status` UInt16,
    `model` String,
    `provider` LowCardinality(String),
    `account` String,
    `requested_tier` LowCardinality(String),
    `effective_tier` LowCardinality(String),
    `response_tier` LowCardinality(String),
    `downstream_transport` LowCardinality(String),
    `upstream_transport` LowCardinality(String),
    `size_bytes` UInt64,
    `client_ip` String,
    `user_agent` String,
    `turns` UInt32 DEFAULT 0,
    `ultrafast_turns` UInt32 DEFAULT 0,
    `changed_turns` UInt32 DEFAULT 0,
    `speed_changed` UInt32 DEFAULT 0,
    `model_changed` UInt32 DEFAULT 0,
    `effort_changed` UInt32 DEFAULT 0,
    `ultrafast_fallbacks` UInt32 DEFAULT 0
)
ENGINE = ReplacingMergeTree(ingested_at)
PARTITION BY toYYYYMM(started_at)
ORDER BY (started_at, trace_id);

CREATE MATERIALIZED VIEW IF NOT EXISTS poolpilot.trace_metadata_mv TO poolpilot.trace_metadata AS
SELECT trace_id, started_at, ingested_at, request_id, source_file, method, path, status, model, provider, account,
       requested_tier, effective_tier, response_tier, downstream_transport, upstream_transport, size_bytes,
       client_ip, user_agent, turns, ultrafast_turns, changed_turns, speed_changed, model_changed, effort_changed, ultrafast_fallbacks
FROM poolpilot.traces;

-- Upgrading a hub created before the turn counts: stop the dashboard so no trace is ingested between the view
-- statements, run these, recreate the view with the CREATE above, start the dashboard, then backfill older traces
-- with `dashboard.py <config> --fidelity-backfill` (see the README's "Served as requested").
--   ALTER TABLE poolpilot.traces ADD COLUMN IF NOT EXISTS turns UInt32 DEFAULT 0, ADD COLUMN IF NOT EXISTS ultrafast_turns UInt32 DEFAULT 0, ADD COLUMN IF NOT EXISTS changed_turns UInt32 DEFAULT 0, ADD COLUMN IF NOT EXISTS speed_changed UInt32 DEFAULT 0, ADD COLUMN IF NOT EXISTS model_changed UInt32 DEFAULT 0, ADD COLUMN IF NOT EXISTS effort_changed UInt32 DEFAULT 0, ADD COLUMN IF NOT EXISTS ultrafast_fallbacks UInt32 DEFAULT 0;
--   ALTER TABLE poolpilot.trace_metadata ADD COLUMN IF NOT EXISTS turns UInt32 DEFAULT 0, ADD COLUMN IF NOT EXISTS ultrafast_turns UInt32 DEFAULT 0, ADD COLUMN IF NOT EXISTS changed_turns UInt32 DEFAULT 0, ADD COLUMN IF NOT EXISTS speed_changed UInt32 DEFAULT 0, ADD COLUMN IF NOT EXISTS model_changed UInt32 DEFAULT 0, ADD COLUMN IF NOT EXISTS effort_changed UInt32 DEFAULT 0, ADD COLUMN IF NOT EXISTS ultrafast_fallbacks UInt32 DEFAULT 0;
--   DROP VIEW poolpilot.trace_metadata_mv;

-- Large trace bodies make merges expensive. Merge few parts at a time in small blocks, and leave parts that would
-- grow past 2 GiB alone, so background merges fit inside a small server's memory cap.
ALTER TABLE poolpilot.traces MODIFY SETTING
    max_parts_to_merge_at_once = 4, merge_max_block_size = 128, max_bytes_to_merge_at_max_space_in_pool = 2147483648;

-- Trace bodies compress about 4x with ZSTD against 1.3x with the default LZ4. Existing parts recompress as they merge.
ALTER TABLE poolpilot.traces MODIFY COLUMN trace String CODEC(ZSTD(3));

-- Full bodies are kept forever. Hubs that used to expire them after 14 days drop the TTL:
ALTER TABLE poolpilot.traces REMOVE TTL;

-- The dashboard warns before the data disk fills.
GRANT SELECT ON system.disks TO poolpilot_traces;

-- Per-turn speeds (speeds.py). The dashboard creates and fills the table.
GRANT SELECT, INSERT, CREATE TABLE, ALTER ADD COLUMN ON poolpilot.turn_speeds TO poolpilot_traces;

-- Trace bodies are stored as deduplicated chunks (trace_chunks.py): each distinct chunk once in trace_chunks, and a
-- trace row keeps its chunk hashes in `chunks`. Upgrading an existing hub, as an admin:
ALTER TABLE poolpilot.traces ADD COLUMN IF NOT EXISTS chunks Array(String) CODEC(ZSTD(3)) AFTER trace;
CREATE TABLE IF NOT EXISTS poolpilot.trace_chunks
(
    `hash` String,
    `stored_on` Date,
    `data` String CODEC(ZSTD(3))
)
ENGINE = ReplacingMergeTree
PARTITION BY stored_on
ORDER BY hash
SETTINGS index_granularity = 64;
GRANT SELECT, INSERT, CREATE TABLE ON poolpilot.trace_chunks TO poolpilot_traces;
-- Chunks are kept forever like the traces that point at them. A trace can point at any chunk ever stored, so never
-- give trace_chunks a TTL on its own. Hubs whose chunks expired after 18 days drop the TTL:
ALTER TABLE poolpilot.trace_chunks REMOVE TTL;

-- Converting traces stored whole before chunking: `dashboard.py <config> --compact-traces` rewrites them one data
-- part at a time and deletes the whole copies. It needs, while it runs:
--   GRANT ALTER DELETE ON poolpilot.traces TO poolpilot_traces;
-- and the grant can be revoked afterwards. It waits for free disk space before each part, so it can start on a
-- full disk; lowering old_parts_lifetime on traces for the run frees each converted part sooner.
