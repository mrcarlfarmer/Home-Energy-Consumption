CREATE TABLE export_intervals (
    source TEXT NOT NULL,
    meter TEXT NOT NULL,
    start_us INTEGER NOT NULL,
    energy_kwh TEXT NOT NULL,
    rate_pence TEXT,
    PRIMARY KEY (source, meter, start_us)
) STRICT;

CREATE TABLE export_tracking (
    singleton INTEGER PRIMARY KEY CHECK (singleton=1),
    source TEXT NOT NULL,
    start_us INTEGER NOT NULL,
    cursor_us INTEGER NOT NULL,
    revisit_us INTEGER NOT NULL,
    meter TEXT,
    last_success_us INTEGER,
    error_code TEXT
) STRICT;

ALTER TABLE battery_savings ADD COLUMN export_charge_gbp TEXT NOT NULL DEFAULT '0';
ALTER TABLE battery_savings ADD COLUMN export_cost_incomplete INTEGER NOT NULL DEFAULT 1;
ALTER TABLE battery_savings ADD COLUMN include_export INTEGER NOT NULL DEFAULT 0;

PRAGMA user_version = 18;
