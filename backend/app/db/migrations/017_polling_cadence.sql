UPDATE app_config SET poll_interval_seconds = 300 WHERE poll_interval_seconds = 120;
PRAGMA user_version = 17;
