CREATE TABLE battery_recovery_state (
    serial TEXT NOT NULL PRIMARY KEY,
    start_us INTEGER NOT NULL,
    cursor_us INTEGER NOT NULL,
    target_us INTEGER NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('pending', 'paused', 'complete')),
    samples_received INTEGER NOT NULL DEFAULT 0 CHECK (samples_received >= 0),
    empty_windows INTEGER NOT NULL DEFAULT 0 CHECK (empty_windows >= 0),
    expired INTEGER NOT NULL DEFAULT 0 CHECK (expired IN (0, 1)),
    error_code TEXT,
    retry_at_us INTEGER,
    attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    last_attempt_us INTEGER,
    CHECK (start_us <= cursor_us AND cursor_us <= target_us)
) STRICT, WITHOUT ROWID;

PRAGMA user_version = 13;
