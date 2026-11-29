CREATE TABLE ev_recovery_state (
    source TEXT NOT NULL PRIMARY KEY,
    start_us INTEGER NOT NULL,
    cursor_us INTEGER NOT NULL,
    target_us INTEGER NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('pending', 'paused', 'complete')),
    incomplete_windows INTEGER NOT NULL DEFAULT 0,
    expired INTEGER NOT NULL DEFAULT 0,
    error_code TEXT,
    retry_at_us INTEGER,
    attempts INTEGER NOT NULL DEFAULT 0,
    CHECK (start_us <= cursor_us AND cursor_us <= target_us)
) STRICT, WITHOUT ROWID;

PRAGMA user_version = 14;
