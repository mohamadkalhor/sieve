-- How each source's last pulls went, one row per source.
--
-- `snapshots` says when *a* source was last pulled; it cannot say that one of
-- them has been failing for a week while the others carry on. The scores went
-- stale exactly that way: every hourly run read as fine while one source
-- answered 403 on every call. A row here moves on every pull, good or bad, so
-- `/v1/status` can name the source that stopped and for how long.
CREATE TABLE IF NOT EXISTS source_pulls (
    source          TEXT PRIMARY KEY,
    last_ok_at      TEXT,
    last_failed_at  TEXT,
    last_error      TEXT,
    failures_in_row INTEGER NOT NULL DEFAULT 0
);

-- A store that predates this table still knows when each source last brought
-- a row. That is a lower bound on its last good pull, which is the safe way
-- round: it can only make a source look older than it is, never fresher.
INSERT OR IGNORE INTO source_pulls (source, last_ok_at)
    SELECT source, MAX(pulled_at) FROM observations GROUP BY source;
