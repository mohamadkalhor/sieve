-- Who sent each telemetry row: the name of the token that posted it.
--
-- The feed (the gateway's real call log) asked sieve for the newest telemetry
-- row and sent only calls newer than that. Once the probe also posted rows
-- every few minutes, that mark was always the probe's, and every real call made
-- before the last probe was skipped. With the origin stored, each sender can
-- read its own mark from `/v1/status` (`telemetry_marks`). Rows from before this
-- migration have no origin.
ALTER TABLE telemetry ADD COLUMN origin TEXT;
CREATE INDEX IF NOT EXISTS telemetry_origin ON telemetry (origin, at DESC);
