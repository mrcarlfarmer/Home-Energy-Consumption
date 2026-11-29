CREATE TABLE battery_savings (
    singleton INTEGER PRIMARY KEY CHECK (singleton=1),
    serial TEXT NOT NULL,
    source TEXT NOT NULL,
    start_us INTEGER NOT NULL,
    cursor_us INTEGER NOT NULL,
    investment_pence INTEGER NOT NULL CHECK (investment_pence > 0),
    opening_pence INTEGER NOT NULL,
    observed_us INTEGER NOT NULL DEFAULT 0,
    priced_us INTEGER NOT NULL DEFAULT 0,
    charge_kwh TEXT NOT NULL DEFAULT '0',
    discharge_kwh TEXT NOT NULL DEFAULT '0',
    charge_gbp TEXT NOT NULL DEFAULT '0',
    avoided_gbp TEXT NOT NULL DEFAULT '0'
) STRICT;

PRAGMA user_version = 15;
