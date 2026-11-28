ALTER TABLE app_config ADD COLUMN foxess_api_key TEXT;
ALTER TABLE app_config ADD COLUMN foxess_serial TEXT;
ALTER TABLE app_config ADD COLUMN foxess_enabled INTEGER NOT NULL DEFAULT 0
    CHECK (foxess_enabled IN (0, 1));

CREATE TABLE battery_readings (
    serial TEXT NOT NULL,
    at_us INTEGER NOT NULL,
    soc_pct REAL CHECK (soc_pct BETWEEN 0 AND 100),
    charge_w REAL CHECK (charge_w >= 0),
    discharge_w REAL CHECK (discharge_w >= 0),
    export_w REAL CHECK (export_w >= 0),
    import_w REAL CHECK (import_w >= 0),
    PRIMARY KEY (serial, at_us)
) STRICT, WITHOUT ROWID;

PRAGMA user_version = 12;
