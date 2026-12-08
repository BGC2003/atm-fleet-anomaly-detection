"""Fixed settings shared by the generator, the build and the detectors."""
from __future__ import annotations

from datetime import date, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"
BRONZE = DATA / "bronze"
GOLD = DATA / "gold"
ANSWER_KEY = DATA / "answer_key" / "known_anomalies.csv"
DB_PATH = ROOT / "lakehouse.duckdb"

SEED = 20261208
OPERATOR = "Banky McBankface"

# One year of hourly telemetry, all timestamps in UTC.
START = datetime(2025, 12, 1, 0, 0)
HOURS = 365 * 24
END = datetime(2026, 12, 1, 0, 0)          # exclusive

# British Summer Time in the period (UTC instants). Used by the generator to work out local
# time, and by silver to undo the clock fault on one device model.
BST_START = datetime(2026, 3, 29, 1, 0)
BST_END = datetime(2026, 10, 25, 1, 0)

# UK bank holidays in the period (one list for the whole fleet, to keep the example simple).
BANK_HOLIDAYS = [date(2025, 12, 25), date(2025, 12, 26), date(2026, 1, 1), date(2026, 1, 2),
                 date(2026, 4, 3), date(2026, 4, 6), date(2026, 5, 4), date(2026, 5, 25),
                 date(2026, 8, 31)]

# Device models. Capacity is in notes: two £20 cassettes and one £10 cassette.
MODELS = {
    "Kestrel D2": {"kind": "cash dispenser", "launched": 2014, "count": 45, "card_error_rate": 0.006,
                   "hard_faults_per_year": 7.0, "firmware": "2.9.4"},
    "Kestrel D4": {"kind": "cash dispenser", "launched": 2019, "count": 50, "card_error_rate": 0.004,
                   "hard_faults_per_year": 5.0, "firmware": "4.1.3"},
    "Kestrel R5": {"kind": "cash recycler", "launched": 2022, "count": 42, "card_error_rate": 0.003,
                   "hard_faults_per_year": 4.0, "firmware": "5.0.2"},
}
CASSETTE_20_NOTES = 2500       # each of cassettes 1 and 2
CASSETTE_10_NOTES = 2000       # cassette 3

SITE_TYPES = ["bank_branch", "supermarket", "convenience", "transport_hub", "nightlife"]
SITE_TYPE_LABEL = {"bank_branch": "Branch", "supermarket": "Supermarket", "convenience": "Convenience Store",
                   "transport_hub": "Rail Station", "nightlife": "Late Bar"}
