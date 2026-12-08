"""Write the three notebooks in notebooks/ from the cell lists below (then run_notebooks.py
executes them). Keeping the source here makes every notebook change a readable diff.

Usage:  python scripts/build_notebooks.py && python scripts/run_notebooks.py
"""
from __future__ import annotations

from pathlib import Path

import nbformat as nbf

ROOT = Path(__file__).resolve().parents[1]

SETUP = """\
import sys
from pathlib import Path
sys.path.insert(0, str(Path.cwd().parent))

import pandas as pd
from IPython.display import Markdown, display
from atmfleet import charts, config

pd.set_option("display.width", 160)
pd.set_option("display.max_colwidth", 120)
con = charts.connect()          # lakehouse.duckdb, built by: python build.py --generate"""


def md(text: str):
    return nbf.v4.new_markdown_cell(text.strip())


def code(text: str):
    return nbf.v4.new_code_cell(text.strip())


NOTEBOOKS = {}

# =============================================================================================
NOTEBOOKS["01_explore_fleet"] = [
    md("""
# 01 · Explore the fleet: what normal looks like

Banky McBankface runs **137 ATMs at 57 sites** in Scotland and the North of England. This notebook looks at one
year of their telemetry (1 Dec 2025 to 30 Nov 2026, hourly) **before any anomaly detection**:
what the raw feeds looked like, what the silver layer had to fix, and the normal patterns a detector has to
see past.

The data is synthetic and seeded. Six incidents are planted in it and listed openly in
`data/answer_key/known_anomalies.csv`; notebook 02 scores the detectors against them.
"""),
    code(SETUP),
    md("## The fleet"),
    code("""
con.sql(\"\"\"
    select site_type, count(distinct site_id) as sites, count(*) as machines,
           count(*) filter (where model = 'Kestrel D2') as "Kestrel D2",
           count(*) filter (where model = 'Kestrel D4') as "Kestrel D4",
           count(*) filter (where model = 'Kestrel R5') as "Kestrel R5"
    from gold.dim_machine group by 1 order by machines desc
\"\"\").df()
"""),
    md("""
Three device models: the **Kestrel D2** (an older cash dispenser), the **D4** (a newer dispenser) and the
**R5** (a cash recycler, which also takes deposits and pays them back out). Each machine has two £20 cassettes
and one £10 cassette. A cash-in-transit (CIT) crew refills it on a fixed cycle of 4 to 7 days.
"""),
    md("""
## Bronze → silver: what had to be fixed

The bronze files are what the source systems deliver, with the problems real telemetry has. The silver SQL
(`sql/10_silver.sql`) fixes each one, and a data test in `sql/30_tests.sql` checks it stays fixed.
"""),
    code("""
bronze = config.BRONZE.as_posix()
checks = con.sql(f\"\"\"
    select 'event messages received' as check, count(*)::varchar as value
        from read_json('{bronze}/device_events.jsonl.gz')
    union all select 'retransmitted duplicates dropped',
        (count(*) - count(distinct msg_id))::varchar from read_json('{bronze}/device_events.jsonl.gz')
    union all select 'Kestrel D2 events moved back an hour (stamped in BST, not UTC)',
        count(*)::varchar from silver.device_events
        where model = 'Kestrel D2' and event_utc >= '2026-03-29 01:00' and event_utc < '2026-10-25 01:00'
    union all select 'events delivered more than an hour late (backlog after an outage)',
        count(*)::varchar from silver.device_events where delivery_delay_s > 3600
    union all select 'events with an undocumented code (kept, flagged UNKNOWN)',
        count(*)::varchar from silver.device_events where not is_documented
    union all select 'machine-hours missing from the counters (kept as NULL, not 0)',
        count(*)::varchar from silver.transactions_hourly where not is_reported
\"\"\").df()
checks
"""),
    md("""
The **missing hours** matter most for anomaly detection. If a comms gap were read as "zero withdrawals", every
gap would look like a silent failure. Silver keeps a full machine × hour grid with an `is_reported` flag, and
the detectors leave unreported hours out of both the actual and the expected count.
"""),
    md("## Seasonality: the patterns a detector has to see past"),
    code("""
charts.save(charts.fleet_year(con), "fleet_year");
"""),
    code("""
charts.save(charts.hour_profiles(con), "hour_profiles");
"""),
    md("""
Every site type has its own daily rhythm: bars come alive after 18:00, stations peak at commuting times,
supermarkets close at 22:00. On top of that sit weekly patterns, paydays (the last working day of the month),
bank holidays and Christmas. A fixed threshold ("alert below 50 withdrawals a day") would fire every Sunday
at a branch and miss a real problem at a busy station.

That leads to the two design choices in notebook 02:

1. **Compare each machine with itself**: the same hour in each of the previous six weeks.
2. **Then with its peers**: divide by the same ratio for its site type that day, so calendar effects that hit
   the whole fleet cancel out (Christmas Day is quiet everywhere, and that isn't an anomaly).
"""),
    md("## Faults and availability"),
    code("""
con.sql(\"\"\"
    select m.model,
           round(100 * avg(f.availability), 2) as availability_pct,
           round(sum(f.unplanned_offline_minutes) / 60 / count(distinct f.machine_id), 1) as outage_hours_per_machine,
           round(sum(f.critical_faults) / count(distinct f.machine_id), 1) as critical_faults_per_machine,
           round(sum(f.note_jams) / count(distinct f.machine_id), 1) as jams_per_machine
    from gold.fact_machine_daily f join gold.dim_machine m using (machine_id)
    group by 1 order by 1
\"\"\").df()
"""),
    code("""
con.sql(\"\"\"
    select c.component, c.code, c.description, count(*) as events
    from gold.fact_device_events e join gold.dim_event_code c using (code)
    where c.severity in ('critical', 'warning')
    group by all order by events desc
\"\"\").df()
"""),
    md("""
**Availability** is derived from the status events, not reported by the machines: each `S-OOS` (out of
service) event opens an interval that the next `S-INS` closes. CIT visits put the machine in supervisor mode,
which is planned downtime and is excluded. The older D2 has the most hardware faults, as you'd expect, but none
of this background noise is an incident. The detectors in notebook 02 have to stay quiet about it.
"""),
]

# =============================================================================================
NOTEBOOKS["02_detect_anomalies"] = [
    md("""
# 02 · Detect anomalies: four layers, scored against the answer key

Each planted incident is a different *kind* of unusual, so no single method finds them all:

| Layer | Method | Finds |
|---|---|---|
| 1 | Seasonal baseline + robust z-score, per machine and day | a demand surge, a silent failure, a decline spike, a jam cluster |
| 2 | Fleet rules | a drift shared by one device model; a whole site going down at once |
| 3 | Cash forecast | a machine that will run dry before its next CIT visit |
| 4 | Isolation Forest | comparison only: what an off-the-shelf model finds |

All the logic is in `atmfleet/detect.py`. This notebook calls it and explains the results.
"""),
    code(SETUP + "\nfrom atmfleet import detect, score"),
    md("""
## Layer 1: the seasonal baseline

For every machine-hour, **expected withdrawals = the median of the same hour in each of the previous six
weeks**, scaled to the minutes the machine was actually in service. A day's actual total divided by its
expected total gives a ratio. That ratio is divided by the median ratio for the same site type that day, then
compared with the machine's previous 28 days using a **robust z-score**:

$$z = \\frac{r - \\text{median}(r_{28d})}{\\max(1.4826 \\cdot \\text{MAD}(r_{28d}),\\ \\text{noise floor})}$$

The median and MAD (median absolute deviation) aren't dragged around by a few bad days the way a mean and
standard deviation are. The noise floor stops a quiet machine, whose MAD can be tiny, from alerting on ordinary
counting noise. For counts that are usually zero (note jams) the MAD *is* zero, so the floor is the Poisson
standard deviation.
"""),
    code("""
charts.save(charts.normal_machine(con, "ATM-0001", "2025-12-01", "2026-02-28"), "baseline_example");
"""),
    code("""
charts.save(charts.z_distribution(con), "z_distribution");
"""),
    md(f"""
The thresholds are asymmetric on purpose. A drop can't go below zero withdrawals, so its z-score is capped at
about 1/spread; a spike has no ceiling. Drops therefore need |z| ≥ {4.5} *and* a day below 40% of expected,
while spikes need z ≥ {7.0} *and* at least 1.6× expected. Requiring both a statistical and a practical size
keeps busy machines from alerting on small but "significant" wobbles.
"""),
    md("## The alerts"),
    code("""
alerts = con.sql(\"\"\"
    select alert_id, detector, scope_id, start_utc, raised_utc, severity,
           coalesce(planted_incident_id, '—') as planted, message
    from gold.alerts order by raised_utc
\"\"\").df()
alerts
"""),
    md("""
Each alert carries a **message an operator can act on**: what was seen, what was expected, and what to check.
The site outage is raised **once for the site** rather than as four device alerts, and the card-reader drift
once for the model.
"""),
    md("## Scoring against the answer key"),
    code("""
key = score.load_key()
machines = con.sql("select * from silver.machines").df()
raw_alerts = con.sql("select * exclude (planted_incident_id) from gold.alerts").df()
result = score.score(raw_alerts, key, machines)
print(f"recall {result['detected']}/{result['incidents']}   precision {result['precision']:.2f}   "
      f"false-positive episodes {result['fp_episodes']}")
result["per_incident"]
"""),
    md("""
**Scoring rules** (`atmfleet/score.py`): an incident is detected when an alert overlaps its window on an entity in
its scope. Time to detect is counted from the incident start to the moment the alert could have been raised;
a daily detector has to wait for the end of the day. Alerts that match no incident are grouped into episodes,
and each episode is one false positive. CI fails the build if any incident is missed or precision falls
below 0.6.

The slowest catch is the **card-reader drift, at about a week**. It ramps up gradually over six weeks, and the
rule needs a 7-day window to separate a real shift from noise. That's the right trade-off for a fleet-level
issue, where the fix is a firmware rollback rather than an engineer visit tonight.
"""),
    code("""
result["false_positives"][["detector", "entity", "start_utc", "message"]]
"""),
    md("""
The remaining false positive is the cash forecast a few days before Christmas. A machine was running fast
enough, at its pre-Christmas peak, to empty a few hours before its next visit. It didn't run dry, because demand
fell back. An operator would probably still want that alert.
"""),
    md("""
## Layer 4: Isolation Forest, for comparison

The usual off-the-shelf approach: daily features per machine, each standardised against that machine's own
year, into one Isolation Forest flagging the most unusual 0.15% of machine-days.
"""),
    code("""
feats = con.sql(\"\"\"
    select f.machine_id, f.date as day, f.isolation_forest_score as if_score
    from gold.fact_machine_daily f where f.isolation_forest_score is not null
\"\"\").df()
cut = feats.if_score.quantile(1 - detect.IF_CONTAMINATION)
feats["if_flag"] = feats.if_score > cut
iso = score.score(detect.iforest_alerts(feats, machines), key, machines)
print(f"Isolation Forest: recall {iso['detected']}/{iso['incidents']}   precision {iso['precision']:.2f}   "
      f"false-positive episodes {iso['fp_episodes']}")
iso["per_incident"][["incident_id", "incident_type", "detected", "hours_to_detect"]]
"""),
    code("""
top = feats.sort_values("if_score", ascending=False).head(8).merge(
    con.sql("select machine_id, date as day, withdrawals, expected_withdrawals, declined, note_jams, "
            "unplanned_offline_minutes, critical_faults from gold.fact_machine_daily").df(), on=["machine_id", "day"])
top
"""),
    md("""
Isolation Forest is good at **"unusual"** but has no idea what **matters**. Its top machine-days are mostly
long hardware faults: real, but the machine already reported them with a fault code, so no detective work is
needed. It can never see the model-wide drift, because it looks at one machine-day at a time, and its alerts
come with no explanation an engineer could act on.

Its score is still useful as a **ranking aid** next to the rules ("what else looked odd today?"). But the
gate is on the layered detectors, where each rule encodes a kind of failure the operations team cares about.
"""),
]

# =============================================================================================
NOTEBOOKS["03_root_cause"] = [
    md("""
# 03 · Root cause: from alert to explanation

An alert says *something is wrong*. This notebook works through each planted incident, from the alert to the
evidence that points at a **cause**: a machine, a site, a device model, a firmware version, a CIT visit. That's
the step that turns monitoring into a fix.
"""),
    code(SETUP),
    code("""
key = con.sql("select incident_id, incident_type, scope_type, scope_id, start_utc, end_utc from gold.known_anomalies").df()
key
"""),
    # ---- INC-1
    md("## INC-1 · Cash-out at a convenience store"),
    code("""
charts.save(charts.inc1_cash_out(con), "inc1_cash_out");
"""),
    code("""
con.sql(\"\"\"
    select date, withdrawals, expected_withdrawals, round(volume_ratio, 2) as vs_expected, cash_outs
    from gold.fact_machine_daily where machine_id = 'ATM-0087' and date between '2026-05-20' and '2026-05-27'
\"\"\").df()
"""),
    code("""
con.sql(\"\"\"
    select visit_id, arrived_utc, crew_id, emergency, cash_found_gbp, loaded_gbp
    from gold.fact_replenishments where machine_id = 'ATM-0087' and arrived_utc between '2026-05-10' and '2026-06-01'
\"\"\").df()
"""),
    md("""
**Evidence:** demand at this one machine runs at 2-3.5× its expected level from Friday afternoon over the bank
holiday weekend. No other convenience store moves, so it's local (an event nearby), not the calendar. The
machine is on a weekly CIT cycle, and its next planned visit is the following Friday.

**Cause:** a local demand surge that the fixed CIT cycle didn't allow for. **Action:** the volume alert fired
on the Friday night and the cash forecast on the Saturday evening, both before the machine ran dry. Either
was enough to book an extra visit instead of the emergency one on Tuesday.
"""),
    # ---- INC-2
    md("## INC-2 · Card-reader errors creeping up on one model"),
    code("""
charts.save(charts.inc2_model_drift(con), "inc2_model_drift");
"""),
    code("""
con.sql(\"\"\"
    select m.model, e.firmware_version, min(e.event_utc)::date as first_seen, count(*) as machines_updated
    from gold.fact_device_events e join gold.dim_machine m using (machine_id)
    where e.code = 'I-FW-01' group by all order by first_seen
\"\"\").df()
"""),
    code("""
con.sql(\"\"\"
    select m.model,
           case when f.date < '2026-08-11' then '1 before 4.2.0'
                when f.date < '2026-10-06' then '2 on 4.2.0'
                else '3 after rollback' end as period,
           round(100.0 * sum(f.card_read_errors) /
                 sum(f.withdrawals + f.balance_enquiries + f.declined + f.deposits), 2) as errors_per_100_insertions
    from gold.fact_machine_daily f join gold.dim_machine m using (machine_id)
    group by all order by 1, 2
\"\"\").df().pivot(index="model", columns="period", values="errors_per_100_insertions")
"""),
    md("""
**Evidence:** only the Kestrel D4 moves, and **all of them** do, at every kind of site. The start lines up with
firmware 4.2.0, pushed to every D4 on 11 Aug, and the error rate goes back to normal after the rollback to
4.1.3 on 6 Oct.

**Cause:** the firmware. No single machine looks broken: each one's rate rises slowly enough that its own
28-day baseline keeps up. That's why this needs a **fleet comparison**: one model against the rest. Sending
engineers to replace card readers one machine at a time would have cost a lot and fixed nothing.
"""),
    # ---- INC-3
    md("## INC-3 · Declines spike at one machine"),
    code("""
charts.save(charts.inc3_declines(con), "inc3_declines");
"""),
    code("""
con.sql(\"\"\"
    select f.machine_id, f.date, f.withdrawals, f.declined, round(100 * f.decline_rate, 1) as decline_pct,
           f.card_read_errors
    from gold.fact_machine_daily f join gold.dim_machine m using (machine_id)
    where m.site_name = 'Edinburgh Late Bar' and f.date between '2026-07-16' and '2026-07-20'
    order by f.date, f.machine_id
\"\"\").df()
"""),
    md("""
**Evidence:** declines at ATM-0075 jump from about 3% to around 20% for two nights, while its withdrawal volume
stays normal. The other machine at the same site, serving the same customers, is unaffected. So it isn't the
customers, the card network or the site: it's **this machine**.

**Cause:** in a real fleet, a decline spike isolated to one machine is a classic sign of card-reader tampering,
and the response is to take the machine out of service and inspect it. In this data the pattern ends with an
engineer inspection.
"""),
    # ---- INC-4
    md("## INC-4 · A whole site drops offline"),
    code("""
charts.save(charts.inc4_site_outage(con), "inc4_site_outage");
"""),
    code("""
con.sql(\"\"\"
    select e.machine_id, e.event_utc, e.code, e.received_utc - e.event_utc as delivered_late_by
    from silver.device_events e join silver.machines m using (machine_id)
    where m.site_id = 'S053' and e.event_utc between '2026-03-10 06:00' and '2026-03-10 11:40'
      and e.code in ('W-NET-01', 'I-NET-02')
    order by e.machine_id, e.event_utc
\"\"\").df()
"""),
    code("""
con.sql("select * from gold.site_incidents").df()
"""),
    md("""
**Evidence:** all four machines at Leeds Rail Station raise `W-NET-01` (host unreachable) within three minutes
of each other, and stay down together for about five hours. The events from the outage only reached the host
after the link came back. They're stamped with the device time but arrived hours late, which is why silver
orders events by device time, not by arrival.

**Cause:** something the four machines share, the site's network link, not four separate faults.
**Action:** one site incident goes to the network team, rather than four engineer call-outs.
"""),
    # ---- INC-5
    md("## INC-5 · The silent failure"),
    code("""
charts.save(charts.inc5_silent(con), "inc5_silent");
"""),
    code("""
con.sql(\"\"\"
    select event_utc, code, reason from gold.fact_device_events
    where machine_id = 'ATM-0014' and event_utc between '2026-09-13' and '2026-09-17' order by event_utc
\"\"\").df()
"""),
    code("""
con.sql(\"\"\"
    select date, withdrawals, balance_enquiries, declined, card_read_errors, unplanned_offline_minutes
    from gold.fact_machine_daily where machine_id = 'ATM-0014' and date between '2026-09-12' and '2026-09-17'
\"\"\").df()
"""),
    md("""
**Evidence:** for two days the machine raises **no fault events at all**, and it never goes out of service.
The only events are a routine CIT visit, which refilled the cash and left without noticing anything wrong. Yet
every counter is zero: withdrawals, balance enquiries, even declines and card-read errors. A machine that
customers can reach but can't use, with a dead card reader that didn't report itself.

**Cause:** visible **only** through missing volume, which is why the volume baseline matters. Fault-code
monitoring would have shown this machine as perfectly healthy until the engineer visit at the end.
"""),
    # ---- INC-6
    md("## INC-6 · Jams after a CIT visit"),
    code("""
charts.save(charts.inc6_jams(con), "inc6_jams");
"""),
    code("""
con.sql(\"\"\"
    select e.cassette, count(*) as jams
    from gold.fact_device_events e
    where e.machine_id = 'ATM-0059' and e.code in ('W-DSP-03', 'E-DSP-04')
      and e.event_utc between '2026-10-20' and '2026-10-24'
    group by 1
\"\"\").df()
"""),
    code("""
visit = con.sql(\"\"\"select visit_id, crew_id, arrived_utc from gold.fact_replenishments
                    where machine_id = 'ATM-0059' and arrived_utc::date = '2026-10-20'\"\"\").df()
display(visit)
crew, day = visit.crew_id[0], "2026-10-20"
con.sql(f\"\"\"
    select r.machine_id, r.arrived_utc,
           (select count(*) from gold.fact_device_events e where e.machine_id = r.machine_id
              and e.code in ('W-DSP-03', 'E-DSP-04')
              and e.event_utc between r.arrived_utc and r.arrived_utc + interval 3 day) as jams_next_3_days
    from gold.fact_replenishments r
    where r.crew_id = '{crew}' and r.arrived_utc::date = '{day}' order by r.arrived_utc
\"\"\").df()
"""),
    md("""
**Evidence:** every jam is on **cassette 2**. They start within hours of one CIT visit and stop after the
cassette is reloaded three days later. The same crew visited other machines that day with no jams afterwards,
so it isn't the crew's notes in general or a pattern across the fleet: it's that **one load**.

**Cause:** a badly loaded cassette on that visit. **Action:** feed it back to the CIT provider with the visit ID.
That's the root-cause loop the monitoring exists for.
"""),
    md("## All six at a glance"),
    code("""
charts.save(charts.incidents_grid(con), "incidents");
"""),
]


def main() -> None:
    out = ROOT / "notebooks"
    out.mkdir(exist_ok=True)
    for name, cells in NOTEBOOKS.items():
        nb = nbf.v4.new_notebook()
        nb.cells = cells
        nb.metadata = {"kernelspec": {"name": "python3", "display_name": "Python 3", "language": "python"},
                       "language_info": {"name": "python"}}
        nbf.write(nb, out / f"{name}.ipynb")
        print(f"wrote notebooks/{name}.ipynb ({len(cells)} cells)")


if __name__ == "__main__":
    main()
