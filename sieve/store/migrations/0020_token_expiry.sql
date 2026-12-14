-- An optional end date for a minted token (review L4). NULL never expires,
-- which is what every token made before this migration keeps.
ALTER TABLE tokens ADD COLUMN expires_at TEXT;
