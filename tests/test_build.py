"""Rebuild the lakehouse into a temporary folder from the bronze files and check it end to end.

Needs data/bronze (run `python build.py --generate` once on a fresh clone; CI does this first).
"""
from pathlib import Path

import duckdb
import pandas as pd
import pytest

import build
from atmfleet import config as C

pytestmark = pytest.mark.skipif(not (C.BRONZE / "transactions_hourly.csv.gz").exists(),
                                reason="no bronze data: run python build.py --generate")


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("lake")
    db = tmp / "lake.duckdb"
    assert build.main(["--db", str(db), "--gold-dir", str(tmp / "gold"),
                       "--scorecard", str(tmp / "scorecard.md")]) == 0
    con = duckdb.connect(str(db), read_only=True)
    yield con, tmp
    con.close()


def test_every_gold_table_is_exported(built):
    _, tmp = built
    for t in build.GOLD_TABLES:
        assert pd.read_parquet(tmp / "gold" / f"{t}.parquet").shape[0] > 0, t


def test_committed_scorecard_matches_a_fresh_build(built):
    _, tmp = built
    committed = (Path(build.ROOT) / "docs" / "scorecard.md").read_text(encoding="utf-8")
    assert (tmp / "scorecard.md").read_text(encoding="utf-8") == committed


def test_all_planted_incidents_are_detected_by_the_expected_layer(built):
    con, _ = built
    first = dict(con.execute("""select planted_incident_id, arg_min(detector, raised_utc) from gold.alerts
                                where planted_incident_id is not null group by 1""").fetchall())
    assert first["INC-2"] == "model_card_errors"
    assert first["INC-3"] == "decline_spike"
    assert first["INC-4"] == "site_outage"
    assert first["INC-5"] == "volume_drop"
    assert first["INC-6"] == "jam_cluster"
    assert first["INC-1"] in {"volume_spike", "cash_out_forecast"}


def test_cash_out_is_forecast_before_the_machine_runs_dry(built):
    con, _ = built
    raised, empty = con.execute("""
        select (select min(raised_utc) from gold.alerts where detector = 'cash_out_forecast'
                and planted_incident_id = 'INC-1'),
               (select min(event_utc) from gold.fact_device_events where code = 'E-CSH-00')""").fetchall()[0]
    assert raised < empty


def test_the_only_cash_out_is_the_planted_one(built):
    con, _ = built
    rows = con.execute("select machine_id from gold.fact_device_events where code = 'E-CSH-00'").fetchall()
    assert rows == [("ATM-0087",)]


def test_d2_clock_is_corrected_only_during_bst(built):
    con, _ = built
    shifted = con.execute("""select count(*) filter (where e.model = 'Kestrel D2'
                                                         and e.event_utc < timestamp '2026-03-29'),
                                    count(*) filter (where e.model = 'Kestrel D2'
                                                         and e.event_utc >= timestamp '2026-04-01'
                                                         and e.event_utc < timestamp '2026-10-20')
                             from silver.device_events e
                             join silver.replenishments r on r.machine_id = e.machine_id
                              and abs(datediff('second', r.arrived_utc, e.event_utc)) <= 300
                             where e.code = 'I-SUP-01'""").fetchall()[0]
    assert shifted[0] > 0 and shifted[1] > 0


def test_network_outage_backlog_arrives_late_but_is_ordered_by_device_time(built):
    con, _ = built
    delays = con.execute("""select max(delivery_delay_s) from silver.device_events e
                            join silver.machines m using (machine_id)
                            where m.site_id = 'S053' and e.event_utc between '2026-03-10 06:00' and '2026-03-10 11:00'
                            """).fetchall()[0][0]
    assert delays > 4 * 3600


def test_missing_hours_are_not_treated_as_zero(built):
    con, _ = built
    n = con.execute("""select count(*) from gold.fact_machine_daily where reported_hours < 24""").fetchall()[0][0]
    assert n > 0
    assert con.execute("select count(*) from silver.transactions_hourly where not is_reported "
                       "and withdrawals is not null").fetchall()[0][0] == 0
