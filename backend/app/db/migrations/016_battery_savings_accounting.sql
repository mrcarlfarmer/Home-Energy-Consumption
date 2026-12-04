ALTER TABLE battery_savings ADD COLUMN accounting_version INTEGER NOT NULL DEFAULT 1;
ALTER TABLE battery_savings ADD COLUMN capacity_kwh TEXT;
ALTER TABLE battery_savings ADD COLUMN efficiency_pct TEXT;
ALTER TABLE battery_savings ADD COLUMN inventory_json TEXT;

PRAGMA user_version = 16;
